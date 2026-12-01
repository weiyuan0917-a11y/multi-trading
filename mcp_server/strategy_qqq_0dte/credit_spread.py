"""Defined-risk ORB credit spreads shared by selection, replay and execution."""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any
from zoneinfo import ZoneInfo

from api.services.option_short_guard import parse_option_symbol
from mcp_server.fee_model import estimate_us_option_order_fee

VARIANT = "oa_orb_credit_60m_0dte"
MODEL = "orb_native_vertical_credit.v1"
ET = ZoneInfo("America/New_York")


def number(value: Any) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("non_finite_spread_value")
    return value


def at(value: Any, naive_timezone: str = "UTC") -> datetime:
    value = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo(naive_timezone))
    return value.astimezone(timezone.utc)


def validate_config(cfg: Any) -> None:
    for name in ("oa_credit_opening_range_minutes", "oa_credit_confirm_bars", "initial_option_contracts", "max_trades_per_day"):
        value = getattr(cfg, name)
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"credit_spread_integer_required_{name}")
    start, end, close = [getattr(cfg, f"oa_credit_{name}_hhmm_et") for name in ("entry_start", "entry_end", "force_close")]
    for value in (start, end, close):
        datetime.strptime(value, "%H:%M")
    minutes = int(cfg.oa_credit_opening_range_minutes)
    if not 60 <= minutes <= 120 or start < (datetime(2000, 1, 1, 9, 30) + timedelta(minutes=minutes)).strftime("%H:%M") or not start < end < close < "16:00":
        raise ValueError("credit_spread_invalid_session_windows")
    positive = ("wing_width", "min_net_credit", "max_risk_usd", "max_quote_age_seconds", "max_quote_skew_seconds", "max_leg_spread", "stop_loss_multiple", "max_hold_minutes", "order_timeout_seconds", "confirm_bars")
    for name in positive:
        if number(getattr(cfg, f"oa_credit_{name}")) <= 0:
            raise ValueError(f"credit_spread_invalid_{name}")
    for name in ("short_otm_distance", "slippage_per_leg", "breakout_buffer_pct", "min_range_pct"):
        if number(getattr(cfg, f"oa_credit_{name}")) < 0:
            raise ValueError(f"credit_spread_invalid_{name}")
    if not 0 < number(cfg.oa_credit_take_profit_fraction) < 1 or cfg.oa_credit_min_net_credit >= cfg.oa_credit_wing_width:
        raise ValueError("credit_spread_invalid_profit_or_credit")
    if int(cfg.initial_option_contracts) < 1 or int(cfg.max_trades_per_day) < 1:
        raise ValueError("credit_spread_invalid_quantity")
    if cfg.symbol != "QQQ.US":
        raise ValueError("credit_spread_currently_requires_QQQ_US")
    # Flow filtering requires an independent live evidence path before enabling it.
    if cfg.option_flow_signal_filter_enabled or cfg.option_flow_priority_enabled:
        raise ValueError("credit_spread_flow_filter_not_yet_supported")


def _value(row: Any, key: str) -> Any:
    return row.get(key) if isinstance(row, dict) else getattr(row, key)


