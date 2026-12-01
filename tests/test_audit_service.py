from __future__ import annotations

import json
import multiprocessing
import zipfile

from api.services import audit_service


def _append_audit_events(root: str, worker: int, count: int) -> None:
    import os

    os.environ["MULTITRADING_ROOT"] = root
    from api.services import audit_service as worker_audit_service

    for index in range(count):
        worker_audit_service.append_event(
            "concurrent_test",
            {"worker": worker, "index": index},
            owner_id="customer-a",
            account_id="acct-1",
        )


def test_audit_run_is_redacted_verifiable_and_exportable(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    started = audit_service.begin_run({"agent": "customer-agent", "api_key": "never-export"}, owner_id="customer-a", account_id="acct-1")
    run_id = started["audit_run_id"]
    audit_service.append_event(
        "data_source_observed",
        {"tool": "get_historical_bars", "status": "completed", "request": {"symbol": "AAPL.US", "token": "secret"}},
        audit_run_id=run_id,
        owner_id="customer-a",
        account_id="acct-1",
    )
    audit_service.append_event(
        "backtest_completed",
        {"tool": "run_backtest", "status": "completed", "request": {"strategy": "ma_cross", "initial_capital": 100000}},
        audit_run_id=run_id,
        owner_id="customer-a",
        account_id="acct-1",
    )
    audit_service.append_event(
        "run_finished",
        {"tool": "run_backtest", "status": "completed"},
        audit_run_id=run_id,
        owner_id="customer-a",
        account_id="acct-1",
    )

    verified = audit_service.verify_chain("customer-a", "acct-1")
    report = audit_service.get_report(run_id, owner_id="customer-a", account_id="acct-1")
    exported = audit_service.export_report(run_id, owner_id="customer-a", account_id="acct-1")

    assert verified["valid"] is True
    assert report is not None
    assert report["summary"]["status"] == "completed"
    rendered = json.dumps(report, ensure_ascii=False)
    assert "never-export" not in rendered
    assert "***REDACTED***" in rendered
    assert report["evidence"]["data_sources"]
    assert report["evidence"]["backtest_assumptions"]
    with zipfile.ZipFile(exported["path"]) as archive:
        assert set(archive.namelist()) == {"report.json", "report.md", "events.jsonl", "data-manifest.json", "checksums.sha256"}
        assert "report.json" in archive.read("checksums.sha256").decode("utf-8")


def test_audit_chain_detects_tampering(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    started = audit_service.begin_run(owner_id="customer-a", account_id="acct-1")
    path = tmp_path / "data" / "audit" / "customer-a" / "acct-1" / "events.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["payload"]["context"] = {"changed": True}
    path.write_text(json.dumps(tampered, ensure_ascii=False) + "\n", encoding="utf-8")

    outcome = audit_service.verify_chain("customer-a", "acct-1")
    assert started["audit_run_id"]
    assert outcome["valid"] is False
    assert outcome["invalid_events"]


def test_owner_scope_lists_all_accounts(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    first = audit_service.begin_run(owner_id="customer-a", account_id="acct-1")
    second = audit_service.begin_run(owner_id="customer-a", account_id="acct-2")

    runs = audit_service.list_runs(owner_id="customer-a")
    assert {run["audit_run_id"] for run in runs} == {first["audit_run_id"], second["audit_run_id"]}
    assert audit_service.verify_chain(owner_id="customer-a")["valid"] is True


def test_audit_chain_detects_tail_truncation_after_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    audit_service.append_event("first", {"value": 1}, owner_id="customer-a", account_id="acct-1")
    audit_service.append_event("second", {"value": 2}, owner_id="customer-a", account_id="acct-1")
    path = tmp_path / "data" / "audit" / "customer-a" / "acct-1" / "events.jsonl"
    checkpoint = path.with_name(path.name + ".head.json")
    assert checkpoint.exists()

    path.write_text(path.read_text(encoding="utf-8").splitlines()[0] + "\n", encoding="utf-8")
    outcome = audit_service.verify_chain("customer-a", "acct-1")

    assert outcome["valid"] is False
    assert any(item["reason"] == "checkpoint_event_count_mismatch" for item in outcome["invalid_events"])


def test_audit_verifier_detects_deleted_log_with_remaining_checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    audit_service.append_event("first", {"value": 1}, owner_id="customer-a", account_id="acct-1")
    path = tmp_path / "data" / "audit" / "customer-a" / "acct-1" / "events.jsonl"
    path.unlink()

    outcome = audit_service.verify_chain("customer-a", "acct-1")

    assert outcome["valid"] is False
    assert any(item["reason"] == "checkpoint_log_missing" for item in outcome["invalid_events"])


def test_audit_verifier_handles_non_object_json_and_incomplete_line(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    path = tmp_path / "data" / "audit" / "customer-a" / "acct-1" / "events.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("[]\n{\"event_id\":\"broken\"}", encoding="utf-8")

    outcome = audit_service.verify_chain("customer-a", "acct-1")

    assert outcome["valid"] is False
    reasons = {item["reason"] for item in outcome["invalid_events"]}
    assert "event_not_object" in reasons
    assert "incomplete_final_line" in reasons


def test_legacy_audit_log_remains_readable_and_can_be_extended(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    path = tmp_path / "data" / "audit" / "customer-a" / "acct-1" / "events.jsonl"
    path.parent.mkdir(parents=True)
    legacy_event = {
        "event_id": "legacy-event",
        "audit_run_id": "legacy-run",
        "event_type": "legacy",
        "recorded_at": "2025-01-01T00:00:00Z",
        "owner_id": "customer-a",
        "account_id": "acct-1",
        "payload": {},
        "previous_hash": "",
    }
    legacy_event["event_hash"] = audit_service.hashlib.sha256(
        audit_service._canonical_json(legacy_event).encode("utf-8")
    ).hexdigest()
    path.write_text(audit_service._canonical_json(legacy_event) + "\n", encoding="utf-8")

    assert audit_service.verify_chain("customer-a", "acct-1")["valid"] is True
    assert audit_service.verify_chain("customer-a", "acct-1")["checkpointed"] is False
    audit_service.append_event("after_migration", {}, owner_id="customer-a", account_id="acct-1")
    assert audit_service.verify_chain("customer-a", "acct-1")["valid"] is True
    assert audit_service.verify_chain("customer-a", "acct-1")["checkpointed"] is True


def test_multiprocess_audit_appends_preserve_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("MULTITRADING_ROOT", str(tmp_path))
    context = multiprocessing.get_context("spawn")
    workers = 4
    each = 12
    with context.Pool(workers) as pool:
        results = [pool.apply_async(_append_audit_events, (str(tmp_path), worker, each)) for worker in range(workers)]
        for result in results:
            result.get(timeout=60)

    outcome = audit_service.verify_chain("customer-a", "acct-1")
    assert outcome["valid"] is True
    assert outcome["events_checked"] == workers * each
