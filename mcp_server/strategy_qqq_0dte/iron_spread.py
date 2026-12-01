"""Local four-leg iron butterfly/condor simulation.

This module deliberately stops at synchronized quote selection and local fill
accounting.  It does not build or submit a broker order; the broker APIs used
by this project currently expose native two-leg verticals only.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any
from zoneinfo import ZoneInfo

from api.services.option_short_guard import parse_option_symbol
from mcp_server.fee_model import estimate_us_option_order_fee

ET = ZoneInfo("America/New_York")
IRON_BUTTERFLY = "iron_butterfly"
IRON_CONDOR = "iron_condor"
IRON_VARIANTS = {IRON_BUTTERFLY, IRON_CONDOR}
MODEL = "iron_four_leg_local_sim.v1"


def _number(value: Any, default: float | None = None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        if default is not None:
            return default
        raise ValueError("iron_spread_number_required") from None
    if not math.isfinite(result):
        raise ValueError("iron_spread_non_finite_number")
    return result


def _at(value: Any) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value or "").strip()
        if not text:
            raise ValueError("iron_spread_timestamp_required")
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return dt.replace(tzinfo=dt.tzinfo or timezone.utc).astimezone(timezone.utc)


def _tick(value: float, *, closing: bool = False) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_UP if closing else ROUND_DOWN))


def _prefix(variant: str) -> str:
    if variant not in IRON_VARIANTS:
        raise ValueError("iron_spread_variant_required")
    return variant


def _cfg(cfg: Any, variant: str, name: str, default: Any = None) -> Any:
    return getattr(cfg, f"{_prefix(variant)}_{name}", default)


def validate_config(cfg: Any, variant: str | None = None) -> None:
    variant = variant or str(getattr(cfg, "strategy_variant", ""))
    _prefix(variant)
    if _number(_cfg(cfg, variant, "min_net_credit")) <= 0:
        raise ValueError("iron_spread_min_net_credit_invalid")
    if _number(_cfg(cfg, variant, "max_risk_usd")) <= 0:
        raise ValueError("iron_spread_max_risk_invalid")
    if _number(_cfg(cfg, variant, "max_leg_spread")) <= 0:
        raise ValueError("iron_spread_max_leg_spread_invalid")
    for name in ("max_quote_age_seconds", "max_quote_skew_seconds", "max_hold_minutes"):
        if int(_number(_cfg(cfg, variant, name))) <= 0:
            raise ValueError(f"iron_spread_{name}_invalid")
    if variant == IRON_BUTTERFLY:
        if _number(_cfg(cfg, variant, "wing_width")) <= 0:
            raise ValueError("iron_butterfly_wing_width_invalid")
    else:
        for name in ("short_put_otm_distance", "short_call_otm_distance", "put_wing_width", "call_wing_width"):
            if _number(_cfg(cfg, variant, name)) <= 0:
                raise ValueError(f"iron_condor_{name}_invalid")


def _quote(raw: dict[str, Any], now: datetime, cfg: Any, variant: str) -> dict[str, Any]:
    bid = _number(raw.get("bid", raw.get("bid_close")))
    ask = _number(raw.get("ask", raw.get("ask_close")))
    stamp = _at(raw.get("timestamp", raw.get("date")))
    age = (_at(now) - stamp).total_seconds()
    if raw.get("stale") or age < 0 or age > int(_cfg(cfg, variant, "max_quote_age_seconds")):
        raise ValueError("iron_spread_quote_stale")
    if bid <= 0 or ask <= 0:
        raise ValueError("iron_spread_quote_non_positive_bid_ask")
    if bid > ask:
        raise ValueError("iron_spread_quote_crossed")
    if ask - bid > _number(_cfg(cfg, variant, "max_leg_spread")):
        raise ValueError("iron_spread_quote_too_wide")
    return {"bid": bid, "ask": ask, "timestamp": stamp.isoformat()}


def synchronized_quotes(rows: dict[str, dict[str, Any]], symbols: list[str], now: datetime, cfg: Any, variant: str) -> dict[str, dict[str, Any]]:
    if len(symbols) != 4 or len(set(symbols)) != 4:
        raise ValueError("iron_spread_requires_four_distinct_legs")
    quoted = {symbol: _quote(rows[symbol], now, cfg, variant) for symbol in symbols}
    stamps = [_at(item["timestamp"]) for item in quoted.values()]
    if (max(stamps) - min(stamps)).total_seconds() > int(_cfg(cfg, variant, "max_quote_skew_seconds")):
        raise ValueError("iron_spread_quote_timestamps_not_synchronized")
    return quoted


def _expiry(meta: Any) -> str:
    value = str(meta.expiry)
    if len(value) == 6:
        return datetime.strptime(value, "%y%m%d").date().isoformat()
    return datetime.strptime(value, "%Y%m%d").date().isoformat()


def _candidates(rows: dict[str, dict[str, Any]], signal: dict[str, Any], cfg: Any) -> dict[tuple[str, str, str, float], str]:
    underlying = str(getattr(cfg, "symbol", "QQQ.US")).replace(".US", "").upper()
    expiry = str(signal.get("expiry", ""))
    out: dict[tuple[str, str, str, float], str] = {}
    for symbol in rows:
        meta = parse_option_symbol(symbol)
        if not meta or meta.underlying != underlying or _expiry(meta) != expiry:
            continue
        out[(meta.right, meta.expiry, meta.symbol, meta.strike / 1000.0)] = meta.symbol
    return out


def _nearest(candidates: list[tuple[float, str]], target: float, tolerance: float = 0.51) -> str | None:
    if not candidates:
        return None
    strike, symbol = min(candidates, key=lambda item: abs(item[0] - target))
    return symbol if abs(strike - target) <= tolerance else None


def _leg_meta(symbol: str, role: str, side: str, quote: dict[str, Any]) -> dict[str, Any]:
    meta = parse_option_symbol(symbol)
    if not meta:
        raise ValueError("iron_spread_option_symbol_invalid")
    return {"role": role, "symbol": meta.symbol, "side": side, "ratio_quantity": 1, "strike": meta.strike / 1000.0, "right": meta.right, "quote": quote}


def _fees(contracts: int, legs: list[dict[str, Any]]) -> float:
    total = 0.0
    for leg in legs:
        total += float(estimate_us_option_order_fee(leg["side"], contracts).get("total_fee", 0.0))
    return round(total, 6)


def _select_symbols(rows: dict[str, dict[str, Any]], signal: dict[str, Any], cfg: Any, variant: str) -> dict[str, str] | None:
    candidates = _candidates(rows, signal, cfg)
    puts = sorted((strike, symbol) for (right, _, _, strike), symbol in candidates.items() if right == "put")
    calls = sorted((strike, symbol) for (right, _, _, strike), symbol in candidates.items() if right == "call")
    spot = _number(signal.get("spot"))
    if variant == IRON_BUTTERFLY:
        center = spot + _number(_cfg(cfg, variant, "center_offset"))
        width = _number(_cfg(cfg, variant, "wing_width"))
        return {
            "short_put": _nearest(puts, center),
            "long_put": _nearest(puts, center - width),
            "short_call": _nearest(calls, center),
            "long_call": _nearest(calls, center + width),
        }
    short_put = _nearest(puts, spot - _number(_cfg(cfg, variant, "short_put_otm_distance")))
    short_call = _nearest(calls, spot + _number(_cfg(cfg, variant, "short_call_otm_distance")))
    if not short_put or not short_call:
        return None
    put_strike = parse_option_symbol(short_put).strike / 1000.0
    call_strike = parse_option_symbol(short_call).strike / 1000.0
    return {
        "short_put": short_put,
        "long_put": _nearest(puts, put_strike - _number(_cfg(cfg, variant, "put_wing_width"))),
        "short_call": short_call,
        "long_call": _nearest(calls, call_strike + _number(_cfg(cfg, variant, "call_wing_width"))),
    }


def select_iron_spread(rows: dict[str, dict[str, Any]], signal: dict[str, Any], cfg: Any, now: datetime, variant: str | None = None, contracts: int | None = None) -> dict[str, Any] | None:
    variant = variant or str(getattr(cfg, "strategy_variant", ""))
    validate_config(cfg, variant)
    selected = _select_symbols(rows, signal, cfg, variant)
    if not selected or any(not value for value in selected.values()):
        return None
    ordered = [selected["short_put"], selected["long_put"], selected["short_call"], selected["long_call"]]
    try:
        quotes = synchronized_quotes(rows, ordered, now, cfg, variant)
    except (KeyError, ValueError, TypeError):
        return None
    legs = [
        _leg_meta(selected["short_put"], "short_put", "sell", quotes[selected["short_put"]]),
        _leg_meta(selected["long_put"], "long_put", "buy", quotes[selected["long_put"]]),
        _leg_meta(selected["short_call"], "short_call", "sell", quotes[selected["short_call"]]),
        _leg_meta(selected["long_call"], "long_call", "buy", quotes[selected["long_call"]]),
    ]
    qty = max(1, int(contracts or getattr(cfg, "initial_option_contracts", 1)))
    slippage = _number(_cfg(cfg, variant, "slippage_per_leg"))
    credit = _tick(legs[0]["quote"]["bid"] + legs[2]["quote"]["bid"] - legs[1]["quote"]["ask"] - legs[3]["quote"]["ask"] - 4 * slippage)
    if credit < _number(_cfg(cfg, variant, "min_net_credit")):
        return None
    put_width = abs(legs[0]["strike"] - legs[1]["strike"])
    call_width = abs(legs[3]["strike"] - legs[2]["strike"])
    max_risk = (max(put_width, call_width) - credit) * 100 * qty + _fees(qty, legs) * 2
    if max_risk <= 0 or max_risk > _number(_cfg(cfg, variant, "max_risk_usd")):
        return None
    return {
        "variant": variant,
        "execution_model": MODEL,
        "simulation_only": True,
        "underlying": getattr(cfg, "symbol", "QQQ.US"),
        "expiry": signal["expiry"],
        "contracts": qty,
        "legs": legs,
        "net_credit": credit,
        "max_risk_usd": round(max_risk, 4),
        "estimated_round_trip_fee": round(_fees(qty, legs) * 2, 6),
        "signal": signal,
        "price_source": "synchronized_four_leg_bid_ask",
    }


def close_debit(position: dict[str, Any], rows: dict[str, dict[str, Any]], now: datetime, cfg: Any, variant: str | None = None) -> float:
    variant = variant or str(position.get("variant") or getattr(cfg, "strategy_variant", ""))
    symbols = [str(leg["symbol"]) for leg in position.get("legs", [])]
    quotes = synchronized_quotes(rows, symbols, now, cfg, variant)
    short_put = next(leg for leg in position["legs"] if leg["role"] == "short_put")
    long_put = next(leg for leg in position["legs"] if leg["role"] == "long_put")
    short_call = next(leg for leg in position["legs"] if leg["role"] == "short_call")
    long_call = next(leg for leg in position["legs"] if leg["role"] == "long_call")
    debit = quotes[short_put["symbol"]]["ask"] + quotes[short_call["symbol"]]["ask"] - quotes[long_put["symbol"]]["bid"] - quotes[long_call["symbol"]]["bid"] + 4 * _number(_cfg(cfg, variant, "slippage_per_leg"))
    return _tick(max(0.01, debit), closing=True)


def exit_reason(position: dict[str, Any], debit: float, now: datetime, cfg: Any, variant: str | None = None) -> str | None:
    variant = variant or str(position.get("variant") or getattr(cfg, "strategy_variant", ""))
    if _at(now).astimezone(ET).strftime("%H:%M") >= str(_cfg(cfg, variant, "force_close_hhmm_et")):
        return "iron_spread_time_exit"
    if (_at(now) - _at(position["entry_at"])).total_seconds() >= int(_cfg(cfg, variant, "max_hold_minutes")) * 60:
        return "iron_spread_max_hold"
    credit = _number(position["entry_price"])
    if debit <= credit * (1 - _number(_cfg(cfg, variant, "take_profit_fraction"))):
        return "iron_spread_take_profit"
    if debit >= credit * _number(_cfg(cfg, variant, "stop_loss_multiple")):
        return "iron_spread_stop_loss"
    return None


def local_position_rows(position: dict[str, Any], *, owner_id: str | None = None, account_id: str | None = None) -> list[dict[str, Any]]:
    qty = int(position.get("contracts", 0))
    out = []
    for leg in position.get("legs", []):
        signed = -qty if leg.get("side") == "sell" else qty
        out.append({"symbol": leg["symbol"], "quantity": signed, "contracts": signed, "side": leg["side"], "role": leg["role"], "ownership": "owned", "combo_id": position.get("combo_id"), "variant": position.get("variant"), "execution_model": MODEL, "owner_id": owner_id, "account_id": account_id})
    return out


def reconcile_local(position: dict[str, Any] | None, rows: list[dict[str, Any]]) -> dict[str, Any]:
    expected = {item["symbol"]: int(item["quantity"]) for item in local_position_rows(position or {})}
    actual: dict[str, int] = {}
    for row in rows or []:
        symbol = str(row.get("symbol", "")).upper()
        try:
            actual[symbol] = actual.get(symbol, 0) + int(float(row.get("quantity", 0)))
        except (TypeError, ValueError):
            continue
    mismatches = {symbol: {"expected": qty, "actual": actual.get(symbol, 0)} for symbol, qty in expected.items() if actual.get(symbol, 0) != qty}
    return {"status": "confirmed_local" if not mismatches else "local_quantity_mismatch", "confirmed": not mismatches, "expected": expected, "actual": actual, "mismatches": mismatches}
