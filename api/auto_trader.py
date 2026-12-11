from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import hashlib
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone, time as dt_time
from typing import Any, Callable, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from api.engine import (
    AnalogForecastRule,
    AnalogForecastInvalidationRule,
    BreakoutRule,
    FixedSizer,
    HardStopRule,
    MeanReversionRule,
    PositionSnapshot,
    RiskPercentSizer,
    ScanContext,
    StrategyCrossRule,
    StrategyPipeline,
    StrategySellRule,
    TakeProfitRule,
    TimeStopRule,
    VolatilitySizer,
)
from api.engine.guards import DailyTradeLimitGuard, ExistingPositionGuard, SymbolCooldownGuard
from mcp_server.backtest_engine import BacktestEngine, Bar
from mcp_server.ml_common import (
    FEATURE_COLUMNS,
    build_ml_feature_frame,
    create_ml_classifier,
    walk_forward_probability_map,
)
from mcp_server.risk_manager import load_config as load_risk_config, trade_value
from mcp_server.strategies import get_strategy, list_strategy_names
from config.notification_settings import resolve_feishu_app_config
from api.services.trade_permissions import resolve_l3_confirmation_token
from api.etf_pair_bar_store import PairBarStore
from api.etf_pair_history_score import PairHistoryScores
from api.etf_pair_shadow import (
    RULE as MTF_RULE,
    ShadowObserver,
    begin_entry_dispatch,
    claim_entry,
    entry_claim_status,
    finish_entry_claim,
    record_candidate,
)
from api.etf_pair_worker import report_pair_progress
from api.etf_pair_portfolio import (
    DEFAULT_PAIR_POOL,
    flatten_pair_symbols,
    normalize_pair_pool,
    run_pair_portfolio_backtest,
)
from dataclasses import asdict, replace
from api.etf_pair_recovery import PairJournal, broker_snapshot, managed_positions, recovery_summary, scope_key, worker_session
from api.etf_pair_trading import (
    PairConfig,
    PairTradingController,
    mtf_proxy_for_pair,
    normalize_pair_trading_config,
    pair_configs_from_pool,
)
from api.perf_metrics import emit_metric
from api.fundamental_strategy_selector import (
    build_fundamental_profiles,
    select_entry_rule,
    snapshot_age_minutes,
)

logger = logging.getLogger(__name__)

_US_OPTION_SYMBOL_RE = re.compile(r"^[A-Z0-9]+[0-9]{6}[CP][0-9]+\.US$")


def _is_us_option_symbol(symbol: str) -> bool:
    """
    识别美股 OCC 期权代码（例如 QQQ260413C610000.US）。
    Auto Trader 仅允许股票交易，不允许期权交易。
    """
    s = str(symbol or "").strip().upper()
    if _US_OPTION_SYMBOL_RE.match(s):
        return True
    if not s.endswith(".US"):
        return False
    core = s[:-3]
    n = len(core)
    for i, ch in enumerate(core):
        if not ch.isdigit():
            continue
        if i + 7 >= n:
            return False
        yy_mm_dd = core[i : i + 6]
        cp = core[i + 6]
        strike = core[i + 7 :]
        return yy_mm_dd.isdigit() and cp in {"C", "P"} and strike.isdigit() and len(strike) > 0
    return False


def _strategy_spec_key(strategy_name: str, params: Optional[dict[str, Any]]) -> str:
    try:
        blob = json.dumps({"s": strategy_name, "p": params or {}}, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = f"{strategy_name}|{params!r}"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _strategy_params_for_scan_context(row: dict[str, Any]) -> Optional[dict[str, Any]]:
    sp = row.get("strategy_params")
    if not isinstance(sp, dict) or not sp:
        return None
    return dict(sp)


def make_feishu_sender(config_path: str) -> Callable[[str], bool]:
    """创建飞书消息发送函数"""
    def send_feishu(text: str) -> bool:
        cfg = resolve_feishu_app_config(config_path)
        try:
            # 每次发送都从配置文件重新加载，避免进程长驻导致 webhook/secret 变更不生效。
            from mcp_server.feishu_bot import load_notification_config
            mgr = load_notification_config()
            results = mgr.send_text(text)
            if any(results.values()):
                return True
        except Exception:
            pass

        # webhook 失败时，回退到飞书应用 chat_id 发送（与定时市场报告链路一致）。
        app_id = str(cfg.get("app_id") or "").strip()
        app_secret = str(cfg.get("app_secret") or "").strip()
        scheduled_chat_id = str(cfg.get("scheduled_chat_id") or "").strip()
        if not (app_id and app_secret and scheduled_chat_id):
            return False
        try:
            import json as _json
            import lark_oapi as lark
            from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody

            client = (
                lark.Client.builder()
                .app_id(app_id)
                .app_secret(app_secret)
                .build()
            )
            req = (
                CreateMessageRequest.builder()
                .receive_id_type("chat_id")
                .request_body(
                    CreateMessageRequestBody.builder()
                    .receive_id(scheduled_chat_id)
                    .msg_type("text")
                    .content(_json.dumps({"text": text}, ensure_ascii=False))
                    .build()
                )
                .build()
            )
            resp = client.im.v1.message.create(req)
            return bool(resp.success())
        except Exception:
            return False
    return send_feishu


# ============================================================
# 半自动 pending 信号落盘 JSON（API 与 Worker 对齐）
# ============================================================
_ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
AUTO_TRADER_SIGNALS_PERSIST_FILE = os.path.join(_ROOT, ".auto_trader_signals.json")
AUTO_TRADER_LEGACY_UNSCOPED_SIGNALS_FILE = os.path.join(_ROOT, ".auto_trader_signals.legacy_unscoped.json")
AUTO_TRADER_SIGNALS_ARCHIVE_FILE = os.path.join(_ROOT, ".auto_trader_signals.archive.json")
AUTO_TRADER_SIGNALS_PERSIST_MAX = max(1, int(os.getenv("AUTO_TRADER_SIGNALS_PERSIST_MAX", "500")))
AUTO_TRADER_SIGNALS_ARCHIVE_MAX = max(1, int(os.getenv("AUTO_TRADER_SIGNALS_ARCHIVE_MAX", "2000")))
AUTO_TRADER_TERMINAL_SIGNAL_KEEP_DAYS = max(1, int(os.getenv("AUTO_TRADER_TERMINAL_SIGNAL_KEEP_DAYS", "14")))
AUTO_TRADER_EXPIRED_PENDING_KEEP_HOURS = max(1, int(os.getenv("AUTO_TRADER_EXPIRED_PENDING_KEEP_HOURS", "24")))
AUTO_TRADER_SCAN_COUNTER_FILE = os.path.join(_ROOT, ".auto_trader_scan_counter.json")
AUTO_TRADER_OPEN_STATE_FILE = os.path.join(_ROOT, ".auto_trader_open_state.json")
AUTO_TRADER_SCOPED_OPEN_STATE_DIR = os.path.join(_ROOT, "data", "auto_trader")
AUTO_TRADER_SCAN_AUDIT_MAX = max(20, int(os.getenv("AUTO_TRADER_SCAN_AUDIT_MAX", "500")))
AUTO_TRADER_MANAGED_POSITION_LEDGER_VERSION = 2
AUTO_TRADER_WORKER_POSITION_LEDGER_VERSION = 1
AUTO_TRADER_WORKER_POSITION_LEDGER_MAX_EVENTS = 1000
_WORKER_POSITION_LEDGER_LOCK = threading.RLock()

# Profiles are intentionally small and explicit.  They are copied into each
# imported position so a later global config change cannot silently rewrite an
# already-adopted position's exit policy.
POSITION_MANAGEMENT_PROFILE_CATALOG: dict[str, dict[str, Any]] = {
    "hard_stop_take_profit": {
        "label": "止损 + 止盈",
        "hard_stop_pct": 6.0,
        "take_profit_pct": 12.0,
        "time_stop_hours": 72,
        "exit_rules": ["hard_stop", "take_profit", "strategy_sell", "time_stop"],
        "rule_priority": ["hard_stop", "take_profit", "strategy_sell", "time_stop"],
    },
    "defensive": {
        "label": "防守型",
        "hard_stop_pct": 4.0,
        "take_profit_pct": 8.0,
        "time_stop_hours": 36,
        "exit_rules": ["hard_stop", "take_profit", "time_stop", "strategy_sell"],
        "rule_priority": ["hard_stop", "take_profit", "time_stop", "strategy_sell"],
    },
    "trend_following": {
        "label": "趋势跟随",
        "hard_stop_pct": 8.0,
        "take_profit_pct": 18.0,
        "time_stop_hours": 120,
        "exit_rules": ["hard_stop", "strategy_sell", "take_profit", "time_stop"],
        "rule_priority": ["hard_stop", "strategy_sell", "take_profit", "time_stop"],
    },
}
_ET = ZoneInfo("America/New_York")
_BJ = ZoneInfo("Asia/Shanghai")


def auto_trader_config_path_for_owner(owner_id: str | None = None, *, root: str | None = None) -> str:
    owner = str(owner_id or "").strip().lower()
    base = root or _ROOT
    if not owner:
        return os.path.join(base, "api", "auto_trader_config.json")
    return os.path.join(base, "data", "auto_trader", owner, "auto_trader_config.json")


def _safe_parse_iso_datetime(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    try:
        return datetime.fromisoformat(str(v))
    except Exception:
        return None


def load_persisted_signals(status: str = "all") -> list[dict[str, Any]]:
    """
    读取 Worker 侧落盘信号，供 API `/auto-trader/signals` 合并返回。
    - status='pending'：过滤已过期 pending
    - status='executed'：包含 executed/simulated
    """
    try:
        if not os.path.exists(AUTO_TRADER_SIGNALS_PERSIST_FILE):
            return []
        raw = open(AUTO_TRADER_SIGNALS_PERSIST_FILE, "r", encoding="utf-8").read()
        if not raw.strip():
            return []
        data = json.loads(raw)
        if not isinstance(data, dict):
            return []
        signals = data.get("signals", [])
        if not isinstance(signals, list):
            return []
    except Exception:
        return []

    now = datetime.now()
    rows: list[dict[str, Any]] = []
    for s in signals:
        if not isinstance(s, dict):
            continue
        st = str(s.get("status", "") or "")
        if status == "all":
            rows.append(s)
            continue
        if status == "executed":
            if st in _visible_order_result_statuses():
                rows.append(s)
            continue
        if status == "pending":
            exp = _safe_parse_iso_datetime(s.get("expires_at"))
            if st == "pending" and (exp is None or now <= exp):
                rows.append(s)
            continue
        if st == status:
            rows.append(s)

    def _sort_key(x: dict[str, Any]) -> str:
        # created_at isoformat 可直接按字符串反向排序
        return str(x.get("created_at") or x.get("updated_at") or "")

    return sorted(rows, key=_sort_key, reverse=True)


def _read_signal_store(path: str = AUTO_TRADER_SIGNALS_PERSIST_FILE) -> dict[str, Any]:
    try:
        if not os.path.exists(path):
            return {"signals": []}
        raw = open(path, "r", encoding="utf-8").read()
        if not raw.strip():
            return {"signals": []}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {"signals": []}
    except Exception:
        return {"signals": []}


def _write_signal_store(path: str, payload: dict[str, Any]) -> None:
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        # Broker SDK responses can contain Decimal/enum values.  Signal
        # persistence is diagnostic state, so preserve those values as text
        # instead of leaving a truncated temporary JSON file.
        json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
        f.write("\n")
    os.replace(tmp, path)


def _signal_has_explicit_account_scope(row: dict[str, Any]) -> bool:
    return bool(
        str(row.get("owner_id") or "").strip()
        and str(row.get("account_id") or "").strip()
        and str(row.get("broker_provider") or "").strip()
    )


def summarize_legacy_unscoped_signals() -> dict[str, Any]:
    data = _read_signal_store()
    rows = data.get("signals", []) if isinstance(data, dict) else []
    if not isinstance(rows, list):
        rows = []
    legacy = [r for r in rows if isinstance(r, dict) and not _signal_has_explicit_account_scope(r)]
    pending_count = 0
    executed_count = 0
    failed_count = 0
    latest_at = None
    symbols: list[str] = []
    ids: list[str] = []
    for row in legacy:
        st = str(row.get("status") or "").strip().lower()
        if st in {"pending", "executing"}:
            pending_count += 1
        elif st in {"executed", "simulated"}:
            executed_count += 1
        elif st == "failed":
            failed_count += 1
        ts = str(row.get("updated_at") or row.get("executed_at") or row.get("created_at") or "").strip()
        if ts and (latest_at is None or ts > latest_at):
            latest_at = ts
        sym = _normalize_symbol(row.get("symbol"))
        if sym and sym not in symbols:
            symbols.append(sym)
        sid = str(row.get("signal_id") or "").strip()
        if sid:
            ids.append(sid)
    return {
        "count": len(legacy),
        "pending_count": pending_count,
        "executed_count": executed_count,
        "failed_count": failed_count,
        "latest_at": latest_at,
        "symbols": symbols[:20],
        "signal_ids": ids[:50],
        "persist_path": AUTO_TRADER_SIGNALS_PERSIST_FILE,
        "archive_path": AUTO_TRADER_LEGACY_UNSCOPED_SIGNALS_FILE,
        "archive_available": len(legacy) > 0,
    }


def archive_legacy_unscoped_signals(reason: str = "manual") -> dict[str, Any]:
    data = _read_signal_store()
    rows = data.get("signals", []) if isinstance(data, dict) else []
    if not isinstance(rows, list):
        rows = []
    legacy: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _signal_has_explicit_account_scope(row):
            kept.append(row)
        else:
            archived_row = dict(row)
            archived_row.setdefault("archived_reason", reason)
            archived_row["archived_at"] = datetime.now().isoformat()
            legacy.append(archived_row)

    if not legacy:
        summary = summarize_legacy_unscoped_signals()
        return {
            "ok": True,
            "archived_count": 0,
            "archived_signal_ids": [],
            "remaining_count": len(kept),
            "legacy": summary,
        }

    archive_data = _read_signal_store(AUTO_TRADER_LEGACY_UNSCOPED_SIGNALS_FILE)
    archive_rows = archive_data.get("signals", []) if isinstance(archive_data, dict) else []
    if not isinstance(archive_rows, list):
        archive_rows = []
    seen_ids = {str(r.get("signal_id") or "").strip() for r in archive_rows if isinstance(r, dict)}
    for row in legacy:
        sid = str(row.get("signal_id") or "").strip()
        if sid and sid in seen_ids:
            continue
        archive_rows.append(row)
        if sid:
            seen_ids.add(sid)

    now = datetime.now().isoformat()
    archive_payload = {
        "updated_at": now,
        "reason": reason,
        "signals": archive_rows[-AUTO_TRADER_SIGNALS_PERSIST_MAX:],
    }
    main_payload = dict(data)
    main_payload["updated_at"] = now
    main_payload["signals"] = kept[-AUTO_TRADER_SIGNALS_PERSIST_MAX:]
    _write_signal_store(AUTO_TRADER_LEGACY_UNSCOPED_SIGNALS_FILE, archive_payload)
    _write_signal_store(AUTO_TRADER_SIGNALS_PERSIST_FILE, main_payload)
    return {
        "ok": True,
        "archived_count": len(legacy),
        "archived_signal_ids": [str(r.get("signal_id") or "").strip() for r in legacy if str(r.get("signal_id") or "").strip()],
        "remaining_count": len(main_payload["signals"]),
        "archive_path": AUTO_TRADER_LEGACY_UNSCOPED_SIGNALS_FILE,
        "persist_path": AUTO_TRADER_SIGNALS_PERSIST_FILE,
        "legacy": summarize_legacy_unscoped_signals(),
    }


def prune_persisted_signals(reason: str = "lifecycle") -> dict[str, Any]:
    data = _read_signal_store(AUTO_TRADER_SIGNALS_PERSIST_FILE)
    rows = data.get("signals", []) if isinstance(data, dict) else []
    if not isinstance(rows, list):
        rows = []
    now = datetime.now()
    kept: list[dict[str, Any]] = []
    archived: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        st = str(row.get("status") or "").strip().lower()
        ts = (
            _safe_parse_iso_datetime(row.get("updated_at"))
            or _safe_parse_iso_datetime(row.get("executed_at"))
            or _safe_parse_iso_datetime(row.get("created_at"))
            or now
        )
        exp = _safe_parse_iso_datetime(row.get("expires_at"))
        archive_reason = ""
        if st == "pending" and exp and now > exp + timedelta(hours=AUTO_TRADER_EXPIRED_PENDING_KEEP_HOURS):
            archive_reason = "expired_pending"
        elif st in _terminal_signal_statuses() and now - ts > timedelta(days=AUTO_TRADER_TERMINAL_SIGNAL_KEEP_DAYS):
            archive_reason = "old_terminal"
        if archive_reason:
            archived_row = dict(row)
            archived_row["archived_at"] = now.isoformat()
            archived_row["archived_reason"] = archive_reason
            archived_row["archive_batch_reason"] = reason
            archived.append(archived_row)
        else:
            kept.append(row)

    if len(kept) > AUTO_TRADER_SIGNALS_PERSIST_MAX:
        kept_sorted = sorted(kept, key=lambda x: str(x.get("created_at") or x.get("updated_at") or ""), reverse=True)
        overflow = kept_sorted[AUTO_TRADER_SIGNALS_PERSIST_MAX:]
        kept = kept_sorted[:AUTO_TRADER_SIGNALS_PERSIST_MAX]
        for row in overflow:
            archived_row = dict(row)
            archived_row["archived_at"] = now.isoformat()
            archived_row["archived_reason"] = "persist_limit_overflow"
            archived_row["archive_batch_reason"] = reason
            archived.append(archived_row)

    if not archived:
        return {"ok": True, "archived_count": 0, "remaining_count": len(kept), "archive_path": AUTO_TRADER_SIGNALS_ARCHIVE_FILE}

    archive_data = _read_signal_store(AUTO_TRADER_SIGNALS_ARCHIVE_FILE)
    archive_rows = archive_data.get("signals", []) if isinstance(archive_data, dict) else []
    if not isinstance(archive_rows, list):
        archive_rows = []
    seen_ids = {str(r.get("signal_id") or "").strip() for r in archive_rows if isinstance(r, dict)}
    for row in archived:
        sid = str(row.get("signal_id") or "").strip()
        if sid and sid in seen_ids:
            continue
        archive_rows.append(row)
        if sid:
            seen_ids.add(sid)
    archive_payload = {
        "updated_at": now.isoformat(),
        "reason": reason,
        "signals": archive_rows[-AUTO_TRADER_SIGNALS_ARCHIVE_MAX:],
    }
    main_payload = {"updated_at": now.isoformat(), "signals": kept}
    _write_signal_store(AUTO_TRADER_SIGNALS_ARCHIVE_FILE, archive_payload)
    _write_signal_store(AUTO_TRADER_SIGNALS_PERSIST_FILE, main_payload)
    return {
        "ok": True,
        "archived_count": len(archived),
        "remaining_count": len(kept),
        "archived_signal_ids": [str(r.get("signal_id") or "").strip() for r in archived if str(r.get("signal_id") or "").strip()],
        "archive_path": AUTO_TRADER_SIGNALS_ARCHIVE_FILE,
    }


def _safe_int(v: Any, default: int = 0) -> int:
    try:
        return int(float(v or 0))
    except Exception:
        return int(default)


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(v or 0)
    except Exception:
        return float(default)


def _normalize_symbol(v: Any) -> str:
    sym = str(v or "").strip().upper()
    if sym.endswith(".HK"):
        code = sym[:-3].strip()
        if code.isdigit():
            return f"{code.zfill(5)}.HK"
    return sym


def _safe_scope_part(value: Any, default: str) -> str:
    raw = str(value or "").strip().lower()
    if not raw:
        raw = default
    safe = re.sub(r"[^a-z0-9_.-]+", "_", raw).strip("._-")
    return safe or default


def _open_state_snapshot_path() -> str:
    owner = _safe_scope_part(_auto_trader_owner_id(), "default")
    account = _safe_scope_part(_auto_trader_account_id(), "default")
    broker = _safe_scope_part(_auto_trader_broker_provider(), "broker")
    if owner == "default" and account == "default" and broker == "broker":
        return AUTO_TRADER_OPEN_STATE_FILE
    return os.path.join(AUTO_TRADER_SCOPED_OPEN_STATE_DIR, owner, "open_state", f"{broker}__{account}.json")


def _risk_state_path() -> str:
    owner = _safe_scope_part(_auto_trader_owner_id(), "default")
    account = _safe_scope_part(_auto_trader_account_id(), "default")
    broker = _safe_scope_part(_auto_trader_broker_provider(), "broker")
    return os.path.join(AUTO_TRADER_SCOPED_OPEN_STATE_DIR, owner, "risk_state", f"{broker}__{account}.json")


def _simulated_positions_path() -> str:
    owner = _safe_scope_part(_auto_trader_owner_id(), "default")
    account = _safe_scope_part(_auto_trader_account_id(), "default")
    broker = _safe_scope_part(_auto_trader_broker_provider(), "broker")
    return os.path.join(AUTO_TRADER_SCOPED_OPEN_STATE_DIR, owner, "simulated_positions", f"{broker}__{account}.json")


def auto_trader_managed_positions_path(
    owner_id: str | None = None,
    account_id: str | None = None,
    broker_provider: str | None = None,
    *,
    root: str | None = None,
) -> str:
    """Account-scoped ledger shared by the API process and stock Worker."""
    owner = _safe_scope_part(owner_id if owner_id is not None else _auto_trader_owner_id(), "default")
    account = _safe_scope_part(account_id if account_id is not None else _auto_trader_account_id(), "default")
    broker = _safe_scope_part(
        broker_provider if broker_provider is not None else _auto_trader_broker_provider(), "broker"
    )
    base = root or _ROOT
    return os.path.join(base, "data", "auto_trader", owner, "managed_positions", f"{broker}__{account}.json")


def auto_trader_worker_positions_path(
    owner_id: str | None = None,
    account_id: str | None = None,
    broker_provider: str | None = None,
    *,
    root: str | None = None,
) -> str:
    """Durable account-scoped ledger for fills created by the stock Worker."""
    owner = _safe_scope_part(owner_id if owner_id is not None else _auto_trader_owner_id(), "default")
    account_raw = str(account_id if account_id is not None else _auto_trader_account_id()).strip().lower()
    account = _safe_scope_part(account_raw, "default")
    if account_raw and account != account_raw:
        account = f"{account}_{hashlib.sha256(account_raw.encode('utf-8')).hexdigest()[:10]}"
    broker = _safe_scope_part(
        broker_provider if broker_provider is not None else _auto_trader_broker_provider(), "broker"
    )
    base = os.path.join(root, "data", "auto_trader") if root else AUTO_TRADER_SCOPED_OPEN_STATE_DIR
    return os.path.join(base, owner, "worker_positions", f"{broker}__{account}.json")


def _load_worker_positions_ledger(path: str) -> dict[str, Any]:
    try:
        if not os.path.isfile(path):
            return {"positions": {}, "fills": {}, "events": []}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("positions"), dict) or not isinstance(data.get("fills"), dict):
            return {"positions": {}, "fills": {}, "events": [], "error": "invalid_worker_ledger"}
        positions = data.get("positions") if isinstance(data.get("positions"), dict) else {}
        fills = data.get("fills") if isinstance(data.get("fills"), dict) else {}
        events = data.get("events") if isinstance(data.get("events"), list) else []
        return {"positions": positions, "fills": fills, "events": events[-AUTO_TRADER_WORKER_POSITION_LEDGER_MAX_EVENTS:]}
    except Exception:
        return {"positions": {}, "fills": {}, "events": [], "error": "worker_ledger_read_failed"}


def _worker_ledger_recorded_buy_symbols(ledger: dict[str, Any]) -> set[str]:
    fills = ledger.get("fills") if isinstance(ledger.get("fills"), dict) else {}
    return {
        _normalize_symbol(row.get("symbol"))
        for row in fills.values()
        if isinstance(row, dict) and row.get("action") == "buy" and _normalize_symbol(row.get("symbol"))
    }


def _save_worker_positions_ledger(
    path: str,
    ledger: dict[str, Any],
    account_context: dict[str, Any] | None = None,
) -> None:
    os.makedirs(os.path.dirname(path) or _ROOT, exist_ok=True)
    payload = {
        "version": AUTO_TRADER_WORKER_POSITION_LEDGER_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        **(account_context if isinstance(account_context, dict) else _auto_trader_account_context()),
        "positions": ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {},
        "fills": ledger.get("fills") if isinstance(ledger.get("fills"), dict) else {},
        "events": (ledger.get("events") if isinstance(ledger.get("events"), list) else [])[-AUTO_TRADER_WORKER_POSITION_LEDGER_MAX_EVENTS:],
    }
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _worker_signal_fill_quantity(signal: dict[str, Any]) -> float:
    """Return cumulative broker-filled quantity, never requested quantity."""
    if not isinstance(signal, dict):
        return 0.0
    raw = signal.get("filled_quantity")
    if raw not in (None, ""):
        return max(0.0, _safe_float(raw, 0.0))
    status = str(signal.get("status") or "").strip().lower()
    order_id = str(signal.get("order_id") or "").strip()
    order_status = AutoTraderService._broker_terminal_status(signal.get("order_status"))
    if status == "simulated" or (status == "executed" and (not order_id or order_status == "filled")):
        return max(0.0, _safe_float(signal.get("quantity") or signal.get("submitted_quantity"), 0.0))
    return 0.0


def record_worker_position_fill(signal: dict[str, Any]) -> dict[str, Any]:
    """Apply a Worker signal's newly observed cumulative fill to its ledger.

    The per-signal cumulative quantity makes repeated broker polling idempotent
    and allows partial fills to be applied incrementally after a restart.
    """
    if not isinstance(signal, dict):
        return {"ok": False, "reason": "invalid_signal"}
    if str(signal.get("status") or "").strip().lower() == "simulated":
        return {"ok": False, "reason": "simulated_signal"}
    management = signal.get("position_management") if isinstance(signal.get("position_management"), dict) else {}
    if str(management.get("source") or "") == "external_adopted":
        return {"ok": False, "reason": "external_position"}
    symbol = _normalize_symbol(signal.get("symbol"))
    action = str(signal.get("action") or "").strip().lower()
    signal_id = str(signal.get("signal_id") or "").strip()
    order_id = str(signal.get("order_id") or "").strip()
    cumulative = _worker_signal_fill_quantity(signal)
    if not symbol or _is_us_option_symbol(symbol) or action not in {"buy", "sell"} or not signal_id or cumulative <= 0:
        return {"ok": False, "reason": "no_fill"}
    context = _auto_trader_account_context()
    if any(
        str(signal.get(key) or "").strip().lower() != str(context.get(key) or "").strip().lower()
        for key in ("owner_id", "account_id", "broker_provider")
        if context.get(key)
    ):
        return {"ok": False, "reason": "account_context_mismatch"}
    path = auto_trader_worker_positions_path()
    with _WORKER_POSITION_LEDGER_LOCK:
        ledger = _load_worker_positions_ledger(path)
        if ledger.get("error"):
            logger.error("Worker position ledger unavailable: %s (%s)", path, ledger["error"])
            return {"ok": False, "reason": ledger["error"], "path": path}
        positions = ledger.setdefault("positions", {})
        fills = ledger.setdefault("fills", {})
        fill_key = signal_id
        if order_id:
            for key, existing in fills.items():
                if (
                    isinstance(existing, dict)
                    and str(existing.get("order_id") or "").strip() == order_id
                    and _normalize_symbol(existing.get("symbol")) == symbol
                    and existing.get("action") == action
                ):
                    fill_key = key
                    break
        previous_fill = fills.get(fill_key) if isinstance(fills.get(fill_key), dict) else {}
        previous_cumulative = max(0.0, _safe_float(previous_fill.get("filled_quantity"), 0.0))
        if cumulative <= previous_cumulative + 1e-9:
            return {"ok": True, "changed": False, "reason": "already_recorded", "quantity": 0.0, "path": path}
        delta = cumulative - previous_cumulative
        fill_price = max(0.0, _safe_float(signal.get("avg_fill_price") or signal.get("suggested_price"), 0.0))
        previous_price = max(0.0, _safe_float(previous_fill.get("average_fill_price"), 0.0))
        delta_price = max(0.0, (cumulative * fill_price - previous_cumulative * previous_price) / delta) if fill_price > 0 else 0.0
        now = datetime.now(timezone.utc).isoformat()
        row = positions.get(symbol) if isinstance(positions.get(symbol), dict) else {}
        before_qty = max(0.0, _safe_float(row.get("quantity"), 0.0))
        before_cost = max(0.0, _safe_float(row.get("cost_price"), 0.0))
        if action == "buy":
            after_qty = before_qty + delta
            after_cost = (
                ((before_qty * before_cost) + (delta * delta_price)) / after_qty
                if after_qty > 0 and (before_cost > 0 or delta_price > 0)
                else before_cost or delta_price
            )
            row = {
                **row,
                "symbol": symbol,
                "quantity": round(after_qty, 6),
                "cost_price": round(after_cost, 6),
                "source": "worker",
                "opened_at": row.get("opened_at") or signal.get("executed_at") or signal.get("created_at") or now,
                "updated_at": now,
                "last_buy_signal_id": signal_id,
                "last_buy_order_id": signal.get("order_id"),
                "strategy": signal.get("strategy"),
                "strategy_label": signal.get("strategy_label"),
                "strategy_params": deepcopy(signal.get("strategy_params") or {}) if isinstance(signal.get("strategy_params"), dict) else {},
                "strategy_score": signal.get("strategy_score"),
                **_auto_trader_account_context(),
            }
            positions[symbol] = row
        else:
            after_qty = max(0.0, before_qty - delta)
            if after_qty <= 0:
                positions.pop(symbol, None)
            else:
                row = {**row, "quantity": round(after_qty, 6), "updated_at": now, **_auto_trader_account_context()}
                positions[symbol] = row
        fills[fill_key] = {
            **previous_fill,
            "signal_id": previous_fill.get("signal_id") or signal_id,
            "symbol": symbol,
            "action": action,
            "filled_quantity": round(cumulative, 6),
            "order_id": order_id or None,
            "last_delta": round(delta, 6),
            "last_fill_price": fill_price or None,
            "average_fill_price": fill_price or None,
            "updated_at": now,
            **_auto_trader_account_context(),
        }
        events = ledger.setdefault("events", [])
        events.append({
            "event": "worker_position_fill",
            "at": now,
            "symbol": symbol,
            "action": action,
            "signal_id": signal_id,
            "order_id": signal.get("order_id"),
            "filled_quantity": round(delta, 6),
            "cumulative_filled_quantity": round(cumulative, 6),
            "quantity_before": round(before_qty, 6),
            "quantity_after": round(after_qty, 6),
            "fill_price": delta_price or None,
            **_auto_trader_account_context(),
        })
        try:
            _save_worker_positions_ledger(path, ledger)
        except Exception:
            logger.exception("failed to persist Worker position fill for %s", signal_id)
            return {"ok": False, "reason": "ledger_write_failed", "path": path}
        return {
            "ok": True,
            "changed": True,
            "symbol": symbol,
            "action": action,
            "quantity": round(delta, 6),
            "position_quantity": round(after_qty, 6),
            "path": path,
        }


def _load_managed_positions_ledger(path: str) -> dict[str, Any]:
    try:
        if not os.path.isfile(path):
            return {"positions": {}, "events": []}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"positions": {}, "events": []}
        positions = data.get("positions") if isinstance(data.get("positions"), dict) else {}
        events = data.get("events") if isinstance(data.get("events"), list) else []
        return {"positions": positions, "events": events[-500:]}
    except Exception:
        return {"positions": {}, "events": []}


def _save_managed_positions_ledger(
    path: str,
    ledger: dict[str, Any],
    account_context: dict[str, Any] | None = None,
) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        payload = {
            "version": AUTO_TRADER_MANAGED_POSITION_LEDGER_VERSION,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            **(account_context if isinstance(account_context, dict) else _auto_trader_account_context()),
            "positions": ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {},
            "events": (ledger.get("events") if isinstance(ledger.get("events"), list) else [])[-500:],
        }
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        pass


def _position_management_profile(profile_id: Any, fallback: str = "hard_stop_take_profit") -> tuple[str, dict[str, Any]]:
    key = str(profile_id or fallback).strip().lower()
    if key not in POSITION_MANAGEMENT_PROFILE_CATALOG:
        key = fallback if fallback in POSITION_MANAGEMENT_PROFILE_CATALOG else "hard_stop_take_profit"
    return key, deepcopy(POSITION_MANAGEMENT_PROFILE_CATALOG[key])


def _external_managed_positions() -> dict[str, dict[str, Any]]:
    """Read the account-scoped adoption ledger without touching broker state."""
    path = auto_trader_managed_positions_path()
    ledger = _load_managed_positions_ledger(path)
    positions = ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {}
    return {
        _normalize_symbol(symbol): dict(row)
        for symbol, row in positions.items()
        if _normalize_symbol(symbol) and isinstance(row, dict) and _safe_float(row.get("quantity"), 0.0) > 0
    }


def _record_external_position_event(event: str, symbol: str, **extra: Any) -> None:
    try:
        path = auto_trader_managed_positions_path()
        ledger = _load_managed_positions_ledger(path)
        events = ledger.setdefault("events", [])
        events.append({
            "event": str(event or "managed_position_event"),
            "at": datetime.now(timezone.utc).isoformat(),
            "symbol": _normalize_symbol(symbol),
            **_auto_trader_account_context(),
            **extra,
        })
        _save_managed_positions_ledger(path, ledger)
    except Exception:
        logger.exception("failed to record external position event")


def _apply_external_position_sell(symbol: str, quantity: int, *, signal_id: str | None = None, order_id: str | None = None) -> None:
    """Reduce/delete an adopted lot after a verified filled sell."""
    try:
        path = auto_trader_managed_positions_path()
        ledger = _load_managed_positions_ledger(path)
        positions = ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {}
        key = _normalize_symbol(symbol)
        row = positions.get(key)
        if not isinstance(row, dict):
            return
        before = max(0.0, _safe_float(row.get("quantity"), 0.0))
        filled = max(0.0, _safe_float(quantity, 0.0))
        after = max(0.0, before - filled)
        if after <= 0:
            positions.pop(key, None)
        else:
            row["quantity"] = after
            row["updated_at"] = datetime.now(timezone.utc).isoformat()
            positions[key] = row
        events = ledger.setdefault("events", [])
        events.append({
            "event": "managed_position_exit_filled",
            "at": datetime.now(timezone.utc).isoformat(),
            "symbol": key,
            "requested_quantity": filled,
            "quantity_before": before,
            "quantity_after": after,
            "signal_id": signal_id,
            "order_id": order_id,
            **_auto_trader_account_context(),
        })
        _save_managed_positions_ledger(path, ledger)
    except Exception:
        logger.exception("failed to update external managed position after sell")


def auto_trader_scan_audit_path(
    owner_id: str | None = None,
    account_id: str | None = None,
    broker_provider: str | None = None,
) -> str:
    """Return the account-scoped scan audit path without exposing signal state."""
    owner = _safe_scope_part(owner_id if owner_id is not None else _auto_trader_owner_id(), "default")
    account = _safe_scope_part(account_id if account_id is not None else _auto_trader_account_id(), "default")
    broker = _safe_scope_part(
        broker_provider if broker_provider is not None else _auto_trader_broker_provider(), "broker"
    )
    return os.path.join(AUTO_TRADER_SCOPED_OPEN_STATE_DIR, owner, "scan_audit", f"{broker}__{account}.json")


def load_latest_scan_audit(
    owner_id: str | None = None,
    account_id: str | None = None,
    broker_provider: str | None = None,
) -> dict[str, Any]:
    """Read the last completed scan summary for status recovery after a Worker restart."""
    path = auto_trader_scan_audit_path(owner_id, account_id, broker_provider)
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        rows = payload.get("scans") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return {}
        for row in reversed(rows):
            if isinstance(row, dict):
                return dict(row)
    except Exception:
        pass
    return {}


