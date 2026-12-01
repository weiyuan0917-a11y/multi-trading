import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException

from api import stock_options_swing_worker as swing_worker
from api.services.options_trade_service import build_option_submit_response
from mcp_server import options_service


def test_multi_leg_submit_preserves_submitted_order_and_unknown_leg():
    first = {"order_id": "order-leg-1", "symbol": "AAPL260619C00200000", "side": "buy", "contracts": 1, "price": 1.2}
    legs = [
        options_service.OptionLeg(symbol=first["symbol"], side="buy", contracts=1, price=1.2),
        options_service.OptionLeg(symbol="AAPL260619C00210000", side="sell", contracts=1, price=0.7),
    ]

    with patch.object(options_service, "submit_option_single_leg", side_effect=[first, TimeoutError("broker response timed out")]):
        result = options_service.submit_option_multi_leg(object(), legs)

    assert result["ok"] is False
    assert result["execution_state"] == "partial"
    assert result["legs_submitted"][0]["order_id"] == "order-leg-1"
    assert result["unknown_legs"][0]["symbol"] == "AAPL260619C00210000"
    assert result["unknown_legs"][0]["status"] == "unknown"


def test_multi_leg_first_submit_timeout_is_unknown_not_rejected():
    legs = [options_service.OptionLeg(symbol="AAPL260619C00200000", side="buy", contracts=1, price=1.2)]

    with patch.object(options_service, "submit_option_single_leg", side_effect=TimeoutError("response lost")):
        result = options_service.submit_option_multi_leg(object(), legs)

    assert result["ok"] is False
    assert result["execution_state"] == "unknown"
    assert result["legs_submitted"] == []
    assert result["unknown_legs"][0]["symbol"] == "AAPL260619C00200000"


@pytest.mark.parametrize("state", ["partial", "unknown"])
def test_option_api_error_keeps_execution_result_for_reconciliation(state):
    result = {
        "ok": False,
        "mode": "multi_leg",
        "result": {
            "ok": False,
            "execution_state": state,
            "legs_attempted": [{"symbol": "AAPL260619C00200000"}],
            "legs_submitted": [{"symbol": "AAPL260619C00200000", "order_id": "order-1"}],
            "unknown_legs": [{"symbol": "AAPL260619C00210000", "status": "unknown"}],
        },
        "risk": {"passed": True},
    }

    with pytest.raises(HTTPException) as exc_info:
        build_option_submit_response(result)

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["execution_state"] == state
    assert exc_info.value.detail["result"]["legs_submitted"][0]["order_id"] == "order-1"


def test_swing_worker_records_http_409_as_partial_and_pends_each_leg(tmp_path: Path):
    ledger = tmp_path / "swing-ledger.jsonl"
    api_response = {
        "http_status": 409,
        "detail": {
            "error": "multi_leg_execution_requires_reconciliation",
            "execution_state": "partial",
            "result": {
                "execution_state": "partial",
                "legs_submitted": [{"symbol": "AAPL260619C00200000", "order_id": "order-1"}],
                "unknown_legs": [{"symbol": "AAPL260619C00210000", "status": "unknown"}],
            },
        },
    }
    contract_result = {
        "structure": "call_debit_spread",
        "net_debit": 0.5,
        "legs": [
            {"symbol": "AAPL260619C00200000", "side": "buy", "price": 1.2},
            {"symbol": "AAPL260619C00210000", "side": "sell", "price": 0.7},
        ],
    }
    raw = {"dry_run": False, "auto_submit_orders": True, "contracts": 1}

    with (
        patch.object(swing_worker, "LEDGER_FILE", str(ledger)),
        patch.object(swing_worker, "_live_submit_guard", return_value=(True, "")),
        patch.object(swing_worker, "_fetch_option_positions", return_value=([], None, "test")),
        patch.object(swing_worker, "_account_level_risk_gate", return_value={"blocked": False, "blocks": []}),
        patch.object(swing_worker, "_api_post_json", return_value=(False, api_response)),
    ):
        outcome = swing_worker._submit_entry_order("AAPL.US", contract_result, raw, {"action": "candidate_long_call"})
        pending = swing_worker._live_ledger_entry_positions(raw)

    assert outcome["ok"] is False
    assert outcome["execution_state"] == "partial"
    assert outcome["requires_reconciliation"] is True
    assert {row["symbol"] for row in pending} == {"AAPL260619C00200000", "AAPL260619C00210000"}
    event = json.loads(ledger.read_text(encoding="utf-8").splitlines()[0])
    assert event["event"] == "entry_partial_submitted"
    assert event["submitted_legs"][0]["order_id"] == "order-1"
    assert event["unknown_legs"][0]["status"] == "unknown"


def test_unresolved_partial_spread_blocks_new_entries_even_if_skip_existing_is_disabled(tmp_path: Path):
    ledger = tmp_path / "swing-ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "event": "entry_partial_submitted",
                "at": "2026-10-21T14:00:00+00:00",
                "underlying": "AAPL.US",
                "structure": "call_debit_spread",
                "position_group_id": "spread-test-1",
                "legs": [
                    {"symbol": "AAPL261120C00200000", "side": "buy", "contracts": 1, "price": 2.0},
                    {"symbol": "AAPL261120C00210000", "side": "sell", "contracts": 1, "price": 1.0},
                ],
                "owner_id": "local",
                "account_id": "acct-1",
                "broker_provider": "longbridge",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    raw = {
        "dry_run": False,
        "auto_submit_orders": True,
        "skip_existing_broker_positions": False,
        "owner_id": "local",
        "account_id": "acct-1",
        "broker_provider": "longbridge",
    }

    with (
        patch.object(swing_worker, "LEDGER_FILE", str(ledger)),
        patch.object(swing_worker, "_ledger_row_matches_context", return_value=True),
        patch.object(swing_worker, "_fetch_option_positions", return_value=([], None, "test")),
        patch.object(swing_worker, "_reconcile_missing_managed_positions", return_value=[]),
        patch.object(swing_worker, "_live_ledger_entry_positions", return_value=[]),
        patch.object(swing_worker, "_simulated_positions_from_ledger", return_value=[]),
        patch.object(swing_worker, "_classify_positions", return_value={"managed": [], "unmanaged": []}),
        patch.object(swing_worker, "_normalize_stock_pool", return_value=["AAPL.US"]),
        patch.object(swing_worker, "_live_submit_guard", return_value=(True, "")),
        patch.object(swing_worker, "_account_level_risk_gate", return_value={"blocked": False, "blocks": []}),
        patch.object(swing_worker, "_process_symbol", return_value={"signal": {"action": "watch"}}) as process_symbol,
    ):
        snapshot = swing_worker._run_once(raw)

    assert process_symbol.call_args.kwargs["entry_block_reason"] == "spread_partial_entry_requires_reconciliation"
    assert "entry_blocked:spread_partial_entry_requires_reconciliation" in snapshot["warnings"]
    assert "spread_partial_entry_requires_manual_review" in snapshot["warnings"]
