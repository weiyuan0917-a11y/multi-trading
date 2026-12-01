"""qqq_0dte_live_worker：开仓回包解析与重启恢复回归测试。"""
from __future__ import annotations

import copy
import json
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path

from api import qqq_0dte_live_worker as worker
from api.services.qqq_0dte_opportunity_events import make_market_snapshot_id
from api.qqq_0dte_live_worker import (
    _fetch_bars_fallback,
    _fetch_bars_public_fallback,
    _append_execution_ledger_from_detail,
    _append_decision_tail,
    _current_session_rth_close_from_bars,
    _entry_fill_prices_from_detail,
    _is_force_close_reason,
    _merge_quote_fallback_if_needed,
    _merge_public_quote_if_needed,
    _load_execution_ledger_rows,
    _overlay_quote_last_from_latest_bar_if_needed,
    _place_order,
    _prev_session_daily_close_fallback,
    _prev_session_close_from_bars,
    _prev_session_rth_close_from_bars,
    _quote_with_prev_close_fallback,
    _rollback_unsubmitted_entry_signal,
    _restore_open_state_from_snapshot,
    _restore_open_state_from_broker,
    _runtime_realtime_quote_fields,
    _sync_session_after_manual_close,
    _sync_open_state_snapshot,
    _strangle_exit_fill_prices_from_detail,
    _shadow_tail_path,
)
from mcp_server.backtest_engine import Bar


def test_shadow_tail_path_matches_registry_instance_naming(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tmp_path / "decision_tail.jsonl"))
    assert _shadow_tail_path().endswith("shadow_observation_tail.jsonl")
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))
    assert _shadow_tail_path().endswith("live_shadow_observation_tail.jsonl")


def test_active_strategy_has_passive_shadow_without_lab_candidate() -> None:
    raw = {"strategy_config": {"strategy_variant": "gamma_pro"}}
    spec = worker._shadow_spec(raw)
    assert spec["mode"] == "baseline_active_strategy"
    assert spec["candidate_id"] is None
    assert spec["strategy_config"] == raw["strategy_config"]
    assert spec["orders_sent"] is False
    assert worker._shadow_spec({**raw, "shadow_baseline_enabled": False}) == {}
    assert worker._shadow_spec({**raw, "shadow_candidate": {"enabled": False}}) == {}


def test_validated_candidate_shadow_still_takes_precedence() -> None:
    raw = {
        "strategy_config": {"strategy_variant": "gamma_pro"},
        "shadow_candidate": {
            "enabled": True,
            "candidate_id": "candidate-1",
            "strategy_config": {"strategy_variant": "reaction_zone"},
        },
    }
    spec = worker._shadow_spec(raw)
    assert spec["mode"] == "candidate"
    assert spec["candidate_id"] == "candidate-1"
    assert spec["strategy_config"]["strategy_variant"] == "reaction_zone"


def test_shadow_archive_and_tail_persist_identical_event_identity(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tmp_path / "decision_tail.jsonl"))
    monkeypatch.setattr(worker, "_SHADOW_EVENT_COUNT", 0)
    monkeypatch.setattr(worker, "_SHADOW_LAST_EVENT", None)
    monkeypatch.setattr(worker, "_SHADOW_OPEN_OPPORTUNITY_ID", "opp-parent")
    monkeypatch.setattr(worker, "_SHADOW_METRICS", {"entry_signals": 0, "exit_signals": 0})
    worker._append_shadow_observation(
        raw={"strategy_config": {"strategy_variant": "gamma_pro"}}, symbol="QQQ.US",
        session_date="2026-10-01", bar_dt=datetime(2026, 10, 1, 14, tzinfo=timezone.utc),
        cfg=Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC"),
        result=BarProcessResult(close_position=True, close_reason="time_exit"),
    )
    tail = json.loads(Path(worker._shadow_tail_path()).read_text(encoding="utf-8").splitlines()[0])
    archive_path = Path(worker._opportunity_event_archive_dir()) / "2026-10-01.jsonl"
    archived = json.loads(archive_path.read_text(encoding="utf-8").splitlines()[0])
    assert tail["event_id"] == archived["event_id"]
    assert tail["parent_opportunity_id"] == "opp-parent"
    assert tail["orders_sent"] is False


def test_internal_longport_auth_includes_owner_and_api_key(monkeypatch) -> None:
    req = urllib.request.Request("http://127.0.0.1:8010/internal/longport/history-bars?symbol=QQQ.US")
    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "local")
    monkeypatch.setattr(worker, "_API_KEY", "owner-key")
    monkeypatch.setattr(worker, "_API_BEARER_TOKEN", "")

    worker._api_apply_options_auth(req, "/internal/longport/history-bars?symbol=QQQ.US")

    assert req.headers.get("X-mt-local-owner") == "local"
    assert req.headers.get("X-api-key") == "owner-key"


def test_account_api_error_is_classified_for_runtime_diagnostics() -> None:
    assert worker._classify_account_api_error("http_401:unauthorized") == "auth_rejected"
    assert worker._classify_account_api_error("http_429:rate_limit") == "rate_limited"
    assert worker._classify_account_api_error("TimeoutError: timed out") == "transport_error"
    assert worker._classify_account_api_error("") == "account_unavailable"


def test_live_worker_startup_preflight_fails_closed_without_context_or_auth(monkeypatch) -> None:
    monkeypatch.setattr(worker, "_API_KEY", "")
    monkeypatch.setattr(worker, "_API_BEARER_TOKEN", "")
    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "local")
    monkeypatch.setattr(worker, "_API_ACCOUNT_ID", "acct-1")
    monkeypatch.setattr(worker, "_API_BROKER_PROVIDER", "longbridge")
    result = worker._live_worker_startup_preflight(
        {"owner_id": "local", "account_id": "acct-1", "broker_provider": "longbridge"},
        dry_run=False,
    )
    assert result["ok"] is False
    assert result["error"] == "worker_auth_not_configured"

    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "")
    monkeypatch.setattr(worker, "_API_ACCOUNT_ID", "")
    monkeypatch.setattr(worker, "_API_BROKER_PROVIDER", "")
    missing = worker._live_worker_startup_preflight({}, dry_run=False)
    assert missing["error"] == "worker_account_context_missing"


def test_prime_bars_warms_indicators_without_creating_trade_state() -> None:
    cfg = Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC")
    session = Qqq0dteLiveSession(cfg)
    bars = [
        Bar(datetime(2026, 9, 11, 13, 30, tzinfo=timezone.utc), 100, 101, 99, 100.5, 1000),
        Bar(datetime(2026, 9, 11, 13, 31, tzinfo=timezone.utc), 100.5, 102, 100, 101.5, 1200),
    ]

    session.prime_bars(bars)

    assert list(session.bars_snapshot()) == bars
    assert session.open_position() is None
    assert session.trades_today_count(date(2026, 9, 11)) == 0


def test_history_bars_401_detail_is_preserved(monkeypatch) -> None:
    path = "/internal/longport/history-bars?symbol=QQQ.US&days=1&kline=1m"

    def reject(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:8010" + path,
            401,
            "Unauthorized",
            {},
            __import__("io").BytesIO(b'{"detail":"device_session_required"}'),
        )

    monkeypatch.setattr(worker.urllib.request, "urlopen", reject)
    monkeypatch.setattr(worker, "_API_GET_LAST_ERROR", {})

    assert worker._api_get_json(path) is None
    assert worker._api_last_get_error(path) == "http_401:device_session_required"
    assert worker._bars_fetch_error_code(worker._api_last_get_error(path)) == "http_401_device_session_required"


def test_1m_fallback_does_not_use_public_kline(monkeypatch) -> None:
    monkeypatch.setattr(worker, "_fetch_bars_cloud_fallback", lambda *_args, **_kwargs: None)
    called = {"public": False}

    def public(*_args, **_kwargs):
        called["public"] = True
        return ([Bar(datetime(2026, 6, 11, 13, 30), 1, 1, 1, 1, 1)], "public_daily")

    monkeypatch.setattr(worker, "_fetch_bars_public_fallback", public)

    assert worker._fetch_bars_fallback("QQQ.US", 3, "1m") is None
    assert called["public"] is False
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.controller import BarProcessResult
from mcp_server.strategy_qqq_0dte.runner_live import Qqq0dteLiveSession
from mcp_server.strategy_qqq_0dte.state import OpenPosition, TradeIntent, TradeIntentKind


def test_runtime_fields_expose_option_flow_signal_filter_shadow() -> None:
    shadow = {
        "mode": "shadow",
        "verdict": "conflict",
        "would_block": True,
        "applied": False,
        "fail_open": True,
    }
    result = BarProcessResult(entry_snapshot={"option_flow_signal_filter_shadow": shadow})

    fields = worker._multi_strategy_score_runtime_fields(result)

    assert fields["option_flow_signal_filter_shadow"] == shadow
    assert fields["option_flow_signal_filter_updated_at"]


