"""Owner-isolated, append-only daily QQQ research. Never imports trading workers."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import threading
import time
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from api.services.strategy_version_service import (
    StrategyVersionError,
    append_execution_feedback,
    load_strategy_workspace_records,
)
from uuid import uuid4
from zoneinfo import ZoneInfo

from api.services.qqq_0dte_opportunity_events import make_event_id

SCHEMA_VERSION = "qqq_daily_research.v6"
NY = ZoneInfo("America/New_York")
_LOCK = threading.RLock()
_DTE_WORKER_TYPES = {"qqq_0dte": (0, "0DTE"), "qqq_1dte": (1, "1DTE")}
_CONTEXT = ("owner_id", "account_id", "broker_provider", "execution_mode", "instance_id")
_VERSION = ("strategy_release_config_hash", "strategy_release_release_id", "strategy_release_candidate_id", "strategy_release_approval_id", "strategy_release_published_at", "strategy_release_shadow_enabled")
_FACTS = set(("action ok reason message error close_reason exit_reason strategy_variant entry_strategy_variant "
              "step signal side symbol option_symbol order_id position_group_id combo_mode contracts quantity price "
              "bid ask last spread_pct quote_age_seconds quote_source bar_utc timestamp at source status event "
              "pnl pnl_pct current_R peak_R entry_price exit_price stop_loss take_profit blocks dry_run "
              "quote_bid quote_ask quote_last quote_spread_pct entry_price_before_refresh entry_price_after_refresh "
              "entry_price_drift_pct filled_quantity filled_qty filled_price avg_fill_price order_status "
              "detail logs order result legs_submitted reconciled_ledger_rows filled_ledger_rows "
              "manual_review_lock reconciliation partial_legs resolved resolve quote "
              "fee fees fee_usd commission commission_fee total_fee total_fees fee_amount fee_currency fee_status fee_complete fee_missing_reason fee_source "
              "filled_at executed_at execution_time fill_time fill_id fillId execution_id executionId exec_id deal_id dealId trade_id tradeId "
              "execution_id_source fill_id_source filled_at_source currency settlement_currency currency_source "
              "as_of extra volume_ratio volume threshold atr vwap spread age_seconds skipped_bars bars_today "
              "open high low close strike delta iv remaining_minutes max_spread_pct underlying_price "
              "event_type event_id event_stage decision_id shadow_event_id opportunity_id opportunity_slot_id market_slot_id parent_opportunity_id entry_opportunity_id opportunity_id_version opportunity_stage "
              "safety_event safety_event_key "
              "market_sample_id market_snapshot_id market_snapshot_at_utc daily_sample_id opportunity_sample_id decision_status decision_outcome decision_reason "
              "entry_conditions exit_conditions strategy_parameters parameter_snapshot condition_results rejection_reasons rejection_reason decision_logs intents position_before "
              "shadow_metrics shadow_position_before shadow_position_after shadow_position_id shadow_lifecycle_id shadow_event shadow_entry shadow_exit "
              "trial_id candidate_id run_id config_hash recording_only trade_allowed entry_allowed orders_sent note "
              "order_ids order_ids_submitted source_event_id linkage_status linkage_source event_schema_version opportunity_event_rev").split())

# Opportunity-event payloads contain point-in-time strategy facts. Their keys are
# intentionally open-ended (condition names and parameter names evolve), but a
# bad event must still not turn an archive into a secret-bearing config dump.
_OPPORTUNITY_STRUCTURED_FIELDS = frozenset({
    "entry_conditions", "strategy_parameters", "parameter_snapshot", "condition_results",
    "exit_conditions", "rejection_reasons", "shadow_metrics", "decision_logs", "intents",
    "position_before", "shadow_position_before", "shadow_position_after",
})
_SENSITIVE_FACT_KEY = re.compile(r"(?:api[_-]?key|authorization|credential|password|secret|token|private[_-]?key)", re.I)


class DailyResearchError(ValueError):
    pass


def _root(root: Path | None) -> Path:
    return _windows_path_spelling(Path(root or os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2]).resolve())


def _owner(owner_id: str) -> str:
    value = str(owner_id or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,79}", value):
        raise DailyResearchError("invalid_owner_id")
    return value


def _day(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise DailyResearchError("invalid_session_date")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise DailyResearchError("invalid_session_date") from exc


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _hash(value: Any) -> str:
    return hashlib.sha256(_json(value)).hexdigest()


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _windows_path_spelling(path: Path) -> Path:
    """Unify Win32 and extended drive/UNC spellings after resolving links.

    On Windows, realpath can return an extended-length prefix when a directory
    is concurrently created between its OS lookup and normalization. These are
    the same filesystem location but pathlib considers their anchors different.
    Do not strip arbitrary device namespaces such as GLOBALROOT/volume GUIDs.
    """
    if os.name == "nt":
        value = str(path)
        if value[:8].lower() == "\\\\?\\unc\\":
            return Path("\\\\" + value[8:])
        if re.match(r"^\\\\\?\\[a-zA-Z]:\\", value):
            return Path(value[4:])
    return path


def _within(path: Path, base: Path) -> bool:
    return _windows_path_spelling(path.resolve()).is_relative_to(_windows_path_spelling(base.resolve()))


def _plain_path(path: Path, root: Path) -> bool:
    """Ownership directories must not redirect through symlinks or junctions."""
    path, root = _windows_path_spelling(path), _windows_path_spelling(root)
    if not path.is_relative_to(root):
        return False
    for part in [path, *path.parents]:
        if part == root:
            return True
        if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
            return False
    return False


def _atomic(path: Path, payload: dict) -> None:
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(_json(payload))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _archive_lock(directory: Path, *, root: Path):
    """Serialize threads and processes; OS locks release on crashes."""
    with _LOCK:
        if not _within(directory, root / "data") or not _plain_path(directory, root):
            raise DailyResearchError("invalid_archive_path")
        directory.mkdir(parents=True, exist_ok=True)
        if not _within(directory, root / "data") or not _plain_path(directory, root):
            raise DailyResearchError("invalid_archive_path")
        with (directory / ".archive.lock").open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            if os.name == "nt":
                import msvcrt
                for attempt in range(100):
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if attempt == 99:
                            raise DailyResearchError("archive_busy")
                        time.sleep(0.05)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "nt":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _dt(value: Any) -> datetime | None:
    try:
        if isinstance(value, (float, int)):
            return datetime.fromtimestamp(value / 1000 if value > 1e12 else value, timezone.utc)
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (ValueError, TypeError, OSError, OverflowError):
        return None


def _number(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (ValueError, TypeError):
        return None


def _safe_opportunity_structure(value: Any, depth: int = 0) -> Any:
    """Retain recorded strategy facts while redacting credentials by key name."""
    if depth > 12:
        return None
    if isinstance(value, dict):
        return {
            str(key): _safe_opportunity_structure(item, depth + 1)
            for key, item in value.items()
            if isinstance(key, str) and not _SENSITIVE_FACT_KEY.search(key)
        }
    if isinstance(value, list):
        return [_safe_opportunity_structure(item, depth + 1) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if isinstance(value, (str, int, float, bool)) or value is None else None


def _safe(value: Any, depth: int = 0) -> Any:
    """Keep only named research facts, never opaque order/config response bodies."""
    if depth > 12:
        return None
    if isinstance(value, dict):
        return {
            key: (_safe_opportunity_structure(item, depth + 1) if key in _OPPORTUNITY_STRUCTURED_FIELDS else _safe(item, depth + 1))
            for key, item in value.items()
            if key in _FACTS
        }
    if isinstance(value, list):
        return [_safe(item, depth + 1) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value if isinstance(value, (str, int, float, bool)) or value is None else None


def _event_time(row: dict, *, decision: bool) -> datetime | None:
    action = row.get("action") if isinstance(row.get("action"), dict) else {}
    keys = ("bar_utc", "at", "timestamp", "ts") if decision else ("filled_at", "executed_at", "at", "timestamp", "ts")
    return next((parsed for key in keys if (parsed := _dt(row.get(key) or action.get(key)))), None)


def _sources(root: Path, owner: str, day: str) -> list[tuple[Path, str, bool]]:
    """Scoped paths are trusted ownership; shared legacy rows need explicit owner."""
    bases: list[tuple[Path, bool, bool]] = [(root / "data" / "owners" / owner / "qqq_0dte", True, False)]
    instance_root = root / "data" / "owners" / owner / "worker_instances"
    for manifest_path in sorted(instance_root.glob("*/instance.json")):
        if not _within(manifest_path, instance_root) or not _plain_path(manifest_path, root):
            continue
        manifest = _read(manifest_path)
        if manifest.get("worker_type") == "qqq_0dte" and str(manifest.get("owner_id") or "").lower() == owner:
            bases.append((manifest_path.parent, True, True))
    # Legacy files are shared; untagged records are NEVER attributed to the caller.
    bases.append((root / "data" / "qqq_0dte", False, False))
    result = []
    for base, scoped, instance in bases:
        if not _within(base, root / "data") or not _plain_path(base, root):
            continue
        for name, kind in ((f"decision_archive/{day}.jsonl", "decision_archive"),
                           ("decision_tail.jsonl" if instance else "live_worker_decision_tail.jsonl", "decision_tail"),
                           (f"opportunity_events/{day}.jsonl", "opportunity_event_archive"),
                           ("opportunity_event_tail.jsonl", "opportunity_event_tail"),
                           (f"shadow_observation_archive/{day}.jsonl", "shadow_observation_archive"),
                           ("shadow_observation_tail.jsonl" if instance else "live_shadow_observation_tail.jsonl", "shadow_observation_tail"),
                           ("execution_ledger.jsonl" if instance else "live_worker_execution_ledger.jsonl", "execution_ledger")):
            path = base / name
            if _within(path, base) and _plain_path(path, root):
                result.append((path, kind, scoped))
        # Lifecycle files are instance-scoped.  Shared legacy lifecycle rows
        # cannot be attributed safely to one owner or execution account.
        if instance:
            path = base / "order_lifecycle.jsonl"
            if _within(path, base) and _plain_path(path, root):
                result.append((path, "order_lifecycle", True))
    return result


def _opportunity_event_type(row: dict, source_kind: str) -> str:
    raw = str(row.get("event_type") or row.get("event") or "").strip().lower().replace("-", "_")
    if source_kind == "order_lifecycle":
        return "worker_lifecycle"
    if raw in {"shadow_entry", "shadow_exit"}:
        return raw
    if raw == "worker_lifecycle":
        return raw
    if source_kind.startswith("shadow_observation"):
        return "shadow_exit" if raw in {"exit", "exit_signal"} else "shadow_entry"
    return "strategy_decision"


def _legacy_post_close_safety_row(row: dict, day: str) -> dict:
    """Normalize the old force-close probe shape without rewriting evidence."""
    if str(row.get("event_type") or "").strip().lower().replace("-", "_") == "worker_lifecycle" or row.get("safety_event"):
        return row
    raw_action = row.get("action")
    action = raw_action if isinstance(raw_action, dict) else {}
    action_name = str(action.get("action") or row.get("action_name") or (raw_action if isinstance(raw_action, str) else "")).strip()
    if action_name != "force_close_unrecovered_scan_failed":
        return row
    detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
    reason = str(detail.get("reason") or row.get("reason") or "unknown").strip() or "unknown"
    # Match the key written by the current worker so mixed old/new evidence
    # collapses to one lifecycle event during archive ingestion.
    safety_key = f"post_close_force_close_scan_failed:{reason}"
    normalized = dict(row)
    normalized.update(
        event_type="worker_lifecycle",
        event_stage="lifecycle",
        safety_event="post_close_force_close_scan",
        safety_event_key=safety_key,
        event_id=f"safety:{day}:{safety_key}",
    )
    # Old worker revisions assigned a market slot to this operational probe.
    # It has no executable opportunity, so keep only the recorded safety facts.
    for key in (
        "decision_id", "shadow_event_id", "opportunity_id", "opportunity_slot_id",
        "market_slot_id", "parent_opportunity_id", "opportunity_id_version",
        "opportunity_stage", "market_snapshot_id", "market_snapshot_at_utc",
    ):
        normalized.pop(key, None)
    return normalized


def _event_id(row: dict, safe: dict, event_type: str) -> str:
    explicit = str(row.get("event_id") or row.get("decision_id") or row.get("shadow_event_id") or "").strip()
    if explicit:
        return explicit
    if event_type in {"shadow_entry", "shadow_exit"} and row.get("opportunity_id"):
        # Legacy shadow tails omitted the ID added to the opportunity archive.
        # Reconstruct that exact identity; never match by nearby timestamps.
        return make_event_id(
            opportunity_id=row["opportunity_id"], event_type=event_type,
            event_stage=row.get("event_stage") or "outcome",
        )
    return _hash([event_type, safe])


def _reconciliation_ledger_rows(row: dict, *, include_submitted: bool = True) -> list[dict]:
    """Extract broker fill legs from any persisted reconciliation envelope.

    Newer workers put partial fills under
    ``action.extra.manual_review_lock.detail.reconciliation`` while older
    workers put them under ``action.detail.order``.  Walk the structured
    envelope so both revisions produce the same execution evidence.  Only
    explicit fill/reconciliation lists are treated as fills; submitted legs
    are used as a compatibility fallback when no fill list exists.
    """
    action = row.get("action") if isinstance(row.get("action"), dict) else {}
    found: list[dict] = []
    seen: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"filled_ledger_rows", "reconciled_ledger_rows"} and isinstance(item, list):
                    for leg in item:
                        if not isinstance(leg, dict):
                            continue
                        identity = _hash(leg)
                        if identity in seen:
                            continue
                        seen.add(identity)
                        enriched = dict(leg)
                        enriched.setdefault("execution_evidence_source", key)
                        found.append(enriched)
                elif isinstance(item, (dict, list)):
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    # Lifecycle events may keep ``detail`` at the top level, while decisions
    # put it below ``action``.  Walking the row covers both envelopes.
    walk(row)
    if found:
        return found

    # Historical entry-submission records sometimes carried only the broker
    # response.  Keep this fallback for compatibility, but do not claim these
    # legs are filled unless the execution summary sees fill facts.
    if not include_submitted:
        return []
    detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
    order = detail.get("order") if isinstance(detail.get("order"), dict) else {}
    result = order.get("result") if isinstance(order.get("result"), dict) else {}
    legs = result.get("legs_submitted") or ([order["order"]] if isinstance(order.get("order"), dict) else [])
    return [dict(leg, execution_evidence_source="submitted_order_response") for leg in legs if isinstance(leg, dict)]


def _read_events(root: Path, owner: str, day: str) -> tuple[list[dict], list[dict], list[dict], list[dict], list[dict], dict]:
    decisions: dict[str, dict] = {}
    shadows: dict[str, dict] = {}
    lifecycle: dict[str, dict] = {}
    executions: dict[str, dict] = {}
    sources = []
    quality = Counter()
    for path, kind, scoped in _sources(root, owner, day):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        accepted = []
        malformed = 0
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        malformed += 1
                        continue
                    if not isinstance(row, dict):
                        malformed += 1
                        continue
                    row_owner = str(row.get("owner_id") or "").strip().lower()
                    if (row_owner and row_owner != owner) or (not scoped and row_owner != owner):
                        continue
                    is_execution = kind == "execution_ledger"
                    when = _event_time(row, decision=not is_execution)
                    if when is None:
                        quality["unknown_event_time_rows"] += 1
                        continue
                    if when.astimezone(NY).date().isoformat() != day:
                        continue
                    if not is_execution:
                        row = _legacy_post_close_safety_row(row, day)
                    safe = {**_safe(row), **{key: row[key] for key in (*_CONTEXT, *_VERSION) if isinstance(row.get(key), (str, bool))}}
                    observed = _dt(row.get("at")) if not is_execution else when
                    safe.update(owner_id=owner, known_at=max(when, observed or when).isoformat())
                    event_type = "execution" if is_execution else _opportunity_event_type(row, kind)
                    if not is_execution:
                        safe["event_type"] = event_type
                        safe["event_id"] = _event_id(row, safe, event_type)
                        if event_type == "strategy_decision":
                            # Preserve the established decision ID contract for old clients.
                            safe["decision_id"] = str(row.get("decision_id") or safe["event_id"])
                    fact_hash = _hash(safe)
                    accepted.append(fact_hash)
                    if is_execution:
                        target = executions
                    elif event_type.startswith("shadow_"):
                        target = shadows
                    elif event_type == "worker_lifecycle":
                        target = lifecycle
                    else:
                        target = decisions
                    # Same event ID from another account must remain distinct.
                    ident = _hash([safe.get("broker_provider"), safe.get("account_id"), event_type, safe.get("event_id") or fact_hash])
                    if ident in target:
                        quality["duplicate_rows"] += 1
                        target[ident]["source_refs"].append(relative)
                    else:
                        target[ident] = {**safe, "evidence_sha256": fact_hash, "source_refs": [relative]}
        except (OSError, UnicodeError):
            quality["unreadable_sources"] += 1
            continue
        # Hash only this owner's date-selected evidence, not another owner's data.
        sources.append({"path": relative, "type": kind, "sha256": _hash(accepted), "hash_scope": "owner_session_normalized_facts", "row_count": len(accepted), "malformed_rows": malformed})
        quality["malformed_rows"] += malformed
    # Some historical decisions contain broker reconciliation facts before the
    # standalone ledger was enabled. Extract only structured order legs.
    for event in decisions.values():
        action = event.get("action") if isinstance(event.get("action"), dict) else {}
        legs = _reconciliation_ledger_rows(event)
        for leg in legs if isinstance(legs, list) else []:
            if not isinstance(leg, dict):
                continue
            context = {key: event[key] for key in (*_CONTEXT, *_VERSION) if event.get(key) is not None}
            facts = {key: action[key] for key in ("strategy_variant", "entry_strategy_variant", "close_reason", "exit_reason") if action.get(key) is not None}
            item = {**facts, **leg, **context}
            if event.get("opportunity_id"):
                item["opportunity_id"] = event["opportunity_id"]
                item["opportunity_id_source"] = "decision_reconciled_ledger"
            when = _event_time(item, decision=False) or _dt(event["known_at"])
            if when.astimezone(NY).date().isoformat() != day:
                continue
            item["known_at"] = when.isoformat()
            digest = _hash(item)
            if digest not in executions:
                executions[digest] = {**item, "evidence_sha256": digest, "source_refs": event["source_refs"], "decision_id": event["decision_id"]}
    # A lifecycle record can contain a filled leg even when the decision was
    # written as entry_unconfirmed.  Preserve that broker evidence as a fill
    # candidate so the execution summary can classify it as partial/unmatched.
    for event in lifecycle.values():
        legs = _reconciliation_ledger_rows(event)
        for leg in legs:
            context = {key: event[key] for key in (*_CONTEXT, *_VERSION) if event.get(key) is not None}
            item = {**leg, **context}
            if event.get("opportunity_id"):
                item["opportunity_id"] = event["opportunity_id"]
                item["opportunity_id_source"] = "lifecycle_reconciliation"
            when = _event_time(item, decision=False) or _dt(event.get("known_at"))
            if when is None or when.astimezone(NY).date().isoformat() != day:
                continue
            item["known_at"] = when.isoformat()
            digest = _hash(item)
            if digest not in executions:
                executions[digest] = {**item, "evidence_sha256": digest, "source_refs": event["source_refs"]}
    ordered = lambda values: sorted(values, key=lambda row: (row["known_at"], row["evidence_sha256"]))
    return (
        ordered(decisions.values()),
        ordered(shadows.values()),
        ordered(lifecycle.values()),
        ordered(executions.values()),
        sources,
        dict(quality),
    )


def _reason_text(value: Any) -> str | None:
    """Return a non-empty recorded reason without inventing one."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _recorded_rejection_reasons(event: dict) -> list[str]:
    """Normalize the append-only structured rejection evidence for one event."""
    raw = event.get("rejection_reasons")
    values = raw if isinstance(raw, list) else []
    result: list[str] = []
    for item in values:
        if isinstance(item, dict):
            item = item.get("reason") or item.get("message")
        text = _reason_text(item)
        if text and text not in result:
            result.append(text)
    # The first opportunity-event revision also allowed a scalar field. Keep
    # it useful without giving it precedence over a recorded ordered list.
    scalar = _reason_text(event.get("rejection_reason"))
    if scalar and scalar not in result:
        result.append(scalar)
    return result


