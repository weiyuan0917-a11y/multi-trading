from datetime import date

from api.auto_trader_research import _STRATEGY_EVAL_METRICS_VERSION, _strategy_eval_cache_key
from mcp_server.backtest_engine import daily_equity_returns


def test_daily_equity_returns_uses_one_close_per_trading_day():
    returns = daily_equity_returns(
        {
            date(2026, 8, 10): 101_000.0,
            date(2026, 8, 11): 103_020.0,
        },
        initial_capital=100_000.0,
    )

    assert returns == [0.01, 0.02]


def test_strategy_eval_cache_key_changes_for_daily_equity_sharpe():
    key = _strategy_eval_cache_key(
        market="us",
        symbol="AAPL.US",
        strategy="ma_cross",
        params_sig="fast=10",
        kline="1h",
        backtest_days=120,
        commission_bps=3.0,
        slippage_bps=5.0,
        bars_sig="840:2026-01-01:2026-05-01",
    )

    assert key.endswith(f"|{_STRATEGY_EVAL_METRICS_VERSION}")
