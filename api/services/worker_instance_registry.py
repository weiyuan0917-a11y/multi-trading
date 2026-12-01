from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from runtime_process_utils import is_pid_alive

_ACTIVE_STATES = {"starting", "running", "stopping"}
_LIVE_MODES = {"live", "real", "production"}
_SAFE_SEGMENT = re.compile(r"[^a-z0-9_.-]+")
_CONTROL_OR_SEPARATOR = re.compile(r"[\x00-\x1f\x7f\\/]+")
_WHITESPACE = re.compile(r"\s+")


def _clean(value: Any, *, fallback: str = "default", limit: int = 64) -> str:
    text = str(value or "").strip().lower()
    # Keep non-ASCII account/owner identifiers (for example, Chinese broker
    # account IDs) usable as logical identity values. Path-facing values are
    # converted with _ascii_segment below.
    text = _CONTROL_OR_SEPARATOR.sub("-", text)
    text = _WHITESPACE.sub("-", text)
    text = "".join(char if char.isalnum() or char in "_.-" else "-" for char in text)
    text = re.sub(r"-+", "-", text).strip("-._")
    return (text or fallback)[:limit]


def _ascii_segment(value: Any, *, fallback: str = "default", limit: int = 64) -> str:
    """Return a deterministic ASCII-safe identifier segment.

    Existing ASCII identifiers retain their historical representation. Values
    containing non-ASCII characters use a hash so different Unicode IDs cannot
    collapse to the same worker directory.
    """
    text = _clean(value, fallback="")
    if not text:
        return fallback
    ascii_text = _SAFE_SEGMENT.sub("-", text).strip("-._")
    if text.isascii() and ascii_text:
        return ascii_text[:limit]
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return f"u-{digest}"[:limit]


def multi_account_live_workers_enabled() -> bool:
    return str(os.getenv("MULTI_ACCOUNT_LIVE_WORKERS_ENABLED", "false") or "").strip().lower() in {
        "1", "true", "yes", "on",
    }


@dataclass(frozen=True)
class WorkerInstanceIdentity:
    owner_id: str
    account_id: str
    broker_provider: str
    worker_type: str
    strategy_id: str = "default"
    execution_mode: str = "live"

    @classmethod
    def create(
        cls,
        *,
        owner_id: Any,
        account_id: Any,
        broker_provider: Any,
        worker_type: Any,
        strategy_id: Any = "default",
        execution_mode: Any = "live",
    ) -> "WorkerInstanceIdentity":
        owner = _clean(owner_id, fallback="")
        account = _clean(account_id, fallback="")
        broker = _clean("longbridge" if str(broker_provider or "").strip().lower() == "longport" else broker_provider, fallback="")
        worker = _clean(worker_type, fallback="")
        if not owner or not account or not broker or not worker:
            raise ValueError("worker_instance_context_required")
        return cls(
            owner_id=owner,
            account_id=account,
            broker_provider=broker,
            worker_type=worker,
            strategy_id=_clean(strategy_id),
            execution_mode=_clean(execution_mode, fallback="paper"),
        )

    @property
    def is_live(self) -> bool:
        return self.execution_mode in _LIVE_MODES

    @property
    def account_scope(self) -> str:
        return f"{self.owner_id}:{self.broker_provider}:{self.account_id}"

    @property
    def instance_id(self) -> str:
        raw = "|".join(
            (
                self.owner_id,
                self.broker_provider,
                self.account_id,
                self.worker_type,
                self.strategy_id,
                self.execution_mode,
            )
        )
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
        readable = "--".join(
            (
                _ascii_segment(self.worker_type),
                _ascii_segment(self.strategy_id),
                _ascii_segment(self.broker_provider),
                _ascii_segment(self.account_id),
            )
        )
        return f"{readable[:150]}--{digest}"


@dataclass(frozen=True)
class WorkerInstancePaths:
    instance_dir: str
    manifest: str
    config_snapshot: str
    pid: str
    stop: str
    runtime: str
    singleton_lock: str
    log: str
    manual_review_lock: str
    order_lifecycle: str
    decision_tail: str
    decision_archive: str
    execution_ledger: str
    supervisor_pid: str
    supervisor_stop: str
    supervisor_runtime: str
    supervisor_log: str
    trigger_scan: str
    confirm_signals: str
    signal_actions: str
    release_control: str


class WorkerInstanceConflict(RuntimeError):
    def __init__(self, active: dict[str, Any]) -> None:
        self.active = dict(active)
        super().__init__(
            "multi_account_live_workers_disabled: "
            f"active={active.get('instance_id')} scope={active.get('account_scope')}"
        )


