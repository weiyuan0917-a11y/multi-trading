import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.services import strategy_plan_service as service


NOW = datetime(2026, 10, 2, 14, 0, tzinfo=timezone.utc)


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def seed(root: Path) -> dict:
    parameters = {"symbol": "QQQ.US", "strategy_variant": "opening_orb_retest_pro",
                  "option_flow_signal_filter_enabled": True, "option_flow_db_path": "private-path",
                  "option_flow_rt_context": {"secret": "do-not-return"}}
    release = {"release_id": "approval-1", "candidate_id": "candidate-1",
               "config_hash": service._strategy_config_fingerprint(parameters)}
    scoped = root / "data/owners/alice"
    write(scoped / "qqq_0dte/live_worker_config.json", {
        "owner_id": "alice", "account_id": "account-1", "dry_run": False,
        "confirmation_token": "do-not-return", "strategy_config": parameters, "strategy_release": release,
    })
    write(scoped / "agent_strategy_lab/approvals.json", {"approvals": [{
        "instance": "0dte", "approval_id": "approval-1", "candidate_id": "candidate-1", "run_id": "run-1", "approved_at": NOW.isoformat(),
    }]})
    write(scoped / "agent_strategy_lab/runs.json", {"runs": [
        {"instance": "0dte", "run_id": "run-1", "created_at": "2026-10-01T12:00:00Z",
         "candidates": [{"candidate_id": "candidate-1", "validation": {"passed": False, "mode": "synthetic_proxy"}}]},
        {"instance": "0dte", "run_id": "run-2", "created_at": NOW.isoformat(),
         "candidates": [{"candidate_id": "candidate-2", "title": "最新研究", "validation": {"passed": True, "mode": "real_option_walk_forward"}}]},
    ]})
    snapshot = scoped / "qqq_0dte/position.json"
    write(snapshot, {"owner_id": "alice", "account_id": "account-1", "broker_provider": "longbridge",
                     "symbol": "QQQ.US", "saved_at": NOW.isoformat(), "required_symbols": ["QQQ_OPTION"],
                     "open_position": {"side": "long_call", "contracts": 1}})
    runtime = {"owner_id": "alice", "account_id": "account-1", "broker_provider": "longbridge",
               "last_loop_at": NOW.isoformat(), "status": "ok", "dry_run": False,
               "strategy_release_release_id": "approval-1", "strategy_release_config_hash": release["config_hash"],
               "open_state_snapshot_path": str(snapshot),
               "last_action": {"option_flow_signal_filter_updated_at": NOW.isoformat(),
                               "option_flow_signal_filter_shadow": {"mode": "active", "verdict": "conflict", "applied": True, "available": True,
                                                                    "conflict_evidence": ["premium_flow_direction"]}}}
    write(root / ".qqq_0dte_live_worker.runtime.json", runtime)
    write(scoped / "qqq_0dte_quote_collector/runtime/.qqq_0dte_quote_collector.runtime.json",
          {"owner_id": "alice", "updated_at": NOW.isoformat(), "symbols_collected": 18, "status": "ok"})
    return runtime


def overview(root: Path, **kwargs):
    return service.build_strategy_plan_overview(root=root, owner_id="alice", now=NOW, **kwargs)


def test_overview_joins_approved_candidate_not_latest_research_and_is_read_only(tmp_path):
    seed(tmp_path)
    before = {str(path.relative_to(tmp_path)): (path.read_bytes(), path.stat().st_mtime_ns)
              for path in tmp_path.rglob("*") if path.is_file()}
    result = overview(tmp_path)
    assert result["approval"]["validation"] == {"passed": False, "mode": "synthetic_proxy", "blockers": []}
    assert result["research"]["run_id"] == "run-2"
    assert result["workers"][0]["version_comparison"] == "match"
    assert result["workers"][0]["flow"][0]["applied"] is True
    assert result["workers"][0]["positions"][0]["contracts"] == 1
    assert result["collector"]["symbols_collected"] == 18
    assert "do-not-return" not in json.dumps(result)
    assert "private-path" not in json.dumps(result)
    after = {str(path.relative_to(tmp_path)): (path.read_bytes(), path.stat().st_mtime_ns)
             for path in tmp_path.rglob("*") if path.is_file()}
    assert after == before


