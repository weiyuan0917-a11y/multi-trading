import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from mcp_server import options_service as svc


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).replace(tzinfo=timezone.utc).timestamp())


def test_get_option_orders_without_dates_keeps_today_orders(monkeypatch) -> None:
    today_order = SimpleNamespace(
        order_id="today-1",
        symbol="QQQ260720C700000.US",
        side="Buy",
        quantity=1,
        price=1.5,
        status="OrderStatus.Filled",
        filled_quantity=1,
        avg_fill_price=1.52,
        updated_at=_ts("2026-07-20T14:30:00"),
    )
    calls = {"today": 0, "history": 0}

    def _today_orders(_ctx):
        calls["today"] += 1
        return [today_order]

    class TradeContext:
        def history_orders(self, **_kwargs):
            calls["history"] += 1
            return []

    monkeypatch.setattr(svc.broker_service, "get_today_orders", _today_orders)

    result = svc.get_option_orders(TradeContext(), status="all")

    assert result["query_mode"] == "today"
    assert result["count"] == 1
    assert result["orders"][0]["order_id"] == "today-1"
    assert calls == {"today": 1, "history": 0}


def test_get_option_orders_uses_history_range_and_execution_supplement(monkeypatch) -> None:
    symbol = "QQQ260717P700000.US"
    history_order = SimpleNamespace(
        order_id="history-1",
        symbol=symbol,
        side="Buy",
        quantity=1,
        price=2.1,
        status="OrderStatus.Filled",
        filled_quantity=1,
        avg_fill_price=0,
        updated_at=datetime(2026, 7, 17, 14, 30, tzinfo=timezone.utc),
    )
    execution_only_order = SimpleNamespace(
        order_id="execution-only",
        symbol=symbol,
        side="Sell",
        quantity=1,
        price=2.3,
        status="Filled",
        filled_quantity=1,
        avg_fill_price=0,
        updated_at=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
    )
    captured: dict[str, dict] = {}

    class TradeContext:
        def history_orders(self, **kwargs):
            captured["orders"] = kwargs
            return [history_order, execution_only_order]

        def history_executions(self, **kwargs):
            captured["executions"] = kwargs
            return [
                SimpleNamespace(
                    order_id="history-1",
                    symbol=symbol,
                    quantity=1,
                    price=1.92,
                    trade_done_at=datetime(2026, 7, 17, 14, 31, tzinfo=timezone.utc),
                ),
                SimpleNamespace(
                    order_id="execution-only",
                    symbol=symbol,
                    quantity=1,
                    price=2.4,
                    trade_done_at=datetime(2026, 7, 17, 15, 0, tzinfo=timezone.utc),
                ),
            ]

        def today_executions(self):
            return []

    monkeypatch.setattr(svc.broker_service, "get_today_orders", lambda _ctx: [])
    monkeypatch.setattr(svc.broker_service, "get_orders_for_range", lambda _ctx, **_kwargs: [])

    result = svc.get_option_orders(
        TradeContext(),
        status="filled",
        from_date="2026-07-01",
        to_date="2026-07-20",
    )

    assert result["query_mode"] == "history"
    assert result["from_date"] == "2026-07-01"
    assert result["to_date"] == "2026-07-20"
    assert result["count"] == 2
    by_id = {row["order_id"]: row for row in result["orders"]}
    assert by_id["history-1"]["avg_fill_price"] == 1.92
    assert by_id["execution-only"]["status"] == "Filled"
    assert by_id["execution-only"]["filled_quantity"] == 1
    assert captured["orders"]["start_at"].date() == date(2026, 7, 1)
    assert captured["orders"]["end_at"].date() == date(2026, 7, 20)
    assert captured["executions"]["start_at"].date() == date(2026, 7, 1)
    assert captured["executions"]["end_at"].date() == date(2026, 7, 20)


