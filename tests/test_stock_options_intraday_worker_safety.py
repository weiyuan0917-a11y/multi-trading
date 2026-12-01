import json
from unittest.mock import patch

from api import qqq_0dte_live_worker as worker
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.runner_live import Qqq0dteLiveSession


def test_intraday_execution_risk_gate_blocks_daily_loss_and_consecutive_losses(monkeypatch) -> None:
    rows = []
    for idx in range(3):
        group = f"g-{idx}"
        rows.extend(
            [
                {
                    "at": f"2026-08-20T14:0{idx}:00+00:00",
                    "ts": 1787234400 + idx * 60,
                    "order_id": f"buy-{idx}",
                    "symbol": "QQQ260820C700000.US",
                    "side": "buy",
                    "contracts": 1,
                    "price": 2.0,
                    "position_group_id": group,
                    "account_id": "acct-1",
                    "broker_provider": "futu",
                },
                {
                    "at": f"2026-08-20T14:0{idx}:30+00:00",
                    "ts": 1787234430 + idx * 60,
                    "order_id": f"sell-{idx}",
                    "symbol": "QQQ260820C700000.US",
                    "side": "sell",
                    "contracts": 1,
                    "price": 1.0,
                    "position_group_id": group,
                    "account_id": "acct-1",
                    "broker_provider": "futu",
                },
            ]
        )
    monkeypatch.setattr(worker, "_load_execution_ledger_rows", lambda: rows)
    raw = {
        "account_id": "acct-1",
        "broker_provider": "futu",
        "intraday_risk_guard": {"max_realized_loss": 100, "max_consecutive_losses": 3, "loss_cooldown_minutes": 0},
    }

    gate = worker._intraday_execution_risk_gate(
        raw,
        legs=[{"symbol": "QQQ260820C700000.US", "side": "buy", "contracts": 1, "price": 1.0}],
        dry_run=False,
    )

    assert gate["blocked"] is True
    assert gate["state"]["realized_loss"] == 300.0
    assert "daily_realized_loss_limit" in gate["blocks"]
    assert "consecutive_loss_limit" in gate["blocks"]


def test_intraday_execution_risk_gate_does_not_block_exit(monkeypatch) -> None:
    monkeypatch.setattr(worker, "_load_execution_ledger_rows", lambda: [])
    gate = worker._intraday_execution_risk_gate(
        {"intraday_risk_guard": {"max_realized_loss": 1}},
        legs=[{"symbol": "QQQ260820C700000.US", "side": "sell", "contracts": 1, "price": 1.0}],
        dry_run=False,
    )
    assert gate["blocked"] is False


def test_intraday_execution_risk_gate_resets_for_explicit_new_session(monkeypatch) -> None:
    rows = []
    for idx in range(3):
        group = f"g-{idx}"
        rows.extend(
            [
                {
                    "at": f"2026-08-20T14:0{idx}:00+00:00",
                    "ts": 1787234400 + idx * 60,
                    "order_id": f"buy-{idx}",
                    "symbol": "QQQ260820C700000.US",
                    "side": "buy",
                    "contracts": 1,
                    "price": 2.0,
                    "position_group_id": group,
                    "account_id": "acct-1",
                    "broker_provider": "futu",
                },
                {
                    "at": f"2026-08-20T14:0{idx}:30+00:00",
                    "ts": 1787234430 + idx * 60,
                    "order_id": f"sell-{idx}",
                    "symbol": "QQQ260820C700000.US",
                    "side": "sell",
                    "contracts": 1,
                    "price": 1.0,
                    "position_group_id": group,
                    "account_id": "acct-1",
                    "broker_provider": "futu",
                },
            ]
        )
    monkeypatch.setattr(worker, "_load_execution_ledger_rows", lambda: rows)
    raw = {
        "account_id": "acct-1",
        "broker_provider": "futu",
        "intraday_risk_guard": {"max_realized_loss": 100, "max_consecutive_losses": 3, "loss_cooldown_minutes": 0},
    }

    gate = worker._intraday_execution_risk_gate(
        raw,
        legs=[{"symbol": "QQQ260820C700000.US", "side": "buy", "contracts": 1, "price": 1.0}],
        dry_run=False,
        session_date="2026-08-21",
    )

    assert gate["blocked"] is False
    assert gate["state"]["session_date"] == "2026-08-21"
    assert gate["state"]["closed_trades"] == 0
    assert gate["state"]["consecutive_losses"] == 0


