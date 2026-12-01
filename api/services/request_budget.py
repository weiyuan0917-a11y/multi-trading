"""Small cross-process request budget used by broker market-data callers.

The collector and live workers can run in separate Python processes.  A
process-local sleep guard cannot coordinate those callers, so this module
stores only the next allowed wall-clock slot in a tiny SQLite database.  It
does not store credentials or quote data and fails open when the budget store
is unavailable; the caller records that condition in telemetry.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from contextvars import ContextVar
from threading import Lock
from typing import Any


ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
DEFAULT_BUDGET_PATH = os.path.join(ROOT, "data", "option_quotes", "shared_request_budget.sqlite3")
REQUEST_BUDGET_BYPASS: ContextVar[bool] = ContextVar("request_budget_bypass", default=False)


def _safe_float(value: Any, fallback: float) -> float:
    try:
        parsed = float(value)
        return parsed if parsed >= 0 else fallback
    except (TypeError, ValueError):
        return fallback


class SharedRequestBudget:
    """Coordinate a minimum request interval across local processes."""

    def __init__(
        self,
        *,
        path: str | None = None,
        provider: str | None = None,
        account_id: str | None = None,
        context: str | None = None,
        min_interval_seconds: float = 0.15,
        lock_timeout_seconds: float = 2.0,
    ) -> None:
        configured = str(path or os.getenv("MULTITRADING_SHARED_REQUEST_BUDGET_PATH") or DEFAULT_BUDGET_PATH).strip()
        self.path = os.path.abspath(configured)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.key = "|".join(
            (
                str(provider or "unknown").strip().lower() or "unknown",
                str(account_id or "unknown").strip().lower() or "unknown",
                str(context or "market_data").strip().lower() or "market_data",
            )
        )
        self.min_interval_seconds = max(0.0, _safe_float(min_interval_seconds, 0.15))
        self.lock_timeout_seconds = max(0.1, _safe_float(lock_timeout_seconds, 2.0))
        self._connection = sqlite3.connect(self.path, timeout=self.lock_timeout_seconds, check_same_thread=False)
        self._connection.execute("PRAGMA journal_mode=WAL")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute(f"PRAGMA busy_timeout={int(self.lock_timeout_seconds * 1000)}")
        self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS request_budget_slots (
              budget_key TEXT PRIMARY KEY,
              next_allowed_at REAL NOT NULL DEFAULT 0,
              updated_at REAL NOT NULL DEFAULT 0
            )
            """
        )
        self._connection.commit()
        self._lock = Lock()
        self.last_error: str | None = None

    def acquire(self) -> dict[str, Any]:
        """Reserve one slot and return wait/diagnostic information."""
        if self.min_interval_seconds <= 0:
            return {"wait_ms": 0.0, "budget_key": self.key, "error": None}
        waited = 0.0
        deadline = time.monotonic() + self.lock_timeout_seconds
        while True:
            try:
                with self._lock:
                    now = time.time()
                    self._connection.execute("BEGIN IMMEDIATE")
                    row = self._connection.execute(
                        "SELECT next_allowed_at FROM request_budget_slots WHERE budget_key = ?",
                        (self.key,),
                    ).fetchone()
                    next_allowed = float(row[0]) if row else 0.0
                    sleep_for = max(0.0, next_allowed - now)
                    if sleep_for <= 0:
                        slot = max(now, next_allowed)
                        new_next = slot + self.min_interval_seconds
                        self._connection.execute(
                            "INSERT INTO request_budget_slots(budget_key, next_allowed_at, updated_at) VALUES (?, ?, ?) "
                            "ON CONFLICT(budget_key) DO UPDATE SET next_allowed_at=excluded.next_allowed_at, updated_at=excluded.updated_at",
                            (self.key, new_next, now),
                        )
                        self._connection.commit()
                        self.last_error = None
                        return {"wait_ms": round(waited * 1000.0, 3), "budget_key": self.key, "error": None}
                    self._connection.rollback()
                if time.monotonic() >= deadline:
                    return {
                        "wait_ms": round(waited * 1000.0, 3),
                        "budget_key": self.key,
                        "error": "shared_request_budget_lock_timeout",
                    }
                pause = min(sleep_for, 0.25)
                time.sleep(pause)
                waited += pause
            except Exception as exc:  # pragma: no cover - defensive fail-open path
                try:
                    self._connection.rollback()
                except Exception:
                    pass
                self.last_error = f"{type(exc).__name__}:{exc}"
                return {"wait_ms": round(waited * 1000.0, 3), "budget_key": self.key, "error": self.last_error}

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:
            pass


__all__ = ["DEFAULT_BUDGET_PATH", "SharedRequestBudget"]