def _last_log_reason(logs: Any) -> str | None:
    if not isinstance(logs, list):
        return None
    return next(
        (
            text
            for item in reversed(logs)
            if isinstance(item, dict)
            and (text := _reason_text(item.get("reason") or item.get("message")))
        ),
        None,
    )


def _decision_summary(events: list[dict]) -> dict:
    counts, actions, rejections = Counter(), Counter(), Counter()
    for event in events:
        action = event.get("action") if isinstance(event.get("action"), dict) else {}
        action_name = str(action.get("action") or event.get("action") or event.get("message") or "unknown")
        detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
        # `logs` is the legacy decision-tail contract.  New opportunity
        # evaluations persist an ordered, normalized `rejection_reasons` list
        # and `decision_logs`; use the explicit list before their raw logs.
        legacy_log_reason = _last_log_reason(event.get("logs"))
        recorded_rejections = _recorded_rejection_reasons(event)
        structured_log_reason = _last_log_reason(event.get("decision_logs"))
        primary_rejection = recorded_rejections[0] if recorded_rejections else None
        reason = str(
            action.get("reason")
            or action.get("close_reason")
            or detail.get("reason")
            or event.get("reason")
            or legacy_log_reason
            or primary_rejection
            or structured_log_reason
            or action_name
        )
        event.update(action_name=action_name, reason=reason)
        if primary_rejection:
            event["primary_rejection_reason"] = primary_rejection
        counts[reason] += 1
        actions[action_name] += 1
        rejections.update(recorded_rejections)
    return {
        "status": "observed" if events else "missing_history",
        "coverage": "not_verified_complete",
        "counts_by_reason": dict(counts),
        "counts_by_rejection_reason": dict(rejections),
        "counts_by_action": dict(actions),
        "events": events,
        "truncated": False,
    }


def _first_present(row: dict, keys: tuple[str, ...]) -> tuple[str | None, Any]:
    for key in keys:
        if row.get(key) not in (None, ""):
            return key, row[key]
    return None, None