def test_validate_0dte_config_rejects_contradictory_gamma_pro_window() -> None:
    cfg = Qqq0dteConfig.from_dict(
        {
            "strategy_variant": "gamma_pro",
            "gamma_pro_entry_start_hhmm_et": "10:00",
            "gamma_pro_entry_end_hhmm_et": "15:30",
            "gamma_pro_afternoon_start_hhmm_et": "15:45",
            "gamma_pro_force_close_hhmm_et": "15:45",
        }
    )
    detail = worker._validate_0dte_config({}, cfg)
    assert detail["valid"] is False
    assert any("afternoon_start" in x for x in detail["errors"])


def test_validate_0dte_config_rejects_research_only_oa_orb_template() -> None:
    cfg = Qqq0dteConfig.from_dict({"strategy_variant": "oa_orb_60m_0dte"})
    detail = worker._validate_0dte_config({}, cfg)
    assert detail["valid"] is False
    assert any("research_only_strategy_not_live_publishable" in x for x in detail["errors"])


def test_validate_0dte_config_rejects_research_only_iron_templates() -> None:
    for variant in ("iron_butterfly", "iron_condor"):
        detail = worker._validate_0dte_config(
            {},
            Qqq0dteConfig.from_dict({"strategy_variant": variant}),
        )
        assert detail["valid"] is False
        assert any(variant in x and "research_only_strategy_not_live_publishable" in x for x in detail["errors"])


def test_intraday_quote_quality_blocks_wide_spread() -> None:
    ok, detail = worker._validate_intraday_option_quote_quality(
        raw={"stock_options_mode": True, "intraday_safety": {"max_bid_ask_spread_pct": 0.1}},
        resolve_response={
            "ok": True,
            "symbol": "QQQ260619C00700000.US",
            "quote": {"bid": 0.5, "ask": 0.8},
        },
        leg={"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.8},
    )

    assert ok is False
    assert "bid_ask_spread_too_wide" in detail["blocks"]


def test_realtime_push_quote_preferred_before_rest(monkeypatch) -> None:
    class FakeQuoteContext:
        def __init__(self) -> None:
            self.quote_cb = None
            self.depth_cb = None
            self.subscribed = []

        def set_on_quote(self, cb):
            self.quote_cb = cb

        def set_on_depth(self, cb):
            self.depth_cb = cb

        def subscribe(self, symbols, sub_types):
            self.subscribed.append((list(symbols), list(sub_types)))
            assert self.quote_cb is not None
            assert self.depth_cb is not None
            self.quote_cb(symbols[0], {"last_done": 1.25, "prev_close_price": 1.0})
            self.depth_cb(symbols[0], {"bids": [{"price": 1.2}], "asks": [{"price": 1.3}]})

        def realtime_quote(self, symbols):
            return []

        def realtime_depth(self, symbol):
            return {}

    cache = worker._LongbridgeRealtimePushCache(context_factory=FakeQuoteContext)
    monkeypatch.setattr(worker, "_REALTIME_PUSH_CACHE", cache)
    monkeypatch.setattr(worker, "_API_BROKER_PROVIDER", "longbridge")
    monkeypatch.setattr(worker, "_API_ACCOUNT_ID", "acct-1")
    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "owner-1")
    rest_calls = []
    monkeypatch.setattr(worker, "_api_get_json", lambda *args, **kwargs: rest_calls.append(args) or None)

    worker._configure_realtime_push(
        {
            "broker_provider": "longbridge",
            "account_id": "acct-1",
            "owner_id": "owner-1",
            "realtime_push_enabled": True,
            "realtime_push_max_age_seconds": 30,
        }
    )
    bid, last = worker._fetch_realtime_bid_last("QQQ260619C00700000.US")
    quote, source = worker._fetch_realtime_quote("QQQ260619C00700000.US")

    assert bid == 1.2
    assert last == 1.25
    assert quote is not None
    assert quote["prev_close"] == 1.0
    assert source.startswith("longbridge_push")
    assert rest_calls == []


def test_realtime_push_quote_falls_back_to_rest_when_disabled(monkeypatch) -> None:
    cache = worker._LongbridgeRealtimePushCache(context_factory=lambda: None)
    monkeypatch.setattr(worker, "_REALTIME_PUSH_CACHE", cache)
    monkeypatch.setattr(worker, "_API_BROKER_PROVIDER", "longbridge")
    monkeypatch.setattr(worker, "_API_ACCOUNT_ID", "acct-1")
    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "owner-1")
    monkeypatch.setattr(
        worker,
        "_api_get_json",
        lambda *args, **kwargs: {"available": True, "last": 0.9, "bid": 0.85, "source": "internal_longport"},
    )

    worker._configure_realtime_push(
        {
            "broker_provider": "longbridge",
            "account_id": "acct-1",
            "owner_id": "owner-1",
            "realtime_push_enabled": False,
        }
    )
    bid, last = worker._fetch_realtime_bid_last("QQQ260619C00700000.US")

    assert bid == 0.85
    assert last == 0.9