def test_worker_log_reader_includes_stock_options_swing_ledger(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    data_dir = tmp_path / "data" / "stock_options_swing"
    mcp_dir.mkdir()
    data_dir.mkdir(parents=True)
    ledger = data_dir / "live_worker_execution_ledger.jsonl"
    rows = [
        {
            "event": "entry_submitted",
            "at": "2026-06-01T14:30:00+00:00",
            "response": {
                "mode": "single_leg",
                "order": {
                    "order_id": "swing-entry",
                    "symbol": "AAPL260619C200000.US",
                    "side": "buy",
                    "contracts": 1,
                    "price": 2.0,
                },
            },
        },
        {
            "event": "exit_submitted",
            "at": "2026-06-01T16:30:00+00:00",
            "response": {
                "mode": "single_leg",
                "order": {
                    "order_id": "swing-exit",
                    "symbol": "AAPL260619C200000.US",
                    "side": "sell",
                    "contracts": 1,
                    "price": 3.0,
                },
            },
        },
        {
            "event": "exit_dry_run",
            "at": "2026-06-01T17:30:00+00:00",
            "order_preview": {"symbol": "AAPL260619C200000.US", "side": "sell", "contracts": 1, "price": 4.0},
        },
    ]
    ledger.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))

    got = svc._iter_option_executions_from_worker_logs(
        from_date=date(2026, 6, 1),
        to_date=date(2026, 6, 1),
        tz_name="UTC",
    )

    assert [(row["order_id"], row["side"], row["price"]) for row in got] == [
        ("swing-entry", "buy", 2.0),
        ("swing-exit", "sell", 3.0),
    ]


def test_pnl_calendar_dedupes_replayed_order_before_fifo_pairing(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    ledger_dir = tmp_path / "data" / "qqq_0dte"
    mcp_dir.mkdir()
    ledger_dir.mkdir(parents=True)
    symbol = "QQQ260716P709000.US"
    rows = [
        {"at": "2026-07-16T14:52:00+00:00", "ts": _ts("2026-07-16T14:52:00"), "order_id": "buy-1", "symbol": symbol, "side": "buy", "contracts": 1, "price": 1.56},
        {"at": "2026-07-16T15:00:00+00:00", "ts": _ts("2026-07-16T15:00:00"), "order_id": "sell-1", "symbol": symbol, "side": "sell", "contracts": 1, "price": 1.11},
        {"at": "2026-07-16T15:06:00+00:00", "ts": _ts("2026-07-16T15:06:00"), "order_id": "buy-2", "symbol": symbol, "side": "buy", "contracts": 1, "price": 1.51},
        {"at": "2026-07-16T19:45:00+00:00", "ts": _ts("2026-07-16T19:45:00"), "order_id": "sell-2", "symbol": symbol, "side": "sell", "contracts": 1, "price": 5.49},
        {"at": "2026-07-16T23:02:00+00:00", "ts": _ts("2026-07-16T15:00:01"), "order_id": "sell-1", "symbol": symbol, "side": "sell", "contracts": 1, "price": 1.11},
    ]
    (ledger_dir / "live_worker_execution_ledger.jsonl").write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)

    result = svc.get_option_pnl_calendar(SimpleNamespace(), from_date="2026-07-16", to_date="2026-07-16", tz_name="UTC")

    details = result["details_by_date"]["2026-07-16"]
    assert [(row["entry_price"], row["exit_price"]) for row in details] == [(1.56, 1.11), (1.51, 5.49)]
    assert result["days"][0]["realized_pnl"] == 353.0


def test_pnl_calendar_order_detail_supplements_when_worker_logs_exist(monkeypatch) -> None:
    symbol = "AAPL260619C200000.US"
    buy_ts = _ts("2026-06-01T14:30:00")
    sell_ts = _ts("2026-06-01T16:30:00")
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)

    monkeypatch.setattr(
        svc,
        "_iter_option_executions_from_worker_logs",
        lambda **_: [
            {
                "order_id": "worker-existing",
                "symbol": "QQQ260601C500000.US",
                "side": "buy",
                "qty": 1,
                "price": 1.0,
                "ts": buy_ts,
            }
        ],
    )
    monkeypatch.setattr(svc, "_iter_option_executions_for_range", lambda *_, **__: [])
    monkeypatch.setattr(
        svc.broker_service,
        "get_today_orders",
        lambda _ctx: [
            SimpleNamespace(order_id="detail-buy", symbol=symbol),
            SimpleNamespace(order_id="detail-sell", symbol=symbol),
        ],
    )

    details = {
        "detail-buy": SimpleNamespace(
            symbol=symbol,
            side="buy",
            executed_quantity=1,
            executed_price=2.0,
            updated_at=buy_ts,
            charge_detail=SimpleNamespace(total_amount=0),
            history=[],
        ),
        "detail-sell": SimpleNamespace(
            symbol=symbol,
            side="sell",
            executed_quantity=1,
            executed_price=3.0,
            updated_at=sell_ts,
            charge_detail=SimpleNamespace(total_amount=0),
            history=[],
        ),
    }
    monkeypatch.setattr(svc.broker_service, "get_order_detail", lambda _ctx, oid: details[oid])

    result = svc.get_option_pnl_calendar(
        SimpleNamespace(),
        from_date="2026-06-01",
        to_date="2026-06-01",
        tz_name="UTC",
    )

    day = result["days"][0]
    assert day["realized_pnl"] == 100.0
    assert day["closed_contracts"] == 1
    assert result["debug"]["execution_source"] == "worker_logs"
    assert result["debug"]["order_detail_executions_added"] == 2