def _normalized_fill_identity(row: dict) -> dict | None:
    _, raw_execution = _first_present(row, ("execution_id", "executionId", "exec_id"))
    _, raw_fill = _first_present(row, ("fill_id", "fillId", "deal_id", "dealId", "trade_id", "tradeId"))
    order_id = str(row.get("order_id") or "").strip()
    execution_id = str(raw_execution or "").strip()
    fill_id = str(raw_fill or "").strip()
    if fill_id:
        canonical = fill_id
        fill_source = "broker_fill_id"
    elif execution_id:
        canonical = execution_id
        fill_source = "broker_execution_id"
    elif order_id:
        canonical = f"order:{order_id}"
        fill_source = "order_id_fallback"
    else:
        return None
    if not execution_id:
        execution_id = canonical
        execution_source = "broker_fill_id" if raw_fill else "order_id_fallback"
    else:
        execution_source = "broker_execution_id"
    return {
        "fill_id": canonical,
        "execution_id": execution_id,
        "fill_id_source": fill_source,
        "execution_id_source": execution_source,
    }


def _normalized_fill_time(row: dict) -> tuple[str, str]:
    for key in ("filled_at", "executed_at", "execution_time", "fill_time"):
        parsed = _dt(row.get(key))
        if parsed is not None:
            return parsed.isoformat(), key
    observed = _dt(row.get("known_at"))
    if observed is None:  # _read_events always supplies known_at; retain a deterministic guard.
        observed = datetime.fromtimestamp(0, timezone.utc)
    return observed.isoformat(), "ledger_observed_at"


def _normalized_fill_fee(row: dict, *, price_currency: str) -> dict:
    fee_key, raw_fee = _first_present(
        row,
        ("fee_usd", "total_fee", "total_fees", "fee_amount", "fee", "fees", "commission", "commission_fee"),
    )
    fee_amount = _number(raw_fee)
    raw_fee_currency = str(row.get("fee_currency") or "").strip().upper()
    fee_currency = "USD" if fee_key == "fee_usd" else raw_fee_currency or price_currency
    if fee_key is None:
        status, reason = "missing", "fee_not_reported"
    elif fee_amount is None:
        status, reason = "invalid", "fee_not_numeric"
    elif fee_currency != "USD":
        status, reason = "currency_unsupported", "non_usd_fee_requires_fx"
    else:
        status, reason = "known", None
    return {
        "fee_amount": fee_amount,
        "fee_currency": fee_currency,
        "fee_usd": fee_amount if status == "known" else None,
        "fee_status": status,
        "fee_complete": status == "known",
        "fee_missing_reason": reason,
        "fee_source": fee_key,
    }


def _opportunity_id(row: dict) -> str | None:
    value = str(row.get("opportunity_id") or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,191}", value) else None


def _execution_opportunity_ids(row: dict) -> set[str]:
    """Return all explicit lifecycle anchors persisted on one fill."""
    values: set[str] = set()
    for key in ("opportunity_id", "entry_opportunity_id", "parent_opportunity_id"):
        value = _opportunity_id({"opportunity_id": row.get(key)})
        if value:
            values.add(value)
    return values


def _market_slot_id(row: dict) -> str | None:
    value = str(row.get("market_slot_id") or "").strip()
    return value if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,191}", value) else None


def _order_ids(value: Any, depth: int = 0) -> set[str]:
    """Extract persisted order IDs from a normalized decision event only."""
    if depth > 10:
        return set()
    if isinstance(value, dict):
        result: set[str] = set()
        for key, item in value.items():
            if key in {"order_id", "orderId"} and str(item or "").strip():
                result.add(str(item).strip())
            elif key in {"order_ids", "order_ids_submitted"} and isinstance(item, list):
                result.update(str(order).strip() for order in item if str(order or "").strip())
            elif isinstance(item, (dict, list)):
                result.update(_order_ids(item, depth + 1))
        return result
    if isinstance(value, list):
        result: set[str] = set()
        for item in value:
            result.update(_order_ids(item, depth + 1))
        return result
    return set()


def _order_mapping_key(row: dict, order_id: str) -> tuple[str, str, str] | None:
    broker = str(row.get("broker_provider") or "").strip().lower()
    account = str(row.get("account_id") or "").strip()
    order = str(order_id or "").strip()
    return (broker, account, order) if broker and account and order else None


def _attach_execution_opportunity_ids(rows: list[dict], decisions: list[dict]) -> list[dict]:
    """Use explicit IDs or an exact persisted decision/order relation only."""
    order_to_opportunities: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    order_to_entry_anchors: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    for decision in decisions:
        opportunity_id = _opportunity_id(decision)
        parent_id = _opportunity_id({"opportunity_id": decision.get("parent_opportunity_id")})
        if opportunity_id is None and parent_id is None:
            continue
        for order_id in _order_ids(decision):
            key = _order_mapping_key(decision, order_id)
            if key is not None:
                if opportunity_id is not None:
                    order_to_opportunities[key].add(opportunity_id)
                if parent_id is not None:
                    order_to_entry_anchors[key].add(parent_id)
    attached = []
    for row in rows:
        item = dict(row)
        key = _order_mapping_key(item, str(item.get("order_id") or ""))
        anchors = order_to_entry_anchors.get(key, set()) if key is not None else set()
        if not item.get("entry_opportunity_id") and len(anchors) == 1:
            item["entry_opportunity_id"] = next(iter(anchors))
            item["entry_opportunity_id_source"] = "decision_parent_order_id_exact"
            item.setdefault("parent_opportunity_id", next(iter(anchors)))
        explicit = _opportunity_id(item)
        entry_anchor = _opportunity_id({"opportunity_id": item.get("entry_opportunity_id")})
        if explicit is None and entry_anchor is not None:
            item["opportunity_id"] = entry_anchor
            item["opportunity_id_source"] = "execution_entry_anchor"
            explicit = entry_anchor
        if explicit is not None:
            item["opportunity_id"] = explicit
            item.setdefault("opportunity_id_source", "execution_recorded")
        else:
            candidates = order_to_opportunities.get(key, set()) if key is not None else set()
            if len(candidates) == 1:
                item["opportunity_id"] = next(iter(candidates))
                item["opportunity_id_source"] = "decision_order_id_exact"
            elif len(candidates) > 1:
                item["opportunity_linkage_status"] = "ambiguous_persisted_order_mapping"
        attached.append(item)
    return attached


def _sample_refs(row: dict) -> set[str]:
    refs = set()
    for key in ("market_sample_id", "market_snapshot_id", "daily_sample_id", "opportunity_sample_id", "opportunity_slot_id"):
        value = str(row.get(key) or "").strip()
        if value:
            refs.add(value)
    return refs


def _opportunity_links(decisions: list[dict], shadows: list[dict], executions: dict, market_samples: list[dict]) -> dict:
    """Build only persisted opportunity and parent-opportunity relationships."""
    links: dict[str, dict] = {}

    def link_for(row: dict) -> dict | None:
        opportunity_id = _opportunity_id(row)
        if opportunity_id is None:
            return None
        # Exit and partial-close events receive a fresh event opportunity ID, but
        # their persisted parent ID is the entry lifecycle anchor.  This is an
        # explicit relationship recorded by the worker, never a time heuristic.
        parent_opportunity_id = _opportunity_id({"opportunity_id": row.get("parent_opportunity_id")})
        lifecycle_id = parent_opportunity_id or opportunity_id
        link = links.get(lifecycle_id)
        if link is None:
            action = row.get("action") if isinstance(row.get("action"), dict) else {}
            link = {
                "opportunity_id": lifecycle_id,
                "related_opportunity_ids": [lifecycle_id],
                "opportunity_slot_id": str(row.get("opportunity_slot_id") or "").strip() or None,
                "known_at": row.get("known_at"),
                "symbol": str(row.get("symbol") or action.get("symbol") or action.get("option_symbol") or "").upper() or None,
                "strategy_variant": row.get("strategy_variant") or action.get("strategy_variant"),
                "market_samples": [],
                "decisions": [],
                "shadow_events": [],
                "execution_fills": [],
                "round_trips": [],
            }
            links[lifecycle_id] = link
        else:
            observed = str(row.get("opportunity_slot_id") or "").strip()
            if link["opportunity_slot_id"] is None and observed:
                link["opportunity_slot_id"] = observed
        if opportunity_id not in link["related_opportunity_ids"]:
            link["related_opportunity_ids"].append(opportunity_id)
        return link

    for decision in decisions:
        if (link := link_for(decision)) is not None:
            link["decisions"].append(decision)
    for shadow in shadows:
        if (link := link_for(shadow)) is not None:
            link["shadow_events"].append(shadow)
    for fill in executions.get("fills") or []:
        if (link := link_for(fill)) is not None:
            link["execution_fills"].append(fill)
    for trip in executions.get("round_trips") or []:
        identifiers = trip.get("opportunity_ids") if isinstance(trip.get("opportunity_ids"), list) else [trip.get("opportunity_id")]
        for opportunity_id in {str(value) for value in identifiers if _opportunity_id({"opportunity_id": value})}:
            if (link := link_for({"opportunity_id": opportunity_id, "known_at": trip.get("exit_at"), "symbol": trip.get("symbol")})) is not None:
                link["round_trips"].append(trip)

    samples_by_id: dict[str, list[dict]] = defaultdict(list)
    for sample in market_samples:
        if not isinstance(sample, dict):
            continue
        for identifier in (str(sample.get("sample_id") or "").strip(), _opportunity_id(sample)):
            if identifier:
                samples_by_id[identifier].append(sample)
        snapshot_id = str(sample.get("market_snapshot_id") or "").strip()
        if snapshot_id:
            samples_by_id[snapshot_id].append(sample)
    for link in links.values():
        references = {link["opportunity_id"], *link["related_opportunity_ids"]}
        for row in [*link["decisions"], *link["shadow_events"], *link["execution_fills"]]:
            references.update(_sample_refs(row))
        for ref in references:
            for sample in samples_by_id.get(ref, []):
                if sample not in link["market_samples"]:
                    link["market_samples"].append(sample)
        counts = {
            "decision_count": len(link["decisions"]),
            "shadow_event_count": len(link["shadow_events"]),
            "fill_count": len(link["execution_fills"]),
            "round_trip_count": len(link["round_trips"]),
            "market_sample_count": len(link["market_samples"]),
        }
        if counts["decision_count"] and counts["shadow_event_count"] and counts["fill_count"]:
            status = "full_path_observed"
        elif counts["decision_count"] and (counts["shadow_event_count"] or counts["fill_count"]):
            status = "partial_path_observed"
        elif counts["decision_count"] or counts["shadow_event_count"] or counts["fill_count"]:
            status = "event_only"
        else:
            status = "no_linked_events"
        link["linkage"] = {"status": status, "method": "exact_opportunity_id_or_persisted_decision_order_id", **counts}
        link["related_opportunity_ids"].sort()
        for key in ("market_samples", "decisions", "shadow_events", "execution_fills", "round_trips"):
            link[key].sort(key=lambda item: (str(item.get("known_at") or item.get("filled_at") or item.get("exit_at") or ""), str(item.get("evidence_sha256") or item.get("round_trip_id") or "")))
    items = sorted(links.values(), key=lambda item: (str(item.get("known_at") or ""), item["opportunity_id"]))
    unlinked_decisions = sum(_opportunity_id(row) is None for row in decisions)
    unlinked_shadows = sum(_opportunity_id(row) is None for row in shadows)
    unlinked_fills = sum(_opportunity_id(row) is None for row in executions.get("fills") or [])
    has_events = bool(decisions or shadows or executions.get("fills"))
    return {
        "status": "observed" if items else "unlinked_events_only" if has_events else "missing_history",
        "coverage": "exact_opportunity_id_or_persisted_decision_order_id_only",
        "items": items,
        "unlinked_decision_count": unlinked_decisions,
        "unlinked_shadow_event_count": unlinked_shadows,
        "unlinked_execution_fill_count": unlinked_fills,
        "truncated": False,
    }


