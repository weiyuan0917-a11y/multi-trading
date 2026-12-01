from contextlib import nullcontext

from api import auto_trader_research as research
from api.schemas_auto_trader import AutoTraderStrategyMatrixRunBody


def test_strategy_matrix_schema_accepts_explicit_period_parameters():
    body = AutoTraderStrategyMatrixRunBody(kline="1h", backtest_days=120)

    assert body.kline == "1h"
    assert body.backtest_days == 120


def test_strategy_matrix_explicit_period_overrides_global_config(monkeypatch):
    captured: dict[str, object] = {}

    class FakeTrader:
        def get_config(self):
            return {
                "kline": "1d",
                "backtest_days": 180,
                "strategies": ["fake_strategy"],
                "cost_model": {},
            }

        def _fetch_bars(self, symbol: str, days: int, kline: str):
            captured["fetch"] = (symbol, days, kline)
            return []

    class FakeProvider:
        def strong_stocks(self, market: str, top_n: int, kline: str):
            captured["strong"] = (market, top_n, kline)
            return [{"symbol": "AAPL.US"}]

    monkeypatch.setattr(research, "LongPortResearchProvider", lambda trader: object())
    monkeypatch.setattr(research, "ResearchProviderRouter", lambda provider: FakeProvider())
    monkeypatch.setattr(research, "list_strategy_names", lambda: ["fake_strategy"])
    monkeypatch.setattr(research, "_strategy_internal_param_grid", lambda **kwargs: [{}])
    monkeypatch.setattr(research, "get_strategy", lambda name, params: lambda bars, index: None)
    monkeypatch.setattr(research, "research_strategy_matrix_path", lambda market: "matrix.json")
    monkeypatch.setattr(research, "research_strategy_eval_cache_path", lambda market: "cache.json")
    monkeypatch.setattr(research, "_read_json", lambda path: {})
    monkeypatch.setattr(research, "_write_json", lambda path, value: None)
    monkeypatch.setattr(research, "_save_history_snapshot", lambda **kwargs: None)

    result = research.run_strategy_param_matrix(
        trader=FakeTrader(),
        market="us",
        kline="1h",
        backtest_days=120,
        top_n=1,
        max_strategies=1,
        matrix_overrides={"max_total_variants": 1, "parallel_workers": 1},
    )

    assert captured["strong"] == ("us", 1, "1h")
    assert captured["fetch"] == ("AAPL.US", 120, "1h")
    assert result["kline"] == "1h"
    assert result["backtest_days_requested"] == 120
    assert result["backtest_days_used"] == 120


def test_strategy_matrix_route_forwards_request_period(monkeypatch):
    from api import main

    captured: dict[str, object] = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "kline": kwargs["kline"], "backtest_days_requested": kwargs["backtest_days"]}

    monkeypatch.setattr(main.auto_trader, "get_config", lambda: {"market": "us", "kline": "1d", "backtest_days": 180})
    monkeypatch.setattr(main, "run_strategy_param_matrix", fake_run)
    monkeypatch.setattr(main, "longport_history_priority", lambda priority: nullcontext())
    monkeypatch.setattr(main, "_research_busy_enter", lambda reason: None)
    monkeypatch.setattr(main, "_research_busy_leave", lambda: None)
    monkeypatch.setattr(main, "emit_metric", lambda **kwargs: None)

    response = main.auto_trader_research_strategy_matrix_run(
        AutoTraderStrategyMatrixRunBody(kline="1h", backtest_days=120, async_run=False)
    )

    assert response["result"]["kline"] == "1h"
    assert captured["kline"] == "1h"
    assert captured["backtest_days"] == 120


def test_strategy_matrix_route_uses_current_owner_service(monkeypatch):
    from api import main

    captured: dict[str, object] = {}

    class FakeTrader:
        def get_config(self):
            return {"market": "hk", "kline": "4h", "backtest_days": 120, "top_n": 8}

    trader = FakeTrader()

    def fake_owner_service(owner_id: str | None):
        captured["owner_id"] = owner_id
        return trader

    def fake_run(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "market": kwargs["market"]}

    monkeypatch.setattr(main, "_auto_trader_service_for_owner", fake_owner_service)
    monkeypatch.setattr(main, "run_strategy_param_matrix", fake_run)
    monkeypatch.setattr(main, "longport_history_priority", lambda priority: nullcontext())
    monkeypatch.setattr(main, "_research_busy_enter", lambda reason: None)
    monkeypatch.setattr(main, "_research_busy_leave", lambda: None)
    monkeypatch.setattr(main, "emit_metric", lambda **kwargs: None)

    response = main.auto_trader_research_strategy_matrix_run(
        AutoTraderStrategyMatrixRunBody(async_run=False), owner_id="local"
    )

    assert response["ok"] is True
    assert captured["owner_id"] == "local"
    assert captured["trader"] is trader
    assert captured["market"] == "hk"


def test_strategy_matrix_empty_universe_marks_async_task_failed(monkeypatch):
    from api import main

    persisted: list[dict[str, object]] = []

    monkeypatch.setattr(main, "_get_research_task", lambda task_id: {})
    monkeypatch.setattr(main, "_put_research_task", lambda task_id, row: persisted.append(dict(row)))
    monkeypatch.setattr(main, "_get_research_process_executor", lambda: None)
    monkeypatch.setattr(main, "_research_busy_enter", lambda reason: None)
    monkeypatch.setattr(main, "_research_busy_leave", lambda: None)
    monkeypatch.setattr(main, "longport_history_priority", lambda priority: nullcontext())
    monkeypatch.setattr(main, "emit_metric", lambda **kwargs: None)
    monkeypatch.setattr(main, "_auto_trader_service_for_owner", lambda owner_id: object())
    monkeypatch.setattr(main, "run_strategy_param_matrix", lambda **kwargs: {"ok": False, "error": "no_symbol_available"})

    main._run_strategy_matrix_task(
        "sm-test",
        "trace-test",
        "hk",
        "4h",
        120,
        8,
        6,
        30.0,
        3,
        None,
        "local",
    )

    assert persisted[-1]["status"] == "failed"
    assert persisted[-1]["error"] == "no_symbol_available"
