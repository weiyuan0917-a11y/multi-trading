from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException
from api import runtime_bridge as rt
from api.routers.local_context import get_local_context, get_local_owner

router = APIRouter(tags=["setup"])


def _require_owner(authorization: str | None, x_local_owner: str | None = None) -> str:
    return get_local_owner(authorization, x_local_owner)


@router.get("/setup/config")
def setup_config(authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_config(owner_id=user)


@router.post("/setup/config")
def setup_save_config(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_save_config(body, owner_id=user)


@router.post("/setup/cn-market-data/install")
def setup_install_cn_market_data_provider(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    _require_owner(authorization, x_local_owner)
    return rt.setup_install_cn_market_data_provider(body)


@router.post("/setup/risk-config")
def setup_risk_config(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    get_local_context(authorization, x_local_owner, x_api_key)
    return rt.setup_risk_config(body)


@router.get("/setup/services/status")
def setup_services_status(authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    owner = ""
    try:
        owner = get_local_owner(authorization, x_local_owner)
    except HTTPException:
        owner = ""
    return rt.setup_services_status(owner_id=owner)


@router.get("/setup/worker-instances")
def setup_worker_instances(
    active_only: bool = False,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_worker_instances(owner_id=user, active_only=active_only)


@router.get("/setup/public-ip")
def setup_public_ip(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    _require_owner(authorization, x_local_owner)
    return rt.setup_public_ip()


@router.get("/setup/accounts")
def setup_accounts(authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_accounts(owner_id=user)


@router.get("/setup/accounts/{account_id}")
def setup_account_detail(account_id: str, authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_account_detail(account_id=account_id, owner_id=user)


@router.post("/setup/accounts/register")
def setup_account_register(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner)
    return rt.setup_account_register(body, owner_id=identity.owner_id)


@router.post("/setup/accounts/{account_id}/connect")
def setup_account_connect(account_id: str, authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_account_connect(account_id=account_id, owner_id=user)


@router.post("/setup/accounts/{account_id}/disconnect")
def setup_account_disconnect(account_id: str, authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_account_disconnect(account_id=account_id, owner_id=user)


@router.delete("/setup/accounts/{account_id}")
def setup_account_delete(account_id: str, authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_account_delete(account_id=account_id, owner_id=user)


@router.get("/setup/longport/diagnostics")
def setup_longport_diagnostics(
    probe: bool = False,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_longport_diagnostics(probe=probe, owner_id=user)


@router.get("/setup/broker/diagnostics")
def setup_broker_diagnostics(
    probe: bool = False,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    """Provider-neutral alias; keep the historical longport route intact."""
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_longport_diagnostics(probe=probe, owner_id=user)


@router.post("/setup/services/start")
def setup_start_services(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    identity = get_local_context()
    return rt.setup_start_services(body, owner_id=identity.owner_id)


@router.post("/setup/services/stop")
def setup_stop_services(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_stop_services(body, owner_id=user)


@router.post("/setup/services/stop-all")
def setup_stop_all_services(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_stop_all_services(body, owner_id=user)


@router.post("/setup/services/restart-all")
def setup_restart_all_services(body: dict[str, Any] = Body(...), authorization: str | None = Header(default=None), x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner")) -> dict[str, Any]:
    user = _require_owner(authorization, x_local_owner)
    return rt.setup_restart_all_services(body, owner_id=user)
