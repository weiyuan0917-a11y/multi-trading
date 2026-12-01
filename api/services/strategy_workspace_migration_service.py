"""Idempotent migration and reconciliation for the strategy workspace ledger.

The legacy files remain untouched.  A dry run produces the same action plan as
the commit path, while a commit writes only records that have an unambiguous
owner, version, release, and evidence relationship.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.strategy_version_service import (
    StrategyVersionError,
    _fingerprint,
    _safe_config,
    append_evidence,
    append_migration_report,
    append_release,
    create_strategy_version,
    load_strategy_workspace_records,
)
from api.services.agent_strategy_lab_service import default_root
from api.services.strategy_workspace_repository import mapping_id
from api.services.strategy_workspace_service import build_strategy_workspace_snapshot


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _iso(now: datetime | None = None) -> str:
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc).isoformat()


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _action(kind: str, source_ref: str, source_id: str | None, target_id: str | None,
            status: str, reason: str | None = None, idempotency_key: str | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "source_ref": source_ref,
        "source_id": source_id,
        "target_id": target_id,
        "status": status,
        "reason": reason,
        "idempotency_key": idempotency_key,
    }


def _existing_by_source(rows: list[dict[str, Any]]) -> tuple[dict[str, dict[str, Any]], set[str]]:
    indexed: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    for row in rows:
        source = str(row.get("source_ref") or "").strip()
        if not source:
            continue
        if source in indexed and indexed[source] != row:
            conflicts.add(source)
        indexed[source] = row
    return indexed, conflicts


def _version_key(owner: str, instance: str, row: dict[str, Any]) -> tuple[str, str]:
    config = _safe_config(row.get("config_snapshot"))
    config_hash = _fingerprint(config) if config else ""
    source = str(row.get("source_ref") or row.get("version_id") or "").strip()
    key = f"migration:version:{hashlib.sha256(source.encode('utf-8')).hexdigest()[:32]}"
    predicted = mapping_id("version", owner, instance, str(row.get("plan_id") or ""), config_hash, key)
    return key, predicted


def _evidence_key(row: dict[str, Any]) -> str:
    source = str(row.get("source_ref") or row.get("evidence_id") or "").strip()
    # A legacy candidate label can recur across runs and validation rows. The
    # projected evidence identity is stable for that row, so include it to
    # keep append-only writes distinct while remaining idempotent on retry.
    identity = f"{source}:{str(row.get('evidence_id') or '').strip()}"
    return f"migration:evidence:{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:32]}"


def _snapshot_for_report(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Keep report identity stable without storing complete strategy configs."""
    return {
        "schema": snapshot.get("schema"),
        "owner_id": snapshot.get("owner_id"),
        "instance": snapshot.get("instance"),
        "plan": _dict(snapshot.get("plan")),
        "versions": [{"version_id": row.get("version_id"), "source_ref": row.get("source_ref"), "config_hash": row.get("config_hash")}
                     for row in _rows(snapshot.get("versions"))],
        "evidence": [{"evidence_id": row.get("evidence_id"), "source_ref": row.get("source_ref"), "version_id": row.get("version_id")}
                     for row in _rows(snapshot.get("evidence"))],
        "releases": [{"release_id": row.get("release_id"), "legacy_release_id": row.get("legacy_release_id"), "version_id": row.get("version_id")}
                     for row in _rows(snapshot.get("releases"))],
        "migration": _dict(snapshot.get("migration")),
    }


