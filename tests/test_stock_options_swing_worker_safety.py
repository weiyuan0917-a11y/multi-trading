from datetime import datetime, timezone
from unittest.mock import patch

from api import stock_options_swing_worker as worker
from config.user_env_store import save_user_env


def test_swing_live_entry_is_not_closed_while_broker_snapshot_lags(tmp_path) -> None:
    symbol = "TSLA261120C430000.US"
    ledger = tmp_path / "ledger.jsonl"
    event = {
        "event": "entry_submitted",
        "at": datetime.now(timezone.utc).isoformat(),
        "option_symbol": symbol,
        "symbol": symbol,
        "underlying": "TSLA.US",
        "contracts": 1,
        "price": 7.7,
        "owner_id": "local",
        "account_id": "acct-1",
        "broker_provider": "longbridge",
    }
    raw = {
        "dry_run": False,
        "auto_submit_orders": True,
        "owner_id": "local",
        "account_id": "acct-1",
        "broker_provider": "longbridge",
        "broker_position_reconcile_grace_seconds": 86400,
    }
    with (
        patch.object(worker, "LEDGER_FILE", str(ledger)),
        patch.object(worker, "_API_LOCAL_OWNER", "local"),
        patch.object(worker, "_API_ACCOUNT_ID", "acct-1"),
        patch.object(worker, "_API_BROKER_PROVIDER", "longbridge"),
    ):
        worker._append_jsonl(str(ledger), event)
        assert worker._reconcile_missing_managed_positions([], raw) == []
        pending = worker._live_ledger_entry_positions(raw)

    assert [row["symbol"] for row in pending] == [symbol]


def test_swing_account_level_risk_blocks_live_when_account_unavailable() -> None:
    raw = {"dry_run": False, "auto_submit_orders": True, "account_id": "acct-1", "account_risk": {"enabled": True}}

    with patch.object(worker, "_fetch_trade_account", return_value=None):
        gate = worker._account_level_risk_gate(raw, positions=[], order_premium=250.0, dry_run=False)

    assert gate["blocked"] is True
    assert "account_unavailable" in gate["blocks"]
    assert gate["order_premium"] == 250.0


def test_swing_account_level_risk_blocks_order_over_account_pct() -> None:
    raw = {
        "dry_run": False,
        "auto_submit_orders": True,
        "account_id": "acct-1",
        "account_risk": {"enabled": True, "max_order_premium_pct": 0.05},
    }

    with patch.object(worker, "_fetch_trade_account", return_value={"net_assets": 1000.0, "buy_power": 1000.0}):
        gate = worker._account_level_risk_gate(raw, positions=[], order_premium=80.0, dry_run=False)

    assert gate["blocked"] is True
    assert "order_premium_pct_exceeded" in gate["blocks"]
    assert gate["max_order_premium"] == 50.0


def test_blacklisted_underlyings_accepts_chinese_delimiters() -> None:
    raw = {"symbol_blacklist": "AAPL， TSLA；NVDA, QQQ;MSFT"}

    assert worker._blacklisted_underlyings(raw) == {
        "AAPL.US",
        "TSLA.US",
        "NVDA.US",
        "QQQ.US",
        "MSFT.US",
    }


def test_swing_submit_entry_rechecks_account_risk_before_live_order(tmp_path) -> None:
    raw = {
        "dry_run": False,
        "auto_submit_orders": True,
        "confirmation_token": "tok",
        "live_submit_confirmed_at": "2026-05-23T00:00:00+00:00",
        "contracts": 1,
        "account_risk": {"enabled": True, "max_order_premium_pct": 0.05},
    }
    contract_result = {
        "structure": "long_call",
        "contract": {"symbol": "QQQ260619C00700000.US", "ask": 1.2, "last": 1.1},
    }

    with (
        patch.object(worker, "LEDGER_FILE", str(tmp_path / "ledger.jsonl")),
        patch.object(worker, "_fetch_option_positions", return_value=([], None, "test")),
        patch.object(worker, "_fetch_trade_account", return_value={"net_assets": 1000.0, "buy_power": 1000.0}),
        patch.object(worker, "_api_post_json") as post,
    ):
        result = worker._submit_entry_order("QQQ.US", contract_result, raw, {"action": "candidate_long_call"})

    assert result["ok"] is False
    assert result["blocked"] is True
    assert result["error"].startswith("account_risk:")
    assert "order_premium_pct_exceeded" in result["account_risk_gate"]["blocks"]
    post.assert_not_called()


