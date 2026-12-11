import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import api.services.trade_safety as trade_safety
from api.services.trade_safety import TradeSafetyBlocked


class TestTradeSafety(unittest.TestCase):
    def setUp(self):
        trade_safety._RECENT_ORDER_KEYS.clear()
        self._old_env = dict(os.environ)
        self._tmp = tempfile.NamedTemporaryFile(delete=False)
        self._tmp.close()
        os.environ["TRADE_AUDIT_LOG_FILE"] = self._tmp.name
        self._db = tempfile.NamedTemporaryFile(delete=False)
        self._db.close()
        os.unlink(self._db.name)
        os.environ["TRADE_IDEMPOTENCY_DB_PATH"] = self._db.name
        trade_safety._SUBMISSION_CONTEXT.clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._old_env)
        trade_safety._RECENT_ORDER_KEYS.clear()
        trade_safety._SUBMISSION_CONTEXT.clear()
        try:
            os.unlink(self._tmp.name)
        except OSError:
            pass
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._db.name + suffix)
            except OSError:
                pass

    def test_tick_rejection_is_persisted_without_replaying_request(self):
        import sqlite3
        from longbridge.openapi import ErrorKind, OpenApiException

        error = OpenApiException(ErrorKind.OpenApi, 602035, None, "invalid tick")
        self.assertTrue(trade_safety.is_broker_price_rejection(error))
        self.assertFalse(trade_safety.is_broker_price_rejection(TimeoutError("602035")))
        with patch.dict(os.environ, {"TRADE_DRY_RUN": "0", "TRADE_KILL_SWITCH": "0"}):
            args = dict(symbol="SQQQ.US", side="buy", submitted_quantity=20,
                        order_type="limit", time_in_force="day", client_request_id="test-reject")
            key, _ = trade_safety.guard_before_submit_order(**args)
            trade_safety.record_submit_error(key, error)
            with sqlite3.connect(self._db.name) as db:
                self.assertEqual(db.execute("SELECT status FROM order_idempotency").fetchone()[0], "rejected")
            with self.assertRaises(TradeSafetyBlocked):
                trade_safety.guard_before_submit_order(**args)

    def test_kill_switch_blocks_submit(self):
        os.environ["TRADE_KILL_SWITCH"] = "1"
        with self.assertRaises(TradeSafetyBlocked) as ctx:
            trade_safety.guard_before_submit_order(
                symbol="AAPL.US",
                side="buy",
                submitted_quantity=1,
                order_type="MO",
                time_in_force="Day",
            )
        self.assertEqual("live_trading_kill_switch_enabled", ctx.exception.reason)

    def test_dry_run_returns_order_like_response(self):
        os.environ["TRADE_DRY_RUN"] = "1"
        _key, resp = trade_safety.guard_before_submit_order(
            symbol="AAPL.US",
            side="buy",
            submitted_quantity=1,
            order_type="MO",
            time_in_force="Day",
        )
        self.assertIsNotNone(resp)
        self.assertTrue(resp.dry_run)
        self.assertTrue(resp.order_id.startswith("DRYRUN-"))

    @patch.dict(os.environ, {"TRADE_IDEMPOTENCY_WINDOW_SECONDS": "30"}, clear=False)
    def test_duplicate_window_blocks_same_order(self):
        kwargs = {
            "symbol": "AAPL.US",
            "side": "buy",
            "submitted_quantity": 1,
            "order_type": "MO",
            "time_in_force": "Day",
        }
        trade_safety.guard_before_submit_order(**kwargs)
        with self.assertRaises(TradeSafetyBlocked) as ctx:
            trade_safety.guard_before_submit_order(**kwargs)
        self.assertEqual("submission_outcome_unknown", ctx.exception.reason)

    def test_idempotent_request_returns_existing_order_and_checks_payload(self):
        kwargs = {
            "symbol": "AAPL.US",
            "side": "buy",
            "submitted_quantity": 2,
            "order_type": "limit",
            "time_in_force": "Day",
            "submitted_price": "100",
            "execution_scope": "longbridge:alice:acct-1",
            "client_request_id": "signal-confirm-1",
        }
        key, replay = trade_safety.guard_before_submit_order(**kwargs)
        self.assertIsNone(replay)
        trade_safety.record_submit_result(key, type("Resp", (), {"order_id": "broker-123"})())

        replay_key, replay = trade_safety.guard_before_submit_order(**kwargs)
        expected_fingerprint = trade_safety._order_fingerprint(
            symbol=kwargs["symbol"], side=kwargs["side"], submitted_quantity=kwargs["submitted_quantity"],
            order_type=kwargs["order_type"], time_in_force=kwargs["time_in_force"], submitted_price=kwargs["submitted_price"]
        )
        self.assertEqual(expected_fingerprint, replay_key)
        self.assertEqual("broker-123", replay.order_id)
        with self.assertRaises(TradeSafetyBlocked) as ctx:
            trade_safety.guard_before_submit_order(**{**kwargs, "submitted_quantity": 3})
        self.assertEqual("idempotency_key_payload_conflict", ctx.exception.reason)

    def test_same_order_is_account_scoped(self):
        base = {
            "symbol": "AAPL.US", "side": "buy", "submitted_quantity": 1,
            "order_type": "MO", "time_in_force": "Day", "client_request_id": "same-client-key",
        }
        first, _ = trade_safety.guard_before_submit_order(**base, execution_scope="longbridge:alice:acct-1")
        second, replay = trade_safety.guard_before_submit_order(**base, execution_scope="longbridge:alice:acct-2")
        self.assertIsNone(replay)
        self.assertNotEqual(first, second)

    def test_audit_failure_blocks_before_order_and_result_failure_keeps_order_id(self):
        kwargs = {
            "symbol": "AAPL.US", "side": "buy", "submitted_quantity": 1,
            "order_type": "MO", "time_in_force": "Day", "execution_scope": "provider:owner:account",
            "client_request_id": "audit-failure-request",
        }
        with patch.object(trade_safety, "append_trade_audit", return_value=False):
            with self.assertRaises(TradeSafetyBlocked) as ctx:
                trade_safety.guard_before_submit_order(**kwargs)
            self.assertEqual("trade_audit_unavailable", ctx.exception.reason)
        key, replay = trade_safety.guard_before_submit_order(**kwargs)
        self.assertIsNone(replay)
        with patch.object(trade_safety, "append_trade_audit", return_value=False):
            trade_safety.record_submit_result(key, type("Resp", (), {"order_id": "accepted-456"})())
        replay_key, existing = trade_safety.guard_before_submit_order(**kwargs)
        self.assertEqual("accepted-456", existing.order_id)

    def test_dry_run_replay_preserves_dry_run_state(self):
        kwargs = {
            "symbol": "AAPL.US", "side": "buy", "submitted_quantity": 1,
            "order_type": "MO", "time_in_force": "Day", "execution_scope": "p:o:a",
            "client_request_id": "dry-run-request",
        }
        os.environ["TRADE_DRY_RUN"] = "1"
        key, first = trade_safety.guard_before_submit_order(**kwargs)
        trade_safety.record_submit_result(key, first)
        _replay_key, replay = trade_safety.guard_before_submit_order(**kwargs)
        self.assertTrue(replay.dry_run)
        self.assertTrue(replay.idempotent_replay)

    def test_missing_order_id_is_persisted_as_unknown(self):
        kwargs = {
            "symbol": "AAPL.US", "side": "buy", "submitted_quantity": 1,
            "order_type": "MO", "time_in_force": "Day", "execution_scope": "p:o:a",
            "client_request_id": "missing-id-request",
        }
        key, _ = trade_safety.guard_before_submit_order(**kwargs)
        trade_safety.record_submit_result(key, {"message": "accepted without id"})
        with self.assertRaises(TradeSafetyBlocked) as ctx:
            trade_safety.guard_before_submit_order(**kwargs)
        self.assertEqual("submission_outcome_unknown", ctx.exception.reason)


if __name__ == "__main__":
    unittest.main()
