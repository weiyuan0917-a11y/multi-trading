import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from api.services import runtime_monitor_service as monitor


def write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def seed(root: Path, *, stale: bool = False) -> None:
    now = datetime.now(timezone.utc)
    stamp = (now - timedelta(seconds=400 if stale else 2)).isoformat()
    base = root / "data" / "owners" / "alice"
    config = {
        "owner_id": "alice",
        "account_id": "acct-1",
        "broker_provider": "longbridge",
        "strategy_config": {"strategy_variant": "gamma_pro"},
        "strategy_release": {"release_id": "rel-1", "config_hash": "cfg-1"},
    }
    write(base / "qqq_0dte" / "live_worker_config.json", config)
    instance = base / "worker_instances" / "worker-1"
    snapshot = instance / "open_state.json"
    write(snapshot, {
        "owner_id": "alice", "account_id": "acct-1", "broker_provider": "longbridge",
        "worker_instance_id": "worker-1", "symbol": "QQQ260101C00500000.US", "saved_at": stamp,
        "open_position": {"side": "long_call", "contracts": 2},
    })
    write(instance / "instance.json", {
        "instance_id": "worker-1", "owner_id": "alice", "account_id": "acct-1",
        "broker_provider": "longbridge", "worker_type": "qqq_0dte", "pid": 123,
        "state": "running", "updated_at": stamp,
    })
    write(instance / "runtime.json", {
        "owner_id": "alice", "account_id": "acct-1", "broker_provider": "longbridge",
        "worker_running": True, "last_loop_at": stamp,
        "strategy_release_release_id": "rel-1", "strategy_release_config_hash": "cfg-1",
        "open_state_snapshot_path": str(snapshot), "market_data_updated_at": stamp,
    })


def test_reconcile_positions_reports_quantity_and_contract_mismatch() -> None:
    local = [{"symbol": "A", "contracts": 2}]
    assert monitor.reconcile_positions(local, [{"symbol": "A", "quantity": 2}])["status"] == "confirmed"
    assert monitor.reconcile_positions(local, [{"symbol": "A", "quantity": 1}])["status"] == "quantity_mismatch"
    assert monitor.reconcile_positions(local, [{"symbol": "B", "quantity": 2}])["status"] == "contract_mismatch"
    assert monitor.reconcile_positions(local, None)["status"] == "not_checked"
    assert monitor.reconcile_positions(local, None, broker_error="timeout")["status"] == "unreadable"
    assert monitor.reconcile_positions([{"symbol": "QQQ.US", "required_symbols": ["A"], "contracts": 2}], [{"symbol": "A", "quantity": 2}])["status"] == "confirmed"


def test_reconcile_positions_ignores_positions_outside_worker_scope() -> None:
    result = monitor.reconcile_positions(
        [],
        [{"symbol": "RXRX261218C3500.US", "quantity": 1}],
        scope_symbols=["QQQ.US"],
    )

    assert result["status"] == "confirmed"
    assert result["broker_count"] == 0
    assert result["excluded_broker_count"] == 1
    assert result["excluded_broker_symbols"] == ["RXRX261218C3500.US"]
    assert result["scope_symbols"] == ["QQQ.US"]


def test_reconcile_positions_keeps_in_scope_positions_for_quantity_checks() -> None:
    result = monitor.reconcile_positions(
        [{"symbol": "RXRX261218C3500.US", "contracts": 1}],
        [{"symbol": "RXRX261218C3500.US", "quantity": 2}],
        scope_symbols=["RXRX.US"],
    )

    assert result["status"] == "quantity_mismatch"
    assert result["broker_count"] == 1
    assert result["excluded_broker_count"] == 0


def test_runtime_monitor_scopes_broker_positions_to_live_worker_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    config_path = tmp_path / "data" / "owners" / "alice" / "qqq_0dte" / "live_worker_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["symbol"] = "QQQ.US"
    write(config_path, config)
    snapshot_path = tmp_path / "data" / "owners" / "alice" / "worker_instances" / "worker-1" / "open_state.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot["open_position"] = None
    write(snapshot_path, snapshot)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)

    result = monitor.build_runtime_monitor_status(
        root=tmp_path,
        instance="0dte",
        owner_id="alice",
        broker_positions=[{"symbol": "RXRX261218C3500.US", "quantity": 1}],
        broker_read_requested=True,
    )

    assert result["position_reconciliation"]["status"] == "confirmed"
    assert result["position_reconciliation"]["excluded_broker_symbols"] == ["RXRX261218C3500.US"]


