from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import sqlite3
from unittest.mock import Mock

import pytest
from api.services import pair_fundamentals as f

TODAY = date(2026, 11, 22)


def test_weighted_coverage_total_and_missing_not_neutral():
    def row(name, w, n):
        return dict(symbol=name, weight_pct=w, signals={k: f._signal(n, 'reason', 'source', 'quarter') for k,*_ in f.DIMENSIONS})
    rows = [row('A.US', 8, 100), row('B.US', 2, 0)]
    rows[0]['signals']['valuation']['score'] = 0
    out = f.summarize(rows,'2026-09-30',TODAY)
    assert [d['score'] for d in out['dimensions']] == [80,80,80,80,0]
    assert out['score']==72 and out['direction']=='bullish' and out['sample_weight']==10
    del rows[0]['signals']['guidance']
    out = f.summarize(rows,'2026-09-30',TODAY)
    assert out['dimensions'][0]['coverage']==2 and out['dimensions'][0]['score'] is None
    assert out['score'] is None and out['direction']=='unknown'


def test_forecast_requires_same_target_and_distinct_days():
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table observations(symbol,day,eps,pe, primary key(symbol,day))')
        def observe(day,eps,pe=None):return f._history(db,'A.US',day,eps,pe)
        assert not observe(TODAY,{'Q4 2026':1})
        assert not observe(TODAY,{'Q4 2026':1})
        assert not observe(TODAY+timedelta(days=1),{'Q1 2027':2})
        r = observe(TODAY+timedelta(days=2),{'Q4 2026':1.1})
        assert r['guidance']['score']==100 and 'valuation' not in r
        assert not observe(TODAY+timedelta(days=45),{'Q4 2026':3})


def test_valuation_requires_positive_contiguous_forward_eps_and_history():
    eps={'Q4 2026':1,'Q1 2027':1,'Q2 2027':1,'Q3 2027':1}
    assert f._forward_pe(eps,80)==20
    assert f._forward_pe({**eps,'Q2 2027':-5},80) is None
    assert f._forward_pe({k:v for k,v in eps.items() if k!='Q2 2027'},80) is None
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table observations(symbol,day,eps,pe, primary key(symbol,day))')
        for i in range(21): f._history(db,'A.US',TODAY-timedelta(days=84-4*i),eps,30)
        out=f._history(db,'A.US',TODAY+timedelta(days=1),dict(eps,**{'Q4 2026':1.2}),20)
        assert out['valuation']['score']==100


def test_financial_comparison_and_missing_cash_flow():
    def acc(field, values):
        data=[dict(period=f'Q3 {y}', fp_end=int(datetime(y,9,30,tzinfo=timezone.utc).timestamp()),value=v) for y,v in zip((2025,2026),values)]
        return dict(field=field,name=field+'(USD)',values=data)
    def sec(*args):return dict(indicators=[dict(accounts=list(args))])
    report=dict(report='qf',list=dict(IS=sec(acc('GrossMgn',(40,45)),acc('OperatingRevenue',(100,100))),BS=sec(acc('Inventory',(25,15))),CF=sec(acc('NetOperateCashFlow',(10,20)))))
    signals=f._reported(report,{},TODAY)
    assert signals['quality']['score']==100 and signals['supply']['score']==100
    assert '2026' in signals['quality']['period']
    report['list']['CF']['indicators'][0]['accounts'][0]['values'][1]['period']='9M 2026'
    assert 'quality' not in f._reported(report,{},TODAY)
    assert not f._reported(dict(report,report='af'),{},TODAY)
    assert not f._reported(report,{},date(2027,6,1))


def test_segment_evidence_only_quarter_and_coverage():
    seg=dict(report='qf',date='20260930',business=[dict(name='Gaming',percent=85,yoy=-16)])
    assert f._reported({},seg,TODAY)['demand']['score']==0
    assert not f._reported({},dict(seg,report='af'),TODAY)
    seg['business'][0]['percent']=40
    assert not f._reported({},seg,TODAY)


def test_unsupported_cache_and_reversed_pair(tmp_path,monkeypatch):
    disclosure=Mock(return_value=(date.today().isoformat(),[dict(symbol='AMD.US',name='AMD',weight_pct=9)]))
    monkeypatch.setattr(f.index,'fetch_index_disclosure',disclosure)
    monkeypatch.setattr(f,'DB',tmp_path/'snapshot.sqlite');monkeypatch.setattr(f,'_cache',None)
    monkeypatch.setattr(f,'_cli',lambda:'mock');monkeypatch.setattr(f,'_read_member',lambda *_: ({},{},None,{}))
    def request(a,b):return f.fetch_fundamentals(f.PairResearchRequest(market='us',long_symbol=a,short_symbol=b))
    assert request('SPY','SH')['status']=='unsupported' and not disclosure.called
    out=request('SOXL','SOXS');assert out['score'] is None and out==request('SOXS','SOXL')
    disclosure.assert_called_once()


