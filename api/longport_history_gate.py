"""Cross-process priority gate for LongPort history requests.

History workers and API processes can run separately, so an in-memory queue
cannot coordinate broker concurrency. This small SQLite queue shares tickets
and priorities across local processes. Active tickets are tied to a PID and
are reclaimed after a process exits.
"""

from __future__ import annotations

import os
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4

PRIORITY_HIGH = 100
PRIORITY_NORMAL = 50
PRIORITY_LOW = 10

_prio_ctx: ContextVar[int] = ContextVar("longport_history_fetch_priority", default=PRIORITY_NORMAL)
_MAX_SLOTS = max(1, int(os.getenv("LONGPORT_HISTORY_MAX_CONCURRENCY", "2")))
_LOW_YIELD_MS = max(0, int(os.getenv("LONGPORT_HISTORY_LOW_YIELD_MS", "250")))
_DB_TIMEOUT_SECONDS = max(1.0, float(os.getenv("LONGPORT_HISTORY_GATE_DB_TIMEOUT_SECONDS", "5")))
_HELD_TICKETS = threading.local()


def _db_path() -> Path:
    configured = str(os.getenv("LONGPORT_HISTORY_GATE_DB_PATH", "")).strip()
    if configured:
        return Path(configured).expanduser().resolve()
    root = Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[1]).resolve()
    return root / "data" / "option_quotes" / "longport_history_gate.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=_DB_TIMEOUT_SECONDS, isolation_level=None)
    connection.execute(f"PRAGMA busy_timeout={int(_DB_TIMEOUT_SECONDS * 1000)}")
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS history_gate_tickets (
            ticket TEXT PRIMARY KEY,
            priority INTEGER NOT NULL,
            enqueued_at REAL NOT NULL,
            process_id INTEGER NOT NULL,
            state TEXT NOT NULL CHECK(state IN ('waiting', 'active'))
        )"""
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS history_gate_config (config_key TEXT PRIMARY KEY, config_value INTEGER NOT NULL)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO history_gate_config(config_key, config_value) VALUES ('max_slots', ?)",
        (_MAX_SLOTS,),
    )
    return connection


def _pid_alive(process_id: int) -> bool:
    if process_id <= 0:
        return False
    if process_id == os.getpid():
        return True
    if os.name == "nt":
        return _windows_process_alive(process_id)
    try:
        os.kill(process_id, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        if getattr(exc, "winerror", None) in {3, 87}:
            return False
        # An indeterminate probe must not free a possibly active slot.
        return True


def _windows_process_alive(process_id: int) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, process_id)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = ctypes.get_last_error()
        if error in {6, 87, 1168}:  # invalid handle/parameter or not found
            return False
        return True
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True
        return exit_code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _held() -> list[str]:
    tickets = getattr(_HELD_TICKETS, "tickets", None)
    if tickets is None:
        tickets = []
        _HELD_TICKETS.tickets = tickets
    return tickets


def current_priority() -> int:
    return int(_prio_ctx.get())


@contextmanager
def longport_history_priority(priority: int):
    tok = _prio_ctx.set(int(priority))
    try:
        yield
    finally:
        _prio_ctx.reset(tok)


def coalesce_priority_param(raw: str | None) -> int | None:
    """Parse a priority query value; unknown values retain the current one."""
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if value in ("high", "h", "worker", "scan", "auto_trader", "autotrader"):
        return PRIORITY_HIGH
    if value in ("low", "l", "research", "backtest"):
        return PRIORITY_LOW
    if value in ("normal", "n", "default", "medium"):
        return PRIORITY_NORMAL
    try:
        return max(0, min(200, int(value)))
    except ValueError:
        return None


@contextmanager
def using_priority_param(raw: str | None):
    priority = coalesce_priority_param(raw)
    if priority is None:
        yield
        return
    with longport_history_priority(priority):
        yield


def _remove_ticket(ticket: str) -> None:
    last_error: Exception | None = None
    for attempt in range(5):
        try:
            connection = _connect()
            try:
                connection.execute("DELETE FROM history_gate_tickets WHERE ticket=? AND process_id=?", (ticket, os.getpid()))
            finally:
                connection.close()
            return
        except (OSError, sqlite3.Error) as exc:
            last_error = exc
            time.sleep(0.02 * (attempt + 1))
    logging.getLogger(__name__).error(
        "Could not release LongPort history gate ticket %s after retries: %s",
        ticket,
        last_error,
    )


def acquire_history_slot(timeout: float = 25.0) -> bool:
    """Acquire a shared slot; higher-priority waiting requests go first."""
    priority = int(_prio_ctx.get())
    if priority <= PRIORITY_LOW and _LOW_YIELD_MS > 0:
        time.sleep(_LOW_YIELD_MS / 1000.0)
    deadline = time.monotonic() + max(0.5, float(timeout))
    ticket = uuid4().hex
    acquired = False
    try:
        connection = _connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO history_gate_tickets(ticket, priority, enqueued_at, process_id, state) VALUES (?, ?, ?, ?, 'waiting')",
                (ticket, priority, time.time(), os.getpid()),
            )
            connection.commit()
        finally:
            connection.close()
        _held().append(ticket)

        while time.monotonic() < deadline:
            connection = _connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                rows = connection.execute(
                    "SELECT ticket, priority, enqueued_at, process_id, state FROM history_gate_tickets"
                ).fetchall()
                stale = [str(row[0]) for row in rows if not _pid_alive(int(row[3]))]
                if stale:
                    connection.executemany("DELETE FROM history_gate_tickets WHERE ticket=?", ((item,) for item in stale))
                    rows = [row for row in rows if str(row[0]) not in set(stale)]
                active_count = sum(1 for row in rows if row[4] == "active")
                configured_slots = connection.execute(
                    "SELECT config_value FROM history_gate_config WHERE config_key='max_slots'"
                ).fetchone()
                max_slots = max(1, int(configured_slots[0])) if configured_slots else _MAX_SLOTS
                waiting = sorted(
                    (row for row in rows if row[4] == "waiting"),
                    key=lambda row: (-int(row[1]), float(row[2]), str(row[0])),
                )
                if active_count < max_slots and waiting and str(waiting[0][0]) == ticket:
                    connection.execute("UPDATE history_gate_tickets SET state='active' WHERE ticket=?", (ticket,))
                    connection.commit()
                    acquired = True
                    return True
                connection.commit()
            finally:
                connection.close()
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        return False
    except (OSError, sqlite3.Error, ValueError):
        # Queue state is safety-critical: callers treat False as a busy gate
        # and must not bypass the shared concurrency limit.
        return False
    finally:
        if not acquired:
            held = _held()
            try:
                held.remove(ticket)
            except ValueError:
                pass
            _remove_ticket(ticket)


def release_history_slot() -> None:
    held = _held()
    if not held:
        return
    _remove_ticket(held.pop())
