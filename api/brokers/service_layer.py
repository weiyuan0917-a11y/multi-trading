from __future__ import annotations

import os
import hashlib
import json
import logging
import threading
from typing import Any

from config.live_settings import live_settings

from api.brokers.base import BrokerOrderSide, BrokerOrderType, BrokerTimeInForce, StockOrderRequest
from api.brokers.registry import get_broker_adapter
from api.services.trade_safety import guard_before_submit_order, record_submit_error, record_submit_result
from api.services.request_budget import DEFAULT_BUDGET_PATH, REQUEST_BUDGET_BYPASS, SharedRequestBudget
from api.services.order_query_service import (
    ORDER_QUERY_META, ORDER_QUERY_PURPOSE, configured_store, identity_keys,
)

_CONTEXT_ADAPTER_LOCK = threading.RLock()
_CONTEXT_BROKER_IDS: dict[int, str] = {}
_CONTEXT_ACCOUNT_IDS: dict[int, str] = {}
_CONTEXT_TRADE_IDENTITIES: dict[int, dict[str, str]] = {}
_CONTEXT_NATIVE_HTTP: dict[int, Any] = {}
_SHARED_BUDGETS: dict[tuple[str, str], SharedRequestBudget] = {}


def bind_contexts_to_broker(
    quote_ctx: Any,
    trade_ctx: Any,
    broker_provider: str,
    account_id: str | None = None,
    *,
    owner_id: str | None = None,
    credentials: Any = None,
) -> None:
    broker_id = str(broker_provider or "").strip().lower()
    if not broker_id:
        return
    with _CONTEXT_ADAPTER_LOCK:
        if quote_ctx is not None:
            _CONTEXT_BROKER_IDS[id(quote_ctx)] = broker_id
        if trade_ctx is not None:
            _CONTEXT_BROKER_IDS[id(trade_ctx)] = broker_id
        normalized_account = str(account_id or "").strip().lower()
        if normalized_account:
            if quote_ctx is not None:
                _CONTEXT_ACCOUNT_IDS[id(quote_ctx)] = normalized_account
            if trade_ctx is not None:
                _CONTEXT_ACCOUNT_IDS[id(trade_ctx)] = normalized_account
        if trade_ctx is not None and account_id and owner_id and credentials is not None:
            credential_identity = hashlib.sha256(json.dumps([
                getattr(credentials, "app_key", ""), getattr(credentials, "access_token", ""),
                getattr(credentials, "app_secret", ""),
            ]).encode()).hexdigest()
            scope, quota = identity_keys(broker_id, str(owner_id).strip().lower(), str(account_id).strip(), credential_identity)
            _CONTEXT_TRADE_IDENTITIES[id(trade_ctx)] = {
                "scope": scope, "quota": quota, "owner_id": str(owner_id).strip().lower(),
                "account_id": str(account_id).strip(), "broker_provider": broker_id,
            }
            if broker_id in {"longbridge", "longport"}:
                from longbridge.openapi import HttpClient
                from api.brokers.longbridge_endpoints import LONGBRIDGE_HTTP_URL
                _CONTEXT_NATIVE_HTTP[id(trade_ctx)] = HttpClient.from_apikey(
                    credentials.app_key, credentials.app_secret, credentials.access_token,
                    http_url=LONGBRIDGE_HTTP_URL,
                )


def unbind_contexts(quote_ctx: Any, trade_ctx: Any) -> None:
    with _CONTEXT_ADAPTER_LOCK:
        if quote_ctx is not None:
            _CONTEXT_BROKER_IDS.pop(id(quote_ctx), None)
        if trade_ctx is not None:
            _CONTEXT_NATIVE_HTTP.pop(id(trade_ctx), None)
            _CONTEXT_TRADE_IDENTITIES.pop(id(trade_ctx), None)
            _CONTEXT_BROKER_IDS.pop(id(trade_ctx), None)
            _CONTEXT_ACCOUNT_IDS.pop(id(trade_ctx), None)
        if quote_ctx is not None:
            _CONTEXT_ACCOUNT_IDS.pop(id(quote_ctx), None)


