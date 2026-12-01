import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, tzinfo
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_DIR = os.path.join(ROOT, "mcp_server")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)


class _TestZoneInfo(tzinfo):
    def __init__(self, key: str):
        self.key = key

    def utcoffset(self, _dt):
        return timedelta(0)

    def dst(self, _dt):
        return timedelta(0)

    def tzname(self, _dt):
        return self.key


import zoneinfo

_ORIGINAL_ZONEINFO = zoneinfo.ZoneInfo
zoneinfo.ZoneInfo = _TestZoneInfo

from api.auto_trader import AutoTraderService
from api.schemas_auto_trader import AutoTraderConfirmBody
from config.user_env_store import save_user_env
from mcp_server.risk_manager import RiskConfig

zoneinfo.ZoneInfo = _ORIGINAL_ZONEINFO


def _make_service(execute_trade, *, get_order_status=None, get_active_orders=None, signal_store_writable=True):
    cfg_file = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
    cfg_file.close()
    os.unlink(cfg_file.name)
    service = AutoTraderService(
        fetch_bars=lambda *_args, **_kwargs: [],
        quote_last=lambda *_args, **_kwargs: {"last": 10.0},
        send_feishu=lambda *_args, **_kwargs: True,
        execute_trade=execute_trade,
        get_positions=lambda: {"positions": []},
        get_account=lambda: {"net_assets": 100000.0, "buy_power": 100000.0},
        config_path=cfg_file.name,
        get_order_status=get_order_status,
        get_active_orders=get_active_orders,
        signal_store_writable=signal_store_writable,
    )
    return service


