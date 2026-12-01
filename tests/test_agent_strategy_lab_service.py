from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import api.services.agent_strategy_lab_service as lab_service

from api.services.agent_strategy_lab_service import (
    AgentStrategyLabError,
    arm_candidate_shadow_observation,
    approve_candidate,
    build_data_quality_report,
    create_lab_run,
    create_lab_task,
    generate_stock_options_swing_candidates,
    generate_candidate_parameters,
    get_lab_task,
    lab_status,
    list_approvals,
    preview_candidate_diff,
    revalidate_candidate_run,
    rollback_approval,
    run_candidate_real_option_replay,
    stop_shadow_observation,
    validate_candidate,
    _dual_real_exit,
    _dual_real_time_exit_at,
    _option_path_gap_minutes,
    _aggregate_real_option_rows,
    _real_option_replay_metrics,
    _replay_real_option_prices,
    _real_option_walk_forward_folds,
    _task_view,
)
from api.services.shadow_journal_service import analyze_shadow_journal_records


def test_shadow_journal_infers_option_turnover_pnl_and_win_rate() -> None:
    result = analyze_shadow_journal_records(
        [
            {"symbol": "QQQ260717P700000.US", "side": "buy", "quantity": 1, "price": 1.92, "datetime": "2026-07-17T14:30:00+00:00", "asset_class": "options"},
            {"symbol": "QQQ260717P700000.US", "side": "sell", "quantity": 1, "price": 2.50, "datetime": "2026-07-17T15:00:00+00:00", "asset_class": "options"},
        ],
        asset_class="options",
    )

    assert result["summary"]["total_turnover"] == 442.0
    assert result["summary"]["total_pnl"] == 58.0
    assert result["summary"]["win_rate_pct"] == 100.0


def test_real_option_walk_forward_reserves_final_holdout_from_selection() -> None:
    days = [f"2026-06-{index:02d}" for index in range(1, 46)]
    protocol = _real_option_walk_forward_folds(
        days,
        min_train_days=20,
        validation_days=5,
        holdout_days=8,
        fold_count=3,
    )
    assert protocol["available"] is True
    assert protocol["selection_uses"] == "validation_folds_only"
    assert protocol["holdout_isolation"] == "final_holdout_never_used_for_parameter_selection"
    assert protocol["holdout_days_list"] == days[-8:]
    assert all(set(fold["validation_days"]).isdisjoint(protocol["holdout_days_list"]) for fold in protocol["folds"])
    assert all(len(fold["train_days"]) >= 20 for fold in protocol["folds"])


def test_real_option_metrics_and_missing_paths_are_json_safe() -> None:
    assert _option_path_gap_minutes([], "2026-06-01T14:30:00+00:00", "2026-06-01T14:31:00+00:00") is None

    metrics = _real_option_replay_metrics(
        {
            "trades": [{"net_pnl": 10.0, "entry_price": 1.0, "contracts": 1, "entry_at": "2026-06-01", "exit_at": "2026-06-01"}],
        },
        ["2026-06-01"],
    )

    assert metrics["profit_factor"] is None
    assert metrics["trade_details"][0]["net_pnl"] == 10.0
    json.dumps(metrics, allow_nan=False)

    task_view = _task_view({"task_id": "task-1", "run": {"metric": float("inf")}})
    assert task_view["run"]["metric"] is None
    json.dumps(task_view, allow_nan=False)


def test_real_option_summary_keeps_measured_failed_windows_with_trades() -> None:
    summary = _aggregate_real_option_rows(
        [
            {
                "ok": False,
                "metrics": {
                    "closed_trades": 17,
                    "capital_return_pct": -7.5,
                    "profit_factor": 0.8,
                    "max_drawdown_usd": -120.0,
                    "max_daily_loss_usd": -40.0,
                    "max_consecutive_losses": 3,
                },
            },
            {
                "ok": False,
                "metrics": {
                    "closed_trades": 13,
                    "capital_return_pct": -3.0,
                    "profit_factor": 0.6,
                    "max_drawdown_usd": -80.0,
                    "max_daily_loss_usd": -25.0,
                    "max_consecutive_losses": 2,
                },
            },
        ]
    )

    assert summary["window_count"] == 2
    assert summary["min_closed_trades"] == 13
    assert summary["total_closed_trades"] == 30
    assert summary["avg_capital_return_pct"] == -5.25
    assert summary["worst_drawdown_usd"] == -120.0
    assert summary["max_consecutive_losses"] == 3


def test_lab_generates_opening_orb_retest_pro_candidates() -> None:
    candidates = generate_candidate_parameters(
        {
            "ok": True,
            "current_config": {
                "strategy_config": {
                    "strategy_variant": "opening_orb_retest_pro",
                    "symbol": "QQQ.US",
                    "orb_retest_entry_start_hhmm_et": "09:36",
                    "orb_retest_entry_end_hhmm_et": "10:15",
                    "orb_retest_force_close_hhmm_et": "15:45",
                }
            },
            "strategy_recommendation": {"features": {"volume_ratio_today_vs_recent_days": 1.3}},
        },
        strategy_variant="opening_orb_retest_pro",
        research_dimension="volume_confirmation",
        max_candidates=3,
    )

    assert len(candidates) == 3
    assert all(item["strategy_config"]["strategy_variant"] == "opening_orb_retest_pro" for item in candidates)
    assert {"orb_retest_volume_ratio_min", "orb_retest_retest_tolerance_pct"}.issubset(
        set().union(*(item["strategy_config_patch"] for item in candidates))
    )


def test_lab_generates_public_oa_orb_research_candidates() -> None:
    candidates = generate_candidate_parameters(
        {
            "ok": True,
            "current_config": {"strategy_config": {"symbol": "QQQ.US"}},
            "strategy_recommendation": {"features": {"volume_ratio_today_vs_recent_days": 1.3}},
        },
        strategy_variant="oa_orb_60m_0dte",
        research_dimension="volume_confirmation",
        max_candidates=3,
    )

    assert len(candidates) == 3
    assert all(item["strategy_config"]["strategy_variant"] == "oa_orb_60m_0dte" for item in candidates)
    assert all(item["strategy_config"]["orb_retest_opening_range_minutes"] >= 60 for item in candidates)
    assert all(item["strategy_config"]["oa_orb_min_range_pct"] >= 0.002 for item in candidates)
    assert "单腿执行代理" in candidates[0]["reasoning"][0]


def test_lab_public_oa_orb_time_windows_stay_inside_public_rule_window() -> None:
    candidates = generate_candidate_parameters(
        {
            "ok": True,
            "current_config": {"strategy_config": {"symbol": "QQQ.US"}},
            "strategy_recommendation": {"features": {"volume_ratio_today_vs_recent_days": 1.3}},
        },
        strategy_variant="oa_orb_60m_0dte",
        research_dimension="time_window",
        max_candidates=3,
    )

    assert len(candidates) == 3
    for item in candidates:
        config = item["strategy_config"]
        assert config["orb_retest_entry_start_hhmm_et"] in {"10:30", "10:45"}
        assert config["orb_retest_entry_end_hhmm_et"] in {"11:30", "12:00"}
        assert config["orb_retest_opening_range_minutes"] >= 60


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False) + "\n", encoding="utf-8")


def _append_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")


def _seed_lab_root(tmp_path: Path) -> None:
    sub = tmp_path / "data" / "qqq_0dte"
    _write_json(
        sub / "live_worker_config.json",
        {
            "symbol": "QQQ.US",
            "kline": "1m",
            "strategy_config": {
                "strategy_variant": "morning_strangle",
                "symbol": "QQQ.US",
                "assume_bars_timezone": "Asia/Shanghai",
                "max_trades_per_day": 1,
                "strangle_entry_start_hhmm_et": "09:35",
                "strangle_entry_end_hhmm_et": "10:30",
                "strangle_force_close_hhmm_et": "12:00",
                "strangle_range_pct": 0.003,
                "strangle_take_profit_return": 0.5,
                "strangle_long_leg_take_profit_pct": 1.0,
                "strangle_short_leg_take_profit_pct": 0.3,
                "call_strikes_otm": 2,
                "put_strikes_otm": 2,
            },
        },
    )
    _write_json(
        sub / "strategy_recommendation.json",
        {
            "ok": True,
            "recommended_variant": "morning_strangle",
            "features": {
                "symbol": "QQQ.US",
                "spot": 700.0,
                "change_pct_from_prev_close": -0.25,
                "volume_ratio_today_vs_recent_days": 1.3,
            },
        },
    )
    _append_jsonl(
        sub / "live_worker_decision_tail.jsonl",
        [
            {
                "at": "2026-05-19T14:48:24+00:00",
                "owner_id": "local",
                "account_id": "test-account",
                "bar_utc": "2026-05-19T14:48:00+00:00",
                "action": {"action": "hold", "bar_utc": "2026-05-19T14:48:00+00:00"},
            },
            {
                "at": "2026-05-19T14:49:24+00:00",
                "owner_id": "local",
                "account_id": "test-account",
                "bar_utc": "2026-05-19T14:49:00+00:00",
                "action": {"action": "hold", "bar_utc": "2026-05-19T14:49:00+00:00"},
            },
        ],
    )
    _append_jsonl(
        sub / "live_worker_execution_ledger.jsonl",
        [
            {"at": "2026-05-19T13:32:19+00:00", "side": "buy", "symbol": "QQQ260519C704000.US"},
            {"at": "2026-05-19T14:14:08+00:00", "side": "sell", "symbol": "QQQ260519C704000.US"},
        ],
    )


def _seed_daily_kline_cache(tmp_path: Path, symbol: str = "QQQ.US", bars: int = 260) -> None:
    from datetime import date, timedelta

    items = []
    d = date(2025, 1, 2)
    close = 100.0
    for i in range(bars):
        close += 0.28 + (0.04 if i % 5 in {1, 2} else -0.01)
        items.append(
            {
                "date": (d + timedelta(days=i)).isoformat(),
                "open": round(close - 0.12, 4),
                "high": round(close + 0.35, 4),
                "low": round(close - 0.42, 4),
                "close": round(close, 4),
                "volume": 1000000 + i * 1000,
            }
        )
    stem = symbol.upper().replace(".", "_").replace("-", "_")
    _write_json(tmp_path / "data" / "klines" / f"{stem}__1d__d60.json", {"items": items})


def _passing_backtest(body: dict) -> dict:
    return {
        "bar_count": 390,
        "open_events": 3,
        "close_events": 3,
        "realized_pnl": 120.0,
        "return_pct": 12.5,
        "total_fee": 8.0,
        "stats": {"closed_trades": 3, "wins": 2, "losses": 1, "win_rate_pct": 66.67},
        "trades": [
            {"event": "open", "bar_time_et": "2026-05-01T10:00:00-04:00", "side": "long_call", "contracts": 1, "entry_px": 2.0},
            {"event": "open", "bar_time_et": "2026-05-02T10:00:00-04:00", "side": "long_call", "contracts": 1, "entry_px": 4.0},
            {"event": "open", "bar_time_et": "2026-05-03T10:00:00-04:00", "side": "long_call", "contracts": 1, "entry_px": 2.0},
            {"event": "close", "bar_time_et": "2026-05-01T10:30:00-04:00", "net_pnl": 60.0},
            {"event": "close", "bar_time_et": "2026-05-02T10:30:00-04:00", "net_pnl": -20.0},
            {"event": "close", "bar_time_et": "2026-05-03T10:30:00-04:00", "net_pnl": 80.0},
        ],
        "config": body.get("strategy_config", {}),
    }


def _gamma_pro_no_signal_backtest(body: dict) -> dict:
    return {
        "bar_count": 390,
        "open_events": 0,
        "close_events": 0,
        "realized_pnl": 0,
        "return_pct": 0,
        "total_fee": 0,
        "stats": {"closed_trades": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0},
        "decision_summary": {
            "by_message": [
                {"message": "skip_gamma_pro_no_entry_signal", "count": 128},
                {"message": "skip_gamma_pro_midday_pause", "count": 24},
            ]
        },
        "trades": [],
        "config": body.get("strategy_config", {}),
    }


def _reaction_zone_no_trade_backtest(body: dict) -> dict:
    return {
        "bar_count": 390,
        "open_events": 0,
        "close_events": 0,
        "realized_pnl": 0,
        "return_pct": 0,
        "total_fee": 0,
        "stats": {"closed_trades": 0, "wins": 0, "losses": 0, "win_rate_pct": 0.0},
        "decision_summary": {
            "by_message": [
                {"message": "no_reaction_zone", "count": 88},
                {"message": "no_volume_spike", "count": 17},
            ]
        },
        "trades": [],
        "config": body.get("strategy_config", {}),
    }


def _tiny_debit_backtest(body: dict) -> dict:
    return {
        "bar_count": 390,
        "open_events": 2,
        "close_events": 2,
        "realized_pnl": 50.0,
        "return_pct": 10.0,
        "total_fee": 1.0,
        "stats": {"closed_trades": 2, "wins": 1, "losses": 1, "win_rate_pct": 50.0},
        "trades": [
            {"event": "open", "bar_time_et": "2026-05-01T10:00:00-04:00", "side": "long_call", "contracts": 1, "entry_px": 0.0000001},
            {"event": "close", "bar_time_et": "2026-05-01T10:30:00-04:00", "net_pnl": -1000.0},
            {"event": "open", "bar_time_et": "2026-05-02T10:00:00-04:00", "side": "long_call", "contracts": 1, "entry_px": 5.0},
            {"event": "close", "bar_time_et": "2026-05-02T10:30:00-04:00", "net_pnl": 1050.0},
        ],
        "config": body.get("strategy_config", {}),
    }