def orb_signal(bars: list[Any], cfg: Any) -> dict[str, Any] | None:
    if not bars:
        return None
    last = bars[-1]
    stamp = at(_value(last, "date"), cfg.assume_bars_timezone).astimezone(ET)
    time = stamp.strftime("%H:%M")
    if not cfg.oa_credit_entry_start_hhmm_et <= time < cfg.oa_credit_entry_end_hhmm_et:
        return None
    if cfg.no_new_trades_after_enabled and time >= f"{cfg.no_new_trades_after_hour_et:02d}:{cfg.no_new_trades_after_minute_et:02d}":
        return None
    day_open = stamp.replace(hour=9, minute=30, second=0, microsecond=0)
    cutoff = day_open + timedelta(minutes=cfg.oa_credit_opening_range_minutes)
    session = [(at(_value(row, "date"), cfg.assume_bars_timezone).astimezone(ET), row) for row in bars]
    opening = [(dt, row) for dt, row in session if day_open <= dt < cutoff]
    # Missing opening minutes must not shrink a 60-minute range into a partial one.
    if len({dt.replace(second=0, microsecond=0) for dt, _ in opening}) < cfg.oa_credit_opening_range_minutes:
        return None
    high = max(number(_value(row, "high")) for _, row in opening)
    low = min(number(_value(row, "low")) for _, row in opening)
    spot = number(_value(last, "close"))
    if spot <= 0 or (high - low) / spot < cfg.oa_credit_min_range_pct:
        return None
    confirm = [(dt, row) for dt, row in session if cutoff <= dt <= stamp][-cfg.oa_credit_confirm_bars:]
    if len(confirm) < cfg.oa_credit_confirm_bars or any((b[0] - a[0]).total_seconds() != 60 for a, b in zip(confirm, confirm[1:])):
        return None
    closes = [number(_value(row, "close")) for _, row in confirm]
    right = "put" if all(px > high * (1 + cfg.oa_credit_breakout_buffer_pct) for px in closes) else "call" if all(px < low * (1 - cfg.oa_credit_breakout_buffer_pct) for px in closes) else None
    return {"right": right, "spot": spot, "at": at(stamp).isoformat(), "expiry": stamp.date().isoformat(), "range_high": high, "range_low": low} if right else None


def spread_meta(short: str, protection: str) -> dict[str, Any]:
    s, p = parse_option_symbol(short), parse_option_symbol(protection)
    if not s or not p or (s.underlying, s.expiry, s.right) != (p.underlying, p.expiry, p.right):
        raise ValueError("spread_legs_must_share_underlying_expiry_and_right")
    short_strike, long_strike = s.strike / 1000, p.strike / 1000
    if not (long_strike > short_strike if s.right == "call" else long_strike < short_strike):
        raise ValueError("spread_protection_must_be_further_otm")
    expiry = datetime.strptime(s.expiry, "%y%m%d" if len(s.expiry) == 6 else "%Y%m%d").date().isoformat()
    return {"short_symbol": s.symbol, "protection_symbol": p.symbol, "right": s.right, "underlying": s.underlying + ".US", "expiry": expiry, "short_strike": short_strike, "protection_strike": long_strike, "width": abs(long_strike - short_strike)}


def quote(row: dict[str, Any], now: datetime, cfg: Any) -> dict[str, Any]:
    bid, ask = number(row.get("bid", row.get("bid_close"))), number(row.get("ask", row.get("ask_close")))
    stamp = at(row.get("timestamp", row.get("date")))
    age = (at(now) - stamp).total_seconds()
    if row.get("stale") or not 0 <= age <= cfg.oa_credit_max_quote_age_seconds:
        raise ValueError("spread_quote_stale")
    if min(bid, ask) <= 0:
        raise ValueError("spread_quote_non_positive_bid_ask")
    if bid > ask:
        raise ValueError("spread_quote_crossed")
    if ask - bid > cfg.oa_credit_max_leg_spread:
        raise ValueError("spread_quote_too_wide")
    return {"bid": bid, "ask": ask, "timestamp": stamp.isoformat()}


def paired_quotes(short: dict, protection: dict, now: datetime, cfg: Any) -> tuple[dict, dict]:
    s, p = quote(short, now, cfg), quote(protection, now, cfg)
    if abs((at(s["timestamp"]) - at(p["timestamp"])).total_seconds()) > cfg.oa_credit_max_quote_skew_seconds:
        raise ValueError("spread_quote_timestamps_not_synchronized")
    return s, p


def fees(contracts: int, short_price: float, long_price: float, *, closing: bool = False) -> float:
    return sum(number(estimate_us_option_order_fee(side, contracts)["total_fee"]) for side in ("buy", "sell"))


