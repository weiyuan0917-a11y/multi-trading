from datetime import datetime, timezone

import api.engine.rules_entry as rules_entry
from api.engine.rules_entry import BreakoutRule
from api.engine.types import ScanContext
from mcp_server.backtest_engine import Bar


def _bar(stamp: str, close: float, volume: float) -> Bar:
    return Bar(
        date=datetime.fromisoformat(stamp),
        open=99.0,
        high=100.0,
        low=98.0,
        close=close,
        volume=volume,
    )


def test_us_intraday_entry_ignores_extended_hours_tail_bar(monkeypatch):
    monkeypatch.setattr(rules_entry, "_US_EASTERN", timezone.utc)
    bars = []
    for day in ("2026-08-13", "2026-08-14"):
        for hour in (9, 10, 11, 12, 13, 14, 15):
            bars.append(_bar(f"{day}T{hour:02d}:30:00", 99.0, 100.0))
    bars[-1] = _bar("2026-08-14T15:30:00", 101.0, 130.0)
    bars.append(_bar("2026-08-14T16:00:00", 99.0, 1.0))
    ctx = ScanContext(
        symbol="AAPL.US",
        strategy_name="unit",
        bars_days=30,
        kline="1h",
        relaxed_mode=True,
    )

    decision = BreakoutRule(lookback_bars=10, min_volume_ratio=1.2).evaluate(ctx, lambda *_args: bars)

    assert decision.should_enter is True
    assert decision.reason == "breakout_confirmed"
    assert decision.metadata["excluded_extended_bars"] == 1
    assert decision.metadata["raw_bar_count"] == 15
    assert decision.metadata["entry_bar_count"] == 14