def test_decision_log_persists_daily_archive_even_when_tail_is_trimmed(monkeypatch, tmp_path: Path) -> None:
    tail_path = tmp_path / "live_worker_decision_tail.jsonl"
    archive_dir = tmp_path / "decision_archive"
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tail_path))
    monkeypatch.setattr(worker, "DECISION_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setattr(worker, "DECISION_TAIL_MAX_BYTES", 1024)
    monkeypatch.setattr(worker, "DECISION_TAIL_KEEP_BYTES", 512)
    monkeypatch.setattr(worker, "_DECISION_ARCHIVE_CLEANUP_DATE", "")

    cfg = Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC")
    bar_dt = datetime(2026, 9, 4, 19, 30, tzinfo=timezone.utc)
    padding = "x" * 1800
    for message in ("opening_scan", "entry_blocked"):
        _append_decision_tail(
            symbol="QQQ.US",
            session_date="2026-09-04",
            bar_dt=bar_dt,
            cfg=cfg,
            logs=[{"message": message, "extra": {"padding": padding}}],
            action={"action": message, "ok": False},
        )

    archive_path = archive_dir / "2026-09-04.jsonl"
    rows = [json.loads(line) for line in archive_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [row["logs"][0]["message"] for row in rows] == ["opening_scan", "entry_blocked"]
    assert len({row["decision_id"] for row in rows}) == 2
    assert all(row["decision_log_rev"] == worker.LIVE_WORKER_DECISION_TAIL_REV for row in rows)
    assert tail_path.exists()


def test_post_close_scan_failure_is_deduped_as_worker_lifecycle(monkeypatch, tmp_path: Path) -> None:
    tail_path = tmp_path / "live_worker_decision_tail.jsonl"
    archive_dir = tmp_path / "decision_archive"
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tail_path))
    monkeypatch.setattr(worker, "DECISION_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "alice")
    monkeypatch.setattr(worker, "_API_ACCOUNT_ID", "paper-a")
    monkeypatch.setattr(worker, "_API_BROKER_PROVIDER", "longbridge")

    cfg = Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC")
    bar_dt = datetime(2026, 9, 4, 19, 30, tzinfo=timezone.utc)
    failed_scan = {
        "action": "force_close_unrecovered_scan_failed",
        "ok": False,
        "detail": {"reason": "positions_api_unavailable"},
        "active_order_cancel_scan": {"active_orders": 0},
    }

    first = worker._append_force_close_scan_decision_tail(
        symbol="QQQ.US",
        session_date="2026-09-04",
        bar_dt=bar_dt,
        cfg=cfg,
        force_scan=failed_scan,
    )
    second = worker._append_force_close_scan_decision_tail(
        symbol="QQQ.US",
        session_date="2026-09-04",
        bar_dt=bar_dt,
        cfg=cfg,
        force_scan=failed_scan,
    )

    rows = [
        json.loads(line)
        for line in (archive_dir / "2026-09-04.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert first == second
    assert len(rows) == 1
    assert rows[0]["event_type"] == "worker_lifecycle"
    assert rows[0]["event_stage"] == "lifecycle"
    assert "opportunity_id" not in rows[0]
    assert rows[0]["safety_event"] == "post_close_force_close_scan"
    assert rows[0]["safety_event_key"] == "post_close_force_close_scan_failed:positions_api_unavailable"
    assert rows[0]["action"] == first


def test_strategy_slot_event_and_decision_outcome_share_opportunity_id(monkeypatch, tmp_path: Path) -> None:
    tail_path = tmp_path / "live_worker_decision_tail.jsonl"
    archive_dir = tmp_path / "decision_archive"
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tail_path))
    monkeypatch.setattr(worker, "DECISION_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setattr(worker, "_API_LOCAL_OWNER", "alice")
    monkeypatch.setattr(worker, "_API_ACCOUNT_ID", "paper-a")
    monkeypatch.setattr(worker, "_API_BROKER_PROVIDER", "longbridge")

    cfg = Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC", strategy_variant="gamma_pro")
    bar_dt = datetime(2026, 9, 4, 19, 30, tzinfo=timezone.utc)
    result = BarProcessResult(
        entry_snapshot={"strategy_variant": "gamma_pro", "breakout_confirmed": True},
        logs=[{"message": "no_entry_signal", "extra": {"breakout_confirmed": True}}],
    )

    ids = worker._append_strategy_slot_evaluation(
        raw={"owner_id": "alice", "account_id": "paper-a", "broker_provider": "longbridge"},
        symbol="QQQ.US",
        session_date="2026-09-04",
        bar_dt=bar_dt,
        cfg=cfg,
        result=result,
        position_before=None,
        trade_allowed=True,
        entry_allowed=True,
    )
    _append_decision_tail(
        symbol="QQQ.US",
        session_date="2026-09-04",
        bar_dt=bar_dt,
        cfg=cfg,
        logs=[{"message": "no_entry_signal", "extra": {"breakout_confirmed": True}}],
        action={"action": "no_trade", "strategy_variant": "gamma_pro"},
    )

    event_path = tmp_path / "opportunity_events" / "2026-09-04.jsonl"
    event = json.loads(event_path.read_text(encoding="utf-8").strip())
    outcome = json.loads((archive_dir / "2026-09-04.jsonl").read_text(encoding="utf-8").strip())
    assert event["event_type"] == "strategy_decision"
    assert event["event_stage"] == "evaluated"
    assert event["entry_conditions"] == {"strategy_variant": "gamma_pro", "breakout_confirmed": True}
    assert event["strategy_parameters"]["strategy_variant"] == "gamma_pro"
    assert event["rejection_reasons"] == ["no_entry_signal"]
    assert event["opportunity_id"] == ids["opportunity_id"] == outcome["opportunity_id"]
    expected_snapshot_id = make_market_snapshot_id(
        session_date="2026-09-04",
        symbol="QQQ.US",
        # Bar dates are minute opens, so the completed-bar observation is the
        # following minute boundary used by daily research.
        bar_utc="2026-09-04T19:31:00+00:00",
    )
    assert event["market_snapshot_id"] == ids["market_snapshot_id"] == outcome["market_snapshot_id"] == expected_snapshot_id
    assert event["market_snapshot_at_utc"] == "2026-09-04T19:31:00+00:00"
    assert outcome["event_stage"] == "outcome"
    assert outcome["rejection_reasons"] == ["no_entry_signal"]


def test_decision_archive_backfill_is_idempotent(monkeypatch, tmp_path: Path) -> None:
    tail_path = tmp_path / "live_worker_decision_tail.jsonl"
    archive_dir = tmp_path / "decision_archive"
    row = {
        "at": "2026-09-04T19:30:00+00:00",
        "symbol": "QQQ.US",
        "session_date": "2026-09-04",
        "action": {"action": "no_trade"},
        "logs": [{"message": "entry_not_ready"}],
    }
    tail_path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tail_path))
    monkeypatch.setattr(worker, "DECISION_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setattr(worker, "_DECISION_ARCHIVE_CLEANUP_DATE", "")
    cfg = Qqq0dteConfig(symbol="QQQ.US", assume_bars_timezone="UTC")

    worker._backfill_decision_archive_from_tail(cfg)
    worker._DECISION_ARCHIVE_CLEANUP_DATE = ""
    worker._backfill_decision_archive_from_tail(cfg)

    rows = [
        json.loads(line)
        for line in (archive_dir / "2026-09-04.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    assert rows[0]["decision_id"]


def test_decision_archive_prunes_only_expired_date_files(monkeypatch, tmp_path: Path) -> None:
    archive_dir = tmp_path / "decision_archive"
    archive_dir.mkdir()
    (archive_dir / "2026-01-01.jsonl").write_text("{}\n", encoding="utf-8")
    (archive_dir / "2026-09-01.jsonl").write_text("{}\n", encoding="utf-8")
    (archive_dir / "README.jsonl").write_text("keep\n", encoding="utf-8")
    monkeypatch.setattr(worker, "DECISION_ARCHIVE_DIR", str(archive_dir))
    monkeypatch.setattr(worker, "DECISION_ARCHIVE_RETENTION_DAYS", 7)
    monkeypatch.setattr(worker, "_DECISION_ARCHIVE_CLEANUP_DATE", "")

    worker._prune_decision_archives(today=date(2026, 9, 5))

    assert not (archive_dir / "2026-01-01.jsonl").exists()
    assert (archive_dir / "2026-09-01.jsonl").exists()
    assert (archive_dir / "README.jsonl").exists()


def test_auto_kline_time_basis_uses_normalized_sdk_utc() -> None:
    cfg = Qqq0dteConfig.from_dict({"assume_bars_timezone": "Asia/Shanghai"})
    bars = [Bar(date=datetime(2026, 7, 29, 21, 37), open=700.0, high=701.0, low=699.0, close=700.5, volume=1_000)]
    worker._LAST_BARS_TIME_METADATA = {"source": "broker_sdk_fresh", "declared_timezone": "UTC"}

    effective = worker._apply_auto_kline_time_basis(
        cfg,
        raw={"kline_wall_clock_timezone": "auto"},
        bars=bars,
        source="broker_sdk_fresh",
        now_utc=datetime(2026, 7, 29, 21, 38, tzinfo=timezone.utc),
    )

    assert effective.assume_bars_timezone == "UTC"
    assert worker._LAST_KLINE_TIME_BASIS["detection"] == "declared_metadata"
    assert worker._LAST_KLINE_TIME_BASIS["entry_safe"] is True
    assert worker._bar_to_utc_datetime(bars[0].date, effective) == datetime(2026, 7, 29, 21, 37, tzinfo=timezone.utc)


def test_refresh_option_flow_runtime_context_uses_bar_session_date(monkeypatch) -> None:
    captured: dict = {}

    def fake_compute(**kwargs):
        captured.update(kwargs)
        return {"available": True, "reason": "ok", "direction_score": 0.5}

    monkeypatch.setattr(worker, "_WORKER_INSTANCE", "0dte")
    monkeypatch.setattr(worker, "compute_option_flow_metrics", fake_compute)
    cfg = Qqq0dteConfig(
        assume_bars_timezone="UTC",
        option_flow_lookback_minutes=7,
        option_flow_max_age_seconds=90,
        option_flow_min_contracts=6,
    )

    result = worker._refresh_option_flow_runtime_context(
        cfg,
        {},
        symbol="QQQ.US",
        bar_dt=datetime(2026, 7, 29, 14, 35),
    )

    assert result["available"] is True
    assert cfg.option_flow_rt_context == result
    assert captured["expiry"] == "2026-07-29"
    assert captured["as_of"].isoformat() == "2026-07-29T10:35:00-04:00"
    assert captured["lookback_minutes"] == 7
    assert captured["max_age_seconds"] == 90.0
    assert captured["min_contracts"] == 6


def test_refresh_option_flow_runtime_context_supports_1dte_expiry(monkeypatch) -> None:
    captured: dict = {}

    def fake_compute(**kwargs):
        captured.update(kwargs)
        return {"available": True, "reason": "ok", "contracts_used": 8}

    monkeypatch.setattr(worker, "_WORKER_INSTANCE", "1dte")
    monkeypatch.setattr(worker, "_OPTION_EXPIRY_CACHE", {})
    monkeypatch.setattr(worker, "_fetch_option_expiries", lambda _symbol: [date(2026, 7, 29), date(2026, 7, 30)])
    monkeypatch.setattr(worker, "compute_option_flow_metrics", fake_compute)
    monkeypatch.setattr(worker, "quote_data_quality", lambda **_kwargs: {"status": "ready", "total_contracts": 8})
    monkeypatch.setattr(worker, "quote_chain_metrics", lambda **_kwargs: {"chain_contracts": 8})
    cfg = Qqq0dteConfig(
        assume_bars_timezone="UTC",
        option_flow_shadow_enabled=True,
        option_flow_lookback_minutes=5,
    )

    result = worker._refresh_option_flow_runtime_context(
        cfg,
        {"expiry_offset_days": 1},
        symbol="QQQ.US",
        bar_dt=datetime(2026, 7, 29, 14, 35, tzinfo=timezone.utc),
    )

    assert result["available"] is True
    assert captured["expiry"] == "2026-07-30"
    assert captured["as_of"].isoformat() == "2026-07-29T10:35:00-04:00"


def test_full_chain_quality_does_not_block_executable_selected_contract(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "quote_data_quality",
        lambda **_kwargs: {"status": "blocked", "total_contracts": 82, "bid_ask_coverage_pct": 17.1},
    )
    monkeypatch.setattr(worker, "quote_chain_metrics", lambda **_kwargs: {"chain_contracts": 82})
    cfg = Qqq0dteConfig(option_flow_max_age_seconds=180)
    gate = worker._entry_market_data_gate(
        {"entry_data_quality_guard": {"enabled": True, "block_degraded": True, "min_chain_contracts": 4}},
        cfg,
        underlying="QQQ.US",
        expiry="2026-07-29",
        dry_run=False,
        option_symbols=["QQQ260729C00700000.US"],
        candidate_quote_details=[
            {
                "enabled": True,
                "quote": {"bid": 1.0, "ask": 1.1, "full_depth_confirmed": True},
                "blocks": [],
            }
        ],
    )

    assert gate["blocked"] is False
    assert gate["quality"]["status"] == "blocked"
    assert gate["candidate_quality"]["status"] == "ready"
    assert gate["candidate_quality"]["coverage_pct"] == 100.0


def test_selected_contract_quality_still_blocks_bad_resolve_quote(monkeypatch) -> None:
    monkeypatch.setattr(worker, "quote_data_quality", lambda **_kwargs: {"status": "ready", "total_contracts": 82})
    monkeypatch.setattr(worker, "quote_chain_metrics", lambda **_kwargs: {"chain_contracts": 82})
    cfg = Qqq0dteConfig(option_flow_max_age_seconds=180)
    gate = worker._entry_market_data_gate(
        {"entry_data_quality_guard": {"enabled": True, "block_degraded": True, "min_chain_contracts": 4}},
        cfg,
        underlying="QQQ.US",
        expiry="2026-07-29",
        dry_run=False,
        option_symbols=["QQQ260729C00700000.US"],
        candidate_quote_details=[
            {
                "enabled": True,
                "quote": {"bid": None, "ask": None},
                "blocks": ["ask_unavailable"],
            }
        ],
    )

    assert gate["blocked"] is True
    assert "QQQ260729C00700000.US:ask_unavailable" in gate["blocks"]
    assert gate["candidate_quality"]["status"] == "blocked"


def test_live_entry_defers_resolve_depth_to_final_submit_guard(monkeypatch) -> None:
    monkeypatch.setattr(worker, "quote_data_quality", lambda **_kwargs: {"status": "ready", "total_contracts": 82})
    monkeypatch.setattr(worker, "quote_chain_metrics", lambda **_kwargs: {"chain_contracts": 82})
    cfg = Qqq0dteConfig(option_flow_max_age_seconds=180)
    detail = worker._candidate_quote_detail_from_resolve(
        {
            "entry_depth_required": True,
            "entry_depth": {"complete": False, "bid": None, "ask": None},
        },
        {"enabled": True, "blocks": ["fresh_depth_bid_ask_unavailable"]},
        defer_until_submit=True,
    )

    gate = worker._entry_market_data_gate(
        {"entry_data_quality_guard": {"enabled": True, "min_chain_contracts": 4}},
        cfg,
        underlying="QQQ.US",
        expiry="2026-07-29",
        dry_run=False,
        option_symbols=["QQQ260729C00700000.US"],
        candidate_quote_details=[detail],
    )

    assert gate["blocked"] is False
    assert gate["candidate_quality"]["status"] == "deferred"
    assert gate["candidate_quality"]["deferred_contract_count"] == 1


def test_positions_checked_retries_one_transient_failure(monkeypatch) -> None:
    responses = [None, {"positions": [{"symbol": "QQQ260729C700000.US", "quantity": 1}]}]
    sleeps: list[float] = []
    monkeypatch.setattr(worker, "_api_get_json", lambda *_args, **_kwargs: responses.pop(0))
    monkeypatch.setattr(worker.time, "sleep", lambda seconds: sleeps.append(seconds))

    positions, error = worker._api_get_option_positions_checked({"account_id": "paper"})

    assert error is None
    assert positions and positions[0]["quantity"] == 1
    assert sleeps == [0.25]


def test_nested_broker_fill_metadata_is_preserved(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(worker, "DECISION_TAIL_FILE", str(tmp_path / "decision_tail.jsonl"))
    worker._append_execution_ledger_from_detail(
        {
            "order": {
                "mode": "single_leg",
                "order": {
                    "order_id": "nested-order",
                    "symbol": "QQQ260729C700000.US",
                    "side": "buy",
                    "contracts": 1,
                    "price": 1.25,
                    "raw": {
                        "fill_id": "broker-fill-1",
                        "filled_at": "2026-07-29T14:30:01+00:00",
                        "fee_amount": 0.65,
                        "fee_currency": "USD",
                    },
                },
            }
        },
        metadata={"opportunity_id": "opp_nested"},
    )
    rows = [json.loads(line) for line in (tmp_path / "execution_ledger.jsonl").read_text(encoding="utf-8").splitlines()]

    assert rows[0]["fill_id"] == "broker-fill-1"
    assert rows[0]["filled_at_source"] == "broker"
    assert rows[0]["fee_amount"] == 0.65
    assert rows[0]["opportunity_id"] == "opp_nested"


def test_entry_fill_prices_prefer_reconciled_broker_average() -> None:
    detail = {
        "order": {
            "mode": "multi_leg",
            "result": {
                "legs_submitted": [
                    {"symbol": "QQQ260619C00700000.US", "side": "buy", "price": 1.5},
                ]
            },
            "reconciled_ledger_rows": [
                {"symbol": "QQQ260619C00700000.US", "side": "buy", "price": 1.2},
            ],
        },
        "resolved": [{"symbol": "QQQ260619C00700000.US", "right": "call"}],
    }

    assert _entry_fill_prices_from_detail(detail) == {"call": 1.2}


def test_0dte_expiry_is_strictly_today_even_when_future_expiries_exist(monkeypatch) -> None:
    cfg = Qqq0dteConfig.from_dict({"symbol": "QQQ.US"})
    expected = worker.ny_date(datetime.now(timezone.utc), cfg.assume_bars_timezone).isoformat()
    monkeypatch.setattr(worker, "_WORKER_INSTANCE", "0dte")
    monkeypatch.setattr(worker, "_fetch_option_expiries", lambda _symbol: [date(2099, 1, 1)])

    expiry = worker._expiry_for_resolve({"expiry_offset_days": 0}, cfg, underlying="QQQ.US")

    assert expiry == expected


def test_0dte_entry_expiry_guard_blocks_explicit_non_today_override(monkeypatch) -> None:
    cfg = Qqq0dteConfig.from_dict({"symbol": "QQQ.US"})
    monkeypatch.setattr(worker, "_WORKER_INSTANCE", "0dte")

    detail = worker._strict_0dte_entry_expiry_guard("2099-01-01", cfg)

    assert detail is not None
    assert detail["error"] == "strict_0dte_expiry_mismatch"


def test_auto_kline_time_basis_keeps_declared_beijing_wall_clock() -> None:
    cfg = Qqq0dteConfig.from_dict({"assume_bars_timezone": "UTC"})
    bars = [Bar(date=datetime(2026, 7, 30, 5, 37), open=700.0, high=701.0, low=699.0, close=700.5, volume=1_000)]
    worker._LAST_BARS_TIME_METADATA = {"source": "legacy_gateway", "declared_timezone": "Asia/Shanghai"}

    effective = worker._apply_auto_kline_time_basis(
        cfg,
        raw={"kline_wall_clock_timezone": "auto"},
        bars=bars,
        source="legacy_gateway",
        now_utc=datetime(2026, 7, 29, 21, 38, tzinfo=timezone.utc),
    )

    assert effective.assume_bars_timezone == "Asia/Shanghai"
    assert worker._LAST_KLINE_TIME_BASIS["detection"] == "declared_metadata"
    assert worker._LAST_KLINE_TIME_BASIS["latest_bar_utc"] == "2026-07-29T21:37:00+00:00"


def test_auto_kline_time_basis_blocks_live_entries_when_source_is_old_and_unknown() -> None:
    cfg = Qqq0dteConfig.from_dict({"assume_bars_timezone": "UTC"})
    bars = [Bar(date=datetime(2026, 7, 1, 13, 30), open=700.0, high=701.0, low=699.0, close=700.5, volume=1_000)]
    worker._LAST_BARS_TIME_METADATA = {"source": "legacy_gateway", "declared_timezone": None}

    effective = worker._apply_auto_kline_time_basis(
        cfg,
        raw={"kline_wall_clock_timezone": "auto"},
        bars=bars,
        source="legacy_gateway",
        now_utc=datetime(2026, 7, 29, 21, 38, tzinfo=timezone.utc),
    )

    assert effective.assume_bars_timezone == "UTC"
    assert worker._LAST_KLINE_TIME_BASIS["detection"] == "unknown_fallback"
    assert worker._LAST_KLINE_TIME_BASIS["entry_safe"] is False


def test_realtime_quote_backfills_prev_close_from_prior_session_bars() -> None:
    bars = [
        Bar(date=datetime(2026, 6, 4, 15, 59), open=99.0, high=101.0, low=98.0, close=100.0, volume=1_000),
        Bar(date=datetime(2026, 6, 5, 9, 30), open=104.0, high=106.0, low=103.0, close=105.0, volume=1_000),
    ]

    prev_close = _prev_session_close_from_bars(bars, date(2026, 6, 5), "America/New_York")
    quote = _quote_with_prev_close_fallback(
        {"available": True, "last": 105.0, "prev_close": None, "timestamp": "2026-06-05T13:30:00+00:00"},
        prev_close,
    )
    fields = _runtime_realtime_quote_fields("QQQ.US", quote, "longbridge_push_quote")

    assert prev_close == 100.0
    assert fields["realtime_quote"]["prev_close"] == 100.0
    assert fields["realtime_quote"]["change_pct"] == 5.0
    assert fields["realtime_quote"]["prev_close_source"] == "kline_prev_session_close"


def test_realtime_quote_prefers_rth_basis_when_official_prev_close_is_stale() -> None:
    bars = [
        Bar(date=datetime(2026, 6, 2, 19, 59), open=740.0, high=741.0, low=739.0, close=740.61, volume=1_000),
        Bar(date=datetime(2026, 6, 2, 20, 30), open=736.0, high=737.0, low=735.0, close=735.36, volume=500),
        Bar(date=datetime(2026, 6, 3, 13, 30), open=731.0, high=732.0, low=730.0, close=730.43, volume=1_000),
    ]
    cfg = Qqq0dteConfig()

    rth_prev_close = _prev_session_rth_close_from_bars(bars, date(2026, 6, 3), "UTC", cfg)
    quote = _quote_with_prev_close_fallback(
        {"available": True, "last": 730.43, "prev_close": 735.36, "timestamp": "2026-06-03T12:00:00+00:00"},
        _prev_session_close_from_bars(bars, date(2026, 6, 3), "UTC"),
        rth_prev_close=rth_prev_close,
    )
    fields = _runtime_realtime_quote_fields("QQQ.US", quote, "longbridge_push_quote")

    assert rth_prev_close == 740.61
    assert fields["realtime_quote"]["official_prev_close"] == 735.36
    assert fields["realtime_quote"]["rth_prev_session_close"] == 740.61
    assert fields["realtime_quote"]["change_basis_price"] == 740.61
    assert fields["realtime_quote"]["change_basis_source"] == "rth_prev_session_close"
    assert fields["realtime_quote"]["change_pct"] == round((730.43 - 740.61) / 740.61 * 100.0, 4)


def test_realtime_quote_prefers_rth_basis_when_official_prev_close_missing_and_afterhours_exists() -> None:
    bars = [
        Bar(date=datetime(2026, 6, 5, 15, 59), open=711.0, high=713.0, low=710.0, close=712.61, volume=1_000),
        Bar(date=datetime(2026, 6, 5, 19, 59), open=701.0, high=702.0, low=700.0, close=700.30, volume=500),
        Bar(date=datetime(2026, 6, 8, 7, 12), open=712.0, high=713.0, low=711.0, close=712.96, volume=1_000),
    ]
    cfg = Qqq0dteConfig()

    rth_prev_close = _prev_session_rth_close_from_bars(bars, date(2026, 6, 8), "America/New_York", cfg)
    kline_prev_close = _prev_session_close_from_bars(bars, date(2026, 6, 8), "America/New_York")
    quote = _quote_with_prev_close_fallback(
        {"available": True, "last": 712.96, "prev_close": None, "timestamp": "2026-06-08T11:12:00+00:00"},
        kline_prev_close,
        rth_prev_close=rth_prev_close,
    )
    fields = _runtime_realtime_quote_fields("QQQ.US", quote, "longbridge_push_quote")

    assert kline_prev_close == 700.30
    assert rth_prev_close == 712.61
    assert fields["realtime_quote"]["change_basis_price"] == 712.61
    assert fields["realtime_quote"]["change_basis_source"] == "rth_prev_session_close"
    assert fields["realtime_quote"]["change_pct"] == round((712.96 - 712.61) / 712.61 * 100.0, 4)


def test_realtime_quote_after_rth_close_prefers_current_session_rth_close() -> None:
    cfg = Qqq0dteConfig()
    bars = [
        Bar(date=datetime(2026, 6, 15, 19, 59), open=743.0, high=744.5, low=742.0, close=743.86, volume=1_000),
        Bar(date=datetime(2026, 6, 16, 19, 58), open=743.6, high=744.1, low=743.2, close=743.70, volume=1_000),
        Bar(date=datetime(2026, 6, 16, 19, 59), open=743.7, high=744.2, low=743.4, close=744.00, volume=1_000),
        Bar(date=datetime(2026, 6, 16, 22, 44), open=744.0, high=744.3, low=743.9, close=744.00, volume=500),
    ]
    today_d = date(2026, 6, 16)

    current_rth_close = _current_session_rth_close_from_bars(
        bars,
        today_d,
        "UTC",
        cfg,
        now_utc=datetime(2026, 6, 16, 20, 5),
    )
    quote = _quote_with_prev_close_fallback(
        {"available": True, "last": 744.00, "prev_close": 743.86, "timestamp": "2026-06-16T22:44:00+00:00"},
        _prev_session_close_from_bars(bars, today_d, "UTC"),
        rth_prev_close=_prev_session_rth_close_from_bars(bars, today_d, "UTC", cfg),
        current_rth_close=current_rth_close,
    )
    fields = _runtime_realtime_quote_fields("QQQ.US", quote, "quote_fallback")

    assert current_rth_close == 744.00
    assert fields["realtime_quote"]["official_prev_close"] == 743.86
    assert fields["realtime_quote"]["rth_prev_session_close"] == 743.86
    assert fields["realtime_quote"]["current_rth_session_close"] == 744.00
    assert fields["realtime_quote"]["change_basis_price"] == 744.00
    assert fields["realtime_quote"]["change_basis_source"] == "current_rth_session_close"
    assert fields["realtime_quote"]["change_pct"] == 0.0


def test_prev_session_daily_close_fallback_uses_latest_prior_daily_bar(monkeypatch) -> None:
    def fake_api_get_json(path: str, timeout=None):
        assert "kline=1d" in path
        return {
            "items": [
                {"date": "2026-06-17T00:00:00", "close": 721.6965},
                {"date": "2026-06-18T00:00:00", "close": 739.8065},
                {"date": "2026-06-22T00:00:00", "close": 740.62},
            ]
        }

    monkeypatch.setattr(worker, "_api_get_json", fake_api_get_json)

    assert _prev_session_daily_close_fallback("QQQ.US", date(2026, 6, 22)) == 739.8065


def test_realtime_quote_before_rth_close_does_not_use_current_session_rth_close() -> None:
    cfg = Qqq0dteConfig()
    bars = [
        Bar(date=datetime(2026, 6, 15, 19, 59), open=743.0, high=744.5, low=742.0, close=743.86, volume=1_000),
        Bar(date=datetime(2026, 6, 16, 15, 0), open=741.0, high=742.0, low=740.0, close=741.50, volume=1_000),
    ]

    current_rth_close = _current_session_rth_close_from_bars(
        bars,
        date(2026, 6, 16),
        "UTC",
        cfg,
        now_utc=datetime(2026, 6, 16, 19, 0),
    )

    assert current_rth_close is None


def test_realtime_quote_uses_latest_bar_when_fallback_is_stuck_on_basis() -> None:
    cfg = Qqq0dteConfig()
    bars = [
        Bar(date=datetime(2026, 6, 11, 14, 59), open=693.0, high=694.0, low=692.0, close=693.69, volume=1_000),
        Bar(date=datetime(2026, 6, 12, 10, 40), open=697.8, high=698.5, low=697.2, close=698.38, volume=1_000),
    ]
    quote = {
        "available": True,
        "last": 693.69,
        "prev_close": 693.69,
        "source": "quote_fallback",
        "timestamp": "2026-06-12T14:40:00+00:00",
    }

    overlaid = _overlay_quote_last_from_latest_bar_if_needed(
        "QQQ.US",
        quote,
        bars[-1:],
        cfg,
        "broker_sdk_fresh+fosun_push_minute_cache",
    )
    quote_with_basis = _quote_with_prev_close_fallback(overlaid, 693.69, rth_prev_close=693.69)
    fields = _runtime_realtime_quote_fields("QQQ.US", quote_with_basis, "quote_fallback")

    assert overlaid is not None
    assert overlaid["last"] == 698.38
    assert overlaid["quote_kline_overlay"] is True
    assert overlaid["quote_last_before_kline_overlay"] == 693.69
    assert fields["realtime_quote"]["last"] == 698.38
    assert fields["realtime_quote"]["change_basis_price"] == 693.69
    assert fields["realtime_quote"]["quote_kline_overlay"] is True
    assert fields["realtime_quote"]["change_pct"] == round((698.38 - 693.69) / 693.69 * 100.0, 4)


def test_entry_quote_reversal_guard_blocks_put_when_quote_rebounds(monkeypatch) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    session._ctl._pos = OpenPosition(
        side="long_put",
        strike=700.0,
        entry_bar_index=1,
        entry_time=datetime(2026, 6, 12, 10, 0, 0),
        entry_px=1.0,
        contracts=1,
    )
    session.set_trades_today_count(date(2026, 6, 12), 1)
    signal_bar = Bar(
        date=datetime(2026, 6, 12, 10, 0, 0),
        open=700.0,
        high=701.0,
        low=697.0,
        close=698.0,
        volume=1000,
    )
    intent = TradeIntent(
        kind=TradeIntentKind.BUY_PUT,
        underlying="QQQ.US",
        strike=695.0,
        right="put",
        contracts=1,
        reason="reaction_zone_pro_volume_confirmation_put",
    )
    monkeypatch.setattr(
        worker,
        "_fetch_realtime_quote",
        lambda _sym: ({"available": True, "last": 699.2, "timestamp": "2026-06-12T14:00:01+00:00"}, "test_quote"),
    )

    action = worker._entry_quote_reversal_skip_action(
        intents=[intent],
        raw={"entry_quote_confirmation_reversal_abs": 0.35, "entry_quote_confirmation_reversal_pct": 0.0},
        cfg=Qqq0dteConfig(symbol="QQQ.US"),
        signal_bar=signal_bar,
        session=session,
        session_date=date(2026, 6, 12),
        pos_before_bar=None,
        trades_today_before_bar=0,
    )

    assert action is not None
    assert action["action"] == "skip_entry_quote_reversal"
    assert action["reason"] == "put_signal_reversed_up"
    assert action["rolled_back_unsubmitted_entry"] is True
    assert session.open_position() is None
    assert session.trades_today_count(date(2026, 6, 12)) == 0


def test_entry_quote_reversal_guard_ignores_strangle(monkeypatch) -> None:
    intents = [
        TradeIntent(TradeIntentKind.BUY_CALL, "QQQ.US", 705.0, "call", 1, "morning_strangle_pro"),
        TradeIntent(TradeIntentKind.BUY_PUT, "QQQ.US", 695.0, "put", 1, "morning_strangle_pro"),
    ]
    monkeypatch.setattr(
        worker,
        "_fetch_realtime_quote",
        lambda _sym: ({"available": True, "last": 710.0}, "test_quote"),
    )

    guard = worker._entry_quote_reversal_guard(
        intents,
        raw={"entry_quote_confirmation_reversal_abs": 0.01},
        cfg=Qqq0dteConfig(symbol="QQQ.US"),
        signal_bar=Bar(datetime(2026, 6, 12, 10, 0), 700.0, 701.0, 699.0, 700.0, 1000),
    )

    assert guard is None


def test_merge_public_quote_fills_missing_prev_close(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_public_quote_fallback",
        lambda _symbol: {"available": True, "last": 698.83, "prev_close": 693.69, "source": "eastmoney"},
    )
    quote = {"available": True, "last": 698.83, "source": "longbridge_push_quote"}

    merged = _merge_public_quote_if_needed("QQQ.US", quote)

    assert merged is not None
    assert merged["last"] == 698.83
    assert merged["prev_close"] == 693.69


def test_merge_quote_fallback_prefers_cloud_before_public(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_cloud_quote_fallback",
        lambda _symbol: {"available": True, "last": 699.12, "prev_close": 693.69, "source": "qqq_cloud_collector"},
    )
    monkeypatch.setattr(
        worker,
        "_public_quote_fallback",
        lambda _symbol: {"available": True, "last": 698.83, "prev_close": 693.00, "source": "eastmoney"},
    )
    quote = {"available": True, "last": 699.12, "source": "longbridge_push_quote"}

    merged = _merge_quote_fallback_if_needed("QQQ.US", quote)

    assert merged is not None
    assert merged["last"] == 699.12
    assert merged["prev_close"] == 693.69
    assert merged["prev_close_source"] == "qqq_cloud_collector"


def test_merge_public_quote_overlays_stale_extended_hours_last(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_public_quote_fallback",
        lambda _symbol: {
            "available": True,
            "last": 698.83,
            "prev_close": 693.69,
            "price_type": "EastMoney public",
            "source": "eastmoney",
        },
    )
    monkeypatch.setattr(worker, "_quote_looks_stale_for_session", lambda _quote: True)
    quote = {"available": True, "last": 693.69, "prev_close": 693.69, "price_type": "盘中", "source": "broker_sdk"}

    merged = _merge_public_quote_if_needed("QQQ.US", quote)

    assert merged is not None
    assert merged["last"] == 698.83
    assert merged["prev_close"] == 693.69
    assert merged["quote_public_overlay"] is True
    assert merged["quote_public_overlay_source"] == "eastmoney"


def test_fetch_bars_public_fallback_parses_market_data_route(monkeypatch) -> None:
    monkeypatch.setattr(
        worker,
        "_api_get_json",
        lambda *_args, **_kwargs: {
            "source": "eastmoney",
            "items": [
                {
                    "date": "2026-06-11T13:30:00+00:00",
                    "open": 694.0,
                    "high": 695.0,
                    "low": 693.5,
                    "close": 694.8,
                    "volume": 1200,
                }
            ],
        },
    )

    result = _fetch_bars_public_fallback("QQQ.US", 3, "1m")

    assert result is not None
    bars, source = result
    assert source == "public_eastmoney"
    assert len(bars) == 1
    assert bars[0].close == 694.8


def test_fetch_bars_fallback_prefers_cloud_before_public(monkeypatch) -> None:
    cloud_bar = Bar(date=datetime(2026, 6, 11, 13, 30), open=695.0, high=696.0, low=694.0, close=695.5, volume=1000)
    public_bar = Bar(date=datetime(2026, 6, 11, 13, 31), open=694.0, high=695.0, low=693.0, close=694.5, volume=1000)
    monkeypatch.setattr(worker, "_fetch_bars_cloud_fallback", lambda *_args, **_kwargs: ([cloud_bar], "cloud_qqq_cloud_collector_cache"))
    monkeypatch.setattr(worker, "_fetch_bars_public_fallback", lambda *_args, **_kwargs: ([public_bar], "public_eastmoney"))

    result = _fetch_bars_fallback("QQQ.US", 3, "1m")

    assert result is not None
    bars, source = result
    assert source == "cloud_qqq_cloud_collector_cache"
    assert bars[0].close == 695.5


def test_entry_fill_single_leg_reaction_zone_shape() -> None:
    """反应区 / Gamma / 早盘方向单：与 options_trade_service.build_option_submit_response 一致。"""
    detail = {
        "step": "entry",
        "symbol": "QQQ260422C653000.US",
        "order": {
            "mode": "single_leg",
            "order": {"order_id": "1", "symbol": "QQQ260422C653000.US", "side": "buy", "contracts": 1, "price": 0.6},
            "risk": {},
        },
    }
    assert _entry_fill_prices_from_detail(detail) == {"single": 0.6}


def test_entry_fill_single_leg_string_price() -> None:
    detail = {
        "order": {
            "mode": "single_leg",
            "order": {"side": "buy", "price": "0.55"},
        }
    }
    assert _entry_fill_prices_from_detail(detail) == {"single": 0.55}


def test_entry_fill_single_leg_omit_side_treated_as_buy() -> None:
    detail = {"order": {"mode": "single_leg", "order": {"price": 0.4}}}
    assert _entry_fill_prices_from_detail(detail) == {"single": 0.4}


def test_entry_fill_single_leg_sell_not_used_for_entry_px() -> None:
    detail = {"order": {"mode": "single_leg", "order": {"side": "sell", "price": 0.6}}}
    assert _entry_fill_prices_from_detail(detail) == {}


def test_manual_close_sync_requires_durable_broker_position_absence(monkeypatch, tmp_path: Path) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    session.restore_open_position(
        OpenPosition(
            side="long_put",
            strike=709.0,
            entry_bar_index=1,
            entry_time=datetime(2026, 7, 16, 11, 6),
            entry_px=1.51,
            contracts=1,
            entry_strategy_variant="gamma_pro",
        )
    )
    open_live = {"mode": "single", "symbol": "QQQ260716P709000.US"}
    monkeypatch.setattr(worker, "_api_get_option_positions_checked", lambda _raw: ([], None))
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))
    monkeypatch.setattr(
        worker,
        "_api_get_option_orders",
        lambda *_args, **_kwargs: [
            {
                "order_id": "manual-exit-1",
                "symbol": "QQQ260716P709000.US",
                "side": "sell",
                "filled_quantity": 1,
                "avg_fill_price": 5.49,
                "filled_at": "2026-07-16T19:45:04+00:00",
            }
        ],
    )

    # A newly filled order may be absent from the broker positions endpoint briefly.
    assert _sync_session_after_manual_close(session, open_live, {}) is open_live
    assert session.open_position() is not None
    assert open_live["_broker_missing_checks"] == 1

    open_live["_broker_missing_since"] = "2000-01-01T00:00:00+00:00"
    assert _sync_session_after_manual_close(session, open_live, {}) is None
    assert session.open_position() is None
    rows = [json.loads(line) for line in (tmp_path / "live_worker_execution_ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[0]["order_id"] == "manual-exit-1"
    assert rows[0]["price"] == 5.49
    assert rows[0]["close_reason"] == "manual_close"


def test_entry_fill_multi_leg_strangle() -> None:
    detail = {
        "resolved": [
            {"symbol": "QQQX.CALL", "right": "call"},
            {"symbol": "QQQX.PUT", "right": "put"},
        ],
        "order": {
            "mode": "multi_leg",
            "result": {
                "ok": True,
                "legs_submitted": [
                    {"symbol": "QQQX.CALL", "side": "buy", "contracts": 1, "price": 1.5},
                    {"symbol": "QQQX.PUT", "side": "buy", "contracts": 1, "price": 0.9},
                ],
            },
        },
    }
    assert _entry_fill_prices_from_detail(detail) == {"call": 1.5, "put": 0.9}


def test_strangle_exit_fill_single_leg() -> None:
    detail = {
        "resolved": [{"symbol": "QQQX.PUT", "right": "put"}],
        "order": {
            "mode": "single_leg",
            "order": {"symbol": "QQQX.PUT", "side": "sell", "contracts": 1, "price": 1.3},
        },
    }
    assert _strangle_exit_fill_prices_from_detail(detail) == {"put": 1.3}


def test_apply_strangle_leg_closed_records_realized_exit() -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig())
    session._ctl._pos = OpenPosition(
        side="strangle",
        strike=0.0,
        entry_bar_index=1,
        entry_time=datetime(2025, 6, 3, 10, 0, 0),
        entry_px=2.0,
        contracts=1,
        call_strike=500.0,
        put_strike=498.0,
        call_entry_px=1.0,
        put_entry_px=1.0,
        strangle_original_entry_px=2.0,
    )

    session.apply_strangle_leg_closed("put", 1.3)
    pos = session.open_position()

    assert pos is not None
    assert pos.strangle_realized_exit_px == 1.3
    assert pos.entry_px == 1.0
    assert pos.strangle_put_active is False


def test_realtime_strangle_exit_pending_does_not_mark_leg_closed(monkeypatch) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig())
    session._ctl._pos = OpenPosition(
        side="strangle",
        strike=0.0,
        entry_bar_index=1,
        entry_time=datetime(2026, 6, 4, 9, 35, 0),
        entry_px=3.0,
        contracts=1,
        call_strike=744.0,
        put_strike=730.0,
        call_entry_px=2.0,
        put_entry_px=1.0,
        strangle_original_entry_px=3.0,
    )
    monkeypatch.setattr(worker, "_fetch_realtime_bid_last", lambda _sym, _raw=None: (1.92, 1.94))
    monkeypatch.setattr(worker, "evaluate_strangle_exit", lambda *args, **kwargs: ("take_profit", {"R": 0.6}, "call"))
    monkeypatch.setattr(
        worker,
        "_resolve_and_exit_strangle",
        lambda *args, **kwargs: (
            False,
            {
                "step": "exit_strangle",
                "exit_fill_confirmed": False,
                "exit_reconciliation": {
                    "all_expected_filled": False,
                    "uncertain": True,
                    "active_orders": [{"order_id": "sell-1", "symbol": "QQQ260604C744000.US", "kind": "active"}],
                },
            },
        ),
    )

    triggered, action, new_open_live = worker._realtime_exit_check(
        session=session,
        open_live={"mode": "strangle", "call_symbol": "QQQ260604C744000.US", "put_symbol": "QQQ260604P730000.US"},
        symbol="QQQ.US",
        raw={},
        cfg=Qqq0dteConfig(symbol="QQQ.US"),
        dry_run=False,
        resolve_defaults={},
    )

    pos = session.open_position()
    assert triggered is True
    assert action["action"] == "exit_order_pending"
    assert action["ok"] is False
    assert new_open_live == {"mode": "strangle", "call_symbol": "QQQ260604C744000.US", "put_symbol": "QQQ260604P730000.US"}
    assert pos is not None
    assert pos.strangle_call_active is True
    assert pos.strangle_realized_exit_px == 0.0


def test_realtime_strangle_exit_filled_uses_broker_avg_fill(monkeypatch) -> None:
    class MarketTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = datetime(2026, 6, 4, 15, 0, tzinfo=timezone.utc)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)

    # This checks a partial leg exit, independently of the wall-clock close cutoff.
    monkeypatch.setattr(worker, "datetime", MarketTime)
    session = Qqq0dteLiveSession(Qqq0dteConfig())
    session._ctl._pos = OpenPosition(
        side="strangle",
        strike=0.0,
        entry_bar_index=1,
        entry_time=datetime(2026, 6, 4, 9, 35, 0),
        entry_px=3.0,
        contracts=1,
        call_strike=744.0,
        put_strike=730.0,
        call_entry_px=2.0,
        put_entry_px=1.0,
        strangle_original_entry_px=3.0,
    )
    detail = {
        "step": "exit_strangle",
        "resolved": [{"symbol": "QQQ260604C744000.US", "right": "call"}],
        "order": {
            "mode": "multi_leg",
            "reconciled_ledger_rows": [
                {
                    "order_id": "sell-1",
                    "symbol": "QQQ260604C744000.US",
                    "side": "sell",
                    "contracts": 1,
                    "price": 1.92,
                }
            ],
        },
        "exit_reconciliation": {
            "all_expected_filled": True,
            "uncertain": False,
            "filled_ledger_rows": [
                {
                    "order_id": "sell-1",
                    "symbol": "QQQ260604C744000.US",
                    "side": "sell",
                    "contracts": 1,
                    "price": 1.92,
                }
            ],
        },
    }
    monkeypatch.setattr(worker, "_fetch_realtime_bid_last", lambda _sym, _raw=None: (2.1, 2.11))
    monkeypatch.setattr(worker, "evaluate_strangle_exit", lambda *args, **kwargs: ("take_profit", {"R": 0.6}, "call"))
    monkeypatch.setattr(worker, "_resolve_and_exit_strangle", lambda *args, **kwargs: (True, detail))
    monkeypatch.setattr(worker, "_append_execution_ledger_from_detail", lambda _detail, **_kwargs: None)

    triggered, action, new_open_live = worker._realtime_exit_check(
        session=session,
        open_live={"mode": "strangle", "call_symbol": "QQQ260604C744000.US", "put_symbol": "QQQ260604P730000.US"},
        symbol="QQQ.US",
        raw={},
        cfg=Qqq0dteConfig(symbol="QQQ.US", strangle_force_close_hhmm_et="23:59"),
        dry_run=False,
        resolve_defaults={},
    )

    pos = session.open_position()
    assert triggered is True
    assert action["ok"] is True
    assert new_open_live == {"mode": "strangle", "call_symbol": "", "put_symbol": "QQQ260604P730000.US"}
    assert pos is not None
    assert pos.strangle_call_active is False
    assert pos.strangle_put_active is True
    assert pos.strangle_realized_exit_px == 1.92


def test_realtime_strangle_force_close_continues_when_quote_is_unavailable(monkeypatch) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig())
    session._ctl._pos = OpenPosition(
        side="strangle",
        strike=0.0,
        entry_bar_index=1,
        entry_time=datetime(2026, 6, 4, 9, 35, 0),
        entry_px=3.0,
        contracts=1,
        call_strike=744.0,
        put_strike=730.0,
        call_entry_px=2.0,
        put_entry_px=1.0,
        strangle_original_entry_px=3.0,
    )
    monkeypatch.setattr(worker, "_fetch_realtime_bid_last", lambda *_args, **_kwargs: (None, None))
    monkeypatch.setattr(
        worker,
        "_resolve_and_exit_strangle",
        lambda *args, **kwargs: (True, {"step": "exit_strangle", "order": {"ok": True}}),
    )
    monkeypatch.setattr(worker, "_append_execution_ledger_from_detail", lambda *_args, **_kwargs: None)

    triggered, action, new_open_live = worker._realtime_exit_check(
        session=session,
        open_live={"mode": "strangle", "call_symbol": "QQQ260604C744000.US", "put_symbol": "QQQ260604P730000.US"},
        symbol="QQQ.US",
        raw={"account_id": "futu-acct-1", "broker_provider": "futu"},
        cfg=Qqq0dteConfig(symbol="QQQ.US", strangle_force_close_hhmm_et="00:00"),
        dry_run=False,
        resolve_defaults={},
    )

    assert triggered is True
    assert action["ok"] is True
    assert "strangle_force_close_et=00:00" in action["reason"]
    assert new_open_live is None
    assert session.open_position() is None


