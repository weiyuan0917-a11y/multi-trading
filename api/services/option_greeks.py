"""Local Black-Scholes Greeks for option quote snapshots."""
from __future__ import annotations

import math
from datetime import date, datetime, time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from api.services.qqq_0dte_quote_store import _db_path, connect


ET = ZoneInfo("America/New_York")
_SQRT_2PI = math.sqrt(2.0 * math.pi)


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _normal_pdf(value: float) -> float:
    return math.exp(-0.5 * value * value) / _SQRT_2PI


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ET)
    return dt


def _as_expiry_datetime(value: Any, expiry_hour_et: int = 16, expiry_minute_et: int = 0) -> datetime | None:
    text = str(value or "").strip()[:10]
    try:
        expiry_day = date.fromisoformat(text)
    except ValueError:
        return None
    return datetime.combine(expiry_day, time(expiry_hour_et, expiry_minute_et), tzinfo=ET)


def _number(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    except (TypeError, ValueError):
        return None


def black_scholes_greeks(
    *,
    spot: Any,
    strike: Any,
    volatility: Any,
    right: Any,
    as_of: Any,
    expiry: Any,
    risk_free_rate: float = 0.04,
    dividend_yield: float = 0.005,
    expiry_hour_et: int = 16,
    expiry_minute_et: int = 0,
) -> dict[str, float] | None:
    """Return delta/gamma/theta/vega for one quote.

    Volatility is a decimal (0.20 = 20%). Theta is per calendar day and Vega
    is per one volatility percentage point, matching common trading displays.
    """
    s = _number(spot)
    k = _number(strike)
    sigma = _number(volatility)
    if not s or not k or not sigma or s <= 0 or k <= 0 or sigma <= 0:
        return None
    now = _as_datetime(as_of)
    exp = _as_expiry_datetime(expiry, expiry_hour_et, expiry_minute_et)
    if now is None or exp is None:
        return None
    now_et = now.astimezone(ET)
    seconds = (exp - now_et).total_seconds()
    t = max(0.0, seconds / (365.0 * 24.0 * 3600.0))
    option_right = str(right or "").strip().upper()[:1]
    if option_right not in {"C", "P"}:
        return None
    r = float(risk_free_rate)
    q = float(dividend_yield)

    # At expiry the continuous Black-Scholes derivatives are singular. Use
    # the contract's terminal directional delta and zero sensitivity terms.
    if t <= 1e-10:
        if s > k:
            delta = 1.0 if option_right == "C" else 0.0
        elif s < k:
            delta = 0.0 if option_right == "C" else -1.0
        else:
            delta = 0.5 if option_right == "C" else -0.5
        return {"delta": delta, "gamma": 0.0, "theta": 0.0, "vega": 0.0}

    sqrt_t = math.sqrt(t)
    d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    nd1 = _normal_pdf(d1)
    discount_q = math.exp(-q * t)
    discount_r = math.exp(-r * t)
    if option_right == "C":
        delta = discount_q * _normal_cdf(d1)
        theta_year = (
            -(s * discount_q * nd1 * sigma) / (2.0 * sqrt_t)
            - r * k * discount_r * _normal_cdf(d2)
            + q * s * discount_q * _normal_cdf(d1)
        )
    else:
        delta = discount_q * (_normal_cdf(d1) - 1.0)
        theta_year = (
            -(s * discount_q * nd1 * sigma) / (2.0 * sqrt_t)
            + r * k * discount_r * _normal_cdf(-d2)
            - q * s * discount_q * _normal_cdf(-d1)
        )
    gamma = discount_q * nd1 / (s * sigma * sqrt_t)
    vega_per_one = s * discount_q * nd1 * sqrt_t
    return {
        "delta": float(delta),
        "gamma": float(gamma),
        "theta": float(theta_year / 365.0),
        "vega": float(vega_per_one / 100.0),
    }


def backfill_quote_greeks(
    db_path: str | None = None,
    *,
    risk_free_rate: float = 0.04,
    dividend_yield: float = 0.005,
    expiry_hour_et: int = 16,
    expiry_minute_et: int = 0,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Calculate and persist missing Greeks for option quote snapshots."""
    resolved = _db_path(db_path)
    if not Path(resolved).exists():
        return {"ok": False, "db_path": resolved, "updated": 0, "skipped": 0, "reason": "database_not_found"}
    updated = 0
    skipped = 0
    with connect(resolved) as conn:
        where = "1=1" if overwrite else "(delta IS NULL OR gamma IS NULL OR theta IS NULL OR vega IS NULL)"
        rows = conn.execute(
            f"SELECT id, underlying_price, strike, iv, right, ts_et, expiry FROM option_quote_snapshots WHERE {where}"
        ).fetchall()
        for row in rows:
            greeks = black_scholes_greeks(
                spot=row["underlying_price"],
                strike=row["strike"],
                volatility=row["iv"],
                right=row["right"],
                as_of=row["ts_et"],
                expiry=row["expiry"],
                risk_free_rate=risk_free_rate,
                dividend_yield=dividend_yield,
                expiry_hour_et=expiry_hour_et,
                expiry_minute_et=expiry_minute_et,
            )
            if greeks is None:
                skipped += 1
                continue
            conn.execute(
                "UPDATE option_quote_snapshots SET delta=?, gamma=?, theta=?, vega=? WHERE id=?",
                (greeks["delta"], greeks["gamma"], greeks["theta"], greeks["vega"], row["id"]),
            )
            updated += 1
        conn.commit()
    return {
        "ok": True,
        "db_path": resolved,
        "updated": updated,
        "skipped": skipped,
        "risk_free_rate": risk_free_rate,
        "dividend_yield": dividend_yield,
        "theta_unit": "per_calendar_day",
        "vega_unit": "per_volatility_point",
    }
