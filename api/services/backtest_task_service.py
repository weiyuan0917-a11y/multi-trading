from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

_TASKS: dict[str, dict[str, Any]] = {}
_TASKS_LOCK = threading.RLock()
_ROOT = Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2]).resolve()
_STORE_PATH = _ROOT / "data" / "backtests" / "unified_backtests.json"
_KEEP_RAW_RESULT = str(os.getenv("MULTITRADING_BACKTEST_KEEP_RAW_RESULT") or "0").strip().lower() in {"1", "true", "yes", "on"}
_MAX_TASKS = max(1, int(os.getenv("MULTITRADING_BACKTEST_TASK_MAX_KEEP") or "500"))
_STORE_LOADED = False
_LOADED_STORE_KEY: str | None = None


def _store_json_path() -> Path:
    return Path(_STORE_PATH)


def _store_sqlite_path() -> Path:
    return _store_json_path().with_name("unified_backtests.sqlite3")


def _connect_store() -> sqlite3.Connection:
    path = _store_sqlite_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS backtest_tasks (
            task_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            task_json TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_backtest_tasks_created_at ON backtest_tasks(created_at DESC)")
    return conn


def _task_json(task: dict[str, Any]) -> str:
    return json.dumps(task, ensure_ascii=False, separators=(",", ":"), default=str)


def _upsert_sqlite_task(conn: sqlite3.Connection, task: dict[str, Any]) -> None:
    task_id = str(task.get("task_id") or "").strip()
    if not task_id:
        return
    created_at = str(task.get("created_at") or datetime.now(timezone.utc).isoformat())
    updated_at = str(task.get("completed_at") or created_at)
    conn.execute(
        """
        INSERT INTO backtest_tasks(task_id, kind, status, created_at, updated_at, task_json)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(task_id) DO UPDATE SET
            kind=excluded.kind,
            status=excluded.status,
            created_at=excluded.created_at,
            updated_at=excluded.updated_at,
            task_json=excluded.task_json
        """,
        (
            task_id,
            str(task.get("kind") or ""),
            str(task.get("status") or ""),
            created_at,
            updated_at,
            _task_json(task),
        ),
    )


def _prune_sqlite_tasks(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        DELETE FROM backtest_tasks
        WHERE task_id NOT IN (
            SELECT task_id FROM backtest_tasks ORDER BY created_at DESC LIMIT ?
        )
        """,
        (_MAX_TASKS,),
    )


def _load_sqlite_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT task_json FROM backtest_tasks ORDER BY created_at DESC LIMIT ?",
        (_MAX_TASKS,),
    ).fetchall()
    loaded: list[dict[str, Any]] = []
    for row in rows:
        try:
            task = json.loads(str(row["task_json"]))
        except Exception:
            continue
        if isinstance(task, dict) and task.get("task_id"):
            loaded.append(task)
    return loaded


def _import_legacy_json(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    path = _store_json_path()
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("tasks") if isinstance(data, dict) else []
        if not isinstance(rows, list):
            return []
        tasks = [row for row in rows if isinstance(row, dict) and row.get("task_id")]
        tasks = tasks[-_MAX_TASKS:]
        for task in tasks:
            _upsert_sqlite_task(conn, task)
        _prune_sqlite_tasks(conn)
        conn.commit()
        return tasks
    except Exception:
        return []


def _load_store_once() -> None:
    global _STORE_LOADED, _LOADED_STORE_KEY
    store_key = str(_store_json_path().resolve())
    with _TASKS_LOCK:
        if _STORE_LOADED and _LOADED_STORE_KEY == store_key and _TASKS:
            return
        if _LOADED_STORE_KEY != store_key:
            _TASKS.clear()
        _LOADED_STORE_KEY = store_key
        try:
            conn = _connect_store()
            try:
                tasks = _load_sqlite_rows(conn)
                if not tasks:
                    tasks = _import_legacy_json(conn)
                _TASKS.update({str(task["task_id"]): task for task in tasks})
            finally:
                conn.close()
        except Exception:
            # A legacy JSON read keeps old installations usable if SQLite is unavailable.
            try:
                path = _store_json_path()
                data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
                rows = data.get("tasks") if isinstance(data, dict) else []
                for row in rows[-_MAX_TASKS:] if isinstance(rows, list) else []:
                    if isinstance(row, dict) and row.get("task_id"):
                        _TASKS[str(row["task_id"])] = row
            except Exception:
                pass
        _STORE_LOADED = True


def _save_store(task: dict[str, Any] | None = None) -> None:
    """Persist one task incrementally; legacy JSON remains a read-only import source."""
    try:
        with _TASKS_LOCK:
            conn = _connect_store()
            try:
                if task is None:
                    for row in _TASKS.values():
                        _upsert_sqlite_task(conn, row)
                else:
                    _upsert_sqlite_task(conn, task)
                _prune_sqlite_tasks(conn)
                conn.commit()
            finally:
                conn.close()
    except Exception:
        # Preserve write compatibility for filesystems where SQLite cannot initialize.
        try:
            path = _store_json_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with _TASKS_LOCK:
                rows = sorted(_TASKS.values(), key=lambda x: str(x.get("created_at") or ""))[-_MAX_TASKS:]
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({"tasks": rows}, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
            tmp.replace(path)
        except Exception:
            pass


def normalize_backtest_result(
    *,
    task_id: str,
    kind: str,
    source_module: str,
    request: dict[str, Any],
    raw_result: dict[str, Any],
) -> dict[str, Any]:
    stats = raw_result.get("stats") if isinstance(raw_result.get("stats"), dict) else {}
    metrics = {
        "total_trades": stats.get("total_trades") or stats.get("closed_trades"),
        "closed_trades": stats.get("closed_trades"),
        "win_rate_pct": stats.get("win_rate_pct"),
        "total_net_pnl": stats.get("total_net_pnl"),
        "total_return_pct": stats.get("total_return_pct"),
        "realized_pnl": raw_result.get("realized_pnl"),
        "return_pct": raw_result.get("return_pct"),
        "total_fee": raw_result.get("total_fee") or stats.get("total_fee"),
        "bar_count": raw_result.get("bar_count"),
    }
    metrics = {k: v for k, v in metrics.items() if v is not None}
    trades = raw_result.get("trades") if isinstance(raw_result.get("trades"), list) else []
    risk = raw_result.get("risk") if isinstance(raw_result.get("risk"), dict) else {}
    equity_curve = raw_result.get("equity_curve") if isinstance(raw_result.get("equity_curve"), list) else []
    snapshot = raw_result.get("snapshot") if isinstance(raw_result.get("snapshot"), dict) else None
    params = raw_result.get("config") if isinstance(raw_result.get("config"), dict) else request
    snapshot_id = snapshot.get("id") if snapshot and snapshot.get("id") else task_id
    result = {
        "schema": "unified_backtest_result.v1",
        "task_id": task_id,
        "kind": kind,
        "source_module": source_module,
        "status": "completed",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "request": request,
        "metrics": metrics,
        "trades": trades,
        "risk": risk,
        "equity_curve": equity_curve,
        "params": params,
        "snapshot_id": snapshot_id,
        "snapshot": snapshot,
    }
    # raw_result duplicates trades/equity_curve and can keep very large objects alive.
    # Keep it only for explicit diagnostics; normal task state uses the compact form.
    if _KEEP_RAW_RESULT:
        result["raw"] = raw_result
    return result


def run_sync_backtest_task(
    *,
    kind: str,
    source_module: str,
    request: dict[str, Any],
    runner: Callable[[dict[str, Any]], dict[str, Any]],
    owner_id: str | None = None,
) -> dict[str, Any]:
    _load_store_once()
    task_id = f"bt_{uuid4().hex[:16]}"
    now = datetime.now(timezone.utc).isoformat()
    task = {
        "task_id": task_id,
        "kind": kind,
        "source_module": source_module,
        "owner_id": str(owner_id or "").strip().lower() or None,
        "status": "running",
        "created_at": now,
        "request": dict(request or {}),
        "events": [{"ts": now, "event": "created"}],
    }
    with _TASKS_LOCK:
        _TASKS[task_id] = task
    try:
        raw = runner(dict(request or {}))
        if not isinstance(raw, dict):
            raw = {"result": raw}
        result = normalize_backtest_result(
            task_id=task_id,
            kind=kind,
            source_module=source_module,
            request=dict(request or {}),
            raw_result=raw,
        )
        with _TASKS_LOCK:
            task.update({"status": "completed", "completed_at": result["completed_at"], "result": result})
            task["events"].append({"ts": result["completed_at"], "event": "completed"})
        _save_store(task)
        return {"ok": True, "task": task, "result": result}
    except Exception as exc:
        ts = datetime.now(timezone.utc).isoformat()
        with _TASKS_LOCK:
            task.update({"status": "failed", "completed_at": ts, "error": str(exc)})
            task["events"].append({"ts": ts, "event": "failed", "error": str(exc)})
        _save_store(task)
        raise


def get_backtest_task(task_id: str, owner_id: str | None = None) -> dict[str, Any]:
    _load_store_once()
    key = str(task_id or "").strip()
    with _TASKS_LOCK:
        task = _TASKS.get(key)
        if task is not None:
            if owner_id is not None and str(task.get("owner_id") or "").strip().lower() != str(owner_id).strip().lower():
                return {}
            return dict(task)
    try:
        conn = _connect_store()
        try:
            row = conn.execute("SELECT task_json FROM backtest_tasks WHERE task_id = ?", (key,)).fetchone()
            if row:
                task = json.loads(str(row["task_json"]))
                if isinstance(task, dict):
                    if owner_id is not None and str(task.get("owner_id") or "").strip().lower() != str(owner_id).strip().lower():
                        return {}
                    return task
        finally:
            conn.close()
    except Exception:
        pass
    return {}


def get_backtest_events(task_id: str, owner_id: str | None = None) -> list[dict[str, Any]]:
    task = get_backtest_task(task_id, owner_id=owner_id)
    events = task.get("events")
    return events if isinstance(events, list) else []


def cancel_backtest_task(task_id: str, owner_id: str | None = None) -> dict[str, Any]:
    _load_store_once()
    key = str(task_id or "").strip()
    with _TASKS_LOCK:
        task = _TASKS.get(key)
        if task is None or (
            owner_id is not None
            and str(task.get("owner_id") or "").strip().lower() != str(owner_id).strip().lower()
        ):
            return {}
        cancelled_now = False
        if task.get("status") not in {"completed", "failed", "cancelled"}:
            task["status"] = "cancelled"
            cancelled_now = True
            task["completed_at"] = datetime.now(timezone.utc).isoformat()
            events = task.get("events")
            if not isinstance(events, list):
                events = []
                task["events"] = events
            events.append({"ts": task["completed_at"], "event": "cancelled"})
        result = dict(task)
        result["cancelled_now"] = cancelled_now
    _save_store(task)
    return result


def list_backtest_tasks(limit: int = 50, kind: str | None = None, owner_id: str | None = None) -> list[dict[str, Any]]:
    _load_store_once()
    lim = max(1, min(200, int(limit)))
    with _TASKS_LOCK:
        rows = list(_TASKS.values())
    if owner_id is not None:
        requested_owner = str(owner_id).strip().lower()
        rows = [x for x in rows if str(x.get("owner_id") or "").strip().lower() == requested_owner]
    if kind:
        rows = [x for x in rows if str(x.get("kind") or "") == str(kind)]
    rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return [dict(x) for x in rows[:lim]]
