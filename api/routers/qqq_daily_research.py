from __future__ import annotations

from datetime import date
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool

from api.routers.local_context import get_local_context
from api.services import qqq_daily_research_service as research
from api.services import qqq_0dte_opportunity_walk_forward as walk_forward
from api.services.qqq_daily_research_calendar import latest_completed_session, parse_session_date
from api.services.qqq_daily_research_scheduler import automation_status, configure_automation

router = APIRouter(prefix="/daily-research", tags=["qqq-daily-research"])


class ArchiveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_date: date | None = None
    refresh: StrictBool = False


class AutomationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


def _error(exc: ValueError) -> HTTPException:
    reason = str(exc)
    if reason in {"report_not_found", "daily_research_not_found"}:
        return HTTPException(404, detail="该交易日尚未归档。")
    if reason in {"session_not_completed", "session_not_closed", "session_not_ready"}:
        return HTTPException(400, detail="请在美东交易日收盘 20 分钟后归档。")
    if reason in {"non_trading_day", "not_a_trading_day", "not_trading_session", "not_a_trading_session"}:
        return HTTPException(400, detail="所选日期不是美股交易日。")
    return HTTPException(400, detail="日期或归档请求无效。")


@router.get("")
def list_reports(
    limit: int = Query(30, ge=1, le=120),
    authorization: str | None = Header(None),
    x_local_owner: str | None = Header(None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    return {**research.list_daily_research(owner_id=owner, limit=limit), "automation": automation_status(owner_id=owner)}


@router.post("/archive")
def archive_report(
    body: ArchiveRequest,
    authorization: str | None = Header(None),
    x_local_owner: str | None = Header(None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    try:
        day = body.session_date.isoformat() if body.session_date else latest_completed_session()
        result = research.archive_daily_research(owner_id=owner, session_date=day, refresh=body.refresh)
    except ValueError as exc:
        raise _error(exc) from exc
    return result


@router.post("/automation")
def update_automation(
    body: AutomationRequest,
    authorization: str | None = Header(None),
    x_local_owner: str | None = Header(None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    return {"ok": True, "automation": configure_automation(owner_id=owner, enabled=body.enabled)}


@router.get("/walk-forward")
def opportunity_walk_forward(
    end_date: str | None = Query(None, min_length=10, max_length=10),
    train_sessions: int = Query(20, ge=1, le=120),
    test_sessions: int = Query(5, ge=1, le=60),
    min_samples: int = Query(5, ge=1, le=10_000),
    authorization: str | None = Header(None),
    x_local_owner: str | None = Header(None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(None, alias="X-Api-Key"),
) -> dict[str, Any]:
    """Return archival walk-forward research without changing live strategy state."""
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    try:
        return walk_forward.build_opportunity_walk_forward(
            owner_id=owner,
            end_date=end_date,
            train_sessions=train_sessions,
            test_sessions=test_sessions,
            min_samples=min_samples,
        )
    except ValueError as exc:
        raise _error(exc) from exc


@router.get("/{session_date}/export")
def export_report(
    session_date: str,
    revision: int | None = Query(None, ge=1),
    authorization: str | None = Header(None),
    x_local_owner: str | None = Header(None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(None, alias="X-Api-Key"),
) -> JSONResponse:
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    try:
        day = parse_session_date(session_date).isoformat()
        result = research.get_daily_research(owner_id=owner, session_date=day, revision=revision)
    except ValueError as exc:
        raise _error(exc) from exc
    if not result.get("ok"):
        raise HTTPException(404, detail="该交易日尚未归档。")
    return JSONResponse(result["report"], headers={"Content-Disposition": f'attachment; filename="QQQ-daily-research-{day}.json"', "Cache-Control": "no-store"})


@router.get("/{session_date}")
def get_report(
    session_date: str,
    revision: int | None = Query(None, ge=1),
    authorization: str | None = Header(None),
    x_local_owner: str | None = Header(None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    try:
        result = research.get_daily_research(owner_id=owner, session_date=parse_session_date(session_date).isoformat(), revision=revision)
    except ValueError as exc:
        raise _error(exc) from exc
    if not result.get("ok"):
        raise HTTPException(404, detail="该交易日尚未归档。")
    return result
