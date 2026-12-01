from unittest.mock import patch

from api import runtime_bridge as rt
from api.routers.workflow import _normalize_events, _validate_strategy_config, workflow_events


def test_workflow_draft_validation_supports_multi_strategy_overrides() -> None:
    result = _validate_strategy_config(
        {
            "strategy_variant": "multi_strategy",
            "multi_strategy_variants": "gamma_pro,opening_orb_retest_pro",
            "multi_strategy_strategy_configs": {
                "gamma_pro": {"gamma_pro_force_close_hhmm_et": "15:45"},
                "opening_orb_retest_pro": {"orb_retest_entry_end_hhmm_et": "10:15"},
            },
        }
    )
    assert result["valid"] is True
    assert result["config_hash"]


def test_workflow_draft_validation_rejects_invalid_window() -> None:
    result = _validate_strategy_config(
        {
            "strategy_variant": "gamma_pro",
            "gamma_pro_entry_start_hhmm_et": "16:00",
            "gamma_pro_entry_end_hhmm_et": "10:00",
            "gamma_pro_force_close_hhmm_et": "15:45",
        }
    )
    assert result["valid"] is False
    assert any("entry start" in error for error in result["errors"])


def test_workflow_draft_validation_rejects_research_only_oa_orb_template() -> None:
    result = _validate_strategy_config({"strategy_variant": "oa_orb_60m_0dte"})
    assert result["valid"] is False
    assert any("research_only_strategy_not_live_publishable" in error for error in result["errors"])


def test_workflow_draft_validation_rejects_research_only_iron_templates() -> None:
    for variant in ("iron_butterfly", "iron_condor"):
        result = _validate_strategy_config({"strategy_variant": variant})
        assert result["valid"] is False
        assert any(variant in error and "research_only_strategy_not_live_publishable" in error for error in result["errors"])


def test_workflow_events_normalize_and_filter_by_session_date() -> None:
    events = _normalize_events(
        pending_signals={"items": [{"id": "pending-1", "symbol": "AAPL.US", "created_at": "2026-08-25T14:30:00+00:00"}]},
        executed_signals={"items": [{"id": "executed-1", "symbol": "MSFT.US", "created_at": "2026-08-24T14:30:00+00:00"}]},
        qqq_tail={"items": [{"id": "qqq-1", "message": "enter_call", "at": "2026-08-25T14:31:00+00:00", "strategy_variant": "gamma_pro"}]},
        qqq_trades={"items": []},
        swing_tail={"items": []},
        swing_trades={"items": []},
        session_date="2026-08-25",
    )
    assert len(events) == 2
    assert {item["node_id"] for item in events} == {"signal-center", "order-execution"}


def test_workflow_events_extract_nested_action_and_reason() -> None:
    events = _normalize_events(
        pending_signals={"items": []},
        executed_signals={"items": []},
        qqq_tail={
            "items": [
                {
                    "id": "qqq-exit-1",
                    "at": "2026-09-15T13:39:55+00:00",
                    "symbol": "QQQ.US",
                    "action": {
                        "action": "exit_realtime",
                        "reason": "trailing_profit:current_R=0.1377<=peak_R=0.2029*(1-0.3000)=0.1420",
                        "detail": {
                            "strategy_variant": "reaction_zone_pro",
                            "symbol": "QQQ260915C709000.US",
                        },
                    },
                }
            ]
        },
        qqq_trades={"items": []},
        swing_tail={"items": []},
        swing_trades={"items": []},
        session_date=None,
    )

    assert events[0]["event_type"] == "exit_realtime"
    assert events[0]["node_id"] == "position-management"
    assert events[0]["strategy_variant"] == "reaction_zone_pro"
    assert events[0]["symbol"] == "QQQ.US"
    assert events[0]["reason"].startswith("trailing_profit:")


def test_workflow_events_omit_no_trade_and_no_new_bars_heartbeats() -> None:
    events = _normalize_events(
        pending_signals={"items": []},
        executed_signals={"items": []},
        qqq_tail={
            "items": [
                {"id": "noop", "at": "2026-09-15T10:00:00+00:00", "action": {"action": "noop_no_new_bars"}},
                {"id": "no-trade", "at": "2026-09-15T10:01:00+00:00", "action": {"action": "no_trade"}},
                {"id": "watch", "at": "2026-09-15T10:02:00+00:00", "action": {"action": "watch", "reason": "risk_block:max_price"}},
            ]
        },
        qqq_trades={"items": [{"id": "trade-noop", "event": "no_trade", "at": "2026-09-15T10:03:00+00:00"}]},
        swing_tail={"items": []},
        swing_trades={"items": []},
        session_date=None,
    )

    assert len(events) == 1
    assert events[0]["event_type"] == "watch"


def test_workflow_events_keep_stale_entry_signal_block() -> None:
    events = _normalize_events(
        pending_signals={"items": []},
        executed_signals={"items": []},
        qqq_tail={
            "items": [
                {
                    "id": "stale-entry",
                    "at": "2026-09-16T13:47:57+00:00",
                    "action": {
                        "action": "skip_stale_trade_signal",
                        "reason": "stale_bar_entry_signal",
                        "bar_age_seconds": 117.088,
                        "freshness_seconds": 90,
                    },
                }
            ]
        },
        qqq_trades={"items": []},
        swing_tail={"items": []},
        swing_trades={"items": []},
        session_date=None,
    )

    assert len(events) == 1
    assert events[0]["event_type"] == "skip_stale_trade_signal"
    assert events[0]["reason"] == "stale_bar_entry_signal"


def test_workflow_events_scans_beyond_response_limit_before_filtering() -> None:
    empty = {"items": []}
    stale = {
        "id": "stale-entry",
        "at": "2026-09-16T13:47:57+00:00",
        "action": {"action": "skip_stale_trade_signal", "reason": "stale_bar_entry_signal"},
    }
    with (
        patch("api.routers.workflow._owner_id", return_value="local"),
        patch("api.routers.workflow.rt.auto_trader_signals", return_value=empty),
        patch("api.routers.workflow.rt.qqq_0dte_live_worker_decision_tail_get", return_value={"items": [stale]}) as tail,
        patch("api.routers.workflow.rt.qqq_0dte_live_worker_trade_records_get", return_value=empty),
        patch("api.routers.workflow.rt.stock_options_swing_decision_tail_get", return_value=empty),
        patch("api.routers.workflow.rt.stock_options_swing_trade_records_get", return_value=empty),
    ):
        result = workflow_events(limit=120, session_date=None, authorization=None, x_local_owner=None, x_api_key=None)

    tail.assert_called_once_with(limit=300, owner_id="local")
    assert result["items"][0]["event_type"] == "skip_stale_trade_signal"


def test_jsonl_tail_reader_handles_large_decision_rows(tmp_path) -> None:
    path = tmp_path / "decision_tail.jsonl"
    rows = [f'{{"id":{idx},"payload":"{"x" * 12000}"}}' for idx in range(130)]
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    result = rt._read_jsonl_tail(str(path), 100, min_scan=100)

    assert len(result) == 100
    assert result[0]["id"] == 30
    assert result[-1]["id"] == 129