def _market_slot_links(decisions: list[dict], shadows: list[dict], executions: dict, market_samples: list[dict]) -> dict:
    """Group recorded events by a shared market slot without time-based inference.

    An opportunity ID denotes one strategy attempt.  Actual and shadow attempts
    can therefore differ inside the same bar.  The persisted ``market_slot_id``
    is the explicit common key.  A child exit can point at the opening slot only
    through its persisted ``parent_opportunity_id``.
    """
    recorded_rows = [*decisions, *shadows, *(executions.get("fills") or [])]
    direct_slots: dict[str, set[str]] = defaultdict(set)
    parents: dict[str, set[str]] = defaultdict(set)
    for row in recorded_rows:
        opportunity_id = _opportunity_id(row)
        if opportunity_id is None:
            continue
        if slot_id := _market_slot_id(row):
            direct_slots[opportunity_id].add(slot_id)
        if parent_id := _opportunity_id({"opportunity_id": row.get("parent_opportunity_id")}):
            if parent_id != opportunity_id:
                parents[opportunity_id].add(parent_id)

    def slots_for_opportunity(opportunity_id: str, seen: frozenset[str] = frozenset()) -> set[str]:
        if opportunity_id in seen:
            return set()
        parent_ids = parents.get(opportunity_id, set())
        # A single persisted parent is a lifecycle anchor.  Conflicting parents
        # are left unresolved instead of choosing one implicitly.
        if len(parent_ids) == 1:
            parent_slots = slots_for_opportunity(next(iter(parent_ids)), seen | {opportunity_id})
            if len(parent_slots) == 1:
                return parent_slots
        return set(direct_slots.get(opportunity_id, set()))

    def slots_for_row(row: dict) -> set[str]:
        opportunity_id = _opportunity_id(row)
        if opportunity_id is not None:
            slots = slots_for_opportunity(opportunity_id)
            if len(slots) == 1:
                return slots
            if len(slots) > 1:
                return set()
        slot_id = _market_slot_id(row)
        return {slot_id} if slot_id else set()

    links: dict[str, dict] = {}

    def link_for(row: dict) -> dict | None:
        slot_ids = slots_for_row(row)
        if len(slot_ids) != 1:
            return None
        slot_id = next(iter(slot_ids))
        link = links.get(slot_id)
        if link is None:
            action = row.get("action") if isinstance(row.get("action"), dict) else {}
            link = {
                "market_slot_id": slot_id,
                "related_market_slot_ids": [slot_id],
                "related_opportunity_ids": [],
                "known_at": row.get("known_at"),
                "symbol": str(row.get("symbol") or action.get("symbol") or action.get("option_symbol") or "").upper() or None,
                "market_samples": [],
                "decisions": [],
                "shadow_events": [],
                "execution_fills": [],
                "round_trips": [],
            }
            links[slot_id] = link
        opportunity_id = _opportunity_id(row)
        if opportunity_id is not None and opportunity_id not in link["related_opportunity_ids"]:
            link["related_opportunity_ids"].append(opportunity_id)
        if direct_slot_id := _market_slot_id(row):
            if direct_slot_id not in link["related_market_slot_ids"]:
                link["related_market_slot_ids"].append(direct_slot_id)
        return link

    for decision in decisions:
        if (link := link_for(decision)) is not None:
            link["decisions"].append(decision)
    for shadow in shadows:
        if (link := link_for(shadow)) is not None:
            link["shadow_events"].append(shadow)
    for fill in executions.get("fills") or []:
        if (link := link_for(fill)) is not None:
            link["execution_fills"].append(fill)
    for trip in executions.get("round_trips") or []:
        identifiers = trip.get("opportunity_ids") if isinstance(trip.get("opportunity_ids"), list) else [trip.get("opportunity_id")]
        for opportunity_id in {str(value) for value in identifiers if _opportunity_id({"opportunity_id": value})}:
            if (link := link_for({"opportunity_id": opportunity_id, "known_at": trip.get("exit_at"), "symbol": trip.get("symbol")})) is not None:
                link["round_trips"].append(trip)

    samples_by_id: dict[str, list[dict]] = defaultdict(list)
    for sample in market_samples:
        if not isinstance(sample, dict):
            continue
        for identifier in (
            str(sample.get("sample_id") or "").strip(),
            str(sample.get("market_snapshot_id") or "").strip(),
            _opportunity_id(sample),
            _market_slot_id(sample),
        ):
            if identifier:
                samples_by_id[identifier].append(sample)
    for link in links.values():
        references = {
            link["market_slot_id"],
            *link["related_market_slot_ids"],
            *link["related_opportunity_ids"],
        }
        for row in [*link["decisions"], *link["shadow_events"], *link["execution_fills"]]:
            references.update(_sample_refs(row))
        for ref in references:
            for sample in samples_by_id.get(ref, []):
                if sample not in link["market_samples"]:
                    link["market_samples"].append(sample)
        counts = {
            "decision_count": len(link["decisions"]),
            "shadow_event_count": len(link["shadow_events"]),
            "fill_count": len(link["execution_fills"]),
            "round_trip_count": len(link["round_trips"]),
            "market_sample_count": len(link["market_samples"]),
        }
        if counts["decision_count"] and counts["shadow_event_count"] and counts["fill_count"]:
            status = "full_path_observed"
        elif counts["decision_count"] and (counts["shadow_event_count"] or counts["fill_count"]):
            status = "partial_path_observed"
        elif counts["decision_count"] or counts["shadow_event_count"] or counts["fill_count"]:
            status = "event_only"
        else:
            status = "no_linked_events"
        link["linkage"] = {
            "status": status,
            "method": "persisted_market_slot_id_or_persisted_parent_opportunity_id_or_persisted_decision_order_id",
            **counts,
        }
        link["related_market_slot_ids"].sort()
        link["related_opportunity_ids"].sort()
        for key in ("market_samples", "decisions", "shadow_events", "execution_fills", "round_trips"):
            link[key].sort(key=lambda item: (str(item.get("known_at") or item.get("filled_at") or item.get("exit_at") or ""), str(item.get("evidence_sha256") or item.get("round_trip_id") or "")))
    items = sorted(links.values(), key=lambda item: (str(item.get("known_at") or ""), item["market_slot_id"]))
    has_events = bool(decisions or shadows or executions.get("fills"))
    return {
        "status": "observed" if items else "unlinked_events_only" if has_events else "missing_history",
        "coverage": "persisted_market_slot_id_or_persisted_parent_opportunity_id_or_persisted_decision_order_id_only",
        "items": items,
        "unlinked_decision_count": sum(len(slots_for_row(row)) != 1 for row in decisions),
        "unlinked_shadow_event_count": sum(len(slots_for_row(row)) != 1 for row in shadows),
        "unlinked_execution_fill_count": sum(len(slots_for_row(row)) != 1 for row in (executions.get("fills") or [])),
        "truncated": False,
    }


