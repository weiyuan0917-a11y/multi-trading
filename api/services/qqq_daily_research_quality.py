"""Auditable quality summaries for the QQQ daily research archive.

This module only reads collector telemetry, captured underlying minutes, the
quote store, and the already-normalized execution summary.  Missing evidence
is represented as ``unknown``/``missing``; it is never promoted to healthy by
assuming that a process was running or that a fee was zero.
"""
from __future__ import annotations

import json
import math
import sqlite3
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from api.services.qqq_daily_research_calendar import session_bounds
from api.services.qqq_daily_research_capture import underlying_capture_daily_health
from api.services.qqq_0dte_quote_store import (
    DIRECT_DEPTH_OBSERVATION_SOURCE,
    PROVIDER_FUTURE_TOLERANCE_SECONDS,
    uses_verified_depth_observation,
)

NY = ZoneInfo("America/New_York")
UTC = timezone.utc
SCHEMA_VERSION = "qqq_daily_research_quality.v2"

# Selected-leg quality is deliberately stricter than broad-chain diagnostics.
# A contract can be useful for discovery while still being unsuitable for a
# minute-level replay or an executable multi-leg entry.
DTE_SELECTED_READY_COVERAGE_PCT = 98.0
DTE_SELECTED_DEGRADED_COVERAGE_PCT = 95.0
DTE_OPENING_WARMUP_MINUTES = 5


