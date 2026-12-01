"""Reconcile multi-file strategy publish operations without guessing config."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.strategy_version_service import (
    StrategyVersionError,
    append_deployment_request,
    append_operation_journal_event,
    load_strategy_workspace_records,
)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return {}


def _safe_path(root: Path, value: Any) -> Path | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve()
        return resolved if resolved.is_relative_to(root.resolve()) else None
    except (OSError, ValueError):
        return None


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _approval_artifacts(root: Path, details: dict[str, Any], records: dict[str, Any]) -> dict[str, Any]:
    approval_id = str(details.get("approval_id") or "")
    version_id = str(details.get("strategy_version_id") or "")
    canonical_release_id = str(details.get("canonical_release_id") or "")
    versions = [row for row in records.get("versions", []) if isinstance(row, dict)]
    releases = [row for row in records.get("releases", []) if isinstance(row, dict)]
    version = next((row for row in versions if str(row.get("version_id") or "") == version_id), None)
    release = next((row for row in releases if str(row.get("release_id") or "") in {canonical_release_id, approval_id}
                    or str(row.get("legacy_release_id") or "") == approval_id), None)
    config_path = _safe_path(root, details.get("live_config_path"))
    draft_path = _safe_path(root, details.get("approved_draft_path"))
    approvals_path = _safe_path(root, details.get("approvals_path"))
    config = _read_json(config_path) if config_path else {}
    draft = _read_json(draft_path) if draft_path else {}
    approvals = _read_json(approvals_path).get("approvals", []) if approvals_path else []
    if not isinstance(approvals, list):
        approvals = []
    run_id = str(details.get("run_id") or "")
    owner = str(details.get("operation_owner") or "").strip().lower()
    run_paths = [
        root / "data" / "owners" / owner / "agent_strategy_lab" / "runs.json",
        root / "data" / "owners" / owner / "agent_strategy_lab" / "plan_runs" / f"{run_id}.json",
    ] if owner and run_id else []
    run_found = False
    for path in run_paths:
        payload = _read_json(path)
        rows = payload.get("runs") if isinstance(payload.get("runs"), list) else []
        if str(payload.get("run_id") or "") == run_id or any(str(row.get("run_id") or "") == run_id for row in rows if isinstance(row, dict)):
            run_found = True
            break
    return {
        "canonical_version": bool(version),
        "canonical_release": bool(release),
        "live_config": str(config.get("strategy_release", {}).get("release_id") or "") == approval_id
        if isinstance(config.get("strategy_release"), dict) else False,
        "approved_draft": str(draft.get("approval_id") or "") == approval_id,
        "approval_history": any(str(row.get("approval_id") or "") == approval_id for row in approvals if isinstance(row, dict)),
        "run_history": run_found,
    }


def _deployment_artifacts(root: Path, details: dict[str, Any], records: dict[str, Any]) -> dict[str, Any]:
    request_id = str(details.get("request_id") or "")
    canonical = next((row for row in records.get("deployment_requests", [])
                      if isinstance(row, dict) and str(row.get("request_id") or "") == request_id), None)
    control_paths = details.get("control_paths") if isinstance(details.get("control_paths"), list) else []
    controls = [_read_json(path) for path in (_safe_path(root, item) for item in control_paths) if path]
    control = next((row for row in controls if str(row.get("request_id") or "") == request_id), {})
    return {"canonical_request": bool(canonical), "control_file": bool(control), "control": control, "canonical": canonical or {}}


def _operation_artifacts(root: Path, operation: dict[str, Any], records: dict[str, Any]) -> dict[str, Any]:
    details = operation.get("details") if isinstance(operation.get("details"), dict) else {}
    if operation.get("operation") == "approval_publish":
        return _approval_artifacts(root, details, records)
    if operation.get("operation") == "deployment_switch":
        return _deployment_artifacts(root, details, records)
    return {"unsupported_operation": False}


def reconcile_strategy_operation_journal(*, owner_id: str, instance: str = "0dte",
                                        root: Path, now: datetime | None = None,
                                        persist: bool = True) -> dict[str, Any]:
    """Mark complete partial writes as recovered and expose missing artifacts.

    The reconciler never reconstructs a live strategy configuration. A switch
    request can be safely re-appended from its control file; approval publishes
    with missing compatibility files remain manual-recovery items.
    """
    records = load_strategy_workspace_records(owner_id=owner_id, instance=instance, root=root)
    operations = records.get("operation_journals") if isinstance(records.get("operation_journals"), list) else []
    results: list[dict[str, Any]] = []
    recovered = 0
    unresolved = 0
    for operation in operations:
        if not isinstance(operation, dict) or str(operation.get("status") or "") in {"committed", "recovered"}:
            continue
        details = operation.get("details") if isinstance(operation.get("details"), dict) else {}
        artifacts = _operation_artifacts(root, operation, records)
        repair = None
        if persist and operation.get("operation") == "deployment_switch" and artifacts.get("control_file") and not artifacts.get("canonical_request"):
            control = artifacts.get("control") if isinstance(artifacts.get("control"), dict) else {}
            version_id = str(details.get("strategy_version_id") or "")
            release_id = str(details.get("canonical_release_id") or "")
            request_id = str(details.get("request_id") or "")
            if version_id and release_id and request_id:
                try:
                    repair = append_deployment_request(
                        owner_id=owner_id, instance=instance, version_id=version_id, release_id=release_id,
                        request_id=request_id, operation="switch",
                        requested_at=str(control.get("requested_at") or details.get("requested_at") or "") or None,
                        requested_by=str(control.get("requested_by") or owner_id),
                        expected_config_hash=control.get("expected_config_hash") or details.get("expected_config_hash"),
                        previous_release_id=control.get("previous_release_id") or details.get("previous_release_id"),
                        worker_target_id=details.get("worker_target_id"),
                        position_policy=str(control.get("position_policy") or details.get("position_policy") or "preserve_owned_positions"),
                        idempotency_key=f"deployment_request:{request_id}", root=root,
                    )
                    records = load_strategy_workspace_records(owner_id=owner_id, instance=instance, root=root)
                    artifacts = _operation_artifacts(root, operation, records)
                except StrategyVersionError as exc:
                    repair = {"error": str(exc)}
        complete = all(value is True for key, value in artifacts.items() if key not in {"control", "canonical"})
        status = "recovered" if complete else "recovery_required"
        missing = [key for key, value in artifacts.items() if value is False]
        event_details = {**details, "artifacts": artifacts, "missing": missing}
        if repair is not None:
            event_details["repair"] = repair
        if persist:
            try:
                append_operation_journal_event(
                    owner_id=owner_id, instance=instance, operation_id=str(operation.get("operation_id") or ""),
                    operation=str(operation.get("operation") or ""), status=status,
                    stage="recovery_check", details=event_details,
                    error=None if complete else "missing_artifacts:" + ",".join(missing),
                    idempotency_key=f"recovery:{operation.get('operation_id')}:{_digest({'artifacts': artifacts, 'missing': missing})}",
                    root=root, created_at=(now or datetime.now(timezone.utc)).isoformat(),
                )
            except StrategyVersionError:
                status = "recovery_required"
                missing = ["operation_journal_write"]
        results.append({"operation_id": operation.get("operation_id"), "operation": operation.get("operation"),
                        "status": status, "stage": operation.get("stage"), "missing": missing,
                        "artifacts": artifacts, "repair": repair})
        if status == "recovered":
            recovered += 1
        else:
            unresolved += 1
    return {
        "ok": unresolved == 0,
        "schema": "strategy_workspace.operation_recovery.v1",
        "owner_id": owner_id,
        "instance": instance,
        "generated_at": (now or datetime.now(timezone.utc)).isoformat(),
        "recovered_count": recovered,
        "unresolved_count": unresolved,
        "operations": results,
    }

