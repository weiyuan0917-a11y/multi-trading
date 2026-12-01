from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import sqlite3

import pytest
from api.etf_pair_shadow import NY, ShadowObserver, observe, record_candidate
from mcp_server.backtest_engine import Bar


# Synthetic bars only; no broker, system clock, or order service.
AT = datetime(2026, 11, 24, 4, 15, tzinfo=NY).astimezone(timezone.utc)


def series(end, minutes, closes):
    return [Bar(end - timedelta(minutes=minutes * (len(closes) - i)), c, c + .1, c - .1, c, 100)
            for i, c in enumerate(closes)]


def feed(direction=1, breakout=True, end=AT):
    d = series(end, 15, [100 + i * direction for i in range(60)])
    e = series(end, 5, list(range(100, 119)) + [120 if breakout else 118])
    return {'SOXX.US': d, 'SOXL.US': e, 'SOXS.US': e}


@pytest.mark.parametrize('direction,symbol', [(1, 'SOXL.US'), (-1, 'SOXS.US')])
def test_first_premarket_direction_selects_correct_etf_and_uses_its_own_breakout(direction, symbol):
    f = feed(direction); calls = []
    def load(sym, days, period):
        calls.append((sym, period)); return f[sym]
    s = observe(AT, load)
    assert (s['session'], s['status'], s['symbol'], s['close']) == ('premarket', 'triggered', symbol, 120)
    assert calls == [('SOXX.US', '15m'), (symbol, '5m')]
    assert s['entry_end'] == s['direction_end'] == AT.isoformat()


def test_tqqq_sqqq_pair_uses_qqq_direction_and_its_own_breakout():
    f = feed()
    f.update({'QQQ.US': f['SOXX.US'], 'TQQQ.US': f['SOXL.US'], 'SQQQ.US': f['SOXS.US']})
    calls = []
    def load(sym, days, period):
        calls.append((sym, period))
        return f[sym]
    result = observe(AT, load, market='us', long_symbol='TQQQ.US', short_symbol='SQQQ.US')
    assert (result['status'], result['proxy'], result['symbol']) == ('triggered', 'QQQ.US', 'TQQQ.US')
    assert calls == [('QQQ.US', '15m'), ('TQQQ.US', '5m')]


def test_incomplete_bar_cannot_create_breakout_and_neutral_never_loads_leg():
    f = feed(breakout=False)
    f['SOXL.US'] += series(AT + timedelta(minutes=5), 5, [9999])
    assert observe(AT + timedelta(minutes=4), lambda s, *_: f[s])['status'] == 'no_breakout'
    neutral = feed(0)['SOXX.US']
    assert observe(AT, lambda s, *_: {'SOXX.US': neutral}[s])['status'] == 'neutral'


@pytest.mark.parametrize('minutes', [-1, 315])
def test_cannot_borrow_previous_session_direction(minutes):
    at = AT + timedelta(minutes=minutes)  # 04:14 or 09:30 ET
    aligned = at.replace(minute=(at.minute // 15) * 15)
    assert observe(at, lambda s, *_: feed(end=aligned)[s])['status'] == 'direction_missing'


def test_stale_missing_or_untraded_bars_never_trigger():
    for only_old in [True, False]:
        f = feed()
        if only_old: f = feed(end=AT - timedelta(days=1))
        else: f['SOXX.US'][-1] = Bar(AT-timedelta(minutes=15), 200, 201, 199, 200, 0)
        assert observe(AT, lambda s, *_: f[s])['status'] == 'direction_missing'
    f = feed(); del f['SOXL.US'][-2]; f['SOXL.US'].insert(0,series(AT-timedelta(minutes=100),5,[99])[0])
    assert observe(AT, lambda s, *_: f[s])['status'] == 'entry_missing'
    assert observe(AT-timedelta(hours=1), lambda *_: pytest.fail('outside'))['status'] == 'outside'


def test_reuses_completed_results_retries_missing_and_isolates_routes(tmp_path):
    calc = ShadowObserver(); f = feed(); calls = []
    def load(s, *_): calls.append(s); return f[s]
    a = calc.sample(AT, 'routeA', load)
    assert calc.sample(AT+timedelta(seconds=32), 'routeA', load) == a and len(calls) == 2
    calc.sample(AT, 'routeB', load); assert len(calls) == 4
    assert calc.sample(AT+timedelta(minutes=5), 'routeA', load)['status'] == 'entry_missing'
    assert record_candidate(tmp_path, 'routeA', 'p', a)
    assert not record_candidate(tmp_path, 'routeA', 'p', dict(a))
    assert record_candidate(tmp_path, 'routeB', 'p', a)
    with sqlite3.connect(tmp_path / 'shadow_candidates.sqlite3') as db:
        assert db.execute('select count(*) from candidates').fetchone() == (2,)
    calc = ShadowObserver(); assert calc.sample(AT, 'a', lambda *_: [])['status'] == 'direction_missing'
    assert calc.sample(AT+timedelta(seconds=10), 'a', load)['status'] == 'direction_missing'
    assert calc.sample(AT+timedelta(seconds=31), 'a', load)['status'] == 'triggered'


def test_observer_cache_is_scoped_to_pair_as_well_as_data_route():
    calc = ShadowObserver(); f = feed()
    f.update({'QQQ.US': f['SOXX.US'], 'TQQQ.US': f['SOXL.US'], 'SQQQ.US': f['SOXS.US']})
    calls = []
    def load(sym, *_):
        calls.append(sym)
        return f[sym]
    soxl = calc.sample(AT, 'same-route', load)
    tqqq = calc.sample(AT, 'same-route', load, market='us', long_symbol='TQQQ.US', short_symbol='SQQQ.US')
    assert soxl['proxy'] == 'SOXX.US' and soxl['symbol'] == 'SOXL.US'
    assert tqqq['proxy'] == 'QQQ.US' and tqqq['symbol'] == 'TQQQ.US'
    assert calls == ['SOXX.US', 'SOXL.US', 'QQQ.US', 'TQQQ.US']


@pytest.mark.parametrize('original,comparison', [('open_long','same'), ('hold','shadow_only'), ('open_short','opposite')])
def test_scan_enrichment_preserves_controller_decision_and_other_pairs(tmp_path, original, comparison):
    from api.auto_trader import AutoTraderService
    f = feed(); row = {'controller_action':original, 'controller_reason':'test', 'action':'buy', 'result':'skipped'}
    base = dict(row)
    service = SimpleNamespace(_pair_bar_store=SimpleNamespace(directory=tmp_path, source=lambda:'route'),
        _pair_shadow=ShadowObserver(), _pair_scan_bars=lambda sym, *_, **kw: f[sym], _signal_store_writable=True)
    pair = SimpleNamespace(enabled=True,market='us',long_symbol='SOXL.US',short_symbol='SOXS.US',pair_id='p')
    AutoTraderService._attach_pair_shadow(service,pair,row,AT)
    s=row.pop('mtf_shadow'); assert row == base and s['comparison']==comparison and s['record']=='new'
    AutoTraderService._attach_pair_shadow(service,pair,row,AT); assert row.pop('mtf_shadow')['record']=='existing'
    pair.long_symbol='TSLL.US'; AutoTraderService._attach_pair_shadow(service,pair,row,AT); assert row==base