def _shared_market_data_slot(ctx: Any) -> None:
    """Reserve a broker-wide quote slot for callers outside the collector.

    The collector marks its executor context with ``REQUEST_BUDGET_BYPASS``
    because it already records the same reservation with request telemetry.
    Other workers and API quote reads still share the SQLite budget.
    """
    if REQUEST_BUDGET_BYPASS.get():
        return
    enabled = str(os.getenv("MULTITRADING_SHARED_REQUEST_BUDGET_ENABLED", "1")).strip().lower()
    if enabled not in {"1", "true", "yes", "on"}:
        return
    with _CONTEXT_ADAPTER_LOCK:
        provider = _CONTEXT_BROKER_IDS.get(id(ctx), "") if ctx is not None else ""
        account = _CONTEXT_ACCOUNT_IDS.get(id(ctx), "") if ctx is not None else ""
        provider = str(provider or live_settings.active_broker() or "unknown").strip().lower()
        account = str(account or "unknown").strip().lower()
        key = (provider, account)
        budget = _SHARED_BUDGETS.get(key)
        if budget is None:
            budget = SharedRequestBudget(
                path=os.getenv("MULTITRADING_SHARED_REQUEST_BUDGET_PATH") or DEFAULT_BUDGET_PATH,
                provider=provider,
                account_id=account,
                context="broker_market_data",
                min_interval_seconds=float(os.getenv("MULTITRADING_SHARED_REQUEST_BUDGET_INTERVAL_SECONDS", "0.15")),
                lock_timeout_seconds=float(os.getenv("MULTITRADING_SHARED_REQUEST_BUDGET_LOCK_TIMEOUT_SECONDS", "2.0")),
            )
            _SHARED_BUDGETS[key] = budget
    budget.acquire()


def _adapter_for_context(ctx: Any):
    broker_id = ""
    with _CONTEXT_ADAPTER_LOCK:
        if ctx is not None:
            broker_id = _CONTEXT_BROKER_IDS.get(id(ctx), "")
    return get_broker_adapter(broker_id or live_settings.active_broker())


def _enum_text(value: Any) -> str:
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    text = str(raw or "").strip().lower()
    if not text or text.startswith("<"):
        text = str(getattr(value, "name", "") or "").strip().lower()
    return text


def _normalize_order_side(value: Any) -> BrokerOrderSide:
    text = _enum_text(value)
    if "sell" in text:
        return "sell"
    if "buy" in text:
        return "buy"
    raise ValueError(f"Unsupported broker order side: {value}")


def _normalize_order_type(value: Any) -> BrokerOrderType:
    text = _enum_text(value)
    if text in {"lo", "limit"} or text.endswith(".lo") or "limit" in text:
        return "limit"
    if text in {"mo", "market"} or text.endswith(".mo") or "market" in text:
        return "market"
    raise ValueError(f"Unsupported broker order type: {value}")


def _normalize_time_in_force(value: Any) -> BrokerTimeInForce:
    text = _enum_text(value) or "day"
    if text in {"day", "dayonly"} or text.endswith(".day") or "day" in text:
        return "day"
    if text in {"gtc", "goodtilcanceled"} or "goodtilcanceled" in text:
        return "gtc"
    if text in {"ioc", "immediateorcancel"} or "immediateorcancel" in text:
        return "ioc"
    if text in {"fok", "fillorkill"} or "fillorkill" in text:
        return "fok"
    raise ValueError(f"Unsupported broker time in force: {value}")


def get_quotes(quote_ctx: Any, symbols: list[str]) -> list[Any]:
    _shared_market_data_slot(quote_ctx)
    return _adapter_for_context(quote_ctx).get_quotes(quote_ctx, symbols)


def get_static_info(quote_ctx: Any, symbols: list[str]) -> list[Any]:
    return _adapter_for_context(quote_ctx).get_static_info(quote_ctx, symbols)


