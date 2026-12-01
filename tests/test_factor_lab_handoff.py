from __future__ import annotations

import tempfile
from datetime import datetime, timezone

import pytest

from api.factor_lab_handoff import (
    FactorLabHandoffError,
    FactorLabPaperHandoffStore,
    build_paper_handoff,
)


ARTIFACT_HASH = "a" * 64


def _snapshot() -> dict:
    targets = [
        {
            "symbol": "AAPL.US",
            "rank": 1,
            "score": 0.9,
            "target_weight": 0.5,
            "reference_price": 200.0,
            "target_notional": 50000.0,
            "target_quantity": 250,
        },
        {
            "symbol": "MSFT.US",
            "rank": 2,
            "score": 0.8,
            "target_weight": 0.5,
            "reference_price": 400.0,
            "target_notional": 50000.0,
            "target_quantity": 125,
        },
    ]
    signals = [
        {
            **target,
            "signal_id": f"FL-TEST-{index}",
            "idempotency_key": f"factor-lab-test-{index}",
            "status": "shadow",
            "action": "target_position",
        }
        for index, target in enumerate(targets, start=1)
    ]
    return {
        "ok": True,
        "snapshot_id": "fl-test-snapshot",
        "artifact_hash": ARTIFACT_HASH,
        "generated_at": "2026-09-13T00:00:00+00:00",
        "market": "us",
        "config": {"top_k": 2},
        "approval": {"status": "shadow_only", "approved": False, "execution_allowed": False},
        "selected_factors": [{"id": "momentum_20", "weight": 1.0}],
        "portfolio_backtest": {
            "ok": True,
            "metrics": {"trading_days": 180, "sharpe_ratio": 1.2, "max_drawdown_pct": 12.0},
        },
        "shadow_plan": {
            "status": "shadow_only",
            "execution_allowed": False,
            "as_of": "2026-09-11",
            "data_check": {"version": "closed_cross_section_v1", "status": "ready", "as_of": "2026-09-11",
                           "requested_top_k": 2, "available_count": 2, "universe_count": 2,
                           "missing_symbols": [], "invalid_factor_symbols": []},
            "rebalance_id": "shadow-2026-09-11-test",
            "target_positions": targets,
            "signals": signals,
        },
    }


def _request() -> dict:
    return {
        "market": "us",
        "snapshot_id": "fl-test-snapshot",
        "artifact_hash": ARTIFACT_HASH,
        "confirmation": "PUBLISH_PAPER_ONLY",
        "max_snapshot_age_days": 7,
        "min_test_days": 60,
        "min_sharpe_ratio": 0.0,
        "max_drawdown_pct": 30.0,
    }


def test_build_paper_handoff_is_non_executable_and_worker_scoped() -> None:
    handoff = build_paper_handoff(
        _snapshot(),
        _request(),
        now=datetime(2026, 9, 13, 1, 0, tzinfo=timezone.utc),
    )

    assert handoff["mode"] == "paper"
    assert handoff["status"] == "queued"
    assert handoff["dry_run_required"] is True
    assert handoff["execution_allowed"] is False
    assert handoff["live_execution_allowed"] is False
    assert handoff["worker_contract"]["real_order_submission_forbidden"] is True
    assert {row["action"] for row in handoff["signals"]} == {"reconcile_target_position"}
    assert {row["status"] for row in handoff["signals"]} == {"paper_queued"}


def test_paper_default_test_gate_supports_default_split_length() -> None:
    snapshot = _snapshot()
    snapshot["portfolio_backtest"]["metrics"]["trading_days"] = 49
    request = _request()
    request.pop("min_test_days")
    request["min_sharpe_ratio"] = -2.0
    handoff = build_paper_handoff(
        snapshot,
        request,
        now=datetime(2026, 9, 13, 1, 0, tzinfo=timezone.utc),
    )
    assert handoff["gates"]["trading_days"] == 49
    assert handoff["gates"]["min_test_days"] == 40


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("confirmation", "APPROVE_LIVE", "paper_confirmation_required"),
        ("artifact_hash", "b" * 64, "artifact_hash_mismatch"),
        ("min_test_days", 200, "test_period_too_short"),
        ("min_sharpe_ratio", 2.0, "sharpe_below_paper_gate"),
        ("max_drawdown_pct", 5.0, "drawdown_above_paper_gate"),
    ],
)
def test_paper_handoff_rejects_failed_gate(field: str, value: object, message: str) -> None:
    request = _request()
    request[field] = value
    with pytest.raises(FactorLabHandoffError, match=message):
        build_paper_handoff(
            _snapshot(),
            request,
            now=datetime(2026, 9, 13, 1, 0, tzinfo=timezone.utc),
        )


def test_paper_handoff_rejects_executable_source_snapshot() -> None:
    snapshot = _snapshot()
    snapshot["approval"]["execution_allowed"] = True
    with pytest.raises(FactorLabHandoffError, match="source_snapshot_must_be_non_executable"):
        build_paper_handoff(
            snapshot,
            _request(),
            now=datetime(2026, 9, 13, 1, 0, tzinfo=timezone.utc),
        )


def test_paper_handoff_rejects_snapshot_with_unmet_research_requirement() -> None:
    snapshot = _snapshot()
    snapshot["feasibility"] = {
        "research_requirement_status": "blocked",
        "research_requirement_reason": "explicit_price_volume_proxy_confirmation_required",
    }
    with pytest.raises(FactorLabHandoffError, match="research_requirements_not_met"):
        build_paper_handoff(
            snapshot,
            _request(),
            now=datetime(2026, 9, 13, 1, 0, tzinfo=timezone.utc),
        )


def test_paper_handoff_store_is_idempotent() -> None:
    snapshot = _snapshot()
    snapshot["generated_at"] = datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory() as temp_dir:
        store = FactorLabPaperHandoffStore(temp_dir)
        first = store.publish(snapshot, _request())
        second = store.publish(snapshot, _request())

        assert first["duplicate"] is False
        assert second["duplicate"] is True
        assert first["handoff"]["handoff_id"] == second["handoff"]["handoff_id"]
        assert [row["handoff_id"] for row in store.list()] == [first["handoff"]["handoff_id"]]
