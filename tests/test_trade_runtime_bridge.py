import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MCP_SERVER_DIR = os.path.join(_ROOT, "mcp_server")
if _MCP_SERVER_DIR not in sys.path:
    sys.path.insert(0, _MCP_SERVER_DIR)

from api import runtime_bridge as rt
from config.user_env_store import save_user_env


class _FakeMain:
    def __init__(self):
        self.HTTPException = HTTPException
        self._RUNTIME_STATE = SimpleNamespace()
        self.ACCOUNT_REGISTRY = SimpleNamespace(mark_broker_connect_error=self._mark_broker_connect_error)
        self.mark_calls = []
        self.reset_calls = []
        self.throttle_calls = 0
        self.ensure_calls = 0

    def _mark_broker_connect_error(self, err, account_id=None, owner_id=None):
        self.mark_calls.append((str(err), account_id, owner_id))

    def _gateway_get_json(self, _path, _params=None, **_kwargs):
        return None

    def _is_longport_connect_error(self, err):
        return "client error (connect)" in str(err).lower()

    def throttled_reset_contexts(self, reset_fn, _state):
        self.throttle_calls += 1
        reset_fn()
        return True

    def reset_contexts(self, account_id=None, owner_id=None):
        self.reset_calls.append((account_id, owner_id))

    def ensure_contexts(self, account_id=None, owner_id=None):
        self.ensure_calls += 1
        return None, object()

    def broker_get_account_balance(self, _tctx):
        raise RuntimeError("OpenApiException: client error (connect)")


class _FakeMainMissingToken(_FakeMain):
    def _is_longport_connect_error(self, err):
        text = str(err).lower()
        return "credentials_required" in text or "access_token" in text

    def broker_get_account_balance(self, _tctx):
        raise ValueError("longbridge_credentials_required: access_token")


class _FakeAccountRegistry:
    def __init__(self):
        self.default_account_id = "old-account"
        self.accounts = {"old-account": True, "new-account": True}

    def get_default_account_id(self, owner_id=None):
        return self.default_account_id

    def connect_account(self, account_id, owner_id=None):
        self.default_account_id = account_id
        rec = SimpleNamespace(
            account_id=account_id,
            broker_provider="longbridge",
            is_default=True,
            quote_ctx=None,
            trade_ctx=None,
            status="ready",
            last_error=None,
            last_init_at="2026-05-24T00:00:00",
            manual_disconnected=False,
        )
        return object(), object(), rec

    def disconnect_account(self, account_id, owner_id=None):
        return SimpleNamespace(
            account_id=account_id,
            quote_ctx=None,
            trade_ctx=None,
            status="disconnected",
            last_error=None,
            manual_disconnected=True,
        )

    def has_connected_account(self, owner_id=None):
        return False

    def get_account_record(self, account_id=None, owner_id=None):
        aid = account_id or self.default_account_id
        if aid not in self.accounts:
            raise ValueError(f"account_not_found: {aid}")
        return SimpleNamespace(
            account_id=aid,
            broker_provider="longbridge",
            quote_ctx=object(),
            trade_ctx=object(),
            status="ready",
            manual_disconnected=False,
        )

    def delete_account(self, account_id, owner_id=None):
        if account_id not in self.accounts:
            raise ValueError(f"account_not_found: {account_id}")
        del self.accounts[account_id]
        if self.default_account_id == account_id:
            self.default_account_id = next(iter(self.accounts), "")
        return SimpleNamespace(
            account_id=account_id,
            broker_provider="longbridge",
            quote_ctx=None,
            trade_ctx=None,
            status="deleted",
            manual_disconnected=True,
        )

    def list_accounts(self, owner_id=None):
        return [
            {
                "account_id": aid,
                "broker_provider": "longbridge",
                "is_default": aid == self.default_account_id,
                "status": "registered",
            }
            for aid in self.accounts
        ]


