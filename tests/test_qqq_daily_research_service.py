from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api.services import qqq_daily_research_service as svc
from api.services.qqq_0dte_opportunity_events import make_event_id, make_market_snapshot_id

DAY = "2026-09-17"
NOW = datetime(2026, 9, 18, 1, tzinfo=timezone.utc)
SYMBOL = "QQQ260917C717000.US"


def write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def scoped(root: Path) -> Path:
    return root / "data" / "owners" / "alice" / "qqq_0dte"


def worker_instance(root: Path, name: str, worker_type: str, owner: str = "alice") -> Path:
    path = root / "data" / "owners" / owner / "worker_instances" / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "instance.json").write_text(json.dumps({"worker_type": worker_type, "owner_id": owner}), encoding="utf-8")
    return path


def fill(order: str, side: str, when: str, price: float, **extra) -> dict:
    return {"at": when, "order_id": order, "symbol": SYMBOL, "side": side, "contracts": 1, "price": price, "order_status": "Filled", "source": "order_reconciliation", "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge", "strategy_variant": "gamma_pro", **extra}


@pytest.fixture(autouse=True)
def market(monkeypatch):
    # The market sampler has its own price/time-boundary tests.
    import sys
    import types
    fake = types.ModuleType("api.services.qqq_daily_research_market")
    fake.build_market_research = lambda root, day: {"market": {"symbol": "QQQ", "session_date": day}, "feature_snapshots": [], "opportunities": [], "data_quality": {"status": "missing", "reasons": ["quotes_missing"], "quote_minutes": 0}, "sources": [], "methodology": {"version": "test"}}
    monkeypatch.setitem(sys.modules, fake.__name__, fake)


def archive(root: Path, **kwargs) -> dict:
    return svc.archive_daily_research(DAY, owner_id="alice", root=root, now=NOW, **kwargs)


def test_empty_day_is_archived_without_implying_confirmed_no_trade(tmp_path):
    result = archive(tmp_path)
    assert result["created"]
    report = result["report"]
    assert report["decisions"]["status"] == "missing_history"
    assert report["executions"]["status"] == "no_observed_fills"
    assert report["summary"]["gross_pnl_usd"] is None
    assert report["summary"]["net_pnl_usd"] is None
    assert report["provenance"]["current_config_used"] is False
    assert svc.get_daily_research(DAY, owner_id="alice", root=tmp_path)["report"] == report
    assert svc.list_daily_research(owner_id="alice", root=tmp_path)["items"][0]["summary"] == report["summary"]
    assert svc.list_daily_research(owner_id="bob", root=tmp_path)["items"] == []


def test_owner_filter_archive_tail_dedup_and_new_york_date(tmp_path):
    event = {"decision_id": "same-id", "at": "2026-09-18T00:10:00Z", "action": {"action": "skip_entry", "reason": "spread_too_wide"}, "strategy_release_config_hash": "historical-v1", "api_key": "NEVER COPY"}
    write(scoped(tmp_path) / "decision_archive" / (DAY + ".jsonl"), [event, {**event, "owner_id": "bob", "decision_id": "bob"}])
    write(scoped(tmp_path) / "live_worker_decision_tail.jsonl", [event, {**event, "decision_id": "new-day", "at": "2026-09-18T04:10:00Z"}])
    write(tmp_path / "data/qqq_0dte/live_worker_decision_tail.jsonl", [event, {**event, "owner_id": "bob"}])
    report = archive(tmp_path)["report"]
    assert report["summary"]["decision_count"] == 1
    assert report["decisions"]["counts_by_reason"] == {"spread_too_wide": 1}
    assert len(report["decisions"]["events"][0]["source_refs"]) == 2
    assert report["provenance"]["config_versions"] == [{"strategy_release_config_hash": "historical-v1"}]
    assert "NEVER COPY" not in json.dumps(report)


def test_current_config_not_read_or_written_and_no_trading_imports(tmp_path, monkeypatch):
    config = scoped(tmp_path) / "live_worker_config.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"strategy_config":{"secret":"private"},"strategy_release":{"config_hash":"current"}}')
    before = config.read_bytes()
    import builtins
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        assert "live_worker" not in name and "broker" not in name
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded)
    report = archive(tmp_path)["report"]
    assert config.read_bytes() == before
    assert report["provenance"]["config_versions"] == []
    assert "private" not in json.dumps(report)


