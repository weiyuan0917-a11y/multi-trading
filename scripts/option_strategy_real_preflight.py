"""Offline, read-only acceptance of persisted option strategy relationships.

Run from the repository root with python -m scripts.option_strategy_real_preflight.
This command never logs in, queries a broker, migrates data or controls a worker.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.runtime_monitor_service import _paper_account_declared
from api.services.strategy_operation_recovery_service import reconcile_strategy_operation_journal
from api.services.strategy_version_service import (
    _owner,
    _fingerprint,
    audit_release_evidence_policies,
    evaluate_evidence_policy,
    load_strategy_workspace_records,
    resolve_evidence_policy,
)
from api.services.strategy_workspace_migration_service import reconcile_strategy_workspace
from api.services.strategy_workspace_repository import StrategyWorkspaceRepository
from api.services.strategy_workspace_service import build_strategy_workspace_snapshot


def _source_hashes(root: Path, owner: str) -> dict[str, str]:
    scoped = root / "data" / "owners" / owner
    if scoped.resolve() != scoped:
        raise ValueError("owner_directory_outside_scope")
    paths = set(scoped.rglob("*.json"))
    if any(not path.resolve().is_relative_to(scoped) for path in paths):
        raise ValueError("source_path_outside_owner")
    for directory in ("qqq_0dte", "qqq_1dte", "agent_strategy_lab", "qqq_0dte_quote_collector"):
        paths.update((root / "data" / directory).rglob("*.json"))
    paths.update(root.glob(".qqq_*runtime.json"))
    hashes = {}
    for path in sorted(paths):
        # Generated monitors, worker telemetry and research schedules are not
        # immutable inputs to these offline readers and may refresh while the
        # browser remains open.
        relative_parts = path.relative_to(root).parts
        if (
            path.name == "runtime_monitor.json"
            or "worker_instances" in relative_parts
            or "daily_research" in relative_parts
        ):
            continue
        if not path.resolve().is_relative_to(root):
            raise ValueError("source_path_outside_root")
        hashes[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _instance_report(root: Path, owner: str, instance: str, now: datetime) -> dict[str, Any]:
    snapshot = build_strategy_workspace_snapshot(owner_id=owner, instance=instance, root=root, now=now)
    records = load_strategy_workspace_records(owner_id=owner, instance=instance, root=root)
    migration = reconcile_strategy_workspace(owner_id=owner, instance=instance, dry_run=True, root=root, now=now)
    recovery = reconcile_strategy_operation_journal(owner_id=owner, instance=instance, persist=False, root=root, now=now)
    policy = audit_release_evidence_policies(owner_id=owner, instance=instance, root=root, now=now)
    canonical = snapshot["canonical"]
    version = canonical.get("current_version") or {}
    release = canonical.get("current_release") or {}
    overview = snapshot["legacy_projection"]["plan_overview"]
    configuration = overview["configuration"]
    repo = StrategyWorkspaceRepository(root, owner, instance)
    config = repo.scoped(f"qqq_{instance}/live_worker_config.json", legacy_fallback=True)
    version_id = version.get("version_id")
    persisted = bool(version_id and any(row["version_id"] == version_id for row in records["versions"]))
    evidence = [row for row in records["evidence"] if row["version_id"] == version_id]
    family = (version.get("config_snapshot") or {}).get("strategy_variant")
    resolved = resolve_evidence_policy(owner_id=owner, instance=instance, strategy_family=family,
                                       execution_environment="paper", root=root)
    gate = evaluate_evidence_policy(
        version=version, evidence_rows=evidence, evidence_ids=[row["evidence_id"] for row in evidence],
        strategy_family=family, execution_environment="paper", now=now,
        max_age_days=resolved["max_age_days"], minimum_evidence_count=resolved["minimum_evidence_count"],
        require_passed=resolved["require_passed"], accepted_kinds=resolved["accepted_kinds"],
        required_execution_models=resolved["required_execution_models"], policy_context=resolved,
    )
    data_blockers = []
    if not configuration.get("present"):
        data_blockers.append("configuration_missing")
    if not persisted:
        data_blockers.append("current_version_not_persisted")
    elif _fingerprint(config.get("strategy_config") or {}) != version.get("config_hash"):
        data_blockers.append("saved_configuration_differs_from_version")
    if release and release.get("account_id") != config.get("account_id"):
        data_blockers.append("release_account_mismatch")
    if migration["summary"]["planned"]:
        data_blockers.append("migration_pending")
    if migration["summary"]["unresolved"] or migration["summary"]["failed"]:
        data_blockers.append("migration_unresolved")
    if recovery["unresolved_count"]:
        data_blockers.append("operation_recovery_required")
    if recovery["recovered_count"]:
        data_blockers.append("operation_recovery_not_persisted")
    if snapshot["migration"]["unresolved"] or repo.issues or overview.get("notes"):
        data_blockers.append("source_records_require_review")
    paper_blockers = list(data_blockers)
    if not config.get("account_id"):
        paper_blockers.append("account_binding_missing")
    if not _paper_account_declared(config):
        paper_blockers.append("paper_account_not_declared")
    if gate["status"] != "passed":
        paper_blockers.extend(gate["blockers"])
    if release and policy["summary"]["failed"]:
        paper_blockers.append("release_evidence_policy_failed")
    workers = [{key: row.get(key) for key in (
        "instance_id", "account_id", "broker_provider", "state", "process_alive", "observed_at",
        "age_seconds", "dry_run", "release_id", "config_hash", "version_comparison", "version_current",
    )} for row in overview["workers"]]
    return {
        "instance": instance,
        "account": {"account_id": config.get("account_id"), "broker_provider": config.get("broker_provider"),
                    "dry_run": config.get("dry_run"), "paper_declared": _paper_account_declared(config),
                    "broker_account_verified": False},
        "current_version": {"version_id": version_id, "persisted": persisted, "config_hash": version.get("config_hash"),
                            "evidence_count": len(evidence), "validation_status": canonical["validation_status"]},
        "ledger_counts": {key: len(rows) for key, rows in records.items()},
        "migration": {"summary": migration["summary"], "unresolved": migration["unresolved"],
                      "pending_actions": [row for row in migration["actions"] if row["status"] not in {"skipped"}]},
        "recovery": {"recovered_count": recovery["recovered_count"], "unresolved_count": recovery["unresolved_count"],
                     "operations": [{key: row.get(key) for key in ("operation_id", "status", "missing")}
                                    for row in recovery["operations"]]},
        "release_policy": {key: policy[key] for key in ("summary", "config_source", "config_revision")},
        "data_integrity": {"status": "blocked" if data_blockers else "passed", "blockers": data_blockers},
        "paper_release_preparation": {"status": "blocked" if paper_blockers else "preconditions_met",
                                      "blockers": paper_blockers, "evidence_policy": gate},
        "deployment": {"release_id": release.get("release_id"), "activation_id": (canonical.get("current_activation") or {}).get("activation_id"),
                       "recorded_status": canonical["deployment_status"],
                       "worker_current_confirmed": bool(release and any(
                           row["version_current"] is True
                           and row["release_id"] in {release.get("release_id"), release.get("legacy_release_id")}
                           and row["config_hash"] == release.get("config_hash") for row in workers))},
        "workers": workers,
        "collector": {key: overview["collector"].get(key) for key in ("state", "process_alive", "age_seconds")},
    }


def build_preflight(*, root: Path, owner_id: str, now: datetime | None = None) -> dict[str, Any]:
    root, owner = root.resolve(), _owner(owner_id)
    reference = now or datetime.now(timezone.utc)
    before = _source_hashes(root, owner)
    instances = []
    for instance in ("0dte", "1dte"):
        try:
            instances.append(_instance_report(root, owner, instance, reference))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            instances.append({"instance": instance, "data_integrity": {"status": "blocked", "blockers": ["read_failed"]},
                              "error": str(exc)})
    after = _source_hashes(root, owner)
    changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
    return {
        "schema": "strategy_workspace.real_preflight.v1", "owner_id": owner, "generated_at": reference.isoformat(),
        "read_only": True, "scope": "offline_persisted_data", "authentication_verified": False,
        "broker_account_verified": False, "end_to_end_accepted": False,
        "input_stability": {"unchanged": not changed, "files_checked": len(before), "changed_files": changed},
        "data_integrity_passed": not changed and all(row["data_integrity"]["status"] == "passed" for row in instances),
        "instances": instances,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if not output.is_relative_to(args.root.resolve() / "output"):
        parser.error("--output must be inside the repository output directory")
    report = build_preflight(root=args.root, owner_id=args.owner)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    print(json.dumps({"output": str(output), "data_integrity_passed": report["data_integrity_passed"],
                      "input_unchanged": report["input_stability"]["unchanged"], "end_to_end_accepted": False}))
    return 0 if report["data_integrity_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
