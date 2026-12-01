import json
from datetime import datetime, timezone
from pathlib import Path

from api.services.strategy_version_service import load_strategy_workspace_records
from api.services.strategy_workspace_migration_service import reconcile_strategy_workspace
from api.services.strategy_workspace_service import build_strategy_workspace_snapshot


NOW = datetime(2026, 10, 13, 8, 0, tzinfo=timezone.utc)


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _seed(root: Path, owner: str = "alice") -> None:
    config = {
        "owner_id": owner,
        "account_id": "paper-1",
        "dry_run": True,
        "strategy_config": {"symbol": "QQQ.US", "strategy_variant": "morning_strangle", "max_trades_per_day": 2},
        "strategy_release": {"release_id": "release-1", "candidate_id": "candidate-1", "config_hash": "release-hash"},
    }
    _write(root / f"data/owners/{owner}/qqq_0dte/live_worker_config.json", config)
    _write(root / f"data/owners/{owner}/agent_strategy_lab/runs.json", {"runs": [{
        "owner_id": owner, "instance": "0dte", "run_id": "run-a", "created_at": "2026-10-12T10:00:00Z",
        "request": {"owner_id": owner, "instance": "0dte", "strategy_variant": "morning_strangle", "validation_mode": "real_option_walk_forward"},
        "data_quality": {"current_config": {"strategy_config": config["strategy_config"]}},
        "candidates": [{"candidate_id": "candidate-1", "title": "Candidate A", "strategy_config": {**config["strategy_config"], "max_trades_per_day": 3},
                        "validation": {"passed": True, "mode": "real_option_walk_forward", "rows": [{"days": 60, "ok": True, "metrics": {"closed_trades": 10}}]}}],
    }]})
    _write(root / f"data/owners/{owner}/agent_strategy_lab/approvals.json", {"approvals": [{
        "owner_id": owner, "instance": "0dte", "approval_id": "release-1", "candidate_id": "candidate-1", "run_id": "run-a", "approved_at": "2026-10-12T11:00:00Z",
    }]})
    _write(root / f".qqq_0dte_live_worker.runtime.json", {
        "owner_id": owner, "account_id": "paper-1", "broker_provider": "test", "strategy_release_release_id": "release-1",
        "strategy_release_config_hash": "release-hash", "last_loop_at": "2026-10-13T07:59:00Z",
    })


def test_migration_dry_run_then_commit_is_idempotent_and_preserves_legacy_sources(tmp_path):
    _seed(tmp_path)
    before = {str(path.relative_to(tmp_path)): path.read_bytes() for path in tmp_path.rglob("*.json")}

    planned = reconcile_strategy_workspace(owner_id="alice", instance="0dte", root=tmp_path, dry_run=True, now=NOW)
    assert planned["dry_run"] is True
    assert planned["persisted"] is False
    assert planned["summary"]["planned"] >= 3
    assert planned["summary"]["unresolved"] >= 1  # legacy heartbeat has no loaded_at
    assert not (tmp_path / "data/owners/alice/strategy_workspace/0dte").exists()
    assert before == {str(path.relative_to(tmp_path)): path.read_bytes() for path in tmp_path.rglob("*.json")}

    committed = reconcile_strategy_workspace(owner_id="alice", instance="0dte", root=tmp_path, dry_run=False, now=NOW)
    assert committed["persisted"] is True
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert len(records["versions"]) >= 3
    assert len(records["evidence"]) >= 1
    assert len(records["releases"]) == 1
    assert len(records["migration_reports"]) == 1
    assert records["migration_reports"][0]["legacy_source_untouched"] is True
    assert records["migration_reports"][0]["unresolved"]
    assert records["releases"][0]["legacy_release_id"] == "release-1"
    snapshot = build_strategy_workspace_snapshot(owner_id="alice", instance="0dte", root=tmp_path, now=NOW)
    assert len(snapshot["migration_reports"]) == 1

    repeated = reconcile_strategy_workspace(owner_id="alice", instance="0dte", root=tmp_path, dry_run=False, now=NOW)
    assert repeated["persisted"] is True
    records_after = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert len(records_after["versions"]) == len(records["versions"])
    assert len(records_after["evidence"]) == len(records["evidence"])
    assert len(records_after["releases"]) == len(records["releases"])
    assert len(records_after["migration_reports"]) == 2  # each commit is an auditable run; entities remain idempotent


def test_migration_route_defaults_to_read_only_dry_run(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from unittest.mock import patch

    from api.routers.agent_strategy_lab import router
    from api.routers.local_owner import LocalIdentity

    _seed(tmp_path)
    app = FastAPI()
    app.include_router(router)
    identity = LocalIdentity("alice", "premium", "user", False, "test")
    with patch("api.routers.agent_strategy_lab.require_local_identity", return_value=identity), \
         patch("api.services.strategy_workspace_migration_service.default_root", return_value=tmp_path):
        response = TestClient(app).post("/agent-strategy-lab/workspace-migration/reconcile", json={})
    assert response.status_code == 200
    payload = response.json()
    assert payload["dry_run"] is True
    assert payload["persisted"] is False


