from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from api.services.qqq_0dte_opportunity_walk_forward import (
    OpportunityWalkForwardError,
    build_opportunity_walk_forward,
)


SESSIONS = [
    "2026-09-01",
    "2026-09-02",
    "2026-09-03",
    "2026-09-04",
    "2026-09-08",
    "2026-09-09",
    "2026-09-10",
    "2026-09-11",
]


def _write_report(root: Path, day: str, links: list[dict]) -> None:
    digest = hashlib.sha256((day + json.dumps(links, sort_keys=True)).encode("utf-8")).hexdigest()
    folder = root / "data" / "qqq_0dte" / "daily_research" / "alice" / day
    folder.mkdir(parents=True, exist_ok=True)
    report = {
        "schema_version": "qqq_daily_research.v3",
        "owner_id": "alice",
        "session_date": day,
        "content_hash": digest,
        "revision": 1,
        "opportunity_links": {"items": links},
    }
    (folder / f"{digest}.json").write_text(json.dumps(report), encoding="utf-8")
    (folder / "latest.json").write_text(
        json.dumps({"session_date": day, "content_hash": digest, "revision": 1, "summary": {}}),
        encoding="utf-8",
    )


def _link(
    day: str,
    opportunity_id: str,
    pnl: float | None,
    *,
    variant: str = "gamma_pro",
    fee_status: str = "known",
    exact: bool = True,
    rejections: list[str] | None = None,
    extra_parameters: dict | None = None,
) -> dict:
    decision = {
        "event_id": f"decision-{opportunity_id}",
        "event_type": "strategy_decision",
        "known_at": day + "T14:00:00+00:00",
        "strategy_variant": variant,
        "strategy_parameters": {
            "gamma_pro_take_profit_return": 0.6,
            "gamma_pro_hard_stop_loss_pct": 0.3,
            "api_key": "never-a-feature",
            **(extra_parameters or {}),
        },
        "entry_conditions": {"spread_ok": True, "quote_fresh": True, "token": "never-a-feature"},
        "rejection_reasons": rejections or [],
    }
    if pnl is None:
        return {
            "opportunity_id": opportunity_id,
            "strategy_variant": variant,
            "decisions": [decision],
            "shadow_events": [],
            "execution_fills": [],
            "round_trips": [],
        }
    entry_fill_id, exit_fill_id = f"{opportunity_id}-entry", f"{opportunity_id}-exit"
    trip = {
        "round_trip_id": f"trip-{opportunity_id}",
        "opportunity_id": opportunity_id if exact else None,
        "opportunity_ids": [opportunity_id] if exact else [opportunity_id, "opp-other"],
        "opportunity_linkage_status": "exact_opportunity_id" if exact else "multiple_linked_opportunities",
        "matching_method": "same_account_contract_fifo",
        "fee_status": fee_status,
        "net_pnl_usd": pnl if fee_status == "known" else None,
        "entry_fill_id": entry_fill_id,
        "exit_fill_id": exit_fill_id,
    }
    return {
        "opportunity_id": opportunity_id,
        "strategy_variant": variant,
        "decisions": [decision],
        "shadow_events": [],
        "execution_fills": [
            {"fill_id": entry_fill_id, "fill_status": "confirmed"},
            {"fill_id": exit_fill_id, "fill_status": "confirmed"},
        ],
        "round_trips": [trip],
    }


