"""Offline contract tests for read-only, account-scoped ETF research failover."""
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from api.services import etf_pair_ai as ai, pair_deepseek as ds
from config.user_env_store import save_user_env


@pytest.fixture(autouse=True)
def offline_events(monkeypatch):
    monkeypatch.setattr(ai.major_events, 'load_context', lambda now, scope: dict(scope=scope, sources=[], categories=[], events={}, unavailable=[], as_of=now.isoformat()))


def answer(long, short):
    return {side: dict(symbol=symbol, **{key: dict(score=0, reason='mock evidence', source='Q1') for key in ai.FACTORS})
            for side, symbol in [('long', long), ('short', short)]}


def test_existing_settings_are_per_owner(tmp_path, monkeypatch):
    monkeypatch.setenv('MULTITRADING_ROOT', str(tmp_path))
    monkeypatch.setenv('DEEPSEEK_API_KEY', 'process-only-test-key')
    values = dict(DEEPSEEK_API_KEY='unit-test-key', TRADINGAGENTS_LLM_PROVIDER='deepseek',
                  TRADINGAGENTS_QUICK_MODEL='selected-quick', TRADINGAGENTS_DEEP_MODEL='selected-deep')
    save_user_env('alice', values, tmp_path)
    save_user_env('bob', dict(values, TRADINGAGENTS_LLM_PROVIDER='google'), tmp_path)
    assert ds.settings('alice') == ('unit-test-key', 'selected-quick')
    assert all(ds.settings(name) is None for name in ('bob', 'nobody', ''))


def test_primary_success_never_calls_backup(monkeypatch):
    body = answer('AAA.US', 'BBB.US')
    monkeypatch.setattr(ai, '_longbridge_answer', Mock(return_value=dict(status='succeeded', answer=json.dumps(body))))
    get_config = Mock(side_effect=AssertionError('paid provider must be skipped'))
    monkeypatch.setattr(ds, 'settings', get_config)
    assert ai._research('AAA.US', 'BBB.US', 'alice', allow_deepseek=True)['provider'] == 'LongbridgeAI'
    get_config.assert_not_called()


@pytest.mark.parametrize('enabled,failure', [(False, ai.ResearchError(429, 'primary')), (True, ai.ResearchError(403, 'primary')),
                                            (True, ai.ResearchInterrupted(502, 'primary'))])
def test_no_unauthorized_failover(monkeypatch, enabled, failure):
    monkeypatch.setattr(ai, '_longbridge_answer', Mock(side_effect=failure))
    monkeypatch.setattr(ds, 'settings', Mock(side_effect=AssertionError()))
    with pytest.raises(ai.ResearchError) as exc:
        ai._research('AAA.US', 'BBB.US', 'alice', allow_deepseek=enabled)
    assert exc.value is failure


@pytest.mark.parametrize('config,expected', [(None, '未保存'), (('unit-test-key','test-model'), '没有可核查')])
def test_missing_key_or_evidence_costs_nothing(monkeypatch, config, expected):
    monkeypatch.setattr(ai, '_longbridge_answer', Mock(side_effect=ai.ResearchError(504, 'timeout')))
    monkeypatch.setattr(ds, 'settings', Mock(return_value=config))
    monkeypatch.setattr(ds, 'collect_evidence', Mock(return_value={}))
    monkeypatch.setattr(ds, 'completion', Mock(side_effect=AssertionError()))
    with pytest.raises(ai.ResearchError, match=expected):
        ai._research('AAA.US', 'BBB.US', 'alice', allow_deepseek=True)


