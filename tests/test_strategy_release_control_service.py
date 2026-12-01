import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from api.services import strategy_release_control_service as control
from api import qqq_0dte_live_worker as worker
from api.services.strategy_version_service import append_release, create_strategy_version, load_strategy_workspace_records


NOW = datetime.now(timezone.utc).isoformat()


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def seed(root: Path, *, complete_owner: bool = True) -> dict:
    strategy = {"strategy_variant": "gamma_pro", "max_trades_per_day": 2}
    release = {"release_id": "rel-1", "approval_id": "rel-1", "config_hash": control._strategy_config_fingerprint(strategy)}
    base = root / "data" / "owners" / "alice"
    write(base / "qqq_0dte" / "live_worker_config.json", {
        "owner_id": "alice", "account_id": "acct-1", "broker_provider": "longbridge",
        "strategy_config": strategy, "strategy_release": release,
    })
    instance = base / "worker_instances" / "worker-1"
    snapshot = instance / "open_state.json"
    write(snapshot, {
        "owner_id": "alice" if complete_owner else "",
        "account_id": "acct-1" if complete_owner else "",
        "broker_provider": "longbridge" if complete_owner else "",
        "worker_instance_id": "worker-1",
        "symbol": "QQQ.US", "saved_at": NOW,
        "strategy_release_release_id": "rel-0",
        "strategy_release_config_hash": "old-hash",
        "open_position": {"side": "long_call", "contracts": 1, "entry_strategy_release_id": "rel-0", "entry_strategy_config_hash": "old-hash"},
    })
    write(instance / "instance.json", {
        "instance_id": "worker-1", "owner_id": "alice", "account_id": "acct-1",
        "broker_provider": "longbridge", "worker_type": "qqq_0dte", "pid": 123,
        "state": "running", "updated_at": NOW,
    })
    write(instance / "runtime.json", {
        "owner_id": "alice", "account_id": "acct-1", "broker_provider": "longbridge",
        "worker_running": True, "last_loop_at": NOW,
        "strategy_release_release_id": "rel-0", "strategy_release_config_hash": "old-hash",
        "open_state_snapshot_path": str(snapshot),
    })
    return release


def test_control_status_requires_loaded_release_and_reports_owned_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release = seed(tmp_path)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    status = control.deployment_control_status(root=tmp_path, instance="0dte", owner_id="alice")

    assert status["state"] == "runtime_version_mismatch"
    assert status["position_ownership"] == "owned"
    assert status["restore"]["state"] == "ready"
    assert status["expected_release_id"] == release["release_id"]
    assert status["actual_release_id"] == "rel-0"


def test_controlled_switch_writes_request_for_owned_positions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    result = control.request_controlled_switch(root=tmp_path, instance="0dte", owner_id="alice", requested_by="alice")

    request = result["request"]
    assert request["state"] == "requested"
    assert request["position_policy"] == "preserve_owned_positions"
    assert request["expected_release_id"] == "rel-1"
    assert json.loads(control.control_path(tmp_path, "0dte", "alice").read_text(encoding="utf-8"))["request_id"] == request["request_id"]