def test_realtime_quote_fallback_keeps_worker_account_context(monkeypatch) -> None:
    cache = worker._LongbridgeRealtimePushCache(context_factory=lambda: None)
    monkeypatch.setattr(worker, "_REALTIME_PUSH_CACHE", cache)
    calls: list[str] = []
    monkeypatch.setattr(
        worker,
        "_api_get_json",
        lambda path, **_kwargs: calls.append(path) or {"available": True, "bid": 0.85, "last": 0.9},
    )

    bid, last = worker._fetch_realtime_bid_last(
        "QQQ260619C00700000.US",
        {"account_id": "futu-acct-1", "broker_provider": "futu"},
    )

    assert bid == 0.85
    assert last == 0.9
    assert calls and "account_id=futu-acct-1" in calls[0]


def test_intraday_quote_quality_blocks_missing_limit_price() -> None:
    ok, detail = worker._validate_intraday_option_quote_quality(
        raw={"stock_options_mode": True},
        resolve_response={"ok": True, "symbol": "QQQ260619P00690000.US", "quote": {"bid": 0.3, "ask": 0.32}},
        leg={"symbol": "QQQ260619P00690000.US", "side": "buy", "contracts": 1, "price": 0},
    )

    assert ok is False
    assert "limit_price_missing" in detail["blocks"]


def test_intraday_unmanaged_position_guard_blocks_same_underlying_manual_option() -> None:
    cfg = Qqq0dteConfig.from_dict({"symbol": "QQQ.US"})
    session = Qqq0dteLiveSession(cfg)
    positions = [{"symbol": "QQQ260619C00700000.US", "quantity": 1}]

    with (
        patch.object(worker, "_api_get_option_positions_checked", return_value=(positions, None)),
        patch.object(worker, "_worker_unclosed_lots_from_ledger", return_value={}),
    ):
        detail = worker._intraday_unmanaged_position_entry_guard(
            session=session,
            open_live=None,
            raw={"stock_options_mode": True},
            cfg=cfg,
            symbol="QQQ.US",
        )

    assert detail is not None
    assert detail["reason"] == "unmanaged_option_positions_detected"
    assert detail["count"] == 1


def test_intraday_quote_quality_requires_a_complete_fresh_depth_snapshot() -> None:
    ok, detail = worker._validate_intraday_option_quote_quality(
        raw={"stock_options_mode": True},
        resolve_response={
            "ok": True,
            "symbol": "QQQ260619P00690000.US",
            "entry_depth_required": True,
            "entry_depth": {"bid": None, "ask": 0.32, "complete": False, "source": "depth"},
            "quote": {"bid": 0.3, "ask": 0.32},
        },
        leg={"symbol": "QQQ260619P00690000.US", "side": "buy", "contracts": 1, "price": 0.32},
    )

    assert ok is False
    assert "fresh_depth_bid_ask_unavailable" in detail["blocks"]
    assert "bid_unavailable" in detail["blocks"]


def test_intraday_quote_quality_accepts_a_complete_fresh_depth_snapshot() -> None:
    ok, detail = worker._validate_intraday_option_quote_quality(
        raw={"stock_options_mode": True},
        resolve_response={
            "ok": True,
            "symbol": "QQQ260619P00690000.US",
            "entry_depth_required": True,
            "entry_depth": {"bid": 0.3, "ask": 0.32, "complete": True, "source": "depth"},
        },
        leg={"symbol": "QQQ260619P00690000.US", "side": "buy", "contracts": 1, "price": 0.32},
    )

    assert ok is True
    assert detail["quote"]["depth_source"] == "depth"


