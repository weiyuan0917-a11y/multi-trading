from __future__ import annotations

import json
import hashlib
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean, median, pstdev
from typing import Any, Callable
from uuid import uuid4
from zoneinfo import ZoneInfo

from api.services.strategy_version_service import (
    StrategyVersionError,
    append_evidence,
    append_operation_journal_event,
    append_release,
    create_strategy_version,
    load_strategy_workspace_records,
)
from api.services.strategy_workspace_repository import mapping_id

LAB_SCHEMA_VERSION = "agent_strategy_lab.v1"
VALID_INSTANCES = {"0dte": "qqq_0dte", "1dte": "qqq_1dte", "stock_options_swing": "stock_options_swing"}
VALID_LAB_STRATEGY_VARIANTS = {
    "reaction_zone",
    "reaction_zone_pro",
    "morning_strangle",
    "morning_strangle_pro",
    "morning_double_strangle",
    "morning_directional",
    "gamma_scalping",
    "gamma_pro",
    "opening_orb_retest_pro",
    "oa_orb_60m_0dte",
    "oa_orb_credit_60m_0dte",
    "iron_butterfly",
    "iron_condor",
    "multi_strategy",
}
VALID_MULTI_STRATEGY_VARIANTS = {
    "reaction_zone",
    "reaction_zone_pro",
    "morning_strangle",
    "morning_strangle_pro",
    "morning_double_strangle",
    "morning_directional",
    "gamma_scalping",
    "gamma_pro",
    "opening_orb_retest_pro",
}
DEFAULT_MULTI_STRATEGY_VARIANTS = ("morning_strangle_pro", "reaction_zone_pro", "gamma_pro")
# Public-rule research templates are deliberately excluded from multi-strategy
# and live publication until their execution model has been validated.
RESEARCH_ONLY_STRATEGY_VARIANTS = {"oa_orb_60m_0dte", "iron_butterfly", "iron_condor"}

PUBLIC_STRATEGY_TEMPLATES = {
    "oa_orb_credit_60m_0dte": {
        "title": "Option Alpha 风格 ORB 60 分钟信用价差",
        "source": "public_rule_adaptation",
        "status": "validation_and_account_readiness_required",
        "execution_model": "orb_native_vertical_credit.v1",
        "note": "QQQ 原生垂直信用价差；须完成同期双腿报价验证、连续影子观察、人工批准及账户检查。",
    },
    "oa_orb_60m_0dte": {
        "title": "Option Alpha 风格 ORB 60 分钟 0DTE",
        "source": "public_rule_reproduction",
        "status": "research_only",
        "execution_model": "opening_orb_retest_directional_proxy",
        "note": "公开规则研究模板；当前复用现有 ORB 单腿回测代理，尚未启用信用价差实盘执行。",
    },
    "oa_wifly_1dte": {
        "title": "Option Alpha 风格 WiFly 1DTE",
        "source": "public_rule_planned",
        "status": "planned",
        "execution_model": "iron_fly_credit_spread",
        "note": "待 1DTE 铁蝶、VIX 和事件过滤完成后实现。",
    },
    "oa_145_sandwich_0dte": {
        "title": "Option Alpha 风格 1:45 Sandwich 0DTE",
        "source": "public_rule_planned",
        "status": "planned",
        "execution_model": "iron_condor_credit_spread",
        "note": "待固定时间铁鹰和到期处理完成后实现。",
    },
    "oa_flat_flyer_0dte": {
        "title": "Option Alpha 风格 Flat Flyer 0DTE",
        "source": "public_rule_planned",
        "status": "planned",
        "execution_model": "mean_reversion_iron_fly",
        "note": "待前收锚定、均值回归和铁蝶执行完成后实现。",
    },
    "oa_overnight_gamma_scalper_1dte": {
        "title": "Option Alpha 风格 Overnight Gamma Scalper 1DTE",
        "source": "public_rule_planned",
        "status": "planned",
        "execution_model": "max_gamma_overnight_iron_fly",
        "note": "待历史 GEX 快照、最大 Gamma 选约和隔夜恢复完成后实现。",
    },
    "iron_butterfly": {
        "title": "铁蝶（四腿信用价差）",
        "source": "native_four_leg_planned",
        "status": "research_only",
        "execution_model": "iron_butterfly_native_v1",
        "note": "已注册配置参数；待四腿原生组合下单、组合持仓和真实四腿报价验证。",
    },
    "iron_condor": {
        "title": "铁鹰（四腿信用价差）",
        "source": "native_four_leg_planned",
        "status": "research_only",
        "execution_model": "iron_condor_native_v1",
        "note": "已注册配置参数；待四腿原生组合下单、组合持仓和真实四腿报价验证。",
    },
}
VALID_SWING_STRATEGY_VARIANTS = {
    "swing_trend_call",
    "swing_pullback_call",
    "swing_breakout_call",
    "swing_event_filtered_call",
}
VALID_CANDIDATE_GENERATORS = {"deterministic", "tradingagents"}
VALID_RESEARCH_DIMENSIONS = {
    "risk_controls",
    "time_window",
    "combined",
    "leg_gap",
    "reaction_zone_width",
    "volume_confirmation",
    "holding_time",
    "vwap_filter",
    "tp_sl",
    "gamma_scenario",
}
DEFAULT_VALIDATION_WINDOWS_DAYS = [60, 120, 180]
MIN_DAILY_RETURN_DEBIT_USD = 1.0
MIN_TRADE_LOSS_PCT_BASE_USD = 1.0
REAL_OPTION_MAX_FILL_LATENCY_MINUTES = 2
REAL_OPTION_MAX_BAR_GAP_MINUTES = 2
NEW_YORK_TZ = ZoneInfo("America/New_York")

BacktestRunner = Callable[[dict[str, Any]], dict[str, Any]]
_TASK_LOCK = threading.RLock()
_TASKS: dict[str, dict[str, Any]] = {}
_TASK_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="agent-strategy-lab")
_TASK_FUTURES: dict[str, Future[Any]] = {}


class AgentStrategyLabError(ValueError):
    pass


def default_root() -> Path:
    return Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[2]).resolve()


def _ensure_repo_import_paths(root: Path | None = None) -> None:
    base = root or default_root()
    mcp_dir = base / "mcp_server"
    for path in (str(base), str(mcp_dir)):
        if path not in sys.path:
            sys.path.insert(0, path)


def normalize_instance(instance: str | None) -> str:
    raw = str(instance or "0dte").strip().lower()
    if raw in {"qqq_0dte", "options-0dte", "0date"}:
        raw = "0dte"
    if raw in {"qqq_1dte", "options-1dte", "1date"}:
        raw = "1dte"
    if raw in {"swing", "options-swing", "stock-options-swing", "stock_options_long", "stock-options-long"}:
        raw = "stock_options_swing"
    if raw not in VALID_INSTANCES:
        raise AgentStrategyLabError("unsupported_instance")
    return raw


def normalize_lab_strategy_variant(value: Any, fallback: str = "morning_strangle") -> str:
    raw = str(value or "").strip().lower()
    if raw in VALID_LAB_STRATEGY_VARIANTS:
        return raw
    fb = str(fallback or "").strip().lower()
    return fb if fb in VALID_LAB_STRATEGY_VARIANTS else "morning_strangle"


def normalize_multi_strategy_variants(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        parts = [str(item or "") for item in value]
    else:
        parts = str(value or "").replace("，", ",").replace("；", ",").replace(";", ",").replace("|", ",").replace("、", ",").split(",")
    out: list[str] = []
    for item in parts:
        variant = str(item or "").strip().lower()
        if variant == "multi_strategy" or variant not in VALID_MULTI_STRATEGY_VARIANTS or variant in out:
            continue
        out.append(variant)
    return ",".join(out or list(DEFAULT_MULTI_STRATEGY_VARIANTS))


def normalize_swing_strategy_variant(value: Any, fallback: str = "swing_trend_call") -> str:
    raw = str(value or "").strip().lower()
    aliases = {
        "long_call": "swing_trend_call",
        "trend_call": "swing_trend_call",
        "trend": "swing_trend_call",
        "pullback": "swing_pullback_call",
        "pullback_call": "swing_pullback_call",
        "breakout": "swing_breakout_call",
        "breakout_call": "swing_breakout_call",
        "event_filtered": "swing_event_filtered_call",
        "event_filtered_call": "swing_event_filtered_call",
    }
    raw = aliases.get(raw, raw)
    if raw in VALID_SWING_STRATEGY_VARIANTS:
        return raw
    fb = aliases.get(str(fallback or "").strip().lower(), str(fallback or "").strip().lower())
    return fb if fb in VALID_SWING_STRATEGY_VARIANTS else "swing_trend_call"


def normalize_strategy_variant_for_instance(instance: str | None, value: Any, fallback: str | None = None) -> str:
    inst = normalize_instance(instance)
    if inst == "stock_options_swing":
        return normalize_swing_strategy_variant(value, fallback or "swing_trend_call")
    return normalize_lab_strategy_variant(value, fallback or "morning_strangle")


def normalize_candidate_generator(value: Any, fallback: str = "deterministic") -> str:
    raw = str(value or "").strip().lower()
    if raw in {"deterministic_mvp", "rule", "rules"}:
        raw = "deterministic"
    if raw in {"tradingagents_adapter", "trading_agents", "trading-agent"}:
        raw = "tradingagents"
    if raw in VALID_CANDIDATE_GENERATORS:
        return raw
    fb = str(fallback or "").strip().lower()
    return fb if fb in VALID_CANDIDATE_GENERATORS else "deterministic"


def normalize_research_dimension(value: Any, fallback: str = "risk_controls") -> str:
    raw = str(value or "").strip().lower()
    aliases = {
        "risk": "risk_controls",
        "risk_control": "risk_controls",
        "risk_controls": "risk_controls",
        "risk-first": "risk_controls",
        "risk_first": "risk_controls",
        "time": "time_window",
        "time_window": "time_window",
        "time-window": "time_window",
        "timing": "time_window",
        "combined": "combined",
        "mix": "combined",
        "mixed": "combined",
        "all": "combined",
        "gap": "leg_gap",
        "leg_gap": "leg_gap",
        "leg-gap": "leg_gap",
        "distance": "leg_gap",
        "leg_distance": "leg_gap",
        "double_strangle_gap": "leg_gap",
        "zone": "reaction_zone_width",
        "reaction_zone": "reaction_zone_width",
        "reaction_zone_width": "reaction_zone_width",
        "zone_width": "reaction_zone_width",
        "volume": "volume_confirmation",
        "volume_confirmation": "volume_confirmation",
        "volume_filter": "volume_confirmation",
        "hold": "holding_time",
        "holding": "holding_time",
        "holding_time": "holding_time",
        "max_hold": "holding_time",
        "vwap": "vwap_filter",
        "vwap_filter": "vwap_filter",
        "vwap_reversion": "vwap_filter",
        "tp": "tp_sl",
        "sl": "tp_sl",
        "tp_sl": "tp_sl",
        "take_profit_stop_loss": "tp_sl",
        "scenario": "gamma_scenario",
        "gamma": "gamma_scenario",
        "gamma_scenario": "gamma_scenario",
        "breakout_continuation": "gamma_scenario",
    }
    raw = aliases.get(raw, raw)
    if raw in VALID_RESEARCH_DIMENSIONS:
        return raw
    fb = aliases.get(str(fallback or "").strip().lower(), str(fallback or "").strip().lower())
    return fb if fb in VALID_RESEARCH_DIMENSIONS else "risk_controls"


def _normalize_owner_id(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return "".join(ch for ch in raw if ch.isalnum() or ch in {"_", "-"})[:80]


def _owner_data_dir(root: Path, owner_id: str | None, *parts: str) -> Path:
    owner = _normalize_owner_id(owner_id)
    if not owner:
        return root / "data" / Path(*parts)
    return root / "data" / "owners" / owner / Path(*parts)


def _runtime_data_dir(root: Path, instance: str) -> Path:
    return root / "data" / VALID_INSTANCES[normalize_instance(instance)]


def _data_dir(root: Path, instance: str, owner_id: str | None = None) -> Path:
    inst = normalize_instance(instance)
    owner = _normalize_owner_id(owner_id)
    if owner:
        return _owner_data_dir(root, owner, VALID_INSTANCES[inst])
    return _runtime_data_dir(root, inst)


def _lab_dir(root: Path, owner_id: str | None = None) -> Path:
    owner = _normalize_owner_id(owner_id)
    if owner:
        return _owner_data_dir(root, owner, "agent_strategy_lab")
    return root / "data" / "agent_strategy_lab"


def _runs_path(root: Path, owner_id: str | None = None) -> Path:
    return _lab_dir(root, owner_id) / "runs.json"


def _approvals_path(root: Path, owner_id: str | None = None) -> Path:
    return _lab_dir(root, owner_id) / "approvals.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _strategy_config_fingerprint(strategy_config: dict[str, Any] | None) -> str:
    """Fingerprint trading logic while excluding observation-only logging switches."""
    comparable = dict(strategy_config) if isinstance(strategy_config, dict) else {}
    comparable.pop("log_decisions", None)
    raw = json.dumps(
        comparable,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _strategy_release_payload(
    *,
    approval_id: str,
    candidate_id: str,
    approved_at: str,
    strategy_config: dict[str, Any],
    strategy_version_id: str | None = None,
) -> dict[str, Any]:
    payload = {
        "release_id": approval_id,
        "approval_id": approval_id,
        "candidate_id": candidate_id,
        "published_at": approved_at,
        "config_hash": _strategy_config_fingerprint(strategy_config),
        "shadow_enabled": True,
    }
    if strategy_version_id:
        payload["strategy_version_id"] = strategy_version_id
    return payload


def _publish_operation_journal(*, root: Path, owner_id: str | None, instance: str,
                               operation_id: str, status: str, stage: str,
                               details: dict[str, Any], error: str | None = None) -> None:
    """Record a publish stage before/after each compatibility-file write."""
    owner = _normalize_owner_id(owner_id)
    if not owner:
        return
    try:
        append_operation_journal_event(
            owner_id=owner,
            instance=instance,
            operation_id=operation_id,
            operation="approval_publish",
            status=status,
            stage=stage,
            details=details,
            error=error,
            idempotency_key=f"approval_publish:{operation_id}:{stage}:{status}",
            root=root,
        )
    except StrategyVersionError as exc:
        raise AgentStrategyLabError(f"strategy_publish_journal_conflict:{exc}") from exc


def _ensure_approval_version_release(
    *,
    root: Path,
    owner_id: str | None,
    instance: str,
    run_id: str,
    candidate: dict[str, Any],
    approval_id: str,
    approved_at: str,
    strategy_config: dict[str, Any],
    account_id: str | None = None,
    broker_provider: str | None = None,
    dry_run: bool | None = None,
) -> tuple[str | None, dict[str, Any] | None, list[str]]:
    """Append the approval version and its immutable release row.

    Ownerless legacy lab calls keep their historical behavior. Authenticated
    calls get a fresh version even when the candidate already has a research
    version, because approval is a distinct immutable configuration event.
    """
    owner = _normalize_owner_id(owner_id)
    if not owner:
        return None, None, []
    config = strategy_config if isinstance(strategy_config, dict) else {}
    if not config:
        raise AgentStrategyLabError("strategy_version_conflict:strategy_config_required")
    inst = normalize_instance(instance)
    plan_id = mapping_id("plan", owner, inst, "default")
    candidate_version = str(candidate.get("strategy_version_id") or "") or None
    workspace_candidate_id = str(candidate.get("workspace_candidate_id") or mapping_id(
        "candidate", owner, inst, run_id, str(candidate.get("candidate_id") or "")
    ))
    try:
        records = load_strategy_workspace_records(owner_id=owner, instance=inst, root=root)
        versions = {str(row.get("version_id")): row for row in records.get("versions", []) if row.get("version_id")}
        existing = versions.get(candidate_version or "")
        if existing and existing.get("config_snapshot") == config:
            version = existing
        else:
            version = create_strategy_version(
                owner_id=owner,
                instance=inst,
                plan_id=plan_id,
                config=config,
                origin="approval_release_backfill",
                operation="approval_release_backfill",
                source_ref=f"run:{run_id}:candidate:{candidate.get('candidate_id')}:approval:{approval_id}",
                idempotency_key=f"approval:{approval_id}",
                parent_version_id=candidate_version,
                experiment_id=mapping_id("experiment", owner, inst, run_id),
                candidate_id=workspace_candidate_id,
                metadata={"approval_id": approval_id, "approved_at": approved_at},
                root=root,
            )
        evidence_ids = [str(item) for item in (candidate.get("evidence_ids") or []) if str(item).strip()]
        known = {
            str(row.get("evidence_id"))
            for row in records.get("evidence", [])
            if row.get("evidence_id") and str(row.get("version_id") or "") == str(version.get("version_id"))
        }
        evidence_ids = [item for item in evidence_ids if item in known]
        environment = "paper" if dry_run is True else "live" if dry_run is False else None
        if not evidence_ids:
            validation = candidate.get("validation") if isinstance(candidate.get("validation"), dict) else {}
            mode = str(validation.get("mode") or validation.get("validation_mode") or "").lower()
            evidence_kind = (
                "real_option_replay" if "real_option" in mode or "replay" in mode or "walk_forward" in mode
                else "paper_fill" if "paper" in mode
                else "shadow_signal" if "shadow" in mode
                else "synthetic_proxy"
            )
            evidence = append_evidence(
                owner_id=owner, instance=inst, version_id=version["version_id"],
                candidate_id=workspace_candidate_id, kind=evidence_kind,
                result={key: value for key, value in validation.items() if key not in {"strategy_config", "strategy_config_patch"}},
                source_ref=f"approval:{approval_id}:validation",
                idempotency_key=f"approval_evidence:{approval_id}",
                execution_model=validation.get("execution_model") or validation.get("mode"),
                windows={key: validation[key] for key in ("days", "train_days", "validation_days", "holdout_days") if key in validation},
                root=root,
            )
            evidence_ids = [str(evidence["evidence_id"])]
        release = append_release(
            owner_id=owner,
            instance=inst,
            version_id=version["version_id"],
            legacy_release_id=approval_id,
            plan_id=plan_id,
            approval_id=approval_id,
            candidate_id=workspace_candidate_id,
            account_id=account_id,
            broker_provider=broker_provider,
            execution_environment=environment,
            evidence_ids=evidence_ids,
            config_hash=_strategy_config_fingerprint(config),
            source_ref=f"approval:{approval_id}",
            idempotency_key=f"approval_release:{approval_id}",
            root=root,
            created_at=approved_at,
            strategy_family=strategy_config.get("strategy_variant") if isinstance(strategy_config, dict) else None,
            enforce_evidence_policy=True,
        )
    except StrategyVersionError as exc:
        raise AgentStrategyLabError(f"strategy_version_conflict:{exc}") from exc
    return version["version_id"], release, evidence_ids


def _task_view(task: dict[str, Any]) -> dict[str, Any]:
    out = dict(task)
    if "request" in out and isinstance(out["request"], dict):
        out["request"] = dict(out["request"])
    if "events" in out and isinstance(out["events"], list):
        out["events"] = list(out["events"])[-50:]
    return _json_safe(out)


def _json_safe(value: Any) -> Any:
    """Convert non-finite floats before values reach JSON files or API responses."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    return value


def _set_task_progress(task_id: str, *, pct: int, stage: str, text: str) -> None:
    with _TASK_LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return
        now = _now_iso()
        task["progress_pct"] = max(0, min(100, int(pct)))
        task["progress_stage"] = stage
        task["progress_text"] = text
        task["updated_at"] = now
        events = task.setdefault("events", [])
        if isinstance(events, list):
            events.append({"ts": now, "stage": stage, "pct": task["progress_pct"], "text": text})
            del events[:-50]


def _parse_dt(value: Any) -> datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _read_json(path: Path, fallback: Any = None) -> Any:
    try:
        if not path.is_file():
            return fallback
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return fallback


def _deep_merge_dict(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = dict(base if isinstance(base, dict) else {})
    for key, value in (overlay if isinstance(overlay, dict) else {}).items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = _deep_merge_dict(out[key], value)
        else:
            out[key] = value
    return out


def _write_json_atomic(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(_json_safe(payload), ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def _load_approvals(root: Path, owner_id: str | None = None) -> list[dict[str, Any]]:
    paths = [_approvals_path(root, owner_id)]
    if _normalize_owner_id(owner_id):
        paths.append(_approvals_path(root, None))
    for path in paths:
        data = _read_json(path, {}) or {}
        rows = data.get("approvals", []) if isinstance(data, dict) else []
        if not isinstance(rows, list):
            rows = []
        filtered = [x for x in rows if isinstance(x, dict)]
        if filtered:
            return filtered
    return []


def _save_approvals(root: Path, approvals: list[dict[str, Any]], owner_id: str | None = None) -> None:
    rows = sorted(approvals, key=lambda x: str(x.get("approved_at") or x.get("created_at") or ""))[-200:]
    _write_json_atomic(_approvals_path(root, owner_id), {"schema": f"{LAB_SCHEMA_VERSION}.approvals", "approvals": rows})


def _flatten_dict(payload: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in payload.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            out.update(_flatten_dict(value, path))
        else:
            out[path] = value
    return out


def build_config_diff(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    left = _flatten_dict(before if isinstance(before, dict) else {})
    right = _flatten_dict(after if isinstance(after, dict) else {})
    rows: list[dict[str, Any]] = []
    for key in sorted(set(left) | set(right)):
        old = left.get(key)
        new = right.get(key)
        if old != new:
            rows.append({"field": key, "before": old, "after": new})
    return rows


def build_patch_diff(before: dict[str, Any], patch: dict[str, Any]) -> list[dict[str, Any]]:
    current = before if isinstance(before, dict) else {}
    patch_flat = _flatten_dict(patch if isinstance(patch, dict) else {})
    rows: list[dict[str, Any]] = []
    for key in sorted(patch_flat):
        old: Any = current
        for part in key.split("."):
            if isinstance(old, dict) and part in old:
                old = old.get(part)
            else:
                old = None
                break
        new = patch_flat[key]
        if old != new:
            rows.append({"field": key, "before": old, "after": new})
    return rows


def _value_at_path(mapping: dict[str, Any], path: str) -> Any:
    cur: Any = mapping
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur.get(part)
        else:
            return None
    return cur


def _set_path(mapping: dict[str, Any], path: str, value: Any) -> None:
    cur = mapping
    parts = path.split(".")
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def compact_strategy_patch(before: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    current = before if isinstance(before, dict) else {}
    patch_flat = _flatten_dict(patch if isinstance(patch, dict) else {})
    out: dict[str, Any] = {}
    for key, new in patch_flat.items():
        if _value_at_path(current, key) != new:
            _set_path(out, key, new)
    return out


def _read_jsonl_tail(path: Path, limit: int = 100) -> list[dict[str, Any]]:
    lim = max(1, min(1000, int(limit)))
    if not path.is_file():
        return []
    try:
        chunk = 1024 * 1024
        with path.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            if size <= chunk:
                f.seek(0)
                raw = f.read().decode("utf-8", errors="ignore")
            else:
                f.seek(max(0, size - chunk))
                raw = f.read().decode("utf-8", errors="ignore")
                first_nl = raw.find("\n")
                if first_nl >= 0:
                    raw = raw[first_nl + 1 :]
        rows: list[dict[str, Any]] = []
        for line in [x.strip() for x in raw.splitlines() if x.strip()][-lim:]:
            try:
                item = json.loads(line)
                if isinstance(item, dict):
                    rows.append(item)
            except Exception:
                continue
        return rows
    except Exception:
        return []


def _row_matches_context(row: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(row, dict):
        return False
    ctx = context if isinstance(context, dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(row.get(key) or "").strip().lower()
        if current and (not got or got != current):
            return False
    return True


def _read_context_jsonl_tail(path: Path, limit: int = 100, context: dict[str, str] | None = None) -> list[dict[str, Any]]:
    rows = _read_jsonl_tail(path, limit=max(limit, 200))
    ctx = context if isinstance(context, dict) else {}
    if ctx:
        rows = [row for row in rows if _row_matches_context(row, ctx)]
    return rows[-max(1, min(1000, int(limit))):]


def _severity_rank(severity: str) -> int:
    return {"ok": 0, "info": 1, "warn": 2, "error": 3}.get(str(severity or "").lower(), 1)


def _check(check_id: str, severity: str, title: str, detail: str, value: Any = None) -> dict[str, Any]:
    out = {"id": check_id, "severity": severity, "title": title, "detail": detail}
    if value is not None:
        out["value"] = value
    return out


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        n = float(value)
        if math.isfinite(n):
            return n
    except Exception:
        pass
    return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _hhmm_minutes(value: Any, fallback: str) -> int:
    s = str(value or fallback).strip()
    try:
        h, m = s.split(":", 1)
        return max(0, min(23, int(h))) * 60 + max(0, min(59, int(m)))
    except Exception:
        h, m = fallback.split(":", 1)
        return int(h) * 60 + int(m)


def _fmt_hhmm(minutes: int) -> str:
    m = max(0, min(23 * 60 + 59, int(minutes)))
    return f"{m // 60:02d}:{m % 60:02d}"


def _known_strategy_config(config: dict[str, Any]) -> dict[str, Any]:
    _ensure_repo_import_paths()
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

    return Qqq0dteConfig.from_dict(config if isinstance(config, dict) else {}).to_dict()


LAB_PRO_PROTECTION_KEYS = {
    "pro_market_regime_enabled",
    "pro_market_regime_lookback_bars",
    "pro_market_regime_min_range_pct",
    "pro_market_regime_min_efficiency",
    "pro_strategy_invalidation_enabled",
    "pro_strategy_invalidation_confirm_bars",
    "pro_strategy_invalidation_vwap_tolerance_pct",
    "pro_trailing_profit_enabled",
    "pro_trailing_activation_return",
    "pro_trailing_drawdown_ratio",
}


def _normalize_lab_pro_protection_override(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    out: dict[str, Any] = {}
    bool_keys = {
        "pro_market_regime_enabled",
        "pro_strategy_invalidation_enabled",
        "pro_trailing_profit_enabled",
    }
    int_limits = {
        "pro_market_regime_lookback_bars": (2, 60),
        "pro_strategy_invalidation_confirm_bars": (1, 10),
    }
    float_limits = {
        "pro_market_regime_min_range_pct": (0.0, 0.1),
        "pro_market_regime_min_efficiency": (0.0, 1.0),
        "pro_strategy_invalidation_vwap_tolerance_pct": (0.0, 0.05),
        "pro_trailing_activation_return": (0.0, 10.0),
        "pro_trailing_drawdown_ratio": (0.0, 1.0),
    }
    for key in LAB_PRO_PROTECTION_KEYS:
        if key not in raw:
            continue
        if key in bool_keys:
            out[key] = bool(raw[key])
        elif key in int_limits:
            low, high = int_limits[key]
            out[key] = max(low, min(high, _safe_int(raw[key], low)))
        elif key in float_limits:
            low, high = float_limits[key]
            out[key] = max(low, min(high, _safe_float(raw[key], low)))
    return out


def _default_live_config(instance: str, owner_id: str | None = None) -> dict[str, Any]:
    inst = normalize_instance(instance)
    if inst == "stock_options_swing":
        try:
            from api import runtime_bridge as rt

            cfg = rt.stock_options_swing_config_get(owner_id=_normalize_owner_id(owner_id) or None)
            return cfg if isinstance(cfg, dict) else {}
        except Exception:
            return {
                "api_base_url": "http://127.0.0.1:8010",
                "account_id": None,
                "symbol": "QQQ.US",
                "stock_pool": ["QQQ.US", "NVDA.US", "AAPL.US", "MSFT.US", "TSLA.US"],
                "history_days": 260,
                "kline": "1d",
                "poll_seconds": 3600,
                "dry_run": True,
                "auto_submit_orders": False,
                "strategy": {"strategy_variant": "swing_trend_call"},
                "risk": {},
            }
    try:
        from api import runtime_bridge as rt

        cfg = rt.qqq_live_worker_config_get(inst, owner_id=_normalize_owner_id(owner_id) or None)
        return cfg if isinstance(cfg, dict) else {}
    except Exception:
        return {
            "api_base_url": "http://127.0.0.1:8010",
            "account_id": None,
            "symbol": "QQQ.US",
            "stock_options_mode": inst == "1dte",
            "stock_pool": ["QQQ.US"] if inst == "1dte" else [],
            "history_days": 2,
            "kline": "1m",
            "poll_seconds": 30,
            "trade_bar_freshness_seconds": 90,
            "skip_historical_bars_on_startup": True,
            "restore_open_positions_on_startup": True,
            "dry_run": True,
            "confirmation_token": None,
            "expiry_date": None,
            "expiry_offset_days": 1 if inst == "1dte" else 0,
            "kline_wall_clock_timezone": "Asia/Shanghai",
            "resolve": {"strike_window": 5.0, "standard_only": False, "max_strike_diff": 1.5},
            "strategy_config": {},
        }


def _default_strategy_config(instance: str, cfg: dict[str, Any]) -> dict[str, Any]:
    inst = normalize_instance(instance)
    if inst == "stock_options_swing":
        default_cfg = _default_live_config(inst)
        base = default_cfg.get("strategy") if isinstance(default_cfg.get("strategy"), dict) else {}
        cur = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
        merged = _deep_merge_dict(base, cur)
        merged["strategy_variant"] = normalize_swing_strategy_variant(merged.get("strategy_variant"))
        return merged
    base = _known_strategy_config(cfg.get("strategy_config") if isinstance(cfg.get("strategy_config"), dict) else {})
    top_symbol = str(cfg.get("symbol") or "").strip().upper()
    if top_symbol and not str(base.get("symbol") or "").strip():
        base["symbol"] = top_symbol
    if not str(base.get("strategy_variant") or "").strip():
        base["strategy_variant"] = "reaction_zone"
    return base


def _resolve_account_context(owner_id: str | None, cfg: dict[str, Any]) -> dict[str, str]:
    owner = _normalize_owner_id(owner_id)
    if not owner:
        return {}
    out: dict[str, str] = {"owner_id": owner}
    try:
        from api import main as m

        account_id = str((cfg if isinstance(cfg, dict) else {}).get("account_id") or "").strip() or None
        ctx = m._resolve_worker_account_context(owner, account_id)
        if isinstance(ctx, dict):
            for key in ("account_id", "broker_provider"):
                value = str(ctx.get(key) or "").strip()
                if value:
                    out[key] = value.lower() if key == "broker_provider" else value
    except Exception:
        pass
    for key in ("account_id", "broker_provider"):
        if not out.get(key):
            value = str((cfg if isinstance(cfg, dict) else {}).get(key) or "").strip()
            if value:
                out[key] = value.lower() if key == "broker_provider" else value
    return out


def _prepare_live_config(
    root: Path,
    instance: str,
    owner_id: str | None = None,
    *,
    ensure_disk: bool = False,
) -> tuple[dict[str, Any], Path, bool, bool]:
    inst = normalize_instance(instance)
    cfg_path = _data_dir(root, inst, owner_id) / "live_worker_config.json"
    disk = _read_json(cfg_path, None)
    if not isinstance(disk, dict):
        legacy_path = _runtime_data_dir(root, inst) / "live_worker_config.json"
        legacy = _read_json(legacy_path, None)
        legacy_owner = _normalize_owner_id(legacy.get("owner_id")) if isinstance(legacy, dict) else ""
        owner = _normalize_owner_id(owner_id)
        if isinstance(legacy, dict) and (not owner or not legacy_owner or legacy_owner == owner):
            disk = dict(legacy)
    disk_is_dict = isinstance(disk, dict)
    cfg = dict(disk) if disk_is_dict else {}
    default_cfg = _default_live_config(inst, owner_id)
    if isinstance(default_cfg, dict):
        if inst == "stock_options_swing":
            cfg = _deep_merge_dict(default_cfg, cfg)
        else:
            merged = dict(default_cfg)
            merged.update({k: v for k, v in cfg.items() if k not in {"resolve", "strategy_config", "intraday_safety"}})
            if isinstance(default_cfg.get("resolve"), dict):
                merged["resolve"] = _deep_merge_dict(default_cfg["resolve"], cfg.get("resolve") if isinstance(cfg.get("resolve"), dict) else {})
            if isinstance(default_cfg.get("intraday_safety"), dict) or isinstance(cfg.get("intraday_safety"), dict):
                merged["intraday_safety"] = _deep_merge_dict(
                    default_cfg.get("intraday_safety") if isinstance(default_cfg.get("intraday_safety"), dict) else {},
                    cfg.get("intraday_safety") if isinstance(cfg.get("intraday_safety"), dict) else {},
                )
            merged["strategy_config"] = cfg.get("strategy_config") if isinstance(cfg.get("strategy_config"), dict) else {}
            cfg = merged
    if inst == "stock_options_swing":
        had_strategy = isinstance((disk if isinstance(disk, dict) else {}).get("strategy"), dict) and bool(disk.get("strategy"))
        if not isinstance(cfg.get("strategy"), dict) or not cfg.get("strategy"):
            cfg["strategy"] = _default_strategy_config(inst, cfg)
        if not isinstance(cfg.get("risk"), dict):
            default_risk = default_cfg.get("risk") if isinstance(default_cfg.get("risk"), dict) else {}
            cfg["risk"] = dict(default_risk)
    else:
        had_strategy = isinstance((disk if isinstance(disk, dict) else {}).get("strategy_config"), dict) and bool(disk.get("strategy_config"))
        if not isinstance(cfg.get("strategy_config"), dict) or not cfg.get("strategy_config"):
            cfg["strategy_config"] = _default_strategy_config(inst, cfg)
    owner = _normalize_owner_id(owner_id)
    if owner:
        cfg["owner_id"] = owner
        ctx = _resolve_account_context(owner, cfg)
        for key, value in ctx.items():
            cfg[key] = value
    should_write = bool(ensure_disk and (not cfg_path.is_file() or not had_strategy or not disk_is_dict))
    if should_write:
        _write_json_atomic(cfg_path, cfg)
    return cfg, cfg_path, bool(cfg_path.is_file()), had_strategy


def _runtime_paths(root: Path, instance: str) -> tuple[Path, Path, Path]:
    subdir = _runtime_data_dir(root, instance)
    return (
        subdir / "live_worker_decision_tail.jsonl",
        subdir / "live_worker_execution_ledger.jsonl",
        subdir / "strategy_recommendation.json",
    )


def build_data_quality_report(
    root: Path | None = None,
    instance: str = "0dte",
    tail_limit: int = 200,
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    inst = normalize_instance(instance)
    cfg, cfg_path, cfg_file_present, strategy_file_present = _prepare_live_config(root, inst, owner_id, ensure_disk=True)
    decision_path, ledger_path, recommendation_path = _runtime_paths(root, inst)
    account_context = _resolve_account_context(owner_id, cfg)
    strategy_config = cfg.get("strategy_config") if isinstance(cfg.get("strategy_config"), dict) else {}
    if inst == "stock_options_swing":
        strategy_config = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
    decisions = _read_context_jsonl_tail(decision_path, tail_limit, account_context)
    ledger = _read_context_jsonl_tail(ledger_path, tail_limit, account_context)
    recommendation = _read_json(recommendation_path, {}) or {}
    real_option_history: dict[str, Any] = {}
    if inst == "0dte":
        try:
            from api.services.cloud_collector_status_service import get_local_option_history_summary

            real_option_history = get_local_option_history_summary(root)
        except Exception:
            real_option_history = {}
    checks: list[dict[str, Any]] = []
    if strategy_config:
        strategy_detail = (
            "已读取策略配置"
            if strategy_file_present
            else "已用默认策略配置补齐；建议在实盘配置页确认参数后保存"
        )
    else:
        strategy_detail = (
            "live_worker_config.json 里缺少 strategy"
            if inst == "stock_options_swing"
            else "live_worker_config.json 里缺少 strategy_config"
        )

    checks.append(
        _check(
            "live_config_present",
            "ok" if cfg_file_present and isinstance(cfg, dict) else "error",
            "实盘配置文件",
            str(cfg_path) if cfg_file_present else f"已生成默认配置草稿: {cfg_path}",
        )
    )
    if inst == "0dte":
        history_days = _safe_int(real_option_history.get("days"), 0)
        history_symbols = _safe_int(real_option_history.get("option_symbol_count"), 0)
        history_bars = _safe_int(real_option_history.get("bar_count"), 0)
        checks.append(
            _check(
                "real_option_history",
                "ok" if history_days >= 10 and history_symbols > 0 else "info",
                "真实期权分钟历史",
                f"本地已下载 {history_days} 个交易日、{history_symbols} 个合约、{history_bars} 根期权 1m K线；当前用于 Lab 研究数据质量与后续真实定价回放。"
                if history_days
                else "尚未下载云端 QQQ 0DTE 期权分钟历史；当前回测仍使用理论期权定价。",
                real_option_history,
            )
        )
    checks.append(
        _check(
            "strategy_config_present",
            "ok" if isinstance(strategy_config, dict) and bool(strategy_config) else "error",
            "strategy" if inst == "stock_options_swing" else "strategy_config",
            strategy_detail,
        )
    )
    checks.append(
        _check(
            "decision_log_present",
            "ok" if decisions else "warn",
            "实盘决策日志",
            f"读取到最近 {len(decisions)} 条" if decisions else f"未读取到 {decision_path}",
            len(decisions),
        )
    )
    checks.append(
        _check(
            "execution_ledger_present",
            "ok" if ledger else "info",
            "执行 ledger",
            f"读取到最近 {len(ledger)} 条" if ledger else f"未读取到 {ledger_path}",
            len(ledger),
        )
    )

    latest_decision = decisions[-1] if decisions else {}
    latest_decision_at = _parse_dt(latest_decision.get("at"))
    latest_age_minutes: float | None = None
    if latest_decision_at:
        latest_age_minutes = round((datetime.now(timezone.utc) - latest_decision_at).total_seconds() / 60.0, 2)
        sev = "ok" if latest_age_minutes <= 15 else "warn" if latest_age_minutes <= 180 else "info"
        checks.append(
            _check(
                "latest_decision_age",
                sev,
                "最新决策日志时间",
                f"{latest_age_minutes} 分钟前",
                latest_age_minutes,
            )
        )
    elif decisions:
        checks.append(_check("latest_decision_age", "warn", "最新决策日志时间", "无法解析最新 at 字段"))

    action_counts: dict[str, int] = {}
    bar_times: list[datetime] = []
    quote_timestamps: list[datetime] = []
    owner_missing = 0
    account_missing = 0
    for row in decisions:
        action = row.get("action") if isinstance(row.get("action"), dict) else {}
        action_name = str(action.get("action") or row.get("message") or "").strip() or "unknown"
        action_counts[action_name] = action_counts.get(action_name, 0) + 1
        bt = _parse_dt(row.get("bar_utc") or action.get("bar_utc"))
        if bt:
            bar_times.append(bt)
        if not row.get("owner_id"):
            owner_missing += 1
        if not row.get("account_id"):
            account_missing += 1
        detail = action.get("detail") if isinstance(action.get("detail"), dict) else {}
        resolved = detail.get("resolved") if isinstance(detail.get("resolved"), list) else []
        for item in resolved:
            if not isinstance(item, dict):
                continue
            resolve = item.get("resolve") if isinstance(item.get("resolve"), dict) else {}
            quote = resolve.get("quote") if isinstance(resolve.get("quote"), dict) else {}
            qdt = _parse_dt(quote.get("timestamp"))
            if qdt:
                quote_timestamps.append(qdt)

    if decisions:
        noop_count = sum(v for k, v in action_counts.items() if k == "noop_no_new_bars")
        noop_ratio = round(noop_count / max(1, len(decisions)), 3)
        checks.append(
            _check(
                "noop_no_new_bars_ratio",
                "warn" if noop_ratio >= 0.6 else "ok",
                "等待新 K 线比例",
                f"最近决策中 noop_no_new_bars 占比 {noop_ratio:.1%}",
                noop_ratio,
            )
        )
        if owner_missing or account_missing:
            checks.append(
                _check(
                    "context_fields",
                    "warn",
                    "owner/account 上下文",
                    f"最近日志中 owner 缺失 {owner_missing} 条，account 缺失 {account_missing} 条",
                )
            )
        else:
            checks.append(_check("context_fields", "ok", "owner/account 上下文", "最近日志均带 owner/account"))

    large_bar_gaps = 0
    if len(bar_times) >= 2:
        uniq = sorted(set(bar_times))
        for prev, cur in zip(uniq, uniq[1:]):
            gap = (cur - prev).total_seconds()
            if gap > 180:
                large_bar_gaps += 1
        checks.append(
            _check(
                "bar_gap_scan",
                "warn" if large_bar_gaps else "ok",
                "K 线连续性",
                f"最近尾部发现 {large_bar_gaps} 个超过 3 分钟的 bar_utc 间隔",
                large_bar_gaps,
            )
        )

    if quote_timestamps:
        latest_quote = max(quote_timestamps)
        quote_age = round((datetime.now(timezone.utc) - latest_quote).total_seconds() / 60.0, 2)
        checks.append(
            _check(
                "quote_timestamp",
                "ok" if quote_age <= 15 else "warn",
                "期权报价时间",
                f"最近解析到的期权 quote timestamp 距今 {quote_age} 分钟",
                quote_age,
            )
        )
    else:
        checks.append(
            _check(
                "quote_timestamp",
                "info",
                "期权报价时间",
                "最近决策尾部没有可解析的 resolved quote timestamp；Lab 不据此放宽风控",
            )
        )

    buy_count = sum(1 for x in ledger if str(x.get("side") or "").lower() == "buy")
    sell_count = sum(1 for x in ledger if str(x.get("side") or "").lower() == "sell")
    checks.append(
        _check(
            "ledger_side_balance",
            "ok" if buy_count or sell_count else "info",
            "ledger 买卖记录",
            f"最近 ledger buy={buy_count}, sell={sell_count}",
            {"buy": buy_count, "sell": sell_count},
        )
    )

    rec_features = recommendation.get("features") if isinstance(recommendation.get("features"), dict) else {}
    if rec_features:
        checks.append(
            _check(
                "market_features_present",
                "ok",
                "推荐层行情特征",
                "已读取 strategy_recommendation.json 的行情快照",
            )
        )
    else:
        checks.append(
            _check(
                "market_features_present",
                "info",
                "推荐层行情特征",
                "未读取到 strategy_recommendation.json，候选生成只基于配置与日志",
            )
        )

    worst = max(checks, key=lambda x: _severity_rank(str(x.get("severity") or "info"))) if checks else {}
    summary = {
        "status": str(worst.get("severity") or "info"),
        "checks_total": len(checks),
        "warnings": sum(1 for x in checks if str(x.get("severity")) == "warn"),
        "errors": sum(1 for x in checks if str(x.get("severity")) == "error"),
        "latest_decision_at": latest_decision.get("at") if latest_decision else None,
        "latest_decision_age_minutes": latest_age_minutes,
        "action_counts": action_counts,
    }
    return {
        "schema": f"{LAB_SCHEMA_VERSION}.data_quality",
        "ok": summary["errors"] == 0,
        "instance": inst,
        "generated_at": _now_iso(),
        "paths": {
            "config": str(cfg_path),
            "decision_tail": str(decision_path),
            "execution_ledger": str(ledger_path),
            "strategy_recommendation": str(recommendation_path),
        },
        "owner_id": _normalize_owner_id(owner_id) or None,
        "account_context": account_context or None,
        "summary": summary,
        "checks": checks,
        "current_config": cfg,
        "strategy_recommendation": recommendation,
        "real_option_history": real_option_history,
    }


def _strategy_base_from_live_config(live_config: dict[str, Any], strategy_variant: str = "morning_strangle") -> dict[str, Any]:
    sc = live_config.get("strategy_config") if isinstance(live_config.get("strategy_config"), dict) else {}
    base = _known_strategy_config(sc)
    base["strategy_variant"] = normalize_lab_strategy_variant(strategy_variant, str(base.get("strategy_variant") or "morning_strangle"))
    base["max_trades_per_day"] = max(1, _safe_int(base.get("max_trades_per_day"), 1))
    base["initial_option_contracts"] = max(1, _safe_int(base.get("initial_option_contracts"), 1))
    base["strangle_long_leg_take_profit_pct"] = max(0.0, _safe_float(base.get("strangle_long_leg_take_profit_pct"), 0.0))
    base["strangle_short_leg_take_profit_pct"] = max(0.0, _safe_float(base.get("strangle_short_leg_take_profit_pct"), 0.0))
    if base["strategy_variant"] == "morning_double_strangle":
        base["double_strangle_call_long_strikes_otm"] = max(1, _safe_int(base.get("double_strangle_call_long_strikes_otm"), 2))
        base["double_strangle_call_short_strikes_otm"] = max(0, _safe_int(base.get("double_strangle_call_short_strikes_otm"), 1))
        base["double_strangle_put_long_strikes_otm"] = max(1, _safe_int(base.get("double_strangle_put_long_strikes_otm"), 2))
        base["double_strangle_put_short_strikes_otm"] = max(0, _safe_int(base.get("double_strangle_put_short_strikes_otm"), 1))
        if base["double_strangle_call_long_strikes_otm"] <= base["double_strangle_call_short_strikes_otm"]:
            base["double_strangle_call_long_strikes_otm"] = base["double_strangle_call_short_strikes_otm"] + 1
        if base["double_strangle_put_long_strikes_otm"] <= base["double_strangle_put_short_strikes_otm"]:
            base["double_strangle_put_long_strikes_otm"] = base["double_strangle_put_short_strikes_otm"] + 1
    return base


def _swing_strategy_base_from_live_config(live_config: dict[str, Any]) -> dict[str, Any]:
    sc = live_config.get("strategy") if isinstance(live_config.get("strategy"), dict) else {}
    risk = live_config.get("risk") if isinstance(live_config.get("risk"), dict) else {}
    return {
        "strategy_variant": normalize_swing_strategy_variant(sc.get("strategy_variant")),
        "mode": str(sc.get("mode") or "long_call"),
        "trend_fast_ma": _safe_int(sc.get("trend_fast_ma"), 20),
        "trend_slow_ma": _safe_int(sc.get("trend_slow_ma"), 50),
        "long_ma": _safe_int(sc.get("long_ma"), 200),
        "min_trend_score": _safe_int(sc.get("min_trend_score"), 3),
        "min_price_above_slow_ma_pct": _safe_float(sc.get("min_price_above_slow_ma_pct"), 0.0),
        "max_price_above_fast_ma_pct": _safe_float(sc.get("max_price_above_fast_ma_pct"), 0.12),
        "min_dte": _safe_int(sc.get("min_dte"), 45),
        "target_dte": _safe_int(sc.get("target_dte"), 90),
        "max_dte": _safe_int(sc.get("max_dte"), 180),
        "target_delta_min": _safe_float(sc.get("target_delta_min"), 0.35),
        "target_delta_max": _safe_float(sc.get("target_delta_max"), 0.7),
        "fallback_otm_pct": _safe_float(sc.get("fallback_otm_pct"), 0.03),
        "spread_width_pct": _safe_float(sc.get("spread_width_pct"), 0.05),
        "max_spread_debit": _safe_float(sc.get("max_spread_debit"), 600.0),
        "max_spread_debit_to_width_pct": _safe_float(sc.get("max_spread_debit_to_width_pct"), 0.45),
        "spread_min_hold_days_before_stop": _safe_int(sc.get("spread_min_hold_days_before_stop"), 5),
        "min_open_interest": _safe_int(sc.get("min_open_interest"), 50),
        "min_option_volume": _safe_int(sc.get("min_option_volume"), 1),
        "max_bid_ask_spread_pct": _safe_float(sc.get("max_bid_ask_spread_pct"), 0.18),
        "take_profit_pct": _safe_float(sc.get("take_profit_pct"), 0.8),
        "stop_loss_pct": _safe_float(sc.get("stop_loss_pct"), 0.45),
        "dte_exit_days": _safe_int(sc.get("dte_exit_days"), 21),
        "trend_exit_below_ma": _safe_int(sc.get("trend_exit_below_ma"), 50),
        "trend_exit_confirm_bars": _safe_int(sc.get("trend_exit_confirm_bars"), 2),
        "max_contracts_per_order": _safe_int(risk.get("max_contracts_per_order"), 1),
        "max_open_contracts": _safe_int(risk.get("max_open_contracts"), 10),
        "max_premium_per_order": _safe_float(risk.get("max_premium_per_order"), 800.0),
        "max_premium_per_symbol": _safe_float(risk.get("max_premium_per_symbol"), 1500.0),
        "max_total_option_premium": _safe_float(risk.get("max_total_option_premium"), 4000.0),
        "max_new_premium_per_day": _safe_float(risk.get("max_new_premium_per_day"), 1500.0),
    }


def _normalize_symbol(symbol: Any) -> str:
    s = str(symbol or "").strip().upper()
    if not s:
        return ""
    return s if "." in s else f"{s}.US"


def _normalize_stock_pool(live_config: dict[str, Any]) -> list[str]:
    values: list[str] = []
    pool = live_config.get("stock_pool")
    if isinstance(pool, list):
        values.extend(str(x) for x in pool)
    elif isinstance(pool, str):
        values.extend(pool.replace(";", ",").replace("\n", ",").split(","))
    primary = _normalize_symbol(live_config.get("symbol") or "QQQ.US")
    if primary:
        values.insert(0, primary)
    out: list[str] = []
    seen: set[str] = set()
    for item in values:
        sym = _normalize_symbol(item)
        if sym and sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out or ["QQQ.US"]


def generate_stock_options_swing_candidates(
    data_quality: dict[str, Any],
    *,
    max_candidates: int = 3,
    research_dimension: str = "risk_controls",
    candidate_generator: str = "deterministic",
    strategy_variant: str = "swing_trend_call",
) -> list[dict[str, Any]]:
    live_config = data_quality.get("current_config") if isinstance(data_quality.get("current_config"), dict) else {}
    base = _swing_strategy_base_from_live_config(live_config)
    variant = normalize_swing_strategy_variant(strategy_variant, str(base.get("strategy_variant") or "swing_trend_call"))
    dimension = normalize_research_dimension(research_dimension)
    generator = normalize_candidate_generator(candidate_generator)
    candidates: list[dict[str, Any]] = []

    def _candidate(cid: str, title: str, strategy_patch: dict[str, Any], risk_patch: dict[str, Any], reasoning: list[str]) -> None:
        strategy_patch = {"strategy_variant": variant, **strategy_patch}
        patch = {"strategy": strategy_patch, "risk": risk_patch}
        candidates.append(
            {
                "candidate_id": cid,
                "title": title,
                "generator": generator,
                "generator_mode": "stock_options_swing_research_mvp",
                "agent_action": "normal_size" if "guard" not in cid else "reduce_size",
                "confidence": 0.55 if generator == "tradingagents" else 0.5,
                "reasoning": reasoning,
                "strategy_config": patch,
                "strategy_config_patch": patch,
                "research_dimension": dimension,
                "swing_strategy_variant": variant,
                "safety_note": "股票期权中长线 Lab 会做股票日线 + 理论期权路径的粗略验证；这不是真实期权历史成交回测，也不会写配置或下单。",
            }
        )

    base_risk = {
        "max_contracts_per_order": max(1, base["max_contracts_per_order"]),
        "max_open_contracts": max(3, base["max_open_contracts"]),
        "max_premium_per_order": max(300.0, base["max_premium_per_order"]),
        "max_premium_per_symbol": max(500.0, base["max_premium_per_symbol"]),
        "max_total_option_premium": max(1000.0, base["max_total_option_premium"]),
        "max_new_premium_per_day": max(500.0, base["max_new_premium_per_day"]),
    }
    if variant == "swing_trend_call":
        _candidate(
            "swing_trend_call_baseline",
            "趋势买入 Call 基线",
            {
                "mode": "long_call",
                "trend_fast_ma": base["trend_fast_ma"],
                "trend_slow_ma": base["trend_slow_ma"],
                "long_ma": base["long_ma"],
                "min_trend_score": max(3, base["min_trend_score"]),
                "min_dte": max(30, base["min_dte"]),
                "target_dte": max(60, base["target_dte"]),
                "max_dte": max(base["max_dte"], 120),
                "fallback_otm_pct": min(max(base["fallback_otm_pct"], 0.0), 0.08),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.5), 1.2),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.3), 0.6),
                "dte_exit_days": max(14, base["dte_exit_days"]),
                "trend_exit_below_ma": base["trend_exit_below_ma"],
                "trend_exit_confirm_bars": max(1, base["trend_exit_confirm_bars"]),
            },
            base_risk,
            ["趋势 Call：顺着 MA20/50/200 和动量买入 45-180 DTE Call，核心验证趋势分、DTE、止盈止损和预算。"],
        )
    elif variant == "swing_pullback_call":
        _candidate(
            "swing_pullback_call_baseline",
            "回调买入 Call 基线",
            {
                "mode": "long_call",
                "trend_fast_ma": 20,
                "trend_slow_ma": 50,
                "long_ma": 200,
                "min_trend_score": max(3, base["min_trend_score"]),
                "max_price_above_fast_ma_pct": min(max(base.get("max_price_above_fast_ma_pct", 0.06), 0.025), 0.07),
                "min_dte": 45,
                "target_dte": min(max(base["target_dte"], 75), 120),
                "max_dte": max(base["max_dte"], 150),
                "fallback_otm_pct": min(max(base["fallback_otm_pct"], 0.01), 0.04),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.65), 1.1),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.35), 0.5),
                "dte_exit_days": max(24, base["dte_exit_days"]),
                "trend_exit_below_ma": 50,
                "trend_exit_confirm_bars": 2,
            },
            {**base_risk, "max_contracts_per_order": 1},
            ["回调 Call：只在大趋势仍向上且价格不过度远离 MA20 时入场，减少追高。"],
        )
    elif variant == "swing_breakout_call":
        _candidate(
            "swing_breakout_call_baseline",
            "突破买入 Call 基线",
            {
                "mode": "long_call",
                "trend_fast_ma": 10,
                "trend_slow_ma": 30,
                "long_ma": 150,
                "min_trend_score": max(4, base["min_trend_score"]),
                "max_price_above_fast_ma_pct": min(max(base.get("max_price_above_fast_ma_pct", 0.10), 0.06), 0.14),
                "min_dte": 45,
                "target_dte": min(max(base["target_dte"], 60), 100),
                "max_dte": max(base["max_dte"], 120),
                "fallback_otm_pct": min(max(base["fallback_otm_pct"], 0.02), 0.05),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.8), 1.4),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.30), 0.42),
                "dte_exit_days": max(18, base["dte_exit_days"]),
                "trend_exit_below_ma": 30,
                "trend_exit_confirm_bars": 1,
            },
            {**base_risk, "max_contracts_per_order": 1, "max_premium_per_order": min(base_risk["max_premium_per_order"], 700.0)},
            ["突破 Call：提高趋势分并收紧止损，适合强趋势突破，但不放宽单笔预算。"],
        )
    else:
        _candidate(
            "swing_event_filtered_call_baseline",
            "事件过滤趋势 Call 基线",
            {
                "mode": "long_call",
                "trend_fast_ma": 20,
                "trend_slow_ma": 50,
                "long_ma": 200,
                "min_trend_score": max(4, base["min_trend_score"]),
                "min_dte": 60,
                "target_dte": min(max(base["target_dte"], 90), 150),
                "max_dte": max(base["max_dte"], 180),
                "fallback_otm_pct": min(max(base["fallback_otm_pct"], 0.01), 0.04),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.7), 1.2),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.32), 0.45),
                "dte_exit_days": max(30, base["dte_exit_days"]),
                "earnings_blackout_days": max(10, _safe_int(base.get("earnings_blackout_days"), 7)),
                "trend_exit_below_ma": 50,
                "trend_exit_confirm_bars": 2,
            },
            {**base_risk, "max_contracts_per_order": 1, "max_total_option_premium": min(base_risk["max_total_option_premium"], 3000.0)},
            ["事件过滤 Call：更长 DTE 和更严格趋势门槛，配合事件黑名单/财报窗口降低跳空风险。"],
        )
    if dimension in {"risk_controls", "combined", "leg_gap"}:
        _candidate(
            f"{variant}_debit_spread_budget",
            "Call Debit Spread 控权利金",
            {
                "mode": "call_debit_spread",
                "trend_fast_ma": base["trend_fast_ma"],
                "trend_slow_ma": base["trend_slow_ma"],
                "long_ma": base["long_ma"],
                "min_trend_score": max(3, base["min_trend_score"]),
                "min_dte": max(45, base["min_dte"]),
                "target_dte": min(max(base["target_dte"], 75), 120),
                "max_dte": max(base["max_dte"], 150),
                "fallback_otm_pct": min(max(base["fallback_otm_pct"], 0.02), 0.06),
                "spread_width_pct": min(max(base["spread_width_pct"], 0.03), 0.08),
                "max_spread_debit": min(max(base["max_spread_debit"], 300.0), 700.0),
                "max_spread_debit_to_width_pct": min(max(base["max_spread_debit_to_width_pct"], 0.35), 0.45),
                "spread_min_hold_days_before_stop": max(3, min(base["spread_min_hold_days_before_stop"], 8)),
                "sim_spread_slippage_pct": 0.006,
                "max_bid_ask_spread_pct": min(base["max_bid_ask_spread_pct"], 0.16),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.45), 0.9),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.28), 0.45),
                "dte_exit_days": max(21, base["dte_exit_days"]),
                "trend_exit_below_ma": 50,
                "trend_exit_confirm_bars": max(1, base["trend_exit_confirm_bars"]),
            },
            {
                **base_risk,
                "max_contracts_per_order": 1,
                "max_premium_per_order": min(max(base["max_premium_per_order"], 300.0), 700.0),
                "max_new_premium_per_day": min(max(base["max_new_premium_per_day"], 500.0), 1500.0),
            },
            [
                "用 Call Debit Spread 限定单笔最大亏损和权利金占用；当前实盘 worker 只允许研究/预览，暂不开放价差结构自动提交。",
                "适合高价股或 Long Call 权利金经常超预算的股票池，但上方卖腿会限制极端上涨收益。",
            ],
        )
    if dimension in {"risk_controls", "combined"}:
        _candidate(
            f"{variant}_drawdown_guard",
            "回撤保护型",
            {
                "mode": "long_call",
                "min_trend_score": max(4, base["min_trend_score"]),
                "target_dte": min(max(base["target_dte"], 75), 120),
                "max_bid_ask_spread_pct": min(base["max_bid_ask_spread_pct"], 0.15),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.65), 0.95),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.3), 0.4),
                "dte_exit_days": max(28, base["dte_exit_days"]),
                "trend_exit_below_ma": 50,
                "trend_exit_confirm_bars": 2,
            },
            {
                "max_contracts_per_order": 1,
                "max_open_contracts": min(max(base["max_open_contracts"], 3), 8),
                "max_premium_per_order": min(max(base["max_premium_per_order"], 300.0), 700.0),
                "max_premium_per_symbol": min(max(base["max_premium_per_symbol"], 500.0), 1200.0),
                "max_total_option_premium": min(max(base["max_total_option_premium"], 1000.0), 3000.0),
            },
            ["提高趋势分门槛，提前 DTE 退出，收紧止损和预算，目标是降低单笔与组合回撤。"],
        )
    if dimension in {"time_window", "combined", "leg_gap"}:
        _candidate(
            f"{variant}_longer_dte",
            "更长 DTE 持有",
            {
                "mode": "long_call",
                "trend_fast_ma": 20,
                "trend_slow_ma": 50,
                "long_ma": 200,
                "min_trend_score": max(3, base["min_trend_score"]),
                "min_dte": 60,
                "target_dte": 120,
                "max_dte": 210,
                "fallback_otm_pct": min(max(base["fallback_otm_pct"], 0.02), 0.06),
                "take_profit_pct": min(max(base["take_profit_pct"], 0.8), 1.5),
                "stop_loss_pct": min(max(base["stop_loss_pct"], 0.4), 0.55),
                "dte_exit_days": 35,
                "trend_exit_below_ma": 50,
                "trend_exit_confirm_bars": 3,
            },
            {
                "max_contracts_per_order": 1,
                "max_open_contracts": min(max(base["max_open_contracts"], 4), 10),
                "max_premium_per_order": min(max(base["max_premium_per_order"], 500.0), 1000.0),
                "max_premium_per_symbol": min(max(base["max_premium_per_symbol"], 800.0), 1800.0),
                "max_total_option_premium": min(max(base["max_total_option_premium"], 1500.0), 5000.0),
            },
            ["拉长目标 DTE，给趋势更多时间，但使用 3 根确认的 MA50 破坏作为退出过滤。"],
        )
    return candidates[: max(1, min(10, int(max_candidates)))]


def _volume_action(
    volume_ratio: float | None,
    abs_change_pct: float | None,
    data_quality_ok: bool,
    strategy_variant: str = "morning_strangle",
) -> tuple[str, float, list[str]]:
    reasons: list[str] = []
    action = "normal_size"
    confidence = 0.62
    if not data_quality_ok:
        action = "skip"
        confidence = 0.35
        reasons.append("数据质量存在 error，候选只用于研究，不建议写入实盘。")
    if volume_ratio is not None:
        if volume_ratio < 0.7:
            action = "reduce_size" if action != "skip" else action
            confidence -= 0.08
            reasons.append(f"今日量能相对偏低（约 {volume_ratio:.2f}×），建议降低尺寸或等待确认。")
        elif volume_ratio >= 1.2:
            confidence += 0.08
            reasons.append(f"今日量能充足（约 {volume_ratio:.2f}×），参数可用性相对更高。")
    if abs_change_pct is not None:
        if strategy_variant in {"morning_strangle", "morning_strangle_pro", "morning_double_strangle"} and abs_change_pct > 0.85:
            action = "skip" if action != "normal_size" else "reduce_size"
            confidence -= 0.12
            reasons.append(f"相对前收波动约 {abs_change_pct:.2f}%，不完全符合早盘宽跨的窄幅假设。")
        elif strategy_variant in {"morning_strangle", "morning_strangle_pro", "morning_double_strangle"} and abs_change_pct <= 0.35:
            confidence += 0.08
            reasons.append(f"相对前收波动约 {abs_change_pct:.2f}%，更接近早盘宽跨假设。")
        elif strategy_variant == "morning_directional" and abs_change_pct >= 0.85:
            confidence += 0.08
            reasons.append(f"相对前收波动约 {abs_change_pct:.2f}%，更接近早盘方向单假设。")
        elif strategy_variant == "morning_directional" and abs_change_pct < 0.45:
            action = "reduce_size" if action != "skip" else action
            confidence -= 0.08
            reasons.append(f"相对前收波动约 {abs_change_pct:.2f}%，方向性偏弱，建议降低尺寸或跳过。")
    return action, round(max(0.1, min(0.95, confidence)), 2), reasons


def generate_candidate_parameters(
    data_quality: dict[str, Any],
    max_candidates: int = 3,
    strategy_variant: str = "morning_strangle",
    candidate_generator: str = "deterministic",
    research_dimension: str = "risk_controls",
    multi_strategy_variants: Any = None,
) -> list[dict[str, Any]]:
    live_config = data_quality.get("current_config") if isinstance(data_quality.get("current_config"), dict) else {}
    variant = normalize_lab_strategy_variant(strategy_variant)
    generator = normalize_candidate_generator(candidate_generator)
    dimension = normalize_research_dimension(research_dimension)
    base = _strategy_base_from_live_config(live_config, variant)
    multi_variants = normalize_multi_strategy_variants(multi_strategy_variants or base.get("multi_strategy_variants"))
    recommendation = data_quality.get("strategy_recommendation") if isinstance(data_quality.get("strategy_recommendation"), dict) else {}
    features = recommendation.get("features") if isinstance(recommendation.get("features"), dict) else {}
    volume_ratio = features.get("volume_ratio_today_vs_recent_days")
    volume_ratio_f = _safe_float(volume_ratio, float("nan"))
    if not math.isfinite(volume_ratio_f):
        volume_ratio_f = None
    change_pct = features.get("change_pct_from_prev_close")
    change_pct_f = _safe_float(change_pct, float("nan"))
    abs_change_pct = abs(change_pct_f) if math.isfinite(change_pct_f) else None
    dq_ok = bool(data_quality.get("ok"))
    action, confidence, action_reasons = _volume_action(volume_ratio_f, abs_change_pct, dq_ok, variant)
    generator_reasons: list[str] = []
    generator_mode = "deterministic_mvp"
    if generator == "tradingagents":
        generator_mode = "tradingagents_adapter"
        generator_reasons.append(
            "TradingAgents 候选入口已启用：当前版本把数据质量、策略推荐快照和行情特征转成候选参数，仍必须经过确定性回测和人工审批。"
        )

    current_start = _hhmm_minutes(base.get("strangle_entry_start_hhmm_et"), "09:35")
    current_end = _hhmm_minutes(base.get("strangle_entry_end_hhmm_et"), "10:00")
    current_force = _hhmm_minutes(base.get("strangle_force_close_hhmm_et"), "12:00")
    base_range = max(0.001, _safe_float(base.get("strangle_range_pct"), 0.003))
    base_tp = max(0.05, _safe_float(base.get("strangle_take_profit_return"), 0.5))
    base_stop = max(0.0, _safe_float(base.get("strangle_stop_loss_return"), 0.0))
    base_stop_cooldown = max(0, _safe_int(base.get("strangle_stop_loss_cooldown_minutes"), 0))
    base_leg_sl = max(0.0, _safe_float(base.get("strangle_leg_stop_loss_pct"), 0.0))
    base_directional_tp = max(0.05, _safe_float(base.get("directional_take_profit_return"), 1.0))
    base_directional_sl = max(0.0, _safe_float(base.get("directional_stop_loss_pct"), 0.0))
    base_short_tp = _safe_float(base.get("strangle_short_leg_take_profit_pct"), 0.0) or 0.30
    base_long_tp = _safe_float(base.get("strangle_long_leg_take_profit_pct"), 0.0) or max(0.80, base_short_tp)
    base_pro_near_steps = max(0, _safe_int(base.get("strangle_pro_near_leg_otm_steps"), 1))
    base_pro_far_steps = max(0, _safe_int(base.get("strangle_pro_far_leg_otm_steps"), 7))
    if base_pro_far_steps <= base_pro_near_steps:
        base_pro_far_steps = min(12, base_pro_near_steps + 1)
    base_pro_opening_minutes = max(1, _safe_int(base.get("strangle_pro_opening_range_minutes"), 5))
    base_pro_max_range = max(0.0, _safe_float(base.get("strangle_pro_max_opening_range_pct"), 0.012))
    base_pro_min_range = max(0.0, _safe_float(base.get("strangle_pro_min_opening_range_pct"), 0.0))
    base_pro_breakout_buffer = max(0.0, _safe_float(base.get("strangle_pro_breakout_buffer_pct"), 0.0002))
    base_pro_confidence = min(1.0, max(0.0, _safe_float(base.get("strangle_pro_direction_confidence_threshold"), 0.60)))
    base_pro_volume_ratio = max(0.0, _safe_float(base.get("strangle_pro_volume_ratio_min"), 1.0))
    base_pro_vwap_dev = max(0.0, _safe_float(base.get("strangle_pro_vwap_max_deviation_pct"), 0.006))
    base_pro_dynamic_bias = bool(base.get("strangle_pro_dynamic_bias_enabled", True))
    base_pro_dynamic_bias_minutes = max(0, _safe_int(base.get("strangle_pro_dynamic_bias_min_minutes"), 8))
    base_pro_dynamic_bias_break = max(0.0, _safe_float(base.get("strangle_pro_dynamic_bias_break_pct"), 0.001))
    base_pro_dynamic_bias_volume = max(0.0, _safe_float(base.get("strangle_pro_dynamic_bias_volume_ratio_min"), 1.2))
    base_pro_dynamic_bias_vwap = bool(base.get("strangle_pro_dynamic_bias_vwap_confirm", True))
    base_pro_underlying_field = str(base.get("strangle_pro_underlying_field") or "close").strip().lower()
    if base_pro_underlying_field not in {"open", "high", "low", "close"}:
        base_pro_underlying_field = "close"
    base_call_steps = max(0, _safe_int(base.get("call_strikes_otm"), 0))
    base_put_steps = max(0, _safe_int(base.get("put_strikes_otm"), 0))
    near_call_steps = max(0, base_call_steps - 1)
    near_put_steps = max(0, base_put_steps - 1)
    wide_call_steps = min(12, base_call_steps + 1)
    wide_put_steps = min(12, base_put_steps + 1)
    base_d_call_long_steps = max(1, _safe_int(base.get("double_strangle_call_long_strikes_otm"), 2))
    base_d_call_short_steps = max(0, _safe_int(base.get("double_strangle_call_short_strikes_otm"), 1))
    base_d_put_long_steps = max(1, _safe_int(base.get("double_strangle_put_long_strikes_otm"), 2))
    base_d_put_short_steps = max(0, _safe_int(base.get("double_strangle_put_short_strikes_otm"), 1))
    if base_d_call_long_steps <= base_d_call_short_steps:
        base_d_call_long_steps = base_d_call_short_steps + 1
    if base_d_put_long_steps <= base_d_put_short_steps:
        base_d_put_long_steps = base_d_put_short_steps + 1
    base_d_call_long_tp = _safe_float(base.get("double_strangle_call_long_leg_take_profit_pct"), 1.0)
    base_d_call_short_tp = _safe_float(base.get("double_strangle_call_short_leg_take_profit_pct"), 0.35)
    base_d_put_long_tp = _safe_float(base.get("double_strangle_put_long_leg_take_profit_pct"), 1.0)
    base_d_put_short_tp = _safe_float(base.get("double_strangle_put_short_leg_take_profit_pct"), 0.35)
    base_d_leg_sl = max(0.0, _safe_float(base.get("double_strangle_single_leg_stop_loss_pct"), 0.35))
    base_d_combo_tp = max(0.05, _safe_float(base.get("double_strangle_combo_take_profit_pct"), 0.60))
    base_d_combo_sl = max(0.0, _safe_float(base.get("double_strangle_combo_stop_loss_pct"), 0.30))
    near_d_call_short_steps = max(0, base_d_call_short_steps - 1)
    near_d_call_long_steps = max(near_d_call_short_steps + 1, base_d_call_long_steps - 1)
    near_d_put_short_steps = max(0, base_d_put_short_steps - 1)
    near_d_put_long_steps = max(near_d_put_short_steps + 1, base_d_put_long_steps - 1)
    wide_d_call_short_steps = min(11, base_d_call_short_steps + 1)
    wide_d_call_long_steps = min(12, max(wide_d_call_short_steps + 1, base_d_call_long_steps + 1))
    wide_d_put_short_steps = min(11, base_d_put_short_steps + 1)
    wide_d_put_long_steps = min(12, max(wide_d_put_short_steps + 1, base_d_put_long_steps + 1))
    base_reaction_width = max(0.0002, _safe_float(base.get("reaction_zone_half_width_pct"), 0.0008))
    base_volume_spike = max(1.0, _safe_float(base.get("volume_spike_multiplier"), 2.0))
    base_breakout_hold = max(1, _safe_int(base.get("breakout_hold_bars"), 2))
    base_reversal_pullback = max(0.0002, _safe_float(base.get("reversal_pullback_pct"), 0.0015))
    base_reaction_tp = max(0.05, _safe_float(base.get("take_profit_pct"), 0.40))
    base_reaction_sl = max(0.05, _safe_float(base.get("stop_loss_pct"), 0.35))
    base_reaction_hold = max(5, _safe_int(base.get("max_hold_minutes"), 60))
    base_no_trade_first = max(0, _safe_int(base.get("no_trade_first_minutes"), 2))
    base_restricted_opening = max(0, _safe_int(base.get("restricted_opening_minutes"), 5))
    base_no_new_after_enabled = bool(base.get("no_new_trades_after_enabled", False))
    base_no_new_after_hour = min(23, max(0, _safe_int(base.get("no_new_trades_after_hour_et"), 12)))
    base_no_new_after_minute = min(59, max(0, _safe_int(base.get("no_new_trades_after_minute_et"), 0)))
    base_reaction_start = _hhmm_minutes(base.get("reaction_zone_entry_start_hhmm_et"), "09:35")
    base_reaction_end = _hhmm_minutes(base.get("reaction_zone_entry_end_hhmm_et"), "15:30")
    base_reaction_force = _hhmm_minutes(base.get("reaction_zone_force_close_hhmm_et"), "15:45")
    base_rz_pro_chase = max(0.0, _safe_float(base.get("reaction_zone_pro_max_chase_pct"), 0.0015))
    base_rz_pro_vwap = max(0.0, _safe_float(base.get("reaction_zone_pro_max_vwap_deviation_pct"), 0.004))
    base_rz_pro_wick = min(1.0, max(0.0, _safe_float(base.get("reaction_zone_pro_wick_ratio_max"), 0.45)))
    base_rz_pro_overheat_bars = max(1, _safe_int(base.get("reaction_zone_pro_overheat_lookback_bars"), 4))
    base_rz_pro_overheat = max(0.0, _safe_float(base.get("reaction_zone_pro_overheat_move_pct"), 0.003))
    base_rz_pro_pullback = bool(base.get("reaction_zone_pro_require_pullback_confirm", False))
    base_rz_pro_pullback_tol = max(0.0, _safe_float(base.get("reaction_zone_pro_pullback_tolerance_pct"), 0.0008))
    base_rz_pro_dynamic_bias = bool(base.get("reaction_zone_pro_dynamic_bias_enabled", True))
    base_rz_pro_dynamic_bias_minutes = max(0, _safe_int(base.get("reaction_zone_pro_dynamic_bias_min_minutes"), 8))
    base_rz_pro_dynamic_bias_break = max(0.0, _safe_float(base.get("reaction_zone_pro_dynamic_bias_break_pct"), 0.001))
    base_rz_pro_dynamic_bias_volume = max(0.0, _safe_float(base.get("reaction_zone_pro_dynamic_bias_volume_ratio_min"), 1.2))
    base_rz_pro_dynamic_bias_vwap = bool(base.get("reaction_zone_pro_dynamic_bias_vwap_confirm", True))
    base_rz_pro_require_vwap_direction = bool(base.get("reaction_zone_pro_require_vwap_direction", True))
    base_rz_pro_vwap_direction_tol = max(0.0, _safe_float(base.get("reaction_zone_pro_vwap_direction_tolerance_pct"), 0.0005))
    base_rz_pro_neutralize_repaired_bias = bool(base.get("reaction_zone_pro_neutralize_repaired_opening_bias", True))
    base_gamma_start = _hhmm_minutes(base.get("gamma_entry_start_hhmm_et"), "09:30")
    base_gamma_end = _hhmm_minutes(base.get("gamma_entry_end_hhmm_et"), "10:00")
    base_gamma_force = _hhmm_minutes(base.get("gamma_force_close_hhmm_et"), "14:00")
    base_gamma_hold = max(3, _safe_int(base.get("gamma_max_hold_minutes"), 15))
    base_gamma_sl = max(0.05, _safe_float(base.get("gamma_hard_stop_loss_pct"), 0.30))
    base_gamma_tp_min = max(0.05, _safe_float(base.get("gamma_take_profit_min_return"), 0.50))
    base_gamma_tp_max = max(base_gamma_tp_min, _safe_float(base.get("gamma_take_profit_max_return"), 1.00))
    base_gamma_call_steps = max(0, _safe_int(base.get("gamma_call_otm_steps"), base_call_steps or 1))
    base_gamma_put_steps = max(0, _safe_int(base.get("gamma_put_otm_steps"), base_put_steps or 1))
    base_gamma_vix_min = max(0.0, _safe_float(base.get("gamma_vix_rising_min_pct"), 0.30))
    base_gamma_vwap_dev = max(0.0005, _safe_float(base.get("gamma_vwap_deviation_pct"), 0.003))
    base_gamma_leader_move = max(0.0, _safe_float(base.get("gamma_leader_min_move_pct"), 0.60))
    base_gamma_leader_lag = max(0.0, _safe_float(base.get("gamma_leader_lag_pct"), 0.10))
    base_gamma_leader_minutes = max(1, _safe_int(base.get("gamma_leader_lag_minutes"), 2))
    base_gamma_pro_start = _hhmm_minutes(base.get("gamma_pro_entry_start_hhmm_et"), "10:00")
    base_gamma_pro_end = _hhmm_minutes(base.get("gamma_pro_entry_end_hhmm_et"), "15:30")
    base_gamma_pro_force = _hhmm_minutes(base.get("gamma_pro_force_close_hhmm_et"), "15:45")
    base_gamma_pro_hold = max(5, _safe_int(base.get("gamma_pro_max_hold_minutes"), 45))
    base_gamma_pro_sl = max(0.05, _safe_float(base.get("gamma_pro_hard_stop_loss_pct"), 0.30))
    base_gamma_pro_tp = max(0.05, _safe_float(base.get("gamma_pro_take_profit_return"), 0.60))
    base_gamma_pro_call_steps = max(0, _safe_int(base.get("gamma_pro_call_otm_steps"), base_call_steps or 1))
    base_gamma_pro_put_steps = max(0, _safe_int(base.get("gamma_pro_put_otm_steps"), base_put_steps or 1))
    base_gamma_pro_vwap_pullback = max(0.0005, _safe_float(base.get("gamma_pro_vwap_pullback_pct"), 0.0015))
    base_orb_start = _hhmm_minutes(base.get("orb_retest_entry_start_hhmm_et"), "09:36")
    base_orb_end = _hhmm_minutes(base.get("orb_retest_entry_end_hhmm_et"), "10:15")
    base_orb_force = _hhmm_minutes(base.get("orb_retest_force_close_hhmm_et"), "15:45")
    base_orb_range = max(1, _safe_int(base.get("orb_retest_opening_range_minutes"), 5))
    base_orb_buffer = max(0.0, _safe_float(base.get("orb_retest_breakout_buffer_pct"), 0.0002))
    base_orb_retest = max(0.0, _safe_float(base.get("orb_retest_retest_tolerance_pct"), 0.0008))
    base_orb_confirm = max(1, _safe_int(base.get("orb_retest_breakout_confirm_bars"), 2))
    base_orb_volume = max(0.0, _safe_float(base.get("orb_retest_volume_ratio_min"), 1.2))
    base_orb_vwap = max(0.0, _safe_float(base.get("orb_retest_vwap_tolerance_pct"), 0.0003))
    base_orb_chase = max(0.0, _safe_float(base.get("orb_retest_max_chase_pct"), 0.0015))
    base_orb_overheat_bars = max(1, _safe_int(base.get("orb_retest_overheat_lookback_bars"), 3))
    base_orb_overheat = max(0.0, _safe_float(base.get("orb_retest_overheat_move_pct"), 0.003))
    base_orb_call_steps = max(0, _safe_int(base.get("orb_retest_call_otm_steps"), base_call_steps))
    base_orb_put_steps = max(0, _safe_int(base.get("orb_retest_put_otm_steps"), base_put_steps))
    base_orb_hold = max(1, _safe_int(base.get("orb_retest_max_hold_minutes"), 20))
    base_orb_sl = max(0.0, _safe_float(base.get("orb_retest_hard_stop_loss_pct"), 0.35))
    base_orb_tp = max(0.0, _safe_float(base.get("orb_retest_take_profit_return"), 0.60))

    def _double_gap_patch(gap: int) -> dict[str, Any]:
        g = max(1, min(8, int(gap)))
        cs = max(0, min(10, base_d_call_short_steps))
        ps = max(0, min(10, base_d_put_short_steps))
        return {
            "strategy_variant": "morning_double_strangle",
            "max_trades_per_day": 1,
            "double_strangle_call_long_strikes_otm": min(12, cs + g),
            "double_strangle_call_short_strikes_otm": cs,
            "double_strangle_put_long_strikes_otm": min(12, ps + g),
            "double_strangle_put_short_strikes_otm": ps,
            "double_strangle_call_long_leg_take_profit_pct": base_d_call_long_tp,
            "double_strangle_call_short_leg_take_profit_pct": base_d_call_short_tp,
            "double_strangle_put_long_leg_take_profit_pct": base_d_put_long_tp,
            "double_strangle_put_short_leg_take_profit_pct": base_d_put_short_tp,
            "double_strangle_single_leg_stop_loss_pct": base_d_leg_sl,
            "double_strangle_combo_take_profit_pct": base_d_combo_tp,
            "double_strangle_combo_stop_loss_pct": base_d_combo_sl,
        }

    candidates: list[dict[str, Any]] = []

    def _candidate(
        candidate_id: str,
        title: str,
        patch: dict[str, Any],
        reasons: list[str],
        local_action: str | None = None,
        local_confidence: float | None = None,
    ) -> None:
        merged = dict(base)
        merged.update(patch)
        merged = _known_strategy_config(merged)
        merged["strategy_variant"] = str(patch.get("strategy_variant") or variant)
        candidates.append(
            {
                "candidate_id": candidate_id,
                "title": title,
                "generator": generator,
                "generator_mode": generator_mode,
                "research_dimension": dimension,
                "agent_action": local_action or action,
                "confidence": round(float(local_confidence if local_confidence is not None else confidence), 2),
                "strategy_config_patch": patch,
                "strategy_config": merged,
                "research_controls": {
                    "max_bid_ask_spread_pct": 12,
                    "min_volume_ratio": 1.2,
                    "avoid_event_minutes": 30,
                    "human_approval_required": True,
                    "l3_confirmation_required_for_orders": True,
                },
                "reasoning": generator_reasons + reasons + action_reasons,
                "safety_note": "候选参数只进入回测验证与人工审批；不会直接下单，也不会绕过 worker 的硬风控。",
            }
        )

    early_window = {
        "strangle_entry_start_hhmm_et": _fmt_hhmm(max(current_start, _hhmm_minutes("09:35", "09:35"))),
        "strangle_entry_end_hhmm_et": _fmt_hhmm(min(max(current_end, _hhmm_minutes("10:15", "10:15")), _hhmm_minutes("10:45", "10:45"))),
        "strangle_force_close_hhmm_et": _fmt_hhmm(min(current_force, _hhmm_minutes("11:30", "11:30"))),
    }
    late_window = {
        "strangle_entry_start_hhmm_et": _fmt_hhmm(max(current_start, _hhmm_minutes("10:05", "10:05"))),
        "strangle_entry_end_hhmm_et": _fmt_hhmm(min(max(current_end, _hhmm_minutes("10:45", "10:45")), _hhmm_minutes("11:00", "11:00"))),
        "strangle_force_close_hhmm_et": _fmt_hhmm(min(current_force, _hhmm_minutes("11:30", "11:30"))),
    }
    gamma_early_window = {
        "gamma_entry_start_hhmm_et": _fmt_hhmm(max(base_gamma_start, _hhmm_minutes("09:30", "09:30"))),
        "gamma_entry_end_hhmm_et": _fmt_hhmm(min(max(base_gamma_end, _hhmm_minutes("09:50", "09:50")), _hhmm_minutes("10:15", "10:15"))),
        "gamma_force_close_hhmm_et": _fmt_hhmm(min(base_gamma_force, _hhmm_minutes("13:30", "13:30"))),
    }
    gamma_late_window = {
        "gamma_entry_start_hhmm_et": _fmt_hhmm(max(base_gamma_start, _hhmm_minutes("09:45", "09:45"))),
        "gamma_entry_end_hhmm_et": _fmt_hhmm(min(max(base_gamma_end, _hhmm_minutes("10:20", "10:20")), _hhmm_minutes("10:45", "10:45"))),
        "gamma_force_close_hhmm_et": _fmt_hhmm(min(base_gamma_force, _hhmm_minutes("14:00", "14:00"))),
    }
    gamma_pro_early_window = {
        "gamma_pro_entry_start_hhmm_et": _fmt_hhmm(max(base_gamma_pro_start, _hhmm_minutes("09:45", "09:45"))),
        "gamma_pro_entry_end_hhmm_et": _fmt_hhmm(min(max(base_gamma_pro_end, _hhmm_minutes("14:30", "14:30")), _hhmm_minutes("15:30", "15:30"))),
        "gamma_pro_force_close_hhmm_et": _fmt_hhmm(min(base_gamma_pro_force, _hhmm_minutes("15:30", "15:30"))),
    }
    gamma_pro_late_window = {
        "gamma_pro_entry_start_hhmm_et": _fmt_hhmm(max(base_gamma_pro_start, _hhmm_minutes("10:15", "10:15"))),
        "gamma_pro_entry_end_hhmm_et": _fmt_hhmm(min(max(base_gamma_pro_end, _hhmm_minutes("15:00", "15:00")), _hhmm_minutes("15:45", "15:45"))),
        "gamma_pro_force_close_hhmm_et": _fmt_hhmm(min(base_gamma_pro_force, _hhmm_minutes("15:45", "15:45"))),
    }
    orb_early_window = {
        "orb_retest_entry_start_hhmm_et": _fmt_hhmm(max(base_orb_start, _hhmm_minutes("09:36", "09:36"))),
        "orb_retest_entry_end_hhmm_et": _fmt_hhmm(min(max(base_orb_end, _hhmm_minutes("10:00", "10:00")), _hhmm_minutes("10:30", "10:30"))),
        "orb_retest_force_close_hhmm_et": _fmt_hhmm(min(base_orb_force, _hhmm_minutes("15:30", "15:30"))),
    }
    orb_late_window = {
        "orb_retest_entry_start_hhmm_et": _fmt_hhmm(max(base_orb_start, _hhmm_minutes("09:40", "09:40"))),
        "orb_retest_entry_end_hhmm_et": _fmt_hhmm(min(max(base_orb_end, _hhmm_minutes("10:15", "10:15")), _hhmm_minutes("10:45", "10:45"))),
        "orb_retest_force_close_hhmm_et": _fmt_hhmm(min(base_orb_force, _hhmm_minutes("15:45", "15:45"))),
    }
    reaction_window = {
        "reaction_zone_entry_start_hhmm_et": _fmt_hhmm(base_reaction_start),
        "reaction_zone_entry_end_hhmm_et": _fmt_hhmm(base_reaction_end),
        "reaction_zone_force_close_hhmm_et": _fmt_hhmm(base_reaction_force),
    }
    reaction_later_window = {
        "reaction_zone_entry_start_hhmm_et": _fmt_hhmm(max(base_reaction_start, _hhmm_minutes("09:45", "09:45"))),
        "reaction_zone_entry_end_hhmm_et": _fmt_hhmm(base_reaction_end),
        "reaction_zone_force_close_hhmm_et": _fmt_hhmm(base_reaction_force),
    }

    if variant == "multi_strategy":
        current_order = normalize_multi_strategy_variants(multi_variants)
        _candidate(
            "multi_strategy_current_order",
            "多策略优选 · 当前顺序",
            {
                "strategy_variant": "multi_strategy",
                "multi_strategy_variants": current_order,
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
            },
            [f"按当前候选顺序验证：{current_order}；谁先产生入场信号就由谁入场。"],
        )
        if dimension in {"time_window", "combined"}:
            early_first = normalize_multi_strategy_variants("morning_strangle_pro,morning_strangle,reaction_zone_pro,gamma_pro")
            _candidate(
                "multi_strategy_morning_first",
                "多策略优选 · 早盘优先",
                {
                    "strategy_variant": "multi_strategy",
                    "multi_strategy_variants": early_first,
                    "max_trades_per_day": 1,
                    **early_window,
                    **reaction_window,
                    **gamma_pro_early_window,
                },
                [f"优先让早盘类策略先判断，再交给反应区/Gamma：{early_first}。"],
                local_confidence=max(0.1, confidence - 0.02),
            )
        if dimension in {"risk_controls", "combined", "vwap_filter", "gamma_scenario"}:
            adaptive_first = normalize_multi_strategy_variants("gamma_pro,reaction_zone_pro,morning_strangle_pro")
            _candidate(
                "multi_strategy_gamma_reaction_first",
                "多策略优选 · Gamma/反应区优先",
                {
                    "strategy_variant": "multi_strategy",
                    "multi_strategy_variants": adaptive_first,
                    "max_trades_per_day": 1,
                    **reaction_later_window,
                    **gamma_pro_late_window,
                    "reaction_zone_pro_require_pullback_confirm": True,
                    "reaction_zone_pro_max_chase_pct": min(max(base_rz_pro_chase, 0.0008), 0.0018),
                    "reaction_zone_pro_max_vwap_deviation_pct": min(max(base_rz_pro_vwap, 0.002), 0.005),
                },
                [f"优先验证趋势/反应类信号，再让早盘宽跨兜底：{adaptive_first}。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
    elif variant == "reaction_zone_pro":
        pro_common = {
            "strategy_variant": "reaction_zone_pro",
            "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
            "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
            "no_trade_first_minutes": base_no_trade_first,
            "restricted_opening_minutes": base_restricted_opening,
            "no_new_trades_after_enabled": base_no_new_after_enabled,
            "no_new_trades_after_hour_et": base_no_new_after_hour,
            "no_new_trades_after_minute_et": base_no_new_after_minute,
            **reaction_window,
            "reaction_zone_half_width_pct": base_reaction_width,
            "volume_spike_multiplier": base_volume_spike,
            "breakout_hold_bars": max(base_breakout_hold, 2),
            "reversal_pullback_pct": base_reversal_pullback,
            "max_hold_minutes": min(max(base_reaction_hold, 25), 70),
            "take_profit_pct": base_reaction_tp,
            "stop_loss_pct": base_reaction_sl,
            "call_strikes_otm": base_call_steps,
            "put_strikes_otm": base_put_steps,
            "reaction_zone_pro_max_chase_pct": base_rz_pro_chase,
            "reaction_zone_pro_max_vwap_deviation_pct": base_rz_pro_vwap,
            "reaction_zone_pro_wick_ratio_max": base_rz_pro_wick,
            "reaction_zone_pro_overheat_lookback_bars": base_rz_pro_overheat_bars,
            "reaction_zone_pro_overheat_move_pct": base_rz_pro_overheat,
            "reaction_zone_pro_require_pullback_confirm": base_rz_pro_pullback,
            "reaction_zone_pro_pullback_tolerance_pct": base_rz_pro_pullback_tol,
            "reaction_zone_pro_dynamic_bias_enabled": base_rz_pro_dynamic_bias,
            "reaction_zone_pro_dynamic_bias_min_minutes": base_rz_pro_dynamic_bias_minutes,
            "reaction_zone_pro_dynamic_bias_break_pct": base_rz_pro_dynamic_bias_break,
            "reaction_zone_pro_dynamic_bias_volume_ratio_min": base_rz_pro_dynamic_bias_volume,
            "reaction_zone_pro_dynamic_bias_vwap_confirm": base_rz_pro_dynamic_bias_vwap,
            "reaction_zone_pro_require_vwap_direction": base_rz_pro_require_vwap_direction,
            "reaction_zone_pro_vwap_direction_tolerance_pct": base_rz_pro_vwap_direction_tol,
            "reaction_zone_pro_neutralize_repaired_opening_bias": base_rz_pro_neutralize_repaired_bias,
        }
        _candidate(
            "reaction_zone_pro_baseline_guarded",
            "Reaction Zone Pro baseline",
            pro_common,
            ["Reaction Zone Pro baseline keeps current zone/TP/SL while validating anti-chase filters."],
        )
        if dimension in {"reaction_zone_width", "combined"}:
            _candidate(
                "reaction_zone_pro_dynamic_bias",
                "Reaction Zone Pro dynamic bias",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "reaction_zone_pro_dynamic_bias_enabled": True,
                    "reaction_zone_pro_dynamic_bias_min_minutes": min(max(base_rz_pro_dynamic_bias_minutes, 8), 15),
                    "reaction_zone_pro_dynamic_bias_break_pct": min(max(base_rz_pro_dynamic_bias_break, 0.0008), 0.0015),
                    "reaction_zone_pro_dynamic_bias_volume_ratio_min": min(max(base_rz_pro_dynamic_bias_volume, 1.1), 1.8),
                    "reaction_zone_pro_dynamic_bias_vwap_confirm": True,
                },
                ["Allows Reaction Zone Pro to flip intraday call/put bias after price breaks open/prev close with volume and VWAP confirmation."],
                local_confidence=max(0.1, confidence - 0.02),
            )
            _candidate(
                "reaction_zone_pro_tight_chase",
                "Reaction Zone Pro tight anti-chase",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width * 0.85, 0.0003), 0.0012),
                    "reaction_zone_pro_max_chase_pct": min(max(base_rz_pro_chase * 0.75, 0.0006), 0.0015),
                    "reaction_zone_pro_max_vwap_deviation_pct": min(max(base_rz_pro_vwap * 0.85, 0.0015), 0.004),
                    "take_profit_pct": min(max(base_reaction_tp * 0.85, 0.22), 0.50),
                },
                ["Tighter zone and anti-chase distance to reduce entries after fast extension."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.03),
            )
            _candidate(
                "reaction_zone_pro_wide_pullback",
                "Reaction Zone Pro pullback confirm",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width * 1.25, 0.0006), 0.0018),
                    "reaction_zone_pro_require_pullback_confirm": True,
                    "reaction_zone_pro_pullback_tolerance_pct": min(max(base_rz_pro_pullback_tol, 0.0005), 0.0012),
                    "reaction_zone_pro_max_chase_pct": min(max(base_rz_pro_chase, 0.0010), 0.0020),
                    "max_hold_minutes": min(max(base_reaction_hold, 35), 75),
                },
                ["Requires a small pullback near the reaction zone before allowing continuation entries."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "volume_confirmation":
            _candidate(
                "reaction_zone_pro_volume_strict",
                "Reaction Zone Pro volume strict",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "volume_spike_multiplier": min(max(base_volume_spike * 1.2, 1.8), 3.2),
                    "breakout_hold_bars": max(base_breakout_hold, 2),
                    "reaction_zone_pro_wick_ratio_max": min(max(base_rz_pro_wick, 0.25), 0.40),
                },
                ["Stricter volume and wick filters to reduce weak breakout continuation trades."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.03),
            )
            _candidate(
                "reaction_zone_pro_volume_balanced",
                "Reaction Zone Pro volume balanced",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "volume_spike_multiplier": min(max(base_volume_spike, 1.5), 2.4),
                    "reaction_zone_pro_max_chase_pct": min(max(base_rz_pro_chase, 0.0010), 0.0020),
                    "take_profit_pct": min(max(base_reaction_tp * 0.9, 0.25), 0.55),
                },
                ["Balanced volume gate with anti-chase filters kept active."],
            )
        elif dimension in {"time_window", "holding_time"}:
            _candidate(
                "reaction_zone_pro_later_gate",
                "Reaction Zone Pro later gate",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "no_trade_first_minutes": max(base_no_trade_first, 5),
                    "restricted_opening_minutes": max(base_restricted_opening, 8),
                    **reaction_later_window,
                    "max_hold_minutes": min(max(base_reaction_hold, 30), 60),
                },
                ["Adds a later opening gate so Pro entries wait for cleaner post-open structure."],
            )
            _candidate(
                "reaction_zone_pro_short_hold",
                "Reaction Zone Pro short hold",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "max_hold_minutes": min(max(12, int(base_reaction_hold * 0.55)), 35),
                    "take_profit_pct": min(max(base_reaction_tp * 0.75, 0.20), 0.42),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.22), 0.40),
                },
                ["Shorter hold and faster TP for reaction trades that should work quickly."],
            )
        else:
            _candidate(
                "reaction_zone_pro_wick_guarded",
                "Reaction Zone Pro wick guarded",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "reaction_zone_pro_wick_ratio_max": min(max(base_rz_pro_wick * 0.8, 0.25), 0.40),
                    "reaction_zone_pro_overheat_move_pct": min(max(base_rz_pro_overheat * 0.85, 0.0015), 0.0035),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.25), 0.45),
                },
                ["Filters long rejection wicks and short-term overheat before allowing entries."],
            )
            _candidate(
                "reaction_zone_pro_pullback_guarded",
                "Reaction Zone Pro pullback guarded",
                {
                    **pro_common,
                    "max_trades_per_day": 1,
                    "reaction_zone_pro_require_pullback_confirm": True,
                    "reaction_zone_pro_pullback_tolerance_pct": min(max(base_rz_pro_pullback_tol, 0.0005), 0.0012),
                    "reaction_zone_pro_max_vwap_deviation_pct": min(max(base_rz_pro_vwap, 0.002), 0.005),
                },
                ["Tests whether waiting for pullback confirmation improves entry quality."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
    elif variant == "reaction_zone":
        _candidate(
            "reaction_zone_baseline_guarded",
            "Reaction Zone baseline",
            {
                "strategy_variant": "reaction_zone",
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "no_trade_first_minutes": base_no_trade_first,
                "restricted_opening_minutes": base_restricted_opening,
                "no_new_trades_after_enabled": base_no_new_after_enabled,
                "no_new_trades_after_hour_et": base_no_new_after_hour,
                "no_new_trades_after_minute_et": base_no_new_after_minute,
                **reaction_window,
                "reaction_zone_half_width_pct": base_reaction_width,
                "volume_spike_multiplier": base_volume_spike,
                "breakout_hold_bars": base_breakout_hold,
                "reversal_pullback_pct": base_reversal_pullback,
                "max_hold_minutes": base_reaction_hold,
                "take_profit_pct": base_reaction_tp,
                "stop_loss_pct": base_reaction_sl,
                "call_strikes_otm": base_call_steps,
                "put_strikes_otm": base_put_steps,
            },
            ["Use current reaction-zone settings as a controlled baseline for validation."],
        )
        if dimension in {"time_window", "holding_time"}:
            _candidate(
                "reaction_zone_open_gate",
                "Reaction Zone open gate",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "no_trade_first_minutes": max(base_no_trade_first, 3),
                    "restricted_opening_minutes": max(base_restricted_opening, 5),
                    **reaction_window,
                    "max_hold_minutes": min(max(base_reaction_hold, 25), 50),
                },
                ["Only changes the opening gate and max hold time; zone width and TP/SL stay near baseline."],
            )
            _candidate(
                "reaction_zone_late_gate",
                "Reaction Zone later confirmation",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "no_trade_first_minutes": max(base_no_trade_first, 8),
                    "restricted_opening_minutes": max(base_restricted_opening, 10),
                    **reaction_later_window,
                    "max_hold_minutes": min(max(base_reaction_hold, 35), 70),
                },
                ["Requires a later post-open confirmation and allows a slightly longer hold window."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
            if dimension == "holding_time":
                _candidate(
                    "reaction_zone_short_hold",
                    "Reaction Zone short hold",
                    {
                        "strategy_variant": "reaction_zone",
                        "max_trades_per_day": 1,
                        "no_trade_first_minutes": max(base_no_trade_first, 3),
                        "restricted_opening_minutes": max(base_restricted_opening, 5),
                        **reaction_window,
                        "max_hold_minutes": min(max(12, int(base_reaction_hold * 0.5)), 30),
                        "take_profit_pct": min(max(base_reaction_tp * 0.75, 0.20), 0.42),
                        "stop_loss_pct": min(max(base_reaction_sl, 0.22), 0.40),
                    },
                    ["Holding-time sweep: shorter hold and faster TP for quick reaction trades."],
                )
        elif dimension == "reaction_zone_width":
            _candidate(
                "reaction_zone_tight_band",
                "Reaction Zone tight band",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width * 0.65, 0.00025), 0.0009),
                    "breakout_hold_bars": max(1, min(base_breakout_hold, 2)),
                    "reversal_pullback_pct": min(max(base_reversal_pullback * 0.9, 0.0008), 0.0018),
                    "max_hold_minutes": min(max(base_reaction_hold, 18), 45),
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["Zone-width sweep: tighter reaction band, near OTM legs, and faster confirmation."],
            )
            _candidate(
                "reaction_zone_wide_band",
                "Reaction Zone wide band",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width * 1.5, 0.0008), 0.0022),
                    "breakout_hold_bars": max(base_breakout_hold, 2),
                    "reversal_pullback_pct": min(max(base_reversal_pullback * 1.25, 0.0012), 0.0030),
                    "max_hold_minutes": min(max(base_reaction_hold, 30), 70),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["Zone-width sweep: wider reaction band with farther OTM legs to reduce noise."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension == "volume_confirmation":
            _candidate(
                "reaction_zone_volume_loose",
                "Reaction Zone volume loose",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "volume_spike_multiplier": min(max(base_volume_spike * 0.8, 1.2), 1.8),
                    "breakout_hold_bars": max(1, min(base_breakout_hold, 2)),
                    "take_profit_pct": min(max(base_reaction_tp * 0.8, 0.22), 0.45),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.24), 0.42),
                },
                ["Volume sweep: looser volume confirmation to test whether the strategy is over-filtered."],
            )
            _candidate(
                "reaction_zone_volume_strict",
                "Reaction Zone volume strict",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "volume_spike_multiplier": min(max(base_volume_spike * 1.25, 1.8), 3.2),
                    "breakout_hold_bars": max(base_breakout_hold, 2),
                    "take_profit_pct": min(max(base_reaction_tp, 0.35), 0.65),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.28), 0.50),
                },
                ["Volume sweep: stricter volume confirmation to reduce false reactions."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.03),
            )
        elif dimension == "combined":
            _candidate(
                "reaction_zone_tight_fast_tp",
                "Reaction Zone tight fast TP",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width * 0.75, 0.0003), 0.0010),
                    "volume_spike_multiplier": min(max(base_volume_spike, 1.6), 2.6),
                    "breakout_hold_bars": max(1, min(base_breakout_hold, 2)),
                    "reversal_pullback_pct": min(max(base_reversal_pullback, 0.0010), 0.0020),
                    "max_hold_minutes": min(max(base_reaction_hold, 20), 45),
                    "take_profit_pct": min(max(base_reaction_tp * 0.8, 0.22), 0.45),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.25), 0.45),
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["Combined test: tighter reaction band, faster profit taking, near OTM legs, and stricter volume confirmation."],
            )
            _candidate(
                "reaction_zone_wide_guarded",
                "Reaction Zone wide guarded",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width * 1.25, 0.0006), 0.0018),
                    "volume_spike_multiplier": min(max(base_volume_spike, 1.8), 3.0),
                    "breakout_hold_bars": max(base_breakout_hold, 2),
                    "reversal_pullback_pct": min(max(base_reversal_pullback * 1.15, 0.0012), 0.0028),
                    "max_hold_minutes": min(max(base_reaction_hold, 35), 75),
                    "take_profit_pct": min(max(base_reaction_tp, 0.35), 0.70),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.28), 0.50),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["Combined test: wider zone and farther OTM legs with explicit stop protection."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "reaction_zone_volume_sensitive",
                "Reaction Zone volume sensitive",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "volume_spike_multiplier": min(max(base_volume_spike, 1.7), 2.8),
                    "breakout_hold_bars": max(1, min(base_breakout_hold, 3)),
                    "take_profit_pct": min(max(base_reaction_tp * 0.85, 0.25), 0.50),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.25), 0.45),
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["Tests volume confirmation and TP/SL sensitivity without changing the opening gate."],
            )
            _candidate(
                "reaction_zone_stop_guarded",
                "Reaction Zone stop guarded",
                {
                    "strategy_variant": "reaction_zone",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "reaction_zone_half_width_pct": min(max(base_reaction_width, 0.0006), 0.0016),
                    "max_hold_minutes": min(max(base_reaction_hold, 30), 75),
                    "take_profit_pct": min(max(base_reaction_tp, 0.35), 0.70),
                    "stop_loss_pct": min(max(base_reaction_sl, 0.28), 0.50),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["Tests wider OTM selection, longer hold, and explicit stop protection."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
    elif variant == "gamma_scalping":
        _candidate(
            "gamma_scalping_baseline_guarded",
            "Gamma scalping baseline",
            {
                "strategy_variant": "gamma_scalping",
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "gamma_entry_start_hhmm_et": _fmt_hhmm(base_gamma_start),
                "gamma_entry_end_hhmm_et": _fmt_hhmm(min(base_gamma_end, _hhmm_minutes("10:45", "10:45"))),
                "gamma_force_close_hhmm_et": _fmt_hhmm(min(base_gamma_force, _hhmm_minutes("14:00", "14:00"))),
                "gamma_max_hold_minutes": base_gamma_hold,
                "gamma_hard_stop_loss_pct": base_gamma_sl,
                "gamma_take_profit_min_return": base_gamma_tp_min,
                "gamma_take_profit_max_return": base_gamma_tp_max,
                "gamma_call_otm_steps": base_gamma_call_steps,
                "gamma_put_otm_steps": base_gamma_put_steps,
                "gamma_require_breakout_prev_day": bool(base.get("gamma_require_breakout_prev_day", True)),
                "gamma_require_vix_rising": False,
                "gamma_vix_rising_min_pct": min(base_gamma_vix_min, 0.10),
                "gamma_enable_vwap_reversion": bool(base.get("gamma_enable_vwap_reversion", True)),
                "gamma_vwap_deviation_pct": base_gamma_vwap_dev,
                "gamma_require_leader_confirmation": False,
                "gamma_leader_min_move_pct": min(base_gamma_leader_move, 0.40),
                "gamma_leader_lag_minutes": base_gamma_leader_minutes,
                "gamma_leader_lag_pct": min(base_gamma_leader_lag, 0.05),
            },
            ["Lab baseline relaxes live-only VIX/leader gates because historical validation usually only has QQQ 1m bars."],
        )
        if dimension == "time_window":
            _candidate(
                "gamma_scalping_early_window",
                "Gamma early window",
                {"strategy_variant": "gamma_scalping", **gamma_early_window},
                ["Only changes gamma entry and force-close windows."],
            )
            _candidate(
                "gamma_scalping_late_window",
                "Gamma later confirmation",
                {"strategy_variant": "gamma_scalping", **gamma_late_window},
                ["Only shifts gamma entry later to reduce open noise."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "vwap_filter":
            _candidate(
                "gamma_scalping_vwap_tight",
                "Gamma VWAP tight",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "gamma_enable_vwap_reversion": True,
                    "gamma_vwap_deviation_pct": min(max(base_gamma_vwap_dev * 0.65, 0.0010), 0.0025),
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 8), 18),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.22), 0.35),
                    "gamma_require_vix_rising": False,
                    "gamma_require_leader_confirmation": False,
                },
                ["VWAP sweep: tighter deviation threshold to increase confirmation quality."],
            )
            _candidate(
                "gamma_scalping_vwap_wide",
                "Gamma VWAP wide",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "gamma_enable_vwap_reversion": True,
                    "gamma_vwap_deviation_pct": min(max(base_gamma_vwap_dev * 1.45, 0.0025), 0.0060),
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 12), 25),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.25), 0.42),
                    "gamma_require_vix_rising": False,
                    "gamma_require_leader_confirmation": False,
                },
                ["VWAP sweep: wider deviation threshold to test whether signals are too sparse."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension in {"holding_time", "tp_sl"}:
            _candidate(
                "gamma_scalping_fast_exit",
                "Gamma fast exit",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "gamma_max_hold_minutes": min(max(5, int(base_gamma_hold * 0.65)), 14),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.20), 0.32),
                    "gamma_take_profit_min_return": min(max(base_gamma_tp_min * 0.75, 0.25), 0.55),
                    "gamma_take_profit_max_return": min(max(base_gamma_tp_max * 0.8, 0.55), 1.00),
                    "gamma_call_otm_steps": max(0, base_gamma_call_steps - 1),
                    "gamma_put_otm_steps": max(0, base_gamma_put_steps - 1),
                    "gamma_require_vix_rising": False,
                    "gamma_require_leader_confirmation": False,
                },
                ["Exit sweep: shorter hold, faster TP, and tighter hard stop for quick gamma scalps."],
            )
            _candidate(
                "gamma_scalping_runner_exit",
                "Gamma runner exit",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 18), 32),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.28), 0.45),
                    "gamma_take_profit_min_return": min(max(base_gamma_tp_min, 0.45), 0.80),
                    "gamma_take_profit_max_return": min(max(base_gamma_tp_max * 1.1, 0.90), 1.50),
                    "gamma_call_otm_steps": min(8, base_gamma_call_steps + 1),
                    "gamma_put_otm_steps": min(8, base_gamma_put_steps + 1),
                    "gamma_require_vix_rising": False,
                    "gamma_require_leader_confirmation": False,
                },
                ["Exit sweep: allows a longer runner with farther OTM selection and stricter sizing assumptions."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension == "combined":
            _candidate(
                "gamma_scalping_fast_breakout",
                "Gamma fast breakout",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    **gamma_early_window,
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 8), 18),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.22), 0.35),
                    "gamma_take_profit_min_return": min(max(base_gamma_tp_min * 0.85, 0.35), 0.65),
                    "gamma_take_profit_max_return": min(max(base_gamma_tp_max * 0.85, 0.70), 1.15),
                    "gamma_call_otm_steps": max(0, base_gamma_call_steps - 1),
                    "gamma_put_otm_steps": max(0, base_gamma_put_steps - 1),
                    "gamma_require_vix_rising": False,
                    "gamma_vix_rising_min_pct": min(max(base_gamma_vix_min, 0.20), 0.45),
                    "gamma_vwap_deviation_pct": min(max(base_gamma_vwap_dev * 0.85, 0.0015), 0.0035),
                    "gamma_require_leader_confirmation": False,
                },
                ["Combined test: faster open breakout, near OTM selection, shorter hold, faster TP, and no live-only VIX/leader gates."],
            )
            _candidate(
                "gamma_scalping_vwap_guarded",
                "Gamma VWAP guarded",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **gamma_late_window,
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 12), 25),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.25), 0.40),
                    "gamma_take_profit_min_return": min(max(base_gamma_tp_min, 0.45), 0.80),
                    "gamma_take_profit_max_return": min(max(base_gamma_tp_max, 0.80), 1.30),
                    "gamma_call_otm_steps": min(8, base_gamma_call_steps + 1),
                    "gamma_put_otm_steps": min(8, base_gamma_put_steps + 1),
                    "gamma_require_vix_rising": False,
                    "gamma_vix_rising_min_pct": min(max(base_gamma_vix_min, 0.10), 0.30),
                    "gamma_vwap_deviation_pct": min(max(base_gamma_vwap_dev, 0.0025), 0.0050),
                    "gamma_require_leader_confirmation": False,
                },
                ["Combined test: later VWAP reversion with historical-Q bar validation; live VIX/leader gates stay off for Lab."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "gamma_scalping_tp_sensitive",
                "Gamma TP sensitive",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 8), 20),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.22), 0.38),
                    "gamma_take_profit_min_return": min(max(base_gamma_tp_min * 0.85, 0.35), 0.65),
                    "gamma_take_profit_max_return": min(max(base_gamma_tp_max * 0.9, 0.70), 1.20),
                    "gamma_call_otm_steps": max(0, base_gamma_call_steps - 1),
                    "gamma_put_otm_steps": max(0, base_gamma_put_steps - 1),
                    "gamma_require_vix_rising": False,
                    "gamma_require_leader_confirmation": False,
                },
                ["Tests gamma TP/SL sensitivity and near OTM selection without changing entry windows."],
            )
            _candidate(
                "gamma_scalping_stop_guarded",
                "Gamma stop guarded",
                {
                    "strategy_variant": "gamma_scalping",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "gamma_max_hold_minutes": min(max(base_gamma_hold, 12), 25),
                    "gamma_hard_stop_loss_pct": min(max(base_gamma_sl, 0.25), 0.40),
                    "gamma_take_profit_min_return": min(max(base_gamma_tp_min, 0.45), 0.80),
                    "gamma_take_profit_max_return": min(max(base_gamma_tp_max, 0.80), 1.30),
                    "gamma_call_otm_steps": min(8, base_gamma_call_steps + 1),
                    "gamma_put_otm_steps": min(8, base_gamma_put_steps + 1),
                    "gamma_require_vix_rising": False,
                    "gamma_require_leader_confirmation": False,
                },
                ["Tests farther OTM selection and stronger stop guard while keeping live-only VIX/leader gates off for Lab."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
    elif variant == "gamma_pro":
        _candidate(
            "gamma_pro_baseline_guarded",
            "Gamma Pro baseline",
            {
                "strategy_variant": "gamma_pro",
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "gamma_pro_entry_start_hhmm_et": _fmt_hhmm(base_gamma_pro_start),
                "gamma_pro_entry_end_hhmm_et": _fmt_hhmm(base_gamma_pro_end),
                "gamma_pro_midday_skip_start_hhmm_et": str(base.get("gamma_pro_midday_skip_start_hhmm_et") or "12:00"),
                "gamma_pro_midday_skip_end_hhmm_et": str(base.get("gamma_pro_midday_skip_end_hhmm_et") or "13:00"),
                "gamma_pro_afternoon_start_hhmm_et": str(base.get("gamma_pro_afternoon_start_hhmm_et") or "13:30"),
                "gamma_pro_force_close_hhmm_et": _fmt_hhmm(base_gamma_pro_force),
                "gamma_pro_max_hold_minutes": base_gamma_pro_hold,
                "gamma_pro_hard_stop_loss_pct": base_gamma_pro_sl,
                "gamma_pro_take_profit_return": base_gamma_pro_tp,
                "gamma_pro_call_otm_steps": base_gamma_pro_call_steps,
                "gamma_pro_put_otm_steps": base_gamma_pro_put_steps,
                "gamma_pro_require_leader_confirmation": False,
                "gamma_pro_enable_false_breakout_reversal": bool(base.get("gamma_pro_enable_false_breakout_reversal", True)),
                "gamma_pro_vwap_pullback_pct": base_gamma_pro_vwap_pullback,
            },
            ["Lab baseline relaxes live-only leader confirmation because historical validation usually only has QQQ 1m bars."],
        )
        if dimension == "time_window":
            _candidate(
                "gamma_pro_early_window",
                "Gamma Pro early window",
                {"strategy_variant": "gamma_pro", **gamma_pro_early_window},
                ["Only changes Gamma Pro entry and force-close windows."],
            )
            _candidate(
                "gamma_pro_late_window",
                "Gamma Pro late continuation",
                {"strategy_variant": "gamma_pro", **gamma_pro_late_window},
                ["Only shifts Gamma Pro later to emphasize continuation and reduce open noise."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "vwap_filter":
            _candidate(
                "gamma_pro_vwap_shallow_pullback",
                "Gamma Pro shallow VWAP pullback",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    "gamma_pro_vwap_pullback_pct": min(max(base_gamma_pro_vwap_pullback * 0.7, 0.0008), 0.0018),
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 25), 55),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.22), 0.38),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp * 0.9, 0.40), 0.80),
                    "gamma_pro_require_leader_confirmation": False,
                },
                ["VWAP sweep: shallow pullback keeps continuation entries closer to VWAP."],
            )
            _candidate(
                "gamma_pro_vwap_deep_pullback",
                "Gamma Pro deep VWAP pullback",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "gamma_pro_vwap_pullback_pct": min(max(base_gamma_pro_vwap_pullback * 1.6, 0.0018), 0.0040),
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 35), 75),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.25), 0.45),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp, 0.55), 1.00),
                    "gamma_pro_require_leader_confirmation": False,
                },
                ["VWAP sweep: deeper pullback threshold reduces chase risk but may miss continuation moves."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension in {"gamma_scenario", "holding_time", "tp_sl"}:
            _candidate(
                "gamma_pro_breakout_focus",
                "Gamma Pro breakout focus",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    **gamma_pro_early_window,
                    "gamma_pro_enable_false_breakout_reversal": False,
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 20), 45),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.22), 0.35),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp * 0.85, 0.40), 0.75),
                    "gamma_pro_call_otm_steps": max(0, base_gamma_pro_call_steps - 1),
                    "gamma_pro_put_otm_steps": max(0, base_gamma_pro_put_steps - 1),
                    "gamma_pro_require_leader_confirmation": False,
                },
                ["Scenario sweep: early breakout focus; disables false-breakout reversal to isolate the breakout leg."],
            )
            _candidate(
                "gamma_pro_continuation_focus",
                "Gamma Pro continuation focus",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **gamma_pro_late_window,
                    "gamma_pro_enable_false_breakout_reversal": True,
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 40), 80),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.28), 0.45),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp, 0.60), 1.10),
                    "gamma_pro_call_otm_steps": min(8, base_gamma_pro_call_steps + 1),
                    "gamma_pro_put_otm_steps": min(8, base_gamma_pro_put_steps + 1),
                    "gamma_pro_require_leader_confirmation": False,
                },
                ["Scenario sweep: later continuation and false-breakout handling with longer hold and farther OTM legs."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "combined":
            _candidate(
                "gamma_pro_breakout_fast_tp",
                "Gamma Pro breakout fast TP",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    **gamma_pro_early_window,
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 25), 50),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.22), 0.35),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp * 0.85, 0.40), 0.75),
                    "gamma_pro_call_otm_steps": max(0, base_gamma_pro_call_steps - 1),
                    "gamma_pro_put_otm_steps": max(0, base_gamma_pro_put_steps - 1),
                    "gamma_pro_require_leader_confirmation": False,
                    "gamma_pro_enable_false_breakout_reversal": True,
                    "gamma_pro_vwap_pullback_pct": min(max(base_gamma_pro_vwap_pullback, 0.0010), 0.0020),
                },
                ["Combined test: earlier Gamma Pro window, faster TP, near OTM selection, and no live-only leader gate."],
            )
            _candidate(
                "gamma_pro_continuation_guarded",
                "Gamma Pro continuation guarded",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **gamma_pro_late_window,
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 35), 70),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.25), 0.42),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp, 0.55), 0.95),
                    "gamma_pro_call_otm_steps": min(8, base_gamma_pro_call_steps + 1),
                    "gamma_pro_put_otm_steps": min(8, base_gamma_pro_put_steps + 1),
                    "gamma_pro_require_leader_confirmation": False,
                    "gamma_pro_enable_false_breakout_reversal": bool(base.get("gamma_pro_enable_false_breakout_reversal", True)),
                    "gamma_pro_vwap_pullback_pct": min(max(base_gamma_pro_vwap_pullback * 1.2, 0.0012), 0.0030),
                },
                ["Combined test: later continuation, farther OTM selection, stricter stop and VWAP pullback guard; leader gate is off for Lab."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "gamma_pro_tp_sensitive",
                "Gamma Pro TP sensitive",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 25), 55),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.22), 0.38),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp * 0.85, 0.40), 0.80),
                    "gamma_pro_call_otm_steps": max(0, base_gamma_pro_call_steps - 1),
                    "gamma_pro_put_otm_steps": max(0, base_gamma_pro_put_steps - 1),
                    "gamma_pro_require_leader_confirmation": False,
                },
                ["Tests Gamma Pro TP/SL sensitivity and near OTM selection without changing entry windows."],
            )
            _candidate(
                "gamma_pro_stop_guarded",
                "Gamma Pro stop guarded",
                {
                    "strategy_variant": "gamma_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "gamma_pro_max_hold_minutes": min(max(base_gamma_pro_hold, 35), 75),
                    "gamma_pro_hard_stop_loss_pct": min(max(base_gamma_pro_sl, 0.25), 0.42),
                    "gamma_pro_take_profit_return": min(max(base_gamma_pro_tp, 0.55), 0.95),
                    "gamma_pro_call_otm_steps": min(8, base_gamma_pro_call_steps + 1),
                    "gamma_pro_put_otm_steps": min(8, base_gamma_pro_put_steps + 1),
                    "gamma_pro_require_leader_confirmation": False,
                    "gamma_pro_vwap_pullback_pct": min(max(base_gamma_pro_vwap_pullback, 0.0012), 0.0030),
                },
                ["Tests farther OTM selection and stronger stop/VWAP pullback guard while keeping live-only leader gate off for Lab."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
    elif variant == "morning_strangle_pro":
        _candidate(
            "strangle_pro_baseline_guarded",
            "Morning Strangle Pro baseline",
            {
                "strategy_variant": "morning_strangle_pro",
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "strangle_entry_start_hhmm_et": _fmt_hhmm(current_start),
                "strangle_entry_end_hhmm_et": _fmt_hhmm(min(current_end, _hhmm_minutes("11:00", "11:00"))),
                "strangle_force_close_hhmm_et": _fmt_hhmm(min(current_force, _hhmm_minutes("12:00", "12:00"))),
                "strangle_range_pct": base_range,
                "strangle_take_profit_return": base_tp,
                "strangle_stop_loss_return": base_stop,
                "strangle_stop_loss_cooldown_minutes": base_stop_cooldown,
                "strangle_short_leg_take_profit_pct": base_short_tp,
                "strangle_long_leg_take_profit_pct": base_long_tp,
                "strangle_leg_stop_loss_pct": base_leg_sl,
                "strangle_pro_near_leg_otm_steps": base_pro_near_steps,
                "strangle_pro_far_leg_otm_steps": base_pro_far_steps,
                "strangle_pro_opening_range_minutes": base_pro_opening_minutes,
                "strangle_pro_max_opening_range_pct": base_pro_max_range,
                "strangle_pro_min_opening_range_pct": base_pro_min_range,
                "strangle_pro_breakout_buffer_pct": base_pro_breakout_buffer,
                "strangle_pro_direction_confidence_threshold": base_pro_confidence,
                "strangle_pro_volume_ratio_min": base_pro_volume_ratio,
                "strangle_pro_vwap_max_deviation_pct": base_pro_vwap_dev,
                "strangle_pro_dynamic_bias_enabled": base_pro_dynamic_bias,
                "strangle_pro_dynamic_bias_min_minutes": base_pro_dynamic_bias_minutes,
                "strangle_pro_dynamic_bias_break_pct": base_pro_dynamic_bias_break,
                "strangle_pro_dynamic_bias_volume_ratio_min": base_pro_dynamic_bias_volume,
                "strangle_pro_dynamic_bias_vwap_confirm": base_pro_dynamic_bias_vwap,
                "strangle_pro_underlying_field": base_pro_underlying_field,
            },
            ["Uses the current Pro direction logic as baseline, including dynamic bias guard, near/far leg OTM steps, and near/far take-profit thresholds."],
        )
        if dimension == "time_window":
            _candidate(
                "strangle_pro_fast_opening_range",
                "Morning Strangle Pro fast opening range",
                {
                    "strategy_variant": "morning_strangle_pro",
                    **early_window,
                    "strangle_pro_opening_range_minutes": min(max(base_pro_opening_minutes, 3), 5),
                },
                ["Only changes the opening-range length and entry/force-close windows; near/far take-profit thresholds stay at baseline."],
            )
            _candidate(
                "strangle_pro_late_confirmed_range",
                "Morning Strangle Pro later confirmation",
                {
                    "strategy_variant": "morning_strangle_pro",
                    **late_window,
                    "strangle_pro_opening_range_minutes": min(max(base_pro_opening_minutes + 2, 6), 10),
                },
                ["Only shifts confirmation later and uses a longer opening range to reduce open-noise entries."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "volume_confirmation":
            _candidate(
                "strangle_pro_direction_loose",
                "Morning Strangle Pro direction loose",
                {
                    "strategy_variant": "morning_strangle_pro",
                    "max_trades_per_day": 1,
                    "strangle_pro_breakout_buffer_pct": min(max(base_pro_breakout_buffer * 0.75, 0.0001), 0.0005),
                    "strangle_pro_direction_confidence_threshold": min(max(base_pro_confidence * 0.9, 0.50), 0.68),
                    "strangle_pro_volume_ratio_min": min(max(base_pro_volume_ratio * 0.9, 0.80), 1.10),
                    "strangle_pro_vwap_max_deviation_pct": min(max(base_pro_vwap_dev * 1.2, 0.004), 0.010),
                },
                ["Direction-confirmation sweep: looser breakout, volume, and VWAP filters to test whether Pro is over-filtered."],
            )
            _candidate(
                "strangle_pro_direction_strict",
                "Morning Strangle Pro direction strict",
                {
                    "strategy_variant": "morning_strangle_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "strangle_pro_breakout_buffer_pct": min(max(base_pro_breakout_buffer * 1.5, 0.0002), 0.0010),
                    "strangle_pro_direction_confidence_threshold": min(max(base_pro_confidence + 0.08, 0.62), 0.82),
                    "strangle_pro_volume_ratio_min": min(max(base_pro_volume_ratio * 1.15, 1.00), 1.60),
                    "strangle_pro_vwap_max_deviation_pct": min(max(base_pro_vwap_dev * 0.85, 0.0025), 0.008),
                },
                ["Direction-confirmation sweep: stricter breakout, volume, and VWAP gates to reduce false directional allocation."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension == "combined":
            pro_near_fast = max(0, base_pro_near_steps - 1)
            pro_far_fast = min(12, max(pro_near_fast + 2, base_pro_far_steps))
            pro_near_guarded = min(11, base_pro_near_steps + 1)
            pro_far_guarded = min(12, max(pro_near_guarded + 2, base_pro_far_steps + 1))
            _candidate(
                "strangle_pro_near_fast_combo",
                "Morning Strangle Pro near fast combo",
                {
                    "strategy_variant": "morning_strangle_pro",
                    "max_trades_per_day": 1,
                    **early_window,
                    "strangle_range_pct": max(0.0015, min(base_range, 0.006 if abs_change_pct is None or abs_change_pct <= 0.6 else 0.0035)),
                    "strangle_take_profit_return": min(max(base_tp * 0.75, 0.28), 0.55),
                    "strangle_stop_loss_return": base_stop,
                    "strangle_stop_loss_cooldown_minutes": base_stop_cooldown,
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp * 0.85, 0.22), 0.45),
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp * 0.90, 0.70), 1.20),
                    "strangle_leg_stop_loss_pct": base_leg_sl,
                    "strangle_pro_near_leg_otm_steps": pro_near_fast,
                    "strangle_pro_far_leg_otm_steps": pro_far_fast,
                    "strangle_pro_opening_range_minutes": min(max(base_pro_opening_minutes, 3), 5),
                    "strangle_pro_breakout_buffer_pct": min(max(base_pro_breakout_buffer, 0.0001), 0.0005),
                    "strangle_pro_direction_confidence_threshold": min(max(base_pro_confidence, 0.55), 0.72),
                },
                ["Combined Pro sweep: faster opening window, nearer direction-side leg, and faster near/far take profit."],
            )
            _candidate(
                "strangle_pro_far_guarded_combo",
                "Morning Strangle Pro far guarded combo",
                {
                    "strategy_variant": "morning_strangle_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **late_window,
                    "strangle_range_pct": min(max(base_range, 0.003), 0.008),
                    "strangle_take_profit_return": min(max(base_tp, 0.45), 0.90),
                    "strangle_stop_loss_return": min(max(base_stop if base_stop > 0 else 0.25, 0.20), 0.50),
                    "strangle_stop_loss_cooldown_minutes": max(base_stop_cooldown, 8),
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp, 0.35), 0.65),
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp, 1.00), 1.60),
                    "strangle_leg_stop_loss_pct": min(max(base_leg_sl if base_leg_sl > 0 else 0.35, 0.25), 0.55),
                    "strangle_pro_near_leg_otm_steps": pro_near_guarded,
                    "strangle_pro_far_leg_otm_steps": pro_far_guarded,
                    "strangle_pro_opening_range_minutes": min(max(base_pro_opening_minutes + 2, 6), 10),
                    "strangle_pro_breakout_buffer_pct": min(max(base_pro_breakout_buffer * 1.25, 0.0002), 0.0010),
                    "strangle_pro_direction_confidence_threshold": min(max(base_pro_confidence + 0.06, 0.62), 0.82),
                },
                ["Combined Pro sweep: later confirmation, farther far leg, slower runner take profit, and explicit stop protection."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            pro_near_fast = max(0, base_pro_near_steps - 1)
            pro_far_fast = min(12, max(pro_near_fast + 2, base_pro_far_steps))
            pro_near_guarded = min(11, base_pro_near_steps + 1)
            pro_far_guarded = min(12, max(pro_near_guarded + 2, base_pro_far_steps + 1))
            _candidate(
                "strangle_pro_near_fast_tp",
                "Morning Strangle Pro near fast TP",
                {
                    "strategy_variant": "morning_strangle_pro",
                    "max_trades_per_day": 1,
                    "strangle_take_profit_return": min(max(base_tp * 0.75, 0.28), 0.55),
                    "strangle_stop_loss_return": base_stop,
                    "strangle_stop_loss_cooldown_minutes": base_stop_cooldown,
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp * 0.85, 0.22), 0.45),
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp * 0.90, 0.70), 1.20),
                    "strangle_leg_stop_loss_pct": base_leg_sl,
                    "strangle_pro_near_leg_otm_steps": pro_near_fast,
                    "strangle_pro_far_leg_otm_steps": pro_far_fast,
                },
                ["Validates the Pro near-leg path: direction-side near leg is closer and both near/far take-profit thresholds are faster."],
            )
            _candidate(
                "strangle_pro_far_guarded_tp",
                "Morning Strangle Pro far guarded TP",
                {
                    "strategy_variant": "morning_strangle_pro",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "strangle_take_profit_return": min(max(base_tp, 0.45), 0.90),
                    "strangle_stop_loss_return": min(max(base_stop if base_stop > 0 else 0.25, 0.20), 0.50),
                    "strangle_stop_loss_cooldown_minutes": max(base_stop_cooldown, 8),
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp, 0.35), 0.65),
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp, 1.00), 1.60),
                    "strangle_leg_stop_loss_pct": min(max(base_leg_sl if base_leg_sl > 0 else 0.35, 0.25), 0.55),
                    "strangle_pro_near_leg_otm_steps": pro_near_guarded,
                    "strangle_pro_far_leg_otm_steps": pro_far_guarded,
                },
                ["Validates the Pro far-leg path: farther non-direction leg, slower runner take profit, and explicit stop protection."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
    elif variant == "morning_directional":
        directional_threshold = 0.0085 if abs_change_pct is None or abs_change_pct >= 0.85 else 0.0045
        _candidate(
            "directional_baseline_guarded",
            "当前方向单安全归一化",
            {
                "strategy_variant": "morning_directional",
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "strangle_entry_end_hhmm_et": _fmt_hhmm(min(current_end, _hhmm_minutes("11:00", "11:00"))),
                "strangle_force_close_hhmm_et": _fmt_hhmm(min(current_force, _hhmm_minutes("12:00", "12:00"))),
                "directional_take_profit_return": base_directional_tp,
                "directional_stop_loss_pct": base_directional_sl,
                "call_strikes_otm": base_call_steps,
                "put_strikes_otm": base_put_steps,
            },
            ["以当前 live_worker_config 为基线，验证早盘方向单参数。"],
        )
        if dimension == "time_window":
            _candidate(
                "directional_early_window",
                "较早确认时间窗",
                {"strategy_variant": "morning_directional", **early_window},
                ["仅验证入场开始、入场结束和强平时刻，不主动改变止盈止损或步长。"],
            )
            _candidate(
                "directional_late_window",
                "延后确认时间窗",
                {"strategy_variant": "morning_directional", **late_window},
                ["仅验证更晚的确认窗口，便于把收益差异归因到时间。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "combined":
            _candidate(
                "directional_open_momentum",
                "开盘动量综合方向单",
                {
                    "strategy_variant": "morning_directional",
                    "max_trades_per_day": 1,
                    **early_window,
                    "directional_down_pct": directional_threshold,
                    "directional_up_pct": directional_threshold,
                    "directional_take_profit_return": min(max(base_directional_tp, 0.45), 0.90),
                    "directional_stop_loss_pct": max(base_directional_sl, 0.25),
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["综合验证时间窗口、方向触发阈值、止盈止损和选约步长；这是混合变量，若通过建议再单独拆分验证。"],
            )
            _candidate(
                "directional_late_confirmed",
                "延后确认综合方向单",
                {
                    "strategy_variant": "morning_directional",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **late_window,
                    "directional_down_pct": min(max(directional_threshold, 0.006), 0.012),
                    "directional_up_pct": min(max(directional_threshold, 0.006), 0.012),
                    "directional_take_profit_return": min(max(base_directional_tp, 0.35), 0.75),
                    "directional_stop_loss_pct": max(base_directional_sl, 0.25),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["综合验证延后时间窗、更严格方向确认、止盈止损和远一步选约；这是混合变量，需二次验证确认归因。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "directional_risk_near_tp",
                "近一步止盈方向单",
                {
                    "strategy_variant": "morning_directional",
                    "max_trades_per_day": 1,
                    "directional_down_pct": directional_threshold,
                    "directional_up_pct": directional_threshold,
                    "directional_take_profit_return": min(max(base_directional_tp, 0.45), 0.90),
                    "directional_stop_loss_pct": max(base_directional_sl, 0.25),
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["只验证方向阈值、止盈止损和近一步选约，不改变时间窗口。"],
            )
            _candidate(
                "directional_risk_wide_guarded",
                "远一步止损方向单",
                {
                    "strategy_variant": "morning_directional",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "directional_down_pct": min(max(directional_threshold, 0.006), 0.012),
                    "directional_up_pct": min(max(directional_threshold, 0.006), 0.012),
                    "directional_take_profit_return": min(max(base_directional_tp, 0.35), 0.75),
                    "directional_stop_loss_pct": max(base_directional_sl, 0.25),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["只验证更保守的方向阈值、止盈止损和远一步选约，不改变时间窗口。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
    elif variant == "morning_double_strangle":
        _candidate(
            "double_strangle_baseline_guarded",
            "早盘双宽跨基线",
            {
                "strategy_variant": "morning_double_strangle",
                "max_trades_per_day": 1,
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "strangle_entry_start_hhmm_et": _fmt_hhmm(current_start),
                "strangle_entry_end_hhmm_et": _fmt_hhmm(min(current_end, _hhmm_minutes("11:00", "11:00"))),
                "strangle_force_close_hhmm_et": _fmt_hhmm(min(current_force, _hhmm_minutes("12:00", "12:00"))),
                "strangle_range_pct": base_range,
                "double_strangle_call_long_strikes_otm": base_d_call_long_steps,
                "double_strangle_call_short_strikes_otm": base_d_call_short_steps,
                "double_strangle_put_long_strikes_otm": base_d_put_long_steps,
                "double_strangle_put_short_strikes_otm": base_d_put_short_steps,
                "double_strangle_call_long_leg_take_profit_pct": base_d_call_long_tp,
                "double_strangle_call_short_leg_take_profit_pct": base_d_call_short_tp,
                "double_strangle_put_long_leg_take_profit_pct": base_d_put_long_tp,
                "double_strangle_put_short_leg_take_profit_pct": base_d_put_short_tp,
                "double_strangle_single_leg_stop_loss_pct": base_d_leg_sl,
                "double_strangle_combo_take_profit_pct": base_d_combo_tp,
                "double_strangle_combo_stop_loss_pct": base_d_combo_sl,
            },
            ["以当前 live_worker_config 为基线，验证四腿双宽跨的步长、单腿止盈和组合风控。"],
        )
        if dimension == "leg_gap":
            _candidate(
                "double_strangle_gap_1",
                "Double strangle gap 1",
                _double_gap_patch(1),
                ["Only changes the long/short leg gap to 1 strike step; timing and TP/SL stay at baseline."],
            )
            _candidate(
                "double_strangle_gap_2",
                "Double strangle gap 2",
                _double_gap_patch(2),
                ["Only changes the long/short leg gap to 2 strike steps; timing and TP/SL stay at baseline."],
            )
            _candidate(
                "double_strangle_gap_3",
                "Double strangle gap 3",
                _double_gap_patch(3),
                ["Only changes the long/short leg gap to 3 strike steps; timing and TP/SL stay at baseline."],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension == "time_window":
            _candidate(
                "double_strangle_early_window",
                "双宽跨较早窗口",
                {"strategy_variant": "morning_double_strangle", **early_window},
                ["只验证入场开始、入场结束和强平时刻，不主动改变四腿步长或止盈止损。"],
            )
            _candidate(
                "double_strangle_late_window",
                "双宽跨延后窗口",
                {"strategy_variant": "morning_double_strangle", **late_window},
                ["只验证更晚确认窗口，便于观察双宽跨对时间窗口的敏感度。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "combined":
            _candidate(
                "double_strangle_near_fast_tp",
                "近腿快止盈双宽跨",
                {
                    "strategy_variant": "morning_double_strangle",
                    "max_trades_per_day": 1,
                    **early_window,
                    "strangle_range_pct": max(0.0015, min(base_range, 0.006 if abs_change_pct is None or abs_change_pct <= 0.6 else 0.0035)),
                    "double_strangle_call_long_strikes_otm": near_d_call_long_steps,
                    "double_strangle_call_short_strikes_otm": near_d_call_short_steps,
                    "double_strangle_put_long_strikes_otm": near_d_put_long_steps,
                    "double_strangle_put_short_strikes_otm": near_d_put_short_steps,
                    "double_strangle_call_long_leg_take_profit_pct": min(max(base_d_call_long_tp * 0.85, 0.70), 1.10),
                    "double_strangle_call_short_leg_take_profit_pct": min(max(base_d_call_short_tp * 0.85, 0.22), 0.42),
                    "double_strangle_put_long_leg_take_profit_pct": min(max(base_d_put_long_tp * 0.85, 0.70), 1.10),
                    "double_strangle_put_short_leg_take_profit_pct": min(max(base_d_put_short_tp * 0.85, 0.22), 0.42),
                    "double_strangle_single_leg_stop_loss_pct": base_d_leg_sl,
                    "double_strangle_combo_take_profit_pct": min(max(base_d_combo_tp * 0.85, 0.35), 0.70),
                    "double_strangle_combo_stop_loss_pct": base_d_combo_sl,
                },
                ["综合验证较早窗口、近一组四腿步长和更快落袋的单腿/组合止盈。"],
            )
            _candidate(
                "double_strangle_wide_guarded",
                "远腿保护双宽跨",
                {
                    "strategy_variant": "morning_double_strangle",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **late_window,
                    "strangle_range_pct": min(max(base_range, 0.003), 0.008),
                    "double_strangle_call_long_strikes_otm": wide_d_call_long_steps,
                    "double_strangle_call_short_strikes_otm": wide_d_call_short_steps,
                    "double_strangle_put_long_strikes_otm": wide_d_put_long_steps,
                    "double_strangle_put_short_strikes_otm": wide_d_put_short_steps,
                    "double_strangle_call_long_leg_take_profit_pct": min(max(base_d_call_long_tp, 0.90), 1.40),
                    "double_strangle_call_short_leg_take_profit_pct": min(max(base_d_call_short_tp, 0.35), 0.60),
                    "double_strangle_put_long_leg_take_profit_pct": min(max(base_d_put_long_tp, 0.90), 1.40),
                    "double_strangle_put_short_leg_take_profit_pct": min(max(base_d_put_short_tp, 0.35), 0.60),
                    "double_strangle_single_leg_stop_loss_pct": min(max(base_d_leg_sl if base_d_leg_sl > 0 else 0.35, 0.25), 0.55),
                    "double_strangle_combo_take_profit_pct": min(max(base_d_combo_tp, 0.45), 0.90),
                    "double_strangle_combo_stop_loss_pct": min(max(base_d_combo_sl if base_d_combo_sl > 0 else 0.25, 0.20), 0.50),
                },
                ["综合验证延后窗口、远一组四腿步长和更明确的单腿/组合止损保护。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "double_strangle_gap_2_fast_tp",
                "双宽跨止盈敏感度",
                {
                    "strategy_variant": "morning_double_strangle",
                    "max_trades_per_day": 1,
                    "double_strangle_call_long_strikes_otm": _double_gap_patch(2)["double_strangle_call_long_strikes_otm"],
                    "double_strangle_call_short_strikes_otm": _double_gap_patch(2)["double_strangle_call_short_strikes_otm"],
                    "double_strangle_put_long_strikes_otm": _double_gap_patch(2)["double_strangle_put_long_strikes_otm"],
                    "double_strangle_put_short_strikes_otm": _double_gap_patch(2)["double_strangle_put_short_strikes_otm"],
                    "double_strangle_call_long_leg_take_profit_pct": min(max(base_d_call_long_tp * 0.85, 0.70), 1.10),
                    "double_strangle_call_short_leg_take_profit_pct": min(max(base_d_call_short_tp * 0.85, 0.22), 0.42),
                    "double_strangle_put_long_leg_take_profit_pct": min(max(base_d_put_long_tp * 0.85, 0.70), 1.10),
                    "double_strangle_put_short_leg_take_profit_pct": min(max(base_d_put_short_tp * 0.85, 0.22), 0.42),
                    "double_strangle_combo_take_profit_pct": min(max(base_d_combo_tp * 0.85, 0.35), 0.70),
                    "double_strangle_single_leg_stop_loss_pct": base_d_leg_sl,
                    "double_strangle_combo_stop_loss_pct": base_d_combo_sl,
                },
                ["验证四腿步长与长/短腿单腿止盈阈值，观察是否提升落袋效率。"],
            )
            _candidate(
                "double_strangle_gap_3_guarded",
                "双宽跨止损保护",
                {
                    "strategy_variant": "morning_double_strangle",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "double_strangle_call_long_strikes_otm": _double_gap_patch(3)["double_strangle_call_long_strikes_otm"],
                    "double_strangle_call_short_strikes_otm": _double_gap_patch(3)["double_strangle_call_short_strikes_otm"],
                    "double_strangle_put_long_strikes_otm": _double_gap_patch(3)["double_strangle_put_long_strikes_otm"],
                    "double_strangle_put_short_strikes_otm": _double_gap_patch(3)["double_strangle_put_short_strikes_otm"],
                    "double_strangle_call_long_leg_take_profit_pct": min(max(base_d_call_long_tp, 0.90), 1.40),
                    "double_strangle_call_short_leg_take_profit_pct": min(max(base_d_call_short_tp, 0.35), 0.60),
                    "double_strangle_put_long_leg_take_profit_pct": min(max(base_d_put_long_tp, 0.90), 1.40),
                    "double_strangle_put_short_leg_take_profit_pct": min(max(base_d_put_short_tp, 0.35), 0.60),
                    "double_strangle_single_leg_stop_loss_pct": min(max(base_d_leg_sl if base_d_leg_sl > 0 else 0.35, 0.25), 0.55),
                    "double_strangle_combo_take_profit_pct": min(max(base_d_combo_tp, 0.45), 0.90),
                    "double_strangle_combo_stop_loss_pct": min(max(base_d_combo_sl if base_d_combo_sl > 0 else 0.25, 0.20), 0.50),
                },
                ["验证远一组四腿步长、单腿止损和组合止损，观察最大回撤是否下降。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
    elif variant == "oa_orb_credit_60m_0dte":
        common = {"strategy_variant": variant, "option_flow_signal_filter_enabled": False, "option_flow_priority_enabled": False}
        add("oa_credit_baseline", "ORB 60 分钟信用价差基线", common, ["仅使用同期两腿 Bid/Ask，禁止单腿或合成期权代理验证。"])
        add("oa_credit_narrow", "ORB 窄翼信用价差", {**common, "oa_credit_wing_width": 1.0, "oa_credit_min_net_credit": .2}, ["比较较窄保护翼，按组合最大风险计算资金效率。"])
        add("oa_credit_higher_income", "ORB 较高净收入门槛", {**common, "oa_credit_min_net_credit": .4}, ["比较更高净收入门槛下的真实报价覆盖及成交成本。"])
    elif variant in {"iron_butterfly", "iron_condor"}:
        # 四腿模板先进入研究目录，候选只用于参数草稿和风险比较。
        # 验证必须由独立的四腿原生回放引擎完成，不能落到单腿代理。
        if variant == "iron_butterfly":
            add(
                "iron_butterfly_baseline",
                "铁蝶四腿信用价差基线",
                {"strategy_variant": variant, "iron_butterfly_require_all_legs_filled": True},
                ["固定中心行权价和两侧保护翼，等待四腿同期 Bid/Ask 验证。"],
            )
            add(
                "iron_butterfly_wider_wing",
                "铁蝶宽翼风险保护",
                {"strategy_variant": variant, "iron_butterfly_wing_width": max(1.0, _safe_float(base.get("iron_butterfly_wing_width"), 2.0) + 1.0)},
                ["比较扩大保护翼后的最大风险、净收入和资金占用。"],
            )
        else:
            add(
                "iron_condor_baseline",
                "铁鹰四腿信用价差基线",
                {"strategy_variant": variant, "iron_condor_require_all_legs_filled": True},
                ["固定两侧卖出腿和保护翼，等待四腿同期 Bid/Ask 验证。"],
            )
            add(
                "iron_condor_wider_wings",
                "铁鹰宽翼风险保护",
                {
                    "strategy_variant": variant,
                    "iron_condor_put_wing_width": max(1.0, _safe_float(base.get("iron_condor_put_wing_width"), 2.0) + 1.0),
                    "iron_condor_call_wing_width": max(1.0, _safe_float(base.get("iron_condor_call_wing_width"), 2.0) + 1.0),
                },
                ["比较扩大两侧保护翼后的最大风险、净收入和资金占用。"],
            )
    elif variant in {"opening_orb_retest_pro", "oa_orb_60m_0dte"}:
        is_oa_orb = variant == "oa_orb_60m_0dte"
        orb_variant = variant
        if is_oa_orb:
            # Match the public 60-minute ORB example while retaining the
            # existing ORB controller as an explicitly labelled proxy.
            base_orb_start, base_orb_end = 10 * 60 + 30, 12 * 60
            base_orb_range = max(60, base_orb_range)
            base_orb_retest = max(base_orb_retest, 0.0008)
            base_orb_volume = max(base_orb_volume, 1.0)
            base["orb_retest_entry_start_hhmm_et"] = "10:30"
            base["orb_retest_entry_end_hhmm_et"] = "12:00"
            base["orb_retest_opening_range_minutes"] = base_orb_range
            base["oa_orb_min_range_pct"] = max(0.002, _safe_float(base.get("oa_orb_min_range_pct"), 0.002))
            orb_early_window = {
                "orb_retest_entry_start_hhmm_et": "10:30",
                "orb_retest_entry_end_hhmm_et": "11:30",
                "orb_retest_force_close_hhmm_et": _fmt_hhmm(base_orb_force),
            }
            orb_late_window = {
                "orb_retest_entry_start_hhmm_et": "10:45",
                "orb_retest_entry_end_hhmm_et": "12:00",
                "orb_retest_force_close_hhmm_et": _fmt_hhmm(base_orb_force),
            }
        _candidate(
            "oa_orb_60m_baseline" if is_oa_orb else "orb_retest_baseline_guarded",
            "Option Alpha 风格 ORB 60 分钟基线" if is_oa_orb else "开盘区间回踩突破 Pro 基线",
            {
                "strategy_variant": orb_variant,
                "max_trades_per_day": 1,
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "orb_retest_entry_start_hhmm_et": _fmt_hhmm(base_orb_start),
                "orb_retest_entry_end_hhmm_et": _fmt_hhmm(base_orb_end),
                "orb_retest_force_close_hhmm_et": _fmt_hhmm(base_orb_force),
                "orb_retest_opening_range_minutes": base_orb_range,
                "orb_retest_breakout_buffer_pct": base_orb_buffer,
                "orb_retest_retest_tolerance_pct": base_orb_retest,
                "orb_retest_breakout_confirm_bars": base_orb_confirm,
                "orb_retest_volume_ratio_min": base_orb_volume,
                "orb_retest_vwap_tolerance_pct": base_orb_vwap,
                "orb_retest_max_chase_pct": base_orb_chase,
                "orb_retest_overheat_lookback_bars": base_orb_overheat_bars,
                "orb_retest_overheat_move_pct": base_orb_overheat,
                "orb_retest_call_otm_steps": base_orb_call_steps,
                "orb_retest_put_otm_steps": base_orb_put_steps,
                "orb_retest_max_hold_minutes": base_orb_hold,
                "orb_retest_hard_stop_loss_pct": base_orb_sl,
                "orb_retest_take_profit_return": base_orb_tp,
                **({"oa_orb_min_range_pct": max(0.002, _safe_float(base.get("oa_orb_min_range_pct"), 0.002))} if is_oa_orb else {}),
            },
            [
                "以公开 ORB 规则验证 60 分钟区间、突破回踩、单腿执行代理和退出保护。"
                if is_oa_orb
                else "以当前 live_worker_config 为基线，验证 5 分钟 ORB 突破、回踩确认、单腿选约和退出保护。"
            ],
        )
        if dimension == "time_window":
            _candidate(
                "oa_orb_early_window" if is_oa_orb else "orb_retest_early_window",
                "公开 ORB 较早确认窗口" if is_oa_orb else "ORB 较早确认窗口",
                {"strategy_variant": orb_variant, **orb_early_window, "orb_retest_opening_range_minutes": max(30, min(base_orb_range, 60)) if is_oa_orb else min(base_orb_range, 5)},
                ["只调整 ORB 开盘区间和入场/强平窗口，便于单独归因时间因素。"],
            )
            _candidate(
                "oa_orb_late_window" if is_oa_orb else "orb_retest_late_window",
                "公开 ORB 延后确认窗口" if is_oa_orb else "ORB 延后确认窗口",
                {"strategy_variant": orb_variant, **orb_late_window, "orb_retest_opening_range_minutes": max(base_orb_range, 60) if is_oa_orb else max(base_orb_range, 8)},
                ["延后确认并拉长开盘区间，减少开盘噪声；建议降低仓位验证。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "volume_confirmation":
            _candidate(
                "orb_retest_confirmation_loose",
                "ORB 宽松确认",
                {
                    "strategy_variant": orb_variant,
                    "orb_retest_breakout_confirm_bars": max(1, base_orb_confirm - 1),
                    "orb_retest_retest_tolerance_pct": min(max(base_orb_retest * 1.25, 0.0006), 0.0015),
                    "orb_retest_volume_ratio_min": min(max(base_orb_volume * 0.85, 0.8), 1.2),
                    "orb_retest_vwap_tolerance_pct": min(max(base_orb_vwap * 1.4, 0.0003), 0.001),
                },
                ["降低突破确认、回踩、量能和 VWAP 门槛，用于判断策略是否被过度过滤。"],
            )
            _candidate(
                "orb_retest_confirmation_strict",
                "ORB 严格确认",
                {
                    "strategy_variant": orb_variant,
                    "orb_retest_breakout_confirm_bars": min(4, base_orb_confirm + 1),
                    "orb_retest_retest_tolerance_pct": min(max(base_orb_retest * 0.75, 0.0004), 0.001),
                    "orb_retest_volume_ratio_min": min(max(base_orb_volume * 1.2, 1.2), 2.0),
                    "orb_retest_vwap_tolerance_pct": min(max(base_orb_vwap * 0.75, 0.0001), 0.0005),
                    "orb_retest_max_chase_pct": min(max(base_orb_chase * 0.8, 0.0008), 0.0015),
                },
                ["提高突破、回踩、量能和 VWAP 门槛，优先降低追单和假突破。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.04),
            )
        elif dimension == "tp_sl":
            _candidate(
                "orb_retest_fast_exit",
                "ORB 快速止盈",
                {
                    "strategy_variant": orb_variant,
                    "orb_retest_take_profit_return": min(max(base_orb_tp * 0.8, 0.35), 0.65),
                    "orb_retest_hard_stop_loss_pct": min(max(base_orb_sl, 0.25), 0.40),
                    "orb_retest_max_hold_minutes": min(max(base_orb_hold, 15), 25),
                },
                ["验证回踩突破策略的快速止盈、硬止损和短持仓组合。"],
            )
            _candidate(
                "orb_retest_guarded_exit",
                "ORB 守住利润",
                {
                    "strategy_variant": orb_variant,
                    "orb_retest_take_profit_return": min(max(base_orb_tp, 0.55), 0.95),
                    "orb_retest_hard_stop_loss_pct": min(max(base_orb_sl, 0.30), 0.45),
                    "orb_retest_max_hold_minutes": min(max(base_orb_hold, 20), 35),
                },
                ["验证较宽止盈目标与更长持仓是否能捕捉开盘趋势延续。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "orb_retest_near_fast_combo",
                "ORB 近 ATM 快速综合",
                {
                    "strategy_variant": orb_variant,
                    **orb_early_window,
                    "orb_retest_opening_range_minutes": max(60, min(base_orb_range, 75)) if is_oa_orb else min(base_orb_range, 5),
                    "orb_retest_call_otm_steps": max(0, base_orb_call_steps - 1),
                    "orb_retest_put_otm_steps": max(0, base_orb_put_steps - 1),
                    "orb_retest_take_profit_return": min(max(base_orb_tp * 0.8, 0.35), 0.65),
                    "orb_retest_max_hold_minutes": min(max(base_orb_hold, 15), 25),
                },
                ["综合验证较早窗口、近 ATM 选约、回踩确认和快速止盈。"],
            )
            _candidate(
                "orb_retest_strict_guarded_combo",
                "ORB 严格保护综合",
                {
                    "strategy_variant": orb_variant,
                    **orb_late_window,
                    "orb_retest_opening_range_minutes": max(base_orb_range, 75) if is_oa_orb else max(base_orb_range, 8),
                    "orb_retest_breakout_confirm_bars": min(4, base_orb_confirm + 1),
                    "orb_retest_volume_ratio_min": min(max(base_orb_volume * 1.2, 1.2), 2.0),
                    "orb_retest_max_chase_pct": min(max(base_orb_chase * 0.8, 0.0008), 0.0015),
                    "orb_retest_call_otm_steps": min(8, base_orb_call_steps + 1),
                    "orb_retest_put_otm_steps": min(8, base_orb_put_steps + 1),
                    "orb_retest_take_profit_return": min(max(base_orb_tp, 0.55), 0.95),
                    "orb_retest_hard_stop_loss_pct": min(max(base_orb_sl, 0.30), 0.45),
                    "orb_retest_max_hold_minutes": min(max(base_orb_hold, 20), 35),
                },
                ["综合验证延后确认、严格量能/追单过滤、远一步选约和更强退出保护。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.06),
            )
    else:
        _candidate(
            "baseline_guarded",
            "当前配置安全归一化",
            {
                "strategy_variant": "morning_strangle",
                "max_trades_per_day": max(1, min(2, _safe_int(base.get("max_trades_per_day"), 1))),
                "initial_option_contracts": max(1, _safe_int(base.get("initial_option_contracts"), 1)),
                "strangle_entry_end_hhmm_et": _fmt_hhmm(min(current_end, _hhmm_minutes("11:00", "11:00"))),
                "strangle_force_close_hhmm_et": _fmt_hhmm(min(current_force, _hhmm_minutes("12:00", "12:00"))),
                "strangle_take_profit_return": base_tp,
                "strangle_stop_loss_return": base_stop,
                "strangle_stop_loss_cooldown_minutes": base_stop_cooldown,
                "strangle_long_leg_take_profit_pct": base_long_tp,
                "strangle_short_leg_take_profit_pct": base_short_tp,
                "strangle_leg_stop_loss_pct": base_leg_sl,
                "call_strikes_otm": base_call_steps,
                "put_strikes_otm": base_put_steps,
            },
            ["以当前 live_worker_config 为基线，只补齐 Lab 需要的安全口径。"],
        )

        if dimension == "time_window":
            _candidate(
                "time_window_early_strangle",
                "较早确认时间窗",
                {"strategy_variant": "morning_strangle", **early_window},
                ["仅验证入场开始、入场结束和强平时刻，不主动改变止盈止损或 Call/Put 步长。"],
            )
            _candidate(
                "time_window_late_strangle",
                "延后确认时间窗",
                {"strategy_variant": "morning_strangle", **late_window},
                ["仅验证更晚的确认窗口，便于把收益差异归因到时间。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        elif dimension == "combined":
            _candidate(
                "combined_near_tp_strangle",
                "近一步止盈综合宽跨",
                {
                    "strategy_variant": "morning_strangle",
                    "max_trades_per_day": 1,
                    **early_window,
                    "strangle_range_pct": max(0.0015, min(base_range, 0.006 if abs_change_pct is None or abs_change_pct <= 0.6 else 0.0035)),
                    "strangle_take_profit_return": min(max(base_tp * 0.75, 0.28), 0.55),
                    "strangle_stop_loss_return": base_stop,
                    "strangle_stop_loss_cooldown_minutes": base_stop_cooldown,
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp * 0.85, 0.70), 1.10),
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp * 0.85, 0.22), 0.42),
                    "strangle_leg_stop_loss_pct": base_leg_sl,
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["综合验证较早时间窗、近一步选约和更快止盈；这是混合变量，若通过建议再按时间/风控拆分验证。"],
            )
            _candidate(
                "combined_wide_sl_strangle",
                "远一步止损综合宽跨",
                {
                    "strategy_variant": "morning_strangle",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    **late_window,
                    "strangle_range_pct": min(max(base_range, 0.003), 0.008),
                    "strangle_take_profit_return": min(max(base_tp, 0.40), 0.80),
                    "strangle_stop_loss_return": min(max(base_stop if base_stop > 0 else 0.25, 0.20), 0.50),
                    "strangle_stop_loss_cooldown_minutes": max(base_stop_cooldown, 8),
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp, 0.90), 1.40),
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp, 0.35), 0.60),
                    "strangle_leg_stop_loss_pct": min(max(base_leg_sl if base_leg_sl > 0 else 0.35, 0.25), 0.55),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["综合验证延后时间窗、远一步选约和止损保护；这是混合变量，需二次验证确认归因。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )
        else:
            _candidate(
                "take_profit_sensitive_strangle",
                "近一步止盈宽跨",
                {
                    "strategy_variant": "morning_strangle",
                    "max_trades_per_day": 1,
                    "strangle_take_profit_return": min(max(base_tp * 0.75, 0.28), 0.55),
                    "strangle_stop_loss_return": base_stop,
                    "strangle_stop_loss_cooldown_minutes": base_stop_cooldown,
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp * 0.85, 0.70), 1.10),
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp * 0.85, 0.22), 0.42),
                    "strangle_leg_stop_loss_pct": base_leg_sl,
                    "call_strikes_otm": near_call_steps,
                    "put_strikes_otm": near_put_steps,
                },
                ["验证 Call/Put 近一步 OTM 与更快组合/单腿止盈，判断是否能提高成交和落袋效率。"],
            )
            _candidate(
                "stop_loss_guarded_strangle",
                "远一步止损宽跨",
                {
                    "strategy_variant": "morning_strangle",
                    "max_trades_per_day": 1,
                    "initial_option_contracts": 1,
                    "strangle_take_profit_return": min(max(base_tp, 0.40), 0.80),
                    "strangle_stop_loss_return": min(max(base_stop if base_stop > 0 else 0.25, 0.20), 0.50),
                    "strangle_stop_loss_cooldown_minutes": max(base_stop_cooldown, 8),
                    "strangle_long_leg_take_profit_pct": min(max(base_long_tp, 0.90), 1.40),
                    "strangle_short_leg_take_profit_pct": min(max(base_short_tp, 0.35), 0.60),
                    "strangle_leg_stop_loss_pct": min(max(base_leg_sl if base_leg_sl > 0 else 0.35, 0.25), 0.55),
                    "call_strikes_otm": wide_call_steps,
                    "put_strikes_otm": wide_put_steps,
                },
                ["验证 Call/Put 远一步 OTM 与组合止损、单腿止损、冷却时间，判断是否能降低回撤。"],
                local_action="reduce_size" if action == "normal_size" else action,
                local_confidence=max(0.1, confidence - 0.05),
            )

    return candidates[: max(1, min(10, int(max_candidates)))]


def _trade_net_pnls(trades: list[Any]) -> list[float]:
    pnls: list[float] = []
    for row in trades:
        if not isinstance(row, dict) or row.get("event") != "close":
            continue
        pnls.append(_safe_float(row.get("net_pnl"), 0.0))
    return pnls


def _trade_day(row: dict[str, Any]) -> str:
    ts = str(row.get("bar_time_et") or row.get("bar_time_local") or row.get("bar_time_raw") or row.get("exit_date") or row.get("entry_date") or "")[:10]
    return ts or "unknown"


def _open_trade_debit_usd(row: dict[str, Any]) -> float:
    qty = max(0, _safe_int(row.get("contracts"), 0))
    mult = max(1, _safe_int(row.get("contract_multiplier"), 100))
    side = str(row.get("side") or "")
    if qty <= 0:
        return 0.0
    if side == "double_strangle":
        legs = row.get("double_strangle_legs")
        if isinstance(legs, dict):
            return sum(_safe_float(x.get("entry_px"), 0.0) for x in legs.values() if isinstance(x, dict)) * qty * mult
    if side == "strangle":
        return (_safe_float(row.get("call_entry_px"), 0.0) + _safe_float(row.get("put_entry_px"), 0.0)) * qty * mult
    return _safe_float(row.get("entry_px"), 0.0) * qty * mult


def _return_metrics_from_trade_rows(trades: list[Any], fallback_return_pct: Any = None) -> dict[str, Any]:
    open_debits: list[float] = []
    open_debit_by_day: dict[str, float] = {}
    pnl_by_day: dict[str, float] = {}
    total_pnl = 0.0
    for row in trades:
        if not isinstance(row, dict):
            continue
        event = str(row.get("event") or "")
        if event == "open":
            debit = _open_trade_debit_usd(row)
            if debit > 0:
                open_debits.append(debit)
                day = _trade_day(row)
                open_debit_by_day[day] = open_debit_by_day.get(day, 0.0) + debit
        elif event == "close":
            pnl = _safe_float(row.get("net_pnl"), 0.0)
            total_pnl += pnl
            day = _trade_day(row)
            pnl_by_day[day] = pnl_by_day.get(day, 0.0) + pnl

    total_debit = sum(open_debits)
    avg_entry_debit = total_debit / len(open_debits) if open_debits else 0.0
    daily_values: list[float] = []
    skipped_daily_values = 0
    min_daily_debit = max(MIN_DAILY_RETURN_DEBIT_USD, avg_entry_debit * 0.01)
    for day, debit in open_debit_by_day.items():
        if debit >= min_daily_debit:
            daily_values.append((pnl_by_day.get(day, 0.0) / debit) * 100.0)
        elif pnl_by_day.get(day, 0.0) != 0.0:
            skipped_daily_values += 1
    daily_pnl_series: list[dict[str, Any]] = []
    for day in sorted(set(open_debit_by_day.keys()) | set(pnl_by_day.keys())):
        pnl = pnl_by_day.get(day, 0.0)
        debit = open_debit_by_day.get(day, 0.0)
        daily_pnl_series.append(
            {
                "date": day,
                "pnl_usd": round(pnl, 4),
                "entry_debit_usd": round(debit, 4) if debit > 0 else None,
                "return_pct": round((pnl / debit) * 100.0, 4) if debit >= min_daily_debit else None,
            }
        )
    fallback = _safe_float(fallback_return_pct, float("nan")) if fallback_return_pct is not None else float("nan")
    cost_turnover = (total_pnl / total_debit * 100.0) if total_debit > 0 else (fallback if math.isfinite(fallback) else None)
    capital_return = (total_pnl / avg_entry_debit * 100.0) if avg_entry_debit > 0 else None
    return {
        "total_entry_debit_usd": round(total_debit, 4),
        "avg_entry_debit_usd": round(avg_entry_debit, 4) if avg_entry_debit > 0 else None,
        "entry_count_for_return": len(open_debits),
        "cost_turnover_return_pct": round(cost_turnover, 4) if cost_turnover is not None else None,
        "capital_return_pct": round(capital_return, 4) if capital_return is not None else None,
        "avg_daily_return_pct": round(mean(daily_values), 4) if daily_values else None,
        "daily_return_days": len(daily_values),
        "daily_return_skipped_low_debit_days": skipped_daily_values,
        "daily_return_min_debit_usd": round(min_daily_debit, 4) if open_debits else None,
        "daily_pnl_series": daily_pnl_series,
        "daily_pnl_series_count": len(daily_pnl_series),
    }


def _max_drawdown(values: list[float]) -> float:
    peak = 0.0
    cur = 0.0
    worst = 0.0
    for v in values:
        cur += v
        peak = max(peak, cur)
        worst = min(worst, cur - peak)
    return round(worst, 4)


def _max_consecutive_losses(values: list[float]) -> int:
    worst = 0
    cur = 0
    for v in values:
        if v <= 0:
            cur += 1
            worst = max(worst, cur)
        else:
            cur = 0
    return worst


def _pnl_distribution_metrics(
    pnls: list[float],
    *,
    total_fee: float = 0.0,
    days: int | None = None,
    total_entry_debit: Any = None,
) -> dict[str, Any]:
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    avg_win = mean(wins) if wins else 0.0
    avg_loss = mean(losses) if losses else 0.0
    turnover = _safe_float(total_entry_debit, 0.0)
    out = {
        "avg_trade_pnl_usd": round(mean(pnls), 4) if pnls else 0.0,
        "avg_win_usd": round(avg_win, 4) if wins else 0.0,
        "avg_loss_usd": round(avg_loss, 4) if losses else 0.0,
        "payoff_ratio": round(avg_win / abs(avg_loss), 4) if avg_loss < 0 else None,
        "profit_factor": round(gross_win / gross_loss, 4) if gross_loss > 0 else None,
        "trades_per_day": round(len(pnls) / max(1, int(days)), 4) if days else None,
        "fee_to_pnl_ratio": round(float(total_fee) / abs(sum(pnls)), 4) if pnls and abs(sum(pnls)) > 1e-9 else None,
        "fee_to_turnover_pct": round(float(total_fee) / turnover * 100.0, 4) if turnover > 0 else None,
    }
    return out


def _trade_entry_cost_usd_from_open_close(open_row: dict[str, Any] | None, close_row: dict[str, Any]) -> float:
    close_entry_debit = _safe_float(close_row.get("entry_debit_usd"), 0.0)
    if close_entry_debit > 0:
        return close_entry_debit
    row = open_row if isinstance(open_row, dict) else close_row
    return _open_trade_debit_usd(row)


def _trade_loss_pct_base_usd(entry_cost: float, close_row: dict[str, Any], pnl: float) -> float | None:
    close_fee = max(0.0, _safe_float(close_row.get("fee"), 0.0))
    base = max(0.0, entry_cost) + close_fee
    if base <= 0 and pnl == 0:
        return None
    return max(base, abs(pnl), MIN_TRADE_LOSS_PCT_BASE_USD)


def _exit_reason_label_raw(reason: Any) -> str:
    raw = str(reason or "").strip()
    return raw.split(":", 1)[0] if raw else ""


def _longest_loss_streak_details(trades: list[Any], limit: int = 30) -> list[dict[str, Any]]:
    paired = _paired_intraday_trade_details(trades)

    best: list[dict[str, Any]] = []
    cur: list[dict[str, Any]] = []
    for item in paired:
        if _safe_float(item.get("net_pnl"), 0.0) <= 0:
            cur.append(item)
            if len(cur) > len(best):
                best = list(cur)
        else:
            cur = []
    return best[: max(1, int(limit))]


def _paired_intraday_trade_details(trades: list[Any]) -> list[dict[str, Any]]:
    paired: list[dict[str, Any]] = []
    opens: list[dict[str, Any]] = []
    for row in trades:
        if not isinstance(row, dict):
            continue
        event = str(row.get("event") or "")
        if event == "open":
            opens.append(row)
            continue
        if event != "close":
            continue
        open_row = opens.pop(0) if opens else None
        pnl = _safe_float(row.get("net_pnl"), 0.0)
        entry_cost = _trade_entry_cost_usd_from_open_close(open_row, row)
        loss_pct_base = _trade_loss_pct_base_usd(entry_cost, row, pnl)
        loss_pct = (pnl / loss_pct_base * 100.0) if loss_pct_base and pnl <= 0 else None
        paired.append(
            {
                "entry_time_et": str((open_row or {}).get("bar_time_et") or (open_row or {}).get("bar_time_local") or (open_row or {}).get("bar_time_raw") or ""),
                "exit_time_et": str(row.get("bar_time_et") or row.get("bar_time_local") or row.get("bar_time_raw") or ""),
                "exit_reason": _exit_reason_label_raw(row.get("reason")),
                "exit_reason_detail": str(row.get("reason") or ""),
                "net_pnl": round(pnl, 4),
                "loss_pct": round(loss_pct, 4) if loss_pct is not None else None,
                "loss_pct_base_usd": round(loss_pct_base, 4) if loss_pct_base is not None else None,
                "entry_cost_usd": round(entry_cost, 4) if entry_cost > 0 else None,
                "exit_credit_usd": round(_safe_float(row.get("exit_credit_usd"), 0.0), 4) if _safe_float(row.get("exit_credit_usd"), 0.0) > 0 else None,
                "exit_cash_after_fee_usd": round(_safe_float(row.get("exit_cash_after_fee_usd"), 0.0), 4)
                if row.get("exit_cash_after_fee_usd") is not None
                else None,
                "gross_pnl": round(_safe_float(row.get("gross_pnl"), 0.0), 4),
                "fee": round(_safe_float(row.get("fee"), 0.0), 4),
                "underlying_entry_px": round(_safe_float((open_row or {}).get("underlying_entry_px") or (open_row or {}).get("underlying_px"), 0.0), 4)
                if open_row
                else None,
                "underlying_exit_px": round(_safe_float(row.get("underlying_exit_px") or row.get("underlying_px"), 0.0), 4),
                "side": str(row.get("side") or (open_row or {}).get("side") or ""),
                "strike": row.get("strike") if row.get("strike") is not None else (open_row or {}).get("strike"),
                "contracts": _safe_int(row.get("contracts"), _safe_int((open_row or {}).get("contracts"), 0)),
            }
        )
    return paired


def _max_daily_loss(trades: list[Any]) -> float:
    by_day: dict[str, float] = {}
    for row in trades:
        if not isinstance(row, dict) or row.get("event") != "close":
            continue
        ts = str(row.get("bar_time_et") or row.get("bar_time_local") or row.get("bar_time_raw") or "")[:10]
        if not ts:
            ts = "unknown"
        by_day[ts] = by_day.get(ts, 0.0) + _safe_float(row.get("net_pnl"), 0.0)
    if not by_day:
        return 0.0
    return round(min(by_day.values()), 4)


def _decision_message_counts(result: dict[str, Any]) -> dict[str, int]:
    summary = result.get("decision_summary") if isinstance(result.get("decision_summary"), dict) else {}
    rows = summary.get("by_message") if isinstance(summary.get("by_message"), list) else []
    out: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = str(row.get("message") or "").strip()
        if not key:
            continue
        out[key] = out.get(key, 0) + _safe_int(row.get("count"), 0)
    return {k: v for k, v in out.items() if v > 0}


def _primary_no_trade_reason_from_backtest(result: dict[str, Any], metrics: dict[str, Any]) -> str:
    if _safe_int(metrics.get("closed_trades"), 0) > 0 or _safe_int(metrics.get("open_events"), 0) > 0:
        return ""
    counts = metrics.get("no_trade_reason_counts") if isinstance(metrics.get("no_trade_reason_counts"), dict) else {}
    if counts:
        return _dominant_count_key(counts) or "no_closed_trades"
    if _safe_int(metrics.get("bar_count"), 0) <= 0:
        return "no_bars"
    return "no_entry_signal"


def _candidate_strategy_variant(candidate: dict[str, Any]) -> str:
    cfg = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
    return str(patch.get("strategy_variant") or cfg.get("strategy_variant") or "").strip().lower()


def _intraday_adjustment_suggestions(
    *,
    variant: str,
    strategy_config: dict[str, Any],
    metrics: dict[str, Any],
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    no_trade_counts = metrics.get("no_trade_reason_counts") if isinstance(metrics.get("no_trade_reason_counts"), dict) else {}
    decision_counts = metrics.get("decision_message_counts") if isinstance(metrics.get("decision_message_counts"), dict) else {}
    primary = str(metrics.get("primary_no_trade_reason") or "")

    def add(code: str, title: str, reason: str, patch: dict[str, Any] | None = None, caution: str = "") -> None:
        if any(item.get("code") == code for item in suggestions):
            return
        row: dict[str, Any] = {"code": code, "title": title, "reason": reason}
        if patch:
            row["suggested_patch"] = patch
        if caution:
            row["caution"] = caution
        suggestions.append(row)

    if primary == "no_bars":
        add("fetch_kline_cache", "补齐 K 线缓存", "验证窗口没有可用 K 线，先下载对应 1m 缓存再重新验证。")
        return suggestions

    if no_trade_counts.get("skip_max_trades_day"):
        current = max(1, _safe_int(strategy_config.get("max_trades_per_day"), 1))
        add(
            "review_max_trades_day",
            "检查当日交易次数计数",
            "策略认为当天交易次数已经达到上限；如果你确认没有真实成交，需要检查 ledger/恢复状态是否残留旧入场。",
            {"max_trades_per_day": current + 1},
            "放大次数只适合研究验证，实盘前应先确认旧交易计数来源。",
        )

    if variant in {"reaction_zone", "reaction_zone_pro"}:
        if no_trade_counts.get("no_reaction_zone") or primary == "no_reaction_zone":
            current = _safe_float(strategy_config.get("reaction_zone_half_width_pct"), 0.0015)
            add(
                "widen_reaction_zone",
                "放宽反应区半宽",
                "价格经常没有落入前高、前低、VWAP 或心理价位附近的反应区。",
                {"reaction_zone_half_width_pct": round(max(0.0005, current * 1.35), 5)},
                "反应区越宽，交易频率越高，但信号质量可能下降。",
            )
        if no_trade_counts.get("no_volume_spike"):
            current = _safe_float(strategy_config.get("volume_spike_multiplier"), 1.6)
            add(
                "lower_volume_confirmation",
                "降低量能确认门槛",
                "已经靠近反应区，但成交量放大条件经常没有满足。",
                {"volume_spike_multiplier": round(max(1.0, current - 0.2), 2)},
            )
        if no_trade_counts.get("restricted_opening_period"):
            current = _safe_float(strategy_config.get("restricted_opening_minutes"), 10.0)
            add(
                "shorten_opening_restriction",
                "缩短开盘限制时间",
                "早盘信号被开盘保护窗口过滤。",
                {"restricted_opening_minutes": max(0, int(current - 3))},
            )
        if no_trade_counts.get("no_directional_signal") or decision_counts.get("no_directional_signal"):
            add("review_opening_bias", "检查开盘方向偏置", "价格在反应区附近，但开盘偏置或突破/反转确认没有给出 Call/Put 方向。")

    if variant == "gamma_scalping":
        if no_trade_counts.get("skip_gamma_entry_window"):
            add("adjust_gamma_window", "检查 Gamma 入场窗口", "多数 K 线不在 Gamma Scalping 入场窗口内。")
        if no_trade_counts.get("skip_gamma_vwap_wait"):
            current = _safe_float(strategy_config.get("gamma_vwap_deviation_pct"), 0.003)
            add(
                "relax_gamma_vwap_filter",
                "放宽 VWAP 偏离过滤",
                "Gamma Scalping 等待 VWAP 偏离确认的次数较多。",
                {"gamma_vwap_deviation_pct": round(max(0.0005, current * 0.75), 5)},
            )
        if no_trade_counts.get("skip_gamma_no_entry_signal") or primary == "skip_gamma_no_entry_signal":
            add("review_gamma_breakout", "检查突破/VWAP 场景", "没有形成可交易的开盘突破或 VWAP 回归信号；可改用 VWAP 维度或止盈止损维度重新生成候选。")
        if no_trade_counts.get("skip_gamma_vix_not_rising"):
            add("disable_live_vix_gate_for_research", "研究时关闭 VIX 上行过滤", "历史回测里 VIX 数据不完整或门槛过严时，会压低 Gamma 候选交易次数。", {"gamma_require_vix_rising": False})
        if no_trade_counts.get("skip_gamma_leader_gate"):
            add("disable_leader_gate_for_research", "研究时关闭龙头确认", "龙头确认更适合实盘风控；历史验证数据不完整时会产生大量过滤。", {"gamma_require_leader_confirmation": False})

    if variant == "gamma_pro":
        if no_trade_counts.get("skip_gamma_pro_entry_window"):
            add("adjust_gamma_pro_window", "检查 Gamma Pro 入场窗口", "多数 K 线不在 Gamma Pro 入场窗口内。")
        if no_trade_counts.get("skip_gamma_pro_midday_pause"):
            add("review_midday_pause", "检查午间暂停区间", "Gamma Pro 午间暂停过滤较多；如果研究午后续航，可以缩短暂停或推迟午后开始时间。")
        if no_trade_counts.get("skip_gamma_pro_no_entry_signal") or primary == "skip_gamma_pro_no_entry_signal":
            add(
                "switch_gamma_pro_scenario",
                "切换 Gamma Pro 场景维度",
                "突破、假突破反向和午后续航都未形成入场；建议用“场景分段”研究维度重新验证。",
            )
        if no_trade_counts.get("skip_gamma_pro_leader_gate"):
            add("disable_gamma_pro_leader_gate_for_research", "研究时关闭龙头确认", "龙头确认过滤了 Gamma Pro 信号；历史验证阶段可先关闭，实盘再作为硬风控打开。", {"gamma_pro_require_leader_confirmation": False})

    if variant in {"opening_orb_retest_pro", "oa_orb_60m_0dte"}:
        if no_trade_counts.get("skip_orb_retest_opening_range_wait"):
            current_range = _safe_int(strategy_config.get("orb_retest_opening_range_minutes"), 60 if variant == "oa_orb_60m_0dte" else 5)
            add("shorten_orb_opening_range", "缩短 ORB 开盘区间", "多数 K 线仍在等待开盘区间完成；可在研究阶段比较更短的 ORB 区间。", {"orb_retest_opening_range_minutes": max(30 if variant == "oa_orb_60m_0dte" else 3, current_range - 1)})
        if no_trade_counts.get("skip_orb_retest_no_confirmed_retest") or primary == "skip_orb_retest_no_confirmed_retest":
            add("loosen_orb_retest_confirmation", "放宽 ORB 回踩确认", "已经形成开盘区间，但多数行情没有完成突破后的有效回踩确认。", {"orb_retest_retest_tolerance_pct": round(max(0.0004, _safe_float(strategy_config.get("orb_retest_retest_tolerance_pct"), 0.0008) * 1.25), 6)})
        if no_trade_counts.get("skip_orb_retest_volume"):
            add("lower_orb_volume_gate", "降低 ORB 量能门槛", "突破回踩形态较多，但成交量确认经常未通过。", {"orb_retest_volume_ratio_min": round(max(0.8, _safe_float(strategy_config.get("orb_retest_volume_ratio_min"), 1.2) * 0.9), 2)})
        if no_trade_counts.get("skip_orb_retest_chase"):
            add("tighten_orb_chase_guard", "收紧 ORB 追单保护", "信号形成后价格已经偏离突破位，策略主动跳过追单。", {"orb_retest_max_chase_pct": round(max(0.0008, _safe_float(strategy_config.get("orb_retest_max_chase_pct"), 0.0015) * 0.8), 6)})
        if no_trade_counts.get("skip_orb_retest_vwap"):
            add("review_orb_vwap_gate", "检查 ORB VWAP 过滤", "突破回踩方向与 VWAP 不一致的次数较多，可单独比较 VWAP 容差。")

    return suggestions[:5]


def _intraday_diagnostics(candidate: dict[str, Any], metrics: dict[str, Any]) -> dict[str, Any]:
    variant = _candidate_strategy_variant(candidate)
    cfg = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    decision_counts = metrics.get("decision_message_counts") if isinstance(metrics.get("decision_message_counts"), dict) else {}
    no_trade_counts = metrics.get("no_trade_reason_counts") if isinstance(metrics.get("no_trade_reason_counts"), dict) else {}
    suggestions = _intraday_adjustment_suggestions(variant=variant, strategy_config=cfg, metrics=metrics)
    return {
        "strategy_variant": variant,
        "primary_no_trade_reason": metrics.get("primary_no_trade_reason") or "",
        "top_blockers": _top_count_items(no_trade_counts, 6),
        "top_messages": _top_count_items(decision_counts, 6),
        "suggested_adjustments": suggestions,
    }


def _gamma_pro_scenario_name(candidate: dict[str, Any]) -> str:
    cid = str(candidate.get("candidate_id") or "").lower()
    cfg = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    if "continuation" in cid or _safe_int(cfg.get("gamma_pro_max_hold_minutes"), 0) >= 25:
        return "afternoon_continuation_focus"
    if "breakout" in cid or cfg.get("gamma_pro_enable_false_breakout_reversal") is False:
        return "breakout_focus"
    if "false" in cid or cfg.get("gamma_pro_enable_false_breakout_reversal") is True:
        return "mixed_breakout_reversal"
    return "mixed_gamma_pro"


def _gamma_pro_scenario_breakdown(candidate: dict[str, Any], metrics: dict[str, Any]) -> list[dict[str, Any]]:
    if _candidate_strategy_variant(candidate) != "gamma_pro":
        return []
    counts = metrics.get("decision_message_counts") if isinstance(metrics.get("decision_message_counts"), dict) else {}
    return [
        {
            "scenario": _gamma_pro_scenario_name(candidate),
            "return_pct": metrics.get("return_pct"),
            "realized_pnl": metrics.get("realized_pnl"),
            "closed_trades": _safe_int(metrics.get("closed_trades"), 0),
            "open_events": _safe_int(metrics.get("open_events"), 0),
            "win_rate_pct": metrics.get("win_rate_pct"),
            "skip_entry_window": _safe_int(counts.get("skip_gamma_pro_entry_window"), 0),
            "skip_midday_pause": _safe_int(counts.get("skip_gamma_pro_midday_pause"), 0),
            "skip_no_entry_signal": _safe_int(counts.get("skip_gamma_pro_no_entry_signal"), 0),
            "skip_leader_gate": _safe_int(counts.get("skip_gamma_pro_leader_gate"), 0),
        }
    ]


def _metrics_from_backtest(result: dict[str, Any]) -> dict[str, Any]:
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    trades = result.get("trades") if isinstance(result.get("trades"), list) else []
    pnls = _trade_net_pnls(trades)
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    decision_counts = _decision_message_counts(result)
    no_trade_counts = {
        k: v
        for k, v in decision_counts.items()
        if k.startswith("skip_") or k.startswith("no_") or k.endswith("_gate") or k.endswith("_window")
    }
    return_metrics = _return_metrics_from_trade_rows(trades, result.get("return_pct"))
    metrics = {
        "bar_count": _safe_int(result.get("bar_count"), 0),
        "bar_count_total": _safe_int(result.get("bar_count_total"), _safe_int(result.get("bar_count"), 0)),
        "bar_count_rth": _safe_int(result.get("bar_count_rth"), _safe_int(result.get("bar_count"), 0)),
        "bar_count_non_rth": _safe_int(result.get("bar_count_non_rth"), 0),
        "open_events": _safe_int(result.get("open_events"), 0),
        "close_events": _safe_int(result.get("close_events"), 0),
        "closed_trades": _safe_int(stats.get("closed_trades"), len(pnls)),
        "wins": _safe_int(stats.get("wins"), len(wins)),
        "losses": _safe_int(stats.get("losses"), len(losses)),
        "win_rate_pct": _safe_float(stats.get("win_rate_pct"), 0.0),
        "realized_pnl": _safe_float(result.get("realized_pnl"), 0.0),
        "return_pct": return_metrics.get("cost_turnover_return_pct"),
        "cost_turnover_return_pct": return_metrics.get("cost_turnover_return_pct"),
        "capital_return_pct": return_metrics.get("capital_return_pct"),
        "avg_daily_return_pct": return_metrics.get("avg_daily_return_pct"),
        "total_entry_debit_usd": return_metrics.get("total_entry_debit_usd"),
        "avg_entry_debit_usd": return_metrics.get("avg_entry_debit_usd"),
        "entry_count_for_return": return_metrics.get("entry_count_for_return"),
        "daily_return_days": return_metrics.get("daily_return_days"),
        "daily_return_skipped_low_debit_days": return_metrics.get("daily_return_skipped_low_debit_days"),
        "daily_return_min_debit_usd": return_metrics.get("daily_return_min_debit_usd"),
        "daily_pnl_series": return_metrics.get("daily_pnl_series"),
        "daily_pnl_series_count": return_metrics.get("daily_pnl_series_count"),
        "return_pct_source": "cost_turnover_return_pct",
        "total_fee": _safe_float(result.get("total_fee"), 0.0),
        "expectancy_usd": round(mean(pnls), 4) if pnls else 0.0,
        "profit_factor": round(gross_win / gross_loss, 4) if gross_loss > 0 else None,
        "max_drawdown_usd": _max_drawdown(pnls),
        "max_daily_loss_usd": _max_daily_loss(trades),
        "max_consecutive_losses": _max_consecutive_losses(pnls),
        "trade_details": _paired_intraday_trade_details(trades),
        "longest_loss_streak_trades": _longest_loss_streak_details(trades),
        "decision_message_counts": decision_counts,
        "no_trade_reason_counts": no_trade_counts,
        "primary_no_trade_reason": "",
    }
    metrics.update(
        _pnl_distribution_metrics(
            pnls,
            total_fee=_safe_float(result.get("total_fee"), 0.0),
            total_entry_debit=return_metrics.get("total_entry_debit_usd"),
        )
    )
    metrics["primary_no_trade_reason"] = _primary_no_trade_reason_from_backtest(result, metrics)
    return metrics


def _merge_count_dicts(rows: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        counts = metrics.get(key) if isinstance(metrics.get(key), dict) else {}
        for count_key, value in counts.items():
            _bump_count(out, count_key, _safe_int(value, 0))
    return {k: v for k, v in out.items() if v > 0}


def _aggregate_adjustment_suggestions(rows: list[dict[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        diag = metrics.get("diagnostics") if isinstance(metrics.get("diagnostics"), dict) else {}
        items = diag.get("suggested_adjustments") if isinstance(diag.get("suggested_adjustments"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            code = str(item.get("code") or item.get("title") or "")
            if code in seen:
                continue
            seen.add(code)
            out.append(item)
            if len(out) >= limit:
                return out
    return out


def _aggregate_gamma_pro_scenarios(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_scenario: dict[str, dict[str, Any]] = {}
    for row in rows:
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        items = metrics.get("scenario_breakdown") if isinstance(metrics.get("scenario_breakdown"), list) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            scenario = str(item.get("scenario") or "mixed_gamma_pro")
            bucket = by_scenario.setdefault(
                scenario,
                {
                    "scenario": scenario,
                    "windows": 0,
                    "closed_trades": 0,
                    "open_events": 0,
                    "realized_pnl": 0.0,
                    "return_values": [],
                    "skip_entry_window": 0,
                    "skip_midday_pause": 0,
                    "skip_no_entry_signal": 0,
                    "skip_leader_gate": 0,
                },
            )
            bucket["windows"] += 1
            bucket["closed_trades"] += _safe_int(item.get("closed_trades"), 0)
            bucket["open_events"] += _safe_int(item.get("open_events"), 0)
            bucket["realized_pnl"] += _safe_float(item.get("realized_pnl"), 0.0)
            rv = _safe_float(item.get("return_pct"), float("nan"))
            if math.isfinite(rv):
                bucket["return_values"].append(rv)
            for key in ("skip_entry_window", "skip_midday_pause", "skip_no_entry_signal", "skip_leader_gate"):
                bucket[key] += _safe_int(item.get(key), 0)
    out: list[dict[str, Any]] = []
    for bucket in by_scenario.values():
        values = bucket.pop("return_values", [])
        bucket["avg_return_pct"] = round(mean(values), 4) if values else None
        bucket["realized_pnl"] = round(_safe_float(bucket.get("realized_pnl"), 0.0), 4)
        out.append(bucket)
    return sorted(out, key=lambda item: str(item.get("scenario") or ""))


def _candidate_parameter_matrix(candidate: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
    interesting = [
        "reaction_zone_half_width_pct",
        "reaction_zone_entry_start_hhmm_et",
        "reaction_zone_entry_end_hhmm_et",
        "reaction_zone_force_close_hhmm_et",
        "reaction_zone_pro_max_chase_pct",
        "reaction_zone_pro_max_vwap_deviation_pct",
        "reaction_zone_pro_wick_ratio_max",
        "reaction_zone_pro_overheat_lookback_bars",
        "reaction_zone_pro_overheat_move_pct",
        "reaction_zone_pro_require_pullback_confirm",
        "reaction_zone_pro_pullback_tolerance_pct",
        "reaction_zone_pro_dynamic_bias_enabled",
        "reaction_zone_pro_dynamic_bias_min_minutes",
        "reaction_zone_pro_dynamic_bias_break_pct",
        "reaction_zone_pro_dynamic_bias_volume_ratio_min",
        "reaction_zone_pro_dynamic_bias_vwap_confirm",
        "reaction_zone_pro_require_vwap_direction",
        "reaction_zone_pro_vwap_direction_tolerance_pct",
        "reaction_zone_pro_neutralize_repaired_opening_bias",
        "pro_strategy_invalidation_enabled",
        "pro_strategy_invalidation_confirm_bars",
        "pro_strategy_invalidation_vwap_tolerance_pct",
        "pro_trailing_profit_enabled",
        "pro_trailing_activation_return",
        "pro_trailing_drawdown_ratio",
        "volume_spike_multiplier",
        "no_trade_first_minutes",
        "restricted_opening_minutes",
        "no_new_trades_after_enabled",
        "no_new_trades_after_hour_et",
        "no_new_trades_after_minute_et",
        "max_hold_minutes",
        "breakout_hold_bars",
        "strangle_pro_near_leg_otm_steps",
        "strangle_pro_far_leg_otm_steps",
        "strangle_pro_opening_range_minutes",
        "strangle_pro_direction_confidence_threshold",
        "strangle_pro_volume_ratio_min",
        "strangle_pro_vwap_max_deviation_pct",
        "strangle_pro_dynamic_bias_enabled",
        "strangle_pro_dynamic_bias_min_minutes",
        "strangle_pro_dynamic_bias_break_pct",
        "strangle_pro_dynamic_bias_volume_ratio_min",
        "strangle_pro_dynamic_bias_vwap_confirm",
        "strangle_take_profit_return",
        "strangle_short_leg_take_profit_pct",
        "strangle_long_leg_take_profit_pct",
        "strangle_stop_loss_return",
        "strangle_leg_stop_loss_pct",
        "gamma_vwap_deviation_pct",
        "gamma_take_profit_min_return",
        "gamma_take_profit_max_return",
        "gamma_hard_stop_loss_pct",
        "gamma_pro_vwap_pullback_pct",
        "gamma_pro_take_profit_return",
        "gamma_pro_hard_stop_loss_pct",
        "gamma_pro_max_hold_minutes",
        "gamma_pro_enable_false_breakout_reversal",
        "orb_retest_entry_start_hhmm_et",
        "orb_retest_entry_end_hhmm_et",
        "orb_retest_force_close_hhmm_et",
        "orb_retest_opening_range_minutes",
        "orb_retest_breakout_buffer_pct",
        "orb_retest_retest_tolerance_pct",
        "orb_retest_breakout_confirm_bars",
        "orb_retest_volume_ratio_min",
        "orb_retest_vwap_tolerance_pct",
        "orb_retest_max_chase_pct",
        "orb_retest_call_otm_steps",
        "orb_retest_put_otm_steps",
        "orb_retest_max_hold_minutes",
        "orb_retest_hard_stop_loss_pct",
        "orb_retest_take_profit_return",
    ]
    changed = [key for key in interesting if key in patch]
    if not changed:
        changed = [key for key in patch.keys() if key != "strategy_variant"][:6]
    ok_rows = [row for row in rows if row.get("ok") and isinstance(row.get("metrics"), dict)]
    return_values = [
        _safe_float(row["metrics"].get("return_pct"), float("nan"))
        for row in ok_rows
        if row["metrics"].get("return_pct") is not None
    ]
    return_values = [x for x in return_values if math.isfinite(x)]
    total_closed = sum(_safe_int(row["metrics"].get("closed_trades"), 0) for row in ok_rows)
    primary_counts = _merge_count_dicts(ok_rows, "no_trade_reason_counts")
    primary = _dominant_count_key(primary_counts) or ""
    return [
        {
            "field": key,
            "value": patch.get(key),
            "avg_return_pct": round(mean(return_values), 4) if return_values else None,
            "avg_capital_return_pct": round(mean(_finite_metric_values(ok_rows, "capital_return_pct")), 4)
            if _finite_metric_values(ok_rows, "capital_return_pct")
            else None,
            "avg_daily_return_pct": round(mean(_finite_metric_values(ok_rows, "avg_daily_return_pct")), 4)
            if _finite_metric_values(ok_rows, "avg_daily_return_pct")
            else None,
            "avg_cost_turnover_return_pct": round(mean(_finite_metric_values(ok_rows, "cost_turnover_return_pct")), 4)
            if _finite_metric_values(ok_rows, "cost_turnover_return_pct")
            else None,
            "total_closed_trades": total_closed,
            "primary_no_trade_reason": primary,
        }
        for key in changed
    ]


def _finite_metric_values(rows: list[dict[str, Any]], key: str) -> list[float]:
    values = [
        _safe_float(row["metrics"].get(key), float("nan"))
        for row in rows
        if isinstance(row.get("metrics"), dict) and row["metrics"].get(key) is not None
    ]
    return [x for x in values if math.isfinite(x)]


def _series_from_validation_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_day: dict[str, float] = {}
    for row in rows:
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        series = metrics.get("daily_pnl_series") if isinstance(metrics.get("daily_pnl_series"), list) else []
        for item in series:
            if not isinstance(item, dict):
                continue
            day = str(item.get("date") or "").strip()
            if not day:
                continue
            by_day[day] = by_day.get(day, 0.0) + _safe_float(item.get("pnl_usd"), 0.0)
    return [{"date": day, "pnl_usd": round(value, 4)} for day, value in sorted(by_day.items())]


def _candidate_return_series(candidate: dict[str, Any]) -> dict[str, float]:
    validation = candidate.get("validation") if isinstance(candidate.get("validation"), dict) else {}
    rows = validation.get("rows") if isinstance(validation.get("rows"), list) else []
    return {str(x.get("date")): _safe_float(x.get("pnl_usd"), 0.0) for x in _series_from_validation_rows(rows)}


def _corr(xs: list[float], ys: list[float]) -> float | None:
    n = min(len(xs), len(ys))
    if n < 2:
        return None
    ax = sum(xs[:n]) / n
    ay = sum(ys[:n]) / n
    dx = [x - ax for x in xs[:n]]
    dy = [y - ay for y in ys[:n]]
    den = math.sqrt(sum(x * x for x in dx) * sum(y * y for y in dy))
    if den <= 1e-12:
        return None
    return round(sum(x * y for x, y in zip(dx, dy)) / den, 4)


def _candidate_correlation_heatmap(candidates: list[dict[str, Any]]) -> dict[str, Any]:
    rows = []
    for idx, candidate in enumerate(candidates):
        series = _candidate_return_series(candidate)
        if not series:
            continue
        rows.append(
            {
                "id": str(candidate.get("candidate_id") or f"candidate_{idx + 1}"),
                "label": str(candidate.get("title") or candidate.get("candidate_id") or f"候选{idx + 1}"),
                "series": series,
            }
        )
    labels = [{"id": row["id"], "label": row["label"]} for row in rows]
    matrix: list[list[float | None]] = []
    for left in rows:
        line: list[float | None] = []
        for right in rows:
            days = sorted(set(left["series"].keys()) & set(right["series"].keys()))
            if left["id"] == right["id"]:
                line.append(1.0)
                continue
            line.append(_corr([left["series"][d] for d in days], [right["series"][d] for d in days]))
        matrix.append(line)
    return {
        "labels": labels,
        "matrix": matrix,
        "series_count": len(rows),
        "basis": "daily_pnl_usd",
    }


def _default_backtest_runner(body: dict[str, Any]) -> dict[str, Any]:
    _ensure_repo_import_paths()
    from api import runtime_bridge as rt

    return rt.qqq_0dte_backtest(body)


def _normalize_validation_windows(raw: Any) -> list[int]:
    if not isinstance(raw, list) or not raw:
        return list(DEFAULT_VALIDATION_WINDOWS_DAYS)
    out: list[int] = []
    for item in raw:
        n = max(1, min(3650, _safe_int(item, 0)))
        if n and n not in out:
            out.append(n)
    return out[:6] or list(DEFAULT_VALIDATION_WINDOWS_DAYS)


def _kline_cache_path(root: Path, symbol: str, kline: str, days: int, periods: int = 0) -> Path:
    stem = str(symbol or "").strip().upper().replace(".", "_").replace("-", "_")
    kl = str(kline or "1d").strip().lower()
    if periods > 0:
        name = f"{stem}__{kl}__p{int(periods)}.json"
    else:
        name = f"{stem}__{kl}__d{max(1, int(days))}.json"
    return root / "data" / "klines" / name


def _parse_bar_dt(value: Any) -> datetime:
    s = str(value or "").strip()
    if not s:
        return datetime.now(timezone.utc)
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _load_cached_daily_bars(root: Path, symbol: str, days: int) -> tuple[list[dict[str, Any]], str]:
    stem = str(symbol or "").strip().upper().replace(".", "_").replace("-", "_")
    candidates = [
        _kline_cache_path(root, symbol, "1d", days, 0),
        _kline_cache_path(root, symbol, "1d", 0, days),
        _kline_cache_path(root, symbol, "1d", 180, 0),
        _kline_cache_path(root, symbol, "1d", 260, 0),
        _kline_cache_path(root, symbol, "1d", 365, 0),
    ]
    candidates.extend(sorted((root / "data" / "klines").glob(f"{stem}__1d__*.json")))
    best: tuple[list[dict[str, Any]], str] = ([], str(candidates[0]))
    for path in candidates:
        raw = _read_json(path, {}) or {}
        items = raw.get("items") if isinstance(raw, dict) else None
        if not isinstance(items, list) or not items:
            continue
        bars: list[dict[str, Any]] = []
        for row in items:
            if not isinstance(row, dict):
                continue
            try:
                close = float(row.get("close", 0.0) or 0.0)
                bars.append(
                    {
                        "date": _parse_bar_dt(row.get("date")),
                        "open": float(row.get("open", close) or close),
                        "high": float(row.get("high", close) or close),
                        "low": float(row.get("low", close) or close),
                        "close": close,
                        "volume": float(row.get("volume", 0.0) or 0.0),
                    }
                )
            except Exception:
                continue
        bars = [b for b in bars if b.get("close", 0.0) > 0]
        bars.sort(key=lambda x: x["date"])
        if len(bars) > len(best[0]):
            best = (bars, str(path))
    return best


def _sma(values: list[float], n: int) -> float | None:
    n = max(1, int(n))
    if len(values) < n:
        return None
    return sum(values[-n:]) / n


def _rsi(values: list[float], n: int = 14) -> float | None:
    if len(values) <= n:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(len(values) - n, len(values)):
        chg = values[i] - values[i - 1]
        if chg >= 0:
            gains += chg
        else:
            losses -= chg
    if losses <= 0:
        return 100.0
    rs = gains / losses
    return 100.0 - (100.0 / (1.0 + rs))


def _trend_signal_from_closes(closes: list[float], strategy: dict[str, Any]) -> dict[str, Any]:
    if len(closes) < max(60, _safe_int(strategy.get("trend_slow_ma"), 50)):
        return {"action": "skip", "reason": "insufficient_daily_bars", "score": 0}
    last = closes[-1]
    prev = closes[-2] if len(closes) >= 2 else closes[-1]
    fast_n = _safe_int(strategy.get("trend_fast_ma"), 20)
    slow_n = _safe_int(strategy.get("trend_slow_ma"), 50)
    long_n = _safe_int(strategy.get("long_ma"), 200)
    fast = _sma(closes, fast_n)
    slow = _sma(closes, slow_n)
    long_ma = _sma(closes, long_n)
    rsi = _rsi(closes, 14)
    score = 0
    reasons: list[str] = []
    if fast is not None and last > fast:
        score += 1
        reasons.append(f"price_above_ma{fast_n}")
    if fast is not None and slow is not None and fast > slow:
        score += 1
        reasons.append(f"ma{fast_n}_above_ma{slow_n}")
    if long_ma is not None and last > long_ma:
        score += 1
        reasons.append(f"price_above_ma{long_n}")
    if last > prev:
        score += 1
        reasons.append("daily_momentum_positive")
    if rsi is not None and 45 <= rsi <= 72:
        score += 1
        reasons.append("rsi_not_extreme")
    fast_gap = (last - fast) / fast if fast else 0.0
    slow_gap = (last - slow) / slow if slow else 0.0
    if slow_gap < _safe_float(strategy.get("min_price_above_slow_ma_pct"), 0.0):
        return {"action": "skip", "reason": "below_slow_ma_threshold", "score": score, "reasons": reasons}
    if fast_gap > _safe_float(strategy.get("max_price_above_fast_ma_pct"), 0.12):
        return {"action": "watch", "reason": "extended_above_fast_ma", "score": score, "reasons": reasons}
    variant = normalize_swing_strategy_variant(strategy.get("strategy_variant"))
    if variant == "swing_pullback_call":
        if fast is None or slow is None or last < slow:
            return {"action": "watch", "reason": "pullback_trend_not_confirmed", "score": score, "reasons": reasons}
        if fast_gap > min(_safe_float(strategy.get("max_price_above_fast_ma_pct"), 0.06), 0.07):
            return {"action": "watch", "reason": "pullback_wait_for_cooldown", "score": score, "reasons": reasons}
        if rsi is not None and rsi > 68:
            return {"action": "watch", "reason": "pullback_rsi_too_hot", "score": score, "reasons": reasons}
    elif variant == "swing_breakout_call":
        lookback = 20
        if len(closes) <= lookback or last < max(closes[-lookback - 1 : -1]):
            return {"action": "watch", "reason": "breakout_not_confirmed", "score": score, "reasons": reasons}
    elif variant == "swing_event_filtered_call":
        if rsi is not None and rsi > 70:
            return {"action": "watch", "reason": "event_filtered_rsi_too_hot", "score": score, "reasons": reasons}
    min_score = _safe_int(strategy.get("min_trend_score"), 3)
    return {
        "action": "candidate_long_call" if score >= min_score else "watch",
        "reason": "trend_candidate" if score >= min_score else "trend_score_low",
        "score": score,
        "reasons": reasons,
        "rsi14": rsi,
        "fast_gap": fast_gap,
        "slow_gap": slow_gap,
    }


def _hist_vol(closes: list[float], lookback: int = 20) -> float:
    if len(closes) < lookback + 1:
        return 0.35
    returns: list[float] = []
    for a, b in zip(closes[-lookback - 1 : -1], closes[-lookback:]):
        if a > 0 and b > 0:
            returns.append(math.log(b / a))
    if len(returns) < 2:
        return 0.35
    avg = sum(returns) / len(returns)
    var = sum((x - avg) ** 2 for x in returns) / max(1, len(returns) - 1)
    return max(0.12, min(1.2, math.sqrt(var) * math.sqrt(252.0)))


def _normal_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _black_scholes_call(spot: float, strike: float, dte: int, vol: float, rate: float = 0.045) -> float:
    if spot <= 0 or strike <= 0:
        return 0.0
    t = max(1.0 / 365.0, float(dte) / 365.0)
    sigma = max(0.05, min(2.0, float(vol)))
    d1 = (math.log(spot / strike) + (rate + 0.5 * sigma * sigma) * t) / (sigma * math.sqrt(t))
    d2 = d1 - sigma * math.sqrt(t)
    return max(0.01, spot * _normal_cdf(d1) - strike * math.exp(-rate * t) * _normal_cdf(d2))


def _sim_option_half_spread_pct(strategy: dict[str, Any], dte: int) -> float:
    configured = _safe_float(strategy.get("max_bid_ask_spread_pct"), 0.18)
    dte_adj = 0.08 if int(dte) <= 45 else 0.06
    return max(0.015, min(0.30, max(configured * 0.45, dte_adj)))


def _sim_option_slippage_pct(strategy: dict[str, Any]) -> float:
    return max(0.0, min(0.12, _safe_float(strategy.get("sim_slippage_pct"), 0.02)))


def _sim_option_buy_price(mid: float, strategy: dict[str, Any], dte: int) -> float:
    if mid <= 0:
        return 0.0
    return max(0.01, mid * (1.0 + _sim_option_half_spread_pct(strategy, dte) + _sim_option_slippage_pct(strategy)))


def _sim_option_sell_price(mid: float, strategy: dict[str, Any], dte: int) -> float:
    if mid <= 0:
        return 0.0
    return max(0.01, mid * (1.0 - _sim_option_half_spread_pct(strategy, dte) - _sim_option_slippage_pct(strategy)))


def _sim_spread_half_spread_pct(strategy: dict[str, Any], dte: int) -> float:
    configured = _safe_float(strategy.get("max_bid_ask_spread_pct"), 0.18)
    dte_adj = 0.035 if int(dte) <= 45 else 0.025
    return max(0.01, min(0.12, max(configured * 0.20, dte_adj)))


def _sim_spread_slippage_pct(strategy: dict[str, Any]) -> float:
    return max(0.0, min(0.04, _safe_float(strategy.get("sim_spread_slippage_pct"), 0.006)))


def _sim_spread_buy_price(mid: float, strategy: dict[str, Any], dte: int) -> float:
    if mid <= 0:
        return 0.0
    return max(0.01, mid * (1.0 + _sim_spread_half_spread_pct(strategy, dte) + _sim_spread_slippage_pct(strategy)))


def _sim_spread_sell_price(mid: float, strategy: dict[str, Any], dte: int) -> float:
    if mid <= 0:
        return 0.0
    return max(0.0, mid * (1.0 - _sim_spread_half_spread_pct(strategy, dte) - _sim_spread_slippage_pct(strategy)))


def _compute_trade_stats(pnls: list[float], trade_returns: list[float], trade_details: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    total = round(sum(pnls), 2)
    premium = sum(abs(p / r) for p, r in zip(pnls, trade_returns) if abs(r) > 1e-9)
    entry_costs = [
        _safe_float(row.get("estimated_entry_premium"), 0.0)
        for row in (trade_details or [])
        if _safe_float(row.get("estimated_entry_premium"), 0.0) > 0
    ]
    total_entry_debit = sum(entry_costs)
    avg_entry_debit = total_entry_debit / len(entry_costs) if entry_costs else 0.0
    daily_pnl: dict[str, float] = {}
    daily_debit: dict[str, float] = {}
    for row in trade_details or []:
        day = str(row.get("exit_date") or row.get("entry_date") or "")[:10] or "unknown"
        daily_pnl[day] = daily_pnl.get(day, 0.0) + _safe_float(row.get("pnl_usd", row.get("pnl")), 0.0)
        daily_debit[day] = daily_debit.get(day, 0.0) + _safe_float(row.get("estimated_entry_premium"), 0.0)
    min_daily_debit = max(MIN_DAILY_RETURN_DEBIT_USD, avg_entry_debit * 0.01)
    daily_returns = [(daily_pnl.get(day, 0.0) / debit * 100.0) for day, debit in daily_debit.items() if debit >= min_daily_debit]
    skipped_daily_returns = sum(1 for day, debit in daily_debit.items() if debit < min_daily_debit and daily_pnl.get(day, 0.0) != 0.0)
    daily_pnl_series = [
        {
            "date": day,
            "pnl_usd": round(daily_pnl.get(day, 0.0), 4),
            "entry_debit_usd": round(daily_debit.get(day, 0.0), 4) if daily_debit.get(day, 0.0) > 0 else None,
            "return_pct": round((daily_pnl.get(day, 0.0) / daily_debit[day]) * 100.0, 4)
            if daily_debit.get(day, 0.0) >= min_daily_debit
            else None,
        }
        for day in sorted(set(daily_pnl.keys()) | set(daily_debit.keys()))
    ]
    equity = 0.0
    peak = 0.0
    max_dd = 0.0
    max_loss = 0.0
    consec = 0
    max_consec = 0
    for pnl in pnls:
        equity += pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        max_loss = min(max_loss, pnl)
        if pnl < 0:
            consec += 1
            max_consec = max(max_consec, consec)
        else:
            consec = 0
    closed = len(pnls)
    wins = sum(1 for p in pnls if p > 0)
    cost_turnover = round((total / premium * 100.0), 2) if premium > 0 else None
    metrics = {
        "realized_pnl": total,
        "return_pct": cost_turnover,
        "cost_turnover_return_pct": cost_turnover,
        "capital_return_pct": round((total / avg_entry_debit * 100.0), 2) if avg_entry_debit > 0 else None,
        "avg_daily_return_pct": round(mean(daily_returns), 2) if daily_returns else None,
        "total_entry_debit_usd": round(total_entry_debit or premium, 2) if (total_entry_debit or premium) > 0 else 0.0,
        "avg_entry_debit_usd": round(avg_entry_debit, 2) if avg_entry_debit > 0 else None,
        "entry_count_for_return": len(entry_costs) if entry_costs else closed,
        "daily_return_days": len(daily_returns),
        "daily_return_skipped_low_debit_days": skipped_daily_returns,
        "daily_return_min_debit_usd": round(min_daily_debit, 2) if (entry_costs or premium > 0) else None,
        "daily_pnl_series": daily_pnl_series,
        "daily_pnl_series_count": len(daily_pnl_series),
        "return_pct_source": "cost_turnover_return_pct",
        "win_rate_pct": round(wins / closed * 100.0, 2) if closed else 0.0,
        "closed_trades": closed,
        "max_drawdown_usd": round(max_dd, 2),
        "max_daily_loss_usd": round(max_loss, 2),
        "max_consecutive_losses": max_consec,
    }
    metrics.update(_pnl_distribution_metrics(pnls, total_entry_debit=metrics.get("total_entry_debit_usd")))
    return metrics


def _bump_count(counts: dict[str, int], key: Any, amount: int = 1) -> None:
    raw = str(key or "").strip() or "unknown"
    counts[raw] = counts.get(raw, 0) + int(amount)


def _dominant_count_key(counts: dict[str, int]) -> str | None:
    if not counts:
        return None
    return max(counts.items(), key=lambda item: (item[1], item[0]))[0]


def _top_count_items(counts: dict[str, int], limit: int = 5) -> list[dict[str, Any]]:
    return [
        {"reason": key, "count": value}
        for key, value in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[: max(1, int(limit))]
        if value > 0
    ]


def _compact_signal_snapshot(signal: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(signal, dict):
        return {}
    out: dict[str, Any] = {
        "action": signal.get("action"),
        "reason": signal.get("reason"),
        "score": signal.get("score"),
    }
    for key in ("rsi14", "fast_gap", "slow_gap"):
        value = signal.get(key)
        if isinstance(value, (int, float)) and math.isfinite(float(value)):
            out[key] = round(float(value), 4)
    reasons = signal.get("reasons")
    if isinstance(reasons, list):
        out["reasons"] = [str(x) for x in reasons[:6]]
    return out


def _stock_swing_adjustment_suggestions(
    *,
    strategy: dict[str, Any],
    risk: dict[str, Any],
    metrics: dict[str, Any],
) -> list[dict[str, Any]]:
    suggestions: list[dict[str, Any]] = []
    no_trade_counts = metrics.get("no_trade_reason_counts") if isinstance(metrics.get("no_trade_reason_counts"), dict) else {}
    signal_counts = metrics.get("signal_reason_counts") if isinstance(metrics.get("signal_reason_counts"), dict) else {}
    primary = str(metrics.get("primary_no_trade_reason") or "")
    closed = _safe_int(metrics.get("closed_trades"), 0)

    def add(code: str, title: str, reason: str, patch: dict[str, Any] | None = None, caution: str = "") -> None:
        if any(item.get("code") == code for item in suggestions):
            return
        row: dict[str, Any] = {"code": code, "title": title, "reason": reason}
        if patch:
            row["suggested_patch"] = patch
        if caution:
            row["caution"] = caution
        suggestions.append(row)

    if no_trade_counts.get("insufficient_daily_bars") or primary == "insufficient_daily_bars":
        add(
            "fetch_or_reduce_stock_pool",
            "先补股票池日线缓存",
            "有股票没有足够日线，验证无法判断趋势信号。",
            caution="优先点击补K线；若个别股票长期缺数据，再从股票池移除。",
        )

    if closed <= 0 and (primary == "no_entry_signal" or signal_counts.get("trend_score_low")):
        current_score = max(1, _safe_int(strategy.get("min_trend_score"), 3))
        if current_score > 2:
            suggested_score = 4 if current_score > 5 else current_score - 1
            add(
                "lower_min_trend_score",
                "放宽趋势分门槛",
                "多数股票没有达到入场趋势分，候选会长期无交易。",
                {"strategy": {"min_trend_score": suggested_score}},
                "降低趋势分会增加交易频率，也会引入更弱趋势的入场。",
            )
        else:
            add(
                "expand_stock_pool_or_wait",
                "扩大股票池或等待趋势形成",
                "趋势分已经较低，继续放宽会明显降低信号质量。",
                caution="建议先增加高流动性股票，或等待日线趋势更清晰。",
            )

    if closed <= 0 and signal_counts.get("below_slow_ma_threshold"):
        current_min = _safe_float(strategy.get("min_price_above_slow_ma_pct"), 0.0)
        patch = {"strategy": {"min_price_above_slow_ma_pct": max(0.0, round(current_min - 0.01, 4))}} if current_min > 0 else None
        add(
            "review_slow_ma_filter",
            "检查慢线过滤是否过严",
            "大量样本没有站稳慢线，说明当前市场或股票池不符合趋势买入 Call 条件。",
            patch,
            "如果价格在慢线下方，直接放宽可能变成逆势买入；更稳妥是等待或换成回调策略。",
        )

    if closed <= 0 and (signal_counts.get("extended_above_fast_ma") or signal_counts.get("pullback_wait_for_cooldown")):
        current_gap = _safe_float(strategy.get("max_price_above_fast_ma_pct"), 0.12)
        add(
            "relax_fast_ma_extension",
            "略放宽距快线偏离限制",
            "有些股票趋势足够强，但因为离快线太远被过滤。",
            {"strategy": {"max_price_above_fast_ma_pct": round(min(0.18, max(current_gap + 0.02, current_gap * 1.2)), 4)}},
            "放宽后可能追高，建议配合更严格止损或更小仓位。",
        )

    if closed <= 0 and signal_counts.get("breakout_not_confirmed"):
        add(
            "use_trend_or_pullback_variant",
            "突破策略信号不足时切回趋势/回调",
            "突破策略只在近期新高确认后入场，样本里没有形成足够突破。",
            {"strategy": {"strategy_variant": "swing_trend_call"}},
            "切换策略后应重新验证，不要直接写入实盘。",
        )

    if no_trade_counts.get("premium_over_budget") or primary == "premium_over_budget" or _safe_int(metrics.get("budget_blocks"), 0) > 0:
        current_otm = _safe_float(strategy.get("fallback_otm_pct"), 0.03)
        current_dte = max(21, _safe_int(strategy.get("target_dte"), 90))
        add(
            "reduce_option_cost",
            "降低单笔权利金占用",
            "有入场信号，但理论权利金超过单笔预算。",
            {
                "strategy": {
                    "fallback_otm_pct": round(min(0.12, current_otm + 0.01), 4),
                    "target_dte": max(45, current_dte - 15),
                }
            },
            "更远 OTM 和更短 DTE 会降低成本，但也会降低胜率或缩短容错时间。",
        )
        current_budget = _safe_float(risk.get("max_premium_per_order"), 800.0)
        add(
            "review_premium_budget",
            "确认单笔预算是否过低",
            "如果目标股票价格较高，Long Call 权利金可能天然高于当前预算。",
            {"risk": {"max_premium_per_order": round(min(current_budget * 1.25, current_budget + 300.0), 2)}},
            "提高预算会直接放大风险；更推荐后续加入 Call Debit Spread。",
        )

    if no_trade_counts.get("no_exit_before_window_end") or primary == "no_exit_before_window_end":
        current_exit = max(5, _safe_int(strategy.get("dte_exit_days"), 21))
        add(
            "tighten_time_exit",
            "缩短持有和退出窗口",
            "有入场但窗口内没有形成闭合交易，说明退出条件太慢或样本尾部未闭合。",
            {"strategy": {"dte_exit_days": min(current_exit + 7, 45)}},
            "中长线不宜过度频繁退出，调整后需要重新验证回撤和胜率。",
        )

    if closed <= 0 and not suggestions:
        add(
            "inspect_filters_manually",
            "人工检查趋势过滤组合",
            "本窗口没有闭合交易，但无法归因到单一过滤项。",
            caution="建议先查看逐股票诊断，再决定放宽趋势、预算或股票池。",
        )

    return suggestions[:6]


def _approx_stock_options_swing_backtest(
    candidate: dict[str, Any],
    *,
    root: Path,
    windows_days: list[int],
    data_quality: dict[str, Any],
) -> dict[str, Any]:
    live_config = data_quality.get("current_config") if isinstance(data_quality.get("current_config"), dict) else {}
    patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
    strategy = dict(live_config.get("strategy") if isinstance(live_config.get("strategy"), dict) else {})
    risk = dict(live_config.get("risk") if isinstance(live_config.get("risk"), dict) else {})
    if isinstance(patch.get("strategy"), dict):
        strategy.update(patch["strategy"])
    if isinstance(patch.get("risk"), dict):
        risk.update(patch["risk"])
    pool = _normalize_stock_pool(live_config)
    rows: list[dict[str, Any]] = []
    blockers: list[str] = []
    for days in windows_days:
        pnls: list[float] = []
        returns: list[float] = []
        symbols_checked = 0
        total_loaded_bars = 0
        max_loaded_bars = 0
        cache_paths: dict[str, str] = {}
        symbols_used: list[str] = []
        symbols_skipped: list[dict[str, Any]] = []
        symbols_no_trade: list[dict[str, Any]] = []
        trade_details: list[dict[str, Any]] = []
        no_trade_reason_counts: dict[str, int] = {}
        signal_reason_counts: dict[str, int] = {}
        entry_signals = 0
        accepted_entries = 0
        budget_blocks = 0
        open_without_exit = 0
        for symbol in pool:
            bars, cache_path = _load_cached_daily_bars(root, symbol, int(days))
            cache_paths[symbol] = cache_path
            min_bars = max(80, _safe_int(strategy.get("trend_slow_ma"), 50) + 20)
            if len(bars) < min_bars:
                _bump_count(no_trade_reason_counts, "insufficient_daily_bars")
                symbols_skipped.append(
                    {
                        "symbol": symbol,
                        "reason": "insufficient_daily_bars",
                        "bars": len(bars),
                        "required": min_bars,
                        "cache_path": cache_path,
                    }
                )
                continue
            symbols_checked += 1
            total_loaded_bars += len(bars)
            max_loaded_bars = max(max_loaded_bars, len(bars))
            symbols_used.append(symbol)
            closes = [float(b["close"]) for b in bars if float(b.get("close", 0.0)) > 0]
            symbol_signal_reason_counts: dict[str, int] = {}
            symbol_entry_signals = 0
            symbol_accepted_entries = 0
            symbol_budget_blocks = 0
            symbol_closed_trades = 0
            symbol_last_signal: dict[str, Any] = {}
            symbol_last_budget_block: dict[str, Any] = {}
            open_until_idx: int | None = None
            entry_price = 0.0
            entry_debit = 0.0
            entry_date: date | None = None
            warmup = max(60, _safe_int(strategy.get("trend_slow_ma"), 50))
            start_idx = max(warmup, len(bars) - int(days))
            for idx in range(start_idx, len(bars) - 1):
                current_closes = closes[: idx + 1]
                if open_until_idx is not None and idx <= open_until_idx:
                    continue
                signal = _trend_signal_from_closes(current_closes, strategy)
                symbol_last_signal = _compact_signal_snapshot(signal)
                if signal.get("action") != "candidate_long_call":
                    reason = str(signal.get("reason") or "no_entry_signal")
                    _bump_count(signal_reason_counts, reason)
                    _bump_count(symbol_signal_reason_counts, reason)
                    continue
                entry_signals += 1
                symbol_entry_signals += 1
                entry_spot = closes[idx]
                entry_price = entry_spot
                target_dte = max(21, _safe_int(strategy.get("target_dte"), 90))
                hold_days = max(5, min(target_dte, max(_safe_int(strategy.get("dte_exit_days"), 21), 45)))
                exit_idx = min(len(bars) - 1, idx + hold_days)
                strike = entry_spot * (1.0 + max(0.0, _safe_float(strategy.get("fallback_otm_pct"), 0.03)))
                iv = _hist_vol(current_closes, 20)
                structure_mode = str(strategy.get("mode") or "long_call").strip().lower()
                long_mid = _black_scholes_call(entry_spot, strike, target_dte, iv)
                long_entry_ask = _sim_option_buy_price(long_mid, strategy, target_dte)
                short_strike: float | None = None
                short_mid = 0.0
                short_entry_bid = 0.0
                spread_mid = 0.0
                entry_debit = long_entry_ask
                if structure_mode == "call_debit_spread":
                    width_pct = max(0.01, _safe_float(strategy.get("spread_width_pct"), 0.05))
                    short_strike = max(strike + 0.01, entry_spot * (1.0 + max(0.0, _safe_float(strategy.get("fallback_otm_pct"), 0.03)) + width_pct))
                    short_mid = _black_scholes_call(entry_spot, short_strike, target_dte, iv)
                    short_entry_bid = _sim_option_sell_price(short_mid, strategy, target_dte)
                    spread_mid = max(0.0, long_mid - short_mid)
                    entry_debit = _sim_spread_buy_price(spread_mid, strategy, target_dte)
                max_order_budget = _safe_float(risk.get("max_premium_per_order"), 800.0)
                budget_reason = "premium_over_budget"
                spread_width_value = max(0.0, (short_strike - strike) if short_strike is not None else 0.0)
                debit_to_width = (entry_debit / spread_width_value) if spread_width_value > 0 else None
                if structure_mode == "call_debit_spread":
                    spread_debit_limit = _safe_float(strategy.get("max_spread_debit"), 0.0)
                    if spread_debit_limit > 0:
                        max_order_budget = min(max_order_budget, spread_debit_limit)
                    max_debit_to_width = max(0.05, min(0.9, _safe_float(strategy.get("max_spread_debit_to_width_pct"), 0.45)))
                    if debit_to_width is None or debit_to_width > max_debit_to_width:
                        budget_reason = "spread_debit_too_high_vs_width"
                if entry_debit <= 0 or entry_debit * 100.0 > max_order_budget or budget_reason == "spread_debit_too_high_vs_width":
                    budget_blocks += 1
                    symbol_budget_blocks += 1
                    _bump_count(no_trade_reason_counts, budget_reason)
                    symbol_last_budget_block = {
                        "date": bars[idx]["date"].date().isoformat(),
                        "structure": structure_mode,
                        "reason": budget_reason,
                        "spot": round(entry_spot, 4),
                        "strike": round(strike, 4),
                        "short_strike": round(short_strike, 4) if short_strike is not None else None,
                        "spread_width": round(spread_width_value * 100.0, 2) if spread_width_value > 0 else None,
                        "debit_to_width_pct": round(debit_to_width * 100.0, 2) if debit_to_width is not None else None,
                        "max_debit_to_width_pct": round(_safe_float(strategy.get("max_spread_debit_to_width_pct"), 0.45) * 100.0, 2)
                        if structure_mode == "call_debit_spread"
                        else None,
                        "target_dte": target_dte,
                        "estimated_premium": round(entry_debit * 100.0, 2),
                        "long_mid": round(long_mid * 100.0, 2),
                        "short_mid": round(short_mid * 100.0, 2) if short_mid > 0 else None,
                        "spread_mid": round(spread_mid * 100.0, 2) if spread_mid > 0 else None,
                        "max_premium_per_order": round(max_order_budget, 2),
                    }
                    continue
                accepted_entries += 1
                symbol_accepted_entries += 1
                entry_date = bars[idx]["date"].date()
                stop_loss = -abs(_safe_float(strategy.get("stop_loss_pct"), 0.45))
                take_profit = abs(_safe_float(strategy.get("take_profit_pct"), 0.8))
                trend_exit_ma = _safe_int(strategy.get("trend_exit_below_ma"), 50)
                confirm = max(1, _safe_int(strategy.get("trend_exit_confirm_bars"), 2))
                min_stop_hold_days = (
                    max(0, _safe_int(strategy.get("spread_min_hold_days_before_stop"), 5))
                    if structure_mode == "call_debit_spread"
                    else 0
                )
                closed_this_entry = False
                entry_signal = _compact_signal_snapshot(signal)
                for j in range(idx + 1, exit_idx + 1):
                    remaining_dte = max(1, target_dte - (j - idx))
                    long_exit_mid = _black_scholes_call(closes[j], strike, remaining_dte, iv)
                    long_exit_bid = _sim_option_sell_price(long_exit_mid, strategy, remaining_dte)
                    short_exit_mid = 0.0
                    short_exit_ask = 0.0
                    if structure_mode == "call_debit_spread" and short_strike is not None:
                        short_exit_mid = _black_scholes_call(closes[j], short_strike, remaining_dte, iv)
                        short_exit_ask = _sim_option_buy_price(short_exit_mid, strategy, remaining_dte)
                        exit_spread_mid = max(0.0, long_exit_mid - short_exit_mid)
                        px = _sim_spread_sell_price(exit_spread_mid, strategy, remaining_dte)
                    else:
                        exit_spread_mid = 0.0
                        px = long_exit_bid
                    ret = (px - entry_debit) / entry_debit if entry_debit > 0 else 0.0
                    should_exit = False
                    exit_reason = ""
                    if not should_exit and trend_exit_ma > 0 and j + 1 >= trend_exit_ma + confirm:
                        recent = closes[: j + 1]
                        broken = True
                        for off in range(confirm):
                            end = len(recent) - off
                            ma = _sma(recent[:end], trend_exit_ma)
                            if ma is None or recent[end - 1] >= ma:
                                broken = False
                                break
                        if broken:
                            should_exit = True
                            exit_reason = "trend_exit"
                    if ret >= take_profit:
                        should_exit = True
                        exit_reason = "take_profit"
                    elif not should_exit and ret <= stop_loss and (j - idx) >= min_stop_hold_days:
                        should_exit = True
                        exit_reason = "stop_loss"
                    elif not should_exit and j == exit_idx:
                        should_exit = True
                        exit_reason = "time_exit"
                    if should_exit:
                        pnl = (px - entry_debit) * 100.0
                        pnls.append(round(pnl, 2))
                        returns.append(ret)
                        open_until_idx = j
                        symbol_closed_trades += 1
                        closed_this_entry = True
                        trade_details.append(
                            {
                                "symbol": symbol,
                                "entry_date": entry_date.isoformat() if entry_date else bars[idx]["date"].date().isoformat(),
                                "exit_date": bars[j]["date"].date().isoformat(),
                                "hold_days": j - idx,
                                "entry_spot": round(entry_spot, 4),
                                "exit_spot": round(closes[j], 4),
                                "strike": round(strike, 4),
                                "short_strike": round(short_strike, 4) if short_strike is not None else None,
                                "target_dte": target_dte,
                                "remaining_dte": remaining_dte,
                                "structure": structure_mode,
                                "estimated_entry_premium": round(entry_debit * 100.0, 2),
                                "estimated_exit_value": round(px * 100.0, 2),
                                "long_entry_mid": round(long_mid * 100.0, 2),
                                "short_entry_mid": round(short_mid * 100.0, 2) if short_mid > 0 else None,
                                "spread_entry_mid": round(spread_mid * 100.0, 2) if spread_mid > 0 else None,
                                "spread_exit_mid": round(exit_spread_mid * 100.0, 2) if exit_spread_mid > 0 else None,
                                "spread_width": round(spread_width_value * 100.0, 2) if spread_width_value > 0 else None,
                                "debit_to_width_pct": round(debit_to_width * 100.0, 2) if debit_to_width is not None else None,
                                "min_stop_hold_days": min_stop_hold_days if structure_mode == "call_debit_spread" else None,
                                "long_exit_mid": round(long_exit_mid * 100.0, 2),
                                "short_exit_mid": round(short_exit_mid * 100.0, 2) if short_exit_mid > 0 else None,
                                "pnl_usd": round(pnl, 2),
                                "return_pct": round(ret * 100.0, 2),
                                "exit_reason": exit_reason or "unknown",
                                "entry_signal": entry_signal,
                            }
                        )
                        break
                if not closed_this_entry:
                    open_without_exit += 1
            if symbol_closed_trades <= 0:
                primary_signal_reason = _dominant_count_key(symbol_signal_reason_counts)
                if symbol_entry_signals <= 0:
                    reason = "no_entry_signal"
                elif symbol_accepted_entries <= 0 and symbol_budget_blocks > 0:
                    reason = str(symbol_last_budget_block.get("reason") or "premium_over_budget")
                elif symbol_accepted_entries > 0:
                    reason = "no_exit_before_window_end"
                else:
                    reason = "no_accepted_entry"
                _bump_count(no_trade_reason_counts, reason)
                symbols_no_trade.append(
                    {
                        "symbol": symbol,
                        "reason": reason,
                        "primary_signal_reason": primary_signal_reason,
                        "signal_reason_counts": symbol_signal_reason_counts,
                        "last_signal": symbol_last_signal,
                        "last_budget_block": symbol_last_budget_block,
                        "entry_signals": symbol_entry_signals,
                        "accepted_entries": symbol_accepted_entries,
                        "budget_blocks": symbol_budget_blocks,
                    }
                )
        metrics = _compute_trade_stats(pnls, returns, trade_details)
        metrics.update(_pnl_distribution_metrics(pnls, days=int(days), total_entry_debit=metrics.get("total_entry_debit_usd")))
        coverage_pct = round(symbols_checked / max(1, len(pool)) * 100.0, 2)
        primary_no_trade_reason = ""
        primary_signal_reason = _dominant_count_key(signal_reason_counts)
        if _safe_int(metrics.get("closed_trades"), 0) <= 0:
            if symbols_checked <= 0:
                primary_no_trade_reason = "insufficient_daily_bars"
            elif entry_signals <= 0:
                primary_no_trade_reason = "no_entry_signal"
            elif accepted_entries <= 0 and budget_blocks > 0:
                primary_no_trade_reason = _dominant_count_key(no_trade_reason_counts) or "premium_over_budget"
            elif open_without_exit > 0:
                primary_no_trade_reason = "no_exit_before_window_end"
            else:
                primary_no_trade_reason = _dominant_count_key(no_trade_reason_counts) or "no_closed_trades"
        diagnostics = {
            "primary_no_trade_reason": primary_no_trade_reason,
            "primary_signal_reason": primary_signal_reason,
            "no_trade_reasons": _top_count_items(no_trade_reason_counts),
            "signal_reasons": _top_count_items(signal_reason_counts),
            "closed_trades": trade_details[:25],
            "symbols_insufficient_bars": symbols_skipped[:25],
            "symbols_no_trade": symbols_no_trade[:25],
        }
        suggestions = _stock_swing_adjustment_suggestions(strategy=strategy, risk=risk, metrics={**metrics, **diagnostics, "no_trade_reason_counts": no_trade_reason_counts, "signal_reason_counts": signal_reason_counts, "budget_blocks": budget_blocks})
        metrics.update(
            {
                "mode": "approx_option_path",
                "model": "daily_trend_signal_black_scholes_proxy_with_spread_slippage",
                "historical_underlying_data": "real_daily_kline_cache",
                "historical_underlying_coverage_pct": coverage_pct,
                "historical_underlying_total_bars": total_loaded_bars,
                "historical_underlying_max_bars_per_symbol": max_loaded_bars,
                "option_price_history": "not_available_proxy_pricing",
                "option_pricing_model": "black_scholes_proxy_with_bid_ask_spread_and_slippage",
                "validation_confidence": "rough_proxy",
                "symbols_checked": symbols_checked,
                "symbols_requested": len(pool),
                "symbols_used": symbols_used,
                "symbols_skipped": symbols_skipped,
                "symbols_no_trade": symbols_no_trade,
                "trade_details": trade_details,
                "cache_paths": cache_paths,
                "entry_signals": entry_signals,
                "accepted_entries": accepted_entries,
                "budget_blocks": budget_blocks,
                "open_without_exit": open_without_exit,
                "no_trade_reason_counts": no_trade_reason_counts,
                "signal_reason_counts": signal_reason_counts,
                "primary_no_trade_reason": primary_no_trade_reason,
                "primary_signal_reason": primary_signal_reason,
                "diagnostics": diagnostics,
                "suggested_adjustments": suggestions,
                "note": "粗略验证：用股票日线触发信号，并用历史波动率近似 IV 的 Black-Scholes Call/Call Debit Spread 路径估算期权盈亏，已加入买卖价差和滑点；不是真实期权历史成交回测。",
            }
        )
        rows.append({"days": int(days), "ok": True, "metrics": metrics})
        if symbols_checked <= 0:
            blockers.append(f"{days}d_no_daily_bars_for_stock_pool")
        elif _safe_int(metrics.get("closed_trades"), 0) <= 0:
            reason = primary_no_trade_reason or "no_closed_trades"
            blockers.append(f"{days}d_{reason}")
    ok_rows = [r for r in rows if r.get("ok") and isinstance(r.get("metrics"), dict)]
    avg_values = [
        _safe_float(r["metrics"].get("return_pct"), float("nan"))
        for r in ok_rows
        if r["metrics"].get("return_pct") is not None
    ]
    avg_values = [x for x in avg_values if math.isfinite(x)]
    avg_capital_values = _finite_metric_values(ok_rows, "capital_return_pct")
    avg_daily_values = _finite_metric_values(ok_rows, "avg_daily_return_pct")
    avg_cost_turnover_values = _finite_metric_values(ok_rows, "cost_turnover_return_pct")
    avg_trade_values = _finite_metric_values(ok_rows, "avg_trade_pnl_usd")
    avg_win_values = _finite_metric_values(ok_rows, "avg_win_usd")
    avg_loss_values = _finite_metric_values(ok_rows, "avg_loss_usd")
    payoff_values = _finite_metric_values(ok_rows, "payoff_ratio")
    profit_factor_values = _finite_metric_values(ok_rows, "profit_factor")
    trades_per_day_values = _finite_metric_values(ok_rows, "trades_per_day")
    min_closed = min((_safe_int(r["metrics"].get("closed_trades"), 0) for r in ok_rows), default=0)
    total_closed = sum((_safe_int(r["metrics"].get("closed_trades"), 0) for r in ok_rows))
    no_trade_windows = [
        _safe_int(r.get("days"), 0)
        for r in ok_rows
        if _safe_int(r["metrics"].get("closed_trades"), 0) <= 0
    ]
    worst_drawdown = min((_safe_float(r["metrics"].get("max_drawdown_usd"), 0.0) for r in ok_rows), default=0.0)
    worst_loss = min((_safe_float(r["metrics"].get("max_daily_loss_usd"), 0.0) for r in ok_rows), default=0.0)
    max_consec = max((_safe_int(r["metrics"].get("max_consecutive_losses"), 0) for r in ok_rows), default=0)
    avg_return = round(mean(avg_values), 4) if avg_values else None
    avg_capital_return = round(mean(avg_capital_values), 4) if avg_capital_values else None
    avg_daily_return = round(mean(avg_daily_values), 4) if avg_daily_values else None
    avg_cost_turnover = round(mean(avg_cost_turnover_values), 4) if avg_cost_turnover_values else avg_return
    requested_symbols = max(1, len(pool))
    checked_windows = [max(0, _safe_int(r["metrics"].get("symbols_checked"), 0)) for r in ok_rows]
    avg_coverage = round(mean([x / requested_symbols * 100.0 for x in checked_windows]), 2) if checked_windows else 0.0
    aggregate_no_trade_counts: dict[str, int] = {}
    aggregate_signal_counts: dict[str, int] = {}
    aggregate_suggestions: list[dict[str, Any]] = []
    aggregate_suggestion_codes: set[str] = set()
    for row in ok_rows:
        metrics = row["metrics"]
        counts = metrics.get("no_trade_reason_counts")
        if isinstance(counts, dict):
            for key, value in counts.items():
                _bump_count(aggregate_no_trade_counts, key, _safe_int(value, 0))
        signal_counts = metrics.get("signal_reason_counts")
        if isinstance(signal_counts, dict):
            for key, value in signal_counts.items():
                _bump_count(aggregate_signal_counts, key, _safe_int(value, 0))
        suggestions = metrics.get("suggested_adjustments")
        if isinstance(suggestions, list):
            for item in suggestions:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("code") or item.get("title") or "")
                if not code or code in aggregate_suggestion_codes:
                    continue
                aggregate_suggestion_codes.add(code)
                aggregate_suggestions.append(item)
    primary_no_trade_summary = _dominant_count_key(aggregate_no_trade_counts)
    confidence_level = "low"
    if avg_coverage >= 80.0 and total_closed >= max(3, len(ok_rows)):
        confidence_level = "medium"
    if avg_coverage >= 90.0 and total_closed >= 12 and min_closed >= 2:
        confidence_level = "medium_high"
    if min_closed <= 0:
        blockers.append("approx_no_closed_trades_in_at_least_one_window")
    if avg_return is None:
        blockers.append("approx_return_unavailable")
    elif avg_return <= 0:
        blockers.append("approx_non_positive_average_return_pct")
    if max_consec > 8:
        blockers.append("approx_too_many_consecutive_losses")
    return {
        "passed": not blockers,
        "instance": "stock_options_swing",
        "windows_days": list(windows_days),
        "summary": {
            "mode": "approx_option_backtest",
            "avg_return_pct": avg_return,
            "avg_cost_turnover_return_pct": avg_cost_turnover,
            "avg_capital_return_pct": avg_capital_return,
            "avg_daily_return_pct": avg_daily_return,
            "avg_trade_pnl_usd": round(mean(avg_trade_values), 4) if avg_trade_values else None,
            "avg_win_usd": round(mean(avg_win_values), 4) if avg_win_values else None,
            "avg_loss_usd": round(mean(avg_loss_values), 4) if avg_loss_values else None,
            "avg_payoff_ratio": round(mean(payoff_values), 4) if payoff_values else None,
            "avg_profit_factor": round(mean(profit_factor_values), 4) if profit_factor_values else None,
            "avg_trades_per_day": round(mean(trades_per_day_values), 4) if trades_per_day_values else None,
            "daily_pnl_series": _series_from_validation_rows(ok_rows),
            "min_closed_trades": min_closed,
            "total_closed_trades": total_closed,
            "no_trade_windows_days": no_trade_windows,
            "worst_drawdown_usd": worst_drawdown,
            "worst_daily_loss_usd": worst_loss,
            "max_consecutive_losses": max_consec,
            "model": "daily_trend_signal_black_scholes_proxy_with_spread_slippage",
            "historical_validation": {
                "underlying_history": "real_daily_kline_cache",
                "underlying_coverage_pct": avg_coverage,
                "option_price_history": "not_available",
                "option_pricing": "black_scholes_proxy_with_bid_ask_spread_and_slippage",
                "confidence_level": confidence_level,
                "note": "Uses real cached stock daily bars for signals and path, but option prices are theoretical proxies until historical option chains are available.",
            },
            "no_trade_reason_counts": aggregate_no_trade_counts,
            "signal_reason_counts": aggregate_signal_counts,
            "primary_no_trade_reason": primary_no_trade_summary,
            "suggested_adjustments": aggregate_suggestions[:6],
        },
        "rows": rows,
        "blockers": sorted(set(blockers)),
        "gate": {
            "research_only": True,
            "model": "approx_option_path",
            "underlying_history": "real_daily_kline_cache",
            "option_price_history": "not_available",
            "validation_confidence": confidence_level,
            "approval_allowed_with_force_only": True,
            "not_real_option_history": True,
        },
    }


def validate_candidate(
    candidate: dict[str, Any],
    *,
    instance: str,
    windows_days: list[int],
    kline: str,
    use_server_kline_cache: bool,
    rth_only: bool,
    backtest_runner: BacktestRunner | None = None,
    root: Path | None = None,
    data_quality: dict[str, Any] | None = None,
    validation_mode: str | None = None,
    walk_forward_config: dict[str, Any] | None = None,
    cost_model: dict[str, Any] | None = None,
    expiry_offset_days: int | None = None,
) -> dict[str, Any]:
    inst = normalize_instance(instance)
    effective_expiry_offset_days = (1 if inst == "1dte" else 0) if expiry_offset_days is None else int(expiry_offset_days)
    if inst == "stock_options_swing":
        return _approx_stock_options_swing_backtest(
            candidate,
            root=root or default_root(),
            windows_days=windows_days,
            data_quality=data_quality if isinstance(data_quality, dict) else {},
        )
    if (candidate.get("strategy_config") or {}).get("strategy_variant") == "oa_orb_credit_60m_0dte" and inst != "0dte":
        raise AgentStrategyLabError("credit_spread_only_supports_0dte")
    candidate_variant = str((candidate.get("strategy_config") or {}).get("strategy_variant") or "").strip().lower()
    if inst == "1dte" and str(validation_mode or "").strip().lower() in {"synthetic", "synthetic_proxy"}:
        return {
            "passed": False,
            "mode": "real_option_required_for_1dte",
            "summary": {"closed_trades": 0, "note": "1DTE 当前只允许使用到期日映射正确的真实期权报价验证。"},
            "blockers": ["1dte_synthetic_pricing_not_supported"],
            "gate": {
                "requires_real_option_history": True,
                "synthetic_proxy_allowed": False,
                "reason": "synthetic_option_pricer_is_same_day_expiry_only",
            },
        }
    if candidate_variant in {"iron_butterfly", "iron_condor"}:
        return {
            "passed": False,
            "mode": "four_leg_native_pending",
            "summary": {
                "closed_trades": 0,
                "note": "四腿原生回放引擎尚未启用，不能用单腿代理替代验证。",
            },
            "blockers": ["four_leg_native_validation_required"],
            "gate": {
                "research_only": True,
                "execution_model": f"{candidate_variant}_native_v1",
                "requires": ["same_timestamp_bid_ask_for_four_legs", "native_combo_order", "combo_position_reconciliation"],
            },
        }
    if inst == "1dte" or (candidate.get("strategy_config") or {}).get("strategy_variant") == "oa_orb_credit_60m_0dte" or str(validation_mode or "").strip().lower() in {
        "real_option_walk_forward",
        "real_option",
        "walk_forward_real_option",
    }:
        return _real_option_walk_forward_validation(
            candidate,
            root=root or default_root(),
            kline=kline,
            rth_only=rth_only,
            walk_forward_config=walk_forward_config,
            cost_model=cost_model,
            expiry_offset_days=effective_expiry_offset_days,
        )
    runner = backtest_runner or _default_backtest_runner
    strategy_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    symbol = str(strategy_config.get("symbol") or "QQQ.US").strip().upper() or "QQQ.US"
    rows: list[dict[str, Any]] = []
    blockers: list[str] = []
    for days in windows_days:
        request = {
            "symbol": symbol,
            "days": int(days),
            "periods": 0,
            "kline": kline,
            "use_server_kline_cache": bool(use_server_kline_cache),
            "rth_only": bool(rth_only),
            "strategy_config": strategy_config,
            "save_snapshot": False,
        }
        try:
            raw = runner(request)
            metrics = _metrics_from_backtest(raw if isinstance(raw, dict) else {})
            metrics.update(
                _pnl_distribution_metrics(
                    _trade_net_pnls(raw.get("trades") if isinstance(raw, dict) and isinstance(raw.get("trades"), list) else []),
                    total_fee=_safe_float(raw.get("total_fee") if isinstance(raw, dict) else None, 0.0),
                    days=int(days),
                    total_entry_debit=metrics.get("total_entry_debit_usd"),
                )
            )
            metrics["diagnostics"] = _intraday_diagnostics(candidate, metrics)
            scenario_breakdown = _gamma_pro_scenario_breakdown(candidate, metrics)
            if scenario_breakdown:
                metrics["scenario_breakdown"] = scenario_breakdown
            rows.append({"days": int(days), "ok": True, "request": request, "metrics": metrics})
        except Exception as exc:
            blockers.append(f"{days}d_backtest_failed:{exc}")
            rows.append({"days": int(days), "ok": False, "request": request, "error": str(exc)})

    ok_rows = [r for r in rows if r.get("ok") and isinstance(r.get("metrics"), dict)]
    avg_return_values = _finite_metric_values(ok_rows, "return_pct")
    avg_capital_return_values = _finite_metric_values(ok_rows, "capital_return_pct")
    avg_daily_return_values = _finite_metric_values(ok_rows, "avg_daily_return_pct")
    avg_cost_turnover_values = _finite_metric_values(ok_rows, "cost_turnover_return_pct")
    avg_trade_values = _finite_metric_values(ok_rows, "avg_trade_pnl_usd")
    avg_win_values = _finite_metric_values(ok_rows, "avg_win_usd")
    avg_loss_values = _finite_metric_values(ok_rows, "avg_loss_usd")
    payoff_values = _finite_metric_values(ok_rows, "payoff_ratio")
    profit_factor_values = _finite_metric_values(ok_rows, "profit_factor")
    trades_per_day_values = _finite_metric_values(ok_rows, "trades_per_day")
    min_closed = min((_safe_int(r["metrics"].get("closed_trades"), 0) for r in ok_rows), default=0)
    total_closed = sum((_safe_int(r["metrics"].get("closed_trades"), 0) for r in ok_rows))
    no_trade_windows = [
        _safe_int(r.get("days"), 0)
        for r in ok_rows
        if _safe_int(r["metrics"].get("closed_trades"), 0) <= 0
    ]
    worst_drawdown = min((_safe_float(r["metrics"].get("max_drawdown_usd"), 0.0) for r in ok_rows), default=0.0)
    worst_daily_loss = min((_safe_float(r["metrics"].get("max_daily_loss_usd"), 0.0) for r in ok_rows), default=0.0)
    max_consec = max((_safe_int(r["metrics"].get("max_consecutive_losses"), 0) for r in ok_rows), default=0)
    avg_return = round(mean(avg_return_values), 4) if avg_return_values else None
    avg_capital_return = round(mean(avg_capital_return_values), 4) if avg_capital_return_values else None
    avg_daily_return = round(mean(avg_daily_return_values), 4) if avg_daily_return_values else None
    avg_cost_turnover = round(mean(avg_cost_turnover_values), 4) if avg_cost_turnover_values else avg_return
    aggregate_no_trade_counts = _merge_count_dicts(ok_rows, "no_trade_reason_counts")
    aggregate_decision_counts = _merge_count_dicts(ok_rows, "decision_message_counts")
    primary_no_trade_summary = _dominant_count_key(aggregate_no_trade_counts) or ""
    aggregate_suggestions = _aggregate_adjustment_suggestions(ok_rows)
    gamma_pro_scenarios = _aggregate_gamma_pro_scenarios(ok_rows)
    parameter_matrix = _candidate_parameter_matrix(candidate, ok_rows)
    if len(ok_rows) != len(windows_days):
        blockers.append("not_all_validation_windows_completed")
    if min_closed <= 0:
        blockers.append("no_closed_trades_in_at_least_one_window")
    if avg_return is None or avg_return <= 0:
        blockers.append("non_positive_average_return_pct")
    if max_consec > 5:
        blockers.append("too_many_consecutive_losses")
    if worst_daily_loss < -500:
        blockers.append("max_daily_loss_breaches_default_gate")

    return {
        "passed": not blockers,
        "instance": inst,
        "windows_days": list(windows_days),
        "summary": {
            "avg_return_pct": avg_return,
            "avg_cost_turnover_return_pct": avg_cost_turnover,
            "avg_capital_return_pct": avg_capital_return,
            "avg_daily_return_pct": avg_daily_return,
            "avg_trade_pnl_usd": round(mean(avg_trade_values), 4) if avg_trade_values else None,
            "avg_win_usd": round(mean(avg_win_values), 4) if avg_win_values else None,
            "avg_loss_usd": round(mean(avg_loss_values), 4) if avg_loss_values else None,
            "avg_payoff_ratio": round(mean(payoff_values), 4) if payoff_values else None,
            "avg_profit_factor": round(mean(profit_factor_values), 4) if profit_factor_values else None,
            "avg_trades_per_day": round(mean(trades_per_day_values), 4) if trades_per_day_values else None,
            "daily_pnl_series": _series_from_validation_rows(ok_rows),
            "min_closed_trades": min_closed,
            "total_closed_trades": total_closed,
            "no_trade_windows_days": no_trade_windows,
            "worst_drawdown_usd": worst_drawdown,
            "worst_daily_loss_usd": worst_daily_loss,
            "max_consecutive_losses": max_consec,
            "primary_no_trade_reason": primary_no_trade_summary,
            "no_trade_reason_counts": aggregate_no_trade_counts,
            "decision_message_counts": aggregate_decision_counts,
            "suggested_adjustments": aggregate_suggestions,
            "scenario_breakdown": gamma_pro_scenarios,
            "parameter_matrix": parameter_matrix,
        },
        "rows": rows,
        "blockers": blockers,
        "gate": {
            "requires_all_windows": True,
            "min_closed_trades_per_window": 1,
            "avg_return_pct_gt": 0,
            "max_consecutive_losses_lte": 5,
            "max_daily_loss_usd_gte": -500,
        },
    }


def _load_runs(root: Path, owner_id: str | None = None) -> list[dict[str, Any]]:
    paths = [_runs_path(root, owner_id)]
    if _normalize_owner_id(owner_id):
        paths.append(_runs_path(root, None))
    legacy_rows = []
    for path in paths:
        data = _read_json(path, {}) or {}
        rows = data.get("runs", []) if isinstance(data, dict) else []
        if not isinstance(rows, list):
            rows = []
        filtered = [x for x in rows if isinstance(x, dict)]
        if filtered:
            legacy_rows = filtered
            break
    plan_rows = []
    if _normalize_owner_id(owner_id):
        for path in sorted((_runs_path(root, owner_id).parent / "plan_runs").glob("*.json")):
            row = _read_json(path, {})
            if isinstance(row, dict) and row.get("plan_origin") and row.get("owner_id") == _normalize_owner_id(owner_id):
                plan_rows.append(row)
    return legacy_rows + plan_rows


def _save_runs(root: Path, runs: list[dict[str, Any]], owner_id: str | None = None) -> None:
    rows = sorted((row for row in runs if not row.get("plan_origin")), key=lambda x: str(x.get("created_at") or ""))[-200:]
    _write_json_atomic(_runs_path(root, owner_id), {"schema": f"{LAB_SCHEMA_VERSION}.runs", "runs": rows})


def _save_changed_run(root: Path, run: dict[str, Any], runs: list[dict[str, Any]], owner_id: str | None) -> None:
    if run.get("plan_origin"):
        from api.services.strategy_plan_config_service import _write
        run_id = str(run.get("run_id") or "")
        if not re.fullmatch(r"asl[p]?_[a-z0-9]+", run_id) or run.get("owner_id") != _normalize_owner_id(owner_id):
            raise AgentStrategyLabError("strategy_plan_conflict:候选归属或记录标识无效。")
        _write(_runs_path(root, owner_id).parent / "plan_runs" / f"{run_id}.json", run)
    else:
        _save_runs(root, runs, owner_id)


def create_lab_run(
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    backtest_runner: BacktestRunner | None = None,
    progress_callback: Callable[[int, str, str], None] | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    payload = body if isinstance(body, dict) else {}
    inst = normalize_instance(payload.get("instance"))
    strategy_variant = normalize_lab_strategy_variant(payload.get("strategy_variant"))
    candidate_generator = normalize_candidate_generator(payload.get("candidate_generator"))
    research_dimension = normalize_research_dimension(payload.get("research_dimension"))
    windows = _normalize_validation_windows(payload.get("validation_windows_days"))
    max_candidates = max(1, min(10, _safe_int(payload.get("max_candidates"), 3)))
    kline = str(payload.get("kline") or "1m")
    if progress_callback:
        progress_callback(8, "data", "读取配置、决策日志和执行 ledger")
    data_quality = build_data_quality_report(
        root,
        inst,
        tail_limit=_safe_int(payload.get("tail_limit"), 200) or 200,
        owner_id=owner_id,
    )
    requested_validation_mode = str(payload.get("validation_mode") or "").strip().lower()
    real_option_offset = 1 if inst == "1dte" else 0
    _real_history, _real_history_days = _real_option_history(
        root, expiry_offset_days=real_option_offset
    ) if inst in {"0dte", "1dte"} else ({}, set())
    # The synthetic option pricer models same-session expiry (0DTE). 1DTE
    # must use real quotes and fail closed when those quotes are unavailable.
    real_option_validation = inst == "1dte" or (
        inst == "0dte"
        and (
            requested_validation_mode in {"real_option", "real_option_walk_forward", "walk_forward_real_option"}
            or (requested_validation_mode != "synthetic" and bool(_real_history_days))
        )
    )
    validation_mode = (
        "real_option_walk_forward"
        if real_option_validation
        else "synthetic_proxy" if requested_validation_mode == "synthetic" else None
    )
    walk_forward_config = payload.get("walk_forward") if isinstance(payload.get("walk_forward"), dict) else {}
    strategy_variant = normalize_strategy_variant_for_instance(inst, payload.get("strategy_variant"), strategy_variant)
    if strategy_variant in RESEARCH_ONLY_STRATEGY_VARIANTS | {"oa_orb_credit_60m_0dte"} and inst != "0dte":
        raise AgentStrategyLabError("unsupported_strategy_for_instance:oa_orb_60m_0dte 仅支持 0DTE 研究。")
    multi_strategy_variants = normalize_multi_strategy_variants(payload.get("multi_strategy_variants"))
    pro_protection_override = _normalize_lab_pro_protection_override(payload.get("strategy_config_override")) if inst == "0dte" else {}
    if pro_protection_override:
        live_config = data_quality.get("current_config") if isinstance(data_quality.get("current_config"), dict) else {}
        current_strategy = live_config.get("strategy_config") if isinstance(live_config.get("strategy_config"), dict) else {}
        data_quality = dict(data_quality)
        data_quality["current_config"] = {**live_config, "strategy_config": {**current_strategy, **pro_protection_override}}
    if progress_callback:
        progress_callback(18, "candidate_generation", "生成候选参数")
    if inst == "stock_options_swing":
        candidates = generate_stock_options_swing_candidates(
            data_quality,
            max_candidates=max_candidates,
            candidate_generator=candidate_generator,
            research_dimension=research_dimension,
            strategy_variant=strategy_variant,
        )
    else:
        candidates = generate_candidate_parameters(
            data_quality,
            max_candidates=max_candidates,
            strategy_variant=strategy_variant,
            candidate_generator=candidate_generator,
            research_dimension=research_dimension,
            multi_strategy_variants=multi_strategy_variants,
        )
    if pro_protection_override:
        for candidate in candidates:
            patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
            strategy_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
            candidate["strategy_config_patch"] = {**patch, **pro_protection_override}
            candidate["strategy_config"] = _known_strategy_config({**strategy_config, **pro_protection_override})
    total_candidates = max(1, len(candidates))
    for idx, candidate in enumerate(candidates):
        if progress_callback:
            progress_callback(
                22 + int(idx / total_candidates * 68),
                "validation",
                f"验证候选 {idx + 1}/{total_candidates}: {candidate.get('title') or candidate.get('candidate_id')}",
            )
        candidate["validation"] = validate_candidate(
            candidate,
            instance=inst,
            windows_days=windows,
            kline=kline,
            use_server_kline_cache=bool(payload.get("use_server_kline_cache", True)),
            rth_only=bool(payload.get("rth_only", True)),
            backtest_runner=backtest_runner,
            root=root,
            data_quality=data_quality,
            validation_mode=validation_mode,
            walk_forward_config=walk_forward_config,
        )
        if not data_quality.get("ok"):
            candidate["validation"]["passed"] = False
            candidate["validation"].setdefault("blockers", []).append("data_quality_error")
    if progress_callback:
        progress_callback(94, "finalizing", "写入 Lab 运行结果")

    correlation_heatmap = _candidate_correlation_heatmap(candidates)
    run = {
        "schema": LAB_SCHEMA_VERSION,
        "run_id": f"asl_{uuid4().hex[:16]}",
        "created_at": _now_iso(),
        "instance": inst,
        "owner_id": _normalize_owner_id(owner_id) or None,
        "status": "completed",
        "pipeline": [
            {"stage": "data", "label": "数据层", "status": "completed"},
            {
                "stage": "agent_research",
                "label": "智能体研究层",
                "status": "completed",
                "mode": "tradingagents_adapter" if candidate_generator == "tradingagents" else "deterministic_mvp",
            },
            {"stage": "parameter_generation", "label": "参数生成层", "status": "completed"},
            {"stage": "validation", "label": "确定性回测层", "status": "completed"},
            {"stage": "approval_gate", "label": "人工确认 / 自动审批闸门", "status": "waiting_for_human"},
            {"stage": "live_worker", "label": "QQQ 实盘 worker", "status": "not_touched"},
        ],
        "request": {
            "instance": inst,
            "owner_id": _normalize_owner_id(owner_id) or None,
            "strategy_variant": strategy_variant,
            "candidate_generator": candidate_generator,
            "research_dimension": research_dimension,
            "validation_windows_days": windows,
            "validation_mode": validation_mode or "synthetic_proxy",
            "walk_forward": walk_forward_config,
            "max_candidates": max_candidates,
            "kline": kline,
            "use_server_kline_cache": bool(payload.get("use_server_kline_cache", True)),
            "rth_only": bool(payload.get("rth_only", True)),
            **({"multi_strategy_variants": multi_strategy_variants} if strategy_variant == "multi_strategy" else {}),
            **({"strategy_config_override": pro_protection_override} if pro_protection_override else {}),
        },
        "data_quality": data_quality,
        "candidates": candidates,
        "strategy_diagnostics": {"correlation_heatmap": correlation_heatmap},
        "correlation_heatmap": correlation_heatmap,
        "disclaimer": "Agent Strategy Lab 只生成候选参数、运行真实期权或合成验证并等待审批；真实期权模式按滚动验证选择参数，最终 holdout 独立评估，不会直接下单。",
    }
    runs = _load_runs(root, owner_id)
    runs.append(run)
    _save_runs(root, runs, owner_id)
    if progress_callback:
        progress_callback(100, "done", "Lab 运行完成")
    return {"ok": True, "run": run}


def list_lab_runs(
    root: Path | None = None,
    instance: str | None = None,
    limit: int = 20,
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    rows = _load_runs(root, owner_id)
    if instance:
        inst = normalize_instance(instance)
        rows = [x for x in rows if str(x.get("instance") or "") == inst]
    rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    lim = max(1, min(100, int(limit)))
    return {"ok": True, "items": rows[:lim], "returned": min(len(rows), lim)}


def get_lab_run(run_id: str, root: Path | None = None, owner_id: str | None = None) -> dict[str, Any]:
    root = root or default_root()
    rid = str(run_id or "").strip()
    for run in _load_runs(root, owner_id):
        if str(run.get("run_id") or "") == rid:
            return {"ok": True, "run": run}
    raise AgentStrategyLabError("run_not_found")


def _real_option_history(
    root: Path,
    *,
    expiry_offset_days: int = 0,
) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], set[str]]:
    offset = int(expiry_offset_days)
    if offset < 0:
        raise ValueError("expiry_offset_days_must_be_non_negative")
    directory = root / "data" / "qqq_0dte" / "real_option_history"
    history: dict[str, dict[str, list[dict[str, Any]]]] = {}
    if offset == 0:
        for path in sorted(directory.glob("*__QQQ_US__0dte__1m.json")) if directory.exists() else []:
            payload = _read_json(path, {}) or {}
            meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
            expiry = str(meta.get("expiry") or path.name[:10])
            symbols = payload.get("symbols") if isinstance(payload.get("symbols"), dict) else {}
            history[expiry] = {
                str(symbol).upper(): [row for row in bars if isinstance(row, dict)]
                for symbol, bars in symbols.items()
                if isinstance(bars, list)
            }
    # New sessions are collected into the local quote database.  A complete
    # local day replaces the archived JSON day so a validation window never
    # silently mixes two sources for the same expiry.  JSON remains the
    # fallback for dates that the local collector did not capture.
    try:
        from api.services.qqq_0dte_option_history import load_local_option_history

        local_history, _local_meta = load_local_option_history(
            root, underlying="QQQ.US", expiry_offset_days=offset
        )
    except Exception:
        local_history = {}
    for expiry, symbols in local_history.items():
        if symbols:
            history[expiry] = symbols
    return history, set(history)


def _real_option_history_source_details(root: Path, *, expiry_offset_days: int = 0) -> dict[str, Any]:
    """Describe which persisted source supplies each real-option day."""

    directory = root / "data" / "qqq_0dte" / "real_option_history"
    offset = int(expiry_offset_days)
    cloud_days = {
        path.name[:10]
        for path in directory.glob("*__QQQ_US__0dte__1m.json")
        if len(path.name) >= 10
    } if directory.exists() and offset == 0 else set()
    local_meta: dict[str, Any] = {}
    try:
        from api.services.qqq_0dte_option_history import local_option_history_summary

        local_meta = local_option_history_summary(
            root, underlying="QQQ.US", expiry_offset_days=offset
        )
    except Exception:
        local_meta = {}
    local_days = set()
    for item in local_meta.get("files") if isinstance(local_meta.get("files"), list) else []:
        if isinstance(item, dict) and str(item.get("expiry") or ""):
            local_days.add(str(item.get("expiry"))[:10])
    if local_days and cloud_days:
        source = "local_quote_db_primary+cloud_archive_fallback"
    elif local_days:
        source = "local_quote_db_primary"
    elif cloud_days:
        source = "cloud_archive"
    else:
        source = None
    return {
        "source": source,
        "expiry_offset_days": offset,
        "cloud_archive_days": len(cloud_days),
        "local_quote_db_days": len(local_days),
        "local_quote_db_path": local_meta.get("path"),
        "local_quote_db_start_date": local_meta.get("start_date"),
        "local_quote_db_end_date": local_meta.get("end_date"),
        "local_quote_db_stale_bar_count": _safe_int(local_meta.get("stale_bar_count"), 0),
        "day_source_rule": (
            "local_quote_db_overrides_same_day_cloud_archive; cloud_archive_fills_missing_days"
            if offset == 0
            else "local_quote_db_only; expiry equals signal day plus US trading-session offset"
        ),
    }


def _expiry_for_signal_day(signal_at: str, *, expiry_offset_days: int) -> str | None:
    """Resolve a signal timestamp to its expiry session using the shared calendar."""

    try:
        signal_day = date.fromisoformat(str(signal_at)[:10])
    except (TypeError, ValueError):
        return None
    from api.services.qqq_0dte_option_history import shift_us_trading_day

    return shift_us_trading_day(signal_day, int(expiry_offset_days)).isoformat()


def _parse_replay_datetime(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except Exception:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _option_execution_price(bar: dict[str, Any], *, action: str) -> tuple[float, str]:
    quote_keys = ("ask", "ask_close") if action == "buy" else ("bid", "bid_close")
    for key in quote_keys:
        price = _safe_float(bar.get(key), 0.0)
        if price > 0:
            return price, key
    for key in ("open", "close", "last_close"):
        price = _safe_float(bar.get(key), 0.0)
        if price > 0:
            return price, f"{key}_fallback"
    return 0.0, "missing"


def _real_option_fill_detail(
    bars: list[dict[str, Any]],
    signal_at: str,
    *,
    action: str,
    max_latency_minutes: int = REAL_OPTION_MAX_FILL_LATENCY_MINUTES,
    not_after_at: str | None = None,
) -> dict[str, Any] | None:
    signal_dt = _parse_replay_datetime(signal_at)
    if signal_dt is None:
        return None
    latest_dt = signal_dt + timedelta(minutes=max(0, int(max_latency_minutes)))
    explicit_deadline = _parse_replay_datetime(not_after_at)
    if explicit_deadline is not None:
        latest_dt = min(latest_dt, explicit_deadline)
    for bar in sorted(bars, key=lambda item: str(item.get("date") or "")):
        bar_dt = _parse_replay_datetime(bar.get("date"))
        if bar_dt is None or bar_dt.astimezone(timezone.utc) <= signal_dt.astimezone(timezone.utc):
            continue
        if _safe_int(bar.get("stale"), 0) > 0:
            continue
        if bar_dt.astimezone(timezone.utc) > latest_dt.astimezone(timezone.utc):
            break
        price, source = _option_execution_price(bar, action=action)
        if price > 0:
            return {
                "price": price,
                "filled_at": bar_dt.isoformat(),
                "price_source": source,
                "latency_seconds": int((bar_dt.astimezone(timezone.utc) - signal_dt.astimezone(timezone.utc)).total_seconds()),
            }
    return None


def _real_option_fill(bars: list[dict[str, Any]], signal_at: str) -> tuple[float | None, str | None]:
    detail = _real_option_fill_detail(bars, signal_at, action="buy")
    if detail:
        return _safe_float(detail.get("price"), 0.0), str(detail.get("filled_at") or "") or None
    return None, None


def _option_path_gap_minutes(bars: list[dict[str, Any]], start_at: str, end_at: str) -> float | None:
    start_dt = _parse_replay_datetime(start_at)
    end_dt = _parse_replay_datetime(end_at)
    if start_dt is None or end_dt is None or end_dt <= start_dt:
        return 0.0
    timestamps = [
        parsed
        for bar in bars
        if (parsed := _parse_replay_datetime(bar.get("date"))) is not None and start_dt <= parsed <= end_dt
    ]
    if not timestamps:
        return None
    timestamps.sort()
    largest = max((timestamps[0] - start_dt).total_seconds() / 60.0, (end_dt - timestamps[-1]).total_seconds() / 60.0)
    for previous, current in zip(timestamps, timestamps[1:]):
        largest = max(largest, (current - previous).total_seconds() / 60.0)
    return max(0.0, largest)


def _dual_real_exit(
    bars: list[dict[str, Any]],
    entry_at: str,
    until_at: str,
    entry_price: float,
    position: dict[str, Any],
    strategy_config: dict[str, Any],
) -> tuple[float, str, str, str, str] | None:
    if entry_price <= 0:
        return None
    strategy = strategy_config.get("strategy") if isinstance(strategy_config.get("strategy"), dict) else strategy_config
    variant = str(strategy.get("strategy_variant") or "").lower()
    stop_loss = _safe_float(strategy.get("gamma_pro_hard_stop_loss_pct"), 0.0) if "gamma_pro" in variant else 0.0
    take_profit = _safe_float(strategy.get("gamma_pro_take_profit_return"), 0.0) if "gamma_pro" in variant else 0.0
    if "gamma" in variant and not stop_loss:
        stop_loss = _safe_float(strategy.get("gamma_hard_stop_loss_pct"), 0.0)
        take_profit = _safe_float(strategy.get("gamma_take_profit_min_return"), 0.0)
    leg_key = str(position.get("key") or "").lower()
    if "double_strangle" in variant:
        stop_loss = _safe_float(strategy.get("double_strangle_single_leg_stop_loss_pct"), 0.0)
        if "short" in leg_key:
            take_profit = _safe_float(
                strategy.get("double_strangle_call_short_leg_take_profit_pct") if "call" in leg_key else strategy.get("double_strangle_put_short_leg_take_profit_pct"),
                0.0,
            )
        else:
            take_profit = _safe_float(
                strategy.get("double_strangle_call_long_leg_take_profit_pct") if "call" in leg_key else strategy.get("double_strangle_put_long_leg_take_profit_pct"),
                0.0,
            )
    elif "strangle" in variant:
        stop_loss = _safe_float(strategy.get("strangle_leg_stop_loss_pct"), 0.0)
        take_profit = _safe_float(strategy.get("strangle_long_leg_take_profit_pct"), 0.0)
    if not stop_loss:
        stop_loss = _safe_float(strategy.get("stop_loss_pct"), 0.0)
    if not take_profit:
        take_profit = _safe_float(strategy.get("take_profit_pct"), 0.0)
    trailing_enabled = bool(strategy.get("pro_trailing_profit_enabled"))
    trailing_activation = _safe_float(strategy.get("pro_trailing_activation_return"), 0.0)
    trailing_ratio = _safe_float(strategy.get("pro_trailing_drawdown_ratio"), 0.0)
    entry_dt = _parse_replay_datetime(entry_at)
    until_dt = _parse_replay_datetime(until_at)
    if entry_dt is None or until_dt is None:
        return None
    peak_return = 0.0
    for bar in sorted(bars, key=lambda item: str(item.get("date") or "")):
        bar_dt = _parse_replay_datetime(bar.get("date"))
        if bar_dt is None or bar_dt < entry_dt or bar_dt > until_dt:
            continue
        price = _safe_float(bar.get("close") or bar.get("last_close") or bar.get("open"), 0.0)
        if price <= 0:
            continue
        ret = (price - entry_price) / entry_price
        peak_return = max(peak_return, ret)
        reason = ""
        if stop_loss > 0 and ret <= -abs(stop_loss):
            reason = "real_stop_loss"
        elif take_profit > 0 and ret >= abs(take_profit):
            reason = "real_take_profit"
        elif trailing_enabled and peak_return >= trailing_activation and trailing_ratio > 0 and ret <= peak_return * (1 - trailing_ratio):
            reason = "real_profit_drawdown"
        if not reason:
            continue
        # Price conditions become known at this minute's close, therefore the
        # executable price is the following available minute open/bid, never
        # this already-complete bar's close.
        fill = _real_option_fill_detail(
            bars,
            bar_dt.isoformat(),
            action="sell",
            not_after_at=(bar_dt + timedelta(minutes=REAL_OPTION_MAX_FILL_LATENCY_MINUTES)).isoformat(),
        )
        if fill is not None:
            return (
                _safe_float(fill.get("price"), 0.0),
                str(fill.get("filled_at") or ""),
                reason,
                bar_dt.isoformat(),
                str(fill.get("price_source") or "open_fallback"),
            )
    return None


def _dual_real_bundle_exit(
    positions: list[dict[str, Any]],
    history: dict[str, list[dict[str, Any]]],
    until_at: str,
    strategy_config: dict[str, Any],
) -> tuple[str, str] | None:
    """Reconfirm combo exits with all legs on the same real-option minute."""
    if len(positions) < 2:
        return None
    strategy = strategy_config.get("strategy") if isinstance(strategy_config.get("strategy"), dict) else strategy_config
    variant = str(strategy.get("strategy_variant") or "").lower()
    if "double_strangle" in variant:
        take_profit = _safe_float(strategy.get("double_strangle_combo_take_profit_pct"), 0.0)
        stop_loss = _safe_float(strategy.get("double_strangle_combo_stop_loss_pct"), 0.0)
    elif "strangle" in variant:
        take_profit = _safe_float(strategy.get("strangle_take_profit_return"), 0.0)
        stop_loss = _safe_float(strategy.get("strangle_stop_loss_return"), 0.0)
    else:
        return None
    if take_profit <= 0 and stop_loss <= 0:
        return None
    until_dt = _parse_replay_datetime(until_at)
    if until_dt is None:
        return None
    entry_total = sum(_safe_float(item.get("entry_price"), 0.0) for item in positions)
    if entry_total <= 0:
        return None
    price_by_symbol: dict[str, dict[datetime, float]] = {}
    for position in positions:
        by_time: dict[datetime, float] = {}
        for bar in history.get(str(position.get("symbol") or ""), []):
            bar_dt = _parse_replay_datetime(bar.get("date"))
            price = _safe_float(bar.get("close") or bar.get("last_close") or bar.get("open"), 0.0)
            if bar_dt is not None and price > 0 and bar_dt <= until_dt:
                by_time[bar_dt] = price
        price_by_symbol[str(position.get("symbol") or "")] = by_time
    common_times = set.intersection(*(set(rows) for rows in price_by_symbol.values())) if price_by_symbol else set()
    start_dt = max((_parse_replay_datetime(item.get("entry_at")) for item in positions), default=None)
    if start_dt is None:
        return None
    for bar_dt in sorted(item for item in common_times if start_dt <= item <= until_dt):
        current_total = sum(price_by_symbol[str(item.get("symbol") or "")][bar_dt] for item in positions)
        combo_return = (current_total - entry_total) / entry_total
        if stop_loss > 0 and combo_return <= -abs(stop_loss):
            return bar_dt.isoformat(), "real_combo_stop_loss"
        if take_profit > 0 and combo_return >= abs(take_profit):
            return bar_dt.isoformat(), "real_combo_take_profit"
    return None


def _is_price_driven_exit_reason(reason: Any) -> bool:
    code = str(reason or "").strip().lower().split(":", 1)[0]
    return code in {
        "take_profit",
        "leg_take_profit",
        "strangle_take_profit",
        "stop_loss",
        "leg_stop_loss",
        "strangle_stop_loss",
        "trailing_profit",
        "profit_drawdown",
        "profit_retracement",
    }


def _dual_real_time_exit_at(entry_at: str, strategy_config: dict[str, Any]) -> str | None:
    strategy = strategy_config.get("strategy") if isinstance(strategy_config.get("strategy"), dict) else strategy_config
    variant = str(strategy.get("strategy_variant") or "").lower()
    max_hold = _safe_int(strategy.get("max_hold_minutes"), 0)
    force_close_field = "force_close_hhmm_et"
    if "gamma_pro" in variant:
        max_hold = _safe_int(strategy.get("gamma_pro_max_hold_minutes"), max_hold)
        force_close_field = "gamma_pro_force_close_hhmm_et"
    elif "gamma" in variant:
        max_hold = _safe_int(strategy.get("gamma_max_hold_minutes"), max_hold)
        force_close_field = "gamma_force_close_hhmm_et"
    elif "strangle" in variant:
        max_hold = _safe_int(strategy.get("strangle_max_hold_minutes"), max_hold)
        force_close_field = "strangle_force_close_hhmm_et"
    elif "reaction_zone" in variant:
        max_hold = _safe_int(strategy.get("reaction_zone_max_hold_minutes"), max_hold)
        force_close_field = "reaction_zone_force_close_hhmm_et"
    entry_dt = _parse_replay_datetime(entry_at)
    if entry_dt is None:
        return None
    candidates: list[datetime] = []
    if max_hold > 0:
        candidates.append(entry_dt + timedelta(minutes=max_hold))
    raw_force_close = str(strategy.get(force_close_field) or strategy.get("force_close_hhmm_et") or "").strip()
    try:
        force_time = datetime.strptime(raw_force_close, "%H:%M").time()
        local_entry = entry_dt.astimezone(NEW_YORK_TZ)
        force_close = datetime.combine(local_entry.date(), force_time, tzinfo=NEW_YORK_TZ)
        if force_close > local_entry:
            candidates.append(force_close)
    except ValueError:
        pass
    return min(candidates).isoformat() if candidates else None


def _real_option_symbol(expiry: str, right: str, strike: Any) -> str:
    try:
        strike_millis = int(round(float(strike) * 1000))
    except Exception:
        return ""
    compact = str(expiry).replace("-", "")
    if len(compact) != 8 or strike_millis <= 0:
        return ""
    return f"QQQ{compact[2:]}{'C' if str(right).lower().startswith('c') else 'P'}{strike_millis}.US"


def _real_option_coverage_context_days(history_days: set[str], warmup_days: int = 60) -> int:
    if not history_days:
        return max(1, int(warmup_days))
    try:
        first_day = date.fromisoformat(min(history_days))
    except ValueError:
        return max(1, int(warmup_days))
    return max(int(warmup_days), (datetime.now(timezone.utc).date() - first_day).days + 1 + int(warmup_days))


def _load_underlying_kline_cache(
    root: Path,
    symbol: str,
    kline: str,
    *,
    required_days: set[str] | None = None,
) -> tuple[Path | None, list[dict[str, Any]]]:
    stem = str(symbol or "QQQ.US").strip().upper().replace(".", "_").replace("-", "_")
    paths = list((root / "data" / "klines").glob(f"{stem}__{str(kline).lower()}__d*.json"))

    def cache_days(path: Path) -> int:
        try:
            return int(path.stem.rsplit("__d", 1)[1])
        except Exception:
            return 0

    if required_days and paths:
        normalized_days = {str(day)[:10] for day in required_days}

        def cache_score(path: Path) -> tuple[int, str, int]:
            payload = _read_json(path, {})
            items = payload.get("items") if isinstance(payload, dict) and isinstance(payload.get("items"), list) else []
            available_days = {
                str(row.get("date") or "")[:10]
                for row in items
                if isinstance(row, dict) and row.get("date")
            }
            return (
                len(available_days & normalized_days),
                max(available_days, default=""),
                cache_days(path),
            )

        path = max(paths, key=cache_score)
    else:
        path = max(paths, key=cache_days) if paths else None
    payload = _read_json(path, {}) if path else {}
    items = payload.get("items") if isinstance(payload, dict) and isinstance(payload.get("items"), list) else []
    return path, [row for row in items if isinstance(row, dict)]


def _underlying_kline_coverage(
    root: Path,
    symbol: str,
    kline: str,
    *,
    required_days: set[str] | None = None,
) -> tuple[dict[str, Any], set[str]]:
    path, items = _load_underlying_kline_cache(root, symbol, kline, required_days=required_days)
    rth_by_day: dict[str, list[datetime]] = {}
    for row in items:
        bar_dt = _parse_replay_datetime(row.get("date"))
        if bar_dt is None:
            continue
        local = bar_dt.astimezone(NEW_YORK_TZ)
        if local.weekday() >= 5 or (local.hour, local.minute) < (9, 30) or (local.hour, local.minute) >= (16, 0):
            continue
        rth_by_day.setdefault(local.date().isoformat(), []).append(local)
    complete_days: set[str] = set()
    largest_gap_by_day: dict[str, float] = {}
    for day, timestamps in rth_by_day.items():
        ordered = sorted(timestamps)
        largest_gap = max(
            [0.0, *[((later - earlier).total_seconds() / 60.0) for earlier, later in zip(ordered, ordered[1:])]],
        )
        largest_gap_by_day[day] = round(largest_gap, 2)
        # 390 is a full RTH session. A small provider delay is tolerated, but
        # a sparse day is not safe for minute-level signal reconstruction.
        if len(ordered) >= 360 and largest_gap <= REAL_OPTION_MAX_BAR_GAP_MINUTES:
            complete_days.add(day)
    return (
        {
            "available": bool(complete_days),
            "file": path.name if path else None,
            "bar_count": len(items),
            "day_count": len(rth_by_day),
            "complete_day_count": len(complete_days),
            "date_range": [min(rth_by_day), max(rth_by_day)] if rth_by_day else [],
            "min_rth_bars_per_day": 360,
            "max_rth_gap_minutes": REAL_OPTION_MAX_BAR_GAP_MINUTES,
            "largest_gap_minutes_by_day": largest_gap_by_day,
        },
        complete_days,
    )


def _underlying_price_at(root: Path, symbol: str, kline: str, at: str) -> tuple[float | None, str | None]:
    target = _parse_replay_datetime(at)
    if target is None:
        return None, None
    _path, items = _load_underlying_kline_cache(root, symbol, kline)
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for row in items:
        bar_dt = _parse_replay_datetime(row.get("date"))
        if bar_dt is not None and bar_dt >= target:
            candidates.append((bar_dt, row))
    if not candidates:
        return None, None
    bar_dt, row = min(candidates, key=lambda item: item[0])
    if (bar_dt - target).total_seconds() > REAL_OPTION_MAX_FILL_LATENCY_MINUTES * 60:
        return None, None
    price = _safe_float(row.get("close") or row.get("last_close") or row.get("open"), 0.0)
    return (price if price > 0 else None), bar_dt.isoformat()


def _replay_leg_specs(row: dict[str, Any], *, closing: bool) -> list[dict[str, Any]]:
    side = str(row.get("side") or "")
    if side in {"long_call", "long_put"}:
        return [{"key": "single", "right": "call" if side == "long_call" else "put", "strike": row.get("strike")}]
    if side == "strangle":
        legs = [
            {"key": "call", "right": "call", "strike": row.get("call_strike")},
            {"key": "put", "right": "put", "strike": row.get("put_strike")},
        ]
        if closing:
            return [leg for leg in legs if bool(row.get(f"close_{leg['key']}", True))]
        return legs
    if side == "double_strangle":
        source = row.get("double_strangle_legs") if isinstance(row.get("double_strangle_legs"), dict) else {}
        allowed = set(str(x) for x in row.get("close_leg_keys") or []) if closing else None
        return [
            {"key": str(key), "right": leg.get("right"), "strike": leg.get("strike")}
            for key, leg in source.items()
            if isinstance(leg, dict) and (allowed is None or str(key) in allowed)
        ]
    return []


def _replay_real_option_prices(
    trades: list[dict[str, Any]],
    root: Path,
    *,
    replay_days: set[str] | None = None,
    strategy_name: str = "",
    strategy_config: dict[str, Any] | None = None,
    dual_real: bool = False,
    cost_model: dict[str, Any] | None = None,
    expiry_offset_days: int = 0,
) -> dict[str, Any]:
    costs = cost_model if isinstance(cost_model, dict) else {}
    commission_per_contract = max(0.0, _safe_float(costs.get("commission_per_contract"), 0.65))
    slippage_per_share = max(0.0, _safe_float(costs.get("slippage_per_share"), 0.02))
    strategy = strategy_config.get("strategy") if isinstance((strategy_config or {}).get("strategy"), dict) else (strategy_config or {})
    underlying_symbol = str(strategy.get("symbol") or "QQQ.US")
    underlying_kline = str(strategy.get("kline") or "1m")
    offset = int(expiry_offset_days)
    if offset < 0:
        raise ValueError("expiry_offset_days_must_be_non_negative")
    history, history_days = _real_option_history(root, expiry_offset_days=offset)
    active: dict[str, list[dict[str, Any]]] = {}
    completed: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    quality = {
        "max_fill_latency_minutes": REAL_OPTION_MAX_FILL_LATENCY_MINUTES,
        "max_option_bar_gap_minutes": REAL_OPTION_MAX_BAR_GAP_MINUTES,
        "entries_rejected_stale_or_missing": 0,
        "exits_rejected_stale_or_missing": 0,
        "price_paths_rejected_for_gaps": 0,
        "bid_ask_fills": 0,
        "fallback_open_fills": 0,
    }
    entry_bundles = 0
    replayed_entries = 0
    requested_contract_legs = 0
    matched_contract_legs = 0
    rows = [x for x in trades if isinstance(x, dict) and (replay_days is None or _trade_day(x) in replay_days)]
    for row in sorted(rows, key=lambda x: str(x.get("bar_time_et") or "")):
        event = str(row.get("event") or "")
        signal_at = str(row.get("bar_time_et") or "")
        expiry = _expiry_for_signal_day(signal_at, expiry_offset_days=offset)
        specs = _replay_leg_specs(row, closing=event == "close")
        if not signal_at or not specs or not expiry or expiry not in history_days:
            if event in {"open", "close"}:
                missing.append({"event": event, "at": signal_at, "reason": "real_option_history_day_missing", "expiry": expiry})
            continue
        if event == "open":
            entry_bundles += 1
            prepared: list[dict[str, Any]] = []
            resolved_specs = [
                (spec, _real_option_symbol(expiry, str(spec.get("right") or ""), spec.get("strike")))
                for spec in specs
            ]
            requested_contract_legs += len(resolved_specs)
            matched_contract_legs += sum(1 for _spec, symbol in resolved_specs if symbol and history[expiry].get(symbol))
            for spec, symbol in resolved_specs:
                fill = _real_option_fill_detail(history[expiry].get(symbol, []), signal_at, action="buy") if symbol else None
                if not symbol or fill is None:
                    quality["entries_rejected_stale_or_missing"] += 1
                    missing.append({"event": "open", "at": signal_at, "reason": "entry_next_2m_bar_missing_or_stale", "symbol": symbol or None, "expiry": expiry})
                    prepared = []
                    break
                price = _safe_float(fill.get("price"), 0.0)
                filled_at = str(fill.get("filled_at") or "")
                price_source = str(fill.get("price_source") or "open_fallback")
                quality["bid_ask_fills" if price_source in {"ask", "ask_close"} else "fallback_open_fills"] += 1
                prepared.append(
                    {
                        **spec,
                        "symbol": symbol,
                        "entry_price": price,
                        "entry_at": filled_at,
                        "entry_price_source": price_source,
                        "entry_latency_seconds": _safe_int(fill.get("latency_seconds"), 0),
                        "entry_signal_at": signal_at,
                        "entry_reason": row.get("reason") or row.get("entry_reason") or row.get("signal_reason") or row.get("message"),
                        "underlying_entry_px": _safe_float(row.get("underlying_entry_px") or row.get("underlying_px"), 0.0),
                        "contracts": _safe_int(row.get("contracts"), 0),
                    }
                )
            if prepared:
                replayed_entries += 1
                for leg in prepared:
                    active.setdefault(str(leg["key"]), []).append(leg)
            continue
        if event != "close":
            continue
        bundle_positions = [
            (active.get(str(spec.get("key") or "")) or [])[-1]
            for spec in specs
            if active.get(str(spec.get("key") or ""))
        ]
        bundle_exit = _dual_real_bundle_exit(
            bundle_positions,
            {str(position.get("symbol") or ""): history[expiry].get(str(position.get("symbol") or ""), []) for position in bundle_positions},
            signal_at,
            strategy_config or {},
        ) if dual_real and len(bundle_positions) == len(specs) else None
        for spec in specs:
            key = str(spec.get("key") or "")
            positions = active.get(key) or []
            if not positions:
                missing.append({"event": "close", "at": signal_at, "reason": "matching_real_entry_missing", "key": key, "expiry": expiry})
                continue
            position = positions[-1]
            original_exit_reason = row.get("reason")
            option_bars = history[expiry].get(str(position["symbol"]), [])
            path_gap = _option_path_gap_minutes(option_bars, str(position.get("entry_at") or signal_at), signal_at)
            if dual_real and (path_gap is None or path_gap > REAL_OPTION_MAX_BAR_GAP_MINUTES):
                quality["price_paths_rejected_for_gaps"] += 1
                missing.append(
                    {
                        "event": "close",
                        "at": signal_at,
                        "reason": "option_price_path_gap_exceeds_2m",
                        "largest_gap_minutes": round(path_gap, 2) if path_gap is not None else None,
                        "symbol": position["symbol"],
                        "expiry": expiry,
                    }
                )
                continue
            dual_exit = _dual_real_exit(
                option_bars,
                str(position.get("entry_at") or signal_at),
                signal_at,
                _safe_float(position.get("entry_price"), 0.0),
                position,
                strategy_config or {},
            ) if dual_real else None
            if bundle_exit is not None and (dual_exit is None or _parse_replay_datetime(bundle_exit[0]) <= _parse_replay_datetime(dual_exit[3])):
                combo_fill = _real_option_fill_detail(option_bars, bundle_exit[0], action="sell")
                if combo_fill is not None:
                    dual_exit = (
                        _safe_float(combo_fill.get("price"), 0.0),
                        str(combo_fill.get("filled_at") or ""),
                        bundle_exit[1],
                        bundle_exit[0],
                        str(combo_fill.get("price_source") or "open_fallback"),
                    )
            exit_reason = dual_exit[2] if dual_exit else original_exit_reason
            exit_signal_at = signal_at
            exit_price_source = ""
            exit_trigger_at = signal_at
            if dual_real and dual_exit is None and _is_price_driven_exit_reason(original_exit_reason):
                time_exit_at = _dual_real_time_exit_at(str(position.get("entry_at") or signal_at), strategy_config or {})
                if time_exit_at:
                    path_gap = _option_path_gap_minutes(option_bars, str(position.get("entry_at") or signal_at), time_exit_at)
                    if path_gap is None or path_gap > REAL_OPTION_MAX_BAR_GAP_MINUTES:
                        quality["price_paths_rejected_for_gaps"] += 1
                        missing.append({"event": "close", "at": signal_at, "reason": "option_price_path_gap_exceeds_2m", "largest_gap_minutes": round(path_gap, 2) if path_gap is not None else None, "symbol": position["symbol"], "expiry": expiry})
                        continue
                time_exit = _dual_real_exit(
                    option_bars,
                    str(position.get("entry_at") or signal_at),
                    time_exit_at or signal_at,
                    _safe_float(position.get("entry_price"), 0.0),
                    position,
                    strategy_config or {},
                ) if time_exit_at else None
                if time_exit is not None:
                    dual_exit = time_exit
                    exit_reason = time_exit[2]
                    exit_signal_at = time_exit[3]
                    exit_trigger_at = time_exit[3]
                    exit_price_source = time_exit[4]
                elif time_exit_at:
                    exit_reason = f"real_time_exit_after_unconfirmed_price_exit:original={str(original_exit_reason or '')}"
                    exit_signal_at = time_exit_at
                    exit_trigger_at = time_exit_at
            if dual_exit is not None:
                price, filled_at = dual_exit[:2]
                exit_signal_at = dual_exit[3]
                exit_trigger_at = dual_exit[3]
                exit_price_source = dual_exit[4]
                exit_latency_seconds = _safe_int((_parse_replay_datetime(filled_at) - _parse_replay_datetime(exit_signal_at)).total_seconds(), 0) if _parse_replay_datetime(filled_at) and _parse_replay_datetime(exit_signal_at) else 0
            else:
                fill = _real_option_fill_detail(option_bars, exit_signal_at, action="sell")
                if fill is None:
                    quality["exits_rejected_stale_or_missing"] += 1
                    missing.append({"event": "close", "at": signal_at, "reason": "exit_next_2m_bar_missing_or_stale", "symbol": position["symbol"], "expiry": expiry})
                    continue
                price = _safe_float(fill.get("price"), 0.0)
                filled_at = str(fill.get("filled_at") or "")
                exit_price_source = str(fill.get("price_source") or "open_fallback")
                exit_latency_seconds = _safe_int(fill.get("latency_seconds"), 0)
            if not price:
                quality["exits_rejected_stale_or_missing"] += 1
                missing.append({"event": "close", "at": signal_at, "reason": "exit_price_missing", "symbol": position["symbol"], "expiry": expiry})
                continue
            quality["bid_ask_fills" if exit_price_source in {"bid", "bid_close"} else "fallback_open_fills"] += 1
            positions.pop()
            qty = max(1, _safe_int(position.get("contracts"), 1))
            underlying_exit_px, underlying_exit_at = _underlying_price_at(root, underlying_symbol, underlying_kline, exit_signal_at)
            if underlying_exit_px is None:
                underlying_exit_px = round(_safe_float(row.get("underlying_exit_px") or row.get("underlying_px"), 0.0), 4) or None
                underlying_exit_at = signal_at
            gross = (price - _safe_float(position.get("entry_price"), 0.0)) * qty * 100
            estimated_commission = round(qty * commission_per_contract * 2.0, 4)
            estimated_slippage = round(qty * slippage_per_share * 100.0 * 2.0, 4)
            net = round(gross - estimated_commission - estimated_slippage, 4)
            completed.append(
                {
                    "option_symbol": position["symbol"],
                    "right": position.get("right"),
                    "strike": position.get("strike"),
                    "entry_at": position.get("entry_at"),
                    "entry_price": round(_safe_float(position.get("entry_price"), 0.0), 4),
                    "entry_signal_at": position.get("entry_signal_at"),
                    "entry_price_source": position.get("entry_price_source"),
                    "entry_latency_seconds": _safe_int(position.get("entry_latency_seconds"), 0),
                    "entry_reason": position.get("entry_reason"),
                    "underlying_entry_px": round(_safe_float(position.get("underlying_entry_px"), 0.0), 4) or None,
                    "exit_at": filled_at,
                    "exit_price": round(price, 4),
                    "exit_signal_at": exit_signal_at,
                    "original_exit_signal_at": signal_at,
                    "exit_trigger_at": exit_trigger_at,
                    "exit_price_source": exit_price_source,
                    "exit_latency_seconds": exit_latency_seconds,
                    "underlying_exit_at": underlying_exit_at,
                    "underlying_exit_px": underlying_exit_px,
                    "contracts": qty,
                    "gross_pnl": round(gross, 4),
                    "estimated_commission": estimated_commission,
                    "estimated_slippage": estimated_slippage,
                    "net_pnl": net,
                    "strategy": strategy_name,
                    "exit_reason": exit_reason,
                    "original_exit_reason": original_exit_reason,
                    "reason": original_exit_reason,
                    "price_source": "next_available_1m_bid_or_open",
                }
            )
    total_gross = round(sum(_safe_float(item.get("gross_pnl"), 0.0) for item in completed), 4)
    total_commission = round(sum(_safe_float(item.get("estimated_commission"), 0.0) for item in completed), 4)
    total_slippage = round(sum(_safe_float(item.get("estimated_slippage"), 0.0) for item in completed), 4)
    total_net = round(sum(_safe_float(item.get("net_pnl"), 0.0) for item in completed), 4)
    wins = sum(1 for item in completed if _safe_float(item.get("net_pnl"), 0.0) > 0)
    source_details = _real_option_history_source_details(root, expiry_offset_days=offset)
    return {
        "mode": "dual_real_market_validation" if dual_real else "real_option_coverage_validation",
        "price_source": "next_available_1m_bid_or_open",
        "option_history_source": source_details.get("source"),
        "option_history_source_details": source_details,
        "historical_days": len(history_days),
        "history_date_range": [min(history_days), max(history_days)] if history_days else [],
        "expiry_offset_days": offset,
        "expiry_mapping": "signal_day_plus_us_trading_sessions",
        "replay_days": len(replay_days) if replay_days is not None else len(history_days),
        "entry_bundles": entry_bundles,
        "replayed_entries": replayed_entries,
        "signal_coverage_rate_pct": round(replayed_entries / entry_bundles * 100.0, 2) if entry_bundles else None,
        "requested_contract_legs": requested_contract_legs,
        "matched_contract_legs": matched_contract_legs,
        "contract_match_rate_pct": round(matched_contract_legs / requested_contract_legs * 100.0, 2) if requested_contract_legs else None,
        "closed_legs": len(completed),
        "wins": wins,
        "losses": len(completed) - wins,
        "gross_pnl": total_gross,
        "estimated_commission": total_commission,
        "estimated_slippage": total_slippage,
        "net_pnl": total_net,
        "cost_model": {"commission_per_contract": commission_per_contract, "slippage_per_share": slippage_per_share},
        "execution_quality": quality,
        "multi_leg_exit_model": "组合止盈止损按同一分钟全部腿的真实期权收盘价确认，下一根可用分钟价成交；单腿保护按各腿真实价格独立确认。",
        "trades": completed,
        "missing": missing[:100],
        "open_legs_unclosed": sum(len(rows) for rows in active.values()),
        "dual_real": dual_real,
        "disclaimer": "Entry and exit fills must occur within 2 minutes of their signal. Contract expiry is mapped from the signal session using the US trading calendar. Price exits are confirmed by a completed option minute bar and filled at the next available minute bid/open. A path with option-minute gaps over 2 minutes is excluded from dual-real replay. Bid/ask is used when the collector supplies it; otherwise the minute open plus estimated two-sided slippage is an approximation, not an executable quote.",
    }


def _real_option_walk_forward_folds(
    eligible_days: set[str] | list[str],
    *,
    holdout_days: int | None = None,
    validation_days: int | None = None,
    min_train_days: int = 20,
    fold_count: int = 3,
) -> dict[str, Any]:
    """Build expanding train/validation folds and reserve the final holdout.

    The holdout block is never included in the rows used to rank candidates.
    Keeping the split construction here makes the isolation rule explicit and
    gives the UI a reproducible protocol to display.
    """
    days = sorted({str(day)[:10] for day in eligible_days if str(day)[:10]})
    total = len(days)
    requested_holdout = _safe_int(holdout_days, 0)
    requested_validation = _safe_int(validation_days, 0)
    requested_train = max(1, _safe_int(min_train_days, 20))
    fold_limit = max(1, min(5, _safe_int(fold_count, 3)))
    holdout = requested_holdout or max(8, min(10, total // 5 if total else 0))
    available_for_folds = max(1, total - holdout - requested_train)
    validation = requested_validation or max(5, min(8, max(1, available_for_folds // fold_limit)))
    required = requested_train + validation + holdout
    if total < required:
        return {
            "available": False,
            "reason": "real_option_walk_forward_insufficient_history",
            "eligible_days": days,
            "required_days": required,
            "min_train_days": requested_train,
            "validation_days": validation,
            "holdout_days": holdout,
            "fold_count": fold_limit,
        }
    selection_days = days[:-holdout]
    holdout_block = days[-holdout:]
    folds: list[dict[str, Any]] = []
    train_end = requested_train
    for index in range(fold_limit):
        validation_start = train_end
        validation_end = min(len(selection_days), validation_start + validation)
        if validation_end <= validation_start:
            break
        folds.append(
            {
                "fold": index + 1,
                "train_days": selection_days[:validation_start],
                "validation_days": selection_days[validation_start:validation_end],
                "train_start": selection_days[0],
                "train_end": selection_days[validation_start - 1],
                "validation_start": selection_days[validation_start],
                "validation_end": selection_days[validation_end - 1],
            }
        )
        train_end = validation_end
    if not folds:
        return {
            "available": False,
            "reason": "real_option_walk_forward_no_validation_folds",
            "eligible_days": days,
            "required_days": required,
            "min_train_days": requested_train,
            "validation_days": validation,
            "holdout_days": holdout,
            "fold_count": fold_limit,
        }
    return {
        "available": True,
        "protocol": "expanding_train_rolling_validation_final_holdout",
        "eligible_days": days,
        "selection_days": selection_days,
        "holdout_days_list": holdout_block,
        "holdout_days": holdout,
        "validation_days": validation,
        "min_train_days": requested_train,
        "fold_count": len(folds),
        "folds": folds,
        "selection_uses": "validation_folds_only",
        "holdout_isolation": "final_holdout_never_used_for_parameter_selection",
    }


def _load_real_underlying_bars(
    root: Path,
    symbol: str,
    kline: str,
    strategy_config: dict[str, Any],
    *,
    rth_only: bool = True,
    required_days: set[str] | None = None,
) -> tuple[list[Any], dict[str, Any]]:
    """Load the cached underlying bars used to generate signals."""
    path, items = _load_underlying_kline_cache(root, symbol, kline, required_days=required_days)
    _ensure_repo_import_paths(root)
    from mcp_server.backtest_engine import Bar, coerce_bar_datetime

    bars: list[Any] = []
    for row in items:
        try:
            bars.append(
                Bar(
                    date=coerce_bar_datetime(row.get("date")),
                    open=_safe_float(row.get("open"), 0.0),
                    high=_safe_float(row.get("high"), 0.0),
                    low=_safe_float(row.get("low"), 0.0),
                    close=_safe_float(row.get("close"), 0.0),
                    volume=_safe_float(row.get("volume"), 0.0),
                )
            )
        except Exception:
            continue
    bars = [bar for bar in bars if bar.close > 0 and bar.high > 0 and bar.low > 0]
    cfg_info = dict(strategy_config or {})
    cfg_info["symbol"] = symbol
    rth_count = len(bars)
    non_rth_count = 0
    if rth_only:
        from api import runtime_bridge as runtime
        from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

        cfg = Qqq0dteConfig.from_dict(cfg_info)
        bars, rth_count, non_rth_count = runtime._filter_rth_bars_for_qqq_0dte(list(bars), cfg)
    return bars, {
        "path": str(path) if path else None,
        "bar_count_total": len(items),
        "bar_count_loaded": len(bars),
        "bar_count_rth": rth_count,
        "bar_count_non_rth": non_rth_count,
    }


def _real_option_replay_metrics(replay: dict[str, Any], eval_days: list[str] | set[str]) -> dict[str, Any]:
    """Convert real option fills into the same gate metrics used by Lab."""
    trades = replay.get("trades") if isinstance(replay.get("trades"), list) else []
    completed = [row for row in trades if isinstance(row, dict)]
    trade_details = [
        {
            "option_symbol": row.get("option_symbol"),
            "right": row.get("right"),
            "strike": row.get("strike"),
            "contracts": _safe_int(row.get("contracts"), 0),
            "entry_at": row.get("entry_at"),
            "exit_at": row.get("exit_at"),
            "entry_price": row.get("entry_price"),
            "exit_price": row.get("exit_price"),
            "entry_price_source": row.get("entry_price_source"),
            "exit_price_source": row.get("exit_price_source"),
            "underlying_entry_px": row.get("underlying_entry_px"),
            "underlying_exit_px": row.get("underlying_exit_px"),
            "gross_pnl": row.get("gross_pnl"),
            "estimated_commission": row.get("estimated_commission"),
            "estimated_slippage": row.get("estimated_slippage"),
            "net_pnl": row.get("net_pnl"),
            "exit_reason": row.get("exit_reason") or row.get("reason"),
            "original_exit_reason": row.get("original_exit_reason"),
            "price_source": row.get("price_source"),
            **({key: row.get(key) for key in ("short_symbol", "protection_symbol", "short_quote", "protection_quote", "exit_quotes", "capital_at_risk_usd", "execution_model")} if row.get("execution_model") == "orb_native_vertical_credit.v1" else {}),
        }
        for row in completed
    ]
    pnls = [_safe_float(row.get("net_pnl"), 0.0) for row in completed]
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value <= 0]
    daily: dict[str, float] = {}
    debit = 0.0
    for row in completed:
        day = str(row.get("exit_at") or row.get("entry_at") or "")[:10]
        if day:
            daily[day] = daily.get(day, 0.0) + _safe_float(row.get("net_pnl"), 0.0)
        debit += (_safe_float(row.get("capital_at_risk_usd"), 0.0) if row.get("execution_model") == "orb_native_vertical_credit.v1" else max(0.0, _safe_float(row.get("entry_price"), 0.0)) * max(1, _safe_int(row.get("contracts"), 1)) * 100.0)
    daily_values = [daily[key] for key in sorted(daily)]
    total_net = round(sum(pnls), 4)
    total_fee = round(_safe_float(replay.get("estimated_commission"), 0.0) + _safe_float(replay.get("estimated_slippage"), 0.0), 4)
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    capital_return = total_net / debit * 100.0 if debit > 0 else None
    return {
        "real_option": True,
        "eval_days": sorted({str(day)[:10] for day in eval_days}),
        "closed_trades": len(completed),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(completed) * 100.0, 4) if completed else 0.0,
        "realized_pnl": total_net,
        "net_pnl": total_net,
        "gross_pnl": round(_safe_float(replay.get("gross_pnl"), 0.0), 4),
        "total_fee": total_fee,
        "total_entry_debit_usd": round(debit, 4),
        "capital_return_pct": round(capital_return, 6) if capital_return is not None else None,
        "return_pct": round(capital_return, 6) if capital_return is not None else None,
        "cost_turnover_return_pct": round(capital_return, 6) if capital_return is not None else None,
        "avg_daily_return_pct": round(total_net / debit * 100.0 / len(daily_values), 6) if debit > 0 and daily_values else None,
        "avg_trade_pnl_usd": round(mean(pnls), 4) if pnls else None,
        "avg_win_usd": round(mean(wins), 4) if wins else None,
        "avg_loss_usd": round(mean(losses), 4) if losses else None,
        # No losses means the ratio is unbounded; keep it null so the result stays valid JSON.
        "profit_factor": round(gross_win / gross_loss, 6) if gross_loss > 0 else None,
        "payoff_ratio": round(mean(wins) / abs(mean(losses)), 6) if wins and losses and mean(losses) != 0 else None,
        "trades_per_day": round(len(completed) / len(daily_values), 6) if daily_values else 0.0,
        "trade_details": trade_details,
        "daily_pnl_series": [{"day": day, "pnl": round(daily[day], 4)} for day in sorted(daily)],
        "max_drawdown_usd": round(_max_drawdown(pnls), 4),
        "max_daily_loss_usd": round(min(daily_values), 4) if daily_values else 0.0,
        "max_consecutive_losses": _max_consecutive_losses(pnls),
        "signal_coverage_rate_pct": replay.get("signal_coverage_rate_pct"),
        "contract_match_rate_pct": replay.get("contract_match_rate_pct"),
        "bid_ask_fills": _safe_int((replay.get("execution_quality") or {}).get("bid_ask_fills"), 0),
        "fallback_open_fills": _safe_int((replay.get("execution_quality") or {}).get("fallback_open_fills"), 0),
        "missing_count": len(replay.get("missing") or []),
        "option_price_source": replay.get("price_source"),
    }


def _aggregate_real_option_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    # Keep measured-but-failed windows in the summary. Their metrics explain
    # why validation failed; filtering to ok=True incorrectly displayed them
    # as "无交易" when the strategy had trades with negative returns.
    measured = [row for row in rows if isinstance(row, dict) and isinstance(row.get("metrics"), dict)]
    metrics = [row["metrics"] for row in measured]
    returns = [_safe_float(item.get("capital_return_pct"), 0.0) for item in metrics if item.get("capital_return_pct") is not None]
    pfs = [_safe_float(item.get("profit_factor"), 0.0) for item in metrics if item.get("profit_factor") not in (None, "") and math.isfinite(_safe_float(item.get("profit_factor"), 0.0))]
    closed = [_safe_int(item.get("closed_trades"), 0) for item in metrics]
    return {
        "window_count": len(measured),
        "avg_return_pct": round(mean(returns), 6) if returns else None,
        "avg_capital_return_pct": round(mean(returns), 6) if returns else None,
        "median_return_pct": round(median(returns), 6) if returns else None,
        "worst_return_pct": round(min(returns), 6) if returns else None,
        "return_std_pct": round(pstdev(returns), 6) if len(returns) > 1 else 0.0,
        "avg_profit_factor": round(mean(pfs), 6) if pfs else None,
        "median_profit_factor": round(median(pfs), 6) if pfs else None,
        "min_closed_trades": min(closed) if closed else 0,
        "total_closed_trades": sum(closed),
        "worst_drawdown_usd": min((_safe_float(item.get("max_drawdown_usd"), 0.0) for item in metrics), default=0.0),
        "worst_daily_loss_usd": min((_safe_float(item.get("max_daily_loss_usd"), 0.0) for item in metrics), default=0.0),
        "max_consecutive_losses": max((_safe_int(item.get("max_consecutive_losses"), 0) for item in metrics), default=0),
        "daily_pnl_series": [point for item in metrics for point in (item.get("daily_pnl_series") or [])],
    }


def _real_option_walk_forward_validation(
    candidate: dict[str, Any],
    *,
    root: Path,
    kline: str,
    rth_only: bool,
    walk_forward_config: dict[str, Any] | None = None,
    cost_model: dict[str, Any] | None = None,
    expiry_offset_days: int = 0,
) -> dict[str, Any]:
    config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    symbol = str(config.get("symbol") or "QQQ.US").strip().upper() or "QQQ.US"
    offset = int(expiry_offset_days)
    if offset < 0:
        raise ValueError("expiry_offset_days_must_be_non_negative")
    history, option_days = _real_option_history(root, expiry_offset_days=offset)
    credit_model = config.get("strategy_variant") == "oa_orb_credit_60m_0dte"
    source_details = _real_option_history_source_details(root, expiry_offset_days=offset)
    if offset:
        from api.services.qqq_0dte_option_history import shift_us_trading_day

        signal_days = {
            shift_us_trading_day(date.fromisoformat(expiry_day), -offset).isoformat()
            for expiry_day in option_days
        }
    else:
        signal_days = set(option_days)
    underlying_quality, underlying_days = _underlying_kline_coverage(
        root, symbol, kline, required_days=signal_days
    )
    eligible_days = signal_days & underlying_days
    protocol = _real_option_walk_forward_folds(
        eligible_days,
        holdout_days=_safe_int((walk_forward_config or {}).get("holdout_days"), 0) or None,
        validation_days=_safe_int((walk_forward_config or {}).get("validation_days"), 0) or None,
        min_train_days=_safe_int((walk_forward_config or {}).get("min_train_days"), 20) or 20,
        fold_count=_safe_int((walk_forward_config or {}).get("fold_count"), 3) or 3,
    )
    base = {
        "mode": "real_option_walk_forward",
        "instance": "1dte" if offset == 1 else "0dte",
        "expiry_offset_days": offset,
        "expiry_mapping": "signal_day_plus_us_trading_sessions",
        "price_source": "historical_option_bid_ask_with_open_fallback",
        "option_history_source": source_details.get("source"),
        "option_history_source_details": source_details,
        "option_history_days": len(option_days),
        "underlying_history": underlying_quality,
        "eligible_days": sorted(eligible_days),
        "walk_forward": protocol,
        "selection_passed": False,
        "holdout_passed": False,
        "passed": False,
        "rows": [],
        "blockers": [],
        "gate": {
            "requires_real_option_history": True,
            "requires_all_validation_folds": True,
            "requires_isolated_final_holdout": True,
            "min_closed_trades_per_window": 1,
            "avg_return_pct_gt": 0,
            "max_consecutive_losses_lte": 5,
            "max_daily_loss_usd_gte": -500,
        },
    }
    if credit_model:
        base.update(execution_model="orb_native_vertical_credit.v1", config_hash=_strategy_config_fingerprint(config), price_source="synchronized_two_leg_bid_ask", capital_basis="defined_maximum_risk_including_fees")
    if not option_days:
        base["blockers"].append("real_option_history_not_found")
        return base
    if not eligible_days:
        base["blockers"].append("real_option_and_underlying_days_do_not_overlap")
        return base
    if not protocol.get("available"):
        base["blockers"].append(str(protocol.get("reason") or "real_option_walk_forward_insufficient_history"))
        return base
    try:
        bars, bar_quality = _load_real_underlying_bars(
            root, symbol, kline, config, rth_only=rth_only, required_days=eligible_days
        )
        _ensure_repo_import_paths(root)
        from mcp_server.strategy_qqq_0dte.backtest import run_qqq_0dte_backtest
        from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

        cfg = Qqq0dteConfig.from_dict(config)
        cfg.symbol = symbol
        if credit_model:
            from mcp_server.strategy_qqq_0dte.credit_spread import validate_config
            validate_config(cfg)
        raw = {} if credit_model else run_qqq_0dte_backtest(bars, cfg)
        all_trades = raw.get("trades") if isinstance(raw, dict) and isinstance(raw.get("trades"), list) else []
    except Exception as exc:
        base["blockers"].append(f"real_option_signal_backtest_failed:{exc}")
        return base
    base["underlying_bars"] = bar_quality
    base["signal_trade_count"] = len(all_trades)

    def evaluate(window: dict[str, Any], kind: str) -> dict[str, Any]:
        days = list(window.get("validation_days") or window.get("days") or [])
        if credit_model:
            from mcp_server.strategy_qqq_0dte.credit_spread import replay as replay_spreads
            replay = replay_spreads(bars, history, cfg, set(days), cost_model=cost_model)
        else:
            replay = _replay_real_option_prices(
            all_trades,
            root,
            replay_days=set(days),
            strategy_name=str(candidate.get("title") or candidate.get("candidate_id") or "strategy_lab"),
            strategy_config=config,
            dual_real=True,
            cost_model=cost_model,
            expiry_offset_days=offset,
        )
        metrics = _real_option_replay_metrics(replay, days)
        blockers: list[str] = []
        if credit_model and replay.get("unresolved_positions"):
            blockers.append("spread_exit_quotes_missing")
        if metrics["closed_trades"] <= 0:
            blockers.append("no_closed_trades_in_window")
        if metrics["return_pct"] is None or metrics["return_pct"] <= 0:
            blockers.append("non_positive_average_return_pct")
        if metrics["max_consecutive_losses"] > 5:
            blockers.append("too_many_consecutive_losses")
        if metrics["max_daily_loss_usd"] < -500:
            blockers.append("max_daily_loss_breaches_default_gate")
        if replay.get("signal_coverage_rate_pct") is not None and _safe_float(replay.get("signal_coverage_rate_pct"), 0.0) < 50:
            blockers.append("real_option_signal_coverage_below_50pct")
        if replay.get("contract_match_rate_pct") is not None and _safe_float(replay.get("contract_match_rate_pct"), 0.0) < 80:
            blockers.append("real_option_contract_match_below_80pct")
        return {
            "fold": window.get("fold"),
            "kind": kind,
            "days": days,
            "train_days": list(window.get("train_days") or []),
            "ok": not blockers,
            "metrics": metrics,
            "replay": {
                key: value for key, value in replay.items() if key not in {"trades"}
            },
            "blockers": blockers,
        }

    validation_rows: list[dict[str, Any]] = []
    for fold in protocol.get("folds") or []:
        validation_rows.append(evaluate(fold, "validation"))
    holdout_window = {
        "fold": "holdout",
        "validation_days": list(protocol.get("holdout_days_list") or []),
        "train_days": list(protocol.get("selection_days") or []),
    }
    holdout_row = evaluate(holdout_window, "holdout")
    base["rows"] = validation_rows
    base["summary"] = _aggregate_real_option_rows(validation_rows)
    base["holdout"] = holdout_row
    base["holdout_summary"] = _aggregate_real_option_rows([holdout_row])
    validation_blockers = [blocker for row in validation_rows for blocker in row.get("blockers") or []]
    base["selection_passed"] = bool(validation_rows) and all(bool(row.get("ok")) for row in validation_rows)
    base["holdout_passed"] = bool(holdout_row.get("ok"))
    base["blockers"] = sorted(set(validation_blockers + ([] if base["holdout_passed"] else ["isolated_holdout_failed"])))
    base["passed"] = bool(base["selection_passed"] and base["holdout_passed"])
    base["disclaimer"] = "参数只按滚动验证折选择；最终 holdout 交易日独立保留，未参与参数排名。期权到期日按美国交易日历从信号日映射；真实期权使用历史 Bid/Ask，缺失时按分钟开盘价回退并计入成本。"
    if credit_model:
        base["disclaimer"] = "滚动验证与最终隔离测试使用同期双腿 Bid/Ask，计入两腿费用及不利滑点；缺失报价不回退为合成价，资金效率按最大风险计算。"
    return base


def run_candidate_real_option_replay(
    run_id: str,
    candidate_id: str,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    backtest_runner: BacktestRunner | None = None,
    dual_real: bool = False,
) -> dict[str, Any]:
    root = root or default_root()
    source = get_lab_run(run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(source, dict):
        raise AgentStrategyLabError("run_not_found")
    inst = normalize_instance(source.get("instance"))
    if inst not in {"0dte", "1dte"}:
        raise AgentStrategyLabError("real_option_replay_only_supports_qqq_option_instances")
    expiry_offset_days = 1 if inst == "1dte" else 0
    candidate = _find_candidate(source, candidate_id)
    strategy_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    request = source.get("request") if isinstance(source.get("request"), dict) else {}
    _history, history_days = _real_option_history(root, expiry_offset_days=expiry_offset_days)
    if not history_days:
        raise AgentStrategyLabError("real_option_history_not_found")
    if expiry_offset_days:
        from api.services.qqq_0dte_option_history import shift_us_trading_day

        signal_days = {
            shift_us_trading_day(date.fromisoformat(expiry_day), -expiry_offset_days).isoformat()
            for expiry_day in history_days
        }
    else:
        signal_days = set(history_days)
    underlying_history, underlying_days = _underlying_kline_coverage(
        root,
        str(strategy_config.get("symbol") or "QQQ.US"),
        str(request.get("kline") or "1m"),
        required_days=signal_days,
    )
    missing_underlying_days = sorted(signal_days - underlying_days)
    underlying_history["required_real_days"] = len(signal_days)
    underlying_history["covered_real_days"] = len(signal_days & underlying_days)
    underlying_history["missing_real_days"] = missing_underlying_days
    if missing_underlying_days:
        error = "标的 QQQ 1 分钟 K 线与真实期权数据日期不重叠" if not (signal_days & underlying_days) else "标的 QQQ 1 分钟 K 线未完整覆盖真实期权交易日"
        return {
            "ok": False,
            "run_id": run_id,
            "candidate_id": candidate_id,
            "results": [{
                "mode": "real_option_coverage_validation",
                "error": error,
                "instance": inst,
                "expiry_offset_days": expiry_offset_days,
                "option_history": {
                    "days": len(history_days),
                    "expiry_date_range": [min(history_days), max(history_days)] if history_days else [],
                    "signal_date_range": [min(signal_days), max(signal_days)] if signal_days else [],
                },
                "underlying_history": underlying_history,
            }],
        }
    if strategy_config.get("strategy_variant") == "oa_orb_credit_60m_0dte":
        from mcp_server.strategy_qqq_0dte.credit_spread import replay as replay_spreads
        from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
        bars, quality = _load_real_underlying_bars(root, str(strategy_config.get("symbol") or "QQQ.US"), str(request.get("kline") or "1m"), strategy_config, rth_only=True)
        replay = replay_spreads(bars, _history, Qqq0dteConfig.from_dict(strategy_config), signal_days)
        replay["underlying_history"] = quality
        return {"ok": True, "run_id": run_id, "candidate_id": candidate_id, "results": [{"mode": "real_option_coverage_validation", "replay": replay}]}
    runner = backtest_runner or _default_backtest_runner
    warmup_days = 60
    context_days = _real_option_coverage_context_days(history_days, warmup_days)
    try:
        raw = runner(
            {
                "symbol": str(strategy_config.get("symbol") or "QQQ.US"),
                "days": int(context_days),
                "periods": 0,
                "kline": str(request.get("kline") or "1m"),
                "use_server_kline_cache": bool(request.get("use_server_kline_cache", True)),
                "rth_only": bool(request.get("rth_only", True)),
                "strategy_config": strategy_config,
                "save_snapshot": False,
            }
        )
        all_trades = raw.get("trades") if isinstance(raw.get("trades"), list) else []
        replay = _replay_real_option_prices(
            all_trades,
            root,
            replay_days=signal_days,
            strategy_name=str(candidate.get("candidate_id") or candidate_id),
            strategy_config=strategy_config,
            dual_real=dual_real,
            expiry_offset_days=expiry_offset_days,
        )
        replay["underlying_warmup_days"] = warmup_days
        replay["underlying_fetch_days"] = int(context_days)
        replay["underlying_history"] = underlying_history
        replay["events_in_real_window"] = sum(1 for row in all_trades if isinstance(row, dict) and _trade_day(row) in signal_days)
        result = {"mode": "real_option_coverage_validation", "replay": replay}
    except Exception as exc:
        result = {"mode": "real_option_coverage_validation", "error": str(exc)}
    return {"ok": True, "run_id": run_id, "candidate_id": candidate_id, "results": [result]}


def _run_lab_task(
    task_id: str,
    body: dict[str, Any],
    root: Path | None = None,
    owner_id: str | None = None,
) -> None:
    with _TASK_LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return
        task["status"] = "running"
        task["started_at"] = _now_iso()
        task["updated_at"] = task["started_at"]
    try:
        out = create_lab_run(
            body,
            root=root,
            owner_id=owner_id,
            progress_callback=lambda pct, stage, text: _set_task_progress(task_id, pct=pct, stage=stage, text=text),
        )
        run = out.get("run") if isinstance(out, dict) else None
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task["status"] = "completed"
                task["completed_at"] = _now_iso()
                task["updated_at"] = task["completed_at"]
                task["progress_pct"] = 100
                task["progress_stage"] = "done"
                task["progress_text"] = "Lab 运行完成"
                task["run_id"] = run.get("run_id") if isinstance(run, dict) else None
                task["run"] = run
    except Exception as exc:
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task["status"] = "failed"
                task["completed_at"] = _now_iso()
                task["updated_at"] = task["completed_at"]
                task["progress_stage"] = "failed"
                task["progress_text"] = "Lab 运行失败"
                task["error"] = str(exc)


def revalidate_candidate_run(
    source_run_id: str,
    candidate_id: str,
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    backtest_runner: BacktestRunner | None = None,
    progress_callback: Callable[[int, str, str], None] | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    payload = body if isinstance(body, dict) else {}
    source = get_lab_run(source_run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(source, dict):
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(source, candidate_id)
    from api.services.strategy_plan_config_service import check_plan_revalidation
    check_plan_revalidation(source, candidate, payload, root=root, owner_id=owner_id)
    inst = normalize_instance(payload.get("instance") or source.get("instance"))
    request = source.get("request") if isinstance(source.get("request"), dict) else {}
    windows = _normalize_validation_windows(payload.get("validation_windows_days") or request.get("validation_windows_days"))
    kline = str(payload.get("kline") or request.get("kline") or "1m")
    use_server_kline_cache = bool(payload.get("use_server_kline_cache", request.get("use_server_kline_cache", True)))
    rth_only = bool(payload.get("rth_only", request.get("rth_only", True)))
    requested_validation_mode = str(payload.get("validation_mode") or request.get("validation_mode") or "").strip().lower()
    validation_mode = requested_validation_mode or None
    walk_forward_config = payload.get("walk_forward") if isinstance(payload.get("walk_forward"), dict) else (request.get("walk_forward") if isinstance(request.get("walk_forward"), dict) else {})
    if progress_callback:
        progress_callback(8, "data", "Read data quality snapshot")
    data_quality = build_data_quality_report(
        root,
        inst,
        tail_limit=_safe_int(payload.get("tail_limit"), 200) or 200,
        owner_id=owner_id,
    )
    edited_patch = payload.get("edited_strategy_config_patch")
    if edited_patch is None:
        edited_patch = payload.get("strategy_config_patch_override")
    edited_patch = edited_patch if isinstance(edited_patch, dict) else None
    matrix_research = payload.get("matrix_research")
    matrix_research = dict(matrix_research) if isinstance(matrix_research, dict) else None
    auto_tune_research = bool(matrix_research and str(matrix_research.get("source") or "") == "agent_strategy_lab_auto_tune")
    new_candidate = {
        **candidate,
        "candidate_id": f"recheck_{candidate.get('candidate_id') or candidate_id}",
        "source_run_id": str(source.get("run_id") or source_run_id),
        "source_candidate_id": str(candidate.get("candidate_id") or candidate_id),
        "revalidated_at": _now_iso(),
    }
    if edited_patch is not None:
        original_strategy = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
        original_patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
        if inst == "stock_options_swing":
            merged_strategy = _apply_swing_candidate_patch(original_strategy, edited_patch)
        else:
            merged_strategy = dict(original_strategy)
            merged_strategy.update(edited_patch)
            merged_strategy = _known_strategy_config(merged_strategy)
        new_candidate.update(
            {
                "candidate_id": f"edited_{candidate.get('candidate_id') or candidate_id}",
                "title": f"{candidate.get('title') or candidate_id}（一键调参）" if auto_tune_research else f"{candidate.get('title') or candidate_id}（已编辑）",
                "strategy_config_patch": dict(edited_patch),
                "strategy_config": merged_strategy,
                "edited": True,
                "edited_from_patch": original_patch,
                "edit_note": "Revalidated with the deterministic auto-tune selection." if auto_tune_research else "Revalidated with a user-edited strategy_config_patch override.",
            }
        )
    if matrix_research is not None:
        new_candidate["matrix_research"] = matrix_research
    if progress_callback:
        progress_callback(25, "validation", f"Revalidate candidate: {candidate.get('title') or candidate_id}")
    new_candidate["validation"] = validate_candidate(
        new_candidate,
        instance=inst,
        windows_days=windows,
        kline=kline,
        use_server_kline_cache=use_server_kline_cache,
        rth_only=rth_only,
        backtest_runner=backtest_runner,
        root=root,
        data_quality=data_quality,
        validation_mode=validation_mode,
        walk_forward_config=walk_forward_config,
    )
    if not data_quality.get("ok"):
        new_candidate["validation"]["passed"] = False
        new_candidate["validation"].setdefault("blockers", []).append("data_quality_error")
    if candidate.get("plan_origin"):
        new_candidate["plan_validated_hash"] = _strategy_config_fingerprint(new_candidate["strategy_config"]) if new_candidate["validation"].get("passed") else None
    if progress_callback:
        progress_callback(92, "finalizing", "Write revalidation result")
    strategy_config = new_candidate.get("strategy_config") if isinstance(new_candidate.get("strategy_config"), dict) else {}
    run = {
        "schema": LAB_SCHEMA_VERSION,
        "run_id": f"asl_{uuid4().hex[:16]}",
        "created_at": _now_iso(),
        "instance": inst,
        "owner_id": _normalize_owner_id(owner_id) or None,
        "status": "completed",
        "source_run_id": str(source.get("run_id") or source_run_id),
        "source_candidate_id": str(candidate.get("candidate_id") or candidate_id),
        "pipeline": [
            {"stage": "data", "label": "data", "status": "completed"},
            {"stage": "agent_research", "label": "agent_research", "status": "not_rerun", "mode": "historical_candidate_revalidation"},
            {"stage": "parameter_generation", "label": "parameter_generation", "status": "reused_historical_candidate"},
            {"stage": "validation", "label": "validation", "status": "completed"},
            {"stage": "approval_gate", "label": "approval_gate", "status": "waiting_for_human"},
            {"stage": "live_worker", "label": "live_worker", "status": "not_touched"},
        ],
        "request": {
            "instance": inst,
            "owner_id": _normalize_owner_id(owner_id) or None,
            "strategy_variant": normalize_strategy_variant_for_instance(inst, strategy_config.get("strategy_variant")),
            "candidate_generator": str(candidate.get("generator") or request.get("candidate_generator") or "deterministic"),
            "research_dimension": str(candidate.get("research_dimension") or request.get("research_dimension") or "risk_controls"),
            "validation_windows_days": windows,
            "validation_mode": validation_mode or "synthetic_proxy",
            "walk_forward": walk_forward_config,
            "max_candidates": 1,
            "kline": kline,
            "use_server_kline_cache": use_server_kline_cache,
            "rth_only": rth_only,
            "mode": "historical_candidate_revalidation",
            "source_run_id": str(source.get("run_id") or source_run_id),
            "source_candidate_id": str(candidate.get("candidate_id") or candidate_id),
            "edited": bool(edited_patch is not None),
            **({"matrix_research": matrix_research} if matrix_research is not None else {}),
        },
        "data_quality": data_quality,
        "candidates": [new_candidate],
        "disclaimer": "Historical candidate revalidation uses the selected candidate parameters, optionally with a user-edited patch override, and only reruns backtests. It never starts workers or places orders.",
    }
    if candidate.get("plan_origin"):
        run["plan_origin"] = dict(candidate["plan_origin"])
    # The legacy run remains the compatibility record.  When an authenticated
    # owner is available, also append the immutable phase-two version and its
    # validation evidence before exposing the new run to readers.
    scoped_owner = _normalize_owner_id(owner_id)
    if scoped_owner:
        try:
            plan_id = mapping_id("plan", scoped_owner, inst, "default")
            source_workspace_candidate = str(candidate.get("workspace_candidate_id") or mapping_id(
                "candidate", scoped_owner, inst, str(source.get("run_id") or source_run_id), str(candidate.get("candidate_id") or candidate_id)
            ))
            parent_version_id = str(candidate.get("strategy_version_id") or "") or None
            if not parent_version_id:
                source_version = create_strategy_version(
                    owner_id=scoped_owner,
                    instance=inst,
                    plan_id=plan_id,
                    config=candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {},
                    origin="legacy_candidate_revalidation",
                    operation="legacy_backfill",
                    source_ref=f"run:{source.get('run_id')}:candidate:{candidate.get('candidate_id')}",
                    idempotency_key=f"legacy_candidate:{source.get('run_id')}:{candidate.get('candidate_id')}",
                    experiment_id=mapping_id("experiment", scoped_owner, inst, str(source.get("run_id") or source_run_id)),
                    candidate_id=source_workspace_candidate,
                    root=root,
                )
                parent_version_id = source_version["version_id"]
            stable_candidate_id = mapping_id("candidate", scoped_owner, inst, str(run["run_id"]), str(new_candidate.get("candidate_id") or ""))
            version = create_strategy_version(
                owner_id=scoped_owner,
                instance=inst,
                plan_id=plan_id,
                config=strategy_config,
                origin="candidate_revalidation",
                operation="candidate_revalidation",
                source_ref=f"run:{run['run_id']}:candidate:{new_candidate.get('candidate_id')}",
                idempotency_key=f"candidate_revalidation:{run['run_id']}:{new_candidate.get('candidate_id')}",
                parent_version_id=parent_version_id,
                experiment_id=mapping_id("experiment", scoped_owner, inst, str(run["run_id"])),
                candidate_id=stable_candidate_id,
                metadata={"source_run_id": str(source.get("run_id") or source_run_id), "source_candidate_id": str(candidate.get("candidate_id") or candidate_id)},
                root=root,
            )
            validation = new_candidate.get("validation") if isinstance(new_candidate.get("validation"), dict) else {}
            label = str(validation.get("mode") or validation_mode or "synthetic_proxy").lower()
            evidence_kind = (
                "real_option_replay" if "real_option" in label or "replay" in label else
                "shadow_signal" if "shadow" in label else
                "paper_fill" if "paper" in label else
                "live_fill" if "live" in label else
                "synthetic_proxy"
            )
            evidence = append_evidence(
                owner_id=scoped_owner,
                instance=inst,
                version_id=version["version_id"],
                candidate_id=stable_candidate_id,
                kind=evidence_kind,
                result=validation,
                source_ref=f"run:{run['run_id']}:candidate:{new_candidate.get('candidate_id')}:validation",
                idempotency_key=f"validation:{run['run_id']}:{new_candidate.get('candidate_id')}",
                dataset_id=str(validation.get("dataset_id") or "") or None,
                engine_version=str(validation.get("engine_version") or "") or None,
                execution_model=str(validation.get("mode") or validation_mode or "") or None,
                windows={"validation_windows_days": windows},
                root=root,
            )
            new_candidate["strategy_version_id"] = version["version_id"]
            new_candidate["workspace_candidate_id"] = stable_candidate_id
            new_candidate["evidence_ids"] = [evidence["evidence_id"]]
            run["strategy_version_id"] = version["version_id"]
            run["evidence_ids"] = [evidence["evidence_id"]]
        except StrategyVersionError as exc:
            raise AgentStrategyLabError(f"strategy_version_conflict:{exc}") from exc
    runs = _load_runs(root, owner_id)
    runs.append(run)
    _save_changed_run(root, run, runs, owner_id)
    if progress_callback:
        progress_callback(100, "done", "Candidate revalidation completed")
    return {"ok": True, "run": run}


def _run_revalidate_candidate_task(
    task_id: str,
    source_run_id: str,
    candidate_id: str,
    body: dict[str, Any],
    root: Path | None = None,
    owner_id: str | None = None,
) -> None:
    with _TASK_LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return
        task["status"] = "running"
        task["started_at"] = _now_iso()
        task["updated_at"] = task["started_at"]
    try:
        out = revalidate_candidate_run(
            source_run_id,
            candidate_id,
            body,
            root=root,
            owner_id=owner_id,
            progress_callback=lambda pct, stage, text: _set_task_progress(task_id, pct=pct, stage=stage, text=text),
        )
        run = out.get("run") if isinstance(out, dict) else None
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task["status"] = "completed"
                task["completed_at"] = _now_iso()
                task["updated_at"] = task["completed_at"]
                task["progress_pct"] = 100
                task["progress_stage"] = "done"
                task["progress_text"] = "Candidate revalidation completed"
                task["run_id"] = run.get("run_id") if isinstance(run, dict) else None
                task["run"] = run
    except Exception as exc:
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task["status"] = "failed"
                task["completed_at"] = _now_iso()
                task["updated_at"] = task["completed_at"]
                task["progress_stage"] = "failed"
                task["progress_text"] = "Candidate revalidation failed"
                task["error"] = str(exc)


def create_revalidate_candidate_task(
    source_run_id: str,
    candidate_id: str,
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    payload = body if isinstance(body, dict) else {}
    source = get_lab_run(source_run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(source, dict):
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(source, candidate_id)
    from api.services.strategy_plan_config_service import check_plan_revalidation
    check_plan_revalidation(source, candidate, payload, root=root or default_root(), owner_id=owner_id)
    inst = normalize_instance(payload.get("instance") or source.get("instance"))
    task_id = f"aslt_{uuid4().hex[:16]}"
    now = _now_iso()
    scoped_owner = _normalize_owner_id(owner_id)
    task = {
        "task_id": task_id,
        "status": "queued",
        "created_at": now,
        "updated_at": now,
        "instance": inst,
        "owner_id": scoped_owner or None,
        "request": {
            **payload,
            "instance": inst,
            "source_run_id": str(source_run_id),
            "candidate_id": str(candidate_id),
            "mode": "historical_candidate_revalidation",
            "owner_id": scoped_owner or None,
        },
        "progress_pct": 0,
        "progress_stage": "queued",
        "progress_text": "Waiting to revalidate candidate",
        "events": [{"ts": now, "stage": "queued", "pct": 0, "text": "Candidate revalidation task created"}],
    }
    with _TASK_LOCK:
        _TASKS[task_id] = task
        _TASK_FUTURES[task_id] = _TASK_EXECUTOR.submit(
            _run_revalidate_candidate_task,
            task_id,
            str(source_run_id),
            str(candidate_id),
            dict(task["request"]),
            root,
            scoped_owner or None,
        )
    return {"ok": True, "async_run": True, "task": _task_view(task)}


def _run_auto_tune_task(
    task_id: str,
    source_run_id: str,
    candidate_id: str,
    body: dict[str, Any],
    root: Path | None = None,
    owner_id: str | None = None,
) -> None:
    with _TASK_LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return
        task["status"] = "running"
        task["started_at"] = _now_iso()
        task["updated_at"] = task["started_at"]
    try:
        out = auto_tune_candidate_run(
            source_run_id,
            candidate_id,
            body,
            root=root,
            owner_id=owner_id,
            progress_callback=lambda pct, stage, text: _set_task_progress(task_id, pct=pct, stage=stage, text=text),
        )
        run = out.get("run") if isinstance(out, dict) else None
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task.update({
                    "status": "completed",
                    "completed_at": _now_iso(),
                    "updated_at": _now_iso(),
                    "progress_pct": 100,
                    "progress_stage": "done",
                    "progress_text": "一键调参完成",
                    "run_id": run.get("run_id") if isinstance(run, dict) else None,
                    "run": run,
                    "matrix_result": out.get("matrix_result") if isinstance(out, dict) else None,
                    "auto_tune": {"attempts": out.get("attempts", [])} if isinstance(out, dict) else {},
                })
    except Exception as exc:
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task.update({
                    "status": "failed",
                    "completed_at": _now_iso(),
                    "updated_at": _now_iso(),
                    "progress_stage": "failed",
                    "progress_text": "一键调参失败",
                    "error": str(exc),
                })


def create_auto_tune_task(
    source_run_id: str,
    candidate_id: str,
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    payload = body if isinstance(body, dict) else {}
    source = get_lab_run(source_run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(source, dict):
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(source, candidate_id)
    if source.get("plan_origin") or candidate.get("plan_origin"):
        raise AgentStrategyLabError("strategy_plan_conflict:请返回统一配置修改参数，再重新提交验证。")
    inst = normalize_instance(payload.get("instance") or source.get("instance"))
    if inst != "0dte":
        raise AgentStrategyLabError("auto_tune_only_supports_0dte")
    task_id = f"aslt_{uuid4().hex[:16]}"
    now = _now_iso()
    scoped_owner = _normalize_owner_id(owner_id)
    task = {
        "task_id": task_id,
        "status": "queued",
        "created_at": now,
        "updated_at": now,
        "instance": inst,
        "owner_id": scoped_owner or None,
        "request": {
            **payload,
            "instance": inst,
            "source_run_id": str(source_run_id),
            "candidate_id": str(candidate_id),
            "mode": "auto_tune",
            "owner_id": scoped_owner or None,
        },
        "progress_pct": 0,
        "progress_stage": "queued",
        "progress_text": "等待一键调参后台任务执行",
        "events": [{"ts": now, "stage": "queued", "pct": 0, "text": "一键调参任务已创建"}],
    }
    with _TASK_LOCK:
        _TASKS[task_id] = task
        _TASK_FUTURES[task_id] = _TASK_EXECUTOR.submit(
            _run_auto_tune_task,
            task_id,
            str(source_run_id),
            str(candidate_id),
            dict(task["request"]),
            root,
            scoped_owner or None,
        )
    return {"ok": True, "async_run": True, "task": _task_view(task)}


def create_lab_task(
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    payload = body if isinstance(body, dict) else {}
    inst = normalize_instance(payload.get("instance"))
    task_id = f"aslt_{uuid4().hex[:16]}"
    now = _now_iso()
    scoped_owner = _normalize_owner_id(owner_id)
    task = {
        "task_id": task_id,
        "status": "queued",
        "created_at": now,
        "updated_at": now,
        "instance": inst,
        "owner_id": scoped_owner or None,
        "request": {**payload, "instance": inst, "owner_id": scoped_owner or None},
        "progress_pct": 0,
        "progress_stage": "queued",
        "progress_text": "等待 Lab 后台任务执行",
        "events": [{"ts": now, "stage": "queued", "pct": 0, "text": "任务已创建"}],
    }
    with _TASK_LOCK:
        _TASKS[task_id] = task
        stale_cutoff = time.time() - 24 * 60 * 60
        for tid, row in list(_TASKS.items()):
            created = _parse_dt(row.get("created_at"))
            if created and created.timestamp() < stale_cutoff:
                _TASKS.pop(tid, None)
                _TASK_FUTURES.pop(tid, None)
        _TASK_FUTURES[task_id] = _TASK_EXECUTOR.submit(
            _run_lab_task,
            task_id,
            dict(task["request"]),
            root,
            scoped_owner or None,
        )
    return {"ok": True, "async_run": True, "task": _task_view(task)}


def _matrix_cache_path(root: Path, owner_id: str | None, cache_key: str) -> Path:
    return _lab_dir(root, owner_id) / "matrix_cache" / f"{cache_key}.json"


def _matrix_snapshots_path(root: Path, owner_id: str | None) -> Path:
    return _lab_dir(root, owner_id) / "matrix_snapshots.json"


def _matrix_snapshot_context(value: Any) -> dict[str, Any]:
    """Keep only non-secret metadata needed to reopen a matrix study later."""
    raw = value if isinstance(value, dict) else {}
    windows: list[int] = []
    for item in raw.get("validation_windows_days") if isinstance(raw.get("validation_windows_days"), list) else []:
        parsed = _safe_int(item, 0)
        if parsed > 0 and parsed not in windows:
            windows.append(parsed)
    return {
        "source_run_id": str(raw.get("source_run_id") or "").strip()[:120],
        "source_candidate_id": str(raw.get("source_candidate_id") or "").strip()[:120],
        "source_candidate_title": str(raw.get("source_candidate_title") or "").strip()[:240],
        "preset_id": str(raw.get("preset_id") or "").strip()[:120],
        "preset_title": str(raw.get("preset_title") or "").strip()[:240],
        "sort_mode": str(raw.get("sort_mode") or "balanced").strip()[:40],
        "min_closed_trades": max(1, min(100, _safe_int(raw.get("min_closed_trades"), 10) or 10)),
        "validation_windows_days": sorted(windows),
        "rerun_of_snapshot_id": str(raw.get("rerun_of_snapshot_id") or "").strip()[:120],
    }


def _matrix_snapshot_copy(value: Any) -> Any:
    """Matrix requests and results are JSON-compatible, but copy them before persistence."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _save_matrix_snapshot(
    root: Path,
    owner_id: str | None,
    payload: dict[str, Any],
    result: dict[str, Any],
    *,
    cache_key: str,
) -> dict[str, Any]:
    path = _matrix_snapshots_path(root, owner_id)
    existing = _read_json(path, [])
    rows = [dict(row) for row in existing if isinstance(row, dict)] if isinstance(existing, list) else []
    context = _matrix_snapshot_context(payload.get("snapshot_context"))
    now = _now_iso()
    snapshot = {
        "schema": "matrix_snapshot.v1",
        "snapshot_id": f"ms_{uuid4().hex[:16]}",
        "created_at": now,
        "instance": str(payload.get("instance") or "0dte"),
        "symbol": str(payload.get("symbol") or "QQQ.US"),
        "cache_key": cache_key,
        "cache_hit": bool(result.get("cache_hit")),
        "source": {
            "run_id": context["source_run_id"],
            "candidate_id": context["source_candidate_id"],
            "candidate_title": context["source_candidate_title"],
            "preset_id": context["preset_id"],
            "preset_title": context["preset_title"],
        },
        "request": _matrix_snapshot_copy(payload),
        "result": _matrix_snapshot_copy(result),
    }
    rows.insert(0, snapshot)
    # Keep enough history for comparison without allowing an unbounded local file.
    _write_json_atomic(path, rows[:100])
    return snapshot


def list_matrix_snapshots(
    *,
    instance: str = "0dte",
    limit: int = 30,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    inst = normalize_instance(instance)
    path = _matrix_snapshots_path(root, owner_id)
    raw = _read_json(path, [])
    rows = [dict(row) for row in raw if isinstance(row, dict) and str(row.get("instance") or "0dte") == inst] if isinstance(raw, list) else []
    rows.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    capped = max(1, min(100, int(limit)))
    return {"ok": True, "items": rows[:capped], "returned": min(len(rows), capped)}


def _matrix_cache_key(root: Path, payload: dict[str, Any], owner_id: str | None) -> str:
    symbol = str(payload.get("symbol") or "QQQ.US").strip().upper()
    kline = str(payload.get("kline") or "1m").strip().lower()
    stem = symbol.replace(".", "_").replace("-", "_")
    files: list[dict[str, Any]] = []
    for path in sorted((root / "data" / "klines").glob(f"{stem}__{kline}__d*.json")):
        try:
            stat = path.stat()
            files.append({"name": path.name, "size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
        except OSError:
            continue
    normalized = {key: value for key, value in payload.items() if key not in {"generate_llm_insight", "owner_id", "snapshot_context"}}
    raw = json.dumps(
        {"schema": "matrix_research.v2", "owner": _normalize_owner_id(owner_id), "request": normalized, "kline_files": files},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _normalize_matrix_request(body: dict[str, Any] | None) -> dict[str, Any]:
    payload = body if isinstance(body, dict) else {}
    inst = normalize_instance(payload.get("instance") or "0dte")
    if inst != "0dte":
        raise AgentStrategyLabError("matrix_research_only_supports_0dte")
    strategy_config = payload.get("strategy_config")
    grid = payload.get("grid")
    if not isinstance(strategy_config, dict) or not isinstance(grid, dict) or not grid:
        raise AgentStrategyLabError("matrix_strategy_config_and_grid_required")
    normalized_grid: dict[str, list[Any]] = {}
    for key, values in grid.items():
        field = str(key or "").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", field):
            raise AgentStrategyLabError("matrix_grid_field_invalid")
        if not isinstance(values, list) or not values or len(values) > 10:
            raise AgentStrategyLabError("matrix_grid_values_required")
        normalized_values: list[Any] = []
        seen_values: set[str] = set()
        for value in values:
            if isinstance(value, float) and not math.isfinite(value):
                raise AgentStrategyLabError("matrix_grid_value_invalid")
            if not isinstance(value, (str, int, float, bool)) or isinstance(value, str) and not value.strip():
                raise AgentStrategyLabError("matrix_grid_value_invalid")
            marker = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
            if marker not in seen_values:
                seen_values.add(marker)
                normalized_values.append(value.strip() if isinstance(value, str) else value)
        if not normalized_values:
            raise AgentStrategyLabError("matrix_grid_values_required")
        normalized_grid[field] = normalized_values
    if len(normalized_grid) > 16:
        raise AgentStrategyLabError("matrix_max_fields_exceeded")
    variable_axes = sum(1 for values in normalized_grid.values() if len(values) > 1)
    if variable_axes > 4:
        raise AgentStrategyLabError("matrix_max_axes_exceeded")
    combinations = 1
    for values in normalized_grid.values():
        combinations *= len(values)
    if combinations > 100:
        raise AgentStrategyLabError("matrix_max_combinations_exceeded")
    screen_days = max(30, min(90, _safe_int(payload.get("screen_days"), 60) or 60))
    full_days = max(screen_days, min(365, _safe_int(payload.get("full_days"), _safe_int(payload.get("days"), 180) or 180)))
    raw_end_date = str(payload.get("end_date") or "").strip()[:10]
    end_date = raw_end_date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_end_date) else None
    return {
        "instance": inst,
        "symbol": str(payload.get("symbol") or strategy_config.get("symbol") or "QQQ.US").strip().upper(),
        "kline": str(payload.get("kline") or "1m").strip().lower(),
        "screen_days": screen_days,
        "full_days": full_days,
        "end_date": end_date,
        "top_k": max(1, min(10, _safe_int(payload.get("top_k"), 5) or 5)),
        "strategy_config": dict(strategy_config),
        "grid": normalized_grid,
        "rth_only": bool(payload.get("rth_only", True)),
        "use_server_kline_cache": bool(payload.get("use_server_kline_cache", True)),
        "suppress_logs": True,
        "generate_llm_insight": bool(payload.get("generate_llm_insight", False)),
        "validation_mode": str(payload.get("validation_mode") or "synthetic_proxy").strip().lower(),
        "snapshot_context": _matrix_snapshot_context(payload.get("snapshot_context")),
    }


def _attach_matrix_version_links(
    result: dict[str, Any],
    payload: dict[str, Any],
    *,
    root: Path,
    owner_id: str | None,
    cache_key: str,
) -> dict[str, Any]:
    """Promote ranked matrix rows into immutable versions with evidence."""
    scoped_owner = _normalize_owner_id(owner_id)
    if not scoped_owner:
        return result
    top = result.get("top") if isinstance(result.get("top"), list) else []
    plan_id = mapping_id("plan", scoped_owner, "0dte", "default")
    experiment_id = mapping_id("experiment", scoped_owner, "0dte", f"matrix:{cache_key}")
    label = str(payload.get("validation_mode") or "synthetic_proxy").lower()
    evidence_kind = (
        "real_option_replay" if "real_option" in label or "replay" in label else
        "shadow_signal" if "shadow" in label else
        "paper_fill" if "paper" in label else
        "live_fill" if "live" in label else
        "synthetic_proxy"
    )
    linked_rows: list[dict[str, Any]] = []
    for rank, raw in enumerate(top, start=1):
        row = dict(raw) if isinstance(raw, dict) else {}
        config = row.get("strategy_config") if isinstance(row.get("strategy_config"), dict) else {}
        if not config:
            linked_rows.append(row)
            continue
        candidate_key = f"matrix:{cache_key}:rank:{rank}"
        stable_candidate_id = mapping_id("candidate", scoped_owner, "0dte", f"matrix:{cache_key}", rank)
        try:
            version = create_strategy_version(
                owner_id=scoped_owner,
                instance="0dte",
                plan_id=plan_id,
                config=config,
                origin="matrix_research",
                operation="matrix_promotion",
                source_ref=f"matrix:{cache_key}:rank:{rank}",
                idempotency_key=candidate_key,
                experiment_id=experiment_id,
                candidate_id=stable_candidate_id,
                metadata={"rank": rank, "grid_params": row.get("grid_params") or {}, "cache_key": cache_key},
                root=root,
            )
            evidence = append_evidence(
                owner_id=scoped_owner,
                instance="0dte",
                version_id=version["version_id"],
                candidate_id=stable_candidate_id,
                kind=evidence_kind,
                result={key: value for key, value in row.items() if key not in {
                    "strategy_config", "strategy_version_id", "workspace_candidate_id", "evidence_ids"
                }},
                source_ref=f"matrix:{cache_key}:rank:{rank}:validation",
                idempotency_key=f"{candidate_key}:evidence",
                dataset_id=cache_key,
                execution_model="parameter_matrix_research",
                windows={"screen_days": payload.get("screen_days"), "full_days": payload.get("full_days")},
                root=root,
            )
        except StrategyVersionError as exc:
            raise AgentStrategyLabError(f"strategy_version_conflict:{exc}") from exc
        row.update({
            "strategy_version_id": version["version_id"],
            "workspace_candidate_id": stable_candidate_id,
            "evidence_ids": [evidence["evidence_id"]],
        })
        linked_rows.append(row)
    result["top"] = linked_rows
    result["strategy_version_experiment_id"] = experiment_id
    return result


def _matrix_load_bars(payload: dict[str, Any], days: int) -> tuple[list[Any], int, int]:
    from api import runtime_bridge as rt
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

    main = rt._m()
    bars_raw = main._resolve_bars_for_backtest_compare(
        str(payload["symbol"]),
        0,
        int(days),
        str(payload["kline"]),
        None,
        use_server_kline_cache=bool(payload.get("use_server_kline_cache", True)),
    )
    end_date = str(payload.get("end_date") or "").strip()[:10]
    if end_date:
        bars_raw = [bar for bar in bars_raw if str(getattr(bar, "date", ""))[:10] <= end_date]
    if not bool(payload.get("rth_only", True)):
        return list(bars_raw), len(bars_raw), 0
    cfg = Qqq0dteConfig.from_dict(dict(payload.get("strategy_config") or {}))
    cfg.symbol = str(payload["symbol"])
    return rt._filter_rth_bars_for_qqq_0dte(list(bars_raw), cfg)


def _matrix_run_rows(
    bars: list[Any],
    payload: dict[str, Any],
    *,
    combinations: list[dict[str, Any]] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> list[dict[str, Any]]:
    _ensure_repo_import_paths()
    from mcp_server.strategy_qqq_0dte.matrix_runner import run_parameter_matrix

    return run_parameter_matrix(
        bars,
        base_strategy_config=dict(payload["strategy_config"]),
        grid=dict(payload["grid"]),
        symbol=str(payload["symbol"]),
        suppress_logs=True,
        combinations=combinations,
        progress_callback=progress_callback,
    )


def _matrix_rank_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(row: dict[str, Any]) -> tuple[float, float, float]:
        return (
            _safe_float(row.get("realized_pnl"), -float("inf")),
            _safe_float(row.get("win_rate_pct"), 0.0),
            _safe_float(row.get("closed_trades"), 0.0),
        )

    return sorted((dict(row) for row in rows if isinstance(row, dict)), key=key, reverse=True)


def _matrix_rule_summary(result: dict[str, Any]) -> str:
    rows = result.get("top") if isinstance(result.get("top"), list) else []
    if not rows:
        return "两阶段筛选没有得到可比较组合。请先检查标的 K 线覆盖和最小平仓笔数。"
    best = rows[0] if isinstance(rows[0], dict) else {}
    return (
        f"已先用 {result.get('screen_days')} 天粗筛，再用 {result.get('full_days')} 天复验。"
        f"当前第一名实现收益 {round(_safe_float(best.get('realized_pnl')), 2)}，"
        f"胜率 {round(_safe_float(best.get('win_rate_pct')), 2)}%，平仓 {int(_safe_float(best.get('closed_trades')))} 笔。"
        "该结果只用于缩小候选范围；下一轮建议仅调整 1 至 2 个参数轴，并在真实行情回放中复核。"
    )


def _matrix_assistant_insight(result: dict[str, Any], requested: bool) -> dict[str, Any]:
    fallback = _matrix_rule_summary(result)
    if not requested:
        return {"source": "rule", "available": True, "text": fallback, "note": "未请求 LLM，已生成规则摘要。"}
    try:
        from api import main as main_module

        report = json.dumps({"screening": result.get("screening_top"), "final": result.get("top")}, ensure_ascii=False)
        text = main_module._call_tradingagents_chat_completion(
            symbol=str(result.get("symbol") or "QQQ.US"),
            market="us",
            user_question="请只解读这份参数矩阵结果：指出样本不足或过拟合风险，并建议下一轮仅保留的一到两个参数轴。不要生成交易指令，不要重新计算数据。",
            report_markdown=report,
        )
        if text:
            return {"source": "llm", "available": True, "text": text, "note": "LLM 仅解读已完成的本地计算结果。"}
    except Exception:
        pass
    return {"source": "rule", "available": False, "text": fallback, "note": "未配置或暂时无法访问 LLM，已生成规则摘要。"}


# The one-click tuner deliberately keeps the search space small and explicit.
# A bounded grid makes the result reproducible and avoids turning a noisy
# validation window into an unconstrained optimizer.
AUTO_TUNE_GRIDS: dict[str, dict[str, list[Any]]] = {
    "reaction_zone": {
        "reaction_zone_width_pct": [0.08, 0.1, 0.12],
        "psychological_step": [1, 2.5, 5],
        "volume_spike_multiplier": [1.5, 2, 2.5],
    },
    "reaction_zone_pro": {
        "reaction_zone_width_pct": [0.08, 0.1, 0.12],
        "reaction_zone_pro_max_chase_pct_ui": [0.15, 0.25, 0.35],
        "reaction_zone_pro_pullback_tolerance_pct_ui": [0.08, 0.12, 0.18],
    },
    "morning_strangle": {
        "strangle_range_pct_ui": [0.25, 0.4, 0.6],
        "strangle_take_profit_return_ui": [35, 50, 65],
        "strangle_stop_loss_return_ui": [25, 35, 45],
    },
    "morning_strangle_pro": {
        "strangle_pro_near_leg_otm_steps": [0, 1, 2],
        "strangle_pro_far_leg_otm_steps": [5, 7, 9],
        "strangle_pro_opening_range_minutes": [5, 8, 10],
    },
    "morning_double_strangle": {
        "double_strangle_combo_take_profit_pct_ui": [35, 50, 65],
        "double_strangle_combo_stop_loss_pct_ui": [25, 35, 45],
        "double_strangle_single_leg_stop_loss_pct_ui": [30, 45, 60],
    },
    "morning_directional": {
        "directional_up_pct_ui": [0.2, 0.35, 0.5],
        "directional_down_pct_ui": [0.2, 0.35, 0.5],
        "directional_take_profit_return_ui": [35, 50, 65],
    },
    "gamma_scalping": {
        "gamma_hard_stop_loss_pct_ui": [20, 30, 40],
        "gamma_take_profit_min_return_ui": [25, 40, 55],
        "gamma_vwap_deviation_pct_ui": [0.15, 0.25, 0.4],
    },
    "gamma_pro": {
        "gamma_pro_hard_stop_loss_pct_ui": [20, 30, 40],
        "gamma_pro_take_profit_return_ui": [40, 55, 70],
        "gamma_pro_breakout_confirm_bars": [0, 1, 2],
    },
    "opening_orb_retest_pro": {
        "orb_retest_opening_range_minutes": [5, 8, 12],
        "orb_retest_breakout_confirm_bars": [0, 1, 2],
        "orb_retest_max_hold_minutes": [30, 45, 60],
    },
    "oa_orb_60m_0dte": {
        "orb_retest_opening_range_minutes": [60, 75, 90],
        "orb_retest_breakout_confirm_bars": [1, 2, 3],
        "orb_retest_volume_ratio_min": [1.0, 1.2, 1.5],
    },
}


def _auto_tune_grid(strategy_variant: str, base_config: dict[str, Any]) -> dict[str, list[Any]]:
    variant = normalize_lab_strategy_variant(strategy_variant)
    if variant == "multi_strategy":
        # The multi-strategy selector is categorical; tune the shared Pro
        # controls while preserving the configured strategy order.
        variant = "gamma_pro"
    configured = AUTO_TUNE_GRIDS.get(variant) or AUTO_TUNE_GRIDS["gamma_pro"]
    return {key: list(values) for key, values in configured.items()}


def _auto_tune_journal_feedback(owner_id: str | None) -> dict[str, Any]:
    """Load the latest review profile as a soft constraint for tuning.

    The journal is user supplied and may be missing or malformed. Tuning must
    still work in that case, so this helper deliberately returns a small,
    JSON-safe payload and never raises.
    """
    try:
        from api.services.shadow_journal_service import load_shadow_journal_latest

        raw = load_shadow_journal_latest(owner_id, "options")
    except Exception:
        return {"available": False, "reason": "journal_unavailable", "warnings": [], "constraints": {}}
    if not isinstance(raw, dict):
        return {"available": False, "reason": "journal_invalid", "warnings": [], "constraints": {}}
    summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
    if not summary:
        return {"available": False, "reason": str(raw.get("reason") or "summary_missing"), "warnings": [], "constraints": {}}
    total_turnover = _safe_float(summary.get("total_turnover"), 0.0)
    total_fee = _safe_float(summary.get("total_fee"), 0.0)
    fee_ratio_pct = (total_fee / total_turnover * 100.0) if total_turnover > 0 else None
    warnings = []
    for row in raw.get("behavior") if isinstance(raw.get("behavior"), list) else []:
        if isinstance(row, dict) and str(row.get("severity") or "").lower() in {"warn", "error"}:
            title = str(row.get("title") or "").strip()
            if title:
                warnings.append(title[:120])
    pnl = summary.get("total_pnl")
    pnl_value = _safe_float(pnl, 0.0) if pnl is not None else None
    pl_ratio = summary.get("profit_loss_ratio")
    pl_ratio_value = _safe_float(pl_ratio, 0.0) if pl_ratio is not None else None
    constraints = {
        "prefer_profit_factor_floor": bool(pl_ratio_value is not None and pl_ratio_value < 1.0) or bool(pnl_value is not None and pnl_value < 0),
        "prefer_cost_resilient": bool(fee_ratio_pct is not None and fee_ratio_pct >= 0.15),
        "fee_ratio_pct": round(fee_ratio_pct, 6) if fee_ratio_pct is not None else None,
    }
    return {
        "available": True,
        "summary": {
            "total_trades": _safe_int(summary.get("total_trades"), 0),
            "days": _safe_int(summary.get("days"), 0),
            "total_pnl": pnl_value,
            "win_rate_pct": summary.get("win_rate_pct"),
            "profit_loss_ratio": pl_ratio_value,
            "avg_hold_days": summary.get("avg_hold_days"),
            "fee_ratio_pct": constraints["fee_ratio_pct"],
        },
        "warnings": warnings[:8],
        "constraints": constraints,
    }


def _auto_tune_validation_profile(run: dict[str, Any]) -> dict[str, Any]:
    candidate = (run.get("candidates") or [{}])[0] if isinstance(run, dict) else {}
    validation = candidate.get("validation") if isinstance(candidate, dict) and isinstance(candidate.get("validation"), dict) else {}
    summary = validation.get("summary") if isinstance(validation.get("summary"), dict) else {}
    blockers = validation.get("blockers") if isinstance(validation.get("blockers"), list) else []
    rows = validation.get("rows") if isinstance(validation.get("rows"), list) else []
    if str(validation.get("mode") or "").strip().lower() == "real_option_walk_forward":
        # Holdout failures are reported separately and must never affect the
        # ranking tuple used by one-click tuning.
        blockers = sorted(
            {
                str(blocker)
                for row in rows
                if isinstance(row, dict)
                for blocker in (row.get("blockers") if isinstance(row.get("blockers"), list) else [])
                if str(blocker)
            }
        )
    return_values: list[float] = []
    pf_values: list[float] = []
    closed_values: list[int] = []
    drawdowns: list[float] = []
    consec_values: list[int] = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("ok"):
            continue
        metrics = row.get("metrics") if isinstance(row.get("metrics"), dict) else {}
        value = metrics.get("capital_return_pct", metrics.get("return_pct"))
        try:
            value_f = float(value)
            if math.isfinite(value_f):
                return_values.append(value_f)
        except Exception:
            pass
        try:
            pf = float(metrics.get("profit_factor"))
            if math.isfinite(pf):
                pf_values.append(pf)
        except Exception:
            pass
        closed_values.append(_safe_int(metrics.get("closed_trades"), 0))
        drawdowns.append(_safe_float(metrics.get("max_drawdown_usd"), 0.0))
        consec_values.append(_safe_int(metrics.get("max_consecutive_losses"), 0))
    if not return_values:
        fallback = summary.get("avg_capital_return_pct", summary.get("avg_return_pct"))
        try:
            fallback_f = float(fallback)
            if math.isfinite(fallback_f):
                return_values = [fallback_f]
        except Exception:
            pass
    if not pf_values:
        pf = summary.get("avg_profit_factor")
        try:
            pf_f = float(pf)
            if math.isfinite(pf_f):
                pf_values = [pf_f]
        except Exception:
            pass
    min_closed = min(closed_values) if closed_values else _safe_int(summary.get("min_closed_trades"), 0)
    max_consec = max(consec_values) if consec_values else _safe_int(summary.get("max_consecutive_losses"), 999)
    worst_drawdown = min(drawdowns) if drawdowns else _safe_float(summary.get("worst_drawdown_usd"), 0.0)
    median_return = median(return_values) if return_values else -1e9
    return_std = pstdev(return_values) if len(return_values) > 1 else 0.0
    worst_return = min(return_values) if return_values else -1e9
    positive_windows = sum(1 for value in return_values if value > 0)
    window_count = len(return_values)
    median_pf = median(pf_values) if pf_values else 0.0
    return {
        "passed": bool(validation.get("selection_passed", validation.get("passed"))),
        "selection_passed": bool(validation.get("selection_passed", validation.get("passed"))),
        "holdout_passed": bool(validation.get("holdout_passed", validation.get("passed"))),
        "mode": str(validation.get("mode") or "synthetic_proxy"),
        "blockers": list(blockers),
        "window_count": window_count,
        "positive_windows": positive_windows,
        "median_return_pct": round(median_return, 6),
        "worst_return_pct": round(worst_return, 6),
        "return_std_pct": round(return_std, 6),
        "median_profit_factor": round(median_pf, 6),
        "min_closed_trades": min_closed,
        "worst_drawdown_usd": round(worst_drawdown, 6),
        "max_consecutive_losses": max_consec,
    }


def _auto_tune_feedback_fit(profile: dict[str, Any], feedback: dict[str, Any]) -> tuple[int, list[str]]:
    if not feedback.get("available"):
        return 1, []
    constraints = feedback.get("constraints") if isinstance(feedback.get("constraints"), dict) else {}
    fit = 1
    reasons: list[str] = []
    if constraints.get("prefer_profit_factor_floor"):
        if _safe_float(profile.get("median_profit_factor"), 0.0) < 1.0:
            fit = 0
            reasons.append("复盘盈亏质量偏弱，候选中位 Profit Factor 未达到 1")
        else:
            reasons.append("按复盘盈亏质量约束，优先保留 Profit Factor ≥ 1 的候选")
    if constraints.get("prefer_cost_resilient"):
        reasons.append(f"按复盘费用率 {constraints.get('fee_ratio_pct')}% 启用成本韧性约束")
    return fit, reasons


def _auto_tune_validation_score(
    run: dict[str, Any],
    *,
    stress_passed: bool = True,
    feedback_fit: int = 1,
) -> tuple[int, int, int, int, float, float, float, float, int, float, int, int]:
    """Rank by gates first, then by worst-case and dispersion-aware metrics."""
    profile = _auto_tune_validation_profile(run)
    # A tuple keeps selection deterministic and makes the decision trace easy
    # to inspect after the asynchronous task has completed.
    return (
        1 if profile["passed"] else 0,
        1 if stress_passed else 0,
        int(feedback_fit),
        int(profile["positive_windows"]),
        float(profile["worst_return_pct"]),
        float(profile["median_return_pct"]),
        -float(profile["return_std_pct"]),
        float(profile["median_profit_factor"]),
        int(profile["min_closed_trades"]),
        -abs(float(profile["worst_drawdown_usd"])),
        -int(profile["max_consecutive_losses"]),
        -len(profile["blockers"]),
    )


AUTO_TUNE_STRESS_FACTORS = (1.5, 2.0)


def auto_tune_candidate_run(
    source_run_id: str,
    candidate_id: str,
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    backtest_runner: BacktestRunner | None = None,
    progress_callback: Callable[[int, str, str], None] | None = None,
) -> dict[str, Any]:
    """Run a bounded matrix search and revalidate the best robust candidates.

    This is intentionally research-only. It never writes live worker config,
    approves a candidate, starts a worker, or sends an order.
    """
    root = root or default_root()
    payload = body if isinstance(body, dict) else {}
    source = get_lab_run(source_run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(source, dict):
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(source, candidate_id)
    if source.get("plan_origin") or candidate.get("plan_origin"):
        raise AgentStrategyLabError("strategy_plan_conflict:请返回统一配置修改参数，再重新提交验证。")
    inst = normalize_instance(payload.get("instance") or source.get("instance"))
    if inst != "0dte":
        raise AgentStrategyLabError("auto_tune_only_supports_0dte")
    base_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    if base_config.get("strategy_variant") == "oa_orb_credit_60m_0dte":
        raise AgentStrategyLabError("native_credit_spread_use_unified_config_revalidation:信用价差参数请通过统一配置修改并重新滚动验证。")
    if not base_config:
        raise AgentStrategyLabError("candidate_strategy_config_missing")
    windows = _normalize_validation_windows(payload.get("validation_windows_days") or (source.get("request") or {}).get("validation_windows_days"))
    source_request = source.get("request") if isinstance(source.get("request"), dict) else {}
    requested_validation_mode = str(payload.get("validation_mode") or source_request.get("validation_mode") or "").strip().lower()
    _auto_history, _auto_history_days = _real_option_history(root)
    real_option_mode = requested_validation_mode in {"real_option", "real_option_walk_forward", "walk_forward_real_option"} or (
        requested_validation_mode not in {"synthetic", "synthetic_proxy"} and bool(_auto_history_days)
    )
    validation_mode = "real_option_walk_forward" if real_option_mode else None
    walk_forward_config = payload.get("walk_forward") if isinstance(payload.get("walk_forward"), dict) else (source_request.get("walk_forward") if isinstance(source_request.get("walk_forward"), dict) else {})
    matrix_end_date = None
    if real_option_mode:
        _matrix_underlying_quality, _matrix_underlying_days = _underlying_kline_coverage(
            root,
            str(base_config.get("symbol") or "QQQ.US"),
            str(payload.get("kline") or "1m"),
        )
        _matrix_protocol = _real_option_walk_forward_folds(
            _auto_history_days & _matrix_underlying_days,
            holdout_days=_safe_int(walk_forward_config.get("holdout_days"), 0) or None,
            validation_days=_safe_int(walk_forward_config.get("validation_days"), 0) or None,
            min_train_days=_safe_int(walk_forward_config.get("min_train_days"), 20) or 20,
            fold_count=_safe_int(walk_forward_config.get("fold_count"), 3) or 3,
        )
        _matrix_selection_days = _matrix_protocol.get("selection_days") if isinstance(_matrix_protocol, dict) else []
        if _matrix_selection_days:
            matrix_end_date = max(_matrix_selection_days)
    top_k = max(1, min(10, _safe_int(payload.get("top_k"), 8) or 8))
    grid = _auto_tune_grid(str(base_config.get("strategy_variant") or ""), base_config)
    journal_feedback = _auto_tune_journal_feedback(owner_id)
    if progress_callback:
        progress_callback(3, "matrix", "开始一键调参：先筛选参数组合")
    matrix_result = run_matrix_research(
        {
            "instance": inst,
            "symbol": str(base_config.get("symbol") or "QQQ.US"),
            "kline": str(payload.get("kline") or "1m"),
            "screen_days": min(90, max(30, _safe_int(payload.get("screen_days"), 60) or 60)),
            "full_days": max(windows),
            "end_date": matrix_end_date,
            "top_k": top_k,
            "strategy_config": base_config,
            "grid": grid,
            "rth_only": bool(payload.get("rth_only", True)),
            "use_server_kline_cache": bool(payload.get("use_server_kline_cache", True)),
            "generate_llm_insight": False,
            "snapshot_context": {
                "source_run_id": str(source.get("run_id") or source_run_id),
                "source_candidate_id": str(candidate.get("candidate_id") or candidate_id),
                "source_candidate_title": str(candidate.get("title") or candidate_id),
                "preset_id": "auto-tune",
                "preset_title": "一键调参",
                "sort_mode": "balanced",
                "min_closed_trades": 1,
                "validation_windows_days": windows,
            },
        },
        root=root,
        owner_id=owner_id,
        progress_callback=(
            (lambda pct, stage, text: progress_callback(3 + int(max(0, min(100, pct)) * 0.45), stage, text))
            if progress_callback
            else None
        ),
    )
    matrix_rows = matrix_result.get("top") if isinstance(matrix_result.get("top"), list) else []
    if not matrix_rows:
        raise AgentStrategyLabError("auto_tune_no_matrix_results")

    attempts: list[dict[str, Any]] = []
    selected: tuple[tuple[Any, ...], dict[str, Any], dict[str, Any], list[dict[str, Any]], dict[str, Any], list[str]] | None = None
    for index, row in enumerate(matrix_rows[:top_k], start=1):
        config = row.get("strategy_config") if isinstance(row, dict) and isinstance(row.get("strategy_config"), dict) else {}
        if not config:
            continue
        if progress_callback:
            progress_callback(55 + int((index - 1) * 35 / max(1, top_k)), "validation", f"复验调参组合 {index}/{min(top_k, len(matrix_rows))}")
        patch = compact_strategy_patch(base_config, config)
        revalidated = revalidate_candidate_run(
            source_run_id,
            candidate_id,
            {
                "instance": inst,
                "validation_windows_days": windows,
                "kline": str(payload.get("kline") or "1m"),
                "use_server_kline_cache": bool(payload.get("use_server_kline_cache", True)),
                "rth_only": bool(payload.get("rth_only", True)),
                "validation_mode": validation_mode or "synthetic_proxy",
                "walk_forward": walk_forward_config,
                "edited_strategy_config_patch": patch,
                "matrix_research": {
                    "source": "agent_strategy_lab_auto_tune",
                    "grid_params": row.get("grid_params") or {},
                    "rank": index,
                    "combinations_run": matrix_result.get("combinations_run", 0),
                    "sample_days": matrix_result.get("full_days", matrix_result.get("days", 0)),
                },
            },
            root=root,
            owner_id=owner_id,
            backtest_runner=backtest_runner,
            progress_callback=None,
        )
        tuned_run = revalidated.get("run") if isinstance(revalidated, dict) else None
        if not isinstance(tuned_run, dict):
            continue
        tuned_candidate = (tuned_run.get("candidates") or [{}])[0]
        validation = tuned_candidate.get("validation") if isinstance(tuned_candidate, dict) else {}
        stress_results: list[dict[str, Any]] = []
        # Production Lab runs retain data_quality and use the real runner. A
        # caller may inject only a matrix/revalidation stub (for example in a
        # dry-run or unit test); skip the expensive stress pass in that mode.
        stress_enabled = bool(payload.get("cost_stress", True)) and (
            backtest_runner is not None or isinstance(source.get("data_quality"), dict)
        )
        stress_passed = True
        # Re-run the same windows with materially worse option slippage. This
        # filters out combinations whose apparent edge disappears after costs.
        for factor in AUTO_TUNE_STRESS_FACTORS if stress_enabled else ():
            tuned_config = tuned_candidate.get("strategy_config") if isinstance(tuned_candidate, dict) and isinstance(tuned_candidate.get("strategy_config"), dict) else config
            stress_config = dict(tuned_config) if isinstance(tuned_config, dict) else dict(config)
            base_slippage = _safe_float(stress_config.get("option_slippage_pct"), 0.05)
            stress_config["option_slippage_pct"] = round(min(1.0, max(0.0, base_slippage) * factor), 8)
            stress_cost_model = {
                "commission_per_contract": 0.65,
                "slippage_per_share": round((_safe_float(stress_config.get("oa_credit_slippage_per_leg"), .02) if stress_config.get("strategy_variant") == "oa_orb_credit_60m_0dte" else .02) * factor, 6),
            } if real_option_mode else None
            try:
                stress_validation = validate_candidate(
                    {"strategy_config": stress_config},
                    instance=inst,
                    windows_days=windows,
                    kline=str(payload.get("kline") or "1m"),
                    use_server_kline_cache=bool(payload.get("use_server_kline_cache", True)),
                    rth_only=bool(payload.get("rth_only", True)),
                    backtest_runner=backtest_runner,
                    root=root,
                    data_quality=source.get("data_quality") if isinstance(source.get("data_quality"), dict) else None,
                    validation_mode=validation_mode,
                    walk_forward_config=walk_forward_config,
                    cost_model=stress_cost_model,
                )
            except Exception as exc:
                stress_validation = {"passed": False, "blockers": [f"cost_stress_failed:{exc}"]}
            stress_profile = _auto_tune_validation_profile({"candidates": [{"validation": stress_validation}]})
            factor_passed = bool(
                stress_validation.get("selection_passed", stress_validation.get("passed"))
            ) if isinstance(stress_validation, dict) else False
            stress_passed = stress_passed and factor_passed
            stress_results.append({
                "slippage_factor": factor,
                "slippage_pct": stress_config.get("option_slippage_pct"),
                "passed": factor_passed,
                "summary": {
                    "worst_return_pct": stress_profile["worst_return_pct"],
                    "median_return_pct": stress_profile["median_return_pct"],
                    "min_closed_trades": stress_profile["min_closed_trades"],
                    "median_profit_factor": stress_profile["median_profit_factor"],
                },
                "blockers": list(stress_validation.get("blockers") or []) if isinstance(stress_validation, dict) else [],
            })
        profile = _auto_tune_validation_profile(tuned_run)
        feedback_fit, feedback_reasons = _auto_tune_feedback_fit(profile, journal_feedback)
        score = _auto_tune_validation_score(tuned_run, stress_passed=stress_passed, feedback_fit=feedback_fit)
        attempts.append({
            "rank": index,
            "grid_params": row.get("grid_params") or {},
            "run_id": tuned_run.get("run_id"),
            "passed": bool(profile.get("selection_passed")) if isinstance(profile, dict) else bool(validation.get("passed")) if isinstance(validation, dict) else False,
            "holdout_passed": bool(profile.get("holdout_passed")) if isinstance(profile, dict) else bool(validation.get("holdout_passed")) if isinstance(validation, dict) else False,
            "stress_passed": stress_passed,
            "cost_stress_enabled": stress_enabled,
            "score": list(score),
            "blockers": list(validation.get("blockers") or []) if isinstance(validation, dict) else [],
            "robustness": profile,
            "cost_stress": stress_results,
            "feedback_fit": feedback_fit,
            "feedback_reasons": feedback_reasons,
        })
        if selected is None or score > selected[0]:
            selected = (score, tuned_run, row, stress_results, profile, feedback_reasons)

    if selected is None:
        raise AgentStrategyLabError("auto_tune_no_validated_candidates")
    selected_score, selected_run, selected_row, selected_stress, selected_profile, selected_feedback_reasons = selected
    selected_attempt = next((item for item in attempts if item.get("run_id") == selected_run.get("run_id")), {})
    selected_run["auto_tune"] = {
        "mode": "bounded_matrix_search",
        "protocol": "real_option_walk_forward_v1" if real_option_mode else "multi_window_robustness_v2",
        "validation_mode": validation_mode or "synthetic_proxy",
        "walk_forward": walk_forward_config,
        "source_run_id": str(source.get("run_id") or source_run_id),
        "source_candidate_id": str(candidate.get("candidate_id") or candidate_id),
        "grid": grid,
        "combinations_run": matrix_result.get("combinations_run", 0),
        "attempts": attempts,
        "selected_rank": next((item.get("rank") for item in attempts if item.get("run_id") == selected_run.get("run_id")), None),
        "selected_score": list(selected_score),
        "selected_grid_params": selected_row.get("grid_params") or {},
        "selected_passed": bool(((selected_run.get("candidates") or [{}])[0].get("validation") or {}).get("passed")),
        "selected_selection_passed": bool(selected_profile.get("selection_passed")),
        "selected_holdout_passed": bool(selected_profile.get("holdout_passed")),
        "selected_robustness": selected_profile,
        "selected_cost_stress": selected_stress,
        "cost_stress_enabled": bool(selected_attempt.get("cost_stress_enabled")),
        "journal_feedback": journal_feedback,
        "feedback_reasons": selected_feedback_reasons,
        "stress_factors": list(AUTO_TUNE_STRESS_FACTORS),
        "note": "系统先按验证闸门，再按成本压力测试、复盘约束和跨窗口最差表现选择候选；未达到通过闸门时不会伪造通过状态，也不会自动审批。",
    }
    # Persist the selected run with the tuning trace so a page reload retains
    # the decision path and the alternatives that were tested.
    runs = _load_runs(root, owner_id)
    for index, row in enumerate(runs):
        if str(row.get("run_id") or "") == str(selected_run.get("run_id") or ""):
            runs[index] = selected_run
            break
    _save_runs(root, runs, owner_id)
    if progress_callback:
        progress_callback(100, "done", "一键调参完成，已生成候选验证结果")
    return {"ok": True, "run": selected_run, "matrix_result": matrix_result, "attempts": attempts}


def run_matrix_research(
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    progress_callback: Callable[[int, str, str], None] | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    payload = _normalize_matrix_request(body)
    cache_key = _matrix_cache_key(root, payload, owner_id)
    cache_path = _matrix_cache_path(root, owner_id, cache_key)
    cached = _read_json(cache_path, {})
    if isinstance(cached, dict) and cached.get("stage") == "completed" and isinstance(cached.get("result"), dict):
        result = dict(cached["result"])
        result["cache_hit"] = True
        result = _attach_matrix_version_links(result, payload, root=root, owner_id=owner_id, cache_key=cache_key)
        snapshot = _save_matrix_snapshot(root, owner_id, payload, result, cache_key=cache_key)
        result["snapshot_id"] = snapshot["snapshot_id"]
        if progress_callback:
            progress_callback(100, "done", "已复用相同数据和参数的矩阵缓存")
        return result

    total_combinations = 1
    for values in payload["grid"].values():
        total_combinations *= len(values)
    screening_rows: list[dict[str, Any]] = []
    if isinstance(cached, dict) and cached.get("stage") == "screening_completed" and isinstance(cached.get("screening_rows"), list):
        screening_rows = [dict(row) for row in cached["screening_rows"] if isinstance(row, dict)]
        if progress_callback:
            progress_callback(42, "screening_cache", "已恢复 60 天粗筛检查点")
    else:
        if progress_callback:
            progress_callback(3, "screening_data", f"加载 {payload['screen_days']} 天 RTH 1 分钟 K 线")
        bars, rth_count, _non_rth = _matrix_load_bars(payload, int(payload["screen_days"]))
        if progress_callback:
            progress_callback(6, "screening", f"开始 {payload['screen_days']} 天粗筛，共 {total_combinations} 组")
        screening_rows = _matrix_run_rows(
            bars,
            payload,
            progress_callback=lambda done, total: progress_callback(
                6 + int(36 * done / max(1, total)), "screening", f"{payload['screen_days']} 天粗筛：{done}/{total}"
            ) if progress_callback else None,
        )
        _write_json_atomic(
            cache_path,
            {"schema": "matrix_research.v2", "stage": "screening_completed", "payload": payload, "screening_rows": screening_rows, "screening_bar_count_rth": rth_count},
        )

    ranked_screening = _matrix_rank_rows(screening_rows)
    selected = ranked_screening[: int(payload["top_k"])]
    selected_params = [dict(row.get("grid_params") or {}) for row in selected]
    if not selected_params:
        raise AgentStrategyLabError("matrix_screening_no_results")
    if progress_callback:
        progress_callback(45, "validation_data", f"加载 {payload['full_days']} 天复验数据")
    full_bars, full_rth_count, _non_rth = _matrix_load_bars(payload, int(payload["full_days"]))
    final_rows = _matrix_run_rows(
        full_bars,
        payload,
        combinations=selected_params,
        progress_callback=lambda done, total: progress_callback(
            48 + int(47 * done / max(1, total)), "validation", f"{payload['full_days']} 天复验：{done}/{total}"
        ) if progress_callback else None,
    )
    result = {
        "symbol": payload["symbol"],
        "days": payload["full_days"],
        "screen_days": payload["screen_days"],
        "full_days": payload["full_days"],
        "end_date": payload.get("end_date"),
        "bar_count_rth": full_rth_count,
        "screening_combinations": len(screening_rows),
        "full_combinations": len(final_rows),
        "combinations_run": len(final_rows),
        "screening_top": selected,
        "top": _matrix_rank_rows(final_rows),
        "cache_hit": False,
        "disclaimer": "先用较短窗口粗筛，再用较长窗口复验；若设置 end_date，所有矩阵数据均截断在该日期。仅供研究，不会修改实盘配置、启动 Worker 或发送订单。",
    }
    result["assistant_insight"] = _matrix_assistant_insight(result, bool(payload.get("generate_llm_insight")))
    result = _attach_matrix_version_links(result, payload, root=root, owner_id=owner_id, cache_key=cache_key)
    _write_json_atomic(cache_path, {"schema": "matrix_research.v2", "stage": "completed", "payload": payload, "result": result})
    snapshot = _save_matrix_snapshot(root, owner_id, payload, result, cache_key=cache_key)
    result["snapshot_id"] = snapshot["snapshot_id"]
    if progress_callback:
        progress_callback(100, "done", "参数矩阵研究完成")
    return result


def _run_matrix_research_task(task_id: str, body: dict[str, Any], root: Path | None = None, owner_id: str | None = None) -> None:
    with _TASK_LOCK:
        task = _TASKS.get(task_id)
        if not task:
            return
        task["status"] = "running"
        task["started_at"] = _now_iso()
        task["updated_at"] = task["started_at"]
    try:
        result = run_matrix_research(
            body,
            root=root,
            owner_id=owner_id,
            progress_callback=lambda pct, stage, text: _set_task_progress(task_id, pct=pct, stage=stage, text=text),
        )
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task.update({"status": "completed", "completed_at": _now_iso(), "updated_at": _now_iso(), "progress_pct": 100, "progress_stage": "done", "progress_text": "参数矩阵研究完成", "matrix_result": result})
    except Exception as exc:
        with _TASK_LOCK:
            task = _TASKS.get(task_id)
            if task is not None:
                task.update({"status": "failed", "completed_at": _now_iso(), "updated_at": _now_iso(), "progress_stage": "failed", "progress_text": "参数矩阵研究失败", "error": str(exc)})


def create_matrix_research_task(
    body: dict[str, Any] | None = None,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    payload = _normalize_matrix_request(body)
    task_id = f"aslt_{uuid4().hex[:16]}"
    now = _now_iso()
    scoped_owner = _normalize_owner_id(owner_id)
    task = {
        "task_id": task_id, "status": "queued", "created_at": now, "updated_at": now,
        "instance": "0dte", "owner_id": scoped_owner or None,
        "request": {**payload, "mode": "parameter_matrix_research", "owner_id": scoped_owner or None},
        "progress_pct": 0, "progress_stage": "queued", "progress_text": "等待参数矩阵后台任务执行",
        "events": [{"ts": now, "stage": "queued", "pct": 0, "text": "参数矩阵任务已创建"}],
    }
    with _TASK_LOCK:
        _TASKS[task_id] = task
        _TASK_FUTURES[task_id] = _TASK_EXECUTOR.submit(_run_matrix_research_task, task_id, dict(task["request"]), root, scoped_owner or None)
    return {"ok": True, "async_run": True, "task": _task_view(task)}


def get_lab_task(task_id: str, owner_id: str | None = None) -> dict[str, Any]:
    tid = str(task_id or "").strip()
    with _TASK_LOCK:
        task = _TASKS.get(tid)
        if not task:
            raise AgentStrategyLabError("task_not_found")
        scoped_owner = _normalize_owner_id(owner_id)
        if scoped_owner and str(task.get("owner_id") or "").strip().lower() not in {"", scoped_owner}:
            raise AgentStrategyLabError("task_not_found")
        return {"ok": True, "task": _task_view(task)}


def list_lab_tasks(instance: str | None = None, limit: int = 20, owner_id: str | None = None) -> dict[str, Any]:
    inst = normalize_instance(instance) if instance else None
    scoped_owner = _normalize_owner_id(owner_id)
    with _TASK_LOCK:
        rows = list(_TASKS.values())
    if inst:
        rows = [x for x in rows if str(x.get("instance") or "") == inst]
    if scoped_owner:
        rows = [x for x in rows if str(x.get("owner_id") or "").strip().lower() in {"", scoped_owner}]
    rows.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    lim = max(1, min(100, int(limit)))
    return {"ok": True, "items": [_task_view(x) for x in rows[:lim]], "returned": min(len(rows), lim)}


def _find_candidate(run: dict[str, Any], candidate_id: str) -> dict[str, Any]:
    cid = str(candidate_id or "").strip()
    for candidate in run.get("candidates") or []:
        if isinstance(candidate, dict) and str(candidate.get("candidate_id") or "") == cid:
            return candidate
    raise AgentStrategyLabError("candidate_not_found")


def _apply_swing_candidate_patch(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base if isinstance(base, dict) else {})
    strategy_patch = patch.get("strategy") if isinstance(patch.get("strategy"), dict) else {}
    flat_strategy_patch = {k: v for k, v in patch.items() if k not in {"strategy", "risk"}}
    out.update(strategy_patch)
    out.update(flat_strategy_patch)
    return {k: v for k, v in out.items() if v is not None}


def approve_candidate(
    run_id: str,
    candidate_id: str,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    force: bool = False,
    approved_by: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    run = get_lab_run(run_id, root=root, owner_id=owner_id).get("run") or {}
    if run.get("plan_origin"):
        from api.services.strategy_plan_config_service import _context, _draft_lock
        _, directory = _context(owner_id or "", str(run.get("instance") or ""), root)
        with _draft_lock(directory / "strategy_plans" / run["instance"]):
            return _approve_candidate_impl(run_id, candidate_id, root=root, owner_id=owner_id, force=force, approved_by=approved_by)
    return _approve_candidate_impl(run_id, candidate_id, root=root, owner_id=owner_id, force=force, approved_by=approved_by)


def _approve_candidate_impl(
    run_id: str,
    candidate_id: str,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
    force: bool = False,
    approved_by: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    runs = _load_runs(root, owner_id)
    rid = str(run_id or "").strip()
    run: dict[str, Any] | None = None
    for row in runs:
        if str(row.get("run_id") or "") == rid:
            run = row
            break
    if run is None:
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(run, candidate_id)
    candidate_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    candidate_patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
    candidate_variant = str(candidate_patch.get("strategy_variant") or candidate_config.get("strategy_variant") or "").strip().lower()
    if candidate_variant in RESEARCH_ONLY_STRATEGY_VARIANTS:
        raise AgentStrategyLabError(
            "research_only_strategy_not_publishable:该公开规则模板当前仅支持回测和影子研究，信用价差执行模型尚未完成。"
        )
    plan_history = None
    if run.get("plan_origin") or candidate.get("plan_origin"):
        from api.services.strategy_plan_config_service import check_plan_candidate, plan_approval_history
        check_plan_candidate(run, candidate, root=root, owner_id=owner_id, approving=True)
        plan_history = plan_approval_history(root, owner_id)
        force = False
    validation = candidate.get("validation") if isinstance(candidate.get("validation"), dict) else {}
    if candidate_variant == "oa_orb_credit_60m_0dte":
        if not validation.get("passed") or validation.get("execution_model") != "orb_native_vertical_credit.v1" or validation.get("config_hash") != _strategy_config_fingerprint(candidate_config):
            raise AgentStrategyLabError("native_credit_spread_validation_required")
        force = False
    if not force and not bool(validation.get("passed")):
        raise AgentStrategyLabError("candidate_validation_not_passed")

    inst = normalize_instance(run.get("instance"))
    resolved_owner = _normalize_owner_id(owner_id or run.get("owner_id"))
    subdir = _data_dir(root, inst, resolved_owner or None)
    cfg_path = subdir / "live_worker_config.json"
    live_config = _read_json(cfg_path, {}) or {}
    if plan_history is not None:
        from api.services.strategy_plan_config_service import _read
        live_config = _read(cfg_path)
    if not isinstance(live_config, dict):
        live_config = {}
    shadow_spec = live_config.get("shadow_candidate") if isinstance(live_config.get("shadow_candidate"), dict) else {}
    if candidate_variant == "oa_orb_credit_60m_0dte":
        if not shadow_spec.get("enabled") or shadow_spec.get("candidate_id") != candidate.get("candidate_id") or shadow_spec.get("config_hash") != _strategy_config_fingerprint(candidate_config):
            raise AgentStrategyLabError("native_credit_spread_shadow_observation_required")
    if (
        inst in {"0dte", "1dte"}
        and not force
        and bool(shadow_spec.get("enabled"))
        and str(shadow_spec.get("candidate_id") or "") == str(candidate.get("candidate_id") or "")
    ):
        observation = _shadow_observation_report(root, resolved_owner or None, shadow_spec, instance=inst)
        if not bool(observation.get("eligible_for_manual_review")):
            raise AgentStrategyLabError("candidate_shadow_observation_not_ready")
    current_sc = live_config.get("strategy_config") if isinstance(live_config.get("strategy_config"), dict) else {}
    candidate_patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
    if candidate_variant == "oa_orb_credit_60m_0dte":
        candidate_patch = dict(candidate_config)
    if not candidate_patch:
        req_variant = run.get("request", {}).get("strategy_variant") if isinstance(run.get("request"), dict) else None
        if normalize_instance(run.get("instance")) == "stock_options_swing":
            candidate_patch = {"strategy": {"strategy_variant": normalize_swing_strategy_variant(req_variant)}}
        else:
            candidate_patch = {"strategy_variant": normalize_lab_strategy_variant(req_variant)}
    approval_id = f"asla_{uuid4().hex[:16]}"
    approved_at = _now_iso()
    publish_journal_details = {
        "approval_id": approval_id,
        "run_id": rid,
        "candidate_id": str(candidate.get("candidate_id") or ""),
        "instance": inst,
        "live_config_path": str(cfg_path),
        "approved_draft_path": str(subdir / "agent_strategy_lab_approved_draft.json"),
        "approvals_path": str(_approvals_path(root, resolved_owner or None)),
        "operation_owner": resolved_owner or None,
    }
    _publish_operation_journal(
        root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
        status="applying", stage="started", details=publish_journal_details,
    )
    if inst == "stock_options_swing":
        previous_config = dict(live_config)
        next_config = json.loads(json.dumps(live_config, ensure_ascii=False, default=str))
        strategy_patch = candidate_patch.get("strategy") if isinstance(candidate_patch.get("strategy"), dict) else {}
        risk_patch = candidate_patch.get("risk") if isinstance(candidate_patch.get("risk"), dict) else {}
        strategy_before = next_config.get("strategy") if isinstance(next_config.get("strategy"), dict) else {}
        risk_before = next_config.get("risk") if isinstance(next_config.get("risk"), dict) else {}
        next_config["strategy"] = {**strategy_before, **strategy_patch}
        next_config["risk"] = {**risk_before, **risk_patch}
        strategy_version_id, canonical_release, approval_evidence_ids = _ensure_approval_version_release(
            root=root,
            owner_id=resolved_owner,
            instance=inst,
            run_id=rid,
            candidate=candidate,
            approval_id=approval_id,
            approved_at=approved_at,
            strategy_config={"strategy": next_config["strategy"], "risk": next_config["risk"]},
            account_id=live_config.get("account_id"),
            broker_provider=live_config.get("broker_provider"),
            dry_run=live_config.get("dry_run") if isinstance(live_config.get("dry_run"), bool) else None,
        )
        _publish_operation_journal(
            root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
            status="stage_completed", stage="canonical_records",
            details={**publish_journal_details, "strategy_version_id": strategy_version_id,
                     "canonical_release_id": canonical_release.get("release_id") if canonical_release else None},
        )
        strategy_release = _strategy_release_payload(
            approval_id=approval_id,
            candidate_id=str(candidate.get("candidate_id") or ""),
            approved_at=approved_at,
            strategy_config={"strategy": next_config["strategy"], "risk": next_config["risk"]},
            strategy_version_id=strategy_version_id,
        )
        next_config["strategy_release"] = strategy_release
        diff = build_patch_diff(previous_config, {"strategy": strategy_patch, "risk": risk_patch})
        _write_json_atomic(cfg_path, next_config)
        _publish_operation_journal(
            root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
            status="stage_completed", stage="live_config",
            details={**publish_journal_details, "strategy_version_id": strategy_version_id},
        )
        approval = {
            "schema": f"{LAB_SCHEMA_VERSION}.approval",
            "approval_id": approval_id,
            "approved_at": approved_at,
            "approved_by": approved_by or None,
            "run_id": rid,
            "candidate_id": str(candidate.get("candidate_id") or ""),
            "instance": inst,
            "owner_id": resolved_owner or None,
            "live_config_path": str(cfg_path),
            "worker_started": False,
            "orders_sent": False,
            "publish_state": "published_pending_worker_restart",
            "worker_reload_required": True,
            "strategy_release": strategy_release,
            "strategy_version_id": strategy_version_id,
            "evidence_ids": approval_evidence_ids,
            "canonical_release_id": canonical_release.get("release_id") if canonical_release else None,
            "strategy_config": next_config.get("strategy"),
            "strategy_config_patch": {"strategy": strategy_patch, "risk": risk_patch},
            "previous_strategy_config": previous_config.get("strategy") if isinstance(previous_config.get("strategy"), dict) else {},
            "previous_config": previous_config,
            "next_config": next_config,
            "diff": diff,
            "validation_summary": validation.get("summary") if isinstance(validation, dict) else {},
        }
        _write_json_atomic(subdir / "agent_strategy_lab_approved_draft.json", approval)
        _publish_operation_journal(
            root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
            status="stage_completed", stage="approved_draft",
            details={**publish_journal_details, "strategy_version_id": strategy_version_id},
        )
        approvals_store = _load_approvals(root, resolved_owner or None)
        approvals_store.append(approval)
        _save_approvals(root, approvals_store, resolved_owner or None)
        _publish_operation_journal(
            root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
            status="stage_completed", stage="approval_history",
            details={**publish_journal_details, "strategy_version_id": strategy_version_id},
        )
        approvals = run.setdefault("approvals", [])
        if isinstance(approvals, list):
            approvals.append(approval)
        run["status"] = "approved"
        run["approved_candidate_id"] = str(candidate.get("candidate_id") or "")
        _save_runs(root, runs, resolved_owner or owner_id)
        _publish_operation_journal(
            root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
            status="committed", stage="run_history",
            details={**publish_journal_details, "strategy_version_id": strategy_version_id},
        )
        return {"ok": True, "approval": approval, "config": next_config}
    effective_patch = dict(candidate_patch) if plan_history is not None or candidate_variant == "oa_orb_credit_60m_0dte" else compact_strategy_patch(current_sc, candidate_patch)
    approved_sc = dict(current_sc)
    approved_sc.update(effective_patch)
    if candidate_variant == "oa_orb_credit_60m_0dte":
        approved_sc = dict(candidate_config)
    previous_config = dict(live_config)
    previous_strategy_config = dict(current_sc)
    next_config = dict(live_config)
    next_config["strategy_config"] = approved_sc
    strategy_version_id, canonical_release, approval_evidence_ids = _ensure_approval_version_release(
        root=root,
        owner_id=resolved_owner,
        instance=inst,
        run_id=rid,
        candidate=candidate,
        approval_id=approval_id,
        approved_at=approved_at,
        strategy_config=approved_sc,
        account_id=live_config.get("account_id"),
        broker_provider=live_config.get("broker_provider"),
        dry_run=live_config.get("dry_run") if isinstance(live_config.get("dry_run"), bool) else None,
    )
    _publish_operation_journal(
        root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
        status="stage_completed", stage="canonical_records",
        details={**publish_journal_details, "strategy_version_id": strategy_version_id,
                 "canonical_release_id": canonical_release.get("release_id") if canonical_release else None},
    )
    strategy_release = _strategy_release_payload(
        approval_id=approval_id,
        candidate_id=str(candidate.get("candidate_id") or ""),
        approved_at=approved_at,
        strategy_config=approved_sc,
        strategy_version_id=strategy_version_id,
    )
    next_config["strategy_release"] = strategy_release
    diff = build_patch_diff(previous_strategy_config, effective_patch)
    _write_json_atomic(cfg_path, next_config)
    _publish_operation_journal(
        root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
        status="stage_completed", stage="live_config",
        details={**publish_journal_details, "strategy_version_id": strategy_version_id},
    )

    approval = {
        "schema": f"{LAB_SCHEMA_VERSION}.approval",
        "approval_id": approval_id,
        "approved_at": approved_at,
        "approved_by": approved_by or None,
        "run_id": rid,
        "candidate_id": str(candidate.get("candidate_id") or ""),
        "instance": inst,
        "owner_id": resolved_owner or None,
        "live_config_path": str(cfg_path),
        "worker_started": False,
        "orders_sent": False,
        "publish_state": "published_pending_worker_restart",
        "worker_reload_required": True,
        "strategy_release": strategy_release,
        "strategy_version_id": strategy_version_id,
        "evidence_ids": approval_evidence_ids,
        "canonical_release_id": canonical_release.get("release_id") if canonical_release else None,
        "strategy_config": approved_sc,
        "strategy_config_patch": effective_patch,
        "previous_strategy_config": previous_strategy_config,
        "previous_config": previous_config,
        "next_config": next_config,
        "diff": diff,
        "validation_summary": validation.get("summary") if isinstance(validation, dict) else {},
    }
    _write_json_atomic(subdir / "agent_strategy_lab_approved_draft.json", approval)
    _publish_operation_journal(
        root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
        status="stage_completed", stage="approved_draft",
        details={**publish_journal_details, "strategy_version_id": strategy_version_id},
    )
    approvals_store = plan_history if plan_history is not None else _load_approvals(root, resolved_owner or None)
    approvals_store.append(approval)
    _save_approvals(root, approvals_store, resolved_owner or None)
    _publish_operation_journal(
        root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
        status="stage_completed", stage="approval_history",
        details={**publish_journal_details, "strategy_version_id": strategy_version_id},
    )
    approvals = run.setdefault("approvals", [])
    if isinstance(approvals, list):
        approvals.append(approval)
    run["status"] = "approved"
    run["approved_candidate_id"] = str(candidate.get("candidate_id") or "")
    _save_changed_run(root, run, runs, resolved_owner or owner_id)
    _publish_operation_journal(
        root=root, owner_id=resolved_owner, instance=inst, operation_id=approval_id,
        status="committed", stage="run_history",
        details={**publish_journal_details, "strategy_version_id": strategy_version_id},
    )
    return {"ok": True, "approval": approval, "config": next_config}


def preview_candidate_diff(
    run_id: str,
    candidate_id: str,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    run = get_lab_run(run_id, root, owner_id=owner_id).get("run")
    if not isinstance(run, dict):
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(run, candidate_id)
    from api.services.strategy_plan_config_service import check_plan_candidate
    check_plan_candidate(run, candidate, root=root, owner_id=owner_id)
    inst = normalize_instance(run.get("instance"))
    resolved_owner = _normalize_owner_id(owner_id or run.get("owner_id"))
    cfg_path = _data_dir(root, inst, resolved_owner or None) / "live_worker_config.json"
    live_config = _read_json(cfg_path, {}) or {}
    if run.get("plan_origin"):
        from api.services.strategy_plan_config_service import _read
        live_config = _read(cfg_path)
    if not isinstance(live_config, dict):
        live_config = {}
    current_sc = live_config.get("strategy_config") if isinstance(live_config.get("strategy_config"), dict) else {}
    candidate_patch = candidate.get("strategy_config_patch") if isinstance(candidate.get("strategy_config_patch"), dict) else {}
    if not candidate_patch:
        req_variant = run.get("request", {}).get("strategy_variant") if isinstance(run.get("request"), dict) else None
        if normalize_instance(run.get("instance")) == "stock_options_swing":
            candidate_patch = {"strategy": {"strategy_variant": normalize_swing_strategy_variant(req_variant)}}
        else:
            candidate_patch = {"strategy_variant": normalize_lab_strategy_variant(req_variant)}
    if inst == "stock_options_swing":
        strategy_patch = candidate_patch.get("strategy") if isinstance(candidate_patch.get("strategy"), dict) else {}
        risk_patch = candidate_patch.get("risk") if isinstance(candidate_patch.get("risk"), dict) else {}
        next_config = json.loads(json.dumps(live_config, ensure_ascii=False, default=str))
        strategy_before = next_config.get("strategy") if isinstance(next_config.get("strategy"), dict) else {}
        risk_before = next_config.get("risk") if isinstance(next_config.get("risk"), dict) else {}
        next_config["strategy"] = {**strategy_before, **strategy_patch}
        next_config["risk"] = {**risk_before, **risk_patch}
        return {
            "ok": True,
            "run_id": str(run.get("run_id") or run_id),
            "candidate_id": str(candidate.get("candidate_id") or candidate_id),
            "instance": inst,
            "live_config_path": str(cfg_path),
            "current_strategy_config": {"strategy": strategy_before, "risk": risk_before},
            "candidate_strategy_config": {"strategy": next_config.get("strategy"), "risk": next_config.get("risk")},
            "strategy_config_patch": {"strategy": strategy_patch, "risk": risk_patch},
            "diff": build_patch_diff(live_config, {"strategy": strategy_patch, "risk": risk_patch}),
        }
    effective_patch = dict(candidate_patch) if run.get("plan_origin") else compact_strategy_patch(current_sc, candidate_patch)
    next_sc = dict(current_sc)
    next_sc.update(effective_patch)
    return {
        "ok": True,
        "run_id": str(run.get("run_id") or run_id),
        "candidate_id": str(candidate.get("candidate_id") or candidate_id),
        "instance": inst,
        "live_config_path": str(cfg_path),
        "current_strategy_config": current_sc,
        "candidate_strategy_config": next_sc,
        "strategy_config_patch": effective_patch,
        "diff": build_patch_diff(current_sc, effective_patch),
    }


def list_approvals(
    root: Path | None = None,
    instance: str | None = None,
    limit: int = 20,
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    rows = _load_approvals(root, owner_id)
    if instance:
        inst = normalize_instance(instance)
        rows = [x for x in rows if str(x.get("instance") or "") == inst]
    rows.sort(key=lambda x: str(x.get("approved_at") or ""), reverse=True)
    lim = max(1, min(100, int(limit)))
    return {"ok": True, "items": rows[:lim], "returned": min(len(rows), lim)}


def rollback_approval(
    approval_id: str | None = None,
    *,
    root: Path | None = None,
    instance: str = "0dte",
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    inst = normalize_instance(instance)
    approvals = _load_approvals(root, owner_id)
    rows = [x for x in approvals if str(x.get("instance") or "") == inst]
    if approval_id:
        aid = str(approval_id or "").strip()
        rows = [x for x in rows if str(x.get("approval_id") or "") == aid]
    rows.sort(key=lambda x: str(x.get("approved_at") or ""), reverse=True)
    if not rows:
        raise AgentStrategyLabError("approval_not_found")
    approval = rows[0]
    previous_config = approval.get("previous_config") if isinstance(approval.get("previous_config"), dict) else None
    previous_strategy_config = (
        approval.get("previous_strategy_config") if isinstance(approval.get("previous_strategy_config"), dict) else None
    )
    resolved_owner = _normalize_owner_id(owner_id or approval.get("owner_id"))
    cfg_path = _data_dir(root, inst, resolved_owner or None) / "live_worker_config.json"
    if previous_config is not None:
        restored = dict(previous_config)
    else:
        restored = _read_json(cfg_path, {}) or {}
        if not isinstance(restored, dict):
            restored = {}
        restored["strategy_config"] = previous_strategy_config or {}
    _write_json_atomic(cfg_path, restored)
    record = {
        "schema": f"{LAB_SCHEMA_VERSION}.rollback",
        "rollback_id": f"aslr_{uuid4().hex[:16]}",
        "rolled_back_at": _now_iso(),
        "approval_id": approval.get("approval_id"),
        "instance": inst,
        "owner_id": resolved_owner or None,
        "live_config_path": str(cfg_path),
        "restored_strategy_config": restored.get("strategy_config") if isinstance(restored.get("strategy_config"), dict) else {},
        "worker_started": False,
        "orders_sent": False,
        "publish_state": "rolled_back_pending_worker_restart",
        "worker_reload_required": True,
    }
    _write_json_atomic(_data_dir(root, inst, resolved_owner or None) / "agent_strategy_lab_rollback.json", record)
    return {"ok": True, "rollback": record, "config": restored}


def _shadow_trials_path(root: Path, owner_id: str | None = None) -> Path:
    return _lab_dir(root, owner_id) / "shadow_trials.json"


def _load_shadow_trials(root: Path, owner_id: str | None = None) -> list[dict[str, Any]]:
    payload = _read_json(_shadow_trials_path(root, owner_id), {}) or {}
    rows = payload.get("items") if isinstance(payload, dict) else []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _save_shadow_trial(root: Path, trial: dict[str, Any], owner_id: str | None = None) -> None:
    rows = _load_shadow_trials(root, owner_id)
    rows.append(trial)
    rows.sort(key=lambda row: str(row.get("created_at") or ""))
    _write_json_atomic(
        _shadow_trials_path(root, owner_id),
        {"schema": f"{LAB_SCHEMA_VERSION}.shadow_trials", "items": rows[-80:]},
    )


def arm_candidate_shadow_observation(
    run_id: str,
    candidate_id: str,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Persist a passive candidate spec. The active strategy_config remains untouched."""
    root = root or default_root()
    run = get_lab_run(run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(run, dict):
        raise AgentStrategyLabError("run_not_found")
    inst = normalize_instance(run.get("instance"))
    if inst not in {"0dte", "1dte"}:
        raise AgentStrategyLabError("shadow_observation_only_supports_qqq_dte")
    candidate = _find_candidate(run, candidate_id)
    validation = candidate.get("validation") if isinstance(candidate.get("validation"), dict) else {}
    if not bool(validation.get("passed")):
        raise AgentStrategyLabError("candidate_validation_not_passed")
    strategy_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    if not strategy_config:
        raise AgentStrategyLabError("candidate_strategy_config_missing")
    resolved_owner = _normalize_owner_id(owner_id or run.get("owner_id"))
    cfg_path = _data_dir(root, inst, resolved_owner or None) / "live_worker_config.json"
    live_config = _read_json(cfg_path, {}) or {}
    if not isinstance(live_config, dict):
        live_config = {}
    spec = {
        "enabled": True,
        "trial_id": f"aslo_{uuid4().hex[:16]}",
        "armed_at": _now_iso(),
        "run_id": str(run.get("run_id") or run_id),
        "instance": inst,
        "candidate_id": str(candidate.get("candidate_id") or candidate_id),
        "strategy_config": strategy_config,
        "config_hash": _strategy_config_fingerprint(strategy_config),
        "min_observation_days": 5,
        "min_closed_signals": 10,
        "mode": "signal_only",
        "orders_sent": False,
        "note": "连续影子观察只记录候选策略在实时 K 线上的开平仓信号，不解析合约、不请求订单、不改变活跃 strategy_config。",
    }
    live_config["shadow_candidate"] = spec
    _write_json_atomic(cfg_path, live_config)
    return {"ok": True, "shadow": spec, "config_path": str(cfg_path)}


def stop_shadow_observation(
    *,
    root: Path | None = None,
    instance: str = "0dte",
    owner_id: str | None = None,
) -> dict[str, Any]:
    root = root or default_root()
    inst = normalize_instance(instance)
    if inst not in {"0dte", "1dte"}:
        raise AgentStrategyLabError("shadow_observation_only_supports_qqq_dte")
    cfg_path = _data_dir(root, inst, owner_id) / "live_worker_config.json"
    live_config = _read_json(cfg_path, {}) or {}
    if not isinstance(live_config, dict):
        live_config = {}
    current = live_config.get("shadow_candidate") if isinstance(live_config.get("shadow_candidate"), dict) else {}
    if current:
        current = dict(current)
        current["enabled"] = False
        current["stopped_at"] = _now_iso()
        live_config["shadow_candidate"] = current
        _write_json_atomic(cfg_path, live_config)
    return {"ok": True, "stopped": bool(current), "shadow": current or None, "config_path": str(cfg_path)}


def _shadow_observation_tail_paths(root: Path, instance: str, owner_id: str | None) -> list[Path]:
    """Locate owner/instance shadow tails plus the legacy shared fallback."""
    inst = normalize_instance(instance)
    worker_type = f"qqq_{inst}"
    names = ("shadow_observation_tail.jsonl", "live_shadow_observation_tail.jsonl")
    bases: list[Path] = []
    owner = _normalize_owner_id(owner_id)
    if owner:
        instance_root = root / "data" / "owners" / owner / "worker_instances"
        for manifest_path in sorted(instance_root.glob("*/instance.json")):
            manifest = _read_json(manifest_path, {}) or {}
            if not isinstance(manifest, dict):
                continue
            if str(manifest.get("worker_type") or "").strip().lower() != worker_type:
                continue
            if _normalize_owner_id(manifest.get("owner_id")) != owner:
                continue
            bases.append(manifest_path.parent)
        # A config-scoped path is useful while an instance is being created or
        # when a worker was started without the registry.
        bases.append(_data_dir(root, inst, owner))
    bases.append(_runtime_data_dir(root, inst))
    paths: list[Path] = []
    seen: set[str] = set()
    for base in bases:
        for name in names:
            path = (base / name).resolve()
            marker = str(path).lower()
            if marker in seen or not path.is_file():
                continue
            seen.add(marker)
            paths.append(path)
    return paths


def _shadow_observation_report(
    root: Path,
    owner_id: str | None,
    shadow_spec: dict[str, Any],
    *,
    instance: str = "0dte",
) -> dict[str, Any]:
    inst = normalize_instance(instance)
    if not shadow_spec or not bool(shadow_spec.get("enabled")):
        return {"status": "not_armed", "message": "尚未选择候选进行连续影子观察。"}
    trial_id = str(shadow_spec.get("trial_id") or "")
    cfg, _, _, _ = _prepare_live_config(root, inst, owner_id, ensure_disk=False)
    context = _resolve_account_context(owner_id, cfg)
    paths = _shadow_observation_tail_paths(root, inst, owner_id)
    rows: list[dict[str, Any]] = []
    for path in paths:
        rows.extend(_read_context_jsonl_tail(path, 2000, context))
    rows = [row for row in rows if str(row.get("trial_id") or "") == trial_id]
    if (shadow_spec.get("strategy_config") or {}).get("strategy_variant") == "oa_orb_credit_60m_0dte":
        rows = [row for row in rows if row.get("execution_model") == "orb_native_vertical_credit.v1" and row.get("config_hash") == shadow_spec.get("config_hash") and row.get("price_source") == "synchronized_two_leg_bid_ask"]
        rows = list({str(row.get("event_id") or (str(row.get("at")) + ":" + str(row.get("event")))): row for row in rows}.values())
    rows.sort(key=lambda row: str(row.get("at") or row.get("timestamp") or row.get("ts") or ""))
    entry_count = sum(1 for row in rows if str(row.get("event") or "") == "entry_signal")
    exit_count = sum(1 for row in rows if str(row.get("event") or "") == "exit_signal")
    dates = sorted({str(row.get("session_date") or "") for row in rows if str(row.get("session_date") or "")})
    min_days = max(1, _safe_int(shadow_spec.get("min_observation_days"), 5))
    min_closed = max(1, _safe_int(shadow_spec.get("min_closed_signals"), 10))
    eligible = len(dates) >= min_days and exit_count >= min_closed
    return {
        "status": "eligible_for_manual_review" if eligible else "observing",
        "trial_id": trial_id,
        "candidate_id": shadow_spec.get("candidate_id"),
        "config_hash": shadow_spec.get("config_hash"),
        "observation_days": len(dates),
        "entry_signals": entry_count,
        "exit_signals": exit_count,
        "min_observation_days": min_days,
        "min_closed_signals": min_closed,
        "eligible_for_manual_review": eligible,
        "latest_event": rows[-1] if rows else None,
        "tail_path": str(paths[0]) if paths else str(_data_dir(root, inst, owner_id) / "shadow_observation_tail.jsonl"),
        "tail_paths": [str(path) for path in paths],
        "message": "达到观察门槛后仍需人工查看真实回放、成本、行情状态和策略逻辑；该门槛不会自动发布或下单。" if eligible else f"观察中：已记录 {len(dates)}/{min_days} 个交易日、{exit_count}/{min_closed} 个逻辑平仓信号。",
    }


def run_candidate_shadow_trial(
    run_id: str,
    candidate_id: str,
    *,
    root: Path | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Read-only candidate check using the same real underlying/option replay inputs as the Lab.

    This deliberately does not write live_worker_config, touch a worker process, or call a broker order API.
    """
    root = root or default_root()
    run = get_lab_run(run_id, root=root, owner_id=owner_id).get("run")
    if not isinstance(run, dict):
        raise AgentStrategyLabError("run_not_found")
    candidate = _find_candidate(run, candidate_id)
    instance = normalize_instance(run.get("instance"))
    if instance not in {"0dte", "1dte"}:
        raise AgentStrategyLabError("shadow_trial_only_supports_qqq_option_instances")
    replay = run_candidate_real_option_replay(
        run_id,
        candidate_id,
        root=root,
        owner_id=owner_id,
        dual_real=True,
    )
    strategy_config = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    trial = {
        "trial_id": f"asls_{uuid4().hex[:16]}",
        "created_at": _now_iso(),
        "instance": instance,
        "owner_id": _normalize_owner_id(owner_id or run.get("owner_id")) or None,
        "run_id": str(run.get("run_id") or run_id),
        "candidate_id": str(candidate.get("candidate_id") or candidate_id),
        "strategy_config_hash": _strategy_config_fingerprint(strategy_config),
        "mode": "read_only_dual_real_replay",
        "worker_touched": False,
        "orders_sent": False,
        "result": replay,
        "note": f"只读影子评估：以真实标的和{instance.upper()}期权分钟数据重放，不写入实盘配置，不启动或控制 Worker，也不发送订单。",
    }
    _save_shadow_trial(root, trial, trial["owner_id"])
    return {"ok": True, "trial": trial}


def _release_feedback(
    root: Path,
    instance: str,
    owner_id: str | None,
    strategy_release: dict[str, Any],
) -> dict[str, Any]:
    release_id = str(strategy_release.get("release_id") or strategy_release.get("approval_id") or "").strip()
    if not release_id:
        return {"status": "not_published", "message": "尚无可归属的已发布策略版本。"}
    cfg, _, _, _ = _prepare_live_config(root, instance, owner_id, ensure_disk=False)
    account_context = _resolve_account_context(owner_id, cfg)
    _decision_path, ledger_path, _recommendation_path = _runtime_paths(root, instance)
    rows = _read_context_jsonl_tail(ledger_path, 1000, account_context)
    rows = [row for row in rows if str(row.get("strategy_release_release_id") or "") == release_id]
    if not rows:
        return {
            "status": "waiting_for_new_versioned_fills",
            "release_id": release_id,
            "ledger_rows": 0,
            "message": "该版本尚无带版本指纹的成交账本记录；旧订单不会被错误归属到新版本。",
        }
    rows.sort(key=lambda row: (float(row.get("ts") or 0), str(row.get("at") or "")))
    open_lots: dict[str, list[dict[str, float]]] = {}
    closed: list[dict[str, Any]] = []
    for row in rows:
        symbol = str(row.get("symbol") or "").strip().upper()
        side = str(row.get("side") or "").strip().lower()
        try:
            qty = float(row.get("contracts") or row.get("quantity") or 0)
            price = float(row.get("price") or 0)
        except Exception:
            continue
        if not symbol or qty <= 0 or price <= 0:
            continue
        lots = open_lots.setdefault(symbol, [])
        if side == "buy":
            lots.append({"qty": qty, "price": price})
            continue
        if side != "sell":
            continue
        remaining = qty
        while remaining > 1e-9 and lots:
            lot = lots[0]
            matched = min(remaining, float(lot["qty"]))
            gross = round((price - float(lot["price"])) * matched * 100.0, 2)
            closed.append({"symbol": symbol, "contracts": matched, "entry_price": lot["price"], "exit_price": price, "gross_pnl_usd": gross, "at": row.get("at"), "close_reason": row.get("close_reason") or row.get("exit_reason")})
            remaining -= matched
            lot["qty"] -= matched
            if lot["qty"] <= 1e-9:
                lots.pop(0)
    gross_pnl = round(sum(float(row["gross_pnl_usd"]) for row in closed), 2)
    wins = sum(1 for row in closed if float(row["gross_pnl_usd"]) > 0)
    losses = sum(1 for row in closed if float(row["gross_pnl_usd"]) < 0)
    streak = 0
    max_loss_streak = 0
    for row in closed:
        if float(row["gross_pnl_usd"]) < 0:
            streak += 1
            max_loss_streak = max(max_loss_streak, streak)
        else:
            streak = 0
    return {
        "status": "ready",
        "release_id": release_id,
        "ledger_rows": len(rows),
        "closed_legs": len(closed),
        "gross_pnl_usd": gross_pnl,
        "wins": wins,
        "losses": losses,
        "win_rate_pct": round(wins / len(closed) * 100.0, 1) if closed else None,
        "max_consecutive_losses": max_loss_streak,
        "open_legs": sum(len(lots) for lots in open_lots.values()),
        "recent_closed_legs": closed[-12:],
        "note": "按本地执行 ledger 的实际成交价 FIFO 配对，金额为期权毛收益，未扣佣金、滑点和税费。",
    }


def _rollback_advisory(feedback: dict[str, Any]) -> dict[str, Any]:
    if str(feedback.get("status") or "") != "ready":
        return {"level": "info", "recommended": False, "message": "等待该版本形成带指纹的已结算成交后，再给出建议。"}
    closed = int(feedback.get("closed_legs") or 0)
    losses = int(feedback.get("max_consecutive_losses") or 0)
    gross_pnl = float(feedback.get("gross_pnl_usd") or 0.0)
    if closed >= 3 and losses >= 3:
        return {"level": "warn", "recommended": True, "message": f"连续 {losses} 个已结算期权腿亏损，建议人工复核该版本并考虑回滚；系统不会自动改配置或控制 Worker。"}
    if closed >= 5 and gross_pnl <= -150.0:
        return {"level": "warn", "recommended": True, "message": f"已结算 {closed} 腿，累计毛收益 {gross_pnl:.2f} USD，建议人工复核策略版本、行情与成交质量；系统不会自动回滚。"}
    return {"level": "ok", "recommended": False, "message": "当前样本未达到回滚提示阈值，仍建议结合真实回放、费用和滑点复核。"}


def _release_comparison(root: Path, instance: str, owner_id: str | None, current_release: dict[str, Any], feedback: dict[str, Any]) -> dict[str, Any]:
    approvals = list_approvals(root, instance=instance, limit=2, owner_id=owner_id).get("items", [])
    rows: list[dict[str, Any]] = []
    for approval in approvals:
        release = approval.get("strategy_release") if isinstance(approval.get("strategy_release"), dict) else {}
        validation = approval.get("validation_summary") if isinstance(approval.get("validation_summary"), dict) else {}
        is_current = str(release.get("release_id") or approval.get("approval_id") or "") == str(current_release.get("release_id") or "")
        rows.append(
            {
                "release_id": release.get("release_id") or approval.get("approval_id"),
                "candidate_id": approval.get("candidate_id"),
                "published_at": approval.get("approved_at"),
                "is_current": is_current,
                "validation_avg_return_pct": validation.get("avg_capital_return_pct", validation.get("avg_return_pct")),
                "validation_closed_trades": validation.get("total_closed_trades", validation.get("min_closed_trades")),
                "validation_max_drawdown_usd": validation.get("worst_drawdown_usd"),
                "live_gross_pnl_usd": feedback.get("gross_pnl_usd") if is_current else None,
                "live_win_rate_pct": feedback.get("win_rate_pct") if is_current else None,
            }
        )
    latest_approval = approvals[0] if approvals else {}
    validation = latest_approval.get("validation_summary") if isinstance(latest_approval.get("validation_summary"), dict) else {}
    regimes = validation.get("scenario_breakdown") if isinstance(validation.get("scenario_breakdown"), list) else []
    return {
        "versions": rows,
        "market_regime_breakdown": regimes,
        "note": "版本对照的实盘数据仅统计带发布版本指纹的新成交；行情状态拆分来自该候选的历史验证，不把它误称为实盘结果。",
    }


def _deployment_status(root: Path, instance: str, owner_id: str | None, approval: dict[str, Any]) -> dict[str, Any]:
    inst = normalize_instance(instance)
    cfg, _cfg_path, _cfg_present, _strategy_present = _prepare_live_config(root, inst, owner_id, ensure_disk=False)
    config_release = cfg.get("strategy_release") if isinstance(cfg.get("strategy_release"), dict) else {}
    shadow_spec = cfg.get("shadow_candidate") if isinstance(cfg.get("shadow_candidate"), dict) else {}
    expected_release = config_release or (approval.get("strategy_release") if isinstance(approval.get("strategy_release"), dict) else {})
    runtime_path = root / f".qqq_{inst}_live_worker.runtime.json"
    runtime = _read_json(runtime_path, {}) or {}
    if not isinstance(runtime, dict):
        runtime = {}
    owner = _normalize_owner_id(owner_id)
    runtime_owner = _normalize_owner_id(runtime.get("owner_id"))
    runtime_visible = bool(runtime) and (not owner or not runtime_owner or owner == runtime_owner)
    expected_id = str(expected_release.get("release_id") or expected_release.get("approval_id") or "")
    actual_id = str(runtime.get("strategy_release_release_id") or runtime.get("strategy_release_approval_id") or "")
    expected_hash = str(expected_release.get("config_hash") or "")
    actual_hash = str(runtime.get("strategy_release_config_hash") or "")
    if not expected_id:
        state, label = "not_published", "尚未发布候选版本"
    elif not runtime_visible or not bool(runtime.get("worker_running")):
        state, label = "pending_worker_runtime", "等待 Worker 写入运行态"
    elif expected_id == actual_id and expected_hash and expected_hash == actual_hash:
        state, label = "running_expected_version", "Worker 已加载当前发布版本"
    else:
        state, label = "runtime_version_mismatch", "Worker 运行版本与当前发布版本不一致"
    feedback = _release_feedback(root, inst, owner_id, expected_release)
    # Step 3: use the owner-scoped registry runtime when it exists.  The
    # legacy root runtime remains a compatibility fallback, but it must not
    # hide a newer instance runtime or make a release look loaded merely
    # because a stale shared file exists.
    try:
        from api.services.strategy_release_control_service import deployment_control_status

        control = deployment_control_status(root=root, instance=inst, owner_id=owner_id)
        control_runtime = control.get("runtime") if isinstance(control.get("runtime"), dict) else None
        control_path = str(control_runtime.get("path") or "") if control_runtime else ""
        if control_runtime and control_path:
            scoped_runtime = _read_json(Path(control_path), {})
            if isinstance(scoped_runtime, dict):
                runtime = scoped_runtime
                runtime_visible = True
                actual_id = str(runtime.get("strategy_release_release_id") or runtime.get("strategy_release_approval_id") or "")
                actual_hash = str(runtime.get("strategy_release_config_hash") or "")
        if control.get("state") == "loaded":
            state, label = "running_expected_version", "Worker 已加载当前发布版本"
        elif control.get("state") == "runtime_version_mismatch":
            state, label = "runtime_version_mismatch", "Worker 运行版本与当前发布版本不一致"
        elif control.get("state") == "pending_worker_runtime":
            state, label = "pending_worker_runtime", "等待 Worker 写入运行态"
    except Exception:
        control = {}
    shadow_trials = _load_shadow_trials(root, owner_id)
    matching_trials = [
        row
        for row in shadow_trials
        if str(row.get("instance") or "") == inst
        and str(row.get("strategy_config_hash") or "") == expected_hash
    ]
    latest_trial = sorted(matching_trials, key=lambda row: str(row.get("created_at") or ""), reverse=True)[0] if matching_trials else None
    return {
        "state": state,
        "label": label,
        "expected_release": expected_release or None,
        "runtime": runtime if runtime_visible else None,
        "runtime_path": str(runtime_path),
        "version_match": state == "running_expected_version",
        "shadow": {
            "enabled": bool(expected_release.get("shadow_enabled")),
            "latest_trial": latest_trial,
            "observation": (
                _shadow_observation_report(root, owner_id, shadow_spec, instance=inst)
                if inst in {"0dte", "1dte"}
                else {"status": "unsupported"}
            ),
            "note": "影子评估仅重放本地真实分钟数据，不发送订单、不改变 Worker 配置。",
        },
        "live_feedback": feedback,
        "comparison": _release_comparison(root, inst, owner_id, expected_release, feedback),
        "rollback_advisory": _rollback_advisory(feedback),
        "control": control,
    }


def lab_status(root: Path | None = None, instance: str = "0dte", owner_id: str | None = None) -> dict[str, Any]:
    root = root or default_root()
    inst = normalize_instance(instance)
    runs = list_lab_runs(root, instance=inst, limit=1, owner_id=owner_id).get("items") or []
    approval = _read_json(_data_dir(root, inst, owner_id) / "agent_strategy_lab_approved_draft.json", {}) or {}
    return {
        "ok": True,
        "schema": f"{LAB_SCHEMA_VERSION}.status",
        "instance": inst,
        "generated_at": _now_iso(),
        "data_quality": build_data_quality_report(root, inst, tail_limit=200, owner_id=owner_id),
        "last_run": runs[0] if runs else None,
        "last_approval": approval if isinstance(approval, dict) and approval else None,
        "approval_history": list_approvals(root, instance=inst, limit=5, owner_id=owner_id).get("items", []),
        "deployment": _deployment_status(root, inst, owner_id, approval if isinstance(approval, dict) else {}),
        "capabilities": {
            "candidate_generators": ["deterministic", "tradingagents"],
            "research_dimensions": ["risk_controls", "leg_gap", "time_window", "combined"],
            "real_option_replay": {
                "supported_instances": ["0dte", "1dte"],
                "modes": ["real_option_coverage_validation", "dual_real_market_validation"],
                "expiry_mapping": "signal_day_plus_us_trading_sessions",
            },
            "candidate_validation": {
                "1dte_mode": "real_option_walk_forward_only",
                "1dte_synthetic_validation": False,
                "1dte_block_reason": "synthetic_option_pricer_is_same_day_expiry_only",
                "1dte_missing_history_behavior": "block_candidate",
            },
            "shadow_trial": {
                "supported_instances": ["0dte", "1dte"],
                "mode": "read_only_dual_real_replay",
                "worker_touched": False,
                "orders_sent": False,
            },
            "parameter_matrix": {
                "supported_instances": ["0dte"],
                "1dte_block_reason": "matrix_option_pricer_is_same_day_expiry_only",
            },
            "auto_tune": {
                "supported_instances": ["0dte"],
                "max_matrix_combinations": 27,
                "max_revalidation_candidates": 10,
                "selection": "real_option_walk_forward_validation_only_with_isolated_holdout",
                "validation_modes": ["real_option_walk_forward", "synthetic_proxy"],
                "walk_forward": {
                    "default_min_train_days": 20,
                    "default_validation_days": 5,
                    "default_holdout_days": 8,
                    "default_fold_count": 3,
                    "selection_uses": "validation_folds_only",
                },
                "cost_stress_factors": list(AUTO_TUNE_STRESS_FACTORS),
            },
        "strategy_variants": list(VALID_SWING_STRATEGY_VARIANTS)
            if inst == "stock_options_swing"
            else [
                "reaction_zone",
                "reaction_zone_pro",
                "morning_strangle",
                "morning_strangle_pro",
                "morning_double_strangle",
                "morning_directional",
                "gamma_scalping",
                "gamma_pro",
                "opening_orb_retest_pro",
                "oa_orb_60m_0dte",
                "oa_orb_credit_60m_0dte",
            ],
            "public_strategy_templates": PUBLIC_STRATEGY_TEMPLATES,
            "approval_writes_live_worker_config": True,
            "starts_worker": False,
            "places_orders": False,
            "shadow_observation_instances": ["0dte", "1dte"],
            "shadow_observation_mode": "signal_only",
        },
    }