def _loss_streak_backtest(body: dict) -> dict:
    return {
        "bar_count": 390,
        "open_events": 4,
        "close_events": 4,
        "realized_pnl": -70.0,
        "return_pct": -8.0,
        "total_fee": 4.0,
        "stats": {"closed_trades": 4, "wins": 1, "losses": 3, "win_rate_pct": 25.0},
        "trades": [
            {
                "event": "open",
                "bar_time_et": "2026-05-01T10:00:00-04:00",
                "side": "long_call",
                "strike": 500,
                "contracts": 1,
                "entry_px": 2.0,
                "underlying_entry_px": 500.0,
            },
            {
                "event": "close",
                "bar_time_et": "2026-05-01T10:30:00-04:00",
                "side": "long_call",
                "strike": 500,
                "contracts": 1,
                "net_pnl": -50.0,
                "reason": "stop_loss:break_2",
                "underlying_exit_px": 499.0,
            },
            {
                "event": "open",
                "bar_time_et": "2026-05-02T10:00:00-04:00",
                "side": "long_put",
                "strike": 497,
                "contracts": 1,
                "entry_px": 3.0,
                "underlying_entry_px": 501.0,
            },
            {
                "event": "close",
                "bar_time_et": "2026-05-02T10:45:00-04:00",
                "side": "long_put",
                "strike": 497,
                "contracts": 1,
                "net_pnl": -30.0,
                "reason": "time_exit",
                "underlying_exit_px": 502.5,
            },
            {
                "event": "open",
                "bar_time_et": "2026-05-03T10:00:00-04:00",
                "side": "long_call",
                "strike": 503,
                "contracts": 1,
                "entry_px": 2.5,
                "underlying_entry_px": 503.0,
            },
            {
                "event": "close",
                "bar_time_et": "2026-05-03T10:40:00-04:00",
                "side": "long_call",
                "strike": 503,
                "contracts": 1,
                "net_pnl": 20.0,
                "reason": "take_profit",
                "underlying_exit_px": 504.2,
            },
            {
                "event": "open",
                "bar_time_et": "2026-05-04T10:00:00-04:00",
                "side": "long_call",
                "strike": 505,
                "contracts": 1,
                "entry_px": 1.0,
                "underlying_entry_px": 505.0,
            },
            {
                "event": "close",
                "bar_time_et": "2026-05-04T10:20:00-04:00",
                "side": "long_call",
                "strike": 505,
                "contracts": 1,
                "net_pnl": -10.0,
                "reason": "stop_loss",
                "underlying_exit_px": 504.5,
            },
        ],
        "config": body.get("strategy_config", {}),
    }


def _failing_backtest(body: dict) -> dict:
    return {
        "bar_count": 390,
        "open_events": 1,
        "close_events": 1,
        "realized_pnl": -50.0,
        "return_pct": -5.0,
        "total_fee": 3.0,
        "stats": {"closed_trades": 1, "wins": 0, "losses": 1, "win_rate_pct": 0.0},
        "trades": [{"event": "close", "bar_time_et": "2026-05-01T10:30:00-04:00", "net_pnl": -50.0}],
        "config": body.get("strategy_config", {}),
    }


def _wait_task(task_id: str, timeout_seconds: float = 5.0) -> dict:
    import time

    deadline = time.time() + timeout_seconds
    latest = {}
    while time.time() < deadline:
        latest = get_lab_task(task_id)["task"]
        if latest.get("status") in {"completed", "failed"}:
            return latest
        time.sleep(0.05)
    return latest