def test_runtime_monitor_running_state_and_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    result = monitor.build_runtime_monitor_status(root=tmp_path, instance="0dte", owner_id="alice")
    assert result["state"] == "running"
    assert result["identity"]["release_id"] == "rel-1"
    assert result["health"]["heartbeat"]["fresh"] is True
    assert result["risk"]["open_entries_allowed"] is True


def test_stale_worker_blocks_entries_but_keeps_exit_management(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path, stale=True)
    monkeypatch.setattr(monitor, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    result = monitor.refresh_runtime_monitor(root=tmp_path, instance="0dte", owner_id="alice")
    assert result["state"] == "paused"
    assert "worker_heartbeat_timeout" in result["risk"]["reasons"]
    assert result["risk"]["open_entries_allowed"] is False
    assert result["risk"]["exit_management_allowed"] is True
    check = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")
    assert check["open_entries_allowed"] is False


def test_manual_kill_switch_is_persistent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(monitor, "append_event", lambda *args, **kwargs: None)
    result = monitor.set_entry_risk_control(root=tmp_path, instance="0dte", owner_id="alice", action="kill_switch", reason="operator_test")
    assert result["control"]["hard_block"] is True
    check = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")
    assert check["open_entries_allowed"] is False
    # The monitor snapshot also exposes the explicit kill switch.
    status = monitor.refresh_runtime_monitor(root=tmp_path, instance="0dte", owner_id="alice")
    assert "operator_test" in status["risk"]["reasons"]
    assert status["risk"]["open_entries_allowed"] is False


@pytest.mark.parametrize("instance", ["0dte", "1dte"])
def test_monitor_recovers_when_existing_session_heartbeat_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, instance: str) -> None:
    seed(tmp_path, stale=True)
    base = tmp_path / "data/owners/alice"
    if instance == "1dte":
        (base / "qqq_0dte").rename(base / "qqq_1dte")
        manifest_path = base / "worker_instances/worker-1/instance.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        write(manifest_path, {**manifest, "worker_type": "qqq_1dte"})
    monkeypatch.setattr(monitor, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    runtime_path = base / "worker_instances/worker-1/runtime.json"
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    first = monitor.refresh_runtime_monitor(root=tmp_path, instance=instance, owner_id="alice")
    sessions_path = base / "strategy_workspace" / instance / "sessions.json"
    original_sessions = sessions_path.read_bytes()
    assert first["health"]["heartbeat"]["fresh"] is False
    for stale in (False, True, False):
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=400 if stale else 2)).isoformat()
        write(runtime_path, {**runtime, "last_loop_at": stamp, "market_data_updated_at": stamp})
        result = monitor.refresh_runtime_monitor(root=tmp_path, instance=instance, owner_id="alice")
        assert result["ok"] is True
        assert result["health"]["heartbeat"]["fresh"] is (not stale)
        assert result["state"] == ("paused" if stale else "running")
        assert result["risk"]["open_entries_allowed"] is (not stale)
        assert result["risk"]["exit_management_allowed"] is True
        assert sessions_path.read_bytes() == original_sessions
        persisted = json.loads(monitor.monitor_path(tmp_path, instance, "alice").read_text(encoding="utf-8"))
        assert persisted == result


def test_paper_test_override_requires_explicit_paper_account_marker(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="paper_test_requires_explicit_paper_account"):
        monitor.set_entry_risk_control(
            root=tmp_path,
            instance="0dte",
            owner_id="alice",
            action="enable_paper_test_entries",
        )

    config_path = tmp_path / "data" / "owners" / "alice" / "qqq_0dte" / "live_worker_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8")) if config_path.exists() else {}
    config["paper_account"] = True
    write(config_path, config)
    enabled = monitor.set_entry_risk_control(
        root=tmp_path,
        instance="0dte",
        owner_id="alice",
        action="enable_paper_test_entries",
    )
    assert enabled["control"]["paper_test_entry_override"] is True


