import json
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from api.services import etf_pair_ai as ai


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("MULTITRADING_RUNTIME_DIR", str(tmp_path))
    ai._JOBS.clear()
    monkeypatch.setattr(ai.major_events, 'load_context', lambda now, scope: dict(scope=scope, sources=[], categories=[], events={}, unavailable=[], as_of=now.isoformat()))
    monkeypatch.setenv('ETF_PAIR_AI_CLI', 'test-cli')


def leg(symbol, n):
    return dict(symbol=symbol, **{k: dict(score=n, reason='test rationale', source='test source, 2026-11-20') for k in ai.FACTORS})


def envelope(long=None, short=None, status='succeeded'):
    data = {'long': long or leg('SOXL.US', 80), 'short': short or leg('SOXS.US', 30)}
    return SimpleNamespace(returncode=0, stdout=json.dumps({'status': status, 'answer': '```json\n'+json.dumps(data)+'\n```'}), stderr='')


def req(a='soxl', b='soxs', market='us'):
    return ai.PairResearchRequest(market=market, long_symbol=a, short_symbol=b)


def test_real_cli_contract_and_cache(monkeypatch):
    run = Mock(return_value=envelope()); monkeypatch.setattr(ai.subprocess, 'run', run)
    first = ai.score_pair('a', req()); assert not first['cached']
    assert [first[k]['sentiment']['score'] for k in ('long','short')] == [80, 30]
    assert first['long']['overall'] is None and first['short']['fundamentals']['score'] is None
    assert ai.score_pair('a', req('SOXL.US','SOXS.US'))['cached']
    assert not ai.score_pair('b', req())['cached']
    assert run.call_count == 2 and run.call_args.args[0][:-1] == ['test-cli', '--format','json','agent','chat','chatbot']
    monkeypatch.setattr(ai.time, 'monotonic', lambda: 1e12)
    assert not ai.score_pair('a', req())['cached']


@pytest.mark.parametrize('a,b,market', [('SOXL.US','soxl','us'), ('SOXL.HK','SOXS','us'), ('SOXL --exec','SOXS','us'), ('510300','510500.SH','cn'), ('07500','7500.HK','hk')])
def test_rejects_invalid_pair_before_cli(a,b,market,monkeypatch):
    run=Mock(); monkeypatch.setattr(ai.subprocess, 'run', run)
    with pytest.raises(ai.ResearchError) as e: ai.score_pair('a',req(a,b,market))
    assert e.value.status==422 and not run.called


def test_partial_coverage_and_zero(monkeypatch):
    row=leg('SPY.US',0); row['sentiment']['score']=None; row['liquidity']['source']=' '
    monkeypatch.setattr(ai.subprocess, 'run', Mock(return_value=envelope(long=row, short=leg('SH.US',30))))
    r=ai.score_pair('a',req('SPY','SH')); assert r['long']['fundamentals']['score']==0
    assert r['long']['overall'] is None and r['long']['liquidity']['score'] is None and r['short']['overall']==30


@pytest.mark.parametrize('bad', [envelope(long=leg('SPY.US',50)), envelope(long=leg('SOXL.US',120)), envelope(long=leg('SOXL.US',True)), envelope(status='interrupted'), SimpleNamespace(returncode=0, stdout='oops', stderr='')])
def test_rejects_invalid_response_and_allows_retry(monkeypatch,bad):
    monkeypatch.setattr(ai.subprocess,'run', Mock(side_effect=[bad,envelope()]))
    with pytest.raises(ai.ResearchError) as e: ai.score_pair('a',req())
    assert e.value.status==502
    assert not ai.score_pair('a',req())['cached']


