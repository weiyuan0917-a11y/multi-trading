"""
QQQ 0DTE 实盘轮询 Worker：通过本地 API 拉 K 线、跑 Qqq0dteLiveSession，
在本根 K 线上若产生开仓/平仓意图则调用 resolve-contract + /options/order；开仓带 use_ask_for_buy_limit（卖一/ask），平仓带 use_bid_for_sell_limit（买一/bid），均优先 LongPort depth。

由 Launcher / Setup 与 api.main 统一拉起与停止；停止时写入 .qqq_0dte_live_worker.stop 并终止进程。

鉴权（二选一）：

每轮轮询会重新读取配置文件以便热更新。
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import traceback
from api.brokers.longbridge_endpoints import endpoint_kwargs
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import asdict
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)


def _parse_worker_instance_from_argv() -> str | None:
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--instance" and i + 1 < len(args):
            return args[i + 1]
        if a.startswith("--instance="):
            return a.split("=", 1)[-1].strip()
    return None


def _sanitize_worker_instance(s: str) -> str:
    t = re.sub(r"[^a-z0-9_-]", "", (s or "").strip().lower())[:32]
    return t if t else "0dte"


# 多实例：默认 0dte；1dte 由 Launcher/API 传 --instance=1dte 或环境变量 QQQ_LIVE_WORKER_INSTANCE。
_WORKER_INSTANCE = _sanitize_worker_instance(
    _parse_worker_instance_from_argv() or os.getenv("QQQ_LIVE_WORKER_INSTANCE", "0dte")
)
MCP_DIR = os.path.join(ROOT, "mcp_server")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)

from mcp_server.backtest_engine import Bar, coerce_bar_datetime
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
from mcp_server.strategy_qqq_0dte.exit_rules import (
    DOUBLE_STRANGLE_LEG_KEYS,
    evaluate_double_strangle_exit,
    evaluate_exit,
    evaluate_gamma_exit,
    evaluate_gamma_pro_exit,
    evaluate_orb_retest_exit,
    evaluate_morning_directional_exit,
    evaluate_strangle_exit,
)
from mcp_server.strategy_qqq_0dte.oms_adapter import intent_to_legs_resolved
from mcp_server.strategy_qqq_0dte.levels import prior_trading_date_with_data
from mcp_server.strategy_qqq_0dte.runner_live import Qqq0dteLiveSession
from mcp_server.strategy_qqq_0dte.session_us import is_at_or_after_et_hhmm, ny_date, option_expiry_datetime, rth_bounds, to_ny
from mcp_server.strategy_qqq_0dte.state import OpenPosition, TradeIntent
from mcp_server.risk_manager import get_manager
from api.services.trade_permissions import resolve_l3_confirmation_token
from api.services.option_short_guard import broker_option_qty_by_symbol, option_symbol_key, validate_option_sell_covered
from api.services.qqq_0dte_option_flow import compute_option_flow_metrics
from api.services.qqq_0dte_quote_store import (
    DEFAULT_DB_PATH,
    enqueue_depth_requests,
    quote_chain_metrics,
    quote_data_quality,
)
from api.services.qqq_0dte_opportunity_events import (
    OPPORTUNITY_ID_VERSION,
    make_event_id,
    make_market_snapshot_id,
    make_market_slot_id,
    make_opportunity_id,
    safe_event_value,
)
from api.services.audit_service import append_event as append_runtime_audit_event

PID_FILE = str(os.getenv("MT_WORKER_PID_FILE") or os.path.join(ROOT, f".qqq_{_WORKER_INSTANCE}_live_worker.pid"))
STOP_FILE = str(os.getenv("MT_WORKER_STOP_FILE") or os.path.join(ROOT, f".qqq_{_WORKER_INSTANCE}_live_worker.stop"))
RUNTIME_FILE = str(os.getenv("MT_WORKER_RUNTIME_FILE") or os.path.join(ROOT, f".qqq_{_WORKER_INSTANCE}_live_worker.runtime.json"))
RELEASE_CONTROL_FILE = str(
    os.getenv("MT_WORKER_RELEASE_CONTROL_FILE")
    or os.path.join(os.path.dirname(RUNTIME_FILE), "strategy_release_control.json")
)
_SINGLETON_LOCK_FILE = str(os.getenv("MT_WORKER_SINGLETON_LOCK_FILE") or os.path.join(ROOT, f".qqq_{_WORKER_INSTANCE}_live_worker.singleton.lock"))
_SINGLETON_WIN_MUTEX_HANDLE: Any = None
_SINGLETON_POSIX_LOCK_FD: Any = None
DEFAULT_CONFIG_PATH = os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "live_worker_config.json")
DECISION_TAIL_FILE = str(os.getenv("MT_WORKER_DECISION_TAIL_FILE") or os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "live_worker_decision_tail.jsonl"))
# 决策尾日志只服务于实时页面，按大小截断；归档日志按美东交易日单独保留，避免开盘记录被覆盖。
# 默认从尾日志所在目录推导，实例注册器可通过环境变量显式指定 owner/account 隔离目录。
DECISION_ARCHIVE_DIR = str(os.getenv("MT_WORKER_DECISION_ARCHIVE_DIR") or "").strip()
OPEN_STATE_FILE = os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "live_worker_open_state.json")
MANUAL_REVIEW_LOCK_FILE = str(os.getenv("MT_WORKER_MANUAL_REVIEW_LOCK_FILE") or os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "live_worker_manual_review_lock.json"))
ORDER_LIFECYCLE_FILE = str(os.getenv("MT_WORKER_ORDER_LIFECYCLE_FILE") or os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "live_worker_order_lifecycle.jsonl"))
# 写入 runtime，便于确认当前进程是否已加载「决策 JSONL」相关逻辑（旧进程无此字段）。
LIVE_WORKER_DECISION_TAIL_REV = 4
LIVE_WORKER_OPPORTUNITY_EVENT_REV = 2
DECISION_TAIL_MAX_BYTES = int(os.getenv("QQQ_0DTE_LIVE_DECISION_TAIL_MAX_BYTES", str(2 * 1024 * 1024)))
DECISION_TAIL_KEEP_BYTES = int(os.getenv("QQQ_0DTE_LIVE_DECISION_TAIL_KEEP_BYTES", str(1 * 1024 * 1024)))
try:
    DECISION_ARCHIVE_RETENTION_DAYS = max(7, int(os.getenv("QQQ_0DTE_LIVE_DECISION_ARCHIVE_RETENTION_DAYS", "90")))
except (TypeError, ValueError):
    DECISION_ARCHIVE_RETENTION_DAYS = 90
DECISION_ARCHIVE_FSYNC = str(os.getenv("QQQ_0DTE_LIVE_DECISION_ARCHIVE_FSYNC", "0")).strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
_NOOP_DECISION_TAIL_INTERVAL = max(30.0, float(os.getenv("QQQ_0DTE_LIVE_NOOP_DECISION_LOG_SECONDS", "120")))
_LAST_NOOP_DECISION_TAIL_MONO = 0.0
_DECISION_TAIL_FAIL_LOGGED = False
_DECISION_ARCHIVE_FAIL_LOGGED = False
_OPPORTUNITY_EVENT_TAIL_FAIL_LOGGED = False
_OPPORTUNITY_EVENT_ARCHIVE_FAIL_LOGGED = False
_DECISION_ARCHIVE_CLEANUP_DATE = ""
_DECISION_LOG_LOCK = threading.RLock()
_EXECUTION_OPPORTUNITY_CONTEXT = threading.local()
_ACTIVE_STRATEGY_RELEASE: dict[str, Any] = {}
_RELEASE_LOAD_STATE = "startup"
_RELEASE_SWITCH_REQUEST_ID = ""
_RELEASE_POSITION_POLICY = ""
_RELEASE_LOADED_AT = ""
_RELEASE_LOADED_BY = ""
_LAST_AUDITED_RELEASE_ID = ""
_LAST_RUNTIME_MONITOR_MONO = 0.0
_LAST_AUDITED_WORKER_ERROR_SIGNATURE = ""
_LAST_AUDITED_WORKER_ERROR_MONO = 0.0
_SHADOW_SESSION: Qqq0dteLiveSession | None = None
_SHADOW_SPEC_HASH = ""
_SHADOW_SESSION_DATE = ""
_SHADOW_EVENT_COUNT = 0
_SHADOW_LAST_EVENT: dict[str, Any] | None = None
_SHADOW_ACTIVE_SPEC: dict[str, Any] = {}
_SHADOW_METRICS: dict[str, int] = {"entry_signals": 0, "exit_signals": 0, "flow_support": 0, "flow_conflict": 0, "flow_unavailable": 0}
_SHADOW_OPEN_OPPORTUNITY_ID = ""
_OPTION_EXPIRY_CACHE: dict[tuple[str, str], tuple[float, list[date]]] = {}
_OPTION_EXPIRY_CACHE_TTL_SECONDS = 60.0


_MULTI_STRATEGY_DEFAULT_VARIANTS = ("morning_strangle_pro", "reaction_zone_pro", "gamma_pro")


def _strategy_config_hash(strategy_config: dict[str, Any] | None) -> str:
    """Stable, non-secret fingerprint used to correlate Lab releases with runtime records."""
    try:
        raw = json.dumps(strategy_config if isinstance(strategy_config, dict) else {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return ""


def _set_active_strategy_release(raw: dict[str, Any] | None) -> None:
    global _ACTIVE_STRATEGY_RELEASE, _RELEASE_LOADED_AT, _RELEASE_LOADED_BY, _LAST_AUDITED_RELEASE_ID
    source = raw.get("strategy_release") if isinstance(raw, dict) and isinstance(raw.get("strategy_release"), dict) else {}
    strategy_config = raw.get("strategy_config") if isinstance(raw, dict) and isinstance(raw.get("strategy_config"), dict) else {}
    release = {
        key: source.get(key)
        for key in ("release_id", "approval_id", "candidate_id", "published_at", "shadow_enabled")
        if source.get(key) not in (None, "")
    }
    release["config_hash"] = str(source.get("config_hash") or _strategy_config_hash(strategy_config) or "")
    _ACTIVE_STRATEGY_RELEASE = release
    _RELEASE_LOADED_AT = datetime.now(timezone.utc).isoformat()
    _RELEASE_LOADED_BY = str((raw or {}).get("approved_by") or _API_LOCAL_OWNER or "").strip() or None
    release_id = str(release.get("release_id") or release.get("approval_id") or "").strip()
    if release_id and release_id != _LAST_AUDITED_RELEASE_ID:
        try:
            append_runtime_audit_event(
                "strategy_release_version_loaded",
                {
                    "instance": _WORKER_INSTANCE,
                    "release_id": release_id,
                    "config_hash": release.get("config_hash"),
                    "worker_id": str(os.getenv("MT_WORKER_INSTANCE_ID") or os.getenv("MT_WORKER_ID") or _WORKER_INSTANCE).strip(),
                    "loaded_at": _RELEASE_LOADED_AT,
                    "operator": _RELEASE_LOADED_BY,
                },
                owner_id=_API_LOCAL_OWNER or None,
                account_id=_effective_account_id(raw),
            )
            _LAST_AUDITED_RELEASE_ID = release_id
        except Exception:
            pass


def _audit_worker_exception(exc: Exception, raw: dict[str, Any] | None = None) -> None:
    """Audit distinct worker failures, throttling repeated identical loop errors."""
    global _LAST_AUDITED_WORKER_ERROR_SIGNATURE, _LAST_AUDITED_WORKER_ERROR_MONO
    message = str(exc).strip()[:240]
    signature = f"{type(exc).__name__}:{message}"
    now_mono = time.monotonic()
    if signature == _LAST_AUDITED_WORKER_ERROR_SIGNATURE and now_mono - _LAST_AUDITED_WORKER_ERROR_MONO < 300:
        return
    _LAST_AUDITED_WORKER_ERROR_SIGNATURE = signature
    _LAST_AUDITED_WORKER_ERROR_MONO = now_mono
    try:
        append_runtime_audit_event(
            "strategy_worker_exception",
            {
                "instance": _WORKER_INSTANCE,
                "worker_id": str(os.getenv("MT_WORKER_INSTANCE_ID") or os.getenv("MT_WORKER_ID") or _WORKER_INSTANCE).strip(),
                "release_id": str(_ACTIVE_STRATEGY_RELEASE.get("release_id") or "").strip() or None,
                "error_type": type(exc).__name__,
                "error": message,
            },
            owner_id=_API_LOCAL_OWNER or None,
            account_id=_effective_account_id(raw),
        )
    except Exception:
        pass


def _strategy_release_fields() -> dict[str, Any]:
    if not _ACTIVE_STRATEGY_RELEASE:
        return {}
    return {f"strategy_release_{key}": value for key, value in _ACTIVE_STRATEGY_RELEASE.items() if value not in (None, "")}


def _release_control_paths() -> list[str]:
    paths = [RELEASE_CONTROL_FILE]
    owner = str(globals().get("_API_LOCAL_OWNER") or "").strip().lower()
    if owner:
        paths.append(os.path.join(ROOT, "data", "owners", owner, f"qqq_{_WORKER_INSTANCE}", "strategy_release_control.json"))
    paths.append(os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "strategy_release_control.json"))
    return list(dict.fromkeys(path for path in paths if path))


def _release_control_request() -> dict[str, Any]:
    for path in _release_control_paths():
        try:
            with open(path, "r", encoding="utf-8-sig") as handle:
                value = json.load(handle)
            if isinstance(value, dict) and value:
                return value
        except (OSError, ValueError, TypeError):
            continue
    return {}


def _write_release_control_request(request: dict[str, Any]) -> None:
    if not isinstance(request, dict):
        return
    for path in _release_control_paths():
        tmp = ""
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(request, handle, ensure_ascii=False, indent=2, default=str)
                handle.write("\n")
            os.replace(tmp, path)
        except OSError:
            try:
                if tmp and os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


def _release_id_from_raw(raw: dict[str, Any] | None) -> tuple[str, str]:
    source = raw.get("strategy_release") if isinstance(raw, dict) and isinstance(raw.get("strategy_release"), dict) else {}
    strategy = raw.get("strategy_config") if isinstance(raw, dict) and isinstance(raw.get("strategy_config"), dict) else {}
    return (
        str(source.get("release_id") or source.get("approval_id") or "").strip(),
        str(source.get("config_hash") or _strategy_config_hash(strategy) or "").strip(),
    )


def _controlled_release_reload_decision(
    current_raw: dict[str, Any],
    next_raw: dict[str, Any],
    *,
    open_position: OpenPosition | None,
) -> tuple[bool, dict[str, Any]]:
    """Require an explicit request when a running worker changes release."""
    global _RELEASE_LOAD_STATE, _RELEASE_SWITCH_REQUEST_ID, _RELEASE_POSITION_POLICY
    current_id, current_hash = _release_id_from_raw(current_raw)
    next_id, next_hash = _release_id_from_raw(next_raw)
    if current_id == next_id and current_hash == next_hash:
        _RELEASE_LOAD_STATE = "unchanged"
        return True, {}
    request = _release_control_request()
    request_id = str(request.get("request_id") or "").strip()
    request_id_ok = bool(request_id) and str(request.get("state") or "").lower() in {"requested", "applying"}
    target_ok = (
        request_id_ok
        and str(request.get("expected_release_id") or "") == next_id
        and str(request.get("expected_config_hash") or "") == next_hash
    )
    if not target_ok:
        _RELEASE_LOAD_STATE = "switch_request_required"
        return False, {"reason": "controlled_switch_request_required", "current_release_id": current_id or None, "next_release_id": next_id or None}
    if open_position is not None and str(request.get("position_policy") or "") != "preserve_owned_positions":
        _RELEASE_LOAD_STATE = "blocked_open_position_policy"
        return False, {"reason": "open_position_requires_preserve_owned_positions", "request_id": request_id}
    _RELEASE_LOAD_STATE = "applied_with_owned_position" if open_position is not None else "applied"
    _RELEASE_SWITCH_REQUEST_ID = request_id
    _RELEASE_POSITION_POLICY = str(request.get("position_policy") or "")
    request = {
        **request,
        "state": "applied",
        "applied_at": datetime.now(timezone.utc).isoformat(),
        "applied_release_id": next_id,
        "applied_config_hash": next_hash,
        "position_restored": open_position is not None,
    }
    _write_release_control_request(request)
    try:
        append_runtime_audit_event(
            "strategy_release_switched",
            {"instance": _WORKER_INSTANCE, "request_id": request_id, "release_id": next_id, "config_hash": next_hash, "position_restored": open_position is not None},
            owner_id=_API_LOCAL_OWNER or None,
            account_id=_effective_account_id(),
        )
    except Exception:
        pass
    return True, {"request_id": request_id, "position_restored": open_position is not None}


def _confirm_strategy_release_startup(raw: dict[str, Any] | None) -> None:
    """Confirm a pending request when a fresh Worker starts on its target release."""
    global _RELEASE_LOAD_STATE, _RELEASE_SWITCH_REQUEST_ID, _RELEASE_POSITION_POLICY
    if not isinstance(raw, dict):
        return
    request = _release_control_request()
    request_id = str(request.get("request_id") or "").strip()
    target_id, target_hash = _release_id_from_raw(raw)
    if (
        not request_id
        or str(request.get("state") or "").lower() not in {"requested", "applying"}
        or str(request.get("expected_release_id") or "") != target_id
        or str(request.get("expected_config_hash") or "") != target_hash
    ):
        return
    _RELEASE_LOAD_STATE = "startup_applied"
    _RELEASE_SWITCH_REQUEST_ID = request_id
    _RELEASE_POSITION_POLICY = str(request.get("position_policy") or "")
    _write_release_control_request(
        {
            **request,
            "state": "applied",
            "applied_at": datetime.now(timezone.utc).isoformat(),
            "applied_release_id": target_id,
            "applied_config_hash": target_hash,
            "position_restored": bool(request.get("positions")),
        }
    )
    try:
        append_runtime_audit_event(
            "strategy_release_loaded",
            {"instance": _WORKER_INSTANCE, "request_id": request_id, "release_id": target_id, "config_hash": target_hash, "position_restored": bool(request.get("positions"))},
            owner_id=_API_LOCAL_OWNER or None,
            account_id=_effective_account_id(raw),
        )
    except Exception:
        pass


def _shadow_spec(raw: dict[str, Any] | None) -> dict[str, Any]:
    candidate = raw.get("shadow_candidate") if isinstance(raw, dict) and isinstance(raw.get("shadow_candidate"), dict) else {}
    strategy = candidate.get("strategy_config") if isinstance(candidate.get("strategy_config"), dict) else {}
    if bool(candidate.get("enabled")) and strategy:
        return {**candidate, "mode": str(candidate.get("mode") or "candidate")}
    # A validated Lab candidate is optional.  Keep a passive baseline shadow
    # for the active strategy so blocked live entries still produce a
    # point-in-time shadow journal.  An explicit disabled candidate remains a
    # stop switch for the shadow session.
    if candidate and candidate.get("enabled") is False:
        return {}
    if not isinstance(raw, dict) or raw.get("shadow_baseline_enabled", True) is False:
        return {}
    active_strategy = raw.get("strategy_config") if isinstance(raw.get("strategy_config"), dict) else {}
    if not active_strategy:
        return {}
    return {
        "enabled": True,
        "mode": "baseline_active_strategy",
        "trial_id": "baseline_active_strategy",
        "candidate_id": None,
        "run_id": None,
        "strategy_config": active_strategy,
        "config_hash": _strategy_config_hash(active_strategy),
        "orders_sent": False,
        "recording_only": True,
    }


def _opportunity_event_archive_dir() -> str:
    """Keep event evidence in the same owner/instance scope as decisions."""
    return os.path.join(os.path.dirname(os.path.abspath(DECISION_TAIL_FILE)), "opportunity_events")


def _opportunity_event_tail_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(DECISION_TAIL_FILE)), "opportunity_event_tail.jsonl")


def _shadow_tail_path() -> str:
    # Registry-launched instances use `decision_tail.jsonl` and the matching
    # `shadow_observation_tail.jsonl` name. Keep the legacy shared worker name
    # for non-registry launches so existing archives remain readable.
    decision_name = os.path.basename(os.path.abspath(DECISION_TAIL_FILE)).lower()
    shadow_name = "shadow_observation_tail.jsonl" if decision_name == "decision_tail.jsonl" else "live_shadow_observation_tail.jsonl"
    return os.path.join(os.path.dirname(os.path.abspath(DECISION_TAIL_FILE)), shadow_name)


def _opportunity_identity_fields(
    *,
    symbol: str,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    raw: dict[str, Any] | None = None,
    slot_kind: str = "bar",
    strategy_variant: str = "",
    intent_signature: str = "",
    candidate_id: str = "",
) -> dict[str, str]:
    context = _worker_account_context(raw)
    context["owner_id"] = "local"
    if not context.get("account_id") and isinstance(raw, dict):
        context["account_id"] = str(raw.get("account_id") or "").strip() or None
    if not context.get("broker_provider") and isinstance(raw, dict):
        context["broker_provider"] = str(raw.get("broker_provider") or "").strip().lower() or None
    bar_utc = _action_bar_fields(bar_dt, cfg)["bar_utc"]
    # `Bar.date` is the minute bar's opening/ownership time.  Strategy
    # evaluation uses that completed bar, while daily research labels its
    # point-in-time snapshot at the following minute boundary.
    market_snapshot_at_utc = (_bar_to_utc_datetime(bar_dt, cfg) + timedelta(minutes=1)).isoformat()
    identity = {
        "owner_id": context.get("owner_id"),
        "account_id": context.get("account_id"),
        "broker_provider": context.get("broker_provider"),
        "instance_id": _WORKER_INSTANCE,
        "session_date": session_date,
        "symbol": symbol,
        "bar_utc": bar_utc,
        "slot_kind": slot_kind,
    }
    opportunity_id = make_opportunity_id(
        **identity,
        strategy_variant=strategy_variant,
        intent_signature=intent_signature,
        candidate_id=candidate_id,
    )
    market_slot_id = make_market_slot_id(**identity)
    return {
        "opportunity_id": opportunity_id,
        "opportunity_slot_id": market_slot_id,
        "market_slot_id": market_slot_id,
        "market_snapshot_id": make_market_snapshot_id(
            session_date=session_date,
            symbol=symbol,
            bar_utc=market_snapshot_at_utc,
        ),
        "market_snapshot_at_utc": market_snapshot_at_utc,
        "opportunity_id_version": OPPORTUNITY_ID_VERSION,
    }


def _strategy_parameters_snapshot(cfg: Qqq0dteConfig) -> dict[str, Any]:
    """Persist configuration, excluding mutable quote/runtime context."""
    try:
        values = dict(cfg.to_dict())
    except Exception:
        values = {}
    for key in (
        "option_flow_rt_context",
        "gamma_rt_vix_change_pct",
        "gamma_rt_qqq_change_pct",
        "gamma_rt_leader1_change_pct",
        "gamma_rt_leader2_change_pct",
    ):
        values.pop(key, None)
    return safe_event_value(values) if isinstance(values, dict) else {}


def _intent_snapshot(intents: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for intent in list(intents or []):
        if isinstance(intent, dict):
            item = intent
        else:
            item = {
                "kind": getattr(intent, "kind", None),
                "right": getattr(intent, "right", None),
                "strike": getattr(intent, "strike", None),
                "contracts": getattr(intent, "contracts", None),
                "reason": getattr(intent, "reason", None),
                "leg_key": getattr(intent, "leg_key", None),
            }
        out.append(
            {
                key: safe_event_value(item.get(key))
                for key in ("kind", "right", "strike", "contracts", "reason", "leg_key")
                if item.get(key) not in (None, "")
            }
        )
    return out


def _intent_signature(intents: Any) -> str:
    parts = []
    for item in _intent_snapshot(intents):
        parts.append(
            ":".join(
                str(item.get(key) or "").strip().lower()
                for key in ("kind", "right", "reason", "leg_key")
            )
        )
    return "|".join(sorted(part for part in parts if part))


def _decision_log_snapshot(logs: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in list(logs or []):
        if isinstance(item, dict):
            source = item
        else:
            source = {
                "message": getattr(item, "message", ""),
                "as_of": getattr(item, "as_of", ""),
                "extra": getattr(item, "extra", {}),
            }
        out.append(
            {
                key: safe_event_value(source.get(key))
                for key in ("message", "as_of", "reason", "extra")
                if source.get(key) not in (None, "")
            }
        )
    return out


def _position_snapshot(position: Any) -> dict[str, Any] | None:
    if position is None:
        return None
    try:
        return safe_event_value(asdict(position))
    except Exception:
        return safe_event_value(position) if isinstance(position, dict) else {"side": str(getattr(position, "side", "") or "")}


def _rejection_reasons(action: dict[str, Any] | None, logs: Any) -> list[str]:
    action = action if isinstance(action, dict) else {}
    action_name = str(action.get("action") or "").strip()
    reasons: list[str] = []
    for key in ("reason", "close_reason", "exit_reason", "error"):
        value = str(action.get(key) or "").strip()
        if value:
            reasons.append(value)
    if action_name.startswith(("skip_", "entry_unconfirmed", "exit_unconfirmed")) and not reasons:
        reasons.append(action_name)
    for item in _decision_log_snapshot(logs):
        message = str(item.get("reason") or item.get("message") or "").strip()
        if message.startswith(("skip_", "entry_blocked", "no_", "quote_", "rejected_")):
            reasons.append(message)
    return list(dict.fromkeys(reasons))


def _trim_jsonl_tail(path: str, *, max_bytes: int, keep_bytes: int) -> None:
    if not os.path.isfile(path):
        return
    size = int(os.path.getsize(path) or 0)
    if size <= max(1024, max_bytes):
        return
    keep = max(512, min(size, keep_bytes))
    with open(path, "rb") as handle:
        if keep < size:
            handle.seek(size - keep)
        tail = handle.read()
    cut = tail.find(b"\n")
    if cut >= 0 and cut + 1 < len(tail):
        tail = tail[cut + 1 :]
    with open(path, "wb") as handle:
        handle.write(tail)
        if tail and not tail.endswith(b"\n"):
            handle.write(b"\n")


def _append_opportunity_event(*, event: dict[str, Any], session_date: str, bar_dt: datetime, cfg: Qqq0dteConfig) -> None:
    """Write append-only evidence; a logging failure cannot affect execution."""
    global _OPPORTUNITY_EVENT_ARCHIVE_FAIL_LOGGED, _OPPORTUNITY_EVENT_TAIL_FAIL_LOGGED
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(session_date or "")):
        return
    try:
        payload = safe_event_value(event)
        if not isinstance(payload, dict):
            return
        payload.setdefault("at", datetime.now(timezone.utc).isoformat())
        payload.setdefault("session_date", session_date)
        payload.setdefault("opportunity_event_rev", LIVE_WORKER_OPPORTUNITY_EVENT_REV)
        payload.setdefault(
            "event_id",
            make_event_id(
                opportunity_id=payload.get("opportunity_id"),
                event_type=payload.get("event_type"),
                event_stage=payload.get("event_stage"),
                action_name=(payload.get("action") or {}).get("action") if isinstance(payload.get("action"), dict) else "",
            ),
        )
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        with _DECISION_LOG_LOCK:
            archive_dir = _opportunity_event_archive_dir()
            archive_date = _decision_archive_date_key(session_date, bar_dt, cfg)
            try:
                os.makedirs(archive_dir, exist_ok=True)
                with open(os.path.join(archive_dir, f"{archive_date}.jsonl"), "a", encoding="utf-8") as handle:
                    handle.write(encoded)
                    handle.write("\n")
                    handle.flush()
                    if DECISION_ARCHIVE_FSYNC:
                        os.fsync(handle.fileno())
            except Exception as exc:
                if not _OPPORTUNITY_EVENT_ARCHIVE_FAIL_LOGGED:
                    _OPPORTUNITY_EVENT_ARCHIVE_FAIL_LOGGED = True
                    print(f"[qqq_0dte_live_worker] opportunity event archive write failed: {exc}", file=sys.stderr)
            try:
                path = _opportunity_event_tail_path()
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                _trim_jsonl_tail(path, max_bytes=DECISION_TAIL_MAX_BYTES, keep_bytes=DECISION_TAIL_KEEP_BYTES)
                with open(path, "a", encoding="utf-8") as handle:
                    handle.write(encoded)
                    handle.write("\n")
            except Exception as exc:
                if not _OPPORTUNITY_EVENT_TAIL_FAIL_LOGGED:
                    _OPPORTUNITY_EVENT_TAIL_FAIL_LOGGED = True
                    print(f"[qqq_0dte_live_worker] opportunity event tail write failed: {exc}", file=sys.stderr)
    except Exception:
        return


def _append_strategy_slot_evaluation(
    *,
    raw: dict[str, Any],
    symbol: str,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    result: Any,
    position_before: Any,
    trade_allowed: bool,
    entry_allowed: bool,
) -> dict[str, str]:
    """Record the complete point-in-time evaluation for one K-line slot."""
    entry_snapshot = getattr(result, "entry_snapshot", None)
    exit_snapshot = getattr(result, "exit_snapshot", None)
    logs = getattr(result, "logs", None)
    intents = getattr(result, "intents", None)
    strategy_variant = ""
    if isinstance(entry_snapshot, dict):
        strategy_variant = str(entry_snapshot.get("entry_strategy_variant") or entry_snapshot.get("strategy_variant") or "").strip()
    if not strategy_variant:
        strategy_variant = str(getattr(cfg, "strategy_variant", "") or "").strip()
    ids = _opportunity_identity_fields(
        symbol=symbol,
        session_date=session_date,
        bar_dt=bar_dt,
        cfg=cfg,
        raw=raw,
        strategy_variant=strategy_variant,
    )
    event = {
        "event_type": "strategy_decision",
        "event_stage": "evaluated",
        "symbol": symbol,
        "session_date": session_date,
        **_worker_account_context(raw),
        **_strategy_release_fields(),
        **_action_bar_fields(bar_dt, cfg),
        **ids,
        "strategy_variant": strategy_variant or None,
        "strategy_parameters": _strategy_parameters_snapshot(cfg),
        "entry_conditions": safe_event_value(entry_snapshot) if isinstance(entry_snapshot, dict) else {},
        "exit_conditions": safe_event_value(exit_snapshot) if isinstance(exit_snapshot, dict) else {},
        "intents": _intent_snapshot(intents),
        "decision_logs": _decision_log_snapshot(logs),
        "position_before": _position_snapshot(position_before),
        "trade_allowed": bool(trade_allowed),
        "entry_allowed": bool(entry_allowed),
        "rejection_reasons": _rejection_reasons({}, logs),
        "orders_sent": False,
        "recording_only": True,
    }
    _append_opportunity_event(event=event, session_date=session_date, bar_dt=bar_dt, cfg=cfg)
    return ids


def _shadow_runtime_fields() -> dict[str, Any]:
    if not _SHADOW_SPEC_HASH:
        return {
            "shadow_observation_enabled": False,
            "shadow_observation_mode": None,
            "shadow_observation_reason": "disabled_or_no_strategy_config",
        }
    return {
        "shadow_observation_enabled": True,
        "shadow_observation_mode": str(_SHADOW_ACTIVE_SPEC.get("mode") or ("candidate" if _SHADOW_ACTIVE_SPEC.get("candidate_id") else "baseline_active_strategy")),
        "shadow_observation_reason": "candidate" if _SHADOW_ACTIVE_SPEC.get("candidate_id") else "active_strategy_baseline",
        "shadow_candidate_id": _SHADOW_ACTIVE_SPEC.get("candidate_id"),
        "shadow_trial_id": _SHADOW_ACTIVE_SPEC.get("trial_id"),
        "shadow_config_hash": _SHADOW_SPEC_HASH,
        "shadow_event_count": _SHADOW_EVENT_COUNT,
        "shadow_metrics": dict(_SHADOW_METRICS),
        "shadow_last_event": _SHADOW_LAST_EVENT,
    }


def _sync_shadow_session(raw: dict[str, Any], *, session_date: str) -> Qqq0dteLiveSession | None:
    """Create a strictly passive candidate session. It never reaches OMS/broker helpers."""
    global _SHADOW_SESSION, _SHADOW_SPEC_HASH, _SHADOW_SESSION_DATE, _SHADOW_EVENT_COUNT, _SHADOW_LAST_EVENT, _SHADOW_ACTIVE_SPEC, _SHADOW_METRICS, _SHADOW_OPEN_OPPORTUNITY_ID
    spec = _shadow_spec(raw)
    if not spec:
        _SHADOW_SESSION = None
        _SHADOW_SPEC_HASH = ""
        _SHADOW_SESSION_DATE = ""
        _SHADOW_ACTIVE_SPEC = {}
        _SHADOW_OPEN_OPPORTUNITY_ID = ""
        return None
    _SHADOW_ACTIVE_SPEC = dict(spec)
    cfg_data = spec.get("strategy_config") if isinstance(spec.get("strategy_config"), dict) else {}
    if cfg_data.get("strategy_variant") == "oa_orb_credit_60m_0dte":
        _SHADOW_SESSION = None
        return None
    spec_hash = str(spec.get("config_hash") or _strategy_config_hash(cfg_data))
    if _SHADOW_SESSION is None or _SHADOW_SPEC_HASH != spec_hash or _SHADOW_SESSION_DATE != session_date:
        _SHADOW_SESSION = Qqq0dteLiveSession(Qqq0dteConfig.from_dict(cfg_data))
        _SHADOW_SPEC_HASH = spec_hash
        _SHADOW_SESSION_DATE = session_date
        _SHADOW_EVENT_COUNT = 0
        _SHADOW_LAST_EVENT = None
        _SHADOW_METRICS = {"entry_signals": 0, "exit_signals": 0, "flow_support": 0, "flow_conflict": 0, "flow_unavailable": 0}
        _SHADOW_OPEN_OPPORTUNITY_ID = ""
    return _SHADOW_SESSION


def _append_shadow_observation(
    *,
    raw: dict[str, Any],
    symbol: str,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    result: Any,
    position_before: Any = None,
    position_after: Any = None,
) -> None:
    global _SHADOW_EVENT_COUNT, _SHADOW_LAST_EVENT, _SHADOW_METRICS, _SHADOW_OPEN_OPPORTUNITY_ID
    spec = _shadow_spec(raw)
    if not spec or result is None:
        return
    intents = list(getattr(result, "intents", None) or [])
    close_reason = str(getattr(result, "close_reason", "") or "")
    close_position = bool(getattr(result, "close_position", False))
    if not intents and not close_position:
        return
    _SHADOW_METRICS["entry_signals" if intents else "exit_signals"] += 1
    snapshot = getattr(result, "entry_snapshot", None)
    flow_filter = snapshot.get("option_flow_signal_filter_shadow") if isinstance(snapshot, dict) else None
    flow_verdict = str(flow_filter.get("verdict") or "") if isinstance(flow_filter, dict) else ""
    if flow_verdict in {"support", "conflict"}:
        _SHADOW_METRICS[f"flow_{flow_verdict}"] += 1
    elif flow_verdict == "unavailable":
        _SHADOW_METRICS["flow_unavailable"] += 1
    is_entry = bool(intents)
    parent_opportunity_id = _SHADOW_OPEN_OPPORTUNITY_ID or None
    entry_snapshot = getattr(result, "entry_snapshot", None)
    exit_snapshot = getattr(result, "exit_snapshot", None)
    strategy_variant = ""
    if isinstance(entry_snapshot, dict):
        strategy_variant = str(entry_snapshot.get("entry_strategy_variant") or entry_snapshot.get("strategy_variant") or "").strip()
    if not strategy_variant:
        strategy_variant = str(getattr(cfg, "strategy_variant", "") or "").strip()
    ids = _opportunity_identity_fields(
        symbol=symbol,
        session_date=session_date,
        bar_dt=bar_dt,
        cfg=cfg,
        raw=raw,
        strategy_variant=strategy_variant,
        candidate_id=str(spec.get("candidate_id") or ""),
    )
    event = {
        "at": datetime.now(timezone.utc).isoformat(),
        "symbol": symbol,
        "session_date": session_date,
        **_worker_account_context(raw),
        **_action_bar_fields(bar_dt, cfg),
        **ids,
        "trial_id": spec.get("trial_id"),
        "candidate_id": spec.get("candidate_id"),
        "run_id": spec.get("run_id"),
        "shadow_mode": str(spec.get("mode") or ("candidate" if spec.get("candidate_id") else "baseline_active_strategy")),
        "config_hash": _SHADOW_SPEC_HASH,
        "event": "entry_signal" if is_entry else "exit_signal",
        "event_type": "shadow_entry" if is_entry else "shadow_exit",
        "event_stage": "outcome",
        "parent_opportunity_id": parent_opportunity_id if not is_entry else None,
        "strategy_variant": strategy_variant or None,
        "strategy_parameters": _strategy_parameters_snapshot(cfg),
        "entry_conditions": safe_event_value(entry_snapshot) if isinstance(entry_snapshot, dict) else {},
        "exit_conditions": safe_event_value(exit_snapshot) if isinstance(exit_snapshot, dict) else {},
        "close_reason": close_reason or None,
        "intents": _intent_snapshot(intents),
        "shadow_position_before": _position_snapshot(position_before),
        "shadow_position_after": _position_snapshot(position_after),
        "rejection_reasons": _rejection_reasons({"close_reason": close_reason} if close_reason else {}, getattr(result, "logs", None)),
        "orders_sent": False,
        "shadow_metrics": dict(_SHADOW_METRICS),
        "recording_only": True,
        "note": "连续影子观察，仅记录策略信号；未调用订单、解析合约或券商交易接口。",
    }
    # Both persistence paths must carry the same ID, including the legacy tail.
    event["event_id"] = make_event_id(
        opportunity_id=event["opportunity_id"], event_type=event["event_type"],
        event_stage=event["event_stage"],
    )
    try:
        _append_opportunity_event(event=event, session_date=session_date, bar_dt=bar_dt, cfg=cfg)
        path = _shadow_tail_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        _SHADOW_EVENT_COUNT += 1
        _SHADOW_LAST_EVENT = event
        if is_entry:
            _SHADOW_OPEN_OPPORTUNITY_ID = ids["opportunity_id"]
        elif close_position:
            _SHADOW_OPEN_OPPORTUNITY_ID = ""
    except Exception:
        return


def _normal_strategy_variant(value: Any) -> str:
    return str(value or "").strip().lower()


def _multi_strategy_variants_from_cfg(cfg: Qqq0dteConfig) -> list[str]:
    raw = getattr(cfg, "multi_strategy_variants", "") or ""
    if isinstance(raw, str):
        values = [x.strip().lower() for x in raw.replace(";", ",").replace("|", ",").split(",")]
    elif isinstance(raw, (list, tuple)):
        values = [str(x or "").strip().lower() for x in raw]
    else:
        values = []
    allowed = {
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
    out: list[str] = []
    for value in values:
        if value and value in allowed and value not in out:
            out.append(value)
    return out or list(_MULTI_STRATEGY_DEFAULT_VARIANTS)


def _restore_entry_variant_for_mode(cfg: Qqq0dteConfig, mode: str) -> str:
    configured = _normal_strategy_variant(getattr(cfg, "strategy_variant", ""))
    mode_norm = _normal_strategy_variant(mode)
    if configured and configured != "multi_strategy":
        return configured
    candidates = _multi_strategy_variants_from_cfg(cfg)
    if mode_norm == "double_strangle":
        return "morning_double_strangle"
    if mode_norm == "strangle":
        return next((x for x in candidates if x in {"morning_strangle_pro", "morning_strangle"}), "morning_strangle_pro")
    if mode_norm == "single":
        return next(
            (
                x
                for x in candidates
                if x in {"reaction_zone_pro", "reaction_zone", "gamma_pro", "opening_orb_retest_pro", "gamma_scalping", "morning_directional"}
            ),
            "",
        )
    return configured


def _api_path_for_auth(url_or_path: str) -> str:
    """Extract a path from an internal URL for local request tagging."""
    value = str(url_or_path or "")
    if "://" in value:
        try:
            return urllib.parse.urlparse(value).path or ""
        except Exception:
            return ""
    return value.split("?", 1)[0]


def _api_apply_trade_auth(req: urllib.request.Request, path_or_url: str) -> None:
    path = _api_path_for_auth(path_or_url)
    if path.startswith(("/options/", "/strategy/qqq-0dte/", "/strategy/qqq-1dte/", "/trade/order/", "/internal/longport/")) or path == "/trade/account":
        req.add_header("X-MT-Local-Owner", "local")


def _api_apply_options_auth(req: urllib.request.Request, path_or_url: str) -> None:
    _api_apply_trade_auth(req, path_or_url)


def _option_price_tick() -> float:
    t = float(os.getenv("QQQ_0DTE_OPTION_PRICE_TICK", "0.01"))
    return t if t > 0 else 0.01


def _quantize_limit_price_per_share(px: float, *, side: str) -> float:
    """
    LongPort 对期权限价常要求落在最小报价单位上；合成价经滑点后易出现长小数触发 602035 Wrong bid size。
    卖单向下取整、买单向上取整，更易成交且合规。
    """
    tick = _option_price_tick()
    if not (px > 0) or not math.isfinite(px):
        return 0.0
    s = str(side or "").strip().lower()
    if s == "sell":
        q = math.floor(px / tick + 1e-12) * tick
    else:
        q = math.ceil(px / tick - 1e-12) * tick
    tick_text = f"{tick:.10f}".rstrip("0").rstrip(".")
    decimals = len(tick_text.split(".", 1)[1]) if "." in tick_text else 0
    return round(float(max(tick, q)), min(8, max(0, decimals)))


def _response_suggests_bad_bid_size(res: dict[str, Any]) -> bool:
    try:
        blob = json.dumps(res, ensure_ascii=False, default=str).lower()
    except Exception:
        blob = str(res).lower()
    return "602035" in blob or "wrong bid" in blob or "wrong bid size" in blob


def _sell_exit_price_max_retries() -> int:
    return max(1, min(8, int(os.getenv("QQQ_0DTE_SELL_EXIT_PRICE_RETRIES", "5"))))


_API_BASE_URL = str(os.getenv("QQQ_0DTE_LIVE_API_BASE_URL", "http://127.0.0.1:8010")).strip().rstrip("/")
_USE_API_PROXY = str(os.getenv("QQQ_0DTE_LIVE_USE_API_PROXY", "true")).strip().lower() in {"1", "true", "yes", "on"}
_API_TIMEOUT = max(1.0, float(os.getenv("QQQ_0DTE_LIVE_API_TIMEOUT_SECONDS", "25")))
# 与控制台登录态或个人 API Key 一致；/options/* 需其一
_API_LOCAL_OWNER = "local"
_API_ACCOUNT_ID = str(os.getenv("QQQ_LIVE_ACCOUNT_ID") or "").strip()
_API_BROKER_PROVIDER = str(os.getenv("QQQ_LIVE_BROKER_PROVIDER") or "").strip().lower()
_stop = threading.Event()
_API_GET_LAST_ERROR: dict[str, str] = {}
_LAST_RUNTIME_DIGEST: Optional[str] = None
_LAST_RUNTIME_TS = 0.0
_LAST_STRATEGY_REC_WALL = 0.0
_LAST_BARS_DIAGNOSTICS: dict[str, Any] | None = None
_LAST_BARS_TIME_METADATA: dict[str, Any] | None = None
_LAST_KLINE_TIME_BASIS: dict[str, Any] | None = None
_LAST_BARS_FETCH_ERROR = ""
_OPTION_SYMBOL_RE = re.compile(r"^(?P<underlying>[A-Z]+)(?P<expiry>\d{6})(?P<right>[CP])(?P<strike>\d+)\.US$")


def _effective_account_id(raw: dict[str, Any] | None = None) -> str:
    if isinstance(raw, dict):
        account_id = str(raw.get("account_id") or "").strip()
        if account_id:
            return account_id
    return _API_ACCOUNT_ID


def _effective_broker_provider(raw: dict[str, Any] | None = None) -> str:
    if isinstance(raw, dict):
        provider = str(raw.get("broker_provider") or "").strip().lower()
        if provider:
            return provider
    return _API_BROKER_PROVIDER


def _effective_owner_id(raw: dict[str, Any] | None = None) -> str:
    return "local"


def _effective_confirmation_token(raw: dict[str, Any] | None = None) -> str:
    token = str((raw or {}).get("confirmation_token") or "").strip() if isinstance(raw, dict) else ""
    return resolve_l3_confirmation_token(token, owner_id=_effective_owner_id(raw) or None, root=ROOT)


def _apply_worker_account_context(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    if _API_ACCOUNT_ID and not str(raw.get("account_id") or "").strip():
        raw["account_id"] = _API_ACCOUNT_ID
    if _API_BROKER_PROVIDER and not str(raw.get("broker_provider") or "").strip():
        raw["broker_provider"] = _API_BROKER_PROVIDER
    return raw


def _config_matches_worker_context(raw: dict[str, Any] | None) -> tuple[bool, str]:
    if not isinstance(raw, dict):
        return False, "config_not_dict"
    if _API_ACCOUNT_ID:
        account_id = str(raw.get("account_id") or "").strip()
        if not account_id:
            return False, "account_missing"
        if account_id != _API_ACCOUNT_ID:
            return False, "account_mismatch"
    if _API_BROKER_PROVIDER:
        provider = str(raw.get("broker_provider") or "").strip().lower()
        if provider and provider != _API_BROKER_PROVIDER:
            return False, "broker_mismatch"
    return True, ""


def _worker_account_context(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "owner_id": _API_LOCAL_OWNER or None,
        "account_id": _effective_account_id(raw) or None,
        "broker_provider": _effective_broker_provider(raw) or None,
    }


def _append_order_lifecycle_event(event: dict[str, Any]) -> None:
    if not isinstance(event, dict):
        return
    try:
        parent = os.path.dirname(ORDER_LIFECYCLE_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        payload = {
            "at": datetime.now(timezone.utc).isoformat(),
            "instance": _WORKER_INSTANCE,
            **_worker_account_context(),
            **event,
        }
        with open(ORDER_LIFECYCLE_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False, default=str))
            f.write("\n")
    except Exception:
        return


def _recent_order_lifecycle_events(limit: int = 20) -> list[dict[str, Any]]:
    if not os.path.isfile(ORDER_LIFECYCLE_FILE):
        return []
    lim = max(1, min(int(limit or 20), 100))
    try:
        with open(ORDER_LIFECYCLE_FILE, "r", encoding="utf-8") as f:
            lines = f.readlines()[-lim:]
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for line in lines:
        ln = line.strip()
        if not ln:
            continue
        try:
            row = json.loads(ln)
        except Exception:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _recent_pending_exit_orders_for_symbols(raw: dict[str, Any], symbols: list[str], limit: int = 80) -> list[dict[str, Any]]:
    wanted = {str(x or "").strip().upper() for x in symbols if str(x or "").strip()}
    if not wanted:
        return []
    events = _recent_order_lifecycle_events(limit)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for event in reversed(events):
        if not isinstance(event, dict) or not _ledger_row_matches_worker_context(event, raw):
            continue
        if str(event.get("event") or "").strip() not in {"exit_submitted", "exit_reconciliation", "exit_active_order_guard"}:
            continue
        state = str(event.get("state") or "").strip()
        if state not in {"submitted", "active", "uncertain"}:
            continue
        orders: list[Any] = []
        for key in ("orders", "active_orders", "unknown_orders"):
            val = event.get(key)
            if isinstance(val, list):
                orders.extend(val)
        order_ids = event.get("order_ids") if isinstance(event.get("order_ids"), list) else []
        event_symbols = {
            str(order.get("symbol") or "").strip().upper()
            for order in orders
            if isinstance(order, dict) and str(order.get("symbol") or "").strip()
        }
        if event_symbols and not (event_symbols & wanted):
            continue
        if not event_symbols and not order_ids:
            continue
        key = "|".join(str(x or "").strip() for x in order_ids) or "|".join(sorted(event_symbols))
        if key in seen:
            continue
        seen.add(key)
        out.append(event)
    return out


def _order_lifecycle_summary(limit: int = 8, raw: dict[str, Any] | None = None) -> dict[str, Any]:
    all_events = _recent_order_lifecycle_events(100)
    if isinstance(raw, dict):
        all_events = [row for row in all_events if _ledger_row_matches_worker_context(row, raw)]
    events = all_events[-max(1, min(int(limit or 8), 100)):]
    latest = all_events[-1] if all_events else None
    by_state: dict[str, int] = {}
    orders_by_latest_state: dict[str, str] = {}
    for row in all_events:
        state = str(row.get("state") or "").strip() or "unknown"
        by_state[state] = by_state.get(state, 0) + 1
        order_ids = row.get("order_ids")
        if isinstance(order_ids, list):
            for oid in order_ids:
                order_id = str(oid or "").strip()
                if order_id:
                    orders_by_latest_state[order_id] = state
    latest_state = str((latest or {}).get("state") or "").strip()
    attention_states = {"manual_review", "uncertain", "rejected", "active", "cancel_requested", "submitted"}
    pending_states = {"manual_review", "uncertain", "active", "cancel_requested", "submitted"}
    pending_order_ids = [oid for oid, state in orders_by_latest_state.items() if state in pending_states]
    needs_attention = bool(pending_order_ids or latest_state in attention_states)
    severity = (
        "bad"
        if latest_state in {"manual_review", "rejected"}
        else "warn"
        if pending_order_ids or latest_state in {"uncertain", "active", "cancel_requested", "submitted"}
        else "good"
        if latest_state in {"filled", "cancelled"}
        else "muted"
    )
    attention_reasons: list[str] = []
    if latest:
        reason = str(latest.get("reason") or "").strip()
        if reason:
            attention_reasons.append(reason)
    return {
        "path": ORDER_LIFECYCLE_FILE,
        "recent_count": len(all_events),
        "latest": latest,
        "latest_state": latest_state or None,
        "latest_event": str((latest or {}).get("event") or "").strip() or None,
        "latest_at": str((latest or {}).get("at") or "").strip() or None,
        "recent": events,
        "by_state": by_state,
        "orders_by_latest_state": orders_by_latest_state,
        "pending_order_ids": pending_order_ids,
        "needs_attention": needs_attention,
        "severity": severity,
        "attention_reasons": attention_reasons,
    }


def _refresh_pending_exit_order_tracking(raw: dict[str, Any]) -> dict[str, Any]:
    summary = _order_lifecycle_summary(raw=raw)
    pending_ids = [str(x or "").strip() for x in summary.get("pending_order_ids") or [] if str(x or "").strip()]
    if not pending_ids:
        return summary
    try:
        by_id, query = _api_get_option_orders_by_ids(raw, pending_ids)
    except Exception:
        return summary
    orders = [_summarize_order_for_exit(row) for row in by_id.values() if isinstance(row, dict)]
    kinds = [str(row.get("kind") or "unknown") for row in orders]
    if orders and all(kind == "filled" for kind in kinds) and len(by_id) == len(pending_ids):
        state = "filled"
    elif any(kind == "active" for kind in kinds):
        state = "active"
    elif any(kind == "rejected" for kind in kinds):
        state = "rejected"
    elif orders and all(kind == "cancelled" for kind in kinds) and len(by_id) == len(pending_ids):
        state = "cancelled"
    else:
        state = "uncertain"
    previous = summary.get("orders_by_latest_state") if isinstance(summary.get("orders_by_latest_state"), dict) else {}
    if all(str(previous.get(order_id) or "") == state for order_id in pending_ids):
        return summary
    if state == "filled":
        _append_reconciled_orders_to_execution_ledger(raw, orders)
    _append_order_lifecycle_event(
        {
            "event": "exit_reconciliation",
            "state": state,
            "reason": "pending_exit_order_tracking",
            "order_ids": pending_ids,
            "orders": orders,
            "query": query,
            **_worker_account_context(raw),
        }
    )
    return _order_lifecycle_summary(raw=raw)


def _load_manual_review_lock() -> dict[str, Any] | None:
    try:
        if not os.path.isfile(MANUAL_REVIEW_LOCK_FILE):
            return None
        with open(MANUAL_REVIEW_LOCK_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not bool(data.get("locked", True)):
            return None
        if str(data.get("instance") or _WORKER_INSTANCE).strip().lower() != _WORKER_INSTANCE:
            return None
        return data
    except Exception:
        return None


def _manual_review_lock_matches_context(lock: dict[str, Any] | None, raw: dict[str, Any] | None = None) -> bool:
    if not isinstance(lock, dict):
        return False
    ctx = _worker_account_context(raw)
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        locked = str(lock.get(key) or "").strip().lower()
        if current and not locked:
            return False
        if current and locked and current != locked:
            return False
    return True


def _ledger_row_matches_worker_context(row: dict[str, Any] | None, raw: dict[str, Any] | None = None) -> bool:
    if not isinstance(row, dict):
        return False
    ctx = _worker_account_context(raw)
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(row.get(key) or "").strip().lower()
        if current and (not got or got != current):
            return False
    return True


def _write_manual_review_lock(
    *,
    raw: dict[str, Any],
    reason: str,
    detail: dict[str, Any] | None = None,
    expected_legs: list[dict[str, Any]] | None = None,
    order_response: dict[str, Any] | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    detail = detail if isinstance(detail, dict) else {}
    order_response = order_response if isinstance(order_response, dict) else {}
    legs = [dict(x) for x in (expected_legs or []) if isinstance(x, dict)]
    all_order_ids = _extract_order_ids_from_payload({"detail": detail, "order_response": order_response})
    # Position reconciliation creates `inferred:*` IDs for ledger provenance.
    # They are not broker order IDs and must never become manual-review evidence.
    order_ids = [value for value in all_order_ids if not value.lower().startswith("inferred:")]
    inferred_order_ids = [value for value in all_order_ids if value.lower().startswith("inferred:")]
    expected_symbols = sorted(
        {
            str(x.get("symbol") or "").strip().upper()
            for x in legs
            if str(x.get("symbol") or "").strip()
        }
    )
    lock: dict[str, Any] = {
        "locked": True,
        "instance": _WORKER_INSTANCE,
        "created_at": now,
        "reason": str(reason or "manual_review_required"),
        "message": "manual review required before new intraday entries",
        "order_ids": order_ids,
        "inferred_order_ids": inferred_order_ids,
        "expected_symbols": expected_symbols,
        "expected_legs": legs,
        "detail": detail,
        **_worker_account_context(raw),
    }
    _append_order_lifecycle_event(
        {
            "event": "manual_review_lock",
            "state": "manual_review",
            "reason": lock["reason"],
            "order_ids": order_ids,
            "expected_symbols": expected_symbols,
            "detail": detail,
            **_worker_account_context(raw),
        }
    )
    parent = os.path.dirname(MANUAL_REVIEW_LOCK_FILE)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = MANUAL_REVIEW_LOCK_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(lock, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
        os.replace(tmp, MANUAL_REVIEW_LOCK_FILE)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
    return lock


def _intraday_manual_review_entry_guard(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not _is_stock_options_intraday_mode(raw):
        return None
    safety = _intraday_safety_config(raw)
    if not bool(safety.get("enabled", True)):
        return None
    lock = _load_manual_review_lock()
    if not lock or not _manual_review_lock_matches_context(lock, raw):
        return None
    return {
        "reason": "manual_review_lock_active",
        "blocked": True,
        "manual_review_lock": lock,
        **_worker_account_context(raw),
    }


def _api_get_json(path: str, timeout: Optional[float] = None) -> Optional[dict[str, Any]]:
    url = f"{_API_BASE_URL}{path}"
    _API_GET_LAST_ERROR.pop(path, None)
    try:
        req = urllib.request.Request(url)
        _api_apply_options_auth(req, path)
        if _API_LOCAL_OWNER:
            req.add_header("X-MT-Local-Owner", _API_LOCAL_OWNER)
        with urllib.request.urlopen(req, timeout=float(timeout or _API_TIMEOUT)) as resp:
            if int(getattr(resp, "status", 200) or 200) != 200:
                _API_GET_LAST_ERROR[path] = f"http_{int(getattr(resp, 'status', 0) or 0)}"
                return None
            raw = resp.read().decode("utf-8", errors="ignore")
            try:
                data = json.loads(raw)
            except Exception:
                _API_GET_LAST_ERROR[path] = "invalid_json"
                return None
            if not isinstance(data, dict):
                _API_GET_LAST_ERROR[path] = "non_object_json"
                return None
            return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            raw = e.read().decode("utf-8", errors="ignore")
            parsed = json.loads(raw) if raw else {}
            if isinstance(parsed, dict):
                value = parsed.get("detail")
                if isinstance(value, dict):
                    detail = str(value.get("error") or value.get("message") or value)[:180]
                else:
                    detail = str(parsed.get("error") or parsed.get("message") or value or "")[:180]
            elif raw:
                detail = raw[:180]
        except Exception:
            detail = ""
        code = int(getattr(e, "code", 500) or 500)
        _API_GET_LAST_ERROR[path] = f"http_{code}" + (f":{detail}" if detail else "")
        return None
    except Exception as e:
        _API_GET_LAST_ERROR[path] = f"{type(e).__name__}:{str(e)[:180]}"
        return None


def _api_last_get_error(path: str) -> str:
    return str(_API_GET_LAST_ERROR.get(path) or "").strip()


def _bars_fetch_error_code(raw: str) -> str:
    """Make transport/detail errors stable enough for runtime consumers and alerts."""
    value = str(raw or "").strip().lower()
    if not value:
        return ""
    value = re.sub(r"[^a-z0-9]+", "_", value).strip("_")
    return value[:240]


def _api_post_json(path: str, payload: dict[str, Any], timeout: Optional[float] = None) -> tuple[bool, dict[str, Any]]:
    url = f"{_API_BASE_URL}{path}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    _api_apply_options_auth(req, path)
    if _API_LOCAL_OWNER:
        req.add_header("X-MT-Local-Owner", _API_LOCAL_OWNER)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or _API_TIMEOUT)) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            return True, data if isinstance(data, dict) else {}
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            if isinstance(data, dict):
                return False, data
        except Exception:
            pass
        return False, {"error": f"http_{int(getattr(e, 'code', 500) or 500)}"}
    except Exception as e:
        return False, {
            "error": str(e),
            "transport_error": True,
            "submission_outcome": "unknown",
        }


def _parse_option_symbol_meta(symbol: str) -> dict[str, Any] | None:
    s = str(symbol or "").strip().upper()
    m = _OPTION_SYMBOL_RE.match(s)
    if not m:
        return None
    strike_raw = str(m.group("strike") or "").strip()
    try:
        strike = int(strike_raw) / 1000.0
    except Exception:
        return None
    expiry_raw = str(m.group("expiry") or "").strip()
    try:
        expiry_date = datetime.strptime(expiry_raw, "%y%m%d").date().isoformat()
    except Exception:
        expiry_date = ""
    right = "call" if str(m.group("right") or "").upper() == "C" else "put"
    return {
        "symbol": s,
        "underlying": str(m.group("underlying") or "").strip().upper(),
        "expiry_date": expiry_date,
        "right": right,
        "strike": strike,
    }


def _api_get_option_positions(raw: dict[str, Any]) -> list[dict[str, Any]]:
    qs: dict[str, Any] = {}
    account_id = _effective_account_id(raw)
    if account_id:
        qs["account_id"] = account_id
    q = urllib.parse.urlencode(qs)
    path = "/options/positions" + (f"?{q}" if q else "")
    data = _api_get_json(path, timeout=min(_API_TIMEOUT, 12.0))
    items = data.get("positions") if isinstance(data, dict) else None
    return [x for x in (items or []) if isinstance(x, dict)] if isinstance(items, list) else []


def _api_get_option_positions_checked(raw: dict[str, Any]) -> tuple[list[dict[str, Any]] | None, str | None]:
    qs: dict[str, Any] = {}
    account_id = _effective_account_id(raw)
    if account_id:
        qs["account_id"] = account_id
    q = urllib.parse.urlencode(qs)
    path = "/options/positions" + (f"?{q}" if q else "")
    last_error = "positions_api_unavailable"
    # A position snapshot can briefly fail while the broker session is
    # reconnecting. One bounded retry avoids turning a transient read failure
    # into a manual-review/safety event while keeping the worker fail-closed.
    for attempt in range(2):
        data = _api_get_json(path, timeout=min(_API_TIMEOUT, 12.0))
        if isinstance(data, dict):
            items = data.get("positions")
            if isinstance(items, list):
                return [x for x in items if isinstance(x, dict)], None
            last_error = "positions_api_bad_response"
        else:
            last_error = "positions_api_unavailable"
        if attempt == 0:
            time.sleep(0.25)
    return None, last_error


def _api_get_option_orders(raw: dict[str, Any], status: str = "all") -> list[dict[str, Any]]:
    rows, error = _api_get_option_orders_checked(raw, status=status)
    if rows is None:
        raise RuntimeError(error or "orders_api_unavailable")
    return rows


def _api_get_option_orders_checked(raw: dict[str, Any], status: str = "all") -> tuple[list[dict[str, Any]] | None, str | None]:
    qs: dict[str, Any] = {"status": str(status or "all"), "purpose": "confirm" if status == "all" else "safety"}
    account_id = _effective_account_id(raw)
    if account_id:
        qs["account_id"] = account_id
    q = urllib.parse.urlencode(qs)
    path = f"/options/orders?{q}"
    data = _api_get_json(path, timeout=min(_API_TIMEOUT, 12.0))
    if not isinstance(data, dict):
        return None, _api_last_get_error(path) or "orders_api_unavailable"
    if data.get("available") is False:
        return None, str(data.get("error") or "orders_api_unavailable")
    meta = data.get("order_query") or {}
    if account_id and meta.get("account_id") and meta["account_id"] != account_id:
        return None, "orders_api_account_mismatch"
    owner = _effective_owner_id(raw)
    if owner and meta.get("owner_id") and meta["owner_id"] != owner:
        return None, "orders_api_owner_mismatch"
    items = data.get("orders")
    if not isinstance(items, list):
        return None, "orders_api_bad_response"
    return [x for x in items if isinstance(x, dict)], None


def _api_get_option_orders_by_ids(raw: dict[str, Any], order_ids: list[str]) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    ids = [str(x or "").strip() for x in order_ids if str(x or "").strip()]
    if not ids:
        return {}, {"ok": True, "requested": 0, "matched": 0, "missing": []}
    by_id: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    try:
        # All statuses already come from the same broker today_orders snapshot.
        for row in _api_get_option_orders(raw, status="all"):
            oid = str(row.get("order_id") or "").strip()
            if oid in ids:
                by_id[oid] = row
    except Exception as e:
        errors.append(f"all:{e}")
    missing = [oid for oid in ids if oid not in by_id]
    return by_id, {"ok": not errors, "requested": len(ids), "matched": len(by_id), "missing": missing, "errors": errors}


def _api_cancel_order(raw: dict[str, Any], order_id: str) -> tuple[bool, dict[str, Any]]:
    oid = str(order_id or "").strip()
    if not oid:
        return False, {"error": "missing_order_id"}
    qs: dict[str, Any] = {}
    account_id = _effective_account_id(raw)
    if account_id:
        qs["account_id"] = account_id
    q = urllib.parse.urlencode(qs)
    path = f"/options/order/{urllib.parse.quote(oid, safe='')}/cancel" + (f"?{q}" if q else "")
    return _api_post_json(path, {}, timeout=min(_API_TIMEOUT, 12.0))


def _account_risk_config(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    src = raw.get("account_risk") if isinstance(raw, dict) and isinstance(raw.get("account_risk"), dict) else {}
    out: dict[str, Any] = {
        "enabled": True,
        "fail_closed_for_live": True,
        "min_buy_power": 0.0,
        "min_buy_power_pct": 0.0,
        "max_order_premium_pct": 0.05,
        "max_total_option_premium_pct": 0.25,
    }
    out.update(src)
    out["enabled"] = bool(out.get("enabled", True))
    out["fail_closed_for_live"] = bool(out.get("fail_closed_for_live", True))
    return out


def _api_get_trade_account(raw: dict[str, Any]) -> dict[str, Any] | None:
    qs: dict[str, Any] = {}
    account_id = _effective_account_id(raw)
    if account_id:
        qs["account_id"] = account_id
    q = urllib.parse.urlencode(qs)
    return _api_get_json("/trade/account" + (f"?{q}" if q else ""), timeout=min(_API_TIMEOUT, 12.0))


def _classify_account_api_error(error: str | None = None) -> str:
    """Expose actionable account-query failures without leaking response bodies."""
    value = str(error or _api_last_get_error("/trade/account") or "").strip().lower()
    if value.startswith("http_401") or value.startswith("http_403"):
        return "auth_rejected"
    if value.startswith("http_429") or "rate_limit" in value or "too_many_requests" in value:
        return "rate_limited"
    if value.startswith("http_"):
        return "api_http_error"
    if value:
        return "transport_error"
    return "account_unavailable"


def _live_worker_startup_preflight(raw: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Fail closed before a live worker can report itself as running."""
    if dry_run:
        return {"ok": True, "mode": "dry_run"}
    context = _worker_account_context(raw)
    missing_context = [
        key
        for key in ("owner_id", "account_id", "broker_provider")
        if not str(context.get(key) or "").strip()
    ]
    if missing_context:
        return {
            "ok": False,
            "error": "worker_account_context_missing",
            "missing_context": missing_context,
            **context,
        }
    account = _api_get_trade_account(raw)
    if not isinstance(account, dict):
        error = _api_last_get_error("/trade/account") or None
        return {
            "ok": False,
            "error": "worker_account_not_ready",
            "account_error": error,
            "account_error_kind": _classify_account_api_error(error),
            **context,
        }
    return {"ok": True, "account_available": True, **context}


def _estimate_option_position_premium(row: dict[str, Any]) -> float:
    try:
        qty = abs(float(row.get("quantity") or row.get("qty") or 0.0))
    except Exception:
        qty = 0.0
    price = _to_float_or_none(
        row.get("cost_price")
        or row.get("avg_cost")
        or row.get("average_cost")
        or row.get("market_price")
        or row.get("price")
    )
    return max(0.0, qty * float(price or 0.0) * 100.0)


def _estimate_order_premium_from_legs(legs: list[dict[str, Any]]) -> float:
    total = 0.0
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        side = _normalize_order_side_text(leg.get("side"))
        if side != "buy":
            continue
        qty = max(0, int(float(leg.get("contracts") or 0) or 0))
        px = _to_float_or_none(leg.get("price")) or 0.0
        total += qty * px * 100.0
    return round(max(0.0, total), 2)


def _account_level_risk_gate(
    raw: dict[str, Any],
    *,
    legs: list[dict[str, Any]],
    dry_run: bool,
) -> dict[str, Any]:
    cfg = _account_risk_config(raw)
    order_premium = _estimate_order_premium_from_legs(legs)
    detail: dict[str, Any] = {
        "enabled": bool(cfg.get("enabled", True)),
        "order_premium": order_premium,
        "dry_run": bool(dry_run),
        "blocked": False,
        "blocks": [],
        **_worker_account_context(raw),
    }
    if not bool(cfg.get("enabled", True)):
        return detail
    account = _api_get_trade_account(raw)
    if not isinstance(account, dict):
        detail["account_available"] = False
        detail["account_error"] = _api_last_get_error("/trade/account") or None
        detail["account_error_kind"] = _classify_account_api_error(detail["account_error"])
        detail["blocks"].append("account_unavailable")
        detail["blocked"] = bool((not dry_run) and cfg.get("fail_closed_for_live", True))
        return detail
    net_assets = _to_float_or_none(account.get("net_assets") or account.get("total_assets") or account.get("equity"))
    buy_power = _to_float_or_none(account.get("buy_power") or account.get("buying_power") or account.get("available_cash"))
    detail.update({"account_available": True, "net_assets": net_assets, "buy_power": buy_power, "currency": account.get("currency")})
    min_buy_power = _to_float_or_none(cfg.get("min_buy_power")) or 0.0
    min_buy_power_pct = _to_float_or_none(cfg.get("min_buy_power_pct")) or 0.0
    required_bp = max(min_buy_power, (float(net_assets or 0.0) * min_buy_power_pct) if net_assets else 0.0)
    if buy_power is not None and required_bp > 0 and buy_power < required_bp:
        detail["blocks"].append("buy_power_below_min")
        detail["required_buy_power"] = round(required_bp, 2)
    if buy_power is not None and order_premium > 0 and buy_power < order_premium:
        detail["blocks"].append("buy_power_below_order_premium")
    max_order_pct = _to_float_or_none(cfg.get("max_order_premium_pct")) or 0.0
    if net_assets and max_order_pct > 0 and order_premium > net_assets * max_order_pct:
        detail["blocks"].append("order_premium_pct_exceeded")
        detail["max_order_premium"] = round(net_assets * max_order_pct, 2)
    positions, pos_err = _api_get_option_positions_checked(raw)
    if positions is None:
        detail["positions_error"] = pos_err
        if not dry_run and bool(cfg.get("fail_closed_for_live", True)):
            detail["blocks"].append("positions_unavailable")
    else:
        total_premium = sum(_estimate_option_position_premium(x) for x in positions if isinstance(x, dict))
        detail["current_option_premium"] = round(total_premium, 2)
        max_total_pct = _to_float_or_none(cfg.get("max_total_option_premium_pct")) or 0.0
        if net_assets and max_total_pct > 0 and total_premium + order_premium > net_assets * max_total_pct:
            detail["blocks"].append("total_option_premium_pct_exceeded")
            detail["max_total_option_premium"] = round(net_assets * max_total_pct, 2)
    try:
        total_option_risk = float(detail.get("current_option_premium") or 0.0)
        account_gate = get_manager().check_option_account_risk(
            order_risk=order_premium,
            total_option_risk=total_option_risk,
            total_assets=float(net_assets or 0.0),
            available_cash=float(buy_power or 0.0),
            is_0dte=(_WORKER_INSTANCE == "0dte"),
            has_naked_short=False,
            daily_new_option_risk=0.0,
            live=not bool(dry_run),
        )
        detail["global_risk_gate"] = account_gate
        if account_gate.get("blocked"):
            detail["blocks"].extend(f"global:{idx}" for idx, _ in enumerate(account_gate.get("blocks") or [], start=1))
    except Exception as e:
        detail["global_risk_gate"] = {"error": str(e), "blocked": False}
    detail["blocks"] = sorted(set(str(x) for x in detail["blocks"] if str(x)))
    detail["blocked"] = bool(detail["blocks"] and not dry_run)
    return detail


def _intraday_execution_risk_config(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    src = raw.get("intraday_risk_guard") if isinstance(raw, dict) and isinstance(raw.get("intraday_risk_guard"), dict) else {}
    out: dict[str, Any] = {
        "enabled": True,
        "max_realized_loss": 300.0,
        "max_consecutive_losses": 3,
        "loss_cooldown_minutes": 30.0,
    }
    out.update(src)
    out["enabled"] = bool(out.get("enabled", True))
    try:
        out["max_realized_loss"] = max(0.0, float(out.get("max_realized_loss", 300.0) or 0.0))
    except Exception:
        out["max_realized_loss"] = 300.0
    try:
        out["max_consecutive_losses"] = max(0, int(float(out.get("max_consecutive_losses", 3) or 0)))
    except Exception:
        out["max_consecutive_losses"] = 3
    try:
        out["loss_cooldown_minutes"] = max(0.0, float(out.get("loss_cooldown_minutes", 30.0) or 0.0))
    except Exception:
        out["loss_cooldown_minutes"] = 30.0
    return out


def _execution_row_datetime(row: dict[str, Any]) -> datetime | None:
    value = row.get("at") if isinstance(row, dict) else None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except Exception:
        try:
            return datetime.fromtimestamp(float(row.get("ts")), tz=timezone.utc)
        except Exception:
            return None


def _intraday_execution_risk_state(raw: dict[str, Any] | None = None, *, session_date: str | None = None) -> dict[str, Any]:
    """Pair worker ledger buys/sells so new entries can respect a daily loss guard."""
    lots: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    closed: dict[str, dict[str, Any]] = {}
    rows = sorted(_load_execution_ledger_rows(), key=lambda row: int(_coerce_timestamp_seconds(row.get("ts") or row.get("at"))))
    if session_date:
        target_date = str(session_date)
    else:
        # Direct replay/tests may provide a historical ledger while wall-clock
        # time is unrelated. Live entry callers pass the current session_date
        # explicitly so an old loss streak cannot cross a trading day.
        ledger_dates = [
            dt.date().isoformat()
            for row in rows
            if isinstance(row, dict) and _ledger_row_matches_worker_context(row, raw)
            for dt in [_execution_row_datetime(row)]
            if isinstance(dt, datetime)
        ]
        target_date = max(ledger_dates) if ledger_dates else datetime.now(timezone.utc).date().isoformat()
    for row in rows:
        if not isinstance(row, dict) or not _ledger_row_matches_worker_context(row, raw):
            continue
        symbol = str(row.get("symbol") or "").strip().upper()
        side = _normalize_order_side_text(row.get("side"))
        qty = max(0, int(float(row.get("contracts") or 0) or 0))
        px = _to_float_or_none(row.get("price")) or 0.0
        if not symbol or qty <= 0 or px <= 0:
            continue
        if side == "buy":
            group = str(row.get("position_group_id") or "").strip() or f"{symbol}:{row.get('order_id') or row.get('ts')}"
            lots[symbol].append({"qty": qty, "price": px, "group": group, "at": _execution_row_datetime(row)})
            continue
        if side != "sell":
            continue
        remaining = qty
        while remaining > 0 and lots[symbol]:
            lot = lots[symbol][0]
            matched = min(remaining, int(lot["qty"]))
            lot_key = str(lot["group"])
            event = closed.setdefault(lot_key, {"pnl": 0.0, "closed_at": None, "symbol": symbol})
            event["pnl"] += (px - float(lot["price"])) * matched * 100.0
            event["closed_at"] = _execution_row_datetime(row) or event.get("closed_at")
            lot["qty"] = int(lot["qty"]) - matched
            remaining -= matched
            if int(lot["qty"]) <= 0:
                lots[symbol].popleft()
    closed_today = [
        item for item in closed.values()
        if isinstance(item.get("closed_at"), datetime) and item["closed_at"].date().isoformat() == target_date
    ]
    closed_today.sort(key=lambda item: item["closed_at"])
    consecutive = 0
    for item in reversed(closed_today):
        if float(item.get("pnl") or 0.0) < 0:
            consecutive += 1
        else:
            break
    daily_pnl = sum(float(item.get("pnl") or 0.0) for item in closed_today)
    latest_loss_at = next((item["closed_at"] for item in reversed(closed_today) if float(item.get("pnl") or 0.0) < 0), None)
    return {
        "session_date": target_date,
        "realized_pnl": round(daily_pnl, 2),
        "realized_loss": round(max(0.0, -daily_pnl), 2),
        "closed_trades": len(closed_today),
        "consecutive_losses": consecutive,
        "latest_loss_at": latest_loss_at.isoformat() if isinstance(latest_loss_at, datetime) else None,
    }


def _intraday_execution_risk_gate(
    raw: dict[str, Any],
    *,
    legs: list[dict[str, Any]],
    dry_run: bool,
    session_date: str | None = None,
) -> dict[str, Any]:
    cfg = _intraday_execution_risk_config(raw)
    buy_entry = any(_normalize_order_side_text(leg.get("side")) == "buy" for leg in legs if isinstance(leg, dict))
    detail: dict[str, Any] = {"enabled": bool(cfg["enabled"]), "blocked": False, "blocks": [], "dry_run": bool(dry_run)}
    if not cfg["enabled"] or not buy_entry:
        return detail
    state = _intraday_execution_risk_state(raw, session_date=session_date)
    detail.update({"config": cfg, "state": state})
    if cfg["max_realized_loss"] > 0 and state["realized_loss"] >= cfg["max_realized_loss"]:
        detail["blocks"].append("daily_realized_loss_limit")
    if cfg["max_consecutive_losses"] > 0 and state["consecutive_losses"] >= cfg["max_consecutive_losses"]:
        detail["blocks"].append("consecutive_loss_limit")
    latest = _execution_row_datetime({"at": state.get("latest_loss_at")})
    if latest is not None and cfg["loss_cooldown_minutes"] > 0:
        elapsed = (datetime.now(timezone.utc) - latest.astimezone(timezone.utc)).total_seconds() / 60.0
        detail["cooldown_elapsed_minutes"] = round(max(0.0, elapsed), 2)
        if elapsed < cfg["loss_cooldown_minutes"]:
            detail["blocks"].append("loss_cooldown_active")
    detail["blocked"] = bool(detail["blocks"] and not dry_run)
    return detail


def _is_stock_options_intraday_mode(raw: dict[str, Any] | None = None) -> bool:
    # Both 0DTE and 1DTE submit short-lived option orders. They must use the
    # same post-submit fill reconciliation before a strategy can manage risk.
    if _WORKER_INSTANCE in {"0dte", "1dte"}:
        return True
    return bool(isinstance(raw, dict) and raw.get("stock_options_mode"))


def _to_float_or_none(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        f = float(v)
        if math.isfinite(f):
            return f
    except Exception:
        return None
    return None


def _to_int_or_none(v: Any) -> int | None:
    if v is None or v == "":
        return None
    try:
        return int(float(v))
    except Exception:
        return None


def _first_nested_value(obj: Any, keys: tuple[str, ...], *, max_depth: int = 4) -> Any:
    want = {str(k).lower() for k in keys}
    seen: set[int] = set()

    def walk(x: Any, depth: int) -> Any:
        if depth > max_depth:
            return None
        if isinstance(x, dict):
            ident = id(x)
            if ident in seen:
                return None
            seen.add(ident)
            for k, v in x.items():
                if str(k).lower() in want:
                    return v
            for v in x.values():
                found = walk(v, depth + 1)
                if found is not None:
                    return found
        elif isinstance(x, list):
            for v in x[:20]:
                found = walk(v, depth + 1)
                if found is not None:
                    return found
        return None

    return walk(obj, 0)


def _first_nested_float(obj: Any, keys: tuple[str, ...]) -> float | None:
    return _to_float_or_none(_first_nested_value(obj, keys))


def _first_nested_int(obj: Any, keys: tuple[str, ...]) -> int | None:
    return _to_int_or_none(_first_nested_value(obj, keys))


def _copy_execution_fill_metadata(
    source: Any,
    out: dict[str, Any],
    *,
    fallback_at: str | None = None,
    default_currency: bool = False,
) -> dict[str, Any]:
    """Preserve broker fill metadata when an order becomes a ledger row.

    The broker SDK has used several spellings for the same values over time.
    Keep the canonical names in the durable ledger while retaining the raw
    values in a lossless-enough scalar form for the daily archive.  A missing
    fee is deliberately left missing; this helper never turns it into zero.
    """
    row = source if isinstance(source, dict) else {}

    def first(names: tuple[str, ...]) -> tuple[str | None, Any]:
        for name in names:
            value = row.get(name)
            if value not in (None, ""):
                return name, value
        # Broker SDK order objects sometimes expose fill metadata only inside
        # their raw/detail payload. Preserve it before falling back to an
        # observed ledger timestamp or an order-id identity.
        nested = _first_nested_value(row, tuple(names))
        if nested not in (None, ""):
            return names[0] if names else None, nested
        return None, None

    key, value = first(("execution_id", "executionId", "exec_id", "execId"))
    if value not in (None, ""):
        out["execution_id"] = str(value).strip()
        out["execution_id_source"] = "broker"
    key, value = first(("fill_id", "fillId", "deal_id", "dealId", "trade_id", "tradeId"))
    if value not in (None, ""):
        out["fill_id"] = str(value).strip()
        out["fill_id_source"] = "broker"

    key, value = first(("filled_at", "executed_at", "execution_time", "fill_time", "trade_done_at"))
    if value not in (None, ""):
        out["filled_at"] = value
        out["filled_at_source"] = "broker"
    elif fallback_at and not out.get("filled_at"):
        out["filled_at"] = fallback_at
        out["filled_at_source"] = "ledger_observed_at"

    key, value = first(
        (
            "filled_quantity",
            "filled_qty",
            "executed_quantity",
            "executed_qty",
            "dealt_quantity",
            "dealt_qty",
            "filledQuantity",
            "filledQty",
            "dealQuantity",
        )
    )
    quantity = _to_int_or_none(value)
    if quantity is not None and quantity > 0:
        out["filled_quantity"] = int(quantity)

    key, value = first(
        (
            "avg_fill_price",
            "average_fill_price",
            "executed_price",
            "dealt_avg_price",
            "filled_price",
            "filledPrice",
            "avgFilledPrice",
            "dealAvgPrice",
        )
    )
    avg_price = _to_float_or_none(value)
    if avg_price is not None and avg_price > 0:
        out["avg_fill_price"] = float(avg_price)

    key, value = first(
        (
            "fee_amount",
            "fee_usd",
            "total_fee",
            "total_fees",
            "fee",
            "fees",
            "commission",
            "commission_fee",
        )
    )
    fee = _to_float_or_none(value)
    if fee is not None:
        out["fee_amount"] = float(fee)
        # Keep a short alias for older readers.  It is still a reported fee,
        # never an estimated zero when the source omitted fees.
        out["fee"] = float(fee)

    key, value = first(("fee_currency", "feeCurrency", "commission_currency", "commissionCurrency"))
    if value not in (None, ""):
        out["fee_currency"] = str(value).strip().upper()
    key, value = first(("currency", "settlement_currency", "currency_code", "currencyCode"))
    if value not in (None, ""):
        out["currency"] = str(value).strip().upper()
        out["currency_source"] = "broker"
    elif default_currency:
        out["currency"] = "USD"
        out["currency_source"] = "qqq_usd_default"
    key, value = first(("fee_status", "feeStatus"))
    if value not in (None, ""):
        out["fee_status"] = str(value).strip().lower()
    return out


def _hhmm_or_default(value: Any, default: str) -> str:
    s = str(value or "").strip()
    return s or default


def _hhmm_minutes_or_none(value: Any) -> int | None:
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(value or ""))
    if not m:
        return None
    hh = int(m.group(1))
    mm = int(m.group(2))
    if hh < 0 or hh > 23 or mm < 0 or mm > 59:
        return None
    return hh * 60 + mm


def _max_hhmm(values: list[str], default: str) -> str:
    best = default
    best_min = _hhmm_minutes_or_none(default) or -1
    for value in values:
        cur = _hhmm_minutes_or_none(value)
        if cur is not None and cur >= best_min:
            best = value
            best_min = cur
    return best


def _strategy_timing_hhmm_from_dict(strategy: dict[str, Any]) -> tuple[str, str]:
    if not isinstance(strategy, dict) or not strategy:
        return "15:00", "12:00"
    variant = _normal_strategy_variant(strategy.get("strategy_variant"))

    def for_variant(v: str) -> tuple[str, str]:
        effective = dict(strategy)
        overrides = strategy.get("multi_strategy_strategy_configs")
        if isinstance(overrides, dict) and isinstance(overrides.get(v), dict):
            effective.update(overrides[v])
        if v in {"reaction_zone", "reaction_zone_pro"}:
            return (
                _hhmm_or_default(effective.get("reaction_zone_entry_end_hhmm_et"), "15:30"),
                _hhmm_or_default(effective.get("reaction_zone_force_close_hhmm_et"), "15:45"),
            )
        if v == "gamma_scalping":
            return (
                _hhmm_or_default(effective.get("gamma_entry_end_hhmm_et"), "10:00"),
                _hhmm_or_default(effective.get("gamma_force_close_hhmm_et"), "14:00"),
            )
        if v == "gamma_pro":
            return (
                _hhmm_or_default(effective.get("gamma_pro_entry_end_hhmm_et"), "15:30"),
                _hhmm_or_default(effective.get("gamma_pro_force_close_hhmm_et"), "15:45"),
            )
        if v == "opening_orb_retest_pro":
            return (
                _hhmm_or_default(effective.get("orb_retest_entry_end_hhmm_et"), "10:15"),
                _hhmm_or_default(effective.get("orb_retest_force_close_hhmm_et"), "15:45"),
            )
        return (
            _hhmm_or_default(effective.get("strangle_entry_end_hhmm_et"), "10:00"),
            _hhmm_or_default(effective.get("strangle_force_close_hhmm_et"), "12:00"),
        )

    if variant == "multi_strategy":
        raw = strategy.get("multi_strategy_variants") or ",".join(_MULTI_STRATEGY_DEFAULT_VARIANTS)
        parts = [x.strip().lower() for x in str(raw).replace(";", ",").replace("|", ",").split(",") if x.strip()]
        timings = [for_variant(x) for x in parts] or [for_variant("reaction_zone_pro")]
        return (
            _max_hhmm([x[0] for x in timings], "15:30"),
            _max_hhmm([x[1] for x in timings], "15:45"),
        )
    return for_variant(variant)


def _strategy_timing_hhmm_from_cfg(cfg: Qqq0dteConfig) -> tuple[str, str]:
    try:
        strategy = cfg.to_dict()
    except Exception:
        strategy = {}
    return _strategy_timing_hhmm_from_dict(strategy)


def _intraday_safety_config(raw: dict[str, Any] | None = None) -> dict[str, Any]:
    src = raw.get("intraday_safety") if isinstance(raw, dict) and isinstance(raw.get("intraday_safety"), dict) else {}
    strategy = raw.get("strategy_config") if isinstance(raw, dict) and isinstance(raw.get("strategy_config"), dict) else {}
    entry_end, force_close = _strategy_timing_hhmm_from_dict(strategy)
    out: dict[str, Any] = {
        "enabled": True,
        "max_bid_ask_spread_pct": 0.18,
        # Avoid turning an otherwise valid signal into a late chase after the
        # quote moves materially between contract resolution and submission.
        "max_entry_price_drift_pct": 0.08,
        "min_bid": 0.01,
        "min_ask": 0.01,
        "min_mid": 0.03,
        "min_volume": 0,
        "min_open_interest": 0,
        "require_bid": True,
        "require_entry_depth_size": False,
        "latest_entry_hhmm_et": entry_end,
        "force_close_hhmm_et": force_close,
        "block_entry_when_unmanaged_positions": True,
        "block_market_order": True,
        "post_entry_check_delay_seconds": 1.0,
        "cancel_open_entry_orders_after_submit": True,
        "auto_clear_zero_fill_single_leg": True,
        "post_cancel_confirm_seconds": 1.0,
        "cancel_active_orders_at_force_close": True,
        # Exit orders are protected by a cancel/reprice watchdog. It uses
        # marketable limit orders and never falls back to an unbounded market order.
        "exit_order_watchdog_enabled": True,
        "exit_order_timeout_seconds": 8.0,
        "exit_order_cancel_confirm_seconds": 1.5,
        "exit_order_max_reprices": 3,
        "exit_order_reprice_ticks": 1,
    }
    if isinstance(src, dict):
        out.update(src)
    out["enabled"] = bool(out.get("enabled", True))
    out["block_entry_when_unmanaged_positions"] = bool(out.get("block_entry_when_unmanaged_positions", True))
    out["block_market_order"] = bool(out.get("block_market_order", True))
    out["require_entry_depth_size"] = bool(out.get("require_entry_depth_size", False))
    out["cancel_open_entry_orders_after_submit"] = bool(out.get("cancel_open_entry_orders_after_submit", True))
    out["auto_clear_zero_fill_single_leg"] = bool(out.get("auto_clear_zero_fill_single_leg", True))
    try:
        out["post_cancel_confirm_seconds"] = max(0.0, min(5.0, float(out.get("post_cancel_confirm_seconds", 1.0) or 0.0)))
    except Exception:
        out["post_cancel_confirm_seconds"] = 1.0
    out["cancel_active_orders_at_force_close"] = bool(out.get("cancel_active_orders_at_force_close", True))
    out["exit_order_watchdog_enabled"] = bool(out.get("exit_order_watchdog_enabled", True))
    for key, default, low, high in (
        ("exit_order_timeout_seconds", 8.0, 2.0, 120.0),
        ("exit_order_cancel_confirm_seconds", 1.5, 0.0, 5.0),
        ("exit_order_max_reprices", 3, 0, 10),
        ("exit_order_reprice_ticks", 1, 0, 10),
    ):
        try:
            value = float(out.get(key, default) or default)
        except Exception:
            value = float(default)
        value = max(float(low), min(float(high), value))
        out[key] = int(value) if key.endswith(("_reprices", "_ticks")) else value
    try:
        out["max_entry_price_drift_pct"] = max(0.0, min(1.0, float(out.get("max_entry_price_drift_pct", 0.08) or 0.08)))
    except Exception:
        out["max_entry_price_drift_pct"] = 0.08
    return out


def _option_quote_quality_from_resolve(res: dict[str, Any], *, leg_price: float | None = None) -> dict[str, Any]:
    entry_depth = res.get("entry_depth") if isinstance(res, dict) else None
    depth_required = bool(res.get("entry_depth_required")) if isinstance(res, dict) else False
    if depth_required:
        snapshot = entry_depth if isinstance(entry_depth, dict) else {}
        bid = _to_float_or_none(snapshot.get("bid"))
        ask = _to_float_or_none(snapshot.get("ask"))
        complete = bool(snapshot.get("complete")) and bid is not None and bid > 0 and ask is not None and ask > 0
        mid = (bid + ask) / 2.0 if complete else None
        spread_pct = (ask - bid) / mid if complete and mid and mid > 0 else None
        return {
            "bid": bid,
            "ask": ask,
            "last": None,
            "mid": mid,
            "spread_pct": spread_pct,
            "volume": _first_nested_int(res, ("volume", "vol", "trade_volume")),
            "open_interest": _first_nested_int(res, ("open_interest", "openinterest", "oi")),
            "full_depth_required": True,
            "full_depth_confirmed": complete,
            "depth_source": snapshot.get("source") or "none",
        }
    bid = _first_nested_float(res, ("bid", "bid_price", "bidprice", "best_bid", "bestbid", "bid1", "bid_1"))
    ask = _first_nested_float(res, ("ask", "ask_price", "askprice", "best_ask", "bestask", "ask1", "ask_1"))
    last = _first_nested_float(res, ("last", "last_done", "lastdone", "latest_price", "price"))
    src = str(res.get("suggested_limit_price_source") or "").strip().lower() if isinstance(res, dict) else ""
    suggested = _to_float_or_none(res.get("suggested_limit_price")) if isinstance(res, dict) else None
    if suggested is None and isinstance(res, dict):
        suggested = _to_float_or_none(res.get("suggested_limit_price_per_share"))
    if ask is None and suggested is not None and suggested > 0 and "ask" in src:
        ask = float(suggested)
    if bid is None and suggested is not None and suggested > 0 and "bid" in src:
        bid = float(suggested)
    mid: float | None = None
    if bid is not None and bid > 0 and ask is not None and ask > 0:
        mid = (bid + ask) / 2.0
    elif leg_price is not None and leg_price > 0:
        mid = float(leg_price)
    elif ask is not None and ask > 0:
        mid = float(ask)
    elif last is not None and last > 0:
        mid = float(last)
    spread_pct: float | None = None
    if bid is not None and bid > 0 and ask is not None and ask > 0 and mid and mid > 0:
        spread_pct = (ask - bid) / mid
    return {
        "bid": bid,
        "ask": ask,
        "last": last,
        "mid": mid,
        "spread_pct": spread_pct,
        "volume": _first_nested_int(res, ("volume", "vol", "trade_volume")),
        "open_interest": _first_nested_int(res, ("open_interest", "openinterest", "oi")),
        "full_depth_required": False,
        "full_depth_confirmed": False,
        "depth_source": None,
    }


def _validate_intraday_option_quote_quality(
    *,
    raw: dict[str, Any],
    resolve_response: dict[str, Any],
    leg: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    if not _is_stock_options_intraday_mode(raw):
        return True, {"enabled": False}
    cfg = _intraday_safety_config(raw)
    if not bool(cfg.get("enabled", True)):
        return True, {"enabled": False}
    side = _normalize_order_side_text(leg.get("side"))
    if side != "buy":
        return True, {"enabled": True, "skipped": "not_buy_entry"}
    price = _to_float_or_none(leg.get("price")) or 0.0
    quote = _option_quote_quality_from_resolve(resolve_response, leg_price=price)
    blocks: list[str] = []
    bid = quote.get("bid")
    ask = quote.get("ask")
    mid = quote.get("mid")
    spread_pct = quote.get("spread_pct")
    if bool(quote.get("full_depth_required")) and not bool(quote.get("full_depth_confirmed")):
        blocks.append("fresh_depth_bid_ask_unavailable")
    if bool(cfg.get("block_market_order", True)) and price <= 0:
        blocks.append("limit_price_missing")
    if bool(cfg.get("require_bid", True)) and (bid is None or float(bid) < float(cfg.get("min_bid") or 0.0)):
        blocks.append("bid_unavailable")
    if ask is None or float(ask) < float(cfg.get("min_ask") or 0.0):
        blocks.append("ask_unavailable")
    if bid is not None and ask is not None and float(ask) < float(bid):
        blocks.append("crossed_bid_ask")
    if mid is None or float(mid) < float(cfg.get("min_mid") or 0.0):
        blocks.append("mid_too_low")
    if spread_pct is not None and float(spread_pct) > float(cfg.get("max_bid_ask_spread_pct") or 1.0):
        blocks.append("bid_ask_spread_too_wide")
    vol = quote.get("volume")
    min_vol = int(float(cfg.get("min_volume") or 0) or 0)
    if min_vol > 0:
        if vol is None:
            blocks.append("volume_unavailable")
        elif int(vol) < min_vol:
            blocks.append("volume_too_low")
    oi = quote.get("open_interest")
    min_oi = int(float(cfg.get("min_open_interest") or 0) or 0)
    if min_oi > 0:
        if oi is None:
            blocks.append("open_interest_unavailable")
        elif int(oi) < min_oi:
            blocks.append("open_interest_too_low")
    detail = {
        "enabled": True,
        "symbol": str(leg.get("symbol") or "").strip().upper(),
        "side": side,
        "price": price,
        "quote": quote,
        "thresholds": {
            "max_bid_ask_spread_pct": float(cfg.get("max_bid_ask_spread_pct") or 0.0),
            "min_bid": float(cfg.get("min_bid") or 0.0),
            "min_ask": float(cfg.get("min_ask") or 0.0),
            "min_mid": float(cfg.get("min_mid") or 0.0),
            "min_volume": min_vol,
            "min_open_interest": min_oi,
        },
        "blocks": blocks,
    }
    return len(blocks) == 0, detail


def _execution_ledger_path() -> str:
    return DECISION_TAIL_FILE.replace("decision_tail", "execution_ledger")


def _iter_execution_legs_from_detail(detail: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if not isinstance(detail, dict):
        return out
    order = detail.get("order")
    if not isinstance(order, dict):
        return out
    mode = str(order.get("mode") or "").strip().lower()
    if mode == "single_leg":
        leg = order.get("order")
        if isinstance(leg, dict):
            out.append(leg)
        return out
    if mode != "multi_leg":
        return out
    result = order.get("result")
    if not isinstance(result, dict):
        return out
    legs = result.get("legs_submitted")
    if not isinstance(legs, list):
        return out
    for leg in legs:
        if isinstance(leg, dict):
            out.append(leg)
    return out


def _normalize_execution_ledger_row(leg: dict[str, Any], *, ts: int, at_iso: str | None = None) -> dict[str, Any] | None:
    oid = str(leg.get("order_id") or "").strip()
    sym = str(leg.get("symbol") or "").strip().upper()
    side = _normalize_order_side_text(leg.get("side"))
    qty = max(0, int(float(leg.get("contracts") or 0) or 0))
    try:
        px = float(leg.get("price") or 0.0)
    except Exception:
        px = 0.0
    ts_i = int(ts or 0)
    if ts_i <= 0:
        ts_i = int(datetime.now(timezone.utc).timestamp())
    if not oid or not sym or side not in {"buy", "sell"} or qty <= 0 or px <= 0:
        return None
    out = {
        "at": str(at_iso or datetime.now(timezone.utc).isoformat()),
        "order_id": oid,
        "symbol": sym,
        "side": side,
        "contracts": qty,
        "price": px,
        "ts": ts_i,
    }
    _copy_execution_fill_metadata(leg, out)
    for key in (
        "position_group_id",
        "combo_mode",
        "opportunity_id",
        "opportunity_slot_id",
        "market_slot_id",
        "market_snapshot_id",
        "parent_opportunity_id",
        "entry_opportunity_id",
    ):
        val = str(leg.get(key) or "").strip()
        if val:
            out[key] = val
    return out


def _position_group_id_for_legs(legs: list[dict[str, Any]], *, mode_name: str = "") -> str:
    parts = [str(mode_name or "combo").strip().lower()]
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        parts.append(str(leg.get("symbol") or "").strip().upper())
        parts.append(_normalize_order_side_text(leg.get("side")))
        parts.append(str(max(0, int(float(leg.get("contracts") or 0) or 0))))
    parts.append(str(int(time.time() * 1000)))
    digest = hashlib.sha1("|".join(parts).encode("utf-8", errors="ignore")).hexdigest()[:12]
    return f"{str(mode_name or 'combo').strip().lower() or 'combo'}-{digest}"


def _combo_state_from_ledger(raw: dict[str, Any] | None = None, limit: int = 12) -> dict[str, Any]:
    groups: dict[str, dict[str, Any]] = {}
    for row in _load_execution_ledger_rows():
        if not isinstance(row, dict):
            continue
        if not _ledger_row_matches_worker_context(row, raw):
            continue
        gid = str(row.get("position_group_id") or "").strip()
        if not gid:
            continue
        group = groups.setdefault(
            gid,
            {
                "position_group_id": gid,
                "mode": row.get("combo_mode") or row.get("mode"),
                "opened_at": row.get("at"),
                "symbols": set(),
                "buy_contracts": 0,
                "sell_contracts": 0,
                "net_debit": 0.0,
            },
        )
        sym = str(row.get("symbol") or "").strip().upper()
        if sym:
            group["symbols"].add(sym)
        qty = max(0, int(float(row.get("contracts") or 0) or 0))
        px = _to_float_or_none(row.get("price")) or 0.0
        if _normalize_order_side_text(row.get("side")) == "buy":
            group["buy_contracts"] += qty
            group["net_debit"] += qty * px * 100.0
        elif _normalize_order_side_text(row.get("side")) == "sell":
            group["sell_contracts"] += qty
            group["net_debit"] -= qty * px * 100.0
    out = []
    for group in groups.values():
        symbols = sorted(str(x) for x in group.pop("symbols", set()))
        open_contracts = max(0, int(group.get("buy_contracts") or 0) - int(group.get("sell_contracts") or 0))
        out.append({**group, "symbols": symbols, "open_contracts": open_contracts, "net_debit": round(float(group.get("net_debit") or 0.0), 2)})
    out.sort(key=lambda x: str(x.get("opened_at") or ""), reverse=True)
    active = [x for x in out if int(x.get("open_contracts") or 0) > 0]
    return {"recent": out[: max(1, min(int(limit or 12), 50))], "active": active, "active_count": len(active)}


@contextmanager
def _execution_opportunity_context(fields: dict[str, Any] | None):
    """Temporarily tag ledger writes initiated by a single strategy attempt."""
    previous = getattr(_EXECUTION_OPPORTUNITY_CONTEXT, "fields", None)
    _EXECUTION_OPPORTUNITY_CONTEXT.fields = {
        key: value
        for key, value in (fields or {}).items()
        if key in {
            "opportunity_id",
            "opportunity_slot_id",
            "market_slot_id",
            "market_snapshot_id",
            "parent_opportunity_id",
            "entry_opportunity_id",
        }
        and value not in (None, "")
    }
    try:
        yield
    finally:
        _EXECUTION_OPPORTUNITY_CONTEXT.fields = previous


def _position_opportunity_metadata(open_live: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(open_live, dict):
        return {}
    result = {
        key: open_live[key]
        for key in ("opportunity_id", "opportunity_slot_id", "market_slot_id", "market_snapshot_id")
        if open_live.get(key) not in (None, "")
    }
    if result.get("opportunity_id"):
        # Keep the entry lifecycle anchor even when the broker reconciliation
        # row carries a fresh exit event opportunity ID.
        result["entry_opportunity_id"] = result["opportunity_id"]
    return result


def _append_execution_ledger_rows(rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    context = getattr(_EXECUTION_OPPORTUNITY_CONTEXT, "fields", None)
    context = context if isinstance(context, dict) else {}
    path = _execution_ledger_path()
    parent = os.path.dirname(path)
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                payload = dict(row)
                for key, value in context.items():
                    payload.setdefault(key, value)
                f.write(json.dumps(payload, ensure_ascii=False, default=str))
                f.write("\n")
    except Exception:
        return


def _append_execution_ledger_from_detail(
    detail: dict[str, Any],
    *,
    at: datetime | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    detail = dict(detail) if isinstance(detail, dict) else {}
    for key, value in (metadata or {}).items():
        if value not in (None, "") and detail.get(key) in (None, ""):
            detail[key] = value
    when = at if isinstance(at, datetime) else datetime.now(timezone.utc)
    ts = int(when.timestamp())
    at_iso = when.isoformat()
    rows: list[dict[str, Any]] = []
    detail_meta = {
        key: detail.get(key)
        for key in (
            "reason",
            "close_reason",
            "exit_reason",
            "strategy_variant",
            "entry_strategy_variant",
            "opportunity_id",
            "opportunity_slot_id",
            "market_slot_id",
            "market_snapshot_id",
            "parent_opportunity_id",
            "entry_opportunity_id",
        )
        if isinstance(detail, dict) and detail.get(key) not in (None, "")
    }
    order = detail.get("order") if isinstance(detail, dict) else None
    order = order if isinstance(order, dict) else {}
    quote_diag: dict[str, Any] = {}
    for refresh_key in ("entry_depth_refresh", "quote_price_refresh"):
        refresh = order.get(refresh_key)
        if not isinstance(refresh, dict):
            continue
        updated = refresh.get("updated")
        if not isinstance(updated, list) or not updated or not isinstance(updated[0], dict):
            continue
        first = updated[0]
        depth = first.get("depth") if isinstance(first.get("depth"), dict) else first
        for source_key, target_key in (
            ("bid", "quote_bid"),
            ("ask", "quote_ask"),
            ("last", "quote_last"),
            ("spread_pct", "quote_spread_pct"),
            ("age_seconds", "quote_age_seconds"),
            ("source", "quote_source"),
            ("old_price", "entry_price_before_refresh"),
            ("new_price", "entry_price_after_refresh"),
            ("price_drift_pct", "entry_price_drift_pct"),
        ):
            value = first.get(source_key)
            if value is None:
                value = depth.get(source_key)
            if value not in (None, ""):
                quote_diag[target_key] = value
        if quote_diag:
            break
    detail_meta.update(quote_diag)
    order = detail.get("order") if isinstance(detail, dict) else None
    reconciled = order.get("reconciled_ledger_rows") if isinstance(order, dict) else None
    if isinstance(reconciled, list) and reconciled:
        for item in reconciled:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            for key, value in detail_meta.items():
                row.setdefault(key, value)
            if not str(row.get("at") or "").strip():
                row["at"] = at_iso
            if not _to_int_or_none(row.get("ts")):
                row["ts"] = ts
            row.update(_worker_account_context())
            row.update(_strategy_release_fields())
            norm = _normalize_execution_ledger_row(row, ts=int(row.get("ts") or ts), at_iso=str(row.get("at") or at_iso))
            if norm is not None:
                norm.update({k: v for k, v in row.items() if k not in norm})
                rows.append(norm)
        _append_execution_ledger_rows(rows)
        return
    for leg in _iter_execution_legs_from_detail(detail):
        leg = {**detail_meta, **leg}
        row = _normalize_execution_ledger_row(leg, ts=ts, at_iso=at_iso)
        if row is not None:
            row.update({k: v for k, v in leg.items() if k not in row})
            row.update(_worker_account_context())
            row.update(_strategy_release_fields())
            rows.append(row)
    _append_execution_ledger_rows(rows)


def _extract_execution_ledger_rows_from_decision_tail() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not os.path.isfile(DECISION_TAIL_FILE):
        return rows
    try:
        with open(DECISION_TAIL_FILE, "r", encoding="utf-8") as f:
            for line in f:
                ln = line.strip()
                if not ln:
                    continue
                try:
                    row = json.loads(ln)
                except Exception:
                    continue
                if not isinstance(row, dict):
                    continue
                action = row.get("action")
                if not isinstance(action, dict) or not bool(action.get("ok", False)):
                    continue
                detail = action.get("detail")
                if not isinstance(detail, dict):
                    continue
                metadata = {
                    key: detail.get(key) or action.get(key)
                    for key in ("reason", "close_reason", "exit_reason", "strategy_variant", "entry_strategy_variant")
                    if detail.get(key) not in (None, "") or action.get(key) not in (None, "")
                }
                ts = _coerce_timestamp_seconds(row.get("at"))
                at_iso = str(row.get("at") or "").strip() or datetime.now(timezone.utc).isoformat()
                for leg in _iter_execution_legs_from_detail(detail):
                    norm = _normalize_execution_ledger_row(leg, ts=ts, at_iso=at_iso)
                    if norm is not None:
                        norm.update(metadata)
                        for key in ("owner_id", "account_id", "broker_provider"):
                            val = row.get(key)
                            if val is None and isinstance(action, dict):
                                val = action.get(key)
                            if val is None and isinstance(detail, dict):
                                val = detail.get(key)
                            if val is not None and str(val).strip():
                                norm[key] = str(val).strip().lower() if key in {"owner_id", "broker_provider"} else str(val).strip()
                        rows.append(norm)
    except Exception:
        return rows
    return rows


def _load_execution_ledger_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen_order_ids: set[str] = set()
    path = _execution_ledger_path()
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    ln = line.strip()
                    if not ln:
                        continue
                    try:
                        row = json.loads(ln)
                    except Exception:
                        continue
                    if not isinstance(row, dict):
                        continue
                    rows.append(row)
                    oid = str(row.get("order_id") or "").strip()
                    if oid:
                        seen_order_ids.add(oid)
        except Exception:
            return []
    missing_rows: list[dict[str, Any]] = []
    for row in _extract_execution_ledger_rows_from_decision_tail():
        oid = str(row.get("order_id") or "").strip()
        if not oid or oid in seen_order_ids:
            continue
        seen_order_ids.add(oid)
        rows.append(row)
        missing_rows.append(row)
    if missing_rows:
        _append_execution_ledger_rows(missing_rows)
    return rows


def _normalize_order_side_text(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if "buy" in s:
        return "buy"
    if "sell" in s:
        return "sell"
    return s


def _coerce_timestamp_seconds(v: Any) -> int:
    if isinstance(v, datetime):
        dt = v if v.tzinfo else v.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    try:
        if v is None or v == "":
            return 0
        if isinstance(v, str):
            s = v.strip()
            if not s:
                return 0
            if "T" in s or s.endswith("Z") or "+" in s:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp())
        return int(float(v))
    except Exception:
        return 0


def _open_position_to_payload(pos: OpenPosition | None) -> dict[str, Any] | None:
    if pos is None:
        return None
    payload = asdict(pos)
    if not isinstance(payload, dict):
        return None
    entry_time = payload.get("entry_time")
    if isinstance(entry_time, datetime):
        payload["entry_time"] = entry_time.isoformat()
    return payload


def _open_position_from_payload(payload: dict[str, Any] | None) -> OpenPosition | None:
    if not isinstance(payload, dict):
        return None
    side = str(payload.get("side") or "").strip().lower()
    if side not in {"long_call", "long_put", "strangle", "double_strangle"}:
        return None
    entry_time_raw = payload.get("entry_time")
    if isinstance(entry_time_raw, datetime):
        entry_time = entry_time_raw
    elif isinstance(entry_time_raw, str) and entry_time_raw.strip():
        try:
            entry_time = datetime.fromisoformat(entry_time_raw.strip())
        except Exception:
            return None
    else:
        return None
    if entry_time.tzinfo is not None:
        entry_time = entry_time.astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
    try:
        return OpenPosition(
            side=side,
            strike=float(payload.get("strike") or 0.0),
            entry_bar_index=int(payload.get("entry_bar_index") or 0),
            entry_time=entry_time,
            entry_px=float(payload.get("entry_px") or 0.0),
            contracts=max(1, int(payload.get("contracts") or 1)),
            entry_strategy_variant=str(payload.get("entry_strategy_variant") or "").strip().lower(),
            entry_strategy_release_id=str(payload.get("entry_strategy_release_id") or "").strip(),
            entry_strategy_config_hash=str(payload.get("entry_strategy_config_hash") or "").strip(),
            entry_underlying_px=float(payload.get("entry_underlying_px") or 0.0),
            peak_return=float(payload.get("peak_return") or 0.0),
            call_strike=float(payload.get("call_strike") or 0.0),
            put_strike=float(payload.get("put_strike") or 0.0),
            call_entry_px=float(payload.get("call_entry_px") or 0.0),
            put_entry_px=float(payload.get("put_entry_px") or 0.0),
            strangle_call_active=bool(payload.get("strangle_call_active", True)),
            strangle_put_active=bool(payload.get("strangle_put_active", True)),
            strangle_original_entry_px=float(payload.get("strangle_original_entry_px") or 0.0),
            strangle_realized_exit_px=float(payload.get("strangle_realized_exit_px") or 0.0),
            call_strikes_otm=int(payload.get("call_strikes_otm") or 0),
            put_strikes_otm=int(payload.get("put_strikes_otm") or 0),
            double_strangle_legs=payload.get("double_strangle_legs") if isinstance(payload.get("double_strangle_legs"), dict) else {},
        )
    except Exception:
        return None


def _stamp_position_release(pos: OpenPosition | None, *, release: dict[str, Any] | None = None) -> None:
    if pos is None:
        return
    source = release if isinstance(release, dict) else _ACTIVE_STRATEGY_RELEASE
    if not str(getattr(pos, "entry_strategy_release_id", "") or "").strip():
        pos.entry_strategy_release_id = str(source.get("release_id") or source.get("approval_id") or "").strip()
    if not str(getattr(pos, "entry_strategy_config_hash", "") or "").strip():
        pos.entry_strategy_config_hash = str(source.get("config_hash") or "").strip()


def _required_open_symbols(open_live: dict[str, Any] | None, pos: OpenPosition | None = None) -> list[str]:
    if not isinstance(open_live, dict):
        return []
    mode = str(open_live.get("mode") or "").strip().lower()
    if mode == "strangle":
        out: list[str] = []
        call_on = True if pos is None else bool(getattr(pos, "strangle_call_active", True))
        put_on = True if pos is None else bool(getattr(pos, "strangle_put_active", True))
        if call_on:
            cs = str(open_live.get("call_symbol") or "").strip().upper()
            if cs:
                out.append(cs)
        if put_on:
            ps = str(open_live.get("put_symbol") or "").strip().upper()
            if ps:
                out.append(ps)
        return out
    if mode == "double_strangle":
        leg_symbols = open_live.get("leg_symbols")
        if not isinstance(leg_symbols, dict):
            return []
        active_keys = set(DOUBLE_STRANGLE_LEG_KEYS)
        if pos is not None and str(getattr(pos, "side", "") or "") == "double_strangle":
            legs = getattr(pos, "double_strangle_legs", None)
            if isinstance(legs, dict):
                active_keys = {
                    str(k)
                    for k, leg in legs.items()
                    if str(k) in DOUBLE_STRANGLE_LEG_KEYS and isinstance(leg, dict) and bool(leg.get("active", True))
                }
        out = []
        for key in DOUBLE_STRANGLE_LEG_KEYS:
            if key not in active_keys:
                continue
            sym = str(leg_symbols.get(key) or "").strip().upper()
            if sym:
                out.append(sym)
        return out
    sym = str(open_live.get("symbol") or "").strip().upper()
    return [sym] if sym else []


def _worker_unclosed_lots_from_ledger(
    *,
    symbol: str,
    expiry_date: str | None = None,
    raw: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    ledger_rows = _load_execution_ledger_rows()
    lots: dict[str, deque[dict[str, Any]]] = defaultdict(deque)
    qsym = str(symbol or "").strip().upper().replace(".US", "")
    exp = str(expiry_date or "").strip()
    for row in sorted(ledger_rows, key=lambda x: int(_coerce_timestamp_seconds(x.get("ts") or x.get("at")))):
        if not _ledger_row_matches_worker_context(row, raw):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        meta = _parse_option_symbol_meta(sym)
        if not meta or meta.get("underlying") != qsym:
            continue
        if exp and str(meta.get("expiry_date") or "") != exp:
            continue
        side = _normalize_order_side_text(row.get("side"))
        qty = max(0, int(float(row.get("contracts") or 0) or 0))
        try:
            px = float(row.get("price") or 0.0)
        except Exception:
            px = 0.0
        ts = _coerce_timestamp_seconds(row.get("ts") or row.get("at"))
        if qty <= 0 or px <= 0 or side not in {"buy", "sell"} or ts <= 0:
            continue
        if side == "buy":
            lots[sym].append({
                "qty": qty,
                "price": px,
                "ts": ts,
                "entry_strategy_release_id": row.get("strategy_release_release_id") or row.get("strategy_release_approval_id"),
                "entry_strategy_config_hash": row.get("strategy_release_config_hash"),
                **meta,
            })
            continue
        remain = qty
        while remain > 0 and lots[sym]:
            lot = lots[sym][0]
            matched = min(remain, int(lot["qty"]))
            lot["qty"] = int(lot["qty"]) - matched
            remain -= matched
            if int(lot["qty"]) <= 0:
                lots[sym].popleft()

    out: dict[str, dict[str, Any]] = {}
    for sym, remaining_lots in lots.items():
        qty = 0
        weighted_cost = 0.0
        earliest_ts = 0
        meta: dict[str, Any] = {}
        release_meta: dict[str, Any] = {}
        for lot in remaining_lots:
            q = max(0, int(lot.get("qty") or 0))
            if q <= 0:
                continue
            qty += q
            weighted_cost += q * float(lot.get("price") or 0.0)
            ts = int(lot.get("ts") or 0)
            if earliest_ts <= 0 or (ts > 0 and ts < earliest_ts):
                earliest_ts = ts
            meta = {k: lot.get(k) for k in ("symbol", "underlying", "expiry_date", "right", "strike")}
            release_meta = {k: lot.get(k) for k in ("entry_strategy_release_id", "entry_strategy_config_hash") if lot.get(k)}
        if qty > 0:
            out[sym] = {
                **meta,
                "symbol": sym,
                "quantity": qty,
                "entry_px": weighted_cost / max(qty, 1) if weighted_cost > 0 else 0.0,
                "entry_ts": earliest_ts,
                **release_meta,
            }
    return out


def _broker_qty_by_symbol(positions: list[dict[str, Any]]) -> dict[str, int]:
    return broker_option_qty_by_symbol(positions)


def _broker_qty_for_symbol(positions: list[dict[str, Any]], symbol: str) -> int:
    return int(broker_option_qty_by_symbol(positions).get(option_symbol_key(symbol)) or 0)


def _manual_close_detected_detail(legs: list[dict[str, Any]], positions: list[dict[str, Any]]) -> dict[str, Any]:
    qty_by_symbol = broker_option_qty_by_symbol(positions)
    details: list[dict[str, Any]] = []
    for leg in legs:
        sym = option_symbol_key(leg.get("symbol"))
        try:
            requested = max(0, int(float(leg.get("contracts") or 0) or 0))
        except Exception:
            requested = 0
        broker_qty = int(qty_by_symbol.get(sym) or 0)
        if requested > 0 and broker_qty < requested:
            details.append(
                {
                    "symbol": sym,
                    "requested_contracts": requested,
                    "broker_quantity": broker_qty,
                    "missing_contracts": requested - broker_qty,
                }
            )
    return {
        "step": "preflight_option_sell_position_guard",
        "error": "manual_close_detected_or_position_insufficient",
        "details": details,
        **_worker_account_context(None),
    }


def _preflight_sell_legs_against_broker_positions(
    legs: list[dict[str, Any]],
    raw: dict[str, Any],
    *,
    dry_run: bool = False,
) -> tuple[bool, dict[str, Any]]:
    if dry_run:
        return True, {"positions_checked": False, "reason": "dry_run_simulated_position"}
    positions, err = _api_get_option_positions_checked(raw)
    if positions is None:
        return False, {
            "step": "preflight_option_sell_position_guard",
            "error": "positions_api_unavailable",
            "reason": err or "positions_api_unavailable",
            **_worker_account_context(raw),
        }
    guard = validate_option_sell_covered(legs=legs, positions=positions, allow_same_order_spread_cover=False)
    if guard.get("blocked"):
        detail = _manual_close_detected_detail(legs, positions)
        detail["guard"] = guard
        return False, detail
    return True, {"positions_checked": True}


def _symbols_underlying(symbols: list[str]) -> set[str]:
    out: set[str] = set()
    for sym in symbols:
        meta = _parse_option_symbol_meta(sym)
        if meta and meta.get("underlying"):
            out.add(str(meta.get("underlying") or "").strip().upper())
    return out


def _position_symbol(row: dict[str, Any]) -> str:
    return str(row.get("symbol") or row.get("option_symbol") or "").strip().upper()


def _position_underlying(row: dict[str, Any]) -> str:
    direct = str(row.get("underlying") or row.get("underlying_symbol") or "").strip().upper().replace(".US", "")
    if direct:
        return direct
    meta = _parse_option_symbol_meta(_position_symbol(row))
    return str((meta or {}).get("underlying") or "").strip().upper()


def _managed_option_symbols_for_underlying(
    *,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
    open_live: dict[str, Any] | None,
    session: Qqq0dteLiveSession | None = None,
) -> set[str]:
    qsym = str(symbol or "").strip().upper().replace(".US", "")
    managed = set(_open_live_symbols(open_live))
    try:
        pos = session.open_position() if isinstance(session, Qqq0dteLiveSession) else None
        for sym in _required_open_symbols(open_live, pos):
            if sym:
                managed.add(str(sym).strip().upper())
    except Exception:
        pass
    try:
        expiry = _expiry_for_resolve(raw, cfg, underlying=symbol)
        lots = _worker_unclosed_lots_from_ledger(symbol=symbol, expiry_date=expiry, raw=raw)
        managed.update(str(x).strip().upper() for x in lots.keys() if str(x).strip())
    except Exception:
        pass
    return {
        sym
        for sym in managed
        if (_parse_option_symbol_meta(sym) or {}).get("underlying") == qsym
    }


def _intraday_unmanaged_position_entry_guard(
    *,
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
) -> dict[str, Any] | None:
    if not _is_stock_options_intraday_mode(raw):
        return None
    safety = _intraday_safety_config(raw)
    if not bool(safety.get("enabled", True)) or not bool(safety.get("block_entry_when_unmanaged_positions", True)):
        return None
    if session.open_position() is not None:
        return None
    positions, err = _api_get_option_positions_checked(raw)
    if positions is None:
        return {
            "reason": "positions_api_unconfirmed",
            "detail": {"reason": err or "positions_api_unavailable"},
            "blocked": True,
        }
    qsym = str(symbol or "").strip().upper().replace(".US", "")
    managed = _managed_option_symbols_for_underlying(raw=raw, cfg=cfg, symbol=symbol, open_live=open_live, session=session)
    unmanaged: list[dict[str, Any]] = []
    for row in positions:
        psym = _position_symbol(row)
        if not psym:
            continue
        if _position_underlying(row) != qsym:
            continue
        qty = max(0, int(float(row.get("quantity") or 0) or 0))
        if qty <= 0:
            continue
        if psym in managed:
            continue
        unmanaged.append({"symbol": psym, "quantity": qty})
    if not unmanaged:
        return None
    return {
        "reason": "unmanaged_option_positions_detected",
        "blocked": True,
        "symbol": str(symbol or "").strip().upper(),
        "managed_symbols": sorted(managed),
        "positions": unmanaged,
        "count": len(unmanaged),
        **_worker_account_context(raw),
    }


def _intraday_active_entry_order_guard(raw: dict[str, Any], *, symbol: str) -> dict[str, Any] | None:
    if not _is_stock_options_intraday_mode(raw):
        return None
    safety = _intraday_safety_config(raw)
    if not bool(safety.get("enabled", True)):
        return None
    orders, err = _api_get_option_orders_checked(raw, status="active")
    if orders is None:
        return {
            "reason": "active_orders_api_unconfirmed",
            "detail": {"reason": err or "orders_api_unavailable"},
            "blocked": True,
            **_worker_account_context(raw),
        }
    underlying = str(symbol or "").strip().upper().replace(".US", "")
    matches: list[dict[str, Any]] = []
    for row in orders:
        if _normalize_order_side_text(row.get("side")) != "buy":
            continue
        option_symbol = _order_symbol(row)
        meta = _parse_option_symbol_meta(option_symbol)
        if not meta or str(meta.get("underlying") or "").strip().upper() != underlying:
            continue
        matches.append(
            {
                "order_id": str(row.get("order_id") or "").strip(),
                "symbol": option_symbol,
                "status": _order_status_text(row),
                "requested_quantity": _order_requested_qty(row),
                "filled_quantity": _order_filled_qty(row),
            }
        )
    if not matches:
        return None
    return {
        "reason": "active_option_entry_orders_detected",
        "blocked": True,
        "symbol": str(symbol or "").strip().upper(),
        "orders": matches,
        "count": len(matches),
        **_worker_account_context(raw),
    }


def _extract_order_ids_from_payload(obj: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()

    def walk(x: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(x, dict):
            for key in ("order_id", "orderId"):
                val = str(x.get(key) or "").strip()
                if val and val not in seen:
                    seen.add(val)
                    out.append(val)
            for v in x.values():
                walk(v, depth + 1)
        elif isinstance(x, list):
            for v in x:
                walk(v, depth + 1)

    walk(obj)
    return out


def _order_status_text(row: dict[str, Any]) -> str:
    return str(row.get("status") or row.get("order_status") or "").strip()


def _order_status_kind(row: dict[str, Any]) -> str:
    s = _order_status_text(row).rsplit(".", 1)[-1].strip().lower().replace("_", "").replace(" ", "")
    if not s:
        return "unknown"
    if s in {"new", "submitted", "pending", "pendingnew", "partiallyfilled", "partialfilled", "partial", "pendingcancel", "waittocancel", "pendingreplace", "waittoreplace", "waittonew", "replaced", "notreported", "protectednotreported", "replacednotreported", "varietiesnotreported"}:
        return "active"
    if "partial" in s and "fill" in s:
        return "active"
    if "fill" in s or s in {"done", "completed", "complete", "executed"}:
        return "filled"
    if "cancel" in s or "withdraw" in s:
        return "cancelled"
    if "reject" in s or "fail" in s or "error" in s:
        return "rejected"
    return "unknown"


def _order_requested_qty(row: dict[str, Any]) -> int:
    for key in ("quantity", "contracts", "submitted_quantity", "qty"):
        val = _to_int_or_none(row.get(key))
        if val is not None and val > 0:
            return val
    return 0


def _order_filled_qty(row: dict[str, Any]) -> int:
    for key in (
        "filled_quantity",
        "filled_qty",
        "executed_quantity",
        "executed_qty",
        "dealt_quantity",
        "dealt_qty",
        "filledQuantity",
        "filledQty",
        "dealQuantity",
    ):
        val = _to_int_or_none(row.get(key))
        if val is not None and val > 0:
            return val
    return _order_requested_qty(row) if _order_status_kind(row) == "filled" else 0


def _order_avg_fill_price(row: dict[str, Any]) -> float:
    """Return a broker-reported execution price only.

    A submitted limit ``price`` is an order instruction, not evidence of a
    fill.  Keep it out of this helper so reconciliation cannot turn an
    unpriced Filled response into a fabricated execution.
    """
    for key in (
        "avg_fill_price",
        "average_fill_price",
        "executed_price",
        "dealt_avg_price",
        "filledPrice",
        "avgFilledPrice",
        "dealAvgPrice",
    ):
        val = _to_float_or_none(row.get(key))
        if val is not None and val > 0:
            return float(val)
    return 0.0


def _order_symbol(row: dict[str, Any]) -> str:
    return str(row.get("symbol") or row.get("option_symbol") or "").strip().upper()


def _order_side(row: dict[str, Any]) -> str:
    return _normalize_order_side_text(row.get("side") or row.get("action"))


def _order_row_for_ledger(row: dict[str, Any], *, fallback: dict[str, Any] | None = None) -> dict[str, Any] | None:
    fallback = fallback if isinstance(fallback, dict) else {}
    oid = str(row.get("order_id") or fallback.get("order_id") or "").strip()
    sym = _order_symbol(row) or str(fallback.get("symbol") or "").strip().upper()
    side = _order_side(row) or _normalize_order_side_text(fallback.get("side"))
    qty = _order_filled_qty(row)
    if qty <= 0:
        qty = _order_requested_qty(row) if _order_status_kind(row) == "filled" else 0
    px = _order_avg_fill_price(row)
    if not oid or not sym or side not in {"buy", "sell"} or qty <= 0 or px <= 0:
        return None
    now = datetime.now(timezone.utc)
    out = {
        "at": now.isoformat(),
        "order_id": oid,
        "symbol": sym,
        "side": side,
        "contracts": int(qty),
        "price": float(px),
        "ts": int(now.timestamp()),
        "source": "order_reconciliation",
        "order_status": _order_status_text(row),
        **_worker_account_context(),
    }
    _copy_execution_fill_metadata(
        {**fallback, **row},
        out,
        fallback_at=now.isoformat(),
        default_currency=True,
    )
    out.setdefault("filled_quantity", int(qty))
    out.setdefault("avg_fill_price", float(px))
    for key in ("position_group_id", "combo_mode"):
        val = str(row.get(key) or fallback.get(key) or "").strip()
        if val:
            out[key] = val
    return out


def _append_reconciled_orders_to_execution_ledger(raw: dict[str, Any], orders: list[dict[str, Any]]) -> None:
    """Persist fills discovered by the pending-order reconciliation loop.

    The first post-submit check can see an order before the broker exposes its
    final status.  A later check updates the lifecycle state to ``filled``;
    keep that recovery path in the same durable ledger used by the UI.
    """
    if not isinstance(orders, list):
        return
    existing_order_ids = {
        str(row.get("order_id") or "").strip()
        for row in _load_execution_ledger_rows()
        if isinstance(row, dict) and str(row.get("order_id") or "").strip()
    }
    fallback_by_id: dict[str, dict[str, Any]] = {}
    for event in reversed(_recent_order_lifecycle_events(100)):
        if not _ledger_row_matches_worker_context(event, raw):
            continue
        event_orders = event.get("orders")
        if not isinstance(event_orders, list):
            continue
        position_group_ids = event.get("position_group_ids")
        single_position_group_id = ""
        if isinstance(position_group_ids, list) and len(position_group_ids) == 1:
            single_position_group_id = str(position_group_ids[0] or "").strip()
        for item in event_orders:
            if not isinstance(item, dict):
                continue
            order_id = str(item.get("order_id") or "").strip()
            if not order_id:
                continue
            fallback = fallback_by_id.setdefault(order_id, dict(item))
            if single_position_group_id:
                fallback.setdefault("position_group_id", single_position_group_id)

    rows: list[dict[str, Any]] = []
    for order in orders:
        if not isinstance(order, dict) or str(order.get("kind") or "") != "filled":
            continue
        order_id = str(order.get("order_id") or "").strip()
        if not order_id or order_id in existing_order_ids:
            continue
        ledger_row = _order_row_for_ledger(order, fallback=fallback_by_id.get(order_id))
        if ledger_row is None:
            continue
        ledger_row.update(_worker_account_context(raw))
        rows.append(ledger_row)
        existing_order_ids.add(order_id)
    _append_execution_ledger_rows(rows)


def _append_order_lifecycle_from_reconciliation(
    *,
    raw: dict[str, Any],
    reconciliation: dict[str, Any],
    reason: str,
) -> None:
    if not isinstance(reconciliation, dict):
        return
    state = "filled"
    if reconciliation.get("uncertain"):
        state = "uncertain"
    if reconciliation.get("active_orders"):
        state = "active"
    if reconciliation.get("rejected_orders"):
        state = "rejected"
    if reconciliation.get("cancelled_orders") and not reconciliation.get("filled_ledger_rows"):
        state = "cancelled"
    _append_order_lifecycle_event(
        {
            "event": "entry_reconciliation",
            "state": state,
            "reason": reason,
            "order_ids": reconciliation.get("order_ids") if isinstance(reconciliation.get("order_ids"), list) else [],
            "expected_contracts": int(reconciliation.get("expected_contracts") or 0),
            "filled_contracts": int(reconciliation.get("filled_contracts") or 0),
            "all_expected_filled": bool(reconciliation.get("all_expected_filled")),
            "uncertain": bool(reconciliation.get("uncertain")),
            "orders": reconciliation.get("orders") if isinstance(reconciliation.get("orders"), list) else [],
            "active_orders": reconciliation.get("active_orders") if isinstance(reconciliation.get("active_orders"), list) else [],
            "rejected_orders": reconciliation.get("rejected_orders") if isinstance(reconciliation.get("rejected_orders"), list) else [],
            "cancelled_orders": reconciliation.get("cancelled_orders") if isinstance(reconciliation.get("cancelled_orders"), list) else [],
            "unknown_orders": reconciliation.get("unknown_orders") if isinstance(reconciliation.get("unknown_orders"), list) else [],
            **_worker_account_context(raw),
        }
    )


def _expected_meta_by_symbol(expected_legs: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for leg in expected_legs:
        if not isinstance(leg, dict):
            continue
        sym = str(leg.get("symbol") or "").strip().upper()
        if not sym:
            continue
        meta = {
            key: str(leg.get(key) or "").strip()
            for key in ("position_group_id", "combo_mode")
            if str(leg.get(key) or "").strip()
        }
        if meta:
            out[sym] = meta
    return out


def _reconcile_submitted_entry_orders(
    *,
    raw: dict[str, Any],
    order_response: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    wait_seconds: float = 0.0,
) -> dict[str, Any]:
    order_ids = _extract_order_ids_from_payload(order_response)
    if wait_seconds > 0:
        time.sleep(max(0.0, min(5.0, float(wait_seconds))))
    by_id, query = _api_get_option_orders_by_ids(raw, order_ids)
    fallback_by_id: dict[str, dict[str, Any]] = {}
    for leg in _iter_execution_legs_from_detail({"order": order_response}):
        oid = str(leg.get("order_id") or "").strip()
        if oid:
            fallback_by_id[oid] = leg
    expected_by_symbol = {
        str(x.get("symbol") or "").strip().upper(): max(0, int(float(x.get("contracts") or 0) or 0))
        for x in expected_legs
        if isinstance(x, dict) and str(x.get("symbol") or "").strip()
    }
    expected_meta_by_symbol = _expected_meta_by_symbol(expected_legs)
    positions, pos_err = _api_get_option_positions_checked(raw)
    pos_qty = _broker_qty_by_symbol(positions or []) if isinstance(positions, list) else {}
    rows: list[dict[str, Any]] = []
    filled_rows: list[dict[str, Any]] = []
    active_rows: list[dict[str, Any]] = []
    rejected_rows: list[dict[str, Any]] = []
    unknown_rows: list[dict[str, Any]] = []
    cancelled_rows: list[dict[str, Any]] = []
    inferred_rows: list[dict[str, Any]] = []
    for oid in order_ids:
        row = by_id.get(oid) or dict(fallback_by_id.get(oid) or {"order_id": oid})
        kind = _order_status_kind(row)
        filled_qty = _order_filled_qty(row)
        ledger_row = _order_row_for_ledger(row, fallback=fallback_by_id.get(oid))
        summary = {
            "order_id": oid,
            "symbol": _order_symbol(row) or str((fallback_by_id.get(oid) or {}).get("symbol") or "").strip().upper(),
            "side": _order_side(row) or _normalize_order_side_text((fallback_by_id.get(oid) or {}).get("side")),
            "status": _order_status_text(row),
            "kind": kind,
            "requested_quantity": _order_requested_qty(row) or max(0, int(float((fallback_by_id.get(oid) or {}).get("contracts") or 0) or 0)),
            "filled_quantity": filled_qty,
            "avg_fill_price": _order_avg_fill_price(row),
        }
        rows.append(summary)
        if ledger_row is not None:
            meta = expected_meta_by_symbol.get(str(ledger_row.get("symbol") or "").strip().upper())
            if meta:
                ledger_row.update(meta)
            filled_rows.append(ledger_row)
        elif kind == "active":
            active_rows.append(summary)
        elif kind == "rejected":
            rejected_rows.append(summary)
        elif kind == "cancelled":
            cancelled_rows.append(summary)
        else:
            unknown_rows.append(summary)
    for sym, expected_qty in expected_by_symbol.items():
        if expected_qty <= 0:
            continue
        if any(str(x.get("symbol") or "").strip().upper() == sym for x in filled_rows):
            continue
        broker_qty = int(pos_qty.get(sym) or 0)
        if broker_qty >= expected_qty:
            match = next((x for x in expected_legs if str(x.get("symbol") or "").strip().upper() == sym), {})
            inferred = {
                "at": datetime.now(timezone.utc).isoformat(),
                "order_id": f"inferred:{sym}:{int(time.time())}",
                "symbol": sym,
                "side": _normalize_order_side_text(match.get("side")) or "buy",
                "contracts": int(expected_qty),
                "price": float(_to_float_or_none(match.get("price")) or 0.0),
                "ts": int(datetime.now(timezone.utc).timestamp()),
                "source": "position_reconciliation",
                "order_status": "broker_position_confirmed",
                **_worker_account_context(raw),
            }
            meta = expected_meta_by_symbol.get(sym)
            if meta:
                inferred.update(meta)
            if inferred["price"] > 0:
                filled_rows.append(inferred)
                inferred_rows.append(inferred)
    expected_total = sum(max(0, int(float(x.get("contracts") or 0) or 0)) for x in expected_legs if isinstance(x, dict))
    filled_total = sum(int(x.get("contracts") or 0) for x in filled_rows)
    all_expected_filled = bool(expected_total > 0 and filled_total >= expected_total)
    uncertain = bool(active_rows or rejected_rows or unknown_rows or query.get("missing") or pos_err)
    if not all_expected_filled:
        uncertain = True
    return {
        "enabled": True,
        "order_ids": order_ids,
        "query": query,
        "orders": rows,
        "expected_contracts": expected_total,
        "filled_contracts": filled_total,
        "all_expected_filled": all_expected_filled,
        "uncertain": uncertain,
        "active_orders": active_rows,
        "rejected_orders": rejected_rows,
        "cancelled_orders": cancelled_rows,
        "unknown_orders": unknown_rows,
        "filled_ledger_rows": filled_rows,
        "inferred_fills": inferred_rows,
        "positions_error": pos_err,
    }


def _auto_clear_zero_fill_single_leg_after_cancel(
    *,
    raw: dict[str, Any],
    order_ids: list[str],
    expected_legs: list[dict[str, Any]],
    cancels: list[dict[str, Any]],
    wait_seconds: float,
) -> dict[str, Any] | None:
    """Confirm a canceled single-leg order had zero fill before skipping the lock."""
    if len(expected_legs) != 1 or len(order_ids) != 1 or not cancels:
        return None
    if any(not bool(item.get("ok")) for item in cancels if isinstance(item, dict)):
        return None
    if wait_seconds > 0:
        time.sleep(max(0.0, min(5.0, float(wait_seconds))))
    try:
        by_id, query = _api_get_option_orders_by_ids(raw, order_ids)
    except Exception:
        return None
    if not isinstance(query, dict) or query.get("missing") or query.get("errors"):
        return None
    row = by_id.get(order_ids[0]) if isinstance(by_id, dict) else None
    if not isinstance(row, dict):
        return None
    if _order_status_kind(row) not in {"cancelled", "rejected"} or _order_filled_qty(row) > 0:
        return None
    positions, positions_error = _api_get_option_positions_checked(raw)
    if positions_error or not isinstance(positions, list):
        return None
    symbol = str(expected_legs[0].get("symbol") or "").strip().upper()
    residual_qty = int(_broker_qty_by_symbol(positions).get(symbol) or 0) if symbol else 0
    if residual_qty > 0:
        return None
    result = {
        "enabled": True,
        "reason": "single_leg_zero_fill_after_cancel",
        "order_id": order_ids[0],
        "symbol": symbol,
        "status": _order_status_text(row),
        "filled_quantity": 0,
        "residual_position_quantity": residual_qty,
    }
    _append_order_lifecycle_event(
        {
            "event": "entry_zero_fill_auto_cleared",
            "state": "cancelled",
            "reason": result["reason"],
            "order_ids": order_ids,
            "expected_symbols": [symbol] if symbol else [],
            "verification": result,
            **_worker_account_context(raw),
        }
    )
    return result


def _append_exit_order_lifecycle_from_reconciliation(
    *,
    raw: dict[str, Any],
    reconciliation: dict[str, Any],
    reason: str,
) -> None:
    if not isinstance(reconciliation, dict):
        return
    state = "filled"
    if reconciliation.get("uncertain"):
        state = "uncertain"
    if reconciliation.get("active_orders"):
        state = "active"
    if reconciliation.get("rejected_orders"):
        state = "rejected"
    if reconciliation.get("cancelled_orders") and not reconciliation.get("filled_ledger_rows"):
        state = "cancelled"
    _append_order_lifecycle_event(
        {
            "event": "exit_reconciliation",
            "state": state,
            "reason": reason,
            "order_ids": reconciliation.get("order_ids") if isinstance(reconciliation.get("order_ids"), list) else [],
            "expected_contracts": int(reconciliation.get("expected_contracts") or 0),
            "filled_contracts": int(reconciliation.get("filled_contracts") or 0),
            "all_expected_filled": bool(reconciliation.get("all_expected_filled")),
            "uncertain": bool(reconciliation.get("uncertain")),
            "orders": reconciliation.get("orders") if isinstance(reconciliation.get("orders"), list) else [],
            "active_orders": reconciliation.get("active_orders") if isinstance(reconciliation.get("active_orders"), list) else [],
            "rejected_orders": reconciliation.get("rejected_orders") if isinstance(reconciliation.get("rejected_orders"), list) else [],
            "cancelled_orders": reconciliation.get("cancelled_orders") if isinstance(reconciliation.get("cancelled_orders"), list) else [],
            "unknown_orders": reconciliation.get("unknown_orders") if isinstance(reconciliation.get("unknown_orders"), list) else [],
            **_worker_account_context(raw),
        }
    )


def _summarize_order_for_exit(row: dict[str, Any], fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    fallback = fallback if isinstance(fallback, dict) else {}
    submitted_at = _order_submitted_timestamp_seconds(row) or _order_lifecycle_timestamp_for_id(
        str(row.get("order_id") or fallback.get("order_id") or "").strip()
    )
    now = int(time.time())
    return {
        "order_id": str(row.get("order_id") or fallback.get("order_id") or "").strip(),
        "symbol": _order_symbol(row) or str(fallback.get("symbol") or "").strip().upper(),
        "side": _order_side(row) or _normalize_order_side_text(fallback.get("side")),
        "status": _order_status_text(row),
        "kind": _order_status_kind(row),
        "requested_quantity": _order_requested_qty(row) or max(0, int(float(fallback.get("contracts") or 0) or 0)),
        "filled_quantity": _order_filled_qty(row),
        "avg_fill_price": _order_avg_fill_price(row),
        "submitted_at_epoch": submitted_at or None,
        "active_age_seconds": max(0, now - submitted_at) if submitted_at else None,
    }


def _order_submitted_timestamp_seconds(row: dict[str, Any]) -> int:
    if not isinstance(row, dict):
        return 0
    for key in (
        "created_at",
        "submitted_at",
        "submitted_time",
        "order_time",
        "created_time",
        "submit_time",
        "timestamp",
    ):
        value = _coerce_timestamp_seconds(row.get(key))
        if value:
            return int(value / 1000) if value > 10_000_000_000 else value
    return 0


def _order_lifecycle_timestamp_for_id(order_id: str) -> int:
    oid = str(order_id or "").strip()
    if not oid:
        return 0
    for event in reversed(_recent_order_lifecycle_events(200)):
        ids = event.get("order_ids") if isinstance(event, dict) else None
        if not isinstance(ids, list):
            continue
        if str(event.get("event") or "").strip() not in {
            "exit_submitted",
            "exit_watchdog_cancel_requested",
            "exit_watchdog_cancel_confirmed",
        }:
            continue
        if oid in {str(x or "").strip() for x in ids}:
            return _coerce_timestamp_seconds(event.get("at"))
    return 0


def _exit_watchdog_retry_count(raw: dict[str, Any], symbols: set[str]) -> int:
    wanted = {str(x or "").strip().upper() for x in symbols if str(x or "").strip()}
    count = 0
    for event in _recent_order_lifecycle_events(200):
        if not isinstance(event, dict) or event.get("event") != "exit_watchdog_cancel_confirmed":
            continue
        if not _ledger_row_matches_worker_context(event, raw):
            continue
        values = event.get("symbols")
        event_symbols = {str(x or "").strip().upper() for x in values if str(x or "").strip()} if isinstance(values, list) else set()
        if not event_symbols or event_symbols & wanted:
            count += 1
    return count


def _reprice_exit_legs_after_watchdog(
    raw: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    *,
    positions: list[dict[str, Any]],
    retry_index: int,
    reprice_ticks: int,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any]]:
    qty_by_symbol = broker_option_qty_by_symbol(positions)
    tick = _option_price_tick()
    step_ticks = max(0, int(reprice_ticks or 0)) * max(1, int(retry_index or 0))
    out: list[dict[str, Any]] = []
    quote_rows: list[dict[str, Any]] = []
    for leg in expected_legs:
        if not isinstance(leg, dict):
            continue
        symbol = str(leg.get("symbol") or "").strip().upper()
        if not symbol:
            continue
        key = option_symbol_key(symbol)
        remaining = max(0, int(qty_by_symbol.get(key) or qty_by_symbol.get(symbol) or 0))
        if remaining <= 0:
            continue
        bid, last = _fetch_realtime_bid_last(symbol, raw)
        quote = bid if bid is not None and bid > 0 else last
        if quote is None or quote <= 0:
            return None, {"error": "exit_watchdog_quote_unavailable", "symbol": symbol, "bid": bid, "last": last}
        base = _quantize_limit_price_per_share(float(quote), side="sell")
        price = max(tick, base - tick * step_ticks)
        updated = dict(leg)
        requested = max(1, int(float(leg.get("contracts") or 0) or 0))
        updated["contracts"] = min(requested, remaining)
        updated["price"] = price
        out.append(updated)
        quote_rows.append({"symbol": symbol, "bid": bid, "last": last, "price": price, "contracts": updated["contracts"]})
    if not out:
        return None, {"error": "exit_watchdog_position_already_flat"}
    return out, {"retry_legs": out, "retry_quotes": quote_rows, "retry_index": retry_index}


def _active_exit_order_guard(
    raw: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    *,
    dry_run: bool,
) -> dict[str, Any] | None:
    if dry_run:
        return None
    symbols = {
        str(leg.get("symbol") or "").strip().upper()
        for leg in expected_legs
        if isinstance(leg, dict) and _normalize_order_side_text(leg.get("side")) == "sell" and str(leg.get("symbol") or "").strip()
    }
    if not symbols:
        return None
    try:
        active = _api_get_option_orders(raw, status="active")
    except Exception as e:
        return {"blocked": True, "error": "active_exit_order_check_failed", "reason": str(e), "symbols": sorted(symbols)}
    matches: list[dict[str, Any]] = []
    for row in active:
        if not isinstance(row, dict):
            continue
        sym = _order_symbol(row)
        if sym not in symbols:
            continue
        side = _order_side(row)
        if side and side != "sell":
            continue
        kind = _order_status_kind(row)
        if kind != "active":
            continue
        matches.append(_summarize_order_for_exit(row))
    if not matches:
        return None
    safety = _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else {}
    watchdog_enabled = bool(safety.get("exit_order_watchdog_enabled", False))
    timeout_seconds = float(safety.get("exit_order_timeout_seconds", 8.0) or 8.0)
    retry_limit = int(safety.get("exit_order_max_reprices", 3) or 0)
    retry_index = _exit_watchdog_retry_count(raw, symbols)
    stale = bool(
        watchdog_enabled
        and retry_index < retry_limit
        and any(
            isinstance(row, dict)
            and row.get("active_age_seconds") is not None
            and float(row.get("active_age_seconds") or 0.0) >= timeout_seconds
            for row in matches
        )
    )
    if stale:
        cancel_ids = [str(x.get("order_id") or "").strip() for x in matches if str(x.get("order_id") or "").strip()]
        cancel_results: list[dict[str, Any]] = []
        cancel_failed = False
        for order_id in cancel_ids:
            ok_cancel, cancel_response = _api_cancel_order(raw, order_id)
            cancel_results.append({"order_id": order_id, "ok": bool(ok_cancel), "response": cancel_response})
            if not ok_cancel:
                cancel_failed = True
        _append_order_lifecycle_event(
            {
                "event": "exit_watchdog_cancel_requested",
                "state": "cancel_requested",
                "reason": "exit_order_timeout",
                "order_ids": cancel_ids,
                "symbols": sorted(symbols),
                "active_orders": matches,
                "timeout_seconds": timeout_seconds,
                "retry_index": retry_index,
                "cancel_results": cancel_results,
                **_worker_account_context(raw),
            }
        )
        if cancel_failed:
            return {
                "blocked": True,
                "step": "exit_order_watchdog_cancel",
                "error": "exit_watchdog_cancel_failed",
                "symbols": sorted(symbols),
                "active_orders": matches,
                "order_ids": cancel_ids,
                "cancel_results": cancel_results,
                **_worker_account_context(raw),
            }
        confirm_seconds = float(safety.get("exit_order_cancel_confirm_seconds", 1.5) or 0.0)
        if confirm_seconds > 0:
            time.sleep(min(5.0, max(0.0, confirm_seconds)))
        by_id, query = _api_get_option_orders_by_ids(raw, cancel_ids)
        post_cancel = [_summarize_order_for_exit(by_id[oid]) for oid in cancel_ids if oid in by_id]
        filled = [row for row in post_cancel if _order_status_kind(row) == "filled"]
        still_active = [row for row in post_cancel if _order_status_kind(row) == "active"]
        unknown = [row for row in post_cancel if _order_status_kind(row) == "unknown"]
        if filled or still_active or unknown or query.get("missing"):
            _append_order_lifecycle_event(
                {
                    "event": "exit_watchdog_cancel_unconfirmed",
                    "state": "uncertain" if not filled else "filled",
                    "reason": "exit_order_cancel_race_or_unconfirmed",
                    "order_ids": cancel_ids,
                    "symbols": sorted(symbols),
                    "orders": post_cancel,
                    "query": query,
                    **_worker_account_context(raw),
                }
            )
            return {
                "blocked": True,
                "step": "exit_order_watchdog_cancel_confirm",
                "error": "exit_watchdog_cancel_unconfirmed",
                "symbols": sorted(symbols),
                "active_orders": post_cancel,
                "order_ids": cancel_ids,
                "query": query,
                **_worker_account_context(raw),
            }
        positions, pos_err = _api_get_option_positions_checked(raw)
        if positions is None:
            return {
                "blocked": True,
                "step": "exit_order_watchdog_position_refresh",
                "error": "positions_api_unavailable_after_exit_watchdog",
                "reason": pos_err or "positions_api_unavailable",
                "order_ids": cancel_ids,
                **_worker_account_context(raw),
            }
        retry_index += 1
        retry_legs, retry_detail = _reprice_exit_legs_after_watchdog(
            raw,
            expected_legs,
            positions=positions,
            retry_index=retry_index,
            reprice_ticks=int(safety.get("exit_order_reprice_ticks", 1) or 0),
        )
        if retry_legs is None:
            return {
                "blocked": True,
                "step": "exit_order_watchdog_reprice",
                "order_ids": cancel_ids,
                "symbols": sorted(symbols),
                **retry_detail,
                **_worker_account_context(raw),
            }
        _append_order_lifecycle_event(
            {
                "event": "exit_watchdog_cancel_confirmed",
                "state": "cancelled",
                "reason": "exit_order_timeout_reprice",
                "order_ids": cancel_ids,
                "symbols": sorted(symbols),
                "retry_index": retry_index,
                "orders": post_cancel,
                **retry_detail,
                **_worker_account_context(raw),
            }
        )
        return {
            "blocked": False,
            "retry_allowed": True,
            "step": "exit_order_watchdog_reprice",
            "order_ids": cancel_ids,
            "symbols": sorted(symbols),
            "active_orders": matches,
            **retry_detail,
            **_worker_account_context(raw),
        }
    if watchdog_enabled and retry_index >= retry_limit and any(row.get("active_age_seconds") is not None for row in matches):
        _append_order_lifecycle_event(
            {
                "event": "exit_watchdog_exhausted",
                "state": "active",
                "reason": "exit_order_reprice_limit_reached",
                "order_ids": [str(x.get("order_id") or "").strip() for x in matches],
                "symbols": sorted(symbols),
                "active_orders": matches,
                "retry_limit": retry_limit,
                **_worker_account_context(raw),
            }
        )
    order_ids = [str(x.get("order_id") or "").strip() for x in matches if str(x.get("order_id") or "").strip()]
    _append_order_lifecycle_event(
        {
            "event": "exit_active_order_guard",
            "state": "active",
            "reason": "exit_order_already_active",
            "order_ids": order_ids,
            "active_orders": matches,
            "symbols": sorted(symbols),
            **_worker_account_context(raw),
        }
    )
    return {
        "blocked": True,
        "step": "preflight_active_exit_order_guard",
        "error": "exit_order_already_active",
        "symbols": sorted(symbols),
        "active_orders": matches,
        "order_ids": order_ids,
        **_worker_account_context(raw),
    }


def _reconcile_submitted_exit_orders(
    *,
    raw: dict[str, Any],
    order_response: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    wait_seconds: float = 0.0,
    dry_run: bool = False,
) -> dict[str, Any]:
    expected_legs = [x for x in expected_legs if isinstance(x, dict)]
    expected_by_symbol = {
        str(x.get("symbol") or "").strip().upper(): max(0, int(float(x.get("contracts") or 0) or 0))
        for x in expected_legs
        if str(x.get("symbol") or "").strip()
    }
    expected_total = sum(max(0, int(float(x.get("contracts") or 0) or 0)) for x in expected_legs)
    expected_meta_by_symbol = _expected_meta_by_symbol(expected_legs)
    order_ids = _extract_order_ids_from_payload(order_response)
    if dry_run:
        when = datetime.now(timezone.utc)
        simulated_rows: list[dict[str, Any]] = []
        for leg in expected_legs:
            sym = str(leg.get("symbol") or "").strip().upper()
            qty = max(0, int(float(leg.get("contracts") or 0) or 0))
            px = float(_to_float_or_none(leg.get("price")) or 0.0)
            if not sym or qty <= 0 or px <= 0:
                continue
            simulated_rows.append(
                {
                    "at": when.isoformat(),
                    "order_id": f"dry_run:{sym}:{int(when.timestamp())}",
                    "symbol": sym,
                    "side": "sell",
                    "contracts": qty,
                    "price": px,
                    "ts": int(when.timestamp()),
                    "source": "dry_run_exit_reconciliation",
                    "order_status": "dry_run_filled",
                    **expected_meta_by_symbol.get(sym, {}),
                    **_worker_account_context(raw),
                }
            )
        return {
            "enabled": True,
            "dry_run": True,
            "order_ids": order_ids,
            "query": {"ok": True, "requested": len(order_ids), "matched": len(order_ids), "missing": []},
            "orders": [],
            "expected_contracts": expected_total,
            "filled_contracts": sum(int(x.get("contracts") or 0) for x in simulated_rows),
            "all_expected_filled": bool(expected_total > 0 and sum(int(x.get("contracts") or 0) for x in simulated_rows) >= expected_total),
            "uncertain": False,
            "active_orders": [],
            "rejected_orders": [],
            "cancelled_orders": [],
            "unknown_orders": [],
            "filled_ledger_rows": simulated_rows,
            "inferred_fills": [],
            "positions_error": None,
            "filled_prices_by_symbol": {str(x.get("symbol") or ""): float(x.get("price") or 0.0) for x in simulated_rows},
        }
    if wait_seconds > 0:
        time.sleep(max(0.0, min(5.0, float(wait_seconds))))
    by_id, query = _api_get_option_orders_by_ids(raw, order_ids)
    fallback_by_id: dict[str, dict[str, Any]] = {}
    for leg in _iter_execution_legs_from_detail({"order": order_response}):
        oid = str(leg.get("order_id") or "").strip()
        if oid:
            fallback_by_id[oid] = leg
    rows: list[dict[str, Any]] = []
    filled_rows: list[dict[str, Any]] = []
    active_rows: list[dict[str, Any]] = []
    rejected_rows: list[dict[str, Any]] = []
    unknown_rows: list[dict[str, Any]] = []
    cancelled_rows: list[dict[str, Any]] = []
    filled_by_symbol: dict[str, int] = {}
    for oid in order_ids:
        row = by_id.get(oid) or dict(fallback_by_id.get(oid) or {"order_id": oid})
        fallback = fallback_by_id.get(oid)
        summary = _summarize_order_for_exit(row, fallback=fallback)
        rows.append(summary)
        kind = str(summary.get("kind") or "")
        ledger_row = _order_row_for_ledger(row, fallback=fallback)
        if ledger_row is not None and _normalize_order_side_text(ledger_row.get("side")) == "sell":
            sym = str(ledger_row.get("symbol") or "").strip().upper()
            meta = expected_meta_by_symbol.get(sym)
            if meta:
                ledger_row.update(meta)
            filled_rows.append(ledger_row)
            filled_by_symbol[sym] = filled_by_symbol.get(sym, 0) + int(ledger_row.get("contracts") or 0)
        elif kind == "active":
            active_rows.append(summary)
        elif kind == "rejected":
            rejected_rows.append(summary)
        elif kind == "cancelled":
            cancelled_rows.append(summary)
        else:
            unknown_rows.append(summary)

    positions, pos_err = _api_get_option_positions_checked(raw)
    inferred_rows: list[dict[str, Any]] = []
    if positions is not None:
        pos_qty = _broker_qty_by_symbol(positions)
        for sym, expected_qty in expected_by_symbol.items():
            if expected_qty <= 0 or filled_by_symbol.get(sym, 0) >= expected_qty:
                continue
            broker_qty = int(pos_qty.get(sym) or 0)
            if broker_qty > 0:
                continue
            match = next((x for x in expected_legs if str(x.get("symbol") or "").strip().upper() == sym), {})
            inferred = {
                "at": datetime.now(timezone.utc).isoformat(),
                "order_id": f"inferred_exit:{sym}:{int(time.time())}",
                "symbol": sym,
                "side": "sell",
                "contracts": int(expected_qty),
                "price": float(_to_float_or_none(match.get("price")) or 0.0),
                "ts": int(datetime.now(timezone.utc).timestamp()),
                "source": "position_reconciliation",
                "order_status": "broker_position_closed",
                **expected_meta_by_symbol.get(sym, {}),
                **_worker_account_context(raw),
            }
            if inferred["price"] > 0:
                filled_rows.append(inferred)
                inferred_rows.append(inferred)
                filled_by_symbol[sym] = filled_by_symbol.get(sym, 0) + int(expected_qty)
    filled_total = sum(int(x.get("contracts") or 0) for x in filled_rows)
    all_expected_filled = bool(expected_total > 0 and all(filled_by_symbol.get(sym, 0) >= qty for sym, qty in expected_by_symbol.items() if qty > 0))
    uncertain = bool(active_rows or rejected_rows or unknown_rows or query.get("missing") or pos_err)
    if not all_expected_filled:
        uncertain = True
    prices: dict[str, float] = {}
    for row in filled_rows:
        sym = str(row.get("symbol") or "").strip().upper()
        px = float(_to_float_or_none(row.get("price")) or 0.0)
        if sym and px > 0:
            prices[sym] = px
    return {
        "enabled": True,
        "order_ids": order_ids,
        "query": query,
        "orders": rows,
        "expected_contracts": expected_total,
        "filled_contracts": filled_total,
        "all_expected_filled": all_expected_filled,
        "uncertain": uncertain,
        "active_orders": active_rows,
        "rejected_orders": rejected_rows,
        "cancelled_orders": cancelled_rows,
        "unknown_orders": unknown_rows,
        "filled_ledger_rows": filled_rows,
        "inferred_fills": inferred_rows,
        "positions_error": pos_err,
        "filled_prices_by_symbol": prices,
    }


def _existing_filled_exit_reconciliation(
    raw: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    *,
    dry_run: bool,
    candidate_order_ids: list[str] | None = None,
) -> dict[str, Any] | None:
    if dry_run:
        return None
    expected_legs = [x for x in expected_legs if isinstance(x, dict)]
    expected_symbols = [str(x.get("symbol") or "").strip().upper() for x in expected_legs if str(x.get("symbol") or "").strip()]
    expected_by_symbol = {
        str(x.get("symbol") or "").strip().upper(): max(0, int(float(x.get("contracts") or 0) or 0))
        for x in expected_legs
        if str(x.get("symbol") or "").strip()
    }
    if not expected_by_symbol:
        return None
    expected_meta_by_symbol = _expected_meta_by_symbol(expected_legs)
    by_id: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    pending_ids: list[str] = []
    for oid in candidate_order_ids or []:
        val = str(oid or "").strip()
        if val and val not in pending_ids:
            pending_ids.append(val)
    for event in _recent_pending_exit_orders_for_symbols(raw, expected_symbols):
        ids = event.get("order_ids") if isinstance(event.get("order_ids"), list) else []
        for oid in ids:
            val = str(oid or "").strip()
            if val and val not in pending_ids:
                pending_ids.append(val)
    if not pending_ids:
        return None
    by_pending_id, query = _api_get_option_orders_by_ids(raw, pending_ids)
    for oid, row in by_pending_id.items():
        if oid and oid not in by_id:
            by_id[oid] = row
    q_errors = query.get("errors") if isinstance(query, dict) else None
    if isinstance(q_errors, list):
        errors.extend(str(x) for x in q_errors)
    rows: list[dict[str, Any]] = []
    filled_rows: list[dict[str, Any]] = []
    filled_by_symbol: dict[str, int] = {}
    seen_rows: set[str] = set()
    for row in by_id.values():
        if not isinstance(row, dict):
            continue
        if _order_status_kind(row) != "filled":
            continue
        sym = _order_symbol(row)
        if sym not in expected_by_symbol:
            continue
        side = _order_side(row)
        if side and side != "sell":
            continue
        match = next((x for x in expected_legs if str(x.get("symbol") or "").strip().upper() == sym), {})
        ledger_row = _order_row_for_ledger(row, fallback={**match, "side": "sell"})
        if ledger_row is None:
            continue
        oid = str(ledger_row.get("order_id") or "").strip()
        dedupe_key = oid or f"{sym}:{ledger_row.get('contracts')}:{ledger_row.get('price')}"
        if dedupe_key in seen_rows:
            continue
        seen_rows.add(dedupe_key)
        meta = expected_meta_by_symbol.get(sym)
        if meta:
            ledger_row.update(meta)
        filled_rows.append(ledger_row)
        filled_by_symbol[sym] = filled_by_symbol.get(sym, 0) + int(ledger_row.get("contracts") or 0)
        rows.append(_summarize_order_for_exit(row, fallback=match))
    all_expected_filled = bool(
        expected_by_symbol and all(filled_by_symbol.get(sym, 0) >= qty for sym, qty in expected_by_symbol.items() if qty > 0)
    )
    if not all_expected_filled:
        return None
    prices = {
        str(row.get("symbol") or "").strip().upper(): float(_to_float_or_none(row.get("price")) or 0.0)
        for row in filled_rows
        if str(row.get("symbol") or "").strip() and (_to_float_or_none(row.get("price")) or 0.0) > 0
    }
    return {
        "enabled": True,
        "source": "existing_filled_exit_order",
        "order_ids": [str(x.get("order_id") or "").strip() for x in filled_rows if str(x.get("order_id") or "").strip()],
        "query": {"ok": not errors, "requested": 0, "matched": len(filled_rows), "missing": [], "errors": errors},
        "orders": rows,
        "expected_contracts": sum(expected_by_symbol.values()),
        "filled_contracts": sum(int(x.get("contracts") or 0) for x in filled_rows),
        "all_expected_filled": True,
        "uncertain": bool(errors),
        "active_orders": [],
        "rejected_orders": [],
        "cancelled_orders": [],
        "unknown_orders": [],
        "filled_ledger_rows": filled_rows,
        "inferred_fills": [],
        "positions_error": None,
        "filled_prices_by_symbol": prices,
    }


def _exit_expected_legs_from_detail(detail: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(detail, dict):
        return []
    expected = detail.get("exit_expected_legs")
    if isinstance(expected, list):
        return [x for x in expected if isinstance(x, dict)]
    return _iter_execution_legs_from_detail(detail)


def _with_exit_reconciliation(detail: dict[str, Any], reconciliation: dict[str, Any]) -> dict[str, Any]:
    out = dict(detail) if isinstance(detail, dict) else {}
    out["exit_reconciliation"] = reconciliation
    order = out.get("order")
    if isinstance(order, dict) and isinstance(reconciliation.get("filled_ledger_rows"), list):
        out["order"] = {**order, "reconciled_ledger_rows": reconciliation.get("filled_ledger_rows")}
    return out


def _exit_reconciliation_wait_seconds(raw: dict[str, Any]) -> float:
    safety = _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else {}
    val = safety.get("post_exit_check_delay_seconds", safety.get("post_entry_check_delay_seconds", 0.8))
    return max(0.0, min(5.0, float(val or 0.0)))


def _confirm_exit_order_filled(
    *,
    raw: dict[str, Any],
    detail: dict[str, Any],
    dry_run: bool,
    reason: str,
) -> tuple[bool, dict[str, Any]]:
    if not isinstance(detail, dict):
        return False, {"step": "exit_fill_confirmation", "error": "missing_exit_detail"}
    existing = detail.get("exit_reconciliation")
    if isinstance(existing, dict):
        _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing, reason=reason)
        return bool(existing.get("all_expected_filled")) and not bool(existing.get("uncertain")), detail
    order = detail.get("order")
    if not isinstance(order, dict):
        return False, {**detail, "exit_fill_confirmed": False, "exit_pending_reason": "missing_order_response"}
    expected_legs = _exit_expected_legs_from_detail(detail)
    if not expected_legs:
        return False, {**detail, "exit_fill_confirmed": False, "exit_pending_reason": "missing_expected_exit_legs"}
    reconciliation = _reconcile_submitted_exit_orders(
        raw=raw,
        order_response=order,
        expected_legs=expected_legs,
        wait_seconds=_exit_reconciliation_wait_seconds(raw),
        dry_run=dry_run,
    )
    out = _with_exit_reconciliation(detail, reconciliation)
    _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=reconciliation, reason=reason)
    confirmed = bool(reconciliation.get("all_expected_filled")) and not bool(reconciliation.get("uncertain"))
    out["exit_fill_confirmed"] = confirmed
    if not confirmed:
        out["exit_pending_reason"] = "exit_order_not_fully_filled"
    return confirmed, out


def _append_exit_submitted_lifecycle(
    *,
    raw: dict[str, Any],
    order_response: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    reason: str,
) -> None:
    order_ids = _extract_order_ids_from_payload(order_response)
    if not order_ids:
        return
    _append_order_lifecycle_event(
        {
            "event": "exit_submitted",
            "state": "submitted",
            "reason": reason,
            "order_ids": order_ids,
            "expected_legs": len([x for x in expected_legs if isinstance(x, dict)]),
            "orders": [x for x in expected_legs if isinstance(x, dict)],
            **_worker_account_context(raw),
        }
    )


def _confirmed_exit_fill_prices_from_detail(detail: dict[str, Any]) -> dict[str, float]:
    if not isinstance(detail, dict):
        return {}
    reconciliation = detail.get("exit_reconciliation")
    if not isinstance(reconciliation, dict):
        return {}
    rows = reconciliation.get("filled_ledger_rows")
    if not isinstance(rows, list):
        return {}
    sym_right: dict[str, str] = {}
    sym_key: dict[str, str] = {}
    resolved = detail.get("resolved")
    if isinstance(resolved, list):
        for row in resolved:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            right = str(row.get("right") or "").strip().lower()
            if sym and right in {"call", "put"}:
                sym_right[sym] = right
            leg_key = str(row.get("leg_key") or "").strip()
            if sym and leg_key:
                sym_key[sym] = leg_key
    out: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        px = float(_to_float_or_none(row.get("price")) or 0.0)
        if not sym or px <= 0:
            continue
        leg_key = sym_key.get(sym)
        if leg_key:
            out[leg_key] = px
            continue
        right = sym_right.get(sym)
        if right in {"call", "put"}:
            out[right] = px
        elif "single" not in out:
            out["single"] = px
    return out


def _unconfirmed_exit_action_name(detail: dict[str, Any]) -> str:
    rec = detail.get("exit_reconciliation") if isinstance(detail, dict) else None
    if isinstance(rec, dict):
        if rec.get("active_orders"):
            return "exit_order_pending"
        if rec.get("rejected_orders"):
            return "exit_order_rejected"
        if rec.get("cancelled_orders"):
            return "exit_order_cancelled"
    err = str(detail.get("error") or "") if isinstance(detail, dict) else ""
    if err == "exit_order_already_active":
        return "exit_order_pending"
    return "exit_order_unconfirmed"


def _intraday_post_entry_order_protection(
    *,
    raw: dict[str, Any],
    order_response: dict[str, Any],
    expected_legs: list[dict[str, Any]],
    dry_run: bool,
) -> tuple[bool, dict[str, Any]]:
    if dry_run or not _is_stock_options_intraday_mode(raw):
        return True, {"enabled": False if not _is_stock_options_intraday_mode(raw) else True, "dry_run": bool(dry_run)}
    safety = _intraday_safety_config(raw)
    if not bool(safety.get("enabled", True)):
        return True, {"enabled": False}
    order_ids = _extract_order_ids_from_payload(order_response)
    submitted_legs = list(_iter_execution_legs_from_detail({"order": order_response}))
    if not submitted_legs and isinstance(order_response.get("order"), dict):
        submitted_legs = [order_response["order"]]
    expected_count = len(expected_legs)
    submitted_count = len(submitted_legs)
    detail: dict[str, Any] = {
        "enabled": True,
        "order_ids": order_ids,
        "expected_legs": expected_count,
        "submitted_legs": submitted_count,
    }
    if order_ids:
        position_group_ids = sorted(
            {
                str(leg.get("position_group_id") or "").strip()
                for leg in expected_legs
                if isinstance(leg, dict) and str(leg.get("position_group_id") or "").strip()
            }
        )
        _append_order_lifecycle_event(
            {
                "event": "entry_submitted",
                "state": "submitted",
                "order_ids": order_ids,
                "expected_legs": expected_count,
                "submitted_legs": submitted_count,
                "orders": submitted_legs,
                "position_group_ids": position_group_ids,
                **_worker_account_context(raw),
            }
        )
    if expected_count > 0 and submitted_count > 0 and submitted_count < expected_count:
        detail["error"] = "partial_multi_leg_submit"
        detail["manual_review_required"] = True
        detail["manual_review_lock"] = _write_manual_review_lock(
            raw=raw,
            reason="partial_multi_leg_submit",
            detail=detail,
            expected_legs=expected_legs,
            order_response=order_response,
        )
        return False, detail
    if not bool(safety.get("cancel_open_entry_orders_after_submit", True)):
        reconciliation = _reconcile_submitted_entry_orders(
            raw=raw,
            order_response=order_response,
            expected_legs=expected_legs,
            wait_seconds=0.0,
        )
        detail["reconciliation"] = reconciliation
        _append_order_lifecycle_from_reconciliation(raw=raw, reconciliation=reconciliation, reason="post_entry_no_cancel")
        if reconciliation.get("all_expected_filled") and not reconciliation.get("uncertain"):
            return True, detail
        detail["error"] = "entry_order_reconciliation_uncertain"
        detail["manual_review_required"] = True
        detail["manual_review_lock"] = _write_manual_review_lock(
            raw=raw,
            reason="entry_order_reconciliation_uncertain",
            detail=detail,
            expected_legs=expected_legs,
            order_response=order_response,
        )
        return False, detail
    delay = max(0.0, min(5.0, float(safety.get("post_entry_check_delay_seconds") or 0.0)))
    reconciliation = _reconcile_submitted_entry_orders(
        raw=raw,
        order_response=order_response,
        expected_legs=expected_legs,
        wait_seconds=delay,
    )
    detail["reconciliation"] = reconciliation
    _append_order_lifecycle_from_reconciliation(raw=raw, reconciliation=reconciliation, reason="post_entry_check")
    try:
        active = _api_get_option_orders(raw, status="active")
    except Exception as exc:
        detail.update({"error": "active_orders_api_unconfirmed", "orders_error": str(exc), "manual_review_required": True})
        detail["manual_review_lock"] = _write_manual_review_lock(
            raw=raw, reason="active_orders_api_unconfirmed", detail=detail,
            expected_legs=expected_legs, order_response=order_response,
        )
        return False, detail
    active_by_id = {
        str(x.get("order_id") or "").strip(): x
        for x in active
        if str(x.get("order_id") or "").strip()
    }
    lingering = [active_by_id[oid] for oid in order_ids if oid in active_by_id]
    if not lingering and reconciliation.get("all_expected_filled") and not reconciliation.get("uncertain"):
        detail["active_after_submit"] = 0
        return True, detail
    if not lingering and reconciliation.get("uncertain"):
        detail.update(
            {
                "error": "entry_order_reconciliation_uncertain",
                "active_after_submit": 0,
                "manual_review_required": True,
            }
        )
        detail["manual_review_lock"] = _write_manual_review_lock(
            raw=raw,
            reason="entry_order_reconciliation_uncertain",
            detail=detail,
            expected_legs=expected_legs,
            order_response=order_response,
        )
        return False, detail
    cancels: list[dict[str, Any]] = []
    for row in lingering:
        oid = str(row.get("order_id") or "").strip()
        ok, resp = _api_cancel_order(raw, oid)
        cancels.append({"order_id": oid, "ok": ok, "response": resp, "status": _order_status_text(row)})
    if cancels:
        _append_order_lifecycle_event(
            {
                "event": "entry_active_orders_cancelled",
                "state": "cancel_requested",
                "reason": "entry_order_not_fully_filled",
                "order_ids": [str(x.get("order_id") or "") for x in cancels if str(x.get("order_id") or "")],
                "cancels": cancels,
                **_worker_account_context(raw),
            }
        )
    if bool(safety.get("auto_clear_zero_fill_single_leg", True)):
        auto_clear = _auto_clear_zero_fill_single_leg_after_cancel(
            raw=raw,
            order_ids=order_ids,
            expected_legs=expected_legs,
            cancels=cancels,
            wait_seconds=float(safety.get("post_cancel_confirm_seconds") or 0.0),
        )
        if auto_clear is not None:
            detail.update(
                {
                    "error": "entry_order_zero_fill_auto_cleared",
                    "active_after_submit": 0,
                    "manual_review_required": False,
                    "auto_clear": auto_clear,
                }
            )
            return False, detail
    detail.update(
        {
            "error": "entry_order_not_fully_filled",
            "active_after_submit": len(lingering),
            "active_orders": lingering,
            "cancels": cancels,
            "manual_review_required": True,
        }
    )
    detail["manual_review_lock"] = _write_manual_review_lock(
        raw=raw,
        reason="entry_order_not_fully_filled",
        detail=detail,
        expected_legs=expected_legs,
        order_response=order_response,
    )
    return False, detail


def _intraday_cancel_active_option_orders(raw: dict[str, Any], *, reason: str, dry_run: bool = False) -> dict[str, Any] | None:
    if not _is_stock_options_intraday_mode(raw):
        return None
    safety = _intraday_safety_config(raw)
    if not bool(safety.get("enabled", True)) or not bool(safety.get("cancel_active_orders_at_force_close", True)):
        return None
    try:
        active = _api_get_option_orders(raw, status="active")
    except Exception as exc:
        return {"reason": reason, "available": False, "error": str(exc), "active_orders": None, "cancels": []}
    if not active:
        return {"reason": reason, "active_orders": 0, "cancels": []}
    if dry_run:
        return {"reason": reason, "active_orders": len(active), "cancels": [], "dry_run": True}
    cancels: list[dict[str, Any]] = []
    for row in active:
        oid = str(row.get("order_id") or "").strip()
        if not oid:
            continue
        ok, resp = _api_cancel_order(raw, oid)
        cancels.append({"order_id": oid, "ok": ok, "response": resp, "status": _order_status_text(row)})
    return {"reason": reason, "active_orders": len(active), "cancels": cancels}


def _intraday_entry_time_guard(raw: dict[str, Any], cfg: Qqq0dteConfig) -> dict[str, Any] | None:
    if not _is_stock_options_intraday_mode(raw):
        return None
    safety = _intraday_safety_config(raw)
    if not bool(safety.get("enabled", True)):
        return None
    latest = str(safety.get("latest_entry_hhmm_et") or "").strip()
    force_close = str(safety.get("force_close_hhmm_et") or getattr(cfg, "strangle_force_close_hhmm_et", "") or "").strip()
    now = datetime.now(timezone.utc)
    if latest and is_at_or_after_et_hhmm(to_ny(now, cfg.assume_bars_timezone), latest):
        return {"reason": "intraday_latest_entry_time_passed", "latest_entry_hhmm_et": latest}
    if force_close and is_at_or_after_et_hhmm(to_ny(now, cfg.assume_bars_timezone), force_close):
        return {"reason": "intraday_force_close_time_passed", "force_close_hhmm_et": force_close}
    return None


def _intraday_safety_runtime_summary(
    raw: dict[str, Any],
    action: dict[str, Any] | None,
) -> dict[str, Any] | None:
    if not _is_stock_options_intraday_mode(raw):
        return None
    cfg = _intraday_safety_config(raw)
    action = action if isinstance(action, dict) else {}
    detail = action.get("detail")
    detail = detail if isinstance(detail, dict) else {}
    response = detail.get("response")
    response = response if isinstance(response, dict) else {}
    guard = response.get("post_entry_guard")
    guard = guard if isinstance(guard, dict) else detail.get("post_entry_guard")
    guard = guard if isinstance(guard, dict) else {}
    reconciliation = guard.get("reconciliation") if isinstance(guard.get("reconciliation"), dict) else {}
    cancel_scan = action.get("active_order_cancel_scan")
    cancel_scan = cancel_scan if isinstance(cancel_scan, dict) else action.get("active_order_cancel_scan")
    cancel_scan = cancel_scan if isinstance(cancel_scan, dict) else None
    quality = detail.get("detail") if str(detail.get("step") or "").startswith("intraday_option_quality_gate") else None
    quality = quality if isinstance(quality, dict) else None
    reason = str(action.get("reason") or detail.get("reason") or detail.get("error") or guard.get("error") or "")
    action_name = str(action.get("action") or "")
    lock = _load_manual_review_lock()
    if lock and not _manual_review_lock_matches_context(lock, raw):
        lock = None
    lock = lock if isinstance(lock, dict) else None
    try:
        account_gate = _account_level_risk_gate(raw, legs=[], dry_run=True)
    except Exception as e:
        account_gate = {"enabled": bool(_account_risk_config(raw).get("enabled", True)), "blocked": False, "error": str(e)}
    blocked = (
        bool(action.get("blocked"))
        or action_name in {"skip_entry_position_guard"}
        or str(detail.get("step") or "").startswith("intraday_")
        or bool(lock)
    )
    return {
        "enabled": bool(cfg.get("enabled", True)),
        "block_market_order": bool(cfg.get("block_market_order", True)),
        "block_entry_when_unmanaged_positions": bool(cfg.get("block_entry_when_unmanaged_positions", True)),
        "max_bid_ask_spread_pct": cfg.get("max_bid_ask_spread_pct"),
        "latest_entry_hhmm_et": cfg.get("latest_entry_hhmm_et"),
        "account_risk": _account_risk_config(raw),
        "account_risk_gate": account_gate,
        "intraday_execution_risk": _intraday_execution_risk_config(raw),
        "intraday_execution_risk_state": _intraday_execution_risk_state(raw),
        "combo_management": _combo_state_from_ledger(raw),
        "last_action": action_name or None,
        "last_blocked": blocked,
        "last_reason": reason or None,
        "unmanaged_positions_count": int(action.get("count") or 0) if action.get("reason") == "unmanaged_option_positions_detected" else 0,
        "post_entry_active_orders": int(guard.get("active_after_submit") or 0),
        "post_entry_manual_review_required": bool(guard.get("manual_review_required")),
        "reconciliation_expected_contracts": int(reconciliation.get("expected_contracts") or 0),
        "reconciliation_filled_contracts": int(reconciliation.get("filled_contracts") or 0),
        "reconciliation_uncertain": bool(reconciliation.get("uncertain")),
        "reconciliation_all_filled": bool(reconciliation.get("all_expected_filled")),
        "order_lifecycle": _order_lifecycle_summary(raw=raw),
        "manual_review_locked": bool(lock),
        "manual_review_reason": str((lock or {}).get("reason") or "") or None,
        "manual_review_created_at": str((lock or {}).get("created_at") or "") or None,
        "manual_review_order_ids": (lock or {}).get("order_ids") if isinstance((lock or {}).get("order_ids"), list) else [],
        "manual_review_expected_symbols": (lock or {}).get("expected_symbols") if isinstance((lock or {}).get("expected_symbols"), list) else [],
        "manual_review_lock": lock,
        "force_close_active_orders": int(cancel_scan.get("active_orders") or 0) if cancel_scan else 0,
        "quality_blocks": quality.get("blocks") if isinstance(quality, dict) and isinstance(quality.get("blocks"), list) else [],
    }


def _sync_session_after_manual_close(
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    raw: dict[str, Any],
) -> dict[str, Any] | None:
    pos = session.open_position()
    if pos is None or not isinstance(open_live, dict):
        return open_live
    positions, _positions_err = _api_get_option_positions_checked(raw)
    if positions is None:
        return open_live

    need_qty = max(1, int(getattr(pos, "contracts", 1) or 1))
    required_symbols = _required_open_symbols(open_live, pos)
    missing_symbols = sorted(
        sym for sym in required_symbols if _broker_qty_for_symbol(positions, sym) < need_qty
    )
    if missing_symbols:
        now = datetime.now(timezone.utc)
        marker = ",".join(missing_symbols)
        previous_marker = str(open_live.get("_broker_missing_symbols") or "")
        since_raw = str(open_live.get("_broker_missing_since") or "")
        try:
            since = datetime.fromisoformat(since_raw.replace("Z", "+00:00"))
            if since.tzinfo is None:
                since = since.replace(tzinfo=timezone.utc)
        except ValueError:
            since = now
        checks = int(open_live.get("_broker_missing_checks") or 0)
        if previous_marker != marker:
            since = now
            checks = 0
        checks += 1
        open_live["_broker_missing_symbols"] = marker
        open_live["_broker_missing_since"] = since.isoformat()
        open_live["_broker_missing_checks"] = checks
        # ponytail: broker positions can lag a filled order; require a durable absence before treating it as a manual close.
        if checks < 2 or (now - since).total_seconds() < 90:
            return open_live
    else:
        open_live.pop("_broker_missing_symbols", None)
        open_live.pop("_broker_missing_since", None)
        open_live.pop("_broker_missing_checks", None)
        open_live.pop("_broker_missing_unconfirmed", None)
        return open_live

    side = str(getattr(pos, "side", "") or "")
    confirmed_closed = _record_manual_close_from_broker(session=session, open_live=open_live, raw=raw)
    confirmed_closed.intersection_update(missing_symbols)
    # ponytail: a zero position snapshot is only a hint; require a filled sell before dropping worker custody.
    if not confirmed_closed:
        open_live["_broker_missing_unconfirmed"] = True
        return open_live
    open_live.pop("_broker_missing_unconfirmed", None)
    if side == "strangle":
        cs = str(open_live.get("call_symbol") or "").strip().upper()
        ps = str(open_live.get("put_symbol") or "").strip().upper()
        call_on = bool(getattr(pos, "strangle_call_active", True))
        put_on = bool(getattr(pos, "strangle_put_active", True))
        if call_on and cs in confirmed_closed:
            session.apply_strangle_leg_closed("call", 0.0)
        if put_on and ps in confirmed_closed:
            session.apply_strangle_leg_closed("put", 0.0)
        return _open_live_after_strangle_partial(session, open_live)
    if side == "double_strangle":
        leg_symbols = open_live.get("leg_symbols")
        if not isinstance(leg_symbols, dict):
            return open_live
        legs = getattr(pos, "double_strangle_legs", None)
        if not isinstance(legs, dict):
            return open_live
        for key in DOUBLE_STRANGLE_LEG_KEYS:
            leg = legs.get(key)
            if not isinstance(leg, dict) or not bool(leg.get("active", True)):
                continue
            sym = str(leg_symbols.get(key) or "").strip().upper()
            if sym in confirmed_closed:
                session.apply_double_strangle_leg_closed(key, 0.0)
        return _open_live_after_double_strangle_partial(session, open_live)
    sym = str(open_live.get("symbol") or "").strip().upper()
    if sym in confirmed_closed:
        session.clear_open_position()
        return None
    return open_live


def _record_manual_close_from_broker(
    *,
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any],
    raw: dict[str, Any],
) -> set[str]:
    pos = session.open_position()
    if pos is None:
        return set()
    symbols = set(_required_open_symbols(open_live, pos))
    if not symbols:
        return set()
    known_order_ids = {
        str(row.get("order_id") or "").strip()
        for row in _load_execution_ledger_rows()
        if _ledger_row_matches_worker_context(row, raw)
    }
    try:
        filled_orders = _api_get_option_orders(raw, status="filled")
    except Exception:
        return set()
    rows: list[dict[str, Any]] = []
    for order in filled_orders:
        order_id = str(order.get("order_id") or "").strip()
        symbol = _order_symbol(order)
        if not order_id or order_id in known_order_ids or symbol not in symbols or _order_side(order) != "sell":
            continue
        quantity = max(0, int(float(order.get("filled_quantity") or order.get("quantity") or 0) or 0))
        price = 0.0
        for key in ("avg_fill_price", "average_fill_price", "filled_price", "executed_price", "dealt_avg_price"):
            try:
                value = float(order.get(key) or 0)
                if value > 0:
                    price = value
                    break
            except (TypeError, ValueError):
                continue
        if quantity <= 0 or price <= 0:
            continue
        ts = _coerce_timestamp_seconds(order.get("filled_at") or order.get("updated_at") or order.get("created_at"))
        when = datetime.fromtimestamp(ts, timezone.utc) if ts > 0 else datetime.now(timezone.utc)
        ledger_row = {
            "at": when.isoformat(),
            "ts": int(when.timestamp()),
            "order_id": order_id,
            "symbol": symbol,
            "side": "sell",
            "contracts": quantity,
            "price": price,
            "source": "broker_manual_close",
            "event": "manual_close",
            "close_reason": "manual_close",
            "exit_reason": "manual_close",
            "strategy_variant": str(getattr(pos, "entry_strategy_variant", "") or "") or None,
            "entry_strategy_variant": str(getattr(pos, "entry_strategy_variant", "") or "") or None,
            **_worker_account_context(raw),
        }
        _copy_execution_fill_metadata(
            order,
            ledger_row,
            fallback_at=when.isoformat(),
            default_currency=True,
        )
        ledger_row.setdefault("filled_quantity", quantity)
        ledger_row.setdefault("avg_fill_price", price)
        rows.append(ledger_row)
    _append_execution_ledger_rows(rows)
    return {str(row.get("symbol") or "").strip().upper() for row in rows}


def _detect_unrecovered_worker_positions(
    *,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
    positions: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    checked_err: str | None = None
    if positions is None:
        positions, checked_err = _api_get_option_positions_checked(raw)
    if positions is None:
        return None, {"reason": checked_err or "positions_api_unavailable"}

    expiry = _expiry_for_resolve(raw, cfg, underlying=symbol)
    lots = _worker_unclosed_lots_from_ledger(symbol=symbol, expiry_date=expiry, raw=raw)
    if not lots:
        return [], None
    qty_by_symbol = _broker_qty_by_symbol(positions)
    live: list[dict[str, Any]] = []
    for sym, lot in lots.items():
        broker_qty = int(qty_by_symbol.get(sym) or 0)
        if broker_qty <= 0:
            continue
        qty = min(broker_qty, int(lot.get("quantity") or 0))
        if qty <= 0:
            continue
        live.append({**lot, "quantity": qty, "broker_quantity": broker_qty})
    live.sort(key=lambda x: (int(x.get("entry_ts") or 0), str(x.get("right") or ""), float(x.get("strike") or 0.0)))
    return live, None


def _open_live_symbols(open_live: dict[str, Any] | None) -> set[str]:
    if not isinstance(open_live, dict):
        return set()
    syms = set()
    for key in ("symbol", "call_symbol", "put_symbol"):
        sym = str(open_live.get(key) or "").strip().upper()
        if sym:
            syms.add(sym)
    leg_symbols = open_live.get("leg_symbols")
    if isinstance(leg_symbols, dict):
        for sym_raw in leg_symbols.values():
            sym = str(sym_raw or "").strip().upper()
            if sym:
                syms.add(sym)
    return syms


def _unrecovered_entry_guard(
    *,
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
) -> dict[str, Any] | None:
    if session.open_position() is not None:
        return None
    live, err = _detect_unrecovered_worker_positions(raw=raw, cfg=cfg, symbol=symbol)
    if err is not None:
        return {
            "reason": "positions_api_unconfirmed",
            "detail": err,
            "blocked": True,
        }
    known = _open_live_symbols(open_live)
    unknown = [x for x in (live or []) if str(x.get("symbol") or "").strip().upper() not in known]
    if not unknown:
        return None
    return {
        "reason": "unrecovered_worker_open_position",
        "blocked": True,
        "symbols": [str(x.get("symbol") or "") for x in unknown],
        "positions": unknown,
    }


def _open_state_path_for_symbol(symbol: str, *, multi_symbol: bool = False) -> str:
    if not multi_symbol:
        return OPEN_STATE_FILE
    sym = re.sub(r"[^A-Z0-9_]+", "_", str(symbol or "").strip().upper().replace(".", "_")).strip("_")
    if not sym:
        sym = "UNKNOWN"
    return os.path.join(os.path.dirname(OPEN_STATE_FILE), f"live_worker_open_state_{sym}.json")


def _remove_open_state_file(state_file: str | None = None) -> None:
    path = state_file or OPEN_STATE_FILE
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _load_open_state_snapshot(state_file: str | None = None) -> dict[str, Any] | None:
    path = state_file or OPEN_STATE_FILE
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _open_state_snapshot_saved_at(state_file: str | None = None) -> str | None:
    snap = _load_open_state_snapshot(state_file)
    if not isinstance(snap, dict):
        return None
    ts = str(snap.get("saved_at") or "").strip()
    return ts or None


def _sync_open_state_snapshot(
    *,
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    symbol: str,
    session_date: str,
    raw: dict[str, Any] | None = None,
    state_file: str | None = None,
) -> None:
    path = state_file or OPEN_STATE_FILE
    pos = session.open_position()
    if pos is not None:
        # Stamp the entry once.  After a controlled release switch the exit
        # side can continue to identify the position's original release.
        if not str(getattr(pos, "entry_strategy_release_id", "") or "").strip():
            pos.entry_strategy_release_id = str(_ACTIVE_STRATEGY_RELEASE.get("release_id") or "").strip()
        if not str(getattr(pos, "entry_strategy_config_hash", "") or "").strip():
            pos.entry_strategy_config_hash = str(_ACTIVE_STRATEGY_RELEASE.get("config_hash") or "").strip()
    payload = _open_position_to_payload(pos)
    required_symbols = _required_open_symbols(open_live, pos)
    if payload is None or not required_symbols:
        _remove_open_state_file(path)
        return
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    doc = {
        "version": 1,
        "instance": _WORKER_INSTANCE,
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "symbol": str(symbol or "").strip().upper(),
        "session_date": str(session_date or "").strip(),
        "owner_id": _API_LOCAL_OWNER or None,
        "account_id": _effective_account_id(raw) or None,
        "broker_provider": _effective_broker_provider(raw) or None,
        "worker_instance_id": os.getenv("MT_WORKER_INSTANCE_ID") or None,
        "strategy_release_release_id": _ACTIVE_STRATEGY_RELEASE.get("release_id"),
        "strategy_release_config_hash": _ACTIVE_STRATEGY_RELEASE.get("config_hash"),
        "position_ownership": {
            "owner_id": _API_LOCAL_OWNER or None,
            "account_id": _effective_account_id(raw) or None,
            "broker_provider": _effective_broker_provider(raw) or None,
            "worker_instance_id": os.getenv("MT_WORKER_INSTANCE_ID") or None,
        },
        "open_live": open_live,
        "required_symbols": required_symbols,
        "open_position": payload,
    }
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(doc, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def _restore_open_state_from_snapshot(
    *,
    session: Qqq0dteLiveSession,
    raw: dict[str, Any],
    symbol: str,
    positions: list[dict[str, Any]] | None = None,
    state_file: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    path = state_file or OPEN_STATE_FILE
    snap = _load_open_state_snapshot(path)
    if not isinstance(snap, dict):
        return None, None
    if str(snap.get("instance") or _WORKER_INSTANCE).strip().lower() != _WORKER_INSTANCE:
        return None, None
    qsym = str(symbol or "").strip().upper()
    if str(snap.get("symbol") or "").strip().upper() != qsym:
        return None, None
    snap_owner = str(snap.get("owner_id") or "").strip().lower()
    if _API_LOCAL_OWNER and not snap_owner:
        return None, {
            "restored": False,
            "source": "snapshot",
            "reason": "snapshot_owner_missing",
            **_worker_account_context(raw),
        }
    if snap_owner and _API_LOCAL_OWNER and snap_owner != _API_LOCAL_OWNER:
        return None, None
    snap_account_id = str(snap.get("account_id") or "").strip()
    current_account_id = _effective_account_id(raw)
    if current_account_id and not snap_account_id:
        return None, {
            "restored": False,
            "source": "snapshot",
            "reason": "snapshot_account_missing",
            "account_id": current_account_id,
            **_worker_account_context(raw),
        }
    if snap_account_id and current_account_id and snap_account_id != current_account_id:
        return None, {
            "restored": False,
            "source": "snapshot",
            "reason": "snapshot_account_mismatch",
            "snapshot_account_id": snap_account_id,
            "account_id": current_account_id,
            **_worker_account_context(raw),
        }
    snap_broker_provider = str(snap.get("broker_provider") or "").strip().lower()
    current_broker_provider = _effective_broker_provider(raw)
    if current_broker_provider and not snap_broker_provider:
        return None, {
            "restored": False,
            "source": "snapshot",
            "reason": "snapshot_broker_missing",
            "broker_provider": current_broker_provider,
            **_worker_account_context(raw),
        }
    if snap_broker_provider and current_broker_provider and snap_broker_provider != current_broker_provider:
        return None, {
            "restored": False,
            "source": "snapshot",
            "reason": "snapshot_broker_mismatch",
            "snapshot_broker_provider": snap_broker_provider,
            "broker_provider": current_broker_provider,
            **_worker_account_context(raw),
        }
    snap_instance_id = str(snap.get("worker_instance_id") or "").strip()
    current_instance_id = str(os.getenv("MT_WORKER_INSTANCE_ID") or "").strip()
    if snap_instance_id and current_instance_id and snap_instance_id != current_instance_id:
        return None, {
            "restored": False,
            "source": "snapshot",
            "reason": "snapshot_worker_instance_mismatch",
            "snapshot_worker_instance_id": snap_instance_id,
            "worker_instance_id": current_instance_id,
            **_worker_account_context(raw),
        }
    open_live = snap.get("open_live")
    pos = _open_position_from_payload(snap.get("open_position"))
    if not isinstance(open_live, dict) or pos is None:
        _remove_open_state_file(path)
        return None, None
    required_symbols = _required_open_symbols(open_live, pos)
    if not required_symbols:
        _remove_open_state_file(path)
        return None, None
    broker_positions = positions if positions is not None else _api_get_option_positions(raw)
    qty_by_symbol: dict[str, int] = {}
    for row in broker_positions:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("symbol") or "").strip().upper()
        qty = max(0, int(float(row.get("quantity") or 0) or 0))
        if sym and qty > 0:
            qty_by_symbol[sym] = qty
    need_qty = max(1, int(getattr(pos, "contracts", 1) or 1))
    if any(int(qty_by_symbol.get(sym) or 0) < need_qty for sym in required_symbols):
        _remove_open_state_file(path)
        return None, None
    session.restore_open_position(pos)
    session.set_trades_today_count(pos.entry_time.date(), max(1, session.trades_today_count(pos.entry_time.date())))
    meta: dict[str, Any] = {
        "restored": True,
        "source": "snapshot",
        **_worker_account_context(raw),
        "restored_at": datetime.now(timezone.utc).isoformat(),
        "snapshot_saved_at": snap.get("saved_at"),
        "entry_time": pos.entry_time.isoformat(),
        "contracts": need_qty,
        "position_ownership": "owned",
        "worker_instance_id": current_instance_id or None,
        "entry_strategy_release_id": str(getattr(pos, "entry_strategy_release_id", "") or snap.get("strategy_release_release_id") or "").strip() or None,
        "entry_strategy_config_hash": str(getattr(pos, "entry_strategy_config_hash", "") or snap.get("strategy_release_config_hash") or "").strip() or None,
    }
    if str(getattr(pos, "side", "") or "") == "strangle":
        meta.update(
            {
                "mode": "strangle",
                "call_symbol": str(open_live.get("call_symbol") or ""),
                "put_symbol": str(open_live.get("put_symbol") or ""),
            }
        )
    elif str(getattr(pos, "side", "") or "") == "double_strangle":
        meta.update(
            {
                "mode": "double_strangle",
                "leg_symbols": open_live.get("leg_symbols") if isinstance(open_live.get("leg_symbols"), dict) else {},
            }
        )
    else:
        meta.update({"mode": "single", "symbol": str(open_live.get("symbol") or "")})
    return open_live, meta


def _restore_open_state_from_broker(
    *,
    session: Qqq0dteLiveSession,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
    positions: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """
    从券商真实持仓 + 本地执行账本恢复当前 Worker 的未平仓状态。
    仅恢复当前标的、当前实例对应的 QQQ 期权持仓；不接管其它手工仓位。
    """
    positions = positions if positions is not None else _api_get_option_positions(raw)
    if not positions:
        return None, None
    qsym = str(symbol or "").strip().upper()
    same_day_expiry = _expiry_for_resolve(raw, cfg, underlying=symbol)
    lots = _worker_unclosed_lots_from_ledger(symbol=symbol, expiry_date=same_day_expiry, raw=raw)
    live_rows: list[dict[str, Any]] = []
    qty_by_symbol = _broker_qty_by_symbol(positions)
    for pos in positions:
        sym = str(pos.get("symbol") or "").strip().upper()
        meta = _parse_option_symbol_meta(sym)
        if not meta or meta.get("underlying") != qsym.replace(".US", ""):
            continue
        qty = max(0, int(float(pos.get("quantity") or 0) or 0))
        if qty <= 0:
            continue
        cost = float(pos.get("cost_price") or 0.0)
        lot = lots.get(sym)
        if not isinstance(lot, dict):
            continue
        lot_qty = max(0, int(lot.get("quantity") or 0))
        earliest_ts = int(lot.get("entry_ts") or 0)
        worker_qty = min(qty, lot_qty)
        if worker_qty <= 0:
            continue
        entry_px = cost
        if float(lot.get("entry_px") or 0.0) > 0:
            entry_px = float(lot.get("entry_px") or 0.0)
        live_rows.append(
            {
                **meta,
                "quantity": worker_qty,
                "broker_quantity": int(qty_by_symbol.get(sym) or qty),
                "entry_px": float(entry_px) if entry_px > 0 else float(cost),
                "entry_ts": earliest_ts,
            }
        )
    if not live_rows:
        return None, None
    live_rows.sort(key=lambda x: (str(x.get("expiry_date") or ""), str(x.get("right") or ""), float(x.get("strike") or 0.0)))
    same_day = [x for x in live_rows if str(x.get("expiry_date") or "") == same_day_expiry]
    active = same_day if same_day else live_rows
    latest_entry_ts = max(int(x.get("entry_ts") or 0) for x in active)
    recent_cutoff = latest_entry_ts - 300 if latest_entry_ts > 0 else 0
    recent_active = [x for x in active if int(x.get("entry_ts") or 0) >= recent_cutoff] if recent_cutoff > 0 else list(active)
    calls = [x for x in recent_active if str(x.get("right") or "") == "call"]
    puts = [x for x in recent_active if str(x.get("right") or "") == "put"]
    restored_at = datetime.now(timezone.utc).isoformat()
    if str(getattr(cfg, "strategy_variant", "") or "").strip().lower() == "morning_double_strangle" and len(calls) >= 2 and len(puts) >= 2:
        calls2 = sorted(calls, key=lambda x: float(x.get("strike") or 0.0))
        puts2 = sorted(puts, key=lambda x: float(x.get("strike") or 0.0))
        call_short = calls2[0]
        call_long = calls2[-1]
        put_long = puts2[0]
        put_short = puts2[-1]
        selected = {
            "call_long": call_long,
            "call_short": call_short,
            "put_long": put_long,
            "put_short": put_short,
        }
        entry_ts = min(
            [int(x.get("entry_ts") or 0) for x in selected.values() if int(x.get("entry_ts") or 0) > 0]
            or [int(datetime.now(timezone.utc).timestamp())]
        )
        entry_dt = datetime.fromtimestamp(entry_ts, timezone.utc).astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
        legs = {
            key: {
                "right": str(row.get("right") or ""),
                "strike": float(row.get("strike") or 0.0),
                "entry_px": float(row.get("entry_px") or 0.0),
                "active": True,
                "strikes_otm": int(getattr(cfg, f"double_strangle_{key}_strikes_otm", 0) or 0),
            }
            for key, row in selected.items()
        }
        qty = max(1, min(int(row.get("quantity") or 1) for row in selected.values()))
        cost = sum(float(x.get("entry_px") or 0.0) for x in legs.values())
        pos = OpenPosition(
            side="double_strangle",
            strike=0.0,
            call_strike=float(call_short.get("strike") or 0.0),
            put_strike=float(put_short.get("strike") or 0.0),
            entry_bar_index=0,
            entry_time=entry_dt,
            entry_px=cost,
            call_entry_px=float(legs["call_long"]["entry_px"]) + float(legs["call_short"]["entry_px"]),
            put_entry_px=float(legs["put_long"]["entry_px"]) + float(legs["put_short"]["entry_px"]),
            strangle_original_entry_px=cost,
            contracts=qty,
            entry_strategy_release_id=str(call_long.get("entry_strategy_release_id") or call_short.get("entry_strategy_release_id") or put_long.get("entry_strategy_release_id") or put_short.get("entry_strategy_release_id") or "").strip(),
            entry_strategy_config_hash=str(call_long.get("entry_strategy_config_hash") or call_short.get("entry_strategy_config_hash") or put_long.get("entry_strategy_config_hash") or put_short.get("entry_strategy_config_hash") or "").strip(),
            call_strikes_otm=int(getattr(cfg, "double_strangle_call_short_strikes_otm", 0) or 0),
            put_strikes_otm=int(getattr(cfg, "double_strangle_put_short_strikes_otm", 0) or 0),
            double_strangle_legs=legs,
            entry_strategy_variant=_restore_entry_variant_for_mode(cfg, "double_strangle"),
        )
        leg_symbols = {key: str(row.get("symbol") or "") for key, row in selected.items()}
        session.restore_open_position(pos)
        session.set_trades_today_count(entry_dt.date(), max(1, session.trades_today_count(entry_dt.date())))
        return (
            {"mode": "double_strangle", "leg_symbols": leg_symbols},
            {
                "restored": True,
                "source": "broker_ledger",
                "mode": "double_strangle",
                **_worker_account_context(raw),
                "restored_at": restored_at,
                "leg_symbols": leg_symbols,
                "entry_time": entry_dt.isoformat(),
                "contracts": pos.contracts,
            },
        )
    if calls and puts:
        call_row = sorted(calls, key=lambda x: (int(x.get("entry_ts") or 0), float(x.get("strike") or 0.0)), reverse=True)[0]
        put_row = sorted(puts, key=lambda x: (int(x.get("entry_ts") or 0), float(x.get("strike") or 0.0)), reverse=True)[0]
        entry_ts = min([x for x in [int(call_row.get("entry_ts") or 0), int(put_row.get("entry_ts") or 0)] if x > 0] or [int(datetime.now(timezone.utc).timestamp())])
        entry_dt = datetime.fromtimestamp(entry_ts, timezone.utc).astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
        pos = OpenPosition(
            side="strangle",
            strike=0.0,
            call_strike=float(call_row.get("strike") or 0.0),
            put_strike=float(put_row.get("strike") or 0.0),
            entry_bar_index=0,
            entry_time=entry_dt,
            entry_px=float(call_row.get("entry_px") or 0.0) + float(put_row.get("entry_px") or 0.0),
            call_entry_px=float(call_row.get("entry_px") or 0.0),
            put_entry_px=float(put_row.get("entry_px") or 0.0),
            strangle_original_entry_px=float(call_row.get("entry_px") or 0.0) + float(put_row.get("entry_px") or 0.0),
            contracts=max(1, min(int(call_row.get("quantity") or 1), int(put_row.get("quantity") or 1))),
            entry_strategy_release_id=str(call_row.get("entry_strategy_release_id") or put_row.get("entry_strategy_release_id") or "").strip(),
            entry_strategy_config_hash=str(call_row.get("entry_strategy_config_hash") or put_row.get("entry_strategy_config_hash") or "").strip(),
            call_strikes_otm=int(getattr(cfg, "call_strikes_otm", 0) or 0),
            put_strikes_otm=int(getattr(cfg, "put_strikes_otm", 0) or 0),
            entry_strategy_variant=_restore_entry_variant_for_mode(cfg, "strangle"),
        )
        session.restore_open_position(pos)
        session.set_trades_today_count(entry_dt.date(), max(1, session.trades_today_count(entry_dt.date())))
        return (
            {"mode": "strangle", "call_symbol": str(call_row.get("symbol") or ""), "put_symbol": str(put_row.get("symbol") or "")},
            {
                "restored": True,
                "source": "broker_ledger",
                "mode": "strangle",
                **_worker_account_context(raw),
                "restored_at": restored_at,
                "call_symbol": str(call_row.get("symbol") or ""),
                "put_symbol": str(put_row.get("symbol") or ""),
                "entry_time": entry_dt.isoformat(),
                "contracts": pos.contracts,
            },
        )
    single = sorted(
        recent_active,
        key=lambda x: (int(x.get("entry_ts") or 0), str(x.get("expiry_date") or ""), float(x.get("strike") or 0.0)),
        reverse=True,
    )[0]
    side = "long_call" if str(single.get("right") or "") == "call" else "long_put"
    entry_ts = int(single.get("entry_ts") or 0) or int(datetime.now(timezone.utc).timestamp())
    entry_dt = datetime.fromtimestamp(entry_ts, timezone.utc).astimezone(ZoneInfo("America/New_York")).replace(tzinfo=None)
    pos = OpenPosition(
        side=side,
        strike=float(single.get("strike") or 0.0),
        entry_bar_index=0,
        entry_time=entry_dt,
        entry_px=float(single.get("entry_px") or 0.0),
        contracts=max(1, int(single.get("quantity") or 1)),
        entry_strategy_release_id=str(single.get("entry_strategy_release_id") or "").strip(),
        entry_strategy_config_hash=str(single.get("entry_strategy_config_hash") or "").strip(),
        entry_strategy_variant=_restore_entry_variant_for_mode(cfg, "single"),
    )
    session.restore_open_position(pos)
    session.set_trades_today_count(entry_dt.date(), max(1, session.trades_today_count(entry_dt.date())))
    return (
        {"mode": "single", "symbol": str(single.get("symbol") or "")},
        {
            "restored": True,
            "source": "broker_ledger",
            "mode": "single",
            **_worker_account_context(raw),
            "restored_at": restored_at,
            "symbol": str(single.get("symbol") or ""),
            "entry_time": entry_dt.isoformat(),
            "contracts": pos.contracts,
        },
    )


def _restore_open_state_on_startup(
    *,
    session: Qqq0dteLiveSession,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
    state_file: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    positions = _api_get_option_positions(raw)
    open_live, meta = _restore_open_state_from_snapshot(
        session=session,
        raw=raw,
        symbol=symbol,
        positions=positions,
        state_file=state_file,
    )
    if open_live:
        return open_live, meta
    if state_file and os.path.abspath(state_file) != os.path.abspath(OPEN_STATE_FILE):
        open_live, meta = _restore_open_state_from_snapshot(
            session=session,
            raw=raw,
            symbol=symbol,
            positions=positions,
            state_file=OPEN_STATE_FILE,
        )
        if open_live:
            return open_live, {
                **(meta or {}),
                "source": "legacy_snapshot",
                "migrated_from": OPEN_STATE_FILE,
                "migrated_to": state_file,
            }
    return _restore_open_state_from_broker(
        session=session,
        raw=raw,
        cfg=cfg,
        symbol=symbol,
        positions=positions,
    )


def _win_singleton_mutex_name() -> str:
    """0dte 与历史版本共用同一互斥体名，避免新旧 Worker 各持一名导致双进程争用同一 pid/runtime。"""
    if _WORKER_INSTANCE == "0dte":
        return "Global\\OpenClaw_QQQ_0DTE_LiveWorker_Singleton_v1"
    return f"Global\\OpenClaw_QQQ_LiveWorker_{_WORKER_INSTANCE}_v1"


def _acquire_process_singleton_or_exit() -> None:
    """
    保证每个实例（0dte / 1dte / …）全机仅一个 live worker。
    Windows：全局 Mutex；其它：flock 锁文件（非阻塞）。
    第二个实例立即退出 0，不写 pid / 不覆盖 runtime。
    """
    global _SINGLETON_WIN_MUTEX_HANDLE, _SINGLETON_POSIX_LOCK_FD
    if os.name == "nt":
        import ctypes

        ERROR_ALREADY_EXISTS = 183
        kernel32 = ctypes.windll.kernel32
        kernel32.SetLastError(0)
        mutex_name = _win_singleton_mutex_name()
        h = kernel32.CreateMutexW(None, False, mutex_name)
        if not h:
            sys.exit(1)
        if int(kernel32.GetLastError() or 0) == ERROR_ALREADY_EXISTS:
            try:
                kernel32.CloseHandle(h)
            except Exception:
                pass
            print(
                f"[qqq_live_worker] instance={_WORKER_INSTANCE} mutex busy (another copy running), exit 0.",
                file=sys.stderr,
            )
            sys.exit(0)
        _SINGLETON_WIN_MUTEX_HANDLE = h
        return
    import fcntl

    try:
        fd = os.open(_SINGLETON_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o644)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
        _SINGLETON_POSIX_LOCK_FD = fd
    except OSError:
        sys.exit(0)


def _release_process_singleton() -> None:
    global _SINGLETON_WIN_MUTEX_HANDLE, _SINGLETON_POSIX_LOCK_FD
    if os.name == "nt":
        import ctypes

        h = _SINGLETON_WIN_MUTEX_HANDLE
        _SINGLETON_WIN_MUTEX_HANDLE = None
        if h:
            try:
                ctypes.windll.kernel32.CloseHandle(h)
            except Exception:
                pass
        return
    import fcntl

    fd = _SINGLETON_POSIX_LOCK_FD
    _SINGLETON_POSIX_LOCK_FD = None
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        os.close(fd)
    except Exception:
        pass


def _write_pid() -> None:
    try:
        with open(PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass


def _remove_pid() -> None:
    try:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
    except Exception:
        pass


def _write_runtime(data: dict[str, Any], *, force: bool = False) -> None:
    global _LAST_RUNTIME_DIGEST, _LAST_RUNTIME_TS, _LAST_RUNTIME_MONITOR_MONO
    try:
        ctx = _worker_account_context()
        out = {
            **data,
            **{k: v for k, v in _runtime_realtime_push_fields().items() if k not in data},
            **{k: v for k, v in ctx.items() if not data.get(k)},
            **_strategy_release_fields(),
            "worker_id": str(os.getenv("MT_WORKER_INSTANCE_ID") or os.getenv("MT_WORKER_ID") or _WORKER_INSTANCE).strip(),
            "strategy_release_loaded_at": _RELEASE_LOADED_AT or None,
            "strategy_release_loaded_by": _RELEASE_LOADED_BY or None,
            **_shadow_runtime_fields(),
            "strategy_release_load_state": _RELEASE_LOAD_STATE,
            "strategy_release_switch_request_id": _RELEASE_SWITCH_REQUEST_ID or None,
            "strategy_release_position_policy": _RELEASE_POSITION_POLICY or None,
            "decision_tail_rev": LIVE_WORKER_DECISION_TAIL_REV,
            "decision_tail_path": DECISION_TAIL_FILE,
            "decision_archive_dir": _decision_archive_dir(),
            "decision_archive_retention_days": DECISION_ARCHIVE_RETENTION_DAYS,
        }
        digest = json.dumps(out, ensure_ascii=False, default=str, sort_keys=True)
        now = time.monotonic()
        if not force and digest == _LAST_RUNTIME_DIGEST and (now - _LAST_RUNTIME_TS) < 3.0:
            return
        parent = os.path.dirname(RUNTIME_FILE)
        if parent:
            os.makedirs(parent, exist_ok=True)
        temp_file = f"{RUNTIME_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(temp_file, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2, default=str)
                f.write("\n")
            # Readers see either the previous complete document or this new one.
            os.replace(temp_file, RUNTIME_FILE)
        finally:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        _LAST_RUNTIME_DIGEST = digest
        _LAST_RUNTIME_TS = now
        owner = str(ctx.get("owner_id") or _API_LOCAL_OWNER or "").strip()
        if owner and (force or now - _LAST_RUNTIME_MONITOR_MONO >= 10.0):
            try:
                from api.services.runtime_monitor_service import refresh_runtime_monitor

                refresh_runtime_monitor(instance=_WORKER_INSTANCE, owner_id=owner, broker_read_requested=False)
                _LAST_RUNTIME_MONITOR_MONO = now
            except Exception:
                pass
    except Exception:
        pass


def _remove_runtime() -> None:
    try:
        if os.path.exists(RUNTIME_FILE):
            os.remove(RUNTIME_FILE)
    except Exception:
        pass


def _maybe_refresh_strategy_recommendation(
    *,
    symbol: str,
    cfg: Qqq0dteConfig,
    bars: list[Bar],
    today_d: date,
    rt_fields: dict[str, Any],
    vix_change_pct: float,
) -> None:
    """每 10 分钟写入一次系统推荐 JSON，仅供前端展示，与下单无关。"""
    global _LAST_STRATEGY_REC_WALL
    now = time.time()
    if _LAST_STRATEGY_REC_WALL and (now - _LAST_STRATEGY_REC_WALL) < 600.0:
        return
    try:
        from mcp_server.strategy_qqq_0dte.strategy_recommendation import compute_strategy_recommendation

        payload = compute_strategy_recommendation(
            symbol=symbol,
            cfg=cfg,
            bars=bars,
            today_d=today_d,
            rt_fields=rt_fields,
            vix_change_pct=float(vix_change_pct),
        )
        out_path = os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "strategy_recommendation.json")
        parent = os.path.dirname(out_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
        _LAST_STRATEGY_REC_WALL = now
        try:
            err_path = os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "strategy_recommendation_error.json")
            if os.path.isfile(err_path):
                os.remove(err_path)
        except Exception:
            pass
    except Exception as e:
        err_path = os.path.join(ROOT, "data", f"qqq_{_WORKER_INSTANCE}", "strategy_recommendation_error.json")
        try:
            ep = os.path.dirname(err_path)
            if ep:
                os.makedirs(ep, exist_ok=True)
            with open(err_path, "w", encoding="utf-8") as ef:
                json.dump(
                    {
                        "at": datetime.now(timezone.utc).isoformat(),
                        "error": str(e),
                        "traceback": traceback.format_exc(),
                    },
                    ef,
                    ensure_ascii=False,
                    indent=2,
                )
                ef.write("\n")
        except Exception:
            pass
        print(f"[qqq_0dte_live_worker] strategy_recommendation failed: {e}", file=sys.stderr)


def _load_worker_config(path: str) -> dict[str, Any]:
    try:
        # Owner-scoped configs may be written with a UTF-8 BOM and can contain
        # an accidental control character in a human note.  Tolerate those
        # serialization artifacts so legacy API credentials (api_key/api_bearer_token)
        # are not silently dropped and the Worker does not fall back to an
        # unauthenticated default config.
        with open(path, "r", encoding="utf-8-sig") as f:
            text = f.read()
        text = "".join(ch for ch in text if ch in "\t\n\r" or ord(ch) >= 0x20)
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_cfg(raw: dict[str, Any]) -> tuple[Qqq0dteConfig, dict[str, Any]]:
    strat = raw.get("strategy_config") if isinstance(raw.get("strategy_config"), dict) else {}
    cfg = Qqq0dteConfig.from_dict(strat)
    # 网关/券商返回的无时区 K 线时刻，在境内环境常为「北京时间墙钟」而非 UTC。
    # 顶层 kline_wall_clock_timezone 优先于 strategy_config.assume_bars_timezone。
    # auto 由行情来源元数据和新鲜度检测决定，不写入策略时区字段。
    kwtz = raw.get("kline_wall_clock_timezone")
    if isinstance(kwtz, str) and kwtz.strip() and kwtz.strip().lower() != "auto":
        cfg.assume_bars_timezone = kwtz.strip()
    else:
        top_tz = raw.get("assume_bars_timezone")
        if isinstance(top_tz, str) and top_tz.strip():
            cfg.assume_bars_timezone = top_tz.strip()
    return cfg, raw


def _hhmm_minutes(value: Any, *, field: str, errors: list[str]) -> int | None:
    text = str(value or "").strip()
    try:
        hour, minute = (int(x) for x in text.split(":", 1))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
        return hour * 60 + minute
    except Exception:
        errors.append(f"{field} must be HH:MM")
        return None


def _validate_0dte_config(raw: dict[str, Any], cfg: Qqq0dteConfig) -> dict[str, Any]:
    """Fail closed on contradictory entry/exit windows before the worker trades."""
    errors: list[str] = []
    warnings: list[str] = []
    strategy = _normal_strategy_variant(getattr(cfg, "strategy_variant", ""))
    if strategy == "multi_strategy" and "oa_orb_credit_60m_0dte" in str(cfg.multi_strategy_variants):
        errors.append("native_credit_spread_requires_standalone_0dte_worker")
    variants = _multi_strategy_variants_from_cfg(cfg) if strategy == "multi_strategy" else [strategy]
    for variant in variants:
        variant_cfg = cfg.for_variant(variant) if strategy == "multi_strategy" else cfg
        if variant in {"morning_strangle", "morning_strangle_pro", "morning_directional", "morning_double_strangle"}:
            start = _hhmm_minutes(getattr(variant_cfg, "strangle_entry_start_hhmm_et", None), field=f"{variant}.strangle_entry_start_hhmm_et", errors=errors)
            end = _hhmm_minutes(getattr(variant_cfg, "strangle_entry_end_hhmm_et", None), field=f"{variant}.strangle_entry_end_hhmm_et", errors=errors)
            close = _hhmm_minutes(getattr(variant_cfg, "strangle_force_close_hhmm_et", None), field=f"{variant}.strangle_force_close_hhmm_et", errors=errors)
        elif variant in {"reaction_zone", "reaction_zone_pro"}:
            start = _hhmm_minutes(getattr(variant_cfg, "reaction_zone_entry_start_hhmm_et", None), field=f"{variant}.reaction_zone_entry_start_hhmm_et", errors=errors)
            end = _hhmm_minutes(getattr(variant_cfg, "reaction_zone_entry_end_hhmm_et", None), field=f"{variant}.reaction_zone_entry_end_hhmm_et", errors=errors)
            close = _hhmm_minutes(getattr(variant_cfg, "reaction_zone_force_close_hhmm_et", None), field=f"{variant}.reaction_zone_force_close_hhmm_et", errors=errors)
        elif variant == "gamma_scalping":
            start = _hhmm_minutes(getattr(variant_cfg, "gamma_entry_start_hhmm_et", None), field=f"{variant}.gamma_entry_start_hhmm_et", errors=errors)
            end = _hhmm_minutes(getattr(variant_cfg, "gamma_entry_end_hhmm_et", None), field=f"{variant}.gamma_entry_end_hhmm_et", errors=errors)
            close = _hhmm_minutes(getattr(variant_cfg, "gamma_force_close_hhmm_et", None), field=f"{variant}.gamma_force_close_hhmm_et", errors=errors)
        elif variant == "gamma_pro":
            start = _hhmm_minutes(getattr(variant_cfg, "gamma_pro_entry_start_hhmm_et", None), field=f"{variant}.gamma_pro_entry_start_hhmm_et", errors=errors)
            end = _hhmm_minutes(getattr(variant_cfg, "gamma_pro_entry_end_hhmm_et", None), field=f"{variant}.gamma_pro_entry_end_hhmm_et", errors=errors)
            close = _hhmm_minutes(getattr(variant_cfg, "gamma_pro_force_close_hhmm_et", None), field=f"{variant}.gamma_pro_force_close_hhmm_et", errors=errors)
            afternoon = _hhmm_minutes(getattr(variant_cfg, "gamma_pro_afternoon_start_hhmm_et", None), field=f"{variant}.gamma_pro_afternoon_start_hhmm_et", errors=errors)
            if afternoon is not None and close is not None and afternoon >= close:
                errors.append("gamma_pro_afternoon_start_hhmm_et must be before gamma_pro_force_close_hhmm_et")
        elif variant == "opening_orb_retest_pro":
            start = _hhmm_minutes(getattr(variant_cfg, "orb_retest_entry_start_hhmm_et", None), field=f"{variant}.orb_retest_entry_start_hhmm_et", errors=errors)
            end = _hhmm_minutes(getattr(variant_cfg, "orb_retest_entry_end_hhmm_et", None), field=f"{variant}.orb_retest_entry_end_hhmm_et", errors=errors)
            close = _hhmm_minutes(getattr(variant_cfg, "orb_retest_force_close_hhmm_et", None), field=f"{variant}.orb_retest_force_close_hhmm_et", errors=errors)
        elif variant == "oa_orb_60m_0dte":
            errors.append("research_only_strategy_not_live_publishable:oa_orb_60m_0dte 仅支持 0DTE 回测和影子研究。")
            continue
        elif variant == "oa_orb_credit_60m_0dte":
            from mcp_server.strategy_qqq_0dte.credit_spread import validate_config
            try:
                validate_config(variant_cfg)
            except ValueError as exc:
                errors.append(str(exc))
            if strategy == "multi_strategy" or _WORKER_INSTANCE != "0dte":
                errors.append("native_credit_spread_requires_standalone_0dte_worker")
            continue
        elif variant in {"iron_butterfly", "iron_condor"}:
            # Four-leg simulation is an explicit local execution model.  It
            # never reaches broker order submission; live publish remains
            # blocked by the workflow layer until native broker support exists.
            from mcp_server.strategy_qqq_0dte.iron_spread import validate_config
            try:
                validate_config(variant_cfg, variant)
                if raw.get("iron_spread_local_simulation_enabled") is not True:
                    errors.append(
                        f"research_only_strategy_not_live_publishable:{variant} "
                        "iron_spread_local_simulation_not_explicitly_enabled"
                    )
                warnings.append(f"{variant}_local_simulation_only:四腿仅在本地模拟账本中成交，不会向券商提交订单。")
            except ValueError as exc:
                errors.append(str(exc))
            continue
        else:
            continue
        if start is not None and end is not None and start >= end:
            errors.append(f"{variant} entry start must be before entry end")
        if end is not None and close is not None and end >= close:
            errors.append(f"{variant} entry end must be before force close")
    try:
        if int(getattr(cfg, "max_trades_per_day", 0) or 0) < 1:
            errors.append("max_trades_per_day must be at least 1")
    except Exception:
        errors.append("max_trades_per_day must be an integer")
    try:
        if float(getattr(cfg, "max_hold_minutes", 0) or 0) <= 0:
            errors.append("max_hold_minutes must be positive")
    except Exception:
        errors.append("max_hold_minutes must be numeric")
    if float(getattr(cfg, "strangle_stop_loss_return", 0.0) or 0.0) <= 0 and strategy in {"morning_strangle", "morning_strangle_pro"}:
        warnings.append("strangle_stop_loss_return is disabled; only leg/time exits protect the combo")
    return {"valid": not errors, "errors": errors, "warnings": warnings, "strategy_variant": strategy, "variants": variants}


def _bar_to_utc_iso(dt: datetime, cfg: Qqq0dteConfig) -> str:
    """
    Bar.date 在引擎里多为 naive：按 cfg.assume_bars_timezone 视为该时区的墙钟时刻，
    再转为 UTC，输出与 last_loop_at 一致的带偏移 ISO（+00:00），避免与无时区字符串混用产生误解。
    """
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).isoformat()
    tz_name = (getattr(cfg, "assume_bars_timezone", None) or "UTC").strip() or "UTC"
    try:
        local_tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        local_tz = timezone.utc
    return dt.replace(tzinfo=local_tz).astimezone(timezone.utc).isoformat()


def _bar_to_utc_datetime(dt: datetime, cfg: Qqq0dteConfig) -> datetime:
    """将 bar 墙钟时刻规范为 UTC aware datetime。"""
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    tz_name = (getattr(cfg, "assume_bars_timezone", None) or "UTC").strip() or "UTC"
    try:
        local_tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        local_tz = timezone.utc
    return dt.replace(tzinfo=local_tz).astimezone(timezone.utc)


def _bar_debug_fields(dt: datetime, cfg: Qqq0dteConfig) -> dict[str, Any]:
    naive = dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    return {
        "last_bar": _bar_to_utc_iso(dt, cfg),
        "last_bar_naive_wall": naive.isoformat(sep="T", timespec="seconds"),
        "assume_bars_timezone": str(getattr(cfg, "assume_bars_timezone", None) or "UTC"),
    }


def _action_bar_fields(dt: datetime, cfg: Qqq0dteConfig) -> dict[str, str]:
    naive = dt.replace(tzinfo=None) if dt.tzinfo is not None else dt
    return {
        "bar_utc": _bar_to_utc_iso(dt, cfg),
        "bar_naive_wall": naive.isoformat(sep="T", timespec="seconds"),
    }


def _rollback_unsubmitted_entry_signal(
    session: Qqq0dteLiveSession,
    *,
    session_date: date,
    pos_before_bar: OpenPosition | None,
    trades_today_before_bar: int,
) -> dict[str, Any]:
    trades_after_signal = session.trades_today_count(session_date)
    session.restore_open_position(pos_before_bar)
    session.set_trades_today_count(session_date, trades_today_before_bar)
    return {
        "rolled_back_unsubmitted_entry": True,
        "trades_today_before": int(trades_today_before_bar),
        "trades_today_after_signal": int(trades_after_signal),
        "trades_today_after_rollback": session.trades_today_count(session_date),
    }


_DECISION_ARCHIVE_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _decision_archive_dir() -> str:
    """返回当前 Worker 的决策归档目录，默认与尾日志实例目录隔离。"""
    configured = str(DECISION_ARCHIVE_DIR or "").strip()
    if configured:
        return os.path.abspath(configured)
    return os.path.join(os.path.dirname(os.path.abspath(DECISION_TAIL_FILE)), "decision_archive")


def _decision_archive_date_key(session_date: Any, bar_dt: datetime, cfg: Qqq0dteConfig) -> str:
    """把 session_date 规范为美东交易日文件名；启动/未知记录按 bar 时间回退。"""
    raw = str(session_date or "").strip()
    if _DECISION_ARCHIVE_DATE_RE.fullmatch(raw):
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            pass
    try:
        return ny_date(bar_dt, str(getattr(cfg, "assume_bars_timezone", None) or "UTC")).isoformat()
    except Exception:
        try:
            return datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        except Exception:
            return datetime.now(timezone.utc).date().isoformat()


def _decision_record_id(row: dict[str, Any]) -> str:
    """Return a stable id so a restart backfill cannot duplicate tail rows."""
    existing = str(row.get("decision_id") or "").strip()
    if existing:
        return existing
    try:
        raw = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    except Exception:
        return ""


def _decision_bar_datetime(row: dict[str, Any], fallback: datetime) -> datetime:
    for key in ("bar_utc", "at"):
        raw = str(row.get(key) or "").strip()
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return fallback


def _backfill_decision_archive_from_tail(cfg: Qqq0dteConfig) -> None:
    """首次启动新版本时，把尚未滚出尾文件的历史行补进按日归档。"""
    if not os.path.isfile(DECISION_TAIL_FILE):
        return
    try:
        with open(DECISION_TAIL_FILE, "r", encoding="utf-8") as tail:
            source_rows = [json.loads(line) for line in tail if line.strip()]
    except Exception:
        return
    rows = [row for row in source_rows if isinstance(row, dict)]
    if not rows:
        return
    fallback = datetime.now(timezone.utc)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        row = dict(row)
        row.setdefault("decision_id", _decision_record_id(row))
        archive_date = _decision_archive_date_key(
            row.get("session_date"),
            _decision_bar_datetime(row, fallback),
            cfg,
        )
        grouped[archive_date].append(row)
    try:
        with _DECISION_LOG_LOCK:
            archive_dir = _decision_archive_dir()
            os.makedirs(archive_dir, exist_ok=True)
            for archive_date, archive_rows in grouped.items():
                path = os.path.join(archive_dir, f"{archive_date}.jsonl")
                existing_ids: set[str] = set()
                if os.path.isfile(path):
                    try:
                        with open(path, "r", encoding="utf-8") as archive:
                            for line in archive:
                                if not line.strip():
                                    continue
                                try:
                                    existing = json.loads(line)
                                except Exception:
                                    continue
                                if isinstance(existing, dict):
                                    ident = _decision_record_id(existing)
                                    if ident:
                                        existing_ids.add(ident)
                    except OSError:
                        continue
                pending = []
                for row in archive_rows:
                    ident = _decision_record_id(row)
                    if not ident or ident in existing_ids:
                        continue
                    existing_ids.add(ident)
                    pending.append(json.dumps(row, ensure_ascii=False, default=str))
                if pending:
                    with open(path, "a", encoding="utf-8") as archive:
                        archive.write("\n".join(pending) + "\n")
            _prune_decision_archives()
    except Exception as e:
        global _DECISION_ARCHIVE_FAIL_LOGGED
        if not _DECISION_ARCHIVE_FAIL_LOGGED:
            _DECISION_ARCHIVE_FAIL_LOGGED = True
            print(f"[qqq_0dte_live_worker] decision archive backfill failed: {e}", file=sys.stderr)


def _prune_decision_archives(*, today: date | None = None) -> None:
    """按保留天数清理归档文件；只处理严格匹配 YYYY-MM-DD.jsonl 的文件。"""
    global _DECISION_ARCHIVE_CLEANUP_DATE
    try:
        current = today or datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:
        current = datetime.now(timezone.utc).date()
    current_key = current.isoformat()
    if _DECISION_ARCHIVE_CLEANUP_DATE == current_key:
        return
    archive_dir = _decision_archive_dir()
    try:
        cutoff = current - timedelta(days=int(DECISION_ARCHIVE_RETENTION_DAYS))
        if os.path.isdir(archive_dir):
            for entry in os.scandir(archive_dir):
                if not entry.is_file(follow_symlinks=False):
                    continue
                match = re.fullmatch(r"(\d{4}-\d{2}-\d{2})\.jsonl", entry.name)
                if not match:
                    continue
                try:
                    archive_day = date.fromisoformat(match.group(1))
                except ValueError:
                    continue
                if archive_day < cutoff:
                    try:
                        os.remove(entry.path)
                    except OSError:
                        continue
    except Exception:
        # 清理失败不应影响当轮决策落盘；下一交易日会再次尝试。
        pass
    _DECISION_ARCHIVE_CLEANUP_DATE = current_key


def _append_decision_tail(
    *,
    symbol: str,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    logs: list[Any],
    action: dict[str, Any],
    market_opportunity: bool = True,
    safety_event_key: str = "",
) -> None:
    """
    追加实盘每根 K 线决策摘要（JSONL），用于定位“为何没下单/为何跳过”。
    尾文件自动做轻量截断；完整记录同时写入按美东交易日归档的 JSONL。
    """
    global _DECISION_TAIL_FAIL_LOGGED, _DECISION_ARCHIVE_FAIL_LOGGED
    try:
        action = dict(action) if isinstance(action, dict) else {}
        opportunity_fields: dict[str, Any] = {}
        if market_opportunity and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(session_date or "")):
            variant = str(
                action.get("entry_strategy_variant")
                or action.get("strategy_variant")
                or getattr(cfg, "strategy_variant", "")
                or ""
            ).strip()
            opportunity_fields = _opportunity_identity_fields(
                symbol=symbol,
                session_date=session_date,
                bar_dt=bar_dt,
                cfg=cfg,
                strategy_variant=variant,
            )
        if market_opportunity:
            for key in ("opportunity_id", "opportunity_slot_id", "market_slot_id", "market_snapshot_id", "market_snapshot_at_utc", "parent_opportunity_id"):
                if action.get(key) not in (None, ""):
                    opportunity_fields[key] = action[key]
        payload = {
            "at": datetime.now(timezone.utc).isoformat(),
            "symbol": symbol,
            "session_date": session_date,
            "decision_log_rev": LIVE_WORKER_DECISION_TAIL_REV,
            **_worker_account_context(),
            **_strategy_release_fields(),
            **_kline_time_basis_runtime_fields(),
            **_action_bar_fields(bar_dt, cfg),
            **opportunity_fields,
            "event_type": "strategy_decision" if opportunity_fields else "worker_lifecycle",
            "event_stage": "outcome" if opportunity_fields else "lifecycle",
            "action": action,
            "logs": logs if isinstance(logs, list) else [],
        }
        if safety_event_key:
            payload["safety_event"] = "post_close_force_close_scan"
            payload["safety_event_key"] = safety_event_key
        if opportunity_fields:
            payload["rejection_reasons"] = _rejection_reasons(action, logs)
        payload["decision_id"] = _decision_record_id(payload)
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
        with _DECISION_LOG_LOCK:
            archive_dir = _decision_archive_dir()
            archive_date = _decision_archive_date_key(session_date, bar_dt, cfg)
            archive_path = os.path.join(archive_dir, f"{archive_date}.jsonl")
            try:
                os.makedirs(archive_dir, exist_ok=True)
                with open(archive_path, "a", encoding="utf-8") as archive:
                    archive.write(encoded)
                    archive.write("\n")
                    archive.flush()
                    if DECISION_ARCHIVE_FSYNC:
                        os.fsync(archive.fileno())
                _prune_decision_archives()
            except Exception as e:
                if not _DECISION_ARCHIVE_FAIL_LOGGED:
                    _DECISION_ARCHIVE_FAIL_LOGGED = True
                    print(f"[qqq_0dte_live_worker] decision archive write failed: {e}", file=sys.stderr)

            try:
                parent = os.path.dirname(DECISION_TAIL_FILE)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                if os.path.isfile(DECISION_TAIL_FILE):
                    sz = int(os.path.getsize(DECISION_TAIL_FILE) or 0)
                    if sz > max(1024, DECISION_TAIL_MAX_BYTES):
                        keep = max(512, min(sz, DECISION_TAIL_KEEP_BYTES))
                        with open(DECISION_TAIL_FILE, "rb") as f:
                            if keep < sz:
                                f.seek(sz - keep)
                            tail = f.read()
                        # 从下一行开头截断，尽量保证 JSONL 行完整
                        cut = tail.find(b"\n")
                        if cut >= 0 and cut + 1 < len(tail):
                            tail = tail[cut + 1 :]
                        with open(DECISION_TAIL_FILE, "wb") as f:
                            f.write(tail)
                            if tail and not tail.endswith(b"\n"):
                                f.write(b"\n")
                with open(DECISION_TAIL_FILE, "a", encoding="utf-8") as f:
                    f.write(encoded)
                    f.write("\n")
            except Exception as e:
                if not _DECISION_TAIL_FAIL_LOGGED:
                    _DECISION_TAIL_FAIL_LOGGED = True
                    print(f"[qqq_0dte_live_worker] decision_tail write failed: {e}", file=sys.stderr)
    except Exception as e:
        if not _DECISION_TAIL_FAIL_LOGGED:
            _DECISION_TAIL_FAIL_LOGGED = True
            print(f"[qqq_0dte_live_worker] decision_tail write failed: {e}", file=sys.stderr)


def _post_close_scan_failure_key(force_scan: dict[str, Any]) -> str:
    """Return a stable key for a non-market post-close safety failure."""
    if str(force_scan.get("action") or "").strip() != "force_close_unrecovered_scan_failed":
        return ""
    detail = force_scan.get("detail")
    if isinstance(detail, dict):
        reason = str(detail.get("reason") or detail.get("error") or detail.get("step") or "unknown")
    else:
        reason = str(detail or "unknown")
    normalized = re.sub(r"\s+", "_", reason.strip().lower())[:160] or "unknown"
    return f"post_close_force_close_scan_failed:{normalized}"


def _post_close_safety_event_already_recorded(
    *,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    safety_event_key: str,
) -> bool:
    """Prevent a restarted worker from duplicating the same safety alert."""
    if not safety_event_key:
        return False
    archive_path = os.path.join(_decision_archive_dir(), f"{_decision_archive_date_key(session_date, bar_dt, cfg)}.jsonl")
    paths = [archive_path]
    tail_path = os.path.abspath(DECISION_TAIL_FILE)
    if tail_path != os.path.abspath(archive_path):
        paths.append(tail_path)
    for path in paths:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    if str(row.get("session_date") or "") != session_date:
                        continue
                    if str(row.get("safety_event_key") or "") == safety_event_key:
                        return True
        except OSError:
            continue
    return False


def _append_force_close_scan_decision_tail(
    *,
    symbol: str,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    force_scan: dict[str, Any],
) -> dict[str, Any]:
    """Persist force-close evidence without turning safety probes into opportunities."""
    action = {**force_scan, **_action_bar_fields(bar_dt, cfg)}
    safety_event_key = _post_close_scan_failure_key(force_scan)
    if safety_event_key:
        # The same API outage can be observed by multiple worker polls or after
        # a restart. Keep one durable lifecycle event per session/reason.
        with _DECISION_LOG_LOCK:
            if _post_close_safety_event_already_recorded(
                session_date=session_date,
                bar_dt=bar_dt,
                cfg=cfg,
                safety_event_key=safety_event_key,
            ):
                return action
            _append_decision_tail(
                symbol=symbol,
                session_date=session_date,
                bar_dt=bar_dt,
                cfg=cfg,
                logs=[{"message": str(force_scan.get("action") or "force_close_unrecovered_positions"), "as_of": "", "extra": force_scan}],
                action=action,
                market_opportunity=False,
                safety_event_key=safety_event_key,
            )
        return action
    _append_decision_tail(
        symbol=symbol,
        session_date=session_date,
        bar_dt=bar_dt,
        cfg=cfg,
        logs=[{"message": str(force_scan.get("action") or "force_close_unrecovered_positions"), "as_of": "", "extra": force_scan}],
        action=action,
    )
    return action


def _multi_strategy_score_runtime_fields(result: Any) -> dict[str, Any]:
    """Expose candidate scores and the latest signal-flow shadow in last_action."""
    snapshot = getattr(result, "entry_snapshot", None)
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    candidates = snapshot.get("multi_strategy_score_shadow")
    selected = snapshot.get("multi_strategy_score_selected_variant")
    selected_score = snapshot.get("multi_strategy_score_selected")
    signal_filter = snapshot.get("option_flow_signal_filter_shadow")
    if not isinstance(signal_filter, dict):
        for log in reversed(getattr(result, "logs", []) or []):
            if getattr(log, "message", "") == "option_flow_signal_filter_shadow":
                extra = getattr(log, "extra", {})
                if isinstance(extra, dict):
                    signal_filter = extra
                    break
    if not isinstance(candidates, list):
        for log in getattr(result, "logs", []) or []:
            if getattr(log, "message", "") != "multi_strategy_no_entry":
                continue
            extra = getattr(log, "extra", {})
            if isinstance(extra, dict) and isinstance(extra.get("candidates"), list):
                candidates = extra.get("candidates")
                selected = extra.get("selected_variant")
                break
    out: dict[str, Any] = {}
    updated_at = datetime.now(timezone.utc).isoformat()
    if isinstance(candidates, list):
        out.update(
            {
                "multi_strategy_score_shadow": candidates,
                "multi_strategy_score_selected_variant": selected,
                "multi_strategy_score_selected": selected_score,
                "multi_strategy_score_updated_at": updated_at,
            }
        )
    if isinstance(signal_filter, dict):
        out["option_flow_signal_filter_shadow"] = signal_filter
        out["option_flow_signal_filter_updated_at"] = updated_at
    return out


def _capture_bars_diagnostics(data: Any, source: str) -> dict[str, Any] | None:
    if not isinstance(data, dict):
        return None
    diag: dict[str, Any] = {"source": source}
    for key in ("fosun_push_minute_cache",):
        value = data.get(key)
        if isinstance(value, dict):
            diag[key] = value
    return diag if len(diag) > 1 else None


def _canonical_wall_clock_timezone(value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw or raw.lower() in {"auto", "unknown", "none", "null"}:
        return None
    aliases = {
        "utc": "UTC",
        "etc/utc": "UTC",
        "z": "UTC",
        "asia/shanghai": "Asia/Shanghai",
        "asia/chongqing": "Asia/Shanghai",
        "asia/beijing": "Asia/Shanghai",
        "beijing": "Asia/Shanghai",
        "cst": "Asia/Shanghai",
        "america/new_york": "America/New_York",
        "us/eastern": "America/New_York",
        "est": "America/New_York",
        "edt": "America/New_York",
    }
    return aliases.get(raw.lower())


def _source_wall_clock_timezone(source: str) -> str | None:
    """已由本地解析层规范化为 naive UTC 的来源。"""
    src = str(source or "").strip().lower()
    if not src:
        return None
    if any(
        marker in src
        for marker in (
            "broker_sdk",
            "internal_longport",
            "cloud_",
            "public_",
            "qqq_cloud_collector",
            "fosun_push_minute_cache",
        )
    ):
        return "UTC"
    return None


def _wall_clock_as_utc(dt: datetime, timezone_name: str) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc)
    try:
        local_tz = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        local_tz = timezone.utc
    return dt.replace(tzinfo=local_tz).astimezone(timezone.utc)


def _option_flow_expiry_for_bar(
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    *,
    underlying: str,
    as_of_date: date,
) -> str:
    """Resolve the chain expiry used by flow metrics for the bar's session.

    0DTE is intentionally pinned to the bar date.  1DTE selects the Nth
    available expiry on or after that date, matching contract resolution while
    avoiding a request to the expiry endpoint on every bar.
    """
    if _WORKER_INSTANCE == "0dte":
        return as_of_date.isoformat()
    explicit = str(raw.get("expiry_date") or "").strip()
    if explicit:
        try:
            return date.fromisoformat(explicit).isoformat()
        except ValueError:
            pass
    try:
        offset = max(0, int(raw.get("expiry_offset_days", 1) or 1))
    except (TypeError, ValueError):
        offset = 1
    symbol = str(underlying or "QQQ.US").strip().upper()
    cache_key = (symbol, as_of_date.isoformat())
    now_mono = time.monotonic()
    cached = _OPTION_EXPIRY_CACHE.get(cache_key)
    if cached is None or now_mono - cached[0] >= _OPTION_EXPIRY_CACHE_TTL_SECONDS:
        try:
            expiries = _fetch_option_expiries(symbol)
        except Exception:
            expiries = []
        _OPTION_EXPIRY_CACHE[cache_key] = (now_mono, expiries)
    else:
        expiries = cached[1]
    future = [item for item in expiries if item >= as_of_date]
    if future:
        return future[min(offset, len(future) - 1)].isoformat()
    return _add_weekday_days(as_of_date, offset).isoformat()


def _refresh_option_flow_runtime_context(
    cfg: Qqq0dteConfig,
    raw: dict[str, Any],
    *,
    symbol: str,
    bar_dt: datetime,
) -> dict[str, Any]:
    """Refresh read-only near-term option-flow diagnostics before entry evaluation."""
    cfg.option_flow_rt_context = {}
    if _WORKER_INSTANCE not in {"0dte", "1dte"} or not bool(getattr(cfg, "option_flow_shadow_enabled", True)):
        return cfg.option_flow_rt_context
    as_of_et = _bar_to_utc_datetime(bar_dt, cfg).astimezone(ZoneInfo("America/New_York"))
    underlying = str(symbol or getattr(cfg, "symbol", "QQQ.US") or "QQQ.US").strip().upper()
    flow_expiry = _option_flow_expiry_for_bar(raw, cfg, underlying=underlying, as_of_date=as_of_et.date())
    db_path = (str(getattr(cfg, "option_flow_db_path", "") or raw.get("option_flow_db_path") or "").strip() or None)
    try:
        metrics = compute_option_flow_metrics(
            underlying=underlying,
            expiry=flow_expiry,
            as_of=as_of_et,
            db_path=db_path,
            lookback_minutes=max(2, int(getattr(cfg, "option_flow_lookback_minutes", 5) or 5)),
            max_age_seconds=max(0.0, float(getattr(cfg, "option_flow_max_age_seconds", 180.0) or 180.0)),
            min_contracts=max(1, int(getattr(cfg, "option_flow_min_contracts", 4) or 4)),
        )
        quality = quote_data_quality(
            db_path=db_path,
            day_et=as_of_et.date().isoformat(),
            underlying=underlying,
            expiry=flow_expiry,
            as_of=as_of_et,
            max_age_seconds=max(1.0, float(getattr(cfg, "option_flow_max_age_seconds", 180.0) or 180.0)),
        )
        chain_metrics = quote_chain_metrics(
            db_path=(str(getattr(cfg, "option_flow_db_path", "") or raw.get("option_flow_db_path") or raw.get("quote_collector_db_path") or "").strip() or None),
            day_et=as_of_et.date().isoformat(),
            underlying=underlying,
            expiry=flow_expiry,
            as_of=as_of_et,
        )
        if int(chain_metrics.get("chain_contracts") or 0) > 0:
            metrics["chain_metrics"] = {k: v for k, v in chain_metrics.items() if k not in {"db_path", "rows"}}
        if int(quality.get("total_contracts") or 0) > 0:
            metrics["data_quality"] = {k: v for k, v in quality.items() if k not in {"db_path", "raw_rows"}}
            if quality.get("status") == "blocked":
                metrics["data_quality_warning"] = "full_chain_quality_blocked"
    except Exception as exc:
        metrics = {
            "available": False,
            "reason": "calculation_error",
            "underlying": underlying,
            "expiry": flow_expiry,
            "as_of_et": as_of_et.isoformat(),
            "error": str(exc),
        }
    cfg.option_flow_rt_context = metrics
    return metrics


def _candidate_quote_quality_from_details(
    symbols: list[str],
    details: list[dict[str, Any]],
) -> dict[str, Any]:
    """Normalize exact-contract evidence returned by resolve-contract."""
    normalized_symbols = [str(symbol or "").strip().upper() for symbol in symbols if str(symbol or "").strip()]
    rows: list[dict[str, Any]] = []
    blocks: list[str] = []
    for index, symbol in enumerate(normalized_symbols):
        detail = details[index] if index < len(details) and isinstance(details[index], dict) else {}
        quote = detail.get("quote") if isinstance(detail.get("quote"), dict) else {}
        row_blocks = [str(item) for item in detail.get("blocks", []) if str(item)]
        if not detail:
            row_blocks.append("candidate_quote_evidence_missing")
        enabled = bool(detail.get("enabled", True))
        deferred = bool(detail.get("defer_until_submit"))
        row_status = "unverified" if not enabled else ("deferred" if deferred else ("ready" if not row_blocks else "blocked"))
        if row_blocks and not deferred:
            blocks.extend(f"{symbol}:{item}" for item in row_blocks)
        rows.append(
            {
                "symbol": symbol,
                "status": row_status,
                "quote": quote,
                "blocks": row_blocks,
                "deferred_blocks": row_blocks if deferred else [],
                "source": "resolve_contract",
            }
        )
    enabled_rows = [row for row in rows if row["status"] != "unverified"]
    executable_count = sum(row["status"] == "ready" for row in rows)
    deferred_count = sum(row["status"] == "deferred" for row in rows)
    return {
        "status": "blocked" if blocks else ("deferred" if deferred_count and deferred_count == len(rows) else ("ready" if enabled_rows else "unverified")),
        "source": "resolve_contract",
        "symbols": normalized_symbols,
        "contract_count": len(normalized_symbols),
        "executable_contract_count": executable_count,
        "deferred_contract_count": deferred_count,
        "coverage_pct": round(executable_count / len(rows) * 100.0, 4) if rows else 0.0,
        "blocks": sorted(set(blocks)),
        "contracts": rows,
    }


def _candidate_quote_detail_from_resolve(
    resolve_response: dict[str, Any],
    intraday_detail: dict[str, Any],
    *,
    defer_until_submit: bool = False,
) -> dict[str, Any]:
    """Require one fresh, complete depth response for every resolved entry leg."""
    quote = _option_quote_quality_from_resolve(resolve_response)
    blocks = [str(item) for item in intraday_detail.get("blocks", []) if str(item)]
    bid = _to_float_or_none(quote.get("bid"))
    ask = _to_float_or_none(quote.get("ask"))
    if not quote.get("full_depth_required") or not quote.get("full_depth_confirmed"):
        blocks.append("fresh_depth_bid_ask_unavailable")
    if bid is None or ask is None or bid <= 0 or ask <= 0:
        blocks.append("missing_positive_bid_ask")
    elif ask < bid:
        blocks.append("crossed_bid_ask")
    return {
        "enabled": True,
        "quote": quote,
        "blocks": sorted(set(blocks)),
        "defer_until_submit": bool(defer_until_submit),
        "source": "resolve_contract_fresh_depth",
    }


def _entry_market_data_gate(
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    *,
    underlying: str,
    expiry: str,
    dry_run: bool,
    option_symbols: list[str] | None = None,
    candidate_quote_details: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Unified post-resolve gate for selected-contract freshness and chain breadth.

    Exits intentionally do not call this helper. Dry runs report the decision
    while remaining executable for strategy diagnostics.
    """
    settings = raw.get("entry_data_quality_guard") if isinstance(raw.get("entry_data_quality_guard"), dict) else {}
    enabled = bool(settings.get("enabled", True))
    max_age = max(1.0, float(settings.get("max_age_seconds", getattr(cfg, "option_flow_max_age_seconds", 180.0)) or 180.0))
    db_path = str(
        getattr(cfg, "option_flow_db_path", "")
        or raw.get("option_flow_db_path")
        or raw.get("quote_collector_db_path")
        or ""
    ).strip() or None
    now_et = datetime.now(ZoneInfo("America/New_York"))
    quality = quote_data_quality(
        db_path=db_path,
        day_et=now_et.date().isoformat(),
        underlying=str(underlying or "").strip().upper(),
        expiry=str(expiry or "").strip() or None,
        as_of=now_et,
        max_age_seconds=max_age,
    )
    chain = quote_chain_metrics(
        db_path=db_path,
        day_et=now_et.date().isoformat(),
        underlying=str(underlying or "").strip().upper(),
        expiry=str(expiry or "").strip() or None,
        as_of=now_et,
    )
    blocks: list[str] = []
    candidate_quality = (
        _candidate_quote_quality_from_details(list(option_symbols or []), list(candidate_quote_details or []))
        if option_symbols
        else {
            "status": "unverified",
            "source": "not_resolved",
            "symbols": [],
            "contract_count": 0,
            "executable_contract_count": 0,
            "coverage_pct": 0.0,
            "blocks": [],
            "contracts": [],
        }
    )
    if enabled and not dry_run:
        if candidate_quality.get("status") == "blocked":
            blocks.extend(str(item) for item in candidate_quality.get("blocks", []))
        if candidate_quality.get("status") == "unverified":
            blocks.append("candidate_quote_evidence_missing")
    chain_breadth_warning = (
        "option_chain_too_thin"
        if int(chain.get("chain_contracts") or 0) < max(1, int(settings.get("min_chain_contracts", 4) or 4))
        else None
    )
    return {
        "enabled": enabled,
        "dry_run": bool(dry_run),
        "underlying": str(underlying or "").strip().upper(),
        "expiry": str(expiry or "").strip(),
        "blocked": bool(blocks),
        "blocks": blocks,
        "quality": {k: v for k, v in quality.items() if k not in {"db_path", "raw_rows"}},
        "candidate_quality": candidate_quality,
        "chain_breadth_warning": chain_breadth_warning,
        "chain_metrics": chain,
    }


def _configured_wall_clock_timezone(raw: dict[str, Any], cfg: Qqq0dteConfig) -> tuple[str, bool]:
    requested = raw.get("kline_wall_clock_timezone") if isinstance(raw, dict) else None
    manual = _canonical_wall_clock_timezone(requested)
    if manual:
        return manual, True
    configured = _canonical_wall_clock_timezone(getattr(cfg, "assume_bars_timezone", None)) or "UTC"
    return configured, False


def _extract_declared_wall_clock_timezone(data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in ("item_date_timezone", "timestamp_timezone", "wall_clock_timezone"):
        timezone_name = _canonical_wall_clock_timezone(data.get(key))
        if timezone_name:
            return timezone_name
    return None


def _apply_auto_kline_time_basis(
    cfg: Qqq0dteConfig,
    *,
    raw: dict[str, Any],
    bars: list[Bar],
    source: str,
    now_utc: datetime | None = None,
) -> Qqq0dteConfig:
    """选择无时区 K 线的墙钟含义，并把可审计结果写入运行态。

    先信任接口元数据，再信任已知的本地规范化来源。只有来源未知且最新 K
    线足够新时才用 UTC/北京时间/美东的时间邻近度推断；其余情况保留人工
    配置，但自动模式会禁止新开仓，避免把历史 K 线误当实时行情。
    """
    global _LAST_KLINE_TIME_BASIS
    configured, manual_requested = _configured_wall_clock_timezone(raw, cfg)
    metadata = _LAST_BARS_TIME_METADATA if isinstance(_LAST_BARS_TIME_METADATA, dict) else {}
    declared = _canonical_wall_clock_timezone(metadata.get("declared_timezone"))
    selected = declared
    detection = "declared_metadata" if selected else ""
    confidence = "high" if selected else ""
    entry_safe = bool(selected)

    if not selected:
        source_timezone = _source_wall_clock_timezone(source)
        if source_timezone:
            selected = source_timezone
            detection = "source_normalized_utc"
            confidence = "high"
            entry_safe = True

    latest = max(bars, key=lambda bar: bar.date) if bars else None
    latest_wall = None
    latest_utc = None
    latest_age_seconds = None
    if not selected and latest is not None:
        now = now_utc or datetime.now(timezone.utc)
        candidates: list[str] = []
        for candidate in ("UTC", "Asia/Shanghai", "America/New_York", configured):
            if candidate not in candidates:
                candidates.append(candidate)
        scores: list[tuple[float, str, datetime]] = []
        for candidate in candidates:
            candidate_utc = _wall_clock_as_utc(latest.date, candidate)
            age_seconds = (now - candidate_utc).total_seconds()
            # Future bars are invalid except for a small transport/clock tolerance.
            score = abs(age_seconds) + (3600.0 if age_seconds < -120.0 else 0.0)
            scores.append((score, candidate, candidate_utc))
        scores.sort(key=lambda item: item[0])
        best_score, best_timezone, best_utc = scores[0]
        runner_up_score = scores[1][0] if len(scores) > 1 else float("inf")
        best_age = (now - best_utc).total_seconds()
        if abs(best_age) <= 600.0 and runner_up_score - best_score >= 300.0:
            selected = best_timezone
            detection = "freshness_probe"
            confidence = "medium"
            entry_safe = True

    if not selected:
        selected = configured
        detection = "manual_fallback" if manual_requested else "unknown_fallback"
        confidence = "manual" if manual_requested else "low"
        entry_safe = manual_requested

    if latest is not None:
        latest_wall = latest.date.replace(tzinfo=None).isoformat(sep="T", timespec="seconds")
        latest_utc = _wall_clock_as_utc(latest.date, selected)
        latest_age_seconds = round(((now_utc or datetime.now(timezone.utc)) - latest_utc).total_seconds(), 3)

    effective_cfg = copy.copy(cfg)
    effective_cfg.assume_bars_timezone = selected
    _LAST_KLINE_TIME_BASIS = {
        "configured_timezone": configured,
        "effective_timezone": selected,
        "source": str(source or "unknown"),
        "declared_timezone": declared,
        "detection": detection,
        "confidence": confidence,
        "entry_safe": bool(entry_safe),
        "latest_bar_naive_wall": latest_wall,
        "latest_bar_utc": latest_utc.isoformat() if latest_utc else None,
        "latest_bar_age_seconds": latest_age_seconds,
    }
    return effective_cfg


def _kline_time_basis_runtime_fields() -> dict[str, Any]:
    basis = _LAST_KLINE_TIME_BASIS
    return {"kline_time_basis": basis} if isinstance(basis, dict) else {}


def _bars_diagnostics_runtime_fields() -> dict[str, Any]:
    out = _kline_time_basis_runtime_fields()
    diag = _LAST_BARS_DIAGNOSTICS
    if isinstance(diag, dict):
        out["bars_diagnostics"] = diag
    if _LAST_BARS_FETCH_ERROR:
        out["bars_fetch_error"] = _LAST_BARS_FETCH_ERROR
    return out


def _fetch_bars(symbol: str, days: int, kline: str) -> tuple[list[Bar], str]:
    global _LAST_BARS_DIAGNOSTICS, _LAST_BARS_TIME_METADATA, _LAST_KLINE_TIME_BASIS, _LAST_BARS_FETCH_ERROR
    _LAST_BARS_DIAGNOSTICS = None
    _LAST_BARS_TIME_METADATA = None
    _LAST_KLINE_TIME_BASIS = None
    _LAST_BARS_FETCH_ERROR = ""
    if _USE_API_PROXY:
        q = urllib.parse.urlencode(
            {"symbol": symbol.upper(), "days": int(days), "kline": str(kline), "priority": "high", "fresh": "true"}
        )
        history_path = f"/internal/longport/history-bars?{q}"
        data = _api_get_json(history_path, timeout=max(_API_TIMEOUT, 20.0))
        _LAST_BARS_FETCH_ERROR = _bars_fetch_error_code(_api_last_get_error(history_path))
        items = data.get("items") if isinstance(data, dict) else None
        source = str(data.get("source") or "internal_longport") if isinstance(data, dict) else "internal_longport"
        _LAST_BARS_DIAGNOSTICS = _capture_bars_diagnostics(data, source)
        _LAST_BARS_TIME_METADATA = {
            "source": source,
            "declared_timezone": _extract_declared_wall_clock_timezone(data),
        }
        if isinstance(items, list) and items:
            out: list[Bar] = []
            for x in items:
                if not isinstance(x, dict):
                    continue
                try:
                    out.append(
                        Bar(
                            date=coerce_bar_datetime(x.get("date")),
                            open=float(x.get("open", 0.0) or 0.0),
                            high=float(x.get("high", 0.0) or 0.0),
                            low=float(x.get("low", 0.0) or 0.0),
                            close=float(x.get("close", 0.0) or 0.0),
                            volume=float(x.get("volume", 0.0) or 0.0),
                        )
                    )
                except Exception:
                    continue
            if out:
                out.sort(key=lambda b: b.date)
                return out, source
        return [], source
    return [], "disabled"


def _quote_positive_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        p = float(v)
    except Exception:
        return None
    return p if p > 0 else None


def _config_bool(raw: dict[str, Any] | None, key: str, default: bool) -> bool:
    if isinstance(raw, dict) and key in raw:
        val = raw.get(key)
        if isinstance(val, bool):
            return val
        text = str(val).strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return bool(default)


def _config_float(raw: dict[str, Any] | None, key: str, default: float, *, min_value: float = 0.0) -> float:
    if isinstance(raw, dict) and key in raw:
        try:
            return max(float(min_value), float(raw.get(key)))
        except Exception:
            return max(float(min_value), float(default))
    return max(float(min_value), float(default))


def _config_bool_any(raw: dict[str, Any] | None, keys: tuple[str, ...], default: bool) -> bool:
    for key in keys:
        if isinstance(raw, dict) and key in raw:
            return _config_bool(raw, key, default)
    return bool(default)


def _config_float_any(
    raw: dict[str, Any] | None,
    keys: tuple[str, ...],
    default: float,
    *,
    min_value: float = 0.0,
) -> float:
    for key in keys:
        if isinstance(raw, dict) and key in raw:
            return _config_float(raw, key, default, min_value=min_value)
    return max(float(min_value), float(default))


def _env_bool(name: str, default: bool) -> bool:
    text = str(os.getenv(name, "") or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return bool(default)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)) or default)
    except Exception:
        return float(default)


def _env_bool(name: str, default: bool) -> bool:
    text = str(os.getenv(name, "")).strip().lower()
    if not text:
        return bool(default)
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return bool(default)


def _first_positive_attr(obj: Any, names: tuple[str, ...]) -> float | None:
    for name in names:
        val: Any = None
        if isinstance(obj, dict):
            val = obj.get(name)
        elif hasattr(obj, name):
            val = getattr(obj, name)
        px = _quote_positive_float(val)
        if px is not None:
            return px
    return None


def _first_depth_price(rows: Any) -> float | None:
    if not isinstance(rows, (list, tuple)) or not rows:
        return None
    row = rows[0]
    return _first_positive_attr(row, ("price", "bid", "ask"))


class _LongbridgeRealtimePushCache:
    def __init__(self, context_factory: Callable[[], Any] | None = None) -> None:
        self._lock = threading.RLock()
        self._context_factory = context_factory
        self._ctx: Any = None
        self._subtype_quote: Any = None
        self._subtype_depth: Any = None
        self._account_key: tuple[str, str, str] | None = None
        self._enabled = False
        self._max_age_seconds = 5.0
        self._retry_seconds = 30.0
        self._subscribe_cooldown_seconds = 2.0
        self._next_connect_attempt_ts = 0.0
        self._last_error: str | None = None
        self._last_error_at: str | None = None
        self._subscribed: set[str] = set()
        self._subscribe_attempt_ts: dict[str, float] = {}
        self._cache: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _supported_provider(provider: str) -> bool:
        return str(provider or "").strip().lower() in {"longbridge", "longport"}

    def configure(self, raw: dict[str, Any] | None = None) -> None:
        provider = _effective_broker_provider(raw)
        owner = _effective_owner_id(raw)
        account = _effective_account_id(raw)
        enabled_default = self._supported_provider(provider)
        enabled = _env_bool(
            "QQQ_LIVE_REALTIME_PUSH_ENABLED",
            _env_bool("QQQ_0DTE_LIVE_REALTIME_PUSH_ENABLED", enabled_default),
        )
        enabled = _config_bool(raw, "realtime_push_enabled", enabled)
        max_age = _config_float(
            raw,
            "realtime_push_max_age_seconds",
            _env_float("QQQ_LIVE_REALTIME_PUSH_MAX_AGE_SECONDS", 5.0),
            min_value=0.5,
        )
        retry = _config_float(
            raw,
            "realtime_push_retry_seconds",
            _env_float("QQQ_LIVE_REALTIME_PUSH_RETRY_SECONDS", 30.0),
            min_value=3.0,
        )
        cooldown = _config_float(
            raw,
            "realtime_push_subscribe_cooldown_seconds",
            _env_float("QQQ_LIVE_REALTIME_PUSH_SUBSCRIBE_COOLDOWN_SECONDS", 2.0),
            min_value=0.5,
        )
        account_key = (str(provider or "").strip().lower(), str(owner or "").strip().lower(), str(account or "").strip())
        with self._lock:
            if account_key != self._account_key:
                self._reset_locked()
                self._account_key = account_key
            self._enabled = bool(enabled and self._supported_provider(provider))
            self._max_age_seconds = float(max_age)
            self._retry_seconds = float(retry)
            self._subscribe_cooldown_seconds = float(cooldown)
            if not self._enabled:
                self._reset_locked()
                self._account_key = account_key

    def _reset_locked(self) -> None:
        ctx = self._ctx
        self._ctx = None
        self._subtype_quote = None
        self._subtype_depth = None
        self._subscribed.clear()
        self._subscribe_attempt_ts.clear()
        self._cache.clear()
        close_fn = getattr(ctx, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass

    def _record_error_locked(self, err: Exception | str) -> None:
        text = str(err or "realtime_push_error")
        self._last_error = text[:300]
        self._last_error_at = datetime.now(timezone.utc).isoformat()
        self._next_connect_attempt_ts = time.time() + float(self._retry_seconds)

    def _load_credentials(self) -> tuple[str, str, str, str]:
        account_key = self._account_key
        provider = str((account_key[0] if account_key else "") or _effective_broker_provider() or "").strip().lower()
        if not self._supported_provider(provider):
            return "", "", "", "unsupported_provider"
        owner = str((account_key[1] if account_key else "") or _effective_owner_id() or "").strip().lower()
        account = str((account_key[2] if account_key else "") or _effective_account_id() or "").strip()
        try:
            from api.services.account_registry import _ACCOUNT_REGISTRY

            rec = _ACCOUNT_REGISTRY.get_account_record(account or None, owner_id=owner or None)
            rec_provider = str(getattr(rec, "broker_provider", "") or "").strip().lower()
            creds = getattr(rec, "credentials", None)
            if self._supported_provider(rec_provider) and creds is not None:
                app_key = str(getattr(creds, "app_key", "") or "").strip()
                app_secret = str(getattr(creds, "app_secret", "") or "").strip()
                access_token = str(getattr(creds, "access_token", "") or "").strip()
                if app_key and app_secret and access_token:
                    return app_key, app_secret, access_token, "account_registry"
        except Exception:
            pass
        app_key = str(os.getenv("LONGPORT_APP_KEY") or "").strip()
        app_secret = str(os.getenv("LONGPORT_APP_SECRET") or "").strip()
        access_token = str(os.getenv("LONGPORT_ACCESS_TOKEN") or "").strip()
        if not (app_key and app_secret and access_token):
            try:
                from config.live_settings import live_settings

                app_key, app_secret, access_token = live_settings.get_longbridge_credentials()
                app_key = str(app_key or "").strip()
                app_secret = str(app_secret or "").strip()
                access_token = str(access_token or "").strip()
            except Exception:
                pass
        if app_key and app_secret and access_token:
            return app_key, app_secret, access_token, "env_or_live_settings"
        return "", "", "", "missing_credentials"

    def _create_context(self) -> Any:
        if self._context_factory is not None:
            self._subtype_quote = self._subtype_quote or "Quote"
            self._subtype_depth = self._subtype_depth or "Depth"
            return self._context_factory()
        app_key, app_secret, access_token, source = self._load_credentials()
        if not (app_key and app_secret and access_token):
            raise RuntimeError(f"longbridge_realtime_push_credentials_unavailable:{source}")
        from longbridge.openapi import Config, QuoteContext, SubType

        cfg = Config.from_apikey(
            app_key,
            app_secret,
            access_token,
            **endpoint_kwargs(),
            enable_overnight=True,
            enable_print_quote_packages=False,
        )
        self._subtype_quote = SubType.Quote
        self._subtype_depth = SubType.Depth
        return QuoteContext(cfg)

    def _ensure_context_locked(self) -> Any | None:
        if not self._enabled:
            return None
        if self._ctx is not None:
            return self._ctx
        now = time.time()
        if now < float(self._next_connect_attempt_ts or 0.0):
            return None
        try:
            ctx = self._create_context()
            if self._subtype_quote is None or self._subtype_depth is None:
                try:
                    from longbridge.openapi import SubType

                    self._subtype_quote = SubType.Quote
                    self._subtype_depth = SubType.Depth
                except Exception:
                    pass
            if callable(getattr(ctx, "set_on_quote", None)):
                ctx.set_on_quote(self._on_quote)
            if callable(getattr(ctx, "set_on_depth", None)):
                ctx.set_on_depth(self._on_depth)
            self._ctx = ctx
            self._last_error = None
            self._last_error_at = None
            self._next_connect_attempt_ts = 0.0
            return self._ctx
        except Exception as e:
            self._record_error_locked(e)
            return None

    def subscribe(self, symbol: str) -> bool:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return False
        with self._lock:
            if not self._enabled:
                return False
            if sym in self._subscribed:
                return True
            now = time.time()
            last_try = float(self._subscribe_attempt_ts.get(sym) or 0.0)
            if last_try and (now - last_try) < float(self._subscribe_cooldown_seconds):
                return False
            self._subscribe_attempt_ts[sym] = now
            ctx = self._ensure_context_locked()
            if ctx is None:
                return False
            sub_types = [x for x in (self._subtype_quote, self._subtype_depth) if x is not None]
            if not sub_types:
                return False
            try:
                ctx.subscribe([sym], sub_types)
                self._subscribed.add(sym)
                self._prime_symbol_locked(sym)
                return True
            except Exception as e:
                self._record_error_locked(e)
                return False

    def _prime_symbol_locked(self, sym: str) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        try:
            rt_quote = getattr(ctx, "realtime_quote", None)
            if callable(rt_quote):
                rows = rt_quote([sym])
                if isinstance(rows, (list, tuple)) and rows:
                    self._update_quote_locked(sym, rows[0], source="longbridge_push_realtime_quote")
        except Exception:
            pass
        try:
            rt_depth = getattr(ctx, "realtime_depth", None)
            if callable(rt_depth):
                self._update_depth_locked(sym, rt_depth(sym), source="longbridge_push_realtime_depth")
        except Exception:
            pass

    def _event_timestamp(self, event: Any) -> Any:
        if isinstance(event, dict):
            for key in ("timestamp", "trade_timestamp", "updated_at", "time"):
                if event.get(key) is not None:
                    return event.get(key)
            return None
        for key in ("timestamp", "trade_timestamp", "updated_at", "time"):
            if hasattr(event, key):
                val = getattr(event, key)
                if val is not None:
                    return val
        return None

    def _update_quote_locked(self, symbol: str, event: Any, *, source: str) -> None:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return
        row = dict(self._cache.get(sym) or {})
        row["symbol"] = sym
        row["available"] = True
        row["source"] = source
        row["realtime_push"] = True
        now = time.time()
        row["ts"] = now
        row["timestamp"] = datetime.now(timezone.utc).isoformat()
        quote_ts = self._event_timestamp(event)
        if quote_ts is not None:
            row["quote_timestamp"] = quote_ts.isoformat() if hasattr(quote_ts, "isoformat") else str(quote_ts)
        last = _first_positive_attr(event, ("last", "last_done", "price"))
        prev = _first_positive_attr(event, ("prev_close", "prev_close_price", "prev_close_price_raw"))
        open_px = _first_positive_attr(event, ("open", "open_price"))
        high = _first_positive_attr(event, ("high", "high_price"))
        low = _first_positive_attr(event, ("low", "low_price"))
        volume = _first_positive_attr(event, ("volume",))
        turnover = _first_positive_attr(event, ("turnover",))
        if last is not None:
            row["last"] = last
            row["last_done"] = last
        if prev is not None:
            row["prev_close"] = prev
        if open_px is not None:
            row["open"] = open_px
        if high is not None:
            row["high"] = high
        if low is not None:
            row["low"] = low
        if volume is not None:
            row["volume"] = volume
        if turnover is not None:
            row["turnover"] = turnover
        self._cache[sym] = row

    def _update_depth_locked(self, symbol: str, event: Any, *, source: str) -> None:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return
        bids = event.get("bids") if isinstance(event, dict) else getattr(event, "bids", None)
        asks = event.get("asks") if isinstance(event, dict) else getattr(event, "asks", None)
        bid = _first_depth_price(bids)
        ask = _first_depth_price(asks)
        if bid is None and ask is None:
            return
        row = dict(self._cache.get(sym) or {})
        row["symbol"] = sym
        row["available"] = True
        row["source"] = source if not row.get("source") else row.get("source")
        row["depth_source"] = source
        row["realtime_push"] = True
        row["ts"] = time.time()
        row["timestamp"] = datetime.now(timezone.utc).isoformat()
        if bid is not None:
            row["bid"] = bid
            row["best_bid"] = bid
            row["bid_price"] = bid
        if ask is not None:
            row["ask"] = ask
            row["best_ask"] = ask
            row["ask_price"] = ask
        self._cache[sym] = row

    def _on_quote(self, symbol: str, event: Any) -> None:
        with self._lock:
            self._update_quote_locked(symbol, event, source="longbridge_push_quote")

    def _on_depth(self, symbol: str, event: Any) -> None:
        with self._lock:
            self._update_depth_locked(symbol, event, source="longbridge_push_depth")

    def get_quote(self, symbol: str) -> dict[str, Any] | None:
        sym = str(symbol or "").strip().upper()
        if not sym:
            return None
        self.subscribe(sym)
        with self._lock:
            row = self._cache.get(sym)
            if not isinstance(row, dict):
                return None
            age = time.time() - float(row.get("ts") or 0.0)
            if age > float(self._max_age_seconds):
                return None
            if not any(_quote_positive_float(row.get(k)) is not None for k in ("last", "last_done", "bid", "best_bid")):
                return None
            out = dict(row)
            out["age_seconds"] = round(age, 3)
            out["source"] = str(out.get("source") or "longbridge_push")
            return out

    def status(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            newest_ts = max((float(x.get("ts") or 0.0) for x in self._cache.values()), default=0.0)
            return {
                "realtime_push_enabled": bool(self._enabled),
                "realtime_push_connected": self._ctx is not None,
                "realtime_push_provider": (self._account_key[0] if self._account_key else _effective_broker_provider() or None),
                "realtime_push_account_id": (self._account_key[2] if self._account_key and self._account_key[2] else None),
                "realtime_push_subscribed_count": len(self._subscribed),
                "realtime_push_cache_size": len(self._cache),
                "realtime_push_max_age_seconds": float(self._max_age_seconds),
                "realtime_push_last_age_seconds": round(now - newest_ts, 3) if newest_ts > 0 else None,
                "realtime_push_last_error": self._last_error,
                "realtime_push_last_error_at": self._last_error_at,
            }


_REALTIME_PUSH_CACHE = _LongbridgeRealtimePushCache()
_QUOTE_REQUEST_CONTEXT: dict[str, Any] = {}


def _configure_realtime_push(raw: dict[str, Any] | None = None) -> None:
    global _QUOTE_REQUEST_CONTEXT
    _QUOTE_REQUEST_CONTEXT = dict(raw) if isinstance(raw, dict) else {}
    _REALTIME_PUSH_CACHE.configure(raw)


def _runtime_realtime_push_fields() -> dict[str, Any]:
    return _REALTIME_PUSH_CACHE.status()


def _quote_request_query(symbol: str, raw: dict[str, Any] | None = None) -> str:
    params: dict[str, Any] = {"symbol": str(symbol or "").strip().upper()}
    context = raw if isinstance(raw, dict) else _QUOTE_REQUEST_CONTEXT
    account_id = _effective_account_id(context)
    if account_id:
        params["account_id"] = account_id
    return urllib.parse.urlencode(params)


def _fetch_realtime_bid_last(symbol: str, raw: dict[str, Any] | None = None) -> tuple[float | None, float | None]:
    """返回 (bid, last)；bid 优先盘口/quote 字段，用于止盈盯市；last 用于止损。"""
    push = _REALTIME_PUSH_CACHE.get_quote(symbol)
    if isinstance(push, dict):
        last = _quote_positive_float(push.get("last")) or _quote_positive_float(push.get("last_done"))
        bid = (
            _quote_positive_float(push.get("bid"))
            or _quote_positive_float(push.get("best_bid"))
            or _quote_positive_float(push.get("bid_price"))
        )
        if bid is not None or last is not None:
            return bid, last
    q = _quote_request_query(symbol, raw)
    data = _api_get_json(f"/internal/longport/quote?{q}", timeout=min(_API_TIMEOUT, 8.0))
    if not isinstance(data, dict) or not bool(data.get("available")):
        return None, None
    last = _quote_positive_float(data.get("last")) or _quote_positive_float(data.get("last_done"))
    bid = (
        _quote_positive_float(data.get("bid"))
        or _quote_positive_float(data.get("best_bid"))
        or _quote_positive_float(data.get("bid_price"))
    )
    if bid is None:
        bids = data.get("bids")
        if isinstance(bids, list) and bids:
            b0 = bids[0]
            if isinstance(b0, dict):
                bid = _quote_positive_float(b0.get("price")) or _quote_positive_float(b0.get("bid"))
    return bid, last


def _fetch_realtime_last(symbol: str, raw: dict[str, Any] | None = None) -> float | None:
    """取单个标的实时最新价（可用于期权 OPRA）。"""
    _, last = _fetch_realtime_bid_last(symbol, raw)
    return last


def _strangle_leg_tp_sl(bid: float | None, last: float | None) -> tuple[float | None, float | None]:
    """
    止盈优先 bid（更保守、可成交），止损仅使用 last。
    说明：0DTE 盘口在开仓后短时间常出现 bid 深折价；若止损回退到 bid，容易被点差误触发「买入即止损」。
    """
    tp = bid if bid is not None else last
    sl = last
    return tp, sl


def _fetch_realtime_quote(symbol: str, raw: dict[str, Any] | None = None) -> tuple[dict[str, Any] | None, str]:
    push = _REALTIME_PUSH_CACHE.get_quote(symbol)
    if (
        isinstance(push, dict)
        and bool(push.get("available"))
        and (_quote_positive_float(push.get("last")) is not None or _quote_positive_float(push.get("last_done")) is not None)
    ):
        prev = _quote_positive_float(push.get("prev_close"))
        if prev is None:
            q = _quote_request_query(symbol, raw)
            data = _api_get_json(f"/internal/longport/quote?{q}", timeout=min(_API_TIMEOUT, 8.0))
            if isinstance(data, dict) and bool(data.get("available")):
                merged = dict(push)
                rest_prev = _quote_positive_float(data.get("prev_close"))
                if rest_prev is not None:
                    merged["prev_close"] = rest_prev
                for key in (
                    "official_prev_close",
                    "rth_prev_session_close",
                    "current_rth_session_close",
                    "change_basis_price",
                    "change_basis_source",
                    "prev_close_source",
                ):
                    if merged.get(key) is None and data.get(key) is not None:
                        merged[key] = data.get(key)
                return merged, str(merged.get("source") or "longbridge_push")
        return push, str(push.get("source") or "longbridge_push")
    q = _quote_request_query(symbol, raw)
    data = _api_get_json(f"/internal/longport/quote?{q}", timeout=min(_API_TIMEOUT, 8.0))
    if not isinstance(data, dict) or not bool(data.get("available")):
        source = str(data.get("source") or "internal_longport") if isinstance(data, dict) else "internal_longport"
        return None, source
    return data, str(data.get("source") or "internal_longport")


def _entry_quote_confirmation_enabled(raw: dict[str, Any] | None) -> bool:
    default = _env_bool("QQQ_0DTE_ENTRY_QUOTE_CONFIRMATION_ENABLED", True)
    return _config_bool_any(
        raw,
        ("entry_quote_confirmation_enabled", "quote_entry_confirmation_enabled"),
        default,
    )


def _entry_quote_confirmation_threshold(raw: dict[str, Any] | None, signal_px: float) -> tuple[float, float]:
    default_pct = _env_float("QQQ_0DTE_ENTRY_QUOTE_CONFIRMATION_REVERSAL_PCT", 0.0012)
    default_abs = _env_float("QQQ_0DTE_ENTRY_QUOTE_CONFIRMATION_REVERSAL_ABS", 0.35)
    pct = _config_float_any(
        raw,
        ("entry_quote_confirmation_reversal_pct", "quote_entry_reversal_pct"),
        default_pct,
        min_value=0.0,
    )
    abs_px = _config_float_any(
        raw,
        ("entry_quote_confirmation_reversal_abs", "quote_entry_reversal_abs"),
        default_abs,
        min_value=0.0,
    )
    threshold = max(float(abs_px), abs(float(signal_px)) * float(pct))
    return threshold, pct


def _entry_quote_reversal_guard(
    intents: list[TradeIntent] | tuple[TradeIntent, ...],
    *,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    signal_bar: Bar,
) -> dict[str, Any] | None:
    if not _entry_quote_confirmation_enabled(raw):
        return None
    if len(intents) != 1:
        return None
    intent = intents[0]
    right = str(getattr(intent, "right", "") or "").strip().lower()
    if right not in {"call", "put"}:
        return None
    signal_px = _to_float_or_none(getattr(signal_bar, "close", None))
    if signal_px is None or signal_px <= 0:
        return None
    underlying = str(getattr(intent, "underlying", "") or getattr(cfg, "symbol", "") or "").strip().upper()
    if not underlying:
        return None
    quote, source = _fetch_realtime_quote(underlying)
    if not isinstance(quote, dict):
        return None
    last = _quote_positive_float(quote.get("last")) or _quote_positive_float(quote.get("last_done"))
    if last is None:
        return None
    threshold, pct = _entry_quote_confirmation_threshold(raw, signal_px)
    delta = float(last) - float(signal_px)
    if right == "put":
        blocked = delta >= threshold
        reason = "put_signal_reversed_up"
    else:
        blocked = delta <= -threshold
        reason = "call_signal_reversed_down"
    if not blocked:
        return None
    return {
        "reason": reason,
        "right": right,
        "underlying": underlying,
        "intent_reason": str(getattr(intent, "reason", "") or ""),
        "signal_bar_close": round(float(signal_px), 6),
        "realtime_last": round(float(last), 6),
        "delta": round(float(delta), 6),
        "delta_pct": round(float(delta) / max(abs(float(signal_px)), 1e-12) * 100.0, 4),
        "threshold_abs": round(float(threshold), 6),
        "threshold_pct": round(float(pct) * 100.0, 4),
        "quote_source": str(source or quote.get("source") or "unknown"),
        "quote_timestamp": quote.get("timestamp") or quote.get("quote_timestamp"),
    }


def _entry_quote_reversal_skip_action(
    *,
    intents: list[TradeIntent] | tuple[TradeIntent, ...],
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    signal_bar: Bar,
    session: Qqq0dteLiveSession,
    session_date: date,
    pos_before_bar: OpenPosition | None,
    trades_today_before_bar: int,
) -> dict[str, Any] | None:
    guard = _entry_quote_reversal_guard(intents, raw=raw, cfg=cfg, signal_bar=signal_bar)
    if guard is None:
        return None
    rollback = _rollback_unsubmitted_entry_signal(
        session,
        session_date=session_date,
        pos_before_bar=pos_before_bar,
        trades_today_before_bar=trades_today_before_bar,
    )
    return {
        "action": "skip_entry_quote_reversal",
        **guard,
        **rollback,
        **_action_bar_fields(signal_bar.date, cfg),
    }


def _cloud_collector_base_url() -> str:
    for env_name in ("QQQ_CLOUD_COLLECTOR_BASE_URL", "LONGPORT_GATEWAY_BASE_URL"):
        raw = str(os.getenv(env_name) or "").strip().rstrip("/")
        if not raw:
            continue
        try:
            parsed = urllib.parse.urlsplit(raw)
            host = str(parsed.hostname or "").lower()
            port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
            if host in {"127.0.0.1", "localhost", "::1"} and port in {8000, 8010}:
                continue
        except Exception:
            pass
        return raw
    return ""


def _cloud_collector_token() -> str:
    for env_name in (
        "QQQ_CLOUD_COLLECTOR_READ_TOKEN",
        "QQQ_CLOUD_COLLECTOR_TOKEN",
        "LONGPORT_GATEWAY_READ_TOKEN",
        "LONGPORT_GATEWAY_TOKEN",
    ):
        val = str(os.getenv(env_name) or "").strip()
        if val:
            return val
    return ""


def _cloud_collector_get_json(
    path: str,
    params: dict[str, Any] | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any] | None:
    base = _cloud_collector_base_url()
    if not base:
        return None
    q = f"?{urllib.parse.urlencode(params)}" if params else ""
    url = f"{base}{path}{q}"
    try:
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/json")
        token = _cloud_collector_token()
        if token:
            req.add_header("Authorization", f"Bearer {token}")
            req.add_header("X-Api-Key", token)
        with urllib.request.urlopen(req, timeout=float(timeout or min(_API_TIMEOUT, 8.0))) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _cloud_quote_fallback(symbol: str) -> dict[str, Any] | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    data = _cloud_collector_get_json(
        "/internal/longport/quote",
        {"symbol": sym},
        timeout=min(_API_TIMEOUT, 8.0),
    )
    if not isinstance(data, dict) or not bool(data.get("available")):
        return None
    last = _quote_positive_float(data.get("last")) or _quote_positive_float(data.get("last_done"))
    if last is None:
        return None
    out = dict(data)
    out["symbol"] = sym
    out["available"] = True
    out["last"] = last
    out["source"] = str(out.get("source") or "qqq_cloud_collector")
    out["cloud_quote_fallback"] = True
    return out


def _public_quote_fallback(symbol: str) -> dict[str, Any] | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    q = urllib.parse.urlencode({"symbols": sym, "source": "auto"})
    data = _api_get_json(f"/market-data/quote?{q}", timeout=min(_API_TIMEOUT, 8.0))
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return None
    row = items[0] if isinstance(items[0], dict) else None
    if not isinstance(row, dict):
        return None
    last = _quote_positive_float(row.get("last"))
    if last is None:
        return None
    prev = _quote_positive_float(row.get("prev_close"))
    out: dict[str, Any] = {
        "symbol": sym,
        "available": True,
        "last": last,
        "price_type": str(row.get("price_type") or row.get("source_label") or "public_market"),
        "source": str(row.get("source") or "public_market"),
        "public_quote_fallback": True,
    }
    if prev is not None:
        out["prev_close"] = prev
    return out


def _quote_fallback(symbol: str) -> dict[str, Any] | None:
    cloud_q = _cloud_quote_fallback(symbol)
    if cloud_q is not None and not _quote_looks_stale_for_session(cloud_q):
        return cloud_q
    return _public_quote_fallback(symbol) or cloud_q


def _quote_looks_stale_for_session(quote: dict[str, Any] | None) -> bool:
    if not isinstance(quote, dict):
        return False
    last = _quote_positive_float(quote.get("last"))
    prev = _quote_positive_float(quote.get("prev_close"))
    if last is None or prev is None:
        return False
    price_type = str(quote.get("price_type") or "").strip().lower()
    if price_type in {"盘前", "盘后", "夜盘", "pre", "post", "overnight"}:
        return False
    now_et = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
    t = now_et.timetz().replace(tzinfo=None)
    in_extended = t < datetime.strptime("09:30", "%H:%M").time() or t >= datetime.strptime("16:00", "%H:%M").time()
    if not in_extended:
        return False
    if price_type in {"regular", "rth", "intraday", "鐩樹腑", "盘中", "хЬжа"}:
        return True
    return abs(last - prev) <= max(prev * 0.00005, 0.01)


def _merge_quote_fallback_if_needed(symbol: str, quote: dict[str, Any] | None) -> dict[str, Any] | None:
    fallback_q = _quote_fallback(symbol)
    if fallback_q is None:
        return quote
    if not isinstance(quote, dict):
        return fallback_q
    out = dict(quote)
    fallback_source = str(fallback_q.get("source") or "quote_fallback")
    if _quote_positive_float(out.get("prev_close")) is None and _quote_positive_float(fallback_q.get("prev_close")) is not None:
        out["prev_close"] = fallback_q.get("prev_close")
        out["prev_close_source"] = fallback_source
    if _quote_looks_stale_for_session(out):
        fallback_last = _quote_positive_float(fallback_q.get("last"))
        if fallback_last is not None:
            out["last"] = fallback_last
            out["price_type"] = str(fallback_q.get("price_type") or out.get("price_type") or fallback_source)
            fallback_prev = _quote_positive_float(fallback_q.get("prev_close"))
            if fallback_prev is not None:
                out["prev_close"] = fallback_prev
                out["prev_close_source"] = fallback_source
            out["quote_fallback_overlay"] = True
            out["quote_fallback_overlay_source"] = fallback_source
            if bool(fallback_q.get("cloud_quote_fallback")):
                out["quote_cloud_overlay"] = True
                out["quote_cloud_overlay_source"] = fallback_source
            else:
                out["quote_public_overlay"] = True
                out["quote_public_overlay_source"] = fallback_source
    return out


def _merge_public_quote_if_needed(symbol: str, quote: dict[str, Any] | None) -> dict[str, Any] | None:
    return _merge_quote_fallback_if_needed(symbol, quote)


def _quote_last_is_basis_like(quote: dict[str, Any] | None) -> bool:
    if not isinstance(quote, dict):
        return False
    last = _quote_positive_float(quote.get("last")) or _quote_positive_float(quote.get("last_done"))
    basis = (
        _quote_positive_float(quote.get("change_basis_price"))
        or _quote_positive_float(quote.get("prev_close"))
        or _quote_positive_float(quote.get("official_prev_close"))
        or _quote_positive_float(quote.get("rth_prev_session_close"))
    )
    if last is None or basis is None:
        return False
    return abs(last - basis) <= max(abs(basis) * 0.00005, 0.01)


def _overlay_quote_last_from_latest_bar_if_needed(
    symbol: str,
    quote: dict[str, Any] | None,
    tday: list[Bar],
    cfg: Qqq0dteConfig,
    bars_source: str | None,
) -> dict[str, Any] | None:
    if not tday:
        return quote
    latest = tday[-1]
    latest_close = _quote_positive_float(getattr(latest, "close", None))
    if latest_close is None:
        return quote

    quote_is_dict = isinstance(quote, dict)
    quote_last = (
        _quote_positive_float(quote.get("last")) or _quote_positive_float(quote.get("last_done"))
        if quote_is_dict
        else None
    )
    should_overlay = False
    if not quote_is_dict:
        should_overlay = True
    elif not bool(quote.get("available")) or quote_last is None:
        should_overlay = True
    elif _quote_last_is_basis_like(quote) and abs(latest_close - quote_last) > max(abs(quote_last) * 0.00005, 0.01):
        should_overlay = True
    elif _quote_looks_stale_for_session(quote) and abs(latest_close - quote_last) > max(abs(quote_last) * 0.00005, 0.01):
        should_overlay = True

    if not should_overlay:
        return quote

    bar_utc = _bar_to_utc_datetime(latest.date, cfg)
    out: dict[str, Any] = dict(quote) if quote_is_dict else {}
    if quote_last is not None:
        out["quote_last_before_kline_overlay"] = quote_last
    if quote_is_dict and quote.get("source") is not None:
        out["quote_source_before_kline_overlay"] = quote.get("source")
    out["symbol"] = str(symbol or "").strip().upper()
    out["available"] = True
    out["last"] = latest_close
    out["last_done"] = latest_close
    out["price_type"] = "kline_latest_close_fallback"
    out["source"] = "kline_latest_close_fallback"
    out["timestamp"] = bar_utc.isoformat()
    out["quote_kline_overlay"] = True
    out["quote_kline_overlay_source"] = str(bars_source or "latest_bar")
    out["quote_kline_overlay_bar_utc"] = bar_utc.isoformat()
    return out


def _fetch_bars_cloud_fallback(symbol: str, days: int, kline: str) -> tuple[list[Bar], str] | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    data = _cloud_collector_get_json(
        "/internal/longport/history-bars",
        {"symbol": sym, "days": max(1, int(days)), "kline": str(kline), "fresh": "false", "priority": "high"},
        timeout=max(_API_TIMEOUT, 20.0),
    )
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return None
    out: list[Bar] = []
    for x in items:
        if not isinstance(x, dict):
            continue
        try:
            out.append(
                Bar(
                    date=coerce_bar_datetime(x.get("date")),
                    open=float(x.get("open", 0.0) or 0.0),
                    high=float(x.get("high", 0.0) or 0.0),
                    low=float(x.get("low", 0.0) or 0.0),
                    close=float(x.get("close", 0.0) or 0.0),
                    volume=float(x.get("volume", 0.0) or 0.0),
                )
            )
        except Exception:
            continue
    if not out:
        return None
    out.sort(key=lambda b: b.date)
    src = str(data.get("source") or "qqq_cloud_collector") if isinstance(data, dict) else "qqq_cloud_collector"
    return out, f"cloud_{src}"


def _fetch_bars_public_fallback(symbol: str, days: int, kline: str) -> tuple[list[Bar], str] | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    q = urllib.parse.urlencode(
        {
            "symbol": sym,
            "period": str(kline),
            "days": max(1, int(days)),
            "limit": 0,
            "source": "auto",
        }
    )
    data = _api_get_json(f"/market-data/klines?{q}", timeout=max(_API_TIMEOUT, 15.0))
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return None
    out: list[Bar] = []
    for x in items:
        if not isinstance(x, dict):
            continue
        try:
            out.append(
                Bar(
                    date=coerce_bar_datetime(x.get("date")),
                    open=float(x.get("open", 0.0) or 0.0),
                    high=float(x.get("high", 0.0) or 0.0),
                    low=float(x.get("low", 0.0) or 0.0),
                    close=float(x.get("close", 0.0) or 0.0),
                    volume=float(x.get("volume", 0.0) or 0.0),
                )
            )
        except Exception:
            continue
    if not out:
        return None
    out.sort(key=lambda b: b.date)
    src = str(data.get("source") or "public_market") if isinstance(data, dict) else "public_market"
    return out, f"public_{src}"


def _fetch_bars_fallback(symbol: str, days: int, kline: str) -> tuple[list[Bar], str] | None:
    global _LAST_BARS_TIME_METADATA
    # A public provider may silently return daily candles for a requested 1m
    # interval.  That is unsafe for intraday entry/exit decisions, so only the
    # authenticated internal path and the dedicated cloud minute cache may
    # satisfy a 1m Worker request.
    result = _fetch_bars_cloud_fallback(symbol, days, kline)
    if result is None and str(kline or "").strip().lower() != "1m":
        result = _fetch_bars_public_fallback(symbol, days, kline)
    if result is not None:
        _LAST_BARS_TIME_METADATA = {"source": result[1], "declared_timezone": "UTC"}
    return result


def _runtime_realtime_quote_fields(symbol: str, quote: dict[str, Any] | None, source: str | None = None) -> dict[str, Any]:
    """写入 runtime 的实时标的价格快照（供 setup 状态直接展示）。"""
    out: dict[str, Any] = {"realtime_quote_symbol": str(symbol or "").strip().upper()}
    if source:
        out["realtime_quote_source"] = str(source)
    if not isinstance(quote, dict):
        out["realtime_quote"] = {"available": False}
        return out
    last = quote.get("last")
    prev = quote.get("prev_close")
    basis = _quote_positive_float(quote.get("change_basis_price")) or _quote_positive_float(prev)
    chg_pct: float | None = None
    try:
        if basis is not None and basis > 0 and last is not None:
            basis_f = max(float(basis), 1e-12)
            chg_pct = round((float(last) - basis_f) / basis_f * 100.0, 4)
    except Exception:
        chg_pct = None
    out["realtime_quote"] = {
        "available": bool(quote.get("available", False)),
        "last": last,
        "prev_close": basis if basis is not None else prev,
        "official_prev_close": quote.get("official_prev_close"),
        "rth_prev_session_close": quote.get("rth_prev_session_close"),
        "current_rth_session_close": quote.get("current_rth_session_close"),
        "change_basis_price": basis,
        "change_basis_source": quote.get("change_basis_source") or quote.get("prev_close_source"),
        "change_basis_note": quote.get("change_basis_note"),
        "change_pct": chg_pct,
        "timestamp": quote.get("timestamp"),
    }
    if quote.get("prev_close_source"):
        out["realtime_quote"]["prev_close_source"] = quote.get("prev_close_source")
    for key in (
        "quote_kline_overlay",
        "quote_kline_overlay_source",
        "quote_kline_overlay_bar_utc",
        "quote_last_before_kline_overlay",
        "quote_source_before_kline_overlay",
    ):
        if quote.get(key) is not None:
            out["realtime_quote"][key] = quote.get(key)
    return out


def _prev_session_close_from_bars(bars: list[Bar], today_d: date, tz_name: str) -> float | None:
    by_d: dict[date, list[Bar]] = {}
    for b in bars:
        try:
            d = ny_date(b.date, tz_name)
        except Exception:
            continue
        if d < today_d:
            by_d.setdefault(d, []).append(b)
    if not by_d:
        return None
    prior_d = sorted(by_d.keys())[-1]
    xs = sorted(by_d.get(prior_d) or [], key=lambda x: x.date)
    if not xs:
        return None
    return _quote_positive_float(getattr(xs[-1], "close", None))


def _prev_session_rth_close_from_bars(
    bars: list[Bar],
    today_d: date,
    tz_name: str,
    cfg: Qqq0dteConfig | None = None,
) -> float | None:
    by_d: dict[date, list[Bar]] = {}
    for b in bars:
        try:
            ny = to_ny(b.date, tz_name)
            d = ny.date()
        except Exception:
            continue
        if d >= today_d:
            continue
        if cfg is not None:
            open_t, close_t = rth_bounds(cfg, d)
            if not (open_t <= ny < close_t):
                continue
        by_d.setdefault(d, []).append(b)
    if not by_d:
        return None
    prior_d = sorted(by_d.keys())[-1]
    xs = sorted(by_d.get(prior_d) or [], key=lambda x: x.date)
    if not xs:
        return None
    return _quote_positive_float(getattr(xs[-1], "close", None))


def _current_session_rth_close_from_bars(
    bars: list[Bar],
    today_d: date,
    tz_name: str,
    cfg: Qqq0dteConfig | None = None,
    *,
    now_utc: datetime | None = None,
) -> float | None:
    """After the RTH close, use today's final RTH bar as the extended-hours basis."""
    if cfg is None:
        return None
    try:
        now_dt = now_utc or datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_et = now_dt.astimezone(ZoneInfo("America/New_York"))
        _, close_t = rth_bounds(cfg, today_d)
    except Exception:
        return None
    if now_et.date() != today_d or now_et < close_t:
        return None

    open_t, close_t = rth_bounds(cfg, today_d)
    strict: list[tuple[datetime, Bar]] = []
    inclusive_close: list[tuple[datetime, Bar]] = []
    for b in bars:
        try:
            ny = to_ny(b.date, tz_name)
        except Exception:
            continue
        if ny.date() != today_d:
            continue
        if open_t <= ny < close_t:
            strict.append((ny, b))
        elif open_t <= ny <= close_t:
            inclusive_close.append((ny, b))
    xs = strict or inclusive_close
    if not xs:
        return None
    xs.sort(key=lambda row: row[0])
    last_ny, last_bar = xs[-1]
    max_lag_minutes = max(1.0, _env_float("QQQ_0DTE_CURRENT_RTH_CLOSE_MAX_LAG_MINUTES", 45.0))
    if (close_t - last_ny).total_seconds() / 60.0 > max_lag_minutes:
        return None
    return _quote_positive_float(getattr(last_bar, "close", None))


def _prev_session_daily_close_fallback(symbol: str, today_d: date) -> float | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    q = urllib.parse.urlencode({"symbol": sym, "days": 10, "kline": "1d", "fresh": "true"})
    try:
        data = _api_get_json(f"/internal/longport/history-bars?{q}", timeout=max(_API_TIMEOUT, 12.0))
    except Exception:
        return None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    rows: list[tuple[date, float]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        close = _quote_positive_float(item.get("close"))
        if close is None:
            continue
        try:
            d = coerce_bar_datetime(item.get("date")).date()
        except Exception:
            continue
        if d < today_d:
            rows.append((d, close))
    if not rows:
        return None
    rows.sort(key=lambda row: row[0])
    return rows[-1][1]


def _quote_with_prev_close_fallback(
    quote: dict[str, Any] | None,
    prev_close: float | None,
    *,
    rth_prev_close: float | None = None,
    current_rth_close: float | None = None,
    discrepancy_threshold_pct: float = 0.5,
) -> dict[str, Any] | None:
    if not isinstance(quote, dict):
        return quote

    official = _quote_positive_float(quote.get("prev_close"))
    prev = _quote_positive_float(prev_close)
    rth_prev = _quote_positive_float(rth_prev_close)
    current_rth = _quote_positive_float(current_rth_close)
    basis = official
    basis_source = "official_prev_close" if official is not None else None
    note: str | None = None

    if current_rth is not None:
        basis = current_rth
        basis_source = "current_rth_session_close"
        if official is not None:
            diff_pct = abs(official - current_rth) / max(current_rth, 1e-12) * 100.0
            if diff_pct > 0.01:
                note = f"afterhours_current_rth_close_overrides_official_{diff_pct:.3f}%"
    elif official is not None and rth_prev is not None:
        diff_pct = abs(official - rth_prev) / max(rth_prev, 1e-12) * 100.0
        if diff_pct > max(0.0, float(discrepancy_threshold_pct)):
            basis = rth_prev
            basis_source = "rth_prev_session_close"
            note = f"official_prev_close_diff_{diff_pct:.3f}%"
    elif rth_prev is not None:
        basis = rth_prev
        basis_source = "rth_prev_session_close"
    elif official is None and prev is not None:
        basis = prev
        basis_source = "kline_prev_session_close"

    if basis is None:
        return quote

    out = dict(quote)
    if official is not None:
        out["official_prev_close"] = official
    if rth_prev is not None:
        out["rth_prev_session_close"] = rth_prev
    if current_rth is not None:
        out["current_rth_session_close"] = current_rth
    out["prev_close"] = basis
    out["prev_close_source"] = basis_source or "kline_prev_session_close"
    out["change_basis_price"] = basis
    out["change_basis_source"] = out["prev_close_source"]
    if note:
        out["change_basis_note"] = note
    return out


def _today_bars(cfg: Qqq0dteConfig, bars: list[Bar]) -> tuple[date, list[Bar]]:
    today_d = ny_date(datetime.now(timezone.utc), cfg.assume_bars_timezone)
    out = [b for b in bars if ny_date(b.date, cfg.assume_bars_timezone) == today_d]
    out.sort(key=lambda b: b.date)
    return today_d, out


def _fetch_option_expiries(symbol: str) -> list[date]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    q = urllib.parse.urlencode({"symbol": sym})
    data = _api_get_json(f"/options/expiries?{q}", timeout=min(_API_TIMEOUT, 8.0))
    xs = data.get("expiries") if isinstance(data, dict) else None
    if not isinstance(xs, list):
        return []
    out: list[date] = []
    for x in xs:
        try:
            out.append(date.fromisoformat(str(x)))
        except Exception:
            continue
    out.sort()
    return out


def _add_weekday_days(base: date, offset_days: int) -> date:
    if offset_days <= 0:
        return base
    d = base
    moved = 0
    while moved < offset_days:
        d = d + timedelta(days=1)
        if d.weekday() < 5:
            moved += 1
    return d


def _expiry_for_resolve(raw: dict[str, Any], cfg: Qqq0dteConfig, *, underlying: str) -> str | None:
    exp_raw = raw.get("expiry_date")
    exp_override: date | None = None
    if isinstance(exp_raw, str) and exp_raw.strip():
        try:
            exp_override = date.fromisoformat(exp_raw.strip())
        except Exception:
            exp_override = None
    try:
        off = max(0, int(raw.get("expiry_offset_days", 0) or 0))
    except Exception:
        off = 0
    base = ny_date(datetime.now(timezone.utc), cfg.assume_bars_timezone)

    # The 0DTE worker must fail closed on today's chain. Selecting the next
    # available expiry silently changes the product and its risk profile.
    if _WORKER_INSTANCE == "0dte":
        return exp_override.isoformat() if exp_override is not None else base.isoformat()

    expiries = _fetch_option_expiries(underlying)

    # 显式日期优先：若当天无链，自动向后贴合到最近可交易到期日，避免周末/假日空链。
    if exp_override is not None:
        if not expiries:
            return exp_override.isoformat()
        for d in expiries:
            if d >= exp_override:
                return d.isoformat()
        return expiries[-1].isoformat()

    # 默认走交易日偏移：从「>= base」的可交易到期日中按偏移取第 N 个。
    if expiries:
        future = [d for d in expiries if d >= base]
        if future:
            idx = min(off, len(future) - 1)
            return future[idx].isoformat()
        return expiries[-1].isoformat()

    # 兜底：无 expiries 数据时至少按工作日偏移，避免 +1 落到周六。
    return _add_weekday_days(base, off).isoformat()


def _strict_0dte_entry_expiry_guard(expiry_date: str | None, cfg: Qqq0dteConfig) -> dict[str, Any] | None:
    if _WORKER_INSTANCE != "0dte":
        return None
    expected = ny_date(datetime.now(timezone.utc), cfg.assume_bars_timezone).isoformat()
    actual = str(expiry_date or "").strip()
    if actual == expected:
        return None
    return {
        "error": "strict_0dte_expiry_mismatch",
        "expected_expiry_date": expected,
        "resolved_expiry_date": actual or None,
    }


def _order_quote_refresh_enabled(raw: dict[str, Any] | None = None) -> bool:
    if isinstance(raw, dict):
        for key in ("refresh_option_quote_before_order", "refresh_option_price_before_order"):
            if key in raw:
                val = raw.get(key)
                if isinstance(val, bool):
                    return bool(val)
                text = str(val).strip().lower()
                if text in {"1", "true", "yes", "on"}:
                    return True
                if text in {"0", "false", "no", "off"}:
                    return False
    env = str(os.getenv("QQQ_0DTE_REFRESH_OPTION_QUOTE_BEFORE_ORDER", "true")).strip().lower()
    return env not in {"0", "false", "no", "off"}


def _book_first_price(rows: Any, *keys: str) -> float | None:
    if not isinstance(rows, list) or not rows:
        return None
    first = rows[0]
    if isinstance(first, dict):
        for key in keys:
            px = _quote_positive_float(first.get(key))
            if px is not None:
                return px
    if isinstance(first, (list, tuple)) and first:
        return _quote_positive_float(first[0])
    return _quote_positive_float(first)


def _option_quote_level(q: dict[str, Any], side: str) -> float | None:
    if side == "ask":
        direct = ("ask", "best_ask", "ask_price", "offer", "offer_price")
        book = "asks"
    else:
        direct = ("bid", "best_bid", "bid_price")
        book = "bids"
    for key in direct:
        px = _quote_positive_float(q.get(key))
        if px is not None:
            return px
    return _book_first_price(q.get(book), "price", side, f"{side}_price")


def _fetch_live_option_quote_for_order(symbol: str, raw: dict[str, Any] | None = None) -> dict[str, Any] | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    q = _quote_request_query(sym, raw)
    data = _api_get_json(f"/internal/longport/quote?{q}", timeout=min(_API_TIMEOUT, 8.0))
    if not isinstance(data, dict) or not bool(data.get("available")):
        return None
    bid = _option_quote_level(data, "bid")
    ask = _option_quote_level(data, "ask")
    last = _quote_positive_float(data.get("last")) or _quote_positive_float(data.get("last_done"))
    if bid is None and ask is None and last is None:
        return None
    out = dict(data)
    out["symbol"] = sym
    if bid is not None:
        out["bid"] = bid
    if ask is not None:
        out["ask"] = ask
    if last is not None:
        out["last"] = last
    return out


def _fetch_fresh_option_depth_for_order(symbol: str, raw: dict[str, Any]) -> dict[str, Any] | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    params: dict[str, Any] = {"symbol": sym}
    account_id = _effective_account_id(raw)
    if account_id:
        params["account_id"] = account_id
    try:
        attempts = max(0, min(3, int(raw.get("entry_depth_retry_count") or 2)))
    except (TypeError, ValueError):
        attempts = 2
    try:
        backoff = max(0.0, min(3.0, float(raw.get("entry_depth_retry_backoff_seconds") or 0.25)))
    except (TypeError, ValueError):
        backoff = 0.25
    last: dict[str, Any] | None = None
    for attempt in range(attempts + 1):
        data = _api_get_json(f"/options/depth?{urllib.parse.urlencode(params)}", timeout=min(_API_TIMEOUT, 8.0))
        if isinstance(data, dict):
            last = {
                "symbol": sym,
                "bid": _to_float_or_none(data.get("bid")),
                "ask": _to_float_or_none(data.get("ask")),
                "bid_size": _to_float_or_none(data.get("bid_size")),
                "ask_size": _to_float_or_none(data.get("ask_size")),
                "complete": bool(data.get("complete")),
                "source": str(data.get("source") or "options_depth"),
                "attempts": attempt + 1,
            }
            if last["complete"] and last["bid"] and last["ask"]:
                return last
        if attempt < attempts and backoff > 0:
            time.sleep(backoff * (2**attempt))
    return last


def _enqueue_entry_depth_requests(
    legs_payload: dict[str, Any],
    raw: dict[str, Any],
    *,
    request_reason: str = "entry_candidate",
) -> dict[str, Any]:
    """Publish entry legs for the collector's next priority refresh."""
    owner = _effective_owner_id(raw)
    if not owner or not isinstance(legs_payload, dict):
        return {"inserted": 0, "deduplicated": 0, "request_ids": []}
    legs = _legs_from_order_payload(legs_payload)
    requests: list[dict[str, Any]] = []
    for leg in legs:
        if _normalize_order_side_text(leg.get("side")) != "buy":
            continue
        meta = _parse_option_symbol_meta(str(leg.get("symbol") or ""))
        if not meta or not meta.get("expiry_date"):
            continue
        requests.append(
            {
                "owner_id": owner,
                "account_id": _effective_account_id(raw),
                "broker_provider": _effective_broker_provider(raw),
                "underlying": f"{meta['underlying']}.US" if "." not in str(meta["underlying"]) else meta["underlying"],
                "expiry": meta["expiry_date"],
                "option_symbol": meta["symbol"],
                "leg_role": meta["right"],
                "priority": 1000,
                "request_reason": request_reason,
                "deadline_at_utc": (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat(),
            }
        )
    if not requests:
        return {"inserted": 0, "deduplicated": 0, "request_ids": []}
    db_path = str(
        raw.get("quote_collector_db_path")
        or raw.get("option_flow_db_path")
        or raw.get("db_path")
        or DEFAULT_DB_PATH
    ).strip()
    try:
        return enqueue_depth_requests(requests, db_path=db_path)
    except Exception as exc:
        return {"inserted": 0, "deduplicated": 0, "request_ids": [], "error": str(exc)}


def _evaluate_entry_legs_quality(details: list[dict[str, Any]]) -> dict[str, Any]:
    blocks: list[str] = []
    for item in details:
        for reason in item.get("blocks") or []:
            blocks.append(f"{item.get('symbol') or 'unknown'}:{reason}")
    return {
        "status": "ready" if details and not blocks else "blocked",
        "eligible": bool(details) and not blocks,
        "leg_count": len(details),
        "blocked_leg_count": sum(bool(item.get("blocks")) for item in details),
        "blocks": blocks,
        "legs": details,
    }


def _validate_fresh_entry_depth(
    *,
    raw: dict[str, Any],
    depth: dict[str, Any] | None,
    leg: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    cfg = _intraday_safety_config(raw)
    snapshot = depth if isinstance(depth, dict) else {}
    bid = _to_float_or_none(snapshot.get("bid"))
    ask = _to_float_or_none(snapshot.get("ask"))
    complete = bool(snapshot.get("complete")) and bid is not None and bid > 0 and ask is not None and ask > 0
    mid = (bid + ask) / 2.0 if complete else None
    spread_pct = (ask - bid) / mid if complete and mid and mid > 0 else None
    blocks: list[str] = []
    if not complete:
        blocks.append("fresh_depth_bid_ask_unavailable")
    if bid is not None and ask is not None and ask < bid:
        blocks.append("crossed_bid_ask")
    if bid is not None and bid < float(cfg.get("min_bid") or 0.0):
        blocks.append("bid_unavailable")
    if ask is not None and ask < float(cfg.get("min_ask") or 0.0):
        blocks.append("ask_unavailable")
    if bool(cfg.get("require_entry_depth_size", False)):
        bid_size = _to_float_or_none(snapshot.get("bid_size"))
        ask_size = _to_float_or_none(snapshot.get("ask_size"))
        if bid_size is None or bid_size < 1:
            blocks.append("bid_size_unavailable")
        if ask_size is None or ask_size < 1:
            blocks.append("ask_size_unavailable")
    if mid is not None and mid < float(cfg.get("min_mid") or 0.0):
        blocks.append("mid_too_low")
    if spread_pct is not None and spread_pct > float(cfg.get("max_bid_ask_spread_pct") or 1.0):
        blocks.append("bid_ask_spread_too_wide")
    return not blocks, {
        "symbol": str(leg.get("symbol") or "").strip().upper(),
        "side": _normalize_order_side_text(leg.get("side")),
        "depth": snapshot,
        "mid": mid,
        "spread_pct": spread_pct,
        "blocks": blocks,
    }


def _refresh_intraday_entry_depth_before_submit(
    legs_payload: dict[str, Any],
    raw: dict[str, Any],
) -> tuple[bool, dict[str, Any], dict[str, Any]]:
    payload = copy.deepcopy(legs_payload)
    legs_obj = payload.get("legs")
    target_legs = legs_obj if isinstance(legs_obj, list) else [payload]
    queue_result = _enqueue_entry_depth_requests(payload, raw)
    updates: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    safety = _intraday_safety_config(raw)
    max_drift_pct = float(safety.get("max_entry_price_drift_pct") or 0.0)
    for idx, leg in enumerate(target_legs):
        if not isinstance(leg, dict) or _normalize_order_side_text(leg.get("side")) != "buy":
            continue
        sym = str(leg.get("symbol") or "").strip().upper()
        if not sym or _parse_option_symbol_meta(sym) is None:
            errors.append({"index": idx, "symbol": sym, "blocks": ["invalid_option_symbol"]})
            continue
        depth = _fetch_fresh_option_depth_for_order(sym, raw)
        ok, detail = _validate_fresh_entry_depth(raw=raw, depth=depth, leg=leg)
        if not ok:
            errors.append({"index": idx, **detail})
            continue
        ask = _to_float_or_none((depth or {}).get("ask"))
        new_px = _quantize_limit_price_per_share(float(ask or 0.0), side="buy")
        if new_px <= 0:
            errors.append({"index": idx, **detail, "blocks": [*detail.get("blocks", []), "ask_unavailable"]})
            continue
        old_px = _to_float_or_none(leg.get("price"))
        drift_pct = ((new_px - old_px) / old_px) if old_px is not None and old_px > 0 else None
        if drift_pct is not None and drift_pct > max_drift_pct:
            errors.append(
                {
                    "index": idx,
                    **detail,
                    "old_price": old_px,
                    "new_price": new_px,
                    "price_drift_pct": drift_pct,
                    "max_entry_price_drift_pct": max_drift_pct,
                    "blocks": [*detail.get("blocks", []), "entry_price_moved_too_far"],
                }
            )
            continue
        leg["symbol"] = sym
        leg["price"] = new_px
        updates.append(
            {
                "index": idx,
                "old_price": old_px,
                "new_price": new_px,
                "price_drift_pct": drift_pct,
                "max_entry_price_drift_pct": max_drift_pct,
                **detail,
            }
        )
    candidate_quality = _evaluate_entry_legs_quality([*updates, *errors])
    result = {
        "enabled": True,
        "updated": updates,
        "errors": errors,
        "max_entry_price_drift_pct": max_drift_pct,
        "candidate_leg_quality": candidate_quality,
        "depth_request_queue": queue_result,
    }
    return not errors and bool(updates), payload, result


def _limit_price_from_live_option_quote(q: dict[str, Any], *, side: str) -> float | None:
    side_norm = _normalize_order_side_text(side)
    bid = _option_quote_level(q, "bid")
    ask = _option_quote_level(q, "ask")
    last = _quote_positive_float(q.get("last")) or _quote_positive_float(q.get("last_done"))
    mid = ((bid + ask) / 2.0) if bid is not None and ask is not None and ask >= bid else None
    if side_norm == "sell":
        raw_px = bid if bid is not None else mid if mid is not None else last
    else:
        raw_px = ask if ask is not None else mid if mid is not None else last
    if raw_px is None:
        return None
    px = _quantize_limit_price_per_share(float(raw_px), side=side_norm or "buy")
    return px if px > 0 else None


def _refresh_option_leg_prices_before_submit(
    legs_payload: dict[str, Any],
    raw: dict[str, Any],
    *,
    refresh_option_quotes: bool = True,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not refresh_option_quotes or not _order_quote_refresh_enabled(raw) or not isinstance(legs_payload, dict):
        return legs_payload, None
    payload = copy.deepcopy(legs_payload)
    legs_obj = payload.get("legs")
    target_legs = legs_obj if isinstance(legs_obj, list) else [payload]
    refreshed: list[dict[str, Any]] = []
    for idx, leg in enumerate(target_legs):
        if not isinstance(leg, dict):
            continue
        sym = str(leg.get("symbol") or "").strip().upper()
        if not sym or _parse_option_symbol_meta(sym) is None:
            continue
        side = _normalize_order_side_text(leg.get("side"))
        if side not in {"buy", "sell"}:
            continue
        quote = _fetch_live_option_quote_for_order(sym, raw)
        if quote is None:
            continue
        new_px = _limit_price_from_live_option_quote(quote, side=side)
        if new_px is None:
            continue
        old_px = _to_float_or_none(leg.get("price"))
        leg["symbol"] = sym
        leg["price"] = new_px
        refreshed.append(
            {
                "index": idx,
                "symbol": sym,
                "side": side,
                "old_price": old_px,
                "new_price": new_px,
                "bid": _option_quote_level(quote, "bid"),
                "ask": _option_quote_level(quote, "ask"),
                "last": _quote_positive_float(quote.get("last")) or _quote_positive_float(quote.get("last_done")),
                "source": str(quote.get("source") or "internal_longport"),
                "timestamp": quote.get("timestamp"),
                "age_seconds": quote.get("age_seconds"),
            }
        )
    if not refreshed:
        return payload, None
    return payload, {"enabled": True, "updated": refreshed}


def _place_order(
    legs_payload: dict[str, Any],
    raw: dict[str, Any],
    *,
    dry_run: bool,
    refresh_option_quotes: bool = True,
    order_purpose: str = "entry",
) -> tuple[bool, dict[str, Any]]:
    legs_payload, quote_price_refresh = _refresh_option_leg_prices_before_submit(
        legs_payload,
        raw,
        refresh_option_quotes=refresh_option_quotes,
    )
    if dry_run:
        when = datetime.now(timezone.utc)
        ts = int(when.timestamp())
        legs = _legs_from_order_payload(legs_payload)
        submitted: list[dict[str, Any]] = []
        for idx, leg in enumerate(legs):
            sym = str(leg.get("symbol") or "").strip().upper()
            side = _normalize_order_side_text(leg.get("side"))
            qty = max(0, int(float(leg.get("contracts") or 0) or 0))
            px = _to_float_or_none(leg.get("price")) or 0.0
            if not sym or side not in {"buy", "sell"} or qty <= 0 or px <= 0:
                continue
            row = {
                **leg,
                "order_id": f"dry_run:{sym}:{side}:{ts}:{idx}",
                "symbol": sym,
                "side": side,
                "contracts": qty,
                "price": px,
                "dry_run": True,
                "source": "dry_run_order_preview",
                "order_status": "dry_run_preview",
            }
            submitted.append(row)
        if submitted:
            _append_execution_ledger_rows(
                [
                    {
                        **(_normalize_execution_ledger_row(row, ts=ts, at_iso=when.isoformat()) or {}),
                        **{k: v for k, v in row.items() if k not in {"confirmation_token"}},
                        **_worker_account_context(raw),
                    }
                    for row in submitted
                    if _normalize_execution_ledger_row(row, ts=ts, at_iso=when.isoformat()) is not None
                ]
            )
        if len(submitted) == 1:
            out = {"dry_run": True, "mode": "single_leg", "order": submitted[0], "would_submit": legs_payload}
            if quote_price_refresh is not None:
                out["quote_price_refresh"] = quote_price_refresh
            return True, out
        if submitted:
            out = {"dry_run": True, "mode": "multi_leg", "result": {"ok": True, "legs_submitted": submitted}, "would_submit": legs_payload}
            if quote_price_refresh is not None:
                out["quote_price_refresh"] = quote_price_refresh
            return True, out
        out = {"dry_run": True, "would_submit": legs_payload}
        if quote_price_refresh is not None:
            out["quote_price_refresh"] = quote_price_refresh
        return True, out
    tok = _effective_confirmation_token(raw)
    body = {**legs_payload, "confirmation_token": tok, "order_purpose": order_purpose, "instance": _WORKER_INSTANCE}
    account_id = _effective_account_id(raw)
    if account_id:
        body["account_id"] = account_id
    ok, resp = _api_post_json("/options/order", body, timeout=_API_TIMEOUT)
    if quote_price_refresh is not None and isinstance(resp, dict):
        resp = {**resp, "quote_price_refresh": quote_price_refresh}
    return ok, resp


def _invoke_place_order(
    legs_payload: dict[str, Any],
    raw: dict[str, Any],
    *,
    dry_run: bool,
    order_purpose: str,
) -> tuple[bool, dict[str, Any]]:
    """Keep older injected/test order adapters compatible with purpose-aware calls."""
    try:
        return _place_order(legs_payload, raw, dry_run=dry_run, order_purpose=order_purpose)
    except TypeError as exc:
        if "unexpected keyword argument 'order_purpose'" not in str(exc):
            raise
        return _place_order(legs_payload, raw, dry_run=dry_run)


def _legs_from_order_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    legs = payload.get("legs")
    if isinstance(legs, list):
        return [x for x in legs if isinstance(x, dict)]
    sym = str(payload.get("symbol") or "").strip()
    side = str(payload.get("side") or "").strip()
    contracts = payload.get("contracts")
    if sym and side and contracts:
        leg = {"symbol": sym, "side": side, "contracts": contracts, "price": payload.get("price")}
        for key in ("position_group_id", "combo_mode"):
            val = str(payload.get(key) or "").strip()
            if val:
                leg[key] = val
        return [leg]
    return []


def _place_order_with_intraday_protection(
    legs_payload: dict[str, Any],
    raw: dict[str, Any],
    *,
    dry_run: bool,
    session_date: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    intraday_mode = _is_stock_options_intraday_mode(raw)
    depth_request_queue = _enqueue_entry_depth_requests(legs_payload, raw)
    quote_price_refresh: dict[str, Any] | None = None
    entry_depth_refresh: dict[str, Any] | None = None
    if intraday_mode and not dry_run:
        ok_depth, legs_payload, entry_depth_refresh = _refresh_intraday_entry_depth_before_submit(legs_payload, raw)
        if not ok_depth:
            return False, {
                "step": "fresh_entry_depth_guard",
                "error": "fresh_depth_bid_ask_unavailable",
                "entry_depth_refresh": entry_depth_refresh,
                "depth_request_queue": depth_request_queue,
            }
    else:
        legs_payload, quote_price_refresh = _refresh_option_leg_prices_before_submit(
            legs_payload,
            raw,
            refresh_option_quotes=True,
        )
    legs = _legs_from_order_payload(legs_payload)
    account_gate: dict[str, Any] | None = None
    execution_gate: dict[str, Any] | None = None
    if intraday_mode:
        safety = _intraday_safety_config(raw)
        if bool(safety.get("enabled", True)) and bool(safety.get("block_market_order", True)):
            bad = [
                {
                    "symbol": str(leg.get("symbol") or "").strip().upper(),
                    "side": _normalize_order_side_text(leg.get("side")),
                    "price": leg.get("price"),
                }
                for leg in legs
                if _normalize_order_side_text(leg.get("side")) == "buy" and (_to_float_or_none(leg.get("price")) or 0.0) <= 0
            ]
            if bad:
                return False, {
                    "step": "intraday_order_guard",
                    "error": "market_order_blocked",
                    "legs": bad,
                    **({"quote_price_refresh": quote_price_refresh} if quote_price_refresh is not None else {}),
                }
        execution_gate = _intraday_execution_risk_gate(raw, legs=legs, dry_run=dry_run, session_date=session_date)
        if bool(execution_gate.get("blocked")):
            return False, {
                "step": "intraday_execution_risk_gate",
                "error": "intraday_execution_risk_blocked",
                "execution_risk_gate": execution_gate,
                **({"quote_price_refresh": quote_price_refresh} if quote_price_refresh is not None else {}),
            }
        account_gate = _account_level_risk_gate(raw, legs=legs, dry_run=dry_run)
        if bool(account_gate.get("blocked")):
            return False, {
                "step": "account_level_risk_gate",
                "error": "account_risk_blocked",
                "account_risk_gate": account_gate,
                **({"quote_price_refresh": quote_price_refresh} if quote_price_refresh is not None else {}),
            }
    ok, resp = _place_order(legs_payload, raw, dry_run=dry_run, refresh_option_quotes=False)
    if isinstance(resp, dict) and quote_price_refresh is not None:
        resp = {**resp, "quote_price_refresh": quote_price_refresh}
    if isinstance(resp, dict) and entry_depth_refresh is not None:
        resp = {**resp, "entry_depth_refresh": entry_depth_refresh}
    if isinstance(resp, dict):
        resp = {**resp, "depth_request_queue": depth_request_queue}
    if isinstance(resp, dict) and account_gate is not None:
        resp = {**resp, "account_risk_gate": account_gate}
    if isinstance(resp, dict) and execution_gate is not None:
        resp = {**resp, "execution_risk_gate": execution_gate}
    if not ok:
        if intraday_mode and not dry_run:
            order_ids = _extract_order_ids_from_payload(resp)
            cancels: list[dict[str, Any]] = []
            for oid in order_ids:
                ok_cancel, cancel_resp = _api_cancel_order(raw, oid)
                cancels.append({"order_id": oid, "ok": ok_cancel, "response": cancel_resp})
            if cancels and isinstance(resp, dict):
                resp = {**resp, "intraday_failed_submit_cancel_scan": {"order_ids": order_ids, "cancels": cancels}}
            if order_ids and isinstance(resp, dict):
                _append_order_lifecycle_event(
                    {
                        "event": "entry_submit_failed_after_order_ids",
                        "state": "manual_review",
                        "order_ids": order_ids,
                        "response": resp,
                        "cancels": cancels,
                        **_worker_account_context(raw),
                    }
                )
                resp = {
                    **resp,
                    "manual_review_required": True,
                    "manual_review_lock": _write_manual_review_lock(
                        raw=raw,
                        reason="entry_submit_failed_after_order_ids",
                        detail=resp,
                        expected_legs=legs,
                        order_response=resp,
                    ),
                }
            elif isinstance(resp, dict) and str(resp.get("submission_outcome") or "") == "unknown":
                detail = {
                    "error": "entry_submit_outcome_unknown",
                    "response": resp,
                    "expected_legs": legs,
                }
                _append_order_lifecycle_event(
                    {
                        "event": "entry_submit_outcome_unknown",
                        "state": "manual_review",
                        "order_ids": [],
                        "response": resp,
                        "expected_legs": legs,
                        **_worker_account_context(raw),
                    }
                )
                resp = {
                    **resp,
                    "error": "entry_submit_outcome_unknown",
                    "manual_review_required": True,
                    "manual_review_lock": _write_manual_review_lock(
                        raw=raw,
                        reason="entry_submit_outcome_unknown",
                        detail=detail,
                        expected_legs=legs,
                        order_response=resp,
                    ),
                }
        return False, resp
    ok_guard, guard = _intraday_post_entry_order_protection(
        raw=raw,
        order_response=resp,
        expected_legs=legs,
        dry_run=dry_run,
    )
    if not ok_guard:
        return False, {"order": resp, "post_entry_guard": guard}
    if isinstance(resp, dict):
        resp = {**resp, "post_entry_guard": guard}
        reconciliation = guard.get("reconciliation") if isinstance(guard, dict) else None
        if isinstance(reconciliation, dict) and isinstance(reconciliation.get("filled_ledger_rows"), list):
            resp["reconciled_ledger_rows"] = reconciliation.get("filled_ledger_rows")
    return True, resp


def _process_resolve_and_enter(
    intent: TradeIntent,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    *,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    session_date: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    entry_time_guard = _intraday_entry_time_guard(raw, cfg)
    if entry_time_guard is not None:
        return False, {"step": "intraday_entry_time_guard", **entry_time_guard}
    exp = _expiry_for_resolve(raw, cfg, underlying=intent.underlying)
    expiry_guard = _strict_0dte_entry_expiry_guard(exp, cfg)
    if expiry_guard is not None:
        return False, {"step": "strict_0dte_expiry_guard", **expiry_guard}
    resolve_body = {
        "symbol": intent.underlying,
        "strike": float(intent.strike),
        "right": intent.right,
        "expiry_date": exp,
        "strike_window": float(raw.get("resolve_strike_window", resolve_defaults.get("strike_window", 5.0))),
        "standard_only": bool(raw.get("resolve_standard_only", resolve_defaults.get("standard_only", False))),
        "max_strike_diff": float(raw.get("resolve_max_strike_diff", resolve_defaults.get("max_strike_diff", 1.5))),
        "use_ask_for_buy_limit": True,
        "require_full_depth": True,
    }
    ok_r, res_r = _api_post_json("/strategy/qqq-0dte/resolve-contract", resolve_body, timeout=_API_TIMEOUT)
    if not ok_r or not bool(res_r.get("ok")):
        return False, {"step": "resolve-contract", "response": res_r}
    op = str(res_r.get("symbol") or "").strip().upper()
    if not op:
        return False, {"step": "resolve-contract", "error": "missing symbol", "response": res_r}
    limit_px = float(res_r.get("suggested_limit_price_per_share") or 0.0)
    if limit_px > 0:
        limit_px = _quantize_limit_price_per_share(limit_px, side="buy")
    legs_src = intent_to_legs_resolved(intent, op, limit_price_per_share=limit_px if limit_px > 0 else None)
    legs_for_guard = _legs_from_order_payload(legs_src)
    if legs_for_guard:
        gid = _position_group_id_for_legs(legs_for_guard, mode_name=str(intent.reason or "single"))
        legs_src["position_group_id"] = gid
        legs_src["combo_mode"] = str(intent.reason or "single")
        for leg in legs_for_guard:
            leg["position_group_id"] = gid
            leg["combo_mode"] = str(intent.reason or "single")
    q_detail: dict[str, Any] = {"enabled": False}
    if legs_for_guard:
        ok_q, q_detail = _validate_intraday_option_quote_quality(raw=raw, resolve_response=res_r, leg=legs_for_guard[0])
        if not ok_q and dry_run:
            return False, {"step": "intraday_option_quality_gate", "error": "option_quote_quality_failed", "detail": q_detail, "response": res_r}
    market_data_gate = _entry_market_data_gate(
        raw,
        cfg,
        underlying=intent.underlying,
        expiry=exp,
        dry_run=dry_run,
        option_symbols=[op],
        candidate_quote_details=[
            _candidate_quote_detail_from_resolve(res_r, q_detail, defer_until_submit=not dry_run)
        ] if legs_for_guard else [],
    )
    if market_data_gate.get("blocked"):
        return False, {"step": "entry_market_data_gate", "error": "entry_market_data_unavailable", "entry_market_data_gate": market_data_gate}
    ok_o, res_o = _place_order_with_intraday_protection(legs_src, raw, dry_run=dry_run, session_date=session_date)
    if not ok_o:
        return False, {"step": "options/order", "response": res_o}
    return True, {"step": "entry", "symbol": op, "order": res_o, "entry_market_data_gate": market_data_gate}


def _process_resolve_and_enter_multi_leg(
    intents: list[TradeIntent] | tuple[TradeIntent, ...],
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    *,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    mode_name: str,
    session_date: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    entry_time_guard = _intraday_entry_time_guard(raw, cfg)
    if entry_time_guard is not None:
        return False, {"step": f"intraday_entry_time_guard-{mode_name}", **entry_time_guard}
    if not intents:
        return False, {"step": f"resolve-contract-{mode_name}", "error": "no intents"}
    exp = _expiry_for_resolve(raw, cfg, underlying=intents[0].underlying)
    expiry_guard = _strict_0dte_entry_expiry_guard(exp, cfg)
    if expiry_guard is not None:
        return False, {"step": f"strict_0dte_expiry_guard-{mode_name}", **expiry_guard}
    legs: list[dict[str, Any]] = []
    meta_steps: list[dict[str, Any]] = []
    candidate_quote_details: list[dict[str, Any]] = []
    for intent in intents:
        resolve_body = {
            "symbol": intent.underlying,
            "strike": float(intent.strike),
            "right": intent.right,
            "expiry_date": exp,
            "strike_window": float(raw.get("resolve_strike_window", resolve_defaults.get("strike_window", 5.0))),
            "standard_only": bool(raw.get("resolve_standard_only", resolve_defaults.get("standard_only", False))),
            "max_strike_diff": float(raw.get("resolve_max_strike_diff", resolve_defaults.get("max_strike_diff", 1.5))),
            "use_ask_for_buy_limit": True,
            "require_full_depth": True,
        }
        ok_r, res_r = _api_post_json("/strategy/qqq-0dte/resolve-contract", resolve_body, timeout=_API_TIMEOUT)
        if not ok_r or not bool(res_r.get("ok")):
            return False, {"step": f"resolve-contract-{mode_name}", "response": res_r, "partial_legs": legs}
        op = str(res_r.get("symbol") or "").strip().upper()
        if not op:
            return False, {"step": f"resolve-contract-{mode_name}", "error": "missing symbol", "response": res_r}
        limit_px = float(res_r.get("suggested_limit_price_per_share") or 0.0)
        if limit_px > 0:
            limit_px = _quantize_limit_price_per_share(limit_px, side="buy")
        leg = {
            "symbol": op,
            "side": "buy",
            "contracts": max(1, int(intent.contracts)),
            "price": max(0.0, limit_px),
        }
        ok_q, q_detail = _validate_intraday_option_quote_quality(raw=raw, resolve_response=res_r, leg=leg)
        if not ok_q and dry_run:
            return False, {
                "step": f"intraday_option_quality_gate-{mode_name}",
                "error": "option_quote_quality_failed",
                "detail": q_detail,
                "response": res_r,
                "partial_legs": legs,
            }
        candidate_quote_details.append(
            _candidate_quote_detail_from_resolve(res_r, q_detail, defer_until_submit=not dry_run)
        )
        legs.append(leg)
        meta_steps.append(
            {
                "symbol": op,
                "strike": intent.strike,
                "right": intent.right,
                "leg_key": getattr(intent, "leg_key", "") or "",
                "resolve": res_r,
            }
        )
    market_data_gate = _entry_market_data_gate(
        raw,
        cfg,
        underlying=intents[0].underlying,
        expiry=exp,
        dry_run=dry_run,
        option_symbols=[str(leg.get("symbol") or "") for leg in legs],
        candidate_quote_details=candidate_quote_details,
    )
    if market_data_gate.get("blocked"):
        return False, {"step": f"entry_market_data_gate-{mode_name}", "error": "entry_market_data_unavailable", "entry_market_data_gate": market_data_gate, "partial_legs": legs}
    position_group_id = _position_group_id_for_legs(legs, mode_name=mode_name)
    for leg in legs:
        leg["position_group_id"] = position_group_id
        leg["combo_mode"] = mode_name
    ok_o, res_o = _place_order_with_intraday_protection(
        {"legs": legs, "position_group_id": position_group_id},
        raw,
        dry_run=dry_run,
        session_date=session_date,
    )
    if not ok_o:
        return False, {"step": f"options/order-{mode_name}", "response": res_o}
    return True, {
        "step": f"entry_{mode_name}",
        "order": res_o,
        "resolved": meta_steps,
        "position_group_id": position_group_id,
        "entry_market_data_gate": market_data_gate,
    }


def _process_resolve_and_enter_strangle(
    call_it: TradeIntent,
    put_it: TradeIntent,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    *,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    session_date: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    return _process_resolve_and_enter_multi_leg(
        [call_it, put_it],
        raw,
        cfg,
        dry_run=dry_run,
        resolve_defaults=resolve_defaults,
        mode_name="strangle",
        session_date=session_date,
    )


    exp = _expiry_for_resolve(raw, cfg, underlying=call_it.underlying)
    legs: list[dict[str, Any]] = []
    meta_steps: list[dict[str, Any]] = []
    for intent in (call_it, put_it):
        resolve_body = {
            "symbol": intent.underlying,
            "strike": float(intent.strike),
            "right": intent.right,
            "expiry_date": exp,
            "strike_window": float(raw.get("resolve_strike_window", resolve_defaults.get("strike_window", 5.0))),
            "standard_only": bool(raw.get("resolve_standard_only", resolve_defaults.get("standard_only", False))),
            "max_strike_diff": float(raw.get("resolve_max_strike_diff", resolve_defaults.get("max_strike_diff", 1.5))),
            "use_ask_for_buy_limit": True,
            "require_full_depth": True,
        }
        ok_r, res_r = _api_post_json("/strategy/qqq-0dte/resolve-contract", resolve_body, timeout=_API_TIMEOUT)
        if not ok_r or not bool(res_r.get("ok")):
            return False, {"step": "resolve-contract-strangle", "response": res_r, "partial_legs": legs}
        op = str(res_r.get("symbol") or "").strip().upper()
        if not op:
            return False, {"step": "resolve-contract-strangle", "error": "missing symbol", "response": res_r}
        limit_px = float(res_r.get("suggested_limit_price_per_share") or 0.0)
        if limit_px > 0:
            limit_px = _quantize_limit_price_per_share(limit_px, side="buy")
        legs.append(
            {
                "symbol": op,
                "side": "buy",
                "contracts": max(1, int(intent.contracts)),
                "price": max(0.0, limit_px),
            }
        )
        meta_steps.append({"symbol": op, "strike": intent.strike, "right": intent.right, "resolve": res_r})
    legs_payload = {"legs": legs}
    ok_o, res_o = _place_order(legs_payload, raw, dry_run=dry_run)
    if not ok_o:
        return False, {"step": "options/order-strangle", "response": res_o}
    return True, {"step": "entry_strangle", "order": res_o, "resolved": meta_steps}


def _resolve_and_enter_intents(
    intents: list[TradeIntent],
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    *,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    session_date: str | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Route a strategy signal to the appropriate single/multi-leg resolver."""
    if len(intents) >= 4 and all(getattr(x, "reason", "") == "morning_double_strangle" for x in intents[:4]):
        return _process_resolve_and_enter_multi_leg(
            intents[:4], raw, cfg, dry_run=dry_run, resolve_defaults=resolve_defaults,
            mode_name="double_strangle", session_date=session_date
        )
    if _is_morning_strangle_intents(intents):
        return _process_resolve_and_enter_strangle(
            intents[0], intents[1], raw, cfg,
            dry_run=dry_run,
            resolve_defaults=resolve_defaults,
            session_date=session_date,
        )
    return _process_resolve_and_enter(
        intents[0], raw, cfg, dry_run=dry_run, resolve_defaults=resolve_defaults, session_date=session_date
    )


def _apply_confirmed_entry(
    session: Any,
    detail: dict[str, Any] | None,
    intents: list[TradeIntent],
    *,
    entry_variant: str,
    opportunity_id: str | None = None,
    market_slot_id: str | None = None,
    market_snapshot_id: str | None = None,
) -> Any:
    """Apply the shared post-submit bookkeeping for a confirmed entry."""
    normalized = detail if isinstance(detail, dict) else {}
    opportunity_metadata = {
        key: value
        for key, value in {
            "opportunity_id": opportunity_id,
            "market_slot_id": market_slot_id,
            "opportunity_slot_id": market_slot_id,
            "market_snapshot_id": market_snapshot_id,
        }.items()
        if value not in (None, "")
    }
    _append_execution_ledger_from_detail(
        normalized,
        metadata={"strategy_variant": entry_variant, "entry_strategy_variant": entry_variant, **opportunity_metadata},
    )
    _patch_session_entry_px_from_order(session, detail=normalized, intents=intents)
    open_live = _extract_open_live_from_entry(normalized, intents)
    if isinstance(open_live, dict):
        open_live.update(opportunity_metadata)
    return open_live


def _resolve_exit_for_snapshot(
    ex: dict[str, Any],
    *,
    underlying: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    execution_metadata: dict[str, Any] | None = None,
) -> tuple[str, bool, dict[str, Any]]:
    """Resolve a bar-triggered exit while preserving its ledger association."""
    side = str(ex.get("side") or "")
    with _execution_opportunity_context(execution_metadata):
        if side == "double_strangle":
            ok, detail = _resolve_and_exit_double_strangle(
                ex,
                underlying=underlying,
                raw=raw,
                cfg=cfg,
                dry_run=dry_run,
                resolve_defaults=resolve_defaults,
            )
        elif side == "strangle":
            ok, detail = _resolve_and_exit_strangle(
                ex,
                underlying=underlying,
                raw=raw,
                cfg=cfg,
                dry_run=dry_run,
                resolve_defaults=resolve_defaults,
            )
        else:
            right = "call" if "call" in side else "put"
            ok, detail = _resolve_and_exit(
                strike=float(ex.get("strike") or 0.0),
                right=right,
                contracts=int(ex.get("contracts") or 1),
                limit_px=float(ex.get("exit_px") or 0.0),
                underlying=underlying,
                raw=raw,
                cfg=cfg,
                dry_run=dry_run,
                resolve_defaults=resolve_defaults,
            )
    return side, ok, detail if isinstance(detail, dict) else {}


def _resolve_and_exit_strangle(
    ex: dict[str, Any],
    *,
    underlying: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    exp = _expiry_for_resolve(raw, cfg, underlying=underlying)
    contracts = max(1, int(ex.get("contracts") or 1))
    close_call = bool(ex.get("close_call", True))
    close_put = bool(ex.get("close_put", True))
    meta_steps: list[dict[str, Any]] = []
    resolved_rows: list[dict[str, Any]] = []
    leg_specs: list[tuple[float, str, str]] = []
    if close_call:
        leg_specs.append((float(ex.get("call_strike") or 0.0), "call", "call_exit_px"))
    if close_put:
        leg_specs.append((float(ex.get("put_strike") or 0.0), "put", "put_exit_px"))
    if not leg_specs:
        return False, {"step": "resolve-contract-strangle-exit", "error": "no legs selected to close", "ex": ex}
    for strike, right, snap_key in leg_specs:
        resolve_body = {
            "symbol": underlying,
            "strike": float(strike),
            "right": right,
            "expiry_date": exp,
            "strike_window": float(raw.get("resolve_strike_window", resolve_defaults.get("strike_window", 5.0))),
            "standard_only": bool(raw.get("resolve_standard_only", resolve_defaults.get("standard_only", False))),
            "max_strike_diff": float(raw.get("resolve_max_strike_diff", resolve_defaults.get("max_strike_diff", 1.5))),
            "use_bid_for_sell_limit": True,
        }
        ok_r, res_r = _api_post_json("/strategy/qqq-0dte/resolve-contract", resolve_body, timeout=_API_TIMEOUT)
        if not ok_r or not bool(res_r.get("ok")):
            plegs: list[dict[str, Any]] = []
            tk = _option_price_tick()
            for L in resolved_rows:
                qr = max(0.0, L["q_api"] if L["q_api"] > 0 else L["q_snap"])
                lp = _quantize_limit_price_per_share(qr, side="sell") if qr > 0 else 0.0
                plegs.append(
                    {
                        "symbol": L["op"],
                        "side": "sell",
                        "contracts": contracts,
                        "price": max(tk, lp) if lp > 0 else 0.0,
                    }
                )
            return False, {
                "step": "resolve-contract-strangle-exit",
                "response": res_r,
                "partial_legs": plegs,
                "partial_resolved": meta_steps,
            }
        op = str(res_r.get("symbol") or "").strip().upper()
        if not op:
            return False, {"step": "resolve-contract-strangle-exit", "error": "missing symbol", "response": res_r}
        q_api = float(res_r.get("suggested_limit_price_per_share") or 0.0)
        q_snap = float(ex.get(snap_key) or 0.0)
        resolved_rows.append({"op": op, "q_api": q_api, "q_snap": q_snap})
        meta_steps.append({"symbol": op, "strike": strike, "right": right, "resolve": res_r})
    tick = _option_price_tick()
    max_retry = _sell_exit_price_max_retries()
    down_steps = 0
    last_o: dict[str, Any] = {}
    while down_steps < max_retry:
        watchdog_detail: dict[str, Any] | None = None
        legs: list[dict[str, Any]] = []
        for L in resolved_rows:
            q_raw = max(0.0, L["q_api"] if L["q_api"] > 0 else L["q_snap"])
            if q_raw > 0:
                base = _quantize_limit_price_per_share(q_raw, side="sell")
                q_px = max(tick, base - tick * down_steps)
            else:
                q_px = 0.0
            legs.append({"symbol": L["op"], "side": "sell", "contracts": contracts, "price": q_px})
        legs_payload = {"legs": legs}
        active_guard = _active_exit_order_guard(raw, legs, dry_run=dry_run)
        if active_guard is not None:
            if active_guard.get("retry_allowed"):
                legs = [x for x in active_guard.get("retry_legs", legs) if isinstance(x, dict)]
                legs_payload = {"legs": legs}
                watchdog_detail = active_guard
            else:
                existing_rec = _existing_filled_exit_reconciliation(raw, legs, dry_run=dry_run, candidate_order_ids=active_guard.get("order_ids"))
                if existing_rec is not None:
                    detail = _with_exit_reconciliation(
                        {
                            "step": "exit_strangle",
                            "order": {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs}},
                            "resolved": meta_steps,
                            "exit_expected_legs": legs,
                            "exit_price_retries": down_steps,
                            "exit_existing_fill_detected": True,
                        },
                        existing_rec,
                    )
                    _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing_rec, reason="strangle_exit_existing_fill")
                    return True, {**detail, "exit_fill_confirmed": True}
                return False, {**active_guard, "resolved": meta_steps, "exit_expected_legs": legs}
        guard_ok, guard_detail = _preflight_sell_legs_against_broker_positions(legs, raw, dry_run=dry_run)
        if not guard_ok:
            existing_rec = _existing_filled_exit_reconciliation(raw, legs, dry_run=dry_run)
            if existing_rec is not None:
                detail = _with_exit_reconciliation(
                    {
                        "step": "exit_strangle",
                        "order": {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs}},
                        "resolved": meta_steps,
                        "exit_expected_legs": legs,
                        "exit_price_retries": down_steps,
                        "exit_existing_fill_detected": True,
                        "preflight_detail": guard_detail,
                    },
                    existing_rec,
                )
                _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing_rec, reason="strangle_exit_existing_fill_after_position_short")
                return True, {**detail, "exit_fill_confirmed": True}
            return False, guard_detail
        ok_o, res_o = _invoke_place_order(legs_payload, raw, dry_run=dry_run, order_purpose="exit")
        if ok_o:
            detail = {
                "step": "exit_strangle",
                "order": res_o,
                "resolved": meta_steps,
                "exit_expected_legs": legs,
                "exit_price_retries": down_steps,
                "exit_watchdog": watchdog_detail,
            }
            _append_exit_submitted_lifecycle(raw=raw, order_response=res_o, expected_legs=legs, reason="strangle_exit_submit")
            confirmed, confirmed_detail = _confirm_exit_order_filled(
                raw=raw,
                detail=detail,
                dry_run=dry_run,
                reason="strangle_exit_post_submit",
            )
            return confirmed, confirmed_detail
        last_o = res_o
        if dry_run:
            break
        if not _response_suggests_bad_bid_size(res_o):
            break
        if not any(max(0.0, r["q_snap"] if r["q_snap"] > 0 else r["q_api"]) > 0 for r in resolved_rows):
            break
        down_steps += 1
    return False, {
        "step": "options/order-strangle-exit",
        "response": last_o,
        "resolved": meta_steps,
        "exit_price_retries": down_steps,
    }


def _resolve_and_exit_double_strangle(
    ex: dict[str, Any],
    *,
    underlying: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    exp = _expiry_for_resolve(raw, cfg, underlying=underlying)
    contracts = max(1, int(ex.get("contracts") or 1))
    close_keys = ex.get("close_leg_keys")
    legs_map = ex.get("double_strangle_legs")
    leg_exit_px = ex.get("leg_exit_px")
    if not isinstance(close_keys, list):
        close_keys = []
    if not isinstance(legs_map, dict):
        legs_map = {}
    if not isinstance(leg_exit_px, dict):
        leg_exit_px = {}
    meta_steps: list[dict[str, Any]] = []
    resolved_rows: list[dict[str, Any]] = []
    if not close_keys:
        return False, {"step": "resolve-contract-double-strangle-exit", "error": "no legs selected to close", "ex": ex}
    for key in close_keys:
        leg_key = str(key or "")
        leg = legs_map.get(leg_key)
        if not isinstance(leg, dict):
            return False, {"step": "resolve-contract-double-strangle-exit", "error": "missing leg", "leg_key": leg_key}
        strike = float(leg.get("strike") or 0.0)
        right = str(leg.get("right") or "").strip().lower()
        resolve_body = {
            "symbol": underlying,
            "strike": strike,
            "right": right,
            "expiry_date": exp,
            "strike_window": float(raw.get("resolve_strike_window", resolve_defaults.get("strike_window", 5.0))),
            "standard_only": bool(raw.get("resolve_standard_only", resolve_defaults.get("standard_only", False))),
            "max_strike_diff": float(raw.get("resolve_max_strike_diff", resolve_defaults.get("max_strike_diff", 1.5))),
            "use_bid_for_sell_limit": True,
        }
        ok_r, res_r = _api_post_json("/strategy/qqq-0dte/resolve-contract", resolve_body, timeout=_API_TIMEOUT)
        if not ok_r or not bool(res_r.get("ok")):
            plegs: list[dict[str, Any]] = []
            tk = _option_price_tick()
            for row in resolved_rows:
                qr = max(0.0, row["q_api"] if row["q_api"] > 0 else row["q_snap"])
                lp = _quantize_limit_price_per_share(qr, side="sell") if qr > 0 else 0.0
                plegs.append(
                    {"symbol": row["op"], "side": "sell", "contracts": contracts, "price": max(tk, lp) if lp > 0 else 0.0}
                )
            return False, {
                "step": "resolve-contract-double-strangle-exit",
                "response": res_r,
                "partial_legs": plegs,
                "partial_resolved": meta_steps,
            }
        op = str(res_r.get("symbol") or "").strip().upper()
        if not op:
            return False, {"step": "resolve-contract-double-strangle-exit", "error": "missing symbol", "response": res_r}
        q_api = float(res_r.get("suggested_limit_price_per_share") or 0.0)
        q_snap = float(leg_exit_px.get(leg_key) or 0.0)
        resolved_rows.append({"op": op, "q_api": q_api, "q_snap": q_snap, "leg_key": leg_key})
        meta_steps.append({"symbol": op, "strike": strike, "right": right, "leg_key": leg_key, "resolve": res_r})

    tick = _option_price_tick()
    max_retry = _sell_exit_price_max_retries()
    down_steps = 0
    last_o: dict[str, Any] = {}
    while down_steps < max_retry:
        watchdog_detail: dict[str, Any] | None = None
        legs: list[dict[str, Any]] = []
        for row in resolved_rows:
            q_raw = max(0.0, row["q_api"] if row["q_api"] > 0 else row["q_snap"])
            if q_raw > 0:
                base = _quantize_limit_price_per_share(q_raw, side="sell")
                q_px = max(tick, base - tick * down_steps)
            else:
                q_px = 0.0
            legs.append({"symbol": row["op"], "side": "sell", "contracts": contracts, "price": q_px})
        active_guard = _active_exit_order_guard(raw, legs, dry_run=dry_run)
        if active_guard is not None:
            if active_guard.get("retry_allowed"):
                legs = [x for x in active_guard.get("retry_legs", legs) if isinstance(x, dict)]
                watchdog_detail = active_guard
            else:
                existing_rec = _existing_filled_exit_reconciliation(raw, legs, dry_run=dry_run, candidate_order_ids=active_guard.get("order_ids"))
                if existing_rec is not None:
                    detail = _with_exit_reconciliation(
                        {
                            "step": "exit_double_strangle",
                            "order": {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs}},
                            "resolved": meta_steps,
                            "exit_expected_legs": legs,
                            "exit_price_retries": down_steps,
                            "exit_existing_fill_detected": True,
                        },
                        existing_rec,
                    )
                    _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing_rec, reason="double_strangle_exit_existing_fill")
                    return True, {**detail, "exit_fill_confirmed": True}
                return False, {**active_guard, "resolved": meta_steps, "exit_expected_legs": legs}
        guard_ok, guard_detail = _preflight_sell_legs_against_broker_positions(legs, raw, dry_run=dry_run)
        if not guard_ok:
            existing_rec = _existing_filled_exit_reconciliation(raw, legs, dry_run=dry_run)
            if existing_rec is not None:
                detail = _with_exit_reconciliation(
                    {
                        "step": "exit_double_strangle",
                        "order": {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs}},
                        "resolved": meta_steps,
                        "exit_expected_legs": legs,
                        "exit_price_retries": down_steps,
                        "exit_existing_fill_detected": True,
                        "preflight_detail": guard_detail,
                    },
                    existing_rec,
                )
                _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing_rec, reason="double_strangle_exit_existing_fill_after_position_short")
                return True, {**detail, "exit_fill_confirmed": True}
            return False, guard_detail
        ok_o, res_o = _invoke_place_order({"legs": legs}, raw, dry_run=dry_run, order_purpose="exit")
        if ok_o:
            detail = {
                "step": "exit_double_strangle",
                "order": res_o,
                "resolved": meta_steps,
                "exit_expected_legs": legs,
                "exit_price_retries": down_steps,
                "exit_watchdog": watchdog_detail,
            }
            _append_exit_submitted_lifecycle(raw=raw, order_response=res_o, expected_legs=legs, reason="double_strangle_exit_submit")
            confirmed, confirmed_detail = _confirm_exit_order_filled(
                raw=raw,
                detail=detail,
                dry_run=dry_run,
                reason="double_strangle_exit_post_submit",
            )
            return confirmed, confirmed_detail
        last_o = res_o
        if dry_run:
            break
        if not _response_suggests_bad_bid_size(res_o):
            break
        if not any(max(0.0, row["q_snap"] if row["q_snap"] > 0 else row["q_api"]) > 0 for row in resolved_rows):
            break
        down_steps += 1
    return False, {
        "step": "options/order-double-strangle-exit",
        "response": last_o,
        "resolved": meta_steps,
        "exit_price_retries": down_steps,
    }


def _resolve_and_exit(
    *,
    strike: float,
    right: str,
    contracts: int,
    limit_px: float,
    underlying: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
) -> tuple[bool, dict[str, Any]]:
    exp = _expiry_for_resolve(raw, cfg, underlying=underlying)
    resolve_body = {
        "symbol": underlying,
        "strike": float(strike),
        "right": right,
        "expiry_date": exp,
        "strike_window": float(raw.get("resolve_strike_window", resolve_defaults.get("strike_window", 5.0))),
        "standard_only": bool(raw.get("resolve_standard_only", resolve_defaults.get("standard_only", False))),
        "max_strike_diff": float(raw.get("resolve_max_strike_diff", resolve_defaults.get("max_strike_diff", 1.5))),
        "use_bid_for_sell_limit": True,
    }
    ok_r, res_r = _api_post_json("/strategy/qqq-0dte/resolve-contract", resolve_body, timeout=_API_TIMEOUT)
    if not ok_r or not bool(res_r.get("ok")):
        return False, {"step": "resolve-contract-exit", "response": res_r}
    op = str(res_r.get("symbol") or "").strip().upper()
    if not op:
        return False, {"step": "resolve-contract-exit", "error": "missing symbol", "response": res_r}
    q_px = float(res_r.get("suggested_limit_price_per_share") or limit_px or 0.0)
    tick = _option_price_tick()
    max_retry = _sell_exit_price_max_retries()
    down_steps = 0
    last_o: dict[str, Any] = {}
    while down_steps < max_retry:
        watchdog_detail: dict[str, Any] | None = None
        if q_px > 0:
            base = _quantize_limit_price_per_share(q_px, side="sell")
            leg_px = max(tick, base - tick * down_steps)
        else:
            leg_px = max(0.0, q_px)
        legs = {
            "legs": [{"symbol": op, "side": "sell", "contracts": max(1, int(contracts)), "price": leg_px}],
        }
        active_guard = _active_exit_order_guard(raw, legs["legs"], dry_run=dry_run)
        if active_guard is not None:
            if active_guard.get("retry_allowed"):
                legs["legs"] = [x for x in active_guard.get("retry_legs", legs["legs"]) if isinstance(x, dict)]
                watchdog_detail = active_guard
            else:
                existing_rec = _existing_filled_exit_reconciliation(raw, legs["legs"], dry_run=dry_run, candidate_order_ids=active_guard.get("order_ids"))
                if existing_rec is not None:
                    detail = _with_exit_reconciliation(
                        {
                            "step": "exit",
                            "symbol": op,
                            "order": {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs["legs"]}},
                            "resolved": [{"symbol": op, "right": right}],
                            "exit_expected_legs": legs["legs"],
                            "exit_price_retries": down_steps,
                            "exit_existing_fill_detected": True,
                        },
                        existing_rec,
                    )
                    _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing_rec, reason="single_exit_existing_fill")
                    return True, {**detail, "exit_fill_confirmed": True}
                return False, {**active_guard, "symbol": op, "resolved": [{"symbol": op, "right": right}], "exit_expected_legs": legs["legs"]}
        guard_ok, guard_detail = _preflight_sell_legs_against_broker_positions(legs["legs"], raw, dry_run=dry_run)
        if not guard_ok:
            existing_rec = _existing_filled_exit_reconciliation(raw, legs["legs"], dry_run=dry_run)
            if existing_rec is not None:
                detail = _with_exit_reconciliation(
                    {
                        "step": "exit",
                        "symbol": op,
                        "order": {"mode": "multi_leg", "result": {"ok": True, "legs_submitted": legs["legs"]}},
                        "resolved": [{"symbol": op, "right": right}],
                        "exit_expected_legs": legs["legs"],
                        "exit_price_retries": down_steps,
                        "exit_existing_fill_detected": True,
                        "preflight_detail": guard_detail,
                    },
                    existing_rec,
                )
                _append_exit_order_lifecycle_from_reconciliation(raw=raw, reconciliation=existing_rec, reason="single_exit_existing_fill_after_position_short")
                return True, {**detail, "exit_fill_confirmed": True}
            return False, guard_detail
        ok_o, res_o = _invoke_place_order(legs, raw, dry_run=dry_run, order_purpose="exit")
        if ok_o:
            detail = {
                "step": "exit",
                "symbol": op,
                "order": res_o,
                "resolved": [{"symbol": op, "right": right}],
                "exit_expected_legs": legs["legs"],
                "exit_price_retries": down_steps,
                "exit_watchdog": watchdog_detail,
            }
            _append_exit_submitted_lifecycle(raw=raw, order_response=res_o, expected_legs=legs["legs"], reason="single_exit_submit")
            confirmed, confirmed_detail = _confirm_exit_order_filled(
                raw=raw,
                detail=detail,
                dry_run=dry_run,
                reason="single_exit_post_submit",
            )
            return confirmed, confirmed_detail
        last_o = res_o
        if dry_run:
            break
        if not _response_suggests_bad_bid_size(res_o):
            break
        if q_px <= 0:
            break
        down_steps += 1
    return False, {"step": "options/order-exit", "response": last_o, "exit_price_retries": down_steps}


def _place_symbol_sell_order(
    *,
    symbol: str,
    contracts: int,
    raw: dict[str, Any],
    dry_run: bool,
) -> tuple[bool, dict[str, Any]]:
    sym = str(symbol or "").strip().upper()
    qty = max(1, int(contracts or 1))
    bid, last = _fetch_realtime_bid_last(sym, raw)
    px = float((bid if bid is not None else last) or 0.0)
    tick = _option_price_tick()
    max_retry = _sell_exit_price_max_retries()
    down_steps = 0
    last_o: dict[str, Any] = {}
    while down_steps < max_retry:
        if px > 0:
            base = _quantize_limit_price_per_share(px, side="sell")
            leg_px = max(tick, base - tick * down_steps)
        else:
            leg_px = 0.0
        legs = [{"symbol": sym, "side": "sell", "contracts": qty, "price": leg_px}]
        guard_ok, guard_detail = _preflight_sell_legs_against_broker_positions(legs, raw, dry_run=dry_run)
        if not guard_ok:
            return False, {
                "step": "force_close_unrecovered_symbol_blocked",
                "symbol": sym,
                "guard": guard_detail,
                "bid": bid,
                "last": last,
            }
        ok, resp = _invoke_place_order(
            {"legs": legs},
            raw,
            dry_run=dry_run,
            order_purpose="exit",
        )
        if ok:
            return True, {
                "step": "force_close_unrecovered_symbol",
                "symbol": sym,
                "order": resp,
                "bid": bid,
                "last": last,
                "exit_price_retries": down_steps,
            }
        last_o = resp
        if dry_run or not _response_suggests_bad_bid_size(resp) or px <= 0:
            break
        down_steps += 1
    return False, {
        "step": "force_close_unrecovered_symbol_failed",
        "symbol": sym,
        "response": last_o,
        "bid": bid,
        "last": last,
        "exit_price_retries": down_steps,
    }


_FORCE_CLOSE_SCAN_CACHE: dict[tuple[str, ...], tuple[float, dict[str, Any] | None]] = {}


def _force_close_unrecovered_worker_positions(
    *,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    symbol: str,
    dry_run: bool,
    open_live: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    _, fc_s = _strategy_timing_hhmm_from_cfg(cfg)
    if not is_at_or_after_et_hhmm(to_ny(datetime.now(timezone.utc), cfg.assume_bars_timezone), fc_s):
        return None
    scan_key = (_effective_owner_id(raw), _effective_broker_provider(raw), _effective_account_id(raw),
                str(symbol), str(dry_run), str(datetime.now(timezone.utc).date()))
    recent = _FORCE_CLOSE_SCAN_CACHE.get(scan_key)
    if recent and time.monotonic() < recent[0] and not open_live:
        return recent[1]
    cancel_scan = _intraday_cancel_active_option_orders(
        raw,
        reason="force_close_time_reached",
        dry_run=dry_run,
    )
    if cancel_scan and cancel_scan.get("available") is False:
        failure = {"action": "force_close_unrecovered_scan_failed", "ok": False,
                   "detail": {"error": "active_orders_api_unconfirmed"}, "active_order_cancel_scan": cancel_scan}
        _FORCE_CLOSE_SCAN_CACHE[scan_key] = (time.monotonic() + 10.0, failure)
        return failure
    live, err = _detect_unrecovered_worker_positions(raw=raw, cfg=cfg, symbol=symbol)
    if err is not None:
        return {"action": "force_close_unrecovered_scan_failed", "ok": False, "detail": err, "active_order_cancel_scan": cancel_scan}
    targets = list(live or [])
    if not targets:
        if cancel_scan and int(cancel_scan.get("active_orders") or 0) > 0:
            return {
                "action": "force_close_active_orders_cancelled",
                "ok": all(bool(x.get("ok")) for x in (cancel_scan.get("cancels") or [])) if not dry_run else True,
                "force_close_et": fc_s,
                "active_order_cancel_scan": cancel_scan,
            }
        _FORCE_CLOSE_SCAN_CACHE[scan_key] = (time.monotonic() + 60.0, None)
        return None
    now_ny = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
    expired_targets: list[dict[str, Any]] = []
    tradable_targets: list[dict[str, Any]] = []
    for row in targets:
        exp_raw = str(row.get("expiry_date") or "").strip()
        expired = False
        try:
            exp_d = date.fromisoformat(exp_raw)
            expired = now_ny >= option_expiry_datetime(exp_d, cfg)
        except Exception:
            expired = False
        if expired:
            expired_targets.append(row)
        else:
            tradable_targets.append(row)
    if expired_targets and not tradable_targets:
        return {
            "action": "force_close_unrecovered_positions_expired",
            "ok": False,
            "force_close_et": fc_s,
            "targets": expired_targets,
            "reason": "option_expired_not_tradable",
            "active_order_cancel_scan": cancel_scan,
        }
    targets = tradable_targets
    results: list[dict[str, Any]] = []
    all_ok = True
    for row in targets:
        sym = str(row.get("symbol") or "").strip().upper()
        qty = max(1, int(row.get("quantity") or 1))
        ok, detail = _place_symbol_sell_order(symbol=sym, contracts=qty, raw=raw, dry_run=dry_run)
        all_ok = all_ok and bool(ok)
        if ok:
            _append_execution_ledger_from_detail(
                detail if isinstance(detail, dict) else {},
                metadata={"close_reason": "time_exit:force_close_unrecovered_positions", "exit_reason": "time_exit"},
            )
        results.append({"ok": ok, "position": row, "detail": detail})
    return {
        "action": "force_close_unrecovered_positions",
        "ok": bool(all_ok),
        "force_close_et": fc_s,
        "targets": targets,
        "results": results,
        "active_order_cancel_scan": cancel_scan,
    }


def _should_stop() -> bool:
    if _stop.is_set():
        return True
    try:
        return os.path.exists(STOP_FILE)
    except Exception:
        return False


def _is_morning_strangle_reason(value: Any) -> bool:
    return str(value or "").strip().lower() in {"morning_strangle", "morning_strangle_pro"}


def _is_morning_strangle_intents(intents: list[TradeIntent]) -> bool:
    return (
        len(intents) >= 2
        and _is_morning_strangle_reason(getattr(intents[0], "reason", ""))
        and _is_morning_strangle_reason(getattr(intents[1], "reason", ""))
    )


def _extract_open_live_from_entry(detail: dict[str, Any], intents: list[TradeIntent]) -> dict[str, Any] | None:
    if not isinstance(detail, dict):
        return None
    if (
        len(intents) >= 4
        and all(getattr(x, "reason", "") == "morning_double_strangle" for x in intents[:4])
    ):
        resolved = detail.get("resolved")
        if isinstance(resolved, list):
            leg_symbols: dict[str, str] = {}
            for x in resolved:
                if not isinstance(x, dict):
                    continue
                key = str(x.get("leg_key") or "").strip()
                op = str(x.get("symbol") or "").strip().upper()
                if key in DOUBLE_STRANGLE_LEG_KEYS and op:
                    leg_symbols[key] = op
            if all(leg_symbols.get(key) for key in DOUBLE_STRANGLE_LEG_KEYS):
                return {"mode": "double_strangle", "leg_symbols": leg_symbols}
        return None
    if _is_morning_strangle_intents(intents):
        resolved = detail.get("resolved")
        if isinstance(resolved, list):
            call_symbol = None
            put_symbol = None
            for x in resolved:
                if not isinstance(x, dict):
                    continue
                right = str(x.get("right") or "").lower()
                op = str(x.get("symbol") or "").strip().upper()
                if right == "call" and op:
                    call_symbol = op
                elif right == "put" and op:
                    put_symbol = op
            if call_symbol and put_symbol:
                return {"mode": "strangle", "call_symbol": call_symbol, "put_symbol": put_symbol}
        return None
    op = str(detail.get("symbol") or "").strip().upper()
    if not op:
        return None
    return {"mode": "single", "symbol": op}


def _open_live_after_strangle_partial(
    session: Qqq0dteLiveSession,
    prev_open: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """宽跨单腿平掉后：仍用原 OPRA 订阅剩余腿，已平腿 symbol 置空。"""
    pos = session.open_position()
    if pos is None:
        return None
    if str(getattr(pos, "side", "") or "") != "strangle":
        return None
    pc = str((prev_open or {}).get("call_symbol") or "").strip().upper()
    pp = str((prev_open or {}).get("put_symbol") or "").strip().upper()
    cs = pc if getattr(pos, "strangle_call_active", True) else ""
    ps = pp if getattr(pos, "strangle_put_active", True) else ""
    if not cs and not ps:
        return None
    return {
        "mode": "strangle",
        "call_symbol": cs,
        "put_symbol": ps,
        **{
            key: prev_open[key]
            for key in ("opportunity_id", "market_slot_id", "opportunity_slot_id", "market_snapshot_id")
            if isinstance(prev_open, dict) and prev_open.get(key) not in (None, "")
        },
    }


def _open_live_after_double_strangle_partial(
    session: Qqq0dteLiveSession,
    prev_open: dict[str, Any] | None,
) -> dict[str, Any] | None:
    pos = session.open_position()
    if pos is None or str(getattr(pos, "side", "") or "") != "double_strangle":
        return None
    prev_symbols = (prev_open or {}).get("leg_symbols")
    if not isinstance(prev_symbols, dict):
        return None
    legs = getattr(pos, "double_strangle_legs", None)
    if not isinstance(legs, dict):
        return None
    out_symbols: dict[str, str] = {}
    for key in DOUBLE_STRANGLE_LEG_KEYS:
        leg = legs.get(key)
        if isinstance(leg, dict) and bool(leg.get("active", True)):
            sym = str(prev_symbols.get(key) or "").strip().upper()
            if sym:
                out_symbols[key] = sym
    if not out_symbols:
        return None
    return {
        "mode": "double_strangle",
        "leg_symbols": out_symbols,
        **{
            key: prev_open[key]
            for key in ("opportunity_id", "market_slot_id", "opportunity_slot_id", "market_snapshot_id")
            if isinstance(prev_open, dict) and prev_open.get(key) not in (None, "")
        },
    }


def _entry_fill_prices_from_detail(detail: dict[str, Any]) -> dict[str, float]:
    """
    从下单回包中提取本次开仓真实成交价（每股）。
    返回：
      - strangle: {"call": x, "put": y}
      - single: {"single": x}
    """
    out: dict[str, float] = {}
    if not isinstance(detail, dict):
        return out
    order = detail.get("order")
    if not isinstance(order, dict):
        return out
    mode = str(order.get("mode") or "").strip().lower()
    reconciled = order.get("reconciled_ledger_rows")
    if isinstance(reconciled, list) and reconciled:
        resolved_by_symbol: dict[str, dict[str, str]] = {}
        resolved = detail.get("resolved")
        if isinstance(resolved, list):
            for row in resolved:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "").strip().upper()
                if sym:
                    resolved_by_symbol[sym] = {
                        "right": str(row.get("right") or "").strip().lower(),
                        "leg_key": str(row.get("leg_key") or "").strip(),
                    }
        for row in reconciled:
            if not isinstance(row, dict) or _normalize_order_side_text(row.get("side")) != "buy":
                continue
            px = _to_float_or_none(row.get("price"))
            if px is None or px <= 0:
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            meta = resolved_by_symbol.get(sym, {})
            leg_key = str(meta.get("leg_key") or "").strip()
            right = str(meta.get("right") or "").strip()
            if leg_key:
                out[leg_key] = float(px)
            elif right in {"call", "put"}:
                out[right] = float(px)
            elif mode == "single_leg":
                out["single"] = float(px)
        if out:
            return out
    # 单腿：submit_option_order_with_risk 返回 { mode, order: {order_id, symbol, side, price, ...}, risk }
    # 与 multi_leg 的 { mode, result: { legs_submitted, ... } } 不同；此前未解析会导致 entry_px 仍为合成价，
    # 实时止盈 evaluate_exit 误判为「刚买就达到 take_profit」。
    if mode == "single_leg":
        inner = order.get("order")
        if isinstance(inner, dict):
            side = str(inner.get("side") or "").strip().lower()
            # 开仓单腿恒为 buy；兼容大小写或网关偶发省略 side 字段。
            px_raw = inner.get("price")
            px_f: float | None = None
            if isinstance(px_raw, (int, float)) and float(px_raw) > 0:
                px_f = float(px_raw)
            elif isinstance(px_raw, str) and px_raw.strip():
                try:
                    v = float(px_raw.strip())
                    if v > 0:
                        px_f = v
                except ValueError:
                    px_f = None
            if px_f is not None and side in ("buy", ""):
                out["single"] = px_f
        return out

    result = order.get("result")
    if not isinstance(result, dict):
        return out
    legs = result.get("legs_submitted")
    if not isinstance(legs, list) or not legs:
        return out

    sym_right: dict[str, str] = {}
    sym_key: dict[str, str] = {}
    resolved = detail.get("resolved")
    if isinstance(resolved, list):
        for row in resolved:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            right = str(row.get("right") or "").strip().lower()
            if sym and right in {"call", "put"}:
                sym_right[sym] = right
            leg_key = str(row.get("leg_key") or "").strip()
            if sym and leg_key:
                sym_key[sym] = leg_key

    for leg in legs:
        if not isinstance(leg, dict):
            continue
        side = str(leg.get("side") or "").strip().lower()
        if side != "buy":
            continue
        px = leg.get("price")
        if not isinstance(px, (int, float)):
            continue
        sym = str(leg.get("symbol") or "").strip().upper()
        leg_key = sym_key.get(sym)
        if leg_key:
            out[leg_key] = float(px)
            continue
        right = sym_right.get(sym)
        if right == "call":
            out["call"] = float(px)
        elif right == "put":
            out["put"] = float(px)
        elif "single" not in out:
            out["single"] = float(px)
    return out


def _strangle_exit_fill_prices_from_detail(detail: dict[str, Any]) -> dict[str, float]:
    """Extract per-share sell prices from a strangle exit order response."""
    out: dict[str, float] = {}
    if not isinstance(detail, dict):
        return out
    order = detail.get("order")
    if not isinstance(order, dict):
        return out

    sym_right: dict[str, str] = {}
    sym_key: dict[str, str] = {}
    resolved = detail.get("resolved")
    if isinstance(resolved, list):
        for row in resolved:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            right = str(row.get("right") or "").strip().lower()
            if sym and right in {"call", "put"}:
                sym_right[sym] = right
            leg_key = str(row.get("leg_key") or "").strip()
            if sym and leg_key:
                sym_key[sym] = leg_key

    mode = str(order.get("mode") or "").strip().lower()
    if mode == "single_leg":
        inner = order.get("order")
        if isinstance(inner, dict):
            side = str(inner.get("side") or "").strip().lower()
            px = inner.get("price")
            sym = str(inner.get("symbol") or "").strip().upper()
            leg_key = sym_key.get(sym)
            right = sym_right.get(sym)
            if side == "sell" and leg_key and isinstance(px, (int, float)) and float(px) > 0:
                out[leg_key] = float(px)
                return out
            if side == "sell" and right in {"call", "put"} and isinstance(px, (int, float)) and float(px) > 0:
                out[right] = float(px)
        return out

    result = order.get("result")
    if not isinstance(result, dict):
        return out
    legs = result.get("legs_submitted")
    if not isinstance(legs, list):
        return out
    for leg in legs:
        if not isinstance(leg, dict):
            continue
        side = str(leg.get("side") or "").strip().lower()
        if side != "sell":
            continue
        px = leg.get("price")
        if not isinstance(px, (int, float)) or float(px) <= 0:
            continue
        sym = str(leg.get("symbol") or "").strip().upper()
        leg_key = sym_key.get(sym)
        if leg_key:
            out[leg_key] = float(px)
            continue
        right = sym_right.get(sym)
        if right in {"call", "put"}:
            out[right] = float(px)
    return out


def _is_force_close_reason(reason: Any) -> bool:
    return "force_close_et" in str(reason or "").lower()


def _patch_session_entry_px_from_order(
    session: Qqq0dteLiveSession,
    *,
    detail: dict[str, Any],
    intents: list[TradeIntent],
) -> None:
    """
    开仓成功后，用真实成交价回填 session 内持仓成本，避免用合成价导致实时止盈误触发。
    """
    pos = session.open_position()
    if pos is None:
        return
    fills = _entry_fill_prices_from_detail(detail)
    if (
        len(intents) >= 4
        and all(getattr(x, "reason", "") == "morning_double_strangle" for x in intents[:4])
        and str(getattr(pos, "side", "") or "") == "double_strangle"
    ):
        legs = getattr(pos, "double_strangle_legs", None)
        if not isinstance(legs, dict):
            return
        changed = False
        for key in DOUBLE_STRANGLE_LEG_KEYS:
            px = fills.get(key)
            leg = legs.get(key)
            if isinstance(px, float) and px > 0 and isinstance(leg, dict):
                leg["entry_px"] = float(px)
                changed = True
        if changed:
            try:
                pos.entry_px = float(sum(float(v.get("entry_px") or 0.0) for v in legs.values() if isinstance(v, dict)))
                pos.call_entry_px = float(
                    sum(float(v.get("entry_px") or 0.0) for v in legs.values() if isinstance(v, dict) and str(v.get("right") or "") == "call")
                )
                pos.put_entry_px = float(
                    sum(float(v.get("entry_px") or 0.0) for v in legs.values() if isinstance(v, dict) and str(v.get("right") or "") == "put")
                )
                pos.strangle_original_entry_px = float(pos.entry_px)
                pos.strangle_realized_exit_px = 0.0
            except Exception:
                pass
        return
    if _is_morning_strangle_intents(intents):
        c = fills.get("call")
        p = fills.get("put")
        if isinstance(c, float) and c > 0 and isinstance(p, float) and p > 0:
            try:
                pos.call_entry_px = float(c)
                pos.put_entry_px = float(p)
                pos.entry_px = float(c + p)
                pos.strangle_original_entry_px = float(c + p)
                pos.strangle_realized_exit_px = 0.0
            except Exception:
                pass
        return

    s = fills.get("single")
    if isinstance(s, float) and s > 0:
        try:
            pos.entry_px = float(s)
        except Exception:
            pass


def _append_realtime_exit_decision_tail(
    *,
    symbol: str,
    session_date: str,
    bar_dt: datetime,
    cfg: Qqq0dteConfig,
    rt_action: dict[str, Any],
) -> None:
    reason = str(rt_action.get("reason") or "")
    _append_decision_tail(
        symbol=symbol,
        session_date=session_date,
        bar_dt=bar_dt,
        cfg=cfg,
        logs=[
            {
                "message": "exit_realtime",
                "as_of": "",
                "extra": {"reason": reason},
            }
        ],
        action=rt_action,
    )


def _realtime_force_close_detail(pos: OpenPosition, cfg: Qqq0dteConfig, now: datetime) -> str | None:
    """Return a clock-based exit reason without relying on a live option quote."""
    side = str(getattr(pos, "side", "") or "").strip().lower()
    variant = _normal_strategy_variant(
        getattr(pos, "entry_strategy_variant", "") or getattr(cfg, "strategy_variant", "morning_strangle")
    )
    if side in {"strangle", "double_strangle"}:
        field, label, default = "strangle_force_close_hhmm_et", "strangle", "12:00"
    elif variant in {"reaction_zone", "reaction_zone_pro"}:
        field, label, default = "reaction_zone_force_close_hhmm_et", "reaction_zone", "15:45"
    elif variant == "gamma_scalping":
        field, label, default = "gamma_force_close_hhmm_et", "gamma", "14:00"
    elif variant == "gamma_pro":
        field, label, default = "gamma_pro_force_close_hhmm_et", "gamma_pro", "15:45"
    elif variant == "opening_orb_retest_pro":
        field, label, default = "orb_retest_force_close_hhmm_et", "opening_orb_retest_pro", "15:45"
    else:
        field, label, default = "strangle_force_close_hhmm_et", "directional", "12:00"
    force_close = str(getattr(cfg, field, default) or default)
    if is_at_or_after_et_hhmm(to_ny(now, cfg.assume_bars_timezone), force_close):
        return f"{label}_force_close_et={force_close}"
    return None


def _realtime_exit_check(
    *,
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    symbol: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
) -> tuple[bool, dict[str, Any], dict[str, Any] | None]:
    """
    持仓期间按实时期权价轮询，触发平仓。
    返回 (triggered, action_detail, new_open_live)。
    """
    pos = session.open_position()
    if pos is None or not isinstance(open_live, dict):
        return False, {}, open_live
    now = datetime.now(timezone.utc)
    side = str(getattr(pos, "side", "") or "")
    force_close_detail = _realtime_force_close_detail(pos, cfg, now)
    lifecycle_metadata = _position_opportunity_metadata(open_live)

    if side == "strangle":
        cs = str(open_live.get("call_symbol") or "").strip().upper()
        ps = str(open_live.get("put_symbol") or "").strip().upper()
        call_on = bool(getattr(pos, "strangle_call_active", True))
        put_on = bool(getattr(pos, "strangle_put_active", True))
        if call_on and not cs:
            return False, {"reason": "missing_open_live_symbols", "leg": "call"}, open_live
        if put_on and not ps:
            return False, {"reason": "missing_open_live_symbols", "leg": "put"}, open_live
        call_b, call_l = (None, None)
        put_b, put_l = (None, None)
        if call_on and cs:
            call_b, call_l = _fetch_realtime_bid_last(cs, raw)
        if put_on and ps:
            put_b, put_l = _fetch_realtime_bid_last(ps, raw)
        cb_tp, cb_sl = _strangle_leg_tp_sl(call_b, call_l)
        pb_tp, pb_sl = _strangle_leg_tp_sl(put_b, put_l)
        if call_on and cb_tp is None and force_close_detail is None:
            return False, {"reason": "quote_unavailable", "call_symbol": cs, "put_symbol": ps}, open_live
        if put_on and pb_tp is None and force_close_detail is None:
            return False, {"reason": "quote_unavailable", "call_symbol": cs, "put_symbol": ps}, open_live
        cb_tp_f = float(cb_tp or 0.0)
        pb_tp_f = float(pb_tp or 0.0)
        cb_sl_f = float(cb_sl or 0.0)
        pb_sl_f = float(pb_sl or 0.0)
        if force_close_detail is not None:
            ex_reason, ex_detail, leg_close = "time_exit", force_close_detail, "none"
        else:
            ex_reason, ex_detail, leg_close = evaluate_strangle_exit(
                pos, cb_tp_f, pb_tp_f, cb_sl_f, pb_sl_f, now, cfg, cfg.assume_bars_timezone
            )
        if ex_reason == "hold":
            return False, {"reason": "hold", "detail": ex_detail}, open_live
        if leg_close == "none":
            close_call = call_on
            close_put = put_on
        elif leg_close == "call":
            close_call, close_put = True, False
        else:
            close_call, close_put = False, True
        call_lim = float((call_b if call_b is not None else call_l) or 0.0)
        put_lim = float((put_b if put_b is not None else put_l) or 0.0)
        ex = {
            "side": "strangle",
            "call_strike": float(getattr(pos, "call_strike", 0.0) or 0.0),
            "put_strike": float(getattr(pos, "put_strike", 0.0) or 0.0),
            "contracts": int(getattr(pos, "contracts", 1) or 1),
            "call_exit_px": call_lim if close_call else 0.0,
            "put_exit_px": put_lim if close_put else 0.0,
            "close_call": close_call,
            "close_put": close_put,
            "strangle_partial_leg": leg_close,
        }
        _, ok, detail = _resolve_exit_for_snapshot(
            ex,
            underlying=symbol,
            raw=raw,
            cfg=cfg,
            dry_run=dry_run,
            resolve_defaults=resolve_defaults,
            execution_metadata=lifecycle_metadata,
        )
        if ok:
            exit_reason = f"{ex_reason}:{ex_detail}"
            entry_variant = str(ex.get("entry_strategy_variant") or getattr(pos, "entry_strategy_variant", "") or "").strip()
            _append_execution_ledger_from_detail(
                detail if isinstance(detail, dict) else {},
                metadata={
                    "close_reason": exit_reason,
                    "exit_reason": exit_reason,
                    "strategy_variant": entry_variant,
                    "entry_strategy_variant": entry_variant,
                    **lifecycle_metadata,
                },
            )
            prev_ol = open_live
            if leg_close == "none":
                session.clear_open_position()
                return True, {"action": "exit_realtime", "ok": True, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, None
            exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
            if leg_close == "call":
                session.apply_strangle_leg_closed("call", float(exit_fills.get("call") or 0.0))
            else:
                session.apply_strangle_leg_closed("put", float(exit_fills.get("put") or 0.0))
            new_ol = _open_live_after_strangle_partial(session, prev_ol)
            return True, {"action": "exit_realtime", "ok": True, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, new_ol
        if isinstance(detail, dict) and str(detail.get("error") or "") == "manual_close_detected_or_position_insufficient":
            new_ol = _sync_session_after_manual_close(session, open_live, raw)
            confirmed = not (isinstance(new_ol, dict) and bool(new_ol.get("_broker_missing_unconfirmed")))
            return True, {
                "action": "manual_close_detected" if confirmed else "exit_deferred_position_sync",
                "ok": False,
                "reason": f"{ex_reason}:{ex_detail}",
                "detail": detail,
            }, new_ol
        return True, {"action": _unconfirmed_exit_action_name(detail if isinstance(detail, dict) else {}), "ok": False, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, open_live

    if side == "double_strangle":
        leg_symbols = open_live.get("leg_symbols")
        legs_map = getattr(pos, "double_strangle_legs", None)
        if not isinstance(leg_symbols, dict) or not isinstance(legs_map, dict):
            return False, {"reason": "missing_open_live_symbols", "side": side}, open_live
        leg_tp: dict[str, float] = {}
        leg_sl: dict[str, float] = {}
        quotes: dict[str, dict[str, Any]] = {}
        for key in DOUBLE_STRANGLE_LEG_KEYS:
            leg = legs_map.get(key)
            if not isinstance(leg, dict) or not bool(leg.get("active", True)):
                continue
            sym = str(leg_symbols.get(key) or "").strip().upper()
            if not sym:
                return False, {"reason": "missing_open_live_symbols", "leg": key}, open_live
            bid, last = _fetch_realtime_bid_last(sym, raw)
            mark_tp, mark_sl = _strangle_leg_tp_sl(bid, last)
            if mark_tp is None and force_close_detail is None:
                return False, {"reason": "quote_unavailable", "leg": key, "symbol": sym}, open_live
            leg_tp[key] = float(mark_tp or 0.0)
            leg_sl[key] = float(mark_sl or 0.0)
            quotes[key] = {"symbol": sym, "bid": bid, "last": last}
        if force_close_detail is not None:
            ex_reason, ex_detail, leg_close = "time_exit", force_close_detail, "none"
        else:
            ex_reason, ex_detail, leg_close = evaluate_double_strangle_exit(
                pos, leg_tp, leg_sl, now, cfg, cfg.assume_bars_timezone
            )
        if ex_reason == "hold":
            return False, {"reason": "hold", "detail": ex_detail, "quotes": quotes}, open_live
        active_keys = [
            key
            for key in DOUBLE_STRANGLE_LEG_KEYS
            if isinstance(legs_map.get(key), dict) and bool(legs_map[key].get("active", True))
        ]
        close_keys = active_keys if leg_close == "none" else [leg_close]
        leg_exit_px = {key: float(leg_tp.get(key) or 0.0) for key in close_keys}
        ex = {
            "side": "double_strangle",
            "contracts": int(getattr(pos, "contracts", 1) or 1),
            "double_strangle_legs": legs_map,
            "close_leg_keys": close_keys,
            "leg_exit_px": leg_exit_px,
            "strangle_partial_leg": leg_close,
        }
        _, ok, detail = _resolve_exit_for_snapshot(
            ex,
            underlying=symbol,
            raw=raw,
            cfg=cfg,
            dry_run=dry_run,
            resolve_defaults=resolve_defaults,
            execution_metadata=lifecycle_metadata,
        )
        if ok:
            exit_reason = f"{ex_reason}:{ex_detail}"
            entry_variant = str(ex.get("entry_strategy_variant") or getattr(pos, "entry_strategy_variant", "") or "").strip()
            _append_execution_ledger_from_detail(
                detail if isinstance(detail, dict) else {},
                metadata={
                    "close_reason": exit_reason,
                    "exit_reason": exit_reason,
                    "strategy_variant": entry_variant,
                    "entry_strategy_variant": entry_variant,
                    **lifecycle_metadata,
                },
            )
            prev_ol = open_live
            if leg_close == "none":
                session.clear_open_position()
                return True, {"action": "exit_realtime", "ok": True, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, None
            exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
            session.apply_double_strangle_leg_closed(str(leg_close), float(exit_fills.get(str(leg_close)) or 0.0))
            new_ol = _open_live_after_double_strangle_partial(session, prev_ol)
            return True, {"action": "exit_realtime", "ok": True, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, new_ol
        if isinstance(detail, dict) and str(detail.get("error") or "") == "manual_close_detected_or_position_insufficient":
            new_ol = _sync_session_after_manual_close(session, open_live, raw)
            confirmed = not (isinstance(new_ol, dict) and bool(new_ol.get("_broker_missing_unconfirmed")))
            return True, {
                "action": "manual_close_detected" if confirmed else "exit_deferred_position_sync",
                "ok": False,
                "reason": f"{ex_reason}:{ex_detail}",
                "detail": detail,
            }, new_ol
        return True, {"action": _unconfirmed_exit_action_name(detail if isinstance(detail, dict) else {}), "ok": False, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, open_live

    sym = str(open_live.get("symbol") or "").strip().upper()
    if not sym:
        return False, {"reason": "missing_open_live_symbol"}, open_live
    q_bid, q_last = _fetch_realtime_bid_last(sym, raw)
    mark_tp, mark_sl = _strangle_leg_tp_sl(q_bid, q_last)
    if mark_tp is None and force_close_detail is None:
        return False, {"reason": "quote_unavailable", "symbol": sym}, open_live
    if side not in ("long_call", "long_put"):
        return False, {"reason": "unsupported_side", "side": side}, open_live

    if force_close_detail is not None:
        ex_reason, ex_detail = "time_exit", force_close_detail
    else:
        variant = _normal_strategy_variant(
            getattr(pos, "entry_strategy_variant", "") or getattr(cfg, "strategy_variant", "reaction_zone")
        )
        if variant == "multi_strategy":
            variant = _restore_entry_variant_for_mode(cfg, "single") or "reaction_zone"
        mark_sl_arg = (None if mark_sl is None else float(mark_sl))
        if variant in {"reaction_zone", "reaction_zone_pro"}:
            ex_reason, ex_detail = evaluate_exit(
                pos, float(mark_tp), now, cfg, cfg.assume_bars_timezone, mark_sl=mark_sl_arg
            )
        elif variant == "gamma_scalping":
            ex_reason, ex_detail = evaluate_gamma_exit(
                pos, float(mark_tp), now, cfg, cfg.assume_bars_timezone, mark_sl=mark_sl_arg
            )
        elif str(variant).strip().lower() == "gamma_pro":
            ex_reason, ex_detail = evaluate_gamma_pro_exit(
                pos, float(mark_tp), now, cfg, cfg.assume_bars_timezone, mark_sl=mark_sl_arg
            )
        elif str(variant).strip().lower() == "opening_orb_retest_pro":
            ex_reason, ex_detail = evaluate_orb_retest_exit(
                pos, float(mark_tp), now, cfg, cfg.assume_bars_timezone, mark_sl=mark_sl_arg
            )
        else:
            ex_reason, ex_detail = evaluate_morning_directional_exit(
                pos, float(mark_tp), now, cfg, cfg.assume_bars_timezone, mark_sl=mark_sl_arg
            )
    if ex_reason == "hold":
        return False, {"reason": "hold", "detail": ex_detail}, open_live
    right = "call" if side == "long_call" else "put"
    sell_lim = float((q_bid if q_bid is not None else q_last) or mark_tp or 0.0)
    _, ok, detail = _resolve_exit_for_snapshot(
        {
            "side": side,
            "strike": float(getattr(pos, "strike", 0.0) or 0.0),
            "contracts": int(getattr(pos, "contracts", 1) or 1),
            "exit_px": sell_lim,
        },
        underlying=symbol,
        raw=raw,
        cfg=cfg,
        dry_run=dry_run,
        resolve_defaults=resolve_defaults,
        execution_metadata=lifecycle_metadata,
    )
    if ok:
        exit_reason = f"{ex_reason}:{ex_detail}"
        entry_variant = str(getattr(pos, "entry_strategy_variant", "") or "").strip()
        _append_execution_ledger_from_detail(
            detail if isinstance(detail, dict) else {},
            metadata={
                "close_reason": exit_reason,
                "exit_reason": exit_reason,
                "strategy_variant": entry_variant,
                "entry_strategy_variant": entry_variant,
                **lifecycle_metadata,
            },
        )
        session.clear_open_position()
        return True, {"action": "exit_realtime", "ok": True, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, None
    if isinstance(detail, dict) and str(detail.get("error") or "") == "manual_close_detected_or_position_insufficient":
        new_ol = _sync_session_after_manual_close(session, open_live, raw)
        confirmed = not (isinstance(new_ol, dict) and bool(new_ol.get("_broker_missing_unconfirmed")))
        return True, {
            "action": "manual_close_detected" if confirmed else "exit_deferred_position_sync",
            "ok": False,
            "reason": f"{ex_reason}:{ex_detail}",
            "detail": detail,
        }, new_ol
    return True, {"action": _unconfirmed_exit_action_name(detail if isinstance(detail, dict) else {}), "ok": False, "reason": f"{ex_reason}:{ex_detail}", "detail": detail, "parent_opportunity_id": lifecycle_metadata.get("opportunity_id")}, open_live


def _quote_exit_poll_enabled(raw: dict[str, Any] | None) -> bool:
    default = _env_bool("QQQ_0DTE_QUOTE_EXIT_POLL_ENABLED", True)
    return _config_bool_any(raw, ("quote_exit_poll_enabled", "realtime_exit_poll_enabled"), default)


def _quote_exit_poll_interval_seconds(raw: dict[str, Any] | None, poll_seconds: float) -> float:
    default_interval = _env_float("QQQ_0DTE_QUOTE_EXIT_POLL_SECONDS", 1.0)
    configured = _config_float_any(
        raw,
        ("quote_exit_poll_seconds", "realtime_exit_poll_seconds"),
        default_interval,
        min_value=0.25,
    )
    return min(max(0.25, float(configured)), max(0.25, float(poll_seconds)))


def _realtime_exit_action_completed(action: dict[str, Any] | None) -> bool:
    if not isinstance(action, dict):
        return False
    name = str(action.get("action") or "").strip()
    if name == "exit_realtime" and bool(action.get("ok")):
        return True
    if name == "manual_close_detected":
        return True
    return False


def _run_realtime_exit_probe_for_state(
    *,
    state: dict[str, Any],
    raw: dict[str, Any],
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    bar_dt: datetime,
) -> dict[str, Any] | None:
    session = state.get("session")
    cfg = state.get("cfg")
    symbol = str(state.get("symbol") or "").strip().upper()
    if not symbol or not isinstance(session, Qqq0dteLiveSession) or not isinstance(cfg, Qqq0dteConfig):
        return None
    if session.open_position() is None or not isinstance(state.get("open_live"), dict):
        return None
    session_date = str(state.get("last_session_key") or ny_date(bar_dt, cfg.assume_bars_timezone))
    triggered, rt_action, new_open_live = _realtime_exit_check(
        session=session,
        open_live=state.get("open_live"),
        symbol=symbol,
        raw=raw,
        cfg=cfg,
        dry_run=dry_run,
        resolve_defaults=resolve_defaults,
    )
    if not triggered:
        return None
    act = {**rt_action, **_action_bar_fields(bar_dt, cfg)}
    _append_realtime_exit_decision_tail(symbol=symbol, session_date=session_date, bar_dt=bar_dt, cfg=cfg, rt_action=act)
    state["open_live"] = new_open_live
    _sync_open_state_snapshot(
        session=session,
        open_live=new_open_live,
        symbol=symbol,
        session_date=session_date,
        raw=raw,
        state_file=str(state.get("state_file") or _open_state_path_for_symbol(symbol, multi_symbol=True)),
    )
    return act


def _sleep_with_quote_exit_probe_single(
    *,
    seconds: float,
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    symbol: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    session_date: str,
    bar_dt: datetime | None,
    state_file: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if seconds <= 0:
        return open_live, None
    if not _quote_exit_poll_enabled(raw) or session.open_position() is None or not isinstance(open_live, dict):
        time.sleep(max(0.0, seconds))
        return open_live, None
    interval = _quote_exit_poll_interval_seconds(raw, seconds)
    deadline = time.monotonic() + max(0.0, seconds)
    probe_dt = bar_dt or datetime.now(timezone.utc)
    last_action: dict[str, Any] | None = None
    while not _should_stop():
        remain = deadline - time.monotonic()
        if remain <= 0:
            break
        time.sleep(min(interval, remain))
        if session.open_position() is None or not isinstance(open_live, dict):
            break
        triggered, rt_action, new_open_live = _realtime_exit_check(
            session=session,
            open_live=open_live,
            symbol=symbol,
            raw=raw,
            cfg=cfg,
            dry_run=dry_run,
            resolve_defaults=resolve_defaults,
        )
        if not triggered:
            continue
        act = {**rt_action, **_action_bar_fields(probe_dt, cfg)}
        _append_realtime_exit_decision_tail(symbol=symbol, session_date=session_date, bar_dt=probe_dt, cfg=cfg, rt_action=act)
        open_live = new_open_live
        _sync_open_state_snapshot(
            session=session,
            open_live=open_live,
            symbol=symbol,
            session_date=session_date,
            raw=raw,
            state_file=state_file,
        )
        last_action = act
        if _realtime_exit_action_completed(act):
            break
        while not _should_stop():
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            time.sleep(min(interval, remain))
        break
    return open_live, last_action


def _sleep_with_quote_exit_probe_pool(
    *,
    seconds: float,
    states: dict[str, dict[str, Any]],
    active_symbols: list[str],
    raw: dict[str, Any],
    dry_run: bool,
    resolve_defaults: dict[str, Any],
    bar_dt: datetime,
) -> dict[str, dict[str, Any]]:
    if seconds <= 0:
        return {}
    if not _quote_exit_poll_enabled(raw):
        time.sleep(max(0.0, seconds))
        return {}
    interval = _quote_exit_poll_interval_seconds(raw, seconds)
    deadline = time.monotonic() + max(0.0, seconds)
    actions: dict[str, dict[str, Any]] = {}
    skip_until_next_loop: set[str] = set()
    while not _should_stop():
        remain = deadline - time.monotonic()
        if remain <= 0:
            break
        time.sleep(min(interval, remain))
        for sym in list(active_symbols):
            if sym in skip_until_next_loop:
                continue
            st = states.get(sym)
            if not isinstance(st, dict) or not _state_has_open_position(st):
                continue
            try:
                act = _run_realtime_exit_probe_for_state(
                    state=st,
                    raw=raw,
                    dry_run=dry_run,
                    resolve_defaults=resolve_defaults,
                    bar_dt=bar_dt,
                )
            except Exception as e:
                scfg = st.get("cfg") if isinstance(st.get("cfg"), Qqq0dteConfig) else Qqq0dteConfig()
                _append_decision_tail(
                    symbol=str(st.get("symbol") or sym),
                    session_date=str(st.get("last_session_key") or "(unknown)"),
                    bar_dt=bar_dt,
                    cfg=scfg,
                    logs=[{"message": "quote_exit_probe_error", "as_of": "", "extra": {"error": str(e)}}],
                    action={"action": "quote_exit_probe_error", "error": str(e), **_action_bar_fields(bar_dt, scfg)},
                )
                continue
            if act is not None:
                actions[str(sym)] = act
                if not _realtime_exit_action_completed(act):
                    skip_until_next_loop.add(sym)
    return actions


def _normalize_stock_pool(raw: dict[str, Any], cfg: Qqq0dteConfig | None = None) -> list[str]:
    values: list[str] = []
    for key in ("stock_pool", "symbols", "underlyings"):
        src = raw.get(key)
        if isinstance(src, str):
            values.extend(re.split(r"[\s,;，；]+", src))
        elif isinstance(src, list):
            values.extend(str(x) for x in src)
    primary = str(raw.get("symbol") or getattr(cfg, "symbol", "") or "QQQ.US").strip()
    if primary:
        values.insert(0, primary)
    out: list[str] = []
    seen: set[str] = set()
    for v in values:
        sym = str(v or "").strip().upper()
        if not sym:
            continue
        if "." not in sym:
            sym = f"{sym}.US"
        if sym in seen:
            continue
        seen.add(sym)
        out.append(sym)
    return out or ["QQQ.US"]


def _stock_options_pool_enabled(raw: dict[str, Any], pool: list[str]) -> bool:
    if _WORKER_INSTANCE != "1dte":
        return False
    for key in ("stock_options_mode", "enable_stock_pool", "stock_pool_enabled"):
        if key in raw:
            return bool(raw.get(key))
    return True


def _cfg_for_underlying(raw: dict[str, Any], symbol: str) -> Qqq0dteConfig:
    scoped = copy.deepcopy(raw)
    scoped["symbol"] = str(symbol or "").strip().upper()
    strat = scoped.get("strategy_config") if isinstance(scoped.get("strategy_config"), dict) else {}
    strat = copy.deepcopy(strat)
    strat["symbol"] = scoped["symbol"]
    scoped["strategy_config"] = strat
    cfg, _ = _resolve_cfg(scoped)
    cfg.symbol = scoped["symbol"]
    return cfg


def _new_stock_symbol_state(raw: dict[str, Any], symbol: str) -> dict[str, Any]:
    cfg = _cfg_for_underlying(raw, symbol)
    return {
        "symbol": str(symbol or "").strip().upper(),
        "cfg": cfg,
        "session": Qqq0dteLiveSession(cfg),
        "last_session_key": None,
        "open_live": None,
        "restored_boot": None,
        "rt_prev_last": {},
        "state_file": _open_state_path_for_symbol(symbol, multi_symbol=True),
    }


def _state_has_open_position(state: dict[str, Any]) -> bool:
    session = state.get("session")
    if isinstance(session, Qqq0dteLiveSession) and session.open_position() is not None:
        return True
    return isinstance(state.get("open_live"), dict)


def _refresh_session_live_quotes(
    session: Qqq0dteLiveSession,
    open_live: dict[str, Any] | None,
    raw: dict[str, Any],
) -> dict[str, Any] | None:
    open_live = _sync_session_after_manual_close(session, open_live, raw)
    pos_loop = session.open_position()
    if (
        open_live
        and isinstance(open_live, dict)
        and str(open_live.get("mode") or "") == "double_strangle"
        and pos_loop is not None
        and str(getattr(pos_loop, "side", "") or "") == "double_strangle"
    ):
        leg_symbols = open_live.get("leg_symbols")
        legs_map = getattr(pos_loop, "double_strangle_legs", None)
        bids: dict[str, float | None] = {}
        lasts: dict[str, float | None] = {}
        if isinstance(leg_symbols, dict) and isinstance(legs_map, dict):
            for key in DOUBLE_STRANGLE_LEG_KEYS:
                leg = legs_map.get(key)
                if not isinstance(leg, dict) or not bool(leg.get("active", True)):
                    continue
                sym = str(leg_symbols.get(key) or "").strip().upper()
                if sym:
                    bid, last = _fetch_realtime_bid_last(sym, raw)
                    bids[key] = bid
                    lasts[key] = last
        session.set_double_strangle_live_quotes(bids, lasts)
        session.set_strangle_live_quotes(None, None, None, None)
        session.set_option_live_quotes(None, None)
    elif (
        open_live
        and isinstance(open_live, dict)
        and str(open_live.get("mode") or "") == "strangle"
        and pos_loop is not None
        and str(getattr(pos_loop, "side", "") or "") == "strangle"
    ):
        cs = str(open_live.get("call_symbol") or "").strip().upper()
        ps = str(open_live.get("put_symbol") or "").strip().upper()
        ca = bool(getattr(pos_loop, "strangle_call_active", True))
        pa = bool(getattr(pos_loop, "strangle_put_active", True))
        cb, cl = _fetch_realtime_bid_last(cs, raw) if (cs and ca) else (None, None)
        pb, pl = _fetch_realtime_bid_last(ps, raw) if (ps and pa) else (None, None)
        session.set_strangle_live_quotes(cb, pb, cl, pl)
        session.set_double_strangle_live_quotes(None, None)
        session.set_option_live_quotes(None, None)
    elif (
        open_live
        and isinstance(open_live, dict)
        and str(open_live.get("mode") or "") not in {"strangle", "double_strangle"}
        and pos_loop is not None
        and str(getattr(pos_loop, "side", "") or "") in ("long_call", "long_put")
    ):
        sym = str(open_live.get("symbol") or "").strip().upper()
        if sym:
            ob, ol = _fetch_realtime_bid_last(sym, raw)
            session.set_option_live_quotes(ob, ol)
        else:
            session.set_option_live_quotes(None, None)
        session.set_strangle_live_quotes(None, None, None, None)
        session.set_double_strangle_live_quotes(None, None)
    else:
        session.set_strangle_live_quotes(None, None, None, None)
        session.set_double_strangle_live_quotes(None, None)
        session.set_option_live_quotes(None, None)
    return open_live


def _process_stock_symbol_once(
    *,
    state: dict[str, Any],
    raw: dict[str, Any],
    days: int,
    kline: str,
    dry_run: bool,
    trade_freshness_sec: float,
    skip_historical_on_startup: bool,
    restore_open_positions_on_startup: bool,
    resolve_defaults: dict[str, Any],
    loop_started: str,
    boot_dt: datetime,
) -> dict[str, Any]:
    symbol = str(state.get("symbol") or "").strip().upper()
    cfg = state.get("cfg")
    session = state.get("session")
    if not isinstance(cfg, Qqq0dteConfig) or not isinstance(session, Qqq0dteLiveSession):
        raise RuntimeError(f"invalid_symbol_state:{symbol}")
    open_live = state.get("open_live") if isinstance(state.get("open_live"), dict) else None
    restored_boot = state.get("restored_boot") if isinstance(state.get("restored_boot"), dict) else None
    rt_prev_last = state.get("rt_prev_last") if isinstance(state.get("rt_prev_last"), dict) else {}
    state_file = str(state.get("state_file") or _open_state_path_for_symbol(symbol, multi_symbol=True))

    quote, quote_source = _fetch_realtime_quote(symbol)
    quote = _merge_quote_fallback_if_needed(symbol, quote)
    vix_sym = str(getattr(cfg, "gamma_vix_symbol", "VIX.US") or "VIX.US").strip().upper()
    l1_sym = str(getattr(cfg, "gamma_leader_symbol_1", "NVDA.US") or "NVDA.US").strip().upper()
    l2_sym = str(getattr(cfg, "gamma_leader_symbol_2", "TSLA.US") or "TSLA.US").strip().upper()
    vix_quote, _ = _fetch_realtime_quote(vix_sym)
    l1_quote, _ = _fetch_realtime_quote(l1_sym)
    l2_quote, _ = _fetch_realtime_quote(l2_sym)
    rt_quotes: dict[str, dict[str, Any] | None] = {
        symbol: quote,
        vix_sym: vix_quote,
        l1_sym: l1_quote,
        l2_sym: l2_quote,
    }

    def _chg_pct(sym: str) -> float:
        q = rt_quotes.get(sym)
        if not isinstance(q, dict):
            return 0.0
        last = q.get("last")
        prev = q.get("prev_close")
        try:
            if prev is not None and float(prev) > 0:
                prev_f = max(float(prev), 1e-12)
                return (float(last) - float(prev)) / prev_f * 100.0
        except Exception:
            pass
        try:
            prev_last = float(rt_prev_last.get(sym) or 0.0)
            if prev_last > 0:
                return (float(last) - prev_last) / max(prev_last, 1e-12) * 100.0
        except Exception:
            pass
        return 0.0

    bars, bars_source = _fetch_bars(symbol, days, kline)
    if not bars:
        fallback_bars = _fetch_bars_fallback(symbol, days, kline)
        if fallback_bars is not None:
            bars, bars_source = fallback_bars
    cfg = _apply_auto_kline_time_basis(cfg, raw=raw, bars=bars, source=bars_source)
    state["cfg"] = cfg
    session.cfg = cfg
    ctl = getattr(session, "_ctl", None)
    if ctl is not None:
        ctl.cfg = cfg
    today_d, tday = _today_bars(cfg, bars)
    tz_name = str(getattr(cfg, "assume_bars_timezone", None) or "UTC")
    quote = _overlay_quote_last_from_latest_bar_if_needed(symbol, quote, tday, cfg, bars_source)
    rth_prev_close = _prev_session_rth_close_from_bars(bars, today_d, tz_name, cfg)
    if rth_prev_close is None:
        rth_prev_close = _prev_session_daily_close_fallback(symbol, today_d)
    quote = _quote_with_prev_close_fallback(
        quote,
        _prev_session_close_from_bars(bars, today_d, tz_name),
        rth_prev_close=rth_prev_close,
        current_rth_close=_current_session_rth_close_from_bars(bars, today_d, tz_name, cfg),
    )
    rt_quotes[symbol] = quote
    rt_quote_fields = _runtime_realtime_quote_fields(symbol, quote, quote_source)

    cfg.gamma_rt_qqq_change_pct = _chg_pct(symbol)
    cfg.gamma_rt_vix_change_pct = _chg_pct(vix_sym)
    cfg.gamma_rt_leader1_change_pct = _chg_pct(l1_sym)
    cfg.gamma_rt_leader2_change_pct = _chg_pct(l2_sym)
    for sym, q in rt_quotes.items():
        if isinstance(q, dict) and q.get("last") is not None:
            try:
                rt_prev_last[sym] = float(q.get("last"))
            except Exception:
                pass
    state["rt_prev_last"] = rt_prev_last

    sk = str(today_d)
    if state.get("last_session_key") != sk:
        session.reset()
        state["last_session_key"] = sk
        open_live = None
        restored_boot = None
        if restore_open_positions_on_startup:
            try:
                restored_open_live, restored_meta = _restore_open_state_on_startup(
                    session=session,
                    raw=raw,
                    cfg=cfg,
                    symbol=symbol,
                    state_file=state_file,
                )
                if restored_open_live:
                    open_live = restored_open_live
                    restored_boot = restored_meta if isinstance(restored_meta, dict) else {"restored": True}
                    _append_decision_tail(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=tday[-1].date if tday else boot_dt,
                        cfg=cfg,
                        logs=[{"message": "worker_restored_open_position", "as_of": "", "extra": restored_boot}],
                        action={
                            "action": "worker_restored_open_position",
                            **(restored_boot or {}),
                            **_action_bar_fields(tday[-1].date if tday else boot_dt, cfg),
                        },
                    )
            except Exception as e:
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=tday[-1].date if tday else boot_dt,
                    cfg=cfg,
                    logs=[{"message": "worker_restore_open_position_failed", "as_of": "", "extra": {"error": str(e)}}],
                    action={
                        "action": "worker_restore_open_position_failed",
                        "error": str(e),
                        **_action_bar_fields(tday[-1].date if tday else boot_dt, cfg),
                    },
                )
    state["open_live"] = open_live
    state["restored_boot"] = restored_boot

    if not tday:
        # 收盘后或行情接口暂时没有返回当日 K 线时，也初始化被动影子会话，
        # 让运行状态反映“配置已启用、等待数据”，而不是误报为未启用。
        _sync_shadow_session(raw, session_date=sk)
        return {
            "status": "idle_no_intraday_bars",
            "symbol": symbol,
            "restored_open_position": restored_boot,
            "open_state_snapshot_path": state_file,
            "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(state_file),
            "session_date": sk,
            "last_loop_at": loop_started,
            "bars_today": 0,
            "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
            "intraday_safety_summary": _intraday_safety_runtime_summary(raw, None),
            "dry_run": dry_run,
            "bars_source": bars_source,
            **_bars_diagnostics_runtime_fields(),
            **_shadow_runtime_fields(),
            **rt_quote_fields,
        }

    n_have = len(session.bars_snapshot())
    startup_prime_count = 0
    if n_have > len(tday):
        session.reset()
        n_have = 0
    if skip_historical_on_startup and n_have == 0 and len(tday) > 1:
        startup_prime_count = len(tday) - 1
        n_have = startup_prime_count
        _append_decision_tail(
            symbol=symbol,
            session_date=sk,
            bar_dt=tday[-1].date,
            cfg=cfg,
            logs=[{"message": "skip_historical_bars_on_startup", "as_of": "", "extra": {"skipped_bars": n_have, "bars_today": len(tday)}}],
            action={"action": "skip_historical_bars_on_startup", **_action_bar_fields(tday[-1].date, cfg)},
        )

    tz_nm = str(getattr(cfg, "assume_bars_timezone", None) or "UTC")
    ndates = sorted({ny_date(b.date, tz_nm) for b in bars})
    prior_d = prior_trading_date_with_data(ndates, today_d)
    if prior_d:
        anchor = [b for b in bars if ny_date(b.date, tz_nm) == prior_d]
        anchor.sort(key=lambda b: b.date)
        session.set_anchor_bars(anchor)
    else:
        session.set_anchor_bars([])
        anchor = []

    if startup_prime_count:
        session.prime_bars(tday[:startup_prime_count])

    # 股票池模式也必须推进同一条被动影子链路。此前该模式只跑真实会话，
    # 导致 1DTE 能产生 strategy_decision，却没有 shadow_entry/shadow_exit。
    shadow_session = _sync_shadow_session(raw, session_date=sk)
    if shadow_session is not None:
        shadow_session.cfg.assume_bars_timezone = cfg.assume_bars_timezone
        shadow_ctl = getattr(shadow_session, "_ctl", None)
        if shadow_ctl is not None:
            shadow_ctl.cfg = shadow_session.cfg
        shadow_session.set_anchor_bars(anchor)
        if not shadow_session.bars_snapshot() and n_have > 0:
            # 只预热已经见过的 K 线，不回放历史信号。
            shadow_session._bars = list(tday[:n_have])

    open_live = _refresh_session_live_quotes(session, open_live, raw)
    state["open_live"] = open_live

    last_result: Any = None
    act: dict[str, Any] = {"action": "no_trade", **_action_bar_fields(tday[-1].date, cfg)}
    for j in range(n_have, len(tday)):
        bar_j = tday[j]
        if session.open_position() is None:
            _refresh_option_flow_runtime_context(cfg, raw, symbol=symbol, bar_dt=bar_j.date)
        else:
            cfg.option_flow_rt_context = {}
        pos_before_bar = copy.deepcopy(session.open_position())
        session_d = ny_date(bar_j.date, cfg.assume_bars_timezone)
        trades_today_before_bar = session.trades_today_count(session_d)
        res = session.push_bar(bar_j)
        if shadow_session is not None:
            shadow_session.cfg.option_flow_rt_context = copy.deepcopy(cfg.option_flow_rt_context)
            shadow_position_before = copy.deepcopy(shadow_session.open_position())
            shadow_result = shadow_session.push_bar(bar_j)
            _append_shadow_observation(
                raw=raw,
                symbol=symbol,
                session_date=sk,
                bar_dt=bar_j.date,
                cfg=shadow_session.cfg,
                result=shadow_result,
                position_before=shadow_position_before,
                position_after=shadow_session.open_position(),
            )
        last_result = res
        act_j: dict[str, Any]
        bar_j_utc = _bar_to_utc_datetime(bar_j.date, cfg)
        bar_age_sec = (datetime.now(timezone.utc) - bar_j_utc).total_seconds()
        force_close_exit = bool(res.close_position and _is_force_close_reason(res.close_reason))
        trade_allowed = dry_run or bar_age_sec <= trade_freshness_sec or force_close_exit
        time_basis_entry_safe = bool((_LAST_KLINE_TIME_BASIS or {}).get("entry_safe", True))
        entry_allowed = trade_allowed and (dry_run or time_basis_entry_safe)
        _append_strategy_slot_evaluation(
            raw=raw,
            symbol=symbol,
            session_date=sk,
            bar_dt=bar_j.date,
            cfg=cfg,
            result=res,
            position_before=pos_before_bar,
            trade_allowed=trade_allowed,
            entry_allowed=entry_allowed,
        )

        if res.close_position and res.exit_snapshot:
            if not trade_allowed:
                session.restore_open_position(pos_before_bar)
                act = {
                    "action": "skip_stale_trade_signal",
                    "reason": "stale_bar_close_signal",
                    "close_reason": res.close_reason,
                    "bar_age_seconds": round(bar_age_sec, 3),
                    "freshness_seconds": trade_freshness_sec,
                    **_action_bar_fields(bar_j.date, cfg),
                }
                act_j = act
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=bar_j.date,
                    cfg=cfg,
                    logs=[{"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})} for x in (res.logs or [])],
                    action=act_j,
                )
                continue
            ex = res.exit_snapshot
            exit_variant = str(ex.get("entry_strategy_variant") or ex.get("strategy_variant") or getattr(cfg, "strategy_variant", "") or "").strip()
            exit_opportunity = _opportunity_identity_fields(
                symbol=symbol,
                session_date=sk,
                bar_dt=bar_j.date,
                cfg=cfg,
                raw=raw,
                strategy_variant=exit_variant,
            )
            position_opportunity = _position_opportunity_metadata(open_live)
            if position_opportunity.get("opportunity_id"):
                exit_opportunity["parent_opportunity_id"] = position_opportunity["opportunity_id"]
            ledger_opportunity = position_opportunity or exit_opportunity
            side, ok, detail = _resolve_exit_for_snapshot(
                ex,
                underlying=symbol,
                raw=raw,
                cfg=cfg,
                dry_run=dry_run,
                resolve_defaults=resolve_defaults,
                execution_metadata=ledger_opportunity,
            )
            act = {
                "action": "exit" if ok else _unconfirmed_exit_action_name(detail if isinstance(detail, dict) else {}),
                "ok": ok,
                "detail": detail,
                "close_reason": res.close_reason,
                "strategy_variant": ex.get("entry_strategy_variant") or ex.get("strategy_variant"),
                "entry_strategy_variant": ex.get("entry_strategy_variant") or ex.get("strategy_variant"),
                "force_close_freshness_bypass": bool(force_close_exit and bar_age_sec > trade_freshness_sec),
                **exit_opportunity,
                **_action_bar_fields(bar_j.date, cfg),
            }
            act_j = act
            if ok:
                _append_execution_ledger_from_detail(
                    detail if isinstance(detail, dict) else {},
                    metadata={
                        "close_reason": res.close_reason,
                        "exit_reason": res.close_reason,
                        "strategy_variant": exit_variant,
                        "entry_strategy_variant": exit_variant,
                        **ledger_opportunity,
                    },
                )
                if side == "double_strangle":
                    lc = str(ex.get("strangle_partial_leg") or "none")
                    prev_ol = open_live
                    if lc == "none":
                        session.clear_open_position()
                        open_live = None
                    else:
                        exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
                        px = float(exit_fills.get(lc) or 0.0)
                        session.apply_double_strangle_leg_closed(lc, px)
                        open_live = _open_live_after_double_strangle_partial(session, prev_ol)
                elif side == "strangle":
                    lc = str(ex.get("strangle_partial_leg") or "none")
                    prev_ol = open_live
                    if lc == "none":
                        session.clear_open_position()
                        open_live = None
                    elif lc == "call":
                        exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
                        px = float(exit_fills.get("call") or 0.0)
                        session.apply_strangle_leg_closed("call", px)
                        open_live = _open_live_after_strangle_partial(session, prev_ol)
                    elif lc == "put":
                        exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
                        px = float(exit_fills.get("put") or 0.0)
                        session.apply_strangle_leg_closed("put", px)
                        open_live = _open_live_after_strangle_partial(session, prev_ol)
                else:
                    open_live = None
            elif isinstance(detail, dict) and str(detail.get("error") or "") == "manual_close_detected_or_position_insufficient":
                open_live = _sync_session_after_manual_close(session, open_live, raw)
            else:
                session.restore_open_position(pos_before_bar)
        elif res.intents:
            if not entry_allowed:
                rollback = _rollback_unsubmitted_entry_signal(
                    session,
                    session_date=session_d,
                    pos_before_bar=pos_before_bar,
                    trades_today_before_bar=trades_today_before_bar,
                )
                act = {
                    "action": "skip_stale_trade_signal" if trade_allowed is False else "skip_unconfirmed_kline_time_basis",
                    "reason": "stale_bar_entry_signal" if trade_allowed is False else "unconfirmed_kline_time_basis",
                    "bar_age_seconds": round(bar_age_sec, 3),
                    "freshness_seconds": trade_freshness_sec,
                    "kline_time_basis": _LAST_KLINE_TIME_BASIS,
                    **rollback,
                    **_action_bar_fields(bar_j.date, cfg),
                }
                act_j = act
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=bar_j.date,
                    cfg=cfg,
                    logs=[{"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})} for x in (res.logs or [])],
                    action=act_j,
                )
                continue
            entry_guard = _unrecovered_entry_guard(
                session=session,
                open_live=open_live,
                raw=raw,
                cfg=cfg,
                symbol=symbol,
            )
            if entry_guard is None:
                entry_guard = _intraday_manual_review_entry_guard(raw)
            if entry_guard is None:
                entry_guard = _intraday_active_entry_order_guard(raw, symbol=symbol)
            if entry_guard is None:
                entry_guard = _intraday_unmanaged_position_entry_guard(
                    session=session,
                    open_live=open_live,
                    raw=raw,
                    cfg=cfg,
                    symbol=symbol,
            )
            if entry_guard is not None:
                rollback = _rollback_unsubmitted_entry_signal(
                    session,
                    session_date=session_d,
                    pos_before_bar=pos_before_bar,
                    trades_today_before_bar=trades_today_before_bar,
                )
                act = {
                    "action": "skip_entry_unrecovered_open_position"
                    if str(entry_guard.get("reason") or "") == "unrecovered_worker_open_position"
                    else "skip_entry_position_guard",
                    **entry_guard,
                    **rollback,
                    **_action_bar_fields(bar_j.date, cfg),
                }
                act_j = act
                guard_message = str(act.get("action") or "skip_entry_position_guard")
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=bar_j.date,
                    cfg=cfg,
                    logs=[{"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})} for x in (res.logs or [])]
                    + [{"message": guard_message, "as_of": "", "extra": entry_guard}],
                    action=act_j,
                )
                continue
            intents = res.intents
            quote_reversal_action = _entry_quote_reversal_skip_action(
                intents=intents,
                raw=raw,
                cfg=cfg,
                signal_bar=bar_j,
                session=session,
                session_date=session_d,
                pos_before_bar=pos_before_bar,
                trades_today_before_bar=trades_today_before_bar,
            )
            if quote_reversal_action is not None:
                act = quote_reversal_action
                act_j = act
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=bar_j.date,
                    cfg=cfg,
                    logs=[{"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})} for x in (res.logs or [])]
                    + [{"message": "skip_entry_quote_reversal", "as_of": "", "extra": quote_reversal_action}],
                    action=act_j,
                )
                continue
            entry_snapshot = res.entry_snapshot if isinstance(res.entry_snapshot, dict) else {}
            entry_variant = str(
                entry_snapshot.get("entry_strategy_variant")
                or entry_snapshot.get("strategy_variant")
                or getattr(intents[0], "reason", "")
                or getattr(cfg, "strategy_variant", "")
            ).strip()
            entry_opportunity = _opportunity_identity_fields(
                symbol=symbol,
                session_date=sk,
                bar_dt=bar_j.date,
                cfg=cfg,
                raw=raw,
                strategy_variant=entry_variant,
            )
            with _execution_opportunity_context(entry_opportunity):
                ok, detail = _resolve_and_enter_intents(
                    intents, raw, cfg, dry_run=dry_run, resolve_defaults=resolve_defaults, session_date=sk
                )
            act = {
                "action": "entry" if ok else "entry_unconfirmed",
                "ok": ok,
                "detail": detail,
                "strategy_variant": entry_variant,
                "entry_strategy_variant": entry_variant,
                **entry_opportunity,
                **_action_bar_fields(bar_j.date, cfg),
            }
            act_j = act
            if ok:
                open_live = _apply_confirmed_entry(
                    session,
                    detail,
                    intents,
                    entry_variant=entry_variant,
                    opportunity_id=entry_opportunity["opportunity_id"],
                    market_slot_id=entry_opportunity["market_slot_id"],
                    market_snapshot_id=entry_opportunity["market_snapshot_id"],
                )
            else:
                # The strategy session creates an in-memory position when it emits
                # an entry intent. A submitted order is not a filled option position,
                # especially for multi-leg strangles. Always roll it back unless the
                # broker reconciliation above confirmed every expected leg.
                rollback = _rollback_unsubmitted_entry_signal(
                    session,
                    session_date=session_d,
                    pos_before_bar=pos_before_bar,
                    trades_today_before_bar=trades_today_before_bar,
                )
                act_j = {**act_j, **rollback}
                act = act_j
                open_live = None
        else:
            act = {"action": "hold" if session.open_position() is not None else "no_trade", **_action_bar_fields(bar_j.date, cfg)}
            act_j = act

        score_runtime = _multi_strategy_score_runtime_fields(res)
        if score_runtime:
            act_j = {**act_j, **score_runtime}
            act = act_j
        _append_decision_tail(
            symbol=symbol,
            session_date=sk,
            bar_dt=bar_j.date,
            cfg=cfg,
            logs=[{"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})} for x in (res.logs or [])],
            action=act_j,
        )
        state["open_live"] = open_live
        _sync_open_state_snapshot(session=session, open_live=open_live, symbol=symbol, session_date=sk, raw=raw, state_file=state_file)

    if last_result is not None:
        bar = tday[-1]
        if not (last_result.close_position and last_result.exit_snapshot):
            bar_utc = _bar_to_utc_datetime(bar.date, cfg)
            bar_age_sec = (datetime.now(timezone.utc) - bar_utc).total_seconds()
            if dry_run or bar_age_sec <= trade_freshness_sec:
                rt_triggered, rt_action, open_live = _realtime_exit_check(
                    session=session,
                    open_live=open_live,
                    symbol=symbol,
                    raw=raw,
                    cfg=cfg,
                    dry_run=dry_run,
                    resolve_defaults=resolve_defaults,
                )
                if rt_triggered:
                    act = {**rt_action, **_action_bar_fields(bar.date, cfg)}
                    _append_realtime_exit_decision_tail(symbol=symbol, session_date=sk, bar_dt=bar.date, cfg=cfg, rt_action=act)
        force_scan = _force_close_unrecovered_worker_positions(raw=raw, cfg=cfg, symbol=symbol, dry_run=dry_run, open_live=open_live)
        if force_scan is not None:
            act = _append_force_close_scan_decision_tail(
                symbol=symbol,
                session_date=sk,
                bar_dt=bar.date,
                cfg=cfg,
                force_scan=force_scan,
            )
        state["open_live"] = open_live
        _sync_open_state_snapshot(session=session, open_live=open_live, symbol=symbol, session_date=sk, raw=raw, state_file=state_file)
        status = "noop_no_new_bars" if str(act.get("action") or "") == "force_close_unrecovered_positions_expired" else "ok"
    else:
        rt_triggered, rt_action, open_live = _realtime_exit_check(
            session=session,
            open_live=open_live,
            symbol=symbol,
            raw=raw,
            cfg=cfg,
            dry_run=dry_run,
            resolve_defaults=resolve_defaults,
        )
        if rt_triggered:
            act = {**rt_action, **_action_bar_fields(tday[-1].date, cfg)}
            _append_realtime_exit_decision_tail(symbol=symbol, session_date=sk, bar_dt=tday[-1].date, cfg=cfg, rt_action=act)
        else:
            force_scan = _force_close_unrecovered_worker_positions(raw=raw, cfg=cfg, symbol=symbol, dry_run=dry_run, open_live=open_live)
            if force_scan is not None:
                act = _append_force_close_scan_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=tday[-1].date,
                    cfg=cfg,
                    force_scan=force_scan,
                )
            else:
                act = {"action": "noop_no_new_bars", **_action_bar_fields(tday[-1].date, cfg)}
        state["open_live"] = open_live
        _sync_open_state_snapshot(session=session, open_live=open_live, symbol=symbol, session_date=sk, raw=raw, state_file=state_file)
        status = "noop_no_new_bars" if str(act.get("action") or "") in {"noop_no_new_bars", "force_close_unrecovered_positions_expired"} else "ok"

    return {
        "status": status,
        "symbol": symbol,
        "restored_open_position": state.get("restored_boot"),
        "open_state_snapshot_path": state_file,
        "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(state_file),
        "session_date": sk,
        "last_loop_at": loop_started,
        "bars_today": len(tday),
        "last_action": act,
        "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
        "intraday_safety_summary": _intraday_safety_runtime_summary(raw, act),
        "dry_run": dry_run,
        "bars_source": bars_source,
        **_bars_diagnostics_runtime_fields(),
        **rt_quote_fields,
        **_bar_debug_fields(tday[-1].date, cfg),
    }


def _run_stock_options_pool_loop(
    *,
    config_path: str,
    raw: dict[str, Any],
    cfg: Qqq0dteConfig,
    initial_pool: list[str],
) -> None:
    global _API_BASE_URL

    pool = list(initial_pool)
    days = max(1, int(raw.get("history_days", 2)))
    kline = str(raw.get("kline", "1m"))
    poll = max(5.0, float(raw.get("poll_seconds", 30)))
    dry_run = bool(raw.get("dry_run", True))
    # Iron butterfly/condor are routed to the local four-leg simulator. Treat
    # them as dry-run at the worker boundary even if an old config has dry_run
    # unchecked, so L3 live-order preflight cannot be reached accidentally.
    if cfg.strategy_variant in {"iron_butterfly", "iron_condor"}:
        dry_run = True
    trade_freshness_sec = max(0.0, float(raw.get("trade_bar_freshness_seconds", 90)))
    skip_historical_on_startup = bool(raw.get("skip_historical_bars_on_startup", True))
    restore_open_positions_on_startup = bool(raw.get("restore_open_positions_on_startup", True))
    if str(os.getenv("QQQ_0DTE_LIVE_DRY_RUN", "")).strip().lower() in {"1", "true", "yes", "on"}:
        dry_run = True

    # 先迁移仍在尾文件中的旧记录；股票池模式会进入独立循环，也不能跳过归档初始化。
    _backfill_decision_archive_from_tail(cfg)
    _API_BASE_URL = str(raw.get("api_base_url") or _API_BASE_URL).strip().rstrip("/")
    startup_preflight = _live_worker_startup_preflight(raw, dry_run=dry_run)
    if not bool(startup_preflight.get("ok")):
        _write_runtime(
            {
                "status": "blocked_preflight",
                "error": startup_preflight.get("error"),
                "startup_preflight": startup_preflight,
                "config_path": config_path,
                **_worker_account_context(raw),
            },
            force=True,
        )
        raise RuntimeError(str(startup_preflight.get("error") or "worker_startup_preflight_failed"))
    _configure_realtime_push(raw)
    resolve_defaults: dict[str, Any] = raw.get("resolve") if isinstance(raw.get("resolve"), dict) else {}

    _write_pid()
    boot_dt = datetime.now(timezone.utc)
    states: dict[str, dict[str, Any]] = {sym: _new_stock_symbol_state(raw, sym) for sym in pool}
    account_switch_logged = False
    _append_decision_tail(
        symbol=",".join(pool),
        session_date="(boot)",
        bar_dt=boot_dt,
        cfg=cfg,
        logs=[
            {
                "message": "stock_options_worker_started",
                "as_of": "",
                "extra": {
                    "config_path": config_path,
                    "stock_pool": pool,
                    "startup_preflight": startup_preflight,
                    **_worker_account_context(raw),
                },
            }
        ],
        action={
            "action": "stock_options_worker_started",
            "mode": "stock_options_pool",
            "stock_pool": pool,
            "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
            "dry_run": dry_run,
            "poll_seconds": poll,
            "startup_preflight": startup_preflight,
            **_worker_account_context(raw),
            **_action_bar_fields(boot_dt, cfg),
        },
    )

    _remove_pid()
    try:
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
    except Exception:
        pass
    _remove_runtime()


def run_loop(config_path: str) -> None:
    global _API_BASE_URL, _API_ACCOUNT_ID, _API_BROKER_PROVIDER
    global _SHADOW_LAST_EVENT
    raw_all = _load_worker_config(config_path)
    cfg, raw = _resolve_cfg(raw_all)
    config_validation = _validate_0dte_config(raw, cfg)
    if not bool(config_validation.get("valid")):
        config_error = "invalid 0DTE strategy configuration: " + "; ".join(
            str(x) for x in config_validation.get("errors") or []
        )
        _write_runtime(
            {
                "status": "config_error",
                "error": config_error,
                "config_validation": config_validation,
                "config_path": config_path,
                "owner_id": _API_LOCAL_OWNER or None,
            },
            force=True,
        )
        print(f"[qqq_live_worker] {config_error}", file=sys.stderr)
        raise ValueError(config_error)
    raw = _apply_worker_account_context(raw)
    _set_active_strategy_release(raw)
    _confirm_strategy_release_startup(raw)
    if not _API_ACCOUNT_ID and str(raw.get("account_id") or "").strip():
        _API_ACCOUNT_ID = str(raw.get("account_id") or "").strip()
    if not _API_BROKER_PROVIDER and str(raw.get("broker_provider") or "").strip():
        _API_BROKER_PROVIDER = str(raw.get("broker_provider") or "").strip().lower()
    _configure_realtime_push(raw)
    stock_pool = _normalize_stock_pool(raw, cfg)
    if _stock_options_pool_enabled(raw, stock_pool):
        _run_stock_options_pool_loop(config_path=config_path, raw=raw, cfg=cfg, initial_pool=stock_pool)
        return
    symbol = str(raw.get("symbol") or cfg.symbol or "QQQ.US").strip().upper()
    days = max(1, int(raw.get("history_days", 2)))
    kline = str(raw.get("kline", "1m"))
    poll = max(5.0, float(raw.get("poll_seconds", 30)))
    dry_run = bool(raw.get("dry_run", True))
    trade_freshness_sec = max(0.0, float(raw.get("trade_bar_freshness_seconds", 90)))
    skip_historical_on_startup = bool(raw.get("skip_historical_bars_on_startup", True))
    if str(os.getenv("QQQ_0DTE_LIVE_DRY_RUN", "")).strip().lower() in {"1", "true", "yes", "on"}:
        dry_run = True

    _API_BASE_URL = str(raw.get("api_base_url") or _API_BASE_URL).strip().rstrip("/")
    startup_preflight = _live_worker_startup_preflight(raw, dry_run=dry_run)
    if not bool(startup_preflight.get("ok")):
        _write_runtime(
            {
                "status": "blocked_preflight",
                "error": startup_preflight.get("error"),
                "startup_preflight": startup_preflight,
                "config_path": config_path,
                **_worker_account_context(raw),
            },
            force=True,
        )
        raise RuntimeError(str(startup_preflight.get("error") or "worker_startup_preflight_failed"))

    if cfg.strategy_variant == "oa_orb_credit_60m_0dte":
        from api.credit_spread_worker import run as run_credit_spreads
        run_credit_spreads(sys.modules[__name__], config_path, raw, cfg)
        return
    if cfg.strategy_variant in {"iron_butterfly", "iron_condor"}:
        from api.iron_spread_worker import run as run_iron_spreads
        run_iron_spreads(sys.modules[__name__], config_path, raw, cfg)
        return

    resolve_defaults: dict[str, Any] = raw.get("resolve") if isinstance(raw.get("resolve"), dict) else {}

    _write_pid()
    session = Qqq0dteLiveSession(cfg)
    last_session_key: str | None = None
    open_live: dict[str, Any] | None = None
    restored_boot: dict[str, Any] | None = None
    rt_prev_last: dict[str, float] = {}
    boot_dt = datetime.now(timezone.utc)
    restore_open_positions_on_startup = bool(raw.get("restore_open_positions_on_startup", True))
    _append_decision_tail(
        symbol=symbol,
        session_date="(boot)",
        bar_dt=boot_dt,
        cfg=cfg,
        logs=[
            {
                "message": "worker_started",
                "as_of": "",
                "extra": {
                    "config_path": config_path,
                    "startup_preflight": startup_preflight,
                    **_worker_account_context(raw),
                },
            }
        ],
        action={
            "action": "worker_started",
            "dry_run": dry_run,
            "poll_seconds": poll,
            "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
            "startup_preflight": startup_preflight,
            **_worker_account_context(raw),
            **_action_bar_fields(boot_dt, cfg),
        },
    )

    def _sleep_poll_with_quote_exit(bar_dt: datetime | None = None, session_date: str | None = None) -> None:
        nonlocal open_live
        open_live, _ = _sleep_with_quote_exit_probe_single(
            seconds=poll,
            session=session,
            open_live=open_live,
            symbol=symbol,
            raw=raw,
            cfg=cfg,
            dry_run=dry_run,
            resolve_defaults=resolve_defaults,
            session_date=str(session_date or last_session_key or "(unknown)"),
            bar_dt=bar_dt or datetime.now(timezone.utc),
        )

    while not _should_stop():
        loop_started = datetime.now(timezone.utc).isoformat()
        try:
            _fresh = _load_worker_config(config_path)
            if isinstance(_fresh, dict):
                matches_config_context, config_context_reason = _config_matches_worker_context(_fresh)
                configured_account_id = str(_fresh.get("account_id") or "").strip()
                if not matches_config_context:
                    _append_decision_tail(
                        symbol=symbol,
                        session_date=str(last_session_key or "(unknown)"),
                        bar_dt=boot_dt,
                        cfg=cfg,
                        logs=[
                            {
                                "message": "config_account_switch_ignored",
                                "as_of": "",
                                "extra": {
                                    "reason": config_context_reason,
                                    "configured_owner_id": str(_fresh.get("owner_id") or "").strip().lower() or None,
                                    "configured_account_id": configured_account_id,
                                    "configured_broker_provider": str(_fresh.get("broker_provider") or "").strip().lower() or None,
                                    "worker_owner_id": _API_LOCAL_OWNER or None,
                                    "worker_account_id": _API_ACCOUNT_ID,
                                    "worker_broker_provider": _API_BROKER_PROVIDER or None,
                                    **_worker_account_context(raw),
                                },
                            }
                        ],
                        action={
                            "action": "config_account_switch_ignored",
                            "reason": config_context_reason,
                            "configured_owner_id": str(_fresh.get("owner_id") or "").strip().lower() or None,
                            "configured_account_id": configured_account_id,
                            "configured_broker_provider": str(_fresh.get("broker_provider") or "").strip().lower() or None,
                            "worker_owner_id": _API_LOCAL_OWNER or None,
                            "worker_account_id": _API_ACCOUNT_ID,
                            "worker_broker_provider": _API_BROKER_PROVIDER or None,
                            **_worker_account_context(raw),
                            **_action_bar_fields(boot_dt, cfg),
                        },
                    )
                    _fresh = None
            if isinstance(_fresh, dict):
                next_raw = copy.deepcopy(_fresh)
                if _API_ACCOUNT_ID:
                    next_raw["account_id"] = _API_ACCOUNT_ID
                elif str(raw.get("account_id") or "").strip():
                    next_raw["account_id"] = str(raw.get("account_id") or "").strip()
                if _API_BROKER_PROVIDER:
                    next_raw["broker_provider"] = _API_BROKER_PROVIDER
                elif str(raw.get("broker_provider") or "").strip():
                    next_raw["broker_provider"] = str(raw.get("broker_provider") or "").strip().lower()
                next_raw = _apply_worker_account_context(next_raw)
                next_cfg, _ = _resolve_cfg(next_raw)
                next_validation = _validate_0dte_config(next_raw, next_cfg)
                if not bool(next_validation.get("valid")):
                    _append_decision_tail(
                        symbol=symbol,
                        session_date="(config)",
                        bar_dt=datetime.now(timezone.utc),
                        cfg=cfg,
                        logs=[{"message": "config_reload_rejected", "as_of": "", "extra": next_validation}],
                        action={"action": "config_reload_rejected", **next_validation},
                    )
                    _fresh = None
                else:
                    if next_cfg.strategy_variant == "oa_orb_credit_60m_0dte" and (session.open_position() is not None or open_live is not None):
                        allowed, decision = False, {"reason": "native_credit_spread_engine_switch_requires_existing_position_closed"}
                    else:
                        allowed, decision = _controlled_release_reload_decision(
                            raw,
                            next_raw,
                            open_position=session.open_position(),
                        )
                    if not allowed:
                        _append_decision_tail(
                            symbol=symbol,
                            session_date="(config)",
                            bar_dt=datetime.now(timezone.utc),
                            cfg=cfg,
                            logs=[{"message": "controlled_release_reload_rejected", "as_of": "", "extra": decision}],
                            action={"action": "controlled_release_reload_rejected", **decision},
                        )
                        _fresh = None
                    else:
                        raw = next_raw
                        _set_active_strategy_release(raw)
                        cfg = next_cfg
            if isinstance(_fresh, dict):
                if cfg.strategy_variant == "oa_orb_credit_60m_0dte":
                    from api.credit_spread_worker import run as run_credit_spreads
                    run_credit_spreads(sys.modules[__name__], config_path, raw, cfg)
                    return
                if cfg.strategy_variant in {"iron_butterfly", "iron_condor"}:
                    from api.iron_spread_worker import run as run_iron_spreads
                    run_iron_spreads(sys.modules[__name__], config_path, raw, cfg)
                    return
                session.cfg = cfg
                ctl = getattr(session, "_ctl", None)
                if ctl is not None:
                    try:
                        ctl.cfg = cfg
                    except Exception:
                        pass
                resolve_defaults = raw.get("resolve") if isinstance(raw.get("resolve"), dict) else {}
                _configure_realtime_push(raw)

            # 实时环境上下文（用于 gamma_scalping 过滤：VIX 与龙头联动）
            _refresh_pending_exit_order_tracking(raw)
            qqq_quote, qqq_quote_source = _fetch_realtime_quote(symbol)
            qqq_quote = _merge_quote_fallback_if_needed(symbol, qqq_quote)
            vix_sym = str(getattr(cfg, "gamma_vix_symbol", "VIX.US") or "VIX.US").strip().upper()
            l1_sym = str(getattr(cfg, "gamma_leader_symbol_1", "NVDA.US") or "NVDA.US").strip().upper()
            l2_sym = str(getattr(cfg, "gamma_leader_symbol_2", "TSLA.US") or "TSLA.US").strip().upper()
            vix_quote, _ = _fetch_realtime_quote(vix_sym)
            l1_quote, _ = _fetch_realtime_quote(l1_sym)
            l2_quote, _ = _fetch_realtime_quote(l2_sym)
            rt_quotes: dict[str, dict[str, Any] | None] = {
                symbol: qqq_quote,
                vix_sym: vix_quote,
                l1_sym: l1_quote,
                l2_sym: l2_quote,
            }

            def _chg_pct(sym: str) -> float:
                q = rt_quotes.get(sym)
                if not isinstance(q, dict):
                    return 0.0
                last = q.get("last")
                prev = q.get("prev_close")
                try:
                    if prev is not None and float(prev) > 0:
                        prev_f = max(float(prev), 1e-12)
                        return (float(last) - float(prev)) / prev_f * 100.0
                except Exception:
                    pass
                try:
                    if sym in rt_prev_last and rt_prev_last[sym] > 0:
                        prev_last = max(float(rt_prev_last[sym]), 1e-12)
                        return (float(last) - rt_prev_last[sym]) / prev_last * 100.0
                except Exception:
                    pass
                return 0.0

            bars, bars_source = _fetch_bars(symbol, days, kline)
            if not bars:
                fallback_bars = _fetch_bars_fallback(symbol, days, kline)
                if fallback_bars is not None:
                    bars, bars_source = fallback_bars
            cfg = _apply_auto_kline_time_basis(cfg, raw=raw, bars=bars, source=bars_source)
            session.cfg = cfg
            ctl = getattr(session, "_ctl", None)
            if ctl is not None:
                ctl.cfg = cfg
            today_d, tday = _today_bars(cfg, bars)
            if (raw.get("shadow_candidate", {}).get("strategy_config") or {}).get("strategy_variant") == "oa_orb_credit_60m_0dte":
                from api.credit_spread_worker import shadow_step
                try:
                    shadow_step(sys.modules[__name__], raw, bars)
                except Exception as exc:
                    _SHADOW_LAST_EVENT = {"event": "credit_shadow_blocked", "error": str(exc)[:240], "orders_sent": False}
            tz_name = str(getattr(cfg, "assume_bars_timezone", None) or "UTC")
            qqq_quote = _overlay_quote_last_from_latest_bar_if_needed(symbol, qqq_quote, tday, cfg, bars_source)
            rth_prev_close = _prev_session_rth_close_from_bars(bars, today_d, tz_name, cfg)
            if rth_prev_close is None:
                rth_prev_close = _prev_session_daily_close_fallback(symbol, today_d)
            qqq_quote = _quote_with_prev_close_fallback(
                qqq_quote,
                _prev_session_close_from_bars(bars, today_d, tz_name),
                rth_prev_close=rth_prev_close,
                current_rth_close=_current_session_rth_close_from_bars(bars, today_d, tz_name, cfg),
            )
            rt_quotes[symbol] = qqq_quote
            rt_quote_fields = _runtime_realtime_quote_fields(symbol, qqq_quote, qqq_quote_source)

            cfg.gamma_rt_qqq_change_pct = _chg_pct(symbol)
            cfg.gamma_rt_vix_change_pct = _chg_pct(vix_sym)
            cfg.gamma_rt_leader1_change_pct = _chg_pct(l1_sym)
            cfg.gamma_rt_leader2_change_pct = _chg_pct(l2_sym)
            for sym, q in rt_quotes.items():
                if isinstance(q, dict) and q.get("last") is not None:
                    try:
                        rt_prev_last[sym] = float(q.get("last"))
                    except Exception:
                        pass

            _maybe_refresh_strategy_recommendation(
                symbol=symbol,
                cfg=cfg,
                bars=bars,
                today_d=today_d,
                rt_fields=rt_quote_fields,
                vix_change_pct=float(getattr(cfg, "gamma_rt_vix_change_pct", 0.0) or 0.0),
            )
            sk = str(today_d)
            if last_session_key != sk:
                session.reset()
                last_session_key = sk
                open_live = None
                if restore_open_positions_on_startup:
                    try:
                        restored_open_live, restored_meta = _restore_open_state_on_startup(
                            session=session,
                            raw=raw,
                            cfg=cfg,
                            symbol=symbol,
                        )
                        if restored_open_live:
                            open_live = restored_open_live
                            restored_boot = restored_meta if isinstance(restored_meta, dict) else {"restored": True}
                            try:
                                append_runtime_audit_event(
                                    "strategy_position_restored",
                                    {
                                        "instance": _WORKER_INSTANCE,
                                        "worker_id": str(os.getenv("MT_WORKER_INSTANCE_ID") or os.getenv("MT_WORKER_ID") or _WORKER_INSTANCE).strip(),
                                        "snapshot_path": str(OPEN_STATE_FILE),
                                        "position": restored_boot,
                                    },
                                    owner_id=_API_LOCAL_OWNER or None,
                                    account_id=_effective_account_id(raw),
                                )
                            except Exception:
                                pass
                            _append_decision_tail(
                                symbol=symbol,
                                session_date=sk,
                                bar_dt=tday[-1].date if tday else boot_dt,
                                cfg=cfg,
                                logs=[{"message": "worker_restored_open_position", "as_of": "", "extra": restored_boot}],
                                action={
                                    "action": "worker_restored_open_position",
                                    **(restored_boot or {}),
                                    **_action_bar_fields(tday[-1].date if tday else boot_dt, cfg),
                                },
                            )
                    except Exception as e:
                        try:
                            append_runtime_audit_event(
                                "strategy_position_restore_failed",
                                {
                                    "instance": _WORKER_INSTANCE,
                                    "worker_id": str(os.getenv("MT_WORKER_INSTANCE_ID") or os.getenv("MT_WORKER_ID") or _WORKER_INSTANCE).strip(),
                                    "snapshot_path": str(OPEN_STATE_FILE),
                                    "error_type": type(e).__name__,
                                    "error": str(e)[:240],
                                },
                                owner_id=_API_LOCAL_OWNER or None,
                                account_id=_effective_account_id(raw),
                            )
                        except Exception:
                            pass
                        _append_decision_tail(
                            symbol=symbol,
                            session_date=sk,
                            bar_dt=tday[-1].date if tday else boot_dt,
                            cfg=cfg,
                            logs=[{"message": "worker_restore_open_position_failed", "as_of": "", "extra": {"error": str(e)}}],
                            action={
                                "action": "worker_restore_open_position_failed",
                                "error": str(e),
                                **_action_bar_fields(tday[-1].date if tday else boot_dt, cfg),
                            },
                        )

            if not tday:
                _write_runtime(
                    {
                        "status": "idle_no_intraday_bars",
                        "symbol": symbol,
                        "owner_id": _API_LOCAL_OWNER or None,
                        "restored_open_position": restored_boot,
                        "open_state_snapshot_path": OPEN_STATE_FILE,
                        "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(),
                        "session_date": sk,
                        "last_loop_at": loop_started,
                        "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
                        "intraday_safety_summary": _intraday_safety_runtime_summary(raw, None),
                        "dry_run": dry_run,
                        "assume_bars_timezone": str(getattr(cfg, "assume_bars_timezone", None) or "UTC"),
                        "bars_today": 0,
                        "bars_source": bars_source,
                        **_bars_diagnostics_runtime_fields(),
                        **rt_quote_fields,
                    }
                )
                _sleep_poll_with_quote_exit(boot_dt, sk)
                continue

            n_have = len(session.bars_snapshot())
            startup_prime_count = 0
            if n_have > len(tday):
                session.reset()
                n_have = 0
            if len(tday) < 1:
                _sleep_poll_with_quote_exit(boot_dt, sk)
                continue
            if skip_historical_on_startup and n_have == 0 and len(tday) > 1:
                # 防止重启后回放整天历史 bar 触发实盘“补单”。
                startup_prime_count = len(tday) - 1
                n_have = startup_prime_count
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=tday[-1].date,
                    cfg=cfg,
                    logs=[
                        {
                            "message": "skip_historical_bars_on_startup",
                            "as_of": "",
                            "extra": {"skipped_bars": n_have, "bars_today": len(tday)},
                        }
                    ],
                    action={"action": "skip_historical_bars_on_startup", **_action_bar_fields(tday[-1].date, cfg)},
                )

            # 仅 push 当日 K 线时策略只有「一天」数据，昨收 prev_close 会永远缺失；注入前一美东交易日的 K 线作上下文。
            # 须在 session.reset()（n_have 异常）之后设置，否则会被 reset 清空。
            tz_nm = str(getattr(cfg, "assume_bars_timezone", None) or "UTC")
            ndates = sorted({ny_date(b.date, tz_nm) for b in bars})
            prior_d = prior_trading_date_with_data(ndates, today_d)
            if prior_d:
                anchor = [b for b in bars if ny_date(b.date, tz_nm) == prior_d]
                anchor.sort(key=lambda b: b.date)
                session.set_anchor_bars(anchor)
            else:
                session.set_anchor_bars([])
                anchor = []

            if startup_prime_count:
                session.prime_bars(tday[:startup_prime_count])

            # 独立候选影子会话：只消费同一批 K 线并记录信号，绝不进入合约解析或下单分支。
            shadow_session = _sync_shadow_session(raw, session_date=sk)
            if shadow_session is not None:
                shadow_session.cfg.assume_bars_timezone = cfg.assume_bars_timezone
                shadow_ctl = getattr(shadow_session, "_ctl", None)
                if shadow_ctl is not None:
                    shadow_ctl.cfg = shadow_session.cfg
                shadow_session.set_anchor_bars(anchor)
                if not shadow_session.bars_snapshot() and n_have > 0:
                    # 用已见当日 K 线预热指标，但不回放历史信号，避免重启后伪造影子入场。
                    shadow_session._bars = list(tday[:n_have])

            # 一次轮询可能连续 push 多根新 K 线（追进度 / API 延迟）。必须在「产生 intents / 平仓」的那一根
            # 立即下单；若只读最后一根的 BarProcessResult，会丢掉中间 bar 的开仓信号（策略已写入持仓但从未下单）。
            open_live = _sync_session_after_manual_close(session, open_live, raw)
            pos_loop = session.open_position()
            if (
                open_live
                and isinstance(open_live, dict)
                and str(open_live.get("mode") or "") == "double_strangle"
                and pos_loop is not None
                and str(getattr(pos_loop, "side", "") or "") == "double_strangle"
            ):
                leg_symbols = open_live.get("leg_symbols")
                legs_map = getattr(pos_loop, "double_strangle_legs", None)
                bids: dict[str, float | None] = {}
                lasts: dict[str, float | None] = {}
                if isinstance(leg_symbols, dict) and isinstance(legs_map, dict):
                    for key in DOUBLE_STRANGLE_LEG_KEYS:
                        leg = legs_map.get(key)
                        if not isinstance(leg, dict) or not bool(leg.get("active", True)):
                            continue
                        sym = str(leg_symbols.get(key) or "").strip().upper()
                        if sym:
                            bid, last = _fetch_realtime_bid_last(sym, raw)
                            bids[key] = bid
                            lasts[key] = last
                session.set_double_strangle_live_quotes(bids, lasts)
                session.set_strangle_live_quotes(None, None, None, None)
                session.set_option_live_quotes(None, None)
            elif (
                open_live
                and isinstance(open_live, dict)
                and str(open_live.get("mode") or "") == "strangle"
                and pos_loop is not None
                and str(getattr(pos_loop, "side", "") or "") == "strangle"
            ):
                cs = str(open_live.get("call_symbol") or "").strip().upper()
                ps = str(open_live.get("put_symbol") or "").strip().upper()
                ca = bool(getattr(pos_loop, "strangle_call_active", True))
                pa = bool(getattr(pos_loop, "strangle_put_active", True))
                cb, cl = _fetch_realtime_bid_last(cs, raw) if (cs and ca) else (None, None)
                pb, pl = _fetch_realtime_bid_last(ps, raw) if (ps and pa) else (None, None)
                session.set_strangle_live_quotes(cb, pb, cl, pl)
                session.set_double_strangle_live_quotes(None, None)
                session.set_option_live_quotes(None, None)
            elif (
                open_live
                and isinstance(open_live, dict)
                and str(open_live.get("mode") or "") not in {"strangle", "double_strangle"}
                and pos_loop is not None
                and str(getattr(pos_loop, "side", "") or "") in ("long_call", "long_put")
            ):
                sym = str(open_live.get("symbol") or "").strip().upper()
                if sym:
                    ob, ol = _fetch_realtime_bid_last(sym, raw)
                    session.set_option_live_quotes(ob, ol)
                else:
                    session.set_option_live_quotes(None, None)
                session.set_strangle_live_quotes(None, None, None, None)
                session.set_double_strangle_live_quotes(None, None)
            else:
                session.set_strangle_live_quotes(None, None, None, None)
                session.set_double_strangle_live_quotes(None, None)
                session.set_option_live_quotes(None, None)

            last_result: Any = None
            act: dict[str, Any] = {"action": "no_trade", **_action_bar_fields(tday[-1].date, cfg)}
            for j in range(n_have, len(tday)):
                bar_j = tday[j]
                if session.open_position() is None:
                    _refresh_option_flow_runtime_context(cfg, raw, symbol=symbol, bar_dt=bar_j.date)
                else:
                    cfg.option_flow_rt_context = {}
                pos_before_bar = copy.deepcopy(session.open_position())
                session_d = ny_date(bar_j.date, cfg.assume_bars_timezone)
                trades_today_before_bar = session.trades_today_count(session_d)
                res = session.push_bar(bar_j)
                if shadow_session is not None:
                    shadow_session.cfg.option_flow_rt_context = copy.deepcopy(cfg.option_flow_rt_context)
                    shadow_position_before = copy.deepcopy(shadow_session.open_position())
                    shadow_result = shadow_session.push_bar(bar_j)
                    _append_shadow_observation(
                        raw=raw,
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=bar_j.date,
                        cfg=shadow_session.cfg,
                        result=shadow_result,
                        position_before=shadow_position_before,
                        position_after=shadow_session.open_position(),
                    )
                last_result = res
                act_j: dict[str, Any]
                bar_j_utc = _bar_to_utc_datetime(bar_j.date, cfg)
                bar_age_sec = (datetime.now(timezone.utc) - bar_j_utc).total_seconds()
                force_close_exit = bool(res.close_position and _is_force_close_reason(res.close_reason))
                trade_allowed = dry_run or bar_age_sec <= trade_freshness_sec or force_close_exit
                time_basis_entry_safe = bool((_LAST_KLINE_TIME_BASIS or {}).get("entry_safe", True))
                entry_allowed = trade_allowed and (dry_run or time_basis_entry_safe)
                _append_strategy_slot_evaluation(
                    raw=raw,
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=bar_j.date,
                    cfg=cfg,
                    result=res,
                    position_before=pos_before_bar,
                    trade_allowed=trade_allowed,
                    entry_allowed=entry_allowed,
                )

                if res.close_position and res.exit_snapshot:
                    if not trade_allowed:
                        session.restore_open_position(pos_before_bar)
                        act = {
                            "action": "skip_stale_trade_signal",
                            "reason": "stale_bar_close_signal",
                            "close_reason": res.close_reason,
                            "bar_age_seconds": round(bar_age_sec, 3),
                            "freshness_seconds": trade_freshness_sec,
                            **_action_bar_fields(bar_j.date, cfg),
                        }
                        act_j = act
                        _append_decision_tail(
                            symbol=symbol,
                            session_date=sk,
                            bar_dt=bar_j.date,
                            cfg=cfg,
                            logs=[
                                {"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})}
                                for x in (res.logs or [])
                            ],
                            action=act_j,
                        )
                        continue
                    ex = res.exit_snapshot
                    exit_variant = str(ex.get("entry_strategy_variant") or ex.get("strategy_variant") or getattr(cfg, "strategy_variant", "") or "").strip()
                    exit_opportunity = _opportunity_identity_fields(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=bar_j.date,
                        cfg=cfg,
                        raw=raw,
                        strategy_variant=exit_variant,
                    )
                    position_opportunity = _position_opportunity_metadata(open_live)
                    if position_opportunity.get("opportunity_id"):
                        exit_opportunity["parent_opportunity_id"] = position_opportunity["opportunity_id"]
                    ledger_opportunity = position_opportunity or exit_opportunity
                    side, ok, detail = _resolve_exit_for_snapshot(
                        ex,
                        underlying=symbol,
                        raw=raw,
                        cfg=cfg,
                        dry_run=dry_run,
                        resolve_defaults=resolve_defaults,
                        execution_metadata=ledger_opportunity,
                    )
                    act = {
                        "action": "exit" if ok else _unconfirmed_exit_action_name(detail if isinstance(detail, dict) else {}),
                        "ok": ok,
                        "detail": detail,
                        "close_reason": res.close_reason,
                        "strategy_variant": ex.get("entry_strategy_variant") or ex.get("strategy_variant"),
                        "entry_strategy_variant": ex.get("entry_strategy_variant") or ex.get("strategy_variant"),
                        "force_close_freshness_bypass": bool(force_close_exit and bar_age_sec > trade_freshness_sec),
                        **exit_opportunity,
                        **_action_bar_fields(bar_j.date, cfg),
                    }
                    act_j = act
                    if ok:
                        _append_execution_ledger_from_detail(
                            detail if isinstance(detail, dict) else {},
                            metadata={
                                "close_reason": res.close_reason,
                                "exit_reason": res.close_reason,
                                "strategy_variant": exit_variant,
                                "entry_strategy_variant": exit_variant,
                                **ledger_opportunity,
                            },
                        )
                        if side == "double_strangle":
                            lc = str(ex.get("strangle_partial_leg") or "none")
                            prev_ol = open_live
                            if lc == "none":
                                session.clear_open_position()
                                open_live = None
                            else:
                                exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
                                px = float(exit_fills.get(lc) or 0.0)
                                session.apply_double_strangle_leg_closed(lc, px)
                                open_live = _open_live_after_double_strangle_partial(session, prev_ol)
                        elif side == "strangle":
                            lc = str(ex.get("strangle_partial_leg") or "none")
                            prev_ol = open_live
                            if lc == "none":
                                session.clear_open_position()
                                open_live = None
                            elif lc == "call":
                                exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
                                px = float(exit_fills.get("call") or 0.0)
                                session.apply_strangle_leg_closed("call", px)
                                open_live = _open_live_after_strangle_partial(session, prev_ol)
                            elif lc == "put":
                                exit_fills = _confirmed_exit_fill_prices_from_detail(detail)
                                px = float(exit_fills.get("put") or 0.0)
                                session.apply_strangle_leg_closed("put", px)
                                open_live = _open_live_after_strangle_partial(session, prev_ol)
                        else:
                            open_live = None
                    elif isinstance(detail, dict) and str(detail.get("error") or "") == "manual_close_detected_or_position_insufficient":
                        open_live = _sync_session_after_manual_close(session, open_live, raw)
                    else:
                        session.restore_open_position(pos_before_bar)
                elif res.intents:
                    if not entry_allowed:
                        rollback = _rollback_unsubmitted_entry_signal(
                            session,
                            session_date=session_d,
                            pos_before_bar=pos_before_bar,
                            trades_today_before_bar=trades_today_before_bar,
                        )
                        act = {
                            "action": "skip_stale_trade_signal" if trade_allowed is False else "skip_unconfirmed_kline_time_basis",
                            "reason": "stale_bar_entry_signal" if trade_allowed is False else "unconfirmed_kline_time_basis",
                            "bar_age_seconds": round(bar_age_sec, 3),
                            "freshness_seconds": trade_freshness_sec,
                            "kline_time_basis": _LAST_KLINE_TIME_BASIS,
                            **rollback,
                            **_action_bar_fields(bar_j.date, cfg),
                        }
                        act_j = act
                        _append_decision_tail(
                            symbol=symbol,
                            session_date=sk,
                            bar_dt=bar_j.date,
                            cfg=cfg,
                            logs=[
                                {"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})}
                                for x in (res.logs or [])
                            ],
                            action=act_j,
                        )
                        continue
                    entry_guard = _unrecovered_entry_guard(
                        session=session,
                        open_live=open_live,
                        raw=raw,
                        cfg=cfg,
                        symbol=symbol,
                    )
                    if entry_guard is None:
                        entry_guard = _intraday_manual_review_entry_guard(raw)
                    if entry_guard is None:
                        entry_guard = _intraday_active_entry_order_guard(raw, symbol=symbol)
                    if entry_guard is None:
                        entry_guard = _intraday_unmanaged_position_entry_guard(
                            session=session,
                            open_live=open_live,
                            raw=raw,
                            cfg=cfg,
                            symbol=symbol,
                    )
                    if entry_guard is not None:
                        rollback = _rollback_unsubmitted_entry_signal(
                            session,
                            session_date=session_d,
                            pos_before_bar=pos_before_bar,
                            trades_today_before_bar=trades_today_before_bar,
                        )
                        act = {
                            "action": "skip_entry_unrecovered_open_position"
                            if str(entry_guard.get("reason") or "") == "unrecovered_worker_open_position"
                            else "skip_entry_position_guard",
                            **entry_guard,
                            **rollback,
                            **_action_bar_fields(bar_j.date, cfg),
                        }
                        act_j = act
                        guard_message = str(act.get("action") or "skip_entry_position_guard")
                        _append_decision_tail(
                            symbol=symbol,
                            session_date=sk,
                            bar_dt=bar_j.date,
                            cfg=cfg,
                            logs=[
                                {"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})}
                                for x in (res.logs or [])
                            ]
                            + [{"message": guard_message, "as_of": "", "extra": entry_guard}],
                            action=act_j,
                        )
                        continue
                    intents = res.intents
                    quote_reversal_action = _entry_quote_reversal_skip_action(
                        intents=intents,
                        raw=raw,
                        cfg=cfg,
                        signal_bar=bar_j,
                        session=session,
                        session_date=session_d,
                        pos_before_bar=pos_before_bar,
                        trades_today_before_bar=trades_today_before_bar,
                    )
                    if quote_reversal_action is not None:
                        act = quote_reversal_action
                        act_j = act
                        _append_decision_tail(
                            symbol=symbol,
                            session_date=sk,
                            bar_dt=bar_j.date,
                            cfg=cfg,
                            logs=[
                                {"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})}
                                for x in (res.logs or [])
                            ]
                            + [{"message": "skip_entry_quote_reversal", "as_of": "", "extra": quote_reversal_action}],
                            action=act_j,
                        )
                        continue
                    entry_snapshot = res.entry_snapshot if isinstance(res.entry_snapshot, dict) else {}
                    entry_variant = str(
                        entry_snapshot.get("entry_strategy_variant")
                        or entry_snapshot.get("strategy_variant")
                        or getattr(intents[0], "reason", "")
                        or getattr(cfg, "strategy_variant", "")
                    ).strip()
                    entry_opportunity = _opportunity_identity_fields(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=bar_j.date,
                        cfg=cfg,
                        raw=raw,
                        strategy_variant=entry_variant,
                    )
                    with _execution_opportunity_context(entry_opportunity):
                        ok, detail = _resolve_and_enter_intents(
                            intents, raw, cfg, dry_run=dry_run, resolve_defaults=resolve_defaults, session_date=sk
                        )
                    act = {
                        "action": "entry" if ok else "entry_unconfirmed",
                        "ok": ok,
                        "detail": detail,
                        "strategy_variant": entry_variant,
                        "entry_strategy_variant": entry_variant,
                        **entry_opportunity,
                        **_action_bar_fields(bar_j.date, cfg),
                    }
                    act_j = act
                    if ok:
                        open_live = _apply_confirmed_entry(
                            session,
                            detail,
                            intents,
                            entry_variant=entry_variant,
                            opportunity_id=entry_opportunity["opportunity_id"],
                            market_slot_id=entry_opportunity["market_slot_id"],
                            market_snapshot_id=entry_opportunity["market_snapshot_id"],
                        )
                    else:
                        # Do not let an accepted-but-unfilled multi-leg order become
                        # a managed strategy position in the recovered worker loop.
                        rollback = _rollback_unsubmitted_entry_signal(
                            session,
                            session_date=session_d,
                            pos_before_bar=pos_before_bar,
                            trades_today_before_bar=trades_today_before_bar,
                        )
                        act_j = {**act_j, **rollback}
                        act = act_j
                        open_live = None
                else:
                    if session.open_position() is not None:
                        act = {"action": "hold", **_action_bar_fields(bar_j.date, cfg)}
                    else:
                        act = {"action": "no_trade", **_action_bar_fields(bar_j.date, cfg)}
                    act_j = act
                score_runtime = _multi_strategy_score_runtime_fields(res)
                if score_runtime:
                    act_j = {**act_j, **score_runtime}
                    act = act_j
                _append_decision_tail(
                    symbol=symbol,
                    session_date=sk,
                    bar_dt=bar_j.date,
                    cfg=cfg,
                    logs=[{"message": getattr(x, "message", ""), "as_of": getattr(x, "as_of", ""), "extra": getattr(x, "extra", {})} for x in (res.logs or [])],
                    action=act_j,
                )
                _sync_open_state_snapshot(
                    session=session,
                    open_live=open_live,
                    symbol=symbol,
                    session_date=sk,
                )

            if last_result is not None:
                bar = tday[-1]

                if not (last_result.close_position and last_result.exit_snapshot):
                    bar_utc = _bar_to_utc_datetime(bar.date, cfg)
                    bar_age_sec = (datetime.now(timezone.utc) - bar_utc).total_seconds()
                    rt_allowed = dry_run or bar_age_sec <= trade_freshness_sec
                    if rt_allowed:
                        rt_triggered, rt_action, open_live = _realtime_exit_check(
                            session=session,
                            open_live=open_live,
                            symbol=symbol,
                            raw=raw,
                            cfg=cfg,
                            dry_run=dry_run,
                            resolve_defaults=resolve_defaults,
                        )
                        if rt_triggered:
                            act = {**rt_action, **_action_bar_fields(bar.date, cfg)}
                            _append_realtime_exit_decision_tail(
                                symbol=symbol,
                                session_date=sk,
                                bar_dt=bar.date,
                                cfg=cfg,
                                rt_action=act,
                            )
                            _sync_open_state_snapshot(
                                session=session,
                                open_live=open_live,
                                symbol=symbol,
                                session_date=sk,
                            )

                force_scan = _force_close_unrecovered_worker_positions(
                    raw=raw,
                    cfg=cfg,
                    symbol=symbol,
                    dry_run=dry_run,
                    open_live=open_live,
                )
                if force_scan is not None:
                    act = _append_force_close_scan_decision_tail(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=bar.date,
                        cfg=cfg,
                        force_scan=force_scan,
                    )

                _sync_open_state_snapshot(
                    session=session,
                    open_live=open_live,
                    symbol=symbol,
                    session_date=sk,
                )

                _write_runtime(
                    {
                        "status": (
                            "noop_no_new_bars"
                            if str(act.get("action") or "") == "force_close_unrecovered_positions_expired"
                            else "ok"
                        ),
                        "symbol": symbol,
                        "restored_open_position": restored_boot,
                        "open_state_snapshot_path": OPEN_STATE_FILE,
                        "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(),
                        "session_date": sk,
                        "last_loop_at": loop_started,
                        "bars_today": len(tday),
                        "last_action": act,
                        "dry_run": dry_run,
                        "owner_id": _API_LOCAL_OWNER or None,
                        "bars_source": bars_source,
                        **_bars_diagnostics_runtime_fields(),
                        **rt_quote_fields,
                        **_bar_debug_fields(bar.date, cfg),
                    },
                    force=True,
                )
            else:
                rt_triggered, rt_action, open_live = _realtime_exit_check(
                    session=session,
                    open_live=open_live,
                    symbol=symbol,
                    raw=raw,
                    cfg=cfg,
                    dry_run=dry_run,
                    resolve_defaults=resolve_defaults,
                )
                if rt_triggered:
                    rt_action_with_bar = {**rt_action, **_action_bar_fields(tday[-1].date, cfg)}
                    _append_realtime_exit_decision_tail(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=tday[-1].date,
                        cfg=cfg,
                        rt_action=rt_action_with_bar,
                    )
                    _sync_open_state_snapshot(
                        session=session,
                        open_live=open_live,
                        symbol=symbol,
                        session_date=sk,
                    )
                    _write_runtime(
                        {
                            "status": "ok",
                            "symbol": symbol,
                            "owner_id": _API_LOCAL_OWNER or None,
                            "restored_open_position": restored_boot,
                            "open_state_snapshot_path": OPEN_STATE_FILE,
                            "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(),
                            "session_date": sk,
                            "last_loop_at": loop_started,
                            "bars_today": len(tday),
                            "last_action": rt_action_with_bar,
                            "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
                            "intraday_safety_summary": _intraday_safety_runtime_summary(raw, rt_action_with_bar),
                            "dry_run": dry_run,
                            "bars_source": bars_source,
                            **_bars_diagnostics_runtime_fields(),
                            **rt_quote_fields,
                            **_bar_debug_fields(tday[-1].date, cfg),
                        },
                        force=True,
                    )
                    _sleep_poll_with_quote_exit(tday[-1].date, sk)
                    continue
                force_scan = _force_close_unrecovered_worker_positions(
                    raw=raw,
                    cfg=cfg,
                    symbol=symbol,
                    dry_run=dry_run,
                    open_live=open_live,
                )
                if force_scan is not None:
                    force_action = _append_force_close_scan_decision_tail(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=tday[-1].date,
                        cfg=cfg,
                        force_scan=force_scan,
                    )
                    _write_runtime(
                        {
                            "status": (
                                "noop_no_new_bars"
                                if str(force_action.get("action") or "") == "force_close_unrecovered_positions_expired"
                                else "ok"
                            ),
                            "symbol": symbol,
                            "owner_id": _API_LOCAL_OWNER or None,
                            "restored_open_position": restored_boot,
                            "open_state_snapshot_path": OPEN_STATE_FILE,
                            "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(),
                            "session_date": sk,
                            "last_loop_at": loop_started,
                            "bars_today": len(tday),
                            "last_action": force_action,
                            "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
                            "intraday_safety_summary": _intraday_safety_runtime_summary(raw, force_action),
                            "dry_run": dry_run,
                            "bars_source": bars_source,
                            **_bars_diagnostics_runtime_fields(),
                            **rt_quote_fields,
                            **_bar_debug_fields(tday[-1].date, cfg),
                        },
                        force=True,
                    )
                    _sleep_poll_with_quote_exit(tday[-1].date, sk)
                    continue
                _sync_open_state_snapshot(
                    session=session,
                    open_live=open_live,
                    symbol=symbol,
                    session_date=sk,
                )
                global _LAST_NOOP_DECISION_TAIL_MONO
                now_mono = time.monotonic()
                if now_mono - _LAST_NOOP_DECISION_TAIL_MONO >= _NOOP_DECISION_TAIL_INTERVAL:
                    _LAST_NOOP_DECISION_TAIL_MONO = now_mono
                    _append_decision_tail(
                        symbol=symbol,
                        session_date=sk,
                        bar_dt=tday[-1].date,
                        cfg=cfg,
                        logs=[
                            {
                                "message": "noop_no_new_bars",
                                "as_of": "",
                                "extra": {"n_have": n_have, "bars_today": len(tday), "hint": "本圈无新K线，仅更新runtime"},
                            }
                        ],
                        action={"action": "noop_no_new_bars", **_action_bar_fields(tday[-1].date, cfg)},
                    )
                _write_runtime(
                    {
                        "status": "noop_no_new_bars",
                        "symbol": symbol,
                        "owner_id": _API_LOCAL_OWNER or None,
                        "restored_open_position": restored_boot,
                        "open_state_snapshot_path": OPEN_STATE_FILE,
                        "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(),
                        "session_date": sk,
                        "last_loop_at": loop_started,
                        "bars_today": len(tday),
                        "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
                        "intraday_safety_summary": _intraday_safety_runtime_summary(raw, {"action": "noop_no_new_bars"}),
                        "dry_run": dry_run,
                        "bars_source": bars_source,
                        **_bars_diagnostics_runtime_fields(),
                        **rt_quote_fields,
                        **_bar_debug_fields(tday[-1].date, cfg),
                    }
                )
        except Exception as e:
            _audit_worker_exception(e, raw if isinstance(raw, dict) else None)
            _write_runtime(
                {
                    "status": "error",
                    "error": str(e),
                    "owner_id": _API_LOCAL_OWNER or None,
                    "restored_open_position": restored_boot,
                    "open_state_snapshot_path": OPEN_STATE_FILE,
                    "open_state_snapshot_saved_at": _open_state_snapshot_saved_at(),
                    "last_loop_at": loop_started,
                    "intraday_safety": _intraday_safety_config(raw) if _is_stock_options_intraday_mode(raw) else None,
                    "intraday_safety_summary": _intraday_safety_runtime_summary(raw, None),
                    "dry_run": dry_run,
                    "assume_bars_timezone": str(getattr(cfg, "assume_bars_timezone", None) or "UTC"),
                    "bars_source": locals().get("bars_source") or None,
                    # 异常时也尽量保留最近一次标的实时价
                    **(rt_quote_fields if "rt_quote_fields" in locals() else {}),
                },
                force=True,
            )
        _sleep_poll_with_quote_exit(locals().get("tday", [boot_dt])[-1].date if locals().get("tday") else boot_dt, locals().get("sk") or last_session_key)

    _remove_pid()
    try:
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
    except Exception:
        pass
    _remove_runtime()


def main() -> None:
    _acquire_process_singleton_or_exit()
    path = os.getenv("QQQ_0DTE_LIVE_CONFIG") or os.getenv("QQQ_LIVE_WORKER_CONFIG") or DEFAULT_CONFIG_PATH
    try:
        run_loop(path)
    finally:
        _release_process_singleton()


if __name__ == "__main__":
    main()
