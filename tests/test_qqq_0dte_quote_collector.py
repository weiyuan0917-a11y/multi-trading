from __future__ import annotations

from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from api.main import app
from api import runtime_bridge
from api import qqq_0dte_quote_collector_worker as quote_collector_worker
from api.qqq_0dte_quote_collector_worker import (
    _RequestGuard,
    _depth_broad_refresh_due,
    _timestamp_utc_iso,
    _quote_snapshot_from_obj,
    _quote_map,
    _quote_stale_reason,
    _allocate_dte_budgets,
    _build_dte_depth_budget,
    _persist_dte_contract_manifest,
    _select_strategy_core_targets,
    apply_quota_degradation,
    collect_once,
    collect_universe_once,
    is_us_market_trading_day,
    product_profile,
    request_usage_summary,
    select_expiries,
    select_strike_rows,
    standardize_contract,
)
from api.services.qqq_0dte_quote_store import (
    insert_quote_snapshots,
    quote_chain_metrics,
    quote_data_quality,
    quote_store_summary,
    query_quote_snapshots,
    replay_quote_chain,
)
from api.services.qqq_0dte_option_flow import compute_option_flow_metrics


def test_product_profile_distinguishes_vix_and_index_products() -> None:
    assert product_profile("VIX.US")["product_class"] == "volatility_index"
    assert product_profile("SPX.US")["product_class"] == "index"
    assert product_profile("QQQ.US")["product_class"] == "equity_etf"


def test_dte_budget_allocator_supports_ratios_and_is_bounded() -> None:
    assert _allocate_dte_budgets(56, [0, 1], {"ratios": {"0dte": 0.5, "1": 0.5}}) == {0: 28, 1: 28}
    assert _allocate_dte_budgets(5, [0, 1], {"budgets": {"0": 4, "1": 4}}) == {0: 3, 1: 2}
    assert _allocate_dte_budgets(56, [0, 1], {"0dte": {"budget": 40}, "1dte": {"budget": 16}}) == {0: 40, 1: 16}


def test_dte_budget_manifest_uses_provider_ordinal_expiry() -> None:
    result = _build_dte_depth_budget(
        {
            "depth_fallback_max_symbols_per_poll": 56,
            "dte_budget": {"enabled": True, "budgets": {"0": 40, "1": 16}},
        },
        selected_expiries=[date(2026, 5, 28), date(2026, 5, 29)],
        available_expiries=[date(2026, 5, 28), date(2026, 5, 29), date(2026, 6, 5)],
        today_et=date(2026, 5, 28),
    )
    assert result["dte_budget_enabled"] is True
    assert result["expiry_dtes"] == {"2026-05-28": 0, "2026-05-29": 1}
    assert result["by_dte"]["0"]["initial"] == 40
    assert result["by_dte"]["1"]["initial"] == 16


def test_strategy_core_manifest_is_frozen_while_discovery_rotates(tmp_path: Path) -> None:
    db_path = tmp_path / "core-manifest.sqlite3"
    targets = [
        {
            "option_symbol": f"QQQ260528{'C' if index % 2 == 0 else 'P'}{50000 + index:08d}.US",
            "right": "C" if index % 2 == 0 else "P",
            "strike": 500.0 + index * 0.5,
            "expiry": "2026-05-28",
            "underlying": "QQQ.US",
        }
        for index in range(20)
    ]
    raw = {
        "owner_id": "alice",
        "db_path": str(db_path),
        "strategy_core_manifest": {
            "enabled": True,
            "size": 6,
            "min_size": 4,
            "max_size": 8,
            "discovery_size": 8,
            "rotation_step": 3,
        },
    }
    first_core, first_discovery, _ = _select_strategy_core_targets(
        raw,
        targets,
        worker_priorities={},
        spot=500.0,
        session_date=date(2026, 5, 28),
        expiry=date(2026, 5, 28),
        dte=0,
        now_et=datetime(2026, 5, 28, 9, 30, tzinfo=ZoneInfo("America/New_York")),
    )
    _persist_dte_contract_manifest(
        raw,
        session_date=date(2026, 5, 28),
        expiry=date(2026, 5, 28),
        dte=0,
        targets=first_core + first_discovery,
        core_symbols={item["option_symbol"] for item in first_core},
        discovery_symbols={item["option_symbol"] for item in first_discovery},
    )
    second_core, second_discovery, _ = _select_strategy_core_targets(
        raw,
        targets,
        worker_priorities={},
        spot=500.0,
        session_date=date(2026, 5, 28),
        expiry=date(2026, 5, 28),
        dte=0,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )
    assert len(first_core) == len(second_core) == 6
    assert {item["option_symbol"] for item in first_core} == {item["option_symbol"] for item in second_core}
    assert {item["option_symbol"] for item in first_discovery} != {item["option_symbol"] for item in second_discovery}


def test_dte_budget_rebalances_to_cover_strategy_core() -> None:
    result = _build_dte_depth_budget(
        {
            "depth_fallback_max_symbols_per_poll": 56,
            "dte_budget": {"enabled": True, "budgets": {"0": 2, "1": 54}},
            "strategy_core_manifest": {"enabled": True, "size": 6},
        },
        selected_expiries=[date(2026, 5, 28), date(2026, 5, 29)],
        available_expiries=[date(2026, 5, 28), date(2026, 5, 29)],
        today_et=date(2026, 5, 28),
    )
    assert result["by_dte"]["0"]["initial"] == 6
    assert result["by_dte"]["0"]["strategy_core_budget_shortfall"] == 0
    assert result["by_dte"]["1"]["initial"] == 50
    assert result["strategy_core_budget_rebalanced"] is True