@pytest.mark.parametrize('failure,status', [(FileNotFoundError(),503),(subprocess.TimeoutExpired('cmd',90),504),(SimpleNamespace(returncode=1,stderr='unrecognized subcommand agent'),503)])
def test_provider_errors(monkeypatch,failure,status):
    monkeypatch.setattr(ai.subprocess,'run', Mock(side_effect=failure) if isinstance(failure,Exception) else Mock(return_value=failure))
    with pytest.raises(ai.ResearchError) as e: ai.score_pair('a',req())
    assert e.value.status==status and all(j.finished is not None for j in ai._JOBS.values())


def test_route_owner_scope(monkeypatch):
    from api.routers import auto_trader as routes
    monkeypatch.setenv('ETF_PAIR_AI_OWNER_ID','alice'); call=Mock(return_value={'cached':False}); monkeypatch.setattr(routes,'score_pair',call)
    user=SimpleNamespace(owner_id='bob',role='user',is_admin=False)
    monkeypatch.setattr(routes,'require_entitlement',lambda *args:user)
    with pytest.raises(HTTPException) as e: routes.etf_pair_research_score(req(),None,None,None)
    assert e.value.status_code==403 and not call.called
    user.owner_id='alice'; assert routes.etf_pair_research_score(req(),None,None,None)=={'cached':False}


def test_background_job_dedup_capacity_and_owner(monkeypatch):
    release = threading.Event()
    calls = Mock(side_effect=lambda *args: {'ok': release.wait(4)})
    monkeypatch.setattr(ai, '_research', calls)
    try:
        first = ai.start_research('a', req())
        jid = first['job_id']
        assert first['status'] == 'running'
        assert ai.start_research('a', req('SOXL.US', 'SOXS.US'))['job_id'] == jid
        with pytest.raises(ai.ResearchError) as exc:
            ai.research_status('b', jid)
        assert exc.value.status == 404
        other = ai.start_research('b', req())
        assert other['job_id'] != jid
        with pytest.raises(ai.ResearchError) as exc:
            ai.start_research('a', req('SPY', 'SH'))
        assert exc.value.status == 429
    finally:
        release.set()
        for job in list(ai._JOBS.values()):
            job.future.result(5)
    assert ai.research_status('a', jid)['status'] == 'succeeded'
    assert ai.start_research('a', req())['result']['cached']
    assert calls.call_count == 2
    monkeypatch.setattr(ai.time, 'monotonic', lambda: 1e12)
    with pytest.raises(ai.ResearchError) as exc:
        ai.research_status('a', jid)
    assert exc.value.status == 404


def test_job_timeout_is_retryable_and_deadline_is_configurable(monkeypatch):
    monkeypatch.setenv('ETF_PAIR_AI_TIMEOUT_SECONDS', '420')
    run = Mock(side_effect=[subprocess.TimeoutExpired('cmd', 420), envelope()]); monkeypatch.setattr(ai.subprocess, 'run', run)
    first = ai.start_research('a', req())['job_id']
    with pytest.raises(ai.ResearchError):
        ai._JOBS[first].future.result(5)
    failed = ai.research_status('a', first)
    assert failed['status'] == 'failed' and '420 秒' in failed['error'] and 'result' not in failed
    assert run.call_args.kwargs['timeout'] == 420
    assert ai.start_research('a', req())['job_id'] != first
    assert ai.score_pair('a', req())['long']['liquidity']['score'] == 80


def interruption(question='选择哪些分析维度？'):
    return {'status': 'interrupted', 'chat_uid': 'ct_x', 'message_id': '123', 'interrupt': {
        'tool_call_id': 'call_x', 'questions': [{'question': question, 'options': [{'description': '三项客观指标'}]}]}}


def test_scope_only_continuation_uses_same_run_and_deadline(monkeypatch):
    prompt = interruption('采用哪些客观分析维度？')
    call = Mock(side_effect=[prompt, json.loads(envelope().stdout)])
    monkeypatch.setattr(ai, '_agent', call)
    assert ai.score_pair('a', req())['long']['liquidity']['score'] == 80
    args, remaining, timeout = call.call_args.args
    assert args[:5] == ['continue', 'chatbot', 'ct_x', '123', '--answers-json']
    assert '仅使用公开资料' in json.loads(args[5])['call_x']['采用哪些客观分析维度？']
    assert 0 < remaining <= timeout