def test_intraday_quote_quality_blocks_crossed_depth() -> None:
    ok, detail = worker._validate_intraday_option_quote_quality(
        raw={"stock_options_mode": True},
        resolve_response={
            "entry_depth_required": True,
            "entry_depth": {"bid": 1.2, "ask": 1.0, "complete": True, "source": "depth"},
        },
        leg={"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.0},
    )

    assert ok is False
    assert "crossed_bid_ask" in detail["blocks"]


def test_intraday_quote_quality_blocks_missing_configured_liquidity_fields() -> None:
    ok, detail = worker._validate_intraday_option_quote_quality(
        raw={"stock_options_mode": True, "intraday_safety": {"min_volume": 100, "min_open_interest": 100}},
        resolve_response={
            "entry_depth_required": True,
            "entry_depth": {"bid": 1.0, "ask": 1.1, "complete": True, "source": "depth"},
        },
        leg={"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.1},
    )

    assert ok is False
    assert "volume_unavailable" in detail["blocks"]
    assert "open_interest_unavailable" in detail["blocks"]


def test_final_entry_depth_refresh_rejects_ask_only_quote(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_fetch_fresh_option_depth_for_order",
        lambda *_args, **_kwargs: {"bid": None, "ask": 1.5, "complete": False, "source": "depth"},
    )

    ok, payload, detail = worker._refresh_intraday_entry_depth_before_submit(
        {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.1},
        {"stock_options_mode": True},
    )

    assert ok is False
    assert payload["price"] == 1.1
    assert "fresh_depth_bid_ask_unavailable" in detail["errors"][0]["blocks"]


def test_final_entry_depth_refresh_uses_ask_only_after_both_sides_confirmed(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_fetch_fresh_option_depth_for_order",
        lambda *_args, **_kwargs: {"bid": 1.2, "ask": 1.3, "complete": True, "source": "depth"},
    )

    ok, payload, detail = worker._refresh_intraday_entry_depth_before_submit(
        {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.1},
        {"stock_options_mode": True, "intraday_safety": {"max_entry_price_drift_pct": 0.2}},
    )

    assert ok is True
    assert payload["price"] == 1.3
    assert detail["updated"][0]["depth"]["bid"] == 1.2


def test_final_entry_depth_refresh_blocks_large_price_chase(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_fetch_fresh_option_depth_for_order",
        lambda *_args, **_kwargs: {"bid": 1.2, "ask": 1.3, "complete": True, "source": "depth"},
    )

    ok, payload, detail = worker._refresh_intraday_entry_depth_before_submit(
        {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.1},
        {"stock_options_mode": True},
    )

    assert ok is False
    assert payload["price"] == 1.1
    assert "entry_price_moved_too_far" in detail["errors"][0]["blocks"]


def test_active_entry_order_guard_blocks_same_underlying_buy(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_api_get_option_orders_checked",
        lambda *_args, **_kwargs: ([{
            "order_id": "buy-1",
            "symbol": "QQQ260619C00700000.US",
            "side": "Buy",
            "status": "New",
            "quantity": 1,
            "filled_quantity": 0,
        }], None),
    )

    detail = worker._intraday_active_entry_order_guard({"stock_options_mode": True}, symbol="QQQ.US")

    assert detail is not None
    assert detail["reason"] == "active_option_entry_orders_detected"
    assert detail["orders"][0]["order_id"] == "buy-1"


def test_unknown_entry_submit_outcome_writes_manual_review_lock(monkeypatch, tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    monkeypatch.setattr(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path))
    monkeypatch.setattr(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path))
    monkeypatch.setattr(
        worker,
        "_refresh_intraday_entry_depth_before_submit",
        lambda payload, _raw: (True, payload, {"enabled": True, "updated": [{}], "errors": []}),
    )
    monkeypatch.setattr(
        worker,
        "_place_order",
        lambda *_args, **_kwargs: (False, {"transport_error": True, "submission_outcome": "unknown"}),
    )
    monkeypatch.setattr(worker, "_account_level_risk_gate", lambda *_args, **_kwargs: {"blocked": False})

    ok, detail = worker._place_order_with_intraday_protection(
        {"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.1},
        {"stock_options_mode": True},
        dry_run=False,
    )

    assert ok is False
    assert detail["error"] == "entry_submit_outcome_unknown"
    assert detail["manual_review_required"] is True
    assert worker._load_manual_review_lock()["reason"] == "entry_submit_outcome_unknown"


def test_intraday_post_entry_protection_cancels_active_submitted_order(tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"stock_options_mode": True, "intraday_safety": {"post_entry_check_delay_seconds": 0}}
    with (
        patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)),
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(
            worker,
            "_api_get_option_orders",
            return_value=[{"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "status": "New"}],
        ),
        patch.object(worker, "_api_cancel_order", return_value=(True, {"ok": True})) as cancel,
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw=raw,
            order_response={
                "mode": "single_leg",
                "order": {"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5},
            },
            expected_legs=[{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5}],
            dry_run=False,
        )

    assert ok is False
    assert detail["error"] == "entry_order_not_fully_filled"
    cancel.assert_called_once()


def test_intraday_post_entry_auto_clears_single_leg_zero_fill_after_cancel(tmp_path) -> None:
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {
        "stock_options_mode": True,
        "account_id": "acct-1",
        "intraday_safety": {"post_entry_check_delay_seconds": 0, "post_cancel_confirm_seconds": 0},
    }
    canceled = {
        "order_id": "oid-1",
        "symbol": "QQQ260619C00700000.US",
        "side": "buy",
        "quantity": 1,
        "filled_quantity": 0,
        "status": "Canceled",
    }
    with (
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_get_option_orders", return_value=[canceled]),
        patch.object(worker, "_api_get_option_positions_checked", return_value=([], None)),
        patch.object(worker, "_api_cancel_order", return_value=(True, {"ok": True})),
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw=raw,
            order_response={
                "mode": "single_leg",
                "order": {"order_id": "oid-1", "symbol": canceled["symbol"], "side": "buy", "contracts": 1, "price": 0.5},
            },
            expected_legs=[{"symbol": canceled["symbol"], "side": "buy", "contracts": 1, "price": 0.5}],
            dry_run=False,
        )
        events = worker._recent_order_lifecycle_events()

    assert ok is False
    assert detail["error"] == "entry_order_zero_fill_auto_cleared"
    assert detail["manual_review_required"] is False
    assert detail["auto_clear"]["status"] == "Canceled"
    assert not any(event.get("event") == "manual_review_lock" for event in events)
    assert any(event.get("event") == "entry_zero_fill_auto_cleared" for event in events)


def test_0dte_strangle_requires_both_legs_filled_before_management(monkeypatch, tmp_path) -> None:
    """0DTE strangles must not become managed positions from submit acknowledgements."""
    lock_path = tmp_path / "manual_review_lock.json"
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    lock = None
    call_order = {
        "order_id": "call-filled",
        "symbol": "QQQ260730C679000.US",
        "side": "buy",
        "quantity": 1,
        "filled_quantity": 1,
        "avg_fill_price": 2.7,
        "status": "Filled",
    }
    put_order = {
        "order_id": "put-pending",
        "symbol": "QQQ260730P673000.US",
        "side": "buy",
        "quantity": 1,
        "status": "New",
    }

    def orders(_raw, status="all"):
        if status == "active":
            return [put_order]
        if status == "filled":
            return [call_order]
        if status in {"all", "cancelled"}:
            return [call_order, put_order] if status == "all" else []
        return []

    with (
        patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)),
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_get_option_orders", side_effect=orders),
        patch.object(worker, "_api_get_option_positions_checked", return_value=([{"symbol": call_order["symbol"], "quantity": 1}], None)),
        patch.object(worker, "_api_cancel_order", return_value=(True, {"ok": True})) as cancel,
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw={"account_id": "acct-0dte", "intraday_safety": {"post_entry_check_delay_seconds": 0}},
            order_response={
                "mode": "multi_leg",
                "result": {"legs_submitted": [call_order, put_order]},
            },
            expected_legs=[
                {"symbol": call_order["symbol"], "side": "buy", "contracts": 1, "price": 2.7},
                {"symbol": put_order["symbol"], "side": "buy", "contracts": 1, "price": 1.49},
            ],
            dry_run=False,
        )
        lock = worker._load_manual_review_lock()

    assert worker._is_stock_options_intraday_mode({}) is True
    assert ok is False
    assert detail["error"] == "entry_order_not_fully_filled"
    assert detail["reconciliation"]["all_expected_filled"] is False
    assert detail["reconciliation"]["filled_contracts"] == 1
    assert cancel.call_args.args[1] == "put-pending"
    assert lock is not None
    assert lock["reason"] == "entry_order_not_fully_filled"
    assert lock_path.exists()


def test_intraday_post_entry_protection_writes_manual_review_lock(tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    raw = {"stock_options_mode": True, "account_id": "acct-1", "intraday_safety": {"post_entry_check_delay_seconds": 0}}
    with (
        patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)),
        patch.object(
            worker,
            "_api_get_option_orders",
            return_value=[{"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "status": "New"}],
        ),
        patch.object(worker, "_api_cancel_order", return_value=(True, {"ok": True})),
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw=raw,
            order_response={
                "mode": "single_leg",
                "order": {"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5},
            },
            expected_legs=[{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5}],
            dry_run=False,
        )
        lock = worker._load_manual_review_lock()

    assert ok is False
    assert detail["manual_review_required"] is True
    assert lock is not None
    assert lock["reason"] == "entry_order_not_fully_filled"
    assert lock["order_ids"] == ["oid-1"]
    assert lock["account_id"] == "acct-1"


def test_intraday_manual_review_lock_blocks_new_entry(tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    raw = {"stock_options_mode": True, "account_id": "acct-1"}
    with patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)):
        worker._write_manual_review_lock(
            raw=raw,
            reason="partial_multi_leg_submit",
            expected_legs=[{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5}],
            order_response={"order": {"order_id": "oid-1"}},
        )
        guard = worker._intraday_manual_review_entry_guard(raw)

    assert guard is not None
    assert guard["blocked"] is True
    assert guard["reason"] == "manual_review_lock_active"
    assert guard["manual_review_lock"]["reason"] == "partial_multi_leg_submit"


def test_intraday_post_entry_reconciliation_uses_filled_order_rows(tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"stock_options_mode": True, "account_id": "acct-1", "intraday_safety": {"post_entry_check_delay_seconds": 0}}
    order_row = {
        "order_id": "oid-1",
        "symbol": "QQQ260619C00700000.US",
        "side": "buy",
        "quantity": 1,
        "filled_quantity": 1,
        "avg_fill_price": 0.52,
        "status": "Filled",
    }
    with (
        patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)),
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_get_option_orders", side_effect=lambda _raw, status="all": [order_row] if status in {"all", "filled"} else []),
        patch.object(worker, "_api_get_option_positions_checked", return_value=([{"symbol": "QQQ260619C00700000.US", "quantity": 1}], None)),
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw=raw,
            order_response={
                "mode": "single_leg",
                "order": {"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5},
            },
            expected_legs=[{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5}],
            dry_run=False,
        )
        events = worker._recent_order_lifecycle_events()
        summary = worker._order_lifecycle_summary()

    assert ok is True
    rec = detail["reconciliation"]
    assert rec["all_expected_filled"] is True
    assert rec["uncertain"] is False
    assert rec["filled_ledger_rows"][0]["price"] == 0.52
    assert not lock_path.exists()
    assert [x["state"] for x in events] == ["submitted", "filled"]
    assert events[-1]["filled_contracts"] == 1
    assert summary["needs_attention"] is False
    assert summary["severity"] == "good"
    assert summary["pending_order_ids"] == []


def test_order_lifecycle_keeps_older_pending_exit_visible(tmp_path) -> None:
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"stock_options_mode": True, "account_id": "acct-1"}
    with patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)):
        worker._append_order_lifecycle_event({"event": "exit_submitted", "state": "submitted", "order_ids": ["pending-exit"], "account_id": "acct-1"})
        for idx in range(10):
            worker._append_order_lifecycle_event({"event": "exit_reconciliation", "state": "filled", "order_ids": [f"done-{idx}"], "account_id": "acct-1"})
        summary = worker._order_lifecycle_summary(raw=raw)

    assert "pending-exit" in summary["pending_order_ids"]
    assert summary["needs_attention"] is True
    assert summary["severity"] == "warn"
    assert len(summary["recent"]) == 8