def test_quota_usage_summary_and_degradation(monkeypatch, tmp_path: Path) -> None:
    events = tmp_path / "collector_events.jsonl"
    events.write_text(
        '{"at":"2026-09-01T10:00:00+00:00","event":"collect_once","request_stats":{"calls":9,"retries":1,"failures":0,"timeouts":0}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("api.qqq_0dte_quote_collector_worker.EVENTS_FILE", str(events))
    raw = {
        "request_quota_enabled": True,
        "request_quota_daily_limit": 10,
        "request_cost_per_request": 0.01,
        "request_quota_degrade_pct": 0.85,
        "request_quota_core_underlyings": ["QQQ.US"],
        "underlyings": [
            {"underlying": "QQQ.US", "enabled": True},
            {"underlying": "NVDA.US", "enabled": True},
        ],
    }
    usage = request_usage_summary(raw, now_et=datetime(2026, 9, 1, 12, 0, tzinfo=ZoneInfo("America/New_York")))
    assert usage["calls"] == 9
    assert usage["state"] == "degraded"
    degraded = apply_quota_degradation(raw, usage)
    assert degraded["underlyings"][0]["enabled"] is True
    assert degraded["underlyings"][1]["enabled"] is False


def test_quote_map_can_skip_duplicate_normal_quote_fallback(monkeypatch) -> None:
    calls: list[str] = []

    class _Context:
        pass

    def fake_option_quotes(_ctx, symbols):
        calls.append("option_quote")
        return []

    def fake_quotes(_ctx, symbols):
        calls.append("quote_fallback")
        return []

    monkeypatch.setattr(quote_collector_worker.broker_service, "get_option_quotes", fake_option_quotes)
    monkeypatch.setattr(quote_collector_worker.broker_service, "get_quotes", fake_quotes)
    result = _quote_map(_Context(), ["QQQ260930C00740000.US"], fallback_enabled=False)
    assert result == {}
    assert calls == ["option_quote"]


class _FakeQuoteContext:
    def quote(self, symbols):
        out = []
        for symbol in symbols:
            if symbol == "QQQ.US":
                out.append(SimpleNamespace(symbol=symbol, last_done=500.0, prev_close=499.0))
            else:
                out.append(SimpleNamespace(symbol=symbol, last_done=1.23, bid_price=1.2, ask_price=1.26, volume=10))
        return out

    def option_chain_expiry_date_list(self, _symbol):
        return [date(2026, 5, 28)]

    def option_chain_info_by_date(self, _symbol, target):
        rows = []
        for strike in range(480, 522):
            rows.append(
                SimpleNamespace(
                    price=float(strike),
                    call_symbol=f"QQQ260528C{strike:08d}.US",
                    put_symbol=f"QQQ260528P{strike:08d}.US",
                    standard=True,
                )
            )
        return rows

    def option_quote(self, symbols):
        return [
            SimpleNamespace(
                symbol=symbol,
                last_done=1.0 + idx * 0.01,
                bid_price=0.95 + idx * 0.01,
                ask_price=1.05 + idx * 0.01,
                volume=idx + 1,
                open_interest=100 + idx,
                iv=0.2,
                delta=0.5,
            )
            for idx, symbol in enumerate(symbols)
        ]

    def depth(self, symbol):
        return SimpleNamespace(
            bids=[SimpleNamespace(price=0.91, volume=12)],
            asks=[SimpleNamespace(price=1.09, volume=15)],
        )


class _StaleCompleteQuoteContext(_FakeQuoteContext):
    def __init__(self) -> None:
        self.depth_calls: list[str] = []

    def option_quote(self, symbols):
        return [
            SimpleNamespace(
                symbol=symbol,
                timestamp=datetime(2026, 5, 28, 13, 20, tzinfo=timezone.utc),
                last_done=1.0 + index * 0.01,
                bid_price=0.95 + index * 0.01,
                ask_price=1.05 + index * 0.01,
                bid_size=11,
                ask_size=12,
                volume=index + 1,
                open_interest=100 + index,
                iv=0.2,
                delta=0.5,
            )
            for index, symbol in enumerate(symbols)
        ]

    def depth(self, symbol):
        self.depth_calls.append(symbol)
        return SimpleNamespace(
            bids=[SimpleNamespace(price=1.11, volume=21)],
            asks=[SimpleNamespace(price=1.19, volume=22)],
        )


class _PartialDepthQuoteContext(_StaleCompleteQuoteContext):
    def depth(self, symbol):
        self.depth_calls.append(symbol)
        return SimpleNamespace(
            bids=[SimpleNamespace(price=1.11, volume=21)],
            asks=[],
        )


class _PartialThenCompleteCoreContext(_StaleCompleteQuoteContext):
    def depth(self, symbol):
        self.depth_calls.append(symbol)
        if len(self.depth_calls) <= 3:
            return SimpleNamespace(
                bids=[SimpleNamespace(price=1.11, volume=21)],
                asks=[],
            )
        return SimpleNamespace(
            bids=[SimpleNamespace(price=1.11, volume=21)],
            asks=[SimpleNamespace(price=1.19, volume=22)],
        )


class _IncompleteNearMoneyQuoteContext(_StaleCompleteQuoteContext):
    """Provider leaves size out; depth supplies one coherent executable quote."""

    def option_quote(self, symbols):
        return [
            SimpleNamespace(
                symbol=symbol,
                timestamp=datetime(2026, 5, 28, 13, 20, tzinfo=timezone.utc),
                last_done=1.0 + index * 0.01,
                bid_price=0.95 + index * 0.01,
                ask_price=1.05 + index * 0.01,
                volume=index + 1,
                open_interest=100 + index,
                iv=0.2,
                delta=0.5,
            )
            for index, symbol in enumerate(symbols)
        ]


class _FutureNearMoneyQuoteContext(_StaleCompleteQuoteContext):
    """Provider timestamp is materially ahead; depth must be the only recovery."""

    def option_quote(self, symbols):
        return [
            SimpleNamespace(
                symbol=symbol,
                timestamp=datetime(2026, 5, 28, 13, 35, tzinfo=timezone.utc),
                last_done=1.0 + index * 0.01,
                bid_price=0.95 + index * 0.01,
                ask_price=1.05 + index * 0.01,
                bid_size=11,
                ask_size=12,
                volume=index + 1,
                open_interest=100 + index,
                iv=0.2,
                delta=0.5,
            )
            for index, symbol in enumerate(symbols)
        ]


class _FakeCandlestickContext:
    def __init__(self, initial):
        self.initial = initial
        self.callback = None
        self.subscribe_calls = []

    def set_on_candlestick(self, callback):
        self.callback = callback

    def subscribe_candlesticks(self, symbol, period):
        self.subscribe_calls.append((symbol, period))
        return self.initial


def _reset_underlying_push_state(monkeypatch) -> None:
    monkeypatch.setattr(quote_collector_worker, "_UNDERLYING_PUSH_CONTEXT_ID", None)
    monkeypatch.setattr(quote_collector_worker, "_UNDERLYING_PUSH_CALLBACK", None)
    monkeypatch.setattr(
        quote_collector_worker,
        "_UNDERLYING_PUSH_STATE",
        {
            "enabled": False,
            "registered": False,
            "symbol": "QQQ.US",
            "period": "1m",
            "source": "longbridge_candlestick_push",
            "initial_bars": 0,
            "confirmed_events": 0,
            "added_bars": 0,
            "last_event_at": None,
            "last_error": None,
        },
    )


def test_underlying_minute_push_reuses_context_and_batches_initial_bars(monkeypatch) -> None:
    _reset_underlying_push_state(monkeypatch)
    candles = [
        SimpleNamespace(
            timestamp=datetime(2026, 9, 17, 13, 30 + minute, tzinfo=timezone.utc),
            open=500 + minute,
            high=501 + minute,
            low=499 + minute,
            close=500.5 + minute,
            volume=1000 + minute,
        )
        for minute in range(2)
    ]
    context = _FakeCandlestickContext(candles)
    captured = []

    def fake_capture(payload, *, root, now):
        captured.append((payload, root, now))
        return {"added_bars": len(payload["items"])}

    monkeypatch.setattr(quote_collector_worker, "capture_underlying_payload", fake_capture)

    first = quote_collector_worker._ensure_underlying_minute_push(context, {})
    second = quote_collector_worker._ensure_underlying_minute_push(context, {})

    assert first["registered"] is True
    assert second["registered"] is True
    assert len(context.subscribe_calls) == 1
    assert len(captured) == 1
    assert len(captured[0][0]["items"]) == 2
    assert captured[0][0]["item_date_timezone"] == "UTC"
    assert captured[0][1] == Path(quote_collector_worker.ROOT)
    assert captured[0][2].tzinfo == timezone.utc
    assert first["initial_bars"] == 2
    assert first["added_bars"] == 2

    assert context.callback is not None
    context.callback("QQQ.US", SimpleNamespace(candlestick=candles[0], is_confirmed=False))
    assert len(captured) == 1
    context.callback("QQQ.US", SimpleNamespace(candlestick=candles[1], is_confirmed=True))
    assert len(captured) == 2
    assert quote_collector_worker._underlying_push_status()["confirmed_events"] == 1
    assert quote_collector_worker._underlying_push_status()["added_bars"] == 3


def test_underlying_minute_push_is_best_effort_for_unsupported_provider(monkeypatch) -> None:
    _reset_underlying_push_state(monkeypatch)

    status = quote_collector_worker._ensure_underlying_minute_push(object(), {})

    assert status["enabled"] is False
    assert status["registered"] is False
    assert status["last_error"] == "provider_candlestick_push_unsupported"


def test_select_strike_rows_uses_spot_center_and_15_each_side():
    rows = [{"strike": float(x)} for x in range(480, 522)]
    selected = select_strike_rows(rows, 500.0, 15)
    assert len(selected) == 31
    assert selected[0]["strike"] == 485.0
    assert selected[-1]["strike"] == 515.0


def test_select_expiries_honors_each_strategy_and_bounds_result_count():
    today = date(2026, 5, 28)
    expiries = [today, date(2026, 5, 29), date(2026, 6, 5), date(2026, 6, 12)]

    assert select_expiries(expiries, today_et=today, mode="zero_dte")[0] == [today]
    assert select_expiries(expiries, today_et=today, mode="nearest")[0] == [today]
    assert select_expiries(expiries, today_et=today, mode="selected_dtes", selected_dtes=[1, 3])[0] == [date(2026, 5, 29), date(2026, 6, 12)]
    assert select_expiries(expiries, today_et=today, mode="all_within_days", expiry_days=8)[0] == [today, date(2026, 5, 29), date(2026, 6, 5)]


def test_select_expiries_uses_next_available_expiry_across_weekend():
    friday = date(2026, 9, 25)
    expiries = [friday, date(2026, 9, 28), date(2026, 9, 29)]

    assert select_expiries(
        expiries,
        today_et=friday,
        mode="selected_dtes",
        selected_dtes=[0, 1],
    )[0] == [friday, date(2026, 9, 28)]


def test_standardize_contract_and_market_calendar():
    contract = standardize_contract(
        underlying="spx",
        expiry=date(2026, 5, 29),
        right="put",
        strike=5200,
        option_symbol="SPXW260529P05200000.US",
    )
    assert contract["contract_key"] == "SPX.US|2026-05-29|P|5200.0000|SPXW260529P05200000.US"
    assert contract["product_class"] == "index"
    assert contract["multiplier"] == 100
    assert is_us_market_trading_day(date(2026, 5, 29)) is True
    assert is_us_market_trading_day(date(2026, 5, 25)) is False  # Memorial Day


def test_request_guard_retries_transient_failure_and_records_stats():
    guard = _RequestGuard({"request_min_interval_seconds": 0, "request_max_retries": 2, "request_backoff_seconds": 0})
    attempts = {"count": 0}

    def flaky():
        attempts["count"] += 1
        if attempts["count"] < 2:
            raise RuntimeError("temporary")
        return {"ok": True}

    assert guard.call("test", flaky) == {"ok": True}
    assert attempts["count"] == 2
    assert guard.stats["retries"] == 1


def test_collector_budget_uses_connected_account_provider_when_config_is_empty(tmp_path: Path, monkeypatch):
    quote_ctx = object()
    registry = SimpleNamespace(
        ensure_contexts=lambda account_id, owner_id: (quote_ctx, object(), "acct-1"),
        get_account_record=lambda account_id, owner_id: SimpleNamespace(broker_provider="longbridge"),
    )
    monkeypatch.setattr(quote_collector_worker, "get_account_registry", lambda: registry)
    monkeypatch.setattr(quote_collector_worker, "load_config", lambda path: {
        "owner_id": "alice",
        "account_id": None,
        "broker_provider": None,
        "request_shared_budget_path": str(tmp_path / "budget.sqlite3"),
    })
    monkeypatch.setattr(quote_collector_worker, "is_collect_window", lambda now_et, raw: True)
    monkeypatch.setattr(quote_collector_worker, "_ensure_underlying_minute_push", lambda ctx, raw: {})
    monkeypatch.setattr(quote_collector_worker, "request_usage_summary", lambda raw, now_et: {})
    monkeypatch.setattr(quote_collector_worker, "apply_quota_degradation", lambda raw, usage: dict(raw))
    monkeypatch.setattr(quote_collector_worker, "quote_store_summary", lambda *args, **kwargs: {})
    runtime_payloads = []
    collector_events = []
    for name in ("_write_pid", "_remove_pid", "_remove_file"):
        monkeypatch.setattr(quote_collector_worker, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(quote_collector_worker, "_append_event", lambda event: collector_events.append(event))
    monkeypatch.setattr(quote_collector_worker, "_write_runtime", lambda payload, **kwargs: runtime_payloads.append(payload))
    stop_checks = iter((False, True, True))
    monkeypatch.setattr(quote_collector_worker, "_should_stop", lambda: next(stop_checks))
    captured = {}

    def collect(raw, **kwargs):
        captured.update(raw)
        return {"status": "ok"}

    monkeypatch.setattr(quote_collector_worker, "collect_universe_once", collect)
    quote_collector_worker.run_loop(str(tmp_path / "config.json"))

    assert captured["account_id"] == "acct-1"
    assert captured["broker_provider"] == "longbridge"
    runtime = next(payload for payload in runtime_payloads if payload.get("collector") == "qqq_0dte_quote_collector")
    runtime_timings = runtime["collector_timings_ms"]
    assert runtime_timings["collection"] >= 0
    assert runtime_timings["daily_summary"] >= 0
    event = next(item for item in collector_events if item.get("event") == "collect_once")
    event_timings = event["collector_timings_ms"]
    assert event_timings["collection"] >= 0
    assert event_timings["daily_summary"] >= 0
    assert event_timings["runtime_status_write"] >= 0
    assert event_timings["loop_before_event_write"] >= event_timings["runtime_status_write"]
    guard = _RequestGuard(captured, db_path=str(tmp_path / "quotes.sqlite3"))
    assert guard.shared_budget is not None
    assert guard.shared_budget.key == "longbridge|acct-1|broker_market_data"
    guard.shared_budget.close()
    _, _, context = quote_collector_worker._ensure_quote_context({
        "owner_id": "alice", "broker_provider": "fosun",
    })
    assert context["broker_provider"] == "longbridge"


def test_collector_uses_global_longbridge_market_data_route(monkeypatch):
    quote_ctx = object()
    route = SimpleNamespace(
        execution_account_id="fosun-execution",
        market_data_account="longbridge_global",
    )
    info = SimpleNamespace(quote_ctx=quote_ctx, source="user_env:alice")

    monkeypatch.setattr(quote_collector_worker, "resolve_account_routing", lambda _owner: route)
    monkeypatch.setattr(quote_collector_worker, "get_global_longbridge_quote_context", lambda _owner: info)

    class RegistryMustNotBeUsed:
        def ensure_contexts(self, *_args, **_kwargs):
            raise AssertionError("global Longbridge route must not use execution account contexts")

    monkeypatch.setattr(quote_collector_worker, "get_account_registry", lambda: RegistryMustNotBeUsed())

    qctx, account_id, context = quote_collector_worker._ensure_quote_context({"owner_id": "alice"})

    assert qctx is quote_ctx
    assert account_id == "longbridge_global"
    assert context["broker_provider"] == "longbridge"
    assert context["market_data_account"] == "longbridge_global"
    assert context["market_data_source"] == "user_env:alice"


def test_quote_context_diagnostics_are_redacted_and_deduplicated(monkeypatch, capsys):
    monkeypatch.setattr(quote_collector_worker, "_LAST_QUOTE_CONTEXT_DIAGNOSTIC_KEY", None)
    monkeypatch.setattr(quote_collector_worker, "_longbridge_sdk_version", lambda: "4.0.5")
    monkeypatch.setattr(
        quote_collector_worker,
        "LONGBRIDGE_HTTP_URL",
        "https://api.example.test/v1?access_token=secret",
    )
    monkeypatch.setattr(
        quote_collector_worker,
        "LONGBRIDGE_QUOTE_WS_URL",
        "wss://quote.example.test/v2#secret",
    )
    context = {
        "owner_id": "alice",
        "account_id": "test-account",
        "broker_provider": "longbridge",
        "market_data_account": "test-account",
        "market_data_source": "collector_account_override",
    }

    quote_collector_worker._print_quote_context_diagnostics(context)
    quote_collector_worker._print_quote_context_diagnostics(context)

    output = capsys.readouterr().out
    assert output.count("quote_context") == 1
    assert '"sdk_package":"longbridge"' in output
    assert '"sdk_version":"4.0.5"' in output
    assert '"http_endpoint":"https://api.example.test/v1"' in output
    assert '"quote_websocket_endpoint":"wss://quote.example.test/v2"' in output
    assert "secret" not in output


def test_collector_allows_explicit_market_data_account_to_differ_from_execution(monkeypatch):
    quote_ctx = object()
    calls = []
    route = SimpleNamespace(
        execution_account_id="fosun-execution",
        market_data_account="fosun-quotes",
    )

    class Registry:
        def ensure_contexts(self, account_id, owner_id=None, **kwargs):
            calls.append((account_id, owner_id, kwargs))
            return quote_ctx, object(), "fosun-quotes"

        def get_account_record(self, account_id, owner_id=None):
            return SimpleNamespace(broker_provider="fosun")

    monkeypatch.setattr(quote_collector_worker, "resolve_account_routing", lambda _owner: route)
    monkeypatch.setattr(quote_collector_worker, "get_account_registry", lambda: Registry())

    qctx, account_id, context = quote_collector_worker._ensure_quote_context({"owner_id": "alice"})

    assert qctx is quote_ctx
    assert account_id == "fosun-quotes"
    assert context["broker_provider"] == "fosun"
    assert context["market_data_account"] == "fosun-quotes"
    assert calls == [
        (
            "fosun-quotes",
            "alice",
            {"allow_non_default": True, "allow_manual_reconnect": True},
        )
    ]


def test_collector_falls_back_to_owner_longbridge_quote_context_when_worker_cannot_load_dpapi_account(monkeypatch):
    quote_ctx = object()
    route = SimpleNamespace(
        execution_account_id="fosun-execution",
        market_data_account="longbridge-account",
    )
    info = SimpleNamespace(quote_ctx=quote_ctx, source="user_env:alice")

    class Registry:
        def ensure_contexts(self, *_args, **_kwargs):
            raise ValueError("account_not_found: longbridge-account")

    monkeypatch.setattr(quote_collector_worker, "resolve_account_routing", lambda _owner: route)
    monkeypatch.setattr(quote_collector_worker, "get_account_registry", lambda: Registry())
    monkeypatch.setattr(quote_collector_worker, "_persisted_account_provider", lambda _owner, _account: "longbridge")
    monkeypatch.setattr(quote_collector_worker, "get_global_longbridge_quote_context", lambda _owner: info)

    qctx, account_id, context = quote_collector_worker._ensure_quote_context({"owner_id": "alice"})

    assert qctx is quote_ctx
    assert account_id == "longbridge-account"
    assert context["broker_provider"] == "longbridge"
    assert context["market_data_account"] == "longbridge-account"
    assert context["market_data_source"] == "user_env:alice:account_fallback"


def test_request_guard_adapts_to_provider_rate_limit_and_recovers():
    guard = _RequestGuard(
        {
            "request_min_interval_seconds": 0.01,
            "request_max_retries": 1,
            "request_backoff_seconds": 0,
            "request_adaptive_backoff_seconds": 0.001,
            "request_adaptive_max_interval_seconds": 0.2,
            "request_adaptive_decay_after_successes": 2,
        }
    )
    attempts = {"count": 0}

    def rate_limited_once():
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("HTTP 429 rate limit")
        return {"ok": True}

    assert guard.call("adaptive", rate_limited_once) == {"ok": True}
    assert guard.stats["provider_rate_limited"] == 1
    assert guard.stats["adaptive_throttle_increases"] == 1
    assert guard.stats["adaptive_interval_seconds"] > 0.01
    assert guard.stats["local_throttle_wait_ms"] >= 0
    assert guard._pending_events[0]["provider_rate_limited"] is True

    guard.call("adaptive-success", lambda: {"ok": True})
    guard.call("adaptive-success-2", lambda: {"ok": True})
    assert guard.stats["adaptive_throttle_decays"] >= 1


def test_quote_snapshot_preserves_provider_time_and_market_metadata() -> None:
    quote = SimpleNamespace(
        symbol="QQQ260528C00500000.US",
        timestamp=datetime(2026, 5, 28, 13, 30, 1, tzinfo=timezone.utc),
        last_done=1.25,
        bid=1.2,
        ask=1.3,
        bid_volume=12,
        ask_quantity=15,
        turnover=12500.5,
        trade_status="Normal",
        contract_multiplier=100,
        delta=0.5,
        gamma=0.01,
        theta=-0.02,
        vega=0.03,
    )

    snapshot = _quote_snapshot_from_obj(quote, "")

    assert snapshot["provider_quote_ts_utc"] == "2026-05-28T13:30:01+00:00"
    assert snapshot["bid_size"] == 12.0
    assert snapshot["ask_size"] == 15.0
    assert snapshot["turnover"] == 12500.5
    assert snapshot["trade_status"] == "Normal"
    assert snapshot["contract_size"] == 100.0


def test_naive_provider_timestamp_uses_explicit_longbridge_timezone() -> None:
    naive = datetime(2026, 5, 28, 21, 30, 1)
    source_tz = ZoneInfo("Asia/Shanghai")

    assert _timestamp_utc_iso(naive, naive_timezone=source_tz) == "2026-05-28T13:30:01+00:00"

    quote = SimpleNamespace(
        symbol="QQQ260528C00500000.US",
        timestamp=naive,
        last_done=1.25,
        bid=1.2,
        ask=1.3,
    )
    snapshot = _quote_snapshot_from_obj(quote, "", naive_timezone=source_tz)
    assert snapshot["provider_quote_ts_utc"] == "2026-05-28T13:30:01+00:00"
    assert snapshot["provider_timestamp_timezone_unknown"] is False

    received_at = datetime(2026, 5, 28, 13, 30, 5, tzinfo=timezone.utc)
    age = quote_collector_worker._provider_quote_age_seconds(
        received_at,
        snapshot["provider_quote_ts_utc"],
    )
    assert age == 4.0
    assert _quote_stale_reason("option_quote", age) is None


def test_unknown_provider_timestamp_timezone_remains_blocked() -> None:
    quote = SimpleNamespace(
        symbol="QQQ260528C00500000.US",
        timestamp=datetime(2026, 5, 28, 21, 30, 1),
        last_done=1.25,
        bid=1.2,
        ask=1.3,
    )
    snapshot = _quote_snapshot_from_obj(quote, "", naive_timezone=None)
    assert snapshot["provider_quote_ts_utc"] is None
    assert snapshot["provider_timestamp_timezone_unknown"] is True
    assert _quote_stale_reason(
        "option_quote",
        None,
        provider_timestamp_unknown=True,
    ) == "provider_timestamp_timezone_unknown"


def test_generic_naive_timestamp_keeps_utc_compatibility_for_candles() -> None:
    assert _timestamp_utc_iso(datetime(2026, 5, 28, 13, 30, 1)) == "2026-05-28T13:30:01+00:00"


def test_future_provider_timestamp_is_explicitly_stale() -> None:
    received_at = datetime(2026, 5, 28, 13, 30, tzinfo=timezone.utc)
    assert _quote_stale_reason("option_quote", -30.0) == "provider_quote_time_in_future"
    assert _quote_stale_reason("option_quote", -1.0) is None
    assert _quote_stale_reason("option_quote", 121.0) == "provider_quote_age_exceeded"
    assert _quote_stale_reason("missing", None) == "no_quote_or_last"


def test_quote_store_inserts_snapshots_and_minute_bars(tmp_path: Path):
    db = tmp_path / "quotes.sqlite3"
    rows = [
        {
            "ts_utc": "2026-05-28T13:30:05+00:00",
            "ts_et": "2026-05-28T09:30:05-04:00",
            "minute_et": "2026-05-28T09:30:00-04:00",
            "underlying": "QQQ.US",
            "underlying_price": 500.0,
            "option_symbol": "QQQ260528C00500000.US",
            "expiry": "2026-05-28",
            "right": "C",
            "strike": 500.0,
            "bid": 1.2,
            "ask": 1.3,
            "last": 1.25,
            "quote_source": "option_quote",
            "provider_quote_ts_utc": "2026-05-28T13:30:01+00:00",
            "provider_timestamp_timezone": "Asia/Shanghai",
            "collector_received_ts_utc": "2026-05-28T13:30:05+00:00",
            "quote_age_seconds": 4.0,
            "trade_status": "Normal",
            "turnover": 1200.0,
            "contract_size": 100,
            "greek_source": "provider",
            "stale_reason": None,
        },
        {
            "ts_utc": "2026-05-28T13:30:45+00:00",
            "ts_et": "2026-05-28T09:30:45-04:00",
            "minute_et": "2026-05-28T09:30:00-04:00",
            "underlying": "QQQ.US",
            "underlying_price": 501.0,
            "option_symbol": "QQQ260528C00500000.US",
            "expiry": "2026-05-28",
            "right": "C",
            "strike": 500.0,
            "bid": 1.4,
            "ask": 1.5,
            "last": 1.45,
            "quote_source": "option_quote",
        },
    ]
    result = insert_quote_snapshots(rows, db_path=str(db))
    assert result["inserted"] == 2
    summary = quote_store_summary(str(db), day_et="2026-05-28")
    assert summary["snapshots"] == 2
    assert summary["minute_bars"] == 1
    latest = summary["latest_rows"][0]
    assert latest["samples"] == 2
    assert latest["bid"] == 1.4
    assert latest["ask"] == 1.5
    snapshots = query_quote_snapshots(str(db), day_et="2026-05-28", underlying="QQQ.US", limit=10)
    first = snapshots["rows"][0]
    assert first["provider_quote_ts_utc"] == "2026-05-28T13:30:01+00:00"
    assert first["provider_timestamp_timezone"] == "Asia/Shanghai"
    assert first["collector_received_ts_utc"] == "2026-05-28T13:30:05+00:00"
    assert first["quote_age_seconds"] == 4.0
    assert first["greek_source"] == "provider"


def test_quote_store_summary_can_filter_underlying(tmp_path: Path):
    db = tmp_path / "quotes.sqlite3"
    rows = []
    for underlying, option_symbol in (
        ("QQQ.US", "QQQ260528C00500000.US"),
        ("SPY.US", "SPY260528C00600000.US"),
    ):
        rows.append(
            {
                "ts_utc": "2026-05-28T13:30:05+00:00",
                "ts_et": "2026-05-28T09:30:05-04:00",
                "minute_et": "2026-05-28T09:30:00-04:00",
                "underlying": underlying,
                "underlying_price": 500.0,
                "option_symbol": option_symbol,
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0,
                "bid": 1.0,
                "ask": 1.1,
                "bid_size": 10,
                "ask_size": 12,
                "last": 1.05,
                "quote_source": "test",
            }
        )
    insert_quote_snapshots(rows, db_path=str(db))

    all_symbols = quote_store_summary(str(db), day_et="2026-05-28")
    qqq_only = quote_store_summary(str(db), day_et="2026-05-28", underlying="qqq.us")

    assert all_symbols["symbols"] == 2
    assert qqq_only["symbols"] == 1
    assert qqq_only["underlying"] == "QQQ.US"
    assert qqq_only["latest_rows"][0]["underlying"] == "QQQ.US"


def test_quote_store_summary_uses_half_open_day_range(tmp_path: Path):
    db = tmp_path / "quotes.sqlite3"
    rows = []
    for day, second, option_symbol in (
        ("2026-05-28", "59", "QQQ260528C00500000.US"),
        ("2026-05-29", "00", "QQQ260529C00500000.US"),
    ):
        rows.append(
            {
                "ts_utc": f"{day}T13:30:{second}+00:00",
                "ts_et": f"{day}T09:30:{second}-04:00",
                "minute_et": f"{day}T23:59:00-04:00" if day == "2026-05-28" else f"{day}T00:00:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": option_symbol,
                "expiry": day,
                "right": "C",
                "strike": 500.0,
                "bid": 1.0,
                "ask": 1.1,
                "quote_source": "test",
            }
        )
    insert_quote_snapshots(rows, db_path=str(db))

    summary = quote_store_summary(str(db), day_et="2026-05-28")

    assert summary["snapshots"] == 1
    assert summary["minute_bars"] == 1
    assert summary["latest_rows"][0]["minute_et"].startswith("2026-05-28T")


def test_quote_data_quality_reports_missing_greeks_without_marking_quotes_unavailable(tmp_path: Path):
    db = tmp_path / "quotes.sqlite3"
    rows = []
    for index in range(4):
        rows.append(
            {
                "ts_utc": f"2026-05-28T13:30:{index:02d}+00:00",
                "ts_et": f"2026-05-28T09:30:{index:02d}-04:00",
                "minute_et": "2026-05-28T09:30:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": f"QQQ260528C{500 + index:08d}.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0 + index,
                "bid": 1.0,
                "ask": 1.1,
                "last": 1.05,
                "bid_size": 10,
                "ask_size": 12,
                "open_interest": 100,
                "iv": 0.2,
                "delta": 0.5,
                "gamma": 0.01 if index < 2 else None,
                "theta": -0.02 if index < 2 else None,
                "vega": 0.03 if index < 2 else None,
                "quote_source": "test",
            }
        )
    insert_quote_snapshots(rows, db_path=str(db))

    quality = quote_data_quality(
        str(db),
        day_et="2026-05-28",
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 9, 30, 30, tzinfo=ZoneInfo("America/New_York")),
    )

    assert quality["status"] == "degraded"
    assert quality["total_contracts"] == 4
    assert quality["bid_ask_coverage_pct"] == 100.0
    assert quality["greeks_coverage_pct"] == 50.0
    assert "missing_greeks" in quality["reasons"]


def test_quote_data_quality_counts_provider_age_separately_from_collector_age(tmp_path: Path):
    db = tmp_path / "provider-age.sqlite3"
    insert_quote_snapshots(
        [
            {
                "ts_utc": "2026-05-28T13:30:05+00:00",
                "ts_et": "2026-05-28T09:30:05-04:00",
                "minute_et": "2026-05-28T09:30:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": "QQQ260528C00500000.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0,
                "bid": 1.2,
                "ask": 1.3,
                "bid_size": 10,
                "ask_size": 12,
                "last": 1.25,
                "quote_source": "option_quote",
                "provider_quote_ts_utc": "2026-05-28T13:25:00+00:00",
                "collector_received_ts_utc": "2026-05-28T13:30:05+00:00",
                "quote_age_seconds": 305.0,
                "stale": True,
                "stale_reason": "provider_quote_age_exceeded",
            }
        ],
        db_path=str(db),
    )

    quality = quote_data_quality(
        str(db),
        day_et="2026-05-28",
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 9, 30, 30, tzinfo=ZoneInfo("America/New_York")),
        max_age_seconds=180,
    )

    assert quality["latest_age_seconds"] <= 30
    assert quality["provider_latest_age_seconds"] == 330.0
    assert quality["provider_timestamped_contracts"] == 1
    assert quality["provider_stale_contracts"] == 1
    assert quality["stale_contracts"] == 1
    assert "stale_provider_quotes" in quality["reasons"]
    assert quality["status"] == "degraded"