def test_shared_pair_uses_same_news_and_keeps_fundamental_score(monkeypatch):
    context = dict(scope=ai.major_events.event_scope('us','SOXL.US','SOXS.US'), sources=['Example IR'], categories=['company'], as_of='2026-10-10', unavailable=[], events={'E1':dict(category='company', title='Factory update',
        excerpt='The factory has doubled chip output.', published_at='2026-10-09', source='Example IR', url='https://example.org/')})
    loader = Mock(return_value=context)
    monkeypatch.setattr(ai.major_events, 'load_context', loader)
    monkeypatch.setattr(ai, '_longbridge_answer', Mock(side_effect=ai.ResearchError(429, 'quota')))
    config = Mock(return_value=('unit-test-key', 'selected-quick'))
    monkeypatch.setattr(ds, 'settings', config)
    monkeypatch.setattr(ds, 'collect_evidence', Mock(return_value={
        'F1':dict(symbol='index', factors=['index'], title='盈利', date='2026-10-10', score=60),
        'Q1':dict(symbol='SOXL.US', factors=['liquidity'], source='长桥', title='成交额', date='2026-10-09')}))
    body = answer('SOXL.US', 'SOXS.US')
    body.update(index_note='样本盈利改善。', index_source='F1', events=[dict(id='E1', group='capacity', direction='positive',
        reason='增加产能', quote='doubled chip output')])
    complete = Mock(return_value=json.dumps(body))
    monkeypatch.setattr(ds, 'completion', complete)
    result = ai._research('SOXL.US', 'SOXS.US', 'alice', allow_deepseek=True)
    config.assert_called_once_with('alice'); loader.assert_called_once(); complete.assert_called_once()
    assert 'E1' in complete.call_args.args[1] and 'unit-test-key' not in complete.call_args.args[1]
    assert (result['provider'], result['model'], result['fallback_reason']) == ('DeepSeek', 'selected-quick', '额度或限流')
    assert result['major_events']['score'] == 75 and result['major_events']['provider'] == 'DeepSeek'
    assert result['long']['fundamentals']['score'] is None and '60 分' in result['index_note']['source']
    assert result['long']['liquidity']['score'] == 0 and result['long']['sentiment']['score'] is None
    assert result['short']['liquidity']['score'] is None


def test_news_filters_dates_and_requires_public_excerpt(monkeypatch):
    def news(date, summary='valid excerpt', url='https://example.org/post'):
        return SimpleNamespace(title='News', summary=summary, source='IR', url=url, published_at=date)
    monkeypatch.setattr(ds, '_fetch_yahoo_symbol_news', Mock(return_value=[news('2026-10-09T12:00:00Z'), news('2026-10-11T12:00:00Z'),
        news('2026-09-01T12:00:00Z'), news('2026-10-09T12:00:00Z', ''), news('2026-10-09T12:00:00Z', url='file://foo')]))
    result = ds.collect_news(['AAA.US'], datetime(2026, 10, 10, tzinfo=timezone.utc))
    assert list(result) == ['N1'] and result['N1']['symbol'] == 'AAA.US'


@pytest.mark.parametrize('status', [401, 402, 403, 429, 503])
def test_provider_errors_do_not_leak_response_or_key(monkeypatch, status):
    post = Mock(return_value=Mock(status_code=status, text='sensitive upstream diagnostics'))
    monkeypatch.setattr(ds.requests, 'post', post)
    with pytest.raises(ai.ResearchError) as exc:
        ds.completion(('unit-test-key', 'deepseek-v4-flash'), 'public text')
    assert str(status) in str(exc.value) and 'sensitive' not in str(exc.value) and 'unit-test-key' not in str(exc.value)
    kwargs = post.call_args.kwargs
    assert kwargs['headers']['Authorization'] == 'Bearer unit-test-key' and kwargs['allow_redirects'] is False
    assert 'unit-test-key' not in str(kwargs['json'])


def test_timeout_and_truncated_output_do_not_retry(monkeypatch):
    response = Mock(status_code=200); response.json.return_value = {'choices':[{'finish_reason':'length', 'message':{'content':'{'}}]}
    post = Mock(side_effect=[requests.Timeout('do not expose'), response]); monkeypatch.setattr(ds.requests, 'post', post)
    for message in ('超时', '完整 JSON'):
        with pytest.raises(ai.ResearchError, match=message):
            ds.completion(('unit-test-key', 'test-model'), 'test')
    assert post.call_count == 2