def get_account_balance(trade_ctx: Any) -> list[Any]:
    return _adapter_for_context(trade_ctx).get_account_balance(trade_ctx)


def get_stock_positions(trade_ctx: Any) -> Any:
    return _adapter_for_context(trade_ctx).get_stock_positions(trade_ctx)


def get_today_orders(trade_ctx: Any) -> list[Any]:
    with _CONTEXT_ADAPTER_LOCK:
        identity = dict(_CONTEXT_TRADE_IDENTITIES.get(id(trade_ctx)) or {})
    loader = lambda: _adapter_for_context(trade_ctx).get_today_orders(trade_ctx)
    if identity.get("broker_provider") not in {"longbridge", "longport"}:
        return loader()
    store = configured_store()
    rows, meta = store.query(identity["scope"], identity["quota"], loader, purpose=ORDER_QUERY_PURPOSE.get())
    ORDER_QUERY_META.set({**meta, **{k: identity[k] for k in ("owner_id", "account_id", "broker_provider")},
                          "metrics": store.metrics(identity["scope"])})
    return rows


def invalidate_order_queries(trade_ctx: Any) -> None:
    with _CONTEXT_ADAPTER_LOCK:
        identity = dict(_CONTEXT_TRADE_IDENTITIES.get(id(trade_ctx)) or {})
    if identity.get("broker_provider") in {"longbridge", "longport"}:
        configured_store().invalidate(identity["quota"])


def _begin_order_mutation(trade_ctx: Any) -> tuple[Any, str, str] | None:
    with _CONTEXT_ADAPTER_LOCK:
        identity = dict(_CONTEXT_TRADE_IDENTITIES.get(id(trade_ctx)) or {})
    if identity.get("broker_provider") not in {"longbridge", "longport"}:
        return None
    store = configured_store()
    return store, identity["quota"], store.begin_mutation(identity["quota"])


def _invalidate_orders_after_mutation(mutation: tuple[Any, str, str] | None) -> None:
    # A cache failure must not hide an already accepted order/cancel response.
    # Invalidation before the mutation remains authoritative; store failure
    # makes subsequent reads unavailable, never an uncached broker retry.
    try:
        if mutation:
            store, quota, token = mutation
            store.end_mutation(quota, token)
    except Exception:
        logging.exception("Order snapshot invalidation failed after trade mutation")


def get_orders_for_range(trade_ctx: Any, *, from_date: Any, to_date: Any) -> list[Any]:
    fn = getattr(_adapter_for_context(trade_ctx), "get_orders_for_range", None)
    return list(fn(trade_ctx, from_date=from_date, to_date=to_date) or []) if callable(fn) else []


def submit_order(
    trade_ctx: Any,
    *,
    symbol: str,
    order_type: Any,
    side: Any,
    submitted_quantity: int,
    time_in_force: Any,
    submitted_price: Any = None,
    remark: str | None = None,
    client_request_id: str | None = None,
) -> Any:
    request = StockOrderRequest(
        symbol=str(symbol or "").strip().upper(),
        order_type=_normalize_order_type(order_type),
        side=_normalize_order_side(side),
        submitted_quantity=int(submitted_quantity),
        time_in_force=_normalize_time_in_force(time_in_force),
        submitted_price=submitted_price,
        remark=remark,
    )
    with _CONTEXT_ADAPTER_LOCK:
        identity = dict(_CONTEXT_TRADE_IDENTITIES.get(id(trade_ctx)) or {})
        context_provider = _CONTEXT_BROKER_IDS.get(id(trade_ctx), "")
        context_account = _CONTEXT_ACCOUNT_IDS.get(id(trade_ctx), "")
    provider = str(identity.get("broker_provider") or context_provider or "unknown").lower()
    owner = str(identity.get("owner_id") or "__unscoped__").lower()
    account = str(identity.get("account_id") or context_account or "__unscoped__").lower()
    execution_scope = f"{provider}:{owner}:{account}"
    order_key, dry_run_response = guard_before_submit_order(
        symbol=request.symbol,
        order_type=request.order_type,
        side=request.side,
        submitted_quantity=int(request.submitted_quantity),
        time_in_force=request.time_in_force,
        submitted_price=submitted_price,
        execution_scope=execution_scope,
        client_request_id=client_request_id or remark,
    )
    if dry_run_response is not None:
        if not getattr(dry_run_response, "idempotent_replay", False):
            record_submit_result(order_key, dry_run_response)
        return dry_run_response
    mutation = _begin_order_mutation(trade_ctx)
    try:
        resp = _adapter_for_context(trade_ctx).submit_stock_order(
            trade_ctx,
            request=request,
        )
    except Exception as e:
        record_submit_error(order_key, e)
        raise
    finally:
        _invalidate_orders_after_mutation(mutation)
    record_submit_result(order_key, resp)
    return resp