def test_quote_data_quality_uses_complete_priority_depth_receipt_for_executable_freshness(tmp_path: Path):
    db = tmp_path / "priority-depth-quality.sqlite3"
    insert_quote_snapshots(
        [
            {
                "ts_utc": "2026-05-28T13:30:05+00:00",
                "ts_et": "2026-05-28T09:30:05-04:00",
                "minute_et": "2026-05-28T09:30:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": "QQQ260528C00500000.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0,
                "bid": 1.2,
                "ask": 1.3,
                "bid_size": 10,
                "ask_size": 12,
                "last": 1.25,
                "quote_source": "priority_depth_refresh",
                "provider_quote_ts_utc": "2026-05-28T13:20:00+00:00",
                "collector_received_ts_utc": "2026-05-28T13:30:05+00:00",
                "quote_age_seconds": 605.0,
                "quote_observed_at_utc": "2026-05-28T13:30:05+00:00",
                "quote_observation_source": "priority_depth_request_receipt",
                "priority_depth_refresh_reason": "provider_quote_age_exceeded",
                "priority_depth_refresh_outcome": "two_sided_refreshed",
                "stale": False,
                "stale_reason": None,
            }
        ],
        db_path=str(db),
    )

    quality = quote_data_quality(
        str(db),
        day_et="2026-05-28",
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 9, 30, 30, tzinfo=ZoneInfo("America/New_York")),
        max_age_seconds=180,
    )

    assert quality["provider_stale_contracts"] == 1
    assert quality["provider_stale_executable_contracts"] == 0
    assert quality["priority_depth_observed_contracts"] == 1
    assert quality["priority_depth_stale_contracts"] == 0
    assert quality["stale_contracts"] == 0
    assert quality["executable_latest_age_seconds"] == 25.0
    assert "stale_provider_quotes" not in quality["reasons"]


