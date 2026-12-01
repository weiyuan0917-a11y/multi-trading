"""Validate a saved StrategyVersion offline and optionally append its Evidence.

The real-option walk-forward engine supports 0DTE and expiry-aware 1DTE
validation. No broker calls, legacy config writes, new versions, releases or
worker commands occur.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services import agent_strategy_lab_service as lab
from api.services.qqq_0dte_option_history import resolve_option_quote_db_path
from api.services.strategy_version_service import (
    _fingerprint,
    _owner,
    append_evidence,
    load_strategy_workspace_records,
)
from api.services.strategy_workspace_repository import StrategyWorkspaceRepository
from api.services.strategy_workspace_service import build_strategy_workspace_snapshot


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _json_hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()


def _manifest(root: Path, owner: str, instance: str) -> dict[str, Any]:
    dataset = set((root / "data/qqq_0dte/real_option_history").glob("*__QQQ_US__0dte__1m.json"))
    dataset.update((root / "data/klines").glob("QQQ_US__1m__d*.json"))
    database = resolve_option_quote_db_path(root)
    if database:
        dataset.add(database)
        dataset.update(path for path in (database.with_name(database.name + "-wal"),) if path.exists())
    engine = set((root / "mcp_server/strategy_qqq_0dte").glob("*.py"))
    engine.update(root / path for path in (
        "api/services/agent_strategy_lab_service.py", "api/services/qqq_0dte_option_history.py",
        "api/runtime_bridge.py", "mcp_server/backtest_engine.py", "mcp_server/synthetic_option_pricing.py",
    ))
    sources = {root / f"data/owners/{owner}/qqq_{instance}/live_worker_config.json",
               root / f"data/owners/{owner}/strategy_workspace/{instance}/versions.json"}

    def hashes(paths: set[Path]) -> dict[str, str]:
        return {(path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)): _digest(path)
                for path in sorted(paths) if path.is_file()}

    return {"dataset": hashes(dataset), "engine": hashes(engine), "sources": hashes(sources)}


def validate_saved_version(*, root: Path, owner_id: str, instance: str, version_id: str,
                           output: Path, commit: bool = False) -> dict[str, Any]:
    root, owner = root.resolve(), _owner(owner_id)
    output = output.resolve()
    if not output.is_relative_to(root / "output"):
        raise ValueError("output_outside_repository_output")
    if output.exists():
        raise ValueError("validation_artifact_already_exists")
    repo = StrategyWorkspaceRepository(root, owner, instance)
    records = load_strategy_workspace_records(owner_id=owner, instance=instance, root=root)
    version = next((row for row in records["versions"] if row["version_id"] == version_id), None)
    if version is None:
        raise ValueError("version_not_found")
    snapshot = build_strategy_workspace_snapshot(owner_id=owner, instance=instance, root=root)
    if (snapshot["canonical"].get("current_version") or {}).get("version_id") != version_id:
        raise ValueError("version_is_not_current")
    saved = repo.scoped(f"qqq_{instance}/live_worker_config.json")
    if repo.issues or not saved or _fingerprint(saved.get("strategy_config") or {}) != version["config_hash"]:
        raise ValueError("saved_configuration_differs_from_version")

    report: dict[str, Any] = {
        "schema": "strategy_workspace.version_validation.v1", "owner_id": owner, "instance": instance,
        "version_id": version_id, "config_hash": version["config_hash"],
        "created_at": datetime.now(timezone.utc).isoformat(),
        "scope": "offline_saved_version", "broker_account_verified": False,
        "end_to_end_accepted": False, "orders_sent": False, "worker_started": False,
        "commit_requested": commit, "recordable": False, "blockers": [],
    }
    if version["config_snapshot"].get("symbol", "QQQ.US") != "QQQ.US":
        report["blockers"] = ["real_option_history_only_supports_qqq"]
    else:
        before = _manifest(root, owner, instance)
        candidate = {"candidate_id": version_id, "title": "Saved StrategyVersion",
                     "strategy_config": copy.deepcopy(version["config_snapshot"])}
        validation = lab.validate_candidate(
            candidate, instance=instance, windows_days=[60, 120, 180], kline="1m",
            use_server_kline_cache=True, rth_only=True, root=root,
            validation_mode="real_option_walk_forward",
            expiry_offset_days=1 if instance == "1dte" else 0,
        )
        after = _manifest(root, owner, instance)
        unchanged = before == after
        report.update({"validation": validation, "input_manifest": before,
                       "input_unchanged": unchanged, "dataset_id": "sha256:" + _json_hash(before["dataset"]),
                       "engine_version": "sha256:" + _json_hash(before["engine"]),
                       "recordable": unchanged})
        report["blockers"] = list(validation.get("blockers") or [])
        if not unchanged:
            report["blockers"].append("validation_inputs_changed")

    # Keep the measured artifact separate from the append-only Evidence row.
    raw = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    output.parent.mkdir(parents=True, exist_ok=True)
    # Exclusive creation keeps later runs from replacing a prior Evidence source.
    with output.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(raw)
    result = {**report, "artifact_ref": output.relative_to(root).as_posix(), "evidence_id": None}
    if commit and report["recordable"]:
        if _manifest(root, owner, instance) != report["input_manifest"]:
            raise ValueError("validation_inputs_changed_before_commit")
        artifact_hash = _digest(output)
        if _digest(output) != artifact_hash:
            raise ValueError("validation_artifact_changed_before_commit")
        validation = report["validation"]
        evidence = append_evidence(
            owner_id=owner, instance=instance, version_id=version_id, candidate_id=None,
            kind="real_option_replay", result={**validation, "artifact_sha256": artifact_hash},
            source_ref=result["artifact_ref"], idempotency_key=f"saved_version_validation:{artifact_hash}",
            dataset_id=report["dataset_id"], engine_version=report["engine_version"],
            execution_model=str(validation.get("execution_model") or validation.get("mode") or ""),
            windows={"walk_forward": validation.get("walk_forward") or {}},
            root=root, created_at=report["created_at"],
        )
        result["evidence_id"] = evidence["evidence_id"]
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--instance", choices=("0dte", "1dte"), required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--commit", action="store_true")
    args = parser.parse_args()
    result = validate_saved_version(root=args.root, owner_id=args.owner, instance=args.instance,
                                    version_id=args.version, output=args.output, commit=args.commit)
    print(json.dumps({**{key: result.get(key) for key in (
        "artifact_ref", "version_id", "config_hash", "recordable", "input_unchanged", "blockers", "evidence_id",
    )}, "passed": (result.get("validation") or {}).get("passed")}, ensure_ascii=True))
    validation = result.get("validation") if isinstance(result.get("validation"), dict) else {}
    return 0 if result["recordable"] and validation.get("passed") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