@pytest.mark.parametrize('long,short', [('TSLL.US', 'TSLQ.US'), ('TSLQ.US', 'TSLL.US')])
def test_tesla_fallback_retains_sourced_partial_answers(monkeypatch, long, short):
    scope = ai.major_events.event_scope('us', long, short)
    assert scope['underlying'] == 'TSLA.US'
    ctx = dict(scope=scope, sources=['Yahoo'], categories=['instrument'], unavailable=[], as_of='2026-10-10',
               events={'E1': dict(category='instrument', symbol='TSLA.US', source='Yahoo', title='Quarterly deliveries',
                                  published_at='2026-10-09', url='https://finance.yahoo.com/news/test', excerpt='Tesla reported higher quarterly deliveries.')})
    monkeypatch.setattr(ai.major_events, 'load_context', Mock(return_value=ctx))
    monkeypatch.setattr(ai, '_longbridge_answer', Mock(side_effect=ai.ResearchError(429, 'quota')))
    monkeypatch.setattr(ds, 'settings', Mock(return_value=('test-key', 'test-model')))
    monkeypatch.setattr(ds, 'collect_evidence', Mock(return_value={}))
    factor = dict(score='65', reason='测试经营证据', source='UE1')
    body = {'long': dict(symbol=long[:-3].lower(), fundamentals=factor, liquidity=factor),
            'short': dict(symbol=short, fundamentals=dict(factor, score=35.0), sentiment=None),
            'events': [dict(id='E1', group='交付', reason='本例经营事实', direction='positive', quote='higher quarterly deliveries')]}
    complete = Mock(return_value=json.dumps(body)); monkeypatch.setattr(ds, 'completion', complete)
    result = ai._research(long, short, 'alice', allow_deepseek=True)
    complete.assert_called_once()
    assert 'UE1' in complete.call_args.args[1]
    assert (result['long']['fundamentals']['score'], result['short']['fundamentals']['score']) == (65, 35)
    assert result['long']['liquidity']['score'] is None and result['short']['sentiment']['score'] is None
    assert result['long']['overall'] is None and result['short']['overall'] is None
    assert result['major_events']['score'] == 75


@pytest.mark.parametrize('body,message', [('not json', '有效 JSON'), ('{}', '缺少 long'),
    ('{"long":{"symbol":"TSLA"}}', '标的不匹配|不匹配'), ('{"long":{"symbol":"TSLQ"},"short":{"symbol":"TSLL"}}', '不匹配'),
    ('{"long":{"symbol":"TSLL"}}', '缺少 short'), ('{"long":{"symbol":"TSLL"},"short":{"symbol":"TSLQ"}}', '未返回任何评分维度')])
def test_deepseek_identifies_unusable_pair(body, message):
    with pytest.raises(ai.ResearchError, match=message):
        ai._parse_answer(dict(status='succeeded', answer=body), 'TSLL.US', 'TSLQ.US', None, 'DeepSeek', {})


@pytest.mark.parametrize('invalid', [True, -1, 101, 49.9, 'unknown'])
def test_bad_subscore_never_becomes_a_number(invalid):
    body = answer('TSLL.US', 'TSLQ.US'); body['long']['liquidity']['score'] = invalid
    body['short']['liquidity']['source'] = 'Q2'
    evidence = {k: dict(symbol=s, factors=['liquidity'], title='test', source='test', date='2026-10-09')
                for k, s in [('Q1','TSLL.US'), ('Q2','TSLQ.US')]}
    result = ai._parse_answer(dict(status='succeeded', answer=json.dumps(body)), 'TSLL.US', 'TSLQ.US', None, 'DeepSeek', evidence)
    assert result['long']['liquidity']['score'] is None and result['short']['liquidity']['score'] == 0


def test_tesla_scope_not_assigned_to_mixed_pairs():
    assert ai.major_events._mentions_symbol('Tesla posts quarterly deliveries', 'TSLA.US')
    assert not ai.major_events._mentions_symbol('News from Teslab', 'TSLA.US')
    assert ai.major_events.event_scope('us','TSLL.US','SOXS.US')['family'] == 'unmapped'