def cancel_order(trade_ctx: Any, order_id: str) -> None:
    mutation = _begin_order_mutation(trade_ctx)
    try:
        _adapter_for_context(trade_ctx).cancel_order(trade_ctx, order_id)
    finally:
        _invalidate_orders_after_mutation(mutation)


def native_combo_detail(trade_ctx: Any, order_id: str) -> dict:
    from urllib.parse import urlencode
    client = _CONTEXT_NATIVE_HTTP.get(id(trade_ctx))
    if client is None:
        raise ValueError("native_combo_requires_scoped_longbridge_context")
    response = client.request("get", "/v1/trade/order?" + urlencode({"order_id": order_id}))
    data = response.get("data", response) if isinstance(response, dict) else None
    if not isinstance(data, dict):
        raise ValueError("native_combo_order_response_invalid")
    return data


def submit_native_vertical(trade_ctx: Any, *, payload: dict) -> dict:
    client = _CONTEXT_NATIVE_HTTP.get(id(trade_ctx))
    identity = _CONTEXT_TRADE_IDENTITIES.get(id(trade_ctx), {})
    if client is None or payload.get("strategy") not in {"VerticalCallSpread", "VerticalPutSpread"}:
        raise ValueError("native_combo_requires_scoped_longbridge_context")
    key, dry = guard_before_submit_order(
        symbol=identity.get("scope", "") + ":" + "/".join(leg["symbol"] for leg in payload["legs"]),
        side=payload["side"], submitted_quantity=int(payload["submitted_quantity"]),
        submitted_price=payload["submitted_price"], order_type="limit", time_in_force="day",
        source="broker_service.submit_native_vertical",
    )
    if dry is not None:
        record_submit_result(key, dry)
        return {"order_id": dry.order_id, "dry_run": True}
    mutation = _begin_order_mutation(trade_ctx)
    try:
        response = client.request("post", "/v1/trade/order/multileg", body=payload)
        data = response.get("data", response) if isinstance(response, dict) else None
        if not isinstance(data, dict) or not data.get("order_id"):
            raise ValueError("native_combo_order_response_invalid")
        record_submit_result(key, data)
        return data
    except Exception as exc:
        record_submit_error(key, exc)
        raise
    finally:
        _invalidate_orders_after_mutation(mutation)


def get_option_chain_expiry_dates(quote_ctx: Any, symbol: str) -> list[Any]:
    _shared_market_data_slot(quote_ctx)
    return _adapter_for_context(quote_ctx).get_option_chain_expiry_dates(quote_ctx, symbol)


def get_option_chain_by_date(quote_ctx: Any, symbol: str, expiry_date: Any) -> list[Any]:
    _shared_market_data_slot(quote_ctx)
    return _adapter_for_context(quote_ctx).get_option_chain_by_date(quote_ctx, symbol, expiry_date)


