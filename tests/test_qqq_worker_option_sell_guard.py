from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from api import qqq_0dte_live_worker as worker
from config.user_env_store import save_user_env


def test_worker_preflight_blocks_manual_closed_sell_leg():
    with patch.object(worker, "_api_get_option_positions_checked", return_value=([], None)):
        ok, detail = worker._preflight_sell_legs_against_broker_positions(
            [{"symbol": "AAPL260619C00200000", "side": "sell", "contracts": 1, "price": 1.2}],
            raw={},
        )

    assert ok is False
    assert detail["error"] == "manual_close_detected_or_position_insufficient"
    assert detail["details"][0]["broker_quantity"] == 0


def test_worker_preflight_allows_matching_broker_position():
    positions = [{"symbol": "AAPL260619C00200000", "quantity": 1}]
    with patch.object(worker, "_api_get_option_positions_checked", return_value=(positions, None)):
        ok, detail = worker._preflight_sell_legs_against_broker_positions(
            [{"symbol": "AAPL260619C00200000", "side": "sell", "contracts": 1, "price": 1.2}],
            raw={},
        )

    assert ok is True
    assert detail["positions_checked"] is True


def test_worker_preflight_skips_real_positions_for_dry_run():
    with patch.object(
        worker,
        "_api_get_option_positions_checked",
        side_effect=AssertionError("dry-run exit must not query real positions"),
    ):
        ok, detail = worker._preflight_sell_legs_against_broker_positions(
            [{"symbol": "AAPL260619C00200000", "side": "sell", "contracts": 1, "price": 1.2}],
            raw={},
            dry_run=True,
        )

    assert ok is True
    assert detail == {"positions_checked": False, "reason": "dry_run_simulated_position"}