def load_latest_scan_audits_by_market(
    owner_id: str | None = None,
    account_id: str | None = None,
    broker_provider: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read the newest persisted scan row for each market channel."""
    path = auto_trader_scan_audit_path(owner_id, account_id, broker_provider)
    out: dict[str, dict[str, Any]] = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        rows = payload.get("scans") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return out
        for row in reversed(rows):
            if not isinstance(row, dict):
                continue
            market = str(row.get("scan_round_market") or "").strip().lower()
            if market in {"us", "hk", "cn"} and market not in out:
                out[market] = dict(row)
    except Exception:
        return {}
    return out


def _load_open_state_snapshot(path: str | None = None) -> dict[str, Any]:
    target = path or _open_state_snapshot_path()
    try:
        if not os.path.exists(target):
            return {}
        raw = open(target, "r", encoding="utf-8").read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_open_state_snapshot(payload: dict[str, Any], path: str | None = None) -> None:
    target = path or _open_state_snapshot_path()
    try:
        os.makedirs(os.path.dirname(target) or _ROOT, exist_ok=True)
        tmp = f"{target}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, target)
    except Exception:
        pass


def _remove_open_state_snapshot(path: str | None = None) -> None:
    target = path or _open_state_snapshot_path()
    try:
        if os.path.exists(target):
            os.remove(target)
    except Exception:
        pass


def _auto_trader_owner_id() -> str:
    return str(os.getenv("AUTO_TRADER_OWNER_ID") or os.getenv("X_MT_LOCAL_OWNER") or "").strip().lower()


def _auto_trader_account_id() -> str:
    return str(os.getenv("AUTO_TRADER_ACCOUNT_ID") or "").strip()


def _auto_trader_broker_provider() -> str:
    return str(os.getenv("AUTO_TRADER_BROKER_PROVIDER") or "").strip().lower()


def _auto_trader_config_path() -> str:
    env_path = str(os.getenv("AUTO_TRADER_CONFIG_PATH") or "").strip()
    if env_path:
        return env_path
    return auto_trader_config_path_for_owner(_auto_trader_owner_id())


def _auto_trader_account_context() -> dict[str, Any]:
    return {
        "owner_id": _auto_trader_owner_id() or None,
        "account_id": _auto_trader_account_id() or None,
        "broker_provider": _auto_trader_broker_provider() or None,
    }


def _extract_open_positions_from_signals(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    latest_by_symbol: dict[str, dict[str, Any]] = {}
    current_account_id = _auto_trader_account_id()
    current_broker_provider = _auto_trader_broker_provider()
    sorted_rows = sorted(
        [r for r in rows if isinstance(r, dict)],
        key=lambda x: str(x.get("executed_at") or x.get("updated_at") or x.get("created_at") or ""),
    )
    for row in sorted_rows:
        row_owner_id = str(row.get("owner_id") or "").strip().lower()
        current_owner_id = _auto_trader_owner_id()
        if current_owner_id and (not row_owner_id or row_owner_id != current_owner_id):
            continue
        row_account_id = str(row.get("account_id") or "").strip()
        if current_account_id and (not row_account_id or row_account_id != current_account_id):
            continue
        row_broker_provider = str(row.get("broker_provider") or "").strip().lower()
        if current_broker_provider and (not row_broker_provider or row_broker_provider != current_broker_provider):
            continue
        symbol = _normalize_symbol(row.get("symbol"))
        action = str(row.get("action") or "").strip().lower()
        status = str(row.get("status") or "").strip().lower()
        if not symbol or action not in {"buy", "sell"} or status not in {"executed", "simulated"}:
            continue
        qty = max(0, _safe_int(row.get("quantity"), 0))
        if qty <= 0:
            continue
        if action == "buy":
            latest_by_symbol[symbol] = dict(row)
        else:
            latest_by_symbol.pop(symbol, None)
    return latest_by_symbol


def _terminal_signal_statuses() -> set[str]:
    return {"executed", "simulated", "failed", "cancelled", "reviewed", "ignored", "expired"}


def _visible_order_result_statuses() -> set[str]:
    return _terminal_signal_statuses() | {"submitted", "partially_filled", "submission_unknown", "position_mismatch"}

class AutoTraderService:
    """全自动交易服务: screen -> score -> signal -> execute (with risk control)."""

    def __init__(
        self,
        fetch_bars: Callable[[str, int, str], list[Any]],
        quote_last: Callable[[str], Optional[dict[str, float]]],
        send_feishu: Callable[[str], bool],
        execute_trade: Callable[..., dict[str, Any]],
        get_positions: Callable[[], dict[str, Any]],
        get_account: Callable[[], dict[str, Any]],
        get_lot_size: Optional[Callable[[str], int]] = None,
        config_path: Optional[str] = None,
        get_order_status: Optional[Callable[[str], dict[str, Any]]] = None,
        get_active_orders: Optional[Callable[[], dict[str, Any]]] = None,
        signal_store_writable: bool = True,
        pair_bar_store: PairBarStore | None = None,
        scan_audit_context: Optional[Callable[[], dict[str, Any]]] = None,
        account_context: Optional[Callable[[], dict[str, Any]]] = None,
    ):
        self._fetch_bars = fetch_bars
        self._quote_last = quote_last
        self._send_feishu = send_feishu
        self._execute_trade = execute_trade
        self._get_positions = get_positions
        self._get_account = get_account
        self._get_lot_size = get_lot_size
        self._get_order_status = get_order_status
        self._get_active_orders = get_active_orders
        self._signal_store_writable = bool(signal_store_writable)
        self._risk_state_writable = bool(signal_store_writable)
        self._scan_audit_context = scan_audit_context
        self._account_context_provider = account_context
        self._pair_journal = PairJournal()
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._config_path = config_path or os.path.join(os.path.dirname(__file__), "auto_trader_config.json")
        self._backup_path = self._config_path.replace(".json", ".backups.json")
        self._max_backups = 10

        self._default_config: dict[str, Any] = {
            "enabled": False,
            "market": "us",
            "enabled_markets": [],
            "market_configs": {},
            "active_template": "custom",
            "pair_mode": False,
            "pair_mode_allow_auto_execute": False,  # 高级开关：允许ETF配对模式下全自动执行
            "pair_trading": normalize_pair_trading_config({}),
            "interval_seconds": 300,
            "top_n": 8,
            "kline": "1d",
            "backtest_days": 120,
            "signal_bars_days": 90,
            "order_quantity": 100,
            "dry_run_mode": True,  # 只读演练：生成信号但不下单
            "entry_rule": "strategy_cross",
            "fundamental_auto_max_age_minutes": 1440,
            "fundamental_auto_growth_threshold": 0.65,
            "fundamental_auto_value_threshold": 0.65,
            "fundamental_strategy_profiles": {},
            "breakout_lookback_bars": 20,
            "breakout_volume_ratio": 1.2,
            "mean_reversion_rsi_threshold": 35.0,
            "mean_reversion_deviation_pct": 2.0,
            "analog_forecast": {
                "history_days": 750,
                "observation_minutes": 30,
                "forecast_horizons_minutes": [30, 60],
                "top_k": 20,
                "min_candidate_days": 20,
                "min_prob_up": 0.62,
                "min_analog_agreement": 0.60,
                "min_expected_return_bps": 25.0,
                "session_mode": "rth",
                "min_distance_score": 0.0,
                "min_effective_sample_size": 0.0,
                "require_horizon_agreement": False,
                "signal_mode": "strict",
                "min_signal_score": 0.65,
                "use_vwap_filter": True,
            },
            "exit_rules": ["hard_stop", "take_profit", "strategy_sell"],
            "rule_priority": ["hard_stop", "take_profit", "strategy_sell", "time_stop"],
            "hard_stop_pct": 6.0,
            "take_profit_pct": 12.0,
            "time_stop_hours": 72,
            "sizer": {"type": "fixed", "quantity": 100, "risk_pct": 0.01, "target_vol_pct": 0.02},
            "cost_model": {"commission_bps": 3, "slippage_bps": 5},
            "auto_execute": False,  # 全自动执行开关
            "auto_sell_enabled": False,  # 自动卖出开关（默认关闭，避免误触发）
            # 外部/手工股票仓位托管：默认关闭，启用后仍仅允许退出方向。
            "position_management": {
                "enabled": False,
                "allow_import": False,
                "mode": "exit_only",
                "execution_enabled": False,
                "replay_enabled": True,
                "default_profile": "hard_stop_take_profit",
                "require_manual_confirm": True,
                "block_new_entries_same_symbol": True,
                "max_imported_positions": 10,
                "max_imported_notional": 0.0,
            },
            "sell_full_position": True,  # 卖出时默认清仓
            "sell_order_quantity": 100,  # 非清仓模式下每次卖出股数
            "sell_strategy_scope": "original_or_risk_exit",  # original_or_risk_exit | current_best_strategy
            "signal_relaxed_mode": False,  # False=仅新触发信号；True=当前为buy即可触发
            "auto_prune_invalid_symbols": True,  # 自动剔除无效代码
            "observer_mode_enabled": True,  # 观察模式提示开关
            "observer_no_signal_rounds": 3,  # 连续N轮无信号后提醒
            "same_symbol_cooldown_minutes": 30,  # 同标的连续下单冷却
            "same_symbol_max_trades_per_day": 1,  # 同标的当日最多自动下单次数
            "same_symbol_max_sells_per_day": 1,  # 同标的当日最多自动卖出次数
            "avoid_add_to_existing_position": True,  # 已有持仓时不自动加仓
            "max_daily_trades": 5,  # 每日最大交易次数
            "daily_loss_circuit_enabled": True,  # 日损失熔断开关
            "daily_loss_limit_pct": 0.03,  # 日损失熔断阈值（相对日初权益）
            "consecutive_loss_stop_enabled": True,  # 连续亏损停机开关
            "consecutive_loss_stop_count": 3,  # 连续亏损达到 N 次自动停机
            "max_position_value": 50000,  # 单个持仓最大市值
            "max_total_exposure": 0.5,  # 总仓位上限 (50%)
            "min_cash_ratio": 0.3,  # 最小现金比例 (30%)
            "same_direction_max_new_orders_per_scan": 2,  # 单轮同方向（买入）最多新单数
            "max_concurrent_long_positions": 8,  # 最多同时持有的多头标的数
            "ml_filter_enabled": False,
            "ml_model_type": "logreg",  # logreg | random_forest | gbdt
            "ml_threshold": 0.60,
            "ml_horizon_days": 5,
            "ml_train_ratio": 0.70,
            "ml_walk_forward_windows": 4,
            "ml_filter_cache_minutes": 15,
            "research_allocation_enabled": False,
            "research_allocation_max_age_minutes": 0,
            "research_allocation_notional_scale": 1.0,
            "research_tradingagents_weight": 0.25,
            # 为 True 时，扫描评分会并入策略参数矩阵结果中 matrix_score 排名前 3 的变体（含 strategy_params）
            "merge_strategy_matrix_top3": False,
            "strategies": list_strategy_names(),
            "pair_pool": dict(DEFAULT_PAIR_POOL),
            "universe": {
                "us": [
                    "NVDA.US",
                    "GOOGL.US",
                    "GOOG.US",
                    "AAPL.US",
                    "MSFT.US",
                    "AMZN.US",
                    "AVGO.US",
                    "META.US",
                    "TSLA.US",
                    "WMT.US",
                    "MU.US",
                    "AMD.US",
                    "ASML.US",
                    "INTC.US",
                    "COST.US",
                    "NFLX.US",
                    "CSCO.US",
                    "LRCX.US",
                    "PLTR.US",
                    "AMAT.US",
                    "TXN.US",
                    "KLAC.US",
                    "LIN.US",
                    "ARM.US",
                    "PEP.US",
                    "QCOM.US",
                    "TMUS.US",
                    "ADI.US",
                    "SNDK.US",
                    "AMGN.US",
                    "STX.US",
                    "APP.US",
                    "GILD.US",
                    "ISRG.US",
                    "PANW.US",
                    "WDC.US",
                    "SHOP.US",
                    "PDD.US",
                    "MRVL.US",
                    "HON.US",
                    "BKNG.US",
                    "CRWD.US",
                    "SBUX.US",
                    "INTU.US",
                    "VRTX.US",
                    "ADBE.US",
                    "CDNS.US",
                    "CEG.US",
                    "SNPS.US",
                    "MELI.US",
                    "CMCSA.US",
                    "MAR.US",
                    "ADP.US",
                    "ABNB.US",
                    "CSX.US",
                    "ORLY.US",
                    "FTNT.US",
                    "MDLZ.US",
                    "MPWR.US",
                    "DASH.US",
                    "REGN.US",
                    "MNST.US",
                    "NXPI.US",
                    "ROST.US",
                    "AEP.US",
                    "CTAS.US",
                    "WBD.US",
                    "DDOG.US",
                    "BKR.US",
                    "MSTR.US",
                    "PCAR.US",
                    "MCHP.US",
                    "FANG.US",
                    "ADSK.US",
                    "FAST.US",
                    "FER.US",
                    "EA.US",
                    "XEL.US",
                    "EXC.US",
                    "IDXX.US",
                    "CCEP.US",
                    "TTWO.US",
                    "ODFL.US",
                    "PYPL.US",
                    "TRI.US",
                    "ALNY.US",
                    "KDP.US",
                    "ROP.US",
                    "AXON.US",
                    "PAYX.US",
                    "WDAY.US",
                    "CPRT.US",
                    "KHC.US",
                    "GEHC.US",
                    "CTSH.US",
                    "ZS.US",
                    "DXCM.US",
                    "VRSK.US",
                    "INSM.US",
                    "CHTR.US",
                ],
                "hk": [
                    "00001.HK",
                    "00002.HK",
                    "00006.HK",
                    "00016.HK",
                    "00019.HK",
                    "00027.HK",
                    "00175.HK",
                    "00386.HK",
                    "00388.HK",
                    "00688.HK",
                    "00700.HK",
                    "00728.HK",
                    "00762.HK",
                    "00857.HK",
                    "00883.HK",
                    "00939.HK",
                    "00941.HK",
                    "01024.HK",
                    "01088.HK",
                    "01093.HK",
                    "01109.HK",
                    "01177.HK",
                    "01211.HK",
                    "01288.HK",
                    "01299.HK",
                    "01336.HK",
                    "01398.HK",
                    "01787.HK",
                    "01801.HK",
                    "01810.HK",
                    "01928.HK",
                    "02020.HK",
                    "02202.HK",
                    "02269.HK",
                    "02318.HK",
                    "02319.HK",
                    "02328.HK",
                    "02628.HK",
                    "02899.HK",
                    "03690.HK",
                    "03968.HK",
                    "03988.HK",
                    "06618.HK",
                    "06690.HK",
                    "09618.HK",
                    "09633.HK",
                    "09866.HK",
                    "09888.HK",
                    "09988.HK",
                    "09999.HK",
                ],
                "cn": [
                    "000333.SZ",
                    "000568.SZ",
                    "000651.SZ",
                    "000858.SZ",
                    "002475.SZ",
                    "002594.SZ",
                    "300014.SZ",
                    "300015.SZ",
                    "300033.SZ",
                    "300059.SZ",
                    "300122.SZ",
                    "300124.SZ",
                    "300223.SZ",
                    "300274.SZ",
                    "300308.SZ",
                    "300316.SZ",
                    "300347.SZ",
                    "300394.SZ",
                    "300408.SZ",
                    "300418.SZ",
                    "300433.SZ",
                    "300450.SZ",
                    "300454.SZ",
                    "300474.SZ",
                    "300476.SZ",
                    "300496.SZ",
                    "300498.SZ",
                    "300502.SZ",
                    "300628.SZ",
                    "300661.SZ",
                    "300750.SZ",
                    "300751.SZ",
                    "300760.SZ",
                    "300782.SZ",
                    "300896.SZ",
                    "300979.SZ",
                    "600030.SH",
                    "600036.SH",
                    "600276.SH",
                    "600519.SH",
                    "600809.SH",
                    "600900.SH",
                    "601012.SH",
                    "601088.SH",
                    "601166.SH",
                    "601318.SH",
                    "601899.SH",
                    "688012.SH",
                    "688256.SH",
                    "688981.SH",
                ],
            },
        }
        self._config: dict[str, Any] = self._load_or_default_config()
        self._pair_trading_controller = PairTradingController()
        self._restore_pair_trading_state()
        self._pipeline = self._make_pipeline(self._config)
        self._fundamental_profiles: dict[str, dict[str, Any]] = {}
        self._fundamental_selection_meta: dict[str, Any] = {
            "enabled": False,
            "source": "disabled",
            "profile_count": 0,
        }
        self._last_scan_at: Optional[str] = None
        self._last_scan_summary: dict[str, Any] = {}
        # 定时调度线程（_loop）专用：与手动触发扫描区分，便于 runtime 判断是否卡死或连续失败
        self._scheduler_scan_in_progress: bool = False
        self._scheduler_scan_started_at: Optional[str] = None
        self._scheduler_scan_finished_at: Optional[str] = None
        self._scheduler_last_error: Optional[str] = None
        self._last_market_scan_monotonic: dict[str, float] = {}
        self._last_scan_summary_by_market: dict[str, dict[str, Any]] = {}
        self._signals: dict[str, dict[str, Any]] = {}
        self._executed_trades: list[dict[str, Any]] = []  # 记录已执行的交易
        self._ml_filter_cache: dict[str, dict[str, Any]] = {}
        self._daily_trade_count: int = 0
        self._last_trade_date: str = ""
        self._daily_start_equity: Optional[float] = None
        self._daily_last_equity: Optional[float] = None
        self._daily_loss_pct: float = 0.0
        self._daily_loss_circuit_triggered: bool = False
        self._daily_loss_circuit_reason: str = ""
        self._daily_loss_circuit_at: Optional[str] = None
        self._consecutive_loss_count: int = 0
        self._consecutive_loss_stop_triggered: bool = False
        self._consecutive_loss_stop_reason: str = ""
        self._consecutive_loss_stop_at: Optional[str] = None
        self._last_trade_pnl_estimate: Optional[float] = None
        self._risk_state_restored: bool = False
        self._consecutive_no_signal_rounds: int = 0
        self._last_observer_hint_round: int = 0
        self._last_observer_push_at: Optional[str] = None
        self._research_scan_ctx: Optional[dict[str, Any]] = None
        self._last_research_allocation_ctx: Optional[dict[str, Any]] = None
        self._restored_open_positions: list[dict[str, Any]] = []
        self._restored_open_positions_meta: Optional[dict[str, Any]] = None
        self._simulated_positions: list[dict[str, Any]] = []
        self._positions_available: bool = True
        self._positions_unavailable_reason: str = ""
        self._pair_history_scores = PairHistoryScores()
        self._pair_shadow = ShadowObserver()
        self._pair_bar_store = pair_bar_store
        # 单轮扫描内复用 K 线，减少重启后的首轮重复拉取耗时。
        self._scan_bars_cache: dict[tuple[str, int, str], list[Bar]] = {}
        self._scan_bars_cache_lock = threading.RLock()
        self._scan_active_orders_cache: Optional[dict[str, Any]] = None
        self._scan_round_reset_key_by_market: dict[str, str] = {"us": "", "hk": "", "cn": ""}
        self._scan_round_in_day_by_market: dict[str, int] = {"us": 0, "hk": 0, "cn": 0}
        self._restore_risk_state_on_boot()
        self._restore_signals_on_boot()
        self._restore_trade_history_from_signals()
        self._restore_scan_counter_on_boot()
        self._restore_simulated_positions_on_boot()
        self._restore_open_positions_on_boot()
        if self._signal_store_writable:
            prior_scan = load_latest_scan_audit()
            if prior_scan:
                self._last_scan_summary = prior_scan
                self._last_scan_at = str(prior_scan.get("scan_time") or "") or None
                prior_market = self._normalize_market_name(prior_scan.get("scan_round_market"))
                if prior_market:
                    self._last_scan_summary_by_market[prior_market] = dict(prior_scan)
            self._last_scan_summary_by_market.update(load_latest_scan_audits_by_market())
            if self._last_scan_summary_by_market:
                latest_market = max(
                    self._last_scan_summary_by_market,
                    key=lambda market: str(self._last_scan_summary_by_market[market].get("scan_time") or ""),
                )
                self._last_scan_summary = dict(self._last_scan_summary_by_market[latest_market])
                self._last_scan_at = str(self._last_scan_summary.get("scan_time") or "") or self._last_scan_at

        self._strategy_templates: dict[str, dict[str, Any]] = {
            "trend": {
                "label": "趋势",
                "description": "偏趋势跟随，仓位相对积极。",
                "entry_rule": "breakout",
                "breakout_lookback_bars": 20,
                "breakout_volume_ratio": 1.2,
                "exit_rules": ["hard_stop", "take_profit", "strategy_sell"],
                "rule_priority": ["hard_stop", "take_profit", "strategy_sell", "time_stop"],
                "hard_stop_pct": 7.0,
                "take_profit_pct": 18.0,
                "time_stop_hours": 96,
                "sell_strategy_scope": "original_or_risk_exit",
                "sizer": {"type": "risk_percent", "quantity": 100, "risk_pct": 0.015, "target_vol_pct": 0.02},
                "cost_model": {"commission_bps": 3, "slippage_bps": 6},
            },
            "mean_reversion": {
                "label": "均值回归",
                "description": "偏短线回归，止盈止损更紧。",
                "entry_rule": "mean_reversion",
                "mean_reversion_rsi_threshold": 35.0,
                "mean_reversion_deviation_pct": 2.0,
                "exit_rules": ["hard_stop", "take_profit", "time_stop", "strategy_sell"],
                "rule_priority": ["hard_stop", "take_profit", "time_stop", "strategy_sell"],
                "hard_stop_pct": 4.0,
                "take_profit_pct": 8.0,
                "time_stop_hours": 36,
                "sell_strategy_scope": "original_or_risk_exit",
                "sizer": {"type": "fixed", "quantity": 100, "risk_pct": 0.01, "target_vol_pct": 0.02},
                "cost_model": {"commission_bps": 3, "slippage_bps": 4},
            },
            "analog_forecast": {
                "label": "历史相似日",
                "description": "使用当前盘中走势与历史相似交易日的后续分布生成入场信号。",
                "entry_rule": "analog_forecast",
                "analog_forecast": {
                    "history_days": 750,
                    "observation_minutes": 30,
                    "forecast_horizons_minutes": [30, 60],
                    "top_k": 20,
                    "min_candidate_days": 20,
                    "min_prob_up": 0.62,
                    "min_analog_agreement": 0.60,
                    "min_expected_return_bps": 25.0,
                    "use_vwap_filter": True,
                },
                "exit_rules": ["hard_stop", "take_profit", "analog_forecast_invalidated", "time_stop"],
                "rule_priority": ["hard_stop", "take_profit", "analog_forecast_invalidated", "time_stop"],
                "hard_stop_pct": 1.5,
                "take_profit_pct": 2.5,
                "time_stop_hours": 3,
                "sell_strategy_scope": "original_or_risk_exit",
                "sizer": {"type": "risk_percent", "quantity": 100, "risk_pct": 0.003, "target_vol_pct": 0.02},
                "cost_model": {"commission_bps": 3, "slippage_bps": 5},
            },
            "defensive": {
                "label": "防守",
                "description": "偏保守，控制回撤优先。",
                "entry_rule": "strategy_cross",
                "exit_rules": ["hard_stop", "time_stop", "strategy_sell", "take_profit"],
                "rule_priority": ["hard_stop", "time_stop", "strategy_sell", "take_profit"],
                "hard_stop_pct": 3.0,
                "take_profit_pct": 10.0,
                "time_stop_hours": 48,
                "sell_strategy_scope": "original_or_risk_exit",
                "sizer": {"type": "volatility", "quantity": 100, "risk_pct": 0.008, "target_vol_pct": 0.012},
                "cost_model": {"commission_bps": 3, "slippage_bps": 5},
            },
        }

    def _normalize_symbols(self, symbols: list[str]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for s in symbols:
            x = str(s).strip().upper()
            if not x:
                continue
            if x in seen:
                continue
            seen.add(x)
            out.append(x)
        return out

    @staticmethod
    def _normalize_market_name(value: Any) -> str:
        market = str(value or "").strip().lower()
        return market if market in {"us", "hk", "cn"} else ""

    def _normalize_multi_market_config(self, config: dict[str, Any]) -> dict[str, Any]:
        """Normalize legacy single-market and new multi-market config shapes."""
        cfg = dict(config or {})
        legacy_market = self._normalize_market_name(cfg.get("market")) or "us"
        raw_enabled = cfg.get("enabled_markets")
        enabled: list[str] = []
        if isinstance(raw_enabled, (list, tuple)):
            for value in raw_enabled:
                market = self._normalize_market_name(value)
                if market and market not in enabled:
                    enabled.append(market)
        if not enabled:
            enabled = [legacy_market]
        raw_configs = cfg.get("market_configs")
        market_configs: dict[str, dict[str, Any]] = {}
        if isinstance(raw_configs, dict):
            for key, value in raw_configs.items():
                market = self._normalize_market_name(key)
                if market and isinstance(value, dict):
                    market_configs[market] = dict(value)
        cfg["enabled_markets"] = enabled
        cfg["market_configs"] = market_configs
        # Keep `market` as the active/first channel for old API consumers.
        cfg["market"] = enabled[0]
        return cfg

    def enabled_markets(self, config: Optional[dict[str, Any]] = None) -> list[str]:
        cfg = self._normalize_multi_market_config(config if config is not None else self.get_config())
        return list(cfg.get("enabled_markets") or [cfg.get("market", "us")])

    def market_channel_config(self, market: str, config: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        """Return a scan-ready config for one market without mutating persisted config."""
        cfg = self._normalize_multi_market_config(config if config is not None else self.get_config())
        market_name = self._normalize_market_name(market) or cfg.get("market", "us")
        channel = dict(cfg)
        override = cfg.get("market_configs", {}).get(market_name)
        if isinstance(override, dict):
            channel.update(deepcopy(override))
        channel["market"] = market_name
        channel["enabled_markets"] = list(cfg.get("enabled_markets") or [market_name])
        channel["market_configs"] = dict(cfg.get("market_configs") or {})
        return channel

    def _load_or_default_config(self) -> dict[str, Any]:
        if os.path.exists(self._config_path):
            try:
                with open(self._config_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                merged = dict(self._default_config)
                merged.update(loaded)
                merged["pair_trading"] = normalize_pair_trading_config(merged.get("pair_trading"))
                return self._normalize_multi_market_config(merged)
            except Exception:
                pass
        defaults = dict(self._default_config)
        defaults["pair_trading"] = normalize_pair_trading_config(defaults.get("pair_trading"))
        return self._normalize_multi_market_config(defaults)

    def _save_config(self) -> None:
        try:
            parent = os.path.dirname(self._config_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self._config_path, "w", encoding="utf-8") as f:
                json.dump(self._config, f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def _load_backups(self) -> list[dict[str, Any]]:
        if not os.path.exists(self._backup_path):
            return []
        try:
            with open(self._backup_path, "r", encoding="utf-8") as f:
                rows = json.load(f)
            if isinstance(rows, list):
                return rows
        except Exception:
            pass
        return []

    def _save_backups(self, rows: list[dict[str, Any]]) -> None:
        try:
            parent = os.path.dirname(self._backup_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self._backup_path, "w", encoding="utf-8") as f:
                json.dump(rows[: self._max_backups], f, indent=2, ensure_ascii=False)
        except Exception:
            pass

    def _backup_current_config_locked(self, reason: str = "update") -> None:
        rows = self._load_backups()
        snap = {
            "id": f"BKP-{uuid4().hex[:12].upper()}",
            "created_at": datetime.now().isoformat(),
            "reason": reason,
            "config": deepcopy(self._config),
        }
        rows.insert(0, snap)
        self._save_backups(rows[: self._max_backups])

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._config)

    def config_path(self) -> str:
        return self._config_path

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if updates:
                self._backup_current_config_locked(reason="update_config")
            normalized_updates = dict(updates or {})
            if isinstance(normalized_updates.get("position_management"), dict):
                current_pm = self._config.get("position_management")
                merged_pm = dict(current_pm) if isinstance(current_pm, dict) else {}
                merged_pm.update(deepcopy(normalized_updates["position_management"]))
                normalized_updates["position_management"] = merged_pm
            self._config.update(normalized_updates)
            # A manually selected entry rule is an explicit custom configuration.
            # Do not leave a stale preset label (for example mean_reversion) on it.
            entry_rule = str(self._config.get("entry_rule") or "").strip().lower()
            active_template = str(self._config.get("active_template") or "custom").strip().lower()
            template_entry_rule = str(
                (self._strategy_templates.get(active_template) or {}).get("entry_rule") or ""
            ).strip().lower()
            if entry_rule and active_template != "custom" and template_entry_rule and template_entry_rule != entry_rule:
                self._config["active_template"] = "custom"
            self._config["pair_trading"] = normalize_pair_trading_config(self._config.get("pair_trading"))
            self._config = self._normalize_multi_market_config(self._config)
            if updates.get("enabled", None) is True:
                self._consecutive_loss_stop_triggered = False
                self._consecutive_loss_stop_reason = ""
                self._consecutive_loss_stop_at = None
                self._consecutive_loss_count = 0
            self._pipeline = self._make_pipeline(self._config)
            self._save_config()
            return dict(self._config)

    def list_config_backups(self) -> list[dict[str, Any]]:
        rows = self._load_backups()
        out: list[dict[str, Any]] = []
        for x in rows:
            cfg = x.get("config", {}) or {}
            out.append(
                {
                    "id": x.get("id"),
                    "created_at": x.get("created_at"),
                    "reason": x.get("reason"),
                    "active_template": cfg.get("active_template", "custom"),
                    "market": cfg.get("market", "us"),
                    "kline": cfg.get("kline", "1d"),
                }
            )
        return out

    def rollback_config(self, backup_id: str) -> dict[str, Any]:
        rows = self._load_backups()
        target = next((x for x in rows if str(x.get("id")) == str(backup_id)), None)
        if not target:
            raise ValueError(f"backup not found: {backup_id}")
        cfg = target.get("config")
        if not isinstance(cfg, dict):
            raise ValueError("backup payload invalid")
        with self._lock:
            self._backup_current_config_locked(reason=f"rollback_from:{backup_id}")
            merged = dict(self._default_config)
            merged.update(deepcopy(cfg))
            merged["pair_trading"] = normalize_pair_trading_config(merged.get("pair_trading"))
            self._config = merged
            self._pipeline = self._make_pipeline(self._config)
            self._save_config()
            return dict(self._config)

    def preview_rollback(self, backup_id: str) -> dict[str, Any]:
        rows = self._load_backups()
        target = next((x for x in rows if str(x.get("id")) == str(backup_id)), None)
        if not target:
            raise ValueError(f"backup not found: {backup_id}")
        bcfg = target.get("config")
        if not isinstance(bcfg, dict):
            raise ValueError("backup payload invalid")
        current = self.get_config()
        keys = sorted(set(current.keys()) | set(bcfg.keys()))
        diff: dict[str, dict[str, Any]] = {}
        for k in keys:
            if k in ("api_key", "api_bearer_token"):
                continue
            old = current.get(k)
            new = bcfg.get(k)
            if old != new:
                diff[k] = {"from": old, "to": new}
        return {
            "backup_id": backup_id,
            "backup_created_at": target.get("created_at"),
            "backup_reason": target.get("reason"),
            "diff": diff,
        }

    def list_templates(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for key, payload in self._strategy_templates.items():
            out.append(
                {
                    "name": key,
                    "label": payload.get("label", key),
                    "description": payload.get("description", ""),
                    "config": {
                        "entry_rule": payload.get("entry_rule"),
                        "breakout_lookback_bars": payload.get("breakout_lookback_bars"),
                        "breakout_volume_ratio": payload.get("breakout_volume_ratio"),
                        "mean_reversion_rsi_threshold": payload.get("mean_reversion_rsi_threshold"),
                        "mean_reversion_deviation_pct": payload.get("mean_reversion_deviation_pct"),
                        "analog_forecast": deepcopy(payload.get("analog_forecast", {})),
                        "exit_rules": list(payload.get("exit_rules", [])),
                        "rule_priority": list(payload.get("rule_priority", [])),
                        "sizer": dict(payload.get("sizer", {})),
                        "cost_model": dict(payload.get("cost_model", {})),
                        "hard_stop_pct": payload.get("hard_stop_pct"),
                        "take_profit_pct": payload.get("take_profit_pct"),
                        "time_stop_hours": payload.get("time_stop_hours"),
                    },
                }
            )
        return out

    def preview_template(self, name: str) -> dict[str, Any]:
        key = str(name).strip().lower()
        t = self._strategy_templates.get(key)
        if not t:
            raise ValueError(f"unknown template: {name}")
        current = self.get_config()
        patch = {
            "active_template": key,
            "entry_rule": t.get("entry_rule", "strategy_cross"),
            "breakout_lookback_bars": int(t.get("breakout_lookback_bars", current.get("breakout_lookback_bars", 20))),
            "breakout_volume_ratio": float(t.get("breakout_volume_ratio", current.get("breakout_volume_ratio", 1.2))),
            "mean_reversion_rsi_threshold": float(
                t.get("mean_reversion_rsi_threshold", current.get("mean_reversion_rsi_threshold", 35.0))
            ),
            "mean_reversion_deviation_pct": float(
                t.get("mean_reversion_deviation_pct", current.get("mean_reversion_deviation_pct", 2.0))
            ),
            "analog_forecast": deepcopy(t.get("analog_forecast", current.get("analog_forecast", {}))),
            "exit_rules": list(t.get("exit_rules", [])),
            "rule_priority": list(t.get("rule_priority", [])),
            "sizer": dict(t.get("sizer", {})),
            "cost_model": dict(t.get("cost_model", {})),
            "hard_stop_pct": float(t.get("hard_stop_pct", 6.0)),
            "take_profit_pct": float(t.get("take_profit_pct", 12.0)),
            "time_stop_hours": int(t.get("time_stop_hours", 72)),
        }
        proposed = dict(current)
        proposed.update(patch)
        diff: dict[str, dict[str, Any]] = {}
        for k, v in patch.items():
            old = current.get(k)
            if old != v:
                diff[k] = {"from": old, "to": v}
        return {
            "name": key,
            "label": t.get("label", key),
            "description": t.get("description", ""),
            "current": current,
            "proposed": proposed,
            "diff": diff,
        }

    def apply_template(self, name: str) -> dict[str, Any]:
        key = str(name).strip().lower()
        t = self._strategy_templates.get(key)
        if not t:
            raise ValueError(f"unknown template: {name}")
        updates = {
            "active_template": key,
            "entry_rule": t.get("entry_rule", "strategy_cross"),
            "breakout_lookback_bars": int(
                t.get("breakout_lookback_bars", self._config.get("breakout_lookback_bars", 20))
            ),
            "breakout_volume_ratio": float(
                t.get("breakout_volume_ratio", self._config.get("breakout_volume_ratio", 1.2))
            ),
            "mean_reversion_rsi_threshold": float(
                t.get("mean_reversion_rsi_threshold", self._config.get("mean_reversion_rsi_threshold", 35.0))
            ),
            "mean_reversion_deviation_pct": float(
                t.get("mean_reversion_deviation_pct", self._config.get("mean_reversion_deviation_pct", 2.0))
            ),
            "analog_forecast": deepcopy(t.get("analog_forecast", self._config.get("analog_forecast", {}))),
            "exit_rules": list(t.get("exit_rules", [])),
            "rule_priority": list(t.get("rule_priority", [])),
            "sizer": dict(t.get("sizer", {})),
            "cost_model": dict(t.get("cost_model", {})),
            "hard_stop_pct": float(t.get("hard_stop_pct", 6.0)),
            "take_profit_pct": float(t.get("take_profit_pct", 12.0)),
            "time_stop_hours": int(t.get("time_stop_hours", 72)),
        }
        return self.update_config(updates)

    def _get_universe(self, market: str) -> list[str]:
        with self._lock:
            uni = self._config.get("universe", {})
        symbols = uni.get(market, uni.get("us", []))
        return self._normalize_symbols(symbols)

    def _make_pipeline(self, cfg: dict[str, Any], entry_rule_override: Optional[str] = None) -> StrategyPipeline:
        return StrategyPipeline(
            fetch_bars=self._fetch_bars,
            entry_rule=self._build_entry_rule(cfg, entry_rule_override),
            exit_rules=self._build_exit_rules(cfg),
            sizer=self._build_sizer(cfg),
            guards=[SymbolCooldownGuard(), DailyTradeLimitGuard(), ExistingPositionGuard()],
        )

    def _build_entry_rule(self, cfg: dict[str, Any], entry_rule_override: Optional[str] = None) -> Any:
        rule = str(entry_rule_override or cfg.get("entry_rule", "strategy_cross")).strip().lower()
        if rule == "fundamental_auto":
            rule = "strategy_cross"
        if rule == "breakout":
            return BreakoutRule(
                lookback_bars=int(cfg.get("breakout_lookback_bars", 20) or 20),
                min_volume_ratio=float(cfg.get("breakout_volume_ratio", 1.2) or 0.0),
            )
        if rule == "mean_reversion":
            return MeanReversionRule(
                rsi_threshold=float(cfg.get("mean_reversion_rsi_threshold", 35.0) or 35.0),
                ma_period=20,
                deviation_pct=float(cfg.get("mean_reversion_deviation_pct", 2.0) or 0.0),
            )
        if rule == "analog_forecast":
            analog_cfg = cfg.get("analog_forecast") if isinstance(cfg.get("analog_forecast"), dict) else {}
            cost_cfg = cfg.get("cost_model") if isinstance(cfg.get("cost_model"), dict) else {}
            return AnalogForecastRule(
                history_days=int(analog_cfg.get("history_days", 750) or 750),
                observation_minutes=int(analog_cfg.get("observation_minutes", 30) or 30),
                forecast_horizons_minutes=analog_cfg.get("forecast_horizons_minutes", [30, 60]),
                top_k=int(analog_cfg.get("top_k", 20) or 20),
                min_candidate_days=int(analog_cfg.get("min_candidate_days", 20) or 20),
                min_prob_up=float(analog_cfg.get("min_prob_up", 0.62) or 0.62),
                min_analog_agreement=float(analog_cfg.get("min_analog_agreement", 0.60) or 0.60),
                min_expected_return_bps=float(analog_cfg.get("min_expected_return_bps", 25.0) or 25.0),
                commission_bps=float(cost_cfg.get("commission_bps", 3) or 3),
                slippage_bps=float(cost_cfg.get("slippage_bps", 5) or 5),
                session_mode=str(analog_cfg.get("session_mode", "rth") or "rth"),
                min_distance_score=float(analog_cfg.get("min_distance_score", 0.0) or 0.0),
                min_effective_sample_size=float(analog_cfg.get("min_effective_sample_size", 0.0) or 0.0),
                require_horizon_agreement=bool(analog_cfg.get("require_horizon_agreement", False)),
                signal_mode=str(analog_cfg.get("signal_mode", "strict") or "strict"),
                min_signal_score=float(analog_cfg.get("min_signal_score", 0.65) or 0.65),
                use_vwap_filter=bool(analog_cfg.get("use_vwap_filter", True)),
            )
        return StrategyCrossRule()

    def _refresh_fundamental_profiles(self, cfg: dict[str, Any]) -> None:
        """Load a bounded, read-only fundamental cache once per scan."""
        if str(cfg.get("entry_rule") or "").strip().lower() != "fundamental_auto":
            self._fundamental_profiles = {}
            self._fundamental_selection_meta = {"enabled": False, "source": "disabled", "profile_count": 0}
            return
        snapshot: dict[str, Any] = {}
        snapshot_error = ""
        try:
            from api.auto_trader_research import get_research_snapshot

            raw = get_research_snapshot()
            snapshot = raw if isinstance(raw, dict) else {}
        except Exception as exc:
            snapshot_error = str(exc)
        max_age = max(0, int(cfg.get("fundamental_auto_max_age_minutes", 1440) or 0))
        age = snapshot_age_minutes(snapshot.get("generated_at")) if snapshot else None
        stale = bool(max_age > 0 and (age is None or age > max_age))
        if stale:
            snapshot = {}
        profiles, meta = build_fundamental_profiles(
            snapshot,
            cfg.get("fundamental_strategy_profiles")
            if isinstance(cfg.get("fundamental_strategy_profiles"), dict)
            else None,
        )
        self._fundamental_profiles = profiles
        self._fundamental_selection_meta = {
            "enabled": True,
            "source": "research_snapshot" if profiles else "fallback",
            "profile_count": len(profiles),
            "snapshot_generated_at": meta.get("generated_at"),
            "snapshot_age_minutes": round(age, 2) if age is not None else None,
            "max_age_minutes": max_age,
            "stale": stale,
            "error": snapshot_error,
            "reason": "snapshot_stale" if stale else ("no_structured_profile" if not profiles else "ok"),
        }

    def _entry_pipeline_for_symbol(self, symbol: str, cfg: dict[str, Any]) -> tuple[StrategyPipeline, dict[str, Any]]:
        if str(cfg.get("entry_rule") or "").strip().lower() != "fundamental_auto":
            return self._pipeline, {
                "selected_rule": str(cfg.get("entry_rule") or "strategy_cross"),
                "source": "config",
                "profile_available": False,
                "reason_code": "fixed_entry_rule",
                "reason": "使用固定入场规则",
                "symbol": str(symbol or "").upper(),
            }
        profile = self._fundamental_profiles.get(str(symbol or "").strip().upper())
        selection = select_entry_rule(
            symbol,
            profile,
            growth_threshold=float(cfg.get("fundamental_auto_growth_threshold", 0.65) or 0.65),
            value_threshold=float(cfg.get("fundamental_auto_value_threshold", 0.65) or 0.65),
        )
        selection["cache"] = dict(self._fundamental_selection_meta)
        return self._make_pipeline(cfg, str(selection.get("selected_rule") or "strategy_cross")), selection

    def _build_exit_rules(self, cfg: dict[str, Any]) -> list[Any]:
        mapping = {
            "hard_stop": HardStopRule(stop_loss_pct=float(cfg.get("hard_stop_pct", 6.0) or 6.0)),
            "take_profit": TakeProfitRule(take_profit_pct=float(cfg.get("take_profit_pct", 12.0) or 12.0)),
            "strategy_sell": StrategySellRule(),
            "time_stop": TimeStopRule(max_hold_hours=int(cfg.get("time_stop_hours", 72) or 72)),
        }
        analog_cfg = cfg.get("analog_forecast") if isinstance(cfg.get("analog_forecast"), dict) else {}
        if "analog_forecast_invalidated" in (cfg.get("exit_rules") or []) or "analog_forecast_invalidated" in (cfg.get("rule_priority") or []):
            mapping["analog_forecast_invalidated"] = AnalogForecastInvalidationRule(
                history_days=int(analog_cfg.get("history_days", 750) or 750),
                observation_minutes=int(analog_cfg.get("observation_minutes", 30) or 30),
                forecast_horizon_minutes=int((analog_cfg.get("forecast_horizons_minutes") or [30])[0] or 30),
                top_k=int(analog_cfg.get("top_k", 20) or 20),
                min_prob_up=float(analog_cfg.get("exit_min_prob_up", 0.48) or 0.48),
                min_analog_agreement=float(analog_cfg.get("exit_min_analog_agreement", 0.45) or 0.45),
            )
        enabled = cfg.get("exit_rules", ["hard_stop", "take_profit", "strategy_sell"])
        priority = cfg.get("rule_priority", ["hard_stop", "take_profit", "strategy_sell", "time_stop"])
        ordered: list[Any] = []
        for name in priority:
            if name in enabled and name in mapping:
                ordered.append(mapping[name])
        for name in enabled:
            if name in mapping and mapping[name] not in ordered:
                ordered.append(mapping[name])
        return ordered

    def _build_sizer(self, cfg: dict[str, Any]) -> Any:
        sizer_cfg = cfg.get("sizer", {}) or {}
        stype = str(sizer_cfg.get("type", "fixed")).strip().lower()
        if stype == "risk_percent":
            return RiskPercentSizer(risk_pct=float(sizer_cfg.get("risk_pct", 0.01) or 0.01))
        if stype == "volatility":
            return VolatilitySizer(target_vol_pct=float(sizer_cfg.get("target_vol_pct", 0.02) or 0.02))
        qty = int(sizer_cfg.get("quantity", cfg.get("order_quantity", 100)) or 100)
        return FixedSizer(quantity=max(1, qty))

    def _estimate_cost_pct(self, trades: int, cfg: dict[str, Any]) -> float:
        cost = cfg.get("cost_model", {}) or {}
        commission_bps = float(cost.get("commission_bps", 3) or 0)
        slippage_bps = float(cost.get("slippage_bps", 5) or 0)
        per_trade_pct = (commission_bps + slippage_bps) / 100.0
        return max(0.0, trades * per_trade_pct)

    def _ml_cache_key(self, symbol: str, cfg: dict[str, Any]) -> str:
        payload = {
            "symbol": symbol,
            "kline": str(cfg.get("kline", "1d")),
            "bars_days": int(cfg.get("signal_bars_days", 90) or 90),
            "model_type": str(cfg.get("ml_model_type", "logreg")),
            "threshold": float(cfg.get("ml_threshold", 0.6) or 0.6),
            "horizon_days": int(cfg.get("ml_horizon_days", 5) or 5),
            "train_ratio": float(cfg.get("ml_train_ratio", 0.7) or 0.7),
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _ml_probability_for_symbol(
        self, symbol: str, cfg: dict[str, Any]
    ) -> tuple[Optional[float], Optional[dict[str, Any]]]:
        """训练轻量模型并返回当前上涨概率。"""
        ttl_min = max(0, min(int(cfg.get("ml_filter_cache_minutes", 15) or 15), 24 * 60))
        ck = self._ml_cache_key(symbol, cfg)
        now = datetime.now()
        if ttl_min > 0:
            cached = self._ml_filter_cache.get(ck)
            if cached and isinstance(cached.get("expires_at"), datetime) and now < cached["expires_at"]:
                return cached.get("up_probability"), cached.get("walk_forward")

        days = max(90, min(int(cfg.get("signal_bars_days", 90) or 90), 365))
        kline = str(cfg.get("kline", "1d"))
        bars = self._fetch_bars(symbol, days, kline)
        if len(bars) < 100:
            return None, None

        try:
            cost_cfg = cfg.get("cost_model", {}) or {}
            one_way_bps = float(cost_cfg.get("commission_bps", 3) or 0) + float(
                cost_cfg.get("slippage_bps", 5) or 0
            )
            df = build_ml_feature_frame(
                bars,
                horizon_days=int(cfg.get("ml_horizon_days", 5) or 5),
                transaction_cost_bps=max(0.0, one_way_bps * 2.0),
            )
        except Exception:
            return None, None
        if df is None:
            return None, None
        if len(df) < 80:
            return None, None

        feature_cols = FEATURE_COLUMNS
        X = df[feature_cols].astype(float).values
        y = df["label"].astype(int).values
        tr = max(0.5, min(float(cfg.get("ml_train_ratio", 0.7) or 0.7), 0.9))
        mt = str(cfg.get("ml_model_type", "logreg")).lower()
        wf_windows = max(1, min(int(cfg.get("ml_walk_forward_windows", 4) or 4), 10))
        try:
            _, wf_summary = walk_forward_probability_map(
                df=df,
                model_type=mt,
                train_ratio=tr,
                min_train_size=60,
                test_window=20,
                max_windows=wf_windows,
            )
        except Exception:
            wf_summary = None
        if len(set(y.tolist())) < 2:
            return None, wf_summary
        try:
            model = create_ml_classifier(mt)
        except Exception:
            return None, wf_summary
        model.fit(X, y)
        prob = float(model.predict_proba(X[-1].reshape(1, -1))[0, 1])

        if ttl_min > 0:
            self._ml_filter_cache[ck] = {
                "up_probability": prob,
                "walk_forward": wf_summary,
                "expires_at": now + timedelta(minutes=ttl_min),
            }
        return prob, wf_summary

    def _ml_passes_for_buy(self, symbol: str, cfg: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        """ML过滤器：仅拦截买入。"""
        if not bool(cfg.get("ml_filter_enabled", False)):
            return True, {"enabled": False}
        threshold = max(0.5, min(float(cfg.get("ml_threshold", 0.6) or 0.6), 0.95))
        p, wf_summary = self._ml_probability_for_symbol(symbol, cfg)
        if p is None:
            return False, {
                "enabled": True,
                "passed": False,
                "reason": "ml_probability_unavailable",
                "threshold": threshold,
                "model_type": str(cfg.get("ml_model_type", "logreg")),
                "walk_forward": wf_summary,
            }
        passed = p >= threshold
        return passed, {
            "enabled": True,
            "passed": passed,
            "up_probability": round(p, 4),
            "threshold": threshold,
            "model_type": str(cfg.get("ml_model_type", "logreg")),
            "horizon_days": int(cfg.get("ml_horizon_days", 5) or 5),
            "walk_forward": wf_summary,
        }

    def _get_pair_symbols(self, market: str) -> list[str]:
        """获取配对模式下的所有股票代码"""
        with self._lock:
            cfg = dict(self._config)
        pool = normalize_pair_pool(cfg.get("pair_pool"))
        return flatten_pair_symbols(pool, market)

    def _prune_invalid_symbol(self, symbol: str, market: str) -> bool:
        """从 universe / pair_pool 中移除无效代码并持久化。"""
        sym = str(symbol).strip().upper()
        if not sym:
            return False
        changed = False
        with self._lock:
            universe = dict(self._config.get("universe", {}))
            market_universe = list(universe.get(market, []))
            new_universe = [s for s in market_universe if str(s).strip().upper() != sym]
            if len(new_universe) != len(market_universe):
                universe[market] = new_universe
                self._config["universe"] = universe
                changed = True

            pair_pool = dict(self._config.get("pair_pool", {}))
            market_pairs = dict(pair_pool.get(market, {}))
            new_pairs: dict[str, str] = {}
            for k, v in market_pairs.items():
                ku = str(k).strip().upper()
                vu = str(v).strip().upper()
                if ku == sym or vu == sym:
                    changed = True
                    continue
                new_pairs[k] = v
            if len(new_pairs) != len(market_pairs):
                pair_pool[market] = new_pairs
                self._config["pair_pool"] = pair_pool
                changed = True

            if changed:
                self._save_config()
        return changed

    def screen_strong_stocks(
        self,
        market: str = "us",
        limit: int = 8,
        kline: str = "1d",
        bars_days: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        symbols = self._get_universe(market)
        out: list[dict[str, Any]] = []
        # 20日强弱计算至少需要21根K线；A/H 市场在30个自然日内常不足21个交易日，
        # 因此这里拉取更长窗口，避免被误判为“无数据”。
        bars_days = max(60, int(bars_days or 60))
        min_required_bars = 21
        # History requests are I/O bound. A small bounded pool prevents a
        # 100-symbol universe from turning one scan into a multi-minute
        # serial queue, while keeping provider/API pressure predictable.
        try:
            fetch_workers = max(1, min(8, int(os.getenv("AUTO_TRADER_SCAN_FETCH_WORKERS", "4"))))
        except Exception:
            fetch_workers = 4

        def fetch_symbol_bars(sym: str) -> tuple[str, list[Any]]:
            try:
                return sym, self._fetch_bars_for_scan(sym, bars_days, kline)
            except Exception:
                return sym, []

        fetched_rows = (
            ThreadPoolExecutor(max_workers=min(fetch_workers, max(1, len(symbols))), thread_name_prefix="auto-scan-bars")
            if symbols
            else None
        )
        fetched_iter = fetched_rows.map(fetch_symbol_bars, symbols) if fetched_rows else []
        try:
            for sym, bars in fetched_iter:
                if not bars:
                    continue
                try:
                    if len(bars) < min_required_bars:
                        continue
                    c0 = float(bars[-1].close)
                    c5 = float(bars[-6].close)
                    c20 = float(bars[-21].close)
                    ret5 = (c0 - c5) / c5 * 100 if c5 else 0.0
                    ret20 = (c0 - c20) / c20 * 100 if c20 else 0.0
                    score = ret20 * 0.6 + ret5 * 0.4
                    q = self._quote_last(sym) or {}
                    quote_last = q.get("last")
                    if quote_last is not None:
                        display_last = quote_last
                        change_pct = q.get("change_pct")
                        price_type = q.get("price_type", "实时行情")
                        price_source = "realtime_quote"
                    else:
                        # 当配置为小时线时，前一根 K 线不是昨收，不能用来计算“当日涨跌”。
                        # 实时报价暂不可用时额外读取日 K，并用最近两个交易日收盘价兜底。
                        daily_bars = bars if str(kline).strip().lower() == "1d" else self._fetch_bars_for_scan(sym, 20, "1d")
                        display_last = float(daily_bars[-1].close) if daily_bars else c0
                        if len(daily_bars) >= 2 and float(daily_bars[-2].close):
                            previous_close = float(daily_bars[-2].close)
                            change_pct = round((display_last - previous_close) / previous_close * 100.0, 2)
                        else:
                            change_pct = None
                        price_type = "日K线收盘"
                        price_source = "daily_kline_close"
                    out.append(
                        {
                            "symbol": sym,
                            "last": display_last,
                            "change_pct": change_pct,
                            "price_type": price_type,
                            "price_source": price_source,
                            "ret5_pct": round(ret5, 2),
                            "ret20_pct": round(ret20, 2),
                            "strength_score": round(score, 2),
                        }
                    )
                except Exception:
                    continue
        finally:
            if fetched_rows:
                fetched_rows.shutdown(wait=True)
        out.sort(key=lambda x: x["strength_score"], reverse=True)
        return out[: max(1, int(limit))]

    @staticmethod
    def _merge_matrix_top3_specs(
        base_specs: list[tuple[str, Optional[dict[str, Any]], str]],
        cfg: dict[str, Any],
    ) -> list[tuple[str, Optional[dict[str, Any]], str]]:
        if not bool(cfg.get("merge_strategy_matrix_top3", False)):
            return base_specs
        try:
            from api.auto_trader_research import get_strategy_param_matrix_result, get_research_snapshot_history_result
        except Exception:
            return base_specs
        mkt = str(cfg.get("market", "us") or "us")
        snap_id = str(cfg.get("merge_strategy_matrix_top3_snapshot_id") or "").strip()
        if snap_id:
            mat = get_research_snapshot_history_result(
                market=mkt,
                history_type="strategy_matrix",
                snapshot_id=snap_id,
            )
            if not isinstance(mat, dict) or not mat:
                mat = get_strategy_param_matrix_result(mkt)
        else:
            mat = get_strategy_param_matrix_result(mkt)
        items = mat.get("items") if isinstance(mat, dict) else None
        if not isinstance(items, list) or not items:
            return base_specs
        mat_m = str(mat.get("market", "") or "").strip().lower()
        if mat_m and mat_m != str(mkt).strip().lower():
            return base_specs
        ranked = sorted(
            (x for x in items if isinstance(x, dict) and str(x.get("strategy", "")).strip()),
            key=lambda x: float(x.get("matrix_score", -9999) or -9999),
            reverse=True,
        )
        seen = {_strategy_spec_key(a, b) for a, b, _ in base_specs}
        out = list(base_specs)
        for i, row in enumerate(ranked[:3]):
            sn = str(row.get("strategy", "")).strip()
            sp = row.get("strategy_params")
            sp = dict(sp) if isinstance(sp, dict) else {}
            params: Optional[dict[str, Any]] = sp if sp else None
            k = _strategy_spec_key(sn, params)
            if k in seen:
                continue
            seen.add(k)
            out.append((sn, params, f"matrix_top_{i + 1}"))
        return out

    def _score_strategy_specs(
        self,
        symbol: str,
        specs: list[tuple[str, Optional[dict[str, Any]], str]],
        days: int,
        kline: str,
        initial_capital: float,
        *,
        cache_pair_5m: bool = False,
    ) -> list[dict[str, Any]]:
        with self._lock:
            cfg = dict(self._config)

        store = getattr(self, "_pair_bar_store", None) if cache_pair_5m else None

        def fetch(window: int) -> list[Bar]:
            report_pair_progress("history", symbol=symbol, kline=kline)
            if store and window == days:
                return self._pair_scan_bars(symbol, window, kline, source=source)
            return self._fetch_bars_for_scan(symbol, window, kline)

        def backtest(bars: list[Bar]) -> list[dict[str, Any]]:
            return self._backtest_strategy_specs(symbol, specs, kline, initial_capital, cfg, bars)

        try:
            source = store.source() if store else None
            if cache_pair_5m and kline == "5m":
                # specs already include any effective ranked matrix parameters.
                key = json.dumps([self._account_context(), source, symbol, kline, days, specs,
                                  initial_capital, cfg.get("cost_model")], sort_keys=True, default=str)
                return self._pair_history_scores.score(key, days, fetch, backtest)
            bars = fetch(days)
        except Exception as e:
            return [{"strategy": "__fetch_bars__", "error": f"{symbol} fetch failed: {e}", "composite_score": -9999.0}]
        return backtest(bars)

    def _backtest_strategy_specs(
        self, symbol: str, specs: list[tuple[str, Optional[dict[str, Any]], str]],
        kline: str, initial_capital: float, cfg: dict[str, Any], bars: list[Bar],
    ) -> list[dict[str, Any]]:
        if not bars:
            return []
        rows: list[dict[str, Any]] = []
        for index, (sname, params, label) in enumerate(specs, start=1):
            report_pair_progress("backtest", symbol=symbol, kline=kline, strategy=sname, index=index, total=len(specs))
            try:
                sfn = get_strategy(sname, params)
                engine = BacktestEngine(
                    bars=bars,
                    symbol=symbol,
                    strategy_name=sfn.__name__,
                    strategy_fn=sfn,
                    initial_capital=initial_capital,
                )
                r = engine.run()
                est_cost_pct = self._estimate_cost_pct(int(r.total_trades), cfg)
                net_return_pct = float(r.total_return_pct) - est_cost_pct
                drawdown_points = -0.5 * float(r.max_drawdown_pct)
                sharpe_points = 5.0 * float(r.sharpe_ratio)
                composite = net_return_pct + drawdown_points + sharpe_points
                rows.append(
                    {
                        "strategy": sname,
                        "strategy_label": r.strategy_name,
                        "strategy_params": dict(params) if isinstance(params, dict) else {},
                        "scoring_source": label,
                        "total_return_pct": round(float(r.total_return_pct), 2),
                        "est_cost_pct": round(est_cost_pct, 2),
                        "net_return_pct": round(net_return_pct, 2),
                        "max_drawdown_pct": round(float(r.max_drawdown_pct), 2),
                        "sharpe_ratio": round(float(r.sharpe_ratio), 2),
                        "win_rate_pct": round(float(r.win_rate_pct), 2),
                        "trades": int(r.total_trades),
                        "composite_score": round(composite, 2),
                        "score_components": {"net_return": net_return_pct, "drawdown": drawdown_points, "sharpe": sharpe_points},
                    }
                )
            except Exception as e:
                rows.append({"strategy": sname, "error": str(e), "composite_score": -9999.0, "scoring_source": label})
        rows.sort(key=lambda x: x.get("composite_score", -9999.0), reverse=True)
        return rows

    def score_strategies(
        self,
        symbol: str,
        strategies: list[str],
        days: int = 120,
        kline: str = "1d",
        initial_capital: float = 100000.0,
        strategy_params_map: Optional[dict[str, dict[str, Any]]] = None,
        cfg: Optional[dict[str, Any]] = None,
        *,
        cache_pair_5m: bool = False,
    ) -> list[dict[str, Any]]:
        specs: list[tuple[str, Optional[dict[str, Any]], str]] = []
        seen: set[str] = set()
        pmap = strategy_params_map if isinstance(strategy_params_map, dict) else {}
        for sname in strategies or []:
            sn = str(sname).strip()
            if not sn:
                continue
            p = pmap.get(sn)
            params = dict(p) if isinstance(p, dict) else None
            k = _strategy_spec_key(sn, params)
            if k in seen:
                continue
            seen.add(k)
            specs.append((sn, params, sn))
        merge_cfg = cfg if isinstance(cfg, dict) else None
        if merge_cfg is not None:
            specs = self._merge_matrix_top3_specs(specs, merge_cfg)
        return self._score_strategy_specs(symbol, specs, days, kline, initial_capital, cache_pair_5m=cache_pair_5m)

    def _account_context(self) -> dict[str, Any]:
        """Resolve this service's account identity without crossing owner scopes."""
        provider = self._account_context_provider
        if provider is None:
            raw = _auto_trader_account_context()
        else:
            try:
                raw = provider()
            except Exception:
                logger.exception("auto-trader account context provider failed")
                return {}
        if not isinstance(raw, dict):
            return {}
        owner_id = str(raw.get("owner_id") or "").strip().lower()
        account_id = str(raw.get("account_id") or "").strip()
        broker_provider = str(raw.get("broker_provider") or "").strip().lower()
        return {
            "owner_id": owner_id or None,
            "account_id": account_id or None,
            "broker_provider": broker_provider or None,
        }

    def _risk_state_payload_locked(self) -> dict[str, Any]:
        return {
            "saved_at": datetime.now().isoformat(),
            **self._account_context(),
            "daily_trade_count": int(self._daily_trade_count),
            "last_trade_date": self._last_trade_date,
            "daily_start_equity": self._daily_start_equity,
            "daily_last_equity": self._daily_last_equity,
            "daily_loss_pct": float(self._daily_loss_pct or 0.0),
            "daily_loss_circuit_triggered": bool(self._daily_loss_circuit_triggered),
            "daily_loss_circuit_reason": self._daily_loss_circuit_reason,
            "daily_loss_circuit_at": self._daily_loss_circuit_at,
            "consecutive_loss_count": int(self._consecutive_loss_count),
            "consecutive_loss_stop_triggered": bool(self._consecutive_loss_stop_triggered),
            "consecutive_loss_stop_reason": self._consecutive_loss_stop_reason,
            "consecutive_loss_stop_at": self._consecutive_loss_stop_at,
            "last_trade_pnl_estimate": self._last_trade_pnl_estimate,
        }

    def _persist_risk_state(self) -> None:
        if not self._risk_state_writable:
            return
        try:
            with self._lock:
                payload = self._risk_state_payload_locked()
            path = _risk_state_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except Exception:
            logger.exception("failed to persist auto trader risk state")

    def _restore_risk_state_on_boot(self) -> None:
        path = _risk_state_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            ctx = self._account_context()
            for key in ("owner_id", "account_id", "broker_provider"):
                expected = str(ctx.get(key) or "").strip().lower()
                actual = str(data.get(key) or "").strip().lower()
                if expected and expected != actual:
                    return
            with self._lock:
                self._daily_trade_count = max(0, _safe_int(data.get("daily_trade_count"), 0))
                self._last_trade_date = str(data.get("last_trade_date") or "")
                self._daily_start_equity = self._safe_float(data.get("daily_start_equity"), None)
                self._daily_last_equity = self._safe_float(data.get("daily_last_equity"), None)
                self._daily_loss_pct = max(0.0, float(data.get("daily_loss_pct") or 0.0))
                self._daily_loss_circuit_triggered = bool(data.get("daily_loss_circuit_triggered"))
                self._daily_loss_circuit_reason = str(data.get("daily_loss_circuit_reason") or "")
                self._daily_loss_circuit_at = data.get("daily_loss_circuit_at")
                self._consecutive_loss_count = max(0, _safe_int(data.get("consecutive_loss_count"), 0))
                self._consecutive_loss_stop_triggered = bool(data.get("consecutive_loss_stop_triggered"))
                self._consecutive_loss_stop_reason = str(data.get("consecutive_loss_stop_reason") or "")
                self._consecutive_loss_stop_at = data.get("consecutive_loss_stop_at")
                self._last_trade_pnl_estimate = self._safe_float(data.get("last_trade_pnl_estimate"), None)
                self._risk_state_restored = True
        except FileNotFoundError:
            return
        except Exception:
            logger.exception("failed to restore auto trader risk state")
            return
        self._reset_daily_counter_if_needed()

    def _reset_daily_counter_if_needed(self) -> None:
        """重置每日交易计数器"""
        today = datetime.now().strftime("%Y-%m-%d")
        changed = False
        with self._lock:
            if self._last_trade_date != today:
                self._daily_trade_count = 0
                self._last_trade_date = today
                self._daily_start_equity = None
                self._daily_last_equity = None
                self._daily_loss_pct = 0.0
                self._daily_loss_circuit_triggered = False
                self._daily_loss_circuit_reason = ""
                self._daily_loss_circuit_at = None
                changed = True
        if changed:
            self._persist_risk_state()

    @staticmethod
    def _safe_float(v: Any, default: Optional[float] = None) -> Optional[float]:
        try:
            if v is None:
                return default
            return float(v)
        except Exception:
            return default

    def _get_position_cost_price(self, symbol: str) -> Optional[float]:
        try:
            positions = self._get_positions() or {}
            rows = positions.get("positions", [])
            if not isinstance(rows, list):
                return None
            target = str(symbol or "").upper()
            for p in rows:
                if not isinstance(p, dict):
                    continue
                if str(p.get("symbol", "")).upper() != target:
                    continue
                # 不同券商字段命名不一致，按常见字段依次回退。
                for key in ("cost_price", "avg_cost", "average_cost", "open_price", "cost_basis_price"):
                    x = self._safe_float(p.get(key), None)
                    if x is not None and x > 0:
                        return x
                qty = self._safe_float(p.get("quantity"), 0.0) or 0.0
                cost_basis = self._safe_float(p.get("cost_basis"), None)
                if cost_basis is not None and qty > 0:
                    return float(cost_basis) / float(qty)
        except Exception:
            return None
        return None

    def _positions_confirmed(self, positions: Optional[dict[str, Any]] = None) -> tuple[bool, str, dict[str, Any]]:
        try:
            data = positions if isinstance(positions, dict) else (self._get_positions() or {})
        except Exception as e:
            data = {"positions": [], "available": False, "error": str(e)}
        ok = bool(data.get("available", True)) and isinstance(data.get("positions", []), list)
        reason = ""
        if not ok:
            reason = str(data.get("error") or "positions_unavailable")
        with self._lock:
            self._positions_available = ok
            self._positions_unavailable_reason = reason
        return ok, reason, data

    def _startup_recovery_allows_new_buys(self) -> tuple[bool, str]:
        with self._lock:
            meta = deepcopy(self._restored_open_positions_meta)
        if not isinstance(meta, dict):
            return True, ""
        if meta.get("positions_available") is False:
            return False, str(meta.get("positions_error") or "positions_unavailable_on_startup")
        if meta.get("restore_incomplete"):
            return False, str(meta.get("reason") or "restore_incomplete")
        return True, ""

    def _update_consecutive_loss_state_after_trade(
        self,
        action: str,
        symbol: str,
        quantity: int,
        price: float,
        *,
        cost_price: Optional[float] = None,
    ) -> None:
        if str(action).lower() != "sell":
            return
        cost = float(cost_price or 0.0) if cost_price is not None else self._get_position_cost_price(symbol)
        if cost is None or cost <= 0:
            return
        pnl = (float(price) - float(cost)) * max(0, int(quantity))
        with self._lock:
            self._last_trade_pnl_estimate = round(float(pnl), 4)
            if pnl < 0:
                self._consecutive_loss_count += 1
            else:
                self._consecutive_loss_count = 0

            cfg = dict(self._config)
            enabled = bool(cfg.get("consecutive_loss_stop_enabled", True))
            threshold = max(1, int(cfg.get("consecutive_loss_stop_count", 3) or 3))
            if enabled and self._consecutive_loss_count >= threshold and not self._consecutive_loss_stop_triggered:
                self._consecutive_loss_stop_triggered = True
                self._consecutive_loss_stop_at = datetime.now().isoformat()
                self._consecutive_loss_stop_reason = (
                    f"consecutive_loss_count={self._consecutive_loss_count} >= threshold={threshold}"
                )
                # 触发后停自动扫描，保留配置可见性，便于人工恢复。
                self._config["enabled"] = False
                self._save_config()
        self._persist_risk_state()

    def _update_daily_loss_state(self, total_assets: float, limit_pct: float) -> None:
        if total_assets <= 0:
            return
        with self._lock:
            if self._daily_start_equity is None or self._daily_start_equity <= 0:
                self._daily_start_equity = float(total_assets)
            self._daily_last_equity = float(total_assets)
            start = float(self._daily_start_equity or 0.0)
            if start <= 0:
                self._daily_loss_pct = 0.0
                return
            loss_pct = max(0.0, (start - float(total_assets)) / start)
            self._daily_loss_pct = float(loss_pct)
            if loss_pct >= max(0.0, float(limit_pct)) and not self._daily_loss_circuit_triggered:
                self._daily_loss_circuit_triggered = True
                self._daily_loss_circuit_at = datetime.now().isoformat()
                self._daily_loss_circuit_reason = (
                    f"daily_loss_pct={loss_pct:.4f} >= limit_pct={float(limit_pct):.4f}"
                )
        self._persist_risk_state()

    def _current_position_value(self, symbol: str, positions: Optional[dict[str, Any]] = None) -> float:
        try:
            data = positions if isinstance(positions, dict) else (self._get_positions() or {})
            target = _normalize_symbol(symbol)
            for p in data.get("positions", []):
                if not isinstance(p, dict) or _normalize_symbol(p.get("symbol")) != target:
                    continue
                qty = float(p.get("quantity", 0) or 0)
                px = float(p.get("current_price") or p.get("price") or p.get("cost_price") or 0)
                return trade_value(symbol, qty, px)
        except Exception:
            return 0.0
        return 0.0

    def _current_position_quantity(self, symbol: str, positions: Optional[dict[str, Any]] = None) -> int:
        try:
            data = positions if isinstance(positions, dict) else (self._get_positions() or {})
            target = _normalize_symbol(symbol)
            total = 0
            for p in data.get("positions", []):
                if not isinstance(p, dict) or _normalize_symbol(p.get("symbol")) != target:
                    continue
                total += max(
                    0,
                    _safe_int(
                        p.get("quantity")
                        if p.get("quantity") not in (None, "")
                        else p.get("available_quantity")
                        if p.get("available_quantity") not in (None, "")
                        else p.get("stock_position")
                        if p.get("stock_position") not in (None, "")
                        else p.get("holding_quantity"),
                        0,
                    ),
                )
            return total
        except Exception:
            return 0

    def _total_position_value(self, positions: Optional[dict[str, Any]] = None) -> float:
        try:
            data = positions if isinstance(positions, dict) else (self._get_positions() or {})
            total = 0.0
            for p in data.get("positions", []):
                if not isinstance(p, dict):
                    continue
                total += trade_value(
                    str(p.get("symbol", "")),
                    float(p.get("quantity", 0) or 0),
                    float(p.get("current_price") or p.get("price") or p.get("cost_price") or 0),
                )
            return max(0.0, total)
        except Exception:
            return 0.0

    def _max_buy_quantity_for_risk(
        self,
        symbol: str,
        desired_quantity: int,
        price: float,
        *,
        account: Optional[dict[str, Any]] = None,
        positions: Optional[dict[str, Any]] = None,
        cfg: Optional[dict[str, Any]] = None,
    ) -> tuple[int, dict[str, Any]]:
        """Clip buy quantity to account-level stock budgets before final risk checks."""
        desired = max(0, int(desired_quantity or 0))
        px = float(price or 0.0)
        meta: dict[str, Any] = {"requested_quantity": desired, "price": px, "adjusted": False, "limits": {}}
        if desired <= 0 or px <= 0:
            meta["reason"] = "invalid_quantity_or_price"
            return 0, meta

        try:
            account_data = account if isinstance(account, dict) else (self._get_account() or {})
        except Exception:
            account_data = {}
        try:
            positions_data = positions if isinstance(positions, dict) else (self._get_positions() or {})
        except Exception:
            positions_data = {"positions": []}
        with self._lock:
            local_cfg = dict(cfg if isinstance(cfg, dict) else self._config)

        cash = float(account_data.get("cash") or account_data.get("buy_power") or account_data.get("available_cash") or 0)
        total_assets = float(account_data.get("total_assets") or account_data.get("net_assets") or cash)
        current_position_value = self._current_position_value(symbol, positions_data)
        total_position_value = self._total_position_value(positions_data)

        budgets: list[tuple[str, float]] = []
        try:
            global_risk = load_risk_config()
            if bool(getattr(global_risk, "enabled", True)):
                max_order_amount = float(getattr(global_risk, "max_order_amount", 0.0) or 0.0)
                if max_order_amount > 0:
                    budgets.append(("max_order_amount", max_order_amount))
                min_cash_ratio = float(getattr(global_risk, "min_cash_ratio", 0.0) or 0.0)
                if total_assets > 0 and min_cash_ratio > 0:
                    budgets.append(("min_cash_ratio", cash - total_assets * min_cash_ratio))
                stock_order_pct = float(getattr(global_risk, "max_stock_order_notional_pct", 0.0) or 0.0)
                if total_assets > 0 and stock_order_pct > 0:
                    budgets.append(("max_stock_order_notional_pct", total_assets * stock_order_pct))
                stock_pos_pct = float(getattr(global_risk, "max_stock_position_pct", 0.0) or 0.0)
                if total_assets > 0 and stock_pos_pct > 0:
                    budgets.append(("max_stock_position_pct", total_assets * stock_pos_pct - current_position_value))
        except Exception as e:
            meta["global_risk_load_error"] = str(e)

        max_position_value = float(local_cfg.get("max_position_value", 0.0) or 0.0)
        if max_position_value > 0:
            budgets.append(("max_position_value", max_position_value - current_position_value))
        max_exposure = float(local_cfg.get("max_total_exposure", 0.0) or 0.0)
        if total_assets > 0 and max_exposure > 0:
            budgets.append(("max_total_exposure", total_assets * max_exposure - total_position_value))
        min_cash_ratio_local = float(local_cfg.get("min_cash_ratio", 0.0) or 0.0)
        if total_assets > 0 and min_cash_ratio_local > 0:
            budgets.append(("auto_trader_min_cash_ratio", cash - total_assets * min_cash_ratio_local))

        max_qty = desired
        binding: Optional[str] = None
        for name, budget in budgets:
            clean_budget = max(0.0, float(budget or 0.0))
            qty_allowed = int(clean_budget / px)
            meta["limits"][name] = {"budget": round(clean_budget, 4), "max_quantity": qty_allowed}
            if qty_allowed < max_qty:
                max_qty = qty_allowed
                binding = name
        max_qty = max(0, min(desired, int(max_qty)))
        meta["submitted_quantity"] = max_qty
        if max_qty != desired:
            meta["adjusted"] = True
            meta["binding_limit"] = binding
        if max_qty <= 0:
            meta["reason"] = binding or "risk_budget_too_small"
        return max_qty, meta

    def _max_sell_quantity_for_position(
        self,
        symbol: str,
        desired_quantity: int,
        *,
        positions: Optional[dict[str, Any]] = None,
    ) -> tuple[int, dict[str, Any]]:
        desired = max(0, int(desired_quantity or 0))
        held = self._current_position_quantity(symbol, positions)
        submitted = max(0, min(desired, held))
        meta = {
            "requested_quantity": desired,
            "submitted_quantity": submitted,
            "available_quantity": held,
            "adjusted": submitted != desired,
            "binding_limit": "available_position",
        }
        if submitted <= 0:
            meta["reason"] = "no_available_position"
        return submitted, meta

    def _check_risk_limits(self, symbol: str, quantity: int, price: float, action: str = "buy") -> tuple[bool, str]:
        """检查风控限制
        
        返回: (是否通过, 拒绝原因)
        """
        self._reset_daily_counter_if_needed()
        
        with self._lock:
            cfg = dict(self._config)
            daily_count = self._daily_trade_count
        
        # 检查每日交易次数
        max_daily = cfg.get("max_daily_trades", 5)
        if daily_count >= max_daily:
            return False, f"已达到每日最大交易次数限制 ({max_daily})"
        
        # 获取账户信息
        try:
            account = self._get_account() or {}
            # 兼容不同账户返回字段：优先使用 trade/account 的 net_assets & buy_power。
            cash = float(
                account.get("cash")
                or account.get("buy_power")
                or account.get("available_cash")
                or 0
            )
            total_assets = float(
                account.get("total_assets")
                or account.get("net_assets")
                or cash
            )
        except Exception:
            return False, "无法获取账户信息"

        daily_loss_enabled = bool(cfg.get("daily_loss_circuit_enabled", True))
        daily_loss_limit_pct = float(cfg.get("daily_loss_limit_pct", 0.03) or 0.03)
        self._update_daily_loss_state(total_assets=total_assets, limit_pct=daily_loss_limit_pct)
        
        # 卖出只检查是否有足够持仓，不做买入仓位/现金约束
        if action == "sell":
            try:
                positions = self._get_positions() or {}
                held = 0.0
                for p in positions.get("positions", []):
                    if str(p.get("symbol", "")).upper() == str(symbol).upper():
                        held = float(p.get("quantity", 0) or 0)
                        break
                if held <= 0:
                    return False, "无可卖出持仓"
                if quantity > int(held):
                    return False, f"卖出数量超过持仓（持仓 {int(held)}）"
            except Exception:
                return False, "无法校验卖出持仓"
            return True, ""

        if daily_loss_enabled:
            with self._lock:
                if self._daily_loss_circuit_triggered:
                    current_loss = float(self._daily_loss_pct or 0.0)
                    return (
                        False,
                        f"触发日损失熔断（当前{current_loss*100:.2f}% >= 阈值{daily_loss_limit_pct*100:.2f}%），仅允许减仓/卖出",
                    )

        # 检查最小现金比例（买入）
        min_cash_ratio = cfg.get("min_cash_ratio", 0.3)
        order_value = trade_value(symbol, quantity, price)
        if cash - order_value < total_assets * min_cash_ratio:
            return False, f"下单后现金将低于最小现金比例 ({min_cash_ratio*100}%)"
        
        # 检查总仓位上限
        max_exposure = cfg.get("max_total_exposure", 0.5)
        try:
            positions = self._get_positions()
            position_value = sum(
                trade_value(
                    str(p.get("symbol", "")),
                    float(p.get("quantity", 0) or 0),
                    float(p.get("current_price", 0) or 0),
                )
                for p in positions.get("positions", [])
            )
            current_exposure = position_value / total_assets if total_assets > 0 else 0
            new_exposure = (position_value + order_value) / total_assets if total_assets > 0 else 0
            if new_exposure > max_exposure:
                return False, f"下单后仓位将超过上限 ({max_exposure*100}%)"
        except Exception:
            pass
        
        # 检查单个持仓上限
        max_position_value = cfg.get("max_position_value", 50000)
        try:
            positions = self._get_positions()
            for p in positions.get("positions", []):
                if p.get("symbol") == symbol:
                    current_value = trade_value(
                        symbol,
                        float(p.get("quantity", 0) or 0),
                        float(p.get("current_price", 0) or 0),
                    )
                    new_value = current_value + order_value
                    if new_value > max_position_value:
                        return False, f"该股票持仓市值将超过上限 (${max_position_value})"
        except Exception:
            pass
        
        return True, ""

    def _execute_trade_with_risk_control(
        self, 
        action: str,
        symbol: str, 
        quantity: int, 
        strategy_info: dict[str, Any],
        confirmation_token: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        pair_recovery: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """执行交易（带风控）"""
        if _is_us_option_symbol(symbol):
            return {"success": False, "error": "风控拦截: Auto Trader 禁止期权交易", "submission_outcome": "not_submitted"}

        account_context = self._account_context()
        missing_context_fields = [
            key for key in ("owner_id", "account_id", "broker_provider") if not account_context.get(key)
        ]
        if missing_context_fields:
            return {
                "signal_id": f"AT-{uuid4().hex[:10].upper()}",
                "status": "failed",
                "created_at": datetime.now().isoformat(),
                "updated_at": datetime.now().isoformat(),
                "symbol": symbol,
                "action": action,
                "quantity": int(quantity),
                "reason": "missing_explicit_account_context",
                "error": "missing_explicit_account_context",
                "missing_account_context_fields": missing_context_fields,
                "submission_outcome": "not_submitted",
                "auto_executed": False,
                **account_context,
            }
        # 获取当前价格
        q = self._quote_last(symbol) or {}
        # A confirmation can arrive after the realtime quote window closes
        # (or when the quote gateway briefly returns no last price).  The
        # signal already contains the price used to create it, so use that as
        # a bounded fallback instead of rejecting an otherwise valid sell.
        realtime_price = _safe_float(q.get("last"), 0.0)
        # Limit orders should use the executable side of the book when the
        # broker provides it: sell at bid, buy at ask.  Submitting the last
        # trade can be rejected by Longbridge with 602035 when that last price
        # is outside the current bid/ask or no longer a valid quote level.
        executable_price = _safe_float(
            q.get("bid" if str(action).lower() == "sell" else "ask"), 0.0
        )
        if executable_price > 0:
            realtime_price = executable_price
        signal_price = _safe_float(strategy_info.get("suggested_price"), 0.0)
        price = realtime_price if realtime_price > 0 else signal_price
        if price <= 0:
            return {
                "success": False,
                "error": "无法获取有效价格",
                "price_source": "none",
                "submission_outcome": "not_submitted",
                "quote_error": q.get("error") if isinstance(q, dict) else None,
            }
        price_source = "realtime_quote" if realtime_price > 0 else "signal_suggested_price"

        self._scan_active_orders_cache = None
        active_ok, active_reason, active_detail = self._active_broker_order_guard(symbol, action)
        if not active_ok:
            return {
                "success": False,
                "error": f"risk_blocked:{active_reason}",
                "submission_outcome": "not_submitted",
                "active_order_guard": active_detail,
            }

        original_quantity = int(quantity)
        risk_quantity_meta: dict[str, Any] | None = None
        position_before_cost_price: Optional[float] = None
        if str(action).lower() == "buy":
            clipped_qty, risk_quantity_meta = self._max_buy_quantity_for_risk(symbol, original_quantity, float(price))
            if clipped_qty <= 0:
                return {
                    "success": False,
                    "error": f"风控拦截: risk_budget_too_small:{risk_quantity_meta.get('reason', '')}",
                    "submission_outcome": "not_submitted",
                    "risk_quantity": risk_quantity_meta,
                }
            quantity = int(clipped_qty)
        elif str(action).lower() == "sell":
            position_before_cost_price = self._get_position_cost_price(symbol)
            clipped_qty, risk_quantity_meta = self._max_sell_quantity_for_position(symbol, original_quantity)
            if clipped_qty <= 0:
                return {
                    "success": False,
                    "error": f"risk_blocked: no_available_position:{risk_quantity_meta.get('available_quantity', 0)}",
                    "submission_outcome": "not_submitted",
                    "risk_quantity": risk_quantity_meta,
                }
            quantity = int(clipped_qty)
        
        # 风控检查
        passed, reason = self._check_risk_limits(symbol, quantity, price, action=action)
        if not passed:
            return {"success": False, "error": f"风控拦截: {reason}", "submission_outcome": "not_submitted"}
        
        owner_id = str(account_context.get("owner_id") or "").strip() or None
        try:
            token = resolve_l3_confirmation_token(confirmation_token, owner_id=owner_id, root=_ROOT)
        except Exception as exc:
            return {
                "success": False,
                "error": f"交易执行失败: {exc}",
                "submission_outcome": "not_submitted",
                "manual_review_required": False,
            }

        if pair_recovery:
            try:
                scope = scope_key(account_context)
                session = worker_session.get()
                if scope != pair_recovery['scope'] or (session and (scope != session[0] or session[1].is_set())):
                    raise ValueError('pair_worker_account_changed_or_stopped')
                pair = PairConfig(**pair_recovery['config'])
                snapshot, ledger = broker_snapshot(self._pair_journal, scope, pair.market)
                legs = managed_positions(pair, snapshot, ledger, purpose=action, sell_symbol=symbol)
                quantities = {pair.long_symbol: legs[0]['quantity'], pair.short_symbol: legs[1]['quantity']}
                if symbol not in quantities or (action == 'sell' and quantity > quantities[symbol]) or (action == 'buy' and any(quantities.values())):
                    raise ValueError('pair_position_mismatch')
                if scope_key(self._account_context()) != scope or (session and session[1].is_set()):
                    raise ValueError('pair_worker_account_changed_or_stopped')
                self._pair_journal.reserve(scope, pair.pair_id, pair_recovery['config'], idempotency_key, symbol, action, quantity)
            except Exception as exc:
                return {'success': False, 'error': str(exc), 'submission_outcome': 'not_submitted'}

        # 从调用券商提交接口开始，任何无明确响应的异常都按“结果未知”处理。
        try:
            if token:
                result = self._execute_trade(
                    action,
                    symbol,
                    quantity,
                    price,
                    confirmation_token=token,
                    owner_id=owner_id,
                    client_request_id=idempotency_key,
                    account_context=account_context,
                )
            else:
                result = self._execute_trade(
                    action,
                    symbol,
                    quantity,
                    price,
                    owner_id=owner_id,
                    client_request_id=idempotency_key,
                    account_context=account_context,
                )
            ok = False
            if isinstance(result, dict):
                terminal_filled = self._broker_terminal_status(result.get("status") or result.get("order_status")) == "filled"
                if result.get("order_id"):
                    ok = True
                elif terminal_filled:
                    ok = True
            if not ok:
                err = ""
                if isinstance(result, dict):
                    err = str(result.get("error") or result.get("detail") or "")
                err = err or "交易执行失败: submit_order_not_accepted"
                err_lower = err.lower()
                if "602035" in err_lower or "wrong bid size" in err_lower:
                    # Longbridge uses this message when a limit price is not
                    # an executable quote level (usually a stale last price
                    # or an invalid tick). Keep the broker text in detail,
                    # but expose a useful, localized action to the UI.
                    err = (
                        "券商拒绝限价：当前价格不在有效买卖盘或不符合最小价位单位；"
                        "系统已优先使用买一/卖一，请刷新行情后重试。"
                    )
                unknown = bool(
                    isinstance(result, dict)
                    and (
                        result.get("transport_error")
                        or str(result.get("submission_outcome") or "").strip().lower() == "unknown"
                        or (bool(result.get("success")) and not result.get("order_id"))
                    )
                )
                if pair_recovery:
                    unknown = unknown or not isinstance(result, dict) or result.get('submission_outcome') != 'not_submitted'
                    if not unknown:
                        self._pair_journal.acknowledge(idempotency_key, unsent=True)
                return {
                    "success": False,
                    "error": err,
                    "result": result,
                    "submission_outcome": "unknown" if unknown else "not_submitted",
                    "manual_review_required": unknown,
                }
            
            if pair_recovery and result.get('order_id'):
                self._pair_journal.acknowledge(idempotency_key, str(result['order_id']))
            # 更新交易计数
            with self._lock:
                self._daily_trade_count += 1
                self._last_trade_date = datetime.now().strftime("%Y-%m-%d")

            self._persist_risk_state()
            
            filled_quantity = None
            avg_fill_price = None
            order_status = None
            if isinstance(result, dict):
                filled_quantity = result.get("filled_quantity") or result.get("filled_qty") or result.get("executed_quantity")
                avg_fill_price = result.get("avg_fill_price") or result.get("average_fill_price") or result.get("executed_price")
                order_status = result.get("status") or result.get("order_status")
            try:
                filled_qty_num = float(filled_quantity) if filled_quantity not in (None, "") else None
            except Exception:
                filled_qty_num = None
            try:
                avg_fill_num = float(avg_fill_price) if avg_fill_price not in (None, "") else None
            except Exception:
                avg_fill_num = None
            record_qty = int(filled_qty_num) if filled_qty_num is not None and filled_qty_num > 0 else int(quantity)
            record_price = float(avg_fill_num) if avg_fill_num is not None and avg_fill_num > 0 else float(price)

            # 记录交易
            trade_record = {
                "trade_id": f"AT-{uuid4().hex[:10].upper()}",
                "symbol": symbol,
                "action": action,
                "quantity": quantity,
                "requested_quantity": original_quantity,
                "price": price,
                "price_source": price_source,
                "submitted_quantity": int(quantity),
                "filled_quantity": filled_qty_num,
                "avg_fill_price": avg_fill_num,
                "order_status": order_status,
                "effective_quantity": record_qty,
                "effective_price": record_price,
                "value": record_qty * record_price,
                "strategy": strategy_info.get("strategy"),
                "strategy_score": strategy_info.get("composite_score"),
                "executed_at": datetime.now().isoformat(),
                "result": result,
            }
            if str(action).lower() == "sell" and isinstance(risk_quantity_meta, dict):
                trade_record["position_before_quantity"] = risk_quantity_meta.get("available_quantity")
                trade_record["position_before_cost_price"] = position_before_cost_price
            if idempotency_key:
                trade_record["idempotency_key"] = str(idempotency_key)
            if risk_quantity_meta and risk_quantity_meta.get("adjusted"):
                trade_record["risk_quantity_adjustment"] = risk_quantity_meta
            if isinstance(result, dict) and result.get("order_id"):
                trade_record["order_id"] = str(result.get("order_id"))
            
            with self._lock:
                self._executed_trades.append(trade_record)
                # 只保留最近100条记录
                if len(self._executed_trades) > 100:
                    self._executed_trades = self._executed_trades[-100:]
            
            return {
                "success": True,
                "trade_record": trade_record,
            }
        except Exception as e:
            return {
                "success": False,
                "error": f"交易提交结果未知: {e}",
                "submission_outcome": "unknown",
                "manual_review_required": True,
                "transport_error": True,
            }

    def preview_signal_execution(self, signal_id: str) -> dict[str, Any]:
        """Preview final submitted quantity and risk checks for a pending signal."""
        with self._lock:
            s = self._signals.get(signal_id)
        if not s:
            return {"ok": False, "error": "signal_not_found", "signal_id": signal_id}
        action = str(s.get("action", "buy")).lower()
        symbol = str(s.get("symbol") or "").strip().upper()
        requested_qty = max(0, _safe_int(s.get("quantity"), 0))
        if not symbol or requested_qty <= 0:
            return {"ok": False, "error": "invalid_signal", "signal_id": signal_id}
        q = self._quote_last(symbol) or {}
        price = float(q.get("last", 0) or s.get("suggested_price") or 0)
        if price <= 0:
            return {"ok": False, "error": "invalid_price", "signal_id": signal_id, "symbol": symbol}

        submitted_qty = requested_qty
        risk_quantity: dict[str, Any] | None = None
        if action == "buy":
            submitted_qty, risk_quantity = self._max_buy_quantity_for_risk(symbol, requested_qty, price)
        elif action == "sell":
            # Capture the live position snapshot used by the precheck. This
            # makes stale managed-position signals distinguishable from an
            # account-context/read failure in the UI and audit trail.
            positions_snapshot: dict[str, Any] = {}
            try:
                positions_snapshot = self._get_positions() or {}
            except Exception as exc:
                positions_snapshot = {"positions": [], "available": False, "error": str(exc)}
            available, positions_reason, _ = self._positions_confirmed(positions_snapshot)
            submitted_qty, risk_quantity = self._max_sell_quantity_for_position(
                symbol,
                requested_qty,
                positions=positions_snapshot,
            )
            if not available:
                risk_quantity["reason"] = "positions_unavailable"
                risk_quantity["positions_error"] = positions_reason
            risk_quantity["position_checked_at"] = datetime.now().isoformat()
        if submitted_qty <= 0:
            position_unavailable = (
                action == "sell"
                and isinstance(risk_quantity, dict)
                and risk_quantity.get("reason") == "positions_unavailable"
            )
            return {
                "ok": False,
                "passed": False,
                "error": "risk_budget_too_small" if action == "buy" else ("positions_unavailable" if position_unavailable else "no_available_position"),
                "signal_id": signal_id,
                "symbol": symbol,
                "action": action,
                "requested_quantity": requested_qty,
                "submitted_quantity": submitted_qty,
                "price": price,
                "risk_quantity": risk_quantity,
                "position_checked_at": risk_quantity.get("position_checked_at") if isinstance(risk_quantity, dict) else None,
                "positions_error": risk_quantity.get("positions_error") if isinstance(risk_quantity, dict) else None,
                "account_id": s.get("account_id"),
                "owner_id": s.get("owner_id"),
                "broker_provider": s.get("broker_provider"),
            }

        passed, reason = self._check_risk_limits(symbol, submitted_qty, price, action=action)
        return {
            "ok": True,
            "passed": bool(passed),
            "reason": reason,
            "signal_id": signal_id,
            "symbol": symbol,
            "action": action,
            "requested_quantity": requested_qty,
            "submitted_quantity": submitted_qty,
            "quantity_adjusted": submitted_qty != requested_qty,
            "price": price,
            "estimated_order_value": round(float(submitted_qty) * float(price), 4),
            "risk_quantity": risk_quantity,
            "quote": q,
            "account_id": s.get("account_id"),
            "owner_id": s.get("owner_id"),
            "broker_provider": s.get("broker_provider"),
        }

    @staticmethod
    def _broker_terminal_status(status: Any) -> str:
        raw = str(status or "").strip()
        if "." in raw:
            raw = raw.rsplit(".", 1)[-1]
        key = raw.lower().replace("_", "").replace("-", "").replace(" ", "")
        if key in {"filled", "fullfilled", "fullyfilled"}:
            return "filled"
        if key in {"canceled", "cancelled"}:
            return "cancelled"
        if key in {"rejected", "failed", "expired"}:
            return "failed"
        if key in {"partialfilled", "partiallyfilled"}:
            return "partial"
        if key in {"new", "submitted", "pending", "open", "waiting"}:
            return "open"
        return key or "unknown"

    def _merge_order_status_into_signal(self, signal: dict[str, Any], detail: dict[str, Any]) -> bool:
        if not isinstance(signal, dict) or not isinstance(detail, dict):
            return False
        changed = False
        status = detail.get("status") or detail.get("order_status")
        terminal = self._broker_terminal_status(status)
        if status not in (None, "") and signal.get("order_status") != status:
            signal["order_status"] = status
            changed = True
        filled_qty = detail.get("filled_quantity") or detail.get("filled_qty") or detail.get("executed_quantity")
        submitted_qty = detail.get("submitted_quantity") or detail.get("submittedQuantity") or detail.get("quantity")
        if filled_qty in (None, "") and terminal == "filled":
            filled_qty = submitted_qty
        avg_fill = detail.get("avg_fill_price") or detail.get("average_fill_price") or detail.get("executed_price")
        if submitted_qty not in (None, ""):
            sq = _safe_int(submitted_qty)
            if signal.get("submitted_quantity") != sq:
                signal["submitted_quantity"] = sq
                changed = True
        if filled_qty not in (None, ""):
            fq = _safe_float(filled_qty)
            if signal.get("filled_quantity") != fq:
                signal["filled_quantity"] = fq
                changed = True
        if avg_fill not in (None, ""):
            af = _safe_float(avg_fill)
            if signal.get("avg_fill_price") != af:
                signal["avg_fill_price"] = af
                changed = True
        if terminal == "filled":
            if signal.get("status") != "executed":
                signal["status"] = "executed"
                signal["executed_at"] = signal.get("executed_at") or datetime.now().isoformat()
                changed = True
            if signal.get("error") in {"sell_filled_but_position_not_reduced", "buy_filled_but_no_broker_position"}:
                signal.pop("error", None)
                changed = True
            pc = signal.get("position_consistency")
            if isinstance(pc, dict) and pc.get("reason") in {"sell_filled_but_position_not_reduced", "buy_filled_but_no_broker_position"}:
                signal.pop("position_consistency", None)
                changed = True
            if not signal.get("fill_risk_accounted"):
                action = str(signal.get("action") or "").strip().lower()
                fill_qty = max(0, _safe_int(signal.get("filled_quantity") or signal.get("submitted_quantity") or signal.get("quantity"), 0))
                fill_price = _safe_float(signal.get("avg_fill_price") or signal.get("suggested_price"), 0.0)
                if action == "sell" and fill_qty > 0 and fill_price > 0:
                    self._update_consecutive_loss_state_after_trade(
                        action,
                        str(signal.get("symbol") or ""),
                        fill_qty,
                        fill_price,
                        cost_price=self._safe_float(signal.get("position_before_cost_price"), None),
                    )
                signal["fill_risk_accounted"] = True
                signal["fill_risk_accounted_at"] = datetime.now().isoformat()
                changed = True
            execution = signal.get("execution_result") if isinstance(signal.get("execution_result"), dict) else {}
            trade = execution.get("trade_record") if isinstance(execution.get("trade_record"), dict) else None
            if isinstance(trade, dict):
                trade["filled_quantity"] = signal.get("filled_quantity")
                trade["avg_fill_price"] = signal.get("avg_fill_price")
                trade["order_status"] = status
                trade["effective_quantity"] = _safe_int(signal.get("filled_quantity"), _safe_int(trade.get("submitted_quantity"), 0))
                trade["effective_price"] = _safe_float(signal.get("avg_fill_price"), _safe_float(trade.get("price"), 0.0))
                trade["value"] = float(trade["effective_quantity"]) * float(trade["effective_price"])
        elif terminal in {"cancelled", "failed"}:
            next_status = "cancelled" if terminal == "cancelled" else "failed"
            if signal.get("status") != next_status:
                signal["status"] = next_status
                changed = True
            if terminal == "failed" and not signal.get("error"):
                signal["error"] = "broker_order_failed"
                changed = True
        elif terminal in {"open", "partial"}:
            next_status = "partially_filled" if terminal == "partial" else "submitted"
            if signal.get("status") != next_status:
                signal["status"] = next_status
                changed = True
        if changed:
            signal["broker_status_synced_at"] = datetime.now().isoformat()
            signal["updated_at"] = datetime.now().isoformat()
            signal["broker_order_detail"] = detail
        self._apply_external_position_exit_if_filled(signal)
        return changed

    def sync_signal_order_status(self, signal_id: str) -> dict[str, Any]:
        with self._lock:
            s = self._signals.get(signal_id)
            if not s:
                return {"ok": False, "error": "signal_not_found", "signal_id": signal_id}
            if s.get('pair_recovery'):
                try:
                    current_scope = scope_key(self._account_context())
                except ValueError:
                    current_scope = None
                if not current_scope or current_scope != s['pair_recovery']['scope']:
                    return {'ok': False, 'error': 'pair_account_scope_mismatch', 'signal_id': signal_id}
            order_id = str(s.get("order_id") or "").strip()
        if not order_id:
            if str(s.get("status") or "").strip().lower() == "submission_unknown":
                self._scan_active_orders_cache = None
                try:
                    data = self._get_active_orders() if self._get_active_orders else {"orders": [], "available": False}
                except Exception as exc:
                    return {
                        "ok": False,
                        "error": f"active_orders_unavailable:{exc}",
                        "signal_id": signal_id,
                    }
                rows = data.get("orders") if isinstance(data, dict) else None
                if isinstance(rows, list) and data.get("available") is not False:
                    symbol = _normalize_symbol(s.get("symbol"))
                    action = str(s.get("action") or "").strip().lower()
                    matches = []
                    for row in rows:
                        if not isinstance(row, dict) or _normalize_symbol(row.get("symbol")) != symbol:
                            continue
                        side = str(row.get("side") or row.get("action") or "").strip().lower()
                        side = "buy" if "buy" in side else "sell" if "sell" in side else side
                        if s.get('pair_trading') and row.get('remark') != 'mt-' + signal_id:
                            continue
                        if side == action and str(row.get("order_id") or "").strip():
                            matches.append(row)
                    if len(matches) == 1:
                        with self._lock:
                            s["order_id"] = str(matches[0].get("order_id"))
                            s["manual_review_required"] = False
                            s["submission_reconciled_at"] = datetime.now().isoformat()
                            self._merge_order_status_into_signal(s, matches[0])
                            order_id = str(s.get("order_id") or "")
                        self._persist_signals_to_disk()
                        if record_worker_position_fill(s).get("changed"):
                            self._persist_open_positions_snapshot()
                if not order_id:
                    return {
                        "ok": False,
                        "error": "submission_unknown_requires_manual_review",
                        "signal_id": signal_id,
                    }
            else:
                return {"ok": False, "error": "missing_order_id", "signal_id": signal_id}
        if not self._get_order_status:
            return {"ok": False, "error": "order_status_unavailable", "signal_id": signal_id, "order_id": order_id}
        try:
            detail = self._get_order_status(order_id)
        except Exception as exc:
            return {"ok": False, "error": str(exc), "signal_id": signal_id, "order_id": order_id}
        if not isinstance(detail, dict) or not detail:
            return {"ok": False, "error": "empty_order_status", "signal_id": signal_id, "order_id": order_id}
        with self._lock:
            s = self._signals.get(signal_id)
            if not s:
                return {"ok": False, "error": "signal_not_found", "signal_id": signal_id}
            changed = self._merge_order_status_into_signal(s, detail)
            signal_out = dict(s)
        if changed:
            self._persist_signals_to_disk()
            self._persist_open_positions_snapshot()
        consistency_res: dict[str, Any] | None = None
        if str(signal_out.get("status") or "").lower() == "executed":
            consistency_res = self.verify_signal_position_consistency(signal_id)
            if consistency_res.get("ok") and isinstance(consistency_res.get("signal"), dict):
                signal_out = consistency_res["signal"]
                changed = changed or bool(consistency_res.get("changed")) or bool(consistency_res.get("mismatch"))
                self._persist_open_positions_snapshot()
        ledger_res = record_worker_position_fill(signal_out)
        if ledger_res.get("changed"):
            self._persist_open_positions_snapshot()
        return {"ok": True, "changed": changed, "signal": signal_out, "order": detail, "position_consistency": consistency_res}

    def sync_open_order_statuses(self) -> dict[str, Any]:
        with self._lock:
            ids = [
                str(s.get("signal_id") or "")
                for s in self._signals.values()
                if isinstance(s, dict)
                and (
                    (
                        str(s.get("order_id") or "").strip()
                        and str(s.get("status") or "").lower() in {"executing", "submitted", "partially_filled"}
                    )
                    or str(s.get("status") or "").lower() == "submission_unknown"
                )
            ]
        synced = 0
        changed = 0
        errors: list[dict[str, Any]] = []
        for sid in ids:
            res = self.sync_signal_order_status(sid)
            if res.get("ok"):
                synced += 1
                if res.get("changed"):
                    changed += 1
            else:
                errors.append({"signal_id": sid, "error": res.get("error")})
        with self._lock:
            executed_ids = [
                str(s.get("signal_id") or "")
                for s in self._signals.values()
                if isinstance(s, dict)
                and str(s.get("status") or "").lower() == "executed"
                and not isinstance(s.get("position_consistency"), dict)
            ]
        for sid in executed_ids:
            res = self.verify_signal_position_consistency(sid)
            if isinstance(res.get("signal"), dict):
                ledger_res = record_worker_position_fill(res["signal"])
                if ledger_res.get("changed"):
                    self._persist_open_positions_snapshot()
            if res.get("ok") and res.get("mismatch"):
                changed += 1
            elif not res.get("ok"):
                errors.append({"signal_id": sid, "error": res.get("error")})
        return {"ok": True, "synced": synced, "changed": changed, "errors": errors}

    def verify_signal_position_consistency(self, signal_id: str) -> dict[str, Any]:
        with self._lock:
            s = self._signals.get(signal_id)
            if not isinstance(s, dict):
                return {"ok": False, "error": "signal_not_found", "signal_id": signal_id}
            action = str(s.get("action") or "").strip().lower()
            status = str(s.get("status") or "").strip().lower()
            symbol = _normalize_symbol(s.get("symbol"))
            expected_src = (
                s.get("filled_quantity")
                if s.get("filled_quantity") not in (None, "")
                else s.get("submitted_quantity")
                if s.get("submitted_quantity") not in (None, "")
                else s.get("quantity")
            )
            expected_qty = max(0, _safe_int(expected_src, 0))
            before_qty_raw = s.get("position_before_quantity")
            before_qty = _safe_int(before_qty_raw, 0) if before_qty_raw not in (None, "") else None
        if not symbol or action not in {"buy", "sell"}:
            return {"ok": False, "error": "invalid_signal", "signal_id": signal_id}
        if status not in {"executed", "position_mismatch"} or expected_qty <= 0:
            return {"ok": True, "checked": False, "reason": "not_executed_or_zero_quantity", "signal_id": signal_id}
        try:
            positions = self._get_positions() or {}
        except Exception as exc:
            return {"ok": False, "error": str(exc), "signal_id": signal_id}
        actual_qty = self._current_position_quantity(symbol, positions)
        mismatch = False
        reason = ""
        if action == "buy" and actual_qty < expected_qty:
            mismatch = True
            reason = "buy_filled_but_no_broker_position"
        elif action == "sell":
            if before_qty is not None:
                expected_after_qty = max(0, before_qty - expected_qty)
                if actual_qty > expected_after_qty:
                    mismatch = True
                    reason = "sell_filled_but_position_not_reduced"
            else:
                reason = "sell_position_before_quantity_unavailable"
        with self._lock:
            s = self._signals.get(signal_id)
            if not isinstance(s, dict):
                return {"ok": False, "error": "signal_not_found", "signal_id": signal_id}
            old_status = s.get("status")
            old_error = s.get("error")
            old_position_consistency = s.get("position_consistency")
            s["position_consistency_checked_at"] = datetime.now().isoformat()
            s["position_consistency"] = {
                "ok": not mismatch,
                "reason": reason,
                "actual_quantity": actual_qty,
                "expected_quantity": expected_qty,
                "position_before_quantity": before_qty,
            }
            if action == "sell" and before_qty is not None:
                s["position_consistency"]["expected_after_quantity"] = max(0, before_qty - expected_qty)
            changed = False
            if mismatch:
                changed = old_status != "position_mismatch" or old_error != reason
                s["previous_status"] = s.get("status")
                s["status"] = "position_mismatch"
                s["error"] = reason
            else:
                changed = old_status == "position_mismatch" or old_error in {
                    "sell_filled_but_position_not_reduced",
                    "buy_filled_but_no_broker_position",
                }
                if s.get("status") == "position_mismatch":
                    s["status"] = "executed"
                s.pop("error", None)
            if old_position_consistency != s.get("position_consistency"):
                changed = True
            s["updated_at"] = datetime.now().isoformat()
            signal_out = dict(s)
        self._persist_signals_to_disk()
        return {"ok": True, "mismatch": mismatch, "changed": changed, "signal": signal_out}

    def _restore_signals_on_boot(self) -> None:
        """
        Worker/API 进程重启后恢复最近的活动信号，避免同标的重复生成 pending。
        仅恢复：
        - pending / executing（未过期）
        - executed（最近 24h）
        - simulated（保留周期内，演练成交历史不能被下一次落盘覆盖）
        """
        now = datetime.now()
        restored: dict[str, dict[str, Any]] = {}
        current_owner_id = _auto_trader_owner_id()
        current_account_id = _auto_trader_account_id()
        current_broker_provider = _auto_trader_broker_provider()
        rows = load_persisted_signals(status="all")
        for s in rows:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("signal_id") or "").strip()
            st = str(s.get("status") or "").strip().lower()
            if not sid or not st:
                continue
            if not _signal_has_explicit_account_scope(s):
                continue
            row_owner_id = str(s.get("owner_id") or "").strip().lower()
            if current_owner_id and (not row_owner_id or row_owner_id != current_owner_id):
                continue
            row_account_id = str(s.get("account_id") or "").strip()
            if current_account_id and (not row_account_id or row_account_id != current_account_id):
                continue
            row_broker_provider = str(s.get("broker_provider") or "").strip().lower()
            if current_broker_provider and (not row_broker_provider or row_broker_provider != current_broker_provider):
                continue
            keep = False
            if st in {"pending", "executing"}:
                exp = _safe_parse_iso_datetime(s.get("expires_at"))
                keep = exp is None or now <= exp
            elif st in {"submitted", "partially_filled", "submission_unknown"}:
                keep = True
            elif st == "executed":
                dt = _safe_parse_iso_datetime(s.get("executed_at")) or _safe_parse_iso_datetime(s.get("updated_at")) or _safe_parse_iso_datetime(s.get("created_at"))
                keep = bool(dt and (now - dt) <= timedelta(hours=24))
            elif st == "simulated":
                dt = _safe_parse_iso_datetime(s.get("executed_at")) or _safe_parse_iso_datetime(s.get("updated_at")) or _safe_parse_iso_datetime(s.get("created_at"))
                keep = bool(dt and (now - dt) <= timedelta(days=AUTO_TRADER_TERMINAL_SIGNAL_KEEP_DAYS))
            if keep:
                restored[sid] = dict(s)
        if restored:
            self._signals.update(restored)

    def _restore_trade_history_from_signals(self) -> None:
        restored: list[dict[str, Any]] = []
        for signal in self._signals.values():
            if not isinstance(signal, dict):
                continue
            status = str(signal.get("status") or "").strip().lower()
            if status not in {"submitted", "partially_filled", "executed", "position_mismatch"}:
                continue
            execution = signal.get("execution_result") if isinstance(signal.get("execution_result"), dict) else {}
            trade = execution.get("trade_record") if isinstance(execution.get("trade_record"), dict) else {}
            row = dict(trade)
            row.setdefault("symbol", signal.get("symbol"))
            row.setdefault("action", signal.get("action"))
            row.setdefault("executed_at", signal.get("executed_at") or signal.get("updated_at") or signal.get("created_at"))
            row.setdefault("order_id", signal.get("order_id"))
            if row.get("symbol") and row.get("action") and row.get("executed_at"):
                restored.append(row)
        restored.sort(key=lambda x: str(x.get("executed_at") or ""))
        self._executed_trades = restored[-100:]

    def _restore_scan_counter_on_boot(self) -> None:
        """恢复“按市场扫描轮次计数”，worker 重启后仍沿用各市场已累计值。"""
        try:
            if not os.path.exists(AUTO_TRADER_SCAN_COUNTER_FILE):
                return
            raw = open(AUTO_TRADER_SCAN_COUNTER_FILE, "r", encoding="utf-8").read()
            if not raw.strip():
                return
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("bad_scan_counter_payload")

            # 新格式：按市场存储 reset_key / count
            keys_raw = data.get("reset_key_by_market")
            counts_raw = data.get("count_by_market")
            if isinstance(keys_raw, dict) and isinstance(counts_raw, dict):
                for m in ("us", "hk", "cn"):
                    self._scan_round_reset_key_by_market[m] = str(keys_raw.get(m) or "")
                    try:
                        self._scan_round_in_day_by_market[m] = max(0, int(counts_raw.get(m) or 0))
                    except Exception:
                        self._scan_round_in_day_by_market[m] = 0
                return

            # 兼容旧格式：date + count（迁移到当前市场）
            date_s = str(data.get("date") or "")
            cnt = max(0, int(data.get("count") or 0))
            cur_market = self._normalize_market(str(self._config.get("market", "us") or "us"))
            self._scan_round_reset_key_by_market[cur_market] = date_s
            self._scan_round_in_day_by_market[cur_market] = cnt
        except Exception:
            self._scan_round_reset_key_by_market = {"us": "", "hk": "", "cn": ""}
            self._scan_round_in_day_by_market = {"us": 0, "hk": 0, "cn": 0}

    @staticmethod
    def _normalize_market(market: str) -> str:
        m = str(market or "").strip().lower()
        if m in {"us", "hk", "cn"}:
            return m
        return "us"

    @staticmethod
    def _market_reset_key(market: str) -> str:
        """
        计数周期 key（市场结束即清零）：
        - us: 20:00 ET 清零
        - hk/cn: 16:00 Asia/Shanghai 清零
        """
        mk = AutoTraderService._normalize_market(market)
        if mk == "us":
            now_et = datetime.now(timezone.utc).astimezone(_ET)
            day = now_et.date()
            if now_et.timetz().replace(tzinfo=None) < dt_time(20, 0):
                day = day - timedelta(days=1)
            return day.isoformat()

        now_bj = datetime.now(timezone.utc).astimezone(_BJ)
        day = now_bj.date()
        if now_bj.timetz().replace(tzinfo=None) < dt_time(16, 0):
            day = day - timedelta(days=1)
        return day.isoformat()

    def _persist_scan_counter(self) -> None:
        """原子写入扫描计数文件。"""
        try:
            payload = {
                "updated_at": datetime.now().isoformat(),
                "reset_key_by_market": dict(self._scan_round_reset_key_by_market),
                "count_by_market": dict(self._scan_round_in_day_by_market),
            }
            tmp = f"{AUTO_TRADER_SCAN_COUNTER_FILE}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, AUTO_TRADER_SCAN_COUNTER_FILE)
        except Exception:
            pass

    def _build_worker_managed_open_positions(self) -> list[dict[str, Any]]:
        try:
            positions = self._get_positions() or {}
        except Exception:
            positions = {}
        rows = positions.get("positions", []) if isinstance(positions, dict) else []
        if not isinstance(rows, list):
            rows = []
        worker_ledger = _load_worker_positions_ledger(auto_trader_worker_positions_path())
        if worker_ledger.get("error"):
            logger.error("Worker position ledger unavailable: %s", worker_ledger["error"])
            return []
        worker_positions = worker_ledger.get("positions") if isinstance(worker_ledger.get("positions"), dict) else {}
        recorded_symbols = _worker_ledger_recorded_buy_symbols(worker_ledger)
        # Keep the signal-derived view as a migration fallback for positions
        # created before the durable Worker ledger was introduced.
        legacy_by_symbol = _extract_open_positions_from_signals(load_persisted_signals(status="all"))
        out: list[dict[str, Any]] = []
        for p in rows:
            if not isinstance(p, dict):
                continue
            symbol = _normalize_symbol(p.get("symbol"))
            if not symbol or _is_us_option_symbol(symbol):
                continue
            qty = max(0, _safe_int(p.get("quantity"), 0))
            if qty <= 0:
                continue
            ledger_row = worker_positions.get(symbol) if isinstance(worker_positions.get(symbol), dict) else None
            src = ledger_row or (None if symbol in recorded_symbols else legacy_by_symbol.get(symbol))
            if not isinstance(src, dict):
                continue
            if ledger_row:
                qty = min(qty, max(0, _safe_int(ledger_row.get("quantity"), 0)))
                if qty <= 0:
                    continue
            exec_result = src.get("execution_result") if isinstance(src.get("execution_result"), dict) else {}
            trade_record = exec_result.get("trade_record") if isinstance(exec_result.get("trade_record"), dict) else {}
            out.append(
                {
                    "symbol": symbol,
                    "quantity": qty,
                    "current_price": self._safe_float(p.get("current_price"), 0.0) or 0.0,
                    "cost_price": self._safe_float(
                        p.get("cost_price"),
                        self._safe_float(p.get("avg_cost"), self._safe_float(src.get("cost_price"), 0.0)),
                    ) or 0.0,
                    "market": p.get("market"),
                    "currency": p.get("currency"),
                    "opened_at": src.get("opened_at") or trade_record.get("executed_at") or src.get("executed_at") or src.get("updated_at") or src.get("created_at"),
                    "last_buy_signal_id": src.get("last_buy_signal_id") or src.get("signal_id"),
                    "last_buy_order_id": src.get("last_buy_order_id") or trade_record.get("order_id") or src.get("order_id"),
                    "strategy": src.get("strategy"),
                    "strategy_label": src.get("strategy_label"),
                    "strategy_params": src.get("strategy_params") if isinstance(src.get("strategy_params"), dict) else {},
                    "strategy_score": src.get("strategy_score"),
                    **self._account_context(),
                }
            )
        out.sort(key=lambda x: (str(x.get("opened_at") or ""), str(x.get("symbol") or "")), reverse=True)
        return out

    def _restore_simulated_positions_on_boot(self) -> None:
        path = _simulated_positions_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            if not isinstance(payload, dict):
                return
            context = self._account_context()
            for key in ("owner_id", "account_id", "broker_provider"):
                expected = str(context.get(key) or "").strip().lower()
                actual = str(payload.get(key) or "").strip().lower()
                if expected and expected != actual:
                    return
            rows = payload.get("positions")
            if not isinstance(rows, list):
                return
            restored: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                symbol = _normalize_symbol(row.get("symbol"))
                quantity = max(0, _safe_int(row.get("quantity"), 0))
                if not symbol or quantity <= 0 or _is_us_option_symbol(symbol):
                    continue
                restored.append({**row, "symbol": symbol, "quantity": quantity, "simulated": True})
            with self._lock:
                self._simulated_positions = restored
        except FileNotFoundError:
            return
        except Exception:
            logger.exception("failed to restore simulated stock positions")

    def _persist_simulated_positions(self) -> None:
        if not self._signal_store_writable:
            return
        path = _simulated_positions_path()
        try:
            with self._lock:
                rows = deepcopy(self._simulated_positions)
            payload = {
                "version": 1,
                "updated_at": datetime.now().isoformat(),
                **self._account_context(),
                "positions": rows,
            }
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except Exception:
            logger.exception("failed to persist simulated stock positions")

    def _simulated_position_rows(self, *, refresh_quotes: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            rows = deepcopy(self._simulated_positions)
        if refresh_quotes:
            for row in rows:
                try:
                    quote = self._quote_last(str(row.get("symbol") or "")) or {}
                    current_price = self._safe_float(quote.get("last"), None)
                    if current_price is not None and current_price > 0:
                        row["current_price"] = current_price
                except Exception:
                    pass
                if not row.get("current_price"):
                    row["current_price"] = row.get("cost_price")
        return rows

    def _apply_simulated_fill(self, signal: dict[str, Any]) -> None:
        symbol = _normalize_symbol(signal.get("symbol"))
        action = str(signal.get("action") or "").strip().lower()
        requested = max(0, _safe_int(signal.get("quantity"), 0))
        price = self._safe_float(signal.get("suggested_price"), 0.0) or 0.0
        if not symbol or action not in {"buy", "sell"} or requested <= 0:
            return

        with self._lock:
            existing = next(
                (row for row in self._simulated_positions if _normalize_symbol(row.get("symbol")) == symbol),
                None,
            )
            before_qty = max(0, _safe_int((existing or {}).get("quantity"), 0))
            before_cost = self._safe_float((existing or {}).get("cost_price"), 0.0) or 0.0
            if action == "buy":
                filled = requested
                after_qty = before_qty + filled
                cost_price = (
                    ((before_cost * before_qty) + (price * filled)) / after_qty
                    if after_qty > 0 and price > 0
                    else before_cost or price
                )
                row = dict(existing or {})
                row.update(
                    {
                        "symbol": symbol,
                        "quantity": after_qty,
                        "cost_price": round(float(cost_price or 0.0), 6),
                        "current_price": price or cost_price,
                        "opened_at": row.get("opened_at") or signal.get("executed_at") or signal.get("created_at"),
                        "updated_at": signal.get("executed_at") or signal.get("created_at"),
                        "last_buy_signal_id": signal.get("signal_id"),
                        "strategy": signal.get("strategy"),
                        "strategy_label": signal.get("strategy_label"),
                        "strategy_params": deepcopy(signal.get("strategy_params") or {}),
                        "strategy_score": signal.get("strategy_score"),
                        "simulated": True,
                        **self._account_context(),
                    }
                )
                if existing is None:
                    self._simulated_positions.append(row)
                else:
                    existing.clear()
                    existing.update(row)
            else:
                filled = min(requested, before_qty)
                after_qty = before_qty - filled
                signal["quantity"] = filled
                signal["realized_pnl"] = round((price - before_cost) * filled, 4) if price > 0 and before_cost > 0 else None
                if existing is not None and after_qty > 0:
                    existing["quantity"] = after_qty
                    existing["current_price"] = price or existing.get("current_price")
                    existing["updated_at"] = signal.get("executed_at") or signal.get("created_at")
                elif existing is not None:
                    self._simulated_positions.remove(existing)
            signal["filled_quantity"] = filled
            signal["avg_fill_price"] = price or None
            signal["position_before_quantity"] = before_qty
            signal["position_before_cost_price"] = before_cost or None
            signal["position_after_quantity"] = after_qty
        self._persist_simulated_positions()

    def _managed_open_positions_by_symbol(self) -> dict[str, dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        try:
            restored = self._restored_open_positions
            if isinstance(restored, list):
                rows.extend([r for r in restored if isinstance(r, dict)])
        except Exception:
            pass
        try:
            rows.extend(self._build_worker_managed_open_positions())
        except Exception:
            pass
        worker_ledger = _load_worker_positions_ledger(auto_trader_worker_positions_path())
        if worker_ledger.get("error"):
            return {}
        worker_positions = worker_ledger.get("positions") if isinstance(worker_ledger.get("positions"), dict) else {}
        recorded_symbols = _worker_ledger_recorded_buy_symbols(worker_ledger)
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            sym = _normalize_symbol(row.get("symbol"))
            qty = max(0, _safe_int(row.get("quantity"), 0))
            if sym in recorded_symbols:
                ledger_row = worker_positions.get(sym) if isinstance(worker_positions.get(sym), dict) else None
                qty = min(qty, max(0, _safe_int((ledger_row or {}).get("quantity"), 0)))
            if sym and qty > 0:
                out[sym] = {**row, "quantity": qty}
        return out

    def _external_managed_open_positions_by_symbol(self, cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
        pm = cfg.get("position_management") if isinstance(cfg.get("position_management"), dict) else {}
        if not bool(pm.get("enabled", False)) or str(pm.get("mode") or "exit_only").strip().lower() != "exit_only":
            return {}
        fallback_profile = str(pm.get("default_profile") or "hard_stop_take_profit")
        out: dict[str, dict[str, Any]] = {}
        for symbol, row in _external_managed_positions().items():
            if _is_us_option_symbol(symbol):
                continue
            profile_id, profile = _position_management_profile(row.get("profile"), fallback_profile)
            quantity = max(0, _safe_int(row.get("quantity"), 0))
            if quantity <= 0:
                continue
            out[symbol] = {
                **row,
                "symbol": symbol,
                "quantity": quantity,
                "management_source": "external_adopted",
                "management_profile": profile_id,
                "management_profile_config": profile,
                "exit_only": True,
            }
        return out

    def _persist_open_positions_snapshot(self) -> None:
        state_path = _open_state_snapshot_path()
        if _load_worker_positions_ledger(auto_trader_worker_positions_path()).get("error"):
            logger.error("preserving open-position snapshot because Worker ledger is unreadable")
            return
        rows = self._build_worker_managed_open_positions()
        if not rows:
            _remove_open_state_snapshot(state_path)
            with self._lock:
                self._restored_open_positions = []
            return
        payload = {
            "saved_at": datetime.now().isoformat(),
            **self._account_context(),
            "positions": rows,
        }
        _save_open_state_snapshot(payload, state_path)
        with self._lock:
            self._restored_open_positions = deepcopy(rows)

    def _restore_open_positions_on_boot(self) -> None:
        state_path = _open_state_snapshot_path()
        snap = _load_open_state_snapshot(state_path)
        legacy_snap = {}
        if not snap and state_path != AUTO_TRADER_OPEN_STATE_FILE:
            legacy_snap = _load_open_state_snapshot(AUTO_TRADER_OPEN_STATE_FILE)
            legacy_rows = legacy_snap.get("positions") if isinstance(legacy_snap.get("positions"), list) else []
            if legacy_rows:
                with self._lock:
                    self._restored_open_positions = []
                    self._restored_open_positions_meta = {
                        "restored": False,
                        "source": "legacy_snapshot_ignored",
                        "count": 0,
                        "saved_at": legacy_snap.get("saved_at") if isinstance(legacy_snap, dict) else None,
                        "restore_incomplete": False,
                        "reason": "legacy_unscoped_snapshot_ignored",
                        "legacy_open_state_snapshot_path": AUTO_TRADER_OPEN_STATE_FILE,
                        **self._account_context(),
                    }
                return
        snap_rows = snap.get("positions") if isinstance(snap.get("positions"), list) else []
        worker_ledger = _load_worker_positions_ledger(auto_trader_worker_positions_path())
        if worker_ledger.get("error"):
            with self._lock:
                self._restored_open_positions = []
                self._restored_open_positions_meta = {
                    "restored": False,
                    "source": "snapshot_rejected",
                    "count": 0,
                    "restore_incomplete": True,
                    "reason": worker_ledger["error"],
                    **self._account_context(),
                }
            return
        recorded_symbols = _worker_ledger_recorded_buy_symbols(worker_ledger)
        worker_positions = worker_ledger.get("positions") if isinstance(worker_ledger.get("positions"), dict) else {}
        positions_ok, positions_err, positions_data = self._positions_confirmed()
        live_rows = self._build_worker_managed_open_positions()
        broker_symbols: set[str] = set()
        broker_rows = positions_data.get("positions", []) if isinstance(positions_data, dict) else []
        if isinstance(broker_rows, list):
            for broker_row in broker_rows:
                if not isinstance(broker_row, dict):
                    continue
                broker_symbol = _normalize_symbol(broker_row.get("symbol"))
                broker_qty = max(0, _safe_int(broker_row.get("quantity"), 0))
                if broker_symbol and broker_qty > 0:
                    broker_symbols.add(broker_symbol)
        live_by_symbol = {_normalize_symbol(r.get("symbol")): r for r in live_rows if _normalize_symbol(r.get("symbol"))}
        restored: list[dict[str, Any]] = []
        source = "none"
        current_account_id = _auto_trader_account_id()
        current_broker_provider = _auto_trader_broker_provider()
        snap_account_id = str(snap.get("account_id") or "").strip() if isinstance(snap, dict) else ""
        snap_broker_provider = str(snap.get("broker_provider") or "").strip().lower() if isinstance(snap, dict) else ""
        if snap_rows and current_account_id and not snap_account_id:
            with self._lock:
                self._restored_open_positions = []
                self._restored_open_positions_meta = {
                    "restored": False,
                    "source": "snapshot_rejected",
                    "count": 0,
                    "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                    "positions_available": positions_ok,
                    "positions_error": positions_err,
                    "restore_incomplete": True,
                    "reason": "snapshot_account_missing",
                    **self._account_context(),
                }
            return
        if snap_rows and current_broker_provider and not snap_broker_provider:
            with self._lock:
                self._restored_open_positions = []
                self._restored_open_positions_meta = {
                    "restored": False,
                    "source": "snapshot_rejected",
                    "count": 0,
                    "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                    "positions_available": positions_ok,
                    "positions_error": positions_err,
                    "restore_incomplete": True,
                    "reason": "snapshot_broker_missing",
                    **self._account_context(),
                }
            return
        if snap_rows and current_account_id and snap_account_id and snap_account_id != current_account_id:
            with self._lock:
                self._restored_open_positions = []
                self._restored_open_positions_meta = {
                    "restored": False,
                    "source": "snapshot_rejected",
                    "count": 0,
                    "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                    "positions_available": positions_ok,
                    "positions_error": positions_err,
                    "restore_incomplete": True,
                    "reason": "snapshot_account_mismatch",
                    "snapshot_account_id": snap_account_id,
                    **self._account_context(),
                }
            return
        if snap_rows and current_broker_provider and snap_broker_provider and snap_broker_provider != current_broker_provider:
            with self._lock:
                self._restored_open_positions = []
                self._restored_open_positions_meta = {
                    "restored": False,
                    "source": "snapshot_rejected",
                    "count": 0,
                    "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                    "positions_available": positions_ok,
                    "positions_error": positions_err,
                    "restore_incomplete": True,
                    "reason": "snapshot_broker_mismatch",
                    "snapshot_broker_provider": snap_broker_provider,
                    **self._account_context(),
                }
            return
        if snap_rows:
            for row in snap_rows:
                if not isinstance(row, dict):
                    continue
                symbol = _normalize_symbol(row.get("symbol"))
                if not symbol:
                    continue
                if symbol in recorded_symbols and symbol not in worker_positions:
                    continue
                if positions_ok and symbol not in broker_symbols:
                    continue
                merged = dict(row)
                if symbol in live_by_symbol:
                    merged.update(live_by_symbol[symbol])
                qty = max(0, _safe_int(merged.get("quantity"), 0))
                if symbol in recorded_symbols:
                    qty = min(qty, max(0, _safe_int(worker_positions[symbol].get("quantity"), 0)))
                if qty <= 0:
                    continue
                merged["quantity"] = qty
                restored.append(merged)
            if restored:
                source = "snapshot"
        if (not restored) and live_rows:
            restored = deepcopy(live_rows)
            source = "broker_signals"
        if restored:
            with self._lock:
                self._restored_open_positions = restored
                self._restored_open_positions_meta = {
                    "restored": True,
                    "source": source,
                    "count": len(restored),
                    "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                    "positions_available": positions_ok,
                    "positions_error": positions_err,
                    **self._account_context(),
                }
            payload = {
                "saved_at": datetime.now().isoformat(),
                **self._account_context(),
                "positions": restored,
            }
            _save_open_state_snapshot(payload, state_path)
            return
        if snap_rows and not positions_ok:
            with self._lock:
                self._restored_open_positions = []
                self._restored_open_positions_meta = {
                    "restored": False,
                    "source": "snapshot_unconfirmed",
                    "count": 0,
                    "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                    "positions_available": False,
                    "positions_error": positions_err,
                    "restore_incomplete": True,
                    "reason": "snapshot_exists_but_positions_unavailable",
                    **self._account_context(),
                }
            return
        _remove_open_state_snapshot(state_path)
        with self._lock:
            self._restored_open_positions = []
            self._restored_open_positions_meta = {
                "restored": False,
                "source": "none",
                "count": 0,
                "saved_at": snap.get("saved_at") if isinstance(snap, dict) else None,
                "positions_available": positions_ok,
                "positions_error": positions_err,
                **self._account_context(),
            }

    def _bump_scan_round_in_day(self, market: str) -> int:
        """
        当前 run_scan_once 调用时：按市场自增“今日第几次”并落盘。
        清零规则按市场结束时刻：
        - us: 20:00 ET
        - hk/cn: 16:00 北京时间
        """
        changed = False
        for m in ("us", "hk", "cn"):
            key_now = self._market_reset_key(m)
            if self._scan_round_reset_key_by_market.get(m) != key_now:
                self._scan_round_reset_key_by_market[m] = key_now
                self._scan_round_in_day_by_market[m] = 0
                changed = True

        mk = self._normalize_market(market)
        self._scan_round_in_day_by_market[mk] = int(self._scan_round_in_day_by_market.get(mk, 0) or 0) + 1
        changed = True

        if changed:
            self._persist_scan_counter()

        return int(self._scan_round_in_day_by_market.get(mk, 0) or 0)

    def _scan_round_by_market_snapshot(self) -> dict[str, int]:
        return {m: int(self._scan_round_in_day_by_market.get(m, 0) or 0) for m in ("us", "hk", "cn")}

    @staticmethod
    def _parse_iso_datetime_for_age(val: Any) -> Optional[datetime]:
        if val is None:
            return None
        s = str(val).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except Exception:
            return None
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt

    @staticmethod
    def _sanitize_research_allocation_ctx(ctx: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
        if not isinstance(ctx, dict):
            return None
        out = {k: v for k, v in ctx.items() if k != "weights"}
        w = ctx.get("weights")
        if isinstance(w, dict):
            out["symbol_count"] = len(w)
        return out

    def _build_research_allocation_context(self, cfg: dict[str, Any]) -> dict[str, Any]:
        """读取 research 快照，构建本轮扫描可用的分配权重（仅买入数量裁剪用）。"""
        ctx: dict[str, Any] = {
            "enabled": False,
            "applied": False,
            "reason": "disabled",
            "weights": {},
            "meta": {},
        }
        if not bool(cfg.get("research_allocation_enabled")):
            return ctx
        ctx["enabled"] = True
        try:
            from api.auto_trader_research import get_research_snapshot, get_research_snapshot_history_result

            snap_id = str(cfg.get("research_allocation_snapshot_id") or "").strip()
            snap_market = str(cfg.get("market") or "us")
            if snap_id:
                snap = get_research_snapshot_history_result(
                    market=snap_market,
                    history_type="research",
                    snapshot_id=snap_id,
                )
                if not isinstance(snap, dict) or not snap:
                    snap = get_research_snapshot()
            else:
                snap = get_research_snapshot()
        except Exception:
            snap = {}
        if not isinstance(snap, dict) or not snap:
            ctx["reason"] = "no_snapshot"
            return ctx
        max_age = int(cfg.get("research_allocation_max_age_minutes", 0) or 0)
        if max_age > 0:
            dt = self._parse_iso_datetime_for_age(snap.get("generated_at"))
            if dt is None:
                ctx["reason"] = "invalid_generated_at"
                return ctx
            age_sec = (datetime.now() - dt).total_seconds()
            if age_sec > max_age * 60:
                ctx["reason"] = "snapshot_stale"
                ctx["meta"] = {"generated_at": snap.get("generated_at"), "max_age_minutes": max_age}
                return ctx
        snap_mkt = str(snap.get("market") or "").strip().lower()
        cfg_mkt = str(cfg.get("market") or "us").strip().lower()
        if snap_mkt and cfg_mkt and snap_mkt != cfg_mkt:
            ctx["reason"] = "market_mismatch"
            ctx["meta"] = {"snapshot_market": snap_mkt, "config_market": cfg_mkt}
            return ctx
        plan = snap.get("allocation_plan")
        if not isinstance(plan, list) or not plan:
            ctx["reason"] = "empty_plan"
            return ctx
        weights: dict[str, float] = {}
        for row in plan:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol") or "").strip().upper()
            if not sym:
                continue
            try:
                w = float(row.get("weight") or 0.0)
            except Exception:
                w = 0.0
            if w > 0:
                weights[sym] = w
        if not weights:
            ctx["reason"] = "no_weights"
            return ctx
        ctx["applied"] = True
        ctx["reason"] = "ok"
        ctx["weights"] = weights
        rg = snap.get("regime_gating") if isinstance(snap.get("regime_gating"), dict) else {}
        ctx["meta"] = {
            "version": snap.get("version"),
            "generated_at": snap.get("generated_at"),
            "effective_exposure": rg.get("effective_exposure"),
        }
        return ctx

    def _resolve_buy_quantity(self, symbol: str, cfg: dict[str, Any]) -> int:
        q = self._quote_last(symbol) or {}
        price = float(q.get("last", 0) or 0)
        if price <= 0:
            return max(1, int(cfg.get("order_quantity", 100) or 100))
        try:
            account = self._get_account() or {}
        except Exception:
            account = {}
        base_qty: int
        try:
            qty = self._pipeline.size_order(
                symbol=symbol,
                price=price,
                account=account,
                bars_days=int(cfg.get("signal_bars_days", 90) or 90),
                kline=str(cfg.get("kline", "1d")),
                config=cfg,
            )
            if qty > 0:
                base_qty = int(qty)
            else:
                base_qty = max(1, int(cfg.get("order_quantity", 100) or 100))
        except Exception:
            base_qty = max(1, int(cfg.get("order_quantity", 100) or 100))

        # 统一的单标的市值上限裁剪：无论是否启用 research allocation，都先限制最大股数。
        try:
            max_pos = float(cfg.get("max_position_value", 50000) or 50000)
        except Exception:
            max_pos = 50000.0
        max_qty_pos = int(max_pos / price) if price > 0 else base_qty
        max_qty_pos = max(1, max_qty_pos)
        base_qty = max(1, min(base_qty, max_qty_pos))
        base_qty, _clip_meta = self._max_buy_quantity_for_risk(
            symbol,
            base_qty,
            price,
            account=account,
            cfg=cfg,
        )
        base_qty = max(1, int(base_qty or 0))

        # 港股/A股必须按证券的实际最小交易单位下单。查询失败时保持原数量，
        # 由交易层做最终校验，避免因行情/静态信息短暂不可用而误放大仓位。
        if self._get_lot_size and not str(symbol or "").upper().endswith(".US"):
            try:
                lot_size = max(1, int(self._get_lot_size(symbol) or 1))
                if lot_size > 1 and base_qty % lot_size:
                    rounded_qty = ((base_qty + lot_size - 1) // lot_size) * lot_size
                    # 不因手数修正突破单标的市值上限；这种情况交给交易层返回
                    # 可操作的 lot_size 错误，而不是静默放大风险。
                    if price <= 0 or rounded_qty * price <= max_pos:
                        base_qty = rounded_qty
            except Exception:
                pass

        rctx = getattr(self, "_research_scan_ctx", None)
        if not isinstance(rctx, dict) or not rctx.get("applied"):
            return base_qty
        sym_u = str(symbol).strip().upper()
        w = rctx.get("weights", {}).get(sym_u) if isinstance(rctx.get("weights"), dict) else None
        if w is None:
            return base_qty
        try:
            equity = float(account.get("total_assets") or account.get("net_assets") or 0.0)
        except Exception:
            equity = 0.0
        if equity <= 0 or price <= 0:
            return base_qty
        try:
            scale = float(cfg.get("research_allocation_notional_scale", 1.0) or 1.0)
        except Exception:
            scale = 1.0
        scale = max(0.01, min(scale, 3.0))
        target_value = equity * float(w) * scale
        qty_res = int(target_value / price)
        if qty_res < 1:
            return base_qty
        qty_res = max(1, min(qty_res, max_qty_pos))
        return max(1, min(base_qty, qty_res))

    def _detect_signal(self, symbol: str, strategy_name: str, days: int, kline: str, target: str = "buy", relaxed_mode: bool = False) -> bool:
        bars = self._fetch_bars_for_scan(symbol, days, kline)
        if len(bars) < 25:
            return False
        sfn = get_strategy(strategy_name, None)
        now = sfn(bars, 0)
        if relaxed_mode:
            return now == target
        prev = sfn(bars[:-1], 0)
        return prev != target and now == target

    def _create_and_execute_signal(
        self,
        action: str,
        symbol: str,
        strategy_row: dict[str, Any],
        quantity: int,
        reason: str = "strong_stock_best_strategy_signal",
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """创建信号并立即执行（全自动模式）"""
        q = self._quote_last(symbol) or {}
        sid = f"AT-{uuid4().hex[:10].upper()}"
        now = datetime.now()
        
        signal = {
            "signal_id": sid,
            "status": "executing",  # 直接变为执行中
            "created_at": now.isoformat(),
            "execution_started_at": now.isoformat(),
            "symbol": symbol,
            "action": action,
            "quantity": int(quantity),
            "suggested_price": q.get("last"),
            "market_change_pct": q.get("change_pct"),
            "strategy": strategy_row.get("strategy"),
            "strategy_label": strategy_row.get("strategy_label"),
            "strategy_score": strategy_row.get("composite_score"),
            "reason": reason,
            "auto_executed": True,
            **self._account_context(),
        }
        sp0 = strategy_row.get("strategy_params")
        if isinstance(sp0, dict) and sp0:
            signal["strategy_params"] = dict(sp0)
        src0 = strategy_row.get("scoring_source")
        if isinstance(src0, str) and src0.strip():
            signal["scoring_source"] = src0.strip()
        if extra:
            signal.update(extra)
        
        with self._lock:
            self._signals[sid] = signal
        self._persist_signals_to_disk()
        
        # 立即执行交易
        dispatch = {'idempotency_key': sid, 'pair_recovery': extra['pair_recovery']} if extra and extra.get('pair_recovery') else {}
        exec_result = self._execute_trade_with_risk_control(action, symbol, quantity, strategy_row, **dispatch)
        if exec_result.get("success"):
            trade_record = exec_result.get("trade_record") if isinstance(exec_result.get("trade_record"), dict) else {}
            submitted_qty = _safe_int(trade_record.get("submitted_quantity"), _safe_int(trade_record.get("quantity"), int(quantity)))
            requested_qty = _safe_int(trade_record.get("requested_quantity"), int(quantity))
            signal["quantity"] = submitted_qty
            if requested_qty != submitted_qty:
                signal["requested_quantity"] = requested_qty
                signal["risk_quantity_adjustment"] = trade_record.get("risk_quantity_adjustment")
            if trade_record.get("filled_quantity") is not None:
                signal["filled_quantity"] = trade_record.get("filled_quantity")
            if trade_record.get("avg_fill_price") is not None:
                signal["avg_fill_price"] = trade_record.get("avg_fill_price")
            if trade_record.get("position_before_quantity") is not None:
                signal["position_before_quantity"] = trade_record.get("position_before_quantity")
            if trade_record.get("position_before_cost_price") is not None:
                signal["position_before_cost_price"] = trade_record.get("position_before_cost_price")
            if trade_record.get("order_id"):
                signal["order_id"] = str(trade_record.get("order_id"))
            if trade_record.get("order_status") is not None:
                signal["order_status"] = trade_record.get("order_status")
        
        # 更新信号状态
        if exec_result.get("success"):
            signal["status"] = "submitted" if signal.get("order_id") else "executed"
            signal["submission_outcome"] = "submitted"
            if self._broker_terminal_status(signal.get("order_status")) == "filled":
                signal["status"] = "executed"
                signal["executed_at"] = datetime.now().isoformat()
            signal["execution_result"] = exec_result
        else:
            outcome = str(exec_result.get("submission_outcome") or "unknown").strip().lower()
            if exec_result.get("manual_review_required") or outcome not in {"not_submitted", "unknown"}:
                outcome = "unknown"
            signal["submission_outcome"] = outcome
            signal["status"] = "submission_unknown" if outcome == "unknown" else "failed"
            signal["error"] = exec_result.get("error")
            if outcome == "unknown":
                signal["manual_review_required"] = True
                signal["submission_outcome"] = "unknown"
                signal["manual_review_reason"] = "entry_submit_outcome_unknown"
            signal["execution_result"] = exec_result
        
        signal["updated_at"] = datetime.now().isoformat()
        self._persist_signals_to_disk()
        if exec_result.get("success") and signal.get("order_id") and self._get_order_status:
            self.sync_signal_order_status(sid)
        record_worker_position_fill(signal)
        self._apply_external_position_exit_if_filled(signal)
        self._persist_open_positions_snapshot()
        
        # 发送通知
        self._push_execution_result(signal, exec_result)
        
        return signal

    def _apply_external_position_exit_if_filled(self, signal: dict[str, Any]) -> None:
        management = signal.get("position_management") if isinstance(signal.get("position_management"), dict) else {}
        if str(management.get("source") or "") != "external_adopted":
            return
        if str(signal.get("action") or "").strip().lower() != "sell":
            return
        if str(signal.get("status") or "").strip().lower() != "executed":
            return
        if bool(signal.get("external_position_ledger_applied")):
            return
        quantity = max(
            0,
            _safe_int(
                signal.get("filled_quantity")
                if signal.get("filled_quantity") not in (None, "")
                else signal.get("submitted_quantity")
                if signal.get("submitted_quantity") not in (None, "")
                else signal.get("quantity"),
                0,
            ),
        )
        if quantity <= 0:
            return
        _apply_external_position_sell(
            str(signal.get("symbol") or ""),
            quantity,
            signal_id=str(signal.get("signal_id") or "") or None,
            order_id=str(signal.get("order_id") or "") or None,
        )
        signal["external_position_ledger_applied"] = True
        signal["external_position_ledger_applied_at"] = datetime.now(timezone.utc).isoformat()

    def _create_simulated_signal(
        self,
        action: str,
        symbol: str,
        strategy_row: dict[str, Any],
        quantity: int,
        reason: str = "dry_run_signal",
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        q = self._quote_last(symbol) or {}
        sid = f"AT-{uuid4().hex[:10].upper()}"
        now = datetime.now()
        signal = {
            "signal_id": sid,
            "status": "simulated",
            "created_at": now.isoformat(),
            "executed_at": now.isoformat(),
            "symbol": symbol,
            "action": action,
            "quantity": int(quantity),
            "suggested_price": q.get("last"),
            "market_change_pct": q.get("change_pct"),
            "strategy": strategy_row.get("strategy"),
            "strategy_label": strategy_row.get("strategy_label"),
            "strategy_score": strategy_row.get("composite_score"),
            "reason": reason,
            "auto_executed": False,
            **self._account_context(),
            "dry_run": True,
            "note": "只读演练模式，未真实下单",
        }
        sp1 = strategy_row.get("strategy_params")
        if isinstance(sp1, dict) and sp1:
            signal["strategy_params"] = dict(sp1)
        src1 = strategy_row.get("scoring_source")
        if isinstance(src1, str) and src1.strip():
            signal["scoring_source"] = src1.strip()
        if extra:
            signal.update(extra)
        self._apply_simulated_fill(signal)
        with self._lock:
            self._signals[sid] = signal
        self._persist_signals_to_disk()
        return signal

    def _push_execution_result(self, signal: dict[str, Any], exec_result: dict[str, Any]) -> bool:
        """推送执行结果到飞书"""
        try:
            from api.notification_preferences import should_send_full_auto_execution

            if not should_send_full_auto_execution(success=bool(exec_result.get("success"))):
                return False
        except Exception:
            pass
        if exec_result.get("success"):
            trade = exec_result.get("trade_record", {})
            terminal_fill = str(signal.get("status") or "").strip().lower() == "executed"
            event_label = "成交" if terminal_fill else "订单提交"
            price = self._safe_float(trade.get("avg_fill_price"), None)
            if price is None:
                price = self._safe_float(trade.get("price"), 0.0) or 0.0
            text = (
                f"[AutoTrader 全自动{event_label}成功]\n"
                f"信号ID: {signal['signal_id']}\n"
                f"标的: {signal['symbol']}\n"
                f"方向: {'买入' if signal.get('action') == 'buy' else '卖出'}\n"
                f"数量: {signal['quantity']} 股\n"
                f"参考价: ${price:.2f}\n"
                f"参考金额: ${(self._safe_float(trade.get('value'), 0.0) or 0.0):.2f}\n"
                f"策略: {signal.get('strategy_label') or signal.get('strategy')}\n"
                f"策略评分: {signal.get('strategy_score')}\n"
                f"风控检查: 通过\n"
                f"时间: {signal.get('executed_at') or signal.get('submitted_at') or signal.get('updated_at') or signal.get('created_at')}"
            )
        else:
            text = (
                "[AutoTrader 全自动交易执行失败]\n"
                f"信号ID: {signal['signal_id']}\n"
                f"标的: {signal['symbol']}\n"
                f"方向: {'买入' if signal.get('action') == 'buy' else '卖出'} {signal['quantity']} 股\n"
                f"策略: {signal.get('strategy_label') or signal.get('strategy')}\n"
                f"失败原因: {exec_result.get('error', '未知错误')}\n"
                f"时间: {signal['created_at']}"
            )
        return self._send_feishu(text)

    def pair_portfolio_backtest(
        self,
        market: str = "us",
        days: int = 180,
        kline: str = "1d",
        initial_capital: float = 100000.0,
    ) -> dict[str, Any]:
        with self._lock:
            cfg = dict(self._config)
        return run_pair_portfolio_backtest(
            fetch_bars=self._fetch_bars,
            pair_pool=normalize_pair_pool(cfg.get("pair_pool")),
            market=market,
            strategies=list(cfg.get(
                "strategies",
                list_strategy_names(),
            )),
            days=days,
            kline=kline,
            initial_capital=initial_capital,
            max_single_ratio=0.2,
            max_total_ratio=0.5,
        )

    def _should_auto_execute(self) -> bool:
        """检查是否应该自动执行"""
        with self._lock:
            cfg = dict(self._config)
        return cfg.get("auto_execute", False)

    def _can_open_symbol_now(self, symbol: str, cfg: dict[str, Any], action: str = "buy") -> tuple[bool, str]:
        """防重单保护：统一走 Guard 管线。"""
        ok, reason, _ = self._can_open_symbol_now_verbose(symbol, cfg, action)
        return ok, reason

    def _active_broker_order_guard(self, symbol: str, action: str) -> tuple[bool, str, dict[str, Any]]:
        if self._get_active_orders is None:
            return True, "", {"guard": "active_broker_orders", "passed": True, "reason": "provider_unconfigured"}
        data = self._scan_active_orders_cache
        if data is None:
            try:
                loaded = self._get_active_orders()
                data = loaded if isinstance(loaded, dict) else {"available": False, "error": "invalid_active_orders_payload"}
            except Exception as exc:
                data = {"available": False, "error": str(exc)}
            self._scan_active_orders_cache = data
        orders = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(orders, list) or data.get("available") is False:
            reason = str(data.get("error") or "active_orders_unavailable") if isinstance(data, dict) else "active_orders_unavailable"
            return False, f"active_orders_unconfirmed:{reason}", {
                "guard": "active_broker_orders",
                "passed": False,
                "reason": reason,
            }
        target_symbol = _normalize_symbol(symbol)
        target_action = str(action or "").strip().lower()
        for row in orders:
            if not isinstance(row, dict) or _normalize_symbol(row.get("symbol")) != target_symbol:
                continue
            side = str(row.get("side") or row.get("action") or "").strip().lower()
            if "buy" in side:
                side = "buy"
            elif "sell" in side:
                side = "sell"
            if side != target_action:
                continue
            return False, "active_broker_order_exists", {
                "guard": "active_broker_orders",
                "passed": False,
                "reason": "active_broker_order_exists",
                "order_id": row.get("order_id"),
                "status": row.get("status") or row.get("order_status"),
            }
        return True, "", {"guard": "active_broker_orders", "passed": True, "reason": ""}

    def _can_open_symbol_now_verbose(
        self, symbol: str, cfg: dict[str, Any], action: str = "buy"
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        """防重单保护（返回详细链路）。"""
        sym_u = str(symbol).upper().strip()
        act_l = str(action).lower().strip()
        broker_ok, broker_reason, broker_trace = self._active_broker_order_guard(sym_u, act_l)
        if not broker_ok:
            return False, broker_reason, [broker_trace]
        with self._lock:
            mismatch = next(
                (
                    dict(s)
                    for s in self._signals.values()
                    if str(s.get("symbol", "") or "").upper().strip() == sym_u
                    and str(s.get("status", "") or "").lower().strip() == "position_mismatch"
                    and not s.get("manual_resolution")
                ),
                None,
            )
            if mismatch:
                return (
                    False,
                    "position_mismatch_unresolved",
                    [
                        {
                            "guard": "position_consistency",
                            "passed": False,
                            "reason": "position_mismatch_unresolved",
                            "signal_id": mismatch.get("signal_id"),
                        }
                    ],
                )
            now = datetime.now()
            active_signal = None
            for candidate in self._signals.values():
                if str(candidate.get("symbol") or "").upper().strip() != sym_u:
                    continue
                if str(candidate.get("action") or "").lower().strip() != act_l:
                    continue
                status = str(candidate.get("status") or "").lower().strip()
                if status not in {"pending", "executing", "submitted", "partially_filled", "submission_unknown"}:
                    continue
                if status in {"pending", "executing"}:
                    expires_at = _safe_parse_iso_datetime(candidate.get("expires_at"))
                    if expires_at is not None and now > expires_at:
                        continue
                active_signal = dict(candidate)
                break
            if active_signal:
                return (
                    False,
                    "active_signal_exists",
                    [
                        {
                            "guard": "active_signal",
                            "passed": False,
                            "reason": "active_signal_exists",
                            "signal_id": active_signal.get("signal_id"),
                            "status": active_signal.get("status"),
                        }
                    ],
                )
            trades = list(self._executed_trades)
            # 将当前内存中的 pending/executing 信号也纳入“已执行”集合，
            # 用于冷却/每日次数限制，避免 worker 重启后重复生成同标的待确认单。
            for s in self._signals.values():
                st = str(s.get("status", "") or "").lower().strip()
                if st not in {"pending", "executing", "submitted", "partially_filled", "submission_unknown"}:
                    continue
                s_sym = str(s.get("symbol", "") or "").upper().strip()
                if s_sym != sym_u:
                    continue
                s_act = str(s.get("action", "") or "").lower().strip()
                if s_act != act_l:
                    continue
                if st in {"pending", "executing"}:
                    expires_at = _safe_parse_iso_datetime(s.get("expires_at"))
                    if expires_at is not None and now > expires_at:
                        continue
                ts = s.get("executed_at") or s.get("created_at") or s.get("updated_at")
                if not ts:
                    continue
                trades.append({"symbol": s_sym, "action": s_act, "executed_at": ts})
        try:
            positions = self._get_positions() or {}
        except Exception:
            positions = {}
        if bool(cfg.get("dry_run_mode", False)):
            simulated_rows = self._simulated_position_rows(refresh_quotes=False)
            real_rows = positions.get("positions", []) if isinstance(positions.get("positions"), list) else []
            positions = {**positions, "positions": [*real_rows, *simulated_rows]}
        if act_l == "buy":
            position_cfg = cfg.get("position_management") if isinstance(cfg.get("position_management"), dict) else {}
            if bool(position_cfg.get("block_new_entries_same_symbol", True)) and sym_u in _external_managed_positions():
                return (
                    False,
                    "external_managed_position_entry_block",
                    [{"guard": "external_managed_position", "passed": False, "reason": "external_managed_position_entry_block"}],
                )
            positions_ok, positions_reason, positions = self._positions_confirmed(positions)
            if not positions_ok:
                return (
                    False,
                    f"positions_unconfirmed:{positions_reason}",
                    [{"guard": "positions_confirmed", "passed": False, "reason": positions_reason}],
                )
            recovery_ok, recovery_reason = self._startup_recovery_allows_new_buys()
            if not recovery_ok:
                return (
                    False,
                    f"startup_recovery_block:{recovery_reason}",
                    [{"guard": "startup_recovery", "passed": False, "reason": recovery_reason}],
                )
        return self._pipeline.check_guards_verbose(
            symbol=symbol,
            action=action,
            config=cfg,
            executed_trades=trades,
            positions=positions,
        )

    def _check_portfolio_risk_budget(
        self,
        cfg: dict[str, Any],
        action: str,
        scan_created: dict[str, int],
    ) -> tuple[bool, str]:
        """组合风险预算：限制同向集中与并发持仓。"""
        if str(action).lower() != "buy":
            return True, ""
        max_new_buys = int(cfg.get("same_direction_max_new_orders_per_scan", 2) or 0)
        if max_new_buys > 0 and int(scan_created.get("buy", 0)) >= max_new_buys:
            return False, f"same_direction_new_order_limit:{max_new_buys}"
        max_longs = int(cfg.get("max_concurrent_long_positions", 8) or 0)
        if max_longs > 0:
            try:
                positions = self._get_positions() or {}
                if bool(cfg.get("dry_run_mode", False)):
                    simulated_rows = self._simulated_position_rows(refresh_quotes=False)
                    real_rows = positions.get("positions", []) if isinstance(positions.get("positions"), list) else []
                    by_symbol = {
                        _normalize_symbol(row.get("symbol")): row
                        for row in [*real_rows, *simulated_rows]
                        if isinstance(row, dict) and _normalize_symbol(row.get("symbol"))
                    }
                    positions = {**positions, "positions": list(by_symbol.values())}
                positions_ok, positions_reason, positions = self._positions_confirmed(positions)
                if not positions_ok:
                    return False, f"positions_unconfirmed:{positions_reason}"
                active_longs = [
                    p
                    for p in positions.get("positions", [])
                    if float(p.get("quantity", 0) or 0) > 0
                ]
                if len(active_longs) >= max_longs:
                    return False, f"max_concurrent_long_positions:{max_longs}"
            except Exception as exc:
                return False, f"positions_unconfirmed:{type(exc).__name__}:{exc}"
        return True, ""

    def _entry_decision_trace(
        self,
        entry_decision: Any,
        strategy_row: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if entry_decision is None:
            return {"entry": "exception"}
        meta = getattr(entry_decision, "metadata", {}) or {}
        if not isinstance(meta, dict):
            meta = {}
        trace: dict[str, Any] = {
            "entry": getattr(entry_decision, "reason", ""),
            "entry_rule": meta.get("entry_rule"),
            "entry_meta": dict(meta),
        }
        if isinstance(strategy_row, dict):
            trace["strategy"] = strategy_row.get("strategy")
            trace["strategy_label"] = strategy_row.get("strategy_label")
            trace["strategy_score"] = strategy_row.get("composite_score")
            if isinstance(strategy_row.get("strategy_params"), dict):
                trace["strategy_params"] = dict(strategy_row.get("strategy_params") or {})
        return trace

    def _entry_reason_label(self, reason: str) -> str:
        mapping = {
            "no_buy_signal": "策略当前未给出买入信号",
            "insufficient_bars": "K线数据不足",
            "no_breakout": "未突破前高",
            "breakout_no_volume": "突破但量能不足",
            "no_mean_reversion_signal": "均值回归条件未满足",
            "exception": "入场判断异常",
        }
        return mapping.get(str(reason or ""), str(reason or "-"))

    def _build_no_signal_diagnostics(
        self,
        decision_log: list[dict[str, Any]],
        cfg: dict[str, Any],
        *,
        skipped_no_signal: int,
        strong_count: int,
        buy_scan_target_count: int,
    ) -> dict[str, Any]:
        reason_counts: dict[str, int] = {}
        entry_rule_counts: dict[str, int] = {}
        signal_counts: dict[str, int] = {}
        examples: list[dict[str, Any]] = []
        strict_cross_waiting = 0
        latest_bar_count = 0

        for row in decision_log:
            if not isinstance(row, dict):
                continue
            if str(row.get("side") or "").lower() != "buy":
                continue
            reason_raw = str(row.get("reason") or "")
            if not reason_raw.startswith("entry_miss:"):
                continue
            code = reason_raw.split(":", 1)[1] or "unknown"
            reason_counts[code] = int(reason_counts.get(code, 0)) + 1
            trace = row.get("trace") if isinstance(row.get("trace"), dict) else {}
            meta = trace.get("entry_meta") if isinstance(trace.get("entry_meta"), dict) else {}
            entry_rule = str(trace.get("entry_rule") or meta.get("entry_rule") or cfg.get("entry_rule") or "strategy_cross")
            entry_rule_counts[entry_rule] = int(entry_rule_counts.get(entry_rule, 0)) + 1
            current_signal = str(meta.get("current_signal") or "").strip()
            if current_signal:
                signal_counts[current_signal] = int(signal_counts.get(current_signal, 0)) + 1
            if bool(meta.get("strict_cross_waiting")):
                strict_cross_waiting += 1
            try:
                latest_bar_count = max(latest_bar_count, int(meta.get("bar_count", 0) or 0))
            except Exception:
                pass
            if len(examples) < 8:
                examples.append(
                    {
                        "symbol": row.get("symbol"),
                        "reason": code,
                        "reason_label": self._entry_reason_label(code),
                        "entry_rule": entry_rule,
                        "strategy": trace.get("strategy"),
                        "strategy_label": trace.get("strategy_label"),
                        "strategy_score": trace.get("strategy_score"),
                        "bar_count": meta.get("bar_count"),
                        "required_bars": meta.get("required_bars"),
                        "kline": meta.get("kline"),
                        "last_bar_time": meta.get("last_bar_time"),
                        "last_close": meta.get("last_close"),
                        "current_signal": meta.get("current_signal"),
                        "previous_signal": meta.get("previous_signal"),
                        "relaxed_mode": meta.get("relaxed_mode"),
                        "prev_high": meta.get("prev_high"),
                        "volume_ratio": meta.get("volume_ratio"),
                        "volume_ratio_threshold": meta.get("volume_ratio_threshold"),
                        "rsi14": meta.get("rsi14"),
                        "rsi_threshold": meta.get("rsi_threshold"),
                        "deviation_pct": meta.get("deviation_pct"),
                        "deviation_threshold": meta.get("deviation_threshold"),
                    }
                )

        top_reason = ""
        if reason_counts:
            top_reason = sorted(reason_counts.items(), key=lambda x: x[1], reverse=True)[0][0]

        suggestions: list[str] = []
        if buy_scan_target_count <= 0:
            suggestions.append("本轮没有进入买入评分队列；请先检查股票池、强势股筛选和当前市场是否匹配。")
        if int(reason_counts.get("insufficient_bars", 0) or 0) > 0:
            suggestions.append("K线不足时，先确认券商历史K线能拉到当前周期；30分钟K可适当增大 signal_bars_days 或先用 1小时/日K验证链路。")
        if strict_cross_waiting > 0 and not bool(cfg.get("signal_relaxed_mode", False)):
            suggestions.append("发现当前K线仍是 buy 但上一根也是 buy：严格模式只认“刚从非buy切到buy”，演练时可开启宽松信号模式观察触发频率。")
        if int(reason_counts.get("no_buy_signal", 0) or 0) > 0:
            suggestions.append("策略交叉无买点时，优先检查候选评分策略是否过多或过严；可减少候选策略、切换模板，或用突破/均值回归入场规则做对照。")
        if int(reason_counts.get("breakout_no_volume", 0) or 0) > 0:
            suggestions.append("突破但量能不足时，可把突破量能阈值从 1.20 降到 1.00-1.10，或缩短回看周期。")
        if int(reason_counts.get("no_breakout", 0) or 0) > 0:
            suggestions.append("未突破前高说明当前更偏震荡；可切到均值回归模板，或降低突破回看根数。")
        if int(reason_counts.get("no_mean_reversion_signal", 0) or 0) > 0:
            suggestions.append("均值回归无信号时，可把 RSI 阈值适当提高，或把 MA20 偏离阈值降低到 1%-1.5%。")
        if strong_count <= 0:
            suggestions.append("强势股数量为 0 时，先扩大股票池或 top_n，再排查策略参数。")
        if not suggestions and skipped_no_signal > 0:
            suggestions.append("本轮未触发买入，但链路已跑通；继续观察下一轮，或临时开启宽松模式验证策略输出。")

        return {
            "buy_no_signal_count": int(sum(reason_counts.values())),
            "total_no_signal_count": int(skipped_no_signal),
            "top_reason": top_reason,
            "top_reason_label": self._entry_reason_label(top_reason) if top_reason else "",
            "reason_counts": reason_counts,
            "entry_rule_counts": entry_rule_counts,
            "strategy_signal_counts": signal_counts,
            "strict_cross_waiting_count": strict_cross_waiting,
            "latest_bar_count": latest_bar_count,
            "examples": examples,
            "suggestions": suggestions[:5],
        }

    def _build_no_signal_suggestions(self, summary: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
        skipped = summary.get("skipped", {}) or {}
        suggestions: list[str] = []
        diag = summary.get("no_signal_diagnostics") if isinstance(summary.get("no_signal_diagnostics"), dict) else {}
        for tip in (diag.get("suggestions") or []) if isinstance(diag, dict) else []:
            if isinstance(tip, str) and tip and tip not in suggestions:
                suggestions.append(tip)
        if int(skipped.get("score_error", 0) or 0) > 0:
            suggestions.append("检查评分失败标的，清理无效代码；可保留“自动剔除无效代码”为开启。")
        if int(skipped.get("no_signal", 0) or 0) > 0:
            if not bool(cfg.get("signal_relaxed_mode", False)):
                suggestions.append("可开启“宽松信号模式”，由“新触发 buy”改为“当前为 buy 即触发”。")
            suggestions.append("可缩短K线周期（如 1h -> 30m/5m/1m）或扩大 top_n，提升信号出现概率。")
        if int(summary.get("strong_count", 0) or 0) <= 0:
            suggestions.append("当前未筛出强势股，建议扩充股票池或切换市场。")
        if bool(cfg.get("pair_mode")):
            suggestions.append("若配对模式信号偏少，可临时关闭配对模式验证单票流程。")
        active_template = str(cfg.get("active_template", "custom"))
        if int(skipped.get("no_signal", 0) or 0) > 0:
            if active_template == "trend":
                suggestions.append("当前模板为趋势，若行情震荡可切到“均值回归”模板。")
            elif active_template == "mean_reversion":
                suggestions.append("当前模板为均值回归，若行情单边可切到“趋势”模板。")
            elif active_template == "defensive":
                suggestions.append("防守模板信号较少属正常，若想提高频率可切到“趋势”模板。")
            else:
                suggestions.append("可尝试模板切换：趋势 -> 均值回归，观察信号覆盖变化。")
        deduped: list[str] = []
        for item in suggestions:
            if item and item not in deduped:
                deduped.append(item)
        return deduped[:4]

    def _push_observer_hint_if_needed(self, summary: dict[str, Any], cfg: dict[str, Any]) -> bool:
        """连续N轮无信号时推送观察模式提示。"""
        if not bool(cfg.get("observer_mode_enabled", True)):
            with self._lock:
                self._consecutive_no_signal_rounds = 0
                self._last_observer_hint_round = 0
            return False

        created = int(summary.get("created_signals", 0) or 0)
        if created > 0:
            with self._lock:
                self._consecutive_no_signal_rounds = 0
                self._last_observer_hint_round = 0
            return False

        with self._lock:
            self._consecutive_no_signal_rounds += 1
            rounds = self._consecutive_no_signal_rounds
            last_hint_round = self._last_observer_hint_round

        threshold = max(1, int(cfg.get("observer_no_signal_rounds", 3) or 3))
        if rounds < threshold:
            return False
        # Once overdue, keep trying until one send succeeds; then repeat every N no-signal rounds.
        if last_hint_round > 0 and rounds - last_hint_round < threshold:
            return False

        skipped = summary.get("skipped", {}) or {}
        strong = summary.get("strong_stocks", []) or []
        top_text = ", ".join(
            f"{x.get('symbol')}({x.get('strength_score', '-')})"
            for x in strong[:5]
            if x.get("symbol")
        ) or "无"
        suggestions = self._build_no_signal_suggestions(summary, cfg)
        suggest_text = "\n".join(f"- {s}" for s in suggestions) if suggestions else "- 维持当前参数，等待下一轮信号。"
        invalids = summary.get("invalid_symbol_errors", []) or []
        invalid_text = "\n".join(f"- {e}" for e in invalids[:3]) if invalids else "- 无"

        try:
            from api.notification_preferences import should_send_observer_digest

            if not should_send_observer_digest():
                return False
        except Exception:
            pass

        text = (
            "[AutoTrader 观察模式提示]\n"
            f"连续无信号轮数: {rounds} (阈值: {threshold})\n"
            f"扫描模式: {'ETF配对' if cfg.get('pair_mode') else '强势股'} | 交易模式: {'全自动' if cfg.get('auto_execute') else '半自动'}\n"
            f"本轮强势股数量: {summary.get('strong_count', 0)}\n"
            f"跳过统计: 无信号 {skipped.get('no_signal', 0)} / 评分失败 {skipped.get('score_error', 0)} / 已有活跃信号 {skipped.get('has_active_signal', 0)} / 异常 {skipped.get('exception', 0)}\n"
            f"强势股Top: {top_text}\n"
            "无效代码摘要:\n"
            f"{invalid_text}\n"
            "建议参数调整:\n"
            f"{suggest_text}"
        )
        ok = self._send_feishu(text)
        if ok:
            with self._lock:
                self._last_observer_hint_round = rounds
                self._last_observer_push_at = datetime.now().isoformat()
        return ok

    def run_scan_once(self, market: Optional[str] = None, *, pair_only: bool = False) -> dict[str, Any]:
        """执行一次扫描（全自动模式）"""
        if not self._scan_lock.acquire(blocking=False):
            return {
                "ok": False,
                "skipped": True,
                "reason": "scan_already_in_progress",
                "scan_time": datetime.now().isoformat(),
            }
        started = time.perf_counter()
        self._research_scan_ctx = None
        self._scan_active_orders_cache = None
        previous_pipeline = self._pipeline
        try:
            with self._lock:
                cfg = dict(self._config)
            if market:
                cfg = self.market_channel_config(market, cfg)
                # Pipeline guards and sizing must use the channel override
                # while the scan runs, without persisting it globally.
                self._pipeline = self._make_pipeline(cfg)
            self._research_scan_ctx = self._build_research_allocation_context(cfg)
            return self._run_scan_once_inner(cfg, started, pair_only=pair_only)
        finally:
            self._pipeline = previous_pipeline
            self._last_research_allocation_ctx = self._sanitize_research_allocation_ctx(self._research_scan_ctx)
            self._research_scan_ctx = None
            cache_lock = getattr(self, "_scan_bars_cache_lock", None)
            if cache_lock is None:
                cache_lock = threading.RLock()
                self._scan_bars_cache_lock = cache_lock
            with cache_lock:
                self._scan_bars_cache.clear()
            self._scan_active_orders_cache = None
            self._scan_lock.release()

    def _fetch_bars_for_scan(self, symbol: str, days: int, kline: str) -> list[Bar]:
        cache_lock = getattr(self, "_scan_bars_cache_lock", None)
        if cache_lock is None:
            # A few lightweight callers construct the service with object.__new__
            # for isolated tests; production instances initialize this in __init__.
            cache_lock = threading.RLock()
            self._scan_bars_cache_lock = cache_lock
        symbol_key = str(symbol or "").strip().upper()
        requested_days = max(1, int(days))
        kline_key = str(kline).strip().lower()
        key = (symbol_key, requested_days, kline_key)
        with cache_lock:
            cached = self._scan_bars_cache.get(key)
        if cached is not None:
            return cached

        # A scan commonly asks for 60/90/120 calendar days of the same bars.
        # Reuse a larger window and trim it by timestamp instead of issuing a
        # second broker request for every symbol.
        with cache_lock:
            supersets = [
                (cached_days, rows)
                for (cached_symbol, cached_days, cached_kline), rows in self._scan_bars_cache.items()
                if cached_symbol == symbol_key
                and cached_kline == kline_key
                and cached_days > requested_days
                and isinstance(rows, list)
            ]
        if supersets:
            cached_days, rows = min(supersets, key=lambda item: item[0])
            try:
                parsed = []
                for row in rows:
                    raw = getattr(row, "date", None)
                    if isinstance(raw, datetime):
                        stamp = raw
                    else:
                        stamp = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=timezone.utc)
                    else:
                        stamp = stamp.astimezone(timezone.utc)
                    parsed.append((stamp, row))
                latest = max(stamp for stamp, _ in parsed)
                cutoff = latest - timedelta(days=requested_days)
                trimmed = [row for stamp, row in parsed if stamp >= cutoff]
                if trimmed:
                    with cache_lock:
                        self._scan_bars_cache[key] = trimmed
                    return trimmed
            except Exception:
                # Cache reuse is an optimization; a malformed timestamp must
                # fall back to the normal broker fetch path.
                pass
        bars = self._fetch_bars(symbol, days, kline)
        with cache_lock:
            self._scan_bars_cache[key] = bars
        return bars

    def _pair_scan_bars(self, symbol: str, days: int, kline: str, *, source: str | None = None) -> list[Bar]:
        store = self._pair_bar_store
        return store.load(source if source is not None else store.source(), symbol, days, kline,
                          lambda span: self._fetch_bars_for_scan(symbol, span, kline))

    def _pair_trading_state_path(self) -> str:
        return os.path.splitext(_risk_state_path())[0] + "__etf_pairs.json"

    def _restore_pair_trading_state(self) -> None:
        path = self._pair_trading_state_path()
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
            self._pair_trading_controller.restore(payload.get("runtime", payload))
        except FileNotFoundError:
            return
        except Exception as exc:
            logger.warning("ETF pair state restore failed: %s", exc)

    def _persist_pair_trading_state(self) -> None:
        path = self._pair_trading_state_path()
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            temporary = path + ".tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump({"updated_at": datetime.now().isoformat(), "runtime": self._pair_trading_controller.snapshot()}, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except Exception as exc:
            logger.warning("ETF pair state persistence failed: %s", exc)

    def _pair_leg_signal(self, symbol: str, cfg: dict[str, Any]) -> tuple[Optional[dict[str, Any]], float, Optional[Any], Optional[str]]:
        """Return the best strategy row, bounded score and entry decision for one ETF leg."""
        try:
            scored = self.score_strategies(
                symbol=symbol,
                strategies=list(cfg["strategies"]),
                days=int(cfg["backtest_days"]),
                kline=cfg["kline"],
                strategy_params_map=cfg.get("strategy_params_map") if isinstance(cfg.get("strategy_params_map"), dict) else None,
                cfg=cfg,
                cache_pair_5m=True,
            )
        except Exception as exc:
            return None, 0.0, None, f"score_exception:{type(exc).__name__}"
        if not scored:
            return None, 0.0, None, "score_empty"
        best = scored[0]
        if best.get("error"):
            return best, 0.0, None, f"score_error:{best.get('error')}"
        entry_decision = None
        try:
            report_pair_progress("entry", symbol=symbol, kline=cfg["kline"])
            entry_pipeline, fundamental_selection = self._entry_pipeline_for_symbol(symbol, cfg)
            entry_decision = entry_pipeline.evaluate_entry(
                ScanContext(
                    symbol=symbol,
                    strategy_name=best["strategy"],
                    bars_days=int(cfg["signal_bars_days"]),
                    kline=cfg["kline"],
                    relaxed_mode=bool(cfg.get("signal_relaxed_mode", False)),
                    strategy_params=_strategy_params_for_scan_context(best),
                ),
                **({"fetch_bars": self._pair_scan_bars} if getattr(self, "_pair_bar_store", None) else {}),
            )
            entry_decision.metadata["fundamental_selection"] = fundamental_selection
        except Exception as exc:
            return best, 0.0, None, f"entry_exception:{type(exc).__name__}"
        raw = self._safe_float(best.get("composite_score"), 0.0) or 0.0
        # Strategy scores are not guaranteed to share a stable scale across
        # strategies, so compress them to [0, 1] and give a controlled boost
        # to a confirmed entry signal.  The pair controller then compares the
        # two legs symmetrically.
        try:
            bounded = 1.0 / (1.0 + pow(2.718281828, -raw / 10.0))
        except Exception:
            bounded = 0.5
        base_score = bounded
        entry_signal = bool(getattr(entry_decision, "should_enter", False))
        if entry_signal:
            bounded = max(bounded, 0.75)
        final_score = max(0.0, min(1.0, float(bounded)))
        detail = {key: best.get(key) for key in (
            "strategy", "total_return_pct", "est_cost_pct", "max_drawdown_pct", "sharpe_ratio", "score_components", "composite_score",
        )}
        if "history_bar_closed_at" in best:
            detail.update(history_bar_closed_at=best["history_bar_closed_at"], history_reused=best["history_reused"])
        detail.update(base_score=base_score, entry_signal=entry_signal, final_score=final_score)
        return {**best, "pair_score_detail": detail}, final_score, entry_decision, None

    def _pair_position_snapshot(self, symbol: str, positions: Optional[dict[str, Any]]) -> dict[str, Any]:
        quantity = max(0, int(self._current_position_quantity(symbol, positions) or 0))
        row: dict[str, Any] = {"symbol": symbol, "quantity": quantity}
        try:
            data = positions if isinstance(positions, dict) else (self._get_positions() or {})
            rows = data.get("positions", []) if isinstance(data, dict) else []
            for item in rows if isinstance(rows, list) else []:
                if isinstance(item, dict) and str(item.get("symbol") or "").upper() == str(symbol).upper():
                    row.update(item)
                    row["quantity"] = quantity
                    break
        except Exception:
            pass
        return row

    def _pair_create_signal(
        self,
        action: str,
        symbol: str,
        strategy_row: dict[str, Any],
        quantity: int,
        cfg: dict[str, Any],
        reason: str,
        extra: dict[str, Any],
        auto_execute: bool,
        dry_run_mode: bool,
    ) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        if cfg.get('_pair_recovery'):
            extra = {**extra, 'pair_recovery': cfg['_pair_recovery']}
        if quantity <= 0:
            return None, {"symbol": symbol, "action": action, "result": "skipped", "reason": "zero_quantity"}
        try:
            if action == "sell" and not bool(cfg.get("auto_sell_enabled", False)):
                auto_execute_for_signal = False
            else:
                auto_execute_for_signal = auto_execute
            if auto_execute_for_signal:
                signal = self._create_and_execute_signal(action, symbol, strategy_row, quantity, reason=reason, extra=extra)
                return signal, {"symbol": symbol, "action": action, "result": signal.get("status", "executed"), "signal_id": signal.get("signal_id"), "reason": signal.get("reason", reason), "error": signal.get("error"), "order_id": signal.get("order_id"), "submission_outcome": signal.get("submission_outcome"), "pair_trading": extra.get("pair_trading", {})}
            if dry_run_mode:
                quote = self._quote_last(symbol) or {}
                base = self._safe_float((quote or {}).get("ask" if action == "buy" else "bid") or (quote or {}).get("last") or (quote or {}).get("price"), None)
                slip_bps = float(normalize_pair_trading_config(cfg.get("pair_trading")).get("paper_slippage_bps", 5.0))
                if base and base > 0:
                    fill_reference = base * (1.0 + slip_bps / 10000.0 if action == "buy" else 1.0 - slip_bps / 10000.0)
                    extra = {**extra, "suggested_price": round(fill_reference, 6), "pair_execution": {"model": "touch_plus_adverse_slippage", "reference_price": base, "slippage_bps": slip_bps}}
                signal = self._create_simulated_signal(action, symbol, strategy_row, quantity, reason=reason, extra=extra)
                return signal, {"symbol": symbol, "action": action, "result": "simulated", "signal_id": signal.get("signal_id"), "reason": reason, "pair_trading": extra.get("pair_trading", {})}
            signal = self._create_pending_signal(symbol, strategy_row, quantity, reason=reason, action=action, extra=extra)
            return signal, {"symbol": symbol, "action": action, "result": "pending", "signal_id": signal.get("signal_id"), "reason": reason, "pair_trading": extra.get("pair_trading", {})}
        except Exception as exc:
            return None, {"symbol": symbol, "action": action, "result": "failed", "reason": f"signal_exception:{type(exc).__name__}", "error": str(exc)[:300]}

    def _attach_pair_shadow(self, pair, row, asof):
        # Executed after ALL original decisions/orders. Never call the controller, order
        # service, or a simulated fill from this observer. Raw candidates are not trades.
        if not pair.enabled or mtf_proxy_for_pair(pair.market, pair.long_symbol, pair.short_symbol) is None:
            return
        try:
            store = getattr(self, '_pair_bar_store', None)
            if store is None:
                row['mtf_shadow'] = {'mode': 'shadow', 'status': 'source_unavailable'}
                return
            source = store.source()
            result = self._pair_shadow.sample(
                asof,
                source,
                lambda sym, days, period: self._pair_scan_bars(sym, days, period, source=source),
                market=pair.market,
                long_symbol=pair.long_symbol,
                short_symbol=pair.short_symbol,
            )
            action = row.get('controller_action', row.get('action'))
            old_side = {'open_long': 'long', 'open_short': 'short'}.get(action)
            result.update(original_action=action, original_reason=row.get('controller_reason', row.get('reason')), original_result=row.get('result'),
                          original_score_long=row.get('score_long'), original_score_short=row.get('score_short'))
            if result['status'] == 'triggered':
                result['comparison'] = ('original_unknown' if action in {None, 'error', 'kill'} else
                                        'shadow_only' if not old_side else
                                        'same' if old_side == result['direction'] else 'opposite')
                if self._signal_store_writable:
                    try:
                        result['record'] = ('new' if record_candidate(store.directory, source, pair.pair_id, result) else 'existing')
                    except Exception:
                        logger.warning('Pair shadow observation could not be saved', exc_info=True)
                        result['record'] = 'unavailable'
            row['mtf_shadow'] = result
        except Exception:
            logger.warning('Pair shadow observation unavailable', exc_info=True)
            row['mtf_shadow'] = {'rule': MTF_RULE, 'mode': 'shadow', 'status': 'source_unavailable'}

    def _run_pair_trading_scan_once(
        self,
        cfg: dict[str, Any],
        started: float,
        current_market: str,
        scan_round_in_day: int,
        scan_round_in_day_by_market: dict[str, int],
        pair_mode_execution_forced_off: bool,
        auto_execute: bool,
        dry_run_mode: bool,
    ) -> dict[str, Any]:
        pair_cfg = normalize_pair_trading_config(cfg.get("pair_trading"))
        if pair_cfg["strategy_kline"] != "inherit":
            cfg = {**cfg, "kline": pair_cfg["strategy_kline"]}
        pair_configs = pair_configs_from_pool(normalize_pair_pool(cfg.get("pair_pool")), current_market, pair_cfg)
        created: list[dict[str, Any]] = []
        executed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        decision_log: list[dict[str, Any]] = []
        scan_created_by_side = {"buy": 0, "sell": 0}
        skipped = {"score_error": 0, "no_signal": 0, "has_active_signal": 0, "exception": 0, "duplicate_guard": 0, "ml_filter": 0, "no_position": 0}
        report_pair_progress("positions", kline=cfg["kline"])
        positions_ok, positions_reason, positions = True, None, {}
        rollout_mode = str(pair_cfg.get("execution_mode", "shadow"))
        journal = getattr(self, '_pair_journal', None)
        protected = journal is not None and (rollout_mode == 'manual' or (rollout_mode == 'small_auto' and not dry_run_mode))
        if worker_session.get() is not None:
            pair_configs = [p for p in pair_configs if p.pair_id in pair_cfg['pairs']]
        retired = set()
        inventory_recovery = None
        if protected:
            try:
                scope = scope_key(self._account_context())
                owner, broker, account = json.loads(scope)
                legacy_path = auto_trader_worker_positions_path(owner, account, broker)
                legacy = _load_worker_positions_ledger(legacy_path)
                if legacy['positions']:
                    with self._lock:
                        old_signals = {key: dict(value) for key, value in self._signals.items()}
                    journal.seed_legacy(scope, {p.pair_id: asdict(p) for p in pair_configs}, old_signals, legacy)
                snapshot, ledger = broker_snapshot(journal, scope, current_market)
                for pid, rec in ledger.items():
                    saved = PairConfig(**rec['config'])
                    if saved.market != current_market:
                        continue
                    match = next((p for p in pair_configs if p.pair_id == pid), None)
                    if not match or not match.enabled or (match.long_symbol, match.short_symbol) != (saved.long_symbol, saved.short_symbol):
                        pair_configs = [p for p in pair_configs if p.pair_id != pid] + [replace(saved, enabled=True)]
                        retired.add(pid)
                pair_configs.sort(key=lambda p: p.pair_id not in ledger)
            except Exception as exc:
                inventory_recovery = getattr(exc, 'recovery', None)
                positions_ok, positions_reason = False, str(exc)
        elif rollout_mode != 'paper' and not (rollout_mode == 'small_auto' and dry_run_mode):
            positions_ok, positions_reason, positions = self._positions_confirmed()
        else:
            # Paper positions must be read from the simulator, never from the live account.
            positions = {"positions": [dict(row) for row in self._simulated_positions if isinstance(row, dict)]}
            positions_ok, positions_reason = True, "paper_simulator"
        if not positions_ok:
            decision_log.append({"result": "kill", "reason": f"positions_unavailable:{positions_reason}"})
        for pair in pair_configs:
            if not positions_ok:
                decision_log.append({"pair_id": pair.pair_id, "action": "kill", "result": "blocked", "reason": f"positions_unavailable:{positions_reason}", "recovery": inventory_recovery})
                continue
            if not pair.enabled:
                decision_log.append({"pair_id": pair.pair_id, "action": "hold", "reason": "pair_disabled"})
                continue
            try:
                if protected:
                    cfg = {**cfg, '_pair_recovery': {'scope': scope, 'config': asdict(pair)}}
                    recovery = recovery_summary(pair, snapshot, ledger, pair.pair_id in retired)
                    try:
                        long_pos, short_pos = managed_positions(pair, snapshot, ledger)
                    except ValueError as exc:
                        decision_log.append({'pair_id': pair.pair_id, 'action': 'hold', 'result': 'blocked', 'reason': str(exc), 'recovery': recovery})
                        continue
                else:
                    long_pos = self._pair_position_snapshot(pair.long_symbol, positions)
                    short_pos = self._pair_position_snapshot(pair.short_symbol, positions)
                long_qty = int(long_pos.get("quantity") or 0)
                short_qty = int(short_pos.get("quantity") or 0)
                if long_qty > 0 and short_qty > 0:
                    decision_log.append({"pair_id": pair.pair_id, "action": "kill", "result": "blocked", "reason": "one_leg_invariant_violation", "symbols": [pair.long_symbol, pair.short_symbol]})
                    continue
                held_side = "long" if long_qty > 0 else ("short" if short_qty > 0 else None)
                held_pos = long_pos if held_side == "long" else short_pos if held_side == "short" else {}
                held_symbol = pair.long_symbol if held_side == "long" else pair.short_symbol if held_side == "short" else None
                use_mtf = pair.entry_strategy == MTF_RULE
                mtf = None
                mtf_source = None
                if use_mtf and not held_side:
                    long_row = short_row = long_entry = short_entry = long_error = short_error = None
                    long_score = short_score = 0.0  # Not used for this entry rule.
                    if mtf_proxy_for_pair(pair.market, pair.long_symbol, pair.short_symbol) is None:
                        mtf = {'status': 'unsupported'}
                    else:
                        try:
                            store = self._pair_bar_store
                            mtf_source = store.source()
                            sample = self._pair_shadow.sample(
                                datetime.now(timezone.utc),
                                mtf_source,
                                lambda sym, days, period: self._pair_scan_bars(sym, days, period, source=mtf_source),
                                market=pair.market,
                                long_symbol=pair.long_symbol,
                                short_symbol=pair.short_symbol,
                            )
                            mtf = {**sample, 'mode': 'entry'}
                        except Exception:
                            logger.warning('MTF entry market data unavailable', exc_info=True)
                            mtf = {'status': 'source_unavailable'}
                else:
                    long_row, long_score, long_entry, long_error = self._pair_leg_signal(pair.long_symbol, cfg)
                    short_row, short_score, short_entry, short_error = self._pair_leg_signal(pair.short_symbol, cfg)
                    if long_error:
                        skipped["score_error"] += 1
                    if short_error:
                        skipped["score_error"] += 1
                report_pair_progress("quotes", symbol=f"{pair.long_symbol} / {pair.short_symbol}", kline=cfg["kline"])
                long_quote = self._quote_last(pair.long_symbol) or {}
                short_quote = self._quote_last(pair.short_symbol) or {}
                report_pair_progress("decision", symbol=f"{pair.long_symbol} / {pair.short_symbol}", kline=cfg["kline"])
                held_quote = long_quote if held_side == "long" else short_quote if held_side == "short" else {}
                entry_price = self._safe_float(held_pos.get("cost_price") or held_pos.get("avg_cost") or held_pos.get("open_price"), None)
                current_price = self._safe_float(held_quote.get("last") or held_quote.get("price"), None)
                opened_at = held_pos.get("opened_at") or held_pos.get("entry_time") or held_pos.get("created_at")
                decision_at = datetime.now(timezone.utc)
                decision = self._pair_trading_controller.evaluate(
                    pair,
                    now=decision_at,
                    mtf_sample=mtf,
                    score_long=long_score,
                    score_short=short_score,
                    long_quote=long_quote,
                    short_quote=short_quote,
                    held_side=held_side,
                    entry_price=entry_price,
                    current_price=current_price,
                    opened_at=opened_at,
                )
                log_row = {
                    **decision.to_dict(), "decision_at": decision_at.isoformat(),
                    "controller_action": decision.action, "controller_reason": getattr(decision, "reason", None),
                    "entry_strategy": pair.entry_strategy,
                    "exit_strategy": pair.exit_strategy,
                    "errors": {"long": long_error, "short": short_error},
                    "score_details": {
                        "long": {"symbol": pair.long_symbol, **((long_row or {}).get("pair_score_detail") or {})},
                        "short": {"symbol": pair.short_symbol, **((short_row or {}).get("pair_score_detail") or {})},
                        "backtest_days": cfg.get("backtest_days"), "kline": cfg.get("kline"),
                        "min_score": pair.min_score, "min_score_gap": pair.entry_gap_threshold,
                        "neutral_band": pair.neutral_band, "required_bars": pair.entry_confirmation_count,
                    },
                }
                if protected:
                    log_row['recovery'] = recovery
                    if pair.pair_id in retired and decision.action in {'open_long', 'open_short'}:
                        decision_log.append({**log_row, 'result': 'blocked', 'reason': 'pair_exit_only'})
                        continue
                if use_mtf:
                    if mtf is not None:
                        log_row['mtf_entry'] = mtf
                        # Not a historical score. Do not publish synthetic scores as evidence.
                        for key in ('score_details', 'score_long', 'score_short', 'score_gap'):
                            log_row.pop(key, None)
                if rollout_mode == "shadow":
                    log_row.update({"result": "shadow_only", "execution_mode": rollout_mode})
                    decision_log.append(log_row)
                    continue
                pair_auto_execute = bool(auto_execute and not pair_mode_execution_forced_off and cfg.get("pair_mode_allow_auto_execute", False))
                pair_dry_run = rollout_mode == "paper" or (rollout_mode == "small_auto" and dry_run_mode)
                if rollout_mode == "manual":
                    pair_auto_execute, pair_dry_run = False, False
                elif rollout_mode == "paper":
                    pair_auto_execute = False
                elif rollout_mode == "small_auto":
                    pair_auto_execute = pair_auto_execute and not pair_mode_execution_forced_off and not dry_run_mode
                if protected and held_symbol:
                    stop = recovery.get('stop') or {}
                    active_stop = bool(stop and not stop['done'])
                    live_worker = rollout_mode == 'small_auto' and pair_auto_execute and not pair_dry_run and worker_session.get() is not None
                    # Preserve the exit request across a confirmed cancellation/restart.
                    if live_worker and decision.action == 'hold' and stop.get('done') and stop.get('cancelling'):
                        decision = replace(decision, action='close', reason='pair_stop_exit_resume', held_symbol=held_symbol)
                        log_row.update(action='close', reason=decision.reason)
                    closing = decision.action == 'close'
                    if live_worker and pair.market == 'us' and ((closing and active_stop) or
                            (decision.action == 'hold' and pair_cfg.get('broker_stop_enabled') and not stop)):
                        from api.etf_pair_stop import sync_stop
                        log_row['stop_notice'] = sync_stop(self, journal, scope, pair, held_symbol,
                            closing=closing, stop=stop, root=_ROOT)
                    if closing and active_stop:
                        decision_log.append({**log_row, 'result': 'blocked', 'reason': 'pair_stop_wait_terminal'})
                        continue
                if decision.action in {"open_long", "open_short"}:
                    target_symbol = decision.target_symbol or (pair.long_symbol if decision.target_side == "long" else pair.short_symbol)
                    target_row = long_row if decision.target_side == "long" else short_row
                    target_entry = long_entry if decision.target_side == "long" else short_entry
                    if use_mtf:
                        target_row = {'strategy': MTF_RULE, 'strategy_label': '双周期顺势突破', 'scoring_source': 'closed_candles'}
                    if not target_row:
                        skipped["score_error"] += 1
                        log_row.update({"result": "skipped", "reason": "missing_strategy_row"})
                    else:
                        ml_pass, ml_info = self._ml_passes_for_buy(target_symbol, cfg)
                        if not ml_pass:
                            skipped["ml_filter"] += 1
                            log_row.update({"result": "skipped", "reason": "ml_filter_block", "ml_filter": ml_info})
                        else:
                            can_open, guard_reason, guard_trace = self._can_open_symbol_now_verbose(target_symbol, cfg, action="buy")
                            if not can_open:
                                skipped["duplicate_guard"] += 1
                                log_row.update({"result": "skipped", "reason": f"guard_block:{guard_reason}", "guards": guard_trace})
                            else:
                                budget_ok, budget_reason = self._check_portfolio_risk_budget(
                                    cfg=cfg, action="buy", scan_created=scan_created_by_side
                                )
                                if not budget_ok:
                                    skipped["duplicate_guard"] += 1
                                    log_row.update({"result": "skipped", "reason": f"guard_block:{budget_reason}"})
                                    decision_log.append(log_row)
                                    continue
                                quantity = self._resolve_buy_quantity(target_symbol, cfg)
                                max_value = float(pair_cfg.get("max_position_value", 1000.0) or 0.0)
                                ref_quote = long_quote if decision.target_side == "long" else short_quote
                                ref_price = self._safe_float((ref_quote or {}).get("ask") or (ref_quote or {}).get("last") or (ref_quote or {}).get("price"), None)
                                if max_value <= 0 or not ref_price or ref_price <= 0:
                                    log_row.update({"result": "blocked", "reason": "position_value_limit_or_price_unavailable"})
                                    decision_log.append(log_row)
                                    continue
                                quantity = min(quantity, max(0, int(max_value // ref_price)))
                                extra = {"pair_trading": {"pair_id": pair.pair_id, "target_side": decision.target_side, "score_long": decision.score_long, "score_short": decision.score_short, "score_gap": decision.score_gap, "reason": decision.reason, "one_leg_only": True}, "trace": {"entry_rule": getattr(target_entry, "metadata", {}).get("entry_rule", "strategy_cross") if target_entry else "", "entry_reason": getattr(target_entry, "reason", "") if target_entry else "", "entry_meta": dict(getattr(target_entry, "metadata", {}) or {}), "pair_decision": decision.to_dict()}}
                                mtf_claim_key = None
                                if use_mtf:
                                    extra['trace'].update(entry_rule=MTF_RULE, entry_reason=decision.reason, entry_meta=mtf)
                                    extra['pair_trading']['entry_strategy'] = MTF_RULE
                                    for key in ('score_long', 'score_short', 'score_gap'):
                                        extra['pair_trading'].pop(key, None)
                                        extra['trace']['pair_decision'].pop(key, None)
                                    # The SQLite claim ledger is independent of the legacy signal JSON
                                    # store, which may be read-only for account-isolation reasons.
                                    # Fail closed on storage, route changes or a new bar before dispatch.
                                    now_utc = datetime.now(timezone.utc)
                                    if quantity <= 0:
                                        block = 'zero_quantity'
                                    elif mtf['entry_end'] != now_utc.replace(minute=now_utc.minute // 5 * 5, second=0, microsecond=0).isoformat():
                                        block = 'mtf_stale'
                                    else:
                                        try:
                                            if self._pair_bar_store.source() != mtf_source:
                                                block = 'mtf_claim_unavailable'
                                            else:
                                                claim_args = (self._pair_bar_store.directory, mtf_source, pair.pair_id, mtf['entry_end'], pair_dry_run)
                                                if not claim_entry(*claim_args):
                                                    claim_state = entry_claim_status(*claim_args) or {}
                                                    if claim_state.get('status') == 'retryable_failure':
                                                        block = 'mtf_retry_backoff'
                                                    elif claim_state.get('status') == 'failed':
                                                        block = 'mtf_retry_limit'
                                                    else:
                                                        block = 'mtf_already_used'
                                                elif begin_entry_dispatch(*claim_args):
                                                    mtf_claim_key = claim_args
                                                    block = None
                                                else:
                                                    block = 'mtf_claim_unavailable'
                                        except Exception:
                                            logger.warning('MTF entry reservation unavailable', exc_info=True)
                                            block = 'mtf_claim_unavailable'
                                    if block:
                                        log_row.update(result='skipped', reason=block)
                                        decision_log.append(log_row)
                                        continue
                                signal, event = self._pair_create_signal("buy", target_symbol, target_row, quantity, cfg, f"pair_trading:{decision.reason}", extra, pair_auto_execute, pair_dry_run)
                                if mtf_claim_key:
                                    signal_status = str((signal or {}).get('status') or '').strip().lower()
                                    if signal_status == 'failed':
                                        outcome = 'not_submitted' if (signal or {}).get('submission_outcome') == 'not_submitted' else 'unknown'
                                    elif signal_status == 'submission_unknown':
                                        outcome = 'unknown'
                                    elif signal is None and (event or {}).get('submission_outcome') == 'not_submitted':
                                        outcome = 'not_submitted'
                                    else:
                                        outcome = 'accepted' if signal is not None else 'unknown'
                                    try:
                                        claim_state = finish_entry_claim(*mtf_claim_key, outcome)
                                        log_row['mtf_entry_claim'] = {**claim_state, 'submission_outcome': outcome}
                                    except Exception:
                                        logger.warning('MTF entry reservation outcome could not be saved', exc_info=True)
                                        log_row['mtf_entry_claim'] = {'status': 'finalize_unavailable', 'submission_outcome': outcome}
                                if signal:
                                    created.append(signal)
                                    scan_created_by_side["buy"] += 1
                                    if signal.get("status") in {"executed", "filled", "simulated"}:
                                        executed.append(signal)
                                        self._pair_trading_controller.apply_fill(
                                            pair.pair_id,
                                            "buy",
                                            side=decision.target_side,
                                            price=self._safe_float(signal.get("avg_fill_price") or signal.get("suggested_price"), None),
                                            timestamp=signal.get("executed_at") or signal.get("created_at"),
                                            status=str(signal.get("status") or ""),
                                            config=pair,
                                            quantity=int(signal.get("filled_quantity") or signal.get("quantity") or 1),
                                        )
                                        self._persist_pair_trading_state()
                                    elif signal.get("status") in {"failed", "submission_unknown"}:
                                        failed.append(signal)
                                if event:
                                    log_row.update(event)
                elif decision.action == "close" and held_symbol:
                    target_row = long_row if held_side == "long" else short_row
                    if not target_row:
                        target_row = {"strategy": "pair_trading", "strategy_label": "ETF Pair Trading", "composite_score": 0.0}
                    qty = long_qty if held_side == "long" else short_qty
                    extra = {"pair_trading": {"pair_id": pair.pair_id, "held_side": held_side, "target_side": decision.target_side, "score_long": decision.score_long, "score_short": decision.score_short, "score_gap": decision.score_gap, "reason": decision.reason, "one_leg_only": True}, "trace": {"pair_decision": decision.to_dict()}}
                    signal, event = self._pair_create_signal("sell", held_symbol, target_row, qty, cfg, f"pair_trading:{decision.reason}", extra, pair_auto_execute, pair_dry_run)
                    if signal:
                        created.append(signal)
                        scan_created_by_side["sell"] += 1
                        if signal.get("status") in {"executed", "filled", "simulated"}:
                            executed.append(signal)
                            self._pair_trading_controller.apply_fill(
                                pair.pair_id,
                                "sell",
                                side=held_side,
                                price=self._safe_float(signal.get("avg_fill_price") or signal.get("suggested_price"), None),
                                timestamp=signal.get("executed_at") or signal.get("created_at"),
                                status=str(signal.get("status") or ""),
                                config=pair,
                                quantity=int(signal.get("filled_quantity") or signal.get("quantity") or 1),
                            )
                            self._persist_pair_trading_state()
                        elif signal.get("status") in {"failed", "submission_unknown"}:
                            failed.append(signal)
                    if event:
                        log_row.update(event)
                else:
                    log_row["result"] = "held" if held_side else "skipped"
                decision_log.append(log_row)
            except Exception as exc:
                skipped["exception"] += 1
                decision_log.append({"pair_id": pair.pair_id, "action": "error", "result": "failed", "reason": f"pair_exception:{type(exc).__name__}", "error": str(exc)[:500]})
        pairs_by_id = {pair.pair_id: pair for pair in pair_configs}
        for row in decision_log:
            pair = pairs_by_id.get(row.get('pair_id'))
            if pair:
                row['pair_symbols'] = {'long': pair.long_symbol, 'short': pair.short_symbol}
            if pair and pair.entry_strategy != MTF_RULE and row.get('decision_at'):
                self._attach_pair_shadow(pair, row, datetime.fromisoformat(row['decision_at']))
        summary = {
            "scan_time": datetime.now(timezone.utc).isoformat(),
            "scan_round_in_day": scan_round_in_day,
            "scan_round_in_day_by_market": scan_round_in_day_by_market,
            "scan_round_market": current_market,
            "strong_count": 0,
            "buy_scan_target_count": len(pair_configs) * 2,
            "pair_mode": True,
            "pair_trading_enabled": True,
            "pair_trading": {"enabled": True, "execution_mode": pair_cfg.get("execution_mode", "shadow"), "states": self._pair_trading_controller.states(), "runtime": self._pair_trading_controller.snapshot(), "pair_count": len(pair_configs)},
            "auto_execute": auto_execute,
            "dry_run_mode": dry_run_mode,
            "pair_mode_execution_forced_off": pair_mode_execution_forced_off,
            "created_signals": len(created),
            "created_by_side": scan_created_by_side,
            "executed_signals": len(executed),
            "failed_signals": len(failed),
            "daily_trade_count": self._daily_trade_count,
            "created": created,
            "executed": executed,
            "failed": failed,
            "strong_stocks": [],
            "skipped": skipped,
            "invalid_symbol_errors": [],
            "pruned_invalid_symbols": [],
            "no_signal_diagnostics": {"mode": "etf_pair_trading", "pair_count": len(pair_configs)},
            "decision_log": decision_log[:80],
        }
        report_pair_progress("summary", kline=cfg["kline"])
        observer_sent = self._push_observer_hint_if_needed(summary, cfg)
        summary["observer_hint_sent"] = observer_sent
        summary["consecutive_no_signal_rounds"] = self._consecutive_no_signal_rounds
        summary["scan_duration_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        with self._lock:
            self._last_scan_at = summary["scan_time"]
            self._last_scan_summary = summary
            self._last_scan_summary_by_market[current_market] = dict(summary)
        self._persist_scan_audit(summary)
        emit_metric(
            event="auto_trader.run_scan_once",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(cfg.get("market", "us")), "pair_mode": True, "pair_trading": True},
            extra={"strong_count": 0, "created_signals": len(created), "executed_signals": len(executed)},
        )
        return summary

    def _run_scan_once_inner(self, cfg: dict[str, Any], started: float, *, pair_only: bool = False) -> dict[str, Any]:
        self._refresh_fundamental_profiles(cfg)
        # 重置每日计数器
        self._reset_daily_counter_if_needed()
        current_market = self._normalize_market(str(cfg.get("market", "us") or "us"))
        scan_round_in_day = self._bump_scan_round_in_day(current_market)
        scan_round_in_day_by_market = self._scan_round_by_market_snapshot()

        created: list[dict[str, Any]] = []
        executed: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        skipped_score_error = 0
        skipped_no_signal = 0
        skipped_has_active = 0
        skipped_exception = 0
        skipped_duplicate_guard = 0
        skipped_no_position = 0
        skipped_ml_filter = 0
        invalid_symbol_errors: list[str] = []
        pruned_invalid_symbols: list[str] = []
        decision_log: list[dict[str, Any]] = []
        scan_created_by_side: dict[str, int] = {"buy": 0, "sell": 0}
        
        pair_mode_enabled = bool(cfg.get("pair_mode"))
        auto_execute = bool(cfg.get("auto_execute", False))
        pair_mode_allow_auto_execute = bool(cfg.get("pair_mode_allow_auto_execute", False))
        pair_mode_execution_forced_off = False
        # 默认安全策略：ETF 配对模式不做自动下单，除非显式打开高级开关。
        if pair_mode_enabled and auto_execute and not pair_mode_allow_auto_execute:
            auto_execute = False
            pair_mode_execution_forced_off = True
        dry_run_mode = bool(cfg.get("dry_run_mode", False))
        pair_trading_enabled = bool(normalize_pair_trading_config(cfg.get("pair_trading")).get("enabled"))
        # Pair trading uses its own configured pool and does not need the broad
        # stock screener; avoid an unnecessary network/data-provider call.
        if pair_mode_enabled and pair_trading_enabled:
            if not pair_only:
                return {
                    "ok": True,
                    "skipped": True,
                    "reason": "etf_pair_dedicated_worker_required",
                    "pair_mode": True,
                    "scan_time": datetime.now().isoformat(),
                    "created_signals": 0,
                    "executed_signals": 0,
                    "failed_signals": 0,
                }
            return self._run_pair_trading_scan_once(
                cfg,
                started,
                current_market,
                scan_round_in_day,
                scan_round_in_day_by_market,
                pair_mode_execution_forced_off,
                auto_execute,
                dry_run_mode,
            )
        if pair_only:
            return {
                "ok": True,
                "skipped": True,
                "reason": "etf_pair_strategy_disabled",
                "pair_mode": bool(pair_mode_enabled),
                "scan_time": datetime.now().isoformat(),
                "created_signals": 0,
                "executed_signals": 0,
                "failed_signals": 0,
            }

        # Fetch one superset window so scoring and entry evaluation can reuse
        # the same per-symbol K-line response during this scan.
        scan_bars_days = max(
            60,
            int(cfg.get("backtest_days", 120) or 120),
            int(cfg.get("signal_bars_days", 90) or 90),
        )
        strong = self.screen_strong_stocks(
            cfg["market"], cfg["top_n"], cfg["kline"], bars_days=scan_bars_days
        )
        strong = [x for x in strong if not _is_us_option_symbol(str(x.get("symbol", "")))]
        pair_symbols: list[str] = self._get_pair_symbols(cfg["market"]) if pair_mode_enabled else []
        buy_scan_target_count = len(pair_symbols) if pair_mode_enabled else len(strong)

        if pair_mode_enabled:
            # Pair模式：扫描配对池展平后的标的（与 buy_scan_target_count 一致）
            for sym in pair_symbols:
                if _is_us_option_symbol(sym):
                    continue
                # 对配对股票进行策略评分和信号检测
                entry_decision = None
                try:
                    scored = self.score_strategies(
                        symbol=sym,
                        strategies=list(cfg["strategies"]),
                        days=int(cfg["backtest_days"]),
                        kline=cfg["kline"],
                        strategy_params_map=cfg.get("strategy_params_map")
                        if isinstance(cfg.get("strategy_params_map"), dict)
                        else None,
                        cfg=cfg,
                    )
                    if not scored or scored[0].get("error"):
                        skipped_score_error += 1
                        err = str(scored[0].get("error", "")) if scored else ""
                        if "invalid symbol" in err.lower():
                            invalid_symbol_errors.append(f"{sym}: {err}")
                            if cfg.get("auto_prune_invalid_symbols", True) and self._prune_invalid_symbol(sym, cfg["market"]):
                                pruned_invalid_symbols.append(sym)
                        continue
                    best = scored[0]
                    entry_pipeline, fundamental_selection = self._entry_pipeline_for_symbol(sym, cfg)
                    entry_decision = entry_pipeline.evaluate_entry(
                        ScanContext(
                            symbol=sym,
                            strategy_name=best["strategy"],
                            bars_days=int(cfg["signal_bars_days"]),
                            kline=cfg["kline"],
                            relaxed_mode=bool(cfg.get("signal_relaxed_mode", False)),
                            strategy_params=_strategy_params_for_scan_context(best),
                        )
                    )
                    entry_decision.metadata["fundamental_selection"] = fundamental_selection
                    hit = entry_decision.should_enter
                    if hit:
                        ml_pass, ml_info = self._ml_passes_for_buy(sym, cfg)
                        if not ml_pass:
                            skipped_ml_filter += 1
                            decision_log.append(
                                {
                                    "symbol": sym,
                                    "side": "buy",
                                    "result": "skipped",
                                    "reason": "ml_filter_block",
                                    "trace": {"entry": entry_decision.reason, "ml_filter": ml_info},
                                }
                            )
                            continue

                        # Pair 模式下也要做“已有活跃信号”拦截（否则 worker 重启后会不断重复创建 pending）
                        now = datetime.now()
                        with self._lock:
                            has_active = any(
                                str(s.get("symbol", "")).upper().strip() == str(sym).upper().strip()
                                and str(s.get("action", "")).lower().strip() == "buy"
                                and str(s.get("status", "")).lower().strip()
                                in {"pending", "executing", "submitted", "partially_filled", "submission_unknown"}
                                and (
                                    # pending/executing 过期了就不算“活跃”
                                    (lambda exp: exp is None or now <= exp)(_safe_parse_iso_datetime(s.get("expires_at")))
                                )
                                for s in self._signals.values()
                            )
                        if has_active:
                            skipped_has_active += 1
                            decision_log.append(
                                {"symbol": sym, "side": "buy", "result": "skipped", "reason": "has_active_signal"}
                            )
                            continue

                        can_open, guard_reason, guard_trace = self._can_open_symbol_now_verbose(sym, cfg, action="buy")
                        if not can_open:
                            skipped_duplicate_guard += 1
                            decision_log.append(
                                {
                                    "symbol": sym,
                                    "side": "buy",
                                    "result": "skipped",
                                    "reason": f"guard_block:{guard_reason}",
                                    "trace": {"entry": entry_decision.reason, "guards": guard_trace},
                                }
                            )
                            continue
                        budget_ok, budget_reason = self._check_portfolio_risk_budget(
                            cfg=cfg, action="buy", scan_created=scan_created_by_side
                        )
                        if not budget_ok:
                            skipped_duplicate_guard += 1
                            decision_log.append(
                                {
                                    "symbol": sym,
                                    "side": "buy",
                                    "result": "skipped",
                                    "reason": f"guard_block:{budget_reason}",
                                    "trace": {"entry": entry_decision.reason, "guards": guard_trace},
                                }
                            )
                            continue
                        buy_qty = self._resolve_buy_quantity(sym, cfg)
                        if auto_execute and not dry_run_mode:
                            signal = self._create_and_execute_signal(
                                "buy",
                                sym,
                                best,
                                buy_qty,
                                extra={
                                    "trace": {
                                        "entry_rule": entry_decision.metadata.get("entry_rule", "strategy_cross"),
                                        "entry_reason": entry_decision.reason,
                                        "entry_meta": dict(entry_decision.metadata or {}),
                                        "ml_filter": ml_info,
                                        "guards": guard_trace,
                                    }
                                },
                            )
                            created.append(signal)
                            scan_created_by_side["buy"] = int(scan_created_by_side.get("buy", 0)) + 1
                            if signal["status"] == "executed":
                                executed.append(signal)
                            elif signal["status"] in {"failed", "submission_unknown"}:
                                failed.append(signal)
                            decision_log.append(
                                {
                                    "symbol": sym,
                                    "side": "buy",
                                    "result": signal["status"],
                                    "reason": signal.get("reason", ""),
                                    "signal_id": signal.get("signal_id"),
                                    "trace": signal.get("trace", {}),
                                }
                            )
                        elif dry_run_mode:
                            signal = self._create_simulated_signal(
                                "buy",
                                sym,
                                best,
                                buy_qty,
                                reason="dry_run_buy_signal",
                                extra={
                                    "trace": {
                                        "entry_rule": entry_decision.metadata.get("entry_rule", "strategy_cross"),
                                        "entry_reason": entry_decision.reason,
                                        "entry_meta": dict(entry_decision.metadata or {}),
                                        "ml_filter": ml_info,
                                        "guards": guard_trace,
                                    }
                                },
                            )
                            created.append(signal)
                            scan_created_by_side["buy"] = int(scan_created_by_side.get("buy", 0)) + 1
                            decision_log.append(
                                {
                                    "symbol": sym,
                                    "side": "buy",
                                    "result": "simulated",
                                    "reason": "dry_run_mode",
                                    "signal_id": signal.get("signal_id"),
                                    "trace": signal.get("trace", {}),
                                }
                            )
                        else:
                            signal = self._create_pending_signal(
                                sym,
                                best,
                                buy_qty,
                                action="buy",
                                extra={
                                    "trace": {
                                        "entry_rule": entry_decision.metadata.get("entry_rule", "strategy_cross"),
                                        "entry_reason": entry_decision.reason,
                                        "entry_meta": dict(entry_decision.metadata or {}),
                                        "ml_filter": ml_info,
                                        "guards": guard_trace,
                                    }
                                },
                            )
                            created.append(signal)
                            scan_created_by_side["buy"] = int(scan_created_by_side.get("buy", 0)) + 1
                            decision_log.append(
                                {
                                    "symbol": sym,
                                    "side": "buy",
                                    "result": "pending",
                                    "reason": signal.get("reason", ""),
                                    "signal_id": signal.get("signal_id"),
                                    "trace": signal.get("trace", {}),
                                }
                            )
                    else:
                        skipped_no_signal += 1
                        decision_log.append(
                            {
                                "symbol": sym,
                                "side": "buy",
                                "result": "skipped",
                                "reason": f"entry_miss:{entry_decision.reason}",
                                "trace": self._entry_decision_trace(entry_decision, best),
                            }
                        )
                except Exception:
                    skipped_exception += 1
                    continue
        else:
            for row in strong:
                sym = row["symbol"]
                entry_decision = None
                
                # 检查是否已有活跃信号
                now = datetime.now()
                with self._lock:
                    has_active = any(
                        str(s.get("symbol") or "").upper().strip() == str(sym).upper().strip()
                        and str(s.get("action") or "").lower().strip() == "buy"
                        and str(s.get("status") or "").lower().strip()
                        in {"pending", "executing", "submitted", "partially_filled", "submission_unknown"}
                        and (lambda exp: exp is None or now <= exp)(_safe_parse_iso_datetime(s.get("expires_at")))
                        for s in self._signals.values()
                    )
                if has_active:
                    skipped_has_active += 1
                    decision_log.append(
                        {"symbol": sym, "side": "buy", "result": "skipped", "reason": "has_active_signal"}
                    )
                    continue
                
                scored = self.score_strategies(
                    symbol=sym,
                    strategies=list(cfg["strategies"]),
                    days=int(cfg["backtest_days"]),
                    kline=cfg["kline"],
                    strategy_params_map=cfg.get("strategy_params_map")
                    if isinstance(cfg.get("strategy_params_map"), dict)
                    else None,
                    cfg=cfg,
                )
                if not scored:
                    skipped_score_error += 1
                    decision_log.append(
                        {"symbol": sym, "side": "buy", "result": "skipped", "reason": "score_empty"}
                    )
                    continue
                best = scored[0]
                if best.get("error"):
                    skipped_score_error += 1
                    err = str(best.get("error", ""))
                    if "invalid symbol" in err.lower():
                        invalid_symbol_errors.append(f"{sym}: {err}")
                        if cfg.get("auto_prune_invalid_symbols", True) and self._prune_invalid_symbol(sym, cfg["market"]):
                            pruned_invalid_symbols.append(sym)
                    continue
                entry_error: Optional[Exception] = None
                try:
                    entry_pipeline, fundamental_selection = self._entry_pipeline_for_symbol(sym, cfg)
                    entry_decision = entry_pipeline.evaluate_entry(
                        ScanContext(
                            symbol=sym,
                            strategy_name=best["strategy"],
                            bars_days=int(cfg["signal_bars_days"]),
                            kline=cfg["kline"],
                            relaxed_mode=bool(cfg.get("signal_relaxed_mode", False)),
                            strategy_params=_strategy_params_for_scan_context(best),
                        )
                    )
                    entry_decision.metadata["fundamental_selection"] = fundamental_selection
                    hit = entry_decision.should_enter
                except Exception as exc:
                    entry_error = exc
                    hit = False
                if entry_error is not None:
                    skipped_exception += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "skipped",
                            "reason": f"entry_exception:{type(entry_error).__name__}",
                            "trace": {
                                "entry": "exception",
                                "error": str(entry_error)[:1000],
                                "strategy": best.get("strategy"),
                                "strategy_label": best.get("strategy_label"),
                                "strategy_score": best.get("composite_score"),
                            },
                        }
                    )
                    continue
                if not hit:
                    skipped_no_signal += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "skipped",
                            "reason": f"entry_miss:{entry_decision.reason if entry_decision else 'exception'}",
                            "trace": self._entry_decision_trace(entry_decision, best if "best" in locals() else None),
                        }
                    )
                    continue
                ml_pass, ml_info = self._ml_passes_for_buy(sym, cfg)
                if not ml_pass:
                    skipped_ml_filter += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "skipped",
                            "reason": "ml_filter_block",
                            "trace": {"entry": entry_decision.reason if entry_decision else "", "ml_filter": ml_info},
                        }
                    )
                    continue
                can_open, guard_reason, guard_trace = self._can_open_symbol_now_verbose(sym, cfg, action="buy")
                if not can_open:
                    skipped_duplicate_guard += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "skipped",
                            "reason": f"guard_block:{guard_reason}",
                            "trace": {"guards": guard_trace, "entry": entry_decision.reason},
                        }
                    )
                    continue
                budget_ok, budget_reason = self._check_portfolio_risk_budget(
                    cfg=cfg, action="buy", scan_created=scan_created_by_side
                )
                if not budget_ok:
                    skipped_duplicate_guard += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "skipped",
                            "reason": f"guard_block:{budget_reason}",
                            "trace": {"guards": guard_trace, "entry": entry_decision.reason},
                        }
                    )
                    continue
                buy_qty = self._resolve_buy_quantity(sym, cfg)
                
                if auto_execute and not dry_run_mode:
                    # 全自动模式：直接执行
                    signal = self._create_and_execute_signal(
                        "buy",
                        sym,
                        best,
                        buy_qty,
                        extra={
                            "trace": {
                                "entry_rule": entry_decision.metadata.get("entry_rule", "strategy_cross"),
                                "entry_reason": entry_decision.reason,
                                "entry_meta": dict(entry_decision.metadata or {}),
                                "ml_filter": ml_info,
                                "guards": guard_trace,
                            }
                        },
                    )
                    created.append(signal)
                    scan_created_by_side["buy"] = int(scan_created_by_side.get("buy", 0)) + 1
                    if signal["status"] == "executed":
                        executed.append(signal)
                    elif signal["status"] in {"failed", "submission_unknown"}:
                        failed.append(signal)
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": signal["status"],
                            "reason": signal.get("reason", ""),
                            "signal_id": signal.get("signal_id"),
                            "trace": signal.get("trace", {}),
                        }
                    )
                elif dry_run_mode:
                    signal = self._create_simulated_signal(
                        "buy",
                        sym,
                        best,
                        buy_qty,
                        reason="dry_run_buy_signal",
                        extra={
                            "trace": {
                                "entry_rule": entry_decision.metadata.get("entry_rule", "strategy_cross"),
                                "entry_reason": entry_decision.reason,
                                "entry_meta": dict(entry_decision.metadata or {}),
                                "ml_filter": ml_info,
                                "guards": guard_trace,
                            }
                        },
                    )
                    created.append(signal)
                    scan_created_by_side["buy"] = int(scan_created_by_side.get("buy", 0)) + 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "simulated",
                            "reason": "dry_run_mode",
                            "signal_id": signal.get("signal_id"),
                            "trace": signal.get("trace", {}),
                        }
                    )
                else:
                    # 半自动模式：创建待确认信号（兼容旧模式）
                    signal = self._create_pending_signal(
                        sym,
                        best,
                        buy_qty,
                        action="buy",
                        extra={
                            "trace": {
                                "entry_rule": entry_decision.metadata.get("entry_rule", "strategy_cross"),
                                "entry_reason": entry_decision.reason,
                                "entry_meta": dict(entry_decision.metadata or {}),
                                "ml_filter": ml_info,
                                "guards": guard_trace,
                            }
                        },
                    )
                    created.append(signal)
                    scan_created_by_side["buy"] = int(scan_created_by_side.get("buy", 0)) + 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "buy",
                            "result": "pending",
                            "reason": signal.get("reason", ""),
                            "signal_id": signal.get("signal_id"),
                            "trace": signal.get("trace", {}),
                        }
                    )

        # 自动卖出链路：Worker 仓位 + 显式纳入的外部托管仓位；后者永远只允许退出。
        if bool(cfg.get("auto_sell_enabled", False)):
            position_cfg = cfg.get("position_management") if isinstance(cfg.get("position_management"), dict) else {}
            if dry_run_mode:
                held_rows = self._simulated_position_rows(refresh_quotes=True)
                managed_by_symbol = {
                    _normalize_symbol(row.get("symbol")): row
                    for row in held_rows
                    if _normalize_symbol(row.get("symbol"))
                }
            else:
                managed_by_symbol = self._managed_open_positions_by_symbol()
                external_managed_by_symbol = self._external_managed_open_positions_by_symbol(cfg)
                managed_by_symbol.update(external_managed_by_symbol)
                try:
                    positions = self._get_positions() or {}
                    held_rows = [
                        p
                        for p in positions.get("positions", [])
                        if float(p.get("quantity", 0) or 0) > 0
                        and not _is_us_option_symbol(str(p.get("symbol", "")))
                        and _normalize_symbol(p.get("symbol")) in managed_by_symbol
                    ]
                except Exception:
                    held_rows = []
            for p in held_rows:
                raw_sym = str(p.get("symbol", "")).upper().strip()
                # Broker position symbols can omit leading zeroes for HK stocks
                # (for example ``6.HK``).  The management ledger uses the
                # canonical five digit form, so use the same key for both the
                # lookup and the exit request.
                sym = _normalize_symbol(raw_sym)
                managed_row = managed_by_symbol.get(sym) or managed_by_symbol.get(raw_sym) or {}
                exit_decision = None
                qty_held = int(float(p.get("quantity", 0) or 0))
                if not dry_run_mode:
                    qty_held = min(qty_held, max(0, _safe_int(managed_row.get("quantity"), 0)))
                if not sym or qty_held <= 0:
                    skipped_no_position += 1
                    continue
                score_error = ""
                try:
                    scored = self.score_strategies(
                        symbol=sym,
                        strategies=list(cfg["strategies"]),
                        days=int(cfg["backtest_days"]),
                        kline=cfg["kline"],
                        strategy_params_map=cfg.get("strategy_params_map")
                        if isinstance(cfg.get("strategy_params_map"), dict)
                        else None,
                        cfg=cfg,
                    )
                except Exception as exc:
                    scored = []
                    score_error = f"score_exception:{type(exc).__name__}"

                # Risk exits must remain available when historical scoring is
                # temporarily unavailable.  A missing score is not evidence
                # that a profitable or stopped position should be held.
                if scored and isinstance(scored[0], dict) and not scored[0].get("error"):
                    best = scored[0]
                else:
                    skipped_score_error += 1
                    if not score_error:
                        if scored and isinstance(scored[0], dict):
                            score_error = "score_error"
                        else:
                            score_error = "score_empty"
                    fallback_strategy = str(managed_row.get("strategy") or "").strip()
                    if not fallback_strategy:
                        configured_strategies = cfg.get("strategies") if isinstance(cfg.get("strategies"), list) else []
                        fallback_strategy = str(next((x for x in configured_strategies if str(x).strip()), "ma_cross")).strip()
                    best = {
                        "strategy": fallback_strategy or "ma_cross",
                        "strategy_label": managed_row.get("strategy_label") or fallback_strategy or "ma_cross",
                        "strategy_params": managed_row.get("strategy_params") if isinstance(managed_row.get("strategy_params"), dict) else {},
                        "scoring_source": "risk_exit_fallback",
                        "composite_score": None,
                    }
                try:
                    current_price = float(p.get("current_price", 0) or 0)
                    avg_cost = float(managed_row.get("cost_price") or p.get("cost_price", 0) or 0)
                    opened_at_raw = managed_row.get("opened_at") or p.get("opened_at")
                    opened_at = None
                    if opened_at_raw:
                        try:
                            opened_at = datetime.fromisoformat(str(opened_at_raw))
                        except Exception:
                            opened_at = None
                    sell_scope = str(cfg.get("sell_strategy_scope") or "original_or_risk_exit").strip().lower()
                    entry_strategy = str(managed_row.get("strategy") or "").strip()
                    entry_strategy_params = (
                        managed_row.get("strategy_params")
                        if isinstance(managed_row.get("strategy_params"), dict)
                        else None
                    )
                    exit_strategy_row = best
                    exit_strategy_source = "current_best_strategy"
                    profile_cfg = (
                        managed_row.get("management_profile_config")
                        if isinstance(managed_row.get("management_profile_config"), dict)
                        else None
                    )
                    exit_cfg = dict(cfg)
                    if profile_cfg:
                        exit_cfg.update(profile_cfg)
                    if sell_scope != "current_best_strategy" and entry_strategy:
                        exit_strategy_row = {
                            **best,
                            "strategy": entry_strategy,
                            "strategy_label": managed_row.get("strategy_label") or entry_strategy,
                            "strategy_params": entry_strategy_params or {},
                            "scoring_source": "original_entry_strategy",
                        }
                        exit_strategy_source = "original_entry_strategy"
                    # Keep the configured pipeline for Worker/simulated positions. External
                    # adopted positions are the only rows allowed to override exit rules.
                    exit_pipeline = self._make_pipeline(exit_cfg) if profile_cfg else self._pipeline
                    exit_decision = exit_pipeline.evaluate_exit(
                        ScanContext(
                            symbol=sym,
                            strategy_name=str(exit_strategy_row["strategy"]),
                            bars_days=int(cfg["signal_bars_days"]),
                            kline=cfg["kline"],
                            relaxed_mode=bool(exit_cfg.get("signal_relaxed_mode", False)),
                            strategy_params=_strategy_params_for_scan_context(exit_strategy_row),
                            extra={
                                "sell_strategy_scope": sell_scope,
                                "exit_strategy_source": exit_strategy_source,
                                "current_best_strategy": best.get("strategy"),
                                "original_entry_strategy": entry_strategy or None,
                            },
                        ),
                        PositionSnapshot(
                            symbol=sym,
                            quantity=qty_held,
                            avg_cost=avg_cost,
                            current_price=current_price,
                            opened_at=opened_at,
                        ),
                    )
                    sell_hit = exit_decision.should_exit
                except Exception:
                    sell_hit = False
                if not sell_hit:
                    skipped_no_signal += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "sell",
                            "result": "skipped",
                            "reason": f"exit_miss:{exit_decision.reason if exit_decision else 'exception'}",
                            "score_error": score_error or None,
                            "trace": (exit_decision.metadata.get("exit_trace", []) if exit_decision else []),
                        }
                    )
                    continue
                can_sell, guard_reason, guard_trace = self._can_open_symbol_now_verbose(sym, cfg, action="sell")
                if not can_sell:
                    skipped_duplicate_guard += 1
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "sell",
                            "result": "skipped",
                            "reason": f"guard_block:{guard_reason}",
                            "trace": {"exit": exit_decision.metadata.get("exit_trace", []), "guards": guard_trace},
                        }
                    )
                    continue

                if bool(cfg.get("sell_full_position", True)):
                    sell_qty = qty_held
                else:
                    sell_qty = min(qty_held, max(1, int(cfg.get("sell_order_quantity", 100) or 100)))
                adopted_qty = max(0, _safe_int(managed_row.get("quantity"), 0))
                is_external_managed = str(managed_row.get("management_source") or "") == "external_adopted"
                if is_external_managed:
                    sell_qty = min(sell_qty, adopted_qty, qty_held)
                if sell_qty <= 0:
                    skipped_no_position += 1
                    continue

                management_trace = {
                    "source": managed_row.get("management_source") or "worker",
                    "profile": managed_row.get("management_profile"),
                    "exit_only": bool(managed_row.get("exit_only", False)),
                    "adopted_quantity": adopted_qty if is_external_managed else None,
                }
                if auto_execute and not dry_run_mode and not (
                    is_external_managed
                    and (
                        not bool(position_cfg.get("execution_enabled", False))
                        or bool(position_cfg.get("require_manual_confirm", True))
                    )
                ):
                    signal = self._create_and_execute_signal(
                        "sell",
                        sym,
                        exit_strategy_row,
                        int(sell_qty),
                        reason="position_best_strategy_sell_signal",
                        extra={
                            "position_management": management_trace,
                            "trace": {
                                "exit_reason": exit_decision.reason,
                                "exit_rules": exit_decision.metadata.get("exit_trace", []),
                                "guards": guard_trace,
                                "exit_strategy_source": exit_strategy_source,
                                "current_best_strategy": best.get("strategy"),
                                "original_entry_strategy": entry_strategy or None,
                                "score_error": score_error or None,
                                "position_management": management_trace,
                            }
                        },
                    )
                    created.append(signal)
                    if signal["status"] == "executed":
                        executed.append(signal)
                    elif signal["status"] in {"failed", "submission_unknown"}:
                        failed.append(signal)
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "sell",
                            "result": signal["status"],
                            "reason": signal.get("reason", ""),
                            "signal_id": signal.get("signal_id"),
                            "trace": signal.get("trace", {}),
                        }
                    )
                elif dry_run_mode:
                    signal = self._create_simulated_signal(
                        "sell",
                        sym,
                        exit_strategy_row,
                        int(sell_qty),
                        reason="dry_run_sell_signal",
                        extra={
                            "position_management": management_trace,
                            "trace": {
                                "exit_reason": exit_decision.reason,
                                "exit_rules": exit_decision.metadata.get("exit_trace", []),
                                "guards": guard_trace,
                                "exit_strategy_source": exit_strategy_source,
                                "current_best_strategy": best.get("strategy"),
                                "original_entry_strategy": entry_strategy or None,
                                "score_error": score_error or None,
                                "position_management": management_trace,
                            }
                        },
                    )
                    created.append(signal)
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "sell",
                            "result": "simulated",
                            "reason": "dry_run_mode",
                            "signal_id": signal.get("signal_id"),
                            "trace": signal.get("trace", {}),
                        }
                    )
                else:
                    signal = self._create_pending_signal(
                        sym,
                        exit_strategy_row,
                        int(sell_qty),
                        reason="position_best_strategy_sell_signal",
                        action="sell",
                        extra={
                            "position_management": management_trace,
                            "trace": {
                                "exit_reason": exit_decision.reason,
                                "exit_rules": exit_decision.metadata.get("exit_trace", []),
                                "guards": guard_trace,
                                "exit_strategy_source": exit_strategy_source,
                                "current_best_strategy": best.get("strategy"),
                                "original_entry_strategy": entry_strategy or None,
                                "score_error": score_error or None,
                                "position_management": management_trace,
                            }
                        },
                    )
                    created.append(signal)
                    decision_log.append(
                        {
                            "symbol": sym,
                            "side": "sell",
                            "result": "pending",
                            "reason": signal.get("reason", ""),
                            "signal_id": signal.get("signal_id"),
                            "trace": signal.get("trace", {}),
                        }
                    )

        rscan = self._research_scan_ctx if isinstance(self._research_scan_ctx, dict) else {}
        no_signal_diagnostics = self._build_no_signal_diagnostics(
            decision_log,
            cfg,
            skipped_no_signal=skipped_no_signal,
            strong_count=len(strong),
            buy_scan_target_count=buy_scan_target_count,
        )
        summary = {
            "scan_time": datetime.now().isoformat(),
            "scan_round_in_day": scan_round_in_day,
            "scan_round_in_day_by_market": scan_round_in_day_by_market,
            "scan_round_market": current_market,
            "strong_count": len(strong),
            "buy_scan_target_count": int(buy_scan_target_count),
            "pair_mode": pair_mode_enabled,
            "auto_execute": auto_execute,
            "dry_run_mode": dry_run_mode,
            "pair_mode_execution_forced_off": pair_mode_execution_forced_off,
            "research_allocation": {
                "config_enabled": bool(cfg.get("research_allocation_enabled")),
                "scan_applied": bool(rscan.get("applied")),
                "scan_reason": str(rscan.get("reason") or ""),
                "snapshot_meta": rscan.get("meta") if isinstance(rscan.get("meta"), dict) else {},
                "weights_symbol_count": len(rscan.get("weights") or {}) if isinstance(rscan.get("weights"), dict) else 0,
            },
            "created_signals": len(created),
            "created_by_side": scan_created_by_side,
            "executed_signals": len(executed),
            "failed_signals": len(failed),
            "daily_trade_count": self._daily_trade_count,
            "created": created,
            "executed": executed,
            "failed": failed,
            "strong_stocks": strong,
            "skipped": {
                "score_error": skipped_score_error,
                "no_signal": skipped_no_signal,
                "has_active_signal": skipped_has_active,
                "exception": skipped_exception,
                "duplicate_guard": skipped_duplicate_guard,
                "ml_filter": skipped_ml_filter,
                "no_position": skipped_no_position,
            },
            "invalid_symbol_errors": invalid_symbol_errors[:20],
            "pruned_invalid_symbols": sorted(set(pruned_invalid_symbols)),
            "no_signal_diagnostics": no_signal_diagnostics,
            "decision_log": decision_log[:80],
        }
        observer_sent = self._push_observer_hint_if_needed(summary, cfg)
        summary["observer_hint_sent"] = observer_sent
        summary["consecutive_no_signal_rounds"] = self._consecutive_no_signal_rounds
        # Keep scan latency alongside the decision evidence so a slow broker
        # history request is distinguishable from a genuinely empty signal set.
        summary["scan_duration_ms"] = round((time.perf_counter() - started) * 1000.0, 1)
        with self._lock:
            self._last_scan_at = summary["scan_time"]
            self._last_scan_summary = summary
            self._last_scan_summary_by_market[current_market] = dict(summary)
        self._persist_scan_audit(summary)
        emit_metric(
            event="auto_trader.run_scan_once",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(cfg.get("market", "us")), "pair_mode": bool(cfg.get("pair_mode", False))},
            extra={
                "strong_count": int(summary.get("strong_count", 0) or 0),
                "created_signals": int(summary.get("created_signals", 0) or 0),
                "executed_signals": int(summary.get("executed_signals", 0) or 0),
            },
        )
        return summary

    def _persist_scan_audit(self, summary: dict[str, Any]) -> None:
        """Persist concise, account-scoped scan evidence for post-restart diagnosis."""
        if not isinstance(summary, dict):
            return
        try:
            audit_context = self._scan_audit_context() if self._scan_audit_context else {}
            audit_context = audit_context if isinstance(audit_context, dict) else {}
            path = str(audit_context.get("path") or auto_trader_scan_audit_path())
            account_context = audit_context.get("account_context")
            if not isinstance(account_context, dict):
                account_context = self._account_context()
            rows: list[dict[str, Any]] = []
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                raw_rows = existing.get("scans") if isinstance(existing, dict) else None
                if isinstance(raw_rows, list):
                    rows = [dict(row) for row in raw_rows if isinstance(row, dict)]
            compact = {
                "scan_time": summary.get("scan_time"),
                "scan_round_in_day": summary.get("scan_round_in_day"),
                "scan_round_market": summary.get("scan_round_market"),
                "strong_count": summary.get("strong_count"),
                "buy_scan_target_count": summary.get("buy_scan_target_count"),
                "created_signals": summary.get("created_signals"),
                "created_by_side": summary.get("created_by_side"),
                "executed_signals": summary.get("executed_signals"),
                "failed_signals": summary.get("failed_signals"),
                "daily_trade_count": summary.get("daily_trade_count"),
                "scan_duration_ms": summary.get("scan_duration_ms"),
                # Keep the actual ranked rows in the account-scoped audit so
                # read-only API consumers can rebuild the list after restart.
                "strong_stocks": list(summary.get("strong_stocks") or [])[:200],
                "skipped": summary.get("skipped") if isinstance(summary.get("skipped"), dict) else {},
                "no_signal_diagnostics": (
                    summary.get("no_signal_diagnostics")
                    if isinstance(summary.get("no_signal_diagnostics"), dict)
                    else {}
                ),
                "decision_log": list(summary.get("decision_log") or [])[:16],
                "consecutive_no_signal_rounds": summary.get("consecutive_no_signal_rounds"),
                "observer_hint_sent": summary.get("observer_hint_sent"),
                **account_context,
            }
            rows.append(compact)
            payload = {
                "updated_at": datetime.now().isoformat(),
                **account_context,
                "scans": rows[-AUTO_TRADER_SCAN_AUDIT_MAX:],
            }
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = f"{path}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, path)
        except Exception:
            logger.exception("auto-trader scan audit persistence failed")

    def _create_pending_signal(
        self,
        symbol: str,
        strategy_row: dict[str, Any],
        quantity: int,
        reason: str = "strong_stock_best_strategy_signal",
        action: str = "buy",
        extra: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """创建待确认信号（半自动模式兼容）"""
        q = self._quote_last(symbol) or {}
        sid = f"AT-{uuid4().hex[:10].upper()}"
        now = datetime.now()
        signal = {
            "signal_id": sid,
            "status": "pending",
            "created_at": now.isoformat(),
            "expires_at": (now + timedelta(hours=6)).isoformat(),
            "symbol": symbol,
            "action": action,
            "quantity": int(quantity),
            "suggested_price": q.get("last"),
            "market_change_pct": q.get("change_pct"),
            "strategy": strategy_row.get("strategy"),
            "strategy_label": strategy_row.get("strategy_label"),
            "strategy_score": strategy_row.get("composite_score"),
            "reason": reason,
            "auto_executed": False,
            **self._account_context(),
        }
        sp2 = strategy_row.get("strategy_params")
        if isinstance(sp2, dict) and sp2:
            signal["strategy_params"] = dict(sp2)
        src2 = strategy_row.get("scoring_source")
        if isinstance(src2, str) and src2.strip():
            signal["scoring_source"] = src2.strip()
        if extra:
            signal.update(extra)
        
        with self._lock:
            self._signals[sid] = signal
        
        # 发送待确认通知
        self._push_pending_signal(signal)
        # 落盘，API/前端读取时能看到 Worker 生成的 pending 信号
        self._persist_signals_to_disk()
        
        return signal

    def _push_pending_signal(self, signal: dict[str, Any]) -> bool:
        """推送待确认信号（半自动模式）"""
        enabled = False
        try:
            from api.notification_preferences import should_send_semi_auto_pending

            enabled = bool(should_send_semi_auto_pending())
        except Exception:
            enabled = False

        signal["feishu_semi_auto_pending_enabled"] = enabled
        if not enabled:
            signal["feishu_semi_auto_pending_sent"] = False
            signal["feishu_semi_auto_pending_ok"] = False
            return False
        text = (
            "[AutoTrader 待确认下单 - 半自动模式]\n"
            f"信号ID: {signal['signal_id']}\n"
            f"标的: {signal['symbol']}\n"
            f"方向: {'买入' if signal.get('action') == 'buy' else '卖出'}\n"
            f"数量: {signal['quantity']} 股\n"
            f"建议价: {signal.get('suggested_price', '-')}\n"
            f"策略: {signal.get('strategy_label') or signal.get('strategy')}\n"
            f"策略评分: {signal.get('strategy_score')}\n"
            f"有效期至: {signal['expires_at']}\n\n"
            "请在 UI 调用确认接口执行下单。"
        )
        ok = bool(self._send_feishu(text))
        signal["feishu_semi_auto_pending_sent"] = True
        signal["feishu_semi_auto_pending_ok"] = ok
        signal["feishu_semi_auto_pending_at"] = datetime.now().isoformat()
        return ok

    def confirm_and_execute(self, signal_id: str, confirmation_token: Optional[str] = None) -> dict[str, Any]:
        """Confirm and execute a pending signal with an idempotent state transition."""
        now_iso = datetime.now().isoformat()
        idempotency_key = f"confirm:{signal_id}"
        with self._lock:
            s = self._signals.get(signal_id)
            if not s:
                return {"success": False, "error": "signal_not_found"}
            current_status = str(s.get("status") or "").strip().lower()
            if current_status in {"executed", "submitted", "partially_filled", "submission_unknown", "failed", "cancelled", "reviewed", "ignored"}:
                return {"success": True, "duplicate": True, "signal": dict(s)}
            if current_status == "executing":
                return {"success": False, "duplicate": True, "queued": True, "error": "signal_already_executing", "signal": dict(s)}
            if current_status != "pending":
                return {"success": False, "error": f"signal_not_pending:{s.get('status')}", "signal": dict(s)}
            if s.get('pair_trading') and not s.get('pair_recovery') and getattr(self, '_pair_journal', None) is not None:
                return {'success': False, 'error': 'legacy_pair_signal_requires_review'}
            if _is_us_option_symbol(str(s.get("symbol", ""))):
                s["status"] = "failed"
                s["error"] = "risk_blocked:auto_trader_option_symbol"
                s["updated_at"] = now_iso
                self._persist_signals_to_disk()
                return {"success": False, "signal": dict(s), "error": s["error"]}
            exp = _safe_parse_iso_datetime(s.get("expires_at"))
            if exp and datetime.now() > exp:
                s["status"] = "expired"
                s["updated_at"] = now_iso
                self._persist_signals_to_disk()
                return {"success": False, "error": "signal_expired", "signal": dict(s)}
            s["status"] = "executing"
            s["confirmation_started_at"] = now_iso
            s["confirmation_idempotency_key"] = idempotency_key
            s["updated_at"] = now_iso
            self._persist_signals_to_disk()
            action = str(s.get("action", "buy"))
            symbol = str(s.get("symbol") or "")
            quantity = _safe_int(s.get("quantity"), 0)
            strategy_info = {
                "strategy": s.get("strategy"),
                "composite_score": s.get("strategy_score"),
                "suggested_price": s.get("suggested_price"),
            }

        exec_result = self._execute_trade_with_risk_control(
            action,
            symbol,
            quantity,
            strategy_info,
            confirmation_token=confirmation_token,
            idempotency_key=signal_id if s.get('pair_recovery') else idempotency_key,
            **({'pair_recovery': s['pair_recovery']} if s.get('pair_recovery') else {}),
        )

        with self._lock:
            s = self._signals.get(signal_id)
            if not s:
                return {"success": False, "error": "signal_not_found_after_execute"}
            if exec_result.get("success"):
                trade_record = exec_result.get("trade_record") if isinstance(exec_result.get("trade_record"), dict) else {}
                submitted_qty = _safe_int(trade_record.get("submitted_quantity"), _safe_int(trade_record.get("quantity"), _safe_int(s.get("quantity"), 0)))
                requested_qty = _safe_int(trade_record.get("requested_quantity"), _safe_int(s.get("quantity"), 0))
                s["quantity"] = submitted_qty
                if requested_qty != submitted_qty:
                    s["requested_quantity"] = requested_qty
                    s["risk_quantity_adjustment"] = trade_record.get("risk_quantity_adjustment")
                if trade_record.get("filled_quantity") is not None:
                    s["filled_quantity"] = trade_record.get("filled_quantity")
                if trade_record.get("avg_fill_price") is not None:
                    s["avg_fill_price"] = trade_record.get("avg_fill_price")
                if trade_record.get("position_before_quantity") is not None:
                    s["position_before_quantity"] = trade_record.get("position_before_quantity")
                if trade_record.get("position_before_cost_price") is not None:
                    s["position_before_cost_price"] = trade_record.get("position_before_cost_price")
                if trade_record.get("order_id"):
                    s["order_id"] = str(trade_record.get("order_id"))
                if trade_record.get("order_status") is not None:
                    s["order_status"] = trade_record.get("order_status")
                s["status"] = "submitted" if s.get("order_id") else "executed"
                if not s.get("order_id") or self._broker_terminal_status(s.get("order_status")) == "filled":
                    s["status"] = "executed"
                    s["executed_at"] = datetime.now().isoformat()
                s["execution_result"] = exec_result
            else:
                s["status"] = "submission_unknown" if exec_result.get("manual_review_required") else "failed"
                s["error"] = exec_result.get("error")
                s["execution_result"] = exec_result
                if exec_result.get("manual_review_required"):
                    s["manual_review_required"] = True
                    s["submission_outcome"] = "unknown"
                    s["manual_review_reason"] = "entry_submit_outcome_unknown"
            s["updated_at"] = datetime.now().isoformat()
            signal_out = dict(s)
        self._persist_signals_to_disk()
        if exec_result.get("success") and signal_out.get("order_id"):
            sync_res = self.sync_signal_order_status(signal_id)
            if sync_res.get("ok") and isinstance(sync_res.get("signal"), dict):
                signal_out = sync_res["signal"]
        if exec_result.get("success") and str(signal_out.get("status") or "").lower() == "executed":
            consistency_res = self.verify_signal_position_consistency(signal_id)
            if consistency_res.get("ok") and isinstance(consistency_res.get("signal"), dict):
                signal_out = consistency_res["signal"]
        record_worker_position_fill(signal_out)
        self._apply_external_position_exit_if_filled(signal_out)
        self._persist_open_positions_snapshot()

        return {
            "success": exec_result.get("success"),
            "signal": signal_out,
            "error": exec_result.get("error"),
        }

    def mark_signal_result(self, signal_id: str, status: str, extra: Optional[dict[str, Any]] = None) -> Optional[dict[str, Any]]:
        with self._lock:
            s = self._signals.get(signal_id)
            if not s:
                return None
            s["status"] = status
            s["updated_at"] = datetime.now().isoformat()
            if extra:
                s.update(extra)
            self._persist_signals_to_disk()
            return dict(s)

    def manually_resolve_signal(
        self,
        signal_id: str,
        resolution: str,
        *,
        note: str = "",
        sync_first: bool = False,
    ) -> dict[str, Any]:
        if sync_first:
            self.sync_signal_order_status(signal_id)
        res = str(resolution or "").strip().lower()
        if res not in {"reviewed", "ignored", "cancelled", "failed"}:
            return {"ok": False, "error": "invalid_resolution", "signal_id": signal_id}
        with self._lock:
            s = self._signals.get(signal_id)
            if not s:
                return {"ok": False, "error": "signal_not_found", "signal_id": signal_id}
            s["manual_resolution"] = res
            s["manual_resolution_note"] = str(note or "").strip()
            s["manual_resolution_at"] = datetime.now().isoformat()
            s["status"] = res
            s["updated_at"] = datetime.now().isoformat()
            signal_out = dict(s)
        self._persist_signals_to_disk()
        self._persist_open_positions_snapshot()
        return {"ok": True, "signal": signal_out}

    def _persist_signals_to_disk(self) -> None:
        """
        将当前内存中的 signals 落盘到磁盘 JSON。
        解决 API 与 Worker 不共享内存导致“待确认列表为空”的问题。
        """
        if not self._signal_store_writable:
            return
        try:
            with self._lock:
                signals = list(self._signals.values())

            # 控制文件大小：保留最新 N 条
            signals = sorted(
                signals,
                key=lambda x: str(x.get("created_at") or x.get("updated_at") or ""),
                reverse=True,
            )[:AUTO_TRADER_SIGNALS_PERSIST_MAX]

            payload = {"updated_at": datetime.now().isoformat(), "signals": signals}
            tmp = f"{AUTO_TRADER_SIGNALS_PERSIST_FILE}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                # Longbridge order details may contain Decimal values.
                # A persistence failure must not hide freshly generated exit
                # signals from the API after the scan has completed.
                json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
                f.write("\n")
            os.replace(tmp, AUTO_TRADER_SIGNALS_PERSIST_FILE)
        except Exception:
            pass

    def prune_signal_lifecycle(self, reason: str = "service") -> dict[str, Any]:
        result = prune_persisted_signals(reason=reason)
        archived_ids = {str(x or "").strip() for x in result.get("archived_signal_ids", []) if str(x or "").strip()}
        if archived_ids:
            with self._lock:
                for sid in archived_ids:
                    self._signals.pop(sid, None)
        return result

    def list_signals(self, status: str = "all") -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._signals.values())
        if status == "all":
            return sorted(rows, key=lambda x: x["created_at"], reverse=True)
        if status == "executed":
            return [
                r
                for r in rows
                if r.get("status") in _visible_order_result_statuses()
            ]
        return [r for r in rows if r.get("status") == status]

    def drop_signals(self, signal_ids: list[str]) -> int:
        ids = {str(x or "").strip() for x in (signal_ids or []) if str(x or "").strip()}
        if not ids:
            return 0
        removed = 0
        with self._lock:
            for sid in ids:
                if sid in self._signals:
                    self._signals.pop(sid, None)
                    removed += 1
        return removed

    def get_signal(self, signal_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            return self._signals.get(signal_id)

    def list_executed_trades(self, limit: int = 50) -> list[dict[str, Any]]:
        """获取已执行的交易记录"""
        with self._lock:
            trades = list(self._executed_trades)
        return sorted(trades, key=lambda x: x.get("executed_at", ""), reverse=True)[:limit]

    def get_status(self, *, for_runtime_export: bool = False) -> dict[str, Any]:
        """获取AutoTrader状态。for_runtime_export 仅 Worker 写 runtime 时用，避免 API 进程误把未运行调度的状态混进 HTTP 顶层。"""
        self._reset_daily_counter_if_needed()
        with self._lock:
            cfg = dict(self._config)
            enabled_markets = self.enabled_markets(cfg)
            market_channels = {
                market: {
                    "enabled": True,
                    "config": self.market_channel_config(market, cfg),
                    "last_scan_summary": dict(self._last_scan_summary_by_market.get(market) or {}),
                    "last_scan_at": (self._last_scan_summary_by_market.get(market) or {}).get("scan_time"),
                }
                for market in enabled_markets
            }
            out: dict[str, Any] = {
                "enabled": cfg.get("enabled", False),
                "auto_execute": cfg.get("auto_execute", False),
                "pair_mode": bool(cfg.get("pair_mode", False)),
                "pair_trading": {
                    "enabled": bool(normalize_pair_trading_config(cfg.get("pair_trading")).get("enabled")),
                    "config": normalize_pair_trading_config(cfg.get("pair_trading")),
                    "states": self._pair_trading_controller.states(),
                },
                "running": self._running,
                "daily_trade_count": self._daily_trade_count,
                "max_daily_trades": cfg.get("max_daily_trades", 5),
                "daily_loss_circuit_enabled": bool(cfg.get("daily_loss_circuit_enabled", True)),
                "daily_loss_limit_pct": float(cfg.get("daily_loss_limit_pct", 0.03) or 0.03),
                "daily_loss_pct": round(float(self._daily_loss_pct or 0.0), 6),
                "daily_loss_circuit_triggered": bool(self._daily_loss_circuit_triggered),
                "daily_loss_circuit_reason": self._daily_loss_circuit_reason,
                "daily_loss_circuit_at": self._daily_loss_circuit_at,
                "daily_start_equity": self._daily_start_equity,
                "daily_last_equity": self._daily_last_equity,
                "consecutive_loss_stop_enabled": bool(cfg.get("consecutive_loss_stop_enabled", True)),
                "consecutive_loss_stop_count": int(cfg.get("consecutive_loss_stop_count", 3) or 3),
                "consecutive_loss_count": int(self._consecutive_loss_count),
                "consecutive_loss_stop_triggered": bool(self._consecutive_loss_stop_triggered),
                "consecutive_loss_stop_reason": self._consecutive_loss_stop_reason,
                "consecutive_loss_stop_at": self._consecutive_loss_stop_at,
                "last_trade_pnl_estimate": self._last_trade_pnl_estimate,
                "risk_state_restored": bool(self._risk_state_restored),
                "risk_state_path": _risk_state_path(),
                "last_scan_at": self._last_scan_at,
                "last_scan_summary_by_market": {
                    market: dict(summary) for market, summary in self._last_scan_summary_by_market.items()
                },
                "enabled_markets": enabled_markets,
                "market_channels": market_channels,
                "consecutive_no_signal_rounds": self._consecutive_no_signal_rounds,
                "last_observer_hint_round": self._last_observer_hint_round,
                "observer_mode_enabled": bool(cfg.get("observer_mode_enabled", True)),
                "observer_no_signal_rounds": int(cfg.get("observer_no_signal_rounds", 3) or 3),
                "last_observer_push_at": self._last_observer_push_at,
                "total_signals": len(self._signals),
                "pending_signals": len([s for s in self._signals.values() if s.get("status") == "pending"]),
                "submitted_signals": len(
                    [s for s in self._signals.values() if s.get("status") in {"executing", "submitted", "partially_filled"}]
                ),
                "manual_review_signals": len(
                    [s for s in self._signals.values() if s.get("status") == "submission_unknown"]
                ),
                "executed_signals": len([s for s in self._signals.values() if s.get("status") == "executed"]),
                "simulated_open_positions": self._simulated_position_rows(refresh_quotes=False),
                "simulated_open_positions_path": _simulated_positions_path(),
                "restored_open_positions": deepcopy(self._restored_open_positions),
                "restored_open_positions_meta": deepcopy(self._restored_open_positions_meta),
                "open_state_snapshot_path": _open_state_snapshot_path(),
                **self._account_context(),
                "positions_available": bool(self._positions_available),
                "positions_unavailable_reason": self._positions_unavailable_reason,
                "research_allocation": {
                    "config_enabled": bool(cfg.get("research_allocation_enabled")),
                    "last_scan": self._last_research_allocation_ctx,
                },
            }
            if for_runtime_export:
                out["scheduler"] = {
                    "scan_in_progress": self._scheduler_scan_in_progress,
                    "scan_started_at": self._scheduler_scan_started_at,
                    "scan_finished_at": self._scheduler_scan_finished_at,
                    "last_error": self._scheduler_last_error,
                }
            return out

    def _loop(self) -> None:
        while True:
            with self._lock:
                if not self._running:
                    break
                base_cfg = dict(self._config)
            if not base_cfg.get("enabled"):
                time.sleep(5)
                continue
            markets = self.enabled_markets(base_cfg)
            now = time.monotonic()
            due_markets: list[str] = []
            for market in markets:
                channel = self.market_channel_config(market, base_cfg)
                interval = max(30, int(channel.get("interval_seconds", 300) or 300))
                if now - float(self._last_market_scan_monotonic.get(market, 0.0) or 0.0) >= interval:
                    due_markets.append(market)
            if not due_markets:
                time.sleep(1.0)
                continue
            for market in due_markets:
                started_wall = time.perf_counter()
                with self._lock:
                    self._scheduler_scan_started_at = datetime.now().isoformat()
                    self._scheduler_scan_finished_at = None
                    self._scheduler_last_error = None
                    self._scheduler_scan_in_progress = True
                try:
                    self.run_scan_once(market=market)
                    self._last_market_scan_monotonic[market] = time.monotonic()
                except Exception as e:
                    err_msg = f"{type(e).__name__}: {e}"
                    with self._lock:
                        self._scheduler_last_error = err_msg[:4000]
                    logger.exception("auto_trader scheduler run_scan_once failed")
                    emit_metric(
                        event="auto_trader.scheduler_scan_once",
                        ok=False,
                        elapsed_ms=(time.perf_counter() - started_wall) * 1000.0,
                        tags={"market": str(market)},
                        extra={"error": err_msg[:2000]},
                    )
                finally:
                    with self._lock:
                        self._scheduler_scan_finished_at = datetime.now().isoformat()
                        self._scheduler_scan_in_progress = False

    def start_scheduler(self) -> bool:
        with self._lock:
            if self._running:
                return True
            self._running = True
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            return True

    def stop_scheduler(self) -> bool:
        with self._lock:
            self._running = False
        return True


# Singleton instance
_auto_trader: Optional[AutoTraderService] = None


def init_auto_trader(
    fetch_bars: Callable[[str, int, str], list[Any]],
    quote_last: Callable[[str], Optional[dict[str, float]]],
    send_feishu: Callable[[str], bool],
    execute_trade: Callable[..., dict[str, Any]],
    get_positions: Callable[[], dict[str, Any]],
    get_account: Callable[[], dict[str, Any]],
) -> AutoTraderService:
    global _auto_trader
    if _auto_trader is None:
        _auto_trader = AutoTraderService(
            fetch_bars=fetch_bars,
            quote_last=quote_last,
            send_feishu=send_feishu,
            execute_trade=execute_trade,
            get_positions=get_positions,
            get_account=get_account,
        )
    return _auto_trader


def get_auto_trader() -> Optional[AutoTraderService]:
    return _auto_trader