def test_only_link_filing_for_actual_quarter():
    base='https://www.sec.gov/Archives/edgar/data/123/456/'
    rec=dict(title='Example | 10-Q - Example',publish_at='2026-11-03T12:00:00Z',file_urls=[base+'ex-20260930.htm'])
    match=f._filing_for_period([rec],date(2026,9,30),TODAY)
    assert match['date']=='2026-11-03' and match['url']==rec['file_urls'][0]
    for override in (dict(title='Example | 8-K - Example'),dict(publish_at='2027-01-01'),dict(file_urls=[base+'ex-20250930.htm']),dict(file_urls=['https://other.example/ex-20260930.htm'])):
        assert f._filing_for_period([dict(rec,**override)],date(2026,9,30),TODAY) is None


def test_rate_limit_retries_only_read(monkeypatch):
    from types import SimpleNamespace as NS
    run=Mock(side_effect=[NS(returncode=1,stderr='code=429002'),NS(returncode=0,stdout='{"ok":true}')]); monkeypatch.setattr(f.subprocess,'run',run)
    monkeypatch.setattr(f,'_pace',lambda:None);monkeypatch.setattr(f.time,'sleep',lambda _:None)
    assert f._json('cli','consensus','A.US')=={'ok':True} and run.call_count==2


@pytest.mark.parametrize(('eps', 'close', 'reason'), [
    ({'Q4 2026': 1}, 80, '1/4 季'),
    (dict.fromkeys(('Q4 2026', 'Q1 2027', 'Q2 2027', 'Q4 2027'), 1), 80, '不连续'),
    (dict.fromkeys(('Q4 2026', 'Q1 2027', 'Q2 2027', 'Q3 2027'), 0), 80, '不为正'),
    (dict.fromkeys(('Q4 2026', 'Q1 2027', 'Q2 2027', 'Q3 2027'), 1), None, '收盘价'),
])
def test_valuation_gap_identifies_first_missing_input(eps, close, reason):
    gaps = {}
    assert f._forward_pe(eps, close, gaps) is None
    assert reason in gaps['valuation']


def test_history_explains_missing_comparison_and_counts_only_prior_dates():
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('create table observations(symbol,day,eps,pe, primary key(symbol,day))')
        eps = dict.fromkeys(('Q4 2026', 'Q1 2027', 'Q2 2027', 'Q3 2027'), 1)
        for _ in range(2):
            gaps = {}
            assert not f._history(db, 'A.US', TODAY, eps, 20, gaps)
            assert 'Q4 2026' in gaps['guidance'] and 'EPS 修订' in gaps['valuation']
        gaps = {}
        assert set(f._history(db, 'A.US', TODAY + timedelta(days=1), eps, 20, gaps)) == {'guidance'}
        assert set(gaps) == {'valuation'} and '记录 1 次' in gaps['valuation'] and '当前 1 天' in gaps['valuation']


def test_coverage_and_gaps_use_sample_weight_not_member_count():
    members = [dict(symbol='A.US', weight_pct=4, signals={'quality':f._signal(0,'r','s','p')})]
    for name, weight in [('B.US', 10), ('C.US', 6)]:
        members.append(dict(symbol=name, weight_pct=weight, signals={}, gaps={'quality':'缺季度财报'}))
    out = f.summarize(members, '2026-09-30', TODAY)
    quality = next(d for d in out['dimensions'] if d['key'] == 'quality')
    assert out['min_sample_coverage_pct'] == 50
    assert quality['coverage'] == 4 and quality['sample_coverage_pct'] == 20
    assert quality['score'] is None and quality['gaps'] == [{'reason':'缺季度财报','members':['B.US','C.US']}]
    members[2]['signals']['quality'] = f._signal(0,'r','s','p')
    quality = next(d for d in f.summarize(members, '2026-09-30', TODAY)['dimensions'] if d['key']=='quality')
    assert quality['sample_coverage_pct'] == 50 and quality['score'] == 0
    assert quality['gaps'][0]['members'] == ['B.US']


def test_fetch_distinguishes_unavailable_consensus_and_unmatched_member(tmp_path, monkeypatch):
    members = [dict(symbol='A.US', name='A', weight_pct=7), dict(symbol=None, name='Unmatched Co', weight_pct=3)]
    monkeypatch.setattr(f.index, 'fetch_index_disclosure', lambda: (datetime.now(timezone.utc).date().isoformat(), members))
    monkeypatch.setattr(f, 'DB', tmp_path/'test.sqlite'); monkeypatch.setattr(f, '_cache', None)
    monkeypatch.setattr(f, '_cli', lambda: 'mock'); read = Mock(return_value=None); monkeypatch.setattr(f,'_json',read)
    request = f.PairResearchRequest(market='us',long_symbol='SOXL', short_symbol='SOXS')
    out = f.fetch_fundamentals(request)
    assert [c.args[1] for c in read.call_args_list] == ['financial-report','business-segments','consensus']
    for d in out['dimensions']:
        assert d['score'] is None and not d['evidence'] and d['sample_coverage_pct'] == 0
        assert d['gaps'][1]['members'] == ['Unmatched Co']
        if d['key'] in ('guidance','valuation'):
            assert '本次未取得一致预期' in d['gaps'][0]['reason']
    assert f.fetch_fundamentals(request) == out and read.call_count == 3
