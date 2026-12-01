from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Header, Query

from api import runtime_bridge as rt
from api.routers.local_context import get_local_context


router = APIRouter(prefix="/strategy/qqq-0dte/quote-collector", tags=["qqq-0dte-quote-collector"])


def _local_owner_id(
    authorization: str | None,
    x_local_owner: str | None,
    x_api_key: str | None,
) -> str:
    return get_local_context(authorization, x_local_owner, x_api_key).owner_id


@router.get("/config")
def qqq_0dte_quote_collector_config_get_route(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return {"ok": True, "config": rt.qqq_0dte_quote_collector_config_get(owner_id=owner_id)}


@router.put("/config")
def qqq_0dte_quote_collector_config_put_route(
    body: dict[str, Any] = Body(...),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    return rt.qqq_0dte_quote_collector_config_put(body if isinstance(body, dict) else {}, owner_id=identity.owner_id)


@router.get("/status")
def qqq_0dte_quote_collector_status_route(
    instance: str = Query(default="0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_runtime(owner_id=owner_id, instance=instance)


@router.get("/process-status")
def qqq_0dte_quote_collector_process_status_route(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_process_status(owner_id=owner_id)


@router.get("/flow-metrics")
def qqq_0dte_quote_collector_flow_metrics_route(
    instance: str = Query(default="0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_runtime(owner_id=owner_id, instance=instance)


@router.post("/evidence")
def qqq_0dte_quote_collector_evidence_route(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    """Append the current collector quality snapshot to the active version."""
    from api.services.agent_strategy_lab_service import default_root
    from api.services.quote_collector_evidence_service import append_quote_collector_evidence
    from api.services.strategy_version_service import StrategyVersionError

    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    instance = str(payload.get("instance") or "0dte").strip().lower()
    if instance not in {"0dte", "1dte"}:
        raise HTTPException(status_code=400, detail="unsupported_instance")
    try:
        metrics = rt.qqq_0dte_quote_collector_runtime(owner_id=identity.owner_id, instance=instance)
        return append_quote_collector_evidence(
            owner_id=identity.owner_id,
            instance=instance,
            metrics=metrics,
            version_id=str(payload.get("version_id") or "").strip() or None,
            root=default_root(),
        )
    except StrategyVersionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/start")
def qqq_0dte_quote_collector_start_route(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    return rt.qqq_0dte_quote_collector_start(owner_id=identity.owner_id)


@router.post("/stop")
def qqq_0dte_quote_collector_stop_route(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_stop(owner_id=identity.owner_id)


@router.get("/store-summary")
def qqq_0dte_quote_collector_store_summary_route(
    day: str | None = Query(default=None),
    underlying: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_store_summary(day=day, underlying=underlying, owner_id=owner_id)


@router.get("/telemetry")
def qqq_0dte_quote_collector_telemetry_route(
    day: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=500),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_telemetry(day=day, owner_id=owner_id, limit=limit)


@router.get("/data-quality")
def qqq_0dte_quote_collector_data_quality_route(
    day: str | None = Query(default=None),
    underlying: str | None = Query(default=None),
    expiry: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_data_quality(
        day=day,
        underlying=underlying,
        expiry=expiry,
        owner_id=owner_id,
    )


@router.get("/history")
def qqq_0dte_quote_collector_history_route(
    day: str | None = Query(default=None),
    underlying: str | None = Query(default=None),
    expiry: str | None = Query(default=None),
    option_symbol: str | None = Query(default=None),
    as_of: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
    offset: int = Query(default=0, ge=0),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_history(
        day=day,
        underlying=underlying,
        expiry=expiry,
        option_symbol=option_symbol,
        as_of=as_of,
        limit=limit,
        offset=offset,
        owner_id=owner_id,
    )


@router.get("/chain-metrics")
def qqq_0dte_quote_collector_chain_metrics_route(
    day: str | None = Query(default=None),
    underlying: str | None = Query(default=None),
    expiry: str | None = Query(default=None),
    as_of: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_chain_metrics(
        day=day,
        underlying=underlying,
        expiry=expiry,
        as_of=as_of,
        owner_id=owner_id,
    )


@router.get("/replay")
def qqq_0dte_quote_collector_replay_route(
    as_of: str = Query(...),
    underlying: str = Query(...),
    expiry: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=5000),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_owner_id(authorization, x_local_owner, x_api_key)
    return rt.qqq_0dte_quote_collector_replay(
        as_of=as_of,
        underlying=underlying,
        expiry=expiry,
        limit=limit,
        owner_id=owner_id,
    )