def test_pnl_calendar_order_detail_updates_fees_for_existing_executions(monkeypatch) -> None:
    symbol = "AAPL260619C200000.US"
    buy_ts = _ts("2026-06-02T14:30:00")
    sell_ts = _ts("2026-06-02T16:30:00")
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)

    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(
        svc,
        "_iter_option_executions_for_range",
        lambda *_, **__: [
            {"order_id": "buy-1", "symbol": symbol, "side": "buy", "qty": 1, "price": 2.0, "ts": buy_ts},
            {"order_id": "sell-1", "symbol": symbol, "side": "sell", "qty": 1, "price": 3.0, "ts": sell_ts},
        ],
    )
    monkeypatch.setattr(
        svc,
        "_iter_option_orders_for_range",
        lambda *_, **__: [
            SimpleNamespace(order_id="buy-1", symbol=symbol),
            SimpleNamespace(order_id="sell-1", symbol=symbol),
        ],
    )

    details = {
        "buy-1": SimpleNamespace(
            symbol=symbol,
            side="buy",
            executed_quantity=1,
            executed_price=2.0,
            updated_at=buy_ts,
            charge_detail=SimpleNamespace(total_amount=1.25),
            history=[],
        ),
        "sell-1": SimpleNamespace(
            symbol=symbol,
            side="sell",
            executed_quantity=1,
            executed_price=3.0,
            updated_at=sell_ts,
            charge_detail=SimpleNamespace(total_amount=1.50),
            history=[],
        ),
    }
    monkeypatch.setattr(svc.broker_service, "get_order_detail", lambda _ctx, oid: details[oid])

    result = svc.get_option_pnl_calendar(
        SimpleNamespace(),
        from_date="2026-06-02",
        to_date="2026-06-02",
        tz_name="UTC",
    )

    day = result["days"][0]
    assert day["realized_pnl"] == 97.25
    assert result["details_by_date"]["2026-06-02"][0]["entry_fee_per_contract"] == 1.25
    assert result["details_by_date"]["2026-06-02"][0]["exit_fee_per_contract"] == 1.5
    assert result["debug"]["execution_source"] == "history_executions"
    assert result["debug"]["order_detail_executions_added"] == 0
    assert result["debug"]["order_detail_fee_updates"] == 2


def test_pnl_calendar_order_detail_updates_actual_prices_for_existing_executions(monkeypatch) -> None:
    symbol = "QQQ260605C520000.US"
    buy_ts = _ts("2026-06-03T14:30:00")
    sell_ts = _ts("2026-06-03T16:30:00")
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)

    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(
        svc,
        "_iter_option_executions_for_range",
        lambda *_, **__: [
            {"order_id": "buy-actual", "symbol": symbol, "side": "buy", "qty": 1, "price": 1.99, "ts": buy_ts},
            {"order_id": "sell-actual", "symbol": symbol, "side": "sell", "qty": 1, "price": 1.20, "ts": sell_ts},
        ],
    )
    monkeypatch.setattr(
        svc,
        "_iter_option_orders_for_range",
        lambda *_, **__: [
            SimpleNamespace(order_id="buy-actual", symbol=symbol),
            SimpleNamespace(order_id="sell-actual", symbol=symbol),
        ],
    )

    details = {
        "buy-actual": SimpleNamespace(
            symbol=symbol,
            side="buy",
            executed_quantity=1,
            executed_price=2.10,
            price=1.99,
            updated_at=buy_ts,
            charge_detail=SimpleNamespace(total_amount=0),
            history=[],
        ),
        "sell-actual": SimpleNamespace(
            symbol=symbol,
            side="sell",
            executed_quantity=1,
            avg_fill_price=1.32,
            price=1.20,
            updated_at=sell_ts,
            charge_detail=SimpleNamespace(total_amount=0),
            history=[],
        ),
    }
    monkeypatch.setattr(svc.broker_service, "get_order_detail", lambda _ctx, oid: details[oid])

    result = svc.get_option_pnl_calendar(
        SimpleNamespace(),
        from_date="2026-06-03",
        to_date="2026-06-03",
        tz_name="UTC",
    )

    row = result["details_by_date"]["2026-06-03"][0]
    assert row["entry_price"] == 2.10
    assert row["exit_price"] == 1.32
    assert row["realized_pnl"] == -78.0
    assert result["days"][0]["realized_pnl"] == -78.0
    assert result["debug"]["order_detail_executions_added"] == 0
    assert result["debug"]["order_detail_price_updates"] == 2


