"""Local research archiver, deliberately independent of order and worker control."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from api.services.qqq_daily_research_calendar import (
    ARCHIVE_GRACE_MINUTES, NY, completed_sessions, latest_completed_session,
    parse_session_date, session_bounds, utc_now,
)

log = logging.getLogger(__name__)
_OWNER = re.compile(r"[a-z0-9][a-z0-9_-]{2,79}\Z")
_LOCK = threading.RLock()
_STOP = threading.Event()
_THREAD: threading.Thread | None = None
_RUNTIME: dict[str, Any] = {"last_checked_at": None, "last_error": None}

# The first archive is useful soon after the regular-session close.  A later,
# once-only refresh captures delayed local evidence (for example post-close
# position-safety observations) without changing the immutable archive model.
FINALIZATION_GRACE_MINUTES = 180
ARCHIVE_CATCH_UP_LIMIT_PER_PASS = 5


def research_root(root: Path | None = None) -> Path:
    return Path(root or os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2]).resolve()


def _settings_path(root: Path, owner_id: str) -> Path:
    if not _OWNER.fullmatch(owner_id) or owner_id in {"admin", "root", "system", "null", "undefined"}:
        raise ValueError("invalid_owner_id")
    return root / "data" / "owners" / owner_id / "qqq_0dte" / "daily_research" / "automation.json"


def _read_settings(root: Path, owner_id: str) -> dict[str, Any]:
    path = _settings_path(root, owner_id)
    if not path.exists():
        return {"enabled": True}
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict) or not isinstance(value.get("enabled", True), bool):
        raise ValueError("invalid_research_automation_settings")
    return value


def _write_settings(root: Path, owner_id: str, settings: dict[str, Any]) -> None:
    path = _settings_path(root, owner_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".automation.{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _next_due(now: datetime) -> str:
    day = now.astimezone(NY).date()
    for _ in range(40):
        bounds = session_bounds(day)
        if bounds:
            due = bounds[1] + timedelta(minutes=ARCHIVE_GRACE_MINUTES)
            if due > now:
                return due.isoformat()
        day += timedelta(days=1)
    raise ValueError("next_session_unavailable")


def _finalization_due(day: str) -> datetime:
    bounds = session_bounds(day)
    if bounds is None:
        raise ValueError("not_a_trading_session")
    return bounds[1] + timedelta(minutes=FINALIZATION_GRACE_MINUTES)


def _next_finalization_due(now: datetime) -> str:
    day = now.astimezone(NY).date()
    for _ in range(40):
        bounds = session_bounds(day)
        if bounds:
            due = bounds[1] + timedelta(minutes=FINALIZATION_GRACE_MINUTES)
            if due > now:
                return due.isoformat()
        day += timedelta(days=1)
    raise ValueError("next_session_unavailable")


def _due_finalization_days(settings: dict[str, Any], *, latest: str, now: datetime) -> list[str]:
    """Return the next bounded run of sessions awaiting their one EOD refresh."""
    previous = settings.get("last_finalized_session")
    start = (
        parse_session_date(previous) + timedelta(days=1)
        if previous
        else parse_session_date(settings["first_session_date"])
    )
    # Match the archive catch-up window before asking the calendar to expand
    # dates. A local API returning after a long outage must make bounded
    # progress instead of failing its entire first pass on a >366-day range.
    end = min(parse_session_date(latest), start + timedelta(days=30))
    if start > end:
        return []
    return [
        day
        for day in completed_sessions(start, end)
        if now >= _finalization_due(day)
    ][:ARCHIVE_CATCH_UP_LIMIT_PER_PASS]


def automation_status(*, owner_id: str, root: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    base = research_root(root)
    try:
        settings = _read_settings(base, owner_id)
    except (OSError, ValueError):
        settings = {"enabled": False, "last_error": "invalid_research_automation_settings"}
    current = utc_now(now)
    return {
        "enabled": settings.get("enabled", True),
        "running": bool(_THREAD and _THREAD.is_alive()),
        "schedule": "session_close_plus_20_minutes",
        "finalization_schedule": f"session_close_plus_{FINALIZATION_GRACE_MINUTES}_minutes_once",
        "timezone": "America/New_York",
        "requires_local_api": True,
        "next_due_at": _next_due(current),
        "next_finalization_due_at": _next_finalization_due(current),
        "last_archived_session": settings.get("last_archived_session"),
        "last_finalized_session": settings.get("last_finalized_session"),
        "last_finalized_at": settings.get("last_finalized_at"),
        "last_checked_at": settings.get("last_checked_at"),
        "last_error": settings.get("last_error"),
        "last_data_refresh": settings.get("last_data_refresh"),
        "latest_completed_session": latest_completed_session(current),
        "catch_up_limit_per_pass": ARCHIVE_CATCH_UP_LIMIT_PER_PASS,
    }


def configure_automation(*, owner_id: str, enabled: bool, root: Path | None = None) -> dict[str, Any]:
    if not isinstance(enabled, bool):
        raise ValueError("enabled_must_be_boolean")
    base = research_root(root)
    with _LOCK:
        try:
            settings = _read_settings(base, owner_id)
        except (OSError, ValueError):
            settings = {}
        settings.update(enabled=enabled, updated_at=datetime.now(timezone.utc).isoformat())
        # Begin with the most recent closed session; manual archives handle older history.
        settings.setdefault("first_session_date", latest_completed_session())
        _write_settings(base, owner_id, settings)
    return automation_status(owner_id=owner_id, root=base)


def _owners(root: Path) -> list[str]:
    base = root / "data" / "owners"
    if not base.is_dir():
        return []
    owners = []
    for path in base.iterdir():
        if not path.is_dir() or path.is_symlink() or not _OWNER.fullmatch(path.name):
            continue
        if (path / "qqq_0dte").is_dir():
            owners.append(path.name)
            continue
        for manifest in (path / "worker_instances").glob("*/instance.json"):
            try:
                row = json.loads(manifest.read_text(encoding="utf-8-sig"))
                if row.get("worker_type") == "qqq_0dte" and row.get("owner_id") == path.name:
                    owners.append(path.name)
                    break
            except (OSError, ValueError, AttributeError):
                continue
    return sorted(set(owners))


def run_due_archives(*, root: Path | None = None, now: datetime | None = None, owner_ids: list[str] | None = None, refresh_inputs: bool = True) -> dict[str, Any]:
    from api.services.qqq_daily_research_service import archive_daily_research

    base, current = research_root(root), utc_now(now)
    latest = latest_completed_session(current)
    results: list[dict[str, Any]] = []
    for owner in owner_ids if owner_ids is not None else _owners(base):
        settings = None
        try:
            with _LOCK:
                settings = _read_settings(base, owner)
                if not settings.get("enabled", True):
                    continue
                settings.setdefault("first_session_date", latest)
                previous = settings.get("last_archived_session")
                start = (parse_session_date(previous) + timedelta(days=1)).isoformat() if previous else settings["first_session_date"]
                # Catch-up stays bounded even if the local API was offline for a year.
                end = min(parse_session_date(latest), parse_session_date(start) + timedelta(days=30)).isoformat()
                days = completed_sessions(start, end)[:ARCHIVE_CATCH_UP_LIMIT_PER_PASS] if start <= end else []
                finalization_days = _due_finalization_days(settings, latest=latest, now=current)
                settings["last_checked_at"] = current.isoformat()
                input_days = sorted(set([*days, *finalization_days]))
                if input_days and refresh_inputs:
                    from api.services.qqq_daily_research_capture import refresh_underlying_inputs

                    for input_day in input_days:
                        settings["last_data_refresh"] = refresh_underlying_inputs(
                            owner_id=owner,
                            session_date=input_day,
                            root=base,
                            now=current,
                        )
                archived_set = set(days)
                for day in finalization_days:
                    # A catch-up archive built after its finalization deadline
                    # already contains all locally available evidence. Avoid a
                    # redundant rebuild while still recording its final state.
                    if day not in archived_set:
                        archive_daily_research(root=base, owner_id=owner, session_date=day, now=current, refresh=True)
                for day in days:
                    archive_daily_research(root=base, owner_id=owner, session_date=day, now=current)
                    settings["last_archived_session"] = day
                    _write_settings(base, owner, settings)
                for day in finalization_days:
                    settings["last_finalized_session"] = day
                    settings["last_finalized_at"] = current.isoformat()
                    _write_settings(base, owner, settings)
                settings["last_error"] = None
                _write_settings(base, owner, settings)
                results.append({"owner_id": owner, "archived_dates": days, "finalized_dates": finalization_days, "ok": True})
        except Exception:
            # An unreadable owner or failed state write must not stop other owners.
            log.exception("Daily research archive failed")
            error = "daily_research_archive_failed"
            if settings is not None:
                settings["last_error"] = error
                try:
                    with _LOCK:
                        _write_settings(base, owner, settings)
                except (OSError, ValueError):
                    pass
            results.append({"owner_id": owner, "ok": False, "error": error})
    return {"ok": all(row["ok"] for row in results), "checked_at": current.isoformat(), "items": results}


def _loop(root: Path) -> None:
    while not _STOP.is_set():
        try:
            result = run_due_archives(root=root)
            _RUNTIME.update(last_checked_at=result["checked_at"], last_error=None if result["ok"] else "daily_research_archive_failed")
        except Exception:
            log.exception("Daily research scheduler pass failed")
            _RUNTIME["last_error"] = "daily_research_scheduler_failed"
        _STOP.wait(60)


def start_scheduler(root: Path | None = None) -> None:
    global _THREAD
    if os.getenv("QQQ_DAILY_RESEARCH_AUTOSTART", "true").lower() in {"0", "false", "off", "no"}:
        return
    with _LOCK:
        if _THREAD and _THREAD.is_alive():
            return
        _STOP.clear()
        _THREAD = threading.Thread(target=_loop, args=(research_root(root),), name="qqq-daily-research", daemon=True)
        _THREAD.start()


def stop_scheduler() -> None:
    _STOP.set()
