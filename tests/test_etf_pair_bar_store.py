from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from api.etf_pair_bar_store import PairBarStore
from mcp_server.backtest_engine import Bar


NOW = datetime(2026, 11, 23, 12, 2, tzinfo=timezone.utc)


def bar(ts, price=10):
    return Bar(ts, price, price, price, price, 100)


def test_restart_overlap_gap_and_live_candle(tmp_path):
    start = (NOW - timedelta(days=120)).replace(tzinfo=None)
    last = NOW.replace(minute=0, tzinfo=None)
    prior = last - timedelta(minutes=5)
    fetch = Mock(return_value=[bar(start), bar(prior), bar(last)])
    def read(days, now):
        return PairBarStore(tmp_path, lambda: 'owner').load('owner', 'SOXL.US', days, '5m', fetch, now=now)
    assert len(read(120, NOW)) == 3
    fetch.assert_called_once_with(120)
    # A new store instance sees disk; an unpublished candle disappears on the next read.
    fetch.return_value = [bar(prior)]
    assert read(120, NOW) == [bar(start), bar(prior)]
    fetch.assert_called_with(1)
    fetch.return_value = [bar(prior), bar(last, 12)]
    assert read(120, NOW + timedelta(minutes=5))[-1] == bar(last, 12)
    new = last + timedelta(days=4)
    fetch.return_value = [bar(last, 12), bar(new)]
    assert read(2, NOW + timedelta(days=4, minutes=6)) == [bar(new)]
    fetch.assert_called_with(5)
    fetch.return_value = [bar(new), bar(new)]
    assert read(120, NOW + timedelta(days=4, minutes=6)) == [bar(prior), bar(last, 12), bar(new)]
    fetch.assert_called_with(1)


def test_failed_tail_does_not_replace_history_and_revisions_rebuild(tmp_path):
    store = PairBarStore(tmp_path, lambda: 'a')
    last = NOW.replace(tzinfo=None) - timedelta(minutes=10)
    first = last - timedelta(days=20)
    fetch = Mock(return_value=[bar(first), bar(last)])
    def read():
        return store.load('a', 'SOXS.US', 20, '5m', fetch, now=NOW)
    read()
    fetch.return_value = []
    assert read() == []
    fetch.side_effect = RuntimeError('feed unavailable')
    with pytest.raises(RuntimeError):
        read()
    fetch.side_effect = None
    fetch.return_value = [bar(last)]
    assert read() == [bar(first), bar(last)]
    fetch.side_effect = [[bar(last, 5)], [bar(first, 5), bar(last, 5)]]
    assert read() == [bar(first, 5), bar(last, 5)]
    assert [call.args[0] for call in fetch.call_args_list[-2:]] == [1, 20]


def test_window_expansion_and_series_isolation(tmp_path):
    store = PairBarStore(tmp_path, lambda: 'a')
    last = NOW.replace(tzinfo=None) - timedelta(minutes=20)
    fetch = Mock(return_value=[bar(last)])
    store.load('a', 'SOXL.US', 1, '5m', fetch, now=NOW)
    fetch.return_value = [bar(last - timedelta(days=120)), bar(last)]
    store.load('a', 'SOXL.US', 120, '5m', fetch, now=NOW)
    fetch.assert_called_with(120)
    for source, symbol, period in [('b', 'SOXL.US', '5m'), ('a', 'SOXS.US', '5m'), ('a', 'SOXL.US', '1h')]:
        store.load(source, symbol, 60, period, fetch, now=NOW)
        fetch.assert_called_with(60)


def test_pair_scan_reopens_store_and_shares_tail_with_live_entry(tmp_path, monkeypatch):
    from threading import RLock
    from types import SimpleNamespace
    from api.auto_trader import AutoTraderService
    from api.engine.pipeline import StrategyPipeline
    from api.etf_pair_history_score import PairHistoryScores

    from api import etf_pair_history_score
    monkeypatch.setattr(etf_pair_history_score, '_utc_now', lambda: NOW)
    load = PairBarStore.load
    monkeypatch.setattr(PairBarStore, 'load', lambda self, *args: load(self, *args, now=NOW))
    now = NOW.replace(tzinfo=None)
    anchor = now - timedelta(minutes=10)
    old = now - timedelta(days=119)
    def service():
        svc = object.__new__(AutoTraderService)
        svc._lock = RLock()
        svc._account_context_provider = lambda: dict(owner_id='test', broker_provider='longbridge', account_id='sim')
        svc._config = {}
        svc._scan_bars_cache = {}
        svc._pair_bar_store = PairBarStore(tmp_path, lambda: 'test')
        svc._pair_history_scores = PairHistoryScores()
        svc._fetch_bars = Mock(side_effect=lambda sym, days, kline: ([bar(old)] if days == 120 else []) + [bar(anchor), bar(now)])
        svc._backtest_strategy_specs = Mock(return_value=[dict(strategy='macd', composite_score=1)])
        def enter(ctx, fetch):
            assert fetch(ctx.symbol, ctx.bars_days, ctx.kline) == [bar(anchor), bar(now)]
            return SimpleNamespace(should_enter=False, metadata={})
        pipeline = StrategyPipeline(None, SimpleNamespace(evaluate=enter), [], None, [])
        svc._entry_pipeline_for_symbol = lambda *args: (pipeline, {})
        return svc
    for window in (120, 1):
        svc = service()
        cfg = dict(strategies=['macd'], backtest_days=120, signal_bars_days=90, kline='5m')
        assert svc._pair_leg_signal('SOXL.US', cfg)[-1] is None
        svc._fetch_bars.assert_called_once_with('SOXL.US', window, '5m')
        assert svc._backtest_strategy_specs.call_args.args[-1] == [bar(old), bar(anchor)]