class _FakeMainForAccountSwitch:
    def __init__(self):
        self.HTTPException = HTTPException
        self.ACCOUNT_REGISTRY = _FakeAccountRegistry()
        self.stop_calls = []
        self._managed_processes = {}
        self.ROOT = _ROOT
        self.MCP_DIR = _MCP_SERVER_DIR

    def _auto_trader_service_for_owner(self, owner_id=None):
        return SimpleNamespace()

    def _start_auto_trader_worker(self, owner_id=None):
        return "started"

    def _start_qqq_0dte_live_worker(self, owner_id=None):
        return "started"

    def _start_qqq_1dte_live_worker(self, owner_id=None):
        return "started"

    def _start_stock_options_swing_worker(self, owner_id=None):
        return "started"

    def _win_subprocess_silent_kwargs(self):
        return {}

    def _auto_trader_runtime_status(self):
        return {"worker_running": False, "supervisor_running": False}

    def _stop_auto_trader_worker(self, timeout_seconds=5.0):
        self.stop_calls.append("auto_trader")
        return "stopped"

    def _stop_qqq_0dte_live_worker(self, timeout_seconds=5.0):
        self.stop_calls.append("qqq_0dte")
        return "stopped"

    def _stop_qqq_1dte_live_worker(self, timeout_seconds=5.0):
        self.stop_calls.append("qqq_1dte")
        return "stopped"

    def _stop_stock_options_swing_worker(self, timeout_seconds=5.0):
        self.stop_calls.append("stock_options_swing")
        return "stopped"


class _FakeMainForPnlBreaker:
    def __init__(self):
        self.seen_trade_ctx = "not_called"
        self.seen_kwargs = {}

    def ensure_contexts(self, account_id=None, owner_id=None):
        raise RuntimeError("broker_connect_breaker_open")

    def _is_longport_connect_error(self, err):
        return "breaker_open" in str(err).lower()

    def svc_get_option_pnl_calendar(self, trade_ctx, **kwargs):
        self.seen_trade_ctx = trade_ctx
        self.seen_kwargs = dict(kwargs)
        return {
            "days": [{"date": "2026-06-01", "realized_pnl": 12.0}],
            "debug": {"execution_source": "worker_logs"},
        }


class _FakeSubmitRiskManager:
    def __init__(self, passed=True):
        self.passed = passed
        self.quantities = []

    def full_check_before_order(self, **kwargs):
        self.quantities.append(int(kwargs["quantity"]))
        return {"passed": self.passed, "blocks": [] if self.passed else ["normalized_quantity_blocked"]}


class _FakeMainForStockSubmit:
    def __init__(self, *, gateway_result=(True, {"order_id": "GW-1"}), risk_passed=True):
        self.HTTPException = HTTPException
        self.Decimal = Decimal
        self.LONGPORT_GATEWAY_TIMEOUT_SECONDS = 8.0
        self.gateway_result = gateway_result
        self.risk_manager = _FakeSubmitRiskManager(risk_passed)
        self.direct_submit_calls = 0
        self.gateway_calls = 0

    def _ensure_l3_confirmation(self, *_args, **_kwargs):
        return None

    def ensure_contexts(self, *_args, **_kwargs):
        return object(), object()

    def broker_get_static_info(self, _qctx, _symbols):
        return [SimpleNamespace(lot_size=100)]

    def _assert_us_order_session_allowed(self, _symbol):
        return None

    def broker_get_account_balance(self, _tctx):
        return [SimpleNamespace(net_assets=100000.0, buy_power=100000.0)]

    def broker_get_stock_positions(self, _tctx):
        return SimpleNamespace(channels=[])

    def get_manager(self):
        return self.risk_manager

    def trade_value(self, *_args):
        return 0.0

    def _gateway_post_json(self, *_args, **_kwargs):
        self.gateway_calls += 1
        return self.gateway_result

    def _gateway_enabled(self):
        return True

    def broker_submit_stock_order(self, *_args, **_kwargs):
        self.direct_submit_calls += 1
        return SimpleNamespace(order_id="DIRECT-1")


