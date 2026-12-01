from __future__ import annotations

import threading
import time
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Callable


_progress_sink: ContextVar[Callable[..., None] | None] = ContextVar("etf_pair_progress", default=None)


def report_pair_progress(stage: str, **details: Any) -> None:
    sink = _progress_sink.get()
    if sink is not None:
        sink(stage, **details)


class EtfPairWorkerManager:
    """Owns one in-process ETF-pair scan loop per local owner."""

    def __init__(self, service_factory: Callable[[str], Any], interval_seconds: float = 15.0):
        self._service_factory = service_factory
        self._interval_seconds = max(5.0, float(interval_seconds))
        self._lock = threading.RLock()
        self._workers: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _owner(owner_id: str | None) -> str:
        return str(owner_id or "").strip().lower()

    def status(self, owner_id: str | None) -> dict[str, Any]:
        owner = self._owner(owner_id)
        with self._lock:
            state = self._workers.get(owner)
            if not state:
                return {"running": False, "worker": "etf_pair", "owner_id": owner or None}
            progress = state.get("scan_progress")
            if progress is not None:
                progress = {**progress, "elapsed_seconds": int(time.monotonic() - state["scan_started"])}
            thread = state.get("thread")
            return {
                "running": bool(thread and thread.is_alive() and not state["stop"].is_set()),
                "worker": "etf_pair",
                "owner_id": owner,
                "started_at": state.get("started_at"),
                "updated_at": state.get("updated_at"),
                "scan_progress": progress,
                "last_scan_at": state.get("last_scan_at"),
                "last_scan_summary": state.get("last_scan_summary"),
                "last_error": state.get("last_error"),
                "markets": list(state.get("markets") or []),
                "scan_interval_seconds": self._interval_seconds,
            }

    def start(self, owner_id: str | None) -> dict[str, Any]:
        owner = self._owner(owner_id)
        if not owner:
            raise ValueError("owner_id_required")
        service = self._service_factory(owner)
        config = service.get_config()
        pair_cfg = config.get("pair_trading") if isinstance(config.get("pair_trading"), dict) else {}
        pairs = pair_cfg.get("pairs") if isinstance(pair_cfg.get("pairs"), dict) else {}
        markets = sorted({str(row.get("market") or "us").lower() for row in pairs.values() if isinstance(row, dict) and row.get("enabled", True) and row.get("long_symbol") and row.get("short_symbol")})
        if not bool(pair_cfg.get("enabled")) or not markets:
            raise ValueError("etf_pair_strategy_disabled_or_empty")
        with self._lock:
            existing = self._workers.get(owner)
            if existing and existing.get("thread") and existing["thread"].is_alive():
                return {"ok": True, "already_running": True, "status": self.status(owner)}
            stop = threading.Event()
            state: dict[str, Any] = {
                "stop": stop,
                "started_at": datetime.now().astimezone().isoformat(),
                "updated_at": datetime.now().astimezone().isoformat(),
                "last_scan_at": None,
                "last_scan_summary": None,
                "last_error": None,
                "markets": markets,
            }
            thread = threading.Thread(target=self._run, args=(owner, service, state), name=f"etf-pair-worker-{owner[:12]}", daemon=True)
            state["thread"] = thread
            self._workers[owner] = state
            thread.start()
        return {"ok": True, "already_running": False, "status": self.status(owner)}

    def stop(self, owner_id: str | None) -> dict[str, Any]:
        owner = self._owner(owner_id)
        with self._lock:
            state = self._workers.get(owner)
            if state:
                state["stop"].set()
        thread = state.get("thread") if state else None
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        return {"ok": True, "status": self.status(owner)}

    def _run(self, owner: str, service: Any, state: dict[str, Any]) -> None:
        while not state["stop"].is_set():
            try:
                cfg = service.get_config()
                pair_cfg = cfg.get("pair_trading") if isinstance(cfg.get("pair_trading"), dict) else {}
                pairs = pair_cfg.get("pairs") if isinstance(pair_cfg.get("pairs"), dict) else {}
                markets = sorted({str(row.get("market") or "us").lower() for row in pairs.values() if isinstance(row, dict) and row.get("enabled", True) and row.get("long_symbol") and row.get("short_symbol")})
                if not bool(pair_cfg.get("enabled")) or not markets:
                    state["last_error"] = "etf_pair_strategy_disabled_or_empty"
                    state["stop"].wait(self._interval_seconds)
                    continue
                state["markets"] = markets
                for market in markets:
                    if state["stop"].is_set():
                        break
                    def publish(stage: str, **details: Any) -> None:
                        with self._lock:
                            state["scan_progress"] = {"market": market, "stage": stage, **details}

                    with self._lock:
                        state["scan_started"] = time.monotonic()
                        publish("prepare")
                    token = _progress_sink.set(publish)
                    try:
                        summary = service.run_scan_once(market=market, pair_only=True)
                        with self._lock:
                            state["last_scan_at"] = datetime.now().astimezone().isoformat()
                            state["last_scan_summary"] = summary
                            state["last_error"] = None if summary.get("ok", True) else str(summary.get("reason") or "scan_failed")
                            state["updated_at"] = state["last_scan_at"]
                            state["scan_progress"] = None
                    finally:
                        _progress_sink.reset(token)
            except Exception as exc:  # keep the task alive and expose the failure to the panel
                with self._lock:
                    state["scan_progress"] = None
                    state["last_error"] = str(exc)
                    state["updated_at"] = datetime.now().astimezone().isoformat()
            state["stop"].wait(self._interval_seconds)
        state["updated_at"] = datetime.now().astimezone().isoformat()