def test_confirmed_fills_dedup_cumulative_orders_fees_missing(tmp_path):
    buy = fill("buy", "buy", "2026-09-17T14:14:00Z", 0.95)
    sell = fill("sell", "sell", "2026-09-17T14:28:00Z", 1.11)
    submitted = {**buy, "order_id": "submitted", "order_status": "New"}
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", [buy, buy, {**buy, "at": "2026-09-17T14:15:00Z"}, sell, submitted, {**buy, "order_id": "dry", "dry_run": True}])
    report = archive(tmp_path)["report"]
    assert report["summary"]["fill_count"] == 2
    assert report["summary"]["closed_trade_count"] == 1
    assert report["summary"]["gross_pnl_usd"] == 16
    assert report["summary"]["net_pnl_usd"] is None
    assert len(report["executions"]["unconfirmed"]) == 1
    assert len(report["executions"]["simulated"]) == 1
    assert report["executions"]["daily_pnl_complete"] is False


def test_fees_zero_are_known_accounts_not_merged_and_attribution_not_guessed(tmp_path):
    rows = [fill("buy", "buy", "2026-09-17T14:00:00Z", 1, fee=0), fill("sell-b", "sell", "2026-09-17T14:05:00Z", 2, fee=0, account_id="account-b"), fill("sell-a", "sell", "2026-09-17T14:10:00Z", 1.5, fee=1, strategy_variant="reaction_zone_pro")]
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", rows)
    report = archive(tmp_path)["report"]
    assert report["summary"]["net_pnl_usd"] == 49
    assert len(report["executions"]["unmatched"]) == 1
    assert report["executions"]["round_trips"][0]["strategy_variant"] is None


def test_instances_restrict_worker_type_and_owner(tmp_path):
    base = tmp_path / "data/owners/alice/worker_instances"
    for name, worker, owner in (("one", "qqq_0dte", "alice"), ("wrong-type", "qqq_1dte", "alice"), ("wrong-owner", "qqq_0dte", "bob")):
        (base / name).mkdir(parents=True)
        (base / name / "instance.json").write_text(json.dumps({"worker_type": worker, "owner_id": owner}))
        write(base / name / "decision_tail.jsonl", [{"at": "2026-09-17T14:00:00Z", "action": {"action": "error", "reason": name}}])
    report = archive(tmp_path)["report"]
    assert report["decisions"]["counts_by_reason"] == {"one": 1}


def test_dte_execution_funnel_groups_intent_gate_order_and_fill_without_mixing_main_report(tmp_path):
    zero = worker_instance(tmp_path, "zero", "qqq_0dte")
    one = worker_instance(tmp_path, "one", "qqq_1dte")
    write(scoped(tmp_path) / "live_worker_decision_tail.jsonl", [{"at": "2026-09-17T14:00:00Z", "owner_id": "alice", "action": {"action": "no_trade", "reason": "main_only"}}])

    zero_intent = {
        "event_id": "zero-intent", "event_type": "strategy_decision", "session_date": DAY,
        "at": "2026-09-17T14:01:00Z", "owner_id": "alice", "opportunity_id": "zero-opp",
        "intents": [{"right": "C", "entry": True}], "entry_allowed": True,
        "recording_only": True, "orders_sent": False, "rejection_reasons": ["no_volume_spike"],
        "api_key": "never-archive",
    }
    zero_gate = {
        "decision_id": "zero-gate", "event_type": "strategy_decision", "at": "2026-09-17T14:01:01Z",
        "owner_id": "alice", "opportunity_id": "zero-opp",
        "action": {"action": "entry_unconfirmed", "detail": {"step": "entry_market_data_gate", "error": "entry_market_data_unavailable", "entry_market_data_gate": {"blocks": ["quote_data_quality_degraded"], "quality": {"reasons": ["stale_provider_quotes"]}}}},
    }
    zero_no_trade = {
        "decision_id": "zero-no-trade", "event_type": "strategy_decision", "at": "2026-09-17T14:01:02Z",
        "owner_id": "alice", "opportunity_id": "zero-opp", "rejection_reasons": ["skip_not_rth"],
        "action": {"action": "no_trade", "reason": "multi_strategy_no_entry"},
    }
    write(zero / "opportunity_events" / f"{DAY}.jsonl", [zero_intent])
    write(zero / "decision_archive" / f"{DAY}.jsonl", [zero_gate, zero_no_trade])

    one_intent = {
        "event_id": "one-intent", "event_type": "strategy_decision", "session_date": DAY,
        "at": "2026-09-17T14:02:00Z", "owner_id": "alice", "opportunity_id": "one-opp",
        "intents": [{"right": "P", "entry": True}], "entry_allowed": True,
        "recording_only": False, "orders_sent": True, "order_ids": ["one-order"],
    }
    one_entry = {
        "decision_id": "one-entry", "event_type": "strategy_decision", "at": "2026-09-17T14:02:01Z",
        "owner_id": "alice", "opportunity_id": "one-opp",
        "action": {"action": "entry_submitted", "detail": {"order": {"order_id": "one-order"}}},
    }
    write(one / "opportunity_events" / f"{DAY}.jsonl", [one_intent])
    write(one / "decision_archive" / f"{DAY}.jsonl", [one_entry])
    write(one / "order_lifecycle.jsonl", [{"event_id": "submit-one", "event": "entry_submitted", "at": "2026-09-17T14:02:02Z", "owner_id": "alice", "order_id": "one-order"}])
    write(one / "execution_ledger.jsonl", [{"fill_id": "fill-one", "execution_id": "exec-one", "order_id": "one-order", "at": "2026-09-17T14:03:00Z", "owner_id": "alice", "symbol": "QQQ260918P717000.US", "side": "buy", "contracts": 1, "price": 1.25, "order_status": "Filled"}])

    report = archive(tmp_path)["report"]
    groups = {group["dte"]: group for group in report["dte_execution_funnel"]["groups"]}
    zero_funnel = groups[0]["funnel"]
    one_funnel = groups[1]["funnel"]
    assert zero_funnel["candidate_evaluation_count"] == 1
    assert zero_funnel["candidate_intent_count"] == 1
    assert zero_funnel["entry_market_data_gate_blocked_count"] == 1
    assert zero_funnel["submitted_order_id_count"] == 0
    assert zero_funnel["confirmed_fill_count"] == 0
    assert groups[0]["reasons"]["entry_gate_quality_reason_counts"] == {"stale_provider_quotes": 1}
    assert groups[0]["reasons"]["no_trade_reason_counts"] == {"skip_not_rth": 1}
    assert one_funnel["candidate_intent_count"] == 1
    assert one_funnel["submitted_order_id_count"] == 1
    assert one_funnel["confirmed_fill_count"] == 1
    assert report["summary"]["decision_count"] == 4
    assert all("one-entry" not in json.dumps(event) for event in report["decisions"]["events"])
    assert "never-archive" not in json.dumps(report)


