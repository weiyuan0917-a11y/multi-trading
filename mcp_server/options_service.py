from __future__ import annotations

import re
import json
import math
import os
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from collections import defaultdict, deque
from typing import Any, Callable, Literal
from zoneinfo import ZoneInfo

from api.brokers import service_layer as broker_service
from api.services.global_market_fallback import get_global_longbridge_quote_context
try:
    from .fee_model import estimate_us_option_multi_leg_fee, estimate_us_option_order_fee
except ImportError:
    from fee_model import estimate_us_option_multi_leg_fee, estimate_us_option_order_fee


OptionSide = Literal["buy", "sell"]


_PNL_CALENDAR_CACHE_LOCK = threading.RLock()


@dataclass
class OptionLeg:
    symbol: str
    side: OptionSide
    contracts: int
    price: float = 0.0


def _is_option_symbol(symbol: str) -> bool:
    s = str(symbol or "").upper()
    if ".US" in s and (" C " in s or " P " in s):
        return True
    return bool(re.search(r"\d{6,8}[CP]\d+", s))


def normalize_legs(legs: list[dict[str, Any]]) -> list[OptionLeg]:
    out: list[OptionLeg] = []
    for idx, leg in enumerate(legs or []):
        if not isinstance(leg, dict):
            raise ValueError(f"legs[{idx}] 必须是对象")
        symbol = str(leg.get("symbol", "")).strip().upper()
        side = str(leg.get("side", "")).strip().lower()
        contracts = int(leg.get("contracts", 0))
        price = float(leg.get("price", 0.0) or 0.0)
        if not symbol:
            raise ValueError(f"legs[{idx}].symbol 不能为空")
        if side not in {"buy", "sell"}:
            raise ValueError(f"legs[{idx}].side 仅支持 buy/sell")
        if contracts <= 0:
            raise ValueError(f"legs[{idx}].contracts 必须 > 0")
        if price < 0:
            raise ValueError(f"legs[{idx}].price 不能为负")
        out.append(OptionLeg(symbol=symbol, side=side, contracts=contracts, price=price))
    if not out:
        raise ValueError("legs 不能为空")
    return out


def legs_to_fee_payload(legs: list[OptionLeg]) -> list[dict[str, Any]]:
    return [{"symbol": x.symbol, "side": x.side, "contracts": x.contracts, "price": x.price} for x in legs]


def build_order_legs(
    *,
    legs: list[dict[str, Any]] | None = None,
    symbol: str | None = None,
    side: OptionSide | None = None,
    contracts: int | None = None,
    price: float | None = None,
) -> list[OptionLeg]:
    """Build normalized option legs from either multi-leg payload or single-leg fields."""
    if legs:
        return normalize_legs(legs)
    if not symbol or not side or not contracts:
        raise ValueError("单腿模式需提供 symbol/side/contracts")
    return normalize_legs(
        [
            {
                "symbol": symbol,
                "side": side,
                "contracts": contracts,
                "price": price or 0.0,
            }
        ]
    )


def estimate_option_fee_for_legs(legs: list[OptionLeg]) -> dict[str, Any]:
    return estimate_us_option_multi_leg_fee(legs_to_fee_payload(legs))


def evaluate_option_risk(
    legs: list[OptionLeg],
    available_cash: float,
    max_loss_threshold: float | None = None,
    max_capital_usage: float | None = None,
) -> dict[str, Any]:
    fee = estimate_option_fee_for_legs(legs)
    max_loss_est = float(fee.get("max_loss_estimate", 0.0))
    capital_usage = max(0.0, -float(fee.get("net_premium", 0.0))) + float(fee.get("total_fee", 0.0))

    blocks: list[dict[str, Any]] = []
    if max_loss_threshold is not None and max_loss_est > float(max_loss_threshold):
        blocks.append(
            {
                "rule": "max_loss_threshold",
                "reason": f"策略最大损失估算 {max_loss_est:.2f} 超过阈值 {float(max_loss_threshold):.2f}",
            }
        )
    if max_capital_usage is not None and capital_usage > float(max_capital_usage):
        blocks.append(
            {
                "rule": "capital_usage_limit",
                "reason": f"策略资金占用估算 {capital_usage:.2f} 超过限制 {float(max_capital_usage):.2f}",
            }
        )
    if available_cash >= 0 and capital_usage > available_cash:
        blocks.append(
            {
                "rule": "available_cash",
                "reason": f"可用资金 {available_cash:.2f} 不足以覆盖估算占用 {capital_usage:.2f}",
            }
        )
    return {
        "passed": len(blocks) == 0,
        "blocks": blocks,
        "max_loss_estimate": round(max_loss_est, 6),
        "capital_usage_estimate": round(capital_usage, 6),
        "fee_breakdown": fee.get("fee_breakdown", {}),
    }


def submit_option_order_with_risk(
    trade_ctx: Any,
    legs: list[OptionLeg],
    available_cash: float,
    max_loss_threshold: float | None = None,
    max_capital_usage: float | None = None,
) -> dict[str, Any]:
    risk = evaluate_option_risk(
        legs=legs,
        available_cash=available_cash,
        max_loss_threshold=max_loss_threshold,
        max_capital_usage=max_capital_usage,
    )
    if not risk.get("passed"):
        return {"ok": False, "blocked": True, "risk": risk}

    if len(legs) == 1:
        leg = legs[0]
        order = submit_option_single_leg(trade_ctx, leg.symbol, leg.side, leg.contracts, leg.price or None)
        return {"ok": True, "blocked": False, "mode": "single_leg", "order": order, "risk": risk}

    result = submit_option_multi_leg(trade_ctx, legs)
    if not result.get("ok"):
        return {"ok": False, "blocked": False, "mode": "multi_leg", "result": result, "risk": risk}
    return {"ok": True, "blocked": False, "mode": "multi_leg", "result": result, "risk": risk}


def fetch_option_expiries(quote_ctx: Any, symbol: str) -> dict[str, Any]:
    dates = broker_service.get_option_chain_expiry_dates(quote_ctx, symbol)
    return {"symbol": symbol, "expiries": [d.isoformat() for d in dates]}