def test_data_quality_reads_config_logs_and_ledger(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    report = build_data_quality_report(tmp_path, "0dte")

    assert report["instance"] == "0dte"
    assert report["ok"] is True
    assert report["summary"]["action_counts"]["hold"] == 2
    assert report["current_config"]["strategy_config"]["strategy_variant"] == "morning_strangle"


def test_data_quality_bootstraps_owner_scoped_config(tmp_path: Path) -> None:
    report = build_data_quality_report(tmp_path, "0dte", owner_id="alice")

    cfg_path = tmp_path / "data" / "owners" / "alice" / "qqq_0dte" / "live_worker_config.json"

    assert report["ok"] is True
    assert report["errors"] == 0 if "errors" in report else True
    assert report["owner_id"] == "alice"
    assert "owners/alice/qqq_0dte" in report["paths"]["config"].replace("\\", "/")
    assert cfg_path.is_file()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert isinstance(cfg.get("strategy_config"), dict)
    assert bool(cfg["strategy_config"])


def test_create_lab_run_generates_candidates_and_validates(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "validation_windows_days": [60],
            "max_candidates": 2,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    run = out["run"]
    assert run["pipeline"][-2]["status"] == "waiting_for_human"
    assert run["pipeline"][-1]["status"] == "not_touched"
    assert len(run["candidates"]) == 2
    assert all(c["validation"]["passed"] for c in run["candidates"])
    assert all(c["safety_note"] for c in run["candidates"])
    patches = [c["strategy_config_patch"] for c in run["candidates"]]
    assert any("call_strikes_otm" in patch for patch in patches)
    assert any("put_strikes_otm" in patch for patch in patches)
    assert any("strangle_take_profit_return" in patch for patch in patches)
    assert any("strangle_long_leg_take_profit_pct" in patch for patch in patches)
    assert any("strangle_short_leg_take_profit_pct" in patch for patch in patches)
    metrics = run["candidates"][0]["validation"]["rows"][0]["metrics"]
    summary = run["candidates"][0]["validation"]["summary"]
    assert metrics["total_entry_debit_usd"] == 800.0
    assert metrics["avg_entry_debit_usd"] == pytest.approx(266.6667, abs=0.01)
    assert metrics["cost_turnover_return_pct"] == 15.0
    assert metrics["capital_return_pct"] == pytest.approx(45.0)
    assert metrics["avg_daily_return_pct"] == pytest.approx(21.6667, abs=0.01)
    assert summary["avg_capital_return_pct"] == pytest.approx(45.0)
    assert summary["avg_daily_return_pct"] == pytest.approx(21.6667, abs=0.01)
    assert summary["avg_cost_turnover_return_pct"] == 15.0


def test_revalidate_candidate_preserves_matrix_research_trace(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    created = create_lab_run(
        {"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    source = created["candidates"][0]
    matrix_research = {
        "source": "agent_strategy_lab_matrix_mvp",
        "preset_id": "morning-strangle-pro-core",
        "rank": 1,
        "grid_params": {"strangle_pro_near_leg_otm_steps": 1},
        "combinations_run": 27,
    }

    result = revalidate_candidate_run(
        created["run_id"],
        source["candidate_id"],
        {
            "instance": "0dte",
            "validation_windows_days": [60],
            "edited_strategy_config_patch": source["strategy_config"],
            "matrix_research": matrix_research,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidate = result["run"]["candidates"][0]
    assert candidate["matrix_research"] == matrix_research
    assert result["run"]["request"]["matrix_research"] == matrix_research
    assert result["run"]["pipeline"][-1]["status"] == "not_touched"


def test_auto_tune_selects_best_multi_window_candidate_without_publishing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = {
        "run_id": "run-source",
        "instance": "0dte",
        "request": {"validation_windows_days": [60, 120]},
        "candidates": [{
            "candidate_id": "candidate-source",
            "title": "Gamma baseline",
            "strategy_config": {"strategy_variant": "gamma_pro", "symbol": "QQQ.US"},
        }],
    }
    monkeypatch.setattr(lab_service, "get_lab_run", lambda *args, **kwargs: {"run": source})
    monkeypatch.setattr(lab_service, "run_matrix_research", lambda *args, **kwargs: {
        "full_days": 120,
        "combinations_run": 3,
        "top": [
            {"grid_params": {"rank": 1}, "strategy_config": {"strategy_variant": "gamma_pro", "rank": 1}},
            {"grid_params": {"rank": 2}, "strategy_config": {"strategy_variant": "gamma_pro", "rank": 2}},
            {"grid_params": {"rank": 3}, "strategy_config": {"strategy_variant": "gamma_pro", "rank": 3}},
        ],
    })

    def fake_revalidate(source_run_id: str, candidate_id: str, body: dict, **kwargs) -> dict:
        rank = int(body["edited_strategy_config_patch"]["rank"])
        validation = {
            "passed": rank == 2,
            "summary": {"avg_capital_return_pct": {1: 4.0, 2: 2.0, 3: 1.0}[rank], "min_closed_trades": 10, "max_consecutive_losses": 1},
            "blockers": [] if rank == 2 else ["non_positive_average_return_pct"],
        }
        return {"ok": True, "run": {"run_id": f"run-{rank}", "candidates": [{"validation": validation}]}}

    monkeypatch.setattr(lab_service, "revalidate_candidate_run", fake_revalidate)
    monkeypatch.setattr(lab_service, "_load_runs", lambda *args, **kwargs: [])
    monkeypatch.setattr(lab_service, "_save_runs", lambda *args, **kwargs: None)

    result = lab_service.auto_tune_candidate_run(
        "run-source",
        "candidate-source",
        {"instance": "0dte", "validation_windows_days": [60, 120], "top_k": 3},
        root=tmp_path,
    )

    assert result["run"]["run_id"] == "run-2"
    assert result["run"]["auto_tune"]["selected_passed"] is True
    assert len(result["attempts"]) == 3
    assert result["run"].get("approval") is None


def test_create_lab_run_applies_protection_override_to_validation_and_approval(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    override = {
        "pro_market_regime_enabled": False,
        "pro_market_regime_lookback_bars": 9,
        "pro_market_regime_min_range_pct": 0.002,
        "pro_market_regime_min_efficiency": 0.6,
        "pro_strategy_invalidation_enabled": True,
        "pro_strategy_invalidation_confirm_bars": 3,
        "pro_strategy_invalidation_vwap_tolerance_pct": 0.001,
        "pro_trailing_profit_enabled": True,
        "pro_trailing_activation_return": 0.25,
        "pro_trailing_drawdown_ratio": 0.2,
    }
    run = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "gamma_pro",
            "strategy_config_override": override,
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]

    candidate = run["candidates"][0]
    assert run["request"]["strategy_config_override"] == override
    assert {key: candidate["strategy_config"][key] for key in override} == override
    assert {key: candidate["strategy_config_patch"][key] for key in override} == override

    approval = approve_candidate(run["run_id"], candidate["candidate_id"], root=tmp_path, approved_by="tester")["approval"]
    assert {key: approval["strategy_config"][key] for key in override} == override


def test_create_lab_run_scopes_run_storage_to_owner(tmp_path: Path) -> None:
    _seed_daily_kline_cache(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "validation_windows_days": [60],
            "max_candidates": 1,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        owner_id="alice",
        backtest_runner=_passing_backtest,
    )

    run = out["run"]
    run_path = tmp_path / "data" / "owners" / "alice" / "agent_strategy_lab" / "runs.json"

    assert run["owner_id"] == "alice"
    assert run_path.is_file()
    stored = json.loads(run_path.read_text(encoding="utf-8"))
    assert stored["runs"][0]["owner_id"] == "alice"


def test_morning_strangle_candidates_cover_risk_and_otm_steps(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_strangle",
            "validation_windows_days": [60],
            "max_candidates": 3,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert [c["candidate_id"] for c in candidates] == [
        "baseline_guarded",
        "take_profit_sensitive_strangle",
        "stop_loss_guarded_strangle",
    ]
    baseline_patch = candidates[0]["strategy_config_patch"]
    tp_patch = candidates[1]["strategy_config_patch"]
    sl_patch = candidates[2]["strategy_config_patch"]
    assert baseline_patch["call_strikes_otm"] == 2
    assert baseline_patch["put_strikes_otm"] == 2
    assert tp_patch["call_strikes_otm"] == 1
    assert tp_patch["put_strikes_otm"] == 1
    assert tp_patch["strangle_take_profit_return"] < baseline_patch["strangle_take_profit_return"]
    assert tp_patch["strangle_short_leg_take_profit_pct"] < baseline_patch["strangle_short_leg_take_profit_pct"]
    assert sl_patch["call_strikes_otm"] == 3
    assert sl_patch["put_strikes_otm"] == 3
    assert sl_patch["strangle_stop_loss_return"] > 0
    assert sl_patch["strangle_leg_stop_loss_pct"] > 0
    assert sl_patch["strangle_stop_loss_cooldown_minutes"] >= 8


def test_morning_strangle_time_window_dimension_only_changes_timing(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_strangle",
            "research_dimension": "time_window",
            "validation_windows_days": [60],
            "max_candidates": 3,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert out["run"]["request"]["research_dimension"] == "time_window"
    assert [c["candidate_id"] for c in candidates] == [
        "baseline_guarded",
        "time_window_early_strangle",
        "time_window_late_strangle",
    ]
    for candidate in candidates[1:]:
        patch_keys = set(candidate["strategy_config_patch"])
        assert {"strangle_entry_start_hhmm_et", "strangle_entry_end_hhmm_et", "strangle_force_close_hhmm_et"} <= patch_keys
        assert "call_strikes_otm" not in patch_keys
        assert "put_strikes_otm" not in patch_keys
        assert "strangle_take_profit_return" not in patch_keys
        assert "strangle_stop_loss_return" not in patch_keys
        assert "strangle_leg_stop_loss_pct" not in patch_keys


def test_morning_strangle_combined_dimension_changes_timing_risk_and_steps(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_strangle",
            "research_dimension": "combined",
            "validation_windows_days": [60],
            "max_candidates": 3,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert out["run"]["request"]["research_dimension"] == "combined"
    assert [c["candidate_id"] for c in candidates] == [
        "baseline_guarded",
        "combined_near_tp_strangle",
        "combined_wide_sl_strangle",
    ]
    near_patch = candidates[1]["strategy_config_patch"]
    wide_patch = candidates[2]["strategy_config_patch"]
    assert "strangle_entry_start_hhmm_et" in near_patch
    assert "strangle_force_close_hhmm_et" in near_patch
    assert "call_strikes_otm" in near_patch
    assert "put_strikes_otm" in near_patch
    assert "strangle_take_profit_return" in near_patch
    assert "strangle_stop_loss_return" in wide_patch
    assert "strangle_leg_stop_loss_pct" in wide_patch


def test_morning_strangle_pro_candidates_use_near_far_take_profit(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_strangle_pro",
            "validation_windows_days": [60],
            "max_candidates": 3,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert [c["candidate_id"] for c in candidates] == [
        "strangle_pro_baseline_guarded",
        "strangle_pro_near_fast_tp",
        "strangle_pro_far_guarded_tp",
    ]
    assert all(c["strategy_config"]["strategy_variant"] == "morning_strangle_pro" for c in candidates)
    baseline_patch = candidates[0]["strategy_config_patch"]
    near_patch = candidates[1]["strategy_config_patch"]
    far_patch = candidates[2]["strategy_config_patch"]
    assert baseline_patch["strangle_pro_near_leg_otm_steps"] == 1
    assert baseline_patch["strangle_pro_far_leg_otm_steps"] == 7
    assert near_patch["strangle_pro_near_leg_otm_steps"] == 0
    assert near_patch["strangle_pro_far_leg_otm_steps"] >= near_patch["strangle_pro_near_leg_otm_steps"] + 2
    assert near_patch["strangle_short_leg_take_profit_pct"] < baseline_patch["strangle_short_leg_take_profit_pct"]
    assert near_patch["strangle_long_leg_take_profit_pct"] <= baseline_patch["strangle_long_leg_take_profit_pct"]
    assert far_patch["strangle_pro_far_leg_otm_steps"] > baseline_patch["strangle_pro_far_leg_otm_steps"]
    assert far_patch["strangle_long_leg_take_profit_pct"] >= baseline_patch["strangle_long_leg_take_profit_pct"]
    assert far_patch["strangle_leg_stop_loss_pct"] > 0
    matrix_fields = {row["field"] for row in candidates[1]["validation"]["summary"]["parameter_matrix"]}
    assert "strangle_pro_near_leg_otm_steps" in matrix_fields
    assert "strangle_short_leg_take_profit_pct" in matrix_fields


def test_morning_strangle_pro_time_window_dimension_only_changes_pro_timing(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_strangle_pro",
            "research_dimension": "time_window",
            "validation_windows_days": [60],
            "max_candidates": 3,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert out["run"]["request"]["research_dimension"] == "time_window"
    assert [c["candidate_id"] for c in candidates] == [
        "strangle_pro_baseline_guarded",
        "strangle_pro_fast_opening_range",
        "strangle_pro_late_confirmed_range",
    ]
    for candidate in candidates[1:]:
        patch_keys = set(candidate["strategy_config_patch"])
        assert {"strangle_entry_start_hhmm_et", "strangle_entry_end_hhmm_et", "strangle_force_close_hhmm_et"} <= patch_keys
        assert "strangle_pro_opening_range_minutes" in patch_keys
        assert "strangle_pro_near_leg_otm_steps" not in patch_keys
        assert "strangle_pro_far_leg_otm_steps" not in patch_keys
        assert "strangle_short_leg_take_profit_pct" not in patch_keys
        assert "strangle_long_leg_take_profit_pct" not in patch_keys


def test_create_lab_run_supports_morning_directional(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_directional",
            "validation_windows_days": [60],
            "max_candidates": 2,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    run = out["run"]
    assert run["request"]["strategy_variant"] == "morning_directional"
    assert len(run["candidates"]) == 2
    assert all(c["strategy_config"]["strategy_variant"] == "morning_directional" for c in run["candidates"])
    assert any("directional_take_profit_return" in c["strategy_config_patch"] for c in run["candidates"])
    assert any("directional_stop_loss_pct" in c["strategy_config_patch"] for c in run["candidates"])
    assert any("call_strikes_otm" in c["strategy_config_patch"] for c in run["candidates"])
    assert any("put_strikes_otm" in c["strategy_config_patch"] for c in run["candidates"])


def test_create_lab_run_supports_morning_double_strangle(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_double_strangle",
            "validation_windows_days": [60],
            "max_candidates": 3,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert out["run"]["request"]["strategy_variant"] == "morning_double_strangle"
    assert [c["candidate_id"] for c in candidates] == [
        "double_strangle_baseline_guarded",
        "double_strangle_gap_2_fast_tp",
        "double_strangle_gap_3_guarded",
    ]
    assert all(c["strategy_config"]["strategy_variant"] == "morning_double_strangle" for c in candidates)
    patches = [c["strategy_config_patch"] for c in candidates]
    assert any("double_strangle_call_long_strikes_otm" in patch for patch in patches)
    assert any("double_strangle_call_short_strikes_otm" in patch for patch in patches)
    assert any("double_strangle_put_long_strikes_otm" in patch for patch in patches)
    assert any("double_strangle_put_short_strikes_otm" in patch for patch in patches)
    assert any("double_strangle_call_long_leg_take_profit_pct" in patch for patch in patches)
    assert any("double_strangle_call_short_leg_take_profit_pct" in patch for patch in patches)
    assert any("double_strangle_combo_take_profit_pct" in patch for patch in patches)
    assert any("double_strangle_combo_stop_loss_pct" in patch for patch in patches)
    assert candidates[1]["strategy_config_patch"]["double_strangle_call_long_strikes_otm"] - candidates[1]["strategy_config_patch"]["double_strangle_call_short_strikes_otm"] == 2
    assert candidates[2]["strategy_config_patch"]["double_strangle_call_long_strikes_otm"] - candidates[2]["strategy_config_patch"]["double_strangle_call_short_strikes_otm"] == 3


@pytest.mark.parametrize(
        ("variant", "expected_keys"),
    [
        ("reaction_zone", {"reaction_zone_half_width_pct", "volume_spike_multiplier", "take_profit_pct", "stop_loss_pct"}),
        ("reaction_zone_pro", {"reaction_zone_half_width_pct", "reaction_zone_pro_max_chase_pct", "reaction_zone_pro_max_vwap_deviation_pct", "reaction_zone_pro_wick_ratio_max"}),
        ("gamma_scalping", {"gamma_entry_start_hhmm_et", "gamma_take_profit_min_return", "gamma_hard_stop_loss_pct", "gamma_call_otm_steps"}),
        ("gamma_pro", {"gamma_pro_entry_start_hhmm_et", "gamma_pro_take_profit_return", "gamma_pro_hard_stop_loss_pct", "gamma_pro_call_otm_steps"}),
    ],
)
def test_create_lab_run_supports_additional_qqq_0dte_variants(tmp_path: Path, variant: str, expected_keys: set[str]) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": variant,
            "validation_windows_days": [60],
            "max_candidates": 3,
            "use_server_kline_cache": True,
            "rth_only": True,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    run = out["run"]
    assert run["request"]["strategy_variant"] == variant
    assert len(run["candidates"]) == 3
    assert all(c["strategy_config"]["strategy_variant"] == variant for c in run["candidates"])
    patch_keys = set().union(*(set(c["strategy_config_patch"]) for c in run["candidates"]))
    assert expected_keys.issubset(patch_keys)
    if variant == "gamma_scalping":
        assert any(c["strategy_config_patch"].get("gamma_require_vix_rising") is False for c in run["candidates"])
        assert any(c["strategy_config_patch"].get("gamma_require_leader_confirmation") is False for c in run["candidates"])
    if variant == "gamma_pro":
        assert any(c["strategy_config_patch"].get("gamma_pro_require_leader_confirmation") is False for c in run["candidates"])


@pytest.mark.parametrize(
    ("variant", "dimension", "expected_ids", "expected_keys"),
    [
        (
            "reaction_zone",
            "reaction_zone_width",
            {"reaction_zone_tight_band", "reaction_zone_wide_band"},
            {"reaction_zone_half_width_pct", "reversal_pullback_pct"},
        ),
        (
            "reaction_zone",
            "volume_confirmation",
            {"reaction_zone_volume_loose", "reaction_zone_volume_strict"},
            {"volume_spike_multiplier", "breakout_hold_bars"},
        ),
        (
            "gamma_scalping",
            "vwap_filter",
            {"gamma_scalping_vwap_tight", "gamma_scalping_vwap_wide"},
            {"gamma_vwap_deviation_pct", "gamma_enable_vwap_reversion"},
        ),
        (
            "gamma_scalping",
            "tp_sl",
            {"gamma_scalping_fast_exit", "gamma_scalping_runner_exit"},
            {"gamma_take_profit_min_return", "gamma_take_profit_max_return", "gamma_hard_stop_loss_pct"},
        ),
        (
            "gamma_pro",
            "gamma_scenario",
            {"gamma_pro_breakout_focus", "gamma_pro_continuation_focus"},
            {"gamma_pro_enable_false_breakout_reversal", "gamma_pro_max_hold_minutes"},
        ),
        (
            "gamma_pro",
            "vwap_filter",
            {"gamma_pro_vwap_shallow_pullback", "gamma_pro_vwap_deep_pullback"},
            {"gamma_pro_vwap_pullback_pct"},
        ),
    ],
)
def test_qqq_0dte_variant_specific_research_dimensions(
    tmp_path: Path,
    variant: str,
    dimension: str,
    expected_ids: set[str],
    expected_keys: set[str],
) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": variant,
            "research_dimension": dimension,
            "validation_windows_days": [60],
            "max_candidates": 3,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    run = out["run"]
    candidates = run["candidates"]
    assert run["request"]["research_dimension"] == dimension
    ids = {c["candidate_id"] for c in candidates}
    assert expected_ids.issubset(ids)
    patch_keys = set().union(*(set(c["strategy_config_patch"]) for c in candidates))
    assert expected_keys.issubset(patch_keys)


def test_qqq_0dte_gamma_pro_validation_exposes_diagnostics(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "gamma_pro",
            "research_dimension": "gamma_scenario",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_gamma_pro_no_signal_backtest,
    )

    candidate = out["run"]["candidates"][0]
    validation = candidate["validation"]
    row = validation["rows"][0]
    assert validation["passed"] is False
    assert validation["summary"]["primary_no_trade_reason"] == "skip_gamma_pro_no_entry_signal"
    assert validation["summary"]["no_trade_reason_counts"]["skip_gamma_pro_no_entry_signal"] == 128
    assert validation["summary"]["suggested_adjustments"]
    assert validation["summary"]["scenario_breakdown"][0]["skip_no_entry_signal"] == 128
    assert row["metrics"]["diagnostics"]["top_blockers"][0]["reason"] == "skip_gamma_pro_no_entry_signal"
    assert row["metrics"]["scenario_breakdown"][0]["scenario"] in {
        "breakout_focus",
        "mixed_breakout_reversal",
        "afternoon_continuation_focus",
    }


def test_qqq_0dte_reaction_zone_validation_exposes_diagnostics(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "reaction_zone",
            "research_dimension": "reaction_zone_width",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_reaction_zone_no_trade_backtest,
    )

    candidate = out["run"]["candidates"][0]
    summary = candidate["validation"]["summary"]
    row_metrics = candidate["validation"]["rows"][0]["metrics"]
    assert candidate["validation"]["passed"] is False
    assert summary["primary_no_trade_reason"] == "no_reaction_zone"
    assert summary["no_trade_reason_counts"]["no_reaction_zone"] == 88
    assert summary["parameter_matrix"]
    assert any(item["code"] == "widen_reaction_zone" for item in summary["suggested_adjustments"])
    assert row_metrics["diagnostics"]["strategy_variant"] == "reaction_zone"


def test_intraday_daily_return_filters_tiny_debit_days(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "reaction_zone",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_tiny_debit_backtest,
    )

    metrics = out["run"]["candidates"][0]["validation"]["rows"][0]["metrics"]
    assert metrics["daily_return_skipped_low_debit_days"] == 1
    assert metrics["daily_return_days"] == 1
    assert metrics["avg_daily_return_pct"] == pytest.approx(210.0)


def test_intraday_validation_exposes_longest_loss_streak_details(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "reaction_zone",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_loss_streak_backtest,
    )

    metrics = out["run"]["candidates"][0]["validation"]["rows"][0]["metrics"]
    streak = metrics["longest_loss_streak_trades"]
    assert metrics["max_consecutive_losses"] == 2
    assert len(streak) == 2
    assert streak[0]["entry_time_et"] == "2026-05-01T10:00:00-04:00"
    assert streak[0]["exit_time_et"] == "2026-05-01T10:30:00-04:00"
    assert streak[0]["exit_reason"] == "stop_loss"
    assert streak[0]["exit_reason_detail"] == "stop_loss:break_2"
    assert streak[0]["loss_pct"] == pytest.approx(-25.0)
    assert streak[0]["loss_pct_base_usd"] == pytest.approx(200.0)
    assert streak[0]["underlying_entry_px"] == 500.0
    assert streak[0]["underlying_exit_px"] == 499.0
    assert streak[1]["exit_reason"] == "time_exit"
    assert streak[1]["loss_pct"] == pytest.approx(-10.0)


def test_intraday_loss_streak_loss_pct_uses_stable_cash_base(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    def tiny_cost_loss_backtest(body: dict) -> dict:
        return {
            "bar_count": 390,
            "open_events": 1,
            "close_events": 1,
            "realized_pnl": -2.0,
            "return_pct": -2000.0,
            "total_fee": 2.0,
            "stats": {"closed_trades": 1, "wins": 0, "losses": 1, "win_rate_pct": 0.0},
            "trades": [
                {
                    "event": "open",
                    "bar_time_et": "2026-05-01T10:00:00-04:00",
                    "side": "long_call",
                    "strike": 500,
                    "contracts": 1,
                    "entry_px": 0.001,
                    "underlying_entry_px": 500.0,
                },
                {
                    "event": "close",
                    "bar_time_et": "2026-05-01T10:01:00-04:00",
                    "side": "long_call",
                    "strike": 500,
                    "contracts": 1,
                    "net_pnl": -2.0,
                    "fee": 1.9,
                    "reason": "take_profit:pnl_pct=0.8>=0.8",
                    "underlying_exit_px": 500.5,
                },
            ],
            "config": body.get("strategy_config", {}),
        }

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "reaction_zone",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=tiny_cost_loss_backtest,
    )

    streak = out["run"]["candidates"][0]["validation"]["rows"][0]["metrics"]["longest_loss_streak_trades"]
    assert streak[0]["exit_reason"] == "take_profit"
    assert streak[0]["entry_cost_usd"] == pytest.approx(0.1)
    assert streak[0]["loss_pct_base_usd"] == pytest.approx(2.0)
    assert streak[0]["loss_pct"] == pytest.approx(-100.0)


def test_server_kline_cache_uses_complete_calendar_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))

    def write_cache(name: str, start: datetime, count: int) -> None:
        items = []
        for i in range(count):
            dt = start + timedelta(days=i)
            items.append({"date": dt.isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1})
        _write_json(cache_dir / name, {"items": items})

    today = datetime.now(timezone.utc).date()
    incomplete_start = datetime.combine(today - timedelta(days=45), datetime.min.time(), tzinfo=timezone.utc)
    shorter_start = datetime.combine(today - timedelta(days=120), datetime.min.time(), tzinfo=timezone.utc)
    complete_start = datetime.combine(today - timedelta(days=220), datetime.min.time(), tzinfo=timezone.utc)
    write_cache("QQQ_US__1m__d120.json", shorter_start, 120)
    write_cache("QQQ_US__1m__d180.json", incomplete_start, 45)
    write_cache("QQQ_US__1m__p295000.json", complete_start, 221)

    bars = main_mod._load_bars_from_server_kline_cache("QQQ.US", "1m", 0, 180)

    assert len(bars) >= 180
    assert bars[0].date.date() <= today - timedelta(days=175)


def test_server_kline_cache_discovers_msgpack_only_period_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    today = datetime.now(timezone.utc).date()
    start = datetime.combine(today - timedelta(days=220), datetime.min.time(), tzinfo=timezone.utc)
    items = [
        {
            "date": (start + timedelta(days=i)).isoformat(),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        }
        for i in range(221)
    ]
    # write_disk_cache creates only the compact sibling in the normal runtime.
    main_mod.write_disk_cache(
        str(cache_dir / "QQQ_US__1m__p280000.json"),
        {"meta": {"symbol": "QQQ.US", "kline": "1m"}, "items": items},
        cache_kind="server_kline",
    )

    candidates = main_mod._server_kline_cache_candidate_paths("QQQ.US", "1m", 0, 180)
    logical = str(cache_dir / "QQQ_US__1m__p280000.json")
    assert logical in candidates

    bars = main_mod._load_bars_from_server_kline_cache("QQQ.US", "1m", 0, 180)
    assert len(bars) == 181
    assert bars[0].date.date() <= today - timedelta(days=175)


def test_server_kline_cache_accepts_one_day_end_skew_when_long_window_is_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))

    def write_cache(name: str, start: datetime, count: int) -> None:
        items = []
        for i in range(count):
            dt = start + timedelta(days=i)
            items.append({"date": dt.isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1})
        _write_json(cache_dir / name, {"items": items})

    today = datetime.now(timezone.utc).date()
    long_start = datetime.combine(today - timedelta(days=181), datetime.min.time(), tzinfo=timezone.utc)
    shorter_start = datetime.combine(today - timedelta(days=120), datetime.min.time(), tzinfo=timezone.utc)
    write_cache("QQQ_US__1m__d180.json", long_start, 180)
    write_cache("QQQ_US__1m__d120.json", shorter_start, 120)

    bars = main_mod._load_bars_from_server_kline_cache("QQQ.US", "1m", 0, 180)

    assert len(bars) == 180
    assert bars[-1].date.date() == today - timedelta(days=2)


def test_server_kline_cache_rejects_stale_exact_when_newer_shorter_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from fastapi import HTTPException

    from api import main as main_mod

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))

    def write_cache(name: str, start: datetime, count: int) -> None:
        items = []
        for i in range(count):
            dt = start + timedelta(days=i)
            items.append({"date": dt.isoformat(), "open": 1, "high": 1, "low": 1, "close": i, "volume": 1})
        _write_json(cache_dir / name, {"items": items})

    today = datetime.now(timezone.utc).date()
    stale_start = datetime.combine(today - timedelta(days=260), datetime.min.time(), tzinfo=timezone.utc)
    fresh_start = datetime.combine(today - timedelta(days=120), datetime.min.time(), tzinfo=timezone.utc)
    write_cache("QQQ_US__1m__d180.json", stale_start, 180)
    write_cache("QQQ_US__1m__d120.json", fresh_start, 120)

    with pytest.raises(HTTPException) as exc:
        main_mod._load_bars_from_server_kline_cache("QQQ.US", "1m", 0, 180)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "kline_server_cache_incomplete"
    assert exc.value.detail["reference_end"] == (today - timedelta(days=1)).isoformat()


def test_server_kline_cache_rejects_incomplete_calendar_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from fastapi import HTTPException

    from api import main as main_mod

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    today = datetime.now(timezone.utc).date()
    short_start = datetime.combine(today - timedelta(days=120), datetime.min.time(), tzinfo=timezone.utc)
    bad_start = datetime.combine(today - timedelta(days=45), datetime.min.time(), tzinfo=timezone.utc)
    short_items = [
        {"date": (short_start + timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
        for i in range(120)
    ]
    bad_items = [
        {"date": (bad_start + timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
        for i in range(45)
    ]
    _write_json(cache_dir / "QQQ_US__1m__d120.json", {"items": short_items})
    _write_json(cache_dir / "QQQ_US__1m__d180.json", {"items": bad_items})

    with pytest.raises(HTTPException) as exc:
        main_mod._load_bars_from_server_kline_cache("QQQ.US", "1m", 0, 180)

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "kline_server_cache_incomplete"


def test_kline_cache_fetch_auto_repairs_long_window_inversion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod
    from api import runtime_bridge as rt

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))

    today = datetime.now(timezone.utc).date()

    def items_from(start_days: int, count: int) -> list[dict]:
        start = datetime.combine(today - timedelta(days=start_days), datetime.min.time(), tzinfo=timezone.utc)
        return [
            {"date": (start + timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
            for i in range(count)
        ]

    _write_json(cache_dir / "QQQ_US__1m__d120.json", {"items": items_from(120, 120)})
    _write_json(cache_dir / "QQQ_US__1m__d180.json", {"items": items_from(45, 45)})

    repaired_items = items_from(180, 180)
    monkeypatch.setattr(main_mod, "_fetch_bars_calendar_days", lambda *_args, **_kwargs: main_mod._items_to_bars_for_cache(repaired_items))

    out = rt.backtest_kline_cache_fetch({"symbol": "QQQ.US", "kline": "1m", "days": 180, "periods": 0, "force_refresh": False})

    assert out["ok"] is True
    assert out["cached"] is False
    assert out["repaired"] is True
    assert out["bar_count"] == 180
    bars, _meta = main_mod._read_server_kline_cache_file(str(cache_dir / "QQQ_US__1m__d180.json"))
    assert bars is not None
    assert len(bars) == 180


def test_kline_cache_fetch_uses_request_owner_for_calendar_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod
    from api import runtime_bridge as rt

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    today = datetime.now(timezone.utc).date()
    items = [
        {
            "date": datetime.combine(today - timedelta(days=i), datetime.min.time(), tzinfo=timezone.utc).isoformat(),
            "open": 1,
            "high": 1,
            "low": 1,
            "close": 1,
            "volume": 1,
        }
        for i in range(8)
    ]
    seen: dict[str, object] = {}

    def fake_fetch(*_args, **kwargs):
        seen["owner_id"] = kwargs.get("owner_id")
        seen["_skip_gateway"] = kwargs.get("_skip_gateway")
        seen["use_server_kline_cache"] = kwargs.get("use_server_kline_cache")
        seen["bypass_mem_cache"] = kwargs.get("bypass_mem_cache")
        return main_mod._items_to_bars_for_cache(items)

    monkeypatch.setattr(main_mod, "_fetch_bars_calendar_days", fake_fetch)

    out = rt.backtest_kline_cache_fetch(
        {"symbol": "QQQ.US", "kline": "1m", "days": 7, "periods": 0, "force_refresh": True},
        owner_id="local",
    )

    assert out["owner_id"] == "local"
    assert seen["owner_id"] == "local"
    assert seen["_skip_gateway"] is True
    assert seen["use_server_kline_cache"] is False
    assert seen["bypass_mem_cache"] is True


def test_kline_cache_completeness_ignores_short_or_stale_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    today = datetime.now(timezone.utc).date()

    def items_from(end_days_ago: int, count: int) -> list[dict]:
        start = datetime.combine(today - timedelta(days=end_days_ago + count - 1), datetime.min.time(), tzinfo=timezone.utc)
        return [
            {"date": (start + timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
            for i in range(count)
        ]

    _write_json(cache_dir / "QQQ_US__1m__d1.json", {"items": items_from(4, 2)})
    candidate = main_mod._items_to_bars_for_cache(items_from(0, 60))

    assert main_mod._server_kline_calendar_cache_incomplete("QQQ.US", "1m", 60, candidate) is None


def test_kline_cache_rejects_first_thousand_bars_without_older_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from fastapi import HTTPException

    from api import main as main_mod
    from api import runtime_bridge as rt

    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(tmp_path / "klines"))
    last = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    items = [
        {"date": (last - timedelta(minutes=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
        for i in range(1000)
    ]
    monkeypatch.setattr(
        main_mod, "_fetch_bars_calendar_days",
        lambda *_args, **_kwargs: main_mod._items_to_bars_for_cache(items),
    )

    with pytest.raises(HTTPException) as exc:
        rt.backtest_kline_cache_fetch(
            {"symbol": "QQQ.US", "kline": "1m", "days": 60, "periods": 0, "force_refresh": True}
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["reason"] == "calendar_window_start_not_covered"
    assert not (tmp_path / "klines" / "QQQ_US__1m__d60.msgpack").exists()


def test_kline_cache_status_marks_truncated_calendar_window_not_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod
    from api import runtime_bridge as rt

    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(tmp_path / "klines"))
    last = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    bars = [
        main_mod.Bar(date=last - timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=1)
        for i in range(1000)
    ]
    path = main_mod._kline_server_cache_path("QQQ.US", "1m", 0, 60)
    main_mod._write_server_kline_cache_file(
        path, symbol="QQQ.US", kline="1m", periods=0, days=60, bars=bars
    )

    status = rt.backtest_kline_cache_status(symbol="QQQ.US", kline="1m", periods=0, days=60)

    assert status["exists"] is True
    assert status["ready"] is False
    assert status["incomplete"]["reason"] == "calendar_window_start_not_covered"


def test_configured_market_calendar_fetch_uses_paginated_quote_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, timedelta
    from types import SimpleNamespace

    from api import main as main_mod
    from api.services import account_routing

    quote_ctx = object()
    monkeypatch.setattr(
        account_routing, "resolve_account_routing",
        lambda *_args, **_kwargs: SimpleNamespace(market_data_account="test-account"),
    )
    monkeypatch.setattr(main_mod, "ensure_contexts", lambda **_kwargs: (quote_ctx, None))
    seen: dict[str, object] = {}

    def fake_paginated(_symbol, _periods, _kline, **kwargs):
        seen.update(kwargs)
        return [main_mod.Bar(date=date.today(), open=1, high=1, low=1, close=1, volume=1)]

    monkeypatch.setattr(main_mod, "_fetch_bars_paginated", fake_paginated)

    bars = main_mod._fetch_bars_calendar_days(
        "QQQ.US", 120, "1m", owner_id="local", use_server_kline_cache=False, bypass_mem_cache=True
    )

    assert len(bars) == 1
    assert seen["quote_ctx"] is quote_ctx
    assert seen["start_date"] == date.today() - timedelta(days=120)
    assert seen["owner_id"] == "local"


def test_paginated_calendar_fetch_reaches_window_start_past_thousand_bar_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import date, datetime, time, timedelta, timezone
    from types import SimpleNamespace

    from api import main as main_mod

    today = date.today()
    first_day = today - timedelta(days=21)
    sessions = [first_day + timedelta(days=i) for i in range(22) if (first_day + timedelta(days=i)).weekday() < 5]
    source = []
    for session_day in sessions:
        opening = datetime.combine(session_day, time(14, 30), tzinfo=timezone.utc)
        source.extend(
            SimpleNamespace(timestamp=opening + timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=1)
            for i in range(390)
        )
    calls = []

    def capped_page(_ctx, **kwargs):
        calls.append((kwargs["start"], kwargs["end"]))
        return [row for row in source if kwargs["start"] <= row.timestamp.date() <= kwargs["end"]][-1000:]

    monkeypatch.setattr(main_mod.broker_service, "get_history_candlesticks_by_date", capped_page)
    monkeypatch.setattr(main_mod, "acquire_history_slot", lambda **_kwargs: True)
    monkeypatch.setattr(main_mod, "release_history_slot", lambda: None)

    bars = main_mod._fetch_bars_paginated(
        "QQQ.US", 0, "1m", quote_ctx=object(), start_date=first_day
    )

    assert len(calls) > 3
    assert len(bars) == len(source)
    assert len({bar.date for bar in bars}) == len(bars)
    assert bars[0].date.date() == sessions[0]


def test_kline_cache_fetch_rejects_partial_long_window_overwrite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone

    from fastapi import HTTPException

    from api import main as main_mod
    from api import runtime_bridge as rt

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    today = datetime.now(timezone.utc).date()

    def items_from(start_days: int, count: int) -> list[dict]:
        start = datetime.combine(today - timedelta(days=start_days), datetime.min.time(), tzinfo=timezone.utc)
        return [
            {"date": (start + timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
            for i in range(count)
        ]

    _write_json(cache_dir / "QQQ_US__1m__d120.json", {"items": items_from(120, 120)})
    partial_items = items_from(121, 121)
    monkeypatch.setattr(main_mod, "_fetch_bars_calendar_days", lambda *_args, **_kwargs: main_mod._items_to_bars_for_cache(partial_items))

    with pytest.raises(HTTPException) as exc:
        rt.backtest_kline_cache_fetch({"symbol": "QQQ.US", "kline": "1m", "days": 180, "periods": 0, "force_refresh": True})

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "kline_server_cache_incomplete"
    assert not (cache_dir / "QQQ_US__1m__d180.json").exists()


def test_kline_cache_fetch_merges_recent_provider_window_with_existing_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod
    from api import runtime_bridge as rt

    cache_dir = tmp_path / "data" / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    today = datetime.now(timezone.utc).date()

    def items_from(start_days: int, count: int) -> list[dict]:
        start = datetime.combine(today - timedelta(days=start_days), datetime.min.time(), tzinfo=timezone.utc)
        return [
            {"date": (start + timedelta(days=i)).isoformat(), "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}
            for i in range(count)
        ]

    # The old long cache ends four days ago; the provider only returns those
    # newest five days.  Together they form one continuous 180-day window.
    _write_json(cache_dir / "QQQ_US__1m__d180.json", {"items": items_from(180, 176)})
    fresh_items = items_from(4, 5)
    monkeypatch.setattr(main_mod, "_fetch_bars_calendar_days", lambda *_args, **_kwargs: main_mod._items_to_bars_for_cache(fresh_items))

    out = rt.backtest_kline_cache_fetch(
        {"symbol": "QQQ.US", "kline": "1m", "days": 180, "periods": 0, "force_refresh": True}
    )

    assert out["ok"] is True
    assert out["merged_from_server_cache"] is True
    assert out["bar_count"] == 181
    bars, _meta = main_mod._read_server_kline_cache_file(str(cache_dir / "QQQ_US__1m__d180.json"))
    assert bars is not None
    assert len(bars) == 181
    assert bars[-1].date.date() == today


def test_intraday_page_overlap_retry_detects_only_partial_earliest_rth_day() -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod

    first = datetime(2026, 7, 27, 19, 20, tzinfo=timezone.utc)  # 15:20 ET
    partial = [
        main_mod.Bar(date=first + timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=1)
        for i in range(40)
    ]
    complete_first = datetime(2026, 7, 27, 13, 30, tzinfo=timezone.utc)  # 09:30 ET
    complete = [
        main_mod.Bar(date=complete_first + timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=1)
        for i in range(390)
    ]

    assert main_mod._intraday_page_needs_overlap_retry("1m", partial) is True
    assert main_mod._intraday_page_needs_overlap_retry("1m", complete) is False
    assert main_mod._intraday_page_needs_overlap_retry("1d", partial) is False
    assert main_mod._partial_intraday_rth_days(partial) == [datetime(2026, 7, 27).date()]
    assert main_mod._partial_intraday_rth_days(complete) == []


def test_intraday_page_overlap_retry_detects_capped_postmarket_only_earliest_day() -> None:
    from datetime import datetime, timedelta, timezone

    from api import main as main_mod

    first = datetime(2026, 7, 27, 20, 10, tzinfo=timezone.utc)  # 16:10 ET
    bars = [
        main_mod.Bar(date=first + timedelta(minutes=i), open=1, high=1, low=1, close=1, volume=1)
        for i in range(1000)
    ]

    assert main_mod._intraday_page_needs_overlap_retry("1m", bars) is True


def test_paginated_fetch_retries_unified_rate_limit_and_releases_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from api import main as main_mod

    calls = 0
    releases = 0

    def fake_fetch(_ctx, **_kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("OpenApiException 429002 Too Many Requests; retry after: 0.01 s")
        return [
            SimpleNamespace(
                timestamp=datetime(2026, 7, 27, 13, 30, tzinfo=timezone.utc),
                open=1,
                high=1,
                low=1,
                close=1,
                volume=1,
            )
        ]

    def fake_release():
        nonlocal releases
        releases += 1

    monkeypatch.setattr(main_mod.broker_service, "get_history_candlesticks_by_date", fake_fetch)
    monkeypatch.setattr(main_mod, "acquire_history_slot", lambda **_kwargs: True)
    monkeypatch.setattr(main_mod, "release_history_slot", fake_release)

    bars = main_mod._fetch_bars_paginated("QQQ.US", 1, "1m", quote_ctx=object())

    assert len(bars) == 1
    assert calls == 2
    assert releases == 2


def test_period_cache_fetch_does_not_write_partial_paginated_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from api import main as main_mod
    from api import runtime_bridge as rt

    cache_dir = tmp_path / "klines"
    monkeypatch.setattr(main_mod, "KLINE_SERVER_CACHE_DIR", str(cache_dir))
    monkeypatch.setattr(
        main_mod,
        "_fetch_bars_by_periods",
        lambda *_args, **_kwargs: [main_mod.Bar(date=datetime.now(), open=1, high=1, low=1, close=1, volume=1)],
    )

    with pytest.raises(HTTPException) as exc:
        rt.backtest_kline_cache_fetch(
            {"symbol": "QQQ.US", "kline": "1m", "periods": 3, "days": 3, "force_refresh": True}
        )

    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "kline_server_cache_incomplete"
    assert not (cache_dir / "QQQ_US__1m__p3.msgpack").exists()


def test_longport_history_timestamp_is_normalized_from_beijing_wall_clock() -> None:
    from datetime import datetime

    from api import main as main_mod

    normalized = main_mod._coerce_longport_history_timestamp(datetime(2026, 7, 27, 21, 30))
    assert normalized.isoformat() == "2026-07-27T13:30:00"
    bar = main_mod.Bar(date=normalized, open=1, high=1, low=1, close=1, volume=1)
    assert main_mod._bar_et_datetime(bar).isoformat() == "2026-07-27T09:30:00-04:00"


def test_morning_double_strangle_leg_gap_dimension_generates_gap_sweep(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_double_strangle",
            "research_dimension": "leg_gap",
            "validation_windows_days": [60],
            "max_candidates": 4,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    candidates = out["run"]["candidates"]
    assert out["run"]["request"]["research_dimension"] == "leg_gap"
    assert [c["candidate_id"] for c in candidates] == [
        "double_strangle_baseline_guarded",
        "double_strangle_gap_1",
        "double_strangle_gap_2",
        "double_strangle_gap_3",
    ]
    gaps = [
        c["strategy_config_patch"]["double_strangle_call_long_strikes_otm"]
        - c["strategy_config_patch"]["double_strangle_call_short_strikes_otm"]
        for c in candidates[1:]
    ]
    assert gaps == [1, 2, 3]
    assert all(
        c["strategy_config_patch"]["double_strangle_put_long_strikes_otm"]
        - c["strategy_config_patch"]["double_strangle_put_short_strikes_otm"]
        == gap
        for c, gap in zip(candidates[1:], gaps)
    )


def test_create_lab_run_supports_tradingagents_candidate_generator(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)

    out = create_lab_run(
        {
            "instance": "0dte",
            "candidate_generator": "tradingagents",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )

    run = out["run"]
    candidate = run["candidates"][0]
    assert run["request"]["candidate_generator"] == "tradingagents"
    assert run["pipeline"][1]["mode"] == "tradingagents_adapter"
    assert candidate["generator"] == "tradingagents"
    assert any("TradingAgents" in line for line in candidate["reasoning"])


def test_approval_requires_passing_validation_unless_forced(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_failing_backtest,
    )["run"]
    cid = run["candidates"][0]["candidate_id"]

    with pytest.raises(AgentStrategyLabError, match="candidate_validation_not_passed"):
        approve_candidate(run["run_id"], cid, root=tmp_path)

    approved = approve_candidate(run["run_id"], cid, root=tmp_path, force=True, approved_by="tester")

    assert approved["approval"]["worker_started"] is False
    assert approved["approval"]["orders_sent"] is False
    assert approved["approval"]["publish_state"] == "published_pending_worker_restart"
    assert approved["approval"]["worker_reload_required"] is True
    cfg = json.loads((tmp_path / "data" / "qqq_0dte" / "live_worker_config.json").read_text(encoding="utf-8"))
    assert cfg["strategy_config"]["strategy_variant"] == "morning_strangle"
    assert cfg["strategy_release"]["approval_id"] == approved["approval"]["approval_id"]
    assert cfg["strategy_release"]["config_hash"]
    assert (tmp_path / "data" / "qqq_0dte" / "agent_strategy_lab_approved_draft.json").is_file()


def test_public_oa_orb_research_template_cannot_be_published(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "oa_orb_60m_0dte",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]

    with pytest.raises(AgentStrategyLabError, match="research_only_strategy_not_publishable"):
        approve_candidate(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path, force=True)


def test_strategy_release_fingerprint_ignores_decision_logging_switch() -> None:
    base = {"strategy_variant": "gamma_pro", "take_profit_pct": 0.6, "log_decisions": True}
    toggled = {**base, "log_decisions": False}

    assert lab_service._strategy_config_fingerprint(base) == lab_service._strategy_config_fingerprint(toggled)


def test_lab_status_correlates_worker_release_and_versioned_ledger(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    approval = approve_candidate(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path)["approval"]
    release = approval["strategy_release"]
    _write_json(
        tmp_path / ".qqq_0dte_live_worker.runtime.json",
        {
            "worker_running": True,
            "strategy_release_release_id": release["release_id"],
            "strategy_release_config_hash": release["config_hash"],
        },
    )
    _append_jsonl(
        tmp_path / "data" / "qqq_0dte" / "live_worker_execution_ledger.jsonl",
        [
            {"ts": 1, "symbol": "QQQ260701C700000.US", "side": "buy", "contracts": 1, "price": 1.0, "strategy_release_release_id": release["release_id"]},
            {"ts": 2, "symbol": "QQQ260701C700000.US", "side": "sell", "contracts": 1, "price": 1.4, "strategy_release_release_id": release["release_id"]},
        ],
    )

    status = lab_status(tmp_path, "0dte")
    deployment = status["deployment"]
    assert deployment["state"] == "running_expected_version"
    assert deployment["live_feedback"]["closed_legs"] == 1
    assert deployment["live_feedback"]["gross_pnl_usd"] == 40.0


def test_shadow_observation_arms_candidate_without_changing_active_strategy(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    before = json.loads((tmp_path / "data" / "qqq_0dte" / "live_worker_config.json").read_text(encoding="utf-8"))
    shadow = arm_candidate_shadow_observation(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path)["shadow"]
    after = json.loads((tmp_path / "data" / "qqq_0dte" / "live_worker_config.json").read_text(encoding="utf-8"))

    assert after["strategy_config"] == before["strategy_config"]
    assert after["shadow_candidate"]["trial_id"] == shadow["trial_id"]
    assert after["shadow_candidate"]["orders_sent"] is False
    assert after["shadow_candidate"]["min_observation_days"] == 5

    with pytest.raises(AgentStrategyLabError, match="candidate_shadow_observation_not_ready"):
        approve_candidate(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path)

    forced = approve_candidate(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path, force=True)
    assert forced["approval"]["orders_sent"] is False


def test_shadow_observation_supports_1dte_in_its_own_config_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lab_root(tmp_path)
    source = tmp_path / "data" / "qqq_0dte" / "live_worker_config.json"
    target = tmp_path / "data" / "qqq_1dte" / "live_worker_config.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(
        lab_service,
        "validate_candidate",
        lambda *_args, **_kwargs: {"passed": True, "blockers": [], "summary": {"closed_trades": 10}},
    )

    run = create_lab_run(
        {"instance": "1dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    shadow = arm_candidate_shadow_observation(
        run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path
    )["shadow"]

    config = json.loads(target.read_text(encoding="utf-8"))
    assert config["strategy_config"]["strategy_variant"] == "morning_strangle"
    assert config["shadow_candidate"]["instance"] == "1dte"
    assert config["shadow_candidate"]["trial_id"] == shadow["trial_id"]
    assert not json.loads(source.read_text(encoding="utf-8")).get("shadow_candidate")

    with pytest.raises(AgentStrategyLabError, match="candidate_shadow_observation_not_ready"):
        approve_candidate(run["run_id"], run["candidates"][0]["candidate_id"], root=tmp_path)

    stopped = stop_shadow_observation(instance="1dte", root=tmp_path)
    assert stopped["config_path"].endswith("qqq_1dte\\live_worker_config.json")
    assert stopped["shadow"]["enabled"] is False


def test_shadow_observation_report_reads_owner_scoped_1dte_instance_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = tmp_path / "data" / "owners" / "local" / "qqq_1dte" / "live_worker_config.json"
    _write_json(config_path, {"strategy_config": {"strategy_variant": "morning_strangle"}})
    instance_dir = tmp_path / "data" / "owners" / "local" / "worker_instances" / "one"
    _write_json(instance_dir / "instance.json", {"owner_id": "local", "worker_type": "qqq_1dte"})
    _append_jsonl(
        instance_dir / "shadow_observation_tail.jsonl",
        [
            {
                "at": "2026-09-26T13:00:00+00:00",
                "session_date": "2026-09-26",
                "owner_id": "local",
                "trial_id": "trial-1dte",
                "event": "entry_signal",
            }
        ],
    )
    monkeypatch.setattr(lab_service, "_resolve_account_context", lambda _owner, _cfg: {"owner_id": "local"})

    report = lab_service._shadow_observation_report(
        tmp_path,
        "local",
        {"enabled": True, "trial_id": "trial-1dte", "candidate_id": "cand"},
        instance="1dte",
    )
    assert report["entry_signals"] == 1
    assert report["observation_days"] == 1
    assert str(instance_dir) in report["tail_path"]


def test_approval_writes_morning_directional_strategy(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_directional",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    cid = run["candidates"][0]["candidate_id"]

    approve_candidate(run["run_id"], cid, root=tmp_path, approved_by="tester")

    cfg = json.loads((tmp_path / "data" / "qqq_0dte" / "live_worker_config.json").read_text(encoding="utf-8"))
    assert cfg["strategy_config"]["strategy_variant"] == "morning_directional"


def test_approval_writes_morning_double_strangle_patch_only(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {
            "instance": "0dte",
            "strategy_variant": "morning_double_strangle",
            "validation_windows_days": [60],
            "max_candidates": 1,
        },
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    cid = run["candidates"][0]["candidate_id"]

    preview = preview_candidate_diff(run["run_id"], cid, root=tmp_path)
    patch = preview["strategy_config_patch"]
    assert patch["strategy_variant"] == "morning_double_strangle"
    assert "double_strangle_call_long_strikes_otm" in patch
    assert "double_strangle_combo_take_profit_pct" in patch
    assert "directional_down_pct" not in patch
    assert not any(str(key).startswith("gamma_") for key in patch)

    approve_candidate(run["run_id"], cid, root=tmp_path, approved_by="tester")

    cfg = json.loads((tmp_path / "data" / "qqq_0dte" / "live_worker_config.json").read_text(encoding="utf-8"))
    sc = cfg["strategy_config"]
    assert sc["strategy_variant"] == "morning_double_strangle"
    assert sc["double_strangle_call_long_strikes_otm"] > sc["double_strangle_call_short_strikes_otm"]
    assert sc["double_strangle_put_long_strikes_otm"] > sc["double_strangle_put_short_strikes_otm"]
    assert "directional_down_pct" not in sc
    assert "gamma_entry_start_hhmm_et" not in sc


def test_approval_diff_history_and_rollback(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    run = create_lab_run(
        {"instance": "0dte", "validation_windows_days": [60], "max_candidates": 2},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    cid = run["candidates"][1]["candidate_id"]

    preview = preview_candidate_diff(run["run_id"], cid, root=tmp_path)
    assert preview["candidate_id"] == cid
    assert any(row["field"] == "call_strikes_otm" for row in preview["diff"])
    assert any(row["field"] == "put_strikes_otm" for row in preview["diff"])
    assert any(row["field"] == "strangle_take_profit_return" for row in preview["diff"])
    assert all(not row["field"].startswith("gamma_") for row in preview["diff"])

    approved = approve_candidate(run["run_id"], cid, root=tmp_path, approved_by="tester")
    approvals = list_approvals(tmp_path, instance="0dte")
    assert approvals["items"][0]["approval_id"] == approved["approval"]["approval_id"]
    assert approvals["items"][0]["diff"]
    cfg = json.loads((tmp_path / "data" / "qqq_0dte" / "live_worker_config.json").read_text(encoding="utf-8"))
    assert "gamma_entry_start_hhmm_et" not in cfg["strategy_config"]
    assert "directional_down_pct" not in cfg["strategy_config"]
    assert cfg["strategy_config"]["call_strikes_otm"] == 1
    assert cfg["strategy_config"]["put_strikes_otm"] == 1

    rollback = rollback_approval(approved["approval"]["approval_id"], root=tmp_path, instance="0dte")
    assert rollback["rollback"]["worker_started"] is False
    assert rollback["rollback"]["orders_sent"] is False
    assert rollback["rollback"]["publish_state"] == "rolled_back_pending_worker_restart"
    assert rollback["rollback"]["worker_reload_required"] is True
    assert rollback["config"]["strategy_config"]["strangle_entry_end_hhmm_et"] == "10:30"


def test_create_lab_task_returns_immediately_and_completes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_lab_root(tmp_path)

    import api.services.agent_strategy_lab_service as svc

    monkeypatch.setattr(svc, "_default_backtest_runner", _passing_backtest)
    created = create_lab_task(
        {"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
    )

    task = created["task"]
    assert created["async_run"] is True
    assert task["status"] == "queued"

    done = _wait_task(task["task_id"])
    assert done["status"] == "completed"
    assert done["progress_pct"] == 100
    assert done["run"]["candidates"][0]["validation"]["passed"] is True


def test_stock_options_swing_generates_debit_spread_candidate() -> None:
    candidates = generate_stock_options_swing_candidates(
        {"ok": True, "current_config": {"strategy": {"strategy_variant": "swing_trend_call"}, "risk": {}}},
        max_candidates=3,
        research_dimension="risk_controls",
        strategy_variant="swing_trend_call",
    )
    spread = [c for c in candidates if c["strategy_config_patch"]["strategy"].get("mode") == "call_debit_spread"]
    assert spread
    assert spread[0]["strategy_config_patch"]["strategy"]["spread_width_pct"] > 0
    assert spread[0]["strategy_config_patch"]["strategy"]["max_spread_debit"] > 0
    assert 0 < spread[0]["strategy_config_patch"]["strategy"]["max_spread_debit_to_width_pct"] <= 0.45
    assert spread[0]["strategy_config_patch"]["strategy"]["spread_min_hold_days_before_stop"] >= 3
    assert spread[0]["strategy_config_patch"]["strategy"]["sim_spread_slippage_pct"] > 0


def test_real_option_replay_uses_next_available_bar_and_never_theoretical_fallback(tmp_path: Path) -> None:
    from api.services.agent_strategy_lab_service import _replay_real_option_prices

    directory = tmp_path / "data" / "qqq_0dte" / "real_option_history"
    directory.mkdir(parents=True)
    symbol = "QQQ260717C700000.US"
    (directory / "2026-07-17__QQQ_US__0dte__1m.json").write_text(
        json.dumps(
            {
                "meta": {"expiry": "2026-07-17"},
                "symbols": {
                    symbol: [
                        {"date": "2026-07-17T09:31:00-04:00", "open": 1.0},
                        {"date": "2026-07-17T09:33:00-04:00", "open": 1.5},
                    ]
                },
            }
        ),
        encoding="utf-8",
    )

    result = _replay_real_option_prices(
        [
            {"event": "open", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:30:00-04:00", "underlying_px": 700.0, "reason": "breakout_confirmed:direction=bullish"},
            {"event": "close", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:32:00-04:00", "underlying_px": 701.0, "reason": "time_exit"},
        ],
        tmp_path,
    )

    assert result["closed_legs"] == 1
    assert result["gross_pnl"] == 50.0
    assert result["trades"][0]["entry_price"] == 1.0
    assert result["trades"][0]["exit_price"] == 1.5
    assert result["trades"][0]["entry_signal_at"] == "2026-07-17T09:30:00-04:00"
    assert result["trades"][0]["underlying_entry_px"] == 700.0
    assert result["trades"][0]["underlying_exit_px"] == 701.0
    assert result["trades"][0]["entry_reason"] == "breakout_confirmed:direction=bullish"
    assert result["trades"][0]["exit_reason"] == "time_exit"


def test_local_quote_database_is_primary_per_day_and_rejects_stale_or_wrong_day_bars(tmp_path: Path) -> None:
    from api.services.agent_strategy_lab_service import _real_option_history
    from api.services.qqq_0dte_option_history import load_local_option_history, local_option_history_summary
    from api.services.qqq_0dte_quote_store import connect

    db_path = tmp_path / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3"
    db_path.parent.mkdir(parents=True)
    with connect(str(db_path)) as conn:
        for values in (
            (
                "2026-07-17T09:31:00-04:00", "QQQ260717C700000.US", "2026-07-17",
                1.0, 1.2, 0.95, 1.1, 1.05, 1.15, 1.1,
                "2026-07-17T13:31:50+00:00", 0,
            ),
            (
                "2026-07-17T09:32:00-04:00", "QQQ260717C700000.US", "2026-07-17",
                1.1, 1.2, 1.0, 1.15, 1.1, 1.2, 1.15,
                "2026-07-17T13:32:50+00:00", 1,
            ),
            (
                "2026-07-17T09:31:00-04:00", "QQQ260718C700000.US", "2026-07-18",
                1.0, 1.2, 0.95, 1.1, 1.05, 1.15, 1.1,
                "2026-07-17T13:31:50+00:00", 0,
            ),
            (
                "2026-07-17T09:31:00-04:00", "QQQ260720C700000.US", "2026-07-20",
                1.0, 1.2, 0.95, 1.1, 1.05, 1.15, 1.1,
                "2026-07-17T13:31:50+00:00", 0,
            ),
        ):
            minute, symbol, expiry, last_open, last_high, last_low, last_close, bid, ask, mid, last_ts, stale = values
            conn.execute(
                """
                INSERT INTO option_minute_bars (
                    minute_et, option_symbol, underlying, expiry, right, strike,
                    last_open, last_high, last_low, last_close,
                    bid_close, ask_close, mid_close, volume, samples,
                    real_bid_ask_samples, first_ts_utc, last_ts_utc, quote_source, stale
                ) VALUES (?, ?, 'QQQ.US', ?, 'call', 700, ?, ?, ?, ?, ?, ?, ?, 10, 1, 1, ?, ?, 'option_quote', ?)
                """,
                (
                    minute, symbol, expiry, last_open, last_high, last_low, last_close,
                    bid, ask, mid, last_ts, last_ts, stale,
                ),
            )

    archive = tmp_path / "data" / "qqq_0dte" / "real_option_history"
    archive.mkdir(parents=True)
    _write_json(
        archive / "2026-07-16__QQQ_US__0dte__1m.json",
        {"meta": {"expiry": "2026-07-16"}, "symbols": {"QQQ260716C700000.US": [{"date": "2026-07-16T09:31:00-04:00", "open": 0.5}]}},
    )
    _write_json(
        archive / "2026-07-17__QQQ_US__0dte__1m.json",
        {"meta": {"expiry": "2026-07-17"}, "symbols": {"QQQ260717C700000.US": [{"date": "2026-07-17T09:31:00-04:00", "open": 0.5}]}},
    )

    local, meta = load_local_option_history(tmp_path)
    local_1dte, meta_1dte = load_local_option_history(tmp_path, expiry_offset_days=1)
    history, days = _real_option_history(tmp_path)
    history_1dte, days_1dte = _real_option_history(tmp_path, expiry_offset_days=1)
    summary = local_option_history_summary(tmp_path)

    assert set(local) == {"2026-07-17"}
    assert len(local["2026-07-17"]["QQQ260717C700000.US"]) == 1
    assert local["2026-07-17"]["QQQ260717C700000.US"][0]["date"] == "2026-07-17T13:31:50+00:00"
    assert local["2026-07-17"]["QQQ260717C700000.US"][0]["ask_close"] == 1.15
    assert meta["bar_count"] == 1
    assert meta["raw_bar_count"] == 2
    assert meta["stale_bar_count"] == 1
    assert set(local_1dte) == {"2026-07-20"}
    assert meta_1dte["expiry_offset_days"] == 1
    assert len(local_1dte["2026-07-20"]["QQQ260720C700000.US"]) == 1
    assert summary["days"] == 1
    assert summary["start_date"] == "2026-07-17"
    assert summary["end_date"] == "2026-07-17"
    assert summary["stale_bar_count"] == 1
    assert days == {"2026-07-16", "2026-07-17"}
    assert days_1dte == {"2026-07-20"}
    assert history_1dte["2026-07-20"]["QQQ260720C700000.US"][0]["source"] == "local_quote_db"
    assert history["2026-07-17"]["QQQ260717C700000.US"][0]["source"] == "local_quote_db"
    assert history["2026-07-16"]["QQQ260716C700000.US"][0]["open"] == 0.5


def test_dual_real_exit_prioritizes_real_stop_loss_before_strategy_close() -> None:
    result = _dual_real_exit(
        [
            {"date": "2026-07-17T09:31:00-04:00", "close": 2.0},
            {"date": "2026-07-17T09:32:00-04:00", "close": 1.35},
            {"date": "2026-07-17T09:33:00-04:00", "open": 1.3, "close": 1.3},
        ],
        "2026-07-17T09:30:00-04:00",
        "2026-07-17T09:35:00-04:00",
        2.0,
        {"key": "single"},
        {"strategy_variant": "gamma_pro", "gamma_pro_hard_stop_loss_pct": 0.30, "gamma_pro_take_profit_return": 0.60},
    )
    assert result is not None
    assert result[2] == "real_stop_loss"
    assert result[0] == 1.3
    assert result[3] == "2026-07-17T09:32:00-04:00"


def test_dual_real_replay_does_not_reuse_unconfirmed_price_exit(tmp_path: Path) -> None:
    directory = tmp_path / "data" / "qqq_0dte" / "real_option_history"
    directory.mkdir(parents=True)
    symbol = "QQQ260717C700000.US"
    _write_json(
        directory / "2026-07-17__QQQ_US__0dte__1m.json",
        {
            "meta": {"expiry": "2026-07-17"},
            "symbols": {
                symbol: [
                    {"date": "2026-07-17T09:31:00-04:00", "open": 2.0, "close": 2.0},
                    {"date": "2026-07-17T09:32:00-04:00", "open": 1.9, "close": 1.9},
                    {"date": "2026-07-17T09:33:00-04:00", "open": 1.85, "close": 1.85},
                    {"date": "2026-07-17T09:34:00-04:00", "open": 1.8, "close": 1.8},
                    {"date": "2026-07-17T09:35:00-04:00", "open": 1.75, "close": 1.75},
                ]
            },
        },
    )
    result = _replay_real_option_prices(
        [
            {"event": "open", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:30:00-04:00"},
            {"event": "close", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:32:00-04:00", "reason": "trailing_profit:current_R=0.1"},
        ],
        tmp_path,
        dual_real=True,
        strategy_config={"strategy_variant": "gamma_pro", "gamma_pro_max_hold_minutes": 3, "gamma_pro_hard_stop_loss_pct": 0.35, "pro_trailing_profit_enabled": True, "pro_trailing_activation_return": 0.3, "pro_trailing_drawdown_ratio": 0.3},
    )
    trade = result["trades"][0]
    assert trade["exit_reason"].startswith("real_time_exit_after_unconfirmed_price_exit")
    assert trade["exit_signal_at"] == "2026-07-17T09:34:00-04:00"
    assert trade["exit_price"] == 1.75


def test_dual_real_replay_rejects_option_price_path_gaps(tmp_path: Path) -> None:
    directory = tmp_path / "data" / "qqq_0dte" / "real_option_history"
    directory.mkdir(parents=True)
    symbol = "QQQ260717C700000.US"
    _write_json(
        directory / "2026-07-17__QQQ_US__0dte__1m.json",
        {"meta": {"expiry": "2026-07-17"}, "symbols": {symbol: [
            {"date": "2026-07-17T09:31:00-04:00", "open": 2.0, "close": 2.0},
            {"date": "2026-07-17T09:35:00-04:00", "open": 1.0, "close": 1.0},
        ]}},
    )
    result = _replay_real_option_prices(
        [
            {"event": "open", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:30:00-04:00"},
            {"event": "close", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:35:00-04:00", "reason": "time_exit"},
        ],
        tmp_path,
        dual_real=True,
        strategy_config={"strategy_variant": "gamma_pro", "gamma_pro_max_hold_minutes": 5},
    )
    assert result["closed_legs"] == 0
    assert result["open_legs_unclosed"] == 1
    assert result["execution_quality"]["price_paths_rejected_for_gaps"] == 1


def test_dual_real_time_exit_respects_force_close_cap() -> None:
    value = _dual_real_time_exit_at(
        "2026-07-17T15:20:00-04:00",
        {"strategy_variant": "gamma_pro", "gamma_pro_max_hold_minutes": 60, "gamma_pro_force_close_hhmm_et": "15:45"},
    )
    assert value == "2026-07-17T15:45:00-04:00"


def test_real_option_coverage_validation_filters_non_covered_days_and_reports_rates(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    directory = tmp_path / "data" / "qqq_0dte" / "real_option_history"
    directory.mkdir(parents=True)
    symbol = "QQQ260717C700000.US"
    _write_json(
        directory / "2026-07-17__QQQ_US__0dte__1m.json",
        {"meta": {"expiry": "2026-07-17"}, "symbols": {symbol: [{"date": "2026-07-17T09:31:00-04:00", "open": 1.0}, {"date": "2026-07-17T09:33:00-04:00", "open": 1.5}]}},
    )
    session_start = datetime.fromisoformat("2026-07-17T09:30:00-04:00")
    _write_json(
        tmp_path / "data" / "klines" / "QQQ_US__1m__d180.json",
        {"items": [{"date": (session_start + timedelta(minutes=index)).isoformat(), "open": 700, "high": 701, "low": 699, "close": 700, "volume": 100} for index in range(390)]},
    )

    def replay_backtest(body: dict) -> dict:
        return {
            "trades": [
                {"event": "open", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-16T09:30:00-04:00"},
                {"event": "close", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-16T09:32:00-04:00"},
                {"event": "open", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:30:00-04:00"},
                {"event": "close", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:32:00-04:00"},
            ],
            "config": body.get("strategy_config", {}),
        }

    created = create_lab_run({"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1}, root=tmp_path, backtest_runner=replay_backtest)
    candidate_id = created["run"]["candidates"][0]["candidate_id"]
    result = run_candidate_real_option_replay(created["run"]["run_id"], candidate_id, root=tmp_path, backtest_runner=replay_backtest)
    replay = result["results"][0]["replay"]

    assert result["results"][0]["mode"] == "real_option_coverage_validation"
    assert replay["underlying_warmup_days"] == 60
    assert replay["entry_bundles"] == 1
    assert replay["signal_coverage_rate_pct"] == 100.0
    assert replay["contract_match_rate_pct"] == 100.0
    assert replay["closed_legs"] == 1
    assert replay["gross_pnl"] == 50.0
    assert replay["underlying_history"]["covered_real_days"] == 1


def test_real_option_coverage_validation_rejects_missing_underlying_dates(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    _write_json(
        tmp_path / "data" / "qqq_0dte" / "real_option_history" / "2026-07-17__QQQ_US__0dte__1m.json",
        {"meta": {"expiry": "2026-07-17"}, "symbols": {"QQQ260717C700000.US": [{"date": "2026-07-17T09:31:00-04:00", "open": 1.0}]}},
    )
    _write_json(
        tmp_path / "data" / "klines" / "QQQ_US__1m__d180.json",
        {"items": [{"date": "2026-07-16T13:30:00+00:00", "open": 700, "high": 701, "low": 699, "close": 700, "volume": 100}]},
    )
    created = create_lab_run({"instance": "0dte", "validation_windows_days": [60], "max_candidates": 1}, root=tmp_path, backtest_runner=_passing_backtest)
    candidate_id = created["run"]["candidates"][0]["candidate_id"]
    result = run_candidate_real_option_replay(created["run"]["run_id"], candidate_id, root=tmp_path, backtest_runner=_passing_backtest)

    assert result["ok"] is False
    assert "不重叠" in result["results"][0]["error"]
    assert result["results"][0]["underlying_history"]["covered_real_days"] == 0


def test_1dte_real_option_replay_maps_signal_day_to_next_expiry_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_lab_root(tmp_path)
    created = create_lab_run(
        {"instance": "1dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )
    candidate_id = created["run"]["candidates"][0]["candidate_id"]
    option_symbol = "QQQ260720C700000.US"
    option_history = {
        "2026-07-20": {
            option_symbol: [
                {"date": "2026-07-17T09:31:00-04:00", "open": 1.0},
                {"date": "2026-07-17T09:33:00-04:00", "open": 1.5},
            ]
        }
    }
    monkeypatch.setattr(
        lab_service,
        "_real_option_history",
        lambda _root, *, expiry_offset_days=0: (option_history if expiry_offset_days == 1 else {}, {"2026-07-20"} if expiry_offset_days == 1 else set()),
    )
    monkeypatch.setattr(
        lab_service,
        "_underlying_kline_coverage",
        lambda *_args, **_kwargs: ({"date_range": ["2026-07-17", "2026-07-17"]}, {"2026-07-17"}),
    )

    def replay_backtest(_body: dict) -> dict:
        return {
            "trades": [
                {"event": "open", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:30:00-04:00"},
                {"event": "close", "side": "long_call", "strike": 700, "contracts": 1, "bar_time_et": "2026-07-17T09:32:00-04:00", "reason": "time_exit"},
            ]
        }

    result = run_candidate_real_option_replay(
        created["run"]["run_id"], candidate_id, root=tmp_path, backtest_runner=replay_backtest
    )
    replay = result["results"][0]["replay"]

    assert result["ok"] is True
    assert replay["expiry_offset_days"] == 1
    assert replay["closed_legs"] == 1
    assert replay["contract_match_rate_pct"] == 100.0
    assert replay["gross_pnl"] == 50.0
    assert replay["underlying_history"]["covered_real_days"] == 1


def test_1dte_missing_underlying_coverage_compares_signal_days_not_expiry_days(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lab_root(tmp_path)
    created = create_lab_run(
        {"instance": "1dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )
    candidate_id = created["run"]["candidates"][0]["candidate_id"]
    option_days = {"2026-07-20", "2026-07-21"}
    monkeypatch.setattr(lab_service, "_real_option_history", lambda *_args, **_kwargs: ({}, option_days))
    monkeypatch.setattr(
        lab_service,
        "_underlying_kline_coverage",
        lambda *_args, **_kwargs: ({"date_range": ["2026-07-17", "2026-07-17"]}, {"2026-07-17"}),
    )

    result = run_candidate_real_option_replay(
        created["run"]["run_id"], candidate_id, root=tmp_path, backtest_runner=_passing_backtest
    )
    row = result["results"][0]

    assert result["ok"] is False
    assert row["error"] == "标的 QQQ 1 分钟 K 线未完整覆盖真实期权交易日"
    assert row["expiry_offset_days"] == 1
    assert row["option_history"]["signal_date_range"] == ["2026-07-17", "2026-07-20"]
    assert row["underlying_history"]["covered_real_days"] == 1
    assert row["underlying_history"]["missing_real_days"] == ["2026-07-20"]


def test_1dte_read_only_shadow_trial_records_replay_without_touching_worker_or_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lab_root(tmp_path)
    created = create_lab_run(
        {"instance": "1dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )
    candidate_id = created["run"]["candidates"][0]["candidate_id"]
    calls: list[bool] = []

    def read_only_replay(*_args, **kwargs) -> dict:
        calls.append(bool(kwargs.get("dual_real")))
        return {"ok": False, "results": [{"error": "test data is not ready"}]}

    monkeypatch.setattr(lab_service, "run_candidate_real_option_replay", read_only_replay)
    result = lab_service.run_candidate_shadow_trial(
        created["run"]["run_id"], candidate_id, root=tmp_path
    )
    trial = result["trial"]

    assert calls == [True]
    assert trial["instance"] == "1dte"
    assert trial["mode"] == "read_only_dual_real_replay"
    assert trial["worker_touched"] is False
    assert trial["orders_sent"] is False
    stored = json.loads(lab_service._shadow_trials_path(tmp_path).read_text(encoding="utf-8"))
    assert stored["items"][-1]["trial_id"] == trial["trial_id"]


def test_1dte_lab_status_exposes_real_replay_and_safe_matrix_gate(tmp_path: Path) -> None:
    status = lab_status(root=tmp_path, instance="1dte")
    capabilities = status["capabilities"]

    assert "1dte" in capabilities["real_option_replay"]["supported_instances"]
    assert "1dte" in capabilities["shadow_trial"]["supported_instances"]
    assert capabilities["parameter_matrix"]["supported_instances"] == ["0dte"]
    assert capabilities["parameter_matrix"]["1dte_block_reason"] == "matrix_option_pricer_is_same_day_expiry_only"
    assert capabilities["auto_tune"]["supported_instances"] == ["0dte"]
    assert capabilities["candidate_validation"]["1dte_mode"] == "real_option_walk_forward_only"
    assert capabilities["candidate_validation"]["1dte_synthetic_validation"] is False


def test_1dte_candidate_validation_fails_closed_without_real_option_quotes(tmp_path: Path) -> None:
    _seed_lab_root(tmp_path)
    candidate = {
        "candidate_id": "candidate-1dte",
        "strategy_config": {"symbol": "QQQ.US", "strategy_variant": "reaction_zone"},
    }

    default_validation = validate_candidate(
        candidate,
        instance="1dte",
        windows_days=[60],
        kline="1m",
        use_server_kline_cache=True,
        rth_only=True,
        root=tmp_path,
    )
    synthetic_validation = validate_candidate(
        candidate,
        instance="1dte",
        windows_days=[60],
        kline="1m",
        use_server_kline_cache=True,
        rth_only=True,
        root=tmp_path,
        validation_mode="synthetic_proxy",
    )
    real_validation = validate_candidate(
        candidate,
        instance="1dte",
        windows_days=[60],
        kline="1m",
        use_server_kline_cache=True,
        rth_only=True,
        root=tmp_path,
        validation_mode="real_option_walk_forward",
    )
    run = create_lab_run(
        {"instance": "1dte", "validation_windows_days": [60], "max_candidates": 1},
        root=tmp_path,
        backtest_runner=_passing_backtest,
    )["run"]
    run_validation = run["candidates"][0]["validation"]

    assert default_validation["mode"] == "real_option_walk_forward"
    assert "real_option_history_not_found" in default_validation["blockers"]
    assert synthetic_validation["passed"] is False
    assert synthetic_validation["mode"] == "real_option_required_for_1dte"
    assert synthetic_validation["blockers"] == ["1dte_synthetic_pricing_not_supported"]
    assert real_validation["mode"] == "real_option_walk_forward"
    assert "real_option_history_not_found" in real_validation["blockers"]
    assert run["request"]["validation_mode"] == "real_option_walk_forward"
    assert run_validation["mode"] == "real_option_walk_forward"
    assert run_validation["passed"] is False
    assert "real_option_history_not_found" in run_validation["blockers"]


def test_stock_options_swing_approx_backtest_supports_debit_spread(tmp_path: Path) -> None:
    _seed_daily_kline_cache(tmp_path)
    candidate = {
        "candidate_id": "spread",
        "strategy_config_patch": {
            "strategy": {
                "strategy_variant": "swing_trend_call",
                "mode": "call_debit_spread",
                "min_trend_score": 3,
                "target_dte": 75,
                "fallback_otm_pct": 0.02,
                "spread_width_pct": 0.05,
                "max_spread_debit": 800,
                "max_spread_debit_to_width_pct": 0.8,
                "spread_min_hold_days_before_stop": 3,
                "take_profit_pct": 0.4,
                "stop_loss_pct": 0.35,
                "dte_exit_days": 21,
            },
            "risk": {"max_premium_per_order": 1000},
        },
    }
    result = validate_candidate(
        candidate,
        instance="stock_options_swing",
        windows_days=[60],
        kline="1d",
        use_server_kline_cache=True,
        rth_only=True,
        root=tmp_path,
        data_quality={
            "current_config": {
                "symbol": "QQQ.US",
                "stock_pool": ["QQQ.US"],
                "strategy": {"strategy_variant": "swing_trend_call"},
                "risk": {"max_premium_per_order": 1000},
            }
        },
    )
    assert result["instance"] == "stock_options_swing"
    assert result["rows"][0]["metrics"]["model"] == "daily_trend_signal_black_scholes_proxy_with_spread_slippage"
    assert result["rows"][0]["metrics"]["historical_underlying_data"] == "real_daily_kline_cache"
    assert result["rows"][0]["metrics"]["option_price_history"] == "not_available_proxy_pricing"
    assert result["summary"]["historical_validation"]["underlying_history"] == "real_daily_kline_cache"
    assert result["summary"]["historical_validation"]["option_price_history"] == "not_available"
    assert result["gate"]["validation_confidence"] in {"low", "medium", "medium_high"}
    assert result["gate"]["not_real_option_history"] is True
    assert result["rows"][0]["metrics"]["trade_details"]
    first_trade = result["rows"][0]["metrics"]["trade_details"][0]
    assert first_trade["structure"] == "call_debit_spread"
    assert first_trade["debit_to_width_pct"] is not None
    assert first_trade["min_stop_hold_days"] == 3
    assert first_trade["spread_entry_mid"] is not None


def test_stock_options_swing_debit_spread_blocks_expensive_net_debit(tmp_path: Path) -> None:
    _seed_daily_kline_cache(tmp_path)
    candidate = {
        "candidate_id": "spread_too_expensive",
        "strategy_config_patch": {
            "strategy": {
                "strategy_variant": "swing_trend_call",
                "mode": "call_debit_spread",
                "min_trend_score": 3,
                "target_dte": 75,
                "fallback_otm_pct": 0.02,
                "spread_width_pct": 0.02,
                "max_spread_debit": 1000,
                "max_spread_debit_to_width_pct": 0.01,
                "take_profit_pct": 0.4,
                "stop_loss_pct": 0.35,
                "dte_exit_days": 21,
            },
            "risk": {"max_premium_per_order": 1000},
        },
    }
    result = validate_candidate(
        candidate,
        instance="stock_options_swing",
        windows_days=[60],
        kline="1d",
        use_server_kline_cache=True,
        rth_only=True,
        root=tmp_path,
        data_quality={
            "current_config": {
                "symbol": "QQQ.US",
                "stock_pool": ["QQQ.US"],
                "strategy": {"strategy_variant": "swing_trend_call"},
                "risk": {"max_premium_per_order": 1000},
            }
        },
    )
    metrics = result["rows"][0]["metrics"]
    assert metrics["closed_trades"] == 0
    assert metrics["primary_no_trade_reason"] == "spread_debit_too_high_vs_width"
    assert metrics["symbols_no_trade"][0]["last_budget_block"]["reason"] == "spread_debit_too_high_vs_width"


def test_matrix_research_uses_checkpoint_cache_and_two_stages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, int]] = []

    def fake_load(payload: dict, days: int) -> tuple[list[object], int, int]:
        return [object()] * days, days, 0

    def fake_run(
        bars: list[object],
        payload: dict,
        *,
        combinations: list[dict] | None = None,
        progress_callback=None,
    ) -> list[dict]:
        rows: list[dict] = []
        combos = combinations or [
            {"stop": stop, "take": take}
            for stop in payload["grid"]["stop"]
            for take in payload["grid"]["take"]
        ]
        calls.append((len(bars), len(combos)))
        for index, params in enumerate(combos, start=1):
            if progress_callback:
                progress_callback(index, len(combos))
            score = float(params["stop"] * 10 + params["take"])
            rows.append(
                {
                    "grid_params": dict(params),
                    "strategy_config": {"strategy_variant": "gamma_pro", **params},
                    "realized_pnl": score,
                    "win_rate_pct": 50 + score,
                    "closed_trades": 12,
                }
            )
        return rows

    monkeypatch.setattr(lab_service, "_matrix_load_bars", fake_load)
    monkeypatch.setattr(lab_service, "_matrix_run_rows", fake_run)
    body = {
        "instance": "0dte",
        "symbol": "QQQ.US",
        "screen_days": 60,
        "full_days": 180,
        "strategy_config": {"strategy_variant": "gamma_pro", "symbol": "QQQ.US"},
        "grid": {"stop": [1, 2], "take": [3, 4]},
        "top_k": 2,
    }

    first = lab_service.run_matrix_research(body, root=tmp_path, owner_id="local")

    assert first["screening_combinations"] == 4
    assert first["full_combinations"] == 2
    assert calls == [(60, 4), (180, 2)]
    assert first["top"][0]["grid_params"] == {"stop": 2, "take": 4}

    second = lab_service.run_matrix_research(body, root=tmp_path, owner_id="local")

    assert second["cache_hit"] is True
    assert calls == [(60, 4), (180, 2)]
    snapshots = lab_service.list_matrix_snapshots(root=tmp_path, owner_id="local")
    assert snapshots["returned"] == 2
    assert snapshots["items"][0]["cache_hit"] is True
    assert snapshots["items"][0]["request"]["grid"] == body["grid"]
    assert snapshots["items"][0]["result"]["top"][0]["grid_params"] == {"stop": 2, "take": 4}


def test_matrix_snapshot_context_does_not_break_cache_reuse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_load(payload: dict, days: int) -> tuple[list[object], int, int]:
        return [object()] * days, days, 0

    def fake_run(bars: list[object], payload: dict, *, combinations=None, progress_callback=None) -> list[dict]:
        calls.append(len(bars))
        return [{
            "grid_params": {"stop": 25},
            "strategy_config": {"strategy_variant": "gamma_pro", "stop": 25},
            "realized_pnl": 10.0,
            "win_rate_pct": 60.0,
            "closed_trades": 12,
        }]

    monkeypatch.setattr(lab_service, "_matrix_load_bars", fake_load)
    monkeypatch.setattr(lab_service, "_matrix_run_rows", fake_run)
    body = {
        "instance": "0dte",
        "symbol": "QQQ.US",
        "screen_days": 60,
        "full_days": 120,
        "strategy_config": {"strategy_variant": "gamma_pro", "symbol": "QQQ.US"},
        "grid": {"stop": [25]},
        "snapshot_context": {
            "source_run_id": "run_alpha",
            "source_candidate_id": "candidate_alpha",
            "source_candidate_title": "Gamma Pro alpha",
            "preset_id": "gamma-pro-core",
            "sort_mode": "win_rate",
            "min_closed_trades": 12,
            "validation_windows_days": [60, 120],
        },
    }

    first = lab_service.run_matrix_research(body, root=tmp_path, owner_id="local")
    second = lab_service.run_matrix_research({**body, "snapshot_context": {"source_run_id": "run_beta"}}, root=tmp_path, owner_id="local")

    assert first["snapshot_id"]
    assert second["cache_hit"] is True
    assert calls == [60, 120]
    snapshots = lab_service.list_matrix_snapshots(root=tmp_path, owner_id="local")
    assert snapshots["returned"] == 2
    assert snapshots["items"][1]["source"]["candidate_id"] == "candidate_alpha"
    assert snapshots["items"][0]["source"]["run_id"] == "run_beta"


def test_matrix_research_accepts_manual_grid_and_enforces_limits() -> None:
    body = {
        "instance": "0dte",
        "symbol": "QQQ.US",
        "strategy_config": {"strategy_variant": "gamma_pro", "symbol": "QQQ.US"},
        "grid": {
            "gamma_pro_hard_stop_loss_pct_ui": [20, 25, 25, 30],
            "gamma_pro_take_profit_return_ui": [40, 55],
            "gamma_pro_breakout_confirm_bars": [1, 2],
        },
    }

    normalized = lab_service._normalize_matrix_request(body)

    assert normalized["grid"] == {
        "gamma_pro_hard_stop_loss_pct_ui": [20, 25, 30],
        "gamma_pro_take_profit_return_ui": [40, 55],
        "gamma_pro_breakout_confirm_bars": [1, 2],
    }

    fixed_parameters = {f"fixed_{index}": [True] for index in range(12)}
    fixed_parameters.update({"a": [1, 2], "b": [1, 2], "c": [1, 2], "d": [1, 2]})
    assert len(lab_service._normalize_matrix_request({**body, "grid": fixed_parameters})["grid"]) == 16

    with pytest.raises(lab_service.AgentStrategyLabError, match="matrix_max_axes_exceeded"):
        lab_service._normalize_matrix_request({**body, "grid": {"a": [1, 2], "b": [1, 2], "c": [1, 2], "d": [1, 2], "e": [1, 2]}})

    with pytest.raises(lab_service.AgentStrategyLabError, match="matrix_max_fields_exceeded"):
        lab_service._normalize_matrix_request({**body, "grid": {f"fixed_{index}": [1] for index in range(17)}})

    with pytest.raises(lab_service.AgentStrategyLabError, match="matrix_max_combinations_exceeded"):
        lab_service._normalize_matrix_request({**body, "grid": {"a": list(range(10)), "b": list(range(10)), "c": [1, 2]}})