class TestTradeRuntimeBridge(unittest.TestCase):
    def test_trade_positions_can_skip_quote_enrichment_for_management_panel(self):
        fake_main = _FakeMain()
        fake_main.broker_get_stock_positions = lambda _tctx: SimpleNamespace(
            channels=[
                SimpleNamespace(
                    positions=[
                        SimpleNamespace(
                            symbol="AAPL.US",
                            quantity=Decimal("10"),
                            cost_price=Decimal("123.45"),
                            raw={"currency": "USD"},
                        )
                    ]
                )
            ]
        )
        fake_main.broker_get_quotes = lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("quote enrichment must be skipped")
        )

        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.trade_positions(owner_id="alice", include_quotes=False)

        self.assertEqual(1, len(out["positions"]))
        self.assertEqual("AAPL.US", out["positions"][0]["symbol"])
        self.assertEqual(0.0, out["positions"][0]["current_price"])

    def test_trade_submit_floors_to_whole_lot_before_full_risk_check(self):
        fake_main = _FakeMainForStockSubmit()
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.trade_submit_order(
                {"action": "buy", "symbol": "00939.HK", "quantity": 5681, "price": 10.0},
                owner_id="alice",
            )

        self.assertEqual([5600], fake_main.risk_manager.quantities)
        self.assertEqual(5681, out["requested_quantity"])
        self.assertEqual(5600, out["submitted_quantity"])
        self.assertEqual(100, out["lot_size"])

    def test_market_buy_fails_closed_when_quote_is_unavailable(self):
        fake_main = _FakeMainForStockSubmit()
        fake_main.broker_get_quotes = lambda *_args, **_kwargs: []
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(HTTPException) as ctx:
                rt.trade_submit_order(
                    {"action": "buy", "symbol": "AAPL.US", "quantity": 1},
                    owner_id="alice",
                )

        self.assertEqual(503, ctx.exception.status_code)
        self.assertEqual("quote_unavailable_or_stale", ctx.exception.detail["reason"])
        self.assertEqual(0, fake_main.gateway_calls)
        self.assertEqual(0, fake_main.direct_submit_calls)
        self.assertEqual([], fake_main.risk_manager.quantities)

    def test_buy_fails_closed_when_account_balance_is_missing(self):
        fake_main = _FakeMainForStockSubmit()
        fake_main.broker_get_account_balance = lambda _tctx: []
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(HTTPException) as ctx:
                rt.trade_submit_order(
                    {"action": "buy", "symbol": "AAPL.US", "quantity": 1, "price": 100.0},
                    owner_id="alice",
                )

        self.assertEqual(503, ctx.exception.status_code)
        self.assertEqual("account_or_position_data_unavailable", ctx.exception.detail["reason"])
        self.assertEqual(0, fake_main.gateway_calls)
        self.assertEqual([], fake_main.risk_manager.quantities)

    def test_market_buy_fails_closed_when_quote_is_stale(self):
        fake_main = _FakeMainForStockSubmit()
        fake_main.datetime = datetime
        fake_main.timezone = timezone
        fake_main._ET = timezone.utc
        fake_main.broker_get_quotes = lambda *_args, **_kwargs: [object()]
        fake_main._get_realtime_price = lambda _quote: (100.0, "盘中")
        fake_main._quote_object_for_price_type = lambda quote, _kind: quote
        fake_main._extract_quote_timestamp = lambda _quote: None
        fake_main._is_fresh_for_session = lambda *_args: False
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(HTTPException) as ctx:
                rt.trade_submit_order(
                    {"action": "buy", "symbol": "AAPL.US", "quantity": 1},
                    owner_id="alice",
                )

        self.assertEqual(503, ctx.exception.status_code)
        self.assertEqual("quote_unavailable_or_stale", ctx.exception.detail["reason"])
        self.assertEqual(0, fake_main.gateway_calls)
        self.assertEqual([], fake_main.risk_manager.quantities)

    def test_trade_submit_does_not_fallback_after_unknown_gateway_result(self):
        fake_main = _FakeMainForStockSubmit(
            gateway_result=(False, {"transport_error": True, "submission_outcome": "unknown", "error": "timeout"})
        )
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(HTTPException) as ctx:
                rt.trade_submit_order(
                    {"action": "buy", "symbol": "00939.HK", "quantity": 5600, "price": 10.0},
                    owner_id="alice",
                )

        self.assertEqual(503, ctx.exception.status_code)
        self.assertEqual("unknown", ctx.exception.detail["submission_outcome"])
        self.assertEqual(0, fake_main.direct_submit_calls)

    def test_trade_submit_rejects_quantity_smaller_than_lot(self):
        fake_main = _FakeMainForStockSubmit()
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(HTTPException) as ctx:
                rt.trade_submit_order(
                    {"action": "buy", "symbol": "00939.HK", "quantity": 99, "price": 10.0},
                    owner_id="alice",
                )

        self.assertEqual(400, ctx.exception.status_code)
        self.assertEqual("quantity_below_lot_size", ctx.exception.detail["error"])
        self.assertEqual([], fake_main.risk_manager.quantities)

    def test_trade_account_raises_structured_broker_connect_error(self):
        fake_main = _FakeMain()
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(Exception) as ctx:
                rt.trade_account(account_id="default", owner_id="alice")

        exc = ctx.exception
        self.assertEqual(503, getattr(exc, "status_code", None))
        detail = getattr(exc, "detail", None)
        self.assertIsInstance(detail, dict)
        self.assertEqual("broker_connect_error", detail.get("error"))
        self.assertEqual(2, fake_main.ensure_calls)
        self.assertEqual(1, len(fake_main.mark_calls))
        self.assertEqual(0, fake_main.throttle_calls)
        self.assertEqual([("default", "alice")], fake_main.reset_calls)

    def test_trade_account_recovers_stale_broker_context_before_breaker(self):
        fake_main = _FakeMain()
        calls = {"n": 0}

        def broker_get_account_balance(_tctx):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("ConnectionResetError: [WinError 10054]")
            return [SimpleNamespace(net_assets=1000, buy_power=500, currency="USD")]

        fake_main._is_longport_connect_error = lambda err: "connectionreseterror" in str(err).lower()
        fake_main.broker_get_account_balance = broker_get_account_balance
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.trade_account(account_id="default", owner_id="alice")

        self.assertEqual({"net_assets": 1000.0, "buy_power": 500.0, "cash": 500.0, "currency": "USD"}, out)
        self.assertEqual([], fake_main.mark_calls)
        self.assertEqual([("default", "alice")], fake_main.reset_calls)
        self.assertEqual(2, fake_main.ensure_calls)

    def test_trade_account_reports_missing_longbridge_token(self):
        fake_main = _FakeMainMissingToken()
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(Exception) as ctx:
                rt.trade_account(account_id="default", owner_id="alice")

        detail = getattr(ctx.exception, "detail", None)
        self.assertEqual(503, getattr(ctx.exception, "status_code", None))
        self.assertEqual("broker_connect_error", detail.get("error"))
        self.assertEqual("longbridge_access_token_missing", detail.get("reason"))
        self.assertIn("Access Token", detail.get("message"))

    def test_trade_account_does_not_retry_when_broker_connect_is_in_progress(self):
        fake_main = _FakeMain()
        fake_main._is_longport_connect_error = lambda err: "connect_in_progress" in str(err)
        fake_main.broker_get_account_balance = lambda _tctx: (_ for _ in ()).throw(RuntimeError("broker_connect_in_progress"))
        with patch("api.runtime_bridge._m", return_value=fake_main):
            with self.assertRaises(Exception) as ctx:
                rt.trade_account(account_id="default", owner_id="alice")

        detail = getattr(ctx.exception, "detail", None)
        self.assertEqual(503, getattr(ctx.exception, "status_code", None))
        self.assertEqual("broker_connect_in_progress", detail.get("reason"))
        self.assertEqual(1, fake_main.ensure_calls)
        self.assertEqual([], fake_main.mark_calls)
        self.assertEqual(0, fake_main.throttle_calls)

    def test_options_pnl_calendar_falls_back_to_local_logs_when_broker_breaker_open(self):
        fake_main = _FakeMainForPnlBreaker()
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.options_pnl_calendar(
                from_date="2026-06-01",
                to_date="2026-06-01",
                account_id="default",
                owner_id="alice",
            )

        self.assertIsNone(fake_main.seen_trade_ctx)
        self.assertEqual("2026-06-01", fake_main.seen_kwargs["from_date"])
        self.assertEqual("worker_logs", out["debug"]["execution_source"])
        self.assertTrue(out["debug"]["broker_connect_unavailable"])
        self.assertEqual("broker_connect_breaker_open", out["debug"]["broker_connect_error"]["reason"])

    def test_account_switch_stops_all_trading_workers_and_syncs_context(self):
        fake_main = _FakeMainForAccountSwitch()
        with (
            patch("api.runtime_bridge._m", return_value=fake_main),
            patch("api.services.account_routing.resolve_account_routing", return_value=SimpleNamespace(execution_account_id="new-account")),
            patch(
                "api.runtime_bridge._sync_trading_worker_configs_to_account",
                return_value=[{"module": "stock_options_swing", "status": "synced"}],
            ) as sync_configs,
        ):
            out = rt.setup_account_connect(account_id="new-account", owner_id="local")

        self.assertTrue(out["account_switched"])
        self.assertEqual("old-account", out["previous_default_account_id"])
        self.assertEqual("new-account", out["default_account_id"])
        self.assertEqual(
            {"auto_trader", "qqq_0dte", "qqq_1dte", "stock_options_swing"},
            set(fake_main.stop_calls),
        )
        sync_configs.assert_called_once_with(owner_id="local", account_id="new-account")
        self.assertEqual([{"module": "stock_options_swing", "status": "synced"}], out["synced_worker_configs"])

    def test_disconnect_last_account_stops_stock_options_swing_too(self):
        fake_main = _FakeMainForAccountSwitch()
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.setup_account_disconnect(account_id="new-account", owner_id="local")

        self.assertTrue(out["all_accounts_disconnected"])
        self.assertIn("stock_options_swing", set(fake_main.stop_calls))

    def test_delete_connected_account_removes_record_and_stops_workers_when_last_connected(self):
        fake_main = _FakeMainForAccountSwitch()
        fake_main.ACCOUNT_REGISTRY.accounts = {"new-account": True}
        fake_main.ACCOUNT_REGISTRY.default_account_id = "new-account"
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.setup_account_delete(account_id="new-account", owner_id="local")

        self.assertTrue(out["deleted"])
        self.assertTrue(out["was_connected"])
        self.assertEqual([], out["remaining_accounts"])
        self.assertIsNone(out["default_account_id"])
        self.assertIn("stock_options_swing", set(fake_main.stop_calls))

    def test_setup_accounts_does_not_recreate_default_when_empty(self):
        fake_main = _FakeMainForAccountSwitch()
        fake_main.ACCOUNT_REGISTRY.accounts = {}
        fake_main.ACCOUNT_REGISTRY.default_account_id = ""
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.setup_accounts(owner_id="local")

        self.assertTrue(out["ok"])
        self.assertEqual([], out["accounts"])
        self.assertIsNone(out["default_account_id"])

    def test_setup_account_detail_redacts_futu_trade_account(self):
        from api.brokers.base import BrokerCredentials

        fake_main = _FakeMainForAccountSwitch()
        fake_main.ACCOUNT_REGISTRY.get_account_record = lambda account_id, owner_id=None: SimpleNamespace(
            owner_id=owner_id,
            account_id=account_id,
            broker_provider="futu",
            is_default=True,
            status="registered",
            last_error=None,
            last_init_at=None,
            manual_disconnected=False,
            credentials=BrokerCredentials(
                "",
                "",
                "20609131",
                {
                    "opend_host": "127.0.0.1",
                    "opend_port": 11111,
                    "opend_encrypt": False,
                    "trade_market": "US",
                    "trade_env": "SIMULATE",
                    "security_firm": "FUTUSECURITIES",
                    "acc_id": "20609131",
                },
            ),
        )
        with patch("api.runtime_bridge._m", return_value=fake_main):
            out = rt.setup_account_detail(account_id="小富", owner_id="local")

        self.assertEqual("futu", out["account"]["broker_provider"])
        self.assertFalse(out["account"]["credentials"]["futu_opend_encrypt"])
        self.assertNotIn("futu_trade_acc_id", out["account"]["credentials"])
        self.assertTrue(out["account"]["credentials"]["futu_trade_acc_id_configured"])

    def test_start_worker_syncs_config_to_current_default_account_first(self):
        fake_main = _FakeMainForAccountSwitch()
        fake_main.ACCOUNT_REGISTRY.default_account_id = "new-account"
        fake_main.ACCOUNT_REGISTRY.get_account_record = lambda account_id=None, owner_id=None: SimpleNamespace(
            account_id=account_id or "new-account",
            broker_provider="longbridge",
            status="ready",
            manual_disconnected=False,
            quote_ctx=object(),
            trade_ctx=object(),
        )
        with (
            patch("api.runtime_bridge._m", return_value=fake_main),
            patch("api.services.account_routing.resolve_account_routing", return_value=SimpleNamespace(execution_account_id="new-account")),
            patch("api.runtime_bridge._sync_trading_worker_configs_to_account") as sync_configs,
            patch("api.runtime_bridge.stock_options_swing_config_get", return_value={"account_id": "new-account"}),
            patch("api.runtime_bridge.start_services", return_value={"ok": True, "started": {"stock_options_swing": "started"}}),
        ):
            out = rt.setup_start_services({"enable_stock_options_swing": True}, owner_id="local")

        self.assertTrue(out["ok"])
        sync_configs.assert_called_once_with(owner_id="local", account_id="new-account")

    def test_start_qqq_worker_reports_invalid_config_before_spawning(self):
        fake_main = _FakeMainForAccountSwitch()
        fake_main.ACCOUNT_REGISTRY.default_account_id = "new-account"
        invalid_config = {
            "account_id": "new-account",
            "strategy_config": {
                "strategy_variant": "multi_strategy",
                "multi_strategy_variants": "gamma_pro",
                "gamma_pro_entry_start_hhmm_et": "10:00",
                "gamma_pro_entry_end_hhmm_et": "12:30",
                "gamma_pro_afternoon_start_hhmm_et": "13:30",
                "gamma_pro_force_close_hhmm_et": "13:30",
            },
        }
        with (
            patch("api.runtime_bridge._m", return_value=fake_main),
            patch("api.runtime_bridge._sync_trading_worker_configs_to_account"),
            patch("api.runtime_bridge.qqq_0dte_live_worker_config_get", return_value=invalid_config),
            patch("api.runtime_bridge.start_services") as start_services_mock,
        ):
            with self.assertRaises(HTTPException) as raised:
                rt.setup_start_services({"enable_qqq_0dte_live": True}, owner_id="local")

        self.assertEqual(400, raised.exception.status_code)
        detail = raised.exception.detail
        self.assertEqual("qqq_worker_config_invalid", detail["error"])
        self.assertIn("13:30", detail["message"])
        self.assertIn("必须早于强制平仓时间", detail["message"])
        start_services_mock.assert_not_called()

    def test_stock_options_swing_config_allows_setup_l3_token(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            save_user_env(
                "local",
                {
                    "OPENCLAW_MCP_MAX_LEVEL": "L3",
                    "OPENCLAW_MCP_ALLOW_L3": "true",
                    "OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "test-l3-confirmation-token-0123456789abcdef",
                },
                root,
            )
            fake_main = SimpleNamespace(ROOT=str(root), HTTPException=HTTPException)
            with patch("api.runtime_bridge._m", return_value=fake_main):
                out = rt.stock_options_swing_config_put(
                    {
                        "dry_run": False,
                        "auto_submit_orders": True,
                        "live_submit_confirm": "CONFIRM_LIVE_AUTO_SUBMIT",
                    },
                    owner_id="local",
                )

        self.assertTrue(out["ok"])
        self.assertIsNone(out["config"].get("confirmation_token"))
        self.assertEqual("local_ui", out["config"].get("live_submit_confirmed_by"))

    def test_auto_trading_module_start_surfaces_worker_failure(self):
        fake_main = SimpleNamespace(HTTPException=HTTPException)
        with (
            patch("api.runtime_bridge._m", return_value=fake_main),
            patch(
                "api.runtime_bridge.setup_start_services",
                return_value={"ok": True, "started": {"enable_stock_options_swing": "worker_exited:1"}},
            ),
        ):
            with self.assertRaises(HTTPException) as raised:
                rt.auto_trading_module_start("options-swing", owner_id="local")

        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("worker_start_failed", raised.exception.detail["error"])
        self.assertEqual("worker_exited:1", raised.exception.detail["start_result"])

    def test_auto_trading_option_module_lifecycle_targets_only_selected_instance(self):
        fake_main = SimpleNamespace(HTTPException=HTTPException)
        with patch("api.runtime_bridge._m", return_value=fake_main), patch(
            "api.runtime_bridge.setup_start_services",
            return_value={"ok": True, "started": {"qqq_1dte_live": "started", "qqq_0dte_live": "skipped"}},
        ) as start_services, patch(
            "api.runtime_bridge.setup_stop_services",
            return_value={"ok": True, "stopped": {"qqq_1dte_live": "stopped", "qqq_0dte_live": "skipped"}},
        ) as stop_services, patch(
            "api.runtime_bridge.auto_trading_module_status",
            return_value={"module": {"id": "options-1dte", "running": False}},
        ), patch(
            "api.runtime_bridge._auto_trading_module_status_from_services",
            return_value={"id": "options-1dte", "running": False},
        ):
            rt.auto_trading_module_start("options-1dte", owner_id="local")
            rt.auto_trading_module_stop("options-1dte", owner_id="local")

        start_payload = start_services.call_args.args[0]
        stop_payload = stop_services.call_args.args[0]
        self.assertTrue(start_payload["enable_qqq_1dte_live"])
        self.assertFalse(start_payload["enable_qqq_0dte_live"])
        self.assertTrue(stop_payload["stop_qqq_1dte_live"])
        self.assertFalse(stop_payload["stop_qqq_0dte_live"])


if __name__ == "__main__":
    unittest.main()
