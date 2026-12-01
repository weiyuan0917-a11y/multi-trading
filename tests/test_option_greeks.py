from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from api.services.option_greeks import backfill_quote_greeks, black_scholes_greeks
from api.services.qqq_0dte_quote_store import insert_quote_snapshots


ET = ZoneInfo("America/New_York")


def test_black_scholes_greeks_returns_directional_values() -> None:
    common = {
        "spot": 500,
        "strike": 500,
        "volatility": 0.20,
        "as_of": datetime(2026, 5, 28, 12, 0, tzinfo=ET),
        "expiry": "2026-05-28",
        "risk_free_rate": 0.04,
        "dividend_yield": 0.005,
    }
    call = black_scholes_greeks(right="C", **common)
    put = black_scholes_greeks(right="P", **common)
    assert call is not None and put is not None
    assert 0.0 < call["delta"] < 1.0
    assert -1.0 < put["delta"] < 0.0
    assert call["gamma"] > 0.0
    assert call["theta"] < 0.0
    assert call["vega"] > 0.0


def test_black_scholes_greeks_handles_expiry_boundary() -> None:
    result = black_scholes_greeks(
        spot=510,
        strike=500,
        volatility=0.2,
        right="C",
        as_of=datetime(2026, 5, 28, 16, 0, tzinfo=ET),
        expiry="2026-05-28",
    )
    assert result == {"delta": 1.0, "gamma": 0.0, "theta": 0.0, "vega": 0.0}


def test_backfill_quote_greeks_updates_missing_snapshot_fields(tmp_path) -> None:
    db = tmp_path / "greeks.sqlite3"
    insert_quote_snapshots(
        [
            {
                "ts_utc": "2026-05-28T16:00:00+00:00",
                "ts_et": "2026-05-28T12:00:00-04:00",
                "minute_et": "2026-05-28T12:00:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500,
                "option_symbol": "QQQ260528C00500000.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500,
                "iv": 0.2,
            }
        ],
        str(db),
    )
    result = backfill_quote_greeks(str(db))
    assert result["updated"] == 1
    assert result["skipped"] == 0