def test_swing_live_submit_guard_uses_owner_setup_l3_token(tmp_path) -> None:
    save_user_env("local", {"OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "test-l3-confirmation-token-0123456789abcdef"}, tmp_path)
    raw = {
        "dry_run": False,
        "auto_submit_orders": True,
        "live_submit_confirmed_at": "2026-05-23T00:00:00+00:00",
    }

    with (
        patch.object(worker, "ROOT", str(tmp_path)),
        patch.object(worker, "_API_LOCAL_OWNER", "local"),
    ):
        ok, reason = worker._live_submit_guard(raw)

    assert ok is True
    assert reason == ""


def test_swing_entry_payload_uses_owner_setup_l3_token(tmp_path) -> None:
    save_user_env("local", {"OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "test-l3-confirmation-token-0123456789abcdef"}, tmp_path)
    raw = {
        "dry_run": False,
        "auto_submit_orders": True,
        "live_submit_confirmed_at": "2026-05-23T00:00:00+00:00",
        "contracts": 1,
        "account_id": "acct-1",
        "account_risk": {"enabled": False},
    }
    contract_result = {
        "structure": "long_call",
        "contract": {"symbol": "QQQ260619C00700000.US", "ask": 1.2, "last": 1.1},
    }
    captured = {}

    def fake_post(path, payload, timeout=None):
        captured["path"] = path
        captured["payload"] = payload
        return True, {"ok": True, "order_id": "oid-1"}

    with (
        patch.object(worker, "ROOT", str(tmp_path)),
        patch.object(worker, "_API_LOCAL_OWNER", "local"),
        patch.object(worker, "LEDGER_FILE", str(tmp_path / "ledger.jsonl")),
        patch.object(worker, "_fetch_option_positions", return_value=([], None, "test")),
        patch.object(worker, "_api_post_json", side_effect=fake_post),
    ):
        result = worker._submit_entry_order("QQQ.US", contract_result, raw, {"action": "candidate_long_call"})

    assert result["ok"] is True
    assert captured["path"] == "/options/order"
    assert captured["payload"]["confirmation_token"] == "test-l3-confirmation-token-0123456789abcdef"
    assert captured["payload"]["account_id"] == "acct-1"


def test_swing_dry_run_single_position_survives_restart_and_generates_exit(tmp_path) -> None:
    raw = {
        "dry_run": True,
        "auto_submit_orders": False,
        "account_id": "acct-1",
        "contracts": 1,
        "account_risk": {"enabled": False},
        "strategy": {"take_profit_pct": 0.8, "stop_loss_pct": 0.4, "dte_exit_days": 0},
    }
    contract_result = {
        "structure": "long_call",
        "contract": {"symbol": "QQQ270619C00700000.US", "ask": 2.0, "last": 1.9},
    }

    with (
        patch.object(worker, "LEDGER_FILE", str(tmp_path / "ledger.jsonl")),
        patch.object(worker, "_fetch_option_positions", return_value=([], None, "test")),
        patch.object(worker, "_fetch_quote", return_value=({"available": True, "bid": 1.0, "ask": 1.1, "last": 1.05}, "test_quote")),
        patch.object(worker, "_fetch_underlying_trend_exit", return_value={"checked": True, "exit": False}),
        patch.object(worker, "_normalize_stock_pool", return_value=[]),
    ):
        entry = worker._submit_entry_order("QQQ.US", contract_result, raw, {"action": "candidate_long_call"})
        restored = worker._simulated_positions_from_ledger(raw, refresh_quotes=True)
        result = worker._run_once(raw)
        after_exit = worker._simulated_positions_from_ledger(raw, refresh_quotes=False)

    assert entry["dry_run"] is True
    assert len(restored) == 1
    assert restored[0]["cost_price"] == 2.0
    assert restored[0]["current_price"] == 1.0
    assert len(result["exit_actions"]) == 1
    assert result["exit_actions"][0]["result"]["dry_run"] is True
    assert after_exit == []


def test_swing_dry_run_spread_position_survives_restart_and_generates_exit(tmp_path) -> None:
    raw = {
        "dry_run": True,
        "auto_submit_orders": False,
        "account_id": "acct-1",
        "contracts": 1,
        "account_risk": {"enabled": False},
        "strategy": {
            "mode": "call_debit_spread",
            "take_profit_pct": 0.8,
            "stop_loss_pct": 0.4,
            "dte_exit_days": 0,
        },
    }
    contract_result = {
        "structure": "call_debit_spread",
        "contract": {"symbol": "QQQ270619C00700000.US"},
        "legs": [
            {"symbol": "QQQ270619C00700000.US", "side": "buy", "contracts": 1, "price": 3.0},
            {"symbol": "QQQ270619C00720000.US", "side": "sell", "contracts": 1, "price": 1.0},
        ],
        "net_debit": 2.0,
    }

    def fake_quote(symbol):
        if "720000" in symbol:
            return {"available": True, "bid": 0.4, "ask": 0.5, "last": 0.45}, "test_quote"
        return {"available": True, "bid": 1.0, "ask": 1.1, "last": 1.05}, "test_quote"

    with (
        patch.object(worker, "LEDGER_FILE", str(tmp_path / "ledger.jsonl")),
        patch.object(worker, "_fetch_option_positions", return_value=([], None, "test")),
        patch.object(worker, "_fetch_quote", side_effect=fake_quote),
        patch.object(worker, "_fetch_underlying_trend_exit", return_value={"checked": True, "exit": False}),
        patch.object(worker, "_normalize_stock_pool", return_value=[]),
    ):
        entry = worker._submit_entry_order("QQQ.US", contract_result, raw, {"action": "candidate_long_call"})
        restored = worker._simulated_positions_from_ledger(raw, refresh_quotes=True)
        result = worker._run_once(raw)
        active_groups = worker._managed_spread_groups(raw)
        after_exit = worker._simulated_positions_from_ledger(raw, refresh_quotes=False)

    assert entry["dry_run"] is True
    assert len(restored) == 2
    assert len(result["exit_actions"]) == 1
    assert result["exit_actions"][0]["result"]["dry_run"] is True
    assert active_groups == {}
    assert after_exit == []


def test_swing_dry_run_does_not_generate_exit_for_real_broker_position(tmp_path) -> None:
    raw = {
        "dry_run": True,
        "auto_submit_orders": False,
        "account_id": "acct-1",
        "account_risk": {"enabled": False},
        "strategy": {"take_profit_pct": 0.8, "stop_loss_pct": 0.4, "dte_exit_days": 0},
    }
    symbol = "QQQ270619C00700000.US"
    broker_position = {"symbol": symbol, "quantity": 1, "cost_price": 2.0, "current_price": 1.0}
    live_entry = {
        "event": "entry_submitted",
        "at": "2026-08-29T00:00:00+00:00",
        "underlying": "QQQ.US",
        "option_symbol": symbol,
        "contracts": 1,
        "price": 2.0,
        "structure": "long_call",
        "owner_id": None,
        "account_id": "acct-1",
        "broker_provider": None,
    }

    with (
        patch.object(worker, "LEDGER_FILE", str(tmp_path / "ledger.jsonl")),
        patch.object(worker, "_fetch_option_positions", return_value=([broker_position], None, "test")),
        patch.object(worker, "_fetch_underlying_trend_exit", return_value={"checked": True, "exit": False}),
        patch.object(worker, "_normalize_stock_pool", return_value=[]),
    ):
        worker._append_jsonl(worker.LEDGER_FILE, live_entry)
        result = worker._run_once(raw)

    assert result["exit_actions"] == []
    assert result["simulated_position_count"] == 0
    assert len(result["broker_managed_positions_ignored_in_dry_run"]) == 1