def test_walk_forward_selects_from_prior_training_dates_only(tmp_path):
    pnls = [10, -5, 20, 5, -2, 6, 8, -1]
    for index, (day, pnl) in enumerate(zip(SESSIONS, pnls, strict=True)):
        variant = "future_only" if index >= 6 else "gamma_pro"
        _write_report(tmp_path, day, [_link(day, f"opp-{index}", pnl, variant=variant)])

    result = build_opportunity_walk_forward(
        "alice", root=tmp_path, train_sessions=3, test_sessions=2, min_samples=2
    )

    assert result["research_only"] is True
    assert result["history"]["status"] == "ready"
    assert len(result["windows"]) == 2
    first = result["windows"][0]
    assert first["training"]["session_dates"] == SESSIONS[:3]
    assert first["test"]["session_dates"] == SESSIONS[3:5]
    assert first["data_cutoff_session_date"] == SESSIONS[2]
    gamma = next(item for item in first["candidates"] if item["group"] == {"kind": "strategy_variant", "field": "strategy_variant", "value": "gamma_pro"})
    assert gamma["training"]["sample_count"] == 3
    assert gamma["training"]["net_pnl_usd"] == 25
    assert gamma["test"]["sample_count"] == 2
    assert gamma["test"]["net_pnl_usd"] == 3
    assert all(item["group"]["value"] != "future_only" for item in first["candidates"])
    assert all(item["selection"]["selected_from"] == "training_window_only" for item in first["candidates"])


def test_walk_forward_counts_rejections_and_refuses_unknown_or_ambiguous_labels(tmp_path):
    for index, day in enumerate(SESSIONS[:5]):
        if index == 0:
            link = _link(day, "opp-fee-missing", 4, fee_status="missing", rejections=["quote_stale"])
        elif index == 1:
            link = _link(day, "opp-ambiguous", 4, exact=False, rejections=["quote_stale"])
        else:
            link = _link(day, f"opp-open-{index}", None, rejections=["spread_too_wide"])
        _write_report(tmp_path, day, [link])

    result = build_opportunity_walk_forward(
        "alice", root=tmp_path, train_sessions=3, test_sessions=2, min_samples=1
    )

    assert result["history"]["status"] == "no_confirmed_labelled_round_trips"
    assert result["coverage"]["labelled_opportunity_count"] == 0
    assert result["coverage"]["unlabelled_counts_by_reason"] == {
        "ambiguous_round_trip_attribution": 1,
        "no_confirmed_round_trip": 3,
        "round_trip_net_pnl_unknown": 1,
    }
    assert result["coverage"]["rejection_reason_counts"] == {"quote_stale": 2, "spread_too_wide": 3}
    assert result["windows"][0]["candidates"] == []


def test_walk_forward_reads_archives_only_and_uses_a_safe_feature_subset(tmp_path):
    for index, day in enumerate(SESSIONS[:5]):
        _write_report(
            tmp_path,
            day,
            [_link(day, f"opp-{index}", float(index + 1), extra_parameters={"option_flow_db_path": "private.db"})],
        )
    config = tmp_path / "data" / "owners" / "alice" / "qqq_0dte" / "live_worker_config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('{"strategy_config":{"secret":"must-not-read-or-write"}}', encoding="utf-8")
    before = config.read_bytes()

    result = build_opportunity_walk_forward(
        "alice", root=tmp_path, end_date=SESSIONS[4], train_sessions=3, test_sessions=2, min_samples=2
    )

    assert config.read_bytes() == before
    assert result["source"]["archive_session_count"] == 5
    rendered = json.dumps(result)
    assert "must-not-read-or-write" not in rendered
    assert "never-a-feature" not in rendered
    assert "private.db" not in rendered
    parameters = [item for item in result["windows"][0]["candidates"] if item["group"]["kind"] == "strategy_parameter"]
    assert {item["group"]["field"] for item in parameters} == {
        "gamma_pro_hard_stop_loss_pct",
        "gamma_pro_take_profit_return",
    }
    assert result["safety"]["strategy_config_written"] is False
    assert result["safety"]["worker_or_broker_called"] is False


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"owner_id": "bad owner"}, "invalid_owner_id"),
        ({"owner_id": "alice", "end_date": "2026/09/01"}, "invalid_end_date"),
        ({"owner_id": "alice", "train_sessions": 0}, "invalid_train_sessions"),
        ({"owner_id": "alice", "test_sessions": True}, "invalid_test_sessions"),
        ({"owner_id": "alice", "min_samples": "2.5"}, "invalid_min_samples"),
    ],
)
def test_walk_forward_validates_request_values(tmp_path, kwargs, error):
    with pytest.raises(OpportunityWalkForwardError, match=error):
        build_opportunity_walk_forward(root=tmp_path, **kwargs)