def test_quote_data_quality_requires_two_sided_positive_quote_size(tmp_path: Path):
    db = tmp_path / "quote-size.sqlite3"
    rows = []
    for index in range(2):
        rows.append(
            {
                "ts_utc": f"2026-05-28T13:30:{index:02d}+00:00",
                "ts_et": f"2026-05-28T09:30:{index:02d}-04:00",
                "minute_et": "2026-05-28T09:30:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": f"QQQ260528C{500 + index:08d}.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0 + index,
                "bid": 1.2,
                "ask": 1.3,
                "bid_size": 10 if index == 0 else None,
                "ask_size": 12 if index == 0 else None,
                "open_interest": 100,
                "iv": 0.2,
                "delta": 0.5,
                "gamma": 0.01,
                "theta": -0.02,
                "vega": 0.03,
                "quote_source": "test",
            }
        )
    insert_quote_snapshots(rows, db_path=str(db))

    quality = quote_data_quality(
        str(db),
        day_et="2026-05-28",
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 9, 30, 30, tzinfo=ZoneInfo("America/New_York")),
    )

    assert quality["two_sided_contracts"] == 2
    assert quality["with_size_contracts"] == 1
    assert quality["with_size_coverage_pct"] == 50.0
    assert "missing_quote_size" in quality["reasons"]
    assert quality["status"] == "degraded"


