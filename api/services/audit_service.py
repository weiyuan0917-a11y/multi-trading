"""Append-only, exportable audit evidence for research and trading decisions."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from filelock import FileLock


_LOCK = threading.RLock()
_SENSITIVE_KEY = re.compile(
    r"(token|secret|api[_-]?key|password|authorization|webhook|credential|private[_-]?key)",
    re.IGNORECASE,
)
_SAFE_PART = re.compile(r"[^A-Za-z0-9_.-]+")
_MAX_TEXT_LENGTH = 8_000
_MAX_ITEMS = 200
_LOCK_TIMEOUT_SECONDS = 30


def _root() -> Path:
    configured = os.getenv("MULTITRADING_ROOT")
    return Path(configured).resolve() if configured else Path(__file__).resolve().parents[2]


def _safe_part(value: str | None, fallback: str) -> str:
    candidate = _SAFE_PART.sub("_", str(value or fallback).strip()).strip("._")
    return candidate[:96] or fallback


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _to_jsonable(value: Any, depth: int = 0) -> Any:
    if depth > 12:
        return "[TRUNCATED: maximum nesting depth]"
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if hasattr(value, "model_dump"):
        return _to_jsonable(value.model_dump(), depth + 1)
    if hasattr(value, "dict"):
        return _to_jsonable(value.dict(), depth + 1)
    if isinstance(value, dict):
        return {str(key): _to_jsonable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        rendered = [_to_jsonable(item, depth + 1) for item in items[:_MAX_ITEMS]]
        if len(items) > _MAX_ITEMS:
            rendered.append(f"[TRUNCATED: {len(items) - _MAX_ITEMS} additional items]")
        return rendered
    if hasattr(value, "__dict__"):
        return _to_jsonable(vars(value), depth + 1)
    return str(value)


def sanitize(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """Make payloads export-safe without losing material decision evidence."""
    if _SENSITIVE_KEY.search(key):
        return "***REDACTED***"
    value = _to_jsonable(value, depth)
    if isinstance(value, str):
        return value if len(value) <= _MAX_TEXT_LENGTH else value[:_MAX_TEXT_LENGTH] + "...[TRUNCATED]"
    if isinstance(value, dict):
        return {str(k): sanitize(v, key=str(k), depth=depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(item, depth=depth + 1) for item in value]
    return value


def _scope(owner_id: str | None = None, account_id: str | None = None) -> tuple[str, str]:
    owner = _safe_part(owner_id or os.getenv("LOCAL_AGENT_OWNER_ID"), "default")
    account = _safe_part(account_id or os.getenv("DEFAULT_ACCOUNT_ID"), "default")
    return owner, account


def _events_path(owner_id: str | None = None, account_id: str | None = None) -> Path:
    owner, account = _scope(owner_id, account_id)
    path = _root() / "data" / "audit" / owner / account / "events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _iter_event_paths(owner_id: str | None = None, account_id: str | None = None) -> Iterable[Path]:
    audit_root = _root() / "data" / "audit"
    if owner_id is not None and account_id is not None:
        path = _events_path(owner_id, account_id)
        if path.exists():
            yield path
        return
    if not audit_root.exists():
        return
    if owner_id is not None:
        owner = _safe_part(owner_id, "default")
        yield from (audit_root / owner).glob("*/events.jsonl")
        return
    if account_id is not None:
        account = _safe_part(account_id, "default")
        yield from audit_root.glob(f"*/{account}/events.jsonl")
        return
    yield from audit_root.glob("*/*/events.jsonl")


def _read_events(owner_id: str | None = None, account_id: str | None = None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for path in _iter_event_paths(owner_id, account_id):
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        event["_source_path"] = str(path)
                        events.append(event)
        except OSError:
            continue
    return events


def _checkpoint_path(path: Path) -> Path:
    return path.with_name(path.name + ".head.json")


def _scan_chain(path: Path) -> dict[str, Any]:
    """Read and validate a chain without trusting event or checkpoint contents."""
    invalid: list[dict[str, str]] = []
    checked = 0
    previous_hash = ""
    sequence_seen = False
    last_sequence = 0
    last_hash = ""
    try:
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        raw_bytes = b""
    except OSError as exc:
        return {
            "events_checked": 0,
            "invalid_events": [{"path": str(path), "event_id": "", "reason": f"read_error:{type(exc).__name__}"}],
            "last_hash": "",
            "last_sequence": 0,
            "file_size": 0,
            "ends_with_newline": False,
        }

    if raw_bytes and not raw_bytes.endswith(b"\n"):
        invalid.append({"path": str(path), "event_id": "", "reason": "incomplete_final_line"})

    for line_number, raw_line in enumerate(raw_bytes.splitlines(), start=1):
        try:
            decoded = raw_line.decode("utf-8")
            parsed = json.loads(decoded)
        except (UnicodeDecodeError, json.JSONDecodeError):
            invalid.append({"path": str(path), "event_id": "", "reason": "invalid_json"})
            continue
        checked += 1
        if not isinstance(parsed, dict):
            invalid.append({"path": str(path), "event_id": "", "reason": "event_not_object"})
            continue

        event = dict(parsed)
        claimed_hash = str(event.pop("event_hash", ""))
        event.pop("_source_path", None)
        expected_hash = hashlib.sha256(_canonical_json(event).encode("utf-8")).hexdigest()
        event_id = str(event.get("event_id", ""))
        if event.get("previous_hash") != previous_hash or claimed_hash != expected_hash:
            invalid.append({"path": str(path), "event_id": event_id, "reason": "hash_chain_mismatch"})

        if "sequence" in event:
            sequence_seen = True
            sequence = event.get("sequence")
            if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence != checked:
                invalid.append({"path": str(path), "event_id": event_id, "reason": "sequence_mismatch"})
            else:
                last_sequence = sequence
        elif sequence_seen:
            invalid.append({"path": str(path), "event_id": event_id, "reason": "sequence_missing"})
        previous_hash = claimed_hash
        last_hash = claimed_hash

    return {
        "events_checked": checked,
        "invalid_events": invalid,
        "last_hash": last_hash,
        "last_sequence": last_sequence,
        "file_size": len(raw_bytes),
        "ends_with_newline": not raw_bytes or raw_bytes.endswith(b"\n"),
    }


def _load_checkpoint(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    checkpoint_path = _checkpoint_path(path)
    if not checkpoint_path.exists():
        return None, None
    try:
        value = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None, "checkpoint_invalid"
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        return None, "checkpoint_invalid"
    return value, None


def _checkpoint_mismatch(scan: dict[str, Any], checkpoint: dict[str, Any]) -> str | None:
    expected = {
        "event_count": scan["events_checked"],
        "last_sequence": scan["events_checked"],
        "last_hash": scan["last_hash"],
        "file_size": scan["file_size"],
    }
    for key, actual in expected.items():
        if checkpoint.get(key) != actual:
            return f"checkpoint_{key}_mismatch"
    return None


def _write_checkpoint(path: Path, scan: dict[str, Any]) -> None:
    """Atomically replace the local head marker after the event log is durable."""
    target = _checkpoint_path(path)
    payload = {
        "schema_version": 1,
        "event_count": scan["events_checked"],
        "last_sequence": scan["events_checked"],
        "last_hash": scan["last_hash"],
        "file_size": scan["file_size"],
        "updated_at": _now(),
    }
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=target.parent, delete=False) as handle:
            temp_name = handle.name
            handle.write(_canonical_json(payload) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    finally:
        if temp_name and os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def append_event(
    event_type: str,
    payload: Any,
    *,
    audit_run_id: str | None = None,
    owner_id: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    owner, account = _scope(owner_id, account_id)
    path = _events_path(owner, account)
    with _LOCK:
        with FileLock(str(path) + ".lock", timeout=_LOCK_TIMEOUT_SECONDS):
            scan = _scan_chain(path)
            checkpoint, checkpoint_error = _load_checkpoint(path)
            if scan["invalid_events"]:
                raise RuntimeError("audit chain is invalid; refusing to append")
            if checkpoint_error or (checkpoint is not None and _checkpoint_mismatch(scan, checkpoint)):
                raise RuntimeError("audit checkpoint does not match the log; refusing to append")

            event = {
                "event_id": f"evt_{uuid4().hex}",
                "audit_run_id": audit_run_id or f"run_{uuid4().hex}",
                "event_type": str(event_type),
                "recorded_at": _now(),
                "owner_id": owner,
                "account_id": account,
                "payload": sanitize(payload),
                "sequence": scan["events_checked"] + 1,
                "previous_hash": scan["last_hash"],
            }
            event["event_hash"] = hashlib.sha256(_canonical_json(event).encode("utf-8")).hexdigest()
            with path.open("ab") as handle:
                handle.write((_canonical_json(event) + "\n").encode("utf-8"))
                handle.flush()
                os.fsync(handle.fileno())
            updated_scan = _scan_chain(path)
            if updated_scan["invalid_events"]:
                raise RuntimeError("audit append did not produce a valid chain")
            _write_checkpoint(path, updated_scan)
            return event


def begin_run(
    context: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    run_id = f"run_{uuid4().hex}"
    event = append_event(
        "run_started",
        {"context": context or {}, "schema_version": "audit-report/v1"},
        audit_run_id=run_id,
        owner_id=owner_id,
        account_id=account_id,
    )
    return {"audit_run_id": run_id, "event_id": event["event_id"], "recorded_at": event["recorded_at"]}


def ensure_run(
    audit_run_id: str | None,
    *,
    context: dict[str, Any] | None = None,
    owner_id: str | None = None,
    account_id: str | None = None,
) -> tuple[str, bool]:
    if audit_run_id:
        return str(audit_run_id), False
    started = begin_run(context, owner_id=owner_id, account_id=account_id)
    return str(started["audit_run_id"]), True


def _git_revision() -> str | None:
    try:
        output = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=_root(), capture_output=True, text=True, timeout=3, check=False
        ).stdout.strip()
        return output or None
    except (OSError, subprocess.SubprocessError):
        return None


def verify_chain(owner_id: str | None = None, account_id: str | None = None) -> dict[str, Any]:
    invalid: list[dict[str, str]] = []
    checked = 0
    checkpointed = True
    paths = list(_iter_event_paths(owner_id, account_id))
    audit_root = _root() / "data" / "audit"
    if audit_root.exists():
        if owner_id is not None and account_id is not None:
            checkpoint_paths = (audit_root / _safe_part(owner_id, "default") / _safe_part(account_id, "default")).glob("events.jsonl.head.json")
        elif owner_id is not None:
            checkpoint_paths = (audit_root / _safe_part(owner_id, "default")).glob("*/events.jsonl.head.json")
        elif account_id is not None:
            checkpoint_paths = audit_root.glob(f"*/{_safe_part(account_id, 'default')}/events.jsonl.head.json")
        else:
            checkpoint_paths = audit_root.glob("*/*/events.jsonl.head.json")
        for checkpoint_path in checkpoint_paths:
            event_path = checkpoint_path.with_name("events.jsonl")
            if event_path not in paths:
                invalid.append({"path": str(event_path), "event_id": "", "reason": "checkpoint_log_missing"})

    for path in paths:
        try:
            with FileLock(str(path) + ".lock", timeout=_LOCK_TIMEOUT_SECONDS):
                scan = _scan_chain(path)
                checkpoint, checkpoint_error = _load_checkpoint(path)
        except (OSError, TimeoutError) as exc:
            invalid.append({"path": str(path), "event_id": "", "reason": f"lock_or_read_error:{type(exc).__name__}"})
            continue
        checked += scan["events_checked"]
        invalid.extend(scan["invalid_events"])
        if checkpoint is None:
            checkpointed = False
        elif checkpoint_error:
            invalid.append({"path": str(path), "event_id": "", "reason": checkpoint_error})
        else:
            mismatch = _checkpoint_mismatch(scan, checkpoint)
            if mismatch:
                invalid.append({"path": str(path), "event_id": "", "reason": mismatch})
    return {
        "valid": not invalid,
        "events_checked": checked,
        "invalid_events": invalid,
        "checkpointed": checkpointed,
    }


def _run_events(audit_run_id: str, owner_id: str | None = None, account_id: str | None = None) -> list[dict[str, Any]]:
    return [event for event in _read_events(owner_id, account_id) if event.get("audit_run_id") == audit_run_id]


def list_runs(limit: int = 50, *, owner_id: str | None = None, account_id: str | None = None) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in _read_events(owner_id, account_id):
        run_id = event.get("audit_run_id")
        if run_id:
            grouped[str(run_id)].append(event)
    summary: list[dict[str, Any]] = []
    for run_id, events in grouped.items():
        events.sort(key=lambda item: str(item.get("recorded_at", "")))
        payloads = [event.get("payload") or {} for event in events]
        tools = sorted({str(payload.get("tool")) for payload in payloads if payload.get("tool")})
        symbols = sorted({str(payload.get("request", {}).get("symbol")) for payload in payloads if isinstance(payload.get("request"), dict) and payload["request"].get("symbol")})
        status = next((str(payload.get("status")) for payload in reversed(payloads) if payload.get("status")), "open")
        summary.append({
            "audit_run_id": run_id,
            "started_at": events[0].get("recorded_at"),
            "updated_at": events[-1].get("recorded_at"),
            "status": status,
            "event_count": len(events),
            "tools": tools,
            "symbols": symbols,
            "owner_id": events[0].get("owner_id"),
            "account_id": events[0].get("account_id"),
        })
    summary.sort(key=lambda item: str(item["updated_at"]), reverse=True)
    return summary[:max(1, min(int(limit), 500))]


def get_report(audit_run_id: str, *, owner_id: str | None = None, account_id: str | None = None) -> dict[str, Any] | None:
    events = _run_events(audit_run_id, owner_id, account_id)
    if not events:
        return None
    events.sort(key=lambda item: str(item.get("recorded_at", "")))
    evidence: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for event in events:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        tool = str(payload.get("tool") or "")
        category = "operational_calls"
        if "backtest" in tool or "strategy_matrix" in tool:
            category = "backtest_assumptions"
        elif "research" in tool or "model" in tool or "lab" in tool:
            category = "model_and_strategy"
        elif "order" in tool or "signal" in tool or "flatten" in tool:
            category = "order_decisions"
        elif any(word in tool for word in ("market", "quote", "kline", "historical", "financial")):
            category = "data_sources"
        evidence[category].append({
            "recorded_at": event.get("recorded_at"),
            "event_type": event.get("event_type"),
            "tool": tool or None,
            "request": payload.get("request"),
            "response": payload.get("response"),
            "status": payload.get("status"),
        })
    summary = next((row for row in list_runs(500, owner_id=owner_id, account_id=account_id) if row["audit_run_id"] == audit_run_id), {})
    owner, account = _scope(owner_id or events[0].get("owner_id"), account_id or events[0].get("account_id"))
    return {
        "schema_version": "audit-report/v1",
        "audit_run_id": audit_run_id,
        "generated_at": _now(),
        "owner_id": owner,
        "account_id": account,
        "code_revision": _git_revision(),
        "summary": summary,
        "integrity": verify_chain(owner, account),
        "evidence": dict(evidence),
        "events": [{key: value for key, value in event.items() if key != "_source_path"} for event in events],
    }


def _markdown_report(report: dict[str, Any]) -> str:
    summary = report.get("summary") or {}
    lines = [
        "# MultiTrading Audit Report",
        "",
        f"- Audit run: `{report['audit_run_id']}`",
        f"- Generated at: {report['generated_at']}",
        f"- Account: {report['account_id']}",
        f"- Status: {summary.get('status', 'open')}",
        f"- Integrity: {'valid' if report['integrity'].get('valid') else 'INVALID'}",
        f"- Code revision: {report.get('code_revision') or 'unavailable'}",
        "",
        "## Evidence Timeline",
        "",
        "| Time | Event | Tool | Status |",
        "| --- | --- | --- | --- |",
    ]
    for event in report.get("events", []):
        payload = event.get("payload") or {}
        lines.append(f"| {event.get('recorded_at', '')} | {event.get('event_type', '')} | {payload.get('tool', '')} | {payload.get('status', '')} |")
    return "\n".join(lines) + "\n"


def export_report(audit_run_id: str, *, owner_id: str | None = None, account_id: str | None = None) -> dict[str, Any]:
    report = get_report(audit_run_id, owner_id=owner_id, account_id=account_id)
    if report is None:
        raise KeyError(audit_run_id)
    owner, account = _scope(report.get("owner_id"), report.get("account_id"))
    export_dir = _root() / "data" / "audit" / "exports" / owner / account
    export_dir.mkdir(parents=True, exist_ok=True)
    bundle = export_dir / f"{_safe_part(audit_run_id, 'audit-report')}.zip"
    report_bytes = json.dumps(report, ensure_ascii=False, indent=2, default=str).encode("utf-8")
    event_lines = "\n".join(_canonical_json(event) for event in report["events"]) + "\n"
    manifest = {
        "schema_version": "audit-report/v1",
        "audit_run_id": audit_run_id,
        "generated_at": report["generated_at"],
        "files": ["report.json", "report.md", "events.jsonl"],
    }
    payloads = {"report.json": report_bytes, "report.md": _markdown_report(report).encode("utf-8"), "events.jsonl": event_lines.encode("utf-8"), "data-manifest.json": json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")}
    checksums = "\n".join(f"{hashlib.sha256(data).hexdigest()}  {name}" for name, data in sorted(payloads.items())) + "\n"
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in payloads.items():
            archive.writestr(name, data)
        archive.writestr("checksums.sha256", checksums.encode("utf-8"))
    return {"audit_run_id": audit_run_id, "path": str(bundle), "sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(), "integrity": report["integrity"]}