def test_pnl_calendar_accepts_datetime_execution_times(monkeypatch) -> None:
    symbol = "AAPL260619C200000.US"
    buy_time = datetime(2026, 6, 1, 14, 30, tzinfo=timezone.utc)
    sell_time = datetime(2026, 6, 1, 16, 30, tzinfo=timezone.utc)
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)

    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(
        svc,
        "_iter_option_executions_for_range",
        lambda *_, **__: [
            {"order_id": "buy-1", "symbol": symbol, "side": "buy", "qty": 1, "price": 2.0, "ts": buy_time},
            {"order_id": "sell-1", "symbol": symbol, "side": "sell", "qty": 1, "price": 3.0, "ts": sell_time},
        ],
    )
    monkeypatch.setattr(svc, "_iter_option_orders_for_range", lambda *_, **__: [])

    result = svc.get_option_pnl_calendar(
        SimpleNamespace(),
        from_date="2026-06-01",
        to_date="2026-06-01",
        tz_name="UTC",
    )

    day = result["days"][0]
    assert day["realized_pnl"] == 100.0
    assert day["closed_contracts"] == 1
    assert result["debug"]["execution_source"] == "history_executions"


def test_pnl_calendar_summary_only_suppresses_day_payload(monkeypatch) -> None:
    symbol = "AAPL260619C200000.US"
    buy_ts = _ts("2026-06-01T14:30:00")
    sell_ts = _ts("2026-06-02T16:30:00")
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)

    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(
        svc,
        "_iter_option_executions_for_range",
        lambda *_, **__: [
            {"order_id": "buy-1", "symbol": symbol, "side": "buy", "qty": 1, "price": 2.0, "ts": buy_ts},
            {"order_id": "sell-1", "symbol": symbol, "side": "sell", "qty": 1, "price": 3.0, "ts": sell_ts},
        ],
    )
    monkeypatch.setattr(svc, "_iter_option_orders_for_range", lambda *_, **__: [])

    result = svc.get_option_pnl_calendar(
        SimpleNamespace(),
        from_date="2026-06-01",
        to_date="2026-06-30",
        tz_name="UTC",
        summary_only=True,
    )

    assert result["days"] == []
    assert result["details_by_date"] == {}
    assert result["summary"]["total_realized_pnl"] == 100.0
    assert result["summary"]["total_closed_contracts"] == 1
    assert result["debug"]["summary_only"] is True