class TestAutoTraderL3Confirmation(unittest.TestCase):
    def setUp(self):
        import api.auto_trader as auto_trader_mod

        self._td = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SIGNALS_PERSIST_FILE",
                os.path.join(self._td.name, "signals.json"),
            ),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SCAN_COUNTER_FILE",
                os.path.join(self._td.name, "scan_counter.json"),
            ),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SCOPED_OPEN_STATE_DIR",
                os.path.join(self._td.name, "scoped_state"),
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def test_confirm_body_accepts_confirmation_token(self):
        body = AutoTraderConfirmBody.model_validate({"confirmation_token": "token-123"})
        self.assertEqual("token-123", body.confirmation_token)

    def test_api_validates_owner_token_before_enqueueing_confirmation(self):
        from fastapi import HTTPException
        import api.main as main

        common = (
            patch.object(main, "_auto_trader_runtime_status", return_value={"worker_running": True}),
            patch.object(main, "_auto_trader_signal_account_context", return_value={"owner_id": "alice"}),
            patch.object(main, "auto_trader_signals", return_value={"items": [{"signal_id": "AT-1"}]}),
        )
        with common[0], common[1], common[2], patch.object(
            main, "_ensure_l3_confirmation", side_effect=HTTPException(403, "invalid token")
        ), patch.object(main, "_enqueue_worker_confirm") as enqueue:
            with self.assertRaises(HTTPException):
                main.auto_trader_confirm("AT-1", AutoTraderConfirmBody(confirmation_token="wrong"), owner_id="alice")
        enqueue.assert_not_called()

        with common[0], common[1], common[2], patch.object(
            main, "_ensure_l3_confirmation"
        ) as validate, patch.object(main, "_enqueue_worker_confirm") as enqueue, patch.object(
            main, "load_persisted_signals", return_value=[{"signal_id": "AT-1", "status": "executed"}]
        ):
            result = main.auto_trader_confirm(
                "AT-1", AutoTraderConfirmBody(confirmation_token="valid"), owner_id="alice"
            )
        validate.assert_called_once_with("valid", owner_id="alice")
        enqueue.assert_called_once()
        self.assertTrue(result.get("ok"))

    def test_manual_confirm_passes_token_to_execute_trade(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "OID-1"}

        service = _make_service(execute_trade)
        signal_id = "AT-TEST-L3"
        service._signals[signal_id] = {
            "signal_id": signal_id,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
            "expires_at": (datetime.now() + timedelta(minutes=5)).isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 1,
            "strategy": "unit",
            "strategy_score": 1.0,
        }

        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            result = service.confirm_and_execute(signal_id, confirmation_token="token-123")

        self.assertTrue(result.get("success"))
        self.assertEqual("token-123", calls[0][1].get("confirmation_token"))

    def test_execution_uses_service_account_context_not_process_environment(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "OID-SCOPED"}

        service = _make_service(execute_trade)
        expected_context = {
            "owner_id": "local",
            "account_id": "阿特修罗",
            "broker_provider": "longbridge",
        }
        service._account_context_provider = lambda: expected_context
        service._active_broker_order_guard = lambda *_args: (True, "", {})
        service._max_buy_quantity_for_risk = lambda _symbol, quantity, *_args, **_kwargs: (quantity, {})
        service._check_risk_limits = lambda *_args, **_kwargs: (True, "")

        with (
            patch("api.auto_trader._auto_trader_owner_id", lambda: ""),
            patch("api.auto_trader._auto_trader_account_id", lambda: ""),
            patch("api.auto_trader._auto_trader_broker_provider", lambda: ""),
            patch("api.auto_trader.resolve_l3_confirmation_token", return_value=None),
        ):
            result = service._execute_trade_with_risk_control("buy", "AAPL.US", 1, {"strategy": "unit"})

        self.assertTrue(result.get("success"))
        self.assertEqual(expected_context, calls[0][1].get("account_context"))
        self.assertEqual("local", calls[0][1].get("owner_id"))

    def test_execution_fails_closed_with_missing_context_fields(self):
        calls = []
        service = _make_service(lambda *args, **kwargs: calls.append((args, kwargs)))
        service._account_context_provider = lambda: {"owner_id": "local"}

        result = service._execute_trade_with_risk_control("buy", "SOXS.US", 1, {"strategy": "unit"})

        self.assertEqual("missing_explicit_account_context", result.get("error"))
        self.assertEqual(["account_id", "broker_provider"], result.get("missing_account_context_fields"))
        self.assertEqual([], calls)

    def test_api_executor_submits_explicit_account_id(self):
        import api.main as main

        submitted = {}

        def fake_submit(body, *, owner_id=None):
            submitted["body"] = body
            submitted["owner_id"] = owner_id
            return {"success": True, "order_id": "OID-API-SCOPED"}

        with patch("api.runtime_bridge.trade_submit_order", side_effect=fake_submit):
            result = main._execute_trade_for_auto_trader(
                "buy",
                "SOXS.US",
                1,
                69.5,
                owner_id="local",
                account_context={
                    "owner_id": "local",
                    "account_id": "阿特修罗",
                    "broker_provider": "longbridge",
                },
            )

        self.assertEqual("OID-API-SCOPED", result.get("order_id"))
        self.assertEqual("阿特修罗", submitted["body"]["account_id"])
        self.assertEqual("local", submitted["owner_id"])

    def test_manual_confirm_falls_back_to_signal_price_when_quote_is_unavailable(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "OID-FALLBACK"}

        service = _make_service(execute_trade)
        service._quote_last = lambda *_args, **_kwargs: {}
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 1, "current_price": 12.5}]}
        signal_id = "AT-TEST-PRICE-FALLBACK"
        service._signals[signal_id] = {
            "signal_id": signal_id,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
            "expires_at": (datetime.now() + timedelta(minutes=5)).isoformat(),
            "symbol": "AAPL.US",
            "action": "sell",
            "quantity": 1,
            "suggested_price": 12.5,
            "strategy": "unit",
            "strategy_score": 1.0,
        }

        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"), patch.object(
            service, "_max_sell_quantity_for_position", return_value=(1, {"available_quantity": 1})
        ):
            result = service.confirm_and_execute(signal_id, confirmation_token="token-123")

        self.assertTrue(result.get("success"))
        self.assertEqual(12.5, calls[0][0][3])
        self.assertEqual("signal_suggested_price", result["signal"]["execution_result"]["trade_record"]["price_source"])

    def test_unknown_submit_result_requires_review_and_blocks_duplicate(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {
                "success": False,
                "error": "gateway_timeout",
                "transport_error": True,
                "submission_outcome": "unknown",
            }

        service = _make_service(execute_trade)
        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            signal = service._create_and_execute_signal(
                "buy",
                "AAPL.US",
                {"strategy": "unit", "composite_score": 1.0},
                1,
            )

        self.assertEqual("submission_unknown", signal["status"])
        self.assertTrue(signal["manual_review_required"])
        allowed, reason, _trace = service._can_open_symbol_now_verbose("AAPL.US", service.get_config(), action="buy")
        self.assertFalse(allowed)
        self.assertEqual("active_signal_exists", reason)
        self.assertEqual(1, len(calls))

    def test_submit_exception_and_missing_order_id_are_unknown(self):
        def raise_transport(*_args, **_kwargs):
            raise TimeoutError("socket timeout")

        for execute_trade in (
            raise_transport,
            lambda *_args, **_kwargs: {"success": True},
        ):
            service = _make_service(execute_trade)
            with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
                "api.auto_trader._auto_trader_account_id", lambda: "aisura"
            ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
                result = service._execute_trade_with_risk_control("buy", "AAPL.US", 1, {"strategy": "unit"})

            self.assertFalse(result["success"])
            self.assertEqual("unknown", result["submission_outcome"])
            self.assertTrue(result["manual_review_required"])

    def test_active_broker_order_blocks_new_submit(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "NEW"}

        service = _make_service(
            execute_trade,
            get_active_orders=lambda: {
                "available": True,
                "orders": [{"order_id": "OLD", "symbol": "AAPL.US", "side": "buy", "status": "SubmittedStatus"}],
            },
        )
        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            result = service._execute_trade_with_risk_control("buy", "AAPL.US", 1, {"strategy": "unit"})

        self.assertFalse(result["success"])
        self.assertEqual("risk_blocked:active_broker_order_exists", result["error"])
        self.assertEqual([], calls)

    def test_unknown_signal_is_reconciled_by_periodic_order_sync(self):
        service = _make_service(
            lambda *_args, **_kwargs: {"success": False, "submission_outcome": "unknown"},
            get_active_orders=lambda: {
                "available": True,
                "orders": [{"order_id": "OID-FOUND", "symbol": "AAPL.US", "side": "buy", "status": "Submitted"}],
            },
            get_order_status=lambda _order_id: {
                "order_id": "OID-FOUND",
                "status": "Filled",
                "filled_quantity": 1,
                "avg_fill_price": 101.0,
            },
        )
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 1}]}
        service._signals["AT-UNKNOWN"] = {
            "signal_id": "AT-UNKNOWN",
            "status": "submission_unknown",
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 1,
            "manual_review_required": True,
        }

        result = service.sync_open_order_statuses()

        self.assertEqual(1, result["synced"])
        self.assertEqual("OID-FOUND", service._signals["AT-UNKNOWN"]["order_id"])
        self.assertEqual("executed", service._signals["AT-UNKNOWN"]["status"])
        self.assertFalse(service._signals["AT-UNKNOWN"]["manual_review_required"])

    def test_expired_timestamp_does_not_release_submitted_or_unknown_signal(self):
        for status in ("submitted", "submission_unknown"):
            service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
            service._signals[f"AT-{status}"] = {
                "signal_id": f"AT-{status}",
                "status": status,
                "symbol": "AAPL.US",
                "action": "buy",
                "quantity": 1,
                "expires_at": (datetime.now() - timedelta(days=1)).isoformat(),
            }

            allowed, reason, _trace = service._can_open_symbol_now_verbose("AAPL.US", service.get_config(), action="buy")

            self.assertFalse(allowed)
            self.assertEqual("active_signal_exists", reason)

    def test_signal_is_persisted_as_executing_before_external_submit(self):
        observed_statuses = []

        def execute_trade(*_args, **_kwargs):
            with open(os.path.join(self._td.name, "signals.json"), "r", encoding="utf-8") as f:
                payload = json.load(f)
            observed_statuses.extend(str(row.get("status")) for row in payload.get("signals", []))
            return {"success": True, "order_id": "OID-PERSIST"}

        service = _make_service(execute_trade)
        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            signal = service._create_and_execute_signal(
                "buy",
                "AAPL.US",
                {"strategy": "unit", "composite_score": 1.0},
                1,
            )

        self.assertIn("executing", observed_statuses)
        self.assertEqual("submitted", signal["status"])

    def test_scan_mutex_skips_overlapping_scan(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        self.assertTrue(service._scan_lock.acquire(blocking=False))
        try:
            result = service.run_scan_once()
        finally:
            service._scan_lock.release()

        self.assertTrue(result["skipped"])
        self.assertEqual("scan_already_in_progress", result["reason"])

    def test_terminal_historical_signal_does_not_block_new_entry(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._signals["AT-OLD"] = {
            "signal_id": "AT-OLD",
            "status": "executed",
            "created_at": (datetime.now() - timedelta(days=2)).isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 1,
        }

        allowed, reason, _trace = service._can_open_symbol_now_verbose("AAPL.US", service.get_config(), action="buy")

        self.assertTrue(allowed)
        self.assertEqual("", reason)

    def test_risk_state_restores_and_fill_loss_is_idempotent(self):
        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
            service._daily_trade_count = 3
            service._last_trade_date = datetime.now().strftime("%Y-%m-%d")
            service._consecutive_loss_count = 2
            service._persist_risk_state()

            restored = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
            restored._signals["AT-LOSS"] = {
                "signal_id": "AT-LOSS",
                "status": "submitted",
                "symbol": "AAPL.US",
                "action": "sell",
                "quantity": 1,
                "position_before_cost_price": 100.0,
            }
            order = {"order_id": "OID", "status": "Filled", "filled_quantity": 1, "avg_fill_price": 90.0}
            restored._merge_order_status_into_signal(restored._signals["AT-LOSS"], order)
            restored._merge_order_status_into_signal(restored._signals["AT-LOSS"], order)

        self.assertTrue(restored._risk_state_restored)
        self.assertEqual(3, restored._daily_trade_count)
        self.assertEqual(3, restored._consecutive_loss_count)
        self.assertTrue(restored._signals["AT-LOSS"]["fill_risk_accounted"])

    def test_read_only_signal_service_does_not_write_store(self):
        service = _make_service(
            lambda *_args, **_kwargs: {"success": True, "order_id": "OID"},
            signal_store_writable=False,
        )
        service._signals["AT-READONLY"] = {"signal_id": "AT-READONLY", "status": "pending"}
        service._persist_signals_to_disk()

        self.assertFalse(os.path.exists(os.path.join(self._td.name, "signals.json")))

    def test_auto_execute_reads_owner_user_env_token_when_not_explicit(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "OID-AUTO-L3"}

        save_user_env("local", {"OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "test-l3-confirmation-token-0123456789abcdef"}, Path(self._td.name))
        service = _make_service(execute_trade)

        with (
            patch("api.auto_trader._ROOT", self._td.name),
            patch("api.auto_trader._auto_trader_owner_id", lambda: "local"),
            patch("api.auto_trader._auto_trader_account_id", lambda: "aisura"),
            patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"),
        ):
            result = service._execute_trade_with_risk_control("buy", "AAPL.US", 1, {"strategy": "unit"})

        self.assertTrue(result.get("success"))
        self.assertEqual("test-l3-confirmation-token-0123456789abcdef", calls[0][1].get("confirmation_token"))

    def test_manual_confirm_clips_buy_quantity_to_global_order_amount(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "OID-CLIPPED"}

        service = _make_service(execute_trade)
        service._quote_last = lambda *_args, **_kwargs: {"last": 100.0}
        signal_id = "AT-TEST-CLIP"
        service._signals[signal_id] = {
            "signal_id": signal_id,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
            "expires_at": (datetime.now() + timedelta(minutes=5)).isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 100,
            "strategy": "unit",
            "strategy_score": 1.0,
        }
        risk_cfg = RiskConfig(
            enabled=True,
            max_order_amount=1000.0,
            max_daily_loss_pct=1.0,
            max_position_pct=1.0,
            min_cash_ratio=0.0,
            max_total_risk_pct=1.0,
            max_stock_order_notional_pct=1.0,
            max_stock_position_pct=1.0,
        )

        with (
            patch("api.auto_trader._auto_trader_owner_id", lambda: "local"),
            patch("api.auto_trader._auto_trader_account_id", lambda: "aisura"),
            patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"),
            patch("api.auto_trader.load_risk_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.load_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.get_today_realized_pnl", return_value=0.0),
        ):
            result = service.confirm_and_execute(signal_id, confirmation_token="token-123")

        self.assertTrue(result.get("success"))
        self.assertEqual(10, calls[0][0][2])
        self.assertEqual(10, result["signal"]["quantity"])
        self.assertEqual(100, result["signal"]["requested_quantity"])
        self.assertEqual("max_order_amount", result["signal"]["risk_quantity_adjustment"]["binding_limit"])

    def test_confirm_preview_reports_clipped_quantity(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._quote_last = lambda *_args, **_kwargs: {"last": 100.0}
        signal_id = "AT-TEST-PREVIEW"
        service._signals[signal_id] = {
            "signal_id": signal_id,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
            "expires_at": (datetime.now() + timedelta(minutes=5)).isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 100,
        }
        risk_cfg = RiskConfig(
            enabled=True,
            max_order_amount=1000.0,
            max_daily_loss_pct=1.0,
            max_position_pct=1.0,
            min_cash_ratio=0.0,
            max_total_risk_pct=1.0,
            max_stock_order_notional_pct=1.0,
            max_stock_position_pct=1.0,
        )

        with (
            patch("api.auto_trader.load_risk_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.load_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.get_today_realized_pnl", return_value=0.0),
        ):
            preview = service.preview_signal_execution(signal_id)

        self.assertTrue(preview["ok"])
        self.assertTrue(preview["quantity_adjusted"])
        self.assertEqual(100, preview["requested_quantity"])
        self.assertEqual(10, preview["submitted_quantity"])

    def test_execute_records_fill_fields_when_broker_returns_them(self):
        def execute_trade(*_args, **_kwargs):
            return {
                "success": True,
                "order_id": "OID-FILL",
                "filled_quantity": 7,
                "avg_fill_price": 101.5,
                "status": "Filled",
            }

        service = _make_service(execute_trade)
        service._quote_last = lambda *_args, **_kwargs: {"last": 100.0}
        risk_cfg = RiskConfig(
            enabled=True,
            max_order_amount=100000.0,
            max_daily_loss_pct=1.0,
            max_position_pct=1.0,
            min_cash_ratio=0.0,
            max_total_risk_pct=1.0,
            max_stock_order_notional_pct=1.0,
            max_stock_position_pct=1.0,
        )

        with (
            patch("api.auto_trader._auto_trader_owner_id", lambda: "local"),
            patch("api.auto_trader._auto_trader_account_id", lambda: "aisura"),
            patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"),
            patch("api.auto_trader.load_risk_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.load_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.get_today_realized_pnl", return_value=0.0),
        ):
            result = service._execute_trade_with_risk_control("buy", "AAPL.US", 10, {"strategy": "unit"})

        self.assertTrue(result["success"])
        trade = result["trade_record"]
        self.assertEqual(7.0, trade["filled_quantity"])
        self.assertEqual(101.5, trade["avg_fill_price"])
        self.assertEqual(7, trade["effective_quantity"])
        self.assertEqual(101.5, trade["effective_price"])

    def test_confirm_is_idempotent_while_signal_is_executing(self):
        calls = []

        def execute_trade(*_args, **_kwargs):
            calls.append(1)
            return {"success": True, "order_id": "OID-IDEMP"}

        service = _make_service(execute_trade)
        signal_id = "AT-TEST-IDEMP"
        service._signals[signal_id] = {
            "signal_id": signal_id,
            "status": "executing",
            "created_at": datetime.now().isoformat(),
            "expires_at": (datetime.now() + timedelta(minutes=5)).isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 1,
        }

        result = service.confirm_and_execute(signal_id, confirmation_token="token-123")

        self.assertFalse(result.get("success"))
        self.assertTrue(result.get("duplicate"))
        self.assertEqual(0, len(calls))

    def test_confirm_syncs_submitted_order_to_filled_status(self):
        def execute_trade(*_args, **_kwargs):
            return {"success": True, "order_id": "OID-SYNC"}

        service = _make_service(execute_trade)
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 3, "current_price": 12.5}]}
        service._get_order_status = lambda _order_id: {
            "order_id": "OID-SYNC",
            "status": "Filled",
            "filled_quantity": 3,
            "avg_fill_price": 12.5,
        }
        signal_id = "AT-TEST-SYNC"
        service._signals[signal_id] = {
            "signal_id": signal_id,
            "status": "pending",
            "created_at": datetime.now().isoformat(),
            "expires_at": (datetime.now() + timedelta(minutes=5)).isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 3,
        }

        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            result = service.confirm_and_execute(signal_id, confirmation_token="token-123")

        self.assertTrue(result.get("success"))
        self.assertEqual("executed", result["signal"]["status"])
        self.assertEqual("Filled", result["signal"]["order_status"])
        self.assertEqual(3.0, result["signal"]["filled_quantity"])
        self.assertEqual(12.5, result["signal"]["avg_fill_price"])

    def test_sync_open_order_statuses_recovers_submitted_signal(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 5, "current_price": 20.0}]}
        service._get_order_status = lambda _order_id: {
            "order_id": "OID-RECOVER",
            "status": "Filled",
            "filled_quantity": 5,
            "avg_fill_price": 20,
        }
        service._signals["AT-RECOVER"] = {
            "signal_id": "AT-RECOVER",
            "status": "submitted",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 5,
            "order_id": "OID-RECOVER",
        }

        result = service.sync_open_order_statuses()

        self.assertEqual(1, result["synced"])
        self.assertEqual(1, result["changed"])
        self.assertEqual("executed", service._signals["AT-RECOVER"]["status"])
        self.assertEqual(5.0, service._signals["AT-RECOVER"]["filled_quantity"])

    def test_sell_quantity_is_clipped_to_available_position(self):
        calls = []

        def execute_trade(*args, **kwargs):
            calls.append((args, kwargs))
            return {"success": True, "order_id": "OID-SELL-CLIP"}

        service = _make_service(execute_trade)
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 6, "current_price": 10.0}]}
        risk_cfg = RiskConfig(
            enabled=True,
            max_order_amount=100000.0,
            max_daily_loss_pct=1.0,
            max_position_pct=1.0,
            min_cash_ratio=0.0,
            max_total_risk_pct=1.0,
            max_stock_order_notional_pct=1.0,
            max_stock_position_pct=1.0,
        )

        with (
            patch("api.auto_trader._auto_trader_owner_id", lambda: "local"),
            patch("api.auto_trader._auto_trader_account_id", lambda: "aisura"),
            patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"),
            patch("api.auto_trader.load_risk_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.load_config", return_value=risk_cfg),
            patch("mcp_server.risk_manager.get_today_realized_pnl", return_value=0.0),
        ):
            result = service._execute_trade_with_risk_control("sell", "AAPL.US", 10, {"strategy": "unit"})

        self.assertTrue(result["success"])
        self.assertEqual(6, calls[0][0][2])
        trade = result["trade_record"]
        self.assertEqual(10, trade["requested_quantity"])
        self.assertEqual(6, trade["submitted_quantity"])
        self.assertEqual("available_position", trade["risk_quantity_adjustment"]["binding_limit"])

    def test_manual_resolve_signal_marks_reviewed(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._signals["AT-REVIEW"] = {
            "signal_id": "AT-REVIEW",
            "status": "failed",
            "created_at": datetime.now().isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 1,
            "error": "submit_failed",
        }

        result = service.manually_resolve_signal("AT-REVIEW", "reviewed", note="checked")

        self.assertTrue(result["ok"])
        self.assertEqual("reviewed", result["signal"]["status"])
        self.assertEqual("checked", result["signal"]["manual_resolution_note"])

    def test_executed_buy_without_broker_position_marks_mismatch(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._get_positions = lambda: {"positions": []}
        service._signals["AT-MISMATCH"] = {
            "signal_id": "AT-MISMATCH",
            "status": "executed",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "symbol": "AAPL.US",
            "action": "buy",
            "quantity": 2,
        }

        result = service.verify_signal_position_consistency("AT-MISMATCH")
        allowed, reason, trace = service._can_open_symbol_now_verbose("AAPL.US", service.get_config(), action="buy")

        self.assertTrue(result["ok"])
        self.assertTrue(result["mismatch"])
        self.assertEqual("position_mismatch", result["signal"]["status"])
        self.assertFalse(allowed)
        self.assertEqual("position_mismatch_unresolved", reason)
        self.assertEqual("position_consistency", trace[0]["guard"])

    def test_hk_buy_position_consistency_matches_unpadded_broker_symbol(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._get_positions = lambda: {"positions": [{"symbol": "939.HK", "quantity": 6000}]}
        service._signals["AT-HK-BUY"] = {
            "signal_id": "AT-HK-BUY",
            "status": "executed",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "symbol": "00939.HK",
            "action": "buy",
            "quantity": 5681,
            "filled_quantity": 5681,
        }

        result = service.verify_signal_position_consistency("AT-HK-BUY")

        self.assertTrue(result["ok"])
        self.assertFalse(result["mismatch"])
        self.assertEqual("executed", result["signal"]["status"])
        self.assertNotIn("error", result["signal"])
        self.assertTrue(result["signal"]["position_consistency"]["ok"])
        self.assertEqual(6000, result["signal"]["position_consistency"]["actual_quantity"])

    def test_sync_clears_hk_buy_position_mismatch_after_broker_fill(self):
        order_id = "1248463286253391872"
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": order_id})
        service._get_positions = lambda: {"positions": [{"symbol": "939.HK", "quantity": 6000}]}
        service._get_order_status = lambda _order_id: {
            "order_id": order_id,
            "symbol": "939.HK",
            "status": "OrderStatus.Filled",
            "quantity": 6000,
            "avg_fill_price": 8.79,
        }
        service._signals["AT-HK-SYNC"] = {
            "signal_id": "AT-HK-SYNC",
            "status": "position_mismatch",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "symbol": "00939.HK",
            "action": "buy",
            "quantity": 5681,
            "order_id": order_id,
            "error": "buy_filled_but_no_broker_position",
            "position_consistency": {"ok": False, "reason": "buy_filled_but_no_broker_position"},
        }

        result = service.sync_signal_order_status("AT-HK-SYNC")

        self.assertTrue(result["ok"])
        self.assertTrue(result["changed"])
        self.assertEqual("executed", result["signal"]["status"])
        self.assertNotIn("error", result["signal"])
        self.assertEqual(6000.0, result["signal"]["filled_quantity"])
        self.assertEqual(6000, result["signal"]["submitted_quantity"])
        self.assertTrue(result["signal"]["position_consistency"]["ok"])
        self.assertEqual(6000, result["signal"]["position_consistency"]["actual_quantity"])
        self.assertEqual(6000, result["signal"]["position_consistency"]["expected_quantity"])

    def test_executed_sell_uses_position_before_quantity_for_consistency(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 99}]}
        service._signals["AT-SELL-OK"] = {
            "signal_id": "AT-SELL-OK",
            "status": "executed",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "symbol": "AAPL.US",
            "action": "sell",
            "quantity": 1,
            "filled_quantity": 1,
            "position_before_quantity": 100,
            "error": "sell_filled_but_position_not_reduced",
            "position_consistency": {"ok": False, "reason": "sell_filled_but_position_not_reduced"},
        }

        result = service.verify_signal_position_consistency("AT-SELL-OK")

        self.assertTrue(result["ok"])
        self.assertFalse(result["mismatch"])
        self.assertEqual("executed", result["signal"]["status"])
        self.assertNotIn("error", result["signal"])
        self.assertTrue(result["signal"]["position_consistency"]["ok"])
        self.assertEqual(99, result["signal"]["position_consistency"]["expected_after_quantity"])

    def test_executed_sell_without_position_before_quantity_does_not_false_mismatch(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 99}]}
        service._signals["AT-SELL-LEGACY"] = {
            "signal_id": "AT-SELL-LEGACY",
            "status": "executed",
            "created_at": datetime.now().isoformat(),
            "updated_at": datetime.now().isoformat(),
            "symbol": "AAPL.US",
            "action": "sell",
            "quantity": 1,
            "filled_quantity": 1,
        }

        result = service.verify_signal_position_consistency("AT-SELL-LEGACY")

        self.assertTrue(result["ok"])
        self.assertFalse(result["mismatch"])
        self.assertEqual("executed", result["signal"]["status"])
        self.assertEqual("sell_position_before_quantity_unavailable", result["signal"]["position_consistency"]["reason"])

    def test_auto_sell_uses_original_entry_strategy_by_default(self):
        seen_contexts = []

        def execute_trade(*_args, **_kwargs):
            return {"success": True, "order_id": "OID-SELL"}

        service = _make_service(execute_trade)
        service.update_config(
            {
                "auto_sell_enabled": True,
                "auto_execute": True,
                "dry_run_mode": False,
                "sell_strategy_scope": "original_or_risk_exit",
                "strategies": ["entryA", "currentBest"],
                "universe": {"us": []},
            }
        )
        service._managed_open_positions_by_symbol = lambda: {
            "AAPL.US": {
                "symbol": "AAPL.US",
                "quantity": 1,
                "cost_price": 100.0,
                "opened_at": datetime.now().isoformat(),
                "strategy": "entryA",
                "strategy_label": "Entry A",
                "strategy_params": {"variant": "entry"},
            }
        }
        service._get_positions = lambda: {"positions": [{"symbol": "AAPL.US", "quantity": 1, "current_price": 101.0, "cost_price": 100.0}]}
        service.score_strategies = lambda **_kwargs: [
            {"strategy": "currentBest", "strategy_label": "Current Best", "composite_score": 2.0},
        ]
        service._can_open_symbol_now_verbose = lambda *_args, **_kwargs: (True, "", [])

        class _Pipeline:
            def evaluate_exit(self, ctx, _position):
                seen_contexts.append(ctx)
                from api.engine.types import ExitDecision

                return ExitDecision(True, "strategy_sell_signal", ctx.strategy_name, 40, {"exit_trace": []})

        service._pipeline = _Pipeline()

        with patch("api.auto_trader._auto_trader_owner_id", lambda: "local"), patch(
            "api.auto_trader._auto_trader_account_id", lambda: "aisura"
        ), patch("api.auto_trader._auto_trader_broker_provider", lambda: "longbridge"):
            summary = service.run_scan_once()

        self.assertEqual(1, summary["created_signals"])
        self.assertEqual(0, summary["executed_signals"])
        self.assertEqual("entryA", seen_contexts[0].strategy_name)
        self.assertEqual({"variant": "entry"}, seen_contexts[0].strategy_params)
        self.assertEqual("submitted", summary["created"][0]["status"])
        self.assertEqual("original_entry_strategy", summary["created"][0]["trace"]["exit_strategy_source"])

    def test_auto_sell_keeps_risk_exit_available_when_strategy_score_is_empty(self):
        for broker_symbol, expected_symbol in (("AAPL.US", "AAPL.US"), ("6.HK", "00006.HK")):
            with self.subTest(symbol=broker_symbol):
                service = _make_service(lambda *_args, **_kwargs: {"success": True, "order_id": "OID-SELL"})
                service.update_config(
                    {
                        "auto_sell_enabled": True,
                        "auto_execute": False,
                        "dry_run_mode": False,
                        "take_profit_pct": 8.0,
                        "exit_rules": ["hard_stop", "take_profit"],
                        "rule_priority": ["hard_stop", "take_profit"],
                        "strategies": ["unit"],
                        "universe": {"us": [], "hk": []},
                    }
                )
                service._managed_open_positions_by_symbol = lambda: {
                    expected_symbol: {
                        "symbol": expected_symbol,
                        "quantity": 10,
                        "cost_price": 100.0,
                    }
                }
                service._get_positions = lambda: {
                    "positions": [
                        {
                            "symbol": broker_symbol,
                            "quantity": 10,
                            "current_price": 150.0,
                            "cost_price": 100.0,
                        }
                    ]
                }
                service.score_strategies = lambda **_kwargs: []
                service._can_open_symbol_now_verbose = lambda *_args, **_kwargs: (True, "", [])

                summary = service.run_scan_once()

                self.assertEqual(1, summary["created_signals"])
                signal = summary["created"][0]
                self.assertEqual(expected_symbol, signal["symbol"])
                self.assertEqual("sell", signal["action"])
                self.assertEqual("pending", signal["status"])
                self.assertEqual("take_profit(50.00%)", signal["trace"]["exit_reason"])
                self.assertEqual("score_empty", signal["trace"]["score_error"])

    def test_signal_store_serializes_broker_decimal_order_details(self):
        service = _make_service(lambda *_args, **_kwargs: {"success": True})
        service._signals["AT-DECIMAL"] = {
            "signal_id": "AT-DECIMAL",
            "status": "submitted",
            "created_at": datetime.now().isoformat(),
            "symbol": "AAPL.US",
            "action": "sell",
            "quantity": 1,
            "broker_order_detail": {"quantity": Decimal("1.5")},
        }

        service._persist_signals_to_disk()

        with open(os.path.join(self._td.name, "signals.json"), "r", encoding="utf-8") as f:
            payload = json.load(f)
        self.assertEqual("1.5", payload["signals"][0]["broker_order_detail"]["quantity"])

    def test_worker_confirm_queue_supports_tokens_and_legacy_ids(self):
        import importlib

        longbridge_mod = types.ModuleType("longbridge")
        openapi_mod = types.ModuleType("longbridge.openapi")
        dummy = type("_LongbridgeDummy", (), {})
        for name in [
            "AdjustType",
            "Config",
            "OrderSide",
            "OrderType",
            "Period",
            "QuoteContext",
            "TimeInForceType",
            "TradeContext",
            "TradeSessions",
        ]:
            setattr(openapi_mod, name, dummy)
        sys.modules.pop("api.auto_trader_worker", None)
        with patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
            worker = importlib.import_module("api.auto_trader_worker")

        with tempfile.TemporaryDirectory() as td:
            queue_file = os.path.join(td, "confirm.json")
            with open(queue_file, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "confirmations": [
                            {"signal_id": "AT-1", "confirmation_token": "tok-1"},
                            "AT-LEGACY",
                        ]
                    },
                    f,
                )

            with patch.object(worker, "CONFIRM_QUEUE_FILE", queue_file):
                rows = worker._consume_confirm_queue()

        self.assertEqual("AT-1", rows[0].get("signal_id"))
        self.assertEqual("tok-1", rows[0].get("confirmation_token"))
        self.assertEqual("AT-LEGACY", rows[1].get("signal_id"))
        self.assertEqual("", rows[1].get("confirmation_token"))

    def test_worker_trade_proxy_key_falls_back_to_matching_legacy_owner_key(self):
        import importlib

        longbridge_mod = types.ModuleType("longbridge")
        openapi_mod = types.ModuleType("longbridge.openapi")
        dummy = type("_LongbridgeDummy", (), {})
        for name in [
            "AdjustType",
            "Config",
            "OrderSide",
            "OrderType",
            "Period",
            "QuoteContext",
            "TimeInForceType",
            "TradeContext",
            "TradeSessions",
        ]:
            setattr(openapi_mod, name, dummy)

        sys.modules.pop("api.auto_trader_worker", None)
        with patch.dict(
            os.environ,
            {
                "AUTO_TRADER_OWNER_ID": "local",
                "X_MT_LOCAL_OWNER": "local",
                "AUTO_TRADER_CONFIG_PATH": "",
                "AUTO_TRADER_API_KEY": "",
                "AUTO_TRADER_API_BEARER_TOKEN": "",
            },
            clear=False,
        ), patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
            worker = importlib.import_module("api.auto_trader_worker")

        with tempfile.TemporaryDirectory() as td:
            owner_cfg = os.path.join(td, "data", "auto_trader", "local", "auto_trader_config.json")
            legacy_cfg = os.path.join(td, "api", "auto_trader_config.json")
            os.makedirs(os.path.dirname(owner_cfg), exist_ok=True)
            os.makedirs(os.path.dirname(legacy_cfg), exist_ok=True)
            with open(owner_cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True}, f)
            with open(legacy_cfg, "w", encoding="utf-8") as f:
                json.dump({"api_key": "legacy-key"}, f)

            with patch.object(worker, "ROOT", td), patch.object(
                worker,
                "auto_trader_config_path_for_owner",
                lambda owner, root=None: os.path.join(root or td, "data", "auto_trader", owner, "auto_trader_config.json"),
            ), patch.object(worker, "_API_LOCAL_OWNER", "local"), patch.object(
                worker, "_api_key_owner_matches", lambda key, owner: key == "legacy-key" and owner == "local"
            ):
                self.assertEqual(("legacy-key", ""), worker._trade_proxy_from_auto_trader_config_file())
                with open(owner_cfg, "r", encoding="utf-8") as f:
                    migrated = json.load(f)
                self.assertEqual("legacy-key", migrated.get("api_key"))

    def test_worker_trade_proxy_key_does_not_fallback_to_other_owner_key(self):
        import importlib

        longbridge_mod = types.ModuleType("longbridge")
        openapi_mod = types.ModuleType("longbridge.openapi")
        dummy = type("_LongbridgeDummy", (), {})
        for name in [
            "AdjustType",
            "Config",
            "OrderSide",
            "OrderType",
            "Period",
            "QuoteContext",
            "TimeInForceType",
            "TradeContext",
            "TradeSessions",
        ]:
            setattr(openapi_mod, name, dummy)

        sys.modules.pop("api.auto_trader_worker", None)
        with patch.dict(
            os.environ,
            {
                "AUTO_TRADER_OWNER_ID": "local",
                "X_MT_LOCAL_OWNER": "local",
                "AUTO_TRADER_CONFIG_PATH": "",
                "AUTO_TRADER_API_KEY": "",
                "AUTO_TRADER_API_BEARER_TOKEN": "",
            },
            clear=False,
        ), patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
            worker = importlib.import_module("api.auto_trader_worker")

        with tempfile.TemporaryDirectory() as td:
            owner_cfg = os.path.join(td, "data", "auto_trader", "local", "auto_trader_config.json")
            legacy_cfg = os.path.join(td, "api", "auto_trader_config.json")
            os.makedirs(os.path.dirname(owner_cfg), exist_ok=True)
            os.makedirs(os.path.dirname(legacy_cfg), exist_ok=True)
            with open(owner_cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True}, f)
            with open(legacy_cfg, "w", encoding="utf-8") as f:
                json.dump({"api_key": "other-owner-key"}, f)

            with patch.object(worker, "ROOT", td), patch.object(
                worker,
                "auto_trader_config_path_for_owner",
                lambda owner, root=None: os.path.join(root or td, "data", "auto_trader", owner, "auto_trader_config.json"),
            ), patch.object(worker, "_API_LOCAL_OWNER", "local"), patch.object(worker, "_api_key_owner_matches", lambda _key, _owner: False):
                self.assertEqual(("", ""), worker._trade_proxy_from_auto_trader_config_file())
                with open(owner_cfg, "r", encoding="utf-8") as f:
                    migrated = json.load(f)
                self.assertNotIn("api_key", migrated)

    def test_worker_trade_proxy_owner_config_key_must_match_owner(self):
        import importlib

        longbridge_mod = types.ModuleType("longbridge")
        openapi_mod = types.ModuleType("longbridge.openapi")
        dummy = type("_LongbridgeDummy", (), {})
        for name in [
            "AdjustType",
            "Config",
            "OrderSide",
            "OrderType",
            "Period",
            "QuoteContext",
            "TimeInForceType",
            "TradeContext",
            "TradeSessions",
        ]:
            setattr(openapi_mod, name, dummy)

        sys.modules.pop("api.auto_trader_worker", None)
        with patch.dict(
            os.environ,
            {
                "AUTO_TRADER_OWNER_ID": "local",
                "X_MT_LOCAL_OWNER": "local",
                "AUTO_TRADER_CONFIG_PATH": "",
                "AUTO_TRADER_API_KEY": "",
                "AUTO_TRADER_API_BEARER_TOKEN": "",
            },
            clear=False,
        ), patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
            worker = importlib.import_module("api.auto_trader_worker")

        with tempfile.TemporaryDirectory() as td:
            owner_cfg = os.path.join(td, "data", "auto_trader", "local", "auto_trader_config.json")
            legacy_cfg = os.path.join(td, "api", "auto_trader_config.json")
            os.makedirs(os.path.dirname(owner_cfg), exist_ok=True)
            os.makedirs(os.path.dirname(legacy_cfg), exist_ok=True)
            with open(owner_cfg, "w", encoding="utf-8") as f:
                json.dump({"enabled": True, "api_key": "stale-owner-key"}, f)
            with open(legacy_cfg, "w", encoding="utf-8") as f:
                json.dump({"api_key": "other-owner-key"}, f)

            with patch.object(worker, "ROOT", td), patch.object(
                worker,
                "auto_trader_config_path_for_owner",
                lambda owner, root=None: os.path.join(root or td, "data", "auto_trader", owner, "auto_trader_config.json"),
            ), patch.object(worker, "_API_LOCAL_OWNER", "local"), patch.object(worker, "_api_key_owner_matches", lambda _key, _owner: False):
                self.assertEqual(("", ""), worker._trade_proxy_from_auto_trader_config_file())

    def test_worker_trade_proxy_env_key_must_match_owner(self):
        import importlib

        longbridge_mod = types.ModuleType("longbridge")
        openapi_mod = types.ModuleType("longbridge.openapi")
        dummy = type("_LongbridgeDummy", (), {})
        for name in [
            "AdjustType",
            "Config",
            "OrderSide",
            "OrderType",
            "Period",
            "QuoteContext",
            "TimeInForceType",
            "TradeContext",
            "TradeSessions",
        ]:
            setattr(openapi_mod, name, dummy)

        sys.modules.pop("api.auto_trader_worker", None)
        with patch.dict(
            os.environ,
            {
                "AUTO_TRADER_OWNER_ID": "local",
                "X_MT_LOCAL_OWNER": "local",
                "AUTO_TRADER_CONFIG_PATH": "",
                "AUTO_TRADER_API_KEY": "other-owner-key",
                "AUTO_TRADER_API_BEARER_TOKEN": "",
            },
            clear=False,
        ), patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
            worker = importlib.import_module("api.auto_trader_worker")

        with patch.object(worker, "_API_LOCAL_OWNER", "local"), patch.object(
            worker, "_api_key_owner_matches", lambda _key, _owner: False
        ), patch.object(worker, "_trade_proxy_from_auto_trader_config_file", lambda: ("", "")):
            self.assertEqual(("", ""), worker._api_trade_proxy_credentials())

    def test_worker_proxy_order_uses_owner_setup_l3_token(self):
        import importlib

        longbridge_mod = types.ModuleType("longbridge")
        openapi_mod = types.ModuleType("longbridge.openapi")
        dummy = type("_LongbridgeDummy", (), {})
        for name in [
            "AdjustType",
            "Config",
            "OrderSide",
            "OrderType",
            "Period",
            "QuoteContext",
            "TimeInForceType",
            "TradeContext",
            "TradeSessions",
        ]:
            setattr(openapi_mod, name, dummy)

        sys.modules.pop("api.auto_trader_worker", None)
        with patch.dict(
            os.environ,
            {
                "AUTO_TRADER_OWNER_ID": "local",
                "X_MT_LOCAL_OWNER": "local",
                "AUTO_TRADER_ACCOUNT_ID": "",
                "AUTO_TRADER_BROKER_PROVIDER": "",
                "AUTO_TRADER_WORKER_USE_API_PROXY": "true",
                "OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "",
            },
            clear=False,
        ), patch.dict(sys.modules, {"longbridge": longbridge_mod, "longbridge.openapi": openapi_mod}):
            worker = importlib.import_module("api.auto_trader_worker")

        with tempfile.TemporaryDirectory() as td:
            save_user_env("local", {"OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "test-l3-confirmation-token-0123456789abcdef"}, Path(td))
            captured = {}

            def fake_post(path, payload, timeout=None):
                captured["path"] = path
                captured["payload"] = payload
                return True, {"order_id": "OID-WORKER"}

            with (
                patch.object(worker, "ROOT", td),
                patch.object(worker, "_API_LOCAL_OWNER", "local"),
                patch.object(worker, "_API_ACCOUNT_ID", "acct-local"),
                patch.object(worker, "_API_BROKER_PROVIDER", "longbridge"),
                patch.object(worker, "_api_post_json", side_effect=fake_post),
            ):
                result = worker._execute_trade(
                    "buy",
                    "AAPL.US",
                    1,
                    10.0,
                    owner_id="local",
                    account_context={
                        "owner_id": "local",
                        "account_id": "acct-local",
                        "broker_provider": "longbridge",
                    },
                )

        self.assertTrue(result.get("success"), result)
        self.assertEqual("/trade/order", captured["path"])
        self.assertEqual("acct-local", captured["payload"].get("account_id"))
        self.assertEqual("test-l3-confirmation-token-0123456789abcdef", captured["payload"].get("confirmation_token"))


if __name__ == "__main__":
    unittest.main()
