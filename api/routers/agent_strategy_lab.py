from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Header, HTTPException, Query, Request

from api import runtime_bridge as rt
from api.routers.local_context import get_local_context
from api.services.agent_strategy_lab_service import (
    AgentStrategyLabError,
    arm_candidate_shadow_observation,
    approve_candidate,
    build_data_quality_report,
    create_auto_tune_task,
    create_lab_task,
    create_matrix_research_task,
    create_lab_run,
    create_revalidate_candidate_task,
    get_lab_task,
    get_lab_run,
    lab_status,
    list_approvals,
    list_lab_tasks,
    list_lab_runs,
    list_matrix_snapshots,
    normalize_instance,
    preview_candidate_diff,
    run_candidate_shadow_trial,
    run_candidate_real_option_replay,
    rollback_approval,
    stop_shadow_observation,
)
from api.services.shadow_journal_service import (
    analyze_shadow_journal_csv,
    analyze_shadow_journal_records,
    load_shadow_journal_latest,
    save_shadow_journal_latest,
)
from api.services.strategy_workspace_service import (
    StrategyWorkspaceError,
    build_strategy_workspace_overview,
    build_strategy_workspace_snapshot,
)

router = APIRouter(prefix="/agent-strategy-lab", tags=["agent-strategy-lab"])

from api.routers.qqq_daily_research import router as daily_research_router

router.include_router(daily_research_router)