def test_unowned_or_other_owner_legacy_records_are_not_visible(tmp_path):
    runtime = seed(tmp_path)
    runtime["owner_id"] = "bob"
    write(tmp_path / ".qqq_0dte_live_worker.runtime.json", runtime)
    write(tmp_path / "data/agent_strategy_lab/runs.json", {"runs": [{"instance": "0dte", "run_id": "leaked"}]})
    result = service.build_strategy_plan_overview(root=tmp_path, owner_id="carol", now=NOW)
    assert result["configuration"]["present"] is False
    assert not result["workers"]
    assert not result["research"]["candidates"]
    assert result["collector"]["state"] == "unknown"
    assert "leaked" not in json.dumps(result)
    assert not (tmp_path / "data/owners/carol").exists()


@pytest.mark.parametrize("age", [181, -60])
def test_old_or_future_heartbeat_cannot_confirm_current_version(tmp_path, age):
    runtime = seed(tmp_path)
    runtime["last_loop_at"] = (NOW - timedelta(seconds=age)).isoformat()
    write(tmp_path / ".qqq_0dte_live_worker.runtime.json", runtime)
    worker = overview(tmp_path)["workers"][0]
    assert worker["version_comparison"] == "match"
    assert worker["state"] == "stale"
    assert worker["version_current"] is False


def test_parameter_change_and_missing_hash_are_not_silently_matched(tmp_path):
    runtime = seed(tmp_path)
    config_path = tmp_path / "data/owners/alice/qqq_0dte/live_worker_config.json"
    config = json.loads(config_path.read_text())
    config["strategy_config"]["max_trades_per_day"] = 7
    write(config_path, config)
    runtime.pop("strategy_release_config_hash")
    write(tmp_path / ".qqq_0dte_live_worker.runtime.json", runtime)
    result = overview(tmp_path)
    assert result["configuration"]["modified_since_release"] is True
    assert result["workers"][0]["version_comparison"] == "unknown"


def test_other_account_positions_and_runtime_are_not_misattributed(tmp_path):
    runtime = seed(tmp_path)
    runtime["account_id"] = "account-2"
    write(tmp_path / ".qqq_0dte_live_worker.runtime.json", runtime)
    worker = overview(tmp_path)["workers"][0]
    assert worker["version_comparison"] == "other_account"
    assert not worker["positions"]


def test_registry_heartbeat_replaces_legacy_and_does_not_update_manifest(tmp_path):
    runtime = seed(tmp_path)
    directory = tmp_path / "data/owners/alice/worker_instances/registered"
    manifest = {"instance_id": "registered", "owner_id": "alice", "account_id": "account-1",
                "broker_provider": "longbridge", "worker_type": "qqq_0dte", "state": "running", "pid": 123}
    write(directory / "instance.json", manifest)
    write(directory / "runtime.json", runtime)
    with patch.object(service, "is_pid_alive", return_value=False):
        result = overview(tmp_path)
    assert len(result["workers"]) == 1
    assert result["workers"][0]["instance_id"] == "registered"
    assert result["workers"][0]["state"] == "stopped"
    assert json.loads((directory / "instance.json").read_text()) == manifest


def test_corrupt_record_does_not_hide_healthy_sections(tmp_path):
    seed(tmp_path)
    (tmp_path / "data/owners/alice/agent_strategy_lab/runs.json").write_text("{broken")
    result = overview(tmp_path)
    assert result["notes"]
    assert result["collector"]["symbols_collected"] == 18
    assert result["workers"][0]["flow"][0]["applied"] is True
    assert not result["research"]["candidates"]


