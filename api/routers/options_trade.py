from __future__ import annotations

from typing import Any
from pathlib import Path

from fastapi import APIRouter, Body, Header, HTTPException

from api import runtime_bridge as rt
from api.routers.local_context import get_local_context
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal


class CreditSpreadSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    right: Literal["call", "put"]
    spot: float = Field(gt=0)
    at: str
    expiry: str
    range_high: float = Field(gt=0)
    range_low: float = Field(gt=0)


class CreditSpreadCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    action: Literal["select", "enter", "close", "cancel", "recover"]
    account_id: str = Field(min_length=1, max_length=120)
    combo_id: str | None = Field(default=None, pattern="^[a-f0-9]{40}$")
    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    signal: CreditSpreadSignal | None = None
    strategy_config: dict | None = None
    short_symbol: str | None = None
    protection_symbol: str | None = None
    release_id: str | None = None
    config_hash: str | None = None
    worker_id: str | None = Field(default=None, max_length=200)
    confirmation_token: str | None = None
    broker_order_id: str | None = Field(default=None, pattern="^[0-9]+$")
    closing: bool = False


class IronSpreadSignal(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    spot: float = Field(gt=0)
    at: str
    expiry: str


class IronSpreadCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    action: Literal["select", "quotes"]
    account_id: str = Field(min_length=1, max_length=120)
    signal: IronSpreadSignal | None = None
    strategy_config: dict | None = None
    symbols: list[str] | None = None

router = APIRouter(tags=["options-trade"])


class CreditSpreadReadiness(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    account_id: str = Field(min_length=1, max_length=120)
    permission_confirmed: bool
    native_leg_directions_confirmed: bool
    verified_rights: list[Literal["call", "put"]] = Field(min_length=1, max_length=2)
    broker_evidence: str = Field(min_length=10, max_length=2000)
    margin_reservation_usd: float = Field(gt=0)
    expires_at: str
    confirmation_token: str | None = None


@router.post("/options/credit-spread-readiness")
def credit_spread_readiness_save(body: CreditSpreadReadiness, authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None, alias="X-Api-Key"), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")):
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    m = rt._m()
    m._ensure_l3_confirmation(body.confirmation_token, owner_id=owner)
    from api.services.credit_spread_execution import save_readiness
    try:
        evidence = body.model_dump(exclude={"account_id", "confirmation_token"})
        return {"ok": True, "readiness": save_readiness(Path(m.ROOT), owner, body.account_id, evidence), "orders_sent": False}
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.get("/options/credit-spread-readiness")
def credit_spread_readiness_get(account_id: str, authorization: str | None = Header(default=None), x_api_key: str | None = Header(default=None, alias="X-Api-Key"), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")):
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    from api.services.credit_spread_execution import read_config, scope_paths
    try:
        directory, _, _ = scope_paths(Path(rt._m().ROOT), owner, account_id)
        raw, _ = read_config(directory, account_id)
        return {"ok": True, "readiness": raw.get("credit_spread_account_readiness"), "orders_sent": False}
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


@router.post("/options/credit-spread")
def credit_spread_command(
    body: CreditSpreadCommand,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    from api.services import credit_spread_execution as spread
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
    from mcp_server.strategy_qqq_0dte.credit_spread import validate_config
    m = rt._m()
    if body.action != "select":
        m._ensure_l3_confirmation(body.confirmation_token, owner_id=owner)
    qctx, tctx = m.ensure_contexts(body.account_id, owner_id=owner)
    root = Path(m.ROOT)
    try:
        if body.action == "select":
            if body.signal is None:
                raise ValueError("spread_signal_required")
            cfg = Qqq0dteConfig.from_dict(body.strategy_config or {})
            validate_config(cfg)
            return {"ok": True, "spread": spread.select_live(qctx, cfg, body.signal.model_dump()), "orders_sent": False}
        if body.action == "enter":
            if body.signal is None or not body.request_id or not body.short_symbol or not body.protection_symbol:
                raise ValueError("spread_entry_fields_required")
            result = spread.enter(root, owner, body.account_id, body.model_dump(), qctx, tctx)
        elif not body.combo_id:
            raise ValueError("spread_combo_id_required")
        elif body.action == "close":
            result = spread.close(root, owner, body.account_id, body.combo_id, qctx, tctx)
        elif body.action == "cancel":
            result = spread.cancel(root, owner, body.account_id, body.combo_id, tctx)
        else:
            if not body.broker_order_id:
                raise ValueError("spread_broker_order_id_required")
            result = spread.recover(root, owner, body.account_id, body.combo_id, body.broker_order_id, body.closing, tctx)
        return {"ok": True, "combo": result}
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=409, detail={"error": "credit_spread_blocked", "reason": str(exc)}) from None


@router.get("/options/credit-spreads")
def credit_spread_positions(
    account_id: str,
    refresh: bool = False,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    from api.services import credit_spread_execution as spread
    m = rt._m()
    _, scope, store = spread.scope_paths(Path(m.ROOT), owner, account_id)
    rows = store.rows(scope)
    if refresh:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner)
        rows = [spread.observe(Path(m.ROOT), owner, account_id, row["id"], tctx) if row["state"] not in {"dry_run", "closed", "cancelled", "rejected"} else row for row in rows]
    return {"ok": True, "combos": rows, "orders_sent": False}


@router.get("/options/credit-spread-quotes")
def credit_spread_quotes(
    short_symbol: str,
    protection_symbol: str,
    account_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    from api.services.credit_spread_execution import fresh_quotes, spread_meta
    try:
        spread_meta(short_symbol, protection_symbol)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    qctx, _ = rt._m().ensure_contexts(account_id, owner_id=owner)
    return {"ok": True, "quotes": fresh_quotes(qctx, [short_symbol, protection_symbol]), "orders_sent": False}


@router.post("/options/iron-spread")
def iron_spread_command(
    body: IronSpreadCommand,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    from api.services import iron_spread_execution as spread
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
    from mcp_server.strategy_qqq_0dte.iron_spread import IRON_VARIANTS
    if body.action == "select" and body.signal is None:
        raise HTTPException(status_code=409, detail={"error": "iron_spread_signal_required"})
    qctx, _ = rt._m().ensure_contexts(body.account_id, owner_id=owner)
    try:
        if body.action == "select":
            cfg = Qqq0dteConfig.from_dict(body.strategy_config or {})
            if cfg.strategy_variant not in IRON_VARIANTS:
                raise ValueError("iron_spread_variant_required")
            chosen = spread.select_live(qctx, cfg, body.signal.model_dump())
            return {"ok": True, "spread": chosen, "orders_sent": False, "execution_model": "iron_four_leg_local_sim.v1", "simulation_only": True}
        symbols = [str(item).upper() for item in (body.symbols or [])]
        if len(symbols) != 4:
            raise ValueError("iron_spread_four_symbols_required")
        return {"ok": True, "quotes": spread.position_quotes(qctx, {"legs": [{"symbol": item} for item in symbols]}), "orders_sent": False, "execution_model": "iron_four_leg_local_sim.v1", "simulation_only": True}
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=409, detail={"error": "iron_spread_local_simulation_blocked", "reason": str(exc)}) from None


@router.get("/options/iron-spread-simulation")
def iron_spread_simulation_state(
    account_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    from api.services.iron_spread_simulation import load
    try:
        state = load(Path(rt._m().ROOT), owner, account_id)
        return {"ok": True, "state": state, "orders_sent": False, "execution_model": "iron_four_leg_local_sim.v1", "simulation_only": True}
    except (ValueError, OSError, TypeError) as exc:
        raise HTTPException(status_code=409, detail={"error": "iron_spread_state_unavailable", "reason": str(exc)}) from None


def _extract_bearer(authorization: str | None) -> str:
    raw = str(authorization or "").strip()
    if not raw:
        return ""
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    return raw


def _require_user(authorization: str | None, x_api_key: str | None, x_local_owner: str | None = None) -> str:
    """
    浏览器：Authorization: Bearer <session token>
    本机 Worker / 脚本：X-Api-Key: <api_key>（控制台「API Key」页生成）
    """
    return get_local_context(authorization, x_local_owner, x_api_key).owner_id


def _require_feature(
    feature: str,
    authorization: str | None,
    x_api_key: str | None,
    x_local_owner: str | None = None,
) -> str:
    return get_local_context(authorization, x_local_owner, feature, x_api_key).owner_id


@router.get("/trade/account")
def trade_account(
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_user(authorization, x_api_key, x_local_owner)
    return rt.trade_account(account_id=account_id, owner_id=owner_id)


@router.get("/options/expiries")
def options_expiries(
    symbol: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_expiries(symbol=symbol, account_id=account_id, owner_id=owner_id)


@router.get("/options/depth")
def options_depth(
    symbol: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_depth(symbol=symbol, account_id=account_id, owner_id=owner_id)


@router.get("/options/chain")
def options_chain(
    symbol: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    expiry_date: str | None = None,
    min_strike: float | None = None,
    max_strike: float | None = None,
    standard_only: bool = False,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_chain(
        symbol=symbol,
        account_id=account_id,
        owner_id=owner_id,
        expiry_date=expiry_date,
        min_strike=min_strike,
        max_strike=max_strike,
        standard_only=standard_only,
        limit=limit,
        offset=offset,
    )


@router.post("/options/fee-estimate")
def options_fee_estimate(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_fee_estimate(body)


@router.post("/options/order")
def options_order(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_order(body, owner_id=owner_id)


@router.post("/options/order/{order_id}/cancel")
def options_cancel_order(
    order_id: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.trade_cancel_order(order_id=order_id, account_id=account_id, owner_id=owner_id)


@router.get("/options/orders")
def options_orders(
    status: str = "all",
    account_id: str | None = None,
    purpose: str = "safety",
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_orders(status=status, account_id=account_id, owner_id=owner_id, purpose=purpose)


@router.get("/options/positions")
def options_positions(
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_positions(account_id=account_id, owner_id=owner_id)


@router.get("/options/pnl-calendar")
def options_pnl_calendar(
    from_date: str,
    to_date: str,
    tz: str = "America/New_York",
    symbol: str | None = None,
    summary_only: bool = False,
    refresh_recent_days: int = 0,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("option_trading", authorization, x_api_key, x_local_owner)
    return rt.options_pnl_calendar(
        from_date=from_date,
        to_date=to_date,
        tz=tz,
        symbol=symbol,
        summary_only=summary_only,
        refresh_recent_days=refresh_recent_days,
        account_id=account_id,
        owner_id=owner_id,
    )


@router.post("/options/backtest")
def options_backtest(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, "backtest", x_api_key)
    return rt.options_backtest(body)


@router.post("/options/synthetic-path")
def options_synthetic_path(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """标的 K 线 + 滚动历史波动率 + BS 合成单腿或垂直价差理论价序列（无期权历史 K 线时使用）。"""
    return rt.options_synthetic_path(body)


@router.get("/trade/positions")
def trade_positions(
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_user(authorization, x_api_key, x_local_owner)
    return rt.trade_positions(account_id=account_id, owner_id=owner_id)


@router.get("/trade/orders")
def trade_orders(
    status: str = "all",
    account_id: str | None = None,
    purpose: str = "safety",
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_user(authorization, x_api_key, x_local_owner)
    return rt.trade_orders(status=status, account_id=account_id, owner_id=owner_id, purpose=purpose)


@router.get("/trade/pnl-calendar")
def trade_pnl_calendar(
    from_date: str,
    to_date: str,
    tz: str = "America/New_York",
    symbol: str | None = None,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_user(authorization, x_api_key, x_local_owner)
    return rt.trade_pnl_calendar(
        from_date=from_date,
        to_date=to_date,
        tz=tz,
        symbol=symbol,
        account_id=account_id,
        owner_id=owner_id,
    )


@router.get("/trade/order/{order_id}")
def trade_order_detail(
    order_id: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_user(authorization, x_api_key, x_local_owner)
    return rt.trade_order_detail(order_id=order_id, account_id=account_id, owner_id=owner_id)


@router.post("/trade/order")
def trade_submit_order(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("stock_trading", authorization, x_api_key, x_local_owner)
    return rt.trade_submit_order(body, owner_id=owner_id)


@router.post("/trade/order/{order_id}/cancel")
def trade_cancel_order(
    order_id: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner_id = _require_feature("stock_trading", authorization, x_api_key, x_local_owner)
    return rt.trade_cancel_order(order_id=order_id, account_id=account_id, owner_id=owner_id)