def _dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _num(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _day_of(value: Any) -> str | None:
    parsed = _dt(value)
    return parsed.astimezone(NY).date().isoformat() if parsed else None


def _first(row: dict[str, Any], names: Iterable[str]) -> Any:
    for name in names:
        if name in row and row.get(name) not in (None, ""):
            return row.get(name)
    return None


def _status_from_counts(*, total: int, success: int, partial: int, failed: int) -> str:
    if total <= 0:
        return "unknown"
    if failed and not success and not partial:
        return "blocked"
    if failed or partial or success < total:
        return "degraded"
    return "ready"


def _candidate_telemetry_paths(root: Path, owner: str) -> list[tuple[Path, str]]:
    """Return owner-scoped sources first, then explicitly unscoped fallbacks."""
    paths: list[tuple[Path, str]] = []
    owner_base = root / "data" / "owners" / owner / "qqq_0dte_quote_collector"
    for name in ("collector_events.jsonl", "collection_cycles.jsonl", "collector_cycles.jsonl"):
        paths.append((owner_base / name, "owner_scoped"))
        paths.append((owner_base / "runtime" / name, "owner_scoped"))
    global_base = root / "data" / "qqq_0dte_quote_collector"
    for name in ("collector_events.jsonl", "collection_cycles.jsonl", "collector_cycles.jsonl"):
        paths.append((global_base / name, "unscoped"))
    result: list[tuple[Path, str]] = []
    seen: set[str] = set()
    for path, scope in paths:
        key = str(path.resolve()).casefold()
        if key not in seen and path.is_file():
            seen.add(key)
            result.append((path, scope))
    return result


def _read_jsonl_cycles(root: Path, owner: str, day: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    unscoped_rows = 0
    malformed = 0
    for path, scope in _candidate_telemetry_paths(root, owner):
        accepted = 0
        try:
            with path.open("r", encoding="utf-8-sig") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except (TypeError, ValueError):
                        malformed += 1
                        continue
                    if not isinstance(row, dict):
                        malformed += 1
                        continue
                    row_owner = str(_first(row, ("owner_id", "owner")) or "").strip().lower()
                    if row_owner and row_owner != owner:
                        continue
                    timestamp = _first(
                        row,
                        (
                            "finished_at",
                            "completed_at",
                            "cycle_finished_at",
                            "cycle_started_at",
                            "started_at",
                            "last_loop_at",
                            "at",
                        ),
                    )
                    if _day_of(timestamp) != day:
                        continue
                    if scope == "unscoped" and not row_owner:
                        unscoped_rows += 1
                        continue
                    # Keep only normalized telemetry facts; raw request payloads
                    # can contain credentials and do not belong in a report.
                    rows.append(dict(row))
                    accepted += 1
        except (OSError, UnicodeError):
            continue
        sources.append({"path": str(path.relative_to(root)).replace("\\", "/"), "scope": scope, "row_count": accepted})

    # A collect_once row is a cycle in legacy logs. New telemetry may emit one
    # row per cycle with an explicit cycle identifier; dedup by that identifier.
    dedup: dict[str, dict[str, Any]] = {}
    for row in rows:
        ident = str(_first(row, ("collection_cycle_id", "cycle_id", "id")) or "")
        if not ident:
            ident = "legacy:" + str(_first(row, ("finished_at", "cycle_finished_at", "at", "last_loop_at")) or "")
        dedup.setdefault(ident, row)
        # Prefer a completed/explicit cycle row over a start marker.
        current = dedup[ident]
        current_status = str(_first(current, ("status", "cycle_status", "state")) or "").lower()
        new_status = str(_first(row, ("status", "cycle_status", "state")) or "").lower()
        if current_status in {"", "started", "running"} and new_status not in {"", "started", "running"}:
            dedup[ident] = row
    cycles = list(dedup.values())
    cycles.sort(key=lambda row: _dt(_first(row, ("finished_at", "completed_at", "cycle_finished_at", "cycle_started_at", "started_at", "last_loop_at", "at"))) or datetime.min.replace(tzinfo=UTC))
    success = partial = failed = 0
    times: list[datetime] = []
    calls = retries = timeouts = failures = 0
    for row in cycles:
        status = str(_first(row, ("status", "cycle_status", "state")) or "").lower()
        if status in {"ok", "complete", "completed", "success", "ready"}:
            success += 1
        elif status in {"partial", "partial_error", "degraded", "warning"}:
            partial += 1
        elif status in {"error", "failed", "failure", "blocked"}:
            failed += 1
        else:
            # Legacy rows with no status but no errors are observable cycles;
            # retain them as partial because completeness is unverified.
            partial += 1
        stamp = _dt(_first(row, ("finished_at", "completed_at", "cycle_finished_at", "cycle_started_at", "started_at", "last_loop_at", "at")))
        if stamp:
            times.append(stamp)
        request = _first(row, ("request_stats", "requests", "request_summary"))
        request = request if isinstance(request, dict) else row
        calls += int(_num(_first(request, ("calls", "request_calls", "total_calls"))) or 0)
        retries += int(_num(_first(request, ("retries", "request_retries"))) or 0)
        timeouts += int(_num(_first(request, ("timeouts", "request_timeouts"))) or 0)
        failures += int(_num(_first(request, ("failures", "request_failures"))) or 0)
    gaps = [(later - earlier).total_seconds() for earlier, later in zip(times, times[1:])]
    status = _status_from_counts(total=len(cycles), success=success, partial=partial, failed=failed)
    if unscoped_rows and not cycles:
        status = "unknown"
    return {
        "status": status,
        "telemetry_available": bool(cycles or unscoped_rows),
        "source_kind": "jsonl",
        "scope": "owner_scoped" if cycles else "unscoped",
        "cycle_count": len(cycles),
        "successful_cycles": success,
        "partial_cycles": partial,
        "failed_cycles": failed,
        "unscoped_cycle_rows": unscoped_rows,
        "malformed_rows": malformed,
        "first_cycle_at": times[0].isoformat() if times else None,
        "last_cycle_at": times[-1].isoformat() if times else None,
        "max_cycle_gap_seconds": round(max(gaps), 3) if gaps else None,
        "request_calls": calls,
        "request_retries": retries,
        "request_timeouts": timeouts,
        "request_failures": failures,
        "sources": sources,
    }


def _find_quote_db(root: Path, market_quality: dict[str, Any] | None) -> Path | None:
    hinted = str((market_quality or {}).get("db_path") or "")
    candidates = [Path(hinted)] if hinted else []
    candidates.extend(
        [
            root / "data" / "option_quotes" / "multi_underlying_0dte_quotes.sqlite3",
            root / "data" / "option_quotes" / "qqq_0dte_quotes.sqlite3",
        ]
    )
    for path in candidates:
        if path and path.is_file():
            return path
    return None


def _next_session_date(day: str) -> str | None:
    current = datetime.fromisoformat(day).date() + timedelta(days=1)
    for _ in range(15):
        if session_bounds(current):
            return current.isoformat()
        current += timedelta(days=1)
    return None


def _manifest_contract_inputs(
    root: Path,
    owner_id: str | None,
    day: str,
    dte: int,
) -> dict[str, Any]:
    """Load the persisted DTE contract manifest when event evidence is empty.

    Older sessions do not have a manifest.  They remain ``unknown`` rather
    than being inferred from the broad chain, which keeps historical reports
    honest while allowing new sessions to be measured before the first trade.
    """
    try:
        from api.services.qqq_0dte_quote_store import load_dte_contract_manifest

        payload = load_dte_contract_manifest(root, owner_id, day, dte)
        return payload if isinstance(payload, dict) else {}
    except (ImportError, OSError, ValueError, TypeError):
        return {}


def _manifest_active_on_session(manifest: dict[str, Any], day: str) -> bool:
    """Honor optional manifest validity bounds while keeping legacy rows active."""
    try:
        session = date.fromisoformat(str(day)[:10])
    except (TypeError, ValueError):
        return True
    for field, before in (("active_from", True), ("active_until", False)):
        value = manifest.get(field)
        if not value:
            continue
        try:
            bound = date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            continue
        if before and session < bound:
            return False
        if not before and session > bound:
            return False
    return True


def build_dte_selected_contract_coverage(
    root: Path,
    day: str,
    groups: list[dict[str, Any]] | None,
    *,
    owner_id: str | None = None,
    max_age_seconds: float = 90.0,
) -> dict[str, Any]:
    """Measure continuous executable quote coverage for selected 0DTE/1DTE legs.

    The selected set comes from same-day worker opportunity events. Coverage is
    measured only during the underlying regular session and only for that
    expiry's selected symbols, so the full-chain denominator cannot mask the
    contracts the strategy actually needed.
    """
    db = _find_quote_db(root, None)
    next_day = _next_session_date(day)
    by_dte: dict[int, dict[str, Any]] = {}
    for group in groups or []:
        try:
            dte = int(group.get("dte"))
        except (TypeError, ValueError):
            continue
        if dte not in (0, 1):
            continue
        symbols = group.get("selected_contract_symbols") if isinstance(group.get("selected_contract_symbols"), list) else []
        specs = group.get("selected_contract_specs") if isinstance(group.get("selected_contract_specs"), list) else []
        normalized_specs: list[dict[str, Any]] = []
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            try:
                strike = round(float(spec.get("strike")), 4)
            except (TypeError, ValueError):
                continue
            right = {"CALL": "C", "PUT": "P"}.get(str(spec.get("right") or "").strip().upper(), str(spec.get("right") or "").strip().upper())
            if right in {"C", "P"}:
                normalized_specs.append({"strike": strike, "right": right})
        by_dte[dte] = {
            "dte": dte,
            "selected_symbols": sorted({str(item).strip().upper() for item in symbols if str(item).strip()}),
            "selected_specs": normalized_specs,
            "source": "worker_events",
        }
    result: dict[str, Any] = {}
    for dte in (0, 1):
        item = by_dte.get(dte, {"dte": dte, "selected_symbols": [], "selected_specs": []})
        worker_symbols = sorted({str(value).strip().upper() for value in item.get("selected_symbols", []) if str(value).strip()})
        worker_specs = [dict(spec) for spec in (item.get("selected_specs") or []) if isinstance(spec, dict)]
        worker_evidence = {
            "available": bool(worker_symbols or worker_specs),
            "selected_contract_symbols": worker_symbols,
            "selected_contract_specs": worker_specs,
            "selected_contract_count": len(worker_symbols) + len(worker_specs),
            "source": "worker_events",
        }
        manifest = _manifest_contract_inputs(root, owner_id, day, dte)
        manifest_contracts = manifest.get("contracts") if isinstance(manifest.get("contracts"), list) else []
        core_contracts = manifest.get("core_contracts") if isinstance(manifest.get("core_contracts"), list) else []
        worker_manifest_contracts = manifest.get("worker_contracts") if isinstance(manifest.get("worker_contracts"), list) else []
        def _manifest_symbols(records: list[dict[str, Any]]) -> list[str]:
            return sorted({
                str(row.get("option_symbol") or row.get("symbol") or "").strip().upper()
                for row in records
                if isinstance(row, dict) and str(row.get("option_symbol") or row.get("symbol") or "").strip()
            })
        def _manifest_specs(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
            output: list[dict[str, Any]] = []
            for row in records:
                if not isinstance(row, dict):
                    continue
                try:
                    strike = round(float(row.get("strike")), 4)
                except (TypeError, ValueError):
                    continue
                right = {"CALL": "C", "PUT": "P"}.get(
                    str(row.get("right") or "").strip().upper(),
                    str(row.get("right") or "").strip().upper(),
                )
                if right in {"C", "P"}:
                    output.append({"strike": strike, "right": right})
            return output
        manifest_core_symbols = _manifest_symbols(core_contracts)
        manifest_worker_symbols = _manifest_symbols(worker_manifest_contracts)
        manifest_core_specs = _manifest_specs(core_contracts)
        manifest_worker_specs = _manifest_specs(worker_manifest_contracts)
        worker_event_symbols = set(worker_symbols)
        worker_event_spec_keys = {(float(spec.get("strike")), str(spec.get("right"))) for spec in worker_specs if spec.get("strike") is not None and spec.get("right")}
        manifest_known_symbols = set(manifest_core_symbols) | set(manifest_worker_symbols)
        manifest_known_spec_keys = {(float(spec["strike"]), str(spec["right"])) for spec in manifest_core_specs + manifest_worker_specs}
        alignment_missing_symbols = sorted(worker_event_symbols - manifest_known_symbols)
        alignment_missing_specs = sorted(worker_event_spec_keys - manifest_known_spec_keys)
        manifest_worker_alignment = (
            "no_worker_evidence" if not (worker_event_symbols or worker_event_spec_keys) else
            "aligned" if not alignment_missing_symbols and not alignment_missing_specs else
            "mismatch"
        )
        manifest_alignment_fields = {
            "manifest_core_contracts": core_contracts,
            "manifest_core_symbols": manifest_core_symbols,
            "manifest_core_specs": manifest_core_specs,
            "manifest_worker_contracts": worker_manifest_contracts,
            "manifest_worker_symbols": manifest_worker_symbols,
            "manifest_worker_specs": manifest_worker_specs,
            "manifest_worker_contract_count": len(worker_manifest_contracts),
            "worker_manifest_alignment": manifest_worker_alignment,
            "worker_manifest_missing_symbols": alignment_missing_symbols,
            "worker_manifest_missing_specs": [
                {"strike": strike, "right": right}
                for strike, right in alignment_missing_specs
            ],
        }
        manifest_declared_authoritative = bool(manifest.get("authoritative"))
        manifest_authoritative = manifest_declared_authoritative and _manifest_active_on_session(manifest, day)
        # A frozen/core strategy manifest defines the denominator. Worker events
        # remain evidence of what the worker attempted to select, but never
        # replace an authoritative manifest contract set.
        if manifest_authoritative and (core_contracts or manifest_contracts):
            selected_manifest_contracts = core_contracts or manifest_contracts
            expected_manifest_expiry = day if dte == 0 else next_day
            if manifest.get("expiry") is None and expected_manifest_expiry:
                scoped_contracts = [
                    row for row in selected_manifest_contracts
                    if isinstance(row, dict) and str(row.get("expiry") or "") == str(expected_manifest_expiry)
                ]
                if scoped_contracts:
                    selected_manifest_contracts = scoped_contracts
            manifest_symbols = sorted(
                {
                    str(row.get("option_symbol") or row.get("symbol") or "").strip().upper()
                    for row in selected_manifest_contracts
                    if isinstance(row, dict) and str(row.get("option_symbol") or row.get("symbol") or "").strip()
                }
            )
            manifest_specs = []
            for row in selected_manifest_contracts:
                if not isinstance(row, dict):
                    continue
                try:
                    strike = round(float(row.get("strike")), 4)
                except (TypeError, ValueError):
                    continue
                right = {"CALL": "C", "PUT": "P"}.get(
                    str(row.get("right") or "").strip().upper(),
                    str(row.get("right") or "").strip().upper(),
                )
                if right in {"C", "P"}:
                    manifest_specs.append({"strike": strike, "right": right})
            item = {
                **item,
                "selected_symbols": manifest_symbols,
                "selected_specs": manifest_specs,
                "source": "strategy_manifest",
                "coverage_scope": "strategy_manifest_contracts",
            }
        elif not worker_symbols and not worker_specs and manifest_contracts and not manifest_declared_authoritative:
            # Legacy sessions have discovery manifests without a frozen/core
            # marker. They are useful as a fallback denominator only when no
            # worker evidence exists.
            selected_manifest_contracts = manifest_contracts
            expected_manifest_expiry = day if dte == 0 else next_day
            if manifest.get("expiry") is None and expected_manifest_expiry:
                scoped_contracts = [
                    row for row in manifest_contracts
                    if isinstance(row, dict) and str(row.get("expiry") or "") == str(expected_manifest_expiry)
                ]
                if scoped_contracts:
                    selected_manifest_contracts = scoped_contracts
            manifest_symbols = sorted(
                {
                    str(row.get("option_symbol") or row.get("symbol") or "").strip().upper()
                    for row in selected_manifest_contracts
                    if isinstance(row, dict) and str(row.get("option_symbol") or row.get("symbol") or "").strip()
                }
            )
            manifest_specs = []
            for row in selected_manifest_contracts:
                if not isinstance(row, dict):
                    continue
                try:
                    strike = round(float(row.get("strike")), 4)
                except (TypeError, ValueError):
                    continue
                right = {"CALL": "C", "PUT": "P"}.get(
                    str(row.get("right") or "").strip().upper(),
                    str(row.get("right") or "").strip().upper(),
                )
                if right in {"C", "P"}:
                    manifest_specs.append({"strike": strike, "right": right})
            item = {
                **item,
                "selected_symbols": manifest_symbols,
                "selected_specs": manifest_specs,
                # Preserve the historical source label for consumers while
                # making the non-authoritative scope explicit below.
                "source": "dte_manifest",
                "coverage_scope": "legacy_dte_manifest_contracts",
            }
        else:
            item = {
                **item,
                "selected_symbols": worker_symbols,
                "selected_specs": worker_specs,
                "source": "worker_events",
                "coverage_scope": "worker_evidence_contracts",
            }
        item["manifest_id"] = manifest.get("manifest_id") if manifest else item.get("manifest_id")
        item["manifest_ids"] = manifest.get("manifest_ids") or ([] if not item.get("manifest_id") else [item.get("manifest_id")])
        item["manifest_status"] = manifest.get("manifest_status") if manifest else item.get("manifest_status")
        item["manifest_scope"] = manifest.get("manifest_scope") if manifest else item.get("manifest_scope")
        item["manifest_authoritative"] = manifest_authoritative
        item["active_from"] = manifest.get("active_from") if manifest else item.get("active_from")
        item["active_until"] = manifest.get("active_until") if manifest else item.get("active_until")
        item["frozen_at"] = manifest.get("frozen_at") if manifest else item.get("frozen_at")
        item["expiry"] = manifest.get("expiry") if manifest else item.get("expiry")
        item["expected_session_minutes"] = manifest.get("expected_session_minutes") if manifest else item.get("expected_session_minutes")
        item["worker_evidence"] = worker_evidence
        symbols = item["selected_symbols"]
        specs = item.get("selected_specs") or []
        label = f"{dte}DTE"
        if not symbols and not specs:
            result[str(dte)] = {
                "dte": dte,
                "label": label,
                "status": "unknown",
                "reason": "selected_contracts_not_recorded",
                "selected_contract_count": 0,
                "selected_contracts": [],
                "expected_session_minutes": item.get("expected_session_minutes"),
                "min_continuous_coverage_pct": None,
                "avg_continuous_coverage_pct": None,
                "full_coverage_count": 0,
                "coverage_scope": item.get("coverage_scope") or "worker_evidence_contracts",
                "source": item.get("source") or "worker_events",
                "manifest_id": item.get("manifest_id"),
                "manifest_ids": item.get("manifest_ids") or [],
                "manifest_scope": item.get("manifest_scope"),
                "manifest_status": item.get("manifest_status"),
                "manifest_authoritative": bool(item.get("manifest_authoritative")),
                "active_from": item.get("active_from"),
                "active_until": item.get("active_until"),
                "frozen_at": item.get("frozen_at"),
                "worker_evidence": item.get("worker_evidence") or {},
                **manifest_alignment_fields,
            }
            continue
        expiry = item.get("expiry") or (day if dte == 0 else next_day)
        bounds = session_bounds(day)
        if db is None or expiry is None or bounds is None:
            result[str(dte)] = {
                "dte": dte,
                "label": label,
                "status": "unknown",
                "reason": "quote_store_or_expiry_unavailable",
                "selected_contract_count": len(symbols),
                "selected_contracts": symbols,
                "expected_session_minutes": item.get("expected_session_minutes"),
                "min_continuous_coverage_pct": None,
                "avg_continuous_coverage_pct": None,
                "full_coverage_count": 0,
                "coverage_scope": item.get("coverage_scope") or "worker_evidence_contracts",
                "source": item.get("source") or "worker_events",
                "manifest_id": item.get("manifest_id"),
                "manifest_ids": item.get("manifest_ids") or [],
                "manifest_scope": item.get("manifest_scope"),
                "manifest_status": item.get("manifest_status"),
                "manifest_authoritative": bool(item.get("manifest_authoritative")),
                "active_from": item.get("active_from"),
                "active_until": item.get("active_until"),
                "frozen_at": item.get("frozen_at"),
                "worker_evidence": item.get("worker_evidence") or {},
                **manifest_alignment_fields,
            }
            continue
        session_open, session_close = bounds
        expected_minutes = max(1, int((session_close - session_open).total_seconds() // 60))
        warmup_minutes = min(DTE_OPENING_WARMUP_MINUTES, expected_minutes)
        warmup_end = session_open + timedelta(minutes=warmup_minutes)
        quality_start = warmup_end
        quality_expected_minutes = max(1, expected_minutes - warmup_minutes)
        start_minute = session_open.replace(second=0, microsecond=0)
        valid_by_symbol: dict[str, set[str]] = {symbol: set() for symbol in symbols}
        full_valid_by_symbol: dict[str, set[str]] = {symbol: set() for symbol in symbols}
        warmup_valid_by_symbol: dict[str, set[str]] = {symbol: set() for symbol in symbols}
        spec_keys = {(float(spec["strike"]), str(spec["right"])) for spec in specs}
        spec_to_symbol: dict[tuple[float, str], str] = {}
        try:
            with sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True, timeout=5) as conn:
                conn.row_factory = sqlite3.Row
                available_columns = {str(item[1]) for item in conn.execute("PRAGMA table_info(option_quote_snapshots)")}
                requested_columns = [
                    "option_symbol", "ts_et", "bid", "ask", "bid_size", "ask_size",
                    "stale", "stale_reason", "quote_age_seconds", "quote_age_source",
                    "quote_observed_at_utc", "collector_received_ts_utc", "strike", "right",
                ]
                selected_columns = [name for name in requested_columns if name in available_columns]
                if not selected_columns:
                    raise sqlite3.OperationalError("quote_snapshot_columns_missing")
                sql = (
                    "SELECT " + ",".join(selected_columns)
                    + " FROM option_quote_snapshots"
                    + " WHERE substr(ts_et, 1, 10)=?"
                    + " AND UPPER(underlying)='QQQ.US'"
                    + " AND expiry=?"
                )
                params: list[Any] = [day, expiry]
                if symbols:
                    sql += " AND option_symbol IN ({})".format(",".join("?" for _ in symbols))
                    params.extend(symbols)
                rows = conn.execute(sql, params).fetchall()
            for raw in rows:
                row = dict(raw)
                symbol = str(row.get("option_symbol") or "").strip().upper()
                strike = _num(row.get("strike"))
                right = {"CALL": "C", "PUT": "P"}.get(str(row.get("right") or "").strip().upper(), str(row.get("right") or "").strip().upper())
                if not symbols and (strike is None or (round(strike, 4), right) not in spec_keys):
                    continue
                key = symbol if symbols else symbol
                if not symbols:
                    spec_to_symbol[(round(strike or 0, 4), right)] = symbol
                valid_by_symbol.setdefault(key, set())
                stamp = _dt(row.get("ts_et"))
                if stamp is None:
                    continue
                local = stamp.astimezone(NY).replace(second=0, microsecond=0)
                if local < start_minute or local >= session_close:
                    continue
                bid, ask = _num(row.get("bid")), _num(row.get("ask"))
                if not (
                    bid is not None and ask is not None and bid > 0 and ask >= bid
                    and (_num(row.get("bid_size")) or 0) >= 1
                    and (_num(row.get("ask_size")) or 0) >= 1
                    and not row.get("stale") and not row.get("stale_reason")
                ):
                    continue
                age = _num(row.get("quote_age_seconds"))
                if str(row.get("quote_age_source") or "") == "depth_response_receipt":
                    observed = _dt(row.get("quote_observed_at_utc"))
                    received = _dt(row.get("collector_received_ts_utc"))
                    if observed and received:
                        age = (received - observed).total_seconds()
                if age is not None and not (-PROVIDER_FUTURE_TOLERANCE_SECONDS <= age <= max_age_seconds):
                    continue
                stamp = local.isoformat()
                full_valid_by_symbol.setdefault(key, set()).add(stamp)
                if local < quality_start:
                    warmup_valid_by_symbol.setdefault(key, set()).add(stamp)
                else:
                    valid_by_symbol.setdefault(key, set()).add(stamp)
        except (sqlite3.Error, OSError):
            rows = []
        if not symbols:
            # Keep a row for a selected strike/right even when no matching
            # quote was stored, so missing coverage remains visible.
            symbols = sorted(set(spec_to_symbol.values()) | {f"{right}:{strike:.4f}" for strike, right in spec_keys if (strike, right) not in spec_to_symbol})
        else:
            symbols = sorted(set(symbols))
        contracts: list[dict[str, Any]] = []
        for symbol in symbols:
            minutes = valid_by_symbol.get(symbol, set())
            full_minutes = full_valid_by_symbol.get(symbol, set())
            warmup_valid_minutes = warmup_valid_by_symbol.get(symbol, set())
            # Consecutive coverage is measured from the session open, so a
            # gap at the beginning or end is visible rather than discarded.
            longest = current = 0
            previous = None
            for stamp in sorted(minutes):
                parsed = datetime.fromisoformat(stamp)
                if previous is not None and (parsed - previous).total_seconds() <= 60.0:
                    current += 1
                else:
                    current = 1
                longest = max(longest, current)
                previous = parsed
            coverage = len(minutes) / quality_expected_minutes * 100.0
            full_coverage = len(full_minutes) / expected_minutes * 100.0
            warmup_coverage = len(warmup_valid_minutes) / warmup_minutes * 100.0 if warmup_minutes else 100.0
            contracts.append({
                "option_symbol": symbol,
                "valid_minutes": len(minutes),
                "expected_session_minutes": quality_expected_minutes,
                "coverage_pct": round(coverage, 4),
                "longest_continuous_minutes": longest,
                # Continuous coverage is the selected contract's valid
                # minute coverage across the session. Keep the longest
                # uninterrupted run separately so a single gap cannot make a
                # well observed contract look almost completely absent.
                "continuous_coverage_pct": round(coverage, 4),
                "longest_run_coverage_pct": round(longest / quality_expected_minutes * 100.0, 4),
                "full_session_valid_minutes": len(full_minutes),
                "full_session_expected_minutes": expected_minutes,
                "full_session_coverage_pct": round(full_coverage, 4),
                "warmup_valid_minutes": len(warmup_valid_minutes),
                "warmup_expected_minutes": warmup_minutes,
                "warmup_coverage_pct": round(warmup_coverage, 4),
            })
        continuous = [float(item["continuous_coverage_pct"]) for item in contracts]
        full_session_coverage = [float(item["full_session_coverage_pct"]) for item in contracts]
        warmup_coverage = [float(item["warmup_coverage_pct"]) for item in contracts]
        min_coverage = round(min(continuous), 4) if continuous else None
        min_full_coverage = round(min(full_session_coverage), 4) if full_session_coverage else None
        min_warmup_coverage = round(min(warmup_coverage), 4) if warmup_coverage else None
        if not continuous:
            coverage_status = "blocked"
        elif min_coverage >= DTE_SELECTED_READY_COVERAGE_PCT:
            coverage_status = "ready"
        elif min_coverage >= DTE_SELECTED_DEGRADED_COVERAGE_PCT:
            coverage_status = "degraded"
        else:
            coverage_status = "blocked"
        result[str(dte)] = {
            "dte": dte,
            "label": label,
            "status": coverage_status,
            "reason": None if rows else "no_valid_quote_rows_for_selected_contracts",
            "selected_contract_count": len(symbols),
            "selected_contracts": contracts,
            # The quality gate intentionally excludes the first five minutes;
            # the unfiltered full-session values remain available for audit.
            "expected_session_minutes": quality_expected_minutes,
            "full_session_expected_minutes": expected_minutes,
            "warmup_minutes": warmup_minutes,
            "warmup_excluded_from_quality": True,
            "quality_scope": "regular_session_excluding_opening_warmup",
            "min_continuous_coverage_pct": min_coverage,
            "avg_continuous_coverage_pct": round(sum(continuous) / len(continuous), 4) if continuous else None,
            "full_session_min_continuous_coverage_pct": min_full_coverage,
            "full_session_avg_continuous_coverage_pct": round(sum(full_session_coverage) / len(full_session_coverage), 4) if full_session_coverage else None,
            "warmup_min_coverage_pct": min_warmup_coverage,
            "warmup_avg_coverage_pct": round(sum(warmup_coverage) / len(warmup_coverage), 4) if warmup_coverage else None,
            "warmup_status": (
                "unknown" if not warmup_coverage else
                "ready" if min_warmup_coverage >= DTE_SELECTED_READY_COVERAGE_PCT else
                "degraded" if min_warmup_coverage >= DTE_SELECTED_DEGRADED_COVERAGE_PCT else "blocked"
            ),
            "full_coverage_count": sum(value >= 99.9 for value in continuous),
            "coverage_scope": item.get("coverage_scope") or "worker_evidence_contracts",
            "expiry": expiry,
            "session_date": day,
            "source": item.get("source") or "worker_events",
            "manifest_id": item.get("manifest_id"),
            "manifest_ids": item.get("manifest_ids") or [],
            "manifest_scope": item.get("manifest_scope"),
            "manifest_status": item.get("manifest_status"),
            "manifest_authoritative": bool(item.get("manifest_authoritative")),
            "active_from": item.get("active_from"),
            "active_until": item.get("active_until"),
            "frozen_at": item.get("frozen_at"),
            "worker_evidence": item.get("worker_evidence") or {},
            **manifest_alignment_fields,
            "quality_layers": {
                "selected_contracts": coverage_status,
                "research": coverage_status,
                "release": "ready" if coverage_status == "ready" else ("blocked" if coverage_status in {"blocked", "unknown"} else "degraded"),
            },
        }
    return {"status": "observed", "coverage_scope": "selected_0dte_1dte_contract_continuous_minutes", "by_dte": result}


def _sqlite_rows(db: Path, table: str, day: str, owner: str) -> tuple[list[dict[str, Any]], str, int]:
    try:
        with sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True, timeout=5) as conn:
            conn.row_factory = sqlite3.Row
            names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if table not in names:
                return [], "table_missing", 0
            columns = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}
            time_col = next((name for name in ("finished_at_utc", "started_at_utc", "finished_at", "completed_at", "cycle_finished_at", "cycle_started_at", "started_at", "last_loop_at", "at", "ts_utc", "created_at") if name in columns), None)
            if not time_col:
                return [], "timestamp_column_missing", 0
            selected = ",".join('"' + col.replace('"', '""') + '"' for col in sorted(columns))
            values = [dict(row) for row in conn.execute(f"SELECT {selected} FROM {table}")]
    except (sqlite3.Error, OSError):
        return [], "unreadable", 0
    result = []
    unscoped_rows = 0
    for row in values:
        # Shared telemetry is only evidence for an explicitly matching owner.
        # Rows from pre-owner deployments remain visible as unknown elsewhere,
        # but must never be attributed to the requested account.
        row_owner = str(_first(row, ("owner_id", "owner")) or "").strip().lower()
        # Prefer the completed timestamp for session attribution. A running
        # cycle has no finish time yet, so it falls back to its start time.
        session_stamp = _first(
            row,
            (
                "finished_at_utc",
                "finished_at",
                "completed_at",
                "cycle_finished_at",
                "started_at_utc",
                "cycle_started_at",
                "started_at",
                "last_loop_at",
                "at",
                "ts_utc",
                "created_at",
            ),
        )
        if _day_of(session_stamp) != day:
            continue
        if not row_owner:
            unscoped_rows += 1
            continue
        if row_owner != owner.strip().lower():
            continue
        result.append(row)
    return result, "ok", unscoped_rows


def _read_sqlite_cycles(root: Path, owner: str, day: str, db: Path | None) -> dict[str, Any] | None:
    if db is None:
        return None
    rows, state, unscoped_rows = _sqlite_rows(db, "collector_collection_cycles", day, owner)
    if state != "ok":
        return None
    if not rows:
        if not unscoped_rows:
            return None
        return {
            "status": "unknown",
            "telemetry_available": True,
            "source_kind": "sqlite",
            "scope": "unscoped",
            "cycle_count": 0,
            "successful_cycles": 0,
            "partial_cycles": 0,
            "failed_cycles": 0,
            "unscoped_cycle_rows": unscoped_rows,
            "malformed_rows": 0,
            "first_cycle_at": None,
            "last_cycle_at": None,
            "max_cycle_gap_seconds": None,
            "request_calls": 0,
            "request_retries": 0,
            "request_timeouts": 0,
            "request_failures": 0,
            "sources": [{"kind": "collector_collection_cycles", "path": str(db)}],
        }
    success = partial = failed = calls = retries = timeouts = failures = 0
    times: list[datetime] = []
    for row in rows:
        status = str(_first(row, ("status", "cycle_status", "state")) or "").lower()
        if status in {"ok", "complete", "completed", "success", "ready"}:
            success += 1
        elif status in {"partial", "partial_error", "degraded", "warning"}:
            partial += 1
        elif status in {"error", "failed", "failure", "blocked"}:
            failed += 1
        else:
            partial += 1
        stamp = _dt(_first(row, ("finished_at_utc", "started_at_utc", "finished_at", "completed_at", "cycle_finished_at", "cycle_started_at", "started_at", "last_loop_at", "at", "ts_utc", "created_at")))
        if stamp:
            times.append(stamp)
        calls += int(_num(_first(row, ("request_calls", "calls", "total_calls"))) or 0)
        retries += int(_num(_first(row, ("request_retries", "retries"))) or 0)
        timeouts += int(_num(_first(row, ("request_timeouts", "timeouts"))) or 0)
        failures += int(_num(_first(row, ("request_failures", "failures"))) or 0)
    times.sort()
    gaps = [(later - earlier).total_seconds() for earlier, later in zip(times, times[1:])]
    return {
        "status": _status_from_counts(total=len(rows), success=success, partial=partial, failed=failed),
        "telemetry_available": True,
        "source_kind": "sqlite",
        "scope": "owner_scoped",
        "cycle_count": len(rows),
        "successful_cycles": success,
        "partial_cycles": partial,
        "failed_cycles": failed,
        "unscoped_cycle_rows": unscoped_rows,
        "malformed_rows": 0,
        "first_cycle_at": times[0].isoformat() if times else None,
        "last_cycle_at": times[-1].isoformat() if times else None,
        "max_cycle_gap_seconds": round(max(gaps), 3) if gaps else None,
        "request_calls": calls,
        "request_retries": retries,
        "request_timeouts": timeouts,
        "request_failures": failures,
        "sources": [{"kind": "collector_collection_cycles", "path": str(db)}],
    }


def _quote_quality(market_quality: dict[str, Any], db: Path | None, day: str) -> dict[str, Any]:
    row_count = int(market_quality.get("quote_row_count") or 0)
    valid_pct = _num(market_quality.get("valid_quote_pct"))
    # Full-chain row validity measures breadth only.  The decision-relevant
    # denominator is the contracts actually selected at each research slot.
    selected_slot_count_raw = market_quality.get("entry_opportunity_count", market_quality.get("selected_opportunity_count"))
    selected_slot_count = int(selected_slot_count_raw or 0) if selected_slot_count_raw is not None else None
    selected_contract_slot_count = market_quality.get("selected_opportunity_count")
    selected_executable_pct = _num(market_quality.get("selected_executable_quote_pct"))
    breadth_status = "missing" if row_count <= 0 else ("blocked" if valid_pct is None or valid_pct < 50 else ("degraded" if valid_pct < 80 else "ready"))
    selected = market_quality.get("per_selected_contract") if isinstance(market_quality.get("per_selected_contract"), list) else []
    expected = max((int(item.get("expected_session_minutes") or 0) for item in selected), default=int(market_quality.get("expected_session_minutes") or 0))
    selected_coverage = [
        (int(item.get("valid_quote_minutes") or 0) / int(item.get("expected_session_minutes") or expected) * 100.0)
        for item in selected
        if int(item.get("expected_session_minutes") or expected) > 0
    ]
    warnings = list(market_quality.get("warnings") or [])
    if selected_slot_count is None:
        # Legacy archives do not have slot-level entry coverage.  Preserve a
        # deterministic fallback while making the scope explicit in output.
        coverage_status = breadth_status
        selected_coverage_scope = "legacy_full_chain_row_fallback"
    elif row_count <= 0:
        coverage_status = "missing"
        selected_coverage_scope = "all_entry_eligible_opportunity_slots_including_missing_contracts"
    elif selected_slot_count <= 0 or selected_executable_pct is None:
        coverage_status = "degraded"
        selected_coverage_scope = "all_entry_eligible_opportunity_slots_including_missing_contracts"
    elif selected_executable_pct < 50:
        coverage_status = "blocked"
        selected_coverage_scope = "all_entry_eligible_opportunity_slots_including_missing_contracts"
    elif selected_executable_pct < 80:
        coverage_status = "degraded"
        selected_coverage_scope = "all_entry_eligible_opportunity_slots_including_missing_contracts"
    else:
        coverage_status = "ready"
        selected_coverage_scope = "all_entry_eligible_opportunity_slots_including_missing_contracts"
    freshness = "unknown"
    timestamped = 0
    freshness_evidence = 0
    priority_depth_observed = 0
    direct_depth_observed = 0
    stale = 0
    executable_rows = 0
    future = 0
    freshness_future = 0
    if db is not None:
        try:
            with sqlite3.connect(f"file:{db.resolve().as_posix()}?mode=ro", uri=True, timeout=5) as conn:
                conn.row_factory = sqlite3.Row
                columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(option_quote_snapshots)")}
                wanted = [name for name in (
                    "provider_quote_ts_utc", "collector_received_ts_utc", "ts_utc", "ts_et",
                    "bid", "ask", "bid_size", "ask_size",
                    "quote_observed_at_utc", "quote_observation_source", "depth_refresh_outcome", "priority_depth_refresh_outcome",
                    "stale", "stale_reason",
                ) if name in columns]
                if wanted:
                    day_column = "ts_et" if "ts_et" in columns else "ts_utc"
                    values = conn.execute(
                        "SELECT " + ",".join(wanted) + " FROM option_quote_snapshots WHERE substr(" + day_column + ",1,10)=? AND UPPER(underlying)='QQQ.US' AND expiry=?",
                        (day, day),
                    ).fetchall()
                    for raw in values:
                        row = dict(raw)
                        bid = _num(row.get("bid"))
                        ask = _num(row.get("ask"))
                        bid_size = _num(row.get("bid_size"))
                        ask_size = _num(row.get("ask_size"))
                        if (
                            bid is not None
                            and ask is not None
                            and ask >= bid
                            and bid > 0
                            and ask > 0
                            and (bid_size or 0.0) >= 1.0
                            and (ask_size or 0.0) >= 1.0
                            and not row.get("stale")
                            and not row.get("stale_reason")
                        ):
                            executable_rows += 1
                        provider = _dt(row.get("provider_quote_ts_utc"))
                        received = _dt(row.get("collector_received_ts_utc") or row.get("ts_utc"))
                        if provider:
                            timestamped += 1
                            if received and provider > received + timedelta(seconds=PROVIDER_FUTURE_TOLERANCE_SECONDS):
                                future += 1
                        verified_depth = uses_verified_depth_observation(row)
                        if verified_depth:
                            if str(row.get("quote_observation_source") or "") == DIRECT_DEPTH_OBSERVATION_SOURCE:
                                direct_depth_observed += 1
                            else:
                                priority_depth_observed += 1
                            observed = _dt(row.get("quote_observed_at_utc"))
                            if observed:
                                freshness_evidence += 1
                                if received and observed > received + timedelta(seconds=PROVIDER_FUTURE_TOLERANCE_SECONDS):
                                    freshness_future += 1
                        elif provider:
                            freshness_evidence += 1
                            if received and provider > received + timedelta(seconds=PROVIDER_FUTURE_TOLERANCE_SECONDS):
                                freshness_future += 1
                        if row.get("stale") or row.get("stale_reason"):
                            stale += 1
                    if values:
                        coverage = freshness_evidence / len(values)
                        freshness = "verified" if coverage >= 0.8 and freshness_future == 0 and stale / len(values) < 0.2 else "degraded"
                    elif row_count:
                        freshness = "unknown"
        except (sqlite3.Error, OSError):
            freshness = "unknown"
    if row_count and freshness == "unknown" and "point_in_time_status" in market_quality:
        freshness = "unverified"
    # Broad-chain freshness remains a diagnostic warning.  It must not turn a
    # healthy selected-contract entry sample into a blocked/ degraded report.
    status = coverage_status
    if selected_slot_count is None and row_count and status == "ready" and freshness != "verified":
        # Legacy archives have no selected-contract denominator, so retain the
        # previous conservative freshness downgrade for those records only.
        status = "degraded"
    return {
        "status": status,
        "coverage_status": coverage_status,
        "breadth_status": breadth_status,
        "row_count": row_count,
        "valid_row_count": int(market_quality.get("valid_quote_row_count") or 0),
        "valid_quote_pct": valid_pct,
        "executable_row_count": executable_rows,
        "executable_quote_pct": round(executable_rows / row_count * 100.0, 4) if row_count else None,
        "analysis_score": _num(market_quality.get("analysis_score")),
        "execution_score": _num(market_quality.get("execution_score")),
        "transport_score": _num(market_quality.get("transport_score")),
        "historical_score": _num(market_quality.get("historical_score")),
        "quote_minutes_any_contract": int(market_quality.get("quote_minutes_any_contract") or 0),
        "contract_count": int(market_quality.get("contract_count") or 0),
        "selected_contract_count": len(selected),
        "selected_opportunity_count": selected_slot_count,
        "selected_contract_opportunity_count": int(selected_contract_slot_count or 0) if selected_contract_slot_count is not None else None,
        "selected_executable_quote_pct": selected_executable_pct,
        "selected_contract_min_coverage_pct": round(min(selected_coverage), 4) if selected_coverage else None,
        "selected_contract_coverage_scope": "selected_contract_only" if selected else "none",
        "selected_quote_coverage_scope": selected_coverage_scope,
        "freshness_status": freshness,
        "provider_timestamped_rows": timestamped,
        "freshness_evidence_rows": freshness_evidence,
        "priority_depth_observed_rows": priority_depth_observed,
        "direct_depth_observed_rows": direct_depth_observed,
        "provider_future_rows": future,
        "freshness_future_rows": freshness_future,
        "stale_rows": stale,
        "warnings": sorted(set(str(item) for item in warnings)),
        "coverage_scope": str(market_quality.get("valid_quote_pct_scope") or "quote_rows_only"),
    }


def execution_fee_quality(executions: dict[str, Any]) -> dict[str, Any]:
    """Normalize fee completeness, including the next-phase ledger fields."""
    supplied = executions.get("fee_quality") if isinstance(executions.get("fee_quality"), dict) else {}
    fills = executions.get("fills") if isinstance(executions.get("fills"), list) else []
    count = len(fills)
    known = missing = unsupported = 0
    for fill in fills:
        status = str(fill.get("fee_status") or "").lower()
        currency = str(fill.get("fee_currency") or fill.get("price_currency") or "usd").upper()
        fee = _num(_first(fill, ("fee_amount", "fee_usd", "total_fee", "fee", "fees")))
        if status in {"known", "complete", "provided"} or (fee is not None and currency == "USD"):
            known += 1
        elif status in {"currency_unsupported", "unsupported_currency"} or (fee is not None and currency != "USD"):
            unsupported += 1
        else:
            missing += 1
    if supplied:
        # Explicit zeroes are meaningful (for example, a confirmed fill set
        # with no known fees). Only absent fields fall back to fill inference.
        if supplied.get("confirmed_fill_count") is not None:
            count = int(supplied.get("confirmed_fill_count") or 0)
        if supplied.get("known_fee_fill_count") is not None:
            known = int(supplied.get("known_fee_fill_count") or 0)
        if supplied.get("missing_fee_fill_count") is not None:
            missing = int(supplied.get("missing_fee_fill_count") or 0)
        if supplied.get("unsupported_currency_fill_count") is not None:
            unsupported = int(supplied.get("unsupported_currency_fill_count") or 0)
    if count == 0:
        status = "no_confirmed_fills"
    elif known == count and not unsupported and not missing:
        status = "complete"
    elif known:
        status = "partial"
    else:
        status = "missing"
    return {
        "status": status,
        "confirmed_fill_count": count,
        "known_fee_fill_count": known,
        "missing_fee_fill_count": missing,
        "unsupported_currency_fill_count": unsupported,
        "fee_coverage_pct": round(known / count * 100.0, 4) if count else None,
        "net_pnl_eligible": bool(count and known == count and not unsupported and not missing),
        "source": "execution_summary",
    }


def build_collection_health(
    root: Path,
    owner: str,
    day: str,
    *,
    market_quality: dict[str, Any] | None = None,
    executions: dict[str, Any] | None = None,
    dte_selected_contract_coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build deterministic, owner-scoped health facts for one NY session."""
    root = Path(root)
    bounds = session_bounds(day)
    if bounds is None:
        return {"schema_version": SCHEMA_VERSION, "status": "no_session", "session_date": day}
    end = bounds[1].astimezone(UTC) + timedelta(minutes=20)
    cycle = _read_sqlite_cycles(root, owner, day, _find_quote_db(root, market_quality))
    if cycle is None:
        cycle = _read_jsonl_cycles(root, owner, day)
    underlying = underlying_capture_daily_health(day, root=root, now=end)
    db = _find_quote_db(root, market_quality)
    quotes = _quote_quality(market_quality or {}, db, day)
    dte_coverage = dte_selected_contract_coverage if isinstance(dte_selected_contract_coverage, dict) else {}
    by_dte = dte_coverage.get("by_dte") if isinstance(dte_coverage.get("by_dte"), dict) else {}
    dte_statuses = [
        str((by_dte.get(str(dte)) or {}).get("status") or "unknown")
        for dte in (0, 1)
    ]
    if any(status == "blocked" for status in dte_statuses):
        selected_contract_status = "blocked"
    elif any(status == "unknown" for status in dte_statuses):
        selected_contract_status = "unknown"
    elif any(status == "degraded" for status in dte_statuses):
        selected_contract_status = "degraded"
    else:
        selected_contract_status = "ready"
    entry_status = (
        "unknown"
        if quotes.get("selected_executable_quote_pct") is None
        else "ready"
        if float(quotes.get("selected_executable_quote_pct") or 0.0) >= 99.0
        else "degraded"
        if float(quotes.get("selected_executable_quote_pct") or 0.0) > 0.0
        else "blocked"
    )
    quality_layers = {
        "transport": str(cycle.get("status") or "unknown"),
        "underlying": str(underlying.get("status") or "unknown"),
        "option_breadth": str(quotes.get("breadth_status") or "unknown"),
        "option_freshness": str(quotes.get("freshness_status") or "unknown"),
        "selected_contracts": selected_contract_status,
        "entry_opportunities": entry_status,
    }
    quotes["dte_selected_contract_coverage"] = dte_coverage
    quotes["quality_layers"] = {
        "breadth": quality_layers["option_breadth"],
        "freshness": quality_layers["option_freshness"],
        "selected_contracts": selected_contract_status,
        "entry_opportunities": entry_status,
    }
    fee = execution_fee_quality(executions or {})
    components = {"collection_cycles": cycle, "underlying_minutes": underlying, "option_quotes": quotes, "execution_fees": fee}
    statuses = [str(item.get("status") or "unknown") for item in components.values()]
    if any(status in {"blocked", "missing"} for status in statuses):
        status = "blocked" if any(status == "blocked" for status in statuses) else "partial"
    # A complete minute set with late receipts is an informational condition
    # for the known post-deploy backfill window. It must not downgrade the
    # whole day once the bars were eventually captured; other components still
    # determine the health status.
    elif any(status in {"unknown", "degraded", "partial", "unverified"} for status in statuses):
        status = "partial"
    else:
        status = "ready"
    reasons: list[str] = []
    if cycle.get("status") == "unknown":
        reasons.append("collection_cycle_telemetry_unknown")
    elif cycle.get("failed_cycles"):
        reasons.append("collection_cycles_failed")
    if underlying.get("status") in {"missing", "capture_read_error"}:
        reasons.append("underlying_minute_capture_missing")
    elif underlying.get("status") == "partial":
        reasons.append("underlying_minute_capture_partial")
    if quotes.get("freshness_status") in {"unknown", "unverified"}:
        reasons.append("option_quote_freshness_unknown")
    elif quotes.get("freshness_status") == "degraded":
        reasons.append("option_quote_freshness_degraded")
    if quotes.get("coverage_status") in {"blocked", "missing"}:
        reasons.append("option_quote_quality_blocked")
    elif quotes.get("coverage_status") == "degraded":
        reasons.append("option_quote_coverage_incomplete")
    if fee.get("status") == "missing":
        reasons.append("execution_fee_data_missing")
    elif fee.get("status") == "partial":
        reasons.append("execution_fee_data_incomplete")
    return {
        "schema_version": SCHEMA_VERSION,
        "session_date": day,
        "owner_id": owner,
        "status": status,
        "reasons": reasons,
        "quality_layers": quality_layers,
        "dte_quality": {
            str(dte): {
                "status": str((by_dte.get(str(dte)) or {}).get("status") or "unknown"),
                "research_status": str((by_dte.get(str(dte)) or {}).get("status") or "unknown"),
                "release_status": (
                    "ready"
                    if str((by_dte.get(str(dte)) or {}).get("status") or "unknown") == "ready"
                    else "blocked"
                    if str((by_dte.get(str(dte)) or {}).get("status") or "unknown") in {"blocked", "unknown"}
                    else "degraded"
                ),
                "coverage": by_dte.get(str(dte)) or {},
            }
            for dte in (0, 1)
        },
        "collection_cycles": cycle,
        "underlying_minutes": underlying,
        "option_quotes": quotes,
        "execution_fees": fee,
    }
