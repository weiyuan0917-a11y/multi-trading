from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from api import runtime_bridge as rt
from api.services.worker_instance_registry import (
    WorkerInstanceConflict,
    WorkerInstanceIdentity,
    WorkerInstanceRegistry,
)


def _identity(account: str, *, mode: str = "live", worker: str = "qqq_0dte") -> WorkerInstanceIdentity:
    return WorkerInstanceIdentity.create(
        owner_id="alice",
        account_id=account,
        broker_provider="longport",
        worker_type=worker,
        strategy_id="multi_strategy",
        execution_mode=mode,
    )


def test_instance_id_is_stable_and_paths_are_owner_scoped(tmp_path: Path) -> None:
    registry = WorkerInstanceRegistry(tmp_path)
    identity = _identity("account-a")

    assert identity.instance_id == _identity("account-a").instance_id
    assert identity.broker_provider == "longbridge"
    paths = registry.paths_for(identity)
    normalized = paths.runtime.replace("\\", "/")
    assert "/data/owners/alice/worker_instances/" in normalized
    assert identity.instance_id in normalized


def test_unicode_account_ids_are_preserved_and_mapped_for_paths(tmp_path: Path) -> None:
    registry = WorkerInstanceRegistry(tmp_path)
    identity = _identity("阿特修罗")

    assert identity.account_id == "阿特修罗"
    assert identity.account_scope == "alice:longbridge:阿特修罗"
    assert identity.instance_id == _identity("阿特修罗").instance_id
    assert identity.instance_id.isascii()
    assert "阿特修罗" not in identity.instance_id

    paths = registry.paths_for(identity)
    normalized = paths.instance_dir.replace("\\", "/")
    assert "/data/owners/alice/worker_instances/" in normalized
    assert "阿特修罗" not in normalized


def test_different_unicode_account_ids_do_not_collide(tmp_path: Path) -> None:
    first = _identity("阿特修罗")
    second = _identity("阿特修罗2")

    assert first.instance_id != second.instance_id


def test_claim_start_writes_manifest_and_config_snapshot(tmp_path: Path) -> None:
    registry = WorkerInstanceRegistry(tmp_path)
    identity = _identity("account-a")
    config = tmp_path / "worker.json"
    config.write_text(json.dumps({"dry_run": False, "strategy_variant": "multi_strategy"}), encoding="utf-8")

    manifest = registry.claim_start(identity, config_path=str(config))

    assert manifest["state"] == "starting"
    assert manifest["account_scope"] == "alice:longbridge:account-a"
    paths = registry.paths_for(identity)
    assert json.loads(Path(paths.config_snapshot).read_text(encoding="utf-8"))["dry_run"] is False


def test_second_live_account_is_blocked_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MULTI_ACCOUNT_LIVE_WORKERS_ENABLED", raising=False)
    registry = WorkerInstanceRegistry(tmp_path)
    first = _identity("account-a")
    registry.claim_start(first)

    with pytest.raises(WorkerInstanceConflict) as exc:
        registry.claim_start(_identity("account-b", worker="auto_trader"))

    assert exc.value.active["account_scope"] == first.account_scope


def test_same_live_account_and_paper_accounts_are_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MULTI_ACCOUNT_LIVE_WORKERS_ENABLED", raising=False)
    registry = WorkerInstanceRegistry(tmp_path)
    registry.claim_start(_identity("account-a"))

    same_scope = registry.claim_start(_identity("account-a", worker="qqq_1dte"))
    paper = registry.claim_start(_identity("account-b", mode="paper", worker="auto_trader"))

    assert same_scope["state"] == "starting"
    assert paper["is_live"] is False


def test_explicit_feature_gate_allows_two_live_accounts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MULTI_ACCOUNT_LIVE_WORKERS_ENABLED", "true")
    registry = WorkerInstanceRegistry(tmp_path)
    registry.claim_start(_identity("account-a"))

    second = registry.claim_start(_identity("account-b", worker="auto_trader"))

    assert second["multi_account_live_workers_enabled"] is True


def test_listing_persists_stale_state_after_worker_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MULTI_ACCOUNT_LIVE_WORKERS_ENABLED", raising=False)
    registry = WorkerInstanceRegistry(tmp_path)
    identity = _identity("account-a")
    registry.claim_start(identity)
    registry.mark_state(identity, "running", pid=999999)

    rows = registry.list_instances(owner_id="alice")

    assert rows[0]["state"] == "stale"
    manifest = registry.paths_for(identity).manifest
    assert json.loads(Path(manifest).read_text(encoding="utf-8"))["state"] == "stale"


def test_stale_pid_marker_cannot_be_revived_by_pid_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = WorkerInstanceRegistry(tmp_path)
    identity = _identity("account-a")
    registry.claim_start(identity)
    registry.mark_state(identity, "running", pid=999999)

    monkeypatch.setattr("api.services.worker_instance_registry.is_pid_alive", lambda _pid: False)
    registry.list_instances(owner_id="alice")
    monkeypatch.setattr("api.services.worker_instance_registry.is_pid_alive", lambda _pid: True)

    row = registry.list_instances(owner_id="alice")[0]

    assert row["state"] == "stale"
    assert row["process_alive"] is False
    assert row["stale_reason"] == "pid_not_alive"


def test_setup_worker_instances_returns_only_requesting_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = WorkerInstanceRegistry(tmp_path)
    registry.claim_start(_identity("account-a"))
    registry.claim_start(
        WorkerInstanceIdentity.create(
            owner_id="bob",
            account_id="account-b",
            broker_provider="longbridge",
            worker_type="auto_trader",
            execution_mode="paper",
        )
    )
    monkeypatch.setattr(rt, "get_worker_instance_registry", lambda: registry)
    monkeypatch.setattr(rt, "multi_account_live_workers_enabled", lambda: False)

    response = rt.setup_worker_instances(owner_id="alice")

    assert response["owner_id"] == "alice"
    assert response["multi_account_live_workers_enabled"] is False
    assert response["active_count"] == 1
    assert [row["owner_id"] for row in response["instances"]] == ["alice"]


def test_decision_archive_get_reads_requested_session_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    archive_dir = tmp_path / "data" / "qqq_0dte" / "decision_archive"
    archive_dir.mkdir(parents=True)
    archive_dir.joinpath("2026-09-04.jsonl").write_text(
        json.dumps({"session_date": "2026-09-04", "owner_id": "alice", "action": {"action": "no_trade"}})
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rt, "_m", lambda: SimpleNamespace(ROOT=str(tmp_path)))

    response = rt.qqq_live_worker_decision_archive_get(
        "0dte",
        session_date="2026-09-04",
        limit=10,
    )

    assert response["ok"] is True
    assert response["archive_date"] == "2026-09-04"
    assert response["returned"] == 1
    assert response["items"][0]["session_date"] == "2026-09-04"
