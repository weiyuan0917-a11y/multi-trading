from datetime import datetime, timezone

from api.factor_lab_worker import completed_market_sessions, market_session_state, run_paper_worker_once

import threading
import pytest
from api.factor_lab_worker import FactorLabWorkerError, PaperWorkerScheduler, validate_quotes


def test_worker_holds_outside_market_session() -> None:
    now = datetime(2026, 9, 13, 15, 0, tzinfo=timezone.utc)  # Sunday in New York
    out = run_paper_worker_once(market="us", handoffs=[{"market": "us", "mode": "paper", "status": "queued"}], consume=lambda _: {"status": "bad"}, now=now)
    assert out["status"] == "outside_market_session"
    assert out["consumed"] == 0


def test_worker_consumes_only_queued_paper_handoffs() -> None:
    now = datetime(2026, 9, 14, 15, 0, tzinfo=timezone.utc)  # Monday, 11:00 New York
    seen = []
    out = run_paper_worker_once(
        market="us",
        handoffs=[
            {"market": "us", "mode": "paper", "status": "queued", "handoff_id": "one"},
            {"market": "us", "mode": "live", "status": "queued", "handoff_id": "two"},
        ],
        consume=lambda handoff: seen.append(handoff["handoff_id"]) or {"status": "reconciled"},
        now=now,
    )
    assert out["status"] == "completed"
    assert seen == ["one"]
    assert out["consumed"] == 1


def test_market_session_has_explicit_timezone_and_session_flag() -> None:
    state = market_session_state("cn", now=datetime(2026, 9, 14, 3, 0, tzinfo=timezone.utc))
    assert state["timezone"] == "Asia/Shanghai"
    assert state["in_session"] is True


def test_completed_sessions_excludes_current_unclosed_session_and_weekends():
    before_close = completed_market_sessions("us", after_date="2026-09-17", now=datetime(2026, 9, 18, 15, 0, tzinfo=timezone.utc))
    assert before_close == []
    after_close = completed_market_sessions("us", after_date="2026-09-17", now=datetime(2026, 9, 19, 15, 0, tzinfo=timezone.utc))
    assert [row["date"] for row in after_close] == ["2026-09-18"]


@pytest.mark.parametrize("market,stamp", [
    ("us", "2026-09-07T15:00:00+00:00"),
    ("cn", "2026-10-01T03:00:00+00:00"),
    ("hk", "2026-09-14T04:30:00+00:00"),
    ("cn", "2026-09-14T04:00:00+00:00"),
    ("us", "2026-11-27T19:00:00+00:00"),
])
def test_calendar_rejects_holiday_lunch_and_early_close(market, stamp):
    state = market_session_state(market, now=datetime.fromisoformat(stamp))
    assert not state["calendar_error"]
    assert state["in_session"] is False


def test_restart_never_replays_superseded_portfolios():
    rows = [{"market": "us", "mode": "paper", "status": "queued", "handoff_id": str(i), "created_at": f"2026-09-{i:02d}"} for i in (1, 2)]
    def forbidden(_):
        raise AssertionError("already consumed latest batch must suppress older batch")
    result = run_paper_worker_once(market="us", handoffs=rows, consume=forbidden, force=True, processed_ids={"2"})
    assert result["consumed"] == 0
    assert result["skipped"] == 2
    assert result["superseded"] == ["1"]


def test_scan_reports_consumer_failure_and_duplicates_honestly():
    rows = [{"market": "us", "mode": "paper", "status": "queued", "handoff_id": "1"}]
    def failed(_):
        raise ValueError("stale_quote")
    result = run_paper_worker_once(market="us", handoffs=rows, consume=failed, force=True)
    assert result["status"] == "error" and not result["ok"]
    assert result["consumed"] == 0
    result = run_paper_worker_once(market="us", handoffs=rows, consume=lambda _: {"ok": True, "duplicate": True}, force=True)
    assert result["consumed"] == 0 and result["skipped"] == 1


@pytest.mark.parametrize("override", [
    {"price": float("nan")}, {"price": float("inf")}, {"lot_size": 0},
    {"timestamp": "2026-09-14T14:00:00+00:00"},
    {"timestamp": "2026-09-14T16:00:00+00:00"}, {"timestamp": "2026-09-14T15:00:00"},
])
def test_quote_validation_fails_closed(override):
    row = {"price": 100, "lot_size": 1, "timestamp": "2026-09-14T15:00:00+00:00", **override}
    with pytest.raises(FactorLabWorkerError):
        validate_quotes({"AAPL.US": row}, ["AAPL.US"], now=datetime(2026, 9, 14, 15, tzinfo=timezone.utc), max_age_seconds=120)


def test_scheduler_stop_and_recreate_preserve_report(tmp_path):
    called = threading.Event()
    worker = None
    def run(_):
        worker.record({"ok": True, "status": "completed", "consumed": 0})
        called.set()
    worker = PaperWorkerScheduler(tmp_path, run)
    worker.start({"interval_seconds": 10, "market": "us"})
    try:
        assert called.wait(3)
        first_thread = worker.thread
        worker.start({"interval_seconds": 10, "market": "us"})
        assert worker.thread is first_thread
    finally:
        worker.stop()
        worker.thread.join(3)
    assert not worker.status()["running"]
    recreated = PaperWorkerScheduler(tmp_path, run)
    assert recreated.status()["report"]["status"] == "completed"
    assert not recreated.status()["running"]
