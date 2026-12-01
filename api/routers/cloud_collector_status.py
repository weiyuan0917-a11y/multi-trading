from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Header

from api.services.cloud_collector_status_service import get_cloud_collector_status, sync_option_history_to_local
from api.routers.local_context import get_local_context


router = APIRouter(prefix="/admin/cloud-collector", tags=["cloud-collector-status"])


@router.get("/status")
def cloud_collector_status_route(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, x_api_key)
    return get_cloud_collector_status()


@router.post("/options-history/download")
def cloud_collector_options_history_download_route(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, x_api_key)
    payload = body if isinstance(body, dict) else {}
    return sync_option_history_to_local(
        symbol=str(payload.get("symbol") or "QQQ.US"),
        max_days=int(payload.get("max_days") or 60),
        refresh_today=bool(payload.get("refresh_today")),
    )
