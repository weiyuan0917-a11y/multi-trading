from datetime import datetime, timedelta, timezone
from threading import RLock
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from api import auto_trader, etf_pair_history_score as history
from mcp_server.backtest_engine import Bar


START = datetime(2026, 11, 23, 14, 30, tzinfo=timezone.utc)


def bar(minute):
    return Bar(START + timedelta(minutes=minute), 10, 11, 9, 10, 100)


def test_live_entry_rechecked_while_history_is_reused(monkeypatch):
    now = START + timedelta(minutes=7)
    monkeypatch.setattr(history, '_utc_now', lambda: now)
    service = object.__new__(auto_trader.AutoTraderService)
    service._lock = RLock()
    service._account_context_provider = lambda: dict(owner_id='test', broker_provider='longbridge', account_id='sim')
    service._config = {}
    service._pair_history_scores = history.PairHistoryScores()
    service._fetch_bars_for_scan = Mock(return_value=[bar(0), bar(5)])
    service._backtest_strategy_specs = Mock(side_effect=lambda *a: [dict(strategy='macd', composite_score=0)])
    entry = Mock(side_effect=lambda ctx: SimpleNamespace(should_enter=entry.call_count == 2, metadata={}))
    service._entry_pipeline_for_symbol = lambda *a: (SimpleNamespace(evaluate_entry=entry), {})
    cfg = dict(strategies=['macd'], backtest_days=120, signal_bars_days=2, kline='5m')

    def scan(symbol='SOXL.US'):
        row, score, _, error = service._pair_leg_signal(symbol, cfg)
        assert error is None
        return row['pair_score_detail'], score

    first, first_score = scan()
    assert not first['history_reused'] and first_score == 0.5
    assert first['history_bar_closed_at'] == (START + timedelta(minutes=5)).isoformat()
    assert service._backtest_strategy_specs.call_args.args[-1] == [bar(0)]
    second, second_score = scan()
    assert second['history_reused'] and second_score == 0.75
    service._fetch_bars_for_scan.assert_called_once_with('SOXL.US', 120, '5m')
    assert entry.call_count == 2

    now = START + timedelta(minutes=10)
    third, _ = scan()
    assert not third['history_reused']
    assert third['history_bar_closed_at'] == now.isoformat()
    assert service._backtest_strategy_specs.call_args.args[-1] == [bar(0), bar(5)]
    cfg['strategy_params_map'] = {'macd': {'fast': 7}}
    assert not scan()[0]['history_reused']
    assert not scan('SOXS.US')[0]['history_reused']
    service._config['cost_model'] = {'commission_bps': 11}
    assert not scan()[0]['history_reused']
    cfg['backtest_days'] = 60
    assert not scan()[0]['history_reused']
    assert scan()[0]['history_reused']
    assert service._backtest_strategy_specs.call_count == 6


def test_delayed_bar_and_failed_fetch_then_recovery(monkeypatch):
    now = START + timedelta(minutes=7)
    monkeypatch.setattr(history, '_utc_now', lambda: now)
    cache = history.PairHistoryScores()
    fetch = Mock(return_value=[bar(0)])
    rank = Mock(side_effect=lambda bars: [{'strategy': 'macd'}])
    score = lambda: cache.score('leg', 120, fetch, rank)
    assert not score()[0]['history_reused']
    now += timedelta(minutes=5)
    assert score()[0]['history_reused']
    assert fetch.call_args_list == [call(120), call(1)]
    fetch.side_effect = OSError('feed offline')
    with pytest.raises(OSError):
        score()
    fetch.side_effect = None
    fetch.return_value = []
    assert score() == []
    fetch.return_value = [bar(0), bar(5), bar(10)]
    assert not score()[0]['history_reused']
    assert rank.call_count == 2
    assert rank.call_args.args[0] == [bar(0), bar(5)]


def test_partial_strategy_errors_are_retried_and_slow_fetch_excludes_open_bar(monkeypatch):
    now = START + timedelta(minutes=9, seconds=59)
    monkeypatch.setattr(history, '_utc_now', lambda: now)
    def fetch(days):
        nonlocal now
        now += timedelta(seconds=2)
        return [bar(0), bar(5)]
    rank = Mock(side_effect=[[{'strategy': 'a'}, {'error': 'temporary'}], [{'strategy': 'a'}]])
    cache = history.PairHistoryScores()
    assert cache.score('leg', 120, fetch, rank)[1]['error'] == 'temporary'
    assert rank.call_args.args[0] == [bar(0)]
    assert not cache.score('leg', 120, fetch, rank)[0]['history_reused']
    assert rank.call_args.args[0] == [bar(0), bar(5)]
    assert cache.score('leg', 120, fetch, rank)[0]['history_reused']