def test_sleep_quote_exit_probe_can_close_open_position(monkeypatch) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    session._ctl._pos = OpenPosition(
        side="long_put",
        strike=700.0,
        entry_bar_index=1,
        entry_time=datetime(2026, 6, 12, 10, 0, 0),
        entry_px=1.0,
        contracts=1,
    )
    actions: list[dict] = []
    syncs: list[dict] = []
    monkeypatch.setattr(worker, "_quote_exit_poll_interval_seconds", lambda _raw, _seconds: 0.1)
    monkeypatch.setattr(worker, "_should_stop", lambda: False)
    monkeypatch.setattr(worker.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(worker, "_append_realtime_exit_decision_tail", lambda **kwargs: actions.append(kwargs["rt_action"]))
    monkeypatch.setattr(worker, "_sync_open_state_snapshot", lambda **kwargs: syncs.append(kwargs))
    monkeypatch.setattr(worker, "_append_execution_ledger_from_detail", lambda _detail, **_kwargs: None)
    monkeypatch.setattr(worker, "_fetch_realtime_bid_last", lambda _sym, _raw=None: (1.8, 1.82))
    monkeypatch.setattr(worker, "evaluate_exit", lambda *args, **kwargs: ("take_profit", {"R": 0.8}))
    monkeypatch.setattr(worker, "_resolve_and_exit", lambda **kwargs: (True, {"step": "exit", "order": {"ok": True}}))

    open_live, action = worker._sleep_with_quote_exit_probe_single(
        seconds=0.1,
        session=session,
        open_live={"symbol": "QQQ260612P700000.US"},
        symbol="QQQ.US",
        raw={"quote_exit_poll_enabled": True},
        cfg=Qqq0dteConfig(symbol="QQQ.US"),
        dry_run=False,
        resolve_defaults={},
        session_date="2026-06-12",
        bar_dt=datetime(2026, 6, 12, 10, 0, 0),
    )

    assert open_live is None
    assert action is not None
    assert action["action"] == "exit_realtime"
    assert session.open_position() is None
    assert actions and actions[-1]["action"] == "exit_realtime"
    assert syncs and syncs[-1]["open_live"] is None


def test_force_close_reason_detection_only_matches_clock_exits() -> None:
    assert _is_force_close_reason("time_exit:strangle_force_close_et=11:30")
    assert _is_force_close_reason("time_exit:directional_force_close_et=11:30")
    assert _is_force_close_reason("time_exit:gamma_force_close_et=14:00")
    assert _is_force_close_reason("time_exit:gamma_pro_force_close_et=15:45")

    assert not _is_force_close_reason("time_exit:held_min=60.0>=60")


def test_rollback_unsubmitted_entry_restores_position_and_daily_trade_count() -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    session_d = datetime(2026, 5, 26).date()
    before = OpenPosition(
        side="long_call",
        strike=700.0,
        entry_bar_index=1,
        entry_time=datetime(2026, 5, 26, 9, 31),
        entry_px=1.2,
        contracts=1,
    )
    session.restore_open_position(before)
    session.set_trades_today_count(session_d, 0)

    session.restore_open_position(
        OpenPosition(
            side="strangle",
            strike=0.0,
            entry_bar_index=2,
            entry_time=datetime(2026, 5, 26, 9, 35),
            entry_px=2.0,
            contracts=1,
            call_strike=705.0,
            put_strike=695.0,
        )
    )
    session.set_trades_today_count(session_d, 1)

    detail = _rollback_unsubmitted_entry_signal(
        session,
        session_date=session_d,
        pos_before_bar=before,
        trades_today_before_bar=0,
    )

    assert session.open_position() is before
    assert session.trades_today_count(session_d) == 0
    assert detail["rolled_back_unsubmitted_entry"] is True
    assert detail["trades_today_after_signal"] == 1
    assert detail["trades_today_after_rollback"] == 0
    assert not _is_force_close_reason("take_profit:strangle_R=0.6>=0.6")
    assert not _is_force_close_reason("stop_loss:pnl_pct=-0.35<=-0.35")


def test_restore_open_position_after_skipped_live_close_signal() -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig())
    session._ctl._pos = OpenPosition(
        side="long_call",
        strike=500.0,
        entry_bar_index=1,
        entry_time=datetime(2025, 6, 3, 10, 0, 0),
        entry_px=1.0,
        contracts=1,
    )
    snapshot = copy.deepcopy(session.open_position())

    session.clear_open_position()
    assert session.open_position() is None

    session.restore_open_position(snapshot)
    pos = session.open_position()
    assert pos is not None
    assert pos.side == "long_call"
    assert pos.strike == 500.0


