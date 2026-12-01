from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from api.services import pair_major_events as events

NOW = datetime(2026, 11, 22, tzinfo=timezone.utc)
SCOPE = events.event_scope('us', 'SOXL.US', 'SOXS.US')
EXCERPT = 'Export licences for advanced chips are now required.'


def story(key, category):
    return dict(category=category, source='Test official feed', title='A policy announcement',
                url='https://example.test/'+key, published_at=NOW.isoformat(), excerpt=EXCERPT)


def make_context(*categories):
    return dict(events={str(i): story(str(i), cat) for i, cat in enumerate(categories)},
                as_of=NOW.isoformat(), unavailable=[], scope=SCOPE, categories=list(dict.fromkeys(f[0] for f in events.FEEDS)), sources=[])


def judgement(key, d='negative', **kw):
    return dict(dict(id=str(key), direction=d, group=str(key), reason='样例：出口许可影响出货。', quote=EXCERPT), **kw)


def test_source_dates_domains_dedupe_and_missing_sources(monkeypatch):
    def sample(url, source, **_):
        if source == events.FEEDS[-1][1]: raise TimeoutError()
        if source != events.FEEDS[0][1]: return []
        base = 'https://' + urlsplit(url).netloc + '/release/'
        def row(name, offset, link):
            return SimpleNamespace(title=name, summary='release', published_at=(NOW+timedelta(days=offset)).isoformat(), url=link)
        return [row('dated', -7, base+'1'), row('same URL', -7, base+'1?rss=1'), row('dated', -7, base+'2'),
                row('future', 1, base+'3'), row('stale', -8, base+'4'), row('external', -1,'https://other.test/x')]
    monkeypatch.setattr(events, '_fetch_rss', sample)
    out = events.load_context(NOW, SCOPE)
    assert list(out['events']) == ['E1'] and out['events']['E1']['title'] == 'dated'
    assert events.FEEDS[-1][1] in out['unavailable']


@pytest.mark.parametrize('assessments', [None, {}, [], [judgement(9)], [judgement(0, 'watch')],
                                        [judgement(0, quote='untraceable words')], [judgement(0, quote='A policy announcement')]])
def test_missing_unverified_and_observation_are_not_neutral(assessments):
    out = events.summarize(make_context('fed'), assessments)
    assert out['score'] is None and not out['scored_categories']
    assert out['evidence_state'] == 'none'
    assert all(c['vote'] is None for c in out['channels'].values())
    assert out['channels']['fed']['watch'] == len(out['events'])
    assert all(row['direction']=='watch' for row in out['events'])


def test_repeats_conflict_and_category_weight():
    ctx = make_context('policy', 'policy', 'fed', 'company', 'conflict')
    first = judgement(0)
    out = events.summarize(ctx, [first, first, judgement(1, 'positive'), judgement(2, 'positive'),
                                 judgement(3, group='0'), judgement(4, 'watch')])
    assert out['score'] == 62.5 and out['scored_categories'] == 2 and len(out['events']) == 4
    assert events.summarize(ctx, [first, judgement(1, 'positive')])['score'] == 50
    assert events.summarize(ctx, [first])['score'] == 25
    assert out['evidence_state'] == 'mixed'
    assert out['channels']['policy'] == dict(positive=1, negative=1, watch=0, vote=0)
    assert out['channels']['company'] == dict(positive=0, negative=0, watch=0, vote=None)
    assert out['channels']['conflict'] == dict(positive=0, negative=0, watch=1, vote=None)


@pytest.mark.parametrize(('direction', 'score'), [('positive', 75), ('negative', 25)])
def test_equal_scores_distinguish_breadth_not_headline_count(direction, score):
    cats = ('company', 'company', 'policy', 'fed', 'conflict')
    ctx = make_context(*cats)
    for n, state in ((1, 'single'), (2, 'single'), (3, 'aligned'), (5, 'aligned')):
        out = events.summarize(ctx, [judgement(i, direction) for i in range(n)])
        assert (out['score'], out['evidence_state'], out['scored_categories']) == (score, state, len(set(cats[:n])))


@pytest.mark.parametrize('other', ['company', 'fed'])
def test_conflict_in_or_between_categories_is_not_missing(other):
    out = events.summarize(make_context('company', other), [judgement(0), judgement(1, 'positive')])
    assert (out['score'], out['evidence_state']) == (50, 'mixed')
    assert out['channels']['company']['vote'] == (0 if other == 'company' else -1)


@pytest.mark.parametrize('market,a,b,family', [
    ('us', 'SOXS.US', 'SOXL.US', 'semiconductor'), ('us', 'TQQQ.US', 'SQQQ.US', 'nasdaq100'),
    ('us', 'SH.US', 'SPY.US', 'sp500'), ('us', 'DIA.US', 'DOG.US', 'dow30'),
    ('us', 'TQQQ.US', 'SH.US', 'unmapped'), ('us','QQQ.US','TQQQ.US','unmapped'),
    ('hk','7500.HK','7200.HK','unmapped'), ('cn','510300.SH','510500.SH','unmapped')])
def test_pair_scope_is_market_and_both_legs_specific(market, a, b, family):
    scope = events.event_scope(market, a, b)
    assert scope['family'] == family and scope['pair'] == [a, b]


def test_nasdaq_sources_include_tracker_not_chip_ir_and_filter_unrelated(monkeypatch):
    called = []
    def tagged_news(symbol, **kw):
        called.append(symbol)
        def item(name, suffix):
            return SimpleNamespace(title=name, summary='Market update', published_at=NOW.isoformat(), url='https://finance.yahoo.com/news/'+suffix)
        return [item('QQQ announces changes','1'), item('QQQX only story','2'), item('Unrelated stocks','3')]
    monkeypatch.setattr(events, '_fetch_rss', lambda *a, **kw: [])
    monkeypatch.setattr(events, '_fetch_yahoo_symbol_news', tagged_news)
    scope = events.event_scope('us','TQQQ.US','SQQQ.US')
    ctx = events.load_context(NOW, scope)
    assert set(called) == {'QQQ.US','TQQQ.US','SQQQ.US'} and not any('NVIDIA' in src for src in ctx['sources'])
    assert [s['symbol'] for s in ctx['events'].values()] == ['QQQ.US']
    prompt = events.prompt_for(ctx)
    assert '纳斯达克100' in prompt and '半导体指数' not in prompt and 'QQQX only story' not in prompt


def test_unmapped_never_uses_macro_or_awards_common_score(monkeypatch):
    def no_macro(*a, **kw): pytest.fail('unmapped pair must not use macro or semiconductor feeds')
    monkeypatch.setattr(events, '_fetch_rss', no_macro)
    def tagged_news(symbol, **kw):
        return [SimpleNamespace(title=f'Update for {symbol}', summary='Changes take effect next week.', published_at=NOW.isoformat(), url='https://finance.yahoo.com/news/'+symbol)]
    monkeypatch.setattr(events, '_fetch_yahoo_symbol_news', tagged_news)
    ctx = events.load_context(NOW, events.event_scope('hk', '7500.HK', '7200.HK'))
    panel = events.summarize(ctx, [judgement('E1', 'positive', quote='Changes take effect next week.')])
    assert panel['score'] is None and panel['scored_categories'] == 0
    assert panel['events'][0]['direction'] == 'watch' and panel['events'][0]['symbol'] == '7500.HK'
