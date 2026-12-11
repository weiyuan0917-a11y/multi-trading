from __future__ import annotations

import asyncio
import os
import queue
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Response, WebSocket, WebSocketDisconnect

from api import runtime_bridge as rt
from api.services import etf_pair_ai_auth, pair_event_review, pair_market_reference
import sqlite3
from api.services.pair_fundamentals import fetch_fundamentals
from api.services.pair_constituents import fetch_constituents
from api.services.etf_pair_ai import PairResearchRequest, ResearchError, research_status, score_pair, start_research
from api.schemas_backtest import BacktestKline
from api.schemas_auto_trader import FactorLabPaperWorkerRunBody
from api.factor_lab_risk import PaperRiskUpdateBody, PaperRiskResumeBody
from api.factor_lab_strategy import StrategyFreezeBody, StrategyRefreshBody, StrategyPublishBody
from api.factor_lab_sizing import LotPreviewBody
from api.routers.local_context import get_local_context
from api.services.strong_stock_realtime_service import get_strong_stock_realtime_service

router = APIRouter(tags=["auto-trader"])


def _pair_ai_identity(authorization=None, x_local_owner=None, x_api_key=None):
    return get_local_context()


@router.post("/auto-trader/pair-research/constituents")
def etf_pair_constituents(
    body: PairResearchRequest, response: Response, view: Literal["latest", "matched"] = "latest",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return fetch_constituents(body, view)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/auto-trader/pair-research/fundamentals")
def etf_pair_fundamentals(
    body: PairResearchRequest, response: Response,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return fetch_fundamentals(body)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/auto-trader/pair-research/event-review")
def etf_pair_event_review(
    response: Response, authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return pair_event_review.review(identity.owner_id)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise HTTPException(status_code=503, detail="暂时无法读取评分复盘。") from exc


@router.post("/auto-trader/pair-research/score")
def etf_pair_research_score(
    body: PairResearchRequest,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = _pair_ai_identity(authorization, x_local_owner, x_api_key)
    try:
        return score_pair(identity.owner_id, body)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/auto-trader/pair-research/jobs")
def etf_pair_research_start(
    body: PairResearchRequest, response: Response,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return start_research(identity.owner_id, body)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/auto-trader/pair-research/jobs/{job_id}")
def etf_pair_research_status(
    job_id: str, response: Response,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return research_status(identity.owner_id, job_id)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/auto-trader/pair-research/auth/status")
def etf_pair_ai_auth_status(
    response: Response,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return etf_pair_ai_auth.status(identity.owner_id)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/auto-trader/pair-research/auth/start")
def etf_pair_ai_auth_start(
    response: Response,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = _pair_ai_identity(authorization, x_local_owner, x_api_key)
    response.headers["Cache-Control"] = "no-store"
    try:
        return etf_pair_ai_auth.start(identity.owner_id)
    except ResearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/auto-trader/pair-worker/status")
def etf_pair_worker_status(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.etf_pair_worker_status(owner_id=identity.owner_id)


@router.post("/auto-trader/pair-worker/start")
def etf_pair_worker_start(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    try:
        return rt.etf_pair_worker_start(owner_id=identity.owner_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/auto-trader/pair-worker/stop")
def etf_pair_worker_stop(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.etf_pair_worker_stop(owner_id=identity.owner_id)


@router.get("/auto-trader/status")
def auto_trader_status(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = None
    try:
        owner_id = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    except Exception:
        owner_id = str(x_local_owner or "").strip().lower() or None
    return rt.auto_trader_status(owner_id=owner_id)


@router.get("/auto-trader/positions")
def auto_trader_positions(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_position_management_snapshot(owner_id=identity.owner_id)


@router.post("/auto-trader/positions/action")
def auto_trader_positions_action(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_position_management_action(body, owner_id=identity.owner_id)


@router.get("/auto-trader/positions/events")
def auto_trader_position_management_events(
    limit: int = 200,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_position_management_events(owner_id=identity.owner_id, limit=limit)


@router.post("/auto-trader/config")
def auto_trader_config(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_config(body, owner_id=identity.owner_id)


@router.get("/auto-trader/templates")
def auto_trader_templates() -> dict[str, Any]:
    return rt.auto_trader_templates()


@router.get("/auto-trader/config/policy")
def auto_trader_config_policy() -> dict[str, Any]:
    return rt.auto_trader_config_policy()


@router.post("/auto-trader/config/agent")
def auto_trader_config_agent_update(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_config_agent_update(body, owner_id=identity.owner_id)


@router.post("/auto-trader/template/apply")
def auto_trader_template_apply(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_template_apply(body, owner_id=identity.owner_id)


@router.get("/auto-trader/template/preview")
def auto_trader_template_preview(
    name: Literal["trend", "mean_reversion", "defensive"],
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_template_preview(name=name, owner_id=identity.owner_id)


@router.get("/auto-trader/config/export")
def auto_trader_export_config(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_export_config(owner_id=identity.owner_id)


@router.post("/auto-trader/config/import")
def auto_trader_import_config(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_import_config(body, owner_id=identity.owner_id)


@router.get("/auto-trader/config/backups")
def auto_trader_config_backups(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_config_backups(owner_id=identity.owner_id)


@router.post("/auto-trader/config/rollback")
def auto_trader_config_rollback(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_config_rollback(body, owner_id=identity.owner_id)


@router.get("/auto-trader/config/rollback/preview")
def auto_trader_config_rollback_preview(
    backup_id: str,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_config_rollback_preview(backup_id=backup_id, owner_id=identity.owner_id)


@router.get("/auto-trader/strong-stocks")
def auto_trader_strong_stocks(
    market: Literal["us", "hk", "cn"] = "us",
    limit: int = 8,
    kline: BacktestKline = "1d",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_strong_stocks(market=market, limit=limit, kline=kline, owner_id=identity.owner_id)


@router.get("/auto-trader/live-quotes")
def auto_trader_live_quotes(
    symbols: list[str] = Query(...),
    source: Literal["broker", "public"] = "broker",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_live_quotes(symbols=symbols, owner_id=identity.owner_id, source=source)


@router.post("/auto-trader/live-quote-stream/ticket")
def auto_trader_live_quote_stream_ticket(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return get_strong_stock_realtime_service().issue_ticket(identity.owner_id)


@router.websocket("/auto-trader/live-quote-stream")
async def auto_trader_live_quote_stream(websocket: WebSocket) -> None:
    await websocket.accept()
    owner_id = get_strong_stock_realtime_service().consume_ticket(str(websocket.query_params.get("ticket") or ""))
    if not owner_id:
        await websocket.close(code=1008, reason="stream_ticket_invalid_or_expired")
        return
    listener_id = ""
    try:
        request = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        raw_symbols = request.get("symbols") if isinstance(request, dict) else []
        symbols = raw_symbols if isinstance(raw_symbols, list) else []
        listener_id, listener, ready = get_strong_stock_realtime_service().open_listener(owner_id, symbols)
        await websocket.send_json(ready)
        while True:
            try:
                event = await asyncio.to_thread(listener.events.get, True, 15.0)
                await websocket.send_json(event)
            except queue.Empty:
                await websocket.send_json({"type": "heartbeat"})
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        try:
            await websocket.close(code=1011, reason="quote_stream_error")
        except Exception:
            pass
    finally:
        if listener_id:
            get_strong_stock_realtime_service().close_listener(listener_id)


@router.get("/auto-trader/pair-reference")
def auto_trader_pair_reference(
    market: Literal["us", "hk", "cn"], long_symbol: str, short_symbol: str,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return pair_market_reference.pair_reference(market, long_symbol, short_symbol)


@router.get("/auto-trader/pair-index-chart")
def auto_trader_pair_index_chart(
    symbol: str, period: Literal["1m", "5m", "15m", "1d"],
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    if symbol not in {s for s, _ in pair_market_reference.INDEX_CHARTS.values()}:
        raise HTTPException(status_code=400, detail="unsupported_pair_index")
    return pair_market_reference.index_chart(symbol, period)


@router.get("/auto-trader/market-chart")
def auto_trader_market_chart(
    symbol: str,
    period: Literal["1m", "5m", "15m", "1h", "4h", "1d", "1w", "1mo", "1y"] = "1d",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_market_chart(symbol=symbol, period=period, owner_id=identity.owner_id)


@router.get("/auto-trader/strategy-score")
def auto_trader_strategy_score(
    symbol: str,
    days: int = 120,
    kline: BacktestKline = "1d",
) -> dict[str, Any]:
    return rt.auto_trader_strategy_score(symbol=symbol, days=days, kline=kline)


@router.get("/auto-trader/strategies")
def auto_trader_strategies() -> dict[str, Any]:
    return rt.auto_trader_strategies()


@router.get("/auto-trader/diagnostics/readonly")
def auto_trader_readonly_diagnostics(
    symbol: str = "QQQ.US",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_readonly_diagnostics(symbol=symbol, owner_id=identity.owner_id)


@router.get("/auto-trader/pair-backtest")
def auto_trader_pair_backtest(
    market: Literal["us", "hk", "cn"] = "us",
    days: int = 180,
    kline: BacktestKline = "1d",
    initial_capital: float = 100000.0,
) -> dict[str, Any]:
    return rt.auto_trader_pair_backtest(market=market, days=days, kline=kline, initial_capital=initial_capital)


@router.post("/auto-trader/scan/run")
def auto_trader_scan_run(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_scan_run(owner_id=identity.owner_id)


@router.get("/auto-trader/signals")
def auto_trader_signals(
    status: str = "all",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = None
    try:
        owner_id = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    except Exception:
        owner_id = str(x_local_owner or "").strip().lower() or None
    return rt.auto_trader_signals(status=status, owner_id=owner_id)


@router.post("/auto-trader/signals/archive-legacy-unscoped")
def auto_trader_archive_legacy_unscoped_signals(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_archive_legacy_unscoped_signals(reason=f"manual:{identity.owner_id}")


@router.post("/auto-trader/signals/prune")
def auto_trader_prune_signals(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_prune_signals(reason=f"manual:{identity.owner_id}")


@router.post("/auto-trader/signals/{signal_id}/confirm")
def auto_trader_confirm(
    signal_id: str,
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_confirm(signal_id=signal_id, body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/signals/{signal_id}/confirm-preview")
def auto_trader_confirm_preview(
    signal_id: str,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_confirm_preview(signal_id=signal_id, owner_id=identity.owner_id)


@router.post("/auto-trader/signals/{signal_id}/sync")
def auto_trader_signal_sync(
    signal_id: str,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_signal_sync(signal_id=signal_id, owner_id=identity.owner_id)


@router.post("/auto-trader/signals/{signal_id}/resolve")
def auto_trader_signal_resolve(
    signal_id: str,
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_signal_resolve(signal_id=signal_id, body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/metrics/recent")
def auto_trader_metrics_recent(limit: int = 200, event: str | None = None) -> dict[str, Any]:
    return rt.auto_trader_metrics_recent(limit=limit, event=event)


@router.get("/auto-trader/metrics/sla")
def auto_trader_metrics_sla(window_minutes: int = 5, limit: int = 2000) -> dict[str, Any]:
    return rt.auto_trader_metrics_sla(window_minutes=window_minutes, limit=limit)


@router.get("/auto-trader/research/status")
def auto_trader_research_status() -> dict[str, Any]:
    return rt.auto_trader_research_status()


@router.get("/auto-trader/research/snapshot")
def auto_trader_research_snapshot() -> dict[str, Any]:
    return rt.auto_trader_research_snapshot()


@router.get("/auto-trader/research/fundamental-scores")
def auto_trader_fundamental_scores(
    market: Literal["us", "hk", "cn"] = "us",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_fundamental_scores(market=market, owner_id=identity.owner_id)


@router.post("/auto-trader/research/fundamental-scores/refresh")
def auto_trader_fundamental_scores_refresh(
    body: dict[str, Any] | None = Body(None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_fundamental_scores_refresh(body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/snapshots")
def auto_trader_research_snapshot_history_list(
    type: str,
    market: Literal["us", "hk", "cn"] = "us",
) -> dict[str, Any]:
    return rt.auto_trader_research_snapshot_history_list(history_type=type, market=market)


@router.get("/auto-trader/research/snapshots/{history_type}/{snapshot_id}")
def auto_trader_research_snapshot_history_get(
    history_type: str,
    snapshot_id: str,
    market: Literal["us", "hk", "cn"] = "us",
) -> dict[str, Any]:
    return rt.auto_trader_research_snapshot_history_get(history_type=history_type, snapshot_id=snapshot_id, market=market)


@router.post("/auto-trader/research/run")
def auto_trader_research_run(
    body: dict[str, Any] | None = Body(None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_research_run(body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/tasks/{task_id}")
def auto_trader_research_task_status(task_id: str) -> dict[str, Any]:
    return rt.auto_trader_research_task_status(task_id=task_id)


@router.post("/auto-trader/research/tasks/{task_id}/cancel")
def auto_trader_research_task_cancel(task_id: str) -> dict[str, Any]:
    return rt.auto_trader_research_task_cancel(task_id=task_id)


@router.get("/auto-trader/research/model-compare")
def auto_trader_research_model_compare(top: int = 10) -> dict[str, Any]:
    return rt.auto_trader_research_model_compare(top=top)


@router.get("/auto-trader/research/factor-lab/catalog")
def auto_trader_factor_lab_catalog() -> dict[str, Any]:
    return rt.auto_trader_factor_lab_catalog()


@router.post("/auto-trader/research/factor-lab/fundamentals/refresh")
def auto_trader_factor_lab_fundamental_refresh(
    body: dict[str, Any] = Body(default={}),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_fundamental_refresh(body=body, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/index/refresh")
def auto_trader_factor_lab_index_refresh(
    body: dict[str, Any] = Body(default={}),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_index_refresh(body=body, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/preflight")
def auto_trader_factor_lab_preflight(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_preflight(body=body, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/run")
def auto_trader_factor_lab_run(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_run(body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/latest")
def auto_trader_factor_lab_latest(
    market: Literal["us", "hk", "cn"] = "us",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_latest(market=market, owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/registry")
def auto_trader_factor_lab_registry(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_registry(owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/live/accounts")
def auto_trader_factor_lab_live_accounts(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_live_accounts(owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/live/{action}")
def auto_trader_factor_lab_live(
    action: Literal["status", "configure", "preview", "confirm", "refresh", "cancel", "pause", "rebind"],
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    from api.factor_lab_live import (LiveAccountBody, LivePolicyBody, LivePreviewBody, LiveConfirmBody,
                                     LiveCancelBody, LiveRebindBody)
    from pydantic import ValidationError
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    model = {"configure": LivePolicyBody, "preview": LivePreviewBody, "confirm": LiveConfirmBody,
             "cancel": LiveCancelBody, "rebind": LiveRebindBody}.get(action, LiveAccountBody)
    try:
        parsed = model.model_validate(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="factor_live_request_invalid") from exc
    return rt.auto_trader_factor_lab_live(action, parsed.model_dump(), owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/strategies")
def auto_trader_factor_lab_strategies(
    market: Literal["us", "hk", "cn"] = Query(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_strategies("list", market, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/strategies/freeze")
def auto_trader_factor_lab_freeze_strategy(
    body: StrategyFreezeBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_strategies("freeze", body.market, body.model_dump(), owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/strategies/refresh")
def auto_trader_factor_lab_refresh_strategy(
    body: StrategyRefreshBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_strategies("refresh", body.market, body.model_dump(), owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/strategies/publish")
def auto_trader_factor_lab_publish_strategy(
    body: StrategyPublishBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_strategies("publish", body.market, body.model_dump(), owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/experiments")
def auto_trader_factor_lab_experiments(
    limit: int = Query(default=50, ge=1, le=500),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_experiments(limit=limit, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/lot-preview")
def auto_trader_factor_lab_lot_preview(
    body: LotPreviewBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_lot_preview(body.model_dump(), owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/paper-handoffs")
def auto_trader_factor_lab_publish_paper_handoff(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_publish_paper_handoff(body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/paper-handoffs")
def auto_trader_factor_lab_paper_handoffs(
    limit: int = Query(default=50, ge=1, le=500),
    market: Literal["us", "hk", "cn"] | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_paper_handoffs(limit=limit, owner_id=identity.owner_id, market=market)


@router.post("/auto-trader/research/factor-lab/paper-handoffs/{handoff_id}/consume")
def auto_trader_factor_lab_consume_paper_handoff(
    handoff_id: str,
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_consume_paper_handoff(handoff_id=handoff_id, body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/paper-ledger")
def auto_trader_factor_lab_paper_ledger(
    market: Literal["us", "hk", "cn"] | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_paper_ledger(owner_id=identity.owner_id, market=market)


@router.get("/auto-trader/research/factor-lab/paper-accounts")
def auto_trader_factor_lab_paper_accounts(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_paper_accounts(owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/paper-events")
def auto_trader_factor_lab_paper_events(
    limit: int = Query(default=50, ge=1, le=500),
    market: Literal["us", "hk", "cn"] | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_paper_events(limit=limit, owner_id=identity.owner_id, market=market)


@router.get("/auto-trader/research/factor-lab/paper-risk")
def auto_trader_factor_lab_paper_risk(
    market: Literal["us", "hk", "cn"] = Query(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_paper_risk("status", market, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/paper-risk/configure")
def auto_trader_factor_lab_configure_paper_risk(
    body: PaperRiskUpdateBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_paper_risk("configure", body.market, body.model_dump(), owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/paper-risk/resume")
def auto_trader_factor_lab_resume_paper_risk(
    body: PaperRiskResumeBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_paper_risk("resume", body.market, body.model_dump(), owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/paper-worker/run-once")
def auto_trader_factor_lab_run_paper_worker(
    body: FactorLabPaperWorkerRunBody = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_run_paper_worker(body=body.model_dump(mode="json"), owner_id=identity.owner_id)


@router.get("/auto-trader/research/factor-lab/paper-worker/status")
def auto_trader_factor_lab_paper_worker_status(
    market: Literal["us", "hk", "cn"] | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_factor_lab_paper_worker_control("status", {"market": market}, owner_id=identity.owner_id)


@router.post("/auto-trader/research/factor-lab/paper-worker/{action}")
def auto_trader_factor_lab_paper_worker_control(
    action: Literal["start", "stop"],
    body: FactorLabPaperWorkerRunBody = Body(default=FactorLabPaperWorkerRunBody()),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_factor_lab_paper_worker_control(action, body.model_dump(mode="json"), owner_id=identity.owner_id)


@router.post("/auto-trader/research/strategy-matrix/run")
def auto_trader_research_strategy_matrix_run(
    body: dict[str, Any] | None = Body(None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_research_strategy_matrix_run(body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/strategy-matrix/result")
def auto_trader_research_strategy_matrix_result(market: str | None = None) -> dict[str, Any]:
    return rt.auto_trader_research_strategy_matrix_result(market=market)


@router.post("/auto-trader/research/ml-matrix/run")
def auto_trader_research_ml_matrix_run(
    body: dict[str, Any] | None = Body(None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.auto_trader_research_ml_matrix_run(body=body, owner_id=identity.owner_id)


@router.get("/auto-trader/research/ml-matrix/result")
def auto_trader_research_ml_matrix_result(market: str | None = None) -> dict[str, Any]:
    return rt.auto_trader_research_ml_matrix_result(market=market)


@router.post("/auto-trader/research/ml-matrix/apply-to-config")
def auto_trader_research_ml_matrix_apply_to_config(
    body: dict[str, Any] | None = Body(None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, "stock_auto_trading", x_api_key)
    return rt.auto_trader_research_ml_matrix_apply_to_config(body=body)


@router.get("/auto-trader/research/ab-report")
def auto_trader_research_ab_report() -> dict[str, Any]:
    return rt.auto_trader_research_ab_report()


@router.get("/auto-trader/research/ab-report/markdown")
def auto_trader_research_ab_report_markdown() -> dict[str, Any]:
    return rt.auto_trader_research_ab_report_markdown()


@router.post("/auto-trader/pair-worker/review")
def etf_pair_worker_review(
    pair_id: str = Body(min_length=1, max_length=200),
    key: str = Body(min_length=1, max_length=200),
    order_id: str | None = Body(default=None, max_length=200),
    worker: dict = Depends(etf_pair_worker_status),
) -> dict[str, Any]:
    from api.etf_pair_manual_review import review_order
    from api.etf_pair_recovery import PairJournal, scope_key

    owner = worker.get("owner_id")
    context = rt._auto_trader_status_context(owner)
    if not owner or context.get("owner_id") != owner:
        raise HTTPException(409, "无法确认当前交易账户，请刷新后重试。")
    try:
        return review_order(PairJournal(), scope_key(context), pair_id, key, (order_id or "").strip())
    except ValueError as exc:
        messages = {
            "order_not_found": "当前账户和配对中没有这笔委托。",
            "missing_rejection_receipt": "未找到这笔委托的明确拒单回报，请填写对应的券商订单号。",
            "order_still_open": "券商委托尚未结束，请在撤单完成或全部成交后重试。",
            "identity_mismatch": "券商订单与这笔委托不匹配，请核对订单号。",
            "quantity_mismatch": "券商订单数量与本地记录不一致。",
            "fill_unverified": "成交明细尚未核对完整，请稍后重试。",
        }
        raise HTTPException(409, messages.get(str(exc), "当前记录无法核实，请刷新后重试。")) from exc
    except (RuntimeError, OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "读取券商回报或本地记录失败，请稍后重试。") from exc