def test_worker_log_reader_uses_owner_dir_and_filters_context_and_dry_run(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    data_dir = tmp_path / "data" / "owners" / "alice" / "qqq_0dte"
    legacy_dir = tmp_path / "data" / "qqq_0dte"
    mcp_dir.mkdir()
    data_dir.mkdir(parents=True)
    legacy_dir.mkdir(parents=True)
    ledger = data_dir / "live_worker_execution_ledger.jsonl"
    legacy = legacy_dir / "live_worker_execution_ledger.jsonl"
    rows = [
        {
            "at": "2026-06-10T14:30:00+00:00",
            "order_id": "alice-buy",
            "symbol": "QQQ260610C700000.US",
            "side": "buy",
            "contracts": 1,
            "price": 2.0,
            "ts": _ts("2026-06-10T14:30:00"),
            "account_id": "acct-a",
            "broker_provider": "longbridge",
        },
        {
            "at": "2026-06-10T14:31:00+00:00",
            "order_id": "wrong-account",
            "symbol": "QQQ260610C700000.US",
            "side": "buy",
            "contracts": 1,
            "price": 9.0,
            "ts": _ts("2026-06-10T14:31:00"),
            "account_id": "acct-b",
            "broker_provider": "longbridge",
        },
        {
            "at": "2026-06-10T14:32:00+00:00",
            "order_id": "dry_run:skip",
            "symbol": "QQQ260610C700000.US",
            "side": "buy",
            "contracts": 1,
            "price": 8.0,
            "ts": _ts("2026-06-10T14:32:00"),
            "dry_run": True,
            "account_id": "acct-a",
            "broker_provider": "longbridge",
        },
    ]
    ledger.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    legacy.write_text(
        json.dumps(
            {
                "at": "2026-06-10T14:33:00+00:00",
                "order_id": "bob-legacy",
                "symbol": "QQQ260610C700000.US",
                "side": "buy",
                "contracts": 1,
                "price": 7.0,
                "ts": _ts("2026-06-10T14:33:00"),
                "owner_id": "bob",
                "account_id": "acct-a",
                "broker_provider": "longbridge",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))

    got = svc._iter_option_executions_from_worker_logs(
        from_date=date(2026, 6, 10),
        to_date=date(2026, 6, 10),
        tz_name="UTC",
        owner_id="alice",
        account_context={"owner_id": "alice", "account_id": "acct-a", "broker_provider": "longbridge"},
    )

    assert [(row["order_id"], row["price"]) for row in got] == [("alice-buy", 2.0)]
    debug = getattr(svc._iter_option_executions_from_worker_logs, "_last_debug", {})
    assert debug["rows_filtered_context"] >= 2
    assert debug["rows_filtered_dry_run"] == 1


def test_pnl_calendar_accepts_filled_quantity_and_avg_fill_price_from_order_detail(monkeypatch) -> None:
    symbol = "QQQ260610P700000.US"
    buy_ts = _ts("2026-06-10T14:30:00")
    sell_ts = _ts("2026-06-10T14:40:00")
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)
    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(svc, "_iter_option_executions_for_range", lambda *_, **__: [])
    monkeypatch.setattr(
        svc,
        "_iter_option_orders_for_range",
        lambda *_, **__: [
            SimpleNamespace(order_id="buy-filled", symbol=symbol),
            SimpleNamespace(order_id="sell-filled", symbol=symbol),
        ],
    )
    details = {
        "buy-filled": SimpleNamespace(
            symbol=symbol,
            side="buy",
            filled_quantity=1,
            avg_fill_price=1.25,
            updated_at=buy_ts,
            history=[],
        ),
        "sell-filled": SimpleNamespace(
            symbol=symbol,
            side="sell",
            filled_quantity=1,
            avg_fill_price=1.70,
            updated_at=sell_ts,
            history=[],
        ),
    }
    monkeypatch.setattr(svc.broker_service, "get_order_detail", lambda _ctx, oid: details[oid])

    result = svc.get_option_pnl_calendar(
        SimpleNamespace(),
        from_date="2026-06-10",
        to_date="2026-06-10",
        tz_name="UTC",
    )

    assert result["days"][0]["realized_pnl"] == 45.0
    assert result["details_by_date"]["2026-06-10"][0]["entry_price"] == 1.25
    assert result["details_by_date"]["2026-06-10"][0]["exit_price"] == 1.7
    assert result["debug"]["order_detail_executions_added"] == 2


def test_pnl_calendar_keeps_last_complete_day_when_broker_refresh_is_partial(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    mcp_dir.mkdir()
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)
    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(svc, "_iter_option_orders_for_range", lambda *_, **__: [])
    symbol = "QQQ260610C700000.US"
    rows = [
        {"order_id": "buy-cache", "symbol": symbol, "side": "buy", "qty": 1, "price": 2.0, "ts": _ts("2026-06-10T14:30:00")},
        {"order_id": "sell-cache", "symbol": symbol, "side": "sell", "qty": 1, "price": 3.0, "ts": _ts("2026-06-10T14:40:00")},
    ]
    current = {"rows": rows}
    monkeypatch.setattr(svc, "_iter_option_executions_for_range", lambda *_, **__: list(current["rows"]))
    kwargs = {
        "from_date": "2026-06-10",
        "to_date": "2026-06-10",
        "tz_name": "UTC",
        "owner_id": "alice",
        "account_context": {"owner_id": "alice", "account_id": "acct-a", "broker_provider": "longbridge"},
    }

    first = svc.get_option_pnl_calendar(SimpleNamespace(), **kwargs)
    current["rows"] = []
    second = svc.get_option_pnl_calendar(SimpleNamespace(), **kwargs)

    assert first["summary"]["total_realized_pnl"] == 100.0
    assert second["summary"] == first["summary"]
    assert second["details_by_date"] == first["details_by_date"]
    assert second["debug"]["calendar_cache_fallback_days"] == 1


def test_pnl_calendar_uses_cached_historical_range_without_broker_refresh(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    mcp_dir.mkdir()
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)
    symbol = "QQQ260610C700000.US"
    rows = [
        {"order_id": "buy-cache", "symbol": symbol, "side": "buy", "qty": 1, "price": 2.0, "ts": _ts("2026-06-10T14:30:00")},
        {"order_id": "sell-cache", "symbol": symbol, "side": "sell", "qty": 1, "price": 3.0, "ts": _ts("2026-06-10T14:40:00")},
    ]
    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(svc, "_iter_option_executions_for_range", lambda *_, **__: list(rows))
    monkeypatch.setattr(svc, "_iter_option_orders_for_range", lambda *_, **__: [])
    kwargs = {
        "from_date": "2026-06-10",
        "to_date": "2026-06-10",
        "tz_name": "America/New_York",
        "owner_id": "alice",
        "account_context": {"owner_id": "alice", "account_id": "acct-a", "broker_provider": "longbridge"},
    }

    first = svc.get_option_pnl_calendar(SimpleNamespace(), **kwargs)
    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: (_ for _ in ()).throw(AssertionError("should not read logs")))
    monkeypatch.setattr(svc, "_iter_option_executions_for_range", lambda *_, **__: (_ for _ in ()).throw(AssertionError("should not query executions")))
    monkeypatch.setattr(svc, "_iter_option_orders_for_range", lambda *_, **__: (_ for _ in ()).throw(AssertionError("should not query orders")))

    cached = svc.get_option_pnl_calendar(SimpleNamespace(), refresh_recent_days=3, **kwargs)

    assert cached["summary"] == first["summary"]
    assert cached["details_by_date"] == first["details_by_date"]
    assert cached["debug"]["execution_source"] == "calendar_cache"
    assert cached["debug"]["calendar_cache_read_only"] is True