def reconcile_strategy_workspace(*, owner_id: str, instance: str = "0dte", dry_run: bool = True,
                                 root: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Plan or commit a safe migration from legacy projections into the ledger."""
    snapshot = build_strategy_workspace_snapshot(owner_id=owner_id, instance=instance, root=root, now=now)
    owner = str(owner_id or "").strip().lower()
    inst = str(instance or "").strip().lower()
    base = (root or default_root()).resolve()
    records = load_strategy_workspace_records(owner_id=owner, instance=inst, root=base)
    canonical_versions = _rows(records.get("versions"))
    canonical_evidence = _rows(records.get("evidence"))
    canonical_releases = _rows(records.get("releases"))
    existing_versions_by_source, version_source_conflicts = _existing_by_source(canonical_versions)
    existing_release_by_legacy = {str(row.get("legacy_release_id") or row.get("release_id") or ""): row for row in canonical_releases}
    actions: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    version_map: dict[str, str] = {}
    version_plans: list[tuple[dict[str, Any], str, str, str]] = []

    def issue(code: str, source: str, detail: str | None = None) -> None:
        item: dict[str, Any] = {"code": code, "source": source}
        if detail:
            item["detail"] = detail
        if item not in unresolved:
            unresolved.append(item)

    for row in _rows(snapshot.get("versions")):
        legacy_id = str(row.get("version_id") or "").strip()
        source = str(row.get("source_ref") or legacy_id).strip()
        if not legacy_id:
            issue("version_id_missing", source or "versions")
            continue
        existing = canonical_versions and next((item for item in canonical_versions if str(item.get("version_id") or "") == legacy_id), None)
        if existing:
            version_map[legacy_id] = str(existing["version_id"])
            actions.append(_action("version", source, legacy_id, str(existing["version_id"]), "skipped", "already_canonical"))
            continue
        if source in version_source_conflicts:
            issue("version_source_conflict", source)
            actions.append(_action("version", source, legacy_id, None, "unresolved", "source_conflict"))
            continue
        existing_source = existing_versions_by_source.get(source)
        if existing_source:
            version_map[legacy_id] = str(existing_source.get("version_id") or "")
            actions.append(_action("version", source, legacy_id, version_map[legacy_id], "skipped", "source_already_canonical"))
            continue
        config = _safe_config(row.get("config_snapshot"))
        plan_id = str(row.get("plan_id") or "").strip()
        if not config:
            issue("version_config_missing", source)
            actions.append(_action("version", source, legacy_id, None, "unresolved", "config_missing"))
            continue
        if not plan_id:
            issue("version_plan_missing", source)
            actions.append(_action("version", source, legacy_id, None, "unresolved", "plan_missing"))
            continue
        key, target = _version_key(owner, inst, row)
        version_map[legacy_id] = target
        version_plans.append((row, key, target, source))
        actions.append(_action("version", source, legacy_id, target, "planned", idempotency_key=key))

    # Parent links must resolve before a version is written.  The loop handles
    # legacy records that were listed child-first in their source files.
    pending_versions = list(version_plans)
    created_versions: dict[str, dict[str, Any]] = {}
    while pending_versions:
        progressed = False
        next_pending: list[tuple[dict[str, Any], str, str, str]] = []
        for row, key, target, source in pending_versions:
            legacy_id = str(row.get("version_id") or "")
            parent_legacy = str(row.get("parent_version_id") or "").strip()
            if parent_legacy and parent_legacy not in version_map:
                issue("version_parent_unresolved", source, parent_legacy)
                for item in actions:
                    if item.get("kind") == "version" and item.get("source_ref") == source and item.get("status") == "planned":
                        item.update({"status": "unresolved", "reason": "parent_unresolved"})
                progressed = True
                continue
            parent_target = version_map.get(parent_legacy) if parent_legacy else None
            if dry_run:
                progressed = True
                continue
            try:
                created = create_strategy_version(
                    owner_id=owner, instance=inst, plan_id=str(row.get("plan_id") or ""),
                    config=_safe_config(row.get("config_snapshot")), origin=str(row.get("origin") or "legacy_migration"),
                    source_ref=source, operation="legacy_migration", idempotency_key=key,
                    parent_version_id=parent_target, metadata={"migration_source_id": legacy_id}, root=base,
                    created_at=row.get("created_at"),
                )
                created_versions[legacy_id] = created
                progressed = True
                for item in actions:
                    if item.get("kind") == "version" and item.get("source_ref") == source and item.get("target_id") == target:
                        item.update({"status": "created", "target_id": created.get("version_id")})
                version_map[legacy_id] = str(created.get("version_id") or target)
            except StrategyVersionError as exc:
                issue("version_write_failed", source, str(exc))
                for item in actions:
                    if item.get("kind") == "version" and item.get("source_ref") == source and item.get("status") == "planned":
                        item.update({"status": "failed", "reason": str(exc)})
                progressed = True
        if dry_run:
            break
        if not progressed:
            for row, _key, _target, source in next_pending:
                issue("version_parent_cycle", source)
            break
        pending_versions = next_pending

    # Dry-run does not write versions, so evidence/release IDs are predicted
    # from the same deterministic idempotency keys used by the commit path.
    evidence_map: dict[str, str] = {}
    for row in _rows(snapshot.get("evidence")):
        legacy_id = str(row.get("evidence_id") or "").strip()
        source = str(row.get("source_ref") or legacy_id).strip()
        old_version = str(row.get("version_id") or "").strip()
        target_version = version_map.get(old_version)
        if not legacy_id or not target_version:
            issue("evidence_version_unresolved", source, old_version or "version_missing")
            actions.append(_action("evidence", source, legacy_id or None, None, "unresolved", "version_unresolved"))
            continue
        existing = canonical_evidence and next((item for item in canonical_evidence if str(item.get("evidence_id") or "") == legacy_id), None)
        if existing:
            evidence_map[legacy_id] = str(existing["evidence_id"])
            actions.append(_action("evidence", source, legacy_id, evidence_map[legacy_id], "skipped", "already_canonical"))
            continue
        existing_source = next((item for item in canonical_evidence
                                if str(item.get("source_ref") or "") == source
                                and str(item.get("version_id") or "") == target_version
                                and str(item.get("candidate_id") or "") == str(row.get("candidate_id") or "")), None)
        key = _evidence_key(row)
        predicted = mapping_id("evidence", owner, inst, target_version, key)
        evidence_map[legacy_id] = str(existing_source.get("evidence_id")) if existing_source else predicted
        if existing_source:
            actions.append(_action("evidence", source, legacy_id, evidence_map[legacy_id], "skipped", "already_canonical"))
            continue
        if dry_run:
            actions.append(_action("evidence", source, legacy_id, predicted, "planned", idempotency_key=key))
            continue
        try:
            created = append_evidence(
                owner_id=owner, instance=inst, version_id=target_version,
                candidate_id=row.get("candidate_id"), kind=str(row.get("kind") or "synthetic_proxy"),
                result=_dict(row.get("result")), source_ref=source, idempotency_key=key,
                dataset_id=row.get("dataset_id"), engine_version=row.get("engine_version"),
                execution_model=row.get("execution_model"), windows=_dict(row.get("windows")),
                root=base, created_at=row.get("created_at"),
            )
            evidence_map[legacy_id] = str(created.get("evidence_id") or predicted)
            actions.append(_action("evidence", source, legacy_id, evidence_map[legacy_id], "created", idempotency_key=key))
        except StrategyVersionError as exc:
            issue("evidence_write_failed", source, str(exc))
            actions.append(_action("evidence", source, legacy_id, None, "failed", str(exc), key))

    for row in _rows(snapshot.get("releases")):
        legacy_id = str(row.get("legacy_release_id") or row.get("release_id") or "").strip()
        source = str(row.get("source_ref") or f"legacy:release:{legacy_id}").strip()
        if not legacy_id:
            issue("release_id_missing", source)
            actions.append(_action("release", source, None, None, "unresolved", "release_id_missing"))
            continue
        existing = existing_release_by_legacy.get(legacy_id)
        if existing:
            actions.append(_action("release", source, legacy_id, str(existing.get("release_id") or ""), "skipped", "already_canonical"))
            continue
        old_version = str(row.get("version_id") or "").strip()
        target_version = version_map.get(old_version)
        if not target_version:
            issue("release_version_unresolved", source, old_version or "version_missing")
            actions.append(_action("release", source, legacy_id, None, "unresolved", "version_unresolved"))
            continue
        account_id = str(row.get("account_id") or "").strip()
        if not account_id:
            issue("release_account_unresolved", source)
            actions.append(_action("release", source, legacy_id, None, "unresolved", "account_missing"))
            continue
        old_evidence_ids = [str(item) for item in row.get("evidence_ids", []) if str(item).strip()] if isinstance(row.get("evidence_ids"), list) else []
        missing_evidence = [item for item in old_evidence_ids if item not in evidence_map]
        if missing_evidence:
            issue("release_evidence_unresolved", source, ",".join(missing_evidence))
            actions.append(_action("release", source, legacy_id, None, "unresolved", "evidence_unresolved"))
            continue
        key = f"migration:release:{hashlib.sha256(legacy_id.encode('utf-8')).hexdigest()[:32]}"
        target_release = mapping_id("release", owner, inst, legacy_id)
        if dry_run:
            actions.append(_action("release", source, legacy_id, target_release, "planned", idempotency_key=key))
            continue
        try:
            created = append_release(
                owner_id=owner, instance=inst, version_id=target_version, legacy_release_id=legacy_id,
                plan_id=str(row.get("plan_id") or ""), approval_id=row.get("approval_id"), candidate_id=row.get("candidate_id"),
                account_id=account_id, broker_provider=row.get("broker_provider"),
                execution_environment=row.get("execution_environment"), evidence_ids=[evidence_map[item] for item in old_evidence_ids],
                config_hash=row.get("config_hash"), source_ref=source, idempotency_key=key, root=base,
                created_at=row.get("created_at"),
            )
            actions.append(_action("release", source, legacy_id, str(created.get("release_id") or target_release), "created", idempotency_key=key))
        except StrategyVersionError as exc:
            issue("release_write_failed", source, str(exc))
            actions.append(_action("release", source, legacy_id, None, "failed", str(exc), key))

    # A legacy heartbeat does not prove a load because it has no explicit
    # loaded_at. Keep it in the report for manual review instead of inventing
    # a RuntimeActivation. A fully stopped registry entry with no heartbeat,
    # release, or config fingerprint is only a historical worker registration,
    # so it must not block migration of the rest of the workspace.
    for row in _rows(_dict(snapshot.get("deployment")).get("activations")):
        has_runtime_observation = any(row.get(key) for key in ("heartbeat_at", "release_id", "actual_config_hash"))
        is_observed_state = str(row.get("state") or "").strip().lower() in {"recent", "loaded", "running", "stale"}
        if not row.get("loaded_at") and (has_runtime_observation or is_observed_state):
            issue("activation_loaded_at_missing", str(row.get("activation_id") or row.get("worker_target_id") or "legacy_activation"))

    source_snapshot = _digest(_snapshot_for_report(snapshot))
    report_id = mapping_id("migration_report", owner, inst, source_snapshot)
    summary = {
        "versions": sum(1 for item in actions if item.get("kind") == "version"),
        "evidence": sum(1 for item in actions if item.get("kind") == "evidence"),
        "releases": sum(1 for item in actions if item.get("kind") == "release"),
        "planned": sum(1 for item in actions if item.get("status") == "planned"),
        "created": sum(1 for item in actions if item.get("status") == "created"),
        "skipped": sum(1 for item in actions if item.get("status") == "skipped"),
        "failed": sum(1 for item in actions if item.get("status") == "failed"),
        "unresolved": len(unresolved),
    }
    report: dict[str, Any] = {
        "ok": not unresolved and summary["failed"] == 0,
        "schema": "strategy_workspace.migration_report.v1",
        "report_id": report_id,
        "owner_id": owner,
        "instance": inst,
        "mode": "dry_run" if dry_run else "commit",
        "dry_run": dry_run,
        "source_snapshot": source_snapshot,
        "generated_at": _iso(now),
        "summary": summary,
        "actions": actions,
        "unresolved": unresolved,
        "legacy_source_untouched": True,
        "persisted": False,
    }
    if not dry_run:
        try:
            persisted = append_migration_report(
                owner_id=owner, instance=inst, report_id=report_id, mode="commit", summary=summary,
                actions=actions, source_snapshot=source_snapshot, idempotency_key=f"migration:{source_snapshot}:commit",
                root=base, created_at=_iso(now), unresolved=unresolved, ok=report["ok"],
            )
            report["persisted"] = True
            report["persisted_report_id"] = persisted.get("report_id")
        except StrategyVersionError as exc:
            report["persist_error"] = str(exc)
            report["ok"] = False
    return report