def test_quote_data_quality_blocks_future_provider_timestamp(tmp_path: Path):
    db = tmp_path / "provider-future.sqlite3"
    insert_quote_snapshots(
        [
            {
                "ts_utc": "2026-05-28T13:30:05+00:00",
                "ts_et": "2026-05-28T09:30:05-04:00",
                "minute_et": "2026-05-28T09:30:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": "QQQ260528C00500000.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0,
                "bid": 1.2,
                "ask": 1.3,
                "bid_size": 10,
                "ask_size": 12,
                "open_interest": 100,
                "iv": 0.2,
                "delta": 0.5,
                "gamma": 0.01,
                "theta": -0.02,
                "vega": 0.03,
                "quote_source": "option_quote",
                "provider_quote_ts_utc": "2026-05-28T13:31:00+00:00",
                "collector_received_ts_utc": "2026-05-28T13:30:05+00:00",
                "quote_age_seconds": -55.0,
            }
        ],
        db_path=str(db),
    )

    quality = quote_data_quality(
        str(db),
        day_et="2026-05-28",
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 9, 30, 30, tzinfo=ZoneInfo("America/New_York")),
    )

    assert quality["provider_future_contracts"] == 1
    assert quality["provider_clock_skew_contracts"] == 1
    assert quality["provider_latest_age_seconds"] == -30.0
    assert "provider_quote_time_in_future" in quality["reasons"]
    assert "provider_clock_skew" in quality["reasons"]
    assert quality["status"] == "blocked"


def test_quote_history_metrics_and_replay_use_latest_snapshot_before_as_of(tmp_path: Path):
    db = tmp_path / "history.sqlite3"
    rows = []
    for minute, bid, iv in (("09:30", 1.0, 0.20), ("09:31", 1.2, 0.24)):
        rows.append(
            {
                "ts_utc": f"2026-05-28T13:{30 if minute.endswith('30') else 31}:05+00:00",
                "ts_et": f"2026-05-28T{minute}:05-04:00",
                "minute_et": f"2026-05-28T{minute}:00-04:00",
                "underlying": "QQQ.US",
                "underlying_price": 500.0,
                "option_symbol": "QQQ260528C00500000.US",
                "expiry": "2026-05-28",
                "right": "C",
                "strike": 500.0,
                "bid": bid,
                "ask": bid + 0.1,
                "last": bid + 0.05,
                "open_interest": 100,
                "iv": iv,
                "delta": 0.5,
                "gamma": 0.01,
                "theta": -0.02,
                "vega": 0.03,
                "volume": 12,
                "quote_source": "test",
            }
        )
    insert_quote_snapshots(rows, db_path=str(db))

    history = query_quote_snapshots(str(db), day_et="2026-05-28", underlying="QQQ.US", limit=10)
    assert history["count"] == 2
    metrics = quote_chain_metrics(
        str(db),
        day_et="2026-05-28",
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 9, 31, 30, tzinfo=ZoneInfo("America/New_York")),
    )
    assert metrics["chain_contracts"] == 1
    assert metrics["atm_iv"] == 0.24
    replay = replay_quote_chain(
        str(db),
        as_of=datetime(2026, 5, 28, 9, 30, 30, tzinfo=ZoneInfo("America/New_York")),
        underlying="QQQ.US",
        expiry="2026-05-28",
    )
    assert replay["count"] == 1
    assert replay["rows"][0]["bid"] == 1.0


def test_collect_universe_once_isolates_symbol_errors():
    def fake_collect(raw, **_kwargs):
        symbol = raw["underlying"]
        if symbol == "SPX.US":
            raise RuntimeError("unsupported_index")
        return {"status": "ok", "underlying": symbol, "symbols_targeted": 10, "symbols_collected": 8}

    with (
        patch("api.qqq_0dte_quote_collector_worker.collect_once", side_effect=fake_collect),
        patch("api.qqq_0dte_quote_collector_worker.broker_service.get_option_chain_expiry_dates", return_value=[date(2026, 5, 28)]),
    ):
        result = collect_universe_once(
            {
                "underlyings": [
                    {"underlying": "qqq", "enabled": True},
                    {"underlying": "spx", "enabled": True},
                    {"underlying": "nvda", "enabled": False},
                ]
            },
            quote_ctx=object(),
            now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
        )

    assert result["status"] == "partial_error"
    assert result["enabled_underlyings"] == 2
    assert result["collected_underlyings"] == 1
    assert result["error_underlyings"] == 1
    assert result["symbols_collected"] == 8
    assert result["underlying_results"][1]["underlying"] == "SPX.US"


def test_collect_universe_once_collects_each_selected_expiry_independently():
    calls: list[date] = []

    def fake_collect(raw, **kwargs):
        calls.append(kwargs["expiry"])
        return {
            "status": "ok",
            "underlying": raw["underlying"],
            "expiry": kwargs["expiry"].isoformat(),
            "symbols_targeted": 2,
            "symbols_collected": 2,
        }

    with (
        patch("api.qqq_0dte_quote_collector_worker.collect_once", side_effect=fake_collect),
        patch(
            "api.qqq_0dte_quote_collector_worker.broker_service.get_option_chain_expiry_dates",
            return_value=[date(2026, 5, 28), date(2026, 5, 29), date(2026, 6, 5)],
        ),
    ):
        result = collect_universe_once(
            {
                "underlyings": [{"underlying": "qqq", "enabled": True, "expiry_mode": "selected_dtes", "selected_dtes": [0, 1]}]
            },
            quote_ctx=object(),
            now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
        )

    assert calls == [date(2026, 5, 28), date(2026, 5, 29)]
    assert result["status"] == "ok"
    assert result["underlying_results"][0]["expiry_dates"] == ["2026-05-28", "2026-05-29"]
    assert result["symbols_collected"] == 4


def test_collect_universe_once_keeps_zero_and_one_dte_budgets_separate():
    observed: list[tuple[date, dict[str, Any]]] = []

    def fake_collect(raw, **kwargs):
        observed.append((kwargs["expiry"], kwargs["depth_budget"]))
        return {
            "status": "ok",
            "underlying": raw["underlying"],
            "expiry": kwargs["expiry"].isoformat(),
            "symbols_targeted": 2,
            "symbols_collected": 2,
        }

    with (
        patch("api.qqq_0dte_quote_collector_worker.collect_once", side_effect=fake_collect),
        patch(
            "api.qqq_0dte_quote_collector_worker.broker_service.get_option_chain_expiry_dates",
            return_value=[date(2026, 5, 28), date(2026, 5, 29)],
        ),
    ):
        result = collect_universe_once(
            {
                "depth_fallback_max_symbols_per_poll": 56,
                "dte_budget": {"enabled": True, "budgets": {"0": 40, "1": 16}},
                "underlyings": [{"underlying": "qqq", "enabled": True, "expiry_mode": "selected_dtes", "selected_dtes": [0, 1]}],
            },
            quote_ctx=object(),
            now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
        )

    assert [item[0] for item in observed] == [date(2026, 5, 28), date(2026, 5, 29)]
    assert observed[0][1]["by_dte"]["0"]["initial"] == 40
    assert observed[0][1]["by_dte"]["1"]["initial"] == 16
    assert observed[0][1]["expiry_dtes"] == {"2026-05-28": 0, "2026-05-29": 1}
    assert result["status"] == "ok"


def test_option_flow_metrics_use_monotonic_volume_deltas_and_premium_weighting(tmp_path: Path):
    db = tmp_path / "flow.sqlite3"
    symbols = [
        ("QQQ260528C00500000.US", "C", 500.0, 1.50, [10, 20, 60]),
        ("QQQ260528C00501000.US", "C", 501.0, 1.00, [5, 10, 30]),
        ("QQQ260528P00500000.US", "P", 500.0, 1.00, [10, 15, 20]),
        ("QQQ260528P00499000.US", "P", 499.0, 0.80, [5, 10, 15]),
        # A feed reset must not create an artificial positive velocity.
        ("QQQ260528C00502000.US", "C", 502.0, 0.50, [100, 10, 25]),
    ]
    rows = []
    for minute_index, minute in enumerate(("09:50", "09:55", "10:00")):
        for symbol, right, strike, mid, volumes in symbols:
            rows.append(
                {
                    "ts_utc": f"2026-05-28T{13 + (minute_index // 2):02d}:{50 if minute_index == 0 else (55 if minute_index == 1 else 0):02d}:05+00:00",
                    "ts_et": f"2026-05-28T{minute}:05-04:00",
                    "minute_et": f"2026-05-28T{minute}:00-04:00",
                    "underlying": "QQQ.US",
                    "underlying_price": 500.0,
                    "option_symbol": symbol,
                    "expiry": "2026-05-28",
                    "right": right,
                    "strike": strike,
                    "bid": mid - 0.05,
                    "ask": mid + 0.05,
                    "last": mid,
                    "volume": volumes[minute_index],
                    "open_interest": 100,
                    "iv": 0.20,
                    "delta": 0.50 if right == "C" else -0.50,
                    "gamma": 0.02,
                    "theta": -0.10,
                    "vega": 0.05,
                    "quote_source": "test",
                }
            )
    insert_quote_snapshots(rows, db_path=str(db))

    metrics = compute_option_flow_metrics(
        underlying="QQQ.US",
        expiry="2026-05-28",
        as_of=datetime(2026, 5, 28, 10, 0, tzinfo=ZoneInfo("America/New_York")),
        db_path=str(db),
        lookback_minutes=5,
        min_contracts=4,
    )

    assert metrics["available"] is True
    assert metrics["contracts_used"] == 4
    assert metrics["reset_contracts"] == 1
    assert metrics["call_volume_delta"] == 60.0
    assert metrics["put_volume_delta"] == 10.0
    assert metrics["call_velocity_ratio"] == 4.0
    assert metrics["direction_score"] > 0.7
    assert metrics["top_strike_right"] == "call"
    assert metrics["greeks_contracts"] == 4
    assert metrics["greeks_coverage_pct"] == 100.0
    assert metrics["delta_flow_score"] > 0.7
    assert metrics["gamma_flow_score"] > 0.7


def test_collect_once_collects_today_0dte_above_and_below_15_strikes(tmp_path: Path):
    db = tmp_path / "collector.sqlite3"
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "strike_window": 15,
            "poll_seconds": 60,
            "db_path": str(db),
            "fallback_depth": False,
            "include_calls": True,
            "include_puts": True,
        },
        quote_ctx=_FakeQuoteContext(),
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )
    assert result["status"] == "ok"
    assert result["selected_strikes"] == 31
    assert result["symbols_collected"] == 62
    assert result["real_bid_ask_symbols"] == 62
    summary = quote_store_summary(str(db), day_et="2026-05-28")
    assert summary["snapshots"] == 62
    assert summary["minute_bars"] == 62


