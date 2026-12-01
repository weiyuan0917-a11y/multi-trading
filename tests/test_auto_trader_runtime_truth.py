import os
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MCP_DIR = os.path.join(ROOT, "mcp_server")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)

from api import main


def _runtime_snapshot(updated_at: str) -> dict:
    return {
        "pid": 14968,
        "updated_at": updated_at,
        "worker_running": True,
        "status": {"running": True, "daily_trade_count": 2},
        "scheduler": {"scan_in_progress": True, "scan_started_at": updated_at},
        "last_scan_summary": {"scan_time": updated_at, "created_signals": 0},
    }


class TestAutoTraderRuntimeTruth(unittest.TestCase):
    def _status(self, worker: dict, *, pid_alive: bool, pid_matches: bool) -> dict:
        with patch.object(main, "_read_json_file", side_effect=[{}, worker]), patch.object(
            main, "read_pid_file", return_value=14968
        ), patch.object(main, "is_pid_alive", return_value=pid_alive), patch.object(
            main, "_is_auto_trader_worker_script_pid", return_value=pid_matches
        ), patch.object(main, "_is_auto_trader_supervisor_running", return_value=False), patch.dict(
            os.environ, {"AUTO_TRADER_RUNTIME_MAX_AGE_SECONDS": "180"}, clear=False
        ):
            return main._auto_trader_runtime_status()

    def test_dead_pid_overrides_stale_runtime_running_flags(self):
        raw = _runtime_snapshot((datetime.now() - timedelta(days=3)).isoformat())

        out = self._status(raw, pid_alive=False, pid_matches=False)

        self.assertFalse(out["worker_running"])
        self.assertIsNone(out["worker_pid"])
        self.assertEqual(14968, out["last_worker_pid"])
        self.assertTrue(out["worker_runtime_stale"])
        self.assertFalse(out["worker"]["worker_running"])
        self.assertFalse(out["worker_status"]["running"])
        self.assertFalse(out["scheduler"]["scan_in_progress"])
        self.assertTrue(out["worker"]["worker_reported_running"])

    def test_live_matching_pid_with_fresh_heartbeat_is_running(self):
        raw = _runtime_snapshot(datetime.now().isoformat())

        out = self._status(raw, pid_alive=True, pid_matches=True)

        self.assertTrue(out["worker_running"])
        self.assertEqual(14968, out["worker_pid"])
        self.assertTrue(out["worker_heartbeat_fresh"])
        self.assertFalse(out["worker_runtime_stale"])

    def test_stale_heartbeat_marks_live_pid_not_running(self):
        raw = _runtime_snapshot((datetime.now() - timedelta(minutes=10)).isoformat())

        out = self._status(raw, pid_alive=True, pid_matches=True)

        self.assertFalse(out["worker_running"])
        self.assertTrue(out["worker_process_alive"])
        self.assertTrue(out["worker_pid_matches"])
        self.assertFalse(out["worker_heartbeat_fresh"])
        self.assertTrue(out["worker_runtime_stale"])

    def test_account_context_matches_aggregate_worker_runtime(self):
        runtime = {
            "worker": {
                "owner_id": "local",
                "account_id": "阿特修罗",
                "broker_provider": "longbridge",
            }
        }
        context = {
            "owner_id": "local",
            "account_id": "阿特修罗",
            "broker_provider": "longbridge",
        }

        self.assertTrue(main._runtime_matches_account_context(runtime, context))

    def test_account_context_rejects_different_aggregate_worker_account(self):
        runtime = {
            "worker": {
                "owner_id": "local",
                "account_id": "另一账户",
                "broker_provider": "longbridge",
            }
        }
        context = {
            "owner_id": "local",
            "account_id": "阿特修罗",
            "broker_provider": "longbridge",
        }

        self.assertFalse(main._runtime_matches_account_context(runtime, context))

    def test_boot_resume_uses_only_single_enabled_owner(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = os.path.join(td, "data", "auto_trader", "unitowner")
            os.makedirs(cfg_dir, exist_ok=True)
            with open(os.path.join(cfg_dir, "auto_trader_config.json"), "w", encoding="utf-8") as f:
                json.dump({"enabled": True}, f)
            with patch.object(main, "ROOT", td), patch.object(main, "_effective_market_owner_id", return_value=None):
                self.assertEqual(["unitowner"], main._auto_trader_boot_resume_owners())

    def test_boot_resume_requires_explicit_second_switch(self):
        with patch.dict(os.environ, {"AUTO_TRADER_AUTOSTART_ON_API_BOOT": "true"}, clear=False):
            os.environ.pop("AUTO_TRADER_RESUME_ON_BOOT", None)
            self.assertFalse(main._auto_trader_boot_resume_enabled())
        with patch.dict(
            os.environ,
            {"AUTO_TRADER_AUTOSTART_ON_API_BOOT": "true", "AUTO_TRADER_RESUME_ON_BOOT": "true"},
            clear=False,
        ):
            self.assertTrue(main._auto_trader_boot_resume_enabled())

    def test_boot_resume_refuses_ambiguous_enabled_owners(self):
        with tempfile.TemporaryDirectory() as td:
            for owner in ("owner_a", "owner_b"):
                cfg_dir = os.path.join(td, "data", "auto_trader", owner)
                os.makedirs(cfg_dir, exist_ok=True)
                with open(os.path.join(cfg_dir, "auto_trader_config.json"), "w", encoding="utf-8") as f:
                    json.dump({"enabled": True}, f)
            with patch.object(main, "ROOT", td), patch.object(main, "_effective_market_owner_id", return_value=None):
                self.assertEqual([], main._auto_trader_boot_resume_owners())


if __name__ == "__main__":
    unittest.main()
