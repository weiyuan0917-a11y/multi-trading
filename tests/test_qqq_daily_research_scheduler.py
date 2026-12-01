from datetime import datetime

import pytest

from api.services.qqq_daily_research_calendar import latest_completed_session, session_bounds
from api.services import qqq_daily_research_scheduler as scheduler


@pytest.fixture(autouse=True)
def no_market_requests(monkeypatch):
    from api.services import qqq_daily_research_capture as capture

    monkeypatch.setattr(capture, "refresh_underlying_inputs", lambda **kw: {"status": "test_local_only"})


def test_calendar_holiday_half_day_dst_and_archive_delay():
    assert session_bounds("2026-09-07") is None
    assert session_bounds("2026-09-19") is None
    assert session_bounds("2026-11-27")[1].hour == 13
    assert session_bounds("2026-03-06")[0].utcoffset().total_seconds() == -5 * 3600
    assert session_bounds("2026-03-09")[0].utcoffset().total_seconds() == -4 * 3600
    assert latest_completed_session(datetime.fromisoformat("2026-11-27T13:19:59-05:00")) == "2026-11-25"
    assert latest_completed_session(datetime.fromisoformat("2026-11-27T13:20:00-05:00")) == "2026-11-27"
    with pytest.raises(ValueError):
        session_bounds("../2026-09-17")


def test_scheduler_is_idempotent_keeps_no_data_days_and_catches_up(tmp_path, monkeypatch):
    from api.services import qqq_daily_research_service as research

    calls = []
    monkeypatch.setattr(research, "archive_daily_research", lambda **kw: calls.append((kw["owner_id"], kw["session_date"])))
    (tmp_path / "data" / "owners" / "alice" / "qqq_0dte").mkdir(parents=True)
    before = datetime.fromisoformat("2026-09-17T16:19:00-04:00")
    after = datetime.fromisoformat("2026-09-17T16:20:00-04:00")
    scheduler.run_due_archives(root=tmp_path, now=before)
    assert calls == [("alice", "2026-09-16")]
    scheduler.run_due_archives(root=tmp_path, now=after)
    scheduler.run_due_archives(root=tmp_path, now=after)
    assert calls == [("alice", "2026-09-16"), ("alice", "2026-09-17")]
    # Missing market data does not remove a real trading day from the study.
    scheduler.run_due_archives(root=tmp_path, now=datetime.fromisoformat("2026-09-22T16:21:00-04:00"))
    assert calls[-3:] == [("alice", "2026-09-18"), ("alice", "2026-09-21"), ("alice", "2026-09-22")]


def test_scheduler_finalizes_once_after_settle_window_and_refreshes_inputs(tmp_path, monkeypatch):
    from api.services import qqq_daily_research_service as research
    from api.services import qqq_daily_research_capture as capture

    archive_calls = []
    refresh_calls = []
    monkeypatch.setattr(
        research,
        "archive_daily_research",
        lambda **kw: archive_calls.append((kw["session_date"], bool(kw.get("refresh")))) or {"ok": True},
    )
    monkeypatch.setattr(
        capture,
        "refresh_underlying_inputs",
        lambda **kw: refresh_calls.append(kw["session_date"]) or {"status": "test_local_only"},
    )
    (tmp_path / "data" / "owners" / "alice" / "qqq_0dte").mkdir(parents=True)

    provisional = datetime.fromisoformat("2026-09-17T16:20:00-04:00")
    scheduler.run_due_archives(root=tmp_path, now=provisional)
    assert archive_calls == [("2026-09-17", False)]
    assert refresh_calls == ["2026-09-17"]

    before_finalization = datetime.fromisoformat("2026-09-17T18:59:00-04:00")
    scheduler.run_due_archives(root=tmp_path, now=before_finalization)
    assert archive_calls == [("2026-09-17", False)]

    finalization = datetime.fromisoformat("2026-09-17T19:00:00-04:00")
    result = scheduler.run_due_archives(root=tmp_path, now=finalization)
    assert archive_calls == [("2026-09-17", False), ("2026-09-17", True)]
    assert refresh_calls == ["2026-09-17", "2026-09-17"]
    assert result["items"] == [{"owner_id": "alice", "archived_dates": [], "finalized_dates": ["2026-09-17"], "ok": True}]

    scheduler.run_due_archives(root=tmp_path, now=datetime.fromisoformat("2026-09-17T19:01:00-04:00"))
    assert archive_calls == [("2026-09-17", False), ("2026-09-17", True)]
    status = scheduler.automation_status(root=tmp_path, owner_id="alice", now=finalization)
    assert status["last_finalized_session"] == "2026-09-17"
    assert status["finalization_schedule"] == "session_close_plus_180_minutes_once"


