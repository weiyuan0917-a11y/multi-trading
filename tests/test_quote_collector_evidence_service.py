from api.services.quote_collector_evidence_service import append_quote_collector_evidence
from api.services.strategy_version_service import create_strategy_version, load_strategy_workspace_records


def test_collector_quality_snapshot_is_bound_to_latest_strategy_version(tmp_path):
    version = create_strategy_version(
        owner_id="alice",
        instance="0dte",
        plan_id="plan-collector",
        config={"symbol": "QQQ.US", "strategy_variant": "gamma_pro"},
        origin="test",
        source_ref="test",
        operation="draft_submit",
        idempotency_key="version-1",
        root=tmp_path,
    )
    metrics = {
        "runtime": {"worker_running": True, "runtime": {"updated_at": "2026-10-16T10:00:00Z", "collection_cycle_id": "cycle-1"}},
        "store": {"latest_minute_et": "2026-10-16 06:00", "snapshots": 12, "minute_bars": 24, "symbols": 4},
        "quality_by_expiry": {"QQQ.US:2026-10-16": {"status": "ready", "latest_age_seconds": 20}},
        "collector_alerts": [],
    }
    first = append_quote_collector_evidence(owner_id="alice", instance="0dte", metrics=metrics, root=tmp_path)
    second = append_quote_collector_evidence(owner_id="alice", instance="0dte", metrics=metrics, root=tmp_path)
    assert first["version_id"] == version["version_id"]
    assert first["evidence"]["evidence_id"] == second["evidence"]["evidence_id"]
    assert first["evidence"]["kind"] == "market_data_quality"
    assert first["evidence"]["result"]["passed"] is True
    assert len(load_strategy_workspace_records(owner_id="alice", instance="0dte", root=tmp_path)["evidence"]) == 1