def _execution_summary(rows: list[dict], day: str) -> dict:
    """Ledger submissions are NOT fills. FIFO is explicit accounting, not attribution."""
    fills_by_key, unconfirmed, simulated = {}, [], []
    for row in rows:
        if row.get("dry_run") or str(row.get("execution_mode") or "").lower() in {"dry_run", "shadow", "paper", "simulation"}:
            simulated.append(row)
            continue
        status = re.sub(r"[^a-z]", "", str(row.get("order_status") or row.get("status") or "").lower())
        explicit_qty = next((_number(row.get(key)) for key in ("filled_quantity", "filled_qty") if _number(row.get(key)) is not None), None)
        confirmed = status in {"filled", "fullyfilled", "partialfilled", "partiallyfilled"} or row.get("source") == "broker_manual_close" or (explicit_qty is not None and explicit_qty > 0)
        quantity = explicit_qty if explicit_qty is not None else _number(row.get("contracts") or row.get("quantity"))
        price = next((_number(row.get(key)) for key in ("avg_fill_price", "filled_price", "price") if _number(row.get(key)) is not None), None)
        known_ledger_schema = row.get("source") in {"order_reconciliation", "broker_manual_close"}
        if not known_ledger_schema and not any(_number(row.get(key)) is not None for key in ("avg_fill_price", "filled_price")):
            confirmed = False  # An order's limit price is not an average fill.
        if status in {"partialfilled", "partiallyfilled"} and explicit_qty is None and not known_ledger_schema:
            confirmed = False  # Requested quantity does not establish partial size.
        symbol = str(row.get("symbol") or row.get("option_symbol") or "").upper()
        contract = re.fullmatch(r"QQQ(\d{6})[CP]\d+(?:\.US)?", symbol)
        if not contract or contract.group(1) != date.fromisoformat(day).strftime("%y%m%d"):
            unconfirmed.append({**row, "fill_status": "non_qqq_0dte_or_unknown_contract"})
            continue
        if not confirmed or quantity is None or quantity <= 0 or price is None or price <= 0 or str(row.get("side") or "").lower() not in {"buy", "sell"}:
            unconfirmed.append({**row, "fill_status": "unconfirmed"})
            continue
        identity = _normalized_fill_identity(row)
        if identity is None:
            unconfirmed.append({**row, "fill_status": "missing_execution_identity"})
            continue
        raw_currency = str(row.get("currency") or row.get("settlement_currency") or "").strip().upper()
        currency = raw_currency or "USD"
        filled_at, filled_at_source = _normalized_fill_time(row)
        fee = _normalized_fill_fee(row, price_currency=currency)
        fill = {
            **row,
            **identity,
            **fee,
            "symbol": symbol,
            "side": str(row["side"]).lower(),
            "quantity": quantity,
            "filled_quantity": quantity,
            "price": price,
            "avg_fill_price": price,
            "filled_at": filled_at,
            "filled_at_source": filled_at_source,
            "currency": currency,
            "currency_source": "broker" if raw_currency else "qqq_usd_default",
            "fill_status": "confirmed",
        }
        ident = _hash([row.get("broker_provider"), row.get("account_id"), row.get("order_id"), symbol, fill["side"], fill["fill_id"]])
        old = fills_by_key.get(ident)
        # Reconciliation rows are cumulative order snapshots, not incremental fills.
        if old is None or (fill["quantity"], fill["known_at"]) > (old["quantity"], old["known_at"]):
            if old is not None and not fill["fee_complete"] and old["fee_complete"] and fill["quantity"] == old["quantity"]:
                fill.update({key: old[key] for key in ("fee_amount", "fee_currency", "fee_usd", "fee_status", "fee_complete", "fee_missing_reason", "fee_source")})
            fills_by_key[ident] = fill
        elif not old["fee_complete"] and fill["fee_complete"] and old["quantity"] == quantity:
            old.update({key: fill[key] for key in ("fee_amount", "fee_currency", "fee_usd", "fee_status", "fee_complete", "fee_missing_reason", "fee_source")})
    fills = sorted(fills_by_key.values(), key=lambda row: (row["filled_at"], row["fill_id"]))
    lots: dict[tuple, deque] = defaultdict(deque)
    trips, unmatched = [], []
    for fill in fills:
        # Missing account identity cannot safely be grouped with another record.
        if not fill.get("account_id") or not fill.get("broker_provider"):
            unmatched.append({"fill_id": fill["fill_id"], "quantity": fill["quantity"], "reason": "missing_account_context"})
            continue
        key = (fill["broker_provider"], fill["account_id"], fill["symbol"])
        remaining = fill["quantity"]
        while remaining > 1e-9 and lots[key] and lots[key][0]["fill"]["side"] != fill["side"]:
            lot = lots[key][0]
            entry = lot["fill"]
            quantity = min(remaining, lot["remaining"])
            gross = (fill["price"] - entry["price"]) * quantity * 100 * (1 if entry["side"] == "buy" else -1)
            fees = None if entry["fee_usd"] is None or fill["fee_usd"] is None else entry["fee_usd"] * quantity / entry["quantity"] + fill["fee_usd"] * quantity / fill["quantity"]
            strategy = entry.get("entry_strategy_variant") or entry.get("strategy_variant")
            exit_strategy = fill.get("entry_strategy_variant") or fill.get("strategy_variant")
            entry_opportunity_id = _opportunity_id(entry) or _opportunity_id({"opportunity_id": entry.get("entry_opportunity_id")})
            exit_parent_opportunity_id = _opportunity_id({"opportunity_id": fill.get("parent_opportunity_id")}) or _opportunity_id({"opportunity_id": fill.get("entry_opportunity_id")})
            if entry_opportunity_id and exit_parent_opportunity_id == entry_opportunity_id:
                opportunity_ids = [entry_opportunity_id]
            else:
                opportunity_ids = sorted(_execution_opportunity_ids(entry) | _execution_opportunity_ids(fill))
            trips.append({"round_trip_id": _hash([entry["fill_id"], fill["fill_id"], quantity]), "account_id": fill["account_id"], "broker_provider": fill["broker_provider"], "symbol": fill["symbol"], "quantity": quantity, "entry_at": entry["filled_at"], "exit_at": fill["filled_at"], "entry_filled_at": entry["filled_at"], "exit_filled_at": fill["filled_at"], "entry_price": entry["price"], "exit_price": fill["price"], "entry_avg_fill_price": entry["avg_fill_price"], "exit_avg_fill_price": fill["avg_fill_price"], "entry_side": entry["side"], "entry_fill_id": entry["fill_id"], "exit_fill_id": fill["fill_id"], "entry_execution_id": entry["execution_id"], "exit_execution_id": fill["execution_id"], "currency": "USD", "fee_status": "known" if fees is not None else "missing", "gross_pnl_usd": round(gross, 6), "fees_usd": round(fees, 6) if fees is not None else None, "net_pnl_usd": round(gross - fees, 6) if fees is not None else None, "strategy_variant": strategy if strategy and strategy == exit_strategy else None, "attribution": "matching_recorded_strategy" if strategy and strategy == exit_strategy else "unknown", "matching_method": "same_account_contract_fifo", "opportunity_id": opportunity_ids[0] if len(opportunity_ids) == 1 else None, "opportunity_ids": opportunity_ids, "opportunity_linkage_status": "exact_opportunity_id" if len(opportunity_ids) == 1 else "multiple_linked_opportunities" if opportunity_ids else "unlinked"})
            lot["remaining"] -= quantity
            remaining -= quantity
            if lot["remaining"] <= 1e-9:
                lots[key].popleft()
        if remaining > 1e-9:
            if fill["side"] == "sell":
                # Without position-effect facts an unmatched sell may close a
                # missing entry. Never invent a short opening from it.
                unmatched.append({"fill_id": fill["fill_id"], "quantity": remaining, "reason": "sell_without_observed_long_entry"})
            else:
                lots[key].append({"fill": fill, "remaining": remaining})
    for queue in lots.values():
        unmatched.extend({"fill_id": lot["fill"]["fill_id"], "quantity": lot["remaining"], "reason": "unmatched_same_day_fill"} for lot in queue)
    gross = round(sum(trip["gross_pnl_usd"] for trip in trips), 6) if trips else None
    net = round(sum(trip["net_pnl_usd"] for trip in trips), 6) if trips and all(trip["net_pnl_usd"] is not None for trip in trips) else None
    fee_counts = Counter(fill["fee_status"] for fill in fills)
    known_fee_count = fee_counts["known"]
    unsupported_fee_count = fee_counts["currency_unsupported"]
    missing_fee_count = len(fills) - known_fee_count - unsupported_fee_count
    fee_status = "no_confirmed_fills" if not fills else "complete" if known_fee_count == len(fills) else "partial" if known_fee_count else "missing"
    if not trips:
        net_reason = "no_closed_round_trips"
    elif net is None:
        net_reason = "fees_incomplete_for_matched_fills"
    else:
        net_reason = "available_for_matched_round_trips"
    fallback_identity_count = sum(fill["execution_id_source"] == "order_id_fallback" for fill in fills)
    broker_identity_count = len(fills) - fallback_identity_count
    broker_fill_time_count = sum(fill["filled_at_source"] != "ledger_observed_at" for fill in fills)
    observed_time_fallback_count = len(fills) - broker_fill_time_count
    if not fills:
        execution_evidence_status = "no_confirmed_fills"
        execution_evidence_complete = None
    elif fallback_identity_count == 0 and observed_time_fallback_count == 0:
        execution_evidence_status = "complete"
        execution_evidence_complete = True
    else:
        execution_evidence_status = "partial"
        execution_evidence_complete = False
    execution_evidence = {
        "status": execution_evidence_status,
        "confirmed_fill_count": len(fills),
        "broker_execution_identity_count": broker_identity_count,
        "order_id_fallback_count": fallback_identity_count,
        "broker_fill_time_count": broker_fill_time_count,
        "observed_time_fallback_count": observed_time_fallback_count,
        "complete": execution_evidence_complete,
    }
    fee_quality = {
        "status": fee_status,
        "confirmed_fill_count": len(fills),
        "known_fee_fill_count": known_fee_count,
        "missing_fee_fill_count": missing_fee_count,
        "unsupported_currency_fill_count": unsupported_fee_count,
        "fee_coverage_pct": round(known_fee_count / len(fills) * 100, 4) if fills else None,
        "net_pnl_eligible": bool(trips and net is not None),
    }
    return {
        "status": "observed" if fills else "unconfirmed_only" if rows else "no_observed_fills",
        "coverage": "not_verified_complete",
        "fills": fills,
        "round_trips": trips,
        "unconfirmed": unconfirmed,
        "simulated": simulated,
        "unmatched": unmatched,
        "gross_pnl_usd": gross,
        "net_pnl_usd": net,
        "net_pnl_reason": net_reason,
        "fee_status": fee_status,
        "fee_complete": fee_status == "complete",
        "fee_complete_count": known_fee_count,
        "fee_missing_count": missing_fee_count,
        "fee_unsupported_currency_count": unsupported_fee_count,
        "fee_missing_fill_ids": [fill["fill_id"] for fill in fills if not fill["fee_complete"]],
        "fee_quality": fee_quality,
        "execution_evidence": execution_evidence,
        "execution_evidence_status": execution_evidence_status,
        "execution_evidence_complete": execution_evidence_complete,
        "broker_execution_identity_count": broker_identity_count,
        "order_id_fallback_count": fallback_identity_count,
        "broker_fill_time_count": broker_fill_time_count,
        "observed_time_fallback_count": observed_time_fallback_count,
        "pnl_scope": "matched_same_day_confirmed_long_option_fills_only",
        "daily_pnl_complete": False,
        "truncated": False,
    }


def _funnel_text(value: Any) -> str | None:
    """Return a bounded reason/identifier fragment safe for aggregate display."""
    text = str(value or "").strip()
    if not text or _SENSITIVE_FACT_KEY.search(text):
        return None
    return text[:180]


def _funnel_counts(counter: Counter) -> dict[str, int]:
    return {key: int(value) for key, value in sorted(counter.items(), key=lambda item: (-item[1], item[0])) if key}


def _funnel_action(row: dict) -> tuple[str, dict, dict]:
    raw = row.get("action")
    action = raw if isinstance(raw, dict) else {}
    detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
    name = _funnel_text(action.get("action") or row.get("action_name") or (raw if isinstance(raw, str) else row.get("event"))) or "unknown"
    return name, action, detail


def _funnel_event_type(row: dict) -> str:
    return str(row.get("event_type") or row.get("event") or "strategy_decision").strip().lower().replace("-", "_")


def _funnel_opportunity_id(row: dict) -> str | None:
    _, action, _ = _funnel_action(row)
    return _funnel_text(row.get("opportunity_id") or action.get("opportunity_id"))


def _funnel_order_ids(row: dict) -> set[str]:
    """Extract only persisted order IDs; an intent or limit price is not an order."""
    action = row.get("action") if isinstance(row.get("action"), dict) else {}
    detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
    containers = [row, action, detail]
    result: set[str] = set()
    for container in containers:
        for key in ("order_id", "orderId"):
            value = _funnel_text(container.get(key))
            if value:
                result.add(value)
        for key in ("order_ids", "order_ids_submitted"):
            values = container.get(key)
            if isinstance(values, (list, tuple, set)):
                result.update(value for item in values if (value := _funnel_text(item)))
        for key in ("order", "orders"):
            value = container.get(key)
            ordered = value if isinstance(value, list) else [value]
            for order in ordered:
                if isinstance(order, dict) and (order_id := _funnel_text(order.get("order_id") or order.get("orderId"))):
                    result.add(order_id)
    return result


def _funnel_row_identity(row: dict, kind: str) -> str:
    event_type = _funnel_event_type(row)
    if event_type in {"shadow_entry", "shadow_exit"}:
        return _hash([
            row.get("owner_id"), row.get("broker_provider"), row.get("account_id"),
            row.get("instance_id"), event_type, _event_id(row, row, event_type),
        ])
    for key in ("event_id", "decision_id", "shadow_event_id", "fill_id", "execution_id"):
        if value := _funnel_text(row.get(key)):
            return f"{kind}:{value}"
    action_name, _, _ = _funnel_action(row)
    return _hash({
        "kind": kind,
        "event_type": _funnel_event_type(row),
        "action": action_name,
        "at": row.get("at") or row.get("timestamp") or row.get("bar_utc"),
        "opportunity_id": _funnel_opportunity_id(row),
        "order_ids": sorted(_funnel_order_ids(row)),
    })


def _funnel_dedupe(rows: list[dict], kind: str) -> list[dict]:
    seen: set[str] = set()
    result = []
    for row in rows:
        identity = _funnel_row_identity(row, kind)
        if identity in seen:
            continue
        seen.add(identity)
        result.append(row)
    return result