def test_stock_pnl_calendar_combines_fifo_realized_and_today_floating(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    mcp_dir.mkdir()
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))
    today = datetime.now(ZoneInfo("America/New_York")).date()
    buy_ts = int(datetime(today.year, today.month, today.day, 16, 0, tzinfo=timezone.utc).timestamp())
    sell_ts = buy_ts + 60
    orders = [
        SimpleNamespace(order_id="stock-buy", symbol="AAPL.US", side="Buy", filled_quantity=10, avg_fill_price=10.0, updated_at=buy_ts),
        SimpleNamespace(order_id="stock-sell", symbol="AAPL.US", side="Sell", filled_quantity=10, avg_fill_price=12.0, updated_at=sell_ts),
    ]
    monkeypatch.setattr(svc.broker_service, "get_today_orders", lambda _ctx: orders)
    monkeypatch.setattr(svc.broker_service, "get_orders_for_range", lambda *_args, **_kwargs: [])

    result = svc.get_stock_pnl_calendar(
        SimpleNamespace(),
        from_date=today.isoformat(),
        to_date=today.isoformat(),
        tz_name="America/New_York",
        owner_id="alice",
        account_context={"owner_id": "alice", "account_id": "acct-a", "broker_provider": "longbridge"},
        positions=[{"symbol": "MSFT.US", "pnl": 17.5}],
    )

    row = result["days"][0]
    assert row["realized_pnl"] == 20.0
    assert row["realized_pnl_by_currency"] == {"USD": 20.0}
    assert row["floating_pnl"] == 17.5
    assert row["floating_pnl_by_currency"] == {"USD": 17.5}
    assert row["total_pnl"] == 37.5
    assert result["details_by_date"][today.isoformat()][0]["shares"] == 10


