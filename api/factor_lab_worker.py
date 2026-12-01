from __future__ import annotations

import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd
from filelock import FileLock, Timeout

from api.factor_lab_paper import FactorLabPaperLedgerStore
from api.factor_lab_quotes import validate_quote_prices


class FactorLabWorkerError(ValueError):
    pass


_MARKET_TZ = {"us": ZoneInfo("America/New_York"), "hk": ZoneInfo("Asia/Hong_Kong"), "cn": ZoneInfo("Asia/Shanghai")}
_CALENDARS = {"us": "XNYS", "hk": "XHKG", "cn": "XSHG"}


def market_session_state(market: str, *, now: datetime | None = None) -> dict[str, Any]:
    key = str(market or "").strip().lower()
    if key not in _MARKET_TZ:
        raise FactorLabWorkerError("invalid_market")
    current = (now or datetime.now(timezone.utc)).astimezone(_MARKET_TZ[key])
    is_weekday = current.weekday() < 5
    try:
        calendar = xcals.get_calendar(_CALENDARS[key])
        in_session = calendar.is_open_on_minute(pd.Timestamp(current).floor("min"))
        error = None
    except Exception as exc:
        in_session, error = False, str(exc)
    return {"market": key, "timezone": str(_MARKET_TZ[key]), "local_time": current.isoformat(), "is_weekday": is_weekday, "in_session": bool(in_session), "calendar_error": error}


def completed_market_sessions(
    market: str,
    *,
    after_date: str | date,
    now: datetime | None = None,
    close_delay_minutes: int = 15,
) -> list[dict[str, str]]:
    """Return sessions whose official close has passed, excluding the current partial session."""
    key = str(market or "").strip().lower()
    if key not in _MARKET_TZ:
        raise FactorLabWorkerError("invalid_market")
    try:
        start = date.fromisoformat(str(after_date)) + timedelta(days=1)
    except (TypeError, ValueError) as exc:
        raise FactorLabWorkerError("paper_backfill_start_date_invalid") from exc
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)
    end = current.astimezone(_MARKET_TZ[key]).date()
    if start > end:
        return []
    try:
        calendar = xcals.get_calendar(_CALENDARS[key])
        sessions = calendar.sessions_in_range(pd.Timestamp(start), pd.Timestamp(end))
        rows = []
        for session in sessions:
            closed_at = calendar.session_close(session).to_pydatetime().astimezone(timezone.utc)
            if current < closed_at + timedelta(minutes=max(0, int(close_delay_minutes))):
                continue
            rows.append({"date": closed_at.astimezone(_MARKET_TZ[key]).date().isoformat(), "as_of": closed_at.isoformat()})
        return rows
    except Exception as exc:
        raise FactorLabWorkerError("paper_backfill_calendar_unavailable") from exc


def validate_quotes(quotes: dict[str, dict[str, Any]], symbols: list[str], *, now: datetime, max_age_seconds: int) -> tuple[dict[str, float], dict[str, int]]:
    try:
        prices, _ = validate_quote_prices(quotes, symbols, now=now, max_age_seconds=max_age_seconds)
    except ValueError as exc:
        raise FactorLabWorkerError(str(exc)) from exc
    lots = {}
    for symbol in symbols:
        row = quotes.get(symbol) or {}
        try:
            lot = int(row["lot_size"])
            if lot <= 0:
                raise ValueError()
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise FactorLabWorkerError(f"quote_missing_stale_or_invalid:{symbol}") from exc
        lots[symbol] = lot
    return prices, lots