def _funnel_read_source(
    path: Path,
    *,
    root: Path,
    owner: str,
    day: str,
    kind: str,
    archive_for_session: bool,
) -> tuple[list[dict], dict | None]:
    """Read a bounded, owner-scoped evidence source without persisting raw rows."""
    if not path.is_file() or not _within(path, root / "data") or not _plain_path(path, root):
        return [], None
    accepted: list[dict] = []
    malformed = unknown_time = 0
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    malformed += 1
                    continue
                if not isinstance(row, dict):
                    malformed += 1
                    continue
                row_owner = str(row.get("owner_id") or "").strip().lower()
                if row_owner and row_owner != owner:
                    continue
                if archive_for_session:
                    recorded_day = str(row.get("session_date") or "").strip()
                    if recorded_day and recorded_day != day:
                        continue
                else:
                    when = _event_time(row, decision=kind not in {"execution_ledger", "order_lifecycle"})
                    if when is None:
                        unknown_time += 1
                        continue
                    if when.astimezone(NY).date().isoformat() != day:
                        continue
                accepted.append(row)
    except (OSError, UnicodeError):
        return [], {
            "path": path.relative_to(root).as_posix(), "type": kind, "row_count": 0,
            "malformed_rows": malformed, "unknown_event_time_rows": unknown_time,
            "unreadable": True,
        }
    identities = sorted(_funnel_row_identity(row, kind) for row in accepted)
    return accepted, {
        "path": path.relative_to(root).as_posix(), "type": kind, "row_count": len(accepted),
        "malformed_rows": malformed, "unknown_event_time_rows": unknown_time,
        "sha256": _hash(identities), "unreadable": False,
    }


def _funnel_pick_source(
    primary: tuple[Path, str, bool],
    fallback: tuple[Path, str, bool] | None,
    *,
    root: Path,
    owner: str,
    day: str,
) -> tuple[list[dict], list[dict]]:
    """Prefer immutable session archives; use a tail only if that archive has no row."""
    primary_rows, primary_source = _funnel_read_source(
        primary[0], root=root, owner=owner, day=day, kind=primary[1], archive_for_session=primary[2]
    )
    fallback_rows: list[dict] = []
    fallback_source: dict | None = None
    if fallback is not None:
        fallback_rows, fallback_source = _funnel_read_source(
            fallback[0], root=root, owner=owner, day=day, kind=fallback[1], archive_for_session=fallback[2]
        )
    sources = [source for source in (primary_source, fallback_source) if source is not None]
    if primary_rows:
        for source in sources:
            source["selected"] = source is primary_source
        return primary_rows, sources
    if fallback_rows:
        for source in sources:
            source["selected"] = source is fallback_source
        return fallback_rows, sources
    for source in sources:
        source["selected"] = False
    return [], sources


def _dte_worker_instances(root: Path, owner: str) -> dict[str, list[Path]]:
    instance_root = root / "data" / "owners" / owner / "worker_instances"
    grouped = {worker_type: [] for worker_type in _DTE_WORKER_TYPES}
    for manifest_path in sorted(instance_root.glob("*/instance.json")):
        if not _within(manifest_path, instance_root) or not _plain_path(manifest_path, root):
            continue
        manifest = _read(manifest_path)
        worker_type = str(manifest.get("worker_type") or "").strip().lower()
        if worker_type not in grouped or str(manifest.get("owner_id") or "").strip().lower() != owner:
            continue
        grouped[worker_type].append(manifest_path.parent)
    return grouped


def _funnel_reason_for_decision(row: dict) -> str | None:
    action_name, action, detail = _funnel_action(row)
    return _funnel_text(
        action.get("reason")
        or action.get("close_reason")
        or detail.get("reason")
        or row.get("reason")
        or _last_log_reason(row.get("logs"))
        or _last_log_reason(row.get("decision_logs"))
        or action_name
    )


def _funnel_confirmed_fill_key(row: dict) -> str | None:
    if row.get("dry_run") or str(row.get("execution_mode") or "").lower() in {"dry_run", "shadow", "paper", "simulation"}:
        return None
    status = re.sub(r"[^a-z]", "", str(row.get("order_status") or row.get("status") or "").lower())
    quantity = next((_number(row.get(key)) for key in ("filled_quantity", "filled_qty", "quantity", "contracts") if _number(row.get(key)) is not None), None)
    price = next((_number(row.get(key)) for key in ("avg_fill_price", "filled_price", "avg_price", "price") if _number(row.get(key)) is not None), None)
    confirmed = status in {"filled", "fullyfilled", "partialfilled", "partiallyfilled"} or (quantity is not None and quantity > 0)
    if not confirmed or quantity is None or quantity <= 0 or price is None or price <= 0:
        return None
    identity = _funnel_text(row.get("fill_id") or row.get("execution_id") or row.get("order_id"))
    if not identity:
        return None
    return _hash([identity, row.get("side"), row.get("symbol") or row.get("option_symbol"), quantity, price])


def _dte_execution_funnel(root: Path, owner: str, day: str) -> dict:
    """Group passive worker evidence by declared 0DTE/1DTE worker type.

    This supplement does not add 1DTE events to the 0DTE market report or PnL.
    It only makes the candidate-to-order-to-fill boundary explicit for review.
    """
    instances_by_type = _dte_worker_instances(root, owner)
    groups = []
    all_sources = []
    for worker_type, (dte, label) in sorted(_DTE_WORKER_TYPES.items(), key=lambda item: item[1][0]):
        decision_rows: list[dict] = []
        opportunity_rows: list[dict] = []
        shadow_rows: list[dict] = []
        ledger_rows: list[dict] = []
        lifecycle_rows: list[dict] = []
        sources: list[dict] = []
        for instance in instances_by_type[worker_type]:
            selections = (
                ("decision", (instance / "decision_archive" / f"{day}.jsonl", "decision_archive", True), (instance / "decision_tail.jsonl", "decision_tail", False)),
                ("opportunity", (instance / "opportunity_events" / f"{day}.jsonl", "opportunity_event_archive", True), (instance / "opportunity_event_tail.jsonl", "opportunity_event_tail", False)),
                ("shadow", (instance / "shadow_observation_archive" / f"{day}.jsonl", "shadow_observation_archive", True), (instance / "shadow_observation_tail.jsonl", "shadow_observation_tail", False)),
                ("ledger", (instance / "execution_ledger.jsonl", "execution_ledger", False), None),
                ("lifecycle", (instance / "order_lifecycle.jsonl", "order_lifecycle", False), None),
            )
            for target, primary, fallback in selections:
                selected, evidence = _funnel_pick_source(primary, fallback, root=root, owner=owner, day=day)
                for source in evidence:
                    source.update(dte=dte, worker_type=worker_type)
                sources.extend(evidence)
                if target == "decision":
                    decision_rows.extend(selected)
                elif target == "opportunity":
                    opportunity_rows.extend(selected)
                elif target == "shadow":
                    shadow_rows.extend(selected)
                elif target == "ledger":
                    ledger_rows.extend(selected)
                else:
                    lifecycle_rows.extend(selected)
        decision_rows = _funnel_dedupe(decision_rows, "decision")
        opportunity_rows = _funnel_dedupe(opportunity_rows, "opportunity")
        shadow_rows = _funnel_dedupe(shadow_rows, "shadow")
        ledger_rows = _funnel_dedupe(ledger_rows, "execution")
        lifecycle_rows = _funnel_dedupe(lifecycle_rows, "order_lifecycle")
        lifecycle_fill_rows: list[dict] = []
        for lifecycle in lifecycle_rows:
            for leg in _reconciliation_ledger_rows(lifecycle, include_submitted=False):
                enriched = dict(leg)
                for key in ("owner_id", "account_id", "broker_provider", "instance_id", "execution_mode", "opportunity_id", "market_slot_id", "position_group_id"):
                    if lifecycle.get(key) is not None:
                        enriched.setdefault(key, lifecycle[key])
                enriched.setdefault("source", "order_reconciliation")
                enriched.setdefault("lifecycle_event_id", lifecycle.get("event_id"))
                lifecycle_fill_rows.append(enriched)
        ledger_rows = _funnel_dedupe([*ledger_rows, *lifecycle_fill_rows], "execution")
        source_available = bool(sources)
        accepted_rows = len(decision_rows) + len(opportunity_rows) + len(shadow_rows) + len(ledger_rows) + len(lifecycle_rows)
        if not instances_by_type[worker_type]:
            status = "not_configured"
        elif not source_available:
            status = "missing_history"
        else:
            status = "observed" if accepted_rows else "source_present_no_events"

        action_counts, strategy_rejections = Counter(), Counter()
        no_trade_reasons, gate_blocks, gate_errors, gate_quality_reasons = Counter(), Counter(), Counter(), Counter()
        candidate_evaluation_count = candidate_intent_count = entry_allowed_intent_count = recording_only_intent_count = orders_sent_event_count = 0
        shadow_entry_count = shadow_exit_count = entry_unconfirmed_count = entry_gate_blocked_count = no_trade_count = 0
        entry_submission_event_count = 0
        submitted_order_ids: set[str] = set()
        candidate_intent_ids: set[str] = set()
        entry_outcome_ids: set[str] = set()
        candidate_intent_missing_id_count = 0
        partial_entry_reconciliation_count = 0
        manual_review_lock_count = 0
        selected_contract_symbols: set[str] = set()
        selected_contract_specs: set[tuple[float, str]] = set()

        combined_events = _funnel_dedupe([*opportunity_rows, *shadow_rows], "opportunity")
        for event in combined_events:
            event_type = _funnel_event_type(event)
            if event_type == "shadow_entry":
                shadow_entry_count += 1
                continue
            if event_type == "shadow_exit":
                shadow_exit_count += 1
                continue
            if event_type == "worker_lifecycle":
                continue
            candidate_evaluation_count += 1
            for reason in {_funnel_text(value) for value in _recorded_rejection_reasons(event)}:
                if reason:
                    strategy_rejections[reason] += 1
            intents = event.get("intents")
            if not isinstance(intents, list) or not intents:
                continue
            for intent in intents:
                if not isinstance(intent, dict):
                    continue
                symbol = str(intent.get("option_symbol") or intent.get("symbol") or intent.get("contract_symbol") or "").strip().upper()
                if symbol:
                    selected_contract_symbols.add(symbol)
                strike = intent.get("strike")
                right = str(intent.get("right") or "").strip().upper()
                right = {"CALL": "C", "PUT": "P"}.get(right, right)
                try:
                    if strike is not None and right in {"C", "P"}:
                        selected_contract_specs.add((round(float(strike), 4), right))
                except (TypeError, ValueError):
                    pass
            candidate_intent_count += 1
            if event.get("entry_allowed") is True:
                entry_allowed_intent_count += 1
            if event.get("recording_only") is True:
                recording_only_intent_count += 1
            opportunity_id = _funnel_opportunity_id(event)
            if opportunity_id:
                candidate_intent_ids.add(opportunity_id)
            else:
                candidate_intent_missing_id_count += 1
            if event.get("orders_sent") is True:
                orders_sent_event_count += 1
                entry_submission_event_count += 1
                submitted_order_ids.update(_funnel_order_ids(event))

        for decision in decision_rows:
            if _funnel_event_type(decision) == "worker_lifecycle" or decision.get("safety_event"):
                continue
            action_name, action, detail = _funnel_action(decision)
            action_counts[action_name] += 1
            if action_name == "no_trade":
                no_trade_count += 1
                recorded_reasons = _recorded_rejection_reasons(decision)
                if recorded_reasons:
                    for reason in recorded_reasons:
                        no_trade_reasons[reason] += 1
                elif reason := _funnel_reason_for_decision(decision):
                    no_trade_reasons[reason] += 1
            submitted_action_names = {"entry", "entry_submitted", "entry_submit", "entry_order_submitted"}
            if action_name in {*submitted_action_names, "entry_unconfirmed"} and (opportunity_id := _funnel_opportunity_id(decision)):
                entry_outcome_ids.add(opportunity_id)
            if action_name in submitted_action_names:
                entry_submission_event_count += 1
                submitted_order_ids.update(_funnel_order_ids(decision))
            if action_name != "entry_unconfirmed":
                continue
            entry_unconfirmed_count += 1
            gate = detail.get("entry_market_data_gate") if isinstance(detail.get("entry_market_data_gate"), dict) else {}
            step = _funnel_text(detail.get("step"))
            if gate or (step and step.startswith("entry_market_data_gate")):
                entry_gate_blocked_count += 1
                if error := _funnel_text(detail.get("error")):
                    gate_errors[error] += 1
                for block in gate.get("blocks") if isinstance(gate.get("blocks"), list) else []:
                    if text := _funnel_text(block):
                        gate_blocks[text] += 1
                quality = gate.get("quality") if isinstance(gate.get("quality"), dict) else {}
                for reason in quality.get("reasons") if isinstance(quality.get("reasons"), list) else []:
                    if text := _funnel_text(reason):
                        gate_quality_reasons[text] += 1

        for lifecycle in lifecycle_rows:
            event_name = _funnel_event_type(lifecycle)
            if event_name in {"entry_submitted", "entry_submit", "entry_order_submitted"}:
                entry_submission_event_count += 1
                submitted_order_ids.update(_funnel_order_ids(lifecycle))
            if event_name == "entry_reconciliation":
                detail = lifecycle.get("detail") if isinstance(lifecycle.get("detail"), dict) else {}
                if detail.get("all_expected_filled") is False or lifecycle.get("all_expected_filled") is False:
                    partial_entry_reconciliation_count += 1
            if event_name == "manual_review_lock" or lifecycle.get("manual_review_lock"):
                manual_review_lock_count += 1

        confirmed_fill_keys = {key for row in ledger_rows if (key := _funnel_confirmed_fill_key(row))}
        source_summary = {
            "duplicate_shadow_event_count": len(opportunity_rows) + len(shadow_rows) - len(combined_events),
            "instance_count": len(instances_by_type[worker_type]),
            "source_count": len(sources),
            "selected_source_count": sum(bool(source.get("selected")) for source in sources),
            "accepted_row_count": accepted_rows,
            "nested_fill_row_count": len(lifecycle_fill_rows),
            "malformed_row_count": sum(int(source.get("malformed_rows") or 0) for source in sources),
            "unknown_event_time_row_count": sum(int(source.get("unknown_event_time_rows") or 0) for source in sources),
            "unreadable_source_count": sum(bool(source.get("unreadable")) for source in sources),
        }
        unavailable = status in {"not_configured", "missing_history"}
        funnel = {
            "candidate_evaluation_count": None if unavailable else candidate_evaluation_count,
            "candidate_intent_count": None if unavailable else candidate_intent_count,
            "entry_allowed_intent_count": None if unavailable else entry_allowed_intent_count,
            "recording_only_intent_count": None if unavailable else recording_only_intent_count,
            "entry_unconfirmed_count": None if unavailable else entry_unconfirmed_count,
            "entry_market_data_gate_blocked_count": None if unavailable else entry_gate_blocked_count,
            "entry_submission_event_count": None if unavailable else entry_submission_event_count,
            "submitted_order_id_count": None if unavailable else len(submitted_order_ids),
            "orders_sent_event_count": None if unavailable else orders_sent_event_count,
            "confirmed_fill_count": None if unavailable else len(confirmed_fill_keys),
            "partial_entry_reconciliation_count": None if unavailable else partial_entry_reconciliation_count,
            "manual_review_lock_count": None if unavailable else manual_review_lock_count,
            "shadow_entry_count": None if unavailable else shadow_entry_count,
            "shadow_exit_count": None if unavailable else shadow_exit_count,
            "strategy_decision_count": None if unavailable else sum(action_counts.values()),
            "no_trade_count": None if unavailable else no_trade_count,
            "intent_without_entry_outcome_count": None if unavailable else len(candidate_intent_ids - entry_outcome_ids),
            "candidate_intent_missing_id_count": None if unavailable else candidate_intent_missing_id_count,
            "selected_contract_symbols": sorted(selected_contract_symbols),
            "selected_contract_specs": [{"strike": strike, "right": right} for strike, right in sorted(selected_contract_specs)],
        }
        groups.append({
            "dte": dte,
            "label": label,
            "worker_type": worker_type,
            "status": status,
            "coverage": "owner_scoped_worker_event_archives_with_tail_fallback;_candidate_intents_are_not_orders_or_fills",
            "funnel": funnel,
            "reasons": {
                "strategy_rejection_reason_counts": _funnel_counts(strategy_rejections),
                "no_trade_reason_counts": _funnel_counts(no_trade_reasons),
                "entry_gate_block_counts": _funnel_counts(gate_blocks),
                "entry_gate_error_counts": _funnel_counts(gate_errors),
                "entry_gate_quality_reason_counts": _funnel_counts(gate_quality_reasons),
                "action_counts": _funnel_counts(action_counts),
            },
            "source_summary": source_summary,
            "sources": sources,
            "truncated": False,
            "selected_contract_symbols": sorted(selected_contract_symbols),
            "selected_contract_specs": [{"strike": strike, "right": right} for strike, right in sorted(selected_contract_specs)],
        })
        all_sources.extend(sources)
    observed = sum(group["status"] in {"observed", "source_present_no_events"} for group in groups)
    return {
        "status": "observed" if observed == len(groups) else "partial" if observed else "missing_history",
        "coverage": "owner_scoped_worker_instances_grouped_by_declared_qqq_0dte_or_qqq_1dte_type",
        "groups": groups,
        "sources": all_sources,
        "truncated": False,
    }