class WorkerInstanceRegistry:
    def __init__(self, root: str | os.PathLike[str] | None = None) -> None:
        self.root = Path(
            root
            or os.getenv("MULTITRADING_ROOT")
            or Path(__file__).resolve().parents[2]
        ).resolve()
        self._lock = threading.RLock()

    def paths_for(self, identity: WorkerInstanceIdentity) -> WorkerInstancePaths:
        owner_segment = _ascii_segment(identity.owner_id, fallback="owner")
        base = self.root / "data" / "owners" / owner_segment / "worker_instances" / identity.instance_id
        return WorkerInstancePaths(
            instance_dir=str(base),
            manifest=str(base / "instance.json"),
            config_snapshot=str(base / "config.snapshot.json"),
            pid=str(base / "worker.pid"),
            stop=str(base / "stop.signal"),
            runtime=str(base / "runtime.json"),
            singleton_lock=str(base / "singleton.lock"),
            log=str(base / "worker.log"),
            manual_review_lock=str(base / "manual_review_lock.json"),
            order_lifecycle=str(base / "order_lifecycle.jsonl"),
            decision_tail=str(base / "decision_tail.jsonl"),
            decision_archive=str(base / "decision_archive"),
            execution_ledger=str(base / "execution_ledger.jsonl"),
            supervisor_pid=str(base / "supervisor.pid"),
            supervisor_stop=str(base / "supervisor.stop"),
            supervisor_runtime=str(base / "supervisor.runtime.json"),
            supervisor_log=str(base / "supervisor.log"),
            trigger_scan=str(base / "trigger_scan.signal"),
            confirm_signals=str(base / "confirm_signals.json"),
            signal_actions=str(base / "signal_actions.json"),
            release_control=str(base / "strategy_release_control.json"),
        )

    @staticmethod
    def _read_json(path: Path) -> dict[str, Any]:
        try:
            with path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            return value if isinstance(value, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with temp.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
            handle.write("\n")
        os.replace(temp, path)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def _manifest_paths(self) -> list[Path]:
        base = self.root / "data" / "owners"
        if not base.is_dir():
            return []
        return list(base.glob("*/worker_instances/*/instance.json"))

    def _normalized_status(self, manifest: dict[str, Any]) -> dict[str, Any]:
        out = dict(manifest)
        state = str(out.get("state") or "prepared").strip().lower()
        pid = int(out.get("pid")) if str(out.get("pid") or "").isdigit() else None
        pid_alive = bool(pid and is_pid_alive(pid))
        if state in _ACTIVE_STATES and pid and not pid_alive:
            out["state"] = "stale"
            out["stale_reason"] = "pid_not_alive"
        elif state in _ACTIVE_STATES and str(out.get("stale_reason") or "").strip().lower() == "pid_not_alive":
            # A worker that has explicitly returned to an active state with a
            # live PID may carry the previous stale marker from an older run.
            # Clear that marker instead of poisoning the current instance.
            out.pop("stale_reason", None)
        elif state == "starting" and not pid:
            started_ts = float(out.get("state_changed_ts") or 0.0)
            if started_ts and time.time() - started_ts > 60.0:
                out["state"] = "stale"
                out["stale_reason"] = "start_timeout"
        # A stale PID must never become alive again just because Windows has
        # reused the numeric PID for an unrelated process. The stale marker is
        # evidence that the registered worker was already observed dead.
        if str(out.get("state") or "").strip().lower() in {"stale", "stopped"} and str(out.get("stale_reason") or "").strip().lower() == "pid_not_alive":
            out["process_alive"] = False
        else:
            out["process_alive"] = pid_alive
        return out

    def list_instances(self, *, owner_id: str | None = None, active_only: bool = False) -> list[dict[str, Any]]:
        owner = _clean(owner_id, fallback="") if owner_id else ""
        rows: list[dict[str, Any]] = []
        with self._lock:
            for path in self._manifest_paths():
                manifest = self._read_json(path)
                row = self._normalized_status(manifest)
                if not row:
                    continue
                # Keep the manifest truthful after a worker dies outside the
                # launcher process (for example, an unhandled worker error).
                if row != manifest:
                    self._write_json(path, row)
                if owner and str(row.get("owner_id") or "") != owner:
                    continue
                if active_only and str(row.get("state") or "") not in _ACTIVE_STATES:
                    continue
                rows.append(row)
        rows.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
        return rows

    def get_instance(self, instance_id: str, *, owner_id: str | None = None) -> dict[str, Any] | None:
        wanted = str(instance_id or "").strip()
        for row in self.list_instances(owner_id=owner_id):
            if str(row.get("instance_id") or "") == wanted:
                return row
        return None

    def active_for(self, worker_type: str, *, owner_id: str | None = None) -> dict[str, Any] | None:
        worker = _clean(worker_type, fallback="")
        for row in self.list_instances(owner_id=owner_id, active_only=True):
            if str(row.get("worker_type") or "") == worker:
                return row
        return None

    def claim_start(
        self,
        identity: WorkerInstanceIdentity,
        *,
        config_path: str | None = None,
    ) -> dict[str, Any]:
        paths = self.paths_for(identity)
        with self._lock:
            if identity.is_live and not multi_account_live_workers_enabled():
                for active in self.list_instances(active_only=True):
                    if not bool(active.get("is_live")):
                        continue
                    if str(active.get("account_scope") or "") != identity.account_scope:
                        raise WorkerInstanceConflict(active)

            now = self._now()
            previous = self._read_json(Path(paths.manifest))
            manifest = {
                **previous,
                **asdict(identity),
                "instance_id": identity.instance_id,
                "account_scope": identity.account_scope,
                "is_live": identity.is_live,
                "state": "starting",
                "pid": None,
                "created_at": previous.get("created_at") or now,
                "updated_at": now,
                "state_changed_ts": time.time(),
                "multi_account_live_workers_enabled": multi_account_live_workers_enabled(),
                "paths": asdict(paths),
                "config_source": str(config_path or "") or None,
            }
            Path(paths.instance_dir).mkdir(parents=True, exist_ok=True)
            if config_path and os.path.isfile(config_path):
                snapshot = self._read_json(Path(config_path))
                if snapshot:
                    self._write_json(Path(paths.config_snapshot), snapshot)
            self._write_json(Path(paths.manifest), manifest)
            return manifest

    def mark_state(
        self,
        identity: WorkerInstanceIdentity,
        state: str,
        *,
        pid: int | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        paths = self.paths_for(identity)
        with self._lock:
            manifest = self._read_json(Path(paths.manifest))
            now = self._now()
            manifest.update(
                {
                    **asdict(identity),
                    "instance_id": identity.instance_id,
                    "account_scope": identity.account_scope,
                    "is_live": identity.is_live,
                    "state": _clean(state, fallback="unknown"),
                    "pid": int(pid) if pid else None,
                    "updated_at": now,
                    "state_changed_ts": time.time(),
                    "paths": asdict(paths),
                }
            )
            if error:
                manifest["last_error"] = str(error)
            elif state in {"running", "stopped"}:
                manifest["last_error"] = None
            self._write_json(Path(paths.manifest), manifest)
            return manifest

    def mark_worker_type_stopped(self, worker_type: str, *, owner_id: str | None = None) -> None:
        worker = _clean(worker_type, fallback="")
        for row in self.list_instances(owner_id=owner_id, active_only=True):
            if str(row.get("worker_type") or "") != worker:
                continue
            identity = WorkerInstanceIdentity.create(
                owner_id=row.get("owner_id"),
                account_id=row.get("account_id"),
                broker_provider=row.get("broker_provider"),
                worker_type=row.get("worker_type"),
                strategy_id=row.get("strategy_id"),
                execution_mode=row.get("execution_mode"),
            )
            self.mark_state(identity, "stopped")

    def environment(self, identity: WorkerInstanceIdentity) -> dict[str, str]:
        paths = self.paths_for(identity)
        return {
            "MT_WORKER_INSTANCE_ID": identity.instance_id,
            "MT_WORKER_OWNER_ID": identity.owner_id,
            "MT_WORKER_ACCOUNT_ID": identity.account_id,
            "MT_WORKER_BROKER_PROVIDER": identity.broker_provider,
            "MT_WORKER_TYPE": identity.worker_type,
            "MT_WORKER_STRATEGY_ID": identity.strategy_id,
            "MT_WORKER_EXECUTION_MODE": identity.execution_mode,
            "MT_WORKER_INSTANCE_DIR": paths.instance_dir,
            "MT_WORKER_PID_FILE": paths.pid,
            "MT_WORKER_STOP_FILE": paths.stop,
            "MT_WORKER_RUNTIME_FILE": paths.runtime,
            "MT_WORKER_SINGLETON_LOCK_FILE": paths.singleton_lock,
            "MT_WORKER_LOG_FILE": paths.log,
            "MT_WORKER_MANUAL_REVIEW_LOCK_FILE": paths.manual_review_lock,
            "MT_WORKER_ORDER_LIFECYCLE_FILE": paths.order_lifecycle,
            "MT_WORKER_DECISION_TAIL_FILE": paths.decision_tail,
            "MT_WORKER_DECISION_ARCHIVE_DIR": paths.decision_archive,
            "MT_WORKER_EXECUTION_LEDGER_FILE": paths.execution_ledger,
            "MT_WORKER_SUPERVISOR_PID_FILE": paths.supervisor_pid,
            "MT_WORKER_SUPERVISOR_STOP_FILE": paths.supervisor_stop,
            "MT_WORKER_SUPERVISOR_RUNTIME_FILE": paths.supervisor_runtime,
            "MT_WORKER_SUPERVISOR_LOG_FILE": paths.supervisor_log,
            "MT_WORKER_TRIGGER_SCAN_FILE": paths.trigger_scan,
            "MT_WORKER_CONFIRM_SIGNALS_FILE": paths.confirm_signals,
            "MT_WORKER_SIGNAL_ACTIONS_FILE": paths.signal_actions,
            "MT_WORKER_RELEASE_CONTROL_FILE": paths.release_control,
        }


_REGISTRY: WorkerInstanceRegistry | None = None
_REGISTRY_LOCK = threading.Lock()


def get_worker_instance_registry() -> WorkerInstanceRegistry:
    global _REGISTRY
    with _REGISTRY_LOCK:
        if _REGISTRY is None:
            _REGISTRY = WorkerInstanceRegistry()
        return _REGISTRY