def get_depth(quote_ctx: Any, symbol: str) -> Any:
    _shared_market_data_slot(quote_ctx)
    fn = getattr(quote_ctx, "depth", None)
    if callable(fn):
        return fn(symbol)
    return _adapter_for_context(quote_ctx).get_depth(quote_ctx, symbol)


def get_option_quotes(quote_ctx: Any, symbols: list[str]) -> list[Any]:
    _shared_market_data_slot(quote_ctx)
    fn = getattr(quote_ctx, "option_quote", None)
    if callable(fn):
        return fn(symbols)
    return _adapter_for_context(quote_ctx).get_option_quotes(quote_ctx, symbols)


def get_order_detail(trade_ctx: Any, order_id: str) -> Any:
    return _adapter_for_context(trade_ctx).get_order_detail(trade_ctx, order_id)


def get_history_candlesticks_by_date(
    quote_ctx: Any,
    *,
    symbol: str,
    period: Any,
    adjust_type: Any,
    start: Any,
    end: Any,
    trade_sessions: Any,
) -> list[Any]:
    _shared_market_data_slot(quote_ctx)
    return _adapter_for_context(quote_ctx).get_history_candlesticks_by_date(
        quote_ctx,
        symbol=symbol,
        period=period,
        adjust_type=adjust_type,
        start=start,
        end=end,
        trade_sessions=trade_sessions,
    )


def get_calc_indexes(quote_ctx: Any, symbols: list[str], indexes: list[Any]) -> list[Any]:
    return _adapter_for_context(quote_ctx).get_calc_indexes(quote_ctx, symbols, indexes)


def get_intraday(quote_ctx: Any, symbol: str) -> list[Any]:
    return _adapter_for_context(quote_ctx).get_intraday(quote_ctx, symbol)


def get_watchlist(quote_ctx: Any) -> list[Any]:
    return _adapter_for_context(quote_ctx).get_watchlist(quote_ctx)


class PairStopNotSubmitted(ValueError):
    """Positive evidence that no native order was sent for this stop intent."""


def assert_pair_stop_context(ctx, owner, account):
    """Native conditional orders may never default to the currently selected account."""
    with _CONTEXT_ADAPTER_LOCK:
        identity = dict(_CONTEXT_TRADE_IDENTITIES.get(id(ctx)) or {})
    if (identity.get('owner_id'), identity.get('broker_provider'), identity.get('account_id')) != (owner.lower(), 'longbridge', account):
        raise PairStopNotSubmitted('pair_stop_context_mismatch')


def submit_pair_stop(ctx, *, symbol, qty, trigger, owner, account, key):
    from decimal import Decimal
    from longbridge.openapi import OrderType, OrderSide, TimeInForceType, OutsideRTH
    assert_pair_stop_context(ctx, owner, account)
    from api.services.trade_safety import TradeSafetyBlocked
    try:
        order_key, dry = guard_before_submit_order(symbol=symbol, side='sell', submitted_quantity=qty,
            order_type='mit', time_in_force='gtc', submitted_price=trigger, source='etf_pair.protection',
            execution_scope=f'longbridge:{owner}:{account}'.lower(), client_request_id=key)
    except TradeSafetyBlocked as exc:
        if exc.reason in {'live_trading_kill_switch_enabled', 'trade_audit_unavailable'}:
            raise PairStopNotSubmitted(exc.reason) from exc
        raise
    if dry is not None:
        if not getattr(dry, 'idempotent_replay', False):
            record_submit_result(order_key, dry)
        return dry
    mutation = _begin_order_mutation(ctx)
    try:
        response = ctx.submit_order(symbol=symbol, order_type=OrderType.MIT, side=OrderSide.Sell,
            submitted_quantity=Decimal(qty), time_in_force=TimeInForceType.GoodTilCanceled,
            trigger_price=trigger, outside_rth=OutsideRTH.RTHOnly, remark='mt-' + key)
    except Exception as exc:
        record_submit_error(order_key, exc)
        raise
    finally:
        _invalidate_orders_after_mutation(mutation)
    record_submit_result(order_key, response)
    return response