def replay(bars: list[Any], history: dict[str, dict[str, list[dict]]], cfg: Any, days: set[str], *, cost_model: dict | None = None) -> dict:
    """Replay next-minute synchronized bid/ask, never synthetic or last prices."""
    validate_config(cfg)
    from dataclasses import replace
    costs = cost_model or {}
    if "slippage_per_share" in costs:
        cfg = replace(cfg, oa_credit_slippage_per_leg=max(cfg.oa_credit_slippage_per_leg, number(costs["slippage_per_share"])))
    indexed = {}
    for day in days:
        moments: dict[datetime, dict] = {}
        for symbol, rows in history.get(day, {}).items():
            for row in rows:
                try:
                    stamp = at(row["date"])
                    moments.setdefault(stamp, {})[symbol] = row
                except (KeyError, ValueError, TypeError):
                    continue
        indexed[day] = moments
    sessions: dict[str, list] = {}
    for bar in sorted(bars, key=lambda row: at(_value(row, "date"), cfg.assume_bars_timezone)):
        day = at(_value(bar, "date"), cfg.assume_bars_timezone).astimezone(ET).date().isoformat()
        sessions.setdefault(day, []).append(bar)
    trades, missing = [], []
    signals, matched, fee_total, slippage_total = 0, 0, 0.0, 0.0
    for day in sorted(days):
        position = None
        completed = 0
        attempted: set[str] = set()
        daily_bars = sessions.get(day, [])
        for index, bar in enumerate(daily_bars):
            stamp = at(_value(bar, "date"), cfg.assume_bars_timezone)
            quotes = indexed[day].get(stamp, {})
            if position:
                try:
                    debit = close_debit(position, quotes[position["short_symbol"]], quotes[position["protection_symbol"]], stamp, cfg)
                except (KeyError, ValueError, TypeError):
                    continue
                reason = exit_reason(position, debit, stamp, cfg)
                if not reason:
                    continue
                qty = position["contracts"]
                fee = position["estimated_round_trip_fee"]
                slip = 4 * cfg.oa_credit_slippage_per_leg * 100 * qty
                gross = (position["entry_price"] - debit) * 100 * qty
                # Both entry/exit prices already include adverse slippage.
                trades.append({**position, "option_symbol": position["short_symbol"] + "/" + position["protection_symbol"], "exit_at": stamp.isoformat(), "exit_price": debit, "underlying_entry_px": position["signal"]["spot"], "underlying_exit_px": _value(bar, "close"), "exit_reason": reason, "gross_pnl": round(gross + slip, 4), "net_pnl": round(gross - fee, 4), "estimated_commission": fee, "estimated_slippage": slip, "capital_at_risk_usd": position["max_risk_usd"], "price_source": "synchronized_two_leg_bid_ask", "entry_price_source": "short_bid_minus_protection_ask", "exit_price_source": "short_ask_minus_protection_bid", "exit_quotes": {symbol: quotes[symbol] for symbol in (position["short_symbol"], position["protection_symbol"])}})
                fee_total += fee
                slippage_total += slip
                position = None
                completed += 1
                continue
            if completed >= cfg.max_trades_per_day or index == 0:
                continue
            signal = orb_signal(daily_bars[:index], cfg)
            if not signal or signal["right"] in attempted:
                continue
            if (stamp - at(signal["at"])).total_seconds() != 60 or stamp.astimezone(ET).strftime("%H:%M") >= cfg.oa_credit_entry_end_hhmm_et:
                continue
            signals += 1
            attempted.add(signal["right"])
            diagnostics = {}
            chosen = select_spread(quotes, signal, cfg, stamp, diagnostics=diagnostics)
            if chosen and "commission_per_contract" in costs:
                fee = max(chosen["estimated_round_trip_fee"], 4 * chosen["contracts"] * number(costs["commission_per_contract"]))
                chosen["max_risk_usd"] += fee - chosen["estimated_round_trip_fee"]
                chosen["estimated_round_trip_fee"] = fee
                if chosen["max_risk_usd"] > cfg.oa_credit_max_risk_usd:
                    chosen = None
            if not chosen:
                missing.append({"day": day, "at": stamp.isoformat(), "reason": "no_synchronized_spread_within_risk_limits", "selection_diagnostics": diagnostics})
                continue
            matched += 1
            position = {**chosen, "entry_at": stamp.isoformat(), "entry_price": chosen["net_credit"]}
        if position:
            missing.append({"day": day, "reason": "spread_exit_quotes_missing", "position": position})
    return {"execution_model": MODEL, "price_source": "synchronized_two_leg_bid_ask", "trades": trades, "missing": missing, "gross_pnl": round(sum(row["gross_pnl"] for row in trades), 4), "estimated_commission": fee_total, "estimated_slippage": slippage_total, "signal_count": signals, "signal_coverage_rate_pct": 100 * matched / signals if signals else 0, "contract_match_rate_pct": 100 * matched / signals if signals else 0, "execution_quality": {"bid_ask_fills": 4 * len(trades), "fallback_open_fills": 0}, "unresolved_positions": sum(row["reason"] == "spread_exit_quotes_missing" for row in missing)}


