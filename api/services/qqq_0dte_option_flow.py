from __future__ import annotations

import os
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from api.services.qqq_0dte_quote_store import DEFAULT_DB_PATH, connect


_ET = ZoneInfo("America/New_York")


def _number(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        parsed = float(value)
        return parsed if parsed == parsed else None
    except Exception:
        return None


def _minute(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or ""))
    except Exception:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=_ET)
    return parsed.astimezone(_ET)


def _right(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"c", "call"}:
        return "call"
    if normalized in {"p", "put"}:
        return "put"
    return ""


def _rounded(value: float | None, digits: int = 6) -> float | None:
    return None if value is None else round(float(value), digits)


def compute_option_flow_metrics(
    *,
    underlying: str,
    expiry: str,
    as_of: datetime,
    db_path: str | None = None,
    lookback_minutes: int = 5,
    max_age_seconds: float = 180.0,
    min_contracts: int = 4,
) -> dict[str, Any]:
    """Build conservative 0DTE flow proxies from cumulative minute volumes.

    Each contract needs observations spanning both the current and preceding
    lookback windows. Contracts with stale quotes or a volume reset are ignored.
    """
    as_of_et = as_of.replace(tzinfo=_ET) if as_of.tzinfo is None else as_of.astimezone(_ET)
    window_minutes = max(2, int(lookback_minutes))
    oldest = as_of_et - timedelta(minutes=window_minutes * 2)
    split = as_of_et - timedelta(minutes=window_minutes)
    db = os.path.abspath(db_path or DEFAULT_DB_PATH)
    base: dict[str, Any] = {
        "available": False,
        "reason": "unavailable",
        "underlying": str(underlying or "").strip().upper(),
        "expiry": str(expiry or ""),
        "as_of_et": as_of_et.isoformat(),
        "lookback_minutes": window_minutes,
        "db_path": db,
    }
    if not os.path.exists(db):
        return {**base, "reason": "db_missing"}

    try:
        with closing(connect(db)) as conn:
            rows = conn.execute(
                """
                SELECT minute_et, option_symbol, right, strike, volume,
                       mid_close, last_close, bid_close, ask_close, stale
                FROM option_minute_bars
                WHERE substr(minute_et, 1, 10) = ?
                  AND UPPER(underlying) = ?
                  AND expiry = ?
                ORDER BY option_symbol ASC, minute_et ASC
                """,
                (as_of_et.date().isoformat(), base["underlying"], base["expiry"]),
            ).fetchall()
            # Quote snapshots can be a few seconds after the bar timestamp;
            # allow one minute of clock skew, then enforce freshness below.
            as_of_utc = (as_of_et.astimezone(timezone.utc) + timedelta(seconds=60)).isoformat()
            greek_rows = conn.execute(
                """
                SELECT option_symbol, ts_et, underlying_price, open_interest, delta, gamma, theta, vega
                FROM option_quote_snapshots
                WHERE UPPER(underlying) = ? AND expiry = ? AND ts_utc <= ?
                ORDER BY option_symbol ASC, ts_utc DESC
                """,
                (base["underlying"], base["expiry"], as_of_utc),
            ).fetchall()
    except Exception as exc:
        return {**base, "reason": "db_error", "error": str(exc)}

    latest_greeks: dict[str, dict[str, float | None]] = {}
    for raw_greek in greek_rows:
        symbol = str(raw_greek["option_symbol"] or "").strip().upper()
        if not symbol or symbol in latest_greeks:
            continue
        greek_minute = _minute(raw_greek["ts_et"])
        greek_age = (as_of_et - greek_minute).total_seconds() if greek_minute is not None else None
        if greek_age is None or greek_age < -60.0 or greek_age > max(0.0, float(max_age_seconds)):
            continue
        latest_greeks[symbol] = {
            "underlying_price": _number(raw_greek["underlying_price"]),
            "open_interest": _number(raw_greek["open_interest"]),
            "delta": _number(raw_greek["delta"]),
            "gamma": _number(raw_greek["gamma"]),
            "theta": _number(raw_greek["theta"]),
            "vega": _number(raw_greek["vega"]),
        }

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in rows:
        row = dict(raw)
        minute = _minute(row.get("minute_et"))
        if minute is None or minute < oldest or minute > as_of_et:
            continue
        right = _right(row.get("right"))
        volume = _number(row.get("volume"))
        if not right or volume is None or volume < 0 or bool(row.get("stale")):
            continue
        row["_minute"] = minute
        row["_right"] = right
        row["_volume"] = volume
        grouped[str(row.get("option_symbol") or "")].append(row)

    if not grouped:
        return {**base, "reason": "no_window_rows", "contracts_observed": 0}

    newest = max(row["_minute"] for series in grouped.values() for row in series)
    latest_age = max(0.0, (as_of_et - newest).total_seconds())
    if latest_age > max(0.0, float(max_age_seconds)):
        return {
            **base,
            "reason": "stale",
            "contracts_observed": len(grouped),
            "latest_minute_et": newest.isoformat(),
            "latest_age_seconds": round(latest_age, 3),
        }

    current_by_right = {"call": 0.0, "put": 0.0}
    previous_by_right = {"call": 0.0, "put": 0.0}
    premium_by_right = {"call": 0.0, "put": 0.0}
    strike_volume: dict[tuple[str, float], float] = defaultdict(float)
    contracts_used = 0
    reset_contracts = 0
    greeks_contracts = 0
    delta_flow_signed = 0.0
    delta_flow_abs = 0.0
    gamma_flow_call = 0.0
    gamma_flow_put = 0.0
    gamma_exposure_call = 0.0
    gamma_exposure_put = 0.0
    tolerance = timedelta(minutes=2)

    for series in grouped.values():
        series.sort(key=lambda row: row["_minute"])
        if len(series) < 3 or newest - series[-1]["_minute"] > tolerance:
            continue
        volumes = [float(row["_volume"]) for row in series]
        if any(cur < prev for prev, cur in zip(volumes, volumes[1:])):
            reset_contracts += 1
            continue
        before_split = [row for row in series if row["_minute"] <= split]
        after_split = [row for row in series if row["_minute"] >= split]
        if not before_split or not after_split:
            continue
        first = series[0]
        middle = before_split[-1]
        last = series[-1]
        if first["_minute"] > oldest + tolerance or abs(middle["_minute"] - split) > tolerance:
            continue
        current_delta = max(0.0, float(last["_volume"]) - float(middle["_volume"]))
        previous_delta = max(0.0, float(middle["_volume"]) - float(first["_volume"]))
        right = str(last["_right"])
        strike = float(_number(last.get("strike")) or 0.0)
        greek = latest_greeks.get(str(last.get("option_symbol") or "").strip().upper())
        if greek and all(greek.get(key) is not None for key in ("delta", "gamma", "theta", "vega")):
            greeks_contracts += 1
            delta_contribution = current_delta * float(greek["delta"] or 0.0)
            delta_flow_signed += delta_contribution
            delta_flow_abs += abs(delta_contribution)
            gamma_contribution = current_delta * float(greek["gamma"] or 0.0)
            if right == "call":
                gamma_flow_call += gamma_contribution
            else:
                gamma_flow_put += gamma_contribution
            spot = float(greek.get("underlying_price") or 0.0)
            open_interest = max(0.0, float(greek.get("open_interest") or 0.0))
            if spot > 0:
                # GEX is expressed per 1% underlying move, with put gamma
                # carrying the opposite sign to call gamma.
                exposure = float(greek["gamma"] or 0.0) * open_interest * 100.0 * spot * spot * 0.01
                if right == "call":
                    gamma_exposure_call += exposure
                else:
                    gamma_exposure_put += exposure
        price = _number(last.get("mid_close"))
        if price is None or price <= 0:
            price = _number(last.get("last_close"))
        if price is None or price <= 0:
            bid = _number(last.get("bid_close"))
            ask = _number(last.get("ask_close"))
            if bid is not None and ask is not None and bid > 0 and ask > 0:
                price = (bid + ask) / 2.0
        current_by_right[right] += current_delta
        previous_by_right[right] += previous_delta
        premium_by_right[right] += current_delta * max(0.0, float(price or 0.0)) * 100.0
        strike_volume[(right, strike)] += current_delta
        contracts_used += 1

    total_current = current_by_right["call"] + current_by_right["put"]
    total_previous = previous_by_right["call"] + previous_by_right["put"]
    call_premium = premium_by_right["call"]
    put_premium = premium_by_right["put"]
    total_premium = call_premium + put_premium
    direction_score = (call_premium - put_premium) / total_premium if total_premium > 0 else 0.0
    top_key, top_delta = (max(strike_volume.items(), key=lambda item: item[1]) if strike_volume else (("", 0.0), 0.0))

    def ratio(current: float, previous: float) -> float | None:
        return current / previous if previous > 0 else None

    call_put_ratio = call_premium / put_premium if put_premium > 0 else None
    side_max = max(call_premium, put_premium)
    two_sided_balance = min(call_premium, put_premium) / side_max if side_max > 0 else 0.0
    gamma_flow_total = gamma_flow_call + gamma_flow_put
    gamma_exposure_total = gamma_exposure_call + gamma_exposure_put
    delta_flow_score = delta_flow_signed / delta_flow_abs if delta_flow_abs > 0 else 0.0
    gamma_flow_score = (gamma_flow_call - gamma_flow_put) / gamma_flow_total if gamma_flow_total > 0 else 0.0
    gamma_exposure_score = (
        (gamma_exposure_call - gamma_exposure_put) / gamma_exposure_total if gamma_exposure_total > 0 else 0.0
    )
    result = {
        **base,
        "reason": "ok" if contracts_used >= max(1, int(min_contracts)) else "insufficient_contracts",
        "contracts_observed": len(grouped),
        "contracts_used": contracts_used,
        "reset_contracts": reset_contracts,
        "latest_minute_et": newest.isoformat(),
        "latest_age_seconds": round(latest_age, 3),
        "call_volume_delta": _rounded(current_by_right["call"], 3),
        "put_volume_delta": _rounded(current_by_right["put"], 3),
        "total_volume_delta": _rounded(total_current, 3),
        "previous_total_volume_delta": _rounded(total_previous, 3),
        "call_premium_flow": _rounded(call_premium, 2),
        "put_premium_flow": _rounded(put_premium, 2),
        "call_put_premium_ratio": _rounded(call_put_ratio, 4),
        "direction_score": _rounded(direction_score, 4),
        "two_sided_balance": _rounded(two_sided_balance, 4),
        "volume_velocity_per_minute": _rounded(total_current / window_minutes, 4),
        "previous_velocity_per_minute": _rounded(total_previous / window_minutes, 4),
        "volume_velocity_ratio": _rounded(ratio(total_current, total_previous), 4),
        "call_velocity_ratio": _rounded(ratio(current_by_right["call"], previous_by_right["call"]), 4),
        "put_velocity_ratio": _rounded(ratio(current_by_right["put"], previous_by_right["put"]), 4),
        "top_strike_right": top_key[0] or None,
        "top_strike": _rounded(top_key[1], 4) if top_key[0] else None,
        "top_strike_volume_delta": _rounded(top_delta, 3),
        "top_strike_share": _rounded(top_delta / total_current, 4) if total_current > 0 else 0.0,
        "greeks_contracts": greeks_contracts,
        "greeks_coverage_pct": _rounded(100.0 * greeks_contracts / contracts_used, 2) if contracts_used else 0.0,
        "delta_flow_score": _rounded(delta_flow_score, 4),
        "gamma_flow_score": _rounded(gamma_flow_score, 4),
        "gamma_exposure_score": _rounded(gamma_exposure_score, 4),
        "gamma_exposure_call": _rounded(gamma_exposure_call, 2),
        "gamma_exposure_put": _rounded(-gamma_exposure_put, 2),
        "gamma_exposure_net": _rounded(gamma_exposure_call - gamma_exposure_put, 2),
    }
    result["available"] = result["reason"] == "ok"
    return result
