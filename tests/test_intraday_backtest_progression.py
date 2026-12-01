from datetime import datetime, timedelta
from math import sin

import pytest

from mcp_server.backtest_engine import Bar, BacktestEngine
from mcp_server.strategies import _adx, get_strategy


def series(size):
    bars = []
    for i in range(size):
        close = 100 + 7 * sin(i / 6) + 2 * sin(i / 3)
        bars.append(Bar(datetime(2026, 1, 1) + timedelta(minutes=5*i), close, close+1, close-1, close, 1000))
    return bars


@pytest.mark.parametrize('name,params', [('macd', {}), ('macd', {'fast': 7, 'slow': 18, 'signal': 4}),
                                          ('supertrend', {}), ('supertrend', {'period': 6, 'multiplier': 1.5})])
def test_prepared_signals_match_prefix_replay(name, params):
    bars = series(300)
    strategy = get_strategy(name, params)
    prepared = strategy.prepare_backtest(bars)
    for length in range(1, len(bars) + 1):
        prefix = bars[:length]
        for position in (0, 30):
            assert prepared(prefix, position) == strategy(prefix, position)
    fast = BacktestEngine(bars, 'TEST.US', name, strategy).run()
    reference = BacktestEngine(bars, 'TEST.US', name, lambda prefix, pos: strategy(prefix, pos)).run()
    assert fast.total_trades > 0
    assert fast == reference


def test_adx_window_matches_full_history():
    bars = series(200)
    for n in (1, 7, 14, 28):
        for i in range(1, len(bars)):
            assert _adx(bars[:i], n) == _adx(bars[max(0, i-2*n-2):i], n)