def test_pending_exit_tracking_records_broker_fill(tmp_path) -> None:
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    decision_tail_path = tmp_path / "decision_tail.jsonl"
    raw = {"stock_options_mode": True, "account_id": "acct-1"}
    filled = {
        "order_id": "pending-exit",
        "symbol": "QQQ260619C00700000.US",
        "side": "sell",
        "quantity": 1,
        "filled_quantity": 1,
        "avg_fill_price": 1.25,
        "status": "Filled",
    }
    with (
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "DECISION_TAIL_FILE", str(decision_tail_path)),
        patch.object(worker, "_api_get_option_orders_by_ids", return_value=({"pending-exit": filled}, {"ok": True})),
    ):
        worker._append_order_lifecycle_event(
            {
                "event": "entry_submitted",
                "state": "submitted",
                "order_ids": ["pending-exit"],
                "orders": [{"order_id": "pending-exit", "symbol": filled["symbol"], "side": "sell", "contracts": 1}],
                "position_group_ids": ["group-1"],
                "account_id": "acct-1",
            }
        )
        summary = worker._refresh_pending_exit_order_tracking(raw)
        worker._append_reconciled_orders_to_execution_ledger(
            raw,
            [{**filled, "kind": "filled", "requested_quantity": 1}],
        )

    assert summary["latest_state"] == "filled"
    assert summary["pending_order_ids"] == []
    assert summary["latest"]["reason"] == "pending_exit_order_tracking"
    ledger = tmp_path / "execution_ledger.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["order_id"] == "pending-exit"
    assert rows[0]["side"] == "sell"
    assert rows[0]["contracts"] == 1
    assert rows[0]["price"] == 1.25
    assert rows[0]["source"] == "order_reconciliation"
    assert rows[0]["account_id"] == "acct-1"
    assert rows[0]["position_group_id"] == "group-1"
    assert rows[0]["currency"] == "USD"