def test_controlled_switch_and_runtime_status_append_canonical_records(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    release = seed(tmp_path)
    version = create_strategy_version(
        owner_id="alice", instance="0dte", plan_id="plan-a",
        config={"strategy_variant": "gamma_pro"}, origin="test", operation="approval_release",
        source_ref="approval:rel-1", idempotency_key="version:rel-1", root=tmp_path,
    )
    append_release(
        owner_id="alice", instance="0dte", version_id=version["version_id"], legacy_release_id="rel-1",
        plan_id="plan-a", approval_id="rel-1", candidate_id="candidate-1", account_id="acct-1",
        broker_provider="longbridge", execution_environment="paper", evidence_ids=[],
        config_hash=release["config_hash"], source_ref="approval:rel-1", idempotency_key="release:rel-1", root=tmp_path,
    )
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    request_result = control.request_controlled_switch(root=tmp_path, instance="0dte", owner_id="alice", requested_by="alice")
    assert request_result["request"]["strategy_version_id"] == version["version_id"]
    assert load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["deployment_requests"]

    runtime_path = tmp_path / "data/owners/alice/worker_instances/worker-1/runtime.json"
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    runtime.update({"strategy_release_release_id": "rel-1", "strategy_release_config_hash": release["config_hash"], "strategy_release_loaded_at": NOW})
    write(runtime_path, runtime)
    status = control.deployment_control_status(root=tmp_path, instance="0dte", owner_id="alice")
    assert status["state"] == "loaded"
    assert status["strategy_version_id"] == version["version_id"]
    assert status["runtime_activation_id"]
    records = load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)
    assert records["activations"]
    assert records["sessions"]
    assert records["activations"][0]["request_id"] == request_result["request"]["request_id"]
    assert records["deployment_requests"][0]["status"] == "applied"
    assert status["request"]["status"] == "applied"
    workspace_dir = tmp_path / "data/owners/alice/strategy_workspace/0dte"
    before = {name: (workspace_dir / name).read_bytes() for name in ("sessions.json", "activations.json")}
    runtime["last_loop_at"] = (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()
    write(runtime_path, runtime)
    refreshed = control.deployment_control_status(root=tmp_path, instance="0dte", owner_id="alice")
    assert refreshed["runtime_activation_id"] == status["runtime_activation_id"]
    assert refreshed["worker_session_id"] == status["worker_session_id"]
    for name, original in before.items():
        assert (workspace_dir / name).read_bytes() == original


def test_controlled_switch_blocks_unverified_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path, complete_owner=False)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)

    with pytest.raises(control.ReleaseControlError, match="position_ownership_unverified"):
        control.request_controlled_switch(root=tmp_path, instance="0dte", owner_id="alice")


def test_worker_requires_control_request_before_release_reload(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control_file = tmp_path / "strategy_release_control.json"
    monkeypatch.setattr(worker, "RELEASE_CONTROL_FILE", str(control_file))
    monkeypatch.setattr(worker, "append_runtime_audit_event", lambda *args, **kwargs: None)
    allowed, decision = worker._controlled_release_reload_decision(
        {"strategy_release": {"release_id": "rel-0", "config_hash": "old"}},
        {"strategy_release": {"release_id": "rel-1", "config_hash": "new"}},
        open_position=None,
    )

    assert allowed is False
    assert decision["reason"] == "controlled_switch_request_required"
    assert worker._RELEASE_LOAD_STATE == "switch_request_required"


def test_worker_applies_request_and_preserves_owned_position(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control_file = tmp_path / "strategy_release_control.json"
    monkeypatch.setattr(worker, "RELEASE_CONTROL_FILE", str(control_file))
    monkeypatch.setattr(worker, "append_runtime_audit_event", lambda *args, **kwargs: None)
    write(control_file, {
        "schema": "strategy_release_control.v1",
        "request_id": "req-1",
        "state": "requested",
        "position_policy": "preserve_owned_positions",
        "expected_release_id": "rel-1",
        "expected_config_hash": "new",
    })

    allowed, decision = worker._controlled_release_reload_decision(
        {"strategy_release": {"release_id": "rel-0", "config_hash": "old"}},
        {"strategy_release": {"release_id": "rel-1", "config_hash": "new"}},
        open_position=object(),
    )

    assert allowed is True
    assert decision == {"request_id": "req-1", "position_restored": True}
    applied = json.loads(control_file.read_text(encoding="utf-8"))
    assert applied["state"] == "applied"
    assert applied["applied_release_id"] == "rel-1"
    assert applied["position_restored"] is True


def test_worker_confirms_pending_request_on_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    control_file = tmp_path / "strategy_release_control.json"
    monkeypatch.setattr(worker, "RELEASE_CONTROL_FILE", str(control_file))
    monkeypatch.setattr(worker, "append_runtime_audit_event", lambda *args, **kwargs: None)
    write(control_file, {
        "request_id": "req-start",
        "state": "requested",
        "position_policy": "preserve_owned_positions",
        "expected_release_id": "rel-1",
        "expected_config_hash": "new",
        "positions": [{"path": "open_state.json"}],
    })

    worker._confirm_strategy_release_startup({"strategy_release": {"release_id": "rel-1", "config_hash": "new"}})

    applied = json.loads(control_file.read_text(encoding="utf-8"))
    assert applied["state"] == "applied"
    assert applied["applied_release_id"] == "rel-1"
    assert worker._RELEASE_LOAD_STATE == "startup_applied"