def test_dte_execution_funnel_distinguishes_missing_history_from_zero(tmp_path):
    worker_instance(tmp_path, "zero-no-history", "qqq_0dte")
    report = archive(tmp_path)["report"]
    groups = {group["dte"]: group for group in report["dte_execution_funnel"]["groups"]}
    assert groups[0]["status"] == "missing_history"
    assert groups[0]["funnel"]["candidate_intent_count"] is None
    assert groups[1]["status"] == "not_configured"
    assert groups[1]["funnel"]["confirmed_fill_count"] is None


@pytest.mark.parametrize("dte", [0, 1])
def test_legacy_shadow_tail_and_opportunity_archive_are_one_event_per_account(tmp_path, dte):
    instance = worker_instance(tmp_path, "shadow", f"qqq_{dte}dte")
    tail = {
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-shadow", "event_type": "shadow_entry", "event_stage": "outcome",
        "at": "2026-09-17T14:00:00Z", "session_date": DAY, "symbol": "QQQ.US",
    }
    canonical_id = make_event_id(opportunity_id="opp-shadow", event_type="shadow_entry", event_stage="outcome")
    event = {**tail, "event_id": canonical_id}
    write(instance / "opportunity_events" / f"{DAY}.jsonl", [event, {**event, "account_id": "account-b"}])
    write(instance / "shadow_observation_tail.jsonl", [tail])
    report = archive(tmp_path)["report"]
    group = next(g for g in report["dte_execution_funnel"]["groups"] if g["dte"] == dte)
    assert group["funnel"]["shadow_entry_count"] == 2
    assert group["source_summary"]["duplicate_shadow_event_count"] == 1
    assert report["summary"]["execution_scope"] == "qqq_0dte_only"
    if dte == 0:
        assert report["summary"]["shadow_event_count"] == 2
        linked = [s for link in report["opportunity_links"]["items"] for s in link["shadow_events"]]
        assert len(next(s for s in linked if s["account_id"] == "account-a")["source_refs"]) == 2
    else:
        assert report["summary"]["shadow_event_count"] == 0
        assert any("1DTE" in text and "未合并" in text for text in report["observations"])