def test_restore_open_state_from_broker_single_leg(monkeypatch, tmp_path: Path) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))
    ledger = tmp_path / "live_worker_execution_ledger.jsonl"
    ledger.write_text(
        json.dumps(
            {
                "at": "2026-05-18T14:41:24+00:00",
                "order_id": "1",
                "symbol": "QQQ260518C709000.US",
                "side": "buy",
                "contracts": 1,
                "price": 0.86,
                "ts": 1778856084,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "api.qqq_0dte_live_worker._api_get_option_positions",
        lambda raw: [{"symbol": "QQQ260518C709000.US", "quantity": 1, "cost_price": 0.86}],
    )
    open_live, meta = _restore_open_state_from_broker(
        session=session,
        raw={"expiry_date": "2026-05-18"},
        cfg=Qqq0dteConfig(symbol="QQQ.US"),
        symbol="QQQ.US",
    )
    pos = session.open_position()
    assert pos is not None
    assert pos.side == "long_call"
    assert pos.strike == 709.0
    assert pos.entry_px == 0.86
    assert open_live == {"mode": "single", "symbol": "QQQ260518C709000.US"}
    assert meta and meta["restored"] is True


def test_restore_open_state_from_broker_strangle(monkeypatch, tmp_path: Path) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))
    ledger = tmp_path / "live_worker_execution_ledger.jsonl"
    ledger.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "at": "2026-05-18T14:20:00+00:00",
                        "order_id": "1",
                        "symbol": "QQQ260519C710000.US",
                        "side": "buy",
                        "contracts": 1,
                        "price": 3.11,
                        "ts": 1778854800,
                    },
                    ensure_ascii=False,
                ),
                json.dumps(
                    {
                        "at": "2026-05-18T14:20:00+00:00",
                        "order_id": "2",
                        "symbol": "QQQ260519P706000.US",
                        "side": "buy",
                        "contracts": 1,
                        "price": 3.24,
                        "ts": 1778854800,
                    },
                    ensure_ascii=False,
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "api.qqq_0dte_live_worker._api_get_option_positions",
        lambda raw: [
            {"symbol": "QQQ260519C710000.US", "quantity": 1, "cost_price": 3.09},
            {"symbol": "QQQ260519P706000.US", "quantity": 1, "cost_price": 3.24},
        ],
    )
    cfg = Qqq0dteConfig(symbol="QQQ.US")
    monkeypatch.setattr("api.qqq_0dte_live_worker._expiry_for_resolve", lambda raw, cfg, underlying: "2026-05-19")
    open_live, meta = _restore_open_state_from_broker(session=session, raw={}, cfg=cfg, symbol="QQQ.US")
    pos = session.open_position()
    assert pos is not None
    assert pos.side == "strangle"
    assert pos.call_strike == 710.0
    assert pos.put_strike == 706.0
    assert round(pos.call_entry_px, 2) == 3.11
    assert round(pos.put_entry_px, 2) == 3.24
    assert open_live == {"mode": "strangle", "call_symbol": "QQQ260519C710000.US", "put_symbol": "QQQ260519P706000.US"}
    assert meta and meta["restored"] is True