def run_paper_worker_once(
    *,
    market: str,
    handoffs: list[dict[str, Any]],
    consume: Callable[[dict[str, Any]], dict[str, Any]],
    now: datetime | None = None,
    force: bool = False,
    processed_ids: set[str] | None = None,
) -> dict[str, Any]:
    session = market_session_state(market, now=now)
    if not force and not session["in_session"]:
        return {"ok": True, "status": "outside_market_session", "session": session, "scanned": len(handoffs), "consumed": 0, "skipped": len(handoffs), "results": []}
    results: list[dict[str, Any]] = []
    consumed = 0
    skipped = 0
    errors = 0
    blocked = 0
    eligible = []
    for handoff in handoffs:
        if not isinstance(handoff, dict) or str(handoff.get("market") or "").lower() != str(market).lower():
            skipped += 1
            continue
        if str(handoff.get("mode") or "") != "paper":
            skipped += 1
            continue
        eligible.append(handoff)
    # A newer full-portfolio target supersedes older targets, even if it was
    # already consumed. Never replay an old portfolio after a restart.
    eligible.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    superseded = [row.get("handoff_id") for row in eligible[1:]]
    skipped += len(superseded)
    for handoff in eligible[:1]:
        if handoff.get("handoff_id") in (processed_ids or set()) or handoff.get("status") not in {"queued", "partial"}:
            skipped += 1
            continue
        try:
            result = consume(handoff)
            results.append(result)
            if result.get("duplicate"):
                skipped += 1
            elif result.get("status") == "risk_blocked":
                blocked += 1
            elif result.get("ok") is False:
                errors += 1
            else:
                consumed += 1
        except Exception as exc:
            errors += 1
            results.append({"handoff_id": handoff.get("handoff_id"), "status": "error", "error": str(exc)})
    return {"ok": errors == 0, "status": "error" if errors else "risk_blocked" if blocked else "completed", "session": session, "scanned": len(handoffs), "consumed": consumed, "skipped": skipped, "blocked": blocked, "errors": errors, "superseded": superseded, "results": results}


class PaperWorkerScheduler:
    """API-owned polling thread. Ledger files, not thread memory, track fills."""

    def __init__(self, root: Path, run: Callable[[dict[str, Any]], dict[str, Any]]):
        self.root, self.run = Path(root), run
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.guard = threading.RLock()
        self.config_path = self.root / "paper_worker_config.json"
        self.report_path = self.root / "paper_worker_report.json"
        self.lease = FileLock(str(self.root / "paper_worker_scheduler.lock"), timeout=0, thread_local=False)

    def status(self) -> dict[str, Any]:
        running = bool(self.thread and self.thread.is_alive())
        if not running and self.root.exists():
            try:
                with FileLock(str(self.root / "paper_worker_scheduler.lock"), timeout=0):
                    pass
            except Timeout:
                running = True
        return {"ok": True, "running": running,
                "config": FactorLabPaperLedgerStore._read_json(self.config_path) or {},
                "report": FactorLabPaperLedgerStore._read_json(self.report_path) or {}}

    def record(self, report: dict[str, Any]) -> dict[str, Any]:
        report = {**report, "updated_at": datetime.now(timezone.utc).isoformat(), "mode": "paper"}
        self.root.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self.root / "paper_worker_report.lock"), timeout=10):
            FactorLabPaperLedgerStore._write_json(self.report_path, report)
        return report

    def start(self, config: dict[str, Any]) -> dict[str, Any]:
        with self.guard:
            if self.thread and self.thread.is_alive():
                return self.status()
            self.root.mkdir(parents=True, exist_ok=True)
            try:
                self.lease.acquire()
            except Timeout:
                return self.status()
            try:
                FactorLabPaperLedgerStore._write_json(self.config_path, {**config, "enabled": True})
                self.stop_event.clear()
                self.thread = threading.Thread(target=self._loop, args=(config,), name="factor-paper-worker", daemon=True)
                self.thread.start()
            except Exception:
                self.lease.release()
                raise
            return self.status()

    def stop(self) -> dict[str, Any]:
        with self.guard:
            self.stop_event.set()
            config = FactorLabPaperLedgerStore._read_json(self.config_path) or {}
            FactorLabPaperLedgerStore._write_json(self.config_path, {**config, "enabled": False})
            return self.status()

    def _loop(self, config: dict[str, Any]) -> None:
        # OS-backed lock is released on crash. A second API process cannot
        # start another scheduler against this owner's portfolio.
        try:
            while not self.stop_event.is_set():
                saved = FactorLabPaperLedgerStore._read_json(self.config_path) or {}
                if not saved.get("enabled"):
                    break
                try:
                    self.run(config)
                except Exception as exc:
                    self.record({"ok": False, "status": "error", "error": str(exc)})
                self.stop_event.wait(max(10, int(config.get("interval_seconds", 60))))
        finally:
            self.lease.release()