def test_refresh_preserves_versions_and_unchanged_inputs_are_idempotent(tmp_path):
    one = archive(tmp_path)
    assert archive(tmp_path)["report"] == one["report"]
    assert archive(tmp_path, refresh=True)["created"] is False
    write(scoped(tmp_path) / "live_worker_decision_tail.jsonl", [{"at": "2026-09-17T14:00:00Z", "action": {"action": "no_trade"}}])
    assert archive(tmp_path)["report"] == one["report"]
    two = archive(tmp_path, refresh=True)
    assert two["report"]["revision"] == 2
    folder = tmp_path / "data/qqq_0dte/daily_research/alice" / DAY
    assert json.loads((folder / (one["report"]["content_hash"] + ".json")).read_text(encoding="utf-8")) == one["report"]
    assert svc.get_daily_research(DAY, owner_id="alice", root=tmp_path)["report"] == two["report"]
    assert svc.get_daily_research(DAY, owner_id="alice", root=tmp_path, revision=1)["report"] == one["report"]
    assert svc.get_daily_research(DAY, owner_id="alice", root=tmp_path, revision=9)["report"] is None


def test_decision_reconciled_fills_are_recovered_without_double_counting_ledger(tmp_path):
    buy = fill("buy", "buy", "2026-09-17T14:00:00Z", 1, fee=0.5)
    sell = fill("sell", "sell", "2026-09-17T14:10:00Z", 1.2, fee=0.5)
    decision = {"at": "2026-09-17T14:10:00Z", "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge", "action": {"action": "exit", "detail": {"order": {"reconciled_ledger_rows": [sell]}}}}
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", [buy, sell])
    write(scoped(tmp_path) / "live_worker_decision_tail.jsonl", [decision])
    report = archive(tmp_path)["report"]
    assert report["summary"]["fill_count"] == 2
    assert report["summary"]["net_pnl_usd"] == 19


def test_lifecycle_manual_review_nested_fill_is_counted_in_dte_funnel(tmp_path):
    one = worker_instance(tmp_path, "one", "qqq_1dte")
    nested_fill = {
        "at": "2026-09-17T14:03:00Z",
        "order_id": "one-call",
        "symbol": "QQQ260918C717000.US",
        "side": "buy",
        "filled_quantity": 1,
        "avg_fill_price": 2.96,
        "order_status": "Filled",
        "source": "order_reconciliation",
    }
    lifecycle = {
        "event": "entry_reconciliation",
        "event_id": "reconcile-one",
        "at": "2026-09-17T14:03:01Z",
        "owner_id": "alice",
        "account_id": "account-a",
        "broker_provider": "longbridge",
        "detail": {
            "all_expected_filled": False,
            "reconciliation": {"filled_ledger_rows": [nested_fill]},
        },
    }
    write(one / "order_lifecycle.jsonl", [lifecycle])
    report = archive(tmp_path)["report"]
    group = next(item for item in report["dte_execution_funnel"]["groups"] if item["dte"] == 1)
    assert group["funnel"]["confirmed_fill_count"] == 1
    assert group["funnel"]["partial_entry_reconciliation_count"] == 1
    assert group["source_summary"]["nested_fill_row_count"] == 1