def test_scheduler_failure_is_retryable_and_disabled_owner_is_untouched(tmp_path, monkeypatch):
    from api.services import qqq_daily_research_service as research

    calls = []
    def archive(**kw):
        calls.append(kw["owner_id"])
        if kw["owner_id"] == "alice":
            raise OSError("private account details")
    monkeypatch.setattr(research, "archive_daily_research", archive)
    scheduler._write_settings(tmp_path, "carol", {"enabled": False})
    now = datetime.fromisoformat("2026-09-17T17:00:00-04:00")
    result = scheduler.run_due_archives(root=tmp_path, now=now, owner_ids=["alice", "bobby", "carol"])
    assert result["ok"] is False
    assert calls == ["alice", "bobby"]
    assert scheduler.automation_status(root=tmp_path, owner_id="alice", now=now)["last_archived_session"] is None
    assert scheduler.automation_status(root=tmp_path, owner_id="bobby", now=now)["last_archived_session"] == "2026-09-17"
    assert "private account" not in str(result)


def test_scheduler_bounds_long_offline_catchup(tmp_path, monkeypatch):
    from api.services import qqq_daily_research_service as research

    calls = []
    monkeypatch.setattr(research, "archive_daily_research", lambda **kw: calls.append(kw["session_date"]))
    scheduler._write_settings(tmp_path, "alice", {"enabled": True, "first_session_date": "2025-01-02"})
    scheduler.run_due_archives(root=tmp_path, now=datetime.fromisoformat("2026-09-17T17:00:00-04:00"), owner_ids=["alice"])
    assert len(calls) == 5
    assert calls[0] == "2025-01-02"


def test_corrupt_owner_settings_do_not_block_other_owners_or_report_listing(tmp_path, monkeypatch):
    from api.services import qqq_daily_research_service as research

    path = scheduler._settings_path(tmp_path, "alice")
    path.parent.mkdir(parents=True)
    path.write_text("{broken-json", encoding="utf-8")
    calls = []
    monkeypatch.setattr(research, "archive_daily_research", lambda **kw: calls.append(kw["owner_id"]))
    now = datetime.fromisoformat("2026-09-17T17:00:00-04:00")
    result = scheduler.run_due_archives(root=tmp_path, now=now, owner_ids=["alice", "bobby"])
    assert result["ok"] is False
    assert calls == ["bobby"]
    status = scheduler.automation_status(owner_id="alice", root=tmp_path, now=now)
    assert status["last_error"] == "invalid_research_automation_settings"
    assert status["enabled"] is False


def test_failed_owner_state_write_does_not_block_other_owners(tmp_path, monkeypatch):
    from api.services import qqq_daily_research_service as research

    calls = []
    monkeypatch.setattr(research, "archive_daily_research", lambda **kw: calls.append(kw["owner_id"]))
    original = scheduler._write_settings
    def write(root, owner_id, settings):
        if owner_id == "alice":
            raise OSError("disk failure")
        original(root, owner_id, settings)
    monkeypatch.setattr(scheduler, "_write_settings", write)
    result = scheduler.run_due_archives(root=tmp_path, now=datetime.fromisoformat("2026-09-17T17:00:00-04:00"), owner_ids=["alice", "bobby"])
    assert result["ok"] is False
    assert calls == ["alice", "bobby"]
