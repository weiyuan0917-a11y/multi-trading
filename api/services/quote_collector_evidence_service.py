"""Bind immutable quote-collector quality snapshots to StrategyVersion."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from api.services.strategy_version_service import (
    StrategyVersionError,
    append_evidence,
    latest_strategy_version,
)


def _number(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed == parsed else None


def append_quote_collector_evidence(*, owner_id: str, instance: str, metrics: dict[str, Any],
                                    version_id: str | None = None, root: Path | None = None) -> dict[str, Any]:
    """Append one immutable market-data quality observation.

    The evidence is intentionally a compact summary. Raw quotes remain in the
    collector store; this record captures the exact quality decision and its
    time window so a release can be audited without copying the whole dataset.
    """
    if not isinstance(metrics, dict):
        raise StrategyVersionError("collector_metrics_required", 400)
    selected_version = latest_strategy_version(owner_id=owner_id, instance=instance, root=root)
    requested_version = str(version_id or "").strip()
    if requested_version:
        if not selected_version or selected_version.get("version_id") != requested_version:
            # append_evidence will provide the canonical not-found error when a
            # caller supplies a stale or foreign version id.
            selected_version = {"version_id": requested_version}
    if not selected_version:
        raise StrategyVersionError("strategy_version_required_for_collector_evidence", 409)

    runtime = metrics.get("runtime") if isinstance(metrics.get("runtime"), dict) else {}
    runtime_inner = runtime.get("runtime") if isinstance(runtime.get("runtime"), dict) else runtime
    store = metrics.get("store") if isinstance(metrics.get("store"), dict) else {}
    quality = metrics.get("quality_by_expiry") if isinstance(metrics.get("quality_by_expiry"), dict) else {}
    if not quality:
        quality = metrics.get("quality_by_underlying") if isinstance(metrics.get("quality_by_underlying"), dict) else {}
    quality_rows = [row for row in quality.values() if isinstance(row, dict)]
    ready = sum(1 for row in quality_rows if str(row.get("status") or "") == "ready")
    blocked = sum(1 for row in quality_rows if str(row.get("status") or "") == "blocked")
    degraded = sum(1 for row in quality_rows if str(row.get("status") or "") == "degraded")
    latest_ages = [_number(row.get("executable_latest_age_seconds", row.get("latest_age_seconds"))) for row in quality_rows]
    latest_ages = [value for value in latest_ages if value is not None]
    cycle_id = str(runtime_inner.get("collection_cycle_id") or runtime_inner.get("updated_at") or store.get("latest_minute_et") or "unknown").strip()
    latest_minute = str(store.get("latest_minute_et") or runtime_inner.get("minute_et") or "").strip() or None
    passed = bool(runtime.get("worker_running") is True and quality_rows and ready > 0 and blocked == 0 and all(age <= 180 for age in latest_ages))
    result = {
        "passed": passed,
        "instance": str(instance),
        "collector_running": runtime.get("worker_running") is True,
        "collection_cycle_id": cycle_id,
        "quality_rows": len(quality_rows),
        "ready_rows": ready,
        "degraded_rows": degraded,
        "blocked_rows": blocked,
        "latest_age_seconds": max(latest_ages) if latest_ages else None,
        "latest_minute_et": latest_minute,
        "store_snapshots": store.get("snapshots"),
        "store_minute_bars": store.get("minute_bars"),
        "store_symbols": store.get("symbols"),
        "alerts": metrics.get("collector_alerts") if isinstance(metrics.get("collector_alerts"), list) else [],
    }
    safe_cycle = cycle_id.replace("/", "_").replace(" ", "_")[:120]
    key = f"quote_collector:{instance}:{selected_version.get('version_id')}:{safe_cycle}"
    evidence = append_evidence(
        owner_id=owner_id,
        instance=instance,
        version_id=str(selected_version.get("version_id")),
        candidate_id=selected_version.get("candidate_id"),
        kind="market_data_quality",
        result=result,
        source_ref=f"quote_collector:/strategy/qqq-0dte/quote-collector/flow-metrics?instance={instance}",
        idempotency_key=key,
        dataset_id=f"quote_collector:{instance}:{cycle_id}",
        engine_version="quote_collector_quality.v1",
        execution_model="minute_option_quote_quality.v1",
        windows={"latest_minute_et": latest_minute, "collection_cycle_id": cycle_id},
        root=root,
    )
    return {"ok": True, "version_id": selected_version.get("version_id"), "evidence": evidence}
