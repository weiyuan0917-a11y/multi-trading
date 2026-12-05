from datetime import date, datetime, timedelta

from api.services import finance_calendar as c
from api.services import finance_calendar_sources as s

NOW = datetime(2026, 12, 4, 12, tzinfo=s.UTC)


def cache():
    return {p: c.Snapshot(success=NOW, status='ok') for p in c.PROVIDERS}


def at(key, minutes):
    return s.instant(key, NOW + timedelta(minutes=minutes), 'fixture', 'https://example.org')


def test_half_open_48h_and_unconfirmed_grace():
    x = cache(); x['纽约联储'].events = [at('jobs',18), at('pce',2880), at('cpi',-20), at('press',-31)]
    assert [(i['key'], i['pending']) for i in c.project(x,NOW)['events']] == [('cpi',True),('jobs',False)]


def test_reschedule_outside_replaces_lower_rank_copy():
    x = cache(); x['纽约联储'].events = [at('pce',200)]; x['BEA'].events = [at('pce',2900)]
    assert not c.project(x,NOW)['events']


def test_backup_empty_and_stale_are_distinct():
    x = cache(); x['长桥财报'].status = 'delayed'
    assert c.project(x,NOW)['status'] == 'ok'
    x['Nasdaq'].status = 'delayed'; assert c.project(x,NOW)['status'] == 'delayed'
    x['美联储'].events = [at('fomc',20)]; x['美联储'].success -= timedelta(minutes=21)
    assert c.project(x,NOW)['events'][0]['stale']


def test_ny_date_dst_and_early_close():
    for d,h in [(date(2026,3,8),23), (date(2026,11,1),25)]:
        e = s.uncertain('earn:X','X',d,'day','fixture',''); assert e.end-e.start == timedelta(hours=h)
    e = s.uncertain('earn:X','X',date(2026,11,27),'after','fixture',''); assert e.start.astimezone(s.NY).hour == 13


def test_earnings_call_is_not_release(monkeypatch):
    rows = [dict(date='2026.12.04',symbol='NVDA.US',content='earnings call'), dict(date='2026.12.04',symbol='AAPL.US',content='quarterly earnings',date_type='before market open',datetime='1796361000')]
    monkeypatch.setattr(s,'lb_rows',lambda *args: rows)
    e, = s.longbridge('report',NOW.date(),NOW.date()); assert (e.key,e.precision) == ('earn:AAPL','before')


def test_route(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.finance_calendar import router
    monkeypatch.setattr('api.routers.finance_calendar.get_calendar', lambda hours: c.project(cache(), NOW, hours))
    app=FastAPI(); app.include_router(router)
    client = TestClient(app)
    for query, hours in [('', 48), ('?window=48h', 48), ('?window=7d', 168)]:
        result = client.get('/market/finance-calendar' + query)
        assert result.status_code == 200
        assert result.json()['window_end'] == (NOW + timedelta(hours=hours)).isoformat()
    assert client.get('/market/finance-calendar?window=30d').status_code == 422


def test_week_fetches_and_projects_full_range_without_reusing_short_snapshot(monkeypatch):
    from concurrent.futures import Future

    class Clock(datetime):
        @classmethod
        def now(cls, tz):
            return NOW.astimezone(tz)

    requested = []
    def submit(fn, load, start, end):
        requested.append(end)
        result = Future()
        result.set_result(([at('pce', 2880), at('jobs', 7*1440-1), at('cpi', 7*1440)], NOW))
        return result

    monkeypatch.setattr(c, 'datetime', Clock)
    monkeypatch.setattr(c.POOL, 'submit', submit)
    monkeypatch.setattr(c, 'CACHES', {hours: {p: c.Snapshot() for p in c.PROVIDERS} for hours in (48,168)})
    assert c.get_calendar()['status'] == 'loading'
    assert c.get_calendar()['events'] == []
    assert c.get_calendar(168)['status'] == 'loading'
    assert [e['key'] for e in c.get_calendar(168)['events']] == ['pce', 'jobs']
    assert requested == [date(2026,12,6)] * len(c.PROVIDERS) + [date(2026,12,11)] * len(c.PROVIDERS)
    assert c.get_calendar()['status'] == 'ok'



def test_global_macro_time_and_market_filter(monkeypatch):
    when = datetime(2026, 12, 9, 1, 30, tzinfo=s.UTC)
    row = dict(market='CN', star=3, content='中国 CPI 同比', date='09:30', datetime=str(int(when.timestamp())), chart_uid='test')
    monkeypatch.setattr(s, 'lb_rows', lambda *args: [row, {**row, 'star': 2}, {**row, 'market': 'US'}])
    event, = s.longbridge('macrodata', NOW.date(), NOW.date(), international=True)
    assert (event.start, event.day, event.market, event.precision) == (when, '2026-12-09', 'CN', 'exact')
    x = cache(); x['长桥海外宏观'].events = [event]
    assert not c.project(x, NOW, 168)['events']
    assert c.project(x, NOW, 168, True)['events'][0]['featured']
    x['长桥海外宏观'].status = 'delayed'
    states = c.project(x, NOW, 168, True)['market_status']
    assert states['US'] == 'ok' and states['CN'] == 'delayed'


def test_non_featured_earnings_kept_for_private_matching(monkeypatch):
    row = dict(market='HK', symbol='01234.HK', content='业绩披露', date='2026.12.05', date_type='Pre', financial_market_time='before')
    monkeypatch.setattr(s, 'lb_rows', lambda *args: [row])
    event, = s.longbridge('report', NOW.date(), NOW.date(), international=True)
    assert event.day == '2026-12-05' and event.start == datetime(2026,12,4,16,tzinfo=s.UTC)
    assert event.precision == 'before'
    x = cache(); x['长桥海外财报'].events = [event]
    wire, = c.project(x, NOW, include_all=True)['events']
    assert wire['symbol'] == '1234.HK' and not wire['featured']