def net_tick(value: float, *, closing: bool = False) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_UP if closing else ROUND_DOWN))


def select_spread(rows: dict[str, dict], signal: dict, cfg: Any, now: datetime, *, contracts: int | None = None, diagnostics: dict | None = None) -> dict | None:
    validate_config(cfg)
    qty = int(contracts or cfg.initial_option_contracts)
    choices = []
    counts = diagnostics if diagnostics is not None else {}
    counts.update(quoted_contracts=len(rows), matching_pairs=0, valid_quotes=0, insufficient_credit=0, risk_limit_exceeded=0, quote_errors={})
    for symbol, raw in rows.items():
        meta = parse_option_symbol(symbol)
        if not meta or meta.right != signal["right"] or meta.underlying + ".US" != cfg.symbol:
            continue
        strike = meta.strike / 1000
        if (strike < signal["spot"] + cfg.oa_credit_short_otm_distance if meta.right == "call" else strike > signal["spot"] - cfg.oa_credit_short_otm_distance):
            continue
        for protection, protected in rows.items():
            try:
                spread = spread_meta(symbol, protection)
                if spread["expiry"] != signal["expiry"] or abs(spread["width"] - cfg.oa_credit_wing_width) > 1e-9:
                    continue
                counts["matching_pairs"] += 1
                s, p = paired_quotes(raw, protected, now, cfg)
                counts["valid_quotes"] += 1
                credit = net_tick(Decimal(str(s["bid"])) - Decimal(str(p["ask"])) - 2 * Decimal(str(cfg.oa_credit_slippage_per_leg)))
                fee = fees(qty, s["bid"], p["ask"]) + fees(qty, s["ask"], p["bid"], closing=True)
                risk = (spread["width"] - credit) * 100 * qty + fee
                if not cfg.oa_credit_min_net_credit <= credit < spread["width"]:
                    counts["insufficient_credit"] += 1
                    continue
                if risk > cfg.oa_credit_max_risk_usd:
                    counts["risk_limit_exceeded"] += 1
                    continue
                choices.append({**spread, "contracts": qty, "net_credit": credit, "max_risk_usd": round(risk, 4), "estimated_round_trip_fee": fee, "short_quote": s, "protection_quote": p, "signal": signal, "execution_model": MODEL})
            except (ValueError, TypeError, OverflowError) as exc:
                if counts["matching_pairs"] and str(exc) != "spread_legs_must_share_underlying_expiry_and_right" and str(exc) != "spread_protection_must_be_further_otm":
                    reason = str(exc) if isinstance(exc, ValueError) else "spread_bid_ask_missing"
                    counts["quote_errors"][reason] = counts["quote_errors"].get(reason, 0) + 1
                continue
    return min(choices, key=lambda item: (abs(item["short_strike"] - signal["spot"]), -item["net_credit"])) if choices else None


def close_debit(position: dict, short: dict, protection: dict, now: datetime, cfg: Any) -> float:
    s, p = paired_quotes(short, protection, now, cfg)
    return net_tick(max(Decimal("0.01"), Decimal(str(s["ask"])) - Decimal(str(p["bid"])) + 2 * Decimal(str(cfg.oa_credit_slippage_per_leg))), closing=True)


def exit_reason(position: dict, debit: float, now: datetime, cfg: Any) -> str | None:
    if at(now).astimezone(ET).strftime("%H:%M") >= cfg.oa_credit_force_close_hhmm_et or (at(now) - at(position["entry_at"])).total_seconds() >= cfg.oa_credit_max_hold_minutes * 60:
        return "spread_time_exit"
    credit = number(position["entry_price"])
    if debit <= credit * (1 - cfg.oa_credit_take_profit_fraction):
        return "spread_take_profit"
    if debit >= credit * cfg.oa_credit_stop_loss_multiple:
        return "spread_stop_loss"
    return None