def test_restore_open_state_from_broker_skips_manual_position_without_ledger(monkeypatch, tmp_path: Path) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))
    monkeypatch.setattr(
        "api.qqq_0dte_live_worker._api_get_option_positions",
        lambda raw: [{"symbol": "QQQ260518C709000.US", "quantity": 1, "cost_price": 0.86}],
    )
    open_live, meta = _restore_open_state_from_broker(session=session, raw={}, cfg=Qqq0dteConfig(symbol="QQQ.US"), symbol="QQQ.US")
    assert open_live is None
    assert meta is None
    assert session.open_position() is None


def test_restore_open_state_from_snapshot_round_trip(monkeypatch, tmp_path: Path) -> None:
    session = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    monkeypatch.setattr("api.qqq_0dte_live_worker.OPEN_STATE_FILE", str(tmp_path / "live_worker_open_state.json"))
    session.restore_open_position(
        OpenPosition(
            side="strangle",
            strike=0.0,
            call_strike=710.0,
            put_strike=706.0,
            entry_bar_index=0,
            entry_time=datetime(2026, 5, 18, 10, 20, 0),
            entry_px=6.35,
            call_entry_px=3.11,
            put_entry_px=3.24,
            strangle_original_entry_px=6.35,
            contracts=1,
        )
    )
    open_live = {"mode": "strangle", "call_symbol": "QQQ260519C710000.US", "put_symbol": "QQQ260519P706000.US"}
    _sync_open_state_snapshot(session=session, open_live=open_live, symbol="QQQ.US", session_date="2026-05-18")

    restored = Qqq0dteLiveSession(Qqq0dteConfig(symbol="QQQ.US"))
    restored_open_live, meta = _restore_open_state_from_snapshot(
        session=restored,
        raw={},
        symbol="QQQ.US",
        positions=[
            {"symbol": "QQQ260519C710000.US", "quantity": 1, "cost_price": 3.09},
            {"symbol": "QQQ260519P706000.US", "quantity": 1, "cost_price": 3.24},
        ],
    )
    pos = restored.open_position()
    assert restored_open_live == open_live
    assert meta and meta["source"] == "snapshot"
    assert pos is not None
    assert pos.side == "strangle"
    assert pos.call_strike == 710.0
    assert pos.put_strike == 706.0