def test_stock_pnl_calendar_keeps_usd_and_hkd_amounts_separate(tmp_path: Path, monkeypatch) -> None:
    mcp_dir = tmp_path / "mcp_server"
    mcp_dir.mkdir()
    monkeypatch.setattr(svc, "__file__", str(mcp_dir / "options_service.py"))
    today = datetime.now(ZoneInfo("America/New_York")).date()
    buy_ts = int(datetime(today.year, today.month, today.day, 16, 0, tzinfo=timezone.utc).timestamp())
    orders = [
        SimpleNamespace(order_id="us-buy", symbol="AAPL.US", side="Buy", filled_quantity=10, avg_fill_price=10.0, updated_at=buy_ts),
        SimpleNamespace(order_id="us-sell", symbol="AAPL.US", side="Sell", filled_quantity=10, avg_fill_price=12.0, updated_at=buy_ts + 60),
        SimpleNamespace(order_id="hk-buy", symbol="00700.HK", side="Buy", filled_quantity=10, avg_fill_price=300.0, updated_at=buy_ts + 120),
        SimpleNamespace(order_id="hk-sell", symbol="00700.HK", side="Sell", filled_quantity=10, avg_fill_price=305.0, updated_at=buy_ts + 180),
    ]
    monkeypatch.setattr(svc.broker_service, "get_today_orders", lambda _ctx: orders)
    monkeypatch.setattr(svc.broker_service, "get_orders_for_range", lambda *_args, **_kwargs: [])

    result = svc.get_stock_pnl_calendar(
        SimpleNamespace(),
        from_date=today.isoformat(),
        to_date=today.isoformat(),
        tz_name="America/New_York",
        positions=[{"symbol": "MSFT.US", "pnl": 17.5}, {"symbol": "00005.HK", "pnl": -80.0}],
    )

    row = result["days"][0]
    assert row["realized_pnl_by_currency"] == {"HKD": 50.0, "USD": 20.0}
    assert row["floating_pnl_by_currency"] == {"HKD": -80.0, "USD": 17.5}
    assert row["total_pnl"] is None
    assert result["summary"]["total_pnl_by_currency"] == {"HKD": -30.0, "USD": 37.5}


def test_pnl_calendar_uses_order_aggregate_instead_of_cumulative_status_history(monkeypatch) -> None:
    symbol = "QQQ260610P700000.US"
    buy_ts = _ts("2026-06-10T14:30:00")
    sell_ts = _ts("2026-06-10T14:40:00")
    monkeypatch.setattr(svc, "_estimate_fee_per_contract", lambda *_args, **_kwargs: 0.0)
    monkeypatch.setattr(svc, "_iter_option_executions_from_worker_logs", lambda **_: [])
    monkeypatch.setattr(svc, "_iter_option_executions_for_range", lambda *_, **__: [])
    monkeypatch.setattr(
        svc,
        "_iter_option_orders_for_range",
        lambda *_, **__: [SimpleNamespace(order_id="buy-2", symbol=symbol), SimpleNamespace(order_id="sell-2", symbol=symbol)],
    )
    details = {
        "buy-2": SimpleNamespace(
            symbol=symbol,
            side="buy",
            filled_quantity=2,
            avg_fill_price=2.0,
            updated_at=buy_ts,
            history=[
                SimpleNamespace(status="partial_filled", quantity=1, price=2.0, time=buy_ts - 10),
                SimpleNamespace(status="filled", quantity=2, price=2.0, time=buy_ts),
            ],
        ),
        "sell-2": SimpleNamespace(
            symbol=symbol,
            side="sell",
            filled_quantity=2,
            avg_fill_price=3.0,
            updated_at=sell_ts,
            history=[
                SimpleNamespace(status="partial_filled", quantity=1, price=3.0, time=sell_ts - 10),
                SimpleNamespace(status="filled", quantity=2, price=3.0, time=sell_ts),
            ],
        ),
    }
    monkeypatch.setattr(svc.broker_service, "get_order_detail", lambda _ctx, oid: details[oid])

    result = svc.get_option_pnl_calendar(SimpleNamespace(), from_date="2026-06-10", to_date="2026-06-10", tz_name="UTC")

    assert result["summary"]["total_realized_pnl"] == 200.0
    assert result["summary"]["total_closed_contracts"] == 2
    assert result["summary"]["total_trades"] == 1
