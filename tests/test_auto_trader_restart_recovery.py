import os
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, tzinfo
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

from api.auto_trader import (
    AutoTraderService,
    auto_trader_worker_positions_path,
    _load_worker_positions_ledger,
    load_latest_scan_audit,
    prune_persisted_signals,
    record_worker_position_fill,
)

zoneinfo.ZoneInfo = _ORIGINAL_ZONEINFO


class TestAutoTraderRestartRecovery(unittest.TestCase):
    def setUp(self):
        import api.auto_trader as auto_trader_mod

        self._td = tempfile.TemporaryDirectory()
        self._patches = [
            patch.dict(
                os.environ,
                {
                    "AUTO_TRADER_OWNER_ID": "unitowner",
                    "X_MT_LOCAL_OWNER": "unitowner",
                    "AUTO_TRADER_ACCOUNT_ID": "unit-account",
                    "AUTO_TRADER_BROKER_PROVIDER": "longbridge",
                },
                clear=False,
            ),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SIGNALS_PERSIST_FILE",
                os.path.join(self._td.name, "signals.json"),
            ),
            patch.object(auto_trader_mod, "_ROOT", self._td.name),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SCAN_COUNTER_FILE",
                os.path.join(self._td.name, "scan_counter.json"),
            ),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_OPEN_STATE_FILE",
                os.path.join(self._td.name, "open_state.json"),
            ),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SCOPED_OPEN_STATE_DIR",
                os.path.join(self._td.name, "scoped_state"),
            ),
            patch.object(
                auto_trader_mod,
                "AUTO_TRADER_SIGNALS_ARCHIVE_FILE",
                os.path.join(self._td.name, "signals_archive.json"),
            ),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._td.cleanup()

    def _make_service(self, positions_rows, execute_trade):
        cfg_file = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        cfg_file.close()
        os.unlink(cfg_file.name)
        return AutoTraderService(
            fetch_bars=lambda *_args, **_kwargs: [],
            quote_last=lambda *_args, **_kwargs: {"last": 10.0},
            send_feishu=lambda *_args, **_kwargs: True,
            execute_trade=execute_trade,
            get_positions=lambda: {"positions": list(positions_rows)},
            get_account=lambda: {"net_assets": 100000.0, "buy_power": 100000.0},
            config_path=cfg_file.name,
        )

    def test_auto_execute_persists_signal_and_open_state(self):
        positions = [{"symbol": "AAPL.US", "quantity": 1, "current_price": 10.5, "cost_price": 10.0}]

        def execute_trade(*_args, **_kwargs):
            return {"success": True, "order_id": "OID-1"}

        service = self._make_service(positions, execute_trade)
        signal = service._create_and_execute_signal(
            "buy",
            "AAPL.US",
            {"strategy": "unit", "strategy_label": "unit", "composite_score": 1.0},
            1,
        )

        self.assertEqual("submitted", signal["status"])
        self.assertEqual("OID-1", signal["order_id"])
        rows = service.list_signals(status="submitted")
        self.assertTrue(any(str(r.get("symbol")) == "AAPL.US" for r in rows))
        status = service.get_status()
        restored = status.get("restored_open_positions") or []
        self.assertEqual([], restored)
        self.assertFalse(os.path.exists(os.path.join(self._td.name, "open_state.json")))

    def test_restore_open_positions_on_boot_only_accepts_worker_managed_positions(self):
        positions = [
            {"symbol": "AAPL.US", "quantity": 2, "current_price": 11.0, "cost_price": 10.0},
            {"symbol": "MSFT.US", "quantity": 3, "current_price": 21.0, "cost_price": 20.0},
        ]

        def execute_trade(*_args, **_kwargs):
            return {
                "success": True,
                "order_id": "OID-1",
                "status": "Filled",
                "filled_quantity": 2,
                "avg_fill_price": 10.0,
            }

        service1 = self._make_service(positions, execute_trade)
        service1._create_and_execute_signal(
            "buy",
            "AAPL.US",
            {"strategy": "unit", "strategy_label": "unit", "composite_score": 1.0},
            2,
        )
        ledger = _load_worker_positions_ledger(auto_trader_worker_positions_path())
        self.assertEqual(2, ledger["positions"]["AAPL.US"]["quantity"])
        status1 = service1.get_status()
        restored1 = status1.get("restored_open_positions") or []
        self.assertEqual(["AAPL.US"], [r["symbol"] for r in restored1])

        service2 = self._make_service(positions, execute_trade)
        status2 = service2.get_status()
        restored2 = status2.get("restored_open_positions") or []
        meta2 = status2.get("restored_open_positions_meta") or {}
        self.assertEqual(["AAPL.US"], [r["symbol"] for r in restored2])
        self.assertEqual("snapshot", meta2.get("source"))

    def test_worker_fill_ledger_is_idempotent_and_tracks_partial_sells(self):
        context = {"owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge"}
        buy = {
            **context, "signal_id": "AT-BUY", "symbol": "AAPL.US", "action": "buy",
            "status": "partially_filled", "order_id": "OID-BUY", "quantity": 100,
            "filled_quantity": 40, "avg_fill_price": 10.0,
        }
        self.assertEqual(40, record_worker_position_fill(buy)["position_quantity"])
        self.assertFalse(record_worker_position_fill(buy)["changed"])
        self.assertFalse(record_worker_position_fill({**buy, "signal_id": "AT-DUPLICATE"})["changed"])
        buy.update(status="executed", filled_quantity=100, avg_fill_price=11.0)
        self.assertEqual(100, record_worker_position_fill(buy)["position_quantity"])

        sell = {
            **context, "signal_id": "AT-SELL", "symbol": "AAPL.US", "action": "sell",
            "status": "partially_filled", "order_id": "OID-SELL", "quantity": 100,
            "filled_quantity": 25, "avg_fill_price": 12.0,
        }
        self.assertEqual(75, record_worker_position_fill(sell)["position_quantity"])
        self.assertFalse(record_worker_position_fill(sell)["changed"])
        ledger = _load_worker_positions_ledger(auto_trader_worker_positions_path())
        self.assertEqual(75, ledger["positions"]["AAPL.US"]["quantity"])
        self.assertEqual(11.0, ledger["positions"]["AAPL.US"]["cost_price"])
        self.assertEqual(3, len(ledger["events"]))
        sell.update(status="executed", filled_quantity=100)
        self.assertEqual(0, record_worker_position_fill(sell)["position_quantity"])
        self.assertNotIn("AAPL.US", _load_worker_positions_ledger(auto_trader_worker_positions_path())["positions"])

    def test_worker_ledger_survives_missing_signals_and_caps_mixed_position(self):
        context = {"owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge"}
        record_worker_position_fill({
            **context, "signal_id": "AT-BUY", "symbol": "AAPL.US", "action": "buy",
            "status": "executed", "order_id": "OID-BUY", "order_status": "Filled",
            "quantity": 2, "filled_quantity": 2, "avg_fill_price": 10.0,
        })
        positions = [{"symbol": "AAPL.US", "quantity": 5, "current_price": 11.0, "cost_price": 10.0}]
        service = self._make_service(positions, lambda *_args, **_kwargs: {"success": False})
        self.assertEqual(2, service._build_worker_managed_open_positions()[0]["quantity"])
        self.assertEqual(2, service.get_status()["restored_open_positions"][0]["quantity"])
        with patch.dict(os.environ, {"AUTO_TRADER_ACCOUNT_ID": "other-account"}):
            self.assertEqual({}, _load_worker_positions_ledger(auto_trader_worker_positions_path())["positions"])

    def test_worker_ledger_rejects_wrong_account_and_unfilled_order(self):
        context = {"owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge"}
        signal = {
            **context, "signal_id": "AT-BUY", "symbol": "AAPL.US", "action": "buy",
            "status": "submitted", "order_id": "OID-BUY", "quantity": 100,
        }
        self.assertEqual("no_fill", record_worker_position_fill(signal)["reason"])
        signal.update(filled_quantity=10, account_id="other-account")
        self.assertEqual("account_context_mismatch", record_worker_position_fill(signal)["reason"])
        self.assertEqual({}, _load_worker_positions_ledger(auto_trader_worker_positions_path())["positions"])

    def test_invalid_worker_ledger_is_not_overwritten(self):
        path = auto_trader_worker_positions_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("{invalid")
        result = record_worker_position_fill({
            "owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge",
            "signal_id": "AT-BUY", "symbol": "AAPL.US", "action": "buy",
            "status": "executed", "quantity": 1, "filled_quantity": 1,
        })
        self.assertEqual("worker_ledger_read_failed", result["reason"])
        with open(path, "r", encoding="utf-8") as handle:
            self.assertEqual("{invalid", handle.read())

    def test_worker_ledger_paths_separate_non_ascii_account_names(self):
        first = auto_trader_worker_positions_path("unitowner", "阿特修罗", "longbridge")
        second = auto_trader_worker_positions_path("unitowner", "另一账户", "longbridge")
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, auto_trader_worker_positions_path("unitowner", "阿特修罗", "otherbroker"))
        self.assertNotEqual(first, auto_trader_worker_positions_path("otherowner", "阿特修罗", "longbridge"))
        self.assertTrue(first.endswith(".json"))

    def test_position_panel_uses_worker_ledger_without_signals(self):
        import api.runtime_bridge as runtime_bridge

        context = {"owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge"}
        record_worker_position_fill({
            **context, "signal_id": "AT-BUY", "symbol": "AAPL.US", "action": "buy",
            "status": "executed", "order_id": "OID-BUY", "order_status": "Filled",
            "quantity": 2, "filled_quantity": 2, "avg_fill_price": 10.0,
        })
        worker_ledger = _load_worker_positions_ledger(auto_trader_worker_positions_path())
        with (
            patch.object(runtime_bridge, "_auto_trader_status_context", return_value=context),
            patch.object(runtime_bridge, "_load_auto_trader_worker_positions", return_value=worker_ledger),
            patch.object(runtime_bridge, "_load_auto_trader_managed_positions", return_value={"positions": {}}),
            patch.object(runtime_bridge, "_load_auto_trader_config_for_position_management", return_value={}),
            patch.object(runtime_bridge, "load_persisted_signals", return_value=[]),
            patch.object(runtime_bridge, "trade_positions", return_value={"positions": [
                {"symbol": "AAPL.US", "quantity": 2, "cost_price": 10.0, "current_price": 11.0},
            ]}),
        ):
            snapshot = runtime_bridge.auto_trader_position_management_snapshot("unitowner")
        self.assertEqual("worker_managed", snapshot["items"][0]["management_state"])
        self.assertEqual("ok", snapshot["items"][0]["reconciliation_status"])

    def test_closed_worker_ledger_cannot_be_revived_by_old_signal(self):
        import api.runtime_bridge as runtime_bridge

        context = {"owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge"}
        for action in ("buy", "sell"):
            record_worker_position_fill({
                **context, "signal_id": f"AT-{action.upper()}", "symbol": "AAPL.US",
                "action": action, "status": "executed", "order_id": f"OID-{action.upper()}",
                "order_status": "Filled", "quantity": 2, "filled_quantity": 2,
            })
        old_buy = {
            **context, "signal_id": "AT-OLD", "symbol": "AAPL.US", "action": "buy",
            "status": "executed", "quantity": 2,
        }
        with (
            patch.object(runtime_bridge, "_auto_trader_status_context", return_value=context),
            patch.object(runtime_bridge, "_load_auto_trader_worker_positions", return_value=_load_worker_positions_ledger(auto_trader_worker_positions_path())),
            patch.object(runtime_bridge, "load_persisted_signals", return_value=[old_buy]),
        ):
            self.assertEqual(set(), runtime_bridge._worker_managed_symbols_from_signal_store("unitowner"))

    def test_old_snapshot_cannot_restore_a_closed_worker_position(self):
        context = {"owner_id": "unitowner", "account_id": "unit-account", "broker_provider": "longbridge"}
        buy = {
            **context, "signal_id": "AT-BUY", "symbol": "AAPL.US", "action": "buy",
            "status": "executed", "quantity": 2, "filled_quantity": 2,
        }
        record_worker_position_fill(buy)
        positions = [{"symbol": "AAPL.US", "quantity": 2, "cost_price": 10.0}]
        service1 = self._make_service(positions, lambda *_args, **_kwargs: {"success": False})
        service1._persist_open_positions_snapshot()
        record_worker_position_fill({
            **context, "signal_id": "AT-SELL", "symbol": "AAPL.US", "action": "sell",
            "status": "executed", "quantity": 2, "filled_quantity": 2,
        })
        service2 = self._make_service(positions, lambda *_args, **_kwargs: {"success": False})
        self.assertEqual([], service2.get_status()["restored_open_positions"])

    def test_dry_run_position_persists_and_can_be_closed_after_restart(self):
        from api.engine.types import ExitDecision

        service1 = self._make_service([], lambda *_args, **_kwargs: {"success": True, "order_id": "unused"})
        buy = service1._create_simulated_signal(
            "buy",
            "AAPL.US",
            {"strategy": "unit", "strategy_label": "Unit", "composite_score": 1.0},
            2,
            reason="dry_run_buy_signal",
        )
        self.assertEqual(2, buy["position_after_quantity"])
        self.assertEqual(2, service1.get_status()["simulated_open_positions"][0]["quantity"])

        service2 = self._make_service([], lambda *_args, **_kwargs: {"success": True, "order_id": "unused"})
        service2.update_config(
            {
                "auto_sell_enabled": True,
                "auto_execute": True,
                "dry_run_mode": True,
                "strategies": ["unit"],
                "universe": {"us": []},
            }
        )
        service2.screen_strong_stocks = lambda *_args, **_kwargs: []
        service2.score_strategies = lambda **_kwargs: [
            {"strategy": "unit", "strategy_label": "Unit", "composite_score": 1.0}
        ]
        service2._can_open_symbol_now_verbose = lambda *_args, **_kwargs: (True, "", [])

        class _Pipeline:
            def evaluate_exit(self, _ctx, _position):
                return ExitDecision(True, "take_profit", "unit", 100, {"exit_trace": []})

        service2._pipeline = _Pipeline()
        summary = service2.run_scan_once()

        self.assertEqual(1, summary["created_signals"])
        sell = summary["created"][0]
        self.assertEqual("sell", sell["action"])
        self.assertEqual("simulated", sell["status"])
        self.assertEqual(2, sell["filled_quantity"])
        self.assertEqual(0, sell["position_after_quantity"])
        self.assertEqual([], service2.get_status()["simulated_open_positions"])
        self.assertCountEqual(["sell", "buy"], [row["action"] for row in service2.list_signals(status="simulated")])

    def test_prune_persisted_signals_archives_old_terminal_rows(self):
        import api.auto_trader as auto_trader_mod

        old = (datetime.now() - timedelta(days=30)).isoformat()
        recent = datetime.now().isoformat()
        payload = {
            "signals": [
                {
                    "signal_id": "AT-OLD",
                    "status": "executed",
                    "created_at": old,
                    "updated_at": old,
                    "symbol": "AAPL.US",
                    "action": "buy",
                    "quantity": 1,
                    "owner_id": "unitowner",
                    "account_id": "unit-account",
                    "broker_provider": "longbridge",
                },
                {
                    "signal_id": "AT-RECENT",
                    "status": "executed",
                    "created_at": recent,
                    "updated_at": recent,
                    "symbol": "MSFT.US",
                    "action": "buy",
                    "quantity": 1,
                    "owner_id": "unitowner",
                    "account_id": "unit-account",
                    "broker_provider": "longbridge",
                },
            ]
        }
        with open(auto_trader_mod.AUTO_TRADER_SIGNALS_PERSIST_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f)

        result = prune_persisted_signals(reason="unit")

        self.assertEqual(1, result["archived_count"])
        with open(auto_trader_mod.AUTO_TRADER_SIGNALS_PERSIST_FILE, "r", encoding="utf-8") as f:
            main = json.load(f)
        self.assertEqual(["AT-RECENT"], [r["signal_id"] for r in main["signals"]])
        with open(auto_trader_mod.AUTO_TRADER_SIGNALS_ARCHIVE_FILE, "r", encoding="utf-8") as f:
            archive = json.load(f)
        self.assertEqual(["AT-OLD"], [r["signal_id"] for r in archive["signals"]])

    def test_scan_audit_survives_worker_recovery(self):
        service = self._make_service([], lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})
        service._persist_scan_audit(
            {
                "scan_time": "2026-08-16T09:30:00",
                "scan_round_market": "us",
                "strong_count": 8,
                "buy_scan_target_count": 8,
                "created_signals": 0,
                "executed_signals": 0,
                "failed_signals": 0,
                "daily_trade_count": 0,
                "skipped": {"no_signal": 8},
                "no_signal_diagnostics": {"top_reason": "no_breakout"},
                "decision_log": [{"symbol": "AAPL.US", "reason": "entry_miss:no_breakout"}],
            }
        )

        restored = load_latest_scan_audit("unitowner", "unit-account", "longbridge")

        self.assertEqual("2026-08-16T09:30:00", restored.get("scan_time"))
        self.assertEqual("no_breakout", restored.get("no_signal_diagnostics", {}).get("top_reason"))

    def test_restart_keeps_unknown_submission_even_after_signal_expiry(self):
        import api.auto_trader as auto_trader_mod

        old = (datetime.now() - timedelta(days=2)).isoformat()
        with open(auto_trader_mod.AUTO_TRADER_SIGNALS_PERSIST_FILE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "signals": [
                        {
                            "signal_id": "AT-UNKNOWN-RESTART",
                            "status": "submission_unknown",
                            "created_at": old,
                            "updated_at": old,
                            "expires_at": old,
                            "symbol": "AAPL.US",
                            "action": "buy",
                            "quantity": 1,
                            "owner_id": "unitowner",
                            "account_id": "unit-account",
                            "broker_provider": "longbridge",
                        }
                    ]
                },
                f,
            )

        service = self._make_service([], lambda *_args, **_kwargs: {"success": True, "order_id": "OID"})

        restored = service.get_signal("AT-UNKNOWN-RESTART")
        self.assertIsNotNone(restored)
        self.assertEqual("submission_unknown", restored["status"])


if __name__ == "__main__":
    unittest.main()