def test_intraday_account_level_risk_blocks_live_when_account_unavailable() -> None:
    raw = {"stock_options_mode": True, "account_id": "acct-1", "dry_run": False, "account_risk": {"enabled": True}}

    with patch.object(worker, "_api_get_trade_account", return_value=None):
        gate = worker._account_level_risk_gate(
            raw,
            legs=[{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 1.2}],
            dry_run=False,
        )

    assert gate["blocked"] is True
    assert "account_unavailable" in gate["blocks"]
    assert gate["order_premium"] == 120.0


def test_intraday_post_entry_reconciliation_preserves_position_group_id(tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"stock_options_mode": True, "account_id": "acct-1", "intraday_safety": {"post_entry_check_delay_seconds": 0}}
    order_row = {
        "order_id": "oid-1",
        "symbol": "QQQ260619C00700000.US",
        "side": "buy",
        "quantity": 1,
        "filled_quantity": 1,
        "avg_fill_price": 0.52,
        "status": "Filled",
    }
    with (
        patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)),
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_get_option_orders", side_effect=lambda _raw, status="all": [order_row] if status in {"all", "filled"} else []),
        patch.object(worker, "_api_get_option_positions_checked", return_value=([{"symbol": "QQQ260619C00700000.US", "quantity": 1}], None)),
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw=raw,
            order_response={
                "mode": "single_leg",
                "order": {"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5},
            },
            expected_legs=[
                {
                    "symbol": "QQQ260619C00700000.US",
                    "side": "buy",
                    "contracts": 1,
                    "price": 0.5,
                    "position_group_id": "combo-1",
                    "combo_mode": "test_combo",
                }
            ],
            dry_run=False,
        )

    assert ok is True
    row = detail["reconciliation"]["filled_ledger_rows"][0]
    assert row["position_group_id"] == "combo-1"
    assert row["combo_mode"] == "test_combo"