def test_paper_account_marker_can_be_set_and_removed_with_confirmation(tmp_path: Path) -> None:
    seed(tmp_path)
    config_path = tmp_path / "data" / "owners" / "alice" / "qqq_0dte" / "live_worker_config.json"
    with pytest.raises(ValueError, match="paper_account_confirmation_required"):
        monitor.set_entry_risk_control(root=tmp_path, instance="0dte", owner_id="alice", action="declare_paper_account")
    result = monitor.set_entry_risk_control(
        root=tmp_path,
        instance="0dte",
        owner_id="alice",
        action="declare_paper_account",
        confirmation="PAPER_ACCOUNT",
    )
    assert result["control"]["paper_account_declared"] is True
    assert json.loads(config_path.read_text(encoding="utf-8"))["paper_account"] is True
    monitor.set_entry_risk_control(root=tmp_path, instance="0dte", owner_id="alice", action="enable_paper_test_entries")
    monitor.set_entry_risk_control(
        root=tmp_path,
        instance="0dte",
        owner_id="alice",
        action="undeclare_paper_account",
        confirmation="REMOVE_PAPER_ACCOUNT",
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert "paper_account" not in config


def test_paper_test_override_bypasses_only_validation_gate(tmp_path: Path) -> None:
    seed(tmp_path)
    config_path = tmp_path / "data" / "owners" / "alice" / "qqq_0dte" / "live_worker_config.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["paper_account"] = True
    write(config_path, config)
    monitor.set_entry_risk_control(root=tmp_path, instance="0dte", owner_id="alice", action="enable_paper_test_entries")
    path = monitor.monitor_path(tmp_path, "0dte", "alice")
    write(path, {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "state": "pending_load",
        "risk": {"open_entries_allowed": False, "reasons": ["config_version_mismatch"], "all_reasons": ["config_version_mismatch"]},
    })
    check = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")
    assert check["open_entries_allowed"] is True
    assert check["paper_test"]["bypassed_reasons"] == ["config_version_mismatch"]

    write(path, {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "state": "paused",
        "risk": {"open_entries_allowed": False, "reasons": ["worker_heartbeat_timeout"], "all_reasons": ["worker_heartbeat_timeout"]},
    })
    blocked = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")
    assert blocked["open_entries_allowed"] is False
    assert "worker_heartbeat_timeout" in blocked["reasons"]


def test_runtime_monitor_evidence_expires_and_corruption_fails_closed(tmp_path: Path) -> None:
    path = monitor.monitor_path(tmp_path, "0dte", "alice")
    path.parent.mkdir(parents=True, exist_ok=True)
    write(path, {
        "generated_at": (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat(),
        "state": "running",
        "risk": {"open_entries_allowed": True, "reasons": []},
    })
    stale = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")
    assert stale["open_entries_allowed"] is False
    assert "runtime_monitor_stale" in stale["reasons"]

    path.write_text("{broken", encoding="utf-8")
    unreadable = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")
    assert unreadable["open_entries_allowed"] is False
    assert "runtime_monitor_unreadable" in unreadable["reasons"]


def test_published_release_without_monitor_evidence_fails_closed(tmp_path: Path) -> None:
    seed(tmp_path)
    path = monitor.monitor_path(tmp_path, "0dte", "alice")
    if path.exists():
        path.unlink()

    check = monitor.entry_risk_check(root=tmp_path, instance="0dte", owner_id="alice")

    assert check["open_entries_allowed"] is False
    assert check["monitor_present"] is True
    assert "runtime_monitor_unavailable" in check["reasons"]


def test_approval_history_does_not_impersonate_current_worker_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    data_dir = tmp_path / "data" / "owners" / "alice" / "qqq_0dte"
    config = json.loads((data_dir / "live_worker_config.json").read_text(encoding="utf-8"))
    del config["strategy_release"]
    write(data_dir / "live_worker_config.json", config)
    write(data_dir / "agent_strategy_lab_approved_draft.json", {
        "approval_id": "rel-1", "approved_at": datetime.now(timezone.utc).isoformat(),
        "strategy_release": {"release_id": "rel-1", "config_hash": "cfg-1"},
    })

    result = monitor.build_runtime_monitor_status(root=tmp_path, instance="0dte", owner_id="alice")

    assert result["state"] == "paused"
    assert result["identity"]["release_id"] is None
    assert "published_release_missing_from_config" in result["risk"]["reasons"]
    assert result["risk"]["open_entries_allowed"] is False


def test_position_ownership_unclear_blocks_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr(monitor, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    from api.services import strategy_release_control_service as release

    original = release._position_evidence
    monkeypatch.setattr(release, "_position_evidence", lambda *args, **kwargs: [{"ownership": "unverified", "symbol": "A", "contracts": 1}])
    result = monitor.build_runtime_monitor_status(root=tmp_path, instance="0dte", owner_id="alice")
    monkeypatch.setattr(release, "_position_evidence", original)
    assert result["risk"]["open_entries_allowed"] is False
    assert "position_ownership_unconfirmable" in result["risk"]["reasons"]


def test_worker_runtime_error_pauses_and_blocks_new_entries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    runtime_path = next((tmp_path / "data" / "owners" / "alice" / "worker_instances").glob("*/runtime.json"))
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    runtime["status"] = "error"
    write(runtime_path, runtime)

    result = monitor.build_runtime_monitor_status(root=tmp_path, instance="0dte", owner_id="alice")

    assert result["state"] == "paused"
    assert result["risk"]["open_entries_allowed"] is False
    assert "worker_runtime_error" in result["risk"]["reasons"]


def test_rollback_blocks_entries_until_worker_confirms_restored_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    now = datetime.now(timezone.utc)
    runtime_path = next((tmp_path / "data" / "owners" / "alice" / "worker_instances").glob("*/runtime.json"))
    runtime = json.loads(runtime_path.read_text(encoding="utf-8"))
    runtime["last_loop_at"] = (now - timedelta(seconds=20)).isoformat()
    write(runtime_path, runtime)
    data_dir = tmp_path / "data" / "owners" / "alice" / "qqq_0dte"
    write(data_dir / "agent_strategy_lab_approved_draft.json", {"approved_at": (now - timedelta(minutes=2)).isoformat()})
    write(data_dir / "agent_strategy_lab_rollback.json", {"rolled_back_at": (now - timedelta(seconds=10)).isoformat()})

    pending = monitor.build_runtime_monitor_status(root=tmp_path, instance="0dte", owner_id="alice")
    assert pending["state"] == "rolled_back"
    assert pending["risk"]["open_entries_allowed"] is False
    assert "rollback_pending_worker_confirmation" in pending["risk"]["reasons"]

    runtime["last_loop_at"] = (now - timedelta(seconds=1)).isoformat()
    write(runtime_path, runtime)
    confirmed = monitor.build_runtime_monitor_status(root=tmp_path, instance="0dte", owner_id="alice")
    assert confirmed["state"] == "rolled_back"
    assert confirmed["risk"]["open_entries_allowed"] is True
    assert "rollback_pending_worker_confirmation" not in confirmed["risk"]["reasons"]


def test_background_refresh_discovers_owner_configs_and_preserves_reconciliation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(tmp_path)
    monkeypatch.setattr(monitor, "append_event", lambda *args, **kwargs: None)
    monkeypatch.setattr("runtime_process_utils.is_pid_alive", lambda pid: True)
    first = monitor.refresh_runtime_monitor(
        root=tmp_path,
        instance="0dte",
        owner_id="alice",
        broker_positions=[{"symbol": "QQQ260101C00500000.US", "quantity": 2}],
        broker_read_requested=True,
    )
    assert first["position_reconciliation"]["status"] == "confirmed"
    summary = monitor.refresh_all_runtime_monitors(root=tmp_path)
    assert summary == {"refreshed": 1, "failed": 0}
    latest = monitor._read_json(monitor.monitor_path(tmp_path, "0dte", "alice"), {})
    assert latest["position_reconciliation"]["status"] == "confirmed"


def test_order_boundary_blocks_entry_but_allows_exit_buy_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import HTTPException
    from api import runtime_bridge

    class FakeMain:
        def _ensure_l3_confirmation(self, *_args, **_kwargs):
            return None

        def ensure_contexts(self, *_args, **_kwargs):
            return object(), object()

        def broker_get_account_balance(self, _ctx):
            return [type("Balance", (), {"buy_power": 10000})()]

        def build_order_legs(self, *, legs, **_kwargs):
            return legs

        def svc_get_option_positions(self, *_args, **_kwargs):
            return {"positions": []}

        def submit_option_order_with_risk(self, **_kwargs):
            return {"ok": True, "mode": "single_leg", "order": {"order_id": "test"}}

    FakeMain.HTTPException = HTTPException
    monkeypatch.setattr(runtime_bridge, "_m", FakeMain)
    monkeypatch.setattr("api.services.runtime_monitor_service.entry_risk_check", lambda **_kwargs: {
        "monitor_present": True, "open_entries_allowed": False, "reasons": ["worker_heartbeat_timeout"], "state": "paused",
    })
    blocked_events = []
    monkeypatch.setattr("api.services.runtime_monitor_service.record_risk_block", lambda **kwargs: blocked_events.append(kwargs))
    monkeypatch.setattr("api.runtime_bridge.validate_option_sell_covered", lambda **_kwargs: {"blocked": False})

    entry = {"legs": [{"symbol": "QQQ260101C00500000.US", "side": "buy", "contracts": 1}], "instance": "0dte", "order_purpose": "entry"}
    with pytest.raises(HTTPException) as error:
        runtime_bridge.options_order(entry, owner_id="alice")
    assert error.value.status_code == 409
    assert blocked_events and blocked_events[0]["reason"] == "worker_heartbeat_timeout"

    # Buying back a short leg is an exit; the open-entry gate must not block it.
    exit_order = {**entry, "order_purpose": "exit"}
    response = runtime_bridge.options_order(exit_order, owner_id="alice")
    assert response["mode"] == "single_leg"