def test_collect_once_full_chain_keeps_all_strikes(tmp_path: Path):
    db = tmp_path / "full-chain.sqlite3"
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "full_chain": True,
            "strike_window": 1,
            "db_path": str(db),
            "fallback_depth": False,
            "include_calls": True,
            "include_puts": True,
        },
        quote_ctx=_FakeQuoteContext(),
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )
    assert result["status"] == "ok"
    assert result["full_chain"] is True
    assert result["chain_strikes"] == 42
    assert result["selected_strikes"] == 42
    assert result["symbols_collected"] == 84


def test_tiered_depth_refresh_defers_outer_chain_until_scheduled_slot(tmp_path: Path):
    assert _depth_broad_refresh_due(datetime(2026, 5, 28, 9, 30, tzinfo=ZoneInfo("America/New_York")), 300)
    assert not _depth_broad_refresh_due(datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")), 300)

    common = {
        "underlying": "QQQ.US",
        "strike_window": 2,
        "db_path": str(tmp_path / "tiered.sqlite3"),
        "fallback_depth": True,
        "depth_fallback_max_symbols_per_poll": 80,
        "depth_fallback_mode": "tiered",
        "depth_fallback_broad_refresh_seconds": 300,
        "depth_fallback_hot_strike_window": 0,
        "depth_fallback_hot_max_symbols_per_poll": 2,
        "fresh_quote_depth_refresh_enabled": False,
    }
    hot_context = _IncompleteNearMoneyQuoteContext()
    hot = collect_once(
        common,
        quote_ctx=hot_context,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )
    assert hot["depth_schedule"]["stage"] == "hot"
    assert hot["depth_schedule"]["deferred_symbols"] == 8
    assert len(hot_context.depth_calls) == 2

    broad_context = _IncompleteNearMoneyQuoteContext()
    broad = collect_once(
        {**common, "db_path": str(tmp_path / "broad.sqlite3")},
        quote_ctx=broad_context,
        now_et=datetime(2026, 5, 28, 9, 30, tzinfo=ZoneInfo("America/New_York")),
    )
    assert broad["depth_schedule"]["stage"] == "broad"
    assert broad["depth_schedule"]["deferred_symbols"] == 0
    assert len(broad_context.depth_calls) == 10


def test_collect_once_prioritizes_stale_near_money_quotes_for_bounded_depth_refresh(tmp_path: Path):
    db = tmp_path / "priority-depth.sqlite3"
    context = _StaleCompleteQuoteContext()
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "strike_window": 1,
            "db_path": str(db),
            "fallback_depth": True,
            "depth_fallback_max_symbols_per_poll": 2,
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_max_age_seconds": 60,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 2,
        },
        quote_ctx=context,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )

    refresh = result["fresh_quote_depth_refresh"]
    assert result["symbols_targeted"] == 6
    assert refresh["eligible_symbols"] == 2
    assert refresh["attempted"] == 2
    assert refresh["refreshed"] == 2
    assert refresh["two_sided_refreshed"] == 2
    assert len(context.depth_calls) == 2
    assert all("00500" in symbol for symbol in context.depth_calls)

    snapshots = query_quote_snapshots(str(db), day_et="2026-05-28", underlying="QQQ.US", limit=10)["rows"]
    refreshed = [row for row in snapshots if row["option_symbol"] in context.depth_calls]
    assert len(refreshed) == 2
    for row in refreshed:
        assert row["bid"] == 1.11
        assert row["ask"] == 1.19
        assert row["bid_source"] == "priority_depth_bid"
        assert row["ask_source"] == "priority_depth_ask"
        assert row["quote_source"] == "priority_depth_refresh"
        assert row["provider_quote_ts_utc"] == "2026-05-28T13:20:00+00:00"
        assert row["quote_observed_at_utc"] is not None
        assert row["quote_observation_source"] == "priority_depth_request_receipt"
        assert row["priority_depth_refresh_reason"] == "provider_quote_age_exceeded"
        assert row["priority_depth_refresh_outcome"] == "two_sided_refreshed"
        assert row["stale"] == 0
        assert row["stale_reason"] is None


def test_recent_worker_position_and_intent_take_the_existing_depth_budget(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quote_collector_worker, "ROOT", str(tmp_path))
    now_et = datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York"))
    worker_dir = tmp_path / "data" / "owners" / "alice" / "worker_instances" / "qqq_0dte--qqq_live--longbridge--test"
    worker_dir.mkdir(parents=True)
    state_path = tmp_path / "data" / "qqq_0dte" / "live_worker_open_state.json"
    state_path.parent.mkdir(parents=True)
    position_symbol = "QQQ260528C00000501.US"
    candidate_symbol = "QQQ260528P00000499.US"
    state_path.write_text(json.dumps({
        "saved_at": now_et.isoformat(),
        "owner_id": "alice",
        "symbol": "QQQ.US",
        "session_date": "2026-05-28",
        "required_symbols": [position_symbol],
    }), encoding="utf-8")
    (worker_dir / "runtime.json").write_text(json.dumps({
        "owner_id": "alice",
        "symbol": "QQQ.US",
        "session_date": "2026-05-28",
        "open_state_snapshot_path": str(state_path),
    }), encoding="utf-8")
    (worker_dir / "opportunity_event_tail.jsonl").write_text(json.dumps({
        "at": now_et.isoformat(),
        "event_type": "strategy_decision",
        "event_stage": "evaluated",
        "owner_id": "alice",
        "symbol": "QQQ.US",
        "session_date": "2026-05-28",
        "intents": [{"right": "put", "strike": 499}],
    }) + "\n", encoding="utf-8")
    context = _StaleCompleteQuoteContext()
    result = collect_once(
        {
            "owner_id": "alice",
            "underlying": "QQQ.US",
            "strike_window": 1,
            "db_path": str(tmp_path / "worker-priority.sqlite3"),
            "fallback_depth": True,
            "depth_fallback_max_symbols_per_poll": 4,
            "depth_fallback_hot_max_symbols_per_poll": 2,
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 2,
        },
        quote_ctx=context,
        now_et=now_et,
    )

    assert context.depth_calls == [position_symbol, candidate_symbol]
    assert result["depth_schedule"]["worker_priority_symbols"] == 2
    assert result["depth_schedule"]["worker_priority_attempted"] == 2
    assert result["depth_schedule"]["worker_priority_complete"] == 2
    assert result["depth_schedule"]["priority_pool_symbols"] == 6
    assert result["depth_schedule"]["priority_pool_with_size"] == 6
    assert result["depth_schedule"]["priority_pool_executable"] == 2
    assert result["fresh_quote_depth_refresh"]["attempted"] == 2


def test_expired_worker_intent_does_not_displace_atm_depth(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quote_collector_worker, "ROOT", str(tmp_path))
    now_et = datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York"))
    worker_dir = tmp_path / "data" / "owners" / "alice" / "worker_instances" / "qqq_0dte--qqq_live--longbridge--test"
    worker_dir.mkdir(parents=True)
    (worker_dir / "runtime.json").write_text(json.dumps({
        "owner_id": "alice", "symbol": "QQQ.US", "session_date": "2026-05-28",
    }), encoding="utf-8")
    (worker_dir / "opportunity_event_tail.jsonl").write_text(json.dumps({
        "at": "2026-05-28T09:27:00-04:00",
        "event_type": "strategy_decision",
        "event_stage": "evaluated",
        "owner_id": "alice",
        "symbol": "QQQ.US",
        "session_date": "2026-05-28",
        "intents": [{"right": "put", "strike": 499}],
    }) + "\n", encoding="utf-8")
    context = _StaleCompleteQuoteContext()
    result = collect_once(
        {
            "owner_id": "alice", "underlying": "QQQ.US", "strike_window": 1,
            "db_path": str(tmp_path / "expired-priority.sqlite3"),
            "fallback_depth": True, "depth_fallback_max_symbols_per_poll": 2,
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 2,
        },
        quote_ctx=context,
        now_et=now_et,
    )
    assert result["depth_schedule"]["worker_priority_symbols"] == 0
    assert len(context.depth_calls) == 2
    assert all("00500" in symbol for symbol in context.depth_calls)


def test_next_expiry_worker_priority_is_account_scoped(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quote_collector_worker, "ROOT", str(tmp_path))
    now_et = datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York"))
    worker_dir = tmp_path / "data" / "owners" / "alice" / "worker_instances" / "qqq_1dte--qqq_live--longbridge--test"
    worker_dir.mkdir(parents=True)
    (worker_dir / "runtime.json").write_text(json.dumps({
        "owner_id": "alice", "account_id": "account-a", "symbol": "QQQ.US",
        "session_date": "2026-05-28",
    }), encoding="utf-8")
    (worker_dir / "opportunity_event_tail.jsonl").write_text(json.dumps({
        "at": now_et.isoformat(), "event_type": "strategy_decision",
        "event_stage": "evaluated", "owner_id": "alice", "symbol": "QQQ.US",
        "session_date": "2026-05-28", "intents": [{"right": "call", "strike": 501}],
    }) + "\n", encoding="utf-8")
    targets = [{"strike": 501, "right": "C", "option_symbol": "QQQ260529C00000501.US"}]

    assert quote_collector_worker._recent_worker_priority_symbols(
        {"owner_id": "alice", "account_id": "account-a"}, targets,
        underlying="QQQ.US", expiry=date(2026, 5, 29), now_et=now_et,
    ) == {"QQQ260529C00000501.US": "candidate"}
    assert quote_collector_worker._recent_worker_priority_symbols(
        {"owner_id": "alice", "account_id": "account-b"}, targets,
        underlying="QQQ.US", expiry=date(2026, 5, 29), now_et=now_et,
    ) == {}


