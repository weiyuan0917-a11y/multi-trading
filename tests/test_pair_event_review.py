from datetime import datetime
from types import SimpleNamespace

import pytest
from api.services import pair_event_review as r


def dt(s): return datetime.fromisoformat(s)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setenv('MULTITRADING_RUNTIME_DIR', str(tmp_path))
    monkeypatch.delenv('POLYGON_API_KEY', raising=False)
    monkeypatch.delenv('ETF_EVENT_INDEX_CSV', raising=False)


def panel(key, score=75, state='single'):
    item = dict(url='https://example.com/'+key, direction='negative' if score == 25 else 'positive', quote='archived evidence')
    return dict(score=score, assessed=True, evidence_state=state, events=[item], inputs=[item.copy()], channels={'company': {'vote':1}})


STAMP = '2026-11-23T15:03:14+00:00'


def test_archive_first_assessment_owner_scope_and_unchanged_batch():
    a = panel('chip'); assert r.save('a', STAMP, a) == 'saved'
    altered = panel('chip',25); altered['events'][0]['url'] = 'https://example.com/other'
    assert r.save('a', '2026-11-24T16:00:00+00:00', altered) == 'duplicate'
    a['inputs'].append(dict(url='https://example.com/unrelated'))
    assert r.save('a', STAMP,a) == 'duplicate'
    assert r.save('b', STAMP,panel('chip',25)) == 'saved'
    assert r.save('a', STAMP, dict(a, assessed=False)) == 'not_assessed'
    out=r.review('a',dt(STAMP)); assert len(out['rows']) == 1
    row=out['rows'][0]; assert row['generated_at']==STAMP and row['panel']['score']==75 and row['panel']['events'][0]['quote']=='archived evidence'
    assert r.review('b',dt(STAMP))['rows'][0]['panel']['score']==25
    assert not r.review('c',dt(STAMP))['rows']


@pytest.mark.parametrize(('stamp','entry','first','third','fifth'), [
    (STAMP,'2026-11-23T15:04','2026-11-23T21:00','2026-11-25T21:00','2026-11-30T21:00'),
    ('2026-11-26T15:00:00+00:00','2026-11-27T14:30','2026-11-27T18:00','2026-12-01T21:00','2026-12-03T21:00'),
    ('2026-11-27T17:59:40+00:00','2026-11-30T14:30','2026-11-30T21:00','2026-12-02T21:00','2026-12-04T21:00'),
    ('2026-03-07T02:00:00+00:00','2026-03-09T13:30','2026-03-09T20:00','2026-03-11T20:00','2026-03-13T20:00')])
def test_real_sessions_and_strict_start(stamp,entry,first,third,fifth):
    start, ends = r.window(stamp)
    assert [d.isoformat()[:16] for d in (start,*ends.values())]==[entry,first,third,fifth]


def test_paired_denominators_pending_and_unavailable(tmp_path,monkeypatch):
    for k, score, state in [('bull',75,'single'),('bear',25,'single'),('mixed',50,'mixed'),('empty',None,'none')]:
        r.save('a',STAMP,panel(k,score,state))
    path=tmp_path/'index.csv'; monkeypatch.setenv('ETF_EVENT_INDEX_CSV',str(path))
    entry, ends = r.window(STAMP)
    path.write_text('benchmark,timestamp,kind,value\n' + f'ICESEMIT,{entry.isoformat()},open,100\nICESEMIT,{ends[1].isoformat()},close,98\nSOXL,{ends[3].isoformat()},close,110\nICESEMIT,{ends[5].isoformat()},close,101\n')
    report=r.review('a',ends[3]); g=report['groups']['single'][1]
    assert (g['mature'],g['directional'],g['hits'],g['always_up_hits'])==(2,2,1,0)
    assert g['mean_return_pct']==pytest.approx(-2); assert report['groups']['mixed'][1]['directional']==0
    assert report['groups']['none'][1]['directional']==0
    assert [report['rows'][0]['returns'][n]['status'] for n in r.HORIZONS]==['ready','missing','pending']
    assert r.review('a',ends[5])['groups']['single'][5]['always_up_hits']==2


def test_conflicting_or_nonpositive_csv_points_are_not_data(tmp_path):
    path=tmp_path/'a.csv'; path.write_text('benchmark,timestamp,kind,value\n'+''.join(f'ICESEMIT,{STAMP},open,{v}\n' for v in ('nan',0,10,11)))
    key=(STAMP,'open'); assert r.csv_points(path,{key})[key] is None


def test_provider_requires_exact_ticker_and_minute(monkeypatch):
    entry, ends = r.window(STAMP); ms = int(entry.timestamp()*1000)
    data={'ticker':'I:ICESEMIT','results':[{'t':ms,'o':100}], 'status':'OK'}
    monkeypatch.setattr(r.requests,'get',lambda *a,**kw:SimpleNamespace(raise_for_status=lambda:None,json=lambda:data))
    key=(entry.isoformat(),'open'); assert r.polygon_point(key,'test')==100
    data['ticker']='I:SOX'; assert r.polygon_point(key,'test') is None
    data['ticker']='I:ICESEMIT'; data['results'][0]['t']=ms-60000; assert r.polygon_point(key,'test') is None
    data['results']=[{'t':int(dt('2026-11-23T05:00:00+00:00').timestamp()*1000),'c':102}]; assert r.polygon_point((ends[1].isoformat(),'close'),'test')==102
    assert r.polygon_point((ends[3].isoformat(),'close'),'test') is None
