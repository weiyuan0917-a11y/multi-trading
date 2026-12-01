from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException, Query

from api import runtime_bridge as rt
from api.routers.local_context import get_local_context

router = APIRouter(prefix="/backtests", tags=["backtests"])


@router.get("")
def list_backtest_tasks(
    limit: int = Query(50, ge=1, le=200),
    kind: str | None = None,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    return rt.backtests_list(limit=limit, kind=kind, owner_id=None)


@router.post("")
def create_backtest_task(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = get_local_context(authorization, x_local_owner, x_api_key).owner_id
    return rt.backtests_create(body, owner_id=owner)


@router.get("/{task_id}")
def get_backtest_task(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    out = rt.backtests_get(task_id, owner_id=None)
    if not out:
        raise HTTPException(status_code=404, detail="backtest_task_not_found")
    return out


@router.get("/{task_id}/events")
def get_backtest_task_events(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    out = rt.backtests_events(task_id, owner_id=None)
    if not out.get("ok"):
        raise HTTPException(status_code=404, detail="backtest_task_not_found")
    return out


@router.post("/{task_id}/cancel")
def cancel_backtest_task(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    return rt.backtests_cancel(task_id, owner_id=None)