def _record_strategy_execution_feedback(root: Path, owner: str, day: str, fills: list[dict]) -> dict[str, Any]:
    """Attach explicit worker fills to the canonical release/version chain.

    Historical or ownerless rows stay in the daily report but are not guessed
    into a version. The write is idempotent, so rebuilding a report only
    re-reads the same feedback record.
    """
    if not owner or not fills:
        return {"recorded_count": 0, "unlinked_count": 0, "feedback_ids": []}
    try:
        records = load_strategy_workspace_records(owner_id=owner, instance="0dte", root=root)
    except StrategyVersionError:
        return {"recorded_count": 0, "unlinked_count": len(fills), "feedback_ids": [], "status": "canonical_store_unreadable"}
    releases = [row for row in records.get("releases", []) if isinstance(row, dict)]
    activations = [row for row in records.get("activations", []) if isinstance(row, dict)]
    by_legacy = {str(row.get("legacy_release_id") or row.get("release_id") or ""): row for row in releases}
    recorded: list[str] = []
    unlinked = 0
    for fill in fills:
        if not isinstance(fill, dict):
            continue
        legacy_release_id = str(fill.get("strategy_release_release_id") or fill.get("strategy_release_approval_id") or "").strip()
        release = by_legacy.get(legacy_release_id)
        version_id = str(release.get("version_id") or "") if release else ""
        event_id = str(fill.get("fill_id") or fill.get("execution_id") or fill.get("order_id") or _hash(fill)).strip()
        if not version_id or not event_id:
            unlinked += 1
            continue
        release_keys = {
            legacy_release_id,
            str(release.get("release_id") or ""),
            str(release.get("legacy_release_id") or ""),
        } - {""}
        activation = next(
            (row for row in reversed(activations)
             if str(row.get("release_id") or "") in release_keys
             or str(row.get("legacy_release_id") or "") in release_keys),
            {},
        )
        activation_id = str(activation.get("activation_id") or "") or None
        occurred_at = fill.get("filled_at") or fill.get("executed_at") or fill.get("at")
        try:
            row = append_execution_feedback(
                owner_id=owner,
                instance="0dte",
                version_id=version_id,
                event_id=event_id,
                event_type="execution_fill",
                occurred_at=str(occurred_at or "") or None,
                payload=fill,
                release_id=str(release.get("release_id") or legacy_release_id),
                activation_id=activation_id,
                source_ref=f"daily_research:{day}:execution:{event_id}",
                idempotency_key=f"execution_fill:{day}:{event_id}:{version_id}",
                root=root,
                account_id=fill.get("account_id"),
                broker_provider=fill.get("broker_provider"),
                position_id=fill.get("position_id") or fill.get("round_trip_id"),
                order_id=fill.get("order_id"),
                fill_id=fill.get("fill_id"),
                entry_activation_id=activation_id,
                entry_release_id=str(release.get("release_id") or legacy_release_id),
                evidence_kind="live_fill",
                metrics={key: fill[key] for key in ("quantity", "filled_quantity", "price", "avg_fill_price", "fee_usd") if fill.get(key) is not None},
            )
        except StrategyVersionError:
            unlinked += 1
            continue
        recorded.append(str(row.get("feedback_id") or ""))
    return {"recorded_count": len(recorded), "unlinked_count": unlinked, "feedback_ids": recorded,
            "status": "recorded" if recorded else "none_linked"}