def _float_from_quote_field(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _quote_timestamp_iso(v: Any) -> str | None:
    if v is None:
        return None
    try:
        if hasattr(v, "isoformat"):
            return v.isoformat()
    except Exception:
        pass
    return str(v) if v else None


def _fetch_quote_map(quote_ctx: Any, symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Batch real-time quotes (LongPort max 500 symbols per request)."""
    ordered: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        s = str(raw or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        ordered.append(s)
    out: dict[str, dict[str, Any]] = {}
    if not ordered:
        return out
    chunk = 500
    for i in range(0, len(ordered), chunk):
        batch = ordered[i : i + chunk]
        try:
            qs = broker_service.get_quotes(quote_ctx, batch)
        except Exception:
            continue
        if not qs:
            continue
        for q in qs:
            sym = str(getattr(q, "symbol", "") or "")
            if not sym:
                continue
            out[sym] = {
                "last_done": _float_from_quote_field(getattr(q, "last_done", None)),
                "prev_close": _float_from_quote_field(getattr(q, "prev_close", None)),
                "open": _float_from_quote_field(getattr(q, "open", None)),
                "high": _float_from_quote_field(getattr(q, "high", None)),
                "low": _float_from_quote_field(getattr(q, "low", None)),
                "volume": int(getattr(q, "volume", 0) or 0),
                "timestamp": _quote_timestamp_iso(getattr(q, "timestamp", None)),
            }
    return out


def _fetch_quote_map_with_global_fallback(
    quote_ctx: Any,
    symbols: list[str],
    *,
    fallback_owner_id: str | None = None,
) -> tuple[dict[str, dict[str, Any]], bool]:
    qmap = _fetch_quote_map(quote_ctx, symbols)
    missing = [str(s or "").strip() for s in symbols if str(s or "").strip() and str(s or "").strip() not in qmap]
    if not missing:
        return qmap, False
    try:
        info = get_global_longbridge_quote_context(fallback_owner_id)
    except Exception:
        info = None
    if info is None or info.quote_ctx is quote_ctx:
        return qmap, False
    fallback_map = _fetch_quote_map(info.quote_ctx, missing)
    if not fallback_map:
        return qmap, False
    for sym, row in fallback_map.items():
        tagged = dict(row)
        tagged["source"] = "longbridge_global_quote_fallback"
        tagged["fallback_from"] = "global_longbridge"
        tagged["fallback_credentials_source"] = info.source
        qmap[sym] = tagged
    return qmap, True


def _depth_first_bid_price(quote_ctx: Any, symbol: str) -> float | None:
    """LongPort `depth`：取 bid 档位第一档价格（买一）。"""
    try:
        dep = broker_service.get_depth(quote_ctx, str(symbol).strip())
    except Exception:
        return None
    if dep is None:
        return None
    bids = getattr(dep, "bid", None) or getattr(dep, "bids", None) or []
    if not bids:
        return None
    b0 = bids[0]
    raw = getattr(b0, "price", None)
    if raw is None and isinstance(b0, dict):
        raw = b0.get("price")
    if raw is None:
        return None
    v = _float_from_quote_field(raw)
    return float(v) if v is not None and v > 0 else None


def _quote_object_first_positive_bid(q0: Any) -> float | None:
    for attr in ("bid_price", "best_bid", "bid"):
        if hasattr(q0, attr):
            v = _float_from_quote_field(getattr(q0, attr))
            if v is not None and v > 0:
                return float(v)
    return None


def _depth_first_ask_price(quote_ctx: Any, symbol: str) -> float | None:
    """LongPort `depth`：取 ask 档位第一档价格（卖一）。"""
    try:
        dep = broker_service.get_depth(quote_ctx, str(symbol).strip())
    except Exception:
        return None
    if dep is None:
        return None
    asks = getattr(dep, "ask", None) or getattr(dep, "asks", None) or []
    if not asks:
        return None
    a0 = asks[0]
    raw = getattr(a0, "price", None)
    if raw is None and isinstance(a0, dict):
        raw = a0.get("price")
    if raw is None:
        return None
    v = _float_from_quote_field(raw)
    return float(v) if v is not None and v > 0 else None


def _depth_bid_ask_snapshot(quote_ctx: Any, symbol: str) -> dict[str, float | None]:
    """Read both sides from one depth response so entry checks cannot mix snapshots."""
    try:
        dep = broker_service.get_depth(quote_ctx, str(symbol).strip())
    except Exception:
        return {"bid": None, "ask": None}
    if dep is None:
        return {"bid": None, "ask": None}

    def first_level(names: tuple[str, ...]) -> tuple[float | None, float | None]:
        rows: Any = None
        for name in names:
            rows = dep.get(name) if isinstance(dep, dict) else getattr(dep, name, None)
            if rows:
                break
        if not isinstance(rows, (list, tuple)) or not rows:
            return None, None
        row = rows[0]
        raw = row.get("price") if isinstance(row, dict) else getattr(row, "price", None)
        value = _float_from_quote_field(raw)
        raw_size = (
            row.get("volume", row.get("size", row.get("qty")))
            if isinstance(row, dict)
            else getattr(row, "volume", getattr(row, "size", getattr(row, "qty", None)))
        )
        size = _float_from_quote_field(raw_size)
        return (float(value) if value is not None and value > 0 else None, size)

    bid, bid_size = first_level(("bid", "bids"))
    ask, ask_size = first_level(("ask", "asks"))
    result: dict[str, float | None] = {"bid": bid, "ask": ask}
    if bid_size is not None:
        result["bid_size"] = bid_size
    if ask_size is not None:
        result["ask_size"] = ask_size
    return result


def fetch_option_full_depth(
    quote_ctx: Any,
    symbol: str,
    *,
    market_data_fallback_owner_id: str | None = None,
) -> dict[str, Any]:
    """Fetch a fresh, single-source option depth snapshot with both bid and ask."""
    sym = str(symbol or "").strip().upper()
    if not sym or quote_ctx is None:
        return {"bid": None, "ask": None, "complete": False, "source": "none"}

    contexts: list[tuple[Any, str]] = [(quote_ctx, "depth")]
    try:
        info = get_global_longbridge_quote_context(market_data_fallback_owner_id)
    except Exception:
        info = None
    if info is not None and info.quote_ctx is not quote_ctx:
        contexts.append((info.quote_ctx, "longbridge_global_depth"))

    fallback: dict[str, Any] | None = None
    for context, source in contexts:
        snapshot = _depth_bid_ask_snapshot(context, sym)
        out = {
            **snapshot,
            "complete": bool(snapshot["bid"] is not None and snapshot["ask"] is not None),
            "source": source,
        }
        if out["complete"]:
            return out
        if fallback is None:
            fallback = out
    return fallback or {"bid": None, "ask": None, "complete": False, "source": "none"}


def _quote_object_first_positive_ask(q0: Any) -> float | None:
    for attr in ("ask_price", "best_ask", "ask"):
        if hasattr(q0, attr):
            v = _float_from_quote_field(getattr(q0, attr))
            if v is not None and v > 0:
                return float(v)
    return None


def _fetch_option_best_bid_from_context(quote_ctx: Any, sym: str) -> tuple[float | None, str]:
    b = _depth_first_bid_price(quote_ctx, sym)
    if b is not None:
        return b, "depth_bid"

    try:
        rows = broker_service.get_option_quotes(quote_ctx, [sym])
        if rows:
            v = _quote_object_first_positive_bid(rows[0])
            if v is not None:
                return v, "option_quote_bid"
    except Exception:
        pass

    try:
        qs = broker_service.get_quotes(quote_ctx, [sym])
        if qs:
            v = _quote_object_first_positive_bid(qs[0])
            if v is not None:
                return v, "quote_bid"
    except Exception:
        pass

    qmap = _fetch_quote_map(quote_ctx, [sym])
    row = qmap.get(sym) or {}
    ld = row.get("last_done")
    if ld is not None and float(ld) > 0:
        return float(ld), "last_done_fallback"
    return None, "none"


def _fetch_option_best_ask_from_context(quote_ctx: Any, sym: str) -> tuple[float | None, str]:
    a = _depth_first_ask_price(quote_ctx, sym)
    if a is not None:
        return a, "depth_ask"

    try:
        rows = broker_service.get_option_quotes(quote_ctx, [sym])
        if rows:
            v = _quote_object_first_positive_ask(rows[0])
            if v is not None:
                return v, "option_quote_ask"
    except Exception:
        pass

    try:
        qs = broker_service.get_quotes(quote_ctx, [sym])
        if qs:
            v = _quote_object_first_positive_ask(qs[0])
            if v is not None:
                return v, "quote_ask"
    except Exception:
        pass

    qmap = _fetch_quote_map(quote_ctx, [sym])
    row = qmap.get(sym) or {}
    ld = row.get("last_done")
    if ld is not None and float(ld) > 0:
        return float(ld), "last_done_fallback"
    return None, "none"


def fetch_option_best_bid(
    quote_ctx: Any,
    symbol: str,
    *,
    market_data_fallback_owner_id: str | None = None,
) -> tuple[float | None, str]:
    """
    实盘平仓用：优先取期权实时买一（depth 第一档 bid），其次 quote/option_quote 对象上的 bid 字段，
    最后回退到通用 quote 的 last_done（需已开通期权行情权限）。
    返回 (price_or_none, source_tag)。
    """
    sym = str(symbol or "").strip().upper()
    if not sym or quote_ctx is None:
        return None, "none"

    px, tag = _fetch_option_best_bid_from_context(quote_ctx, sym)
    if px is not None and tag != "none":
        return px, tag
    try:
        info = get_global_longbridge_quote_context(market_data_fallback_owner_id)
    except Exception:
        info = None
    if info is not None and info.quote_ctx is not quote_ctx:
        px, tag = _fetch_option_best_bid_from_context(info.quote_ctx, sym)
        if px is not None and tag != "none":
            return px, f"longbridge_global_{tag}"
    return None, "none"


def fetch_option_best_ask(
    quote_ctx: Any,
    symbol: str,
    *,
    market_data_fallback_owner_id: str | None = None,
) -> tuple[float | None, str]:
    """
    实盘开仓（买）用：优先取期权实时卖一（depth 第一档 ask），其次 option_quote / quote 上的 ask 字段，
    最后回退 last_done。
    """
    sym = str(symbol or "").strip().upper()
    if not sym or quote_ctx is None:
        return None, "none"

    px, tag = _fetch_option_best_ask_from_context(quote_ctx, sym)
    if px is not None and tag != "none":
        return px, tag
    try:
        info = get_global_longbridge_quote_context(market_data_fallback_owner_id)
    except Exception:
        info = None
    if info is not None and info.quote_ctx is not quote_ctx:
        px, tag = _fetch_option_best_ask_from_context(info.quote_ctx, sym)
        if px is not None and tag != "none":
            return px, f"longbridge_global_{tag}"
    return None, "none"


def _attach_option_chain_quotes(
    rows: list[dict[str, Any]],
    quote_ctx: Any,
    *,
    market_data_fallback_owner_id: str | None = None,
) -> bool:
    syms: list[str] = []
    for row in rows:
        cs = row.get("call_symbol")
        ps = row.get("put_symbol")
        if cs:
            syms.append(str(cs))
        if ps:
            syms.append(str(ps))
    qmap, used_fallback = _fetch_quote_map_with_global_fallback(
        quote_ctx,
        syms,
        fallback_owner_id=market_data_fallback_owner_id,
    )
    for row in rows:
        cs = row.get("call_symbol")
        ps = row.get("put_symbol")
        row["call_quote"] = qmap.get(str(cs)) if cs else None
        row["put_quote"] = qmap.get(str(ps)) if ps else None
    return used_fallback


def fetch_option_chain(
    quote_ctx: Any,
    symbol: str,
    expiry_date: str | None = None,
    min_strike: float | None = None,
    max_strike: float | None = None,
    standard_only: bool = False,
    limit: int = 200,
    offset: int = 0,
    market_data_fallback_owner_id: str | None = None,
) -> dict[str, Any]:
    def _fallback_quote_context() -> Any | None:
        try:
            info = get_global_longbridge_quote_context(market_data_fallback_owner_id)
        except Exception:
            return None
        if info is None or info.quote_ctx is quote_ctx:
            return None
        return info.quote_ctx

    source = "broker"
    chain_quote_ctx = quote_ctx
    try:
        expiries = broker_service.get_option_chain_expiry_dates(chain_quote_ctx, symbol)
    except Exception as primary_error:
        fallback_ctx = _fallback_quote_context()
        if fallback_ctx is None:
            raise primary_error
        chain_quote_ctx = fallback_ctx
        source = "longbridge_global_option_chain_fallback"
        expiries = broker_service.get_option_chain_expiry_dates(chain_quote_ctx, symbol)
    if not expiries and chain_quote_ctx is quote_ctx:
        fallback_ctx = _fallback_quote_context()
        if fallback_ctx is not None:
            try:
                fallback_expiries = broker_service.get_option_chain_expiry_dates(fallback_ctx, symbol)
                if fallback_expiries:
                    chain_quote_ctx = fallback_ctx
                    source = "longbridge_global_option_chain_fallback"
                    expiries = fallback_expiries
            except Exception:
                pass
    if not expiries:
        return {"symbol": symbol, "expiries": [], "options": [], "source": source}
    if expiry_date:
        target = date.fromisoformat(expiry_date)
    else:
        target = min(expiries)
    try:
        chain_items = broker_service.get_option_chain_by_date(chain_quote_ctx, symbol, target)
    except Exception as primary_error:
        fallback_ctx = _fallback_quote_context() if chain_quote_ctx is quote_ctx else None
        if fallback_ctx is None:
            raise primary_error
        chain_quote_ctx = fallback_ctx
        source = "longbridge_global_option_chain_fallback"
        expiries = broker_service.get_option_chain_expiry_dates(chain_quote_ctx, symbol)
        target = date.fromisoformat(expiry_date) if expiry_date else min(expiries)
        chain_items = broker_service.get_option_chain_by_date(chain_quote_ctx, symbol, target)
    rows: list[dict[str, Any]] = []
    for item in chain_items:
        strike = float(item.price) if getattr(item, "price", None) is not None else None
        standard = bool(getattr(item, "standard", False))
        if standard_only and not standard:
            continue
        if min_strike is not None and strike is not None and strike < float(min_strike):
            continue
        if max_strike is not None and strike is not None and strike > float(max_strike):
            continue
        rows.append(
            {
                "expiry_date": target.isoformat(),
                "strike_price": strike,
                "call_symbol": getattr(item, "call_symbol", None),
                "put_symbol": getattr(item, "put_symbol", None),
                "standard": standard,
            }
        )
    rows.sort(key=lambda x: (x["strike_price"] is None, x["strike_price"]))
    total = len(rows)
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    data = rows[off : off + lim]
    quote_fallback = _attach_option_chain_quotes(
        data,
        chain_quote_ctx,
        market_data_fallback_owner_id=market_data_fallback_owner_id,
    )
    return {
        "symbol": symbol,
        "expiry_date": target.isoformat(),
        "expiries": [d.isoformat() for d in expiries],
        "pagination": {"offset": off, "limit": lim, "total": total, "has_more": (off + lim) < total},
        "source": source,
        "market_data_fallback": source.startswith("longbridge_global_") or bool(quote_fallback),
        "options": data,
    }


def submit_option_single_leg(
    trade_ctx: Any,
    symbol: str,
    side: OptionSide,
    contracts: int,
    price: float | None = None,
) -> dict[str, Any]:
    from longbridge.openapi import OrderSide, OrderType, TimeInForceType

    if contracts <= 0:
        raise ValueError("contracts 必须 > 0")
    resp = broker_service.submit_order(
        trade_ctx,
        symbol=symbol,
        order_type=OrderType.LO if price else OrderType.MO,
        side=OrderSide.Buy if side == "buy" else OrderSide.Sell,
        submitted_quantity=contracts,
        time_in_force=TimeInForceType.Day,
        submitted_price=(None if not price else Decimal(str(price))),
    )
    return {"order_id": resp.order_id, "symbol": symbol, "side": side, "contracts": contracts, "price": price}


def submit_option_multi_leg(
    trade_ctx: Any,
    legs: list[OptionLeg],
) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    attempted: list[dict[str, Any]] = []
    for index, leg in enumerate(legs):
        attempt = {
            "index": index,
            "symbol": leg.symbol,
            "side": leg.side,
            "contracts": leg.contracts,
            "price": leg.price or None,
        }
        attempted.append(attempt)
        try:
            submitted = submit_option_single_leg(trade_ctx, leg.symbol, leg.side, leg.contracts, leg.price or None)
            results.append({**submitted, "index": index, "status": "submitted"})
        except Exception as e:
            # A broker timeout/transport error can happen after acceptance. Keep
            # the attempted leg and classify its outcome as unknown; callers
            # must reconcile against broker orders before retrying.
            errors.append({**attempt, "status": "unknown", "error": str(e)})
            break
    state = "submitted" if not errors else ("partial" if results else "unknown")
    return {
        "ok": not errors,
        "execution_state": state,
        "legs_attempted": attempted,
        "legs_submitted": results,
        "unknown_legs": errors,
        "errors": errors,
    }


def get_option_positions(trade_ctx: Any, quote_ctx: Any) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for ch in broker_service.get_stock_positions(trade_ctx).channels:
        for pos in ch.positions:
            symbol = str(pos.symbol)
            if not _is_option_symbol(symbol):
                continue
            cur = 0.0
            try:
                q = broker_service.get_quotes(quote_ctx, [symbol])
                if q:
                    cur = float(q[0].last_done)
            except Exception:
                cur = 0.0
            qty = float(pos.quantity)
            cost = float(pos.cost_price)
            pnl = qty * (cur - cost)
            items.append(
                {
                    "symbol": symbol,
                    "quantity": qty,
                    "cost_price": cost,
                    "current_price": cur,
                    "pnl": round(pnl, 2),
                }
            )
    return {"positions": items, "count": len(items)}


def _order_float(row: Any, *names: str) -> float:
    for name in names:
        val = getattr(row, name, None)
        if val not in (None, ""):
            return _to_float(val, 0.0)
    raw = getattr(row, "raw", None)
    if isinstance(raw, dict):
        for name in names:
            val = raw.get(name)
            if val not in (None, ""):
                return _to_float(val, 0.0)
    return 0.0


def _order_optional_float(row: Any, *names: str) -> float | None:
    """Read a numeric broker field without collapsing missing into zero."""
    value = _row_value(row, *names)
    if value in (None, ""):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _option_order_query_date(value: str | date | datetime | None, *, field_name: str) -> date | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except Exception as exc:
        raise ValueError(f"{field_name} must be an ISO date (YYYY-MM-DD)") from exc


def _option_order_payload(o: Any) -> dict[str, Any]:
    symbol = str(_row_value(o, "symbol") or "")
    fee_amount = _order_optional_float(
        o,
        "fee_amount",
        "fee_usd",
        "total_fee",
        "total_fees",
        "fee",
        "fees",
        "commission",
        "commission_fee",
    )
    return {
        "order_id": _row_value(o, "order_id", "orderId", "id"),
        "symbol": symbol,
        "side": str(_row_value(o, "side") or ""),
        "quantity": _order_float(o, "quantity", "submitted_quantity", "submittedQuantity"),
        "price": _order_float(o, "price", "submitted_price", "submittedPrice") or None,
        "status": str(_row_value(o, "status") or ""),
        "filled_quantity": _order_float(
            o,
            "filled_quantity",
            "filled_qty",
            "executed_quantity",
            "dealt_quantity",
            "filledQuantity",
            "filledQty",
        ),
        "avg_fill_price": _order_float(
            o,
            "avg_fill_price",
            "average_fill_price",
            "executed_price",
            "dealt_avg_price",
            "filledPrice",
            "avgFilledPrice",
        ),
        "filled_at": _row_value(o, "filled_at", "executed_at", "updated_at"),
        "execution_id": _row_value(o, "execution_id", "executionId", "exec_id", "execId"),
        "fill_id": _row_value(o, "fill_id", "fillId", "deal_id", "dealId", "trade_id", "tradeId"),
        "fee_amount": fee_amount,
        "fee": fee_amount,
        "fee_currency": _row_value(o, "fee_currency", "feeCurrency", "commission_currency", "commissionCurrency"),
        "currency": _row_value(o, "currency", "settlement_currency", "currency_code", "currencyCode"),
        "fee_status": _row_value(o, "fee_status", "feeStatus"),
        "updated_at": _row_value(o, "updated_at", "updatedAt"),
        "created_at": _row_value(o, "created_at", "createdAt", "submitted_at"),
    }


def _option_order_status(value: Any) -> str:
    text = str(value or "").rsplit(".", 1)[-1].strip()
    key = text.rsplit(".", 1)[-1].replace("_", "").replace(" ", "").lower()
    if key == "filled":
        return "Filled"
    if key in {"partialfilled", "partiallyfilled"}:
        return "PartialFilled"
    if key in {"canceled", "cancelled"}:
        return "Canceled"
    if key == "new":
        return "New"
    return text


def get_option_orders(
    trade_ctx: Any,
    status: str = "all",
    from_date: str | date | datetime | None = None,
    to_date: str | date | datetime | None = None,
) -> dict[str, Any]:
    from api.services.order_query_service import order_status_matches
    allowed = {"active": {"New", "PartialFilled"}, "filled": {"Filled"}, "cancelled": {"Canceled"}}.get(status)
    query_from = _option_order_query_date(from_date, field_name="from_date")
    query_to = _option_order_query_date(to_date, field_name="to_date")
    history_requested = query_from is not None or query_to is not None
    if history_requested:
        query_from = query_from or query_to
        query_to = query_to or query_from
        if query_from is None or query_to is None or query_from > query_to:
            raise ValueError("from_date must be earlier than or equal to to_date")
        source_orders = _iter_option_orders_for_range(
            trade_ctx,
            from_date=query_from,
            to_date=query_to,
            tz_name="America/New_York",
        )
    else:
        source_orders = broker_service.get_today_orders(trade_ctx)

    orders: list[dict[str, Any]] = []
    order_indexes: dict[str, int] = {}
    for o in source_orders:
        payload = _option_order_payload(o)
        symbol = str(payload["symbol"])
        if not _is_option_symbol(symbol):
            continue
        s = _option_order_status(payload["status"])
        payload["status"] = s
        if not order_status_matches(s, status):
            continue
        order_id = str(payload.get("order_id") or "").strip()
        if order_id and order_id in order_indexes:
            continue
        if order_id:
            order_indexes[order_id] = len(orders)
        orders.append(payload)

    if history_requested and (allowed is None or "Filled" in allowed):
        execution_groups: dict[str, dict[str, Any]] = {}
        for execution in _iter_option_executions_for_range(
            trade_ctx,
            from_date=query_from,
            to_date=query_to,
            tz_name="America/New_York",
            order_rows=source_orders,
        ):
            order_id = str(execution.get("order_id") or "").strip()
            key = order_id or "|".join(
                str(execution.get(name) or "") for name in ("symbol", "side", "ts", "price", "qty")
            )
            qty = max(0.0, _to_float(execution.get("qty"), 0.0))
            price = max(0.0, _to_float(execution.get("price"), 0.0))
            if qty <= 0 or price <= 0:
                continue
            group = execution_groups.setdefault(
                key,
                {
                    "order_id": order_id or None,
                    "symbol": str(execution.get("symbol") or ""),
                    "side": str(execution.get("side") or ""),
                    "quantity": 0.0,
                    "price": None,
                    "status": "Filled",
                    "filled_quantity": 0.0,
                    "avg_fill_price": 0.0,
                    "filled_at": 0,
                    "updated_at": None,
                    "created_at": None,
                    "_filled_notional": 0.0,
                },
            )
            group["filled_quantity"] += qty
            group["quantity"] = group["filled_quantity"]
            group["_filled_notional"] += qty * price
            group["avg_fill_price"] = group["_filled_notional"] / group["filled_quantity"]
            group["filled_at"] = max(_to_epoch_seconds(group.get("filled_at"), 0), _to_epoch_seconds(execution.get("ts"), 0))

        for execution_order in execution_groups.values():
            execution_order.pop("_filled_notional", None)
            order_id = str(execution_order.get("order_id") or "").strip()
            existing_index = order_indexes.get(order_id) if order_id else None
            if existing_index is None:
                orders.append(execution_order)
                if order_id:
                    order_indexes[order_id] = len(orders) - 1
                continue
            existing = orders[existing_index]
            existing["status"] = "Filled"
            existing["filled_quantity"] = max(
                _to_float(existing.get("filled_quantity"), 0.0),
                _to_float(execution_order.get("filled_quantity"), 0.0),
            )
            existing["quantity"] = max(
                _to_float(existing.get("quantity"), 0.0),
                _to_float(execution_order.get("quantity"), 0.0),
            )
            existing["avg_fill_price"] = execution_order["avg_fill_price"]
            existing["filled_at"] = execution_order["filled_at"]

    return {
        "orders": orders,
        "count": len(orders),
        "query_mode": "history" if history_requested else "today",
        "from_date": query_from.isoformat() if query_from else None,
        "to_date": query_to.isoformat() if query_to else None,
    }


def _normalize_side(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if "buy" in s:
        return "buy"
    if "sell" in s:
        return "sell"
    return s


def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or v == "":
            return default
        return float(v)
    except Exception:
        return default


def _to_int(v: Any, default: int = 0) -> int:
    try:
        if v is None or v == "":
            return default
        return int(float(v))
    except Exception:
        return default


def _to_epoch_seconds(v: Any, default: int = 0) -> int:
    if v is None or v == "":
        return default
    try:
        if isinstance(v, datetime):
            dt = v if v.tzinfo is not None else v.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        if isinstance(v, date):
            return int(datetime.combine(v, datetime.min.time(), tzinfo=timezone.utc).timestamp())
    except Exception:
        return default
    try:
        n = float(v)
        if abs(n) > 1_000_000_000_000_000:
            n = n / 1_000_000_000
        elif abs(n) > 1_000_000_000_000:
            n = n / 1_000
        return int(n)
    except Exception:
        pass
    s = str(v or "").strip()
    if not s:
        return default
    try:
        raw = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(raw.replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        pass
    try:
        dt = datetime.combine(date.fromisoformat(s[:10]), datetime.min.time(), tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return default


def _to_date_key(ts: Any, tz_name: str) -> str:
    sec = _to_epoch_seconds(ts, 0)
    if sec <= 0:
        return ""
    try:
        tz = ZoneInfo(tz_name or "America/New_York")
    except Exception:
        tz = timezone.utc
    dt = datetime.fromtimestamp(sec, tz)
    return dt.date().isoformat()


def _extract_charge_total_amount(detail_obj: Any) -> float:
    cd = getattr(detail_obj, "charge_detail", None)
    if cd is None and isinstance(detail_obj, dict):
        cd = detail_obj.get("charge_detail")
    if cd is None:
        return 0.0
    if isinstance(cd, dict):
        return max(0.0, _to_float(cd.get("total_amount"), 0.0))
    return max(0.0, _to_float(getattr(cd, "total_amount", 0.0), 0.0))


def _row_value(row: Any, *names: str) -> Any:
    for name in names:
        val = getattr(row, name, None)
        if val not in (None, ""):
            return val
    if isinstance(row, dict):
        for name in names:
            val = row.get(name)
            if val not in (None, ""):
                return val
    raw = getattr(row, "raw", None)
    if isinstance(raw, dict):
        for name in names:
            val = raw.get(name)
            if val not in (None, ""):
                return val
    return None


def _row_bool(row: Any, *names: str) -> bool:
    val = _row_value(row, *names)
    if isinstance(val, bool):
        return val
    text = str(val or "").strip().lower()
    return text in {"1", "true", "yes", "y", "on"}


def _account_context_matches(row: dict[str, Any], context: dict[str, str] | None) -> bool:
    ctx = context if isinstance(context, dict) else {}
    if not ctx:
        return True
    matched = False
    for key in ("owner_id", "account_id", "broker_provider"):
        want = str(ctx.get(key) or "").strip().lower()
        got = str(row.get(key) or "").strip().lower()
        if want and got and got != want:
            return False
        if want and got:
            matched = True
    return matched


def _is_dry_run_row(row: dict[str, Any]) -> bool:
    if not isinstance(row, dict):
        return False
    oid = str(row.get("order_id") or "").strip().lower()
    event = str(row.get("event") or "").strip().lower()
    status = str(row.get("order_status") or row.get("status") or "").strip().lower()
    source = str(row.get("source") or "").strip().lower()
    return (
        bool(row.get("dry_run"))
        or oid.startswith("dry_run:")
        or event.endswith("_dry_run")
        or "dry_run" in status
        or "dry_run" in source
    )


_OPTION_ACTUAL_FILL_PRICE_FIELDS = (
    "avg_fill_price",
    "average_fill_price",
    "avg_filled_price",
    "avgFilledPrice",
    "averageFilledPrice",
    "filled_avg_price",
    "filled_average_price",
    "filled_price",
    "filledPrice",
    "executed_price",
    "execution_price",
    "dealt_avg_price",
    "dealt_price",
    "deal_price",
    "trade_price",
    "fill_price",
    "last_fill_price",
)


def _option_execution_price(
    row: Any,
    *fallback_rows: Any,
    allow_generic_price: bool = True,
    generic_price_is_actual: bool = False,
) -> tuple[float, bool]:
    sources = (row,) + tuple(fallback_rows)
    for source in sources:
        price = max(0.0, _to_float(_row_value(source, *_OPTION_ACTUAL_FILL_PRICE_FIELDS), 0.0))
        if price > 0:
            return price, True
    if allow_generic_price:
        for source in sources:
            price = max(0.0, _to_float(_row_value(source, "price"), 0.0))
            if price > 0:
                return price, bool(generic_price_is_actual)
    return 0.0, False


def _order_in_date_range(row: Any, *, from_date: date, to_date: date, tz_name: str) -> bool:
    raw_ts = _row_value(
        row,
        "executed_at",
        "filled_at",
        "updated_at",
        "submitted_at",
        "created_at",
        "time",
        "timestamp",
    )
    if raw_ts in (None, ""):
        return True
    day_key = _to_date_key(raw_ts, tz_name)
    if not day_key:
        return True
    return from_date.isoformat() <= day_key <= to_date.isoformat()


def _iter_option_orders_for_range(
    trade_ctx: Any,
    *,
    from_date: date,
    to_date: date,
    tz_name: str,
) -> list[Any]:
    """
    尽可能获取可用期权订单集合：
    1) today_orders（稳定）
    2) history_orders（若 SDK 版本支持）
    """
    out: list[Any] = []
    if trade_ctx is None:
        return out
    seen: set[str] = set()

    def _add(rows: Any) -> None:
        if not rows:
            return
        for o in rows:
            oid = str(_row_value(o, "order_id", "orderId", "entrustId", "id") or "")
            sym = str(_row_value(o, "symbol", "stock_code", "stockCode", "mktStockCode") or "")
            if not oid or oid in seen or not _is_option_symbol(sym):
                continue
            if not _order_in_date_range(o, from_date=from_date, to_date=to_date, tz_name=tz_name):
                continue
            seen.add(oid)
            out.append(o)

    try:
        _add(broker_service.get_today_orders(trade_ctx))
    except Exception:
        pass

    try:
        _add(broker_service.get_orders_for_range(trade_ctx, from_date=from_date, to_date=to_date))
    except Exception:
        pass

    fn = getattr(trade_ctx, "history_orders", None)
    if callable(fn):
        try:
            query_tz = ZoneInfo(tz_name or "America/New_York")
        except Exception:
            query_tz = timezone.utc
        start_dt = datetime.combine(from_date, datetime.min.time(), tzinfo=query_tz)
        end_dt = datetime.combine(to_date + timedelta(days=1), datetime.min.time(), tzinfo=query_tz) - timedelta(seconds=1)
        start_ts = int(start_dt.replace(tzinfo=timezone.utc).timestamp())
        end_ts = int(end_dt.replace(tzinfo=timezone.utc).timestamp())
        for call in (
            lambda: fn(status="Filled", start_at=start_dt, end_at=end_dt),
            lambda: fn(start_at=start_dt, end_at=end_dt),
            lambda: fn(status="Filled", start_at=start_ts, end_at=end_ts),
            lambda: fn(start_at=start_ts, end_at=end_ts),
            lambda: fn(status="Filled"),
            lambda: fn(),
        ):
            try:
                _add(call())
                break
            except Exception:
                continue
    return out


def _iter_option_executions_for_range(
    trade_ctx: Any,
    *,
    from_date: date,
    to_date: date,
    tz_name: str = "America/New_York",
    order_rows: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """
    直接读取成交明细（history/today），用于订单接口不可用时的兜底。
    """
    out: list[dict[str, Any]] = []
    if trade_ctx is None:
        return out
    hist_fn = getattr(trade_ctx, "history_executions", None)
    today_fn = getattr(trade_ctx, "today_executions", None)
    if order_rows is None:
        try:
            order_rows = _iter_option_orders_for_range(
                trade_ctx,
                from_date=from_date,
                to_date=to_date,
                tz_name=tz_name,
            )
        except Exception:
            order_rows = []
    order_sides = {
        str(_row_value(row, "order_id", "orderId", "id") or "").strip(): _normalize_side(_row_value(row, "side"))
        for row in order_rows or []
        if str(_row_value(row, "order_id", "orderId", "id") or "").strip()
    }

    def _norm_row(x: Any) -> dict[str, Any] | None:
        oid = str(_row_value(x, "order_id") or "").strip()
        sym = str(_row_value(x, "symbol") or "").strip().upper()
        if not _is_option_symbol(sym):
            return None
        side = _normalize_side(_row_value(x, "side")) or order_sides.get(oid, "")
        qty = max(
            0,
            _to_int(
                _row_value(
                    x,
                    "quantity",
                    "qty",
                    "executed_quantity",
                    "filled_quantity",
                    "filled_qty",
                    "dealt_quantity",
                    "deal_quantity",
                    "filledQuantity",
                    "filledQty",
                    "dealQuantity",
                ),
                0,
            ),
        )
        price, price_is_actual = _option_execution_price(x, generic_price_is_actual=True)
        ts = _to_epoch_seconds(
            _row_value(x, "trade_done_at", "time", "created_at", "updated_at", "executed_at", "timestamp"),
            0,
        )
        if ts <= 0:
            ts = _to_epoch_seconds(_row_value(x, "created_at"), 0)
        if not sym or side not in {"buy", "sell"} or qty <= 0 or price <= 0 or ts <= 0:
            return None
        out = {"symbol": sym, "side": side, "qty": qty, "price": price, "price_is_actual": price_is_actual, "ts": ts}
        if oid:
            out["order_id"] = oid
        return out

    if callable(hist_fn):
        try:
            query_tz = ZoneInfo(tz_name or "America/New_York")
        except Exception:
            query_tz = timezone.utc
        start_dt = datetime.combine(from_date, datetime.min.time(), tzinfo=query_tz)
        end_dt = datetime.combine(to_date + timedelta(days=1), datetime.min.time(), tzinfo=query_tz) - timedelta(seconds=1)
        for call in (
            lambda: hist_fn(start_at=start_dt, end_at=end_dt),
            lambda: hist_fn(start_at=int(start_dt.replace(tzinfo=timezone.utc).timestamp()), end_at=int(end_dt.replace(tzinfo=timezone.utc).timestamp())),
            lambda: hist_fn(),
        ):
            try:
                rows = call() or []
                for r in rows:
                    n = _norm_row(r)
                    if n:
                        out.append(n)
                if out:
                    break
            except Exception:
                continue

    if callable(today_fn):
        try:
            rows = today_fn() or []
            for r in rows:
                n = _norm_row(r)
                if n:
                    out.append(n)
        except Exception:
            pass
    return out


def _iter_option_executions_from_worker_logs(
    *,
    from_date: date,
    to_date: date,
    tz_name: str,
    symbol_query: str | None = None,
    owner_id: str | None = None,
    account_context: dict[str, str] | None = None,
    include_dry_run: bool = False,
) -> list[dict[str, Any]]:
    """
    从 0DTE / 1DTE / 股票期权中长线 worker 日志提取期权成交（提交价口径）。
    仅在 API 不可用时兜底。
    """
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    owner = "".join(ch for ch in str(owner_id or "").strip().lower() if ch.isalnum() or ch in {"_", "-"})[:80]
    files: list[tuple[str, str]] = []
    for sub in ("qqq_0dte", "qqq_1dte", "stock_options_swing"):
        if owner:
            files.append(
                (
                    os.path.join(root, "data", "owners", owner, sub, "live_worker_decision_tail.jsonl"),
                    os.path.join(root, "data", "owners", owner, sub, "live_worker_execution_ledger.jsonl"),
                )
            )
        files.append(
            (
                os.path.join(root, "data", sub, "live_worker_decision_tail.jsonl"),
                os.path.join(root, "data", sub, "live_worker_execution_ledger.jsonl"),
            )
        )
    sym_q = str(symbol_query or "").strip().upper()
    seen_keys: set[tuple[str, str, int, int, int, str]] = set()
    seen_order_keys: set[tuple[str, str, str]] = set()
    out: list[dict[str, Any]] = []
    pending_ledger_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    stats = {
        "paths_scanned": [],
        "paths_existing": [],
        "rows_seen": 0,
        "rows_filtered_context": 0,
        "rows_filtered_dry_run": 0,
        "rows_added": 0,
    }

    def _parse_iso_ts(v: Any) -> int:
        s = str(v or "").strip()
        if not s:
            return 0
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            return 0

    def _path_context(ledger_path: str) -> dict[str, str]:
        out: dict[str, str] = {}
        marker = os.path.normcase(os.path.join("data", "owners", owner))
        if owner and marker in os.path.normcase(os.path.abspath(ledger_path)):
            out["owner_id"] = owner
        return out

    def _append_leg(leg: dict[str, Any], ts: int, ledger_path: str, *, from_ledger: bool = False) -> None:
        stats["rows_seen"] += 1
        leg = dict(leg)
        for key, value in _path_context(ledger_path).items():
            if not str(leg.get(key) or "").strip():
                leg[key] = value
        if not include_dry_run and _is_dry_run_row(leg):
            stats["rows_filtered_dry_run"] += 1
            return
        if not _account_context_matches(leg, account_context):
            stats["rows_filtered_context"] += 1
            return
        oid = str(leg.get("order_id") or "").strip()
        sym = str(leg.get("symbol") or "").strip().upper()
        side = _normalize_side(leg.get("side"))
        qty = max(0, _to_int(leg.get("contracts"), 0))
        price = max(0.0, _to_float(leg.get("price"), 0.0))
        if not oid:
            return
        if not sym or not _is_option_symbol(sym):
            return
        if sym_q and sym_q not in sym:
            return
        if side not in {"buy", "sell"} or qty <= 0 or price <= 0 or ts <= 0:
            return
        order_key = (oid, sym, side)
        if order_key in seen_order_keys:
            return
        day_key = _to_date_key(ts, tz_name)
        if not day_key or not (from_date.isoformat() <= day_key <= to_date.isoformat()):
            return
        key = (oid, sym, qty, int(round(price * 10000)), ts, side)
        if key in seen_keys:
            return
        seen_keys.add(key)
        seen_order_keys.add(order_key)
        out.append({"order_id": oid, "symbol": sym, "side": side, "qty": qty, "price": price, "ts": ts})
        stats["rows_added"] += 1
        if not from_ledger:
            pending_ledger_rows[ledger_path].append(
                {
                    "at": datetime.now(timezone.utc).isoformat(),
                    "order_id": oid,
                    "symbol": sym,
                    "side": side,
                    "contracts": qty,
                    "price": price,
                    "ts": ts,
                    **{k: leg.get(k) for k in ("owner_id", "account_id", "broker_provider") if leg.get(k)},
                }
            )

    def _parse_ledger(ledger_fp: str) -> None:
        stats["paths_scanned"].append(ledger_fp)
        if not os.path.isfile(ledger_fp):
            return
        stats["paths_existing"].append(ledger_fp)
        try:
            with open(ledger_fp, "r", encoding="utf-8") as f:
                for line in f:
                    ln = line.strip()
                    if not ln:
                        continue
                    try:
                        row = json.loads(ln)
                    except Exception:
                        continue
                    if not isinstance(row, dict):
                        continue
                    ts = _to_int(row.get("ts"), 0)
                    if ts <= 0:
                        ts = _parse_iso_ts(row.get("at"))
                    _append_leg(
                        {
                            "order_id": row.get("order_id"),
                            "symbol": row.get("symbol"),
                            "side": row.get("side"),
                            "contracts": row.get("contracts"),
                            "price": row.get("price"),
                            "dry_run": row.get("dry_run"),
                            "event": row.get("event"),
                            "source": row.get("source"),
                            "order_status": row.get("order_status"),
                            "owner_id": row.get("owner_id"),
                            "account_id": row.get("account_id"),
                            "broker_provider": row.get("broker_provider"),
                        },
                        ts,
                        ledger_fp,
                        from_ledger=True,
                    )
        except Exception:
            return

    def _extract_order_legs_from_response(resp: Any) -> list[dict[str, Any]]:
        if not isinstance(resp, dict):
            return []
        legs: list[dict[str, Any]] = []
        mode = str(resp.get("mode") or "").strip().lower()
        if mode == "single_leg":
            order = resp.get("order")
            if isinstance(order, dict):
                legs.append(order)
        result = resp.get("result")
        if isinstance(result, dict):
            submitted = result.get("legs_submitted")
            if isinstance(submitted, list):
                legs.extend([x for x in submitted if isinstance(x, dict)])
        submitted = resp.get("legs_submitted")
        if isinstance(submitted, list):
            legs.extend([x for x in submitted if isinstance(x, dict)])
        return legs

    def _parse_swing_event_row(row: dict[str, Any], ledger_fp: str) -> None:
        event = str(row.get("event") or "").strip()
        if event not in {"entry_submitted", "entry_partial_submitted", "exit_submitted", "spread_closed"}:
            return
        ts = _to_int(row.get("ts"), 0)
        if ts <= 0:
            ts = _parse_iso_ts(row.get("at"))
        if ts <= 0:
            return
        legs = _extract_order_legs_from_response(row.get("response"))
        if not legs:
            order = row.get("order")
            if isinstance(order, dict):
                legs = _extract_order_legs_from_response(order)
        if not legs:
            return
        for leg in legs:
            _append_leg({**row, **leg}, ts, ledger_fp, from_ledger=True)

    for _, ledger_fp in files:
        _parse_ledger(ledger_fp)

    for _, ledger_fp in files:
        if not os.path.isfile(ledger_fp) or "stock_options_swing" not in ledger_fp:
            continue
        try:
            with open(ledger_fp, "r", encoding="utf-8") as f:
                for line in f:
                    ln = line.strip()
                    if not ln:
                        continue
                    try:
                        row = json.loads(ln)
                    except Exception:
                        continue
                    if isinstance(row, dict):
                        _parse_swing_event_row(row, ledger_fp)
        except Exception:
            continue

    for fp, ledger_fp in files:
        if not os.path.isfile(fp):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                for line in f:
                    ln = line.strip()
                    if not ln:
                        continue
                    try:
                        row = json.loads(ln)
                    except Exception:
                        continue
                    if not isinstance(row, dict):
                        continue
                    action = row.get("action") if isinstance(row.get("action"), dict) else {}
                    if not action or not bool(action.get("ok", False)):
                        continue
                    detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
                    order = detail.get("order") if isinstance(detail.get("order"), dict) else {}
                    ts = _parse_iso_ts(row.get("at"))
                    mode = str(order.get("mode") or "").strip().lower()
                    if mode == "single_leg":
                        single = order.get("order") if isinstance(order.get("order"), dict) else {}
                        _append_leg({**row, **single}, ts, ledger_fp)
                    elif mode == "multi_leg":
                        result = order.get("result") if isinstance(order.get("result"), dict) else {}
                        legs = result.get("legs_submitted") if isinstance(result.get("legs_submitted"), list) else []
                        for leg in legs:
                            if isinstance(leg, dict):
                                _append_leg({**row, **leg}, ts, ledger_fp)
        except Exception:
            continue

    for ledger_fp, rows in pending_ledger_rows.items():
        if not rows:
            continue
        try:
            parent = os.path.dirname(ledger_fp)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(ledger_fp, "a", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r, ensure_ascii=False, default=str))
                    f.write("\n")
        except Exception:
            continue
    setattr(_iter_option_executions_from_worker_logs, "_last_debug", dict(stats))
    return out


def _estimate_fee_per_contract(side: str, contracts: int) -> float:
    qty = max(1, int(contracts))
    try:
        est = estimate_us_option_order_fee(side=("sell" if str(side).lower() == "sell" else "buy"), contracts=qty)
        total_fee = float((est or {}).get("total_fee") or 0.0)
        return max(0.0, total_fee / qty)
    except Exception:
        return 0.0


def _pnl_calendar_cache_path(
    *,
    owner_id: str | None,
    account_context: dict[str, str] | None,
    symbol_query: str | None,
) -> str | None:
    ctx = account_context if isinstance(account_context, dict) else {}

    def _safe(value: Any, fallback: str = "") -> str:
        text = "".join(ch for ch in str(value or "").strip().lower() if ch.isalnum() or ch in {"_", "-"})
        return text[:80] or fallback

    owner = _safe(ctx.get("owner_id") or owner_id)
    account = _safe(ctx.get("account_id"))
    if not owner or not account:
        return None
    broker = _safe(ctx.get("broker_provider"), "broker")
    symbol = _safe(symbol_query, "all")
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    return os.path.join(root, "data", "owners", owner, "options", f"pnl_calendar__{broker}__{account}__{symbol}.json")


def _read_pnl_calendar_cache(cache_path: str | None) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    if not cache_path:
        return {}, {}
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        rows = {
            str(row.get("date")): dict(row)
            for row in (payload.get("days") if isinstance(payload, dict) else []) or []
            if isinstance(row, dict) and row.get("date")
        }
        raw_details = payload.get("details_by_date") if isinstance(payload, dict) else {}
        details = {str(k): list(v) for k, v in raw_details.items() if isinstance(v, list)} if isinstance(raw_details, dict) else {}
        return rows, details
    except Exception:
        return {}, {}


def _pnl_calendar_days_between(start: date, end: date) -> list[str]:
    out: list[str] = []
    cursor = start
    while cursor <= end:
        out.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return out


def _native_currency(symbol: Any, explicit_currency: Any = None) -> str:
    """Keep native-currency PnL separate unless a trusted FX conversion is supplied."""
    currency = str(explicit_currency or "").strip().upper()
    if currency:
        return currency
    suffix = str(symbol or "").strip().upper().rsplit(".", 1)[-1]
    return {"US": "USD", "HK": "HKD", "SH": "CNY", "SZ": "CNY", "SG": "SGD"}.get(suffix, "") or "UNKNOWN"


def _currency_amounts_add(target: dict[str, float], currency: str, amount: float) -> None:
    key = str(currency or "UNKNOWN").strip().upper() or "UNKNOWN"
    target[key] = float(target.get(key) or 0.0) + float(amount or 0.0)


def _currency_amounts_clean(values: dict[str, Any] | None) -> dict[str, float]:
    return {
        str(currency).strip().upper(): round(_to_float(amount, 0.0), 4)
        for currency, amount in (values or {}).items()
        if str(currency).strip()
    }


def _currency_amounts_sum(*groups: dict[str, Any] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    for group in groups:
        for currency, amount in (group or {}).items():
            _currency_amounts_add(out, str(currency), _to_float(amount, 0.0))
    return _currency_amounts_clean(out)


def _single_currency_amount(values: dict[str, Any] | None) -> float | None:
    clean = _currency_amounts_clean(values)
    return next(iter(clean.values())) if len(clean) == 1 else None


def _pnl_calendar_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total_pnl = sum(float(row.get("realized_pnl") or 0.0) for row in rows)
    total_cost = sum(float(row.get("realized_cost") or 0.0) for row in rows)
    return {
        "total_realized_pnl": round(total_pnl, 4),
        "total_realized_return_pct": round(total_pnl / total_cost * 100.0, 4) if total_cost > 0 else None,
        "total_closed_contracts": int(sum(int(row.get("closed_contracts") or 0) for row in rows)),
        "total_trades": int(sum(int(row.get("trades") or 0) for row in rows)),
    }


def _merge_pnl_calendar_cache(
    *,
    cache_path: str | None,
    rows: list[dict[str, Any]],
    details_by_date: dict[str, list[dict[str, Any]]],
    requested_from: date | None = None,
    requested_to: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], int]:
    if not cache_path:
        return rows, details_by_date, 0
    with _PNL_CALENDAR_CACHE_LOCK:
        cached_rows, cached_details = _read_pnl_calendar_cache(cache_path)

        fallback_days = 0
        for row in rows:
            day = str(row.get("date") or "")
            old = cached_rows.get(day)
            # Stock calendar V2 stores amounts by native currency. A V1 row may
            # contain a USD/HKD raw sum, so it must never be restored as a fallback.
            if row.get("currency_breakdown_version") == 2 and old and old.get("currency_breakdown_version") != 2:
                old = None
            current_rank = (int(row.get("closed_contracts") or 0), int(row.get("trades") or 0))
            old_rank = (
                int(old.get("closed_contracts") or 0),
                int(old.get("trades") or 0),
            ) if old else (-1, -1)
            if old and (current_rank[0] < old_rank[0] or current_rank[1] < old_rank[1]):
                fallback_days += 1
                continue
            merged_row = dict(row)
            if old and row.get("currency_breakdown_version") == 2:
                if old.get("floating_pnl_by_currency") and not merged_row.get("floating_pnl_by_currency"):
                    merged_row["floating_pnl_by_currency"] = old.get("floating_pnl_by_currency")
                    merged_row["total_pnl_by_currency"] = _currency_amounts_sum(
                        merged_row.get("realized_pnl_by_currency"),
                        merged_row.get("floating_pnl_by_currency"),
                    )
            elif old and old.get("floating_pnl") is not None and merged_row.get("floating_pnl") is None:
                merged_row["floating_pnl"] = old.get("floating_pnl")
                merged_row["total_pnl"] = old.get("total_pnl", merged_row.get("realized_pnl"))
            cached_rows[day] = merged_row
            cached_details[day] = list(details_by_date.get(day) or [])

        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        temp_path = f"{cache_path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "version": 2 if any(row.get("currency_breakdown_version") == 2 for row in cached_rows.values()) else 1,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "days": [cached_rows[k] for k in sorted(cached_rows)],
                    "details_by_date": cached_details,
                },
                f,
                ensure_ascii=False,
                default=str,
            )
        os.replace(temp_path, cache_path)

        if requested_from is not None and requested_to is not None:
            requested_days = _pnl_calendar_days_between(requested_from, requested_to)
        else:
            requested_days = sorted({str(row.get("date") or "") for row in rows if str(row.get("date") or "")})
        merged_rows = [cached_rows[day] for day in sorted(requested_days) if day in cached_rows]
        merged_details = {day: cached_details.get(day, []) for day in requested_days if cached_details.get(day)}
        return merged_rows, merged_details, fallback_days


def get_option_pnl_calendar(
    trade_ctx: Any,
    *,
    from_date: str,
    to_date: str,
    tz_name: str = "America/New_York",
    symbol_query: str | None = None,
    summary_only: bool = False,
    owner_id: str | None = None,
    account_context: dict[str, str] | None = None,
    include_dry_run: bool = False,
    refresh_recent_days: int = 0,
) -> dict[str, Any]:
    """
    按日汇总期权已实现收益（FIFO）。
    数据源优先级：worker 日志（最快最可靠）> history_executions API > order_detail API。
    全程 try/except 保护，绝不向外抛出 500。
    """
    try:
        d0 = date.fromisoformat(from_date)
        d1 = date.fromisoformat(to_date)
    except Exception:
        d0 = date.today().replace(day=1)
        d1 = date.today()
    if d1 < d0:
        d0, d1 = d1, d0

    sym_q = str(symbol_query or "").strip().upper()
    ctx = dict(account_context) if isinstance(account_context, dict) else {}
    if owner_id and not str(ctx.get("owner_id") or "").strip():
        ctx["owner_id"] = str(owner_id).strip().lower()
    ctx = {k: str(v).strip() for k, v in ctx.items() if str(v or "").strip()}
    requested_d0, requested_d1 = d0, d1
    cache_path = _pnl_calendar_cache_path(owner_id=owner_id, account_context=ctx, symbol_query=sym_q or None)
    cached_rows_by_date, cached_details_by_date = _read_pnl_calendar_cache(cache_path)
    requested_days = _pnl_calendar_days_between(requested_d0, requested_d1)
    cache_covers_request = bool(requested_days) and all(day in cached_rows_by_date for day in requested_days)
    incremental_refresh_days = max(0, min(14, int(refresh_recent_days or 0)))
    incremental_refresh = False

    # Historical calendar rows are immutable snapshots.  Once a requested range
    # is fully cached, only the newest ET dates are recalculated from the broker.
    if cache_covers_request and incremental_refresh_days > 0:
        try:
            today_et = datetime.now(ZoneInfo(tz_name)).date()
        except Exception:
            today_et = date.today()
        mutable_from = max(requested_d0, today_et - timedelta(days=incremental_refresh_days - 1))
        mutable_to = min(requested_d1, today_et)
        if mutable_from > mutable_to:
            rows = [cached_rows_by_date[day] for day in requested_days]
            merged_details = {day: cached_details_by_date.get(day, []) for day in requested_days if cached_details_by_date.get(day)}
            return {
                "from_date": requested_d0.isoformat(),
                "to_date": requested_d1.isoformat(),
                "tz": tz_name,
                "symbol_query": sym_q or None,
                "days": [] if summary_only else rows,
                "details_by_date": {} if summary_only else merged_details,
                "debug": {
                    "execution_source": "calendar_cache",
                    "calendar_cache_enabled": bool(cache_path),
                    "calendar_cache_read_only": True,
                    "calendar_cache_fallback_days": 0,
                    "incremental_refresh_days": incremental_refresh_days,
                    "incremental_refresh": False,
                },
                "summary": _pnl_calendar_summary(rows),
                "note": "历史已结算收益来自本地快照；当前日期附近会在打开页面时增量刷新。",
            }
        d0, d1 = mutable_from, mutable_to
        incremental_refresh = True

    # ── 第 1 层：worker 日志（最优先，不依赖任何 API）─────────────────────────
    executions: list[dict[str, Any]] = []
    execution_source = "-"
    log_exec_count = 0
    seen_exec_keys: set[tuple[str, str, int, int, int]] = set()
    seen_order_exec_keys: set[tuple[str, str, int, int]] = set()

    def _exec_key(row: dict[str, Any]) -> tuple[str, str, int, int, int]:
        return (
            str(row.get("symbol", "")),
            str(row.get("side", "")),
            int(row.get("qty", 0)),
            int(round(float(row.get("price", 0.0)) * 10000)),
            _to_epoch_seconds(row.get("ts"), 0),
        )

    def _exec_identity_key(row: dict[str, Any]) -> tuple[str, str, int, int]:
        return (
            str(row.get("symbol", "")),
            str(row.get("side", "")),
            int(row.get("qty", 0)),
            _to_epoch_seconds(row.get("ts"), 0),
        )

    def _remember_exec(row: dict[str, Any]) -> None:
        seen_exec_keys.add(_exec_key(row))
        oid = str(row.get("order_id") or "").strip()
        if oid:
            seen_order_exec_keys.add((oid, str(row.get("symbol", "")), int(row.get("qty", 0)), _to_epoch_seconds(row.get("ts"), 0)))

    try:
        log_exec_rows = _iter_option_executions_from_worker_logs(
            from_date=d0,
            to_date=d1,
            tz_name=tz_name,
            symbol_query=sym_q or None,
            owner_id=str(ctx.get("owner_id") or owner_id or "").strip() or None,
            account_context=ctx,
            include_dry_run=include_dry_run,
        )
        worker_debug = getattr(_iter_option_executions_from_worker_logs, "_last_debug", {})
        for r in log_exec_rows:
            day_key = _to_date_key(r.get("ts"), tz_name)
            if not day_key:
                continue
            _side = str(r["side"])
            _qty = int(r["qty"])
            executions.append(
                {
                    "day": day_key,
                    "symbol": str(r["symbol"]),
                    "side": _side,
                    "qty": _qty,
                    "price": float(r["price"]),
                    "price_is_actual": False,
                    "fee_per_contract": _estimate_fee_per_contract(_side, _qty),
                    "ts": _to_epoch_seconds(r.get("ts"), 0),
                    "order_id": str(r.get("order_id") or "").strip(),
                }
            )
        if executions:
            execution_source = "worker_logs"
            log_exec_count = len(executions)
    except Exception:
        worker_debug = {}
        pass

    for e in executions:
        _remember_exec(e)

    # ── 第 2 层：history_executions API（做增量补全）────────────────────────────
    api_exec_count = 0
    try:
        direct_exec_rows = _iter_option_executions_for_range(
            trade_ctx,
            from_date=d0,
            to_date=d1,
            tz_name=tz_name,
        )
        for r in direct_exec_rows:
            day_key = _to_date_key(r.get("ts"), tz_name)
            if not day_key or not (d0.isoformat() <= day_key <= d1.isoformat()):
                continue
            oid = str(r.get("order_id") or "").strip()
            key = (
                str(r["symbol"]),
                str(r["side"]),
                int(r["qty"]),
                int(round(float(r["price"]) * 10000)),
                _to_epoch_seconds(r.get("ts"), 0),
            )
            if key in seen_exec_keys:
                continue
            if oid and (oid, str(r["symbol"]), int(r["qty"]), _to_epoch_seconds(r.get("ts"), 0)) in seen_order_exec_keys:
                continue
            seen_exec_keys.add(key)
            executions.append(
                {
                    "day": day_key,
                    "symbol": str(r["symbol"]),
                    "side": str(r["side"]),
                    "qty": int(r["qty"]),
                    "price": float(r["price"]),
                    "price_is_actual": bool(r.get("price_is_actual")),
                    "fee_per_contract": _estimate_fee_per_contract(str(r["side"]), int(r["qty"])),
                    "ts": _to_epoch_seconds(r.get("ts"), 0),
                    "order_id": oid,
                }
            )
            _remember_exec(executions[-1])
            api_exec_count += 1
        if execution_source == "-" and executions:
            execution_source = "history_executions"
    except Exception:
        pass

    # ── 第 3 层：order_detail API（逐单拉取，最慢；作为增量补全）───────────────
    orders_scanned = 0
    details_loaded = 0
    fallback_executions = 0
    detail_exec_count = 0
    detail_fee_updates = 0
    detail_price_updates = 0
    detail_fee_estimate_fallbacks = 0
    details_failed = 0
    try:
        all_orders = _iter_option_orders_for_range(trade_ctx, from_date=d0, to_date=d1, tz_name=tz_name)
        orders_scanned = len(all_orders)

        def _detail_fee_per_contract(side: str, qty: int, charge_total: float) -> float:
            nonlocal detail_fee_estimate_fallbacks
            q = max(1, int(qty))
            charge = max(0.0, float(charge_total or 0.0))
            if charge > 0:
                return charge / q
            fallback = _estimate_fee_per_contract(side, q)
            if fallback > 0:
                detail_fee_estimate_fallbacks += 1
            return fallback

        def _update_existing_exec_from_detail(candidate: dict[str, Any]) -> bool:
            nonlocal detail_fee_updates, detail_price_updates
            oid = str(candidate.get("order_id") or "").strip()
            candidate_key = _exec_key(candidate)
            fee_pc = max(0.0, float(candidate.get("fee_per_contract") or 0.0))
            detail_price = max(0.0, float(candidate.get("price") or 0.0))
            price_is_actual = bool(candidate.get("price_is_actual"))
            matched_indexes: list[int] = []
            for idx, existing in enumerate(executions):
                existing_oid = str(existing.get("order_id") or "").strip()
                matches_order = bool(oid and existing_oid and oid == existing_oid)
                matches_exec = _exec_key(existing) == candidate_key
                matches_identity = price_is_actual and _exec_identity_key(existing) == _exec_identity_key(candidate)
                if matches_order or matches_exec or matches_identity:
                    matched_indexes.append(idx)
            if not matched_indexes:
                return False

            existing = executions[matched_indexes[0]]
            old_fee = max(0.0, float(existing.get("fee_per_contract") or 0.0))
            old_price = max(0.0, float(existing.get("price") or 0.0))
            replacement = dict(candidate)
            if fee_pc <= 0:
                replacement["fee_per_contract"] = old_fee
            elif abs(old_fee - fee_pc) > 1e-9:
                detail_fee_updates += 1
            if not price_is_actual or detail_price <= 0:
                replacement["price"] = old_price
                replacement["price_is_actual"] = bool(existing.get("price_is_actual"))
            elif abs(old_price - detail_price) > 1e-9:
                detail_price_updates += 1

            # One order detail reports cumulative fill quantity and average fill price.
            # Replace status-history rows instead of counting cumulative statuses as fills.
            executions[matched_indexes[0]] = replacement
            for idx in reversed(matched_indexes[1:]):
                del executions[idx]
            seen_exec_keys.clear()
            seen_order_exec_keys.clear()
            for row in executions:
                _remember_exec(row)
            return True

        def _append_order_detail_exec(
            *,
            day_key: str,
            symbol: str,
            side: str,
            qty: int,
            price: float,
            price_is_actual: bool,
            fee_per_contract: float,
            ts: int,
            order_id: str,
        ) -> bool:
            if not day_key or not (d0.isoformat() <= day_key <= d1.isoformat()):
                return False
            if not symbol or side not in {"buy", "sell"} or qty <= 0 or price <= 0 or ts <= 0:
                return False
            candidate = {
                "day": day_key,
                "symbol": symbol,
                "side": side,
                "qty": int(qty),
                "price": float(price),
                "price_is_actual": bool(price_is_actual),
                "fee_per_contract": float(fee_per_contract),
                "ts": int(ts),
                "order_id": str(order_id or "").strip(),
            }
            order_exec_key = (
                candidate["order_id"],
                candidate["symbol"],
                int(candidate["qty"]),
                int(candidate["ts"]),
            )
            if _exec_key(candidate) in seen_exec_keys or (candidate["order_id"] and order_exec_key in seen_order_exec_keys):
                _update_existing_exec_from_detail(candidate)
                return False
            if _update_existing_exec_from_detail(candidate):
                return False
            executions.append(candidate)
            _remember_exec(candidate)
            return True

        for o in all_orders:
            oid = str(_row_value(o, "order_id", "orderId", "entrustId", "id") or "")
            if not oid:
                continue
            try:
                detail = broker_service.get_order_detail(trade_ctx, oid)
            except Exception:
                details_failed += 1
                detail = o
            try:
                sym = str(
                    _row_value(detail, "symbol", "stock_code", "stockCode", "mktStockCode")
                    or _row_value(o, "symbol", "stock_code", "stockCode", "mktStockCode")
                    or ""
                ).strip().upper()
                if sym_q and sym_q not in sym:
                    continue
                _side = _normalize_side(_row_value(detail, "side", "direction", "entrustType") or _row_value(o, "side", "direction", "entrustType"))
                qty_fields = (
                    "executed_quantity",
                    "filled_quantity",
                    "filled_qty",
                    "dealt_quantity",
                    "deal_quantity",
                    "filledQuantity",
                    "filledQty",
                    "dealQuantity",
                    "quantity",
                    "qty",
                )
                qty_total = max(0, _to_int(_row_value(detail, *qty_fields) or _row_value(o, *qty_fields), 0))
                if qty_total <= 0 or not sym or _side not in {"buy", "sell"}:
                    continue
                charge = _extract_charge_total_amount(detail)
                fee_pc = _detail_fee_per_contract(_side, qty_total, charge)
                details_loaded += 1
                p2, p2_is_actual = _option_execution_price(detail, o)
                time_fields = ("updated_at", "updatedAt", "executed_at", "filled_at", "time", "timestamp")
                submit_time_fields = ("submitted_at", "submittedAt", "created_at", "createdAt")
                t2 = _to_epoch_seconds(_row_value(detail, *time_fields) or _row_value(o, *time_fields), 0)
                if t2 <= 0:
                    t2 = _to_epoch_seconds(_row_value(detail, *submit_time_fields) or _row_value(o, *submit_time_fields), 0)
                if p2 <= 0 or t2 <= 0:
                    for h in reversed(list(getattr(detail, "history", None) or [])):
                        hs = str(_row_value(h, "status") or "").lower()
                        if hs and not any(token in hs for token in ("filled", "execut", "partial")):
                            continue
                        if p2 <= 0:
                            p2, p2_is_actual = _option_execution_price(h, generic_price_is_actual=True)
                        if t2 <= 0:
                            t2 = _to_epoch_seconds(_row_value(h, "time", "executed_at", "filled_at", "updated_at", "created_at", "timestamp"), 0)
                        if p2 > 0 and t2 > 0:
                            break
                added = _append_order_detail_exec(
                    day_key=_to_date_key(t2, tz_name),
                    symbol=sym,
                    side=_side,
                    qty=qty_total,
                    price=p2,
                    price_is_actual=p2_is_actual,
                    fee_per_contract=fee_pc,
                    ts=t2,
                    order_id=oid,
                )
                if added:
                    fallback_executions += 1
                    detail_exec_count += 1
            except Exception:
                continue
        if execution_source == "-" and executions:
            execution_source = "order_detail"
    except Exception:
        pass

    executions.sort(key=lambda x: (x["ts"], x["symbol"]))
    long_pos: dict[str, deque[dict[str, float]]] = defaultdict(deque)
    short_pos: dict[str, deque[dict[str, float]]] = defaultdict(deque)
    daily = defaultdict(lambda: {"realized_pnl": 0.0, "realized_cost": 0.0, "closed_contracts": 0, "trades": 0})
    daily_details: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for e in executions:
        sym = str(e["symbol"])
        side = str(e["side"])
        qty = int(e["qty"])
        px = float(e["price"])
        fee_pc = float(e["fee_per_contract"])
        day = str(e["day"])
        if not (d0.isoformat() <= day <= d1.isoformat()):
            continue
        if side == "buy":
            remain = qty
            while remain > 0 and short_pos[sym]:
                lot = short_pos[sym][0]
                m = min(remain, int(lot["qty"]))
                pnl = (float(lot["price"]) - px) * m * 100.0 - (float(lot["fee_pc"]) + fee_pc) * m
                cost = float(lot["price"]) * m * 100.0 + float(lot["fee_pc"]) * m
                daily[day]["realized_pnl"] += pnl
                daily[day]["realized_cost"] += max(0.0, cost)
                daily[day]["closed_contracts"] += m
                daily[day]["trades"] += 1
                daily_details[day].append(
                    {
                        "symbol": sym,
                        "close_side": "buy",
                        "contracts": int(m),
                        "entry_price": round(float(lot["price"]), 6),
                        "exit_price": round(px, 6),
                        "entry_fee_per_contract": round(float(lot["fee_pc"]), 6),
                        "exit_fee_per_contract": round(fee_pc, 6),
                        "realized_pnl": round(pnl, 6),
                    }
                )
                lot["qty"] -= m
                remain -= m
                if lot["qty"] <= 0:
                    short_pos[sym].popleft()
            if remain > 0:
                long_pos[sym].append({"qty": float(remain), "price": px, "fee_pc": fee_pc})
        else:  # sell
            remain = qty
            while remain > 0 and long_pos[sym]:
                lot = long_pos[sym][0]
                m = min(remain, int(lot["qty"]))
                pnl = (px - float(lot["price"])) * m * 100.0 - (float(lot["fee_pc"]) + fee_pc) * m
                cost = float(lot["price"]) * m * 100.0 + float(lot["fee_pc"]) * m
                daily[day]["realized_pnl"] += pnl
                daily[day]["realized_cost"] += max(0.0, cost)
                daily[day]["closed_contracts"] += m
                daily[day]["trades"] += 1
                daily_details[day].append(
                    {
                        "symbol": sym,
                        "close_side": "sell",
                        "contracts": int(m),
                        "entry_price": round(float(lot["price"]), 6),
                        "exit_price": round(px, 6),
                        "entry_fee_per_contract": round(float(lot["fee_pc"]), 6),
                        "exit_fee_per_contract": round(fee_pc, 6),
                        "realized_pnl": round(pnl, 6),
                    }
                )
                lot["qty"] -= m
                remain -= m
                if lot["qty"] <= 0:
                    long_pos[sym].popleft()
            if remain > 0:
                short_pos[sym].append({"qty": float(remain), "price": px, "fee_pc": fee_pc})

    rows: list[dict[str, Any]] = []
    cursor = d0
    total_pnl = 0.0
    total_cost = 0.0
    while cursor <= d1:
        k = cursor.isoformat()
        item = daily.get(k) or {"realized_pnl": 0.0, "realized_cost": 0.0, "closed_contracts": 0, "trades": 0}
        pnl = float(item["realized_pnl"])
        cost = float(item["realized_cost"])
        ret = (pnl / cost * 100.0) if cost > 0 else None
        rows.append(
            {
                "date": k,
                "realized_pnl": round(pnl, 4),
                "realized_cost": round(cost, 4),
                "realized_return_pct": round(ret, 4) if ret is not None else None,
                "closed_contracts": int(item["closed_contracts"]),
                "trades": int(item["trades"]),
            }
        )
        total_pnl += pnl
        total_cost += cost
        cursor += timedelta(days=1)

    rows, merged_details, cache_fallback_days = _merge_pnl_calendar_cache(
        cache_path=cache_path,
        rows=rows,
        details_by_date={k: v for k, v in daily_details.items()},
        requested_from=requested_d0,
        requested_to=requested_d1,
    )
    return {
        "from_date": requested_d0.isoformat(),
        "to_date": requested_d1.isoformat(),
        "tz": tz_name,
        "symbol_query": sym_q or None,
        "days": [] if summary_only else rows,
        "details_by_date": {} if summary_only else merged_details,
        "debug": {
            "orders_scanned": int(orders_scanned),
            "order_details_loaded": int(details_loaded),
            "executions_parsed": len(executions),
            "api_executions_added": int(api_exec_count),
            "fallback_executions": int(fallback_executions),
            "order_detail_executions_added": int(detail_exec_count),
            "order_detail_fee_updates": int(detail_fee_updates),
            "order_detail_price_updates": int(detail_price_updates),
            "order_detail_fee_estimate_fallbacks": int(detail_fee_estimate_fallbacks),
            "order_detail_failed": int(details_failed),
            "execution_source": execution_source,
            "log_executions": int(log_exec_count),
            "worker_log_debug": worker_debug if isinstance(worker_debug, dict) else {},
            "account_context": ctx or None,
            "include_dry_run": bool(include_dry_run),
            "summary_only": bool(summary_only),
            "calendar_cache_fallback_days": int(cache_fallback_days),
            "calendar_cache_enabled": bool(cache_path),
            "calendar_cache_read_only": False,
            "incremental_refresh_days": incremental_refresh_days,
            "incremental_refresh": incremental_refresh,
        },
        "summary": _pnl_calendar_summary(rows),
        "note": "按订单详情成交历史(FIFO)估算已实现收益；若券商接口仅返回当日订单，则历史日期可能为空。",
    }


def _stock_pnl_calendar_cache_path(
    *,
    owner_id: str | None,
    account_context: dict[str, str] | None,
    symbol_query: str | None,
) -> str | None:
    path = _pnl_calendar_cache_path(
        owner_id=owner_id,
        account_context=account_context,
        symbol_query=symbol_query,
    )
    return path.replace("pnl_calendar__", "stock_pnl_calendar__") if path else None


def _is_stock_calendar_symbol(symbol: Any) -> bool:
    return bool(str(symbol or "").strip()) and not _is_option_symbol(str(symbol or ""))


def _iter_stock_orders_for_range(
    trade_ctx: Any,
    *,
    from_date: date,
    to_date: date,
    tz_name: str,
) -> list[Any]:
    if trade_ctx is None:
        return []
    out: list[Any] = []
    seen: set[str] = set()

    def add(rows: Any) -> None:
        for row in rows or []:
            oid = str(_row_value(row, "order_id", "orderId", "id") or "").strip()
            sym = str(_row_value(row, "symbol", "stock_code", "stockCode") or "").strip().upper()
            if not oid or oid in seen or not _is_stock_calendar_symbol(sym):
                continue
            if not _order_in_date_range(row, from_date=from_date, to_date=to_date, tz_name=tz_name):
                continue
            seen.add(oid)
            out.append(row)

    for loader in (
        lambda: broker_service.get_today_orders(trade_ctx),
        lambda: broker_service.get_orders_for_range(trade_ctx, from_date=from_date, to_date=to_date),
    ):
        try:
            add(loader())
        except Exception:
            pass
    history = getattr(trade_ctx, "history_orders", None)
    if callable(history):
        try:
            tz = ZoneInfo(tz_name or "America/New_York")
        except Exception:
            tz = timezone.utc
        start_at = datetime.combine(from_date, datetime.min.time(), tzinfo=tz)
        end_at = datetime.combine(to_date + timedelta(days=1), datetime.min.time(), tzinfo=tz) - timedelta(seconds=1)
        for call in (
            lambda: history(status="Filled", start_at=start_at, end_at=end_at),
            lambda: history(start_at=start_at, end_at=end_at),
            lambda: history(status="Filled"),
            lambda: history(),
        ):
            try:
                add(call())
                break
            except Exception:
                continue
    return out


def get_stock_pnl_calendar(
    trade_ctx: Any,
    *,
    from_date: str,
    to_date: str,
    tz_name: str = "America/New_York",
    symbol_query: str | None = None,
    owner_id: str | None = None,
    account_context: dict[str, str] | None = None,
    positions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    try:
        d0, d1 = date.fromisoformat(from_date), date.fromisoformat(to_date)
    except Exception:
        d0, d1 = date.today().replace(day=1), date.today()
    if d1 < d0:
        d0, d1 = d1, d0
    sym_q = str(symbol_query or "").strip().upper()
    ctx = {k: str(v).strip() for k, v in (account_context or {}).items() if str(v or "").strip()}
    if owner_id and not ctx.get("owner_id"):
        ctx["owner_id"] = str(owner_id).strip().lower()

    executions: list[dict[str, Any]] = []
    for order in _iter_stock_orders_for_range(trade_ctx, from_date=d0, to_date=d1, tz_name=tz_name):
        symbol = str(_row_value(order, "symbol", "stock_code", "stockCode") or "").strip().upper()
        side = _normalize_side(_row_value(order, "side", "direction"))
        qty = max(0, _to_int(_row_value(order, "filled_quantity", "executed_quantity", "filled_qty", "quantity", "qty"), 0))
        price, _actual = _option_execution_price(order, generic_price_is_actual=True)
        ts = _to_epoch_seconds(_row_value(order, "executed_at", "filled_at", "updated_at", "time", "timestamp", "created_at"), 0)
        day = _to_date_key(ts, tz_name)
        if not symbol or (sym_q and sym_q not in symbol) or side not in {"buy", "sell"} or qty <= 0 or price <= 0 or not day:
            continue
        executions.append(
            {
                "symbol": symbol,
                "side": side,
                "qty": qty,
                "price": price,
                "ts": ts,
                "day": day,
                "currency": _native_currency(symbol, _row_value(order, "currency", "settlement_currency")),
            }
        )
    executions.sort(key=lambda row: (int(row["ts"]), str(row["symbol"])))

    long_pos: dict[str, deque[dict[str, float]]] = defaultdict(deque)
    daily: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "realized_pnl_by_currency": {},
            "realized_cost_by_currency": {},
            "closed_shares": 0,
            "trades": 0,
        }
    )
    details: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for execution in executions:
        symbol, side, remain, price, day = execution["symbol"], execution["side"], int(execution["qty"]), float(execution["price"]), execution["day"]
        currency = str(execution["currency"])
        if side == "buy":
            long_pos[symbol].append({"qty": float(remain), "price": price})
            continue
        while remain > 0 and long_pos[symbol]:
            lot = long_pos[symbol][0]
            qty = min(remain, int(lot["qty"]))
            pnl = (price - float(lot["price"])) * qty
            _currency_amounts_add(daily[day]["realized_pnl_by_currency"], currency, pnl)
            _currency_amounts_add(daily[day]["realized_cost_by_currency"], currency, float(lot["price"]) * qty)
            daily[day]["closed_shares"] += qty
            daily[day]["trades"] += 1
            details[day].append(
                {
                    "symbol": symbol,
                    "currency": currency,
                    "close_side": "sell",
                    "shares": qty,
                    "entry_price": round(float(lot["price"]), 6),
                    "exit_price": round(price, 6),
                    "realized_pnl": round(pnl, 6),
                }
            )
            lot["qty"] -= qty
            remain -= qty
            if lot["qty"] <= 0:
                long_pos[symbol].popleft()

    rows: list[dict[str, Any]] = []
    for day in _pnl_calendar_days_between(d0, d1):
        item = daily[day]
        realized_by_currency = _currency_amounts_clean(item["realized_pnl_by_currency"])
        cost_by_currency = _currency_amounts_clean(item["realized_cost_by_currency"])
        realized_pnl = _single_currency_amount(realized_by_currency)
        realized_cost = _single_currency_amount(cost_by_currency)
        rows.append({
            "date": day,
            "currency_breakdown_version": 2,
            "realized_pnl": realized_pnl,
            "realized_pnl_by_currency": realized_by_currency,
            "realized_cost": realized_cost,
            "realized_cost_by_currency": cost_by_currency,
            "realized_return_pct": round(realized_pnl / realized_cost * 100.0, 4) if realized_pnl is not None and realized_cost and realized_cost > 0 else None,
            "closed_shares": int(item["closed_shares"]),
            "closed_contracts": int(item["closed_shares"]),
            "trades": int(item["trades"]),
            "floating_pnl": None,
        })

    try:
        today_key = datetime.now(ZoneInfo(tz_name)).date().isoformat()
    except Exception:
        today_key = date.today().isoformat()
    current_floating_by_currency: dict[str, float] = {}
    for position in positions or []:
        symbol = str(position.get("symbol") or position.get("code") or "").strip().upper()
        if not _is_stock_calendar_symbol(symbol) or (sym_q and sym_q not in symbol):
            continue
        _currency_amounts_add(
            current_floating_by_currency,
            _native_currency(symbol, position.get("currency")),
            _to_float(position.get("unrealized_pl", position.get("pnl")), 0.0),
        )
    for row in rows:
        if row["date"] == today_key:
            row["floating_pnl_by_currency"] = _currency_amounts_clean(current_floating_by_currency)
            row["floating_pnl"] = _single_currency_amount(row["floating_pnl_by_currency"])
            row["total_pnl_by_currency"] = _currency_amounts_sum(
                row.get("realized_pnl_by_currency"), row.get("floating_pnl_by_currency")
            )
            row["total_pnl"] = _single_currency_amount(row["total_pnl_by_currency"])
        else:
            row["floating_pnl_by_currency"] = {}
            row["total_pnl_by_currency"] = dict(row["realized_pnl_by_currency"])
            row["total_pnl"] = row["realized_pnl"]

    cache_path = _stock_pnl_calendar_cache_path(owner_id=owner_id, account_context=ctx, symbol_query=sym_q or None)
    rows, merged_details, fallback_days = _merge_pnl_calendar_cache(cache_path=cache_path, rows=rows, details_by_date=dict(details), requested_from=d0, requested_to=d1)
    for row in rows:
        if row.get("currency_breakdown_version") == 2:
            row["realized_pnl_by_currency"] = _currency_amounts_clean(row.get("realized_pnl_by_currency"))
            row["floating_pnl_by_currency"] = _currency_amounts_clean(row.get("floating_pnl_by_currency"))
            row["total_pnl_by_currency"] = _currency_amounts_sum(
                row.get("realized_pnl_by_currency"), row.get("floating_pnl_by_currency")
            )
            row["realized_pnl"] = _single_currency_amount(row["realized_pnl_by_currency"])
            row["floating_pnl"] = _single_currency_amount(row["floating_pnl_by_currency"]) if row["floating_pnl_by_currency"] else None
            row["total_pnl"] = _single_currency_amount(row["total_pnl_by_currency"])
        elif row.get("floating_pnl") is None:
            row["total_pnl"] = float(row.get("realized_pnl") or 0.0)
    summary = _pnl_calendar_summary(rows)
    realized_summary_by_currency: dict[str, float] = {}
    floating_summary_by_currency: dict[str, float] = {}
    for row in rows:
        for currency, amount in (row.get("realized_pnl_by_currency") or {}).items():
            _currency_amounts_add(realized_summary_by_currency, currency, amount)
        for currency, amount in (row.get("floating_pnl_by_currency") or {}).items():
            _currency_amounts_add(floating_summary_by_currency, currency, amount)
    summary["total_realized_pnl_by_currency"] = _currency_amounts_clean(realized_summary_by_currency)
    summary["total_floating_pnl_by_currency"] = _currency_amounts_clean(floating_summary_by_currency)
    summary["total_pnl_by_currency"] = _currency_amounts_sum(realized_summary_by_currency, floating_summary_by_currency)
    summary["total_realized_pnl"] = _single_currency_amount(summary["total_realized_pnl_by_currency"])
    summary["total_floating_pnl"] = _single_currency_amount(summary["total_floating_pnl_by_currency"])
    return {
        "from_date": d0.isoformat(), "to_date": d1.isoformat(), "tz": tz_name, "symbol_query": sym_q or None,
        "days": rows, "details_by_date": merged_details, "summary": summary,
        "debug": {"orders_scanned": len(executions), "execution_source": "stock_orders", "calendar_cache_enabled": bool(cache_path), "calendar_cache_fallback_days": fallback_days},
        "note": "已实现收益按股票成交 FIFO 配对；浮动收益仅为当日当前持仓快照，历史浮动值以当时已保存快照为准。",
    }


def run_option_backtest(
    symbol: str,
    template: str,
    holding_bars: int = 20,
    contracts: int = 1,
    width_pct: float = 0.05,
    *,
    bars: list[Any] | None = None,
    fetch_bars_fn: Callable[[str, int], list[Any]] | None = None,
    days: int = 180,
    kline: str | None = None,
    periods: int | None = None,
) -> dict[str, Any]:
    if bars is not None:
        _bars = bars
    else:
        if fetch_bars_fn is None:
            raise ValueError("期权回测需要提供 K 线 bars 或 fetch_bars_fn")
        _bars = fetch_bars_fn(symbol, days)
    step = max(2, int(holding_bars))
    min_len = max(step + 2, 20)
    if len(_bars) < min_len:
        raise ValueError(f"历史数据不足（需要至少 {min_len} 根 K 线，当前 {len(_bars)}），无法进行期权回测")
    closes = [float(b.close) for b in _bars]
    dates = [str(b.date) for b in _bars]

    template_key = str(template or "").strip().lower()
    supported = {"bull_call_spread", "bear_put_spread", "straddle", "strangle"}
    if template_key not in supported:
        raise ValueError(f"不支持模板 {template}，可选: {', '.join(sorted(supported))}")

    trade_rows: list[dict[str, Any]] = []
    fee_total = 0.0
    fee_breakdown: dict[str, float] = {}
    qty = max(1, int(contracts))
    width = max(0.01, float(width_pct))

    def _add_fee(parts: dict[str, Any]) -> float:
        fee = float(parts.get("total_fee", 0.0))
        for k, v in (parts.get("fee_breakdown", {}) or {}).items():
            fee_breakdown[k] = fee_breakdown.get(k, 0.0) + float(v)
        return fee

    for i in range(0, len(closes) - step, step):
        s0 = closes[i]
        s1 = closes[i + step]
        d0 = dates[i]
        d1 = dates[i + step]
        gross_per_share = 0.0
        premium_per_share = 0.0
        legs_count = 2

        if template_key == "bull_call_spread":
            k1 = s0
            k2 = s0 * (1 + width)
            premium_per_share = s0 * 0.04
            gross_per_share = max(0.0, s1 - k1) - max(0.0, s1 - k2) - premium_per_share
        elif template_key == "bear_put_spread":
            k1 = s0
            k2 = s0 * (1 - width)
            premium_per_share = s0 * 0.04
            gross_per_share = max(0.0, k1 - s1) - max(0.0, k2 - s1) - premium_per_share
        elif template_key == "straddle":
            premium_per_share = s0 * 0.08
            gross_per_share = abs(s1 - s0) - premium_per_share
        else:  # strangle
            kc = s0 * (1 + width / 2.0)
            kp = s0 * (1 - width / 2.0)
            premium_per_share = s0 * 0.06
            gross_per_share = max(0.0, s1 - kc) + max(0.0, kp - s1) - premium_per_share

        gross = gross_per_share * 100.0 * qty
        fee = _add_fee(
            estimate_us_option_multi_leg_fee(
                [{"side": "buy", "contracts": qty, "price": 0.0} for _ in range(legs_count * 2)]
            )
        )
        fee_total += fee
        net = gross - fee
        trade_rows.append(
            {
                "entry_date": d0,
                "exit_date": d1,
                "entry_spot": round(s0, 4),
                "exit_spot": round(s1, 4),
                "gross_pnl": round(gross, 4),
                "fee": round(fee, 4),
                "net_pnl": round(net, 4),
            }
        )

    total_net = sum(x["net_pnl"] for x in trade_rows)
    wins = [x for x in trade_rows if x["net_pnl"] > 0]
    losses = [x for x in trade_rows if x["net_pnl"] <= 0]
    initial_capital = 100000.0
    total_return_pct = (total_net / initial_capital) * 100.0
    return {
        "symbol": symbol,
        "template": template_key,
        "days": days,
        "periods": int(periods or 0),
        "kline": str(kline or "1d"),
        "holding_bars": step,
        "holding_days": step,
        "contracts": qty,
        "trades": trade_rows,
        "stats": {
            "total_trades": len(trade_rows),
            "win_rate_pct": round((len(wins) / len(trade_rows) * 100.0) if trade_rows else 0.0, 2),
            "total_net_pnl": round(total_net, 4),
            "total_return_pct": round(total_return_pct, 4),
            "total_fee": round(fee_total, 4),
            "fee_breakdown": {k: round(v, 4) for k, v in fee_breakdown.items()},
            "avg_win": round(sum(x["net_pnl"] for x in wins) / len(wins), 4) if wins else 0.0,
            "avg_loss": round(sum(x["net_pnl"] for x in losses) / len(losses), 4) if losses else 0.0,
        },
    }