def test_opportunity_events_link_decision_shadow_market_and_exact_order_fills(tmp_path, monkeypatch):
    import sys

    sample = {"sample_id": "sample-qqq-1", "known_at": "2026-09-17T14:00:00Z", "right": "C", "option_symbol": SYMBOL}
    sys.modules["api.services.qqq_daily_research_market"].build_market_research = lambda root, day: {
        "market": {"symbol": "QQQ", "session_date": day}, "feature_snapshots": [], "opportunities": [sample],
        "data_quality": {"status": "missing", "reasons": ["quotes_missing"], "quote_minutes": 0}, "sources": [], "methodology": {"version": "test"},
    }
    decision = {
        "event_id": "decision-1", "event_type": "strategy_decision", "at": "2026-09-17T14:00:00Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-v1-1", "opportunity_slot_id": "sample-qqq-1",
        "entry_conditions": {"spread_ok": True, "api_key": "never-archive"},
        "strategy_parameters": {"max_spread_pct": 0.05, "secret": "never-archive"},
        "rejection_reasons": [],
        "action": {"action": "entry_submitted", "detail": {"order": {"order_id": "buy-1"}}},
    }
    shadow = {
        "event_id": "shadow-1", "event_type": "shadow_entry", "at": "2026-09-17T14:00:10Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-v1-1", "opportunity_slot_id": "sample-qqq-1",
        "shadow_metrics": {"entry_price": 1.0, "token": "never-archive"},
    }
    write(scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"), [decision, shadow])
    # The daily file and tail carry the same immutable event ID during normal
    # operation; this must add provenance instead of duplicate a decision.
    write(scoped(tmp_path) / "opportunity_event_tail.jsonl", [decision])
    buy = fill("buy-1", "buy", "2026-09-17T14:01:00Z", 1.0, fee=0)
    sell = fill("sell-1", "sell", "2026-09-17T14:05:00Z", 1.2, fee=0, opportunity_id="opp-v1-1")
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", [buy, sell])

    report = archive(tmp_path)["report"]
    links = report["opportunity_links"]
    assert links["status"] == "observed"
    assert links["coverage"] == "exact_opportunity_id_or_persisted_decision_order_id_only"
    assert len(links["items"]) == 1
    item = links["items"][0]
    assert item["opportunity_id"] == "opp-v1-1"
    assert item["opportunity_slot_id"] == "sample-qqq-1"
    assert item["linkage"]["status"] == "full_path_observed"
    assert item["linkage"]["market_sample_count"] == 1
    assert len(item["decisions"][0]["source_refs"]) == 2
    assert item["decisions"][0]["entry_conditions"] == {"spread_ok": True}
    assert item["decisions"][0]["strategy_parameters"] == {"max_spread_pct": 0.05}
    assert item["shadow_events"][0]["shadow_metrics"] == {"entry_price": 1.0}
    assert [row["opportunity_id_source"] for row in item["execution_fills"]] == ["decision_order_id_exact", "execution_recorded"]
    assert item["round_trips"][0]["opportunity_id"] == "opp-v1-1"
    assert report["summary"]["opportunity_link_count"] == 1
    assert "never-archive" not in json.dumps(report)


def test_exit_order_parent_links_existing_entry_fill_without_time_guess(tmp_path):
    entry = {
        "event_id": "entry-decision", "event_type": "strategy_decision", "at": "2026-09-17T14:00:00Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-entry", "action": {"action": "entry", "detail": {"order": {"order_id": "buy-1"}}},
    }
    exit_decision = {
        "event_id": "exit-decision", "event_type": "strategy_decision", "at": "2026-09-17T14:10:00Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-exit", "parent_opportunity_id": "opp-entry",
        "action": {"action": "exit", "detail": {"order": {"order_id": "sell-1"}}},
    }
    write(scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"), [entry, exit_decision])
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", [
        fill("buy-1", "buy", "2026-09-17T14:01:00Z", 1.0, fee=0, opportunity_id="opp-entry"),
        fill("sell-1", "sell", "2026-09-17T14:11:00Z", 1.2, fee=0, opportunity_id="opp-exit"),
    ])

    report = archive(tmp_path)["report"]
    trip = report["executions"]["round_trips"][0]
    assert trip["opportunity_id"] == "opp-entry"
    assert trip["opportunity_linkage_status"] == "exact_opportunity_id"
    exit_fill = next(row for row in report["executions"]["fills"] if row["side"] == "sell")
    assert exit_fill["entry_opportunity_id"] == "opp-entry"
    assert exit_fill["entry_opportunity_id_source"] == "decision_parent_order_id_exact"