def test_load_execution_ledger_rows_backfills_from_decision_tail(monkeypatch, tmp_path: Path) -> None:
    decision_tail = tmp_path / "live_worker_decision_tail.jsonl"
    decision_tail.write_text(
        json.dumps(
            {
                "at": "2026-05-18T14:34:05+00:00",
                "action": {
                    "action": "entry",
                    "ok": True,
                    "strategy_variant": "reaction_zone_pro",
                    "entry_strategy_variant": "reaction_zone_pro",
                    "detail": {
                        "step": "entry_strangle",
                        "order": {
                            "mode": "multi_leg",
                            "result": {
                                "ok": True,
                                "legs_submitted": [
                                    {"order_id": "1", "symbol": "QQQ260518C708000.US", "side": "buy", "contracts": 1, "price": 1.11},
                                    {"order_id": "2", "symbol": "QQQ260518P700000.US", "side": "buy", "contracts": 1, "price": 1.21},
                                ],
                            },
                        },
                    },
                },
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(decision_tail))
    rows = _load_execution_ledger_rows()
    assert len(rows) == 2
    assert {x["symbol"] for x in rows} == {"QQQ260518C708000.US", "QQQ260518P700000.US"}
    assert {x["strategy_variant"] for x in rows} == {"reaction_zone_pro"}
    ledger = tmp_path / "live_worker_execution_ledger.jsonl"
    assert ledger.exists()


def test_append_execution_ledger_from_detail_writes_rows(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))
    _append_execution_ledger_from_detail(
        {
            "order": {
                "mode": "multi_leg",
                "result": {
                    "legs_submitted": [
                        {"order_id": "1", "symbol": "QQQ260519C710000.US", "side": "buy", "contracts": 1, "price": 3.11},
                        {"order_id": "2", "symbol": "QQQ260519P706000.US", "side": "buy", "contracts": 1, "price": 3.24},
                    ]
                },
            }
        },
        metadata={
            "close_reason": "take_profit:strangle_R=0.6>=0.6",
            "entry_strategy_variant": "morning_strangle_pro",
        },
    )
    ledger = tmp_path / "live_worker_execution_ledger.jsonl"
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert len(rows) == 2
    assert rows[0]["symbol"] == "QQQ260519C710000.US"
    assert rows[0]["close_reason"].startswith("take_profit")
    assert rows[0]["entry_strategy_variant"] == "morning_strangle_pro"


def test_dry_run_place_order_writes_execution_ledger(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("api.qqq_0dte_live_worker.DECISION_TAIL_FILE", str(tmp_path / "live_worker_decision_tail.jsonl"))

    with worker._execution_opportunity_context({"opportunity_id": "opp_dry_run_entry", "market_slot_id": "slot_dry_run"}):
        ok, resp = _place_order(
            {"symbol": "QQQ260612C700000.US", "side": "buy", "contracts": 1, "price": 1.23},
            {"owner_id": "local", "account_id": "paper", "broker_provider": "longbridge"},
            dry_run=True,
        )

    ledger = tmp_path / "live_worker_execution_ledger.jsonl"
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines() if x.strip()]
    assert ok is True
    assert resp["dry_run"] is True
    assert resp["order"]["order_id"].startswith("dry_run:QQQ260612C700000.US:buy:")
    assert rows[0]["symbol"] == "QQQ260612C700000.US"
    assert rows[0]["side"] == "buy"
    assert rows[0]["dry_run"] is True
    assert rows[0]["account_id"] == "paper"
    assert rows[0]["opportunity_id"] == "opp_dry_run_entry"
    assert rows[0]["market_slot_id"] == "slot_dry_run"


def test_stale_exit_order_is_cancelled_and_repriced_from_fresh_bid(monkeypatch) -> None:
    symbol = "QQQ260806C719000.US"
    old_order = {
        "order_id": "old-exit-1",
        "symbol": symbol,
        "side": "sell",
        "status": "New",
        "quantity": 1,
        "created_at": "2000-01-01T00:00:00+00:00",
    }
    calls: list[str] = []

    def fake_orders(_raw, status="all"):
        if status == "active":
            return [old_order]
        return [{**old_order, "status": "Cancelled"}]

    monkeypatch.setattr(worker, "_api_get_option_orders", fake_orders)
    monkeypatch.setattr(worker, "_api_cancel_order", lambda _raw, oid: (calls.append(oid) or True, {"ok": True}))
    monkeypatch.setattr(worker, "_fetch_realtime_bid_last", lambda _sym, _raw=None: (1.11, 1.12))
    monkeypatch.setattr(worker, "_api_get_option_positions_checked", lambda _raw: ([{"symbol": symbol, "quantity": 1}], None))
    monkeypatch.setattr(worker, "_append_order_lifecycle_event", lambda _event: None)
    monkeypatch.setattr(worker, "_recent_order_lifecycle_events", lambda _limit=20: [])
    monkeypatch.setattr(worker.time, "sleep", lambda _seconds: None)

    detail = worker._active_exit_order_guard(
        {"intraday_safety": {"exit_order_timeout_seconds": 2, "exit_order_cancel_confirm_seconds": 0}},
        [{"symbol": symbol, "side": "sell", "contracts": 1, "price": 0.8}],
        dry_run=False,
    )

    assert calls == ["old-exit-1"]
    assert detail is not None
    assert detail["retry_allowed"] is True
    assert detail["retry_legs"][0]["contracts"] == 1
    assert detail["retry_legs"][0]["price"] < 1.11


def test_stale_exit_order_reduces_retry_quantity_after_partial_fill(monkeypatch) -> None:
    symbol = "QQQ260806C719000.US"
    old_order = {
        "order_id": "old-exit-partial",
        "symbol": symbol,
        "side": "sell",
        "status": "PartiallyFilled",
        "quantity": 2,
        "filled_quantity": 1,
        "created_at": "2000-01-01T00:00:00+00:00",
    }

    def fake_orders(_raw, status="all"):
        if status == "active":
            return [old_order]
        return [{**old_order, "status": "Cancelled"}]

    monkeypatch.setattr(worker, "_api_get_option_orders", fake_orders)
    monkeypatch.setattr(worker, "_api_cancel_order", lambda _raw, _oid: (True, {"ok": True}))
    monkeypatch.setattr(worker, "_fetch_realtime_bid_last", lambda _sym, _raw=None: (1.05, 1.06))
    monkeypatch.setattr(worker, "_api_get_option_positions_checked", lambda _raw: ([{"symbol": symbol, "quantity": 1}], None))
    monkeypatch.setattr(worker, "_append_order_lifecycle_event", lambda _event: None)
    monkeypatch.setattr(worker, "_recent_order_lifecycle_events", lambda _limit=20: [])
    monkeypatch.setattr(worker.time, "sleep", lambda _seconds: None)

    detail = worker._active_exit_order_guard(
        {"intraday_safety": {"exit_order_timeout_seconds": 2, "exit_order_cancel_confirm_seconds": 0}},
        [{"symbol": symbol, "side": "sell", "contracts": 2, "price": 0.8}],
        dry_run=False,
    )

    assert detail is not None
    assert detail["retry_allowed"] is True
    assert detail["retry_legs"][0]["contracts"] == 1


def test_stale_exit_order_does_not_resubmit_when_cancel_races_with_fill(monkeypatch) -> None:
    symbol = "QQQ260806C719000.US"
    old_order = {
        "order_id": "old-exit-race",
        "symbol": symbol,
        "side": "sell",
        "status": "New",
        "quantity": 1,
        "created_at": "2000-01-01T00:00:00+00:00",
    }

    def fake_orders(_raw, status="all"):
        if status == "active":
            return [old_order]
        return [{**old_order, "status": "Filled", "filled_quantity": 1, "price": 0.7}]

    monkeypatch.setattr(worker, "_api_get_option_orders", fake_orders)
    monkeypatch.setattr(worker, "_api_cancel_order", lambda _raw, _oid: (True, {"ok": True}))
    monkeypatch.setattr(worker, "_append_order_lifecycle_event", lambda _event: None)
    monkeypatch.setattr(worker, "_recent_order_lifecycle_events", lambda _limit=20: [])
    monkeypatch.setattr(worker.time, "sleep", lambda _seconds: None)

    detail = worker._active_exit_order_guard(
        {"intraday_safety": {"exit_order_timeout_seconds": 2, "exit_order_cancel_confirm_seconds": 0}},
        [{"symbol": symbol, "side": "sell", "contracts": 1, "price": 0.8}],
        dry_run=False,
    )

    assert detail is not None
    assert detail["blocked"] is True
    assert detail.get("retry_allowed") is not True
    assert detail["error"] == "exit_watchdog_cancel_unconfirmed"