@router.get("/workspace-snapshot")
def agent_strategy_lab_workspace_snapshot(
    instance: str = Query("0dte"),
    run_id: str | None = Query(None),
    candidate_id: str | None = Query(None),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return build_strategy_workspace_snapshot(
            owner_id=identity.owner_id,
            instance=instance,
            run_id=run_id,
            candidate_id=candidate_id,
        )
    except StrategyWorkspaceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/workspace-overview")
def agent_strategy_lab_workspace_overview(
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    from api.services.agent_strategy_lab_service import default_root

    try:
        return build_strategy_workspace_overview(owner_id=identity.owner_id, root=default_root())
    except StrategyWorkspaceError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/workspace-migration/reconcile")
def agent_strategy_lab_workspace_migration(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    """Plan or commit the one-way migration of legacy workspace projections."""
    payload = body if isinstance(body, dict) else {}
    raw_dry_run = payload.get("dry_run", True)
    if isinstance(raw_dry_run, str):
        dry_run = raw_dry_run.strip().lower() not in {"0", "false", "no", "commit"}
    else:
        dry_run = bool(raw_dry_run)
    identity = (get_local_context(authorization, x_local_owner, x_api_key)
                if dry_run else get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key))
    from api.services.strategy_workspace_migration_service import reconcile_strategy_workspace

    try:
        return reconcile_strategy_workspace(
            owner_id=identity.owner_id,
            instance=str(payload.get("instance") or "0dte"),
            dry_run=dry_run,
        )
    except Exception as exc:
        status = int(getattr(exc, "status", 500) or 500)
        raise HTTPException(status_code=status, detail=str(exc) or "strategy_workspace_migration_error") from exc


@router.get("/workspace-recovery")
def agent_strategy_lab_workspace_recovery(
    instance: str = Query("0dte"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.agent_strategy_lab_service import default_root
    from api.services.strategy_operation_recovery_service import reconcile_strategy_operation_journal

    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return reconcile_strategy_operation_journal(owner_id=identity.owner_id, instance=instance, root=default_root(), persist=False)
    except Exception as exc:
        status = int(getattr(exc, "status", 500) or 500)
        raise HTTPException(status_code=status, detail=str(exc) or "strategy_workspace_recovery_error") from exc


@router.get("/workspace-evidence-policy")
def agent_strategy_lab_workspace_evidence_policy(
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    max_age_days: int | None = Query(None, ge=1, le=365),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.agent_strategy_lab_service import default_root
    from api.services.strategy_version_service import StrategyVersionError, audit_release_evidence_policies

    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return audit_release_evidence_policies(
            owner_id=identity.owner_id, instance=instance, root=default_root(), max_age_days=max_age_days,
        )
    except StrategyVersionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/workspace-evidence-policy/config")
def agent_strategy_lab_workspace_evidence_policy_config(
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.agent_strategy_lab_service import default_root
    from api.services.strategy_version_service import StrategyVersionError, load_evidence_policy_config

    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return load_evidence_policy_config(owner_id=identity.owner_id, instance=instance, root=default_root())
    except StrategyVersionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.put("/workspace-evidence-policy/config")
def agent_strategy_lab_update_workspace_evidence_policy_config(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.agent_strategy_lab_service import default_root
    from api.services.strategy_version_service import StrategyVersionError, save_evidence_policy_config

    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    instance = str(payload.get("instance") or "0dte")
    policy = payload.get("policy")
    if not isinstance(policy, dict):
        raise HTTPException(status_code=400, detail="evidence_policy_config_required")
    expected_revision = payload.get("expected_revision")
    try:
        config = save_evidence_policy_config(
            owner_id=identity.owner_id,
            instance=instance,
            config=policy,
            expected_revision=expected_revision,
            updated_by=identity.owner_id,
            root=default_root(),
        )
        return {"ok": True, "config": config}
    except StrategyVersionError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/workspace-recovery/reconcile")
def agent_strategy_lab_workspace_recovery_reconcile(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.agent_strategy_lab_service import default_root
    from api.services.strategy_operation_recovery_service import reconcile_strategy_operation_journal

    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    try:
        return reconcile_strategy_operation_journal(
            owner_id=identity.owner_id,
            instance=str(payload.get("instance") or "0dte"),
            root=default_root(),
        )
    except Exception as exc:
        status = int(getattr(exc, "status", 500) or 500)
        raise HTTPException(status_code=status, detail=str(exc) or "strategy_workspace_recovery_error") from exc


@router.get("/plan-overview")
def strategy_plan_overview(
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.strategy_plan_service import build_strategy_plan_overview

    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return build_strategy_plan_overview(owner_id=identity.owner_id, instance=instance)


def _optional_owner_id(
    authorization: str | None,
    x_local_owner: str | None = None,
    x_api_key: str | None = None,
) -> str | None:
    return get_local_context().owner_id


@router.get("/plan-config")
def strategy_plan_config(
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services import strategy_plan_config_service as plans
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return plans.editor_state(owner_id=identity.owner_id, instance=instance)
    except plans.PlanConfigError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/plan-config/preview")
@router.put("/plan-config/draft")
@router.post("/plan-config/submit")
def strategy_plan_config_action(
    request: Request,
    body: dict[str, Any] = Body(...),
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services import strategy_plan_config_service as plans
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    action = request.url.path.rsplit("/", 1)[-1]
    handler = {"preview": plans.preview_config, "draft": plans.save_draft, "submit": plans.submit_draft}[action]
    try:
        return handler(body, owner_id=identity.owner_id, instance=instance)
    except plans.PlanConfigError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _http_error(exc: AgentStrategyLabError) -> HTTPException:
    detail = str(exc) or "agent_strategy_lab_error"
    if detail.startswith("strategy_plan_conflict:"):
        return HTTPException(status_code=409, detail=detail.split(":", 1)[1])
    if detail in {"run_not_found", "candidate_not_found", "task_not_found", "approval_not_found"}:
        return HTTPException(status_code=404, detail=detail)
    if detail in {
        "unsupported_instance",
        "candidate_validation_not_passed",
        "candidate_shadow_observation_not_ready",
        "shadow_observation_only_supports_0dte",
        "shadow_observation_only_supports_qqq_dte",
        "auto_tune_only_supports_0dte",
        "auto_tune_no_matrix_results",
        "auto_tune_no_validated_candidates",
    }:
        return HTTPException(status_code=400, detail=detail)
    return HTTPException(status_code=500, detail=detail)


def _release_control_error(exc: Exception) -> HTTPException:
    status = int(getattr(exc, "status", 500) or 500)
    detail = str(exc) or "strategy_release_control_error"
    return HTTPException(status_code=status, detail=detail)


def _audit_strategy_event(event_type: str, payload: dict[str, Any], *, owner_id: str, account_id: str | None = None) -> None:
    try:
        from api.services.audit_service import append_event

        append_event(event_type, payload, owner_id=owner_id, account_id=account_id)
    except Exception:
        # Auditing should not turn a successful controlled operation into a
        # failed HTTP request; audit health is surfaced separately.
        return


def _row_value(row: dict[str, Any], *names: str) -> Any:
    for name in names:
        val = row.get(name)
        if val not in (None, ""):
            return val
    return None


def _as_float(value: Any) -> float:
    try:
        return float(value or 0)
    except Exception:
        return 0.0


def _side_label(value: Any) -> str:
    text = str(value or "").strip().lower()
    if "buy" in text or text in {"1"}:
        return "buy"
    if "sell" in text or text in {"2"}:
        return "sell"
    return text


def _broker_orders_to_shadow_records(orders: list[Any], source: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for item in orders:
        row = item if isinstance(item, dict) else {}
        if not row:
            continue
        filled_qty = _as_float(_row_value(row, "filled_quantity", "filled_qty", "executed_quantity", "dealt_quantity", "filledQuantity", "filledQty", "dealQuantity"))
        status = str(row.get("status") or "").lower()
        if filled_qty <= 0 and not any(x in status for x in ("filled", "executed", "dealt", "成交")):
            continue
        qty = filled_qty or _as_float(_row_value(row, "quantity", "submitted_quantity", "submittedQuantity"))
        price = _as_float(_row_value(row, "avg_fill_price", "average_fill_price", "executed_price", "dealt_avg_price", "filled_price", "filledPrice", "avgFilledPrice", "dealAvgPrice", "price"))
        symbol = str(_row_value(row, "symbol", "contract_symbol", "code") or "").strip().upper()
        if not symbol or qty <= 0:
            continue
        dt = _row_value(row, "datetime", "time", "created_at", "updated_at", "submitted_at", "filled_at", "executed_at", "created_time", "updated_time", "submitted_time", "order_time", "timestamp")
        records.append(
            {
                "symbol": symbol,
                "side": _side_label(row.get("side")),
                "quantity": qty,
                "price": price or None,
                "amount": qty * price if price > 0 else None,
                "fee": row.get("fee") or row.get("commission") or 0,
                "pnl": row.get("pnl") or row.get("realized_pnl"),
                "datetime": dt or "",
                "status": row.get("status"),
                "order_id": _row_value(row, "order_id", "orderId", "id"),
                "source": source,
                "asset_class": "options" if source == "option_orders" else "stock",
            }
        )
    return records


def _asset_class_param(value: str | None) -> str:
    text = str(value or "options").strip().lower()
    if text in {"stock", "stocks", "equity", "equities", "股票"}:
        return "stock"
    if text in {"all", "*", "全部"}:
        return "all"
    return "options"


@router.get("/status")
def agent_strategy_lab_status(
    instance: str = Query("0dte"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return lab_status(instance=normalize_instance(instance), owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key))
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/deployment-control")
def agent_strategy_lab_deployment_control(
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.strategy_release_control_service import deployment_control_status

    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return deployment_control_status(instance=instance, owner_id=identity.owner_id)
    except Exception as exc:
        raise _release_control_error(exc) from exc


@router.post("/deployment-control/switch")
def agent_strategy_lab_request_deployment_switch(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.strategy_release_control_service import request_controlled_switch

    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    try:
        result = request_controlled_switch(
            instance=str(payload.get("instance") or "0dte"),
            owner_id=identity.owner_id,
            requested_by=identity.owner_id,
            position_policy=str(payload.get("position_policy") or "preserve_owned_positions"),
        )
        request = result.get("request") if isinstance(result.get("request"), dict) else {}
        _audit_strategy_event(
            "strategy_release_switch_requested",
            {key: request.get(key) for key in ("request_id", "instance", "requested_by", "position_policy", "expected_release_id", "expected_config_hash", "positions")},
            owner_id=identity.owner_id,
        )
        return result
    except Exception as exc:
        raise _release_control_error(exc) from exc


@router.get("/runtime-monitor")
def agent_strategy_lab_runtime_monitor(
    instance: str = Query("0dte", pattern="^(0dte|1dte)$"),
    reconcile: bool = Query(False),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    """Return unified runtime health and optionally perform a read-only broker check."""
    from api.services.runtime_monitor_service import refresh_runtime_monitor

    identity = get_local_context(authorization, x_local_owner, x_api_key)
    broker_positions: list[dict[str, Any]] | None = None
    broker_error: str | None = None
    if reconcile:
        try:
            broker_result = rt.options_positions(owner_id=identity.owner_id)
            raw_positions = broker_result.get("positions") if isinstance(broker_result, dict) else None
            if not isinstance(raw_positions, list):
                broker_error = "broker_positions_response_invalid"
            else:
                broker_positions = [row for row in raw_positions if isinstance(row, dict)]
        except Exception as exc:
            broker_error = f"{type(exc).__name__}: {str(exc)[:180]}"
    try:
        return refresh_runtime_monitor(
            instance=instance,
            owner_id=identity.owner_id,
            broker_positions=broker_positions,
            broker_error=broker_error,
            broker_read_requested=reconcile,
        )
    except Exception as exc:
        raise _release_control_error(exc) from exc


@router.post("/runtime-monitor/action")
def agent_strategy_lab_runtime_monitor_action(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    from api.services.runtime_monitor_service import set_entry_risk_control

    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    try:
        return set_entry_risk_control(
            owner_id=identity.owner_id,
            instance=str(payload.get("instance") or "0dte"),
            action=str(payload.get("action") or ""),
            reason=str(payload.get("reason") or "") or None,
            confirmation=str(payload.get("confirmation") or "") or None,
            operator=identity.owner_id,
        )
    except Exception as exc:
        raise _release_control_error(exc) from exc


@router.get("/data-quality")
def agent_strategy_lab_data_quality(
    instance: str = Query("0dte"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return build_data_quality_report(
            instance=normalize_instance(instance),
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/matrix/tasks")
def agent_strategy_lab_create_matrix_task(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    try:
        return create_matrix_research_task(body, owner_id=identity.owner_id)
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/matrix/snapshots")
def agent_strategy_lab_matrix_snapshots(
    instance: str = Query("0dte"),
    limit: int = Query(30, ge=1, le=100),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return list_matrix_snapshots(
            instance=normalize_instance(instance),
            limit=limit,
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/shadow-journal/analyze")
def agent_strategy_lab_shadow_journal_analyze(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    payload = body if isinstance(body, dict) else {}
    content = str(payload.get("content") or "")
    if not content.strip():
        raise HTTPException(status_code=400, detail="csv_content_required")
    asset = _asset_class_param(payload.get("asset_class"))
    result = analyze_shadow_journal_csv(
        content,
        filename=str(payload.get("filename") or "uploaded.csv"),
        asset_class=asset,
        start_date=str(payload.get("start_date") or ""),
        end_date=str(payload.get("end_date") or ""),
        owner_id=identity.owner_id,
    )
    return save_shadow_journal_latest(result, identity.owner_id, asset)


@router.get("/shadow-journal/latest")
def agent_strategy_lab_shadow_journal_latest(
    asset_class: str = Query("options"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    return load_shadow_journal_latest(identity.owner_id, _asset_class_param(asset_class))


@router.get("/shadow-journal/broker-orders")
def agent_strategy_lab_shadow_journal_broker_orders(
    status: str = Query("all"),
    account_id: str | None = Query(None),
    include_options: bool = Query(False),
    asset_class: str = Query("options"),
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, x_api_key)
    wanted_asset_class = _asset_class_param(asset_class)
    records: list[dict[str, Any]] = []
    warnings: list[str] = ["券商 API 历史订单/成交已按实际成交价进行 FIFO 估算盈亏；接口不含完整费用，净盈亏仍建议用 CSV 复核。"]
    stock_count = 0
    option_count = 0
    if wanted_asset_class in {"stock", "all"}:
        stock_orders = rt.trade_orders(status=status, account_id=account_id, owner_id=identity.owner_id).get("orders")
        stock_raw_count = len(stock_orders) if isinstance(stock_orders, list) else 0
        stock_records = _broker_orders_to_shadow_records(stock_orders if isinstance(stock_orders, list) else [], "stock_orders")
        stock_count = len(stock_records)
        records.extend(stock_records)
    else:
        stock_raw_count = 0
    if include_options or wanted_asset_class in {"options", "all"}:
        option_orders = rt.options_orders(
            status=status,
            account_id=account_id,
            owner_id=identity.owner_id,
            start_date=start_date,
            end_date=end_date,
        ).get("orders")
        option_raw_count = len(option_orders) if isinstance(option_orders, list) else 0
        option_records = _broker_orders_to_shadow_records(option_orders if isinstance(option_orders, list) else [], "option_orders")
        option_count = len(option_records)
        records.extend(option_records)
    else:
        option_raw_count = 0
    result = analyze_shadow_journal_records(
        records,
        filename="broker_orders",
        warnings=warnings,
        source="broker_api",
        asset_class=wanted_asset_class,
        start_date=start_date,
        end_date=end_date,
        owner_id=identity.owner_id,
    )
    result["broker_api"] = {
        "status": status,
        "account_id": account_id,
        "include_options": include_options or wanted_asset_class in {"options", "all"},
        "asset_class": wanted_asset_class,
        "stock_orders": stock_raw_count,
        "option_orders": option_raw_count,
        "stock_records": stock_count,
        "option_records": option_count,
    }
    return save_shadow_journal_latest(result, identity.owner_id, wanted_asset_class)


@router.get("/runs")
def agent_strategy_lab_runs(
    instance: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return list_lab_runs(
            instance=normalize_instance(instance) if instance else None,
            limit=limit,
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs")
def agent_strategy_lab_create_run(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return create_lab_run(
            body if isinstance(body, dict) else {},
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/tasks")
def agent_strategy_lab_tasks(
    instance: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return list_lab_tasks(
            instance=normalize_instance(instance) if instance else None,
            limit=limit,
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/tasks")
def agent_strategy_lab_create_task(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return create_lab_task(
            body if isinstance(body, dict) else {},
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/tasks/{task_id}")
def agent_strategy_lab_get_task(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return get_lab_task(task_id, owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key))
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/runs/{run_id}")
def agent_strategy_lab_get_run(
    run_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return get_lab_run(run_id, owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key))
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/runs/{run_id}/candidates/{candidate_id}/diff")
def agent_strategy_lab_candidate_diff(
    run_id: str,
    candidate_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return preview_candidate_diff(
            run_id,
            candidate_id,
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/candidates/{candidate_id}/revalidate")
def agent_strategy_lab_candidate_revalidate(
    run_id: str,
    candidate_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return create_revalidate_candidate_task(
            run_id,
            candidate_id,
            body if isinstance(body, dict) else {},
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/candidates/{candidate_id}/auto-tune")
def agent_strategy_lab_candidate_auto_tune(
    run_id: str,
    candidate_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return create_auto_tune_task(
            run_id,
            candidate_id,
            body if isinstance(body, dict) else {},
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/candidates/{candidate_id}/real-option-replay")
def agent_strategy_lab_candidate_real_option_replay(
    run_id: str,
    candidate_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    body: dict[str, Any] = Body(default_factory=dict),
) -> dict[str, Any]:
    try:
        return run_candidate_real_option_replay(
            run_id,
            candidate_id,
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
            dual_real=str(body.get("drive_mode") or "") == "dual_real",
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/candidates/{candidate_id}/shadow-trial")
def agent_strategy_lab_candidate_shadow_trial(
    run_id: str,
    candidate_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    """Read-only replay for a candidate. It neither writes live config nor controls a worker."""
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    try:
        return run_candidate_shadow_trial(run_id, candidate_id, owner_id=identity.owner_id)
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/candidates/{candidate_id}/shadow-observation")
def agent_strategy_lab_arm_shadow_observation(
    run_id: str,
    candidate_id: str,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    try:
        return arm_candidate_shadow_observation(run_id, candidate_id, owner_id=identity.owner_id)
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/shadow-observation/stop")
def agent_strategy_lab_stop_shadow_observation(
    instance: str = Query("0dte"),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    try:
        return stop_shadow_observation(instance=normalize_instance(instance), owner_id=identity.owner_id)
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.get("/approvals")
def agent_strategy_lab_approvals(
    instance: str | None = Query(None),
    limit: int = Query(20, ge=1, le=100),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        return list_approvals(
            instance=normalize_instance(instance) if instance else None,
            limit=limit,
            owner_id=_optional_owner_id(authorization, x_local_owner, x_api_key),
        )
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/approvals/rollback")
def agent_strategy_lab_rollback(
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    try:
        result = rollback_approval(
            str(payload.get("approval_id") or "") or None,
            instance=normalize_instance(payload.get("instance")),
            owner_id=identity.owner_id,
        )
        rollback = result.get("rollback") if isinstance(result.get("rollback"), dict) else {}
        _audit_strategy_event(
            "strategy_release_rollback_requested",
            {key: rollback.get(key) for key in ("rollback_id", "approval_id", "instance", "publish_state", "worker_reload_required")},
            owner_id=identity.owner_id,
        )
        return result
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc


@router.post("/runs/{run_id}/approve")
def agent_strategy_lab_approve(
    run_id: str,
    body: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity = get_local_context(authorization, x_local_owner, "option_auto_trading", x_api_key)
    payload = body if isinstance(body, dict) else {}
    try:
        result = approve_candidate(
            run_id,
            str(payload.get("candidate_id") or ""),
            force=bool(payload.get("force")),
            approved_by=identity.owner_id,
            owner_id=identity.owner_id,
        )
        approval = result.get("approval") if isinstance(result.get("approval"), dict) else {}
        config = result.get("config") if isinstance(result.get("config"), dict) else {}
        _audit_strategy_event(
            "strategy_release_approved",
            {key: approval.get(key) for key in ("approval_id", "run_id", "candidate_id", "instance", "approved_by", "approved_at", "strategy_release", "publish_state")},
            owner_id=identity.owner_id,
            account_id=str(config.get("account_id") or "").strip() or None,
        )
        return result
    except AgentStrategyLabError as exc:
        raise _http_error(exc) from exc
