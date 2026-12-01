from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import time

import api.longport_history_gate as gate


def test_gate_uses_shared_priority_order_for_waiting_threads(tmp_path, monkeypatch):
    database = tmp_path / "history-gate.sqlite3"
    monkeypatch.setenv("LONGPORT_HISTORY_GATE_DB_PATH", str(database))
    monkeypatch.setenv("LONGPORT_HISTORY_GATE_DB_TIMEOUT_SECONDS", "2")
    monkeypatch.setattr(gate, "_LOW_YIELD_MS", 0)
    monkeypatch.setattr(gate, "_MAX_SLOTS", 1)

    assert gate.acquire_history_slot(timeout=1)
    order: list[str] = []

    def request(label: str, priority: int) -> None:
        with gate.longport_history_priority(priority):
            assert gate.acquire_history_slot(timeout=5)
            order.append(label)
            time.sleep(0.05)
            gate.release_history_slot()

    pool = ThreadPoolExecutor(max_workers=2)
    try:
        low = pool.submit(request, "low", 10)
        time.sleep(0.15)
        high = pool.submit(request, "high", 100)
        time.sleep(0.2)
    finally:
        gate.release_history_slot()
    try:
        low.result(timeout=8)
        high.result(timeout=8)
    finally:
        pool.shutdown(wait=True)
    assert order == ["high", "low"]


def test_windows_invalid_process_id_is_reclaimed(monkeypatch):
    monkeypatch.setattr(gate.os, "name", "nt")
    monkeypatch.setattr(gate, "_windows_process_alive", lambda _pid: False)
    assert gate._pid_alive(999999999) is False