def test_worker_priority_reads_new_instance_manifest_when_runtime_is_absent(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quote_collector_worker, "ROOT", str(tmp_path))
    now_et = datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York"))
    worker_dir = tmp_path / "data" / "owners" / "alice" / "worker_instances" / "qqq_1dte--qqq_live--longbridge--test"
    worker_dir.mkdir(parents=True)
    (worker_dir / "instance.json").write_text(json.dumps({
        "owner_id": "alice", "account_id": "account-a", "broker_provider": "longbridge",
        "worker_type": "qqq_1dte",
    }), encoding="utf-8")
    (worker_dir / "opportunity_event_tail.jsonl").write_text(json.dumps({
        "at": now_et.isoformat(), "event_type": "strategy_decision",
        "event_stage": "evaluated", "owner_id": "alice", "symbol": "QQQ.US",
        "session_date": "2026-05-28", "intents": [{"right": "call", "strike": 501}],
    }) + "\n", encoding="utf-8")

    assert quote_collector_worker._recent_worker_priority_symbols(
        {"owner_id": "alice", "account_id": "account-a"},
        [{"strike": 501, "right": "C", "option_symbol": "QQQ260529C00000501.US"}],
        underlying="QQQ.US", expiry=date(2026, 5, 29), now_et=now_et,
    ) == {"QQQ260529C00000501.US": "candidate"}


def test_pool_snapshot_and_traded_legs_keep_priority_outside_strike_window(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quote_collector_worker, "ROOT", str(tmp_path))
    now_et = datetime(2026, 5, 28, 11, 31, tzinfo=ZoneInfo("America/New_York"))
    worker_dir = tmp_path / "data/owners/alice/worker_instances/qqq_0dte--qqq_live--longbridge--pool"
    worker_dir.mkdir(parents=True)
    held, traded = "QQQ260528C00000510.US", "QQQ260528P00000490.US"
    state_path = tmp_path / "data/qqq_0dte/open_QQQ.json"
    state_path.parent.mkdir(parents=True)
    state_path.write_text(json.dumps({
        "saved_at": now_et.isoformat(), "owner_id": "alice", "account_id": "a",
        "symbol": "QQQ.US", "session_date": "2026-05-28", "required_symbols": [held],
    }), encoding="utf-8")
    (worker_dir / "runtime.json").write_text(json.dumps({
        "owner_id": "alice", "account_id": "a", "broker_provider": "longbridge",
        "symbol": "QQQ.US", "mode": "stock_options_pool",
        "open_state_snapshot_path": str(state_path.parent),
        "open_state_snapshots": {"QQQ.US": {"path": str(state_path)}},
    }), encoding="utf-8")
    (worker_dir / "execution_ledger.jsonl").write_text(json.dumps({
        "at": "2026-05-28T10:00:00-04:00", "symbol": traded, "side": "sell",
        "owner_id": "alice", "account_id": "a", "order_status": "Filled", "contracts": 1,
    }) + "\n", encoding="utf-8")
    context = _StaleCompleteQuoteContext()
    budget = {"remaining": 4, "remaining_expiries": 2}
    result = collect_once({
        "owner_id": "alice", "account_id": "a", "broker_provider": "longbridge",
        "underlying": "QQQ.US", "strike_window": 1,
        "db_path": str(tmp_path / "pool.sqlite3"), "fallback_depth": True,
        "depth_fallback_max_symbols_per_poll": 4,
        "fresh_quote_depth_refresh_max_symbols_per_poll": 4,
    }, quote_ctx=context, now_et=now_et, depth_budget=budget)
    assert context.depth_calls == [held, traded]
    assert budget["remaining"] == 2
    assert result["symbols_collected"] == 8  # six window contracts plus two pinned legs
    assert result["depth_schedule"]["worker_priority_roles"] == {"position": 1, "candidate": 0, "traded": 1}
    assert result["depth_schedule"]["worker_priority_executable"] == 2
    stored = query_quote_snapshots(underlying="QQQ.US", expiry="2026-05-28", limit=20, db_path=str(tmp_path / "pool.sqlite3"))
    assert {record["option_symbol"] for record in stored["rows"]} >= {held, traded}
    for record in stored["rows"]:
        if record["option_symbol"] in {held, traded}:
            assert record["bid_size"] >= 1 and record["ask_size"] >= 1


def test_traded_priorities_exclude_old_future_unfilled_and_other_contexts(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(quote_collector_worker, "ROOT", str(tmp_path))
    now_et = datetime(2026, 5, 28, 12, 1, tzinfo=ZoneInfo("America/New_York"))
    worker_dir = tmp_path / "data/owners/alice/worker_instances/qqq_1dte--qqq_live--longbridge--pool"
    worker_dir.mkdir(parents=True)
    (worker_dir / "instance.json").write_text(json.dumps({
        "owner_id": "alice", "account_id": "a", "broker_provider": "longbridge",
    }), encoding="utf-8")
    base = {"at": "2026-05-28T10:00:00-04:00", "order_status": "Filled", "contracts": 1,
            "owner_id": "alice", "account_id": "a", "broker_provider": "longbridge"}
    changes = [ {}, {"at": "2026-05-27T10:00:00-04:00"}, {"at": "2026-05-28T13:00:00-04:00"},
                {"account_id": "b"}, {"owner_id": "bob"}, {"broker_provider": "other"},
                {"order_status": "New"}, {"dry_run": True}, {"contracts": 0} ]
    targets, evidence = [], []
    for index, change in enumerate(changes):
        symbol = f"QQQ260529C{500 + index:08d}.US"
        targets.append({"strike": 500 + index, "right": "C", "option_symbol": symbol})
        evidence.append({**base, "symbol": symbol, **change})
    (worker_dir / "execution_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in evidence) + "\n{broken", encoding="utf-8")
    priorities = quote_collector_worker._recent_worker_priority_symbols(
        {"owner_id": "alice", "account_id": "a", "broker_provider": "longbridge"}, targets,
        underlying="QQQ.US", expiry=date(2026, 5, 29), now_et=now_et,
    )
    assert priorities == {targets[0]["option_symbol"]: "traded"}


def test_partial_priority_depth_refresh_keeps_the_old_quote_stale(tmp_path: Path):
    db = tmp_path / "priority-depth-partial.sqlite3"
    context = _PartialDepthQuoteContext()
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "strike_window": 1,
            "db_path": str(db),
            "fallback_depth": True,
            "depth_fallback_max_symbols_per_poll": 2,
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_max_age_seconds": 60,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 2,
        },
        quote_ctx=context,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )

    # A one-sided response never overwrites one old provider side or becomes
    # a fresh quote. It is recorded as a partial attempt only.
    assert result["fresh_quote_depth_refresh"]["refreshed"] == 0
    assert result["fresh_quote_depth_refresh"]["two_sided_refreshed"] == 0
    snapshots = query_quote_snapshots(str(db), day_et="2026-05-28", underlying="QQQ.US", limit=10)["rows"]
    refreshed = [row for row in snapshots if row["option_symbol"] in context.depth_calls]
    assert len(refreshed) == 2
    for row in refreshed:
        assert row["quote_source"] == "priority_depth_refresh_partial"
        assert row["quote_observation_source"] == "provider_quote_timestamp"
        assert row["priority_depth_refresh_outcome"] == "partial_refresh"
        assert row["stale"] == 1
        assert row["stale_reason"] == "provider_quote_age_exceeded"


def test_strategy_core_partial_depth_is_retried_and_recovered(tmp_path: Path):
    db = tmp_path / "priority-depth-core-retry.sqlite3"
    context = _PartialThenCompleteCoreContext()
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "strike_window": 1,
            "db_path": str(db),
            "fallback_depth": True,
            "depth_fallback_max_symbols_per_poll": 1,
            "strategy_core_manifest": {"enabled": True, "size": 6},
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 1,
            "strategy_core_partial_retry_enabled": True,
            "strategy_core_partial_retry_count": 1,
            "strategy_core_partial_retry_backoff_seconds": 0,
        },
        quote_ctx=context,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )

    refresh = result["fresh_quote_depth_refresh"]
    schedule = result["depth_schedule"]
    assert len(context.depth_calls) == 4
    assert refresh["core_retry_attempted"] == 1
    assert refresh["core_retry_recovered"] == 1
    assert refresh["two_sided_refreshed"] == 1
    assert schedule["strategy_core_partial_retry_attempted"] == 1
    assert schedule["strategy_core_partial_retry_recovered"] == 1


def test_incomplete_near_money_quote_uses_complete_direct_depth_as_freshness_evidence(tmp_path: Path):
    db = tmp_path / "direct-depth-incomplete.sqlite3"
    context = _IncompleteNearMoneyQuoteContext()
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "strike_window": 1,
            "db_path": str(db),
            "fallback_depth": True,
            "depth_fallback_max_symbols_per_poll": 2,
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_max_age_seconds": 60,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 2,
        },
        quote_ctx=context,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )

    refresh = result["fresh_quote_depth_refresh"]
    assert refresh["eligible_symbols"] == 2
    assert refresh["candidate_reason_counts"]["missing_quote_size"] == 2
    assert refresh["two_sided_refreshed"] == 2
    rows = query_quote_snapshots(str(db), day_et="2026-05-28", underlying="QQQ.US", limit=10)["rows"]
    refreshed = [row for row in rows if row["option_symbol"] in context.depth_calls]
    assert len(refreshed) == 2
    for row in refreshed:
        assert row["quote_observation_source"] == "priority_depth_request_receipt"
        assert row["depth_refresh_outcome"] == "two_sided_refreshed"
        assert row["bid_size"] == 21.0
        assert row["ask_size"] == 22.0
        assert row["stale"] == 0


def test_future_near_money_quote_is_recovered_only_by_complete_depth(tmp_path: Path):
    db = tmp_path / "direct-depth-future.sqlite3"
    context = _FutureNearMoneyQuoteContext()
    result = collect_once(
        {
            "underlying": "QQQ.US",
            "strike_window": 1,
            "db_path": str(db),
            "fallback_depth": True,
            "depth_fallback_max_symbols_per_poll": 2,
            "fresh_quote_depth_refresh_enabled": True,
            "fresh_quote_depth_refresh_max_age_seconds": 60,
            "fresh_quote_depth_refresh_strike_window": 0,
            "fresh_quote_depth_refresh_max_symbols_per_poll": 2,
        },
        quote_ctx=context,
        now_et=datetime(2026, 5, 28, 9, 31, tzinfo=ZoneInfo("America/New_York")),
    )

    refresh = result["fresh_quote_depth_refresh"]
    assert refresh["candidate_reason_counts"]["provider_quote_time_in_future"] == 2
    assert refresh["two_sided_refreshed"] == 2
    rows = query_quote_snapshots(str(db), day_et="2026-05-28", underlying="QQQ.US", limit=10)["rows"]
    refreshed = [row for row in rows if row["option_symbol"] in context.depth_calls]
    assert all(row["stale"] == 0 for row in refreshed)
    assert all(row["provider_quote_ts_utc"] == "2026-05-28T13:35:00+00:00" for row in refreshed)