def _build(root: Path, owner: str, day: str) -> dict:
    from api.services.qqq_daily_research_market import build_market_research
    from api.services.qqq_daily_research_quality import build_collection_health, build_dte_selected_contract_coverage
    research = build_market_research(root, day)
    decisions, shadows, lifecycle, ledger, sources, ingestion = _read_events(root, owner, day)
    ledger = _attach_execution_opportunity_ids(ledger, decisions)
    decision_summary = _decision_summary(decisions)
    executions = _execution_summary(ledger, day)
    strategy_feedback = _record_strategy_execution_feedback(root, owner, day, executions.get("fills") or [])
    dte_execution_funnel = _dte_execution_funnel(root, owner, day)
    dte_selected_coverage = build_dte_selected_contract_coverage(
        root,
        day,
        dte_execution_funnel.get("groups") if isinstance(dte_execution_funnel, dict) else [],
        owner_id=owner,
    )
    dte_execution_funnel["selected_contract_coverage"] = dte_selected_coverage
    quality = dict(research.get("data_quality") or {})
    collection_health = build_collection_health(
        root,
        owner,
        day,
        market_quality=quality,
        executions=executions,
        dte_selected_contract_coverage=dte_selected_coverage,
    )
    if isinstance(collection_health.get("option_quotes"), dict):
        collection_health["option_quotes"]["dte_selected_contract_coverage"] = dte_selected_coverage
    quality["quality_layers"] = collection_health.get("quality_layers") or {}
    quality["dte_quality"] = collection_health.get("dte_quality") or {}
    quality["entry_status"] = (quality.get("quality_layers") or {}).get("entry_opportunities", "unknown")
    quality["research_status"] = (
        "blocked"
        if any(
            str((quality.get("dte_quality") or {}).get(str(dte), {}).get("research_status") or "unknown") == "blocked"
            for dte in (0, 1)
        )
        else "unknown"
        if any(
            str((quality.get("dte_quality") or {}).get(str(dte), {}).get("research_status") or "unknown") == "unknown"
            for dte in (0, 1)
        )
        else "degraded"
        if any(
            str((quality.get("dte_quality") or {}).get(str(dte), {}).get("research_status") or "unknown") == "degraded"
            for dte in (0, 1)
        )
        else "ready"
    )
    quality["release_status"] = "blocked" if quality["research_status"] in {"blocked", "unknown"} else quality["research_status"]
    reasons = list(quality.get("reasons") or quality.get("warnings") or [])
    if not decisions:
        reasons.append("decision_history_missing")
    if executions["fills"] and executions["net_pnl_usd"] is None:
        reasons.append("actual_net_pnl_unavailable")
    if executions.get("fee_status") in {"missing", "partial"}:
        reasons.append("execution_fee_data_incomplete")
    elif executions.get("fee_status") == "no_confirmed_fills" and executions.get("unconfirmed"):
        reasons.append("execution_fee_data_missing")
    if any(ingestion.get(key) for key in ("malformed_rows", "unknown_event_time_rows", "unreadable_sources")):
        reasons.append("incomplete_event_sources")
    if executions["unconfirmed"]:
        reasons.append("unconfirmed_execution_records")
    safety_events = [row for row in lifecycle if row.get("safety_event")]
    if any(str(row.get("safety_event") or "") == "post_close_force_close_scan" for row in safety_events):
        reasons.append("post_close_position_safety_unverified")
        quality["release_status"] = "blocked"
    reasons.extend(collection_health.get("reasons") or [])
    quality.update(reasons=list(dict.fromkeys(reasons)), event_ingestion=ingestion)
    collection_status = collection_health.get("status")
    if collection_status == "blocked":
        # A hard collection gate must remain visible even when generic event
        # reasons would otherwise downgrade the status to merely partial.
        quality["status"] = "blocked"
    elif collection_status == "partial" and quality.get("status") in (None, "ok", "complete", "ready"):
        quality["status"] = "partial"
    elif reasons and quality.get("status") in (None, "ok", "complete"):
        quality["status"] = "partial"
    versions = sorted({tuple((key, row[key]) for key in _VERSION if row.get(key)) for row in [*decisions, *shadows, *lifecycle, *ledger] if any(row.get(key) for key in _VERSION)})
    opportunities = research.get("opportunities") or []
    opportunity_links = _opportunity_links(decisions, shadows, executions, opportunities)
    market_slot_links = _market_slot_links(decisions, shadows, executions, opportunities)
    summary = {"quality_status": quality.get("status") or "missing", "quote_minutes": quality.get("quote_minutes", quality.get("quote_minutes_any_contract", 0)), "valid_quote_pct": quality.get("valid_quote_pct"), "decision_count": len(decisions), "shadow_event_count": len(shadows), "safety_event_count": len(safety_events), "worker_lifecycle_count": len(lifecycle), "opportunity_link_count": len(opportunity_links["items"]), "market_slot_link_count": len(market_slot_links["items"]), "fill_count": len(executions["fills"]), "closed_trade_count": len(executions["round_trips"]), "gross_pnl_usd": executions["gross_pnl_usd"], "net_pnl_usd": executions["net_pnl_usd"], "net_pnl_reason": executions.get("net_pnl_reason"), "fee_status": executions.get("fee_status"), "fee_complete": executions.get("fee_complete"), "fee_missing_count": executions.get("fee_missing_count", 0), "execution_evidence_status": executions.get("execution_evidence_status"), "execution_evidence_complete": executions.get("execution_evidence_complete"), "order_id_fallback_count": executions.get("order_id_fallback_count", 0), "observed_time_fallback_count": executions.get("observed_time_fallback_count", 0), "opportunity_count": len(opportunities), "collection_health_status": collection_health.get("status"), "fee_quality_status": (collection_health.get("execution_fees") or {}).get("status"), "dte_execution_funnel_status": dte_execution_funnel.get("status"), "dte_execution_funnel_group_count": len(dte_execution_funnel.get("groups") or [])}
    summary.update(
        primary_dte=0,
        execution_scope="qqq_0dte_only",
        shadow_count_scope="unique_events_across_archive_and_tail",
        dte_execution_scope="separate_0dte_1dte_worker_funnels",
    )
    observations = [
        f"0DTE 主档案观察到 {len(decisions)} 条决策、{len(shadows)} 条去重影子事件、{len(executions['fills'])} 条确认成交、{len(executions['round_trips'])} 组同账户同合约 FIFO 配对。",
        "上方报价质量、收益及机会关联仅覆盖 0DTE；1DTE 的成交和去重影子事件见独立执行漏斗，未合并进 0DTE 收益。0DTE 零成交不代表 1DTE 或账户全天零成交。",
    ]
    if not decisions:
        observations.append("缺少当日决策历史，不能将其认定为已确认无交易日。")
    if safety_events:
        observations.append(f"观察到 {len(safety_events)} 条非市场机会的收盘安全事件；它们不计入机会或策略拒绝统计。")
    for group in dte_execution_funnel.get("groups") or []:
        funnel = group.get("funnel") if isinstance(group.get("funnel"), dict) else {}
        if group.get("status") == "observed":
            observations.append(
                f"{group.get('label')} 执行漏斗：候选意图 {funnel.get('candidate_intent_count', 0)} 次，"
                f"数据闸门拦截 {funnel.get('entry_market_data_gate_blocked_count', 0)} 次，"
                f"已提交订单 ID {funnel.get('submitted_order_id_count', 0)} 个，确认成交 {funnel.get('confirmed_fill_count', 0)} 条。"
            )
        elif group.get("status") in {"not_configured", "missing_history"}:
            observations.append(f"{group.get('label')} 执行漏斗缺少可用的 owner-scoped 历史，不能将其视为已确认无交易。")
        elif group.get("status") == "source_present_no_events":
            observations.append(f"{group.get('label')} 已找到事件来源但没有日期匹配记录，不能据此确认全天无交易。")
    for reason, count in Counter(decision_summary["counts_by_reason"]).most_common(5):
        observations.append(f"已记录原因 {reason}：{count} 次。")
    return {"schema_version": SCHEMA_VERSION, "session_date": day, "owner_id": owner, "summary": summary, "market": research.get("market") or {}, "feature_snapshots": research.get("feature_snapshots") or [], "opportunities": opportunities, "opportunity_links": opportunity_links, "market_slot_links": market_slot_links, "data_quality": quality, "collection_health": collection_health, "decisions": decision_summary, "dte_execution_funnel": dte_execution_funnel, "safety_events": {"status": "observed" if safety_events else "none_observed", "coverage": "post_close_safety_events_excluded_from_market_opportunities", "events": safety_events, "truncated": False}, "executions": executions, "strategy_version_feedback": strategy_feedback, "provenance": {"sources": [*(research.get("sources") or []), *sources, *((collection_health.get("collection_cycles") or {}).get("sources") or []), *(dte_execution_funnel.get("sources") or [])], "config_versions": [dict(version) for version in versions], "config_source": "event_recorded_versions_only", "current_config_used": False}, "methodology": research.get("methodology") or {}, "observations": observations, "limitations": ["归档只使用本地已有数据；缺少记录不等于当天没有交易。", "真实收益仅覆盖同日、同账户、同合约的确认成交 FIFO 配对；不代表完整账户日收益。", "普通下单记录不视作成交；缺少完整费用时净收益为空。", "按到期日执行漏斗将候选意图、数据质量闸门、已提交订单 ID 与确认成交分别统计；recording_only 候选不代表真实下单。", "采集周期、标的分钟线和期权报价完整性必须分别通过质量闸门，缺失证据会标记为 unknown 或 partial。", "未使用当前配置反推历史参数；只保留事件当时记录的版本。", "机会生命周期关联仅接受相同 opportunity_id、已落盘 parent_opportunity_id 或已落盘的决策-订单号映射，不按相近时间推断关联。", "市场槽位关联只使用已落盘 market_slot_id 及上述显式关系，不按相近时间推断关联。", "机会回放含事后路径结果，不是可执行策略，也不触发交易或参数发布。"]}


def _archive_dir(root: Path, owner: str) -> Path:
    path = root / "data" / "qqq_0dte" / "daily_research" / owner
    if not _within(path, root / "data") or not _plain_path(path, root):
        raise DailyResearchError("invalid_archive_path")
    return path


def _latest(directory: Path) -> dict:
    pointer = _read(directory / "latest.json")
    digest = str(pointer.get("content_hash") or "")
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        return {}
    path = directory / f"{digest}.json"
    return _read(path) if _within(path, directory) else {}


def archive_daily_research(session_date: str, *, owner_id: str, root: Path | None = None, now: datetime | None = None, refresh: bool = False) -> dict:
    from api.services.qqq_daily_research_calendar import session_bounds
    root, owner, day = _root(root), _owner(owner_id), _day(session_date)
    instant = now or datetime.now(timezone.utc)
    if instant.tzinfo is None:
        raise DailyResearchError("now_requires_timezone")
    bounds = session_bounds(day)
    if bounds is None:
        raise DailyResearchError("not_a_trading_session")
    if instant < bounds[1] + timedelta(minutes=20):
        raise DailyResearchError("session_not_completed")
    archive_base = _archive_dir(root, owner)
    directory = archive_base / day
    if not _within(directory, archive_base) or not _plain_path(directory, root):
        raise DailyResearchError("invalid_archive_path")
    with _archive_lock(directory, root=root):
        existing = _latest(directory)
        if existing and not refresh:
            return {"ok": True, "report": existing, "created": False}
        payload = _build(root, owner, day)
        digest = _hash(payload)
        path = directory / f"{digest}.json"
        if path.exists():
            report = _read(path)
            if not report:
                raise DailyResearchError("archive_corrupt")
            if not existing or existing.get("content_hash") != digest:
                _atomic(directory / "latest.json", {key: report[key] for key in ("content_hash", "revision", "session_date", "generated_at", "summary")})
            return {"ok": True, "report": report, "created": False}
        revision = max([int(_read(file).get("revision") or 0) for file in directory.glob("*.json") if re.fullmatch(r"[a-f0-9]{64}\.json", file.name)] or [0]) + 1
        report = {**payload, "content_hash": digest, "revision": revision, "generated_at": instant.astimezone(timezone.utc).isoformat()}
        _atomic(path, report)
        _atomic(directory / "latest.json", {"content_hash": digest, "revision": revision, "session_date": day, "generated_at": report["generated_at"], "summary": report["summary"]})
        return {"ok": True, "report": report, "created": True}


def get_daily_research(session_date: str, *, owner_id: str, root: Path | None = None, revision: int | None = None) -> dict:
    root = _root(root)
    directory = _archive_dir(root, _owner(owner_id)) / _day(session_date)
    if not _within(directory, directory.parent) or not _plain_path(directory, root):
        raise DailyResearchError("invalid_archive_path")
    if revision is not None and (isinstance(revision, bool) or not isinstance(revision, int) or revision < 1):
        raise DailyResearchError("invalid_revision")
    if revision is None:
        report = _latest(directory)
    else:
        report = next((value for file in sorted(directory.glob("*.json")) if re.fullmatch(r"[a-f0-9]{64}\.json", file.name) and _plain_path(file, root) and (value := _read(file)).get("revision") == revision), {})
    return {"ok": bool(report), "report": report or None}


def list_daily_research(*, owner_id: str, root: Path | None = None, limit: int = 30) -> dict:
    root = _root(root)
    base = _archive_dir(root, _owner(owner_id))
    items = []
    for directory in sorted(base.glob("????-??-??"), reverse=True):
        if not directory.is_dir() or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", directory.name) or not _within(directory, base) or not _plain_path(directory, root):
            continue
        pointer = _read(directory / "latest.json")
        if pointer:
            items.append(pointer)
        if len(items) >= max(1, min(int(limit), 365)):
            break
    return {"ok": True, "items": items}