def test_intraday_post_entry_reconciliation_locks_when_order_missing(tmp_path) -> None:
    lock_path = tmp_path / "manual_review_lock.json"
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"stock_options_mode": True, "account_id": "acct-1", "intraday_safety": {"post_entry_check_delay_seconds": 0}}
    with (
        patch.object(worker, "MANUAL_REVIEW_LOCK_FILE", str(lock_path)),
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_get_option_orders", return_value=[]),
        patch.object(worker, "_api_get_option_positions_checked", return_value=([], None)),
    ):
        ok, detail = worker._intraday_post_entry_order_protection(
            raw=raw,
            order_response={
                "mode": "single_leg",
                "order": {"order_id": "oid-1", "symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5},
            },
            expected_legs=[{"symbol": "QQQ260619C00700000.US", "side": "buy", "contracts": 1, "price": 0.5}],
            dry_run=False,
        )
        lock = worker._load_manual_review_lock()
        events = worker._recent_order_lifecycle_events()
        summary = worker._order_lifecycle_summary()

    assert ok is False
    assert detail["error"] == "entry_order_reconciliation_uncertain"
    assert detail["manual_review_required"] is True
    assert lock is not None
    assert lock["reason"] == "entry_order_reconciliation_uncertain"
    assert [x["state"] for x in events] == ["submitted", "uncertain", "manual_review"]
    assert events[-1]["reason"] == "entry_order_reconciliation_uncertain"
    assert summary["needs_attention"] is True
    assert summary["severity"] == "bad"
    assert summary["pending_order_ids"] == ["oid-1"]


def test_strangle_exit_submit_waits_for_fill_confirmation(monkeypatch, tmp_path) -> None:
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"account_id": "acct-1"}

    def fake_resolve(_path, body, timeout=None):
        right = str(body.get("right") or "")
        symbol = "QQQ260604C744000.US" if right == "call" else "QQQ260604P730000.US"
        return True, {"ok": True, "symbol": symbol, "suggested_limit_price_per_share": 2.1}

    def fake_place_order(payload, _raw, *, dry_run, order_purpose):
        assert order_purpose == "exit"
        legs = payload["legs"]
        return True, {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": [{**legs[0], "order_id": "sell-1"}]}}

    order_calls = {"active": 0}

    def fake_orders(_raw, status="all"):
        if status == "active":
            order_calls["active"] += 1
            if order_calls["active"] == 1:
                return []
        if status in {"all", "active"}:
            return [
                {
                    "order_id": "sell-1",
                    "symbol": "QQQ260604C744000.US",
                    "side": "sell",
                    "quantity": 1,
                    "filled_quantity": 0,
                    "status": "New",
                }
            ]
        return []

    with (
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_post_json", side_effect=fake_resolve),
        patch.object(worker, "_place_order", side_effect=fake_place_order),
        patch.object(worker, "_api_get_option_positions_checked", return_value=([{"symbol": "QQQ260604C744000.US", "quantity": 1}], None)),
        patch.object(worker, "_api_get_option_orders", side_effect=fake_orders),
    ):
        ok, detail = worker._resolve_and_exit_strangle(
            {
                "call_strike": 744.0,
                "put_strike": 730.0,
                "contracts": 1,
                "call_exit_px": 2.1,
                "put_exit_px": 0.0,
                "close_call": True,
                "close_put": False,
            },
            underlying="QQQ.US",
            raw=raw,
            cfg=Qqq0dteConfig(symbol="QQQ.US"),
            dry_run=False,
            resolve_defaults={},
        )
        events = worker._recent_order_lifecycle_events()

    assert ok is False
    assert detail["exit_fill_confirmed"] is False
    assert detail["exit_pending_reason"] == "exit_order_not_fully_filled"
    assert detail["exit_reconciliation"]["active_orders"]
    assert ("exit_submitted", "submitted") in [(x.get("event"), x.get("state")) for x in events]
    assert ("exit_reconciliation", "active") in [(x.get("event"), x.get("state")) for x in events]


def test_strangle_exit_submit_confirmed_uses_avg_fill_price(monkeypatch, tmp_path) -> None:
    lifecycle_path = tmp_path / "order_lifecycle.jsonl"
    raw = {"account_id": "acct-1"}

    def fake_resolve(_path, body, timeout=None):
        return True, {"ok": True, "symbol": "QQQ260604C744000.US", "suggested_limit_price_per_share": 2.1}

    def fake_place_order(payload, _raw, *, dry_run, order_purpose):
        assert order_purpose == "exit"
        legs = payload["legs"]
        return True, {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": [{**legs[0], "order_id": "sell-1"}]}}

    order_row = {
        "order_id": "sell-1",
        "symbol": "QQQ260604C744000.US",
        "side": "sell",
        "quantity": 1,
        "filled_quantity": 1,
        "avg_fill_price": 1.92,
        "status": "Filled",
    }
    position_calls = {"count": 0}

    def fake_positions(_raw):
        position_calls["count"] += 1
        if position_calls["count"] == 1:
            return [{"symbol": "QQQ260604C744000.US", "quantity": 1}], None
        return [], None

    with (
        patch.object(worker, "ORDER_LIFECYCLE_FILE", str(lifecycle_path)),
        patch.object(worker, "_api_post_json", side_effect=fake_resolve),
        patch.object(worker, "_place_order", side_effect=fake_place_order),
        patch.object(worker, "_api_get_option_positions_checked", side_effect=fake_positions),
        patch.object(worker, "_api_get_option_orders", side_effect=lambda _raw, status="all": [order_row] if status in {"all", "filled"} else []),
    ):
        ok, detail = worker._resolve_and_exit_strangle(
            {
                "call_strike": 744.0,
                "contracts": 1,
                "call_exit_px": 2.1,
                "close_call": True,
                "close_put": False,
            },
            underlying="QQQ.US",
            raw=raw,
            cfg=Qqq0dteConfig(symbol="QQQ.US"),
            dry_run=False,
            resolve_defaults={},
        )

    assert ok is True
    assert detail["exit_fill_confirmed"] is True
    row = detail["exit_reconciliation"]["filled_ledger_rows"][0]
    assert row["price"] == 1.92
    assert detail["order"]["reconciled_ledger_rows"][0]["price"] == 1.92
