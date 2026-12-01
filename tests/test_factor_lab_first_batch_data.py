from __future__ import annotations

from datetime import datetime, timedelta, timezone

from api.factor_lab import _bars_to_frame
from api.factor_lab_market_data import FactorLabIndexStore


def _bar(day: int) -> dict[str, float | datetime]:
    close = 100.0 + day
    return {
        "date": datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day),
        "open": close - 0.5,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close,
        "volume": 1_000.0 + day,
    }


def test_daily_bar_frame_keeps_range_fields_and_derives_turnover() -> None:
    frame = _bars_to_frame([_bar(0)])

    assert list(frame.columns) == ["open", "high", "low", "close", "volume", "turnover"]
    assert frame.iloc[0]["high"] == 101.0
    assert frame.iloc[0]["low"] == 99.0
    assert frame.iloc[0]["turnover"] == 100_000.0


def test_index_snapshot_is_owner_local_and_preserves_daily_fields(tmp_path) -> None:
    store = FactorLabIndexStore(tmp_path)
    saved = store.save(market="us", bars_by_symbol={"SPY.US": [_bar(0), _bar(1)]})

    assert saved["symbols"] == ["SPY.US"]
    assert saved["field_coverage"]["SPY.US"]["fields"] == ["open", "high", "low", "close", "volume", "turnover"]
    assert store.latest("us")["snapshot_id"] == saved["snapshot_id"]