def test_dry_run_strangle_exit_completes_without_real_broker_position():
    def fake_resolve(_path, body, timeout=None):
        right = str(body.get("right") or "").lower()
        symbol = "QQQ260619C00700000.US" if right == "call" else "QQQ260619P00690000.US"
        return True, {"ok": True, "symbol": symbol, "suggested_limit_price_per_share": 1.2}

    def fake_place(payload, _raw, *, dry_run):
        assert dry_run is True
        legs = [{**leg, "order_id": f"dry:{idx}"} for idx, leg in enumerate(payload["legs"])]
        return True, {"dry_run": True, "mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs}}

    with (
        patch.object(worker, "_api_post_json", side_effect=fake_resolve),
        patch.object(worker, "_place_order", side_effect=fake_place),
        patch.object(
            worker,
            "_api_get_option_positions_checked",
            side_effect=AssertionError("dry-run exit must not query real positions"),
        ),
        patch.object(worker, "_append_exit_submitted_lifecycle", return_value=None),
        patch.object(worker, "_append_exit_order_lifecycle_from_reconciliation", return_value=None),
    ):
        ok, detail = worker._resolve_and_exit_strangle(
            {
                "call_strike": 700.0,
                "put_strike": 690.0,
                "contracts": 1,
                "call_exit_px": 1.2,
                "put_exit_px": 1.2,
            },
            underlying="QQQ.US",
            raw={"expiry_date": "2026-06-19"},
            cfg=worker.Qqq0dteConfig(symbol="QQQ.US"),
            dry_run=True,
            resolve_defaults={},
        )

    assert ok is True
    assert detail["exit_fill_confirmed"] is True
    assert detail["exit_reconciliation"]["dry_run"] is True
    assert detail["exit_reconciliation"]["filled_contracts"] == 2


class _FakeSession:
    def __init__(self):
        self.pos = SimpleNamespace(side="long_put", contracts=1, entry_strategy_variant="gamma_pro")

    def open_position(self):
        return self.pos

    def clear_open_position(self):
        self.pos = None


def _stale_missing_open_live(symbol: str) -> dict:
    return {
        "mode": "single",
        "symbol": symbol,
        "_broker_missing_symbols": symbol,
        "_broker_missing_since": (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(),
        "_broker_missing_checks": 2,
    }


def test_worker_keeps_custody_when_zero_position_has_no_filled_sell_evidence():
    symbol = "QQQ260720P699000.US"
    session = _FakeSession()
    open_live = _stale_missing_open_live(symbol)
    with (
        patch.object(worker, "_api_get_option_positions_checked", return_value=([], None)),
        patch.object(worker, "_record_manual_close_from_broker", return_value=set()),
    ):
        result = worker._sync_session_after_manual_close(session, open_live, raw={})

    assert result is open_live
    assert result["_broker_missing_unconfirmed"] is True
    assert session.open_position() is not None


def test_worker_clears_custody_after_filled_sell_confirms_manual_close():
    symbol = "QQQ260720P699000.US"
    session = _FakeSession()
    open_live = _stale_missing_open_live(symbol)
    with (
        patch.object(worker, "_api_get_option_positions_checked", return_value=([], None)),
        patch.object(worker, "_record_manual_close_from_broker", return_value={symbol}),
    ):
        result = worker._sync_session_after_manual_close(session, open_live, raw={})

    assert result is None
    assert session.open_position() is None


def test_place_order_uses_owner_setup_l3_token(tmp_path):
    save_user_env("local", {"OPENCLAW_MCP_L3_CONFIRMATION_TOKEN": "test-l3-confirmation-token-0123456789abcdef"}, tmp_path)
    captured = {}

    def fake_post(path, payload, timeout=None):
        captured["path"] = path
        captured["payload"] = payload
        return True, {"ok": True}

    with (
        patch.object(worker, "ROOT", str(tmp_path)),
        patch.object(worker, "_API_LOCAL_OWNER", "local"),
        patch.object(worker, "_api_get_json", return_value=None),
        patch.object(worker, "_api_post_json", side_effect=fake_post),
    ):
        ok, resp = worker._place_order(
            {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.2},
            {"account_id": "acct-1"},
            dry_run=False,
        )

    assert ok is True
    assert resp["ok"] is True
    assert captured["path"] == "/options/order"
    assert captured["payload"]["confirmation_token"] == "test-l3-confirmation-token-0123456789abcdef"
    assert captured["payload"]["account_id"] == "acct-1"


def test_place_order_refreshes_buy_limit_from_live_ask():
    captured = {}

    def fake_get(path, timeout=None):
        assert path.startswith("/internal/longport/quote?")
        return {
            "available": True,
            "symbol": "QQQ260619C00700000.US",
            "bid": 1.18,
            "ask": 1.25,
            "last": 1.21,
            "source": "unit_test_quote",
        }

    def fake_post(path, payload, timeout=None):
        captured["path"] = path
        captured["payload"] = payload
        return True, {"ok": True, "order_id": "buy-1"}

    with (
        patch.object(worker, "_api_get_json", side_effect=fake_get),
        patch.object(worker, "_api_post_json", side_effect=fake_post),
        patch.object(worker, "_effective_confirmation_token", return_value="token"),
    ):
        ok, resp = worker._place_order(
            {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.0},
            {"account_id": "acct-1"},
            dry_run=False,
        )

    assert ok is True
    assert captured["path"] == "/options/order"
    assert captured["payload"]["price"] == 1.25
    assert resp["quote_price_refresh"]["updated"][0]["old_price"] == 1.0
    assert resp["quote_price_refresh"]["updated"][0]["new_price"] == 1.25


def test_place_order_refreshes_sell_limit_from_live_bid():
    captured = {}

    def fake_get(path, timeout=None):
        assert path.startswith("/internal/longport/quote?")
        return {
            "available": True,
            "symbol": "QQQ260619P00690000.US",
            "bid": 0.94,
            "ask": 0.99,
            "last": 0.96,
            "source": "unit_test_quote",
        }

    def fake_post(path, payload, timeout=None):
        captured["payload"] = payload
        return True, {"ok": True, "order_id": "sell-1"}

    with (
        patch.object(worker, "_api_get_json", side_effect=fake_get),
        patch.object(worker, "_api_post_json", side_effect=fake_post),
        patch.object(worker, "_effective_confirmation_token", return_value="token"),
    ):
        ok, resp = worker._place_order(
            {"legs": [{"symbol": "QQQ260619P00690000.US", "side": "sell", "contracts": 1, "price": 1.0}]},
            {"account_id": "acct-1"},
            dry_run=False,
        )

    assert ok is True
    assert captured["payload"]["legs"][0]["price"] == 0.94
    assert resp["quote_price_refresh"]["updated"][0]["side"] == "sell"
    assert resp["quote_price_refresh"]["updated"][0]["new_price"] == 0.94


def test_place_order_keeps_original_limit_when_live_quote_unavailable():
    captured = {}

    def fake_post(path, payload, timeout=None):
        captured["payload"] = payload
        return True, {"ok": True, "order_id": "buy-2"}

    with (
        patch.object(worker, "_api_get_json", return_value={"available": False}),
        patch.object(worker, "_api_post_json", side_effect=fake_post),
        patch.object(worker, "_effective_confirmation_token", return_value="token"),
    ):
        ok, resp = worker._place_order(
            {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.1},
            {"account_id": "acct-1"},
            dry_run=False,
        )

    assert ok is True
    assert captured["payload"]["price"] == 1.1
    assert "quote_price_refresh" not in resp
