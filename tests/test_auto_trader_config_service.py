import unittest
from unittest.mock import Mock

from api.services.auto_trader_config_service import (
    apply_agent_policy_update,
    apply_auto_trader_config_update,
    apply_template_with_sync,
    build_auto_trader_status_response,
    import_config_with_rollback,
    rollback_config_with_sync,
)


class TestAutoTraderConfigService(unittest.TestCase):
    def _sync_worker(self):
        return Mock(side_effect=AssertionError("config updates must not auto-start or sync worker"))

    def test_config_update_does_not_call_worker_sync(self):
        update_config = Mock(return_value={"enabled": True, "auto_execute": True})

        out = apply_auto_trader_config_update(
            payload={"enabled": True, "auto_execute": True},
            update_config=update_config,
            sync_worker=self._sync_worker(),
        )

        update_config.assert_called_once()
        self.assertEqual("manual_start_required", out["worker_sync"])
        self.assertEqual("not_started_by_config_change", out["worker_supervisor"])

    def test_pair_live_execution_requires_and_accepts_explicit_safety_opt_in(self):
        payload = {
            "pair_mode": True,
            "auto_execute": True,
            "pair_mode_allow_auto_execute": True,
        }
        update_config = Mock(return_value=payload)

        out = apply_auto_trader_config_update(
            payload=payload,
            update_config=update_config,
            sync_worker=self._sync_worker(),
        )

        update_config.assert_called_once_with(payload)
        self.assertFalse(out["pair_mode_execution_forced_off"])
        self.assertTrue(out["config"]["auto_execute"])

    def test_agent_policy_update_does_not_call_worker_sync(self):
        out = apply_agent_policy_update(
            raw_payload={"top_n": 5},
            current_config={},
            validate_update=lambda payload, _current: (payload, []),
            locked_fields=set(),
            allowed_field_rules={"top_n": {}},
            update_config=lambda payload: dict(payload),
            sync_worker=self._sync_worker(),
        )

        self.assertEqual(["top_n"], out["applied_fields"])
        self.assertEqual("manual_start_required", out["worker_sync"])

    def test_template_import_and_rollback_do_not_call_worker_sync(self):
        sync_worker = self._sync_worker()

        template_out = apply_template_with_sync(
            template_name="trend",
            apply_template=lambda _name: {"enabled": True},
            sync_worker=sync_worker,
        )
        import_out = import_config_with_rollback(
            config_obj={"enabled": True},
            current_config={"enabled": False},
            validate_import_config=lambda cfg: dict(cfg),
            update_config=lambda payload: dict(payload),
            sync_worker=sync_worker,
        )
        rollback_out = rollback_config_with_sync(
            backup_id="bk1",
            rollback_config=lambda _backup_id: {"enabled": True},
            sync_worker=sync_worker,
        )

        self.assertEqual("manual_start_required", template_out["worker_sync"])
        self.assertEqual("manual_start_required", import_out["worker_sync"])
        self.assertEqual("manual_start_required", rollback_out["worker_sync"])

    def test_status_uses_owner_scoped_worker_signal_counts(self):
        out = build_auto_trader_status_response(
            status={
                "total_signals": 2,
                "pending_signals": 0,
                "submitted_signals": 2,
                "executed_signals": 0,
                "positions_available": False,
            },
            runtime={
                "worker_running": True,
                "status": {
                    "total_signals": 11,
                    "pending_signals": 9,
                    "submitted_signals": 1,
                    "executed_signals": 1,
                    "positions_available": True,
                    "positions_unavailable_reason": "",
                },
            },
            research={},
            config={},
        )

        self.assertEqual(11, out["total_signals"])
        self.assertEqual(9, out["pending_signals"])
        self.assertEqual(1, out["submitted_signals"])
        self.assertEqual(1, out["executed_signals"])
        self.assertTrue(out["positions_available"])


if __name__ == "__main__":
    unittest.main()
