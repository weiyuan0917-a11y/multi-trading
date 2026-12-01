from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException, Query
from fastapi.responses import FileResponse

from api.routers.local_context import get_local_context
from api.services import audit_service

router = APIRouter(prefix="/audit", tags=["audit"])


def _owner_id(authorization: str | None, x_local_owner: str | None, x_api_key: str | None) -> str:
    """Audit data is always scoped to the local owner."""
    return get_local_context(authorization, x_local_owner, x_api_key).owner_id


@router.post("/runs")
def create_audit_run(
    body: dict[str, Any] = Body(default={}),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    return audit_service.begin_run(
        body.get("context") if isinstance(body.get("context"), dict) else {},
        owner_id=_owner_id(authorization, x_local_owner, x_api_key),
        account_id=body.get("account_id"),
    )


@router.get("/runs")
def list_audit_runs(
    limit: int = Query(50, ge=1, le=500),
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    return {"runs": audit_service.list_runs(limit, owner_id=_owner_id(authorization, x_local_owner, x_api_key), account_id=account_id)}


@router.get("/runs/{audit_run_id}")
def get_audit_run(
    audit_run_id: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    report = audit_service.get_report(audit_run_id, owner_id=_owner_id(authorization, x_local_owner, x_api_key), account_id=account_id)
    if report is None:
        raise HTTPException(status_code=404, detail="audit_run_not_found")
    return report


@router.post("/runs/{audit_run_id}/export")
def create_audit_export(
    audit_run_id: str,
    body: dict[str, Any] = Body(default={}),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    try:
        return audit_service.export_report(audit_run_id, owner_id=_owner_id(authorization, x_local_owner, x_api_key), account_id=body.get("account_id"))
    except KeyError:
        raise HTTPException(status_code=404, detail="audit_run_not_found") from None


@router.get("/runs/{audit_run_id}/export")
def download_audit_export(
    audit_run_id: str,
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> FileResponse:
    try:
        exported = audit_service.export_report(audit_run_id, owner_id=_owner_id(authorization, x_local_owner, x_api_key), account_id=account_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="audit_run_not_found") from None
    return FileResponse(exported["path"], media_type="application/zip", filename=f"{audit_run_id}.zip")


@router.get("/verify")
def verify_audit_chain(
    account_id: str | None = None,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    return audit_service.verify_chain(owner_id=_owner_id(authorization, x_local_owner, x_api_key), account_id=account_id)
