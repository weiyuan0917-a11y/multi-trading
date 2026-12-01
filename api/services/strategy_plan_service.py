"""Read-only plan overview of persisted research and worker evidence.

No config getters (some migrate files), quote queries, broker calls or process
controls belong here. Missing/old evidence must remain unknown in the UI.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from api.services.agent_strategy_lab_service import _strategy_config_fingerprint, default_root
from api.services.strategy_version_service import load_strategy_workspace_records
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from runtime_process_utils import is_pid_alive


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _pick(value: Any, keys: str) -> dict[str, Any]:
    source = _dict(value)
    return {key: source[key] for key in keys.split() if key in source}


def _time(value: Any) -> datetime | None:
    try:
        if isinstance(value, (float, int)) and math.isfinite(value):
            return datetime.fromtimestamp(value, timezone.utc)
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _age(value: Any, now: datetime) -> float | None:
    stamp = _time(value)
    return round((now - stamp).total_seconds(), 1) if stamp else None


def _safe_parameters(value: Any) -> dict[str, Any]:
    allowed = {field.name for field in fields(Qqq0dteConfig)} - {"option_flow_rt_context", "option_flow_db_path"}
    result = {}
    for key, item in _dict(value).items():
        if key not in allowed:
            continue
        if key == "multi_strategy_strategy_configs":
            result[key] = {variant: _safe_parameters(config) for variant, config in _dict(item).items()}
        elif item is None or isinstance(item, (str, bool, int, float)):
            result[key] = item
    return result


class _Reader:
    def __init__(self, root: Path, owner: str) -> None:
        self.root = root.resolve()
        self.owner = owner
        self.notes: list[str] = []

    def read(self, path: Path) -> dict[str, Any]:
        try:
            if not path.resolve().is_relative_to(self.root):
                self.notes.append("已忽略工作目录之外的记录。")
                return {}
            if not path.is_file():
                return {}
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("object_required")
            return payload
        except (OSError, ValueError):
            self.notes.append(f"{path.name} 无法读取；相关状态待确认。")
            return {}

    def owned(self, row: dict[str, Any], *, scoped: bool = False) -> bool:
        owner = str(row.get("owner_id") or "").strip().lower()
        return bool(row) and (owner == self.owner or (scoped and not owner))

    def scoped(self, relative: Path) -> dict[str, Any]:
        path = self.root / "data" / "owners" / self.owner / relative
        if path.exists():
            row = self.read(path)
            return row if self.owned(row, scoped=True) else {}
        row = self.read(self.root / "data" / relative)
        return row if self.owned(row) else {}

    def records(self, filename: str, key: str, instance: str) -> list[dict[str, Any]]:
        scoped = self.root / "data" / "owners" / self.owner / "agent_strategy_lab" / filename
        path = scoped if scoped.exists() else self.root / "data" / "agent_strategy_lab" / filename
        rows = [row for row in _rows(self.read(path).get(key))
                if self.owned(row, scoped=path == scoped) and row.get("instance") == instance]
        if filename == "runs.json":
            for plan_path in sorted((scoped.parent / "plan_runs").glob("*.json")):
                row = self.read(plan_path)
                if self.owned(row) and row.get("instance") == instance and row.get("plan_origin"):
                    rows.append(row)
        return rows


def _validation(candidate: dict[str, Any]) -> dict[str, Any]:
    value = _dict(candidate.get("validation"))
    return {**_pick(value, "passed selection_passed holdout_passed mode"),
            "blockers": [str(item) for item in value.get("blockers", []) if isinstance(item, str)][:12]
            if isinstance(value.get("blockers"), list) else []}


def _worker_summary(reader: _Reader, raw: dict[str, Any], manifest: dict[str, Any],
                    config: dict[str, Any], now: datetime) -> dict[str, Any]:
    account = str(raw.get("account_id") or manifest.get("account_id") or "")
    broker = str(raw.get("broker_provider") or manifest.get("broker_provider") or "")
    stamp = raw.get("last_loop_at") or raw.get("updated_at")
    age = _age(stamp, now)
    pid = manifest.get("pid") or raw.get("pid")
    manifest_state = str(manifest.get("state") or "").strip().lower()
    stale_reason = str(manifest.get("stale_reason") or "").strip().lower()
    # Do not trust a PID from a stale registry record. Windows may reuse the
    # number for another process after the original worker exits.
    if manifest_state in {"stale", "stopped"}:
        alive = False
    else:
        alive = is_pid_alive(int(pid)) if str(pid or "").isdigit() else None
    fresh = age is not None and -2 <= age <= 180
    state = "stopped" if alive is False else "recent" if fresh else "stale" if age is not None else "unknown"
    release = _dict(config.get("strategy_release"))
    expected_id = release.get("release_id") or release.get("approval_id")
    actual_id = raw.get("strategy_release_release_id") or raw.get("strategy_release_approval_id")
    expected_hash = release.get("config_hash")
    actual_hash = raw.get("strategy_release_config_hash")
    account_matches = not config.get("account_id") or config["account_id"] == account
    if not account_matches:
        version = "other_account"
    elif not expected_id:
        version = "unpublished"
    elif not actual_id or not expected_hash or not actual_hash:
        version = "unknown"
    else:
        version = "match" if expected_id == actual_id and expected_hash == actual_hash else "mismatch"

    contexts = _rows(raw.get("symbols_state")) or [raw]
    flow = []
    for context in contexts:
        action = _dict(context.get("last_action"))
        gate = _dict(action.get("option_flow_signal_filter_shadow"))
        if gate:
            flow.append({"symbol": context.get("symbol") or raw.get("symbol"),
                         "observed_at": action.get("option_flow_signal_filter_updated_at"),
                         **_pick(gate, "mode available source_reason verdict would_block applied fail_open candidate_direction support_evidence conflict_evidence observed thresholds")})

    positions = [{**row, "entry_strategy_variant": "oa_orb_credit_60m_0dte"} for row in raw.get("native_credit_spread_positions", []) if isinstance(row, dict)]
    paths = {str(context.get("open_state_snapshot_path") or "") for context in contexts}
    paths.update(str(_dict(value).get("path") or "") for value in _dict(raw.get("open_state_snapshots")).values())
    for value in sorted(paths - {""}):
        path = Path(value)
        snapshot = reader.read(path if path.is_absolute() else reader.root / path)
        if not reader.owned(snapshot) or str(snapshot.get("account_id") or "") != account:
            continue
        if broker and str(snapshot.get("broker_provider") or "") != broker:
            continue
        position = _dict(snapshot.get("open_position"))
        if position:
            positions.append({**_pick(snapshot, "symbol saved_at session_date required_symbols"),
                              **_pick(position, "side contracts entry_time entry_px entry_strategy_variant")})
    return {"instance_id": manifest.get("instance_id") or "legacy", "account_id": account or None,
            "broker_provider": broker or None, "state": state, "status": raw.get("status"),
            "process_alive": alive, "observed_at": stamp, "age_seconds": age, "dry_run": raw.get("dry_run"),
            "release_id": actual_id, "config_hash": actual_hash, "version_comparison": version,
            "loaded_at": raw.get("strategy_release_loaded_at") or raw.get("loaded_at"),
            "version_current": state == "recent" and alive is True and version == "match"
            and _strategy_config_fingerprint(_dict(config.get("strategy_config"))) == expected_hash,
            "safety": _pick(raw.get("intraday_safety_summary"), "manual_review_locked manual_review_reason"),
            "positions": positions, "flow": flow}


def build_strategy_plan_overview(*, owner_id: str, instance: str = "0dte",
                                 root: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    if instance not in {"0dte", "1dte"}:
        raise ValueError("unsupported_instance")
    owner = str(owner_id or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,79}", owner):
        raise ValueError("owner_required")
    reader = _Reader(root or default_root(), owner)
    now = now or datetime.now(timezone.utc)
    config = reader.scoped(Path(f"qqq_{instance}/live_worker_config.json"))
    parameters = _dict(config.get("strategy_config"))
    release = _dict(config.get("strategy_release"))
    config_hash = _strategy_config_fingerprint(parameters) if config else None
    release_id = release.get("release_id") or release.get("approval_id")
    approvals = reader.records("approvals.json", "approvals", instance)
    approval = next((row for row in reversed(approvals)
                     if release_id and row.get("approval_id") == release_id), {})
    if not approval:
        draft = reader.scoped(Path(f"qqq_{instance}/agent_strategy_lab_approved_draft.json"))
        if release_id and draft.get("approval_id") == release_id:
            approval = draft
    runs = sorted(reader.records("runs.json", "runs", instance), key=lambda row: str(row.get("created_at") or ""), reverse=True)
    approved_run = next((row for row in runs if approval and row.get("run_id") == approval.get("run_id")), {})
    approved_candidate = next((row for row in _rows(approved_run.get("candidates"))
                               if row.get("candidate_id") == approval.get("candidate_id")), {})
    latest_run = runs[0] if runs else {}
    trials = reader.records("shadow_trials.json", "items", instance)
    trials = sorted((row for row in trials if release.get("config_hash") and row.get("strategy_config_hash") == release["config_hash"]),
                    key=lambda row: str(row.get("created_at") or ""), reverse=True)

    workers = []
    seen_runtime_paths: set[Path] = set()
    directory = reader.root / "data" / "owners" / owner / "worker_instances"
    for manifest_path in sorted(directory.glob("*/instance.json")):
        manifest = reader.read(manifest_path)
        if not reader.owned(manifest) or manifest.get("worker_type") != f"qqq_{instance}":
            continue
        runtime_path = manifest_path.parent / "runtime.json"
        raw = reader.read(runtime_path)
        if not raw:
            workers.append(_worker_summary(reader, {}, manifest, config, now))
            continue
        if not reader.owned(raw):
            continue
        # Never attach a heartbeat from another account to a registered worker.
        if any(str(raw.get(key) or "") != str(manifest.get(key) or "") for key in ("account_id", "broker_provider")):
            reader.notes.append("有 Worker 的账户记录不一致，已忽略该运行快照。")
            continue
        workers.append(_worker_summary(reader, raw, manifest, config, now))
        seen_runtime_paths.add(runtime_path.resolve())
    legacy_path = reader.root / f".qqq_{instance}_live_worker.runtime.json"
    legacy = reader.read(legacy_path)
    if reader.owned(legacy) and legacy_path.resolve() not in seen_runtime_paths:
        # Registry owns an account's runtime when present; do not show an older
        # shared file as a second execution instance for the same account.
        if not any(row["account_id"] == legacy.get("account_id") and row["broker_provider"] == legacy.get("broker_provider") for row in workers):
            workers.append(_worker_summary(reader, legacy, {}, config, now))

    collector_config = reader.scoped(Path("qqq_0dte_quote_collector/collector_config.json"))
    collector_path = reader.root / "data" / "owners" / owner / "qqq_0dte_quote_collector/runtime/.qqq_0dte_quote_collector.runtime.json"
    collector = reader.read(collector_path)
    if not collector_path.exists():
        collector = reader.read(reader.root / ".qqq_0dte_quote_collector.runtime.json")
    if not reader.owned(collector):
        collector = {}
    collector_age = _age(collector.get("updated_at"), now)
    collector_pid = collector.get("pid")
    collector_alive = is_pid_alive(int(collector_pid)) if str(collector_pid or "").isdigit() else None
    collector_state = "stopped" if collector_alive is False else "recent" if collector_age is not None and -2 <= collector_age <= 180 else "stale" if collector_age is not None else "unknown"
    try:
        workspace_records = load_strategy_workspace_records(owner_id=owner, instance=instance, root=reader.root)
        collector_evidence = [
            row for row in _rows(workspace_records.get("evidence"))
            if str(row.get("kind") or "") == "market_data_quality"
        ]
        collector_evidence.sort(key=lambda row: str(row.get("created_at") or ""), reverse=True)
    except Exception as exc:
        collector_evidence = []
        reader.notes.append(f"采集质量证据读取失败：{type(exc).__name__}")
    defaults = Qqq0dteConfig()
    flow_keys = [field.name for field in fields(defaults) if field.name.startswith("option_flow_") and field.name not in {"option_flow_rt_context", "option_flow_db_path"}]
    flow_settings = {key: parameters.get(key, getattr(defaults, key)) for key in flow_keys} if config else {}
    return {
        "ok": True, "schema": "strategy_plan.overview.v1", "instance": instance,
        "owner_id": owner, "generated_at": now.isoformat(), "read_only": True,
        "configuration": {"present": bool(config), "account_id": config.get("account_id"),
                          "dry_run": config.get("dry_run"), "config_hash": config_hash,
                          "parameters": _safe_parameters(parameters),
                          "release": _pick(release, "release_id approval_id candidate_id config_hash published_at approved_at"),
                          "modified_since_release": bool(release.get("config_hash") and config_hash != release["config_hash"])},
        "approval": {**_pick(approval, "approval_id approved_at candidate_id run_id"),
                     "validation": _validation(approved_candidate),
                     "shadow_trial": _pick(trials[0], "created_at status candidate_id strategy_config_hash") if trials else None},
        "research": {**_pick(latest_run, "run_id created_at status"),
                     "candidates": [{**_pick(row, "candidate_id title"), "validation": _validation(row)} for row in _rows(latest_run.get("candidates"))[:12]]},
        "workers": workers,
        "collector": {"state": collector_state, "age_seconds": collector_age, "process_alive": collector_alive,
                      **_pick(collector, "updated_at status symbols_targeted symbols_collected real_bid_ask_symbols missing_symbols collection_cycle_id quote_observation_health depth_schedule"),
                      "configuration": _pick(collector_config, "enabled poll_seconds chain_refresh_seconds window_start_hhmm_et window_end_hhmm_et"),
                      "evidence_count": len(collector_evidence),
                      "latest_evidence": _pick(collector_evidence[0] if collector_evidence else {}, "evidence_id version_id created_at source_ref"),
                      "latest_evidence_result": _pick((collector_evidence[0] if collector_evidence else {}).get("result"), "passed quality_rows ready_rows degraded_rows blocked_rows latest_age_seconds latest_minute_et collection_cycle_id"),
                      "underlyings": [{**_pick(row, "underlying status symbols_targeted symbols_collected real_bid_ask_symbols missing_symbols"),
                                       "expiries": row.get("expiry_dates", [])} for row in _rows(collector.get("underlying_results"))]},
        "flow_settings": flow_settings,
        "notes": list(dict.fromkeys(reader.notes)),
    }