def test_quote_collector_config_api_normalizes_values(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCAL_AGENT_OWNER_PLAN", "premium")
    monkeypatch.setenv("LOCAL_AGENT_ALLOW_USER_OWNERS", "true")
    monkeypatch.delenv("LOCAL_DEVICE_AUTH_ENABLED", raising=False)
    with patch("api.runtime_bridge.qqq_0dte_quote_collector_config_path", return_value=str(tmp_path / "collector.json")):
        client = TestClient(app)
        headers = {"X-MT-Local-Owner": "alice"}
        r = client.put(
            "/strategy/qqq-0dte/quote-collector/config",
            json={
                "underlying": "qqq",
                "full_chain": True,
                "strike_window": 999,
                "poll_seconds": 1,
                "fresh_quote_depth_refresh_enabled": "false",
                "fresh_quote_depth_refresh_max_age_seconds": 999,
                "fresh_quote_depth_refresh_strike_window": 999,
                "fresh_quote_depth_refresh_max_symbols_per_poll": 999,
                "depth_fallback_selected_min_symbols_per_poll": 999,
                "depth_fallback_mode": "unexpected",
                "depth_fallback_broad_refresh_seconds": 1,
                "depth_fallback_hot_strike_window": 999,
                "depth_fallback_hot_max_symbols_per_poll": 999,
            },
            headers=headers,
        )
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["underlying"] == "QQQ.US"
        assert cfg["strike_window"] == 100
        assert cfg["full_chain"] is True
        assert cfg["poll_seconds"] == 5
        assert cfg["fresh_quote_depth_refresh_enabled"] is False
        assert cfg["fresh_quote_depth_refresh_max_age_seconds"] == 90
        assert cfg["fresh_quote_depth_refresh_strike_window"] == 20
        assert cfg["fresh_quote_depth_refresh_max_symbols_per_poll"] == 100
        assert cfg["depth_fallback_selected_min_symbols_per_poll"] == 100
        assert cfg["depth_fallback_mode"] == "tiered"
        assert cfg["depth_fallback_broad_refresh_seconds"] == 60
        assert cfg["depth_fallback_hot_strike_window"] == 20
        assert cfg["depth_fallback_hot_max_symbols_per_poll"] == 100
        assert cfg["request_adaptive_throttle_enabled"] is True
        assert cfg["request_adaptive_max_interval_seconds"] == 2.0
        assert cfg["request_adaptive_increase_factor"] == 2.0
        zero = client.put(
            "/strategy/qqq-0dte/quote-collector/config",
            json={
                "depth_fallback_selected_min_symbols_per_poll": 0,
                "fresh_quote_depth_refresh_max_symbols_per_poll": 0,
            },
            headers=headers,
        )
        assert zero.status_code == 200
        assert zero.json()["config"]["depth_fallback_selected_min_symbols_per_poll"] == 0
        assert zero.json()["config"]["fresh_quote_depth_refresh_max_symbols_per_poll"] == 0


def test_quote_collector_config_api_normalizes_custom_universe(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCAL_AGENT_OWNER_PLAN", "premium")
    monkeypatch.setenv("LOCAL_AGENT_ALLOW_USER_OWNERS", "true")
    monkeypatch.delenv("LOCAL_DEVICE_AUTH_ENABLED", raising=False)
    with patch("api.runtime_bridge.qqq_0dte_quote_collector_config_path", return_value=str(tmp_path / "collector.json")):
        client = TestClient(app)
        r = client.put(
            "/strategy/qqq-0dte/quote-collector/config",
            json={
                "underlyings": [
                    {"underlying": "qqq", "enabled": True},
                    {"underlying": "QQQ.US", "enabled": False},
                    {"underlying": "tsla", "enabled": False},
                ]
            },
            headers={"X-MT-Local-Owner": "alice"},
        )
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["underlying"] == "QQQ.US"
        assert cfg["underlyings"] == [
            {"underlying": "QQQ.US", "enabled": True, "expiry_mode": "zero_dte", "selected_dtes": [], "expiry_days": 7},
            {"underlying": "TSLA.US", "enabled": False, "expiry_mode": "zero_dte", "selected_dtes": [], "expiry_days": 7},
        ]


def test_quote_collector_config_api_normalizes_expiry_policy(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("LOCAL_AGENT_OWNER_PLAN", "premium")
    monkeypatch.setenv("LOCAL_AGENT_ALLOW_USER_OWNERS", "true")
    monkeypatch.delenv("LOCAL_DEVICE_AUTH_ENABLED", raising=False)
    with patch("api.runtime_bridge.qqq_0dte_quote_collector_config_path", return_value=str(tmp_path / "collector.json")):
        client = TestClient(app)
        r = client.put(
            "/strategy/qqq-0dte/quote-collector/config",
            json={
                "underlyings": [
                    {"underlying": "spy", "expiry_mode": "selected_dtes", "selected_dtes": [7, 0, 7, -1, 400], "expiry_days": 999},
                    {"underlying": "vix", "expiry_mode": "unknown"},
                ]
            },
            headers={"X-MT-Local-Owner": "alice"},
        )
        assert r.status_code == 200
        rows = r.json()["config"]["underlyings"]
        assert rows[0]["expiry_mode"] == "selected_dtes"
        assert rows[0]["selected_dtes"] == [0, 7]
        assert rows[0]["expiry_days"] == 90
        assert rows[1]["expiry_mode"] == "zero_dte"


def test_quote_collector_process_status_does_not_compute_metrics():
    with (
        patch("api.main._qqq_0dte_quote_collector_runtime_status", return_value={"worker_running": True, "pid": 123}) as process,
        patch("api.runtime_bridge.qqq_0dte_quote_collector_config_get", side_effect=AssertionError("config read")),
        patch("api.services.qqq_0dte_option_flow.compute_option_flow_metrics", side_effect=AssertionError("flow computation")),
    ):
        result = runtime_bridge.qqq_0dte_quote_collector_process_status(owner_id="alice")

    assert result == {"ok": True, "runtime": {"worker_running": True, "pid": 123}}
    process.assert_called_once_with(owner_id="alice")


def test_quote_collector_runtime_exposes_option_flow_readiness(tmp_path: Path):
    metrics = {
        "available": True,
        "reason": "ok",
        "contracts_used": 12,
        "latest_minute_et": "2026-05-28T10:00:00-04:00",
    }
    with (
        patch("api.main._qqq_0dte_quote_collector_runtime_status", return_value={"worker_running": True, "state": "running_ok"}),
        patch(
            "api.runtime_bridge.qqq_0dte_quote_collector_config_get",
            return_value={"underlying": "QQQ.US", "db_path": str(tmp_path / "quotes.sqlite3")},
        ),
        patch(
            "api.runtime_bridge.qqq_0dte_live_worker_config_get",
            return_value={
                "strategy_config": {
                    "option_flow_shadow_enabled": True,
                    "option_flow_priority_enabled": False,
                    "option_flow_signal_filter_enabled": True,
                    "option_flow_lookback_minutes": 5,
                    "option_flow_max_age_seconds": 180,
                    "option_flow_min_contracts": 4,
                }
            },
        ),
        patch("api.services.qqq_0dte_option_flow.compute_option_flow_metrics", return_value=dict(metrics)) as compute,
        patch("api.services.qqq_0dte_quote_store.quote_store_summary", return_value={"exists": True}),
    ):
        result = runtime_bridge.qqq_0dte_quote_collector_runtime(owner_id="alice")

    assert result["flow"]["available"] is True
    assert result["flow"]["enabled"] is True
    assert result["flow"]["priority_enabled"] is False
    assert result["flow"]["signal_filter_enabled"] is True
    assert result["flow"]["contracts_used"] == 12
    assert compute.call_args.kwargs["lookback_minutes"] == 5
    assert compute.call_args.kwargs["min_contracts"] == 4


def test_quote_collector_runtime_exposes_1dte_flow_for_next_expiry(tmp_path: Path):
    with (
        patch(
            "api.main._qqq_0dte_quote_collector_runtime_status",
            return_value={
                "worker_running": True,
                "underlying_results": [
                    {"underlying": "QQQ.US", "expiry_dates": ["2026-05-28", "2026-05-29"]},
                ],
            },
        ),
        patch(
            "api.runtime_bridge.qqq_0dte_quote_collector_config_get",
            return_value={
                "underlyings": [{
                    "underlying": "QQQ.US",
                    "enabled": True,
                    "expiry_mode": "selected_dtes",
                    "selected_dtes": [0, 1],
                }],
                "db_path": str(tmp_path / "quotes.sqlite3"),
            },
        ),
        patch(
            "api.runtime_bridge.qqq_1dte_live_worker_config_get",
            return_value={
                "expiry_offset_days": 1,
                "strategy_config": {
                    "symbol": "QQQ.US",
                    "option_flow_shadow_enabled": True,
                    "option_flow_signal_filter_enabled": True,
                },
            },
        ),
        patch("api.runtime_bridge.datetime") as now,
        patch("api.services.qqq_0dte_option_flow.compute_option_flow_metrics", return_value={"available": True}) as compute,
        patch("api.services.qqq_0dte_quote_store.quote_store_summary", return_value={"exists": True}),
        patch(
            "api.services.qqq_0dte_quote_store.quote_data_quality",
            side_effect=lambda *args, **kwargs: {"status": "ready"},
        ),
        patch("api.services.qqq_0dte_quote_store.quote_chain_metrics", return_value={"chain_contracts": 8}),
    ):
        now.now.return_value = datetime(2026, 5, 28, 10, 30, tzinfo=ZoneInfo("America/New_York"))
        result = runtime_bridge.qqq_0dte_quote_collector_runtime(owner_id="alice", instance="1dte")

    assert result["flow_instance"] == "1dte"
    assert result["flow"]["expiry"] == "2026-05-29"
    assert result["flow"]["signal_filter_enabled"] is True
    assert compute.call_args.kwargs["expiry"] == "2026-05-29"
    assert result["quality_by_expiry"]["QQQ.US:2026-05-28"]["dte"] == 0
    assert result["quality_by_expiry"]["QQQ.US:2026-05-29"]["dte"] == 1