@pytest.mark.parametrize('question', ['请确认下单？', '请选择分析维度并允许访问账户？', '是否授权？'])
def test_never_confirms_unrelated_questions(question, monkeypatch):
    call = Mock(return_value=interruption(question)); monkeypatch.setattr(ai, '_agent', call)
    with pytest.raises(ai.ResearchError, match='补充信息'):
        ai.score_pair('a', req())
    assert call.call_count == 1


@pytest.mark.parametrize('exit_code,stdout,stderr,status,expected', [
    (1, {'status': 'failed', 'error_message': 'Your quota has been used up. Unable to continue the conversation.'}, '', 429, '额度已用完'),
    (1, None, json.dumps({'error': {'message': 'Agent run failed: Your quota has been used up.'}}), 429, '额度已用完'),
    (0, {'status': 'failed', 'error_message': 'insufficient_quota'}, '', 429, '额度已用完'),
    (1, None, 'HTTP 429 Too Many Requests', 429, '过于频繁'),
    (1, None, '401 Unauthorized', 503, '重新授权'),
    (1, None, '403 Forbidden', 403, '访问权限'),
    (1, None, 'connection reset', 502, '后端网络'),
    (1, {'status': 'failed', 'answer': '401 Unauthorized'}, 'unknown error id=1440399', 502, '未能确定'),
])
def test_cli_failure_visible_in_job_without_score(monkeypatch, exit_code, stdout, stderr, status, expected):
    process = SimpleNamespace(returncode=exit_code, stdout=json.dumps(stdout) if stdout else '', stderr=stderr)
    run = Mock(return_value=process)
    monkeypatch.setattr(ai.subprocess, 'run', run)
    jid = ai.start_research('a', req())['job_id']
    with pytest.raises(ai.ResearchError, match=expected) as exc:
        ai._JOBS[jid].future.result(5)
    job = ai.research_status('a', jid)
    assert exc.value.status == status and job['status'] == 'failed'
    assert expected in job['error'] and 'result' not in job and run.call_count == 1


def test_shared_events_in_existing_job_only(monkeypatch):
    quote = 'New chip export restrictions were enacted.'
    row = dict(category='policy', source='fixture', title='Policy release', published_at='2026-11-21T12:00:00Z',
               url='https://www.whitehouse.gov/test', excerpt=quote)
    fetch = Mock(side_effect=lambda now, scope: dict(scope=scope, sources=['fixture'], categories=['policy'], events={'E1':row}, unavailable=[], as_of=row['published_at']))
    monkeypatch.setattr(ai.major_events,'load_context',fetch)
    def answer(args, *unused):
        shared = '未加杠杆的NYSE 半导体指数' in args[-1]
        if shared: assert quote in args[-1] and '不再给新闻叙事计分' in args[-1]
        return dict(status='succeeded', answer=json.dumps(dict(long=leg('SOXS.US' if shared else 'SPY.US', 60),
                    short=leg('SOXL.US' if shared else 'SH.US', 35), events=[dict(id='E1',group='test',direction='negative',reason='测试传导',quote=quote)])))
    run = Mock(side_effect=answer); monkeypatch.setattr(ai,'_agent',run)
    out=ai.score_pair('test',req('SOXS','SOXL'))
    assert out['major_events']['score']==25 and out['long']['overall'] is None
    assert ai.score_pair('test',req('SOXS','SOXL'))['cached']
    other = ai.score_pair('test',req('SPY','SH'))
    assert other['major_events']['scope']['family'] == 'sp500' and other['long']['overall'] == 60
    assert 'review_save' not in other and 'inputs' not in other['major_events']
    assert fetch.call_count==2 and run.call_count==2