def test_opportunity_linkage_never_uses_time_nearest_execution_matching(tmp_path):
    decision = {
        "event_id": "decision-1", "event_type": "strategy_decision", "at": "2026-09-17T14:00:00Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-v1-1", "action": {"action": "entry_rejected"},
    }
    write(scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"), [decision])
    # This fill is intentionally seconds away from the decision, but does not
    # carry an ID and has no persisted order relation to it.
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", [fill("unrelated-order", "buy", "2026-09-17T14:00:05Z", 1.0, fee=0)])

    report = archive(tmp_path)["report"]
    item = report["opportunity_links"]["items"][0]
    assert item["opportunity_id"] == "opp-v1-1"
    assert item["execution_fills"] == []
    assert report["opportunity_links"]["unlinked_execution_fill_count"] == 1


def test_opportunity_linkage_uses_persisted_parent_id_for_shadow_exit(tmp_path):
    entry = {
        "event_id": "shadow-entry", "event_type": "shadow_entry", "at": "2026-09-17T14:00:00Z",
        "owner_id": "alice", "opportunity_id": "opp-entry", "opportunity_slot_id": "slot-entry",
    }
    exit_event = {
        "event_id": "shadow-exit", "event_type": "shadow_exit", "at": "2026-09-17T14:10:00Z",
        "owner_id": "alice", "opportunity_id": "opp-exit", "parent_opportunity_id": "opp-entry",
        "opportunity_slot_id": "slot-exit",
    }
    write(scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"), [entry, exit_event])

    report = archive(tmp_path)["report"]
    items = report["opportunity_links"]["items"]
    assert len(items) == 1
    assert items[0]["opportunity_id"] == "opp-entry"
    assert items[0]["related_opportunity_ids"] == ["opp-entry", "opp-exit"]
    assert [event["event_type"] for event in items[0]["shadow_events"]] == ["shadow_entry", "shadow_exit"]


def test_market_slot_links_join_actual_shadow_and_exact_fill_without_time_matching(tmp_path):
    actual = {
        "event_id": "actual-decision", "event_type": "strategy_decision", "at": "2026-09-17T14:00:00Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-actual", "market_slot_id": "slot-open",
        "strategy_variant": "gamma_pro",
        "action": {"action": "entry", "detail": {"order": {"order_id": "buy-actual"}}},
    }
    shadow_entry = {
        "event_id": "shadow-entry", "event_type": "shadow_entry", "at": "2026-09-17T14:00:01Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-shadow-open", "market_slot_id": "slot-open",
        "candidate_id": "candidate-shadow",
    }
    shadow_exit = {
        "event_id": "shadow-exit", "event_type": "shadow_exit", "at": "2026-09-17T14:10:00Z",
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "opportunity_id": "opp-shadow-close", "parent_opportunity_id": "opp-shadow-open",
        "market_slot_id": "slot-close", "candidate_id": "candidate-shadow",
    }
    write(scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"), [actual, shadow_entry, shadow_exit])
    # This row has no opportunity or slot ID.  It can only be linked through
    # the persisted decision/order relation, never because its timestamp is near.
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", [fill("buy-actual", "buy", "2026-09-17T14:00:02Z", 1.0, fee=0)])

    report = archive(tmp_path)["report"]
    links = report["market_slot_links"]
    assert links["coverage"] == "persisted_market_slot_id_or_persisted_parent_opportunity_id_or_persisted_decision_order_id_only"
    assert len(links["items"]) == 1
    item = links["items"][0]
    assert item["market_slot_id"] == "slot-open"
    assert item["related_market_slot_ids"] == ["slot-close", "slot-open"]
    assert item["related_opportunity_ids"] == ["opp-actual", "opp-shadow-close", "opp-shadow-open"]
    assert [event["event_type"] for event in item["decisions"]] == ["strategy_decision"]
    assert [event["event_type"] for event in item["shadow_events"]] == ["shadow_entry", "shadow_exit"]
    assert item["execution_fills"][0]["opportunity_id"] == "opp-actual"
    assert item["execution_fills"][0]["opportunity_id_source"] == "decision_order_id_exact"
    assert item["linkage"]["status"] == "full_path_observed"
    assert report["summary"]["market_slot_link_count"] == 1


def test_market_snapshot_id_links_daily_samples_without_time_nearest_matching(tmp_path):
    import sys

    snapshot_id = make_market_snapshot_id(
        session_date=DAY,
        symbol="QQQ.US",
        bar_utc="2026-09-17T14:05:00+00:00",
    )
    matching_sample = {
        "sample_id": "sample-matching-call",
        "market_snapshot_id": snapshot_id,
        "known_at": "2026-09-17T14:05:00Z",
        "right": "C",
        "option_symbol": SYMBOL,
    }
    same_time_unrelated_sample = {
        "sample_id": "sample-unrelated-put",
        "market_snapshot_id": "msnp_unrelated",
        "known_at": "2026-09-17T14:05:00Z",
        "right": "P",
        "option_symbol": SYMBOL,
    }
    sys.modules["api.services.qqq_daily_research_market"].build_market_research = lambda root, day: {
        "market": {"symbol": "QQQ", "session_date": day},
        "feature_snapshots": [],
        "opportunities": [matching_sample, same_time_unrelated_sample],
        "data_quality": {"status": "partial", "reasons": []},
        "sources": [],
        "methodology": {"version": "test"},
    }
    matching_event = {
        "event_id": "decision-matching-snapshot",
        "event_type": "strategy_decision",
        "at": "2026-09-17T14:05:02Z",
        "owner_id": "alice",
        "opportunity_id": "opp-matching-snapshot",
        "market_slot_id": "slot-matching-snapshot",
        "market_snapshot_id": snapshot_id,
    }
    same_time_event_without_id = {
        "event_id": "decision-no-snapshot-id",
        "event_type": "strategy_decision",
        "at": "2026-09-17T14:05:02Z",
        "owner_id": "alice",
        "opportunity_id": "opp-no-snapshot-id",
        "market_slot_id": "slot-no-snapshot-id",
    }
    write(
        scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"),
        [matching_event, same_time_event_without_id],
    )

    links = archive(tmp_path)["report"]["market_slot_links"]["items"]
    by_slot = {item["market_slot_id"]: item for item in links}
    assert [sample["sample_id"] for sample in by_slot["slot-matching-snapshot"]["market_samples"]] == ["sample-matching-call"]
    assert by_slot["slot-no-snapshot-id"]["market_samples"] == []


def test_missing_entry_not_invented_as_short_position(tmp_path):
    rows = [fill("sell", "sell", "2026-09-17T14:00:00Z", 2, fee=0), fill("buy", "buy", "2026-09-17T14:10:00Z", 1, fee=0)]
    write(scoped(tmp_path) / "live_worker_execution_ledger.jsonl", rows)
    report = archive(tmp_path)["report"]
    assert report["summary"]["closed_trade_count"] == 0
    assert report["summary"]["gross_pnl_usd"] is None
    assert len(report["executions"]["unmatched"]) == 2


def test_malformed_and_naive_event_times_are_explicit_quality_gaps(tmp_path):
    path = scoped(tmp_path) / "live_worker_decision_tail.jsonl"
    write(path, [{"at": "2026-09-17T14:00:00", "action": "entry"}])
    with path.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    report = archive(tmp_path)["report"]
    assert report["data_quality"]["event_ingestion"]["malformed_rows"] == 1
    assert report["data_quality"]["event_ingestion"]["unknown_event_time_rows"] == 1
    assert "incomplete_event_sources" in report["data_quality"]["reasons"]


def test_no_trade_log_reason_and_crash_pointer_recovery(tmp_path):
    write(scoped(tmp_path) / "live_worker_decision_tail.jsonl", [{"at": "2026-09-17T14:00:00Z", "action": {"action": "no_trade"}, "logs": [{"message": "no_volume_spike"}]}])
    result = archive(tmp_path)
    assert result["report"]["decisions"]["counts_by_reason"] == {"no_volume_spike": 1}
    directory = tmp_path / "data/qqq_0dte/daily_research/alice" / DAY
    (directory / "latest.json").unlink()
    restored = archive(tmp_path, refresh=True)
    assert restored["created"] is False
    assert svc.get_daily_research(DAY, owner_id="alice", root=tmp_path)["report"] == result["report"]


def test_structured_opportunity_rejections_are_not_aggregated_as_unknown(tmp_path):
    event = {
        "event_id": "evaluated-1",
        "event_type": "strategy_decision",
        "event_stage": "evaluated",
        "at": "2026-09-17T14:00:00Z",
        "owner_id": "alice",
        "opportunity_id": "opp-evaluated-1",
        "decision_logs": [
            {"message": "no_volume_spike"},
            {"reason": "no_directional_signal"},
        ],
        "rejection_reasons": [
            "skip_gamma_pro_no_entry_signal",
            "no_volume_spike",
            "no_directional_signal",
        ],
    }
    write(scoped(tmp_path) / "opportunity_events" / (DAY + ".jsonl"), [event])

    decisions = archive(tmp_path)["report"]["decisions"]

    assert decisions["counts_by_reason"] == {"skip_gamma_pro_no_entry_signal": 1}
    assert decisions["counts_by_rejection_reason"] == {
        "skip_gamma_pro_no_entry_signal": 1,
        "no_volume_spike": 1,
        "no_directional_signal": 1,
    }
    assert decisions["events"][0]["primary_rejection_reason"] == "skip_gamma_pro_no_entry_signal"


def test_post_close_safety_event_is_not_counted_as_a_market_decision(tmp_path):
    event = {
        "decision_id": "safety-1",
        "event_type": "worker_lifecycle",
        "event_stage": "lifecycle",
        "at": "2026-09-17T22:09:00Z",
        "owner_id": "alice",
        "safety_event": "post_close_force_close_scan",
        "safety_event_key": "post_close_force_close_scan_failed:positions_api_unavailable",
        "action": {
            "action": "force_close_unrecovered_scan_failed",
            "ok": False,
            "detail": {"reason": "positions_api_unavailable"},
        },
    }
    write(scoped(tmp_path) / "decision_archive" / (DAY + ".jsonl"), [event])

    report = archive(tmp_path)["report"]

    assert report["summary"]["decision_count"] == 0
    assert report["summary"]["safety_event_count"] == 1
    assert report["decisions"]["events"] == []
    assert report["safety_events"]["coverage"] == "post_close_safety_events_excluded_from_market_opportunities"
    assert report["safety_events"]["events"][0]["safety_event_key"] == event["safety_event_key"]
    assert "opportunity_id" not in report["safety_events"]["events"][0]
    assert "post_close_position_safety_unverified" in report["data_quality"]["reasons"]


def test_legacy_post_close_scan_failures_are_deduped_as_safety_events(tmp_path):
    events = [
        {
            "decision_id": f"legacy-safety-{index}",
            "event_type": "strategy_decision",
            "event_stage": "outcome",
            "at": f"2026-09-17T22:{9 + index:02d}:00Z",
            "owner_id": "alice",
            "opportunity_id": f"opp-legacy-safety-{index}",
            "opportunity_slot_id": f"slot-legacy-safety-{index}",
            "market_slot_id": f"market-legacy-safety-{index}",
            "action": {
                "action": "force_close_unrecovered_scan_failed",
                "ok": False,
                "detail": {"reason": "positions_api_unavailable"},
            },
        }
        for index in range(4)
    ]
    write(scoped(tmp_path) / "decision_archive" / (DAY + ".jsonl"), events)

    report = archive(tmp_path)["report"]

    assert report["summary"]["decision_count"] == 0
    assert report["summary"]["safety_event_count"] == 1
    assert report["summary"]["opportunity_link_count"] == 0
    assert report["decisions"]["events"] == []
    assert report["safety_events"]["events"][0]["safety_event_key"] == "post_close_force_close_scan_failed:positions_api_unavailable"
    assert len(report["safety_events"]["events"][0]["source_refs"]) == 4
    assert "opportunity_id" not in report["safety_events"]["events"][0]


def test_concurrent_requests_create_only_one_revision(tmp_path):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: archive(tmp_path, refresh=True), range(4)))
    assert sum(result["created"] for result in results) == 1
    assert {result["report"]["revision"] for result in results} == {1}


def test_concurrent_first_archive_directory_creation_is_stable(tmp_path, monkeypatch):
    # Exercise the real filesystem creation/containment path repeatedly. On
    # Windows the old Path.resolve comparison intermittently mixed D:\ and
    # extended \\?\D:\ spellings as another request created the directories.
    monkeypatch.setattr(svc, "_build", lambda root, owner, day: {"schema_version": svc.SCHEMA_VERSION, "owner_id": owner, "session_date": day, "summary": {}})
    with ThreadPoolExecutor(max_workers=8) as pool:
        for trial in range(25):
            fresh_root = tmp_path / str(trial)
            fresh_root.mkdir()
            results = list(pool.map(lambda _: archive(fresh_root, refresh=True), range(8)))
            assert sum(result["created"] for result in results) == 1
            assert {result["report"]["revision"] for result in results} == {1}


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-path normalization")
def test_extended_windows_spelling_does_not_break_containment_or_allow_escape(tmp_path, monkeypatch):
    base = tmp_path / "archive"
    base.mkdir()
    original = Path.resolve
    def resolve(path, *args, **kwargs):
        resolved = original(path, *args, **kwargs)
        return Path("\\\\?\\" + str(resolved)) if path == base else resolved
    monkeypatch.setattr(Path, "resolve", resolve)
    assert svc._within(base / "2026-09-17", base)
    assert not svc._within(tmp_path / "other-owner", base)
    assert svc._windows_path_spelling(Path(r"\\?\UNC\server\share\day")) == Path(r"\\server\share\day")
    assert svc._windows_path_spelling(Path(r"\\?\GLOBALROOT\Device\HarddiskVolume1")) == Path(r"\\?\GLOBALROOT\Device\HarddiskVolume1")


def test_archive_still_rejects_junction_in_owner_path(tmp_path, monkeypatch):
    owner_path = tmp_path / "data/qqq_0dte/daily_research/alice"
    original = getattr(Path, "is_junction", lambda path: False)
    monkeypatch.setattr(Path, "is_junction", lambda path: path == owner_path or original(path), raising=False)
    with pytest.raises(svc.DailyResearchError, match="invalid_archive_path"):
        archive(tmp_path)
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("owner", ["", "../bob", "alice/bob", "alice.bob", "a\\b"])
def test_invalid_owner_rejected(tmp_path, owner):
    with pytest.raises(svc.DailyResearchError, match="invalid_owner_id"):
        svc.list_daily_research(owner_id=owner, root=tmp_path)


@pytest.mark.parametrize("day", ["2026-9-17", "../2026-09-17", "2026-02-30"])
def test_invalid_date_rejected(tmp_path, day):
    with pytest.raises(svc.DailyResearchError, match="invalid_session_date"):
        svc.get_daily_research(day, owner_id="alice", root=tmp_path)


def test_unfinished_session_and_weekend_rejected(tmp_path):
    with pytest.raises(svc.DailyResearchError, match="session_not_completed"):
        svc.archive_daily_research(DAY, owner_id="alice", root=tmp_path, now=datetime(2026, 9, 17, 20, 19, tzinfo=timezone.utc))
    with pytest.raises(svc.DailyResearchError, match="not_a_trading_session"):
        svc.archive_daily_research("2026-09-12", owner_id="alice", root=tmp_path, now=NOW)