def test_approved_snapshot_can_supply_missing_history_without_repairing_it(tmp_path):
    seed(tmp_path)
    history = tmp_path / "data/owners/alice/agent_strategy_lab/approvals.json"
    history.write_text("{broken")
    write(tmp_path / "data/owners/alice/qqq_0dte/agent_strategy_lab_approved_draft.json",
          {"approval_id": "approval-1", "run_id": "run-1", "candidate_id": "candidate-1"})
    result = overview(tmp_path)
    assert result["approval"]["approval_id"] == "approval-1"
    assert result["approval"]["validation"]["passed"] is False
    assert history.read_text() == "{broken"


def test_registered_worker_without_runtime_stays_visible_as_unconfirmed(tmp_path):
    write(tmp_path / "data/owners/alice/worker_instances/missing/instance.json",
          {"instance_id": "missing", "owner_id": "alice", "account_id": "account-1",
           "broker_provider": "longbridge", "worker_type": "qqq_0dte"})
    result = overview(tmp_path)
    assert result["workers"][0]["state"] == "unknown"
    assert result["workers"][0]["version_current"] is False


def test_stale_registered_worker_is_not_revived_by_reused_pid(tmp_path, monkeypatch):
    write(tmp_path / "data/owners/alice/worker_instances/stale/instance.json",
          {"instance_id": "stale", "owner_id": "alice", "account_id": "account-1",
           "broker_provider": "longbridge", "worker_type": "qqq_0dte", "state": "stale",
           "stale_reason": "pid_not_alive", "pid": 123})
    monkeypatch.setattr(service, "is_pid_alive", lambda _pid: True)

    worker = overview(tmp_path)["workers"][0]

    assert worker["state"] == "stopped"
    assert worker["process_alive"] is False


def test_absent_flow_evidence_and_data_unavailable_do_not_become_passed(tmp_path):
    runtime = seed(tmp_path)
    runtime["last_action"] = {"option_flow_signal_filter_shadow": {
        "mode": "active", "available": False, "source_reason": "stale", "verdict": "unavailable",
        "applied": False, "fail_open": True,
    }}
    write(tmp_path / ".qqq_0dte_live_worker.runtime.json", runtime)
    gate = overview(tmp_path)["workers"][0]["flow"][0]
    assert gate["verdict"] == "unavailable"
    assert gate["applied"] is False
    assert gate["fail_open"] is True


def test_instances_are_separate_and_empty_root_does_not_create_files(tmp_path):
    seed(tmp_path)
    result = overview(tmp_path, instance="1dte")
    assert not result["configuration"]["present"]
    assert not result["workers"]
    assert not result["research"]["candidates"]
    assert not (tmp_path / "data/owners/alice/qqq_1dte").exists()


def test_api_requires_identity_and_has_no_write_endpoint(tmp_path):
    from api.routers.agent_strategy_lab import router
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    with patch("api.routers.agent_strategy_lab.require_local_identity", side_effect=HTTPException(401, "unauthorized")):
        response = client.get("/agent-strategy-lab/plan-overview")
    assert response.status_code == 401
    assert client.post("/agent-strategy-lab/plan-overview", json={}).status_code == 405
    assert client.get("/agent-strategy-lab/plan-overview?instance=invalid").status_code == 422


def test_api_uses_authenticated_owner(tmp_path):
    from api.routers.agent_strategy_lab import router
    from api.routers.local_owner import LocalIdentity
    seed(tmp_path)
    app = FastAPI()
    app.include_router(router)
    with (patch("api.routers.agent_strategy_lab.require_local_identity", return_value=LocalIdentity("alice", "premium", "user", False, "test")),
          patch.object(service, "default_root", return_value=tmp_path)):
        response = TestClient(app).get("/agent-strategy-lab/plan-overview")
    assert response.status_code == 200
    assert response.json()["owner_id"] == "alice"
    assert response.json()["configuration"]["present"] is True
