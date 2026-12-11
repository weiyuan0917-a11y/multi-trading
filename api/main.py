import json
import os
import re
import sys
import subprocess
import shutil
import atexit
import threading
import time
import socket
import hmac
import urllib.parse
import urllib.request
import urllib.error
from collections import OrderedDict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from typing import Any, Callable, Literal, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

# Set the Windows backend default before any dependency can initialize OpenBLAS.
if os.name == "nt":
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


from fastapi import Body, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError

ROOT = os.path.abspath(
    os.getenv("MULTITRADING_ROOT")
    or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
MCP_DIR = os.path.join(ROOT, "mcp_server")
# 回测中心：服务器本地 K 线缓存（分批拉取合并后写入，供 compare 直接读取）
KLINE_SERVER_CACHE_DIR = os.path.join(ROOT, "data", "klines")
KLINE_DISK_CACHE_TTL_SECONDS = max(
    0,
    int(os.getenv("LONGPORT_KLINE_DISK_CACHE_TTL_SECONDS", str(30 * 86400)) or str(30 * 86400)),
)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
if MCP_DIR not in sys.path:
    sys.path.insert(0, MCP_DIR)

import logging
from runtime_process_utils import is_pid_alive, managed_subprocess_status, read_pid_file
from api.services.disk_cache import (
    binary_cache_path as disk_cache_binary_path,
    read_cache as read_disk_cache,
    write_cache as write_disk_cache,
)

logging.getLogger('asyncio').setLevel(logging.ERROR)

_PROCESS_LOOKUP_CACHE_TTL_SECONDS = 2.0
_script_pid_cache: dict[str, tuple[float, list[int]]] = {}
_script_pid_cache_lock = threading.Lock()
_pid_commandline_cache: dict[int, tuple[float, str]] = {}
_pid_commandline_cache_lock = threading.Lock()

from config.live_settings import live_settings
from config.user_env_store import resolve_user_env_with_defaults
from longbridge.openapi import (
    AdjustType,
    OrderSide,
    OrderType,
    Period,
    TimeInForceType,
    TradeSessions,
)
from mcp_server.backtest_engine import BacktestEngine, Bar, coerce_bar_datetime
from mcp_server.ml_common import (
    FEATURE_COLUMNS,
    build_ml_feature_frame,
    create_ml_classifier,
    walk_forward_probability_map,
)
from mcp_server.fee_model import (
    get_default_fee_schedule,
    get_fee_schedule,
    estimate_stock_order_fee,
    estimate_us_option_order_fee,
    set_fee_schedule,
)
from mcp_server.market_analysis import get_comprehensive_analysis, get_sector_rotation
from mcp_server.risk_manager import RiskConfig, get_manager, load_config, save_config, trade_value
from mcp_server.strategies import get_strategy, list_strategy_metadata, list_strategy_names
from mcp_server.options_service import (
    build_order_legs,
    estimate_option_fee_for_legs,
    submit_option_order_with_risk,
    fetch_option_expiries,
    fetch_option_chain,
    get_option_positions as svc_get_option_positions,
    get_option_orders as svc_get_option_orders,
    get_option_pnl_calendar as svc_get_option_pnl_calendar,
    get_stock_pnl_calendar as svc_get_stock_pnl_calendar,
    run_option_backtest as svc_run_option_backtest,
)
from api.etf_pair_bar_store import PairBarStore
from api.auto_trader import (
    AutoTraderService,
    auto_trader_config_path_for_owner,
    auto_trader_scan_audit_path,
    load_latest_scan_audit,
    load_latest_scan_audits_by_market,
    make_feishu_sender,
    load_persisted_signals,
    summarize_legacy_unscoped_signals,
)
from api.routers.local_context import get_local_owner

from api.longport_history_gate import (
    PRIORITY_HIGH,
    PRIORITY_LOW,
    acquire_history_slot,
    longport_history_priority,
    release_history_slot,
    using_priority_param,
)
from api.notification_preferences import (
    load_notification_preferences,
)
from api.schemas_auto_trader import (
    AutoTraderConfirmBody,
    AutoTraderFundamentalScoresRefreshBody,
    AutoTraderMlMatrixApplyBody,
    AutoTraderMlMatrixRunBody,
    AutoTraderResearchRunBody,
    AutoTraderStrategyMatrixRunBody,
    FactorLabPaperConsumeBody,
    FactorLabFundamentalRefreshBody,
    FactorLabIndexRefreshBody,
    FactorLabPaperHandoffBody,
    FactorLabRunBody,
)
from api.schemas_backtest import BacktestBarItem, BacktestKline
from api.schemas_options_trade import SubmitOrderBody
from api.auto_trader_research import (
    get_factor_ab_report,
    get_factor_ab_report_markdown,
    get_ml_param_matrix_result,
    get_model_compare,
    get_research_snapshot,
    get_research_status,
    get_strategy_param_matrix_result,
    get_research_snapshot_history_result,
    ml_matrix_row_to_auto_trader_patch,
    list_research_snapshot_history,
    resolve_ml_matrix_row_for_apply,
    run_ml_param_matrix,
    run_research_snapshot,
    run_strategy_param_matrix,
    merge_fundamental_profiles_into_research_snapshot,
)
from api.factor_lab import (
    FactorLabError,
    FactorLabStore,
    attach_factor_proposal_feasibility,
    default_factor_proposals,
    factor_catalog,
    factor_proposal_feasibility,
    fetch_factor_lab_bars,
    normalize_factor_lab_proposals,
    normalize_factor_proposal,
    prepare_factor_lab_fundamental_context,
    prepare_factor_feasibility_report,
    run_factor_lab_with_fetcher,
)
from api.factor_lab_fundamentals import FactorLabFundamentalStore, collect_us_sec_pit_observations
from api.factor_lab_market_data import DEFAULT_INDEX_SYMBOLS, FactorLabIndexStore
from api.factor_lab_handoff import FactorLabHandoffError, FactorLabPaperHandoffStore
from api.factor_lab_paper import FactorLabPaperError, FactorLabPaperLedgerStore
from api.factor_lab_accounts import paper_account, PAPER_CURRENCIES
from api.factor_lab_worker import (PaperWorkerScheduler, FactorLabWorkerError, completed_market_sessions,
                                   market_session_state, run_paper_worker_once, validate_quotes)
from filelock import FileLock, Timeout as FileLockTimeout
from api.fundamental_scoring import get_cached_fundamental_scores, refresh_fundamental_scores
from api.perf_metrics import emit_metric, read_recent_metrics
from api.research_data_provider import LongPortResearchProvider, OpenBBClient, ResearchProviderRouter, TradingAgentsClient
from api.brokers import BrokerCredentials, service_layer as broker_service
from api.services.broker_client_service import (
    broker_rate_limit_retry_after,
    is_broker_connect_error as is_longport_connect_error,
    is_broker_rate_limited,
    throttled_reset_contexts,
)
from api.services.account_registry import get_account_registry
from api.services.fosun_push_minute_cache import (
    get_fosun_push_minute_cache,
    shutdown_fosun_push_minute_cache,
)
from api.services.public_market_data_service import get_public_market_data_service
from api.services.global_market_fallback import close_global_quote_contexts, get_global_longbridge_quote_context
from api.services.runtime_state import get_runtime_state
from api.services.trade_permissions import ensure_l3_confirmation as _service_ensure_l3_confirmation
from api.services.auto_trader_config_service import manual_worker_sync_notice
from api.services.worker_instance_registry import (
    WorkerInstanceConflict,
    WorkerInstanceIdentity,
    get_worker_instance_registry,
    multi_account_live_workers_enabled,
)
from api.routers.finance_calendar import router as finance_calendar_router
from api.routers import (
    agent_strategy_lab_router,
    audit_router,
    auto_trading_router,
    auto_trader_router,
    backtest_router,
    backtests_router,
    cloud_collector_status_router,
    dashboard_market_router,
    fees_risk_router,
    market_data_router,
    market_news_router,
    notifications_router,
    options_trade_router,
    qqq_0dte_quote_collector_router,
    qqq_0dte_strategy_router,
    setup_router,
    workflow_router,
)


_RUNTIME_STATE = get_runtime_state()
_ctx_lock = _RUNTIME_STATE.ctx_lock
quote_ctx: Optional[Any] = _RUNTIME_STATE.quote_ctx
trade_ctx: Optional[Any] = _RUNTIME_STATE.trade_ctx
LONGPORT_CONNECTION_LIMIT = max(1, int(os.getenv("LONGPORT_CONNECTION_LIMIT", "10")))
ACCOUNT_REGISTRY = get_account_registry()
DEFAULT_ACCOUNT_ID = ACCOUNT_REGISTRY.get_default_account_id()
ACTIVE_BROKER_ID = ACCOUNT_REGISTRY.get_account_record(DEFAULT_ACCOUNT_ID).broker_provider
_longport_last_error: Optional[str] = _RUNTIME_STATE.broker_last_error
_longport_last_init_at: Optional[str] = _RUNTIME_STATE.broker_last_init_at
MCP_PID_FILE = os.path.join(MCP_DIR, ".longport_mcp.pid")
FEISHU_PID_FILE = os.path.join(MCP_DIR, ".feishu_bot.pid")
WATCHDOG_PID_FILE = os.path.join(ROOT, ".backend_watchdog.pid")
WATCHDOG_PAUSE_FILE = os.path.join(ROOT, ".backend_watchdog.pause")
WATCHDOG_BUSY_FILE = os.path.join(ROOT, ".backend_watchdog.busy")
AUTO_TRADER_PID_FILE = os.path.join(ROOT, ".auto_trader_worker.pid")
AUTO_TRADER_SUPERVISOR_PID_FILE = os.path.join(ROOT, ".auto_trader_supervisor.pid")
AUTO_TRADER_SUPERVISOR_STOP_FILE = os.path.join(ROOT, ".auto_trader_supervisor.stop")
AUTO_TRADER_SUPERVISOR_STATUS_FILE = os.path.join(ROOT, ".auto_trader_supervisor.status.json")
AUTO_TRADER_WORKER_RUNTIME_FILE = os.path.join(ROOT, ".auto_trader_worker.runtime.json")
AUTO_TRADER_WORKER_TRIGGER_SCAN_FILE = os.path.join(ROOT, ".auto_trader_worker.trigger_scan")
AUTO_TRADER_WORKER_CONFIRM_SIGNALS_FILE = os.path.join(ROOT, ".auto_trader_worker.confirm_signals.json")
AUTO_TRADER_WORKER_SIGNAL_ACTIONS_FILE = os.path.join(ROOT, ".auto_trader_worker.signal_actions.json")
QQQ_0DTE_LIVE_WORKER_PID_FILE = os.path.join(ROOT, ".qqq_0dte_live_worker.pid")
QQQ_0DTE_LIVE_WORKER_STOP_FILE = os.path.join(ROOT, ".qqq_0dte_live_worker.stop")
QQQ_0DTE_LIVE_WORKER_RUNTIME_FILE = os.path.join(ROOT, ".qqq_0dte_live_worker.runtime.json")
QQQ_0DTE_LIVE_WORKER_MANUAL_REVIEW_LOCK_FILE = os.path.join(ROOT, "data", "qqq_0dte", "live_worker_manual_review_lock.json")
QQQ_0DTE_LIVE_WORKER_ORDER_LIFECYCLE_FILE = os.path.join(ROOT, "data", "qqq_0dte", "live_worker_order_lifecycle.jsonl")
QQQ_0DTE_QUOTE_COLLECTOR_PID_FILE = os.path.join(ROOT, ".qqq_0dte_quote_collector.pid")
QQQ_0DTE_QUOTE_COLLECTOR_STOP_FILE = os.path.join(ROOT, ".qqq_0dte_quote_collector.stop")
QQQ_0DTE_QUOTE_COLLECTOR_RUNTIME_FILE = os.path.join(ROOT, ".qqq_0dte_quote_collector.runtime.json")
QQQ_1DTE_LIVE_WORKER_PID_FILE = os.path.join(ROOT, ".qqq_1dte_live_worker.pid")
QQQ_1DTE_LIVE_WORKER_STOP_FILE = os.path.join(ROOT, ".qqq_1dte_live_worker.stop")
QQQ_1DTE_LIVE_WORKER_RUNTIME_FILE = os.path.join(ROOT, ".qqq_1dte_live_worker.runtime.json")
QQQ_1DTE_LIVE_WORKER_MANUAL_REVIEW_LOCK_FILE = os.path.join(ROOT, "data", "qqq_1dte", "live_worker_manual_review_lock.json")
QQQ_1DTE_LIVE_WORKER_ORDER_LIFECYCLE_FILE = os.path.join(ROOT, "data", "qqq_1dte", "live_worker_order_lifecycle.jsonl")
STOCK_OPTIONS_SWING_WORKER_PID_FILE = os.path.join(ROOT, ".stock_options_swing_worker.pid")
STOCK_OPTIONS_SWING_WORKER_STOP_FILE = os.path.join(ROOT, ".stock_options_swing_worker.stop")
STOCK_OPTIONS_SWING_WORKER_RUNTIME_FILE = os.path.join(ROOT, ".stock_options_swing_worker.runtime.json")
WORKER_INSTANCE_REGISTRY = get_worker_instance_registry()
WATCHDOG_LOG_FILE = os.path.join(ROOT, "launcher_watchdog.log")
_RESEARCH_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_TRADINGAGENTS_EXECUTOR = ThreadPoolExecutor(max_workers=1)
_RESEARCH_PROCESS_WORKERS = max(1, int(os.getenv("AUTO_TRADER_RESEARCH_PROCESS_WORKERS", "1")))
if os.name == "nt":
    # Windows 上强制关闭 research 进程池，避免 spawn 子进程导致终端窗口反复弹出/消失。
    _RESEARCH_USE_PROCESS_EXECUTOR = False
else:
    _RESEARCH_USE_PROCESS_EXECUTOR = str(
        os.getenv("AUTO_TRADER_RESEARCH_USE_PROCESS_EXECUTOR", "1")
    ).strip().lower() in {"1", "true", "yes", "on"}
_RESEARCH_PROCESS_EXECUTOR: ProcessPoolExecutor | None = None
_RESEARCH_PROCESS_EXECUTOR_LOCK = threading.RLock()
_RESEARCH_TASKS_LOCK = _RUNTIME_STATE.research_tasks_lock
_AUTO_TRADER_CONFIRM_QUEUE_LOCK = threading.RLock()
_AUTO_TRADER_SIGNAL_ACTION_QUEUE_LOCK = threading.RLock()
_AUTO_TRADER_PROCESS_OP_LOCK = threading.RLock()
_QQQ_LIVE_WORKERS_PROCESS_OP_LOCK = threading.RLock()
_STARTUP_SIDE_EFFECTS_LOCK = threading.RLock()
_STARTUP_REVERSAL_WATCHER_STARTED = False
_STARTUP_RUNTIME_MONITOR_STARTED = False
_RUNTIME_MONITOR_STOP = threading.Event()
_STARTUP_AUTO_TRADER_BOOTSTRAPPED = False
_RESEARCH_TASKS: dict[str, dict[str, Any]] = _RUNTIME_STATE.research_tasks
_RESEARCH_TASK_MAX_KEEP = max(50, int(os.getenv("AUTO_TRADER_RESEARCH_TASK_MAX_KEEP", "200")))
_RESEARCH_TASK_MAX_PENDING = max(1, int(os.getenv("AUTO_TRADER_RESEARCH_TASK_MAX_PENDING", "3")))
_RESEARCH_BUSY_LOCK = _RUNTIME_STATE.research_busy_lock
_RESEARCH_BUSY_ACTIVE = _RUNTIME_STATE.research_busy_active
_RESEARCH_BUSY_HEARTBEAT_THREAD: threading.Thread | None = None
_RESEARCH_BUSY_HEARTBEAT_STOP = threading.Event()
_RESEARCH_BUSY_HEARTBEAT_INTERVAL_SECONDS = max(
    5.0, float(os.getenv("AUTO_TRADER_RESEARCH_BUSY_HEARTBEAT_SECONDS", "15"))
)
_TRADINGAGENTS_TASKS_LOCK = threading.RLock()
_TRADINGAGENTS_TASKS: dict[str, dict[str, Any]] = {}
_TRADINGAGENTS_TASK_MAX_KEEP = max(20, int(os.getenv("TRADINGAGENTS_TASK_MAX_KEEP", "100")))
_LONGPORT_INVALID_SYMBOL_CACHE_LOCK = threading.RLock()
_LONGPORT_INVALID_SYMBOL_CACHE_TTL_SECONDS = max(
    300, int(os.getenv("LONGPORT_INVALID_SYMBOL_CACHE_TTL_SECONDS", "21600"))
)
_LONGPORT_INVALID_SYMBOL_CACHE: dict[str, tuple[float, str]] = {}
_LONGPORT_BARS_MEM_CACHE_LOCK = threading.RLock()
_LONGPORT_BARS_MEM_CACHE: OrderedDict[str, tuple[float, list[Bar], int]] = OrderedDict()
_LONGPORT_BARS_MEM_CACHE_TTL_SECONDS = max(1, int(os.getenv("LONGPORT_BARS_MEM_CACHE_TTL_SECONDS", "15")))
_LONGPORT_BARS_MEM_CACHE_MAX_ENTRIES = max(100, int(os.getenv("LONGPORT_BARS_MEM_CACHE_MAX_ENTRIES", "3000")))
_LONGPORT_BARS_MEM_CACHE_MAX_BYTES = max(
    32 * 1024 * 1024,
    int(float(os.getenv("LONGPORT_BARS_MEM_CACHE_MAX_MB", "256") or "256") * 1024 * 1024),
)
_LONGPORT_BARS_MEM_CACHE_BYTES = 0
_LONGPORT_BARS_INFLIGHT_LOCK = threading.RLock()
_LONGPORT_BARS_INFLIGHT: dict[str, dict[str, Any]] = {}
_LONGPORT_BARS_INFLIGHT_HOLD_SECONDS = max(3, int(os.getenv("LONGPORT_BARS_INFLIGHT_HOLD_SECONDS", "8")))
_STRONG_STOCKS_CACHE_LOCK = threading.RLock()
_STRONG_STOCKS_CACHE: dict[str, dict[str, Any]] = {}
_STRONG_STOCKS_CACHE_TTL_SECONDS = max(3, int(os.getenv("AUTO_TRADER_STRONG_STOCKS_CACHE_TTL_SECONDS", "12")))
_STRONG_STOCKS_CACHE_STALE_SECONDS = max(
    _STRONG_STOCKS_CACHE_TTL_SECONDS, int(os.getenv("AUTO_TRADER_STRONG_STOCKS_CACHE_STALE_SECONDS", "180"))
)
_STRONG_STOCKS_SEMAPHORE = threading.BoundedSemaphore(max(1, int(os.getenv("AUTO_TRADER_STRONG_STOCKS_MAX_CONCURRENCY", "1"))))
_STRONG_STOCKS_REFRESH_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(os.getenv("AUTO_TRADER_STRONG_STOCKS_REFRESH_WORKERS", "1")))
)
_STRONG_STOCKS_REFRESH_LOCK = threading.RLock()
_STRONG_STOCKS_REFRESH_INFLIGHT: set[str] = set()
LONGPORT_GATEWAY_BASE_URL = str(os.getenv("LONGPORT_GATEWAY_BASE_URL", "")).strip().rstrip("/")
LONGPORT_GATEWAY_TIMEOUT_SECONDS = max(1.0, float(os.getenv("LONGPORT_GATEWAY_TIMEOUT_SECONDS", "8")))


def _worker_instance_artifact(
    worker_type: str,
    name: str,
    fallback: str,
    *,
    owner_id: str | None = None,
) -> str:
    try:
        active = WORKER_INSTANCE_REGISTRY.active_for(worker_type, owner_id=owner_id)
        paths = active.get("paths") if isinstance(active, dict) and isinstance(active.get("paths"), dict) else {}
        resolved = str(paths.get(name) or "").strip()
        return resolved or fallback
    except Exception:
        return fallback


def _auto_trader_confirm_queue_file(owner_id: str | None = None) -> str:
    """Return the confirmation queue used by the owner's active Worker instance.

    Workers launched through the instance registry receive a per-instance
    ``MT_WORKER_CONFIRM_SIGNALS_FILE``.  Writing confirmations to the legacy
    root file leaves the request permanently queued because the Worker never
    reads that file.
    """
    return _worker_instance_artifact(
        "auto_trader", "confirm_signals", AUTO_TRADER_WORKER_CONFIRM_SIGNALS_FILE,
        owner_id=owner_id,
    )


def _claim_worker_instance(
    *,
    owner_id: str,
    account_context: dict[str, str],
    worker_type: str,
    strategy_id: str,
    execution_mode: str,
    config_path: str,
) -> tuple[WorkerInstanceIdentity | None, dict[str, str], str | None]:
    try:
        identity = WorkerInstanceIdentity.create(
            owner_id=owner_id,
            account_id=account_context.get("account_id"),
            broker_provider=account_context.get("broker_provider"),
            worker_type=worker_type,
            strategy_id=strategy_id,
            execution_mode=execution_mode,
        )
        WORKER_INSTANCE_REGISTRY.claim_start(identity, config_path=config_path)
        return identity, WORKER_INSTANCE_REGISTRY.environment(identity), None
    except WorkerInstanceConflict as exc:
        active = exc.active
        return None, {}, (
            "rejected_multi_account_live_workers_disabled: "
            f"当前实盘账户 {active.get('broker_provider')}/{active.get('account_id')} 正在运行 "
            f"{active.get('worker_type')}，请先停止后再切换账户"
        )
    except ValueError as exc:
        return None, {}, f"rejected_worker_instance_context: {exc}"


def _mark_worker_instance_running(identity: WorkerInstanceIdentity | None, pid: int | None) -> None:
    if identity is None:
        return
    try:
        WORKER_INSTANCE_REGISTRY.mark_state(identity, "running", pid=pid)
    except Exception:
        pass


def _mark_worker_instance_error(identity: WorkerInstanceIdentity | None, error: Any) -> None:
    if identity is None:
        return
    try:
        WORKER_INSTANCE_REGISTRY.mark_state(identity, "error", error=str(error))
    except Exception:
        pass


def _mark_worker_type_stopped(worker_type: str, owner_id: str | None = None) -> None:
    try:
        WORKER_INSTANCE_REGISTRY.mark_worker_type_stopped(worker_type, owner_id=owner_id)
    except Exception:
        pass


def broker_get_quotes(quote_context: Any, symbols: list[str]) -> list[Any]:
    return broker_service.get_quotes(quote_context, symbols)


def _is_us_option_symbol(symbol: str) -> bool:
    s = str(symbol or "").strip().upper()
    if s.endswith(".US"):
        s = s[:-3]
    return bool(re.match(r"^[A-Z0-9]+?\d{6,8}[CP]\d+$", s))


def broker_get_static_info(quote_context: Any, symbols: list[str]) -> list[Any]:
    return broker_service.get_static_info(quote_context, symbols)


def broker_get_account_balance(trade_context: Any) -> list[Any]:
    return broker_service.get_account_balance(trade_context)


def broker_get_stock_positions(trade_context: Any) -> Any:
    return broker_service.get_stock_positions(trade_context)


def broker_get_today_orders(trade_context: Any) -> list[Any]:
    return broker_service.get_today_orders(trade_context)


def broker_get_order_detail(trade_context: Any, order_id: str) -> Any:
    return broker_service.get_order_detail(trade_context, order_id)


def broker_submit_stock_order(
    trade_context: Any,
    *,
    symbol: str,
    order_type: Any,
    side: Any,
    submitted_quantity: int,
    time_in_force: Any,
    submitted_price: Any = None,
    remark: str | None = None,
    client_request_id: str | None = None,
) -> Any:
    return broker_service.submit_order(
        trade_context,
        symbol=symbol,
        order_type=order_type,
        side=side,
        submitted_quantity=int(submitted_quantity),
        time_in_force=time_in_force,
        submitted_price=submitted_price,
        remark=remark,
        client_request_id=client_request_id,
    )


def broker_cancel_order(trade_context: Any, order_id: str) -> None:
    broker_service.cancel_order(trade_context, order_id)


def _gateway_enabled() -> bool:
    base = LONGPORT_GATEWAY_BASE_URL
    if not base:
        return False
    # 防止误配成本机同端口导致递归请求。
    return not (
        base.startswith("http://127.0.0.1:8000")
        or base.startswith("http://localhost:8000")
        or base.startswith("http://127.0.0.1:8010")
        or base.startswith("http://localhost:8010")
    )


def _decode_json_response(raw: bytes | str) -> Any:
    """Decode gateway JSON from both UTF-8 and UTF-8-with-BOM producers."""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8-sig", errors="ignore")
    else:
        text = str(raw or "").lstrip("\ufeff")
    return json.loads(text) if text else {}


def _gateway_get_json(
    path: str,
    params: dict | None = None,
    timeout: float | None = None,
    headers: dict[str, str] | None = None,
) -> dict | None:
    if not _gateway_enabled():
        return None
    q = f"?{urllib.parse.urlencode(params)}" if params else ""
    url = f"{LONGPORT_GATEWAY_BASE_URL}{path}{q}"
    req = urllib.request.Request(url, method="GET")
    for k, v in dict(headers or {}).items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if key and val:
            req.add_header(key, val)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or LONGPORT_GATEWAY_TIMEOUT_SECONDS)) as resp:
            data = _decode_json_response(resp.read())
            return data if isinstance(data, dict) else None
    except urllib.error.HTTPError as exc:
        if path in {"/trade/orders", "/options/orders"} and exc.code == 429:
            from api.services.order_query_service import OrderQueryUnavailable
            try:
                delay = float(exc.headers.get("Retry-After") or 3.0)
            except (TypeError, ValueError):
                delay = 3.0
            raise OrderQueryUnavailable("order_query_rate_limited", delay, throttled=True) from exc
        return None
    except Exception:
        return None


def _gateway_post_json(path: str, payload: dict[str, Any], timeout: float | None = None) -> tuple[bool, dict[str, Any]]:
    if not _gateway_enabled():
        return False, {"error": "gateway_disabled"}
    url = f"{LONGPORT_GATEWAY_BASE_URL}{path}"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or LONGPORT_GATEWAY_TIMEOUT_SECONDS)) as resp:
            data = _decode_json_response(resp.read())
            return True, (data if isinstance(data, dict) else {})
    except urllib.error.HTTPError as e:
        code = int(getattr(e, "code", 500) or 500)
        try:
            data = _decode_json_response(e.read())
            if isinstance(data, dict):
                if code >= 500 or code == 408:
                    data.setdefault("transport_error", True)
                    data.setdefault("submission_outcome", "unknown")
                return False, data
        except Exception:
            pass
        out = {"error": f"http_{code}"}
        if code >= 500 or code == 408:
            out.update({"transport_error": True, "submission_outcome": "unknown"})
        return False, out
    except Exception as e:
        return False, {
            "error": str(e),
            "transport_error": True,
            "submission_outcome": "unknown",
        }


def _clean_optional_header(value: Any) -> str | None:
    if value is None:
        return None
    if value.__class__.__module__ == "fastapi.params" and value.__class__.__name__ == "Header":
        return None
    s = str(value or "").strip()
    if not s or s == "Header(None)":
        return None
    if s.startswith("annotation=") and "default=None" in s:
        return None
    return s


def _identity_forward_headers(*_args: Any, **_kwargs: Any) -> dict[str, str]:
    """Tag same-process calls with the single local owner context."""
    return {"X-MT-Local-Owner": "local"}


def _optional_request_owner_id(*_args: Any, **_kwargs: Any) -> str:
    return "local"


def _local_request_owner_id(*_args: Any, **_kwargs: Any) -> str:
    return "local"


def _win_subprocess_silent_kwargs() -> dict[str, Any]:
    if os.name != "nt":
        return {}
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    return {
        "creationflags": subprocess.CREATE_NO_WINDOW,
        "startupinfo": startupinfo,
    }


def _worker_launch_cmd(worker: str, *args: str) -> list[str]:
    backend_exe = os.path.join(ROOT, "Backend.exe")
    if os.path.isfile(backend_exe):
        return [backend_exe, f"--worker={worker}", *[str(a) for a in args if str(a)]]
    script_map = {
        "auto_trader_supervisor": os.path.join(ROOT, "api", "auto_trader_supervisor.py"),
        "auto_trader_worker": os.path.join(ROOT, "api", "auto_trader_worker.py"),
        "feishu_command_bot": os.path.join(ROOT, "mcp_server", "feishu_command_bot.py"),
        "qqq_live_worker": os.path.join(ROOT, "api", "qqq_0dte_live_worker.py"),
        "qqq_0dte_quote_collector": os.path.join(ROOT, "api", "qqq_0dte_quote_collector_worker.py"),
        "stock_options_swing_worker": os.path.join(ROOT, "api", "stock_options_swing_worker.py"),
    }
    script = script_map.get(worker)
    if not script:
        raise ValueError(f"unknown worker: {worker}")
    return [sys.executable, "-u", script, *[str(a) for a in args if str(a)]]


def _is_main_process_runtime() -> bool:
    try:
        return multiprocessing.current_process().name == "MainProcess"
    except Exception:
        return True


def _get_research_process_executor() -> ProcessPoolExecutor | None:
    global _RESEARCH_PROCESS_EXECUTOR
    if not _RESEARCH_USE_PROCESS_EXECUTOR:
        return None
    # 子进程（例如 ProcessPool worker）禁止再创建 pool，避免递归派生。
    if not _is_main_process_runtime():
        return None
    with _RESEARCH_PROCESS_EXECUTOR_LOCK:
        if _RESEARCH_PROCESS_EXECUTOR is None:
            _RESEARCH_PROCESS_EXECUTOR = ProcessPoolExecutor(max_workers=_RESEARCH_PROCESS_WORKERS)
        return _RESEARCH_PROCESS_EXECUTOR


def _shutdown_research_process_executor() -> None:
    global _RESEARCH_PROCESS_EXECUTOR
    with _RESEARCH_PROCESS_EXECUTOR_LOCK:
        if _RESEARCH_PROCESS_EXECUTOR is not None:
            try:
                _RESEARCH_PROCESS_EXECUTOR.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass
            _RESEARCH_PROCESS_EXECUTOR = None


def _close_context(ctx: Any) -> None:
    if ctx is None:
        return
    close_fn = getattr(ctx, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def refresh_default_account_registry(owner_id: str | None = None, *, only_if_missing: bool = False) -> None:
    global DEFAULT_ACCOUNT_ID, ACTIVE_BROKER_ID
    owner = str(owner_id or "").strip().lower()
    broker_provider = live_settings.active_broker()
    if owner and broker_provider not in {"longbridge", "futu"}:
        return
    if only_if_missing and owner:
        try:
            accounts = ACCOUNT_REGISTRY.list_accounts(owner_id=owner)
            if accounts:
                default_id = ""
                try:
                    default_id = ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner)
                except Exception:
                    default_id = ""
                default_rec = None
                if default_id:
                    try:
                        default_rec = ACCOUNT_REGISTRY.get_account_record(default_id, owner_id=owner)
                    except Exception:
                        default_rec = None
                extras = getattr(getattr(default_rec, "credentials", None), "extras", None)
                source = str((extras or {}).get("source") or "").strip().lower() if isinstance(extras, dict) else ""
                if source != "user_env_mirror":
                    return
        except Exception:
            pass
    extras = None
    if broker_provider == "futu":
        app_key, app_secret, access_token, extras = live_settings.get_futu_credentials()
    else:
        app_key, app_secret, access_token = live_settings.get_longbridge_credentials()
    rec = ACCOUNT_REGISTRY.register_account(
        owner_id=owner or None,
        account_id=str(live_settings.DEFAULT_ACCOUNT_ID or "default").strip() or "default",
        broker_provider=broker_provider,
        credentials=BrokerCredentials(
            app_key=app_key,
            app_secret=app_secret,
            access_token=access_token,
            extras={**(extras or {}), **({"source": "user_env_mirror"} if owner else {})} or None,
        ),
        is_default=True,
        overwrite=True,
    )
    if not owner:
        DEFAULT_ACCOUNT_ID = rec.account_id
        ACTIVE_BROKER_ID = rec.broker_provider


def refresh_active_account_refs() -> None:
    global DEFAULT_ACCOUNT_ID, ACTIVE_BROKER_ID
    rec = ACCOUNT_REGISTRY.get_account_record(ACCOUNT_REGISTRY.get_default_account_id())
    DEFAULT_ACCOUNT_ID = rec.account_id
    ACTIVE_BROKER_ID = rec.broker_provider


def _sync_runtime_state_from_default_account() -> None:
    global quote_ctx, trade_ctx, _longport_last_error, _longport_last_init_at
    refresh_active_account_refs()
    rec = ACCOUNT_REGISTRY.get_account_record(DEFAULT_ACCOUNT_ID)
    _RUNTIME_STATE.quote_ctx = rec.quote_ctx
    _RUNTIME_STATE.trade_ctx = rec.trade_ctx
    _RUNTIME_STATE.broker_last_error = rec.last_error
    _RUNTIME_STATE.broker_last_init_at = rec.last_init_at
    _RUNTIME_STATE.broker_connect_breaker_until_ts = float(rec.connect_breaker_until_ts or 0.0)
    _RUNTIME_STATE.broker_last_reset_ts = float(rec.last_reset_ts or 0.0)
    quote_ctx = rec.quote_ctx
    trade_ctx = rec.trade_ctx
    _longport_last_error = rec.last_error
    _longport_last_init_at = rec.last_init_at


def ensure_contexts(
    account_id: str | None = None,
    owner_id: str | None = None,
    *,
    allow_manual_reconnect: bool = False,
) -> tuple[Any, Any]:
    refresh_active_account_refs()
    normalized_owner = ACCOUNT_REGISTRY._normalize_owner_id(owner_id)  # type: ignore[attr-defined]
    resolved_input = str(account_id or "").strip()
    route_account_id: str | None = None
    if not resolved_input:
        try:
            from api.services.account_routing import resolve_account_routing

            route_account_id = resolve_account_routing(owner_id, root=Path(ROOT)).execution_account_id
        except Exception:
            route_account_id = None
    resolved_id: str | None = resolved_input or route_account_id or (DEFAULT_ACCOUNT_ID if normalized_owner == "__system__" else None)
    allow_non_default = bool(resolved_input or route_account_id)
    with _ctx_lock:
        try:
            context_kwargs = {
                "owner_id": owner_id,
                "allow_non_default": allow_non_default,
            }
            if allow_manual_reconnect:
                context_kwargs["allow_manual_reconnect"] = True
            qctx, tctx, aid = ACCOUNT_REGISTRY.ensure_contexts(resolved_id, **context_kwargs)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if normalized_owner == "__system__" and aid == DEFAULT_ACCOUNT_ID:
            _sync_runtime_state_from_default_account()
        return qctx, tctx


def reset_contexts(account_id: str | None = None, owner_id: str | None = None) -> None:
    with _ctx_lock:
        ACCOUNT_REGISTRY.reset_contexts(account_id, owner_id=owner_id)
        normalized_owner = ACCOUNT_REGISTRY._normalize_owner_id(owner_id)  # type: ignore[attr-defined]
        if normalized_owner == "__system__":
            _sync_runtime_state_from_default_account()


def _collect_longport_runtime_state() -> dict[str, Any]:
    with _ctx_lock:
        _sync_runtime_state_from_default_account()
        accounts = ACCOUNT_REGISTRY.list_accounts()
        return {
            "quote_ready": _RUNTIME_STATE.quote_ctx is not None,
            "trade_ready": _RUNTIME_STATE.trade_ctx is not None,
            "last_error": _RUNTIME_STATE.broker_last_error,
            "last_init_at": _RUNTIME_STATE.broker_last_init_at,
            "connect_breaker_until_ts": float(_RUNTIME_STATE.broker_connect_breaker_until_ts or 0.0),
            "last_reset_ts": float(_RUNTIME_STATE.broker_last_reset_ts or 0.0),
            "broker_provider": ACTIVE_BROKER_ID,
            "default_account_id": DEFAULT_ACCOUNT_ID,
            "accounts": accounts,
        }


atexit.register(reset_contexts)
atexit.register(lambda: _RESEARCH_EXECUTOR.shutdown(wait=False, cancel_futures=True))
atexit.register(lambda: _TRADINGAGENTS_EXECUTOR.shutdown(wait=False, cancel_futures=True))
atexit.register(_shutdown_research_process_executor)
atexit.register(lambda: _STRONG_STOCKS_REFRESH_EXECUTOR.shutdown(wait=False, cancel_futures=True))
atexit.register(shutdown_fosun_push_minute_cache)
atexit.register(close_global_quote_contexts)

app = FastAPI(title="LongPort UI API", version="0.1.0")


def _frontend_cors_origins() -> list[str]:
    try:
        web_port = int(str(os.getenv("LONGPORT_WEB_PORT", "3010") or "3010"))
    except Exception:
        web_port = 3010
    origins: set[str] = {
        f"http://127.0.0.1:{web_port}",
        f"http://localhost:{web_port}",
    }
    raw = str(
        os.getenv(
            "CORS_ALLOW_ORIGINS",
            ",".join(sorted(origins)),
        )
    )
    origins.update(s.strip() for s in raw.split(",") if s.strip())
    return sorted(origins)


def _history_priority_query() -> dict[str, str]:
    """Preserve the caller's history priority when this process proxies a request."""
    try:
        from api.longport_history_gate import current_priority

        priority = int(current_priority())
    except Exception:
        priority = PRIORITY_HIGH
    return {"priority": str(max(0, min(200, priority)))}


CORS_ALLOW_ORIGINS = _frontend_cors_origins()
if not CORS_ALLOW_ORIGINS:
    CORS_ALLOW_ORIGINS = ["http://127.0.0.1:3010", "http://localhost:3010"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ALLOW_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=600,
    # 允许本地端口变更（例如 Next.js 从 3001 启动）时也可通过预检
    allow_origin_regex=r"^https?://(127\.0\.0\.1|localhost)(:\d+)?$",
)


def _translate_validation_error(err: dict[str, Any]) -> str:
    err_type = str(err.get("type", ""))
    msg = str(err.get("msg", "参数校验失败"))
    ctx = err.get("ctx") if isinstance(err.get("ctx"), dict) else {}
    inp = err.get("input")

    if err_type == "missing":
        return "必填参数缺失"
    if err_type == "greater_than_equal":
        ge = ctx.get("ge")
        return f"输入值需大于等于 {ge}" if ge is not None else "输入值过小"
    if err_type == "greater_than":
        gt = ctx.get("gt")
        return f"输入值需大于 {gt}" if gt is not None else "输入值过小"
    if err_type == "less_than_equal":
        le = ctx.get("le")
        return f"输入值需小于等于 {le}" if le is not None else "输入值过大"
    if err_type == "less_than":
        lt = ctx.get("lt")
        return f"输入值需小于 {lt}" if lt is not None else "输入值过大"
    if err_type == "literal_error":
        expected = ctx.get("expected")
        return f"取值不在允许范围内，允许值: {expected}" if expected is not None else "取值不在允许范围内"
    if err_type in {"int_parsing", "float_parsing"}:
        return "输入值格式错误，应为数字"
    if err_type == "string_type":
        return "输入值格式错误，应为字符串"
    if err_type == "bool_type":
        return "输入值格式错误，应为布尔值"
    if err_type == "list_type":
        return "输入值格式错误，应为数组"
    if inp is None and msg:
        return msg
    return msg or "参数校验失败"


@app.exception_handler(RequestValidationError)
async def request_validation_exception_handler(_request: Request, exc: RequestValidationError):
    items: list[dict[str, Any]] = []
    for err in exc.errors():
        loc = list(err.get("loc", []))
        # loc 示例: ["body", "holding_days"]
        field_path = ".".join(str(x) for x in loc[1:]) if len(loc) > 1 else ".".join(str(x) for x in loc)
        items.append(
            {
                "field": field_path or "unknown",
                "message": _translate_validation_error(err),
                "input": err.get("input"),
                "type": err.get("type"),
            }
        )
    return JSONResponse(
        status_code=422,
        content={
            "error": "validation_error",
            "message": "请求参数校验失败，请检查输入后重试。",
            "details": items,
        },
    )


from api.services.order_query_service import OrderQueryUnavailable


@app.exception_handler(OrderQueryUnavailable)
async def order_query_unavailable_handler(_request: Request, exc: OrderQueryUnavailable):
    import math
    return JSONResponse(
        status_code=exc.status_code,
        headers={"Retry-After": str(math.ceil(exc.retry_after))},
        content={"error": exc.reason, "message": "订单状态暂不可确认，请等待后重试。",
                 "retry_after_seconds": round(exc.retry_after, 3), "available": False},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(_request: Request, exc: Exception):
    # 避免未捕获 500 走到默认错误中间件导致前端看见“CORS 缺失”假象
    logging.exception("Unhandled server exception: %s", exc)
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "message": "服务器内部错误，请稍后重试。",
            "detail": str(exc),
        },
    )

_managed_processes: dict[str, subprocess.Popen[Any]] = _RUNTIME_STATE.managed_processes


def _read_json_file(path: str) -> dict[str, Any]:
    try:
        if not os.path.exists(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _read_watchdog_restart_events(limit: int = 20) -> list[dict[str, Any]]:
    lim = max(1, min(500, int(limit)))
    if not os.path.exists(WATCHDOG_LOG_FILE):
        return []
    items: list[dict[str, Any]] = []
    try:
        with open(WATCHDOG_LOG_FILE, "r", encoding="utf-8", errors="ignore") as f:
            for raw in f:
                line = str(raw or "").strip()
                if not line:
                    continue
                row: dict[str, Any] = {}
                try:
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        row = parsed
                except Exception:
                    # 兼容旧版文本日志格式：[ts] message
                    row = {"event": "legacy_log", "message": line}
                event_name = str(row.get("event", ""))
                if event_name not in {"restart_attempt", "restart_success", "restart_failed", "restart_skip"}:
                    continue
                items.append(
                    {
                        "ts": row.get("ts"),
                        "event": event_name,
                        "reason_code": row.get("reason_code", ""),
                        "message": row.get("message", ""),
                        "fail_count": row.get("fail_count"),
                        "pid_before": row.get("pid_before"),
                        "pid_after": row.get("pid_after"),
                        "unknown_pids": row.get("unknown_pids"),
                        "error": row.get("error"),
                    }
                )
    except Exception:
        return []
    return items[-lim:]


def _remove_file_silent(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except Exception:
        pass


def _stop_feishu_bot_managed_or_pidfile() -> str:
    """停止飞书指令机器人：优先终止本 API 拉起的子进程，否则按 pid 文件结束进程。"""
    p = _managed_processes.get("feishu_bot")
    if p is not None and p.poll() is None:
        try:
            p.terminate()
            try:
                p.wait(timeout=5.0)
            except Exception:
                pass
            _managed_processes.pop("feishu_bot", None)
            try:
                _managed_processes.pop("feishu_bot_log", None).close()
            except Exception:
                pass
            return "stopped"
        except Exception as e:
            return f"error: {e}"
    fpid = read_pid_file(FEISHU_PID_FILE)
    if is_pid_alive(fpid):
        if _terminate_pid(fpid):
            return "stopped"
        return "terminate_sent"
    return "not_running"


def _terminate_pid(pid: Optional[int], timeout_seconds: float = 5.0) -> bool:
    if not pid or not is_pid_alive(pid):
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(  # noqa: S603
                ["taskkill", "/PID", str(pid), "/F"],
                check=False,
                capture_output=True,
                text=True,
                **_win_subprocess_silent_kwargs(),
            )
            if proc.returncode != 0:
                return False
            deadline = time.time() + max(0.5, float(timeout_seconds))
            while time.time() < deadline:
                if not is_pid_alive(pid):
                    return True
                time.sleep(0.1)
            return not is_pid_alive(pid)
        except Exception:
            return False
    try:
        os.kill(pid, 15)
        return True
    except Exception:
        return False


def _terminate_process_tree(pid: Optional[int], timeout_seconds: float = 1.0) -> bool:
    if not pid or not is_pid_alive(pid):
        return False
    if os.name == "nt":
        try:
            proc = subprocess.run(  # noqa: S603
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                check=False,
                capture_output=True,
                text=True,
                **_win_subprocess_silent_kwargs(),
            )
            if proc.returncode != 0 and is_pid_alive(pid):
                return False
            deadline = time.time() + max(0.2, float(timeout_seconds))
            while time.time() < deadline:
                if not is_pid_alive(pid):
                    return True
                time.sleep(0.05)
            return not is_pid_alive(pid)
        except Exception:
            return False
    return _terminate_pid(pid, timeout_seconds)


def _list_python_pids_by_script(script_name: str) -> list[int]:
    if os.name != "nt":
        return []
    now = time.monotonic()
    with _script_pid_cache_lock:
        cached = _script_pid_cache.get(script_name)
        if cached and now - cached[0] < _PROCESS_LOOKUP_CACHE_TTL_SECONDS:
            return list(cached[1])
    pids: set[int] = set()
    exe_worker = {
        "auto_trader_supervisor.py": "auto_trader_supervisor",
        "auto_trader_worker.py": "auto_trader_worker",
        "qqq_0dte_live_worker.py": "qqq_live_worker",
        "qqq_0dte_quote_collector_worker.py": "qqq_0dte_quote_collector",
        "stock_options_swing_worker.py": "stock_options_swing_worker",
    }.get(script_name)
    if exe_worker:
        try:
            where = "name='Backend.exe' and CommandLine like '%--worker=" + exe_worker + "%'"
            out = subprocess.check_output(  # noqa: S603
                ["wmic", "process", "where", where, "get", "ProcessId", "/value"],
                text=True,
                encoding="utf-8",
                errors="ignore",
                stderr=subprocess.DEVNULL,
                timeout=2.5,
                **_win_subprocess_silent_kwargs(),
            )
            for line in out.splitlines():
                line = line.strip()
                if not line.startswith("ProcessId="):
                    continue
                raw = line.split("=", 1)[-1].strip()
                if raw.isdigit():
                    pid = int(raw)
                    if pid > 0 and pid != os.getpid():
                        pids.add(pid)
        except Exception:
            pass
    # 兼容 python.exe / python3.exe / pythonw.exe 及带版本后缀的可执行文件名。
    for img in (
        "python.exe",
        "python3.exe",
        "pythonw.exe",
        "python3.14.exe",
        "python3.13.exe",
        "python3.12.exe",
        "python3.11.exe",
    ):
        try:
            where = f"name='{img}' and CommandLine like '%{script_name}%'"
            out = subprocess.check_output(  # noqa: S603
                ["wmic", "process", "where", where, "get", "ProcessId", "/value"],
                text=True,
                encoding="utf-8",
                errors="ignore",
                stderr=subprocess.DEVNULL,
                timeout=2.5,
                **_win_subprocess_silent_kwargs(),
            )
        except Exception:
            continue
        for line in out.splitlines():
            line = line.strip()
            if not line.startswith("ProcessId="):
                continue
            raw = line.split("=", 1)[-1].strip()
            if not raw.isdigit():
                continue
            pid = int(raw)
            if pid > 0 and pid != os.getpid():
                pids.add(pid)
    # WMIC is removed from newer Windows installations.  Use the supported
    # CIM API as a fallback (and supplement partial WMIC results) so startup
    # cleanup and stop operations can still see owner-scoped Workers.
    try:
        ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh.exe") or "powershell.exe"
        ps_cmd = (
            "$rows = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | "
            "Select-Object Name,ProcessId,CommandLine | ConvertTo-Json -Compress); "
            "if ($rows) { $rows }"
        )
        raw = subprocess.check_output(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            text=True,
            encoding="utf-8",
            errors="ignore",
            stderr=subprocess.DEVNULL,
            timeout=8.0,
            **_win_subprocess_silent_kwargs(),
        ).strip()
        parsed = json.loads(raw) if raw else []
        rows = parsed if isinstance(parsed, list) else [parsed]
        marker = str(script_name).lower()
        backend_marker = f"--worker={str(exe_worker).lower()}" if exe_worker else ""
        for row in rows:
            if not isinstance(row, dict):
                continue
            cmd = str(row.get("CommandLine") or "").lower()
            name = str(row.get("Name") or "").lower()
            script_path_match = f"api\\{marker}" in cmd or f"/api/{marker}" in cmd
            backend_match = bool(backend_marker and backend_marker in cmd and "backend.exe" in cmd)
            if not script_path_match and not backend_match:
                continue
            if "python" not in name and "backend.exe" not in name and "python" not in cmd:
                continue
            try:
                pid = int(row.get("ProcessId") or 0)
            except (TypeError, ValueError):
                continue
            if pid > 0 and pid != os.getpid():
                pids.add(pid)
    except Exception:
        pass
    result = sorted(pids)
    with _script_pid_cache_lock:
        _script_pid_cache[script_name] = (now, result)
    return list(result)


def _pid_commandline(pid: Optional[int]) -> str:
    if not pid or os.name != "nt":
        return ""
    pid_int = int(pid)
    now = time.monotonic()
    with _pid_commandline_cache_lock:
        cached = _pid_commandline_cache.get(pid_int)
        if cached and now - cached[0] < _PROCESS_LOOKUP_CACHE_TTL_SECONDS:
            return cached[1]
    result = ""
    try:
        out = subprocess.check_output(  # noqa: S603
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                f"$p = Get-CimInstance Win32_Process -Filter \"ProcessId={pid_int}\" -ErrorAction SilentlyContinue; "
                "if ($null -ne $p) { $p.CommandLine } else { '' }",
            ],
            text=True,
            encoding="utf-8",
            errors="ignore",
            stderr=subprocess.DEVNULL,
            timeout=4.0,
            **_win_subprocess_silent_kwargs(),
        )
        out = (out or "").strip()
        if out:
            result = out.lower()
    except Exception:
        pass
    if result:
        with _pid_commandline_cache_lock:
            _pid_commandline_cache[pid_int] = (now, result)
        return result
    try:
        out = subprocess.check_output(  # noqa: S603
            ["wmic", "process", "where", f"processid={pid_int}", "get", "CommandLine", "/value"],
            text=True,
            encoding="utf-8",
            errors="ignore",
            stderr=subprocess.DEVNULL,
            timeout=2.5,
            **_win_subprocess_silent_kwargs(),
        )
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("CommandLine="):
                result = line.split("=", 1)[-1].strip().lower()
                break
    except Exception:
        result = ""
    with _pid_commandline_cache_lock:
        _pid_commandline_cache[pid_int] = (now, result)
    return result


def _is_auto_trader_script_pid(pid: Optional[int]) -> bool:
    cmd = _pid_commandline(pid)
    if not cmd:
        return False
    return (
        ("auto_trader_worker.py" in cmd)
        or ("auto_trader_supervisor.py" in cmd)
        or ("--worker=auto_trader_worker" in cmd)
        or ("--worker=auto_trader_supervisor" in cmd)
    )


def _is_auto_trader_worker_script_pid(pid: Optional[int]) -> bool:
    cmd = _pid_commandline(pid)
    return bool(cmd and ("auto_trader_worker.py" in cmd or "--worker=auto_trader_worker" in cmd))


def _is_stock_options_swing_worker_script_pid(pid: Optional[int]) -> bool:
    cmd = _pid_commandline(pid)
    return bool(cmd and ("stock_options_swing_worker.py" in cmd or "--worker=stock_options_swing_worker" in cmd))


def _qqq_0dte_quote_collector_owner_id(owner_id: str | None) -> str:
    raw = str(owner_id or "").strip().lower()
    return "".join(ch for ch in raw if ch.isalnum() or ch in {"_", "-"})[:80]


def _qqq_0dte_quote_collector_paths(owner_id: str | None = None) -> dict[str, str]:
    """Resolve collector artifacts without allowing owner launches to share legacy state."""
    owner = _qqq_0dte_quote_collector_owner_id(owner_id)
    if owner:
        base = os.path.join(ROOT, "data", "owners", owner, "qqq_0dte_quote_collector")
        state_dir = os.path.join(base, "runtime")
        return {
            "owner_id": owner,
            "config": os.path.join(base, "collector_config.json"),
            "state_dir": state_dir,
            "pid": os.path.join(state_dir, ".qqq_0dte_quote_collector.pid"),
            "stop": os.path.join(state_dir, ".qqq_0dte_quote_collector.stop"),
            "runtime": os.path.join(state_dir, ".qqq_0dte_quote_collector.runtime.json"),
        }
    return {
        "owner_id": "",
        "config": os.path.join(ROOT, "data", "qqq_0dte_quote_collector", "collector_config.json"),
        "state_dir": ROOT,
        "pid": QQQ_0DTE_QUOTE_COLLECTOR_PID_FILE,
        "stop": QQQ_0DTE_QUOTE_COLLECTOR_STOP_FILE,
        "runtime": QQQ_0DTE_QUOTE_COLLECTOR_RUNTIME_FILE,
    }


def _qqq_0dte_quote_collector_managed_key(owner_id: str | None = None) -> str:
    owner = _qqq_0dte_quote_collector_owner_id(owner_id)
    return f"qqq_0dte_quote_collector:{owner}" if owner else "qqq_0dte_quote_collector"


def _qqq_collector_command_has_arg(cmd: str, flag: str, value: str) -> bool:
    command = str(cmd or "").replace("/", "\\").lower()
    expected = str(value or "").replace("/", "\\").lower()
    if not expected:
        return False
    pattern = rf"(?:^|\s){re.escape(flag.lower())}(?:=|\s+)[\"']?{re.escape(expected)}[\"']?(?=\s|$)"
    return bool(re.search(pattern, command))


def _qqq_0dte_quote_collector_script_matches_scope(
    pid: Optional[int],
    *,
    owner_id: str | None = None,
    config_path: str | None = None,
    state_dir: str | None = None,
) -> bool:
    cmd = _pid_commandline(pid)
    if not cmd or not ("qqq_0dte_quote_collector_worker.py" in cmd or "--worker=qqq_0dte_quote_collector" in cmd):
        return False
    owner = _qqq_0dte_quote_collector_owner_id(owner_id)
    if owner:
        return (
            _qqq_collector_command_has_arg(cmd, "--owner-id", owner)
            and _qqq_collector_command_has_arg(cmd, "--config", config_path or "")
            and _qqq_collector_command_has_arg(cmd, "--state-dir", state_dir or "")
        )
    # A legacy API worker has no owner/state command-line markers.  Do not let
    # API boot cleanup or legacy stop claim an owner-scoped watchdog process.
    return "--owner-id" not in cmd and "--state-dir" not in cmd


def _is_qqq_0dte_quote_collector_script_pid(
    pid: Optional[int],
    *,
    owner_id: str | None = None,
    config_path: str | None = None,
    state_dir: str | None = None,
) -> bool:
    return _qqq_0dte_quote_collector_script_matches_scope(
        pid, owner_id=owner_id, config_path=config_path, state_dir=state_dir
    )


def _qqq_live_worker_cmd_instance(cmd: str) -> Optional[str]:
    """解析 qqq_0dte_live_worker 命令行中的 --instance；未传参时视为 0dte（与脚本默认一致）。"""
    if "qqq_0dte_live_worker.py" not in cmd and "--worker=qqq_live_worker" not in cmd:
        return None
    lower = cmd.lower()
    m = re.search(r"--instance(?:=|\s+)([a-z0-9_-]+)", lower)
    if m:
        return m.group(1)
    return "0dte"


def _is_qqq_live_worker_pid_for_instance(pid: Optional[int], instance: str) -> bool:
    cmd = _pid_commandline(pid)
    if not cmd:
        return False
    inst = _qqq_live_worker_cmd_instance(cmd)
    return inst == instance


def _is_qqq_0dte_live_worker_script_pid(pid: Optional[int]) -> bool:
    return _is_qqq_live_worker_pid_for_instance(pid, "0dte")


def _list_qqq_live_worker_pids_for_instance(instance: str) -> list[int]:
    out: list[int] = []
    for pid in _list_python_pids_by_script("qqq_0dte_live_worker.py"):
        if _is_qqq_live_worker_pid_for_instance(pid, instance):
            out.append(int(pid))
    return sorted(out)


def _cleanup_orphan_auto_trader_processes(timeout_seconds: float = 1.0) -> int:
    total = 0
    seen: set[int] = set()
    for name in ("auto_trader_supervisor.py", "auto_trader_worker.py"):
        for pid in _list_python_pids_by_script(name):
            if pid in seen:
                continue
            seen.add(pid)
            if _is_auto_trader_script_pid(pid) and _terminate_process_tree(pid, timeout_seconds):
                total += 1
    return total


def _cleanup_orphan_qqq_live_worker_processes(instance: str) -> int:
    total = 0
    for pid in _list_qqq_live_worker_pids_for_instance(instance):
        if _terminate_pid(pid):
            total += 1
    return total


def _cleanup_orphan_qqq_0dte_live_worker_processes() -> int:
    return _cleanup_orphan_qqq_live_worker_processes("0dte")


def _cleanup_orphan_stock_options_swing_worker_processes() -> int:
    total = 0
    for pid in _list_python_pids_by_script("stock_options_swing_worker.py"):
        if _terminate_pid(pid):
            total += 1
    return total


def _cleanup_orphan_qqq_0dte_quote_collector_processes(owner_id: str | None = None) -> int:
    paths = _qqq_0dte_quote_collector_paths(owner_id)
    total = 0
    for pid in _list_python_pids_by_script("qqq_0dte_quote_collector_worker.py"):
        if _qqq_0dte_quote_collector_script_matches_scope(
            pid,
            owner_id=paths["owner_id"],
            config_path=paths["config"],
            state_dir=paths["state_dir"],
        ) and _terminate_pid(pid):
            total += 1
    return total


def _cleanup_stale_workers_on_api_boot() -> None:
    if str(os.getenv("LONGPORT_API_BOOT_STOP_STALE_WORKERS", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return
    cleaned = 0
    cleaned += _cleanup_orphan_auto_trader_processes(timeout_seconds=1.5)
    cleaned += _cleanup_orphan_qqq_live_worker_processes("0dte")
    cleaned += _cleanup_orphan_qqq_live_worker_processes("1dte")
    cleaned += _cleanup_orphan_stock_options_swing_worker_processes()
    cleaned += _cleanup_orphan_qqq_0dte_quote_collector_processes()
    if cleaned:
        logging.getLogger(__name__).warning("cleaned stale auto-trading worker processes on API boot: %s", cleaned)


def _write_pid_file(path: str, pid: int) -> None:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(int(pid)))
    except Exception:
        pass


def _current_qqq_live_worker_pid(instance: str, pid_file: str) -> Optional[int]:
    managed_key = f"qqq_{instance}_live_worker"
    proc = _managed_processes.get(managed_key)
    if proc is not None and proc.poll() is None:
        pid = int(proc.pid)
        _write_pid_file(pid_file, pid)
        return pid
    pid = read_pid_file(pid_file)
    if is_pid_alive(pid) and _is_qqq_live_worker_pid_for_instance(pid, instance):
        return pid
    running = _list_qqq_live_worker_pids_for_instance(instance)
    if running:
        chosen = int(running[0])
        _write_pid_file(pid_file, chosen)
        return chosen
    return None


def _current_qqq_0dte_live_worker_pid() -> Optional[int]:
    return _current_qqq_live_worker_pid(
        "0dte", _worker_instance_artifact("qqq_0dte", "pid", QQQ_0DTE_LIVE_WORKER_PID_FILE)
    )


def _current_qqq_1dte_live_worker_pid() -> Optional[int]:
    return _current_qqq_live_worker_pid(
        "1dte", _worker_instance_artifact("qqq_1dte", "pid", QQQ_1DTE_LIVE_WORKER_PID_FILE)
    )


def _current_stock_options_swing_worker_pid() -> Optional[int]:
    pid_file = _worker_instance_artifact("stock_options_swing", "pid", STOCK_OPTIONS_SWING_WORKER_PID_FILE)
    pid = read_pid_file(pid_file)
    if is_pid_alive(pid) and _is_stock_options_swing_worker_script_pid(pid):
        return pid
    running = _list_python_pids_by_script("stock_options_swing_worker.py")
    if running:
        chosen = int(sorted(running)[0])
        _write_pid_file(pid_file, chosen)
        return chosen
    return None


def _current_qqq_0dte_quote_collector_pid(owner_id: str | None = None) -> Optional[int]:
    paths = _qqq_0dte_quote_collector_paths(owner_id)
    pid = read_pid_file(paths["pid"])
    if is_pid_alive(pid) and _qqq_0dte_quote_collector_script_matches_scope(
        pid,
        owner_id=paths["owner_id"],
        config_path=paths["config"],
        state_dir=paths["state_dir"],
    ):
        return pid
    running = [
        p
        for p in _list_python_pids_by_script("qqq_0dte_quote_collector_worker.py")
        if _qqq_0dte_quote_collector_script_matches_scope(
            p,
            owner_id=paths["owner_id"],
            config_path=paths["config"],
            state_dir=paths["state_dir"],
        )
    ]
    if running:
        chosen = int(sorted(running)[0])
        _write_pid_file(paths["pid"], chosen)
        return chosen
    return None


def _is_auto_trader_supervisor_running() -> bool:
    p = _managed_processes.get("auto_trader_supervisor")
    pid_file = _worker_instance_artifact("auto_trader", "supervisor_pid", AUTO_TRADER_SUPERVISOR_PID_FILE)
    running, _, _ = managed_subprocess_status(p, pid_file)
    return running


def _is_auto_trader_worker_running() -> bool:
    pid_file = _worker_instance_artifact("auto_trader", "pid", AUTO_TRADER_PID_FILE)
    pid = read_pid_file(pid_file)
    return bool(is_pid_alive(pid) and _is_auto_trader_worker_script_pid(pid))


def _auto_trader_runtime_age_seconds(worker: dict[str, Any]) -> float | None:
    raw = worker.get("updated_at") or worker.get("started_at")
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except Exception:
        return None
    now = datetime.now(stamp.tzinfo) if stamp.tzinfo is not None else datetime.now()
    return max(0.0, (now - stamp).total_seconds())


def _auto_trader_runtime_status() -> dict[str, Any]:
    supervisor_status_file = _worker_instance_artifact(
        "auto_trader", "supervisor_runtime", AUTO_TRADER_SUPERVISOR_STATUS_FILE
    )
    worker_runtime_file = _worker_instance_artifact("auto_trader", "runtime", AUTO_TRADER_WORKER_RUNTIME_FILE)
    worker_pid_file = _worker_instance_artifact("auto_trader", "pid", AUTO_TRADER_PID_FILE)
    supervisor = _read_json_file(supervisor_status_file)
    worker = _read_json_file(worker_runtime_file)
    worker_pid = None
    raw_pid = worker.get("pid")
    if str(raw_pid).isdigit():
        worker_pid = int(raw_pid)
    if not worker_pid:
        worker_pid = read_pid_file(worker_pid_file)
    pid_alive = is_pid_alive(worker_pid)
    pid_is_worker = bool(pid_alive and _is_auto_trader_worker_script_pid(worker_pid))
    runtime_age_seconds = _auto_trader_runtime_age_seconds(worker)
    max_age_seconds = max(30.0, float(os.getenv("AUTO_TRADER_RUNTIME_MAX_AGE_SECONDS", "180")))
    heartbeat_fresh = runtime_age_seconds is not None and runtime_age_seconds <= max_age_seconds
    worker_alive = bool(pid_is_worker and heartbeat_fresh)
    supervisor_alive = _is_auto_trader_supervisor_running()
    worker_out = dict(worker)
    worker_status = dict(worker.get("status")) if isinstance(worker.get("status"), dict) else {}
    scheduler = dict(worker.get("scheduler")) if isinstance(worker.get("scheduler"), dict) else {}
    reported_running = bool(worker.get("worker_running") or worker_status.get("running"))
    if not worker_alive:
        stale_pid = worker_pid
        worker_out["last_worker_pid"] = stale_pid
        worker_out["pid"] = None
        worker_out["worker_running"] = False
        worker_status["running"] = False
        scheduler["scan_in_progress"] = False
    worker_out["status"] = worker_status
    worker_out["scheduler"] = scheduler
    worker_out["runtime_stale"] = bool(worker and not worker_alive)
    worker_out["worker_reported_running"] = reported_running
    worker_out["process_alive"] = bool(pid_alive)
    worker_out["pid_matches_worker"] = bool(pid_is_worker)
    worker_out["heartbeat_fresh"] = bool(heartbeat_fresh)
    worker_out["runtime_age_seconds"] = round(runtime_age_seconds, 3) if runtime_age_seconds is not None else None
    return {
        "supervisor": supervisor,
        "worker": worker_out,
        "worker_status": worker_status,
        "worker_pid": worker_pid if worker_alive else None,
        "last_worker_pid": worker_pid,
        "worker_running": worker_alive,
        "worker_process_alive": bool(pid_alive),
        "worker_pid_matches": bool(pid_is_worker),
        "worker_heartbeat_fresh": bool(heartbeat_fresh),
        "worker_runtime_stale": bool(worker and not worker_alive),
        "worker_runtime_age_seconds": round(runtime_age_seconds, 3) if runtime_age_seconds is not None else None,
        "supervisor_running": supervisor_alive,
        "last_scan_summary": worker.get("last_scan_summary"),
        "scheduler": scheduler,
    }


def _auto_trader_worker_runtime_for_owner(owner_id: str | None) -> dict[str, Any]:
    """Read the newest auto-trader runtime snapshot for one owner only.

    A supervisor restart can temporarily leave its registry manifest marked
    stale even while the worker continues to write runtime.json.  The strong
    stock read model must still be able to recover its account-scoped rows.
    """
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return {}
    candidates: list[dict[str, Any]] = []
    try:
        instances = WORKER_INSTANCE_REGISTRY.list_instances(owner_id=owner, active_only=False)
    except Exception:
        instances = []
    for instance in instances:
        if str(instance.get("worker_type") or "") != "auto_trader":
            continue
        paths = instance.get("paths") if isinstance(instance.get("paths"), dict) else {}
        runtime_path = str(paths.get("runtime") or "").strip()
        if not runtime_path:
            continue
        payload = _read_json_file(runtime_path)
        if isinstance(payload.get("last_scan_summary"), dict):
            # A persisted runtime snapshot is only historical data.  Do not
            # advertise the Worker as running (or allow confirm requests) when
            # its recorded process has exited and the heartbeat is stale.
            payload = dict(payload)
            pid = None
            try:
                raw_pid = payload.get("pid")
                pid = int(raw_pid) if str(raw_pid).isdigit() else None
            except Exception:
                pid = None
            if not pid:
                pid = read_pid_file(str(paths.get("pid") or ""))
            pid_alive = bool(pid and is_pid_alive(pid))
            pid_is_worker = bool(pid_alive and _is_auto_trader_worker_script_pid(pid))
            runtime_age = _auto_trader_runtime_age_seconds(payload)
            max_age = max(30.0, float(os.getenv("AUTO_TRADER_RUNTIME_MAX_AGE_SECONDS", "180")))
            heartbeat_fresh = runtime_age is not None and runtime_age <= max_age
            payload["worker_pid"] = pid if pid_is_worker else None
            payload["worker_running"] = bool(payload.get("worker_running") and pid_is_worker and heartbeat_fresh)
            payload["worker_process_alive"] = pid_alive
            payload["worker_pid_matches"] = pid_is_worker
            payload["worker_heartbeat_fresh"] = heartbeat_fresh
            payload["worker_runtime_stale"] = not payload["worker_running"]
            payload["worker_runtime_age_seconds"] = round(runtime_age, 3) if runtime_age is not None else None
            candidates.append(payload)
    if not candidates:
        return {}
    candidates.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return candidates[0]


def _resolve_worker_account_context(owner_id: str | None, account_id: str | None = None) -> dict[str, str]:
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return {}
    aid = str(account_id or "").strip() or None
    if not aid:
        try:
            from api.services.account_routing import resolve_account_routing

            aid = resolve_account_routing(owner, root=Path(ROOT)).execution_account_id
        except Exception:
            aid = None
    try:
        rec = ACCOUNT_REGISTRY.get_account_record(account_id=aid, owner_id=owner)
    except Exception:
        return {}
    out: dict[str, str] = {}
    rec_account = str(getattr(rec, "account_id", "") or "").strip()
    rec_broker = str(getattr(rec, "broker_provider", "") or "").strip().lower()
    if rec_account:
        out["account_id"] = rec_account
    if rec_broker:
        out["broker_provider"] = rec_broker
    return out


def _start_auto_trader_worker(owner_id: str | None = None) -> str:
    with _AUTO_TRADER_PROCESS_OP_LOCK:
        _cleanup_orphan_auto_trader_processes()
        running_supervisors = _list_python_pids_by_script("auto_trader_supervisor.py")
        if running_supervisors:
            # 若已存在 supervisor，则视为已运行，避免并发 start 造成双 supervisor。
            return "already_running"
        p = _managed_processes.get("auto_trader_supervisor")
        if p and p.poll() is None:
            return "already_running"
        supervisor_pid_file = _worker_instance_artifact(
            "auto_trader", "supervisor_pid", AUTO_TRADER_SUPERVISOR_PID_FILE
        )
        supervisor_stop_file = _worker_instance_artifact(
            "auto_trader", "supervisor_stop", AUTO_TRADER_SUPERVISOR_STOP_FILE
        )
        pid = read_pid_file(supervisor_pid_file)
        if is_pid_alive(pid):
            if _is_auto_trader_script_pid(pid):
                return "already_running"
            # PID 复用保护：pid 文件可能陈旧，命中了其它进程（包括 backend）时不能误判为 supervisor 仍在运行。
            _remove_file_silent(supervisor_pid_file)
        _remove_file_silent(supervisor_stop_file)
        env = os.environ.copy()
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["MULTITRADING_ROOT"] = ROOT
        owner = str(owner_id or os.getenv("AUTO_TRADER_OWNER_ID") or os.getenv("X_MT_LOCAL_OWNER") or "").strip().lower()
        if not owner:
            return "rejected_missing_owner"
        if owner:
            env["AUTO_TRADER_CONFIG_PATH"] = _auto_trader_config_path_for_owner(owner)
            env["AUTO_TRADER_OWNER_ID"] = owner
            env["X_MT_LOCAL_OWNER"] = owner
            account_ctx = _resolve_worker_account_context(owner)
            if not account_ctx.get("account_id") or not account_ctx.get("broker_provider"):
                return "rejected_missing_account_context"
            env["AUTO_TRADER_ACCOUNT_ID"] = account_ctx["account_id"]
            env["AUTO_TRADER_BROKER_PROVIDER"] = account_ctx["broker_provider"]
        cfg_raw = _read_json_file(env["AUTO_TRADER_CONFIG_PATH"])
        execution_mode = (
            "live"
            if bool(cfg_raw.get("auto_execute")) and not bool(cfg_raw.get("dry_run_mode", False))
            else "paper"
        )
        identity, instance_env, claim_error = _claim_worker_instance(
            owner_id=owner,
            account_context=account_ctx,
            worker_type="auto_trader",
            strategy_id="stock_auto",
            execution_mode=execution_mode,
            config_path=env["AUTO_TRADER_CONFIG_PATH"],
        )
        if claim_error:
            return claim_error
        env.update(instance_env)
        try:
            legacy = summarize_legacy_unscoped_signals()
            if int(legacy.get("count") or 0) > 0:
                _mark_worker_instance_error(identity, "rejected_legacy_unscoped_signals")
                return "rejected_legacy_unscoped_signals"
        except Exception:
            _mark_worker_instance_error(identity, "rejected_signal_scope_check_failed")
            return "rejected_signal_scope_check_failed"
        try:
            _managed_processes["auto_trader_supervisor"] = subprocess.Popen(  # noqa: S603
                _worker_launch_cmd("auto_trader_supervisor"),
                cwd=ROOT,
                env=env,
                **_win_subprocess_silent_kwargs(),
            )
        except Exception as exc:
            _mark_worker_instance_error(identity, exc)
            raise
        _mark_worker_instance_running(identity, _managed_processes["auto_trader_supervisor"].pid)
        return "started"


def _stop_auto_trader_worker(timeout_seconds: float = 5.0) -> str:
    with _AUTO_TRADER_PROCESS_OP_LOCK:
        supervisor_pid_file = _worker_instance_artifact(
            "auto_trader", "supervisor_pid", AUTO_TRADER_SUPERVISOR_PID_FILE
        )
        supervisor_stop_file = _worker_instance_artifact(
            "auto_trader", "supervisor_stop", AUTO_TRADER_SUPERVISOR_STOP_FILE
        )
        supervisor_status_file = _worker_instance_artifact(
            "auto_trader", "supervisor_runtime", AUTO_TRADER_SUPERVISOR_STATUS_FILE
        )
        worker_pid_file = _worker_instance_artifact("auto_trader", "pid", AUTO_TRADER_PID_FILE)
        worker_runtime_file = _worker_instance_artifact("auto_trader", "runtime", AUTO_TRADER_WORKER_RUNTIME_FILE)
        stopped_any = False
        stop_wait_seconds = max(0.5, min(float(timeout_seconds or 5.0), 1.5))
        _remove_file_silent(supervisor_stop_file)
        try:
            os.makedirs(os.path.dirname(supervisor_stop_file), exist_ok=True)
            with open(supervisor_stop_file, "w", encoding="utf-8") as f:
                f.write(datetime.now().isoformat())
        except Exception:
            pass

        p = _managed_processes.get("auto_trader_supervisor")
        if p is not None:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=stop_wait_seconds)
                    stopped_any = True
                except Exception:
                    if _is_auto_trader_script_pid(p.pid):
                        stopped_any = _terminate_process_tree(p.pid, stop_wait_seconds) or stopped_any
                    pass
            # 与飞书 Bot 一致：停止后丢弃句柄，避免误判；API 热重载后本就没有句柄，靠 pid 文件收尾
            _managed_processes.pop("auto_trader_supervisor", None)
        supervisor_status = _read_json_file(supervisor_status_file)
        worker_runtime = _read_json_file(worker_runtime_file)
        candidate_pids = {
            read_pid_file(supervisor_pid_file),
            read_pid_file(worker_pid_file),
            int(supervisor_status.get("worker_pid")) if str(supervisor_status.get("worker_pid", "")).isdigit() else None,
            int(worker_runtime.get("pid")) if str(worker_runtime.get("pid", "")).isdigit() else None,
        }
        for pid in candidate_pids:
            # 仅允许终止 auto_trader 相关脚本进程，避免 PID 复用导致误杀 backend/其它服务。
            if _is_auto_trader_script_pid(pid):
                stopped_any = _terminate_process_tree(pid, stop_wait_seconds) or stopped_any
        if _cleanup_orphan_auto_trader_processes(stop_wait_seconds) > 0:
            stopped_any = True
        # 再做一次兜底清理，覆盖 supervisor 刚退出后短暂拉起子进程的竞态窗口。
        if _cleanup_orphan_auto_trader_processes(stop_wait_seconds) > 0:
            stopped_any = True
        if not _list_python_pids_by_script("auto_trader_worker.py"):
            _remove_file_silent(worker_runtime_file)
            _remove_file_silent(worker_pid_file)
        if not _list_python_pids_by_script("auto_trader_supervisor.py"):
            _remove_file_silent(supervisor_status_file)
            _remove_file_silent(supervisor_pid_file)

        _mark_worker_type_stopped("auto_trader")

        if stopped_any:
            return "stopped"
        return "not_running"


def _sync_auto_trader_worker_with_config(cfg: dict[str, Any], owner_id: str | None = None) -> dict[str, str]:
    """
    使独立 Worker/Supervisor 与 auto_trader_config.enabled 一致。
    只允许显式启动/停止服务入口调用；保存配置、导入模板和研究参数应用不得隐式调用。
    """
    out: dict[str, str] = {}
    trader = _auto_trader_service_for_owner(owner_id)
    if bool(cfg.get("enabled")):
        trader.stop_scheduler()
        if _is_auto_trader_supervisor_running():
            out["worker_supervisor"] = "already_running"
        else:
            out["worker_supervisor"] = str(_start_auto_trader_worker(owner_id=owner_id))
    else:
        trader.stop_scheduler()
        out["worker_supervisor"] = str(_stop_auto_trader_worker())
    return out


def _wait_auto_trader_processes_stopped(timeout_seconds: float = 8.0) -> bool:
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while time.monotonic() < deadline:
        supervisor_alive = _is_auto_trader_supervisor_running()
        worker_pid = read_pid_file(_worker_instance_artifact("auto_trader", "pid", AUTO_TRADER_PID_FILE))
        worker_alive = is_pid_alive(worker_pid)
        orphan_supervisors = _list_python_pids_by_script("auto_trader_supervisor.py")
        orphan_workers = _list_python_pids_by_script("auto_trader_worker.py")
        if (not supervisor_alive) and (not worker_alive) and (not orphan_supervisors) and (not orphan_workers):
            return True
        time.sleep(0.25)
    return False


def _tail_jsonl(path: str | None, limit: int = 8) -> list[dict[str, Any]]:
    if not path or not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()[-max(1, min(int(limit or 8), 100)) :]
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for line in lines:
        try:
            row = json.loads(line.strip())
        except Exception:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _row_matches_account_context(row: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(row, dict):
        return False
    ctx = context if isinstance(context, dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(row.get(key) or "").strip().lower()
        if current and (not got or got != current):
            return False
    return True


def _runtime_matches_account_context(runtime: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(runtime, dict):
        return True
    ctx = context if isinstance(context, dict) else {}
    inner = runtime.get("runtime") if isinstance(runtime.get("runtime"), dict) else {}
    # Stock auto-trader status wraps the worker snapshot under "worker".
    # Check that shape too so scan/sync actions use the same account guard as the status API.
    worker = runtime.get("worker") if isinstance(runtime.get("worker"), dict) else {}
    worker_status = runtime.get("worker_status") if isinstance(runtime.get("worker_status"), dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(
            runtime.get(key)
            or inner.get(key)
            or worker.get(key)
            or worker_status.get(key)
            or ""
        ).strip().lower()
        if current and (not got or got != current):
            return False
    return True


def _qqq_live_order_lifecycle_summary(path: str | None, account_context: dict[str, str] | None = None) -> dict[str, Any] | None:
    events = [row for row in _tail_jsonl(path, 100) if _row_matches_account_context(row, account_context)][-8:]
    if not events:
        return None
    by_state: dict[str, int] = {}
    orders_by_latest_state: dict[str, str] = {}
    for row in events:
        state = str(row.get("state") or "").strip() or "unknown"
        by_state[state] = by_state.get(state, 0) + 1
        order_ids = row.get("order_ids")
        if isinstance(order_ids, list):
            for oid in order_ids:
                order_id = str(oid or "").strip()
                if order_id:
                    orders_by_latest_state[order_id] = state
    latest = events[-1]
    latest_state = str(latest.get("state") or "").strip()
    attention_states = {"manual_review", "uncertain", "rejected", "active", "cancel_requested", "submitted"}
    pending_states = {"manual_review", "uncertain", "active", "cancel_requested", "submitted"}
    severity = (
        "bad"
        if latest_state in {"manual_review", "rejected"}
        else "warn"
        if latest_state in {"uncertain", "active", "cancel_requested", "submitted"}
        else "good"
        if latest_state in {"filled", "cancelled"}
        else "muted"
    )
    reason = str(latest.get("reason") or "").strip()
    return {
        "path": path,
        "recent_count": len(events),
        "latest": latest,
        "latest_state": latest_state or None,
        "latest_event": str(latest.get("event") or "").strip() or None,
        "latest_at": str(latest.get("at") or "").strip() or None,
        "recent": events,
        "by_state": by_state,
        "orders_by_latest_state": orders_by_latest_state,
        "pending_order_ids": [oid for oid, state in orders_by_latest_state.items() if state in pending_states],
        "needs_attention": bool(latest_state in attention_states),
        "severity": severity,
        "attention_reasons": [reason] if reason else [],
    }


def _manual_review_lock_matches_context(lock: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(lock, dict):
        return False
    ctx = context if isinstance(context, dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        locked = str(lock.get(key) or "").strip().lower()
        if current and not locked:
            return False
        if current and locked and current != locked:
            return False
    return True


def _overlay_fosun_push_runtime_display(runtime: dict[str, Any], account_context: dict[str, str] | None) -> dict[str, Any]:
    provider = str((runtime or {}).get("broker_provider") or (account_context or {}).get("broker_provider") or "").strip().lower()
    symbol = str((runtime or {}).get("symbol") or "QQQ.US").strip().upper()
    if provider not in {"fosun", "fosunwealth"} or symbol != "QQQ.US":
        return runtime
    try:
        bars = get_fosun_push_minute_cache().get_bars(symbol, days=1)
    except Exception:
        return runtime
    if not bars:
        return runtime
    latest = bars[-1]
    close = _positive_float(getattr(latest, "close", None))
    if close is None:
        return runtime
    dt = coerce_bar_datetime(latest.date)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    latest_utc = dt.astimezone(timezone.utc)
    try:
        current_raw = runtime.get("last_bar")
        current_dt = coerce_bar_datetime(current_raw)
        if current_dt.tzinfo is None:
            current_dt = current_dt.replace(tzinfo=timezone.utc)
        if latest_utc < current_dt.astimezone(timezone.utc):
            return runtime
    except Exception:
        pass
    latest_iso = latest_utc.isoformat()
    quote = runtime.get("realtime_quote") if isinstance(runtime.get("realtime_quote"), dict) else {}
    quote_out = dict(quote)
    old_last = _positive_float(quote_out.get("last"))
    if old_last is not None and abs(old_last - close) > 1e-9:
        quote_out["quote_last_before_kline_overlay"] = old_last
    quote_out.update(
        {
            "available": True,
            "last": close,
            "timestamp": latest_iso,
            "quote_kline_overlay": True,
            "quote_kline_overlay_source": str(runtime.get("bars_source") or "fosun_push_minute_cache"),
            "quote_kline_overlay_bar_utc": latest_iso,
        }
    )
    basis = _positive_float(quote_out.get("change_basis_price") or quote_out.get("prev_close"))
    if basis is not None:
        quote_out["change_pct"] = round((close - basis) / max(basis, 1e-12) * 100.0, 4)

    out = dict(runtime)
    out["bars_today"] = len(bars)
    out["last_bar"] = latest_iso
    out["last_bar_naive_wall"] = latest_utc.replace(tzinfo=None).isoformat()
    out["realtime_quote"] = quote_out
    out["display_fosun_push_overlay"] = True
    return out


def _auto_trader_boot_resume_owners() -> list[str]:
    """Return one safe owner to resume after an API/client restart.

    The Worker is process-global, so a restart must never guess between more
    than one enabled account.  An explicitly configured local owner wins;
    otherwise only a single enabled owner configuration may resume.
    """
    reserved = {"", "admin", "root", "system", "__system__", "null", "undefined", "persist_user"}
    preferred = _effective_market_owner_id()
    base = Path(ROOT) / "data" / "auto_trader"
    candidates: list[str] = []
    try:
        for path in base.glob("*/auto_trader_config.json"):
            owner = str(path.parent.name or "").strip().lower()
            if owner in reserved:
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                if isinstance(cfg, dict) and bool(cfg.get("enabled")):
                    candidates.append(owner)
            except Exception:
                continue
    except Exception:
        return []
    candidates = sorted(set(candidates))
    if preferred and preferred in candidates:
        return [preferred]
    return candidates if len(candidates) == 1 else []


def _qqq_live_runtime_status(
    instance: str,
    runtime_file: str,
    pid_file: str,
    manual_review_lock_file: str | None = None,
    order_lifecycle_file: str | None = None,
    account_context: dict[str, str] | None = None,
) -> dict[str, Any]:
    snap = _read_json_file(runtime_file)
    runtime = snap if isinstance(snap, dict) else {}
    if not _runtime_matches_account_context(runtime, account_context):
        runtime = {
            "status": "context_mismatch",
            "context_mismatch": True,
            "updated_at": runtime.get("updated_at"),
        }
    else:
        runtime = _overlay_fosun_push_runtime_display(runtime, account_context)
        lifecycle = _qqq_live_order_lifecycle_summary(order_lifecycle_file, account_context)
        if lifecycle:
            summary = runtime.get("intraday_safety_summary") if isinstance(runtime.get("intraday_safety_summary"), dict) else {}
            runtime = {**runtime, "intraday_safety_summary": {**summary, "order_lifecycle": lifecycle}}
        lock = _read_json_file(manual_review_lock_file) if manual_review_lock_file else None
        if isinstance(lock, dict) and bool(lock.get("locked", True)) and _manual_review_lock_matches_context(lock, account_context):
            summary = runtime.get("intraday_safety_summary") if isinstance(runtime.get("intraday_safety_summary"), dict) else {}
            runtime = {
                **runtime,
                "intraday_safety_summary": {
                    **summary,
                    "manual_review_locked": True,
                    "manual_review_reason": lock.get("reason"),
                    "manual_review_created_at": lock.get("created_at"),
                    "manual_review_order_ids": lock.get("order_ids") if isinstance(lock.get("order_ids"), list) else [],
                    "manual_review_expected_symbols": lock.get("expected_symbols") if isinstance(lock.get("expected_symbols"), list) else [],
                    "manual_review_lock": lock,
                },
            }
        else:
            summary = runtime.get("intraday_safety_summary") if isinstance(runtime.get("intraday_safety_summary"), dict) else {}
            if summary.get("manual_review_locked") or summary.get("manual_review_lock"):
                runtime = {
                    **runtime,
                    "intraday_safety_summary": {
                        **summary,
                        "manual_review_locked": False,
                        "manual_review_reason": None,
                        "manual_review_created_at": None,
                        "manual_review_order_ids": [],
                        "manual_review_expected_symbols": [],
                        "manual_review_lock": None,
                    },
                }
    pid = _current_qqq_live_worker_pid(instance, pid_file)
    alive = bool(pid and is_pid_alive(pid))
    status = str(runtime.get("status") or "").strip().lower()
    if status == "config_error":
        state = "config_error"
        state_label = "配置错误"
        state_severity = "bad"
    elif not alive:
        state = "stopped"
        state_label = "已停止"
        state_severity = "muted"
    elif status == "ok":
        state = "running_ok"
        state_label = "运行正常"
        state_severity = "good"
    elif status == "noop_no_new_bars":
        state = "running_waiting_bar"
        state_label = "等待新K线"
        state_severity = "good"
    elif status == "idle_no_intraday_bars":
        state = "running_no_intraday_bars"
        state_label = "无当日分时"
        state_severity = "warn"
    elif status == "error":
        state = "running_error"
        state_label = "运行异常"
        state_severity = "bad"
    elif alive:
        state = "running_unknown"
        state_label = "进程存活"
        state_severity = "warn"
    else:
        state = "stopped"
        state_label = "已停止"
        state_severity = "muted"
    return {
        "runtime": runtime,
        "pid": pid,
        "worker_running": alive,
        "state": state,
        "state_label": state_label,
        "state_severity": state_severity,
        "runtime_status": status or None,
    }


def _qqq_live_status_account_context(instance: str, owner_id: str | None = None) -> dict[str, str]:
    owner = str(owner_id or "").strip().lower()
    cfg_path = os.path.join(ROOT, "data", f"qqq_{instance}", "live_worker_config.json")
    if owner:
        try:
            from api import runtime_bridge as rt

            cfg_path = rt._qqq_live_worker_config_path(instance, owner)
        except Exception:
            pass
    cfg = _read_json_file(cfg_path)
    cfg_account_id = str((cfg or {}).get("account_id") or "").strip() or None
    ctx = _resolve_worker_account_context(owner, cfg_account_id) if owner else {}
    if owner:
        ctx["owner_id"] = owner
    return ctx


def _qqq_0dte_live_runtime_status(owner_id: str | None = None) -> dict[str, Any]:
    runtime_file = _worker_instance_artifact("qqq_0dte", "runtime", QQQ_0DTE_LIVE_WORKER_RUNTIME_FILE, owner_id=owner_id)
    pid_file = _worker_instance_artifact("qqq_0dte", "pid", QQQ_0DTE_LIVE_WORKER_PID_FILE, owner_id=owner_id)
    lock_file = _worker_instance_artifact("qqq_0dte", "manual_review_lock", QQQ_0DTE_LIVE_WORKER_MANUAL_REVIEW_LOCK_FILE, owner_id=owner_id)
    lifecycle_file = _worker_instance_artifact("qqq_0dte", "order_lifecycle", QQQ_0DTE_LIVE_WORKER_ORDER_LIFECYCLE_FILE, owner_id=owner_id)
    return _qqq_live_runtime_status(
        "0dte",
        runtime_file, pid_file, lock_file, lifecycle_file,
        _qqq_live_status_account_context("0dte", owner_id),
    )


def _qqq_1dte_live_runtime_status(owner_id: str | None = None) -> dict[str, Any]:
    runtime_file = _worker_instance_artifact("qqq_1dte", "runtime", QQQ_1DTE_LIVE_WORKER_RUNTIME_FILE, owner_id=owner_id)
    pid_file = _worker_instance_artifact("qqq_1dte", "pid", QQQ_1DTE_LIVE_WORKER_PID_FILE, owner_id=owner_id)
    lock_file = _worker_instance_artifact("qqq_1dte", "manual_review_lock", QQQ_1DTE_LIVE_WORKER_MANUAL_REVIEW_LOCK_FILE, owner_id=owner_id)
    lifecycle_file = _worker_instance_artifact("qqq_1dte", "order_lifecycle", QQQ_1DTE_LIVE_WORKER_ORDER_LIFECYCLE_FILE, owner_id=owner_id)
    return _qqq_live_runtime_status(
        "1dte",
        runtime_file, pid_file, lock_file, lifecycle_file,
        _qqq_live_status_account_context("1dte", owner_id),
    )


def _stock_options_swing_status_account_context(owner_id: str | None = None) -> dict[str, str]:
    owner = str(owner_id or "").strip().lower()
    cfg_path = os.path.join(ROOT, "data", "stock_options_swing", "live_worker_config.json")
    if owner:
        try:
            from api import runtime_bridge as rt

            cfg_path = rt._stock_options_swing_config_path(owner)
        except Exception:
            pass
    cfg = _read_json_file(cfg_path)
    cfg_account_id = str((cfg or {}).get("account_id") or "").strip() or None
    ctx = _resolve_worker_account_context(owner, cfg_account_id) if owner else {}
    if owner:
        ctx["owner_id"] = owner
    return ctx


def _stock_options_swing_runtime_status(owner_id: str | None = None) -> dict[str, Any]:
    runtime_file = _worker_instance_artifact("stock_options_swing", "runtime", STOCK_OPTIONS_SWING_WORKER_RUNTIME_FILE, owner_id=owner_id)
    snap = _read_json_file(runtime_file)
    runtime = snap if isinstance(snap, dict) else {}
    account_context = _stock_options_swing_status_account_context(owner_id)
    if not _runtime_matches_account_context(runtime, account_context):
        runtime = {
            "status": "context_mismatch",
            "context_mismatch": True,
            "updated_at": runtime.get("updated_at"),
        }
    pid = _current_stock_options_swing_worker_pid()
    alive = bool(pid and is_pid_alive(pid))
    status = str(runtime.get("status") or "").strip().lower()
    if not alive:
        state = "stopped"
        state_label = "已停止"
        state_severity = "muted"
    elif status == "ok":
        state = "running_ok"
        state_label = "运行正常"
        state_severity = "good"
    elif status == "error":
        state = "running_error"
        state_label = "运行异常"
        state_severity = "bad"
    elif alive:
        state = "running_unknown"
        state_label = "进程存活"
        state_severity = "warn"
    else:
        state = "stopped"
        state_label = "已停止"
        state_severity = "muted"
    return {
        "runtime": runtime,
        "pid": pid,
        "worker_running": alive,
        "state": state,
        "state_label": state_label,
        "state_severity": state_severity,
        "runtime_status": status or None,
    }


def _start_qqq_live_worker(instance: str, owner_id: str | None = None) -> str:
    """instance 为 0dte / 1dte：独立 pid/stop/runtime、独立子目录配置。"""
    if instance not in {"0dte", "1dte"}:
        return "bad_instance"
    managed_key = f"qqq_{instance}_live_worker"
    pid_file = QQQ_0DTE_LIVE_WORKER_PID_FILE if instance == "0dte" else QQQ_1DTE_LIVE_WORKER_PID_FILE
    stop_file = QQQ_0DTE_LIVE_WORKER_STOP_FILE if instance == "0dte" else QQQ_1DTE_LIVE_WORKER_STOP_FILE
    runtime_file = QQQ_0DTE_LIVE_WORKER_RUNTIME_FILE if instance == "0dte" else QQQ_1DTE_LIVE_WORKER_RUNTIME_FILE
    cfg_path = os.path.join(ROOT, "data", f"qqq_{instance}", "live_worker_config.json")
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return "rejected_missing_owner"
    if owner:
        try:
            from api import runtime_bridge as rt

            cfg_path = rt._qqq_live_worker_config_path(instance, owner)
        except Exception:
            cfg_path = os.path.join(ROOT, "data", f"qqq_{instance}", "live_worker_config.json")
    # On API restart the managed-process map is empty. Resolve any existing
    # registry artifacts before checking for a running process so a live
    # instance is not mistaken for a stopped worker and started twice.
    pid_file = _worker_instance_artifact(f"qqq_{instance}", "pid", pid_file, owner_id=owner)
    stop_file = _worker_instance_artifact(f"qqq_{instance}", "stop", stop_file, owner_id=owner)
    runtime_file = _worker_instance_artifact(f"qqq_{instance}", "runtime", runtime_file, owner_id=owner)

    try:
        from api.qqq_0dte_live_worker import _validate_0dte_config, _resolve_cfg, _load_worker_config

        worker_raw = _load_worker_config(cfg_path)
        worker_cfg, worker_raw = _resolve_cfg(worker_raw)
        validation = _validate_0dte_config(worker_raw, worker_cfg)
        if not bool(validation.get("valid")):
            errors = [str(item).strip() for item in (validation.get("errors") or []) if str(item).strip()]
            return f"config_error: {instance} worker 配置无效：{'; '.join(errors) or '未知配置错误'}"
    except Exception as exc:
        # 不因诊断器本身的导入问题吞掉正常启动；子进程仍会输出真实 traceback。
        if isinstance(exc, (ValueError, TypeError)):
            return f"config_error: {instance} worker 配置读取失败：{exc}"

    with _QQQ_LIVE_WORKERS_PROCESS_OP_LOCK:
        existing = _current_qqq_live_worker_pid(instance, pid_file)
        if existing and _is_qqq_live_worker_pid_for_instance(existing, instance):
            return "already_running"
        p = _managed_processes.get(managed_key)
        if p and p.poll() is None:
            return "already_running"
        pid = read_pid_file(pid_file)
        if is_pid_alive(pid):
            if _is_qqq_live_worker_pid_for_instance(pid, instance):
                return "already_running"
            _remove_file_silent(pid_file)
        _remove_file_silent(stop_file)
        env = os.environ.copy()
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["MULTITRADING_ROOT"] = ROOT
        env["QQQ_LIVE_WORKER_INSTANCE"] = instance
        env["QQQ_LIVE_WORKER_CONFIG"] = cfg_path
        env["QQQ_0DTE_LIVE_CONFIG"] = cfg_path
        env["QQQ_LIVE_OWNER_ID"] = owner
        env["X_MT_LOCAL_OWNER"] = owner
        cfg_raw = _read_json_file(cfg_path)
        cfg_account_id = str((cfg_raw or {}).get("account_id") or "").strip() or None
        account_ctx = _resolve_worker_account_context(owner, cfg_account_id)
        if not account_ctx.get("account_id") or not account_ctx.get("broker_provider"):
            return "rejected_missing_account_context"
        env["QQQ_LIVE_ACCOUNT_ID"] = account_ctx["account_id"]
        env["QQQ_LIVE_BROKER_PROVIDER"] = account_ctx["broker_provider"]
        execution_mode = "live" if not bool((cfg_raw or {}).get("dry_run", False)) else "paper"
        identity, instance_env, claim_error = _claim_worker_instance(
            owner_id=owner,
            account_context=account_ctx,
            worker_type=f"qqq_{instance}",
            strategy_id=str((worker_raw or {}).get("strategy_variant") or "qqq_live"),
            execution_mode=execution_mode,
            config_path=cfg_path,
        )
        if claim_error:
            return claim_error
        env.update(instance_env)
        try:
            _managed_processes[managed_key] = subprocess.Popen(  # noqa: S603
                _worker_launch_cmd("qqq_live_worker", f"--instance={instance}"),
                cwd=ROOT,
                env=env,
                **_win_subprocess_silent_kwargs(),
            )
        except Exception as exc:
            _mark_worker_instance_error(identity, exc)
            raise
        child = _managed_processes.get(managed_key)
        if child is not None and getattr(child, "pid", None):
            _write_pid_file(pid_file, int(child.pid))
            _mark_worker_instance_running(identity, int(child.pid))
        # 互斥体冲突或极早退出时子进程常为 exit(0)，不应留下陈旧 pid / 句柄。
        time.sleep(0.25)
        child = _managed_processes.get(managed_key)
        if child is not None and child.poll() is not None:
            code = int(child.poll() or 0)
            _managed_processes.pop(managed_key, None)
            _remove_file_silent(pid_file)
            if code == 0:
                _mark_worker_instance_error(identity, "worker_exited_immediately:0")
                return "already_running"
            _mark_worker_instance_error(identity, f"worker_exited_immediately:{code}")
            return f"worker_exited:{code}"
        return "started"


def _start_qqq_0dte_live_worker(owner_id: str | None = None) -> str:
    return _start_qqq_live_worker("0dte", owner_id=owner_id)


def _start_qqq_1dte_live_worker(owner_id: str | None = None) -> str:
    return _start_qqq_live_worker("1dte", owner_id=owner_id)


def _stop_qqq_live_worker(
    instance: str,
    timeout_seconds: float = 5.0,
    owner_id: str | None = None,
) -> str:
    if instance not in {"0dte", "1dte"}:
        return "bad_instance"
    managed_key = f"qqq_{instance}_live_worker"
    pid_fallback = QQQ_0DTE_LIVE_WORKER_PID_FILE if instance == "0dte" else QQQ_1DTE_LIVE_WORKER_PID_FILE
    stop_fallback = QQQ_0DTE_LIVE_WORKER_STOP_FILE if instance == "0dte" else QQQ_1DTE_LIVE_WORKER_STOP_FILE
    runtime_fallback = QQQ_0DTE_LIVE_WORKER_RUNTIME_FILE if instance == "0dte" else QQQ_1DTE_LIVE_WORKER_RUNTIME_FILE
    if owner_id:
        pid_file = _worker_instance_artifact(f"qqq_{instance}", "pid", pid_fallback, owner_id=owner_id)
        stop_file = _worker_instance_artifact(f"qqq_{instance}", "stop", stop_fallback, owner_id=owner_id)
        runtime_file = _worker_instance_artifact(f"qqq_{instance}", "runtime", runtime_fallback, owner_id=owner_id)
    else:
        # Legacy/internal callers without an owner continue to use the legacy
        # instance-specific files; never select an arbitrary owner's paths.
        pid_file, stop_file, runtime_file = pid_fallback, stop_fallback, runtime_fallback

    with _QQQ_LIVE_WORKERS_PROCESS_OP_LOCK:
        stopped_any = False
        try:
            with open(stop_file, "w", encoding="utf-8") as f:
                f.write(datetime.now().isoformat())
        except Exception:
            pass
        p = _managed_processes.get(managed_key)
        if p is not None:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=max(1.0, timeout_seconds))
                    stopped_any = True
                except Exception:
                    pass
            _managed_processes.pop(managed_key, None)
        wpid = read_pid_file(pid_file)
        if _is_qqq_live_worker_pid_for_instance(wpid, instance):
            stopped_any = _terminate_pid(wpid, timeout_seconds) or stopped_any
        elif wpid:
            # The original worker exited and Windows reused its PID. Remove only
            # our stale tracking files; never terminate the unrelated process.
            _remove_file_silent(pid_file)
            _remove_file_silent(runtime_file)
        if _cleanup_orphan_qqq_live_worker_processes(instance) > 0:
            stopped_any = True
        remaining = _list_qqq_live_worker_pids_for_instance(instance)
        if remaining:
            _write_pid_file(pid_file, int(remaining[0]))
        else:
            _remove_file_silent(pid_file)
            _remove_file_silent(runtime_file)
        _remove_file_silent(stop_file)
        _mark_worker_type_stopped(f"qqq_{instance}", owner_id=owner_id)
        if stopped_any:
            return "stopped"
        return "not_running"


def _stop_qqq_0dte_live_worker(timeout_seconds: float = 5.0, owner_id: str | None = None) -> str:
    return _stop_qqq_live_worker("0dte", timeout_seconds=timeout_seconds, owner_id=owner_id)


def _stop_qqq_1dte_live_worker(timeout_seconds: float = 5.0, owner_id: str | None = None) -> str:
    return _stop_qqq_live_worker("1dte", timeout_seconds=timeout_seconds, owner_id=owner_id)


def _start_stock_options_swing_worker(owner_id: str | None = None) -> str:
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return "rejected_missing_owner"
    managed_key = "stock_options_swing_worker"
    cfg_path = os.path.join(ROOT, "data", "stock_options_swing", "live_worker_config.json")
    if owner:
        try:
            from api import runtime_bridge as rt

            cfg_path = rt._stock_options_swing_config_path(owner)
        except Exception:
            cfg_path = os.path.join(ROOT, "data", "stock_options_swing", "live_worker_config.json")
    def launch_failure(result: str, *, account_id: str | None = None, broker_provider: str | None = None) -> str:
        _record_stock_options_swing_launch_failure(
            owner_id=owner,
            account_id=account_id,
            broker_provider=broker_provider,
            result=result,
        )
        return result
    with _QQQ_LIVE_WORKERS_PROCESS_OP_LOCK:
        existing = _current_stock_options_swing_worker_pid()
        if existing and _is_stock_options_swing_worker_script_pid(existing):
            return "already_running"
        p = _managed_processes.get(managed_key)
        if p and p.poll() is None:
            return "already_running"
        pid = read_pid_file(STOCK_OPTIONS_SWING_WORKER_PID_FILE)
        if is_pid_alive(pid):
            if _is_stock_options_swing_worker_script_pid(pid):
                return "already_running"
            _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_PID_FILE)
        _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_STOP_FILE)
        env = os.environ.copy()
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["MULTITRADING_ROOT"] = ROOT
        env["STOCK_OPTIONS_SWING_CONFIG"] = cfg_path
        env["STOCK_OPTIONS_SWING_OWNER_ID"] = owner
        env["X_MT_LOCAL_OWNER"] = owner
        cfg_raw = _read_json_file(cfg_path)
        cfg_account_id = str((cfg_raw or {}).get("account_id") or "").strip() or None
        account_ctx = _resolve_worker_account_context(owner, cfg_account_id)
        if not account_ctx.get("account_id") or not account_ctx.get("broker_provider"):
            return launch_failure("rejected_missing_account_context", account_id=cfg_account_id)
        env["STOCK_OPTIONS_SWING_ACCOUNT_ID"] = account_ctx["account_id"]
        env["STOCK_OPTIONS_SWING_BROKER_PROVIDER"] = account_ctx["broker_provider"]
        execution_mode = "live" if not bool((cfg_raw or {}).get("dry_run", False)) else "paper"
        identity, instance_env, claim_error = _claim_worker_instance(
            owner_id=owner,
            account_context=account_ctx,
            worker_type="stock_options_swing",
            strategy_id=str((cfg_raw or {}).get("strategy_variant") or "stock_options_swing"),
            execution_mode=execution_mode,
            config_path=cfg_path,
        )
        if claim_error:
            return launch_failure(
                claim_error,
                account_id=account_ctx.get("account_id"),
                broker_provider=account_ctx.get("broker_provider"),
            )
        env.update(instance_env)
        try:
            log_path = str(instance_env.get("MT_WORKER_LOG_FILE") or "").strip()
            if log_path:
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "a", encoding="utf-8") as log_handle:
                    log_handle.write(f"\n[{datetime.now().isoformat(timespec='seconds')}] launching stock_options_swing_worker\n")
                    log_handle.flush()
                    _managed_processes[managed_key] = subprocess.Popen(  # noqa: S603
                        _worker_launch_cmd("stock_options_swing_worker"),
                        cwd=ROOT,
                        env=env,
                        stdout=log_handle,
                        stderr=subprocess.STDOUT,
                        **_win_subprocess_silent_kwargs(),
                    )
            else:
                _managed_processes[managed_key] = subprocess.Popen(  # noqa: S603
                    _worker_launch_cmd("stock_options_swing_worker"),
                    cwd=ROOT,
                    env=env,
                    **_win_subprocess_silent_kwargs(),
                )
        except Exception as exc:
            _mark_worker_instance_error(identity, exc)
            return launch_failure(
                f"worker_launch_error:{exc}",
                account_id=account_ctx.get("account_id"),
                broker_provider=account_ctx.get("broker_provider"),
            )
        child = _managed_processes.get(managed_key)
        if child is not None and getattr(child, "pid", None):
            _write_pid_file(STOCK_OPTIONS_SWING_WORKER_PID_FILE, int(child.pid))
            _mark_worker_instance_running(identity, int(child.pid))
        time.sleep(0.25)
        child = _managed_processes.get(managed_key)
        if child is not None and child.poll() is not None:
            code = int(child.poll() or 0)
            _managed_processes.pop(managed_key, None)
            _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_PID_FILE)
            if code == 0:
                _mark_worker_instance_error(identity, "worker_exited_immediately:0")
                return launch_failure(
                    "worker_exited_immediately:0",
                    account_id=account_ctx.get("account_id"),
                    broker_provider=account_ctx.get("broker_provider"),
                )
            _mark_worker_instance_error(identity, f"worker_exited_immediately:{code}")
            return launch_failure(
                f"worker_exited:{code}",
                account_id=account_ctx.get("account_id"),
                broker_provider=account_ctx.get("broker_provider"),
            )
        return "started"


def _stop_stock_options_swing_worker(timeout_seconds: float = 5.0) -> str:
    managed_key = "stock_options_swing_worker"
    with _QQQ_LIVE_WORKERS_PROCESS_OP_LOCK:
        stopped_any = False
        try:
            with open(STOCK_OPTIONS_SWING_WORKER_STOP_FILE, "w", encoding="utf-8") as f:
                f.write(datetime.now().isoformat())
        except Exception:
            pass
        p = _managed_processes.get(managed_key)
        if p is not None:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=max(1.0, timeout_seconds))
                    stopped_any = True
                except Exception:
                    pass
            _managed_processes.pop(managed_key, None)
        wpid = read_pid_file(STOCK_OPTIONS_SWING_WORKER_PID_FILE)
        if _is_stock_options_swing_worker_script_pid(wpid):
            stopped_any = _terminate_pid(wpid, timeout_seconds) or stopped_any
        else:
            _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_PID_FILE)
        if _cleanup_orphan_stock_options_swing_worker_processes() > 0:
            stopped_any = True
        if not _current_stock_options_swing_worker_pid():
            _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_RUNTIME_FILE)
            _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_PID_FILE)
        _remove_file_silent(STOCK_OPTIONS_SWING_WORKER_STOP_FILE)
        _mark_worker_type_stopped("stock_options_swing")
        return "stopped" if stopped_any else "not_running"


def _qqq_0dte_quote_collector_runtime_status(owner_id: str | None = None) -> dict[str, Any]:
    paths = _qqq_0dte_quote_collector_paths(owner_id)
    runtime = _read_json_file(paths["runtime"])
    if not isinstance(runtime, dict):
        runtime = {}
    owner = paths["owner_id"]
    if owner:
        got_owner = str(runtime.get("owner_id") or "").strip().lower()
        if got_owner and got_owner != owner:
            runtime = {
                "status": "context_mismatch",
                "context_mismatch": True,
                "updated_at": runtime.get("updated_at"),
            }
    pid = _current_qqq_0dte_quote_collector_pid(owner_id=paths["owner_id"])
    alive = bool(pid and is_pid_alive(pid))
    status = str(runtime.get("status") or "").strip().lower()
    state = "stopped"
    state_severity = "muted"
    if alive and status == "ok":
        state = "running_ok"
        state_severity = "good"
    elif alive and status.startswith("idle"):
        state = "running_idle"
        state_severity = "good"
    elif alive and status == "error":
        state = "running_error"
        state_severity = "bad"
    elif alive:
        state = "running_unknown"
        state_severity = "warn"
    return {
        "runtime": runtime,
        "pid": pid,
        "worker_running": alive,
        "state": state,
        "state_severity": state_severity,
        "runtime_status": status or None,
    }


def _start_qqq_0dte_quote_collector(owner_id: str | None = None) -> str:
    paths = _qqq_0dte_quote_collector_paths(owner_id)
    owner = paths["owner_id"]
    managed_key = _qqq_0dte_quote_collector_managed_key(owner)
    cfg_path = paths["config"]
    if owner:
        try:
            from api import runtime_bridge as rt

            cfg_path = rt.qqq_0dte_quote_collector_config_path(owner)
        except Exception:
            cfg_path = paths["config"]
        paths["config"] = cfg_path
    with _QQQ_LIVE_WORKERS_PROCESS_OP_LOCK:
        existing = _current_qqq_0dte_quote_collector_pid(owner_id=owner)
        if existing and _qqq_0dte_quote_collector_script_matches_scope(
            existing, owner_id=owner, config_path=cfg_path, state_dir=paths["state_dir"]
        ):
            return "already_running"
        p = _managed_processes.get(managed_key)
        if p and p.poll() is None:
            return "already_running"
        pid = read_pid_file(paths["pid"])
        if is_pid_alive(pid):
            if _qqq_0dte_quote_collector_script_matches_scope(
                pid, owner_id=owner, config_path=cfg_path, state_dir=paths["state_dir"]
            ):
                return "already_running"
            _remove_file_silent(paths["pid"])
        _remove_file_silent(paths["stop"])
        if owner:
            os.makedirs(paths["state_dir"], exist_ok=True)
        env = os.environ.copy()
        env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        env["MULTITRADING_ROOT"] = ROOT
        env["QQQ_0DTE_QUOTE_COLLECTOR_CONFIG"] = cfg_path
        if owner:
            env["QQQ_0DTE_QUOTE_COLLECTOR_OWNER_ID"] = owner
            env["X_MT_LOCAL_OWNER"] = owner
            cfg_raw = _read_json_file(cfg_path)
            cfg_account_id = str((cfg_raw or {}).get("account_id") or "").strip() or None
            # The collector resolves its own quote context from
            # MARKET_DATA_ACCOUNT_ID. Only an explicit collector account is
            # passed through as a deliberate override.
            env.pop("QQQ_0DTE_QUOTE_COLLECTOR_ACCOUNT_ID", None)
            env.pop("QQQ_0DTE_QUOTE_COLLECTOR_BROKER_PROVIDER", None)
            if cfg_account_id:
                account_ctx = _resolve_worker_account_context(owner, cfg_account_id)
                if account_ctx.get("account_id"):
                    env["QQQ_0DTE_QUOTE_COLLECTOR_ACCOUNT_ID"] = account_ctx["account_id"]
                if account_ctx.get("broker_provider"):
                    env["QQQ_0DTE_QUOTE_COLLECTOR_BROKER_PROVIDER"] = account_ctx["broker_provider"]
            env["QQQ_0DTE_QUOTE_COLLECTOR_STATE_DIR"] = paths["state_dir"]
        launch_args: list[str] = []
        if owner:
            launch_args = [
                "--config", cfg_path,
                "--owner-id", owner,
                "--state-dir", paths["state_dir"],
            ]
        _managed_processes[managed_key] = subprocess.Popen(  # noqa: S603
            _worker_launch_cmd("qqq_0dte_quote_collector", *launch_args),
            cwd=ROOT,
            env=env,
            **_win_subprocess_silent_kwargs(),
        )
        child = _managed_processes.get(managed_key)
        if child is not None and getattr(child, "pid", None):
            _write_pid_file(paths["pid"], int(child.pid))
        time.sleep(0.25)
        child = _managed_processes.get(managed_key)
        if child is not None and child.poll() is not None:
            code = int(child.poll() or 0)
            _managed_processes.pop(managed_key, None)
            _remove_file_silent(paths["pid"])
            if code == 0:
                return "already_running"
            return f"worker_exited:{code}"
        return "started"


def _stop_qqq_0dte_quote_collector(timeout_seconds: float = 5.0, owner_id: str | None = None) -> str:
    paths = _qqq_0dte_quote_collector_paths(owner_id)
    owner = paths["owner_id"]
    managed_key = _qqq_0dte_quote_collector_managed_key(owner)
    with _QQQ_LIVE_WORKERS_PROCESS_OP_LOCK:
        stopped_any = False
        try:
            parent = os.path.dirname(paths["stop"])
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(paths["stop"], "w", encoding="utf-8") as f:
                f.write(datetime.now().isoformat())
        except Exception:
            pass
        p = _managed_processes.get(managed_key)
        if p is not None:
            if p.poll() is None:
                try:
                    p.terminate()
                    p.wait(timeout=max(1.0, timeout_seconds))
                    stopped_any = True
                except Exception:
                    pass
            _managed_processes.pop(managed_key, None)
        wpid = read_pid_file(paths["pid"])
        if _qqq_0dte_quote_collector_script_matches_scope(
            wpid, owner_id=owner, config_path=paths["config"], state_dir=paths["state_dir"]
        ):
            stopped_any = _terminate_pid(wpid, timeout_seconds) or stopped_any
        elif wpid:
            # The tracked PID was reused or belongs to another owner. Remove
            # only this scope's stale artifacts and never terminate that PID.
            _remove_file_silent(paths["pid"])
            _remove_file_silent(paths["runtime"])
        if _cleanup_orphan_qqq_0dte_quote_collector_processes(owner_id=owner) > 0:
            stopped_any = True
        if not is_pid_alive(read_pid_file(paths["pid"])):
            _remove_file_silent(paths["runtime"])
        _remove_file_silent(paths["stop"])
        return "stopped" if stopped_any else "not_running"


def _resolve_period(kline: BacktestKline | str):
    """Map API kline string to LongPort Period enum."""
    candidates = {
        "1m": ["Min_1", "Min1", "OneMin"],
        "5m": ["Min_5", "Min5", "FiveMin"],
        "10m": ["Min_10", "Min10", "TenMin"],
        "15m": ["Min_15", "Min15", "FifteenMin"],
        "30m": ["Min_30", "Min30", "ThirtyMin"],
        "1h": ["Min_60", "Hour", "H1", "Min60"],
        "2h": ["Min_120", "Min120", "TwoHour"],
        "4h": ["Min_240", "Min240", "FourHour"],
        "1d": ["Day", "D1"],
        "1w": ["Week", "W1"],
        "1mo": ["Month", "M1"],
        "1y": ["Year", "Y1"],
    }[kline]
    for name in candidates:
        p = getattr(Period, name, None)
        if p is not None:
            return p
    raise HTTPException(status_code=400, detail=f"不支持的K线周期: {kline}")


AGENT_POLICY_LOCKED_FIELDS = {
    "max_total_exposure",
    "min_cash_ratio",
    "max_position_value",
    "max_daily_trades",
}

# OpenClaw/agent optimization policy:
# - only strategy/timing/rhythm fields are writable by agent
# - account-level hard risk fields stay locked
AGENT_POLICY_FIELD_RULES: dict[str, dict[str, Any]] = {
    "entry_rule": {"type": "enum", "choices": ["strategy_cross", "breakout", "mean_reversion", "fundamental_auto"]},
    "kline": {"type": "enum", "choices": ["1m", "5m", "10m", "30m", "1h", "2h", "4h", "1d"]},
    "signal_relaxed_mode": {"type": "bool"},
    "dry_run_mode": {"type": "bool"},
    "auto_execute": {"type": "bool"},
    "active_template": {"type": "enum", "choices": ["trend", "mean_reversion", "defensive", "custom"]},
    "breakout_lookback_bars": {"type": "range", "min": 10, "max": 60},
    "breakout_volume_ratio": {"type": "range", "min": 1.0, "max": 2.5},
    "mean_reversion_rsi_threshold": {"type": "range", "min": 20.0, "max": 45.0},
    "mean_reversion_deviation_pct": {"type": "range", "min": 0.8, "max": 6.0},
    "backtest_days": {"type": "range", "min": 60, "max": 240},
    "signal_bars_days": {"type": "range", "min": 45, "max": 180},
    "top_n": {"type": "range", "min": 3, "max": 20},
    "interval_seconds": {"type": "range", "min": 60, "max": 900},
    "same_direction_max_new_orders_per_scan": {"type": "range", "min": 1, "max": 3},
    "max_concurrent_long_positions": {"type": "range", "min": 3, "max": 12},
    "ml_filter_enabled": {"type": "bool"},
    "ml_model_type": {"type": "enum", "choices": ["logreg", "random_forest", "gbdt"]},
    "ml_threshold": {"type": "range", "min": 0.5, "max": 0.95},
    "ml_horizon_days": {"type": "range", "min": 1, "max": 30},
    "ml_train_ratio": {"type": "range", "min": 0.5, "max": 0.9},
    "ml_walk_forward_windows": {"type": "range", "min": 1, "max": 10},
    "ml_filter_cache_minutes": {"type": "range", "min": 0, "max": 240},
    "research_allocation_enabled": {"type": "bool"},
    "research_allocation_max_age_minutes": {"type": "range", "min": 0, "max": 10080},
    "research_allocation_notional_scale": {"type": "range", "min": 0.01, "max": 3.0},
    "same_symbol_cooldown_minutes": {"type": "range", "min": 10, "max": 180},
    "same_symbol_max_trades_per_day": {"type": "range", "min": 1, "max": 3},
    "same_symbol_max_sells_per_day": {"type": "range", "min": 1, "max": 3},
    "order_quantity": {"type": "range", "min": 50, "max": 300},
    "hard_stop_pct": {"type": "range", "min": 2.0, "max": 10.0},
    "take_profit_pct": {"type": "range", "min": 4.0, "max": 25.0},
    "time_stop_hours": {"type": "range", "min": 12, "max": 168},
    "cost_model": {
        "type": "object",
        "fields": {
            "commission_bps": {"type": "range", "min": 0.0, "max": 15.0},
            "slippage_bps": {"type": "range", "min": 0.0, "max": 20.0},
        },
    },
}


def _validate_agent_policy_update(
    updates: dict[str, Any],
    current_cfg: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    accepted: dict[str, Any] = {}
    violations: list[dict[str, Any]] = []

    for key, val in updates.items():
        if key in AGENT_POLICY_LOCKED_FIELDS:
            current_val = current_cfg.get(key)
            if val != current_val:
                violations.append(
                    {
                        "field": key,
                        "reason": "locked_field",
                        "current": current_val,
                        "attempted": val,
                    }
                )
            continue

        rule = AGENT_POLICY_FIELD_RULES.get(key)
        if not rule:
            violations.append({"field": key, "reason": "field_not_whitelisted", "attempted": val})
            continue

        rtype = str(rule.get("type"))
        if rtype == "bool":
            if isinstance(val, bool):
                accepted[key] = val
            else:
                violations.append({"field": key, "reason": "invalid_type_bool", "attempted": val})
            continue

        if rtype == "enum":
            choices = list(rule.get("choices", []))
            if val in choices:
                accepted[key] = val
            else:
                violations.append(
                    {"field": key, "reason": "enum_out_of_range", "choices": choices, "attempted": val}
                )
            continue

        if rtype == "range":
            lo = float(rule["min"])
            hi = float(rule["max"])
            try:
                num = float(val)
            except Exception:
                violations.append({"field": key, "reason": "invalid_numeric", "attempted": val})
                continue
            if num < lo or num > hi:
                violations.append(
                    {"field": key, "reason": "out_of_range", "min": lo, "max": hi, "attempted": num}
                )
                continue
            # keep integer fields as int
            if isinstance(current_cfg.get(key), int):
                accepted[key] = int(round(num))
            else:
                accepted[key] = num
            continue

        if rtype == "object":
            if not isinstance(val, dict):
                violations.append({"field": key, "reason": "invalid_object", "attempted": val})
                continue
            sub_rules = dict(rule.get("fields", {}))
            current_obj = current_cfg.get(key) if isinstance(current_cfg.get(key), dict) else {}
            next_obj = dict(current_obj or {})
            for sk, sv in val.items():
                sr = sub_rules.get(sk)
                if not sr:
                    violations.append(
                        {"field": f"{key}.{sk}", "reason": "field_not_whitelisted", "attempted": sv}
                    )
                    continue
                slo = float(sr["min"])
                shi = float(sr["max"])
                try:
                    snum = float(sv)
                except Exception:
                    violations.append({"field": f"{key}.{sk}", "reason": "invalid_numeric", "attempted": sv})
                    continue
                if snum < slo or snum > shi:
                    violations.append(
                        {
                            "field": f"{key}.{sk}",
                            "reason": "out_of_range",
                            "min": slo,
                            "max": shi,
                            "attempted": snum,
                        }
                    )
                    continue
                next_obj[sk] = snum
            accepted[key] = next_obj
            continue

        violations.append({"field": key, "reason": "unsupported_rule_type", "attempted": val})

    return accepted, violations


# 历史兼容：设置页已改为按用户写入 data/user_env/<用户>.env；根 .env 可为占位说明文件。
ENV_FILE = os.path.join(ROOT, ".env")
FEE_SCHEDULE_FILE = os.path.join(ROOT, "config", "fee_schedule.json")
ENV_VAR_MAP = {
    "broker_provider": "BROKER_PROVIDER",
    "default_account_id": "DEFAULT_ACCOUNT_ID",
    "execution_account_id": "EXECUTION_ACCOUNT_ID",
    "market_data_account_id": "MARKET_DATA_ACCOUNT_ID",
    "research_data_source": "RESEARCH_DATA_SOURCE",
    "longport_app_key": "LONGPORT_APP_KEY",
    "longport_app_secret": "LONGPORT_APP_SECRET",
    "longport_access_token": "LONGPORT_ACCESS_TOKEN",
    "futu_opend_host": "FUTU_OPEND_HOST",
    "futu_opend_port": "FUTU_OPEND_PORT",
    "futu_opend_encrypt": "FUTU_OPEND_ENCRYPT",
    "futu_trade_market": "FUTU_TRADE_MARKET",
    "futu_trade_env": "FUTU_TRADE_ENV",
    "futu_security_firm": "FUTU_SECURITY_FIRM",
    "futu_trade_acc_id": "FUTU_TRADE_ACC_ID",
    "feishu_app_id": "FEISHU_APP_ID",
    "feishu_app_secret": "FEISHU_APP_SECRET",
    "feishu_scheduled_chat_id": "FEISHU_SCHEDULED_CHAT_ID",
    "finnhub_api_key": "FINNHUB_API_KEY",
    "tiingo_api_key": "TIINGO_API_KEY",
    "polygon_api_key": "POLYGON_API_KEY",
    "twelve_data_api_key": "TWELVE_DATA_API_KEY",
    "fred_api_key": "FRED_API_KEY",
    "fmp_api_key": "FMP_API_KEY",
    "sec_edgar_user_agent": "SEC_EDGAR_USER_AGENT",
    "coingecko_api_key": "COINGECKO_API_KEY",
    "openclaw_mcp_max_level": "OPENCLAW_MCP_MAX_LEVEL",
    "openclaw_mcp_allow_l3": "OPENCLAW_MCP_ALLOW_L3",
    "openclaw_mcp_l3_confirmation_token": "OPENCLAW_MCP_L3_CONFIRMATION_TOKEN",
    "openbb_enabled": "OPENBB_ENABLED",
    "openbb_base_url": "OPENBB_BASE_URL",
    "openbb_timeout_seconds": "OPENBB_TIMEOUT_SECONDS",
    "openbb_auto_start": "OPENBB_AUTO_START",
    "cn_market_data_provider_order": "CN_MARKET_DATA_PROVIDER_ORDER",
    "cn_market_mootdx_enabled": "CN_MARKET_MOOTDX_ENABLED",
    "cn_market_tencent_enabled": "CN_MARKET_TENCENT_ENABLED",
    "cn_market_akshare_enabled": "CN_MARKET_AKSHARE_ENABLED",
    "cn_market_tushare_enabled": "CN_MARKET_TUSHARE_ENABLED",
    "cn_market_baostock_enabled": "CN_MARKET_BAOSTOCK_ENABLED",
    "tushare_token": "TUSHARE_TOKEN",
    "tradingagents_enabled": "TRADINGAGENTS_ENABLED",
    "tradingagents_timeout_seconds": "TRADINGAGENTS_TIMEOUT_SECONDS",
    "tradingagents_max_symbols": "TRADINGAGENTS_MAX_SYMBOLS",
    "tradingagents_llm_provider": "TRADINGAGENTS_LLM_PROVIDER",
    "tradingagents_deep_model": "TRADINGAGENTS_DEEP_MODEL",
    "tradingagents_quick_model": "TRADINGAGENTS_QUICK_MODEL",
    "tradingagents_output_language": "TRADINGAGENTS_OUTPUT_LANGUAGE",
    "tradingagents_max_debate_rounds": "TRADINGAGENTS_MAX_DEBATE_ROUNDS",
    "tradingagents_max_risk_discuss_rounds": "TRADINGAGENTS_MAX_RISK_DISCUSS_ROUNDS",
    "tradingagents_checkpoint_enabled": "TRADINGAGENTS_CHECKPOINT_ENABLED",
    "tradingagents_data_source": "TRADINGAGENTS_DATA_SOURCE",
    "tradingagents_public_market_source": "TRADINGAGENTS_PUBLIC_MARKET_SOURCE",
    "tradingagents_score_weight": "TRADINGAGENTS_SCORE_WEIGHT",
    "openai_api_key": "OPENAI_API_KEY",
    "anthropic_api_key": "ANTHROPIC_API_KEY",
    "google_api_key": "GOOGLE_API_KEY",
    "xai_api_key": "XAI_API_KEY",
    "deepseek_api_key": "DEEPSEEK_API_KEY",
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "dashscope_api_key": "DASHSCOPE_API_KEY",
    "zhipuai_api_key": "ZHIPUAI_API_KEY",
    "azure_openai_api_key": "AZURE_OPENAI_API_KEY",
    "azure_openai_endpoint": "AZURE_OPENAI_ENDPOINT",
}

_LEVEL_RANK = {"L1": 1, "L2": 2, "L3": 3}


def _normalize_level(raw: str | None, default: str = "L2") -> str:
    x = str(raw or "").strip().upper()
    return x if x in _LEVEL_RANK else default


def _env_bool(name: str, default: bool = False) -> bool:
    val = str(os.getenv(name, "")).strip().lower()
    if not val:
        return default
    return val in {"1", "true", "yes", "on"}


def _ensure_l3_confirmation(token: str | None, owner_id: str | None = None) -> None:
    _service_ensure_l3_confirmation(token, owner_id=owner_id, root=Path(ROOT))


def _load_env_file(path: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _save_env_file(path: str, data: dict[str, str]) -> None:
    lines = [f"{k}={v}" for k, v in sorted(data.items())]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _mask_secret(v: str) -> str:
    if not v:
        return ""
    if len(v) <= 8:
        return "*" * len(v)
    return v[:4] + "*" * (len(v) - 8) + v[-4:]


def _load_fee_schedule_file(path: str) -> dict[str, Any]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_fee_schedule_file(path: str, schedule: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(schedule, f, ensure_ascii=False, indent=2)
        f.write("\n")


def _init_fee_schedule_runtime() -> None:
    from api.services.fee_broker_profiles import init_fee_broker_profiles

    init_fee_broker_profiles(FEE_SCHEDULE_FILE)


def _kline_to_minutes(kline: BacktestKline | str) -> int:
    """将K线周期转换为分钟数"""
    return {
        "1m": 1,
        "5m": 5,
        "10m": 10,
        "15m": 15,
        "30m": 30,
        "1h": 60,
        "2h": 120,
        "4h": 240,
        "1d": 60 * 24,
        "1w": 7 * 24 * 60,
        "1mo": 30 * 24 * 60,
        "1y": 365 * 24 * 60,
    }.get(str(kline or "1d").strip().lower(), 60 * 24)


# 单次按日历日拉 K 线的上限（原 365 会导致日 K 1000 根窗口不足）
_MAX_CALENDAR_DAYS_SINGLE_FETCH = 3650


def _is_invalid_symbol_error(err: Exception | str) -> bool:
    text = str(err or "").lower()
    return ("invalid symbol" in text) or ("code=301600" in text)


def _is_longport_connect_error(err: Exception | str) -> bool:
    return is_longport_connect_error(err)


def _mark_invalid_symbol(symbol: str, reason: str = "") -> None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return
    with _LONGPORT_INVALID_SYMBOL_CACHE_LOCK:
        _LONGPORT_INVALID_SYMBOL_CACHE[sym] = (time.time(), str(reason or "invalid_symbol"))


def _is_symbol_marked_invalid(symbol: str) -> bool:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return True
    now = time.time()
    with _LONGPORT_INVALID_SYMBOL_CACHE_LOCK:
        item = _LONGPORT_INVALID_SYMBOL_CACHE.get(sym)
        if not item:
            return False
        ts, _reason = item
        if (now - float(ts)) > float(_LONGPORT_INVALID_SYMBOL_CACHE_TTL_SECONDS):
            _LONGPORT_INVALID_SYMBOL_CACHE.pop(sym, None)
            return False
        return True


def _longport_bars_mem_cache_key(mode: str, symbol: str, days: int, kline: str) -> str:
    return f"{str(mode).strip().lower()}::{str(symbol).strip().upper()}::{int(days)}::{str(kline).strip().lower()}"


def _longport_bars_mem_cache_get(key: str) -> list[Bar] | None:
    global _LONGPORT_BARS_MEM_CACHE_BYTES
    now = time.time()
    with _LONGPORT_BARS_MEM_CACHE_LOCK:
        row = _LONGPORT_BARS_MEM_CACHE.get(key)
        if not isinstance(row, tuple) or len(row) != 3:
            return None
        ts, bars, approx_bytes = row
        if (now - float(ts)) > float(_LONGPORT_BARS_MEM_CACHE_TTL_SECONDS):
            _LONGPORT_BARS_MEM_CACHE.pop(key, None)
            _LONGPORT_BARS_MEM_CACHE_BYTES = max(0, _LONGPORT_BARS_MEM_CACHE_BYTES - int(approx_bytes or 0))
            return None
        if not isinstance(bars, list) or not bars:
            return [] if isinstance(bars, list) else None
        _LONGPORT_BARS_MEM_CACHE.move_to_end(key)
        return list(bars)


def _longport_bars_mem_cache_put(key: str, bars: list[Bar]) -> None:
    global _LONGPORT_BARS_MEM_CACHE_BYTES
    if not isinstance(bars, list):
        return
    approx_bytes = max(1, len(bars)) * 160
    with _LONGPORT_BARS_MEM_CACHE_LOCK:
        previous = _LONGPORT_BARS_MEM_CACHE.pop(key, None)
        if previous:
            _LONGPORT_BARS_MEM_CACHE_BYTES = max(0, _LONGPORT_BARS_MEM_CACHE_BYTES - int(previous[2] or 0))
        _LONGPORT_BARS_MEM_CACHE[key] = (time.time(), list(bars), approx_bytes)
        _LONGPORT_BARS_MEM_CACHE_BYTES += approx_bytes
        while (
            len(_LONGPORT_BARS_MEM_CACHE) > _LONGPORT_BARS_MEM_CACHE_MAX_ENTRIES
            or _LONGPORT_BARS_MEM_CACHE_BYTES > _LONGPORT_BARS_MEM_CACHE_MAX_BYTES
        ):
            _victim_key, victim = _LONGPORT_BARS_MEM_CACHE.popitem(last=False)
            _LONGPORT_BARS_MEM_CACHE_BYTES = max(0, _LONGPORT_BARS_MEM_CACHE_BYTES - int(victim[2] or 0))


def _longport_bars_inflight_enter(key: str) -> tuple[threading.Event, bool]:
    now = time.time()
    with _LONGPORT_BARS_INFLIGHT_LOCK:
        stale_keys = [
            k
            for k, row in _LONGPORT_BARS_INFLIGHT.items()
            if isinstance(row, dict)
            and bool(row.get("done"))
            and (now - float(row.get("ts", 0.0) or 0.0)) > float(_LONGPORT_BARS_INFLIGHT_HOLD_SECONDS)
        ]
        for stale in stale_keys:
            _LONGPORT_BARS_INFLIGHT.pop(stale, None)
        row = _LONGPORT_BARS_INFLIGHT.get(key)
        if isinstance(row, dict):
            ev = row.get("event")
            if isinstance(ev, threading.Event):
                return ev, False
        ev = threading.Event()
        _LONGPORT_BARS_INFLIGHT[key] = {
            "event": ev,
            "done": False,
            "bars": None,
            "error": None,
            "ts": now,
        }
        return ev, True


def _longport_bars_inflight_resolve(key: str, bars: list[Bar] | None = None, error: str | None = None) -> None:
    with _LONGPORT_BARS_INFLIGHT_LOCK:
        row = _LONGPORT_BARS_INFLIGHT.get(key)
        if not isinstance(row, dict):
            return
        ev = row.get("event")
        if not isinstance(ev, threading.Event):
            return
        row["done"] = True
        row["bars"] = list(bars or [])
        row["error"] = str(error or "")
        row["ts"] = time.time()
        ev.set()


def _longport_bars_inflight_await(
    key: str, ev: threading.Event, timeout_seconds: float = 25.0
) -> tuple[list[Bar] | None, str | None]:
    ok = ev.wait(timeout=max(1.0, float(timeout_seconds)))
    if not ok:
        return None, None
    with _LONGPORT_BARS_INFLIGHT_LOCK:
        row = _LONGPORT_BARS_INFLIGHT.get(key)
        if not isinstance(row, dict) or not bool(row.get("done")):
            return None, None
        err = str(row.get("error", "") or "").strip()
        bars = row.get("bars")
        if not isinstance(bars, list):
            bars = []
        return list(bars), (err or None)


def _history_json_items_to_bars(items: list[Any]) -> list[Bar]:
    """将网关或 HTTP 返回的 history-bars items 转为 Bar 列表。"""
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
    return out


def _dedupe_merge_bars(base: list[Bar], overlay: list[Bar]) -> list[Bar]:
    merged: dict[datetime, Bar] = {}
    for bar in list(base or []) + list(overlay or []):
        try:
            dt = coerce_bar_datetime(bar.date).replace(second=0, microsecond=0)
            close = float(bar.close)
        except Exception:
            continue
        if close <= 0:
            continue
        old = merged.get(dt)
        if old is None:
            merged[dt] = Bar(
                date=dt,
                open=float(bar.open),
                high=float(bar.high),
                low=float(bar.low),
                close=close,
                volume=float(bar.volume),
            )
        else:
            merged[dt] = Bar(
                date=dt,
                open=float(old.open),
                high=max(float(old.high), float(bar.high), close),
                low=min(float(old.low), float(bar.low), close),
                close=close,
                volume=max(float(old.volume), float(bar.volume)),
            )
    return [merged[k] for k in sorted(merged)]


def _positive_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except Exception:
        return None
    return num if num > 0 else None


def _is_self_backend_url(base_url: str) -> bool:
    try:
        parsed = urllib.parse.urlsplit(str(base_url or ""))
        host = str(parsed.hostname or "").lower()
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
        return host in {"127.0.0.1", "localhost", "::1"} and port == 8010
    except Exception:
        return False


def _cloud_collector_base_url() -> str:
    for env_name in ("QQQ_CLOUD_COLLECTOR_BASE_URL", "LONGPORT_GATEWAY_BASE_URL"):
        value = str(os.getenv(env_name) or "").strip().rstrip("/")
        if value and not _is_self_backend_url(value):
            return value
    return ""


def _cloud_collector_token() -> str:
    for env_name in (
        "QQQ_CLOUD_COLLECTOR_READ_TOKEN",
        "QQQ_CLOUD_COLLECTOR_TOKEN",
        "LONGPORT_GATEWAY_READ_TOKEN",
        "LONGPORT_GATEWAY_TOKEN",
    ):
        value = str(os.getenv(env_name) or "").strip()
        if value:
            return value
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
    req = urllib.request.Request(f"{base}{path}{q}", method="GET")
    req.add_header("Accept", "application/json")
    token = _cloud_collector_token()
    if token:
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("X-Api-Key", token)
    try:
        with urllib.request.urlopen(req, timeout=float(timeout or min(LONGPORT_GATEWAY_TIMEOUT_SECONDS, 8.0))) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            data = json.loads(raw) if raw else {}
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _public_market_bars_supported(kline: BacktestKline | str) -> bool:
    return str(kline or "1d").strip().lower() in {"1d", "1w", "1mo"}


def _public_market_rows_to_bars(items: list[Any]) -> list[Bar]:
    out: list[Bar] = []
    for row in items:
        if not isinstance(row, dict):
            continue
        try:
            close = float(row.get("close", 0.0) or 0.0)
            if close <= 0:
                continue
            out.append(
                Bar(
                    date=coerce_bar_datetime(row.get("date", "")),
                    open=float(row.get("open", close) or close),
                    high=float(row.get("high", close) or close),
                    low=float(row.get("low", close) or close),
                    close=close,
                    volume=float(row.get("volume", 0.0) or 0.0),
                )
            )
        except Exception:
            continue
    out.sort(key=lambda b: b.date)
    return out


def _fetch_public_market_bars(
    symbol: str,
    days: int,
    kline: BacktestKline | str = "1d",
    *,
    limit: int = 0,
    source: str = "auto",
) -> list[Bar]:
    if not _public_market_bars_supported(kline):
        return []
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    try:
        resp = get_public_market_data_service().klines(
            symbol=sym,
            period=str(kline),
            days=max(1, min(_MAX_CALENDAR_DAYS_SINGLE_FETCH, int(days or 180))),
            limit=max(0, min(5000, int(limit or 0))),
            source=source or "auto",
        )
    except Exception:
        return []
    items = resp.get("items") if isinstance(resp, dict) else None
    if not isinstance(items, list) or not items:
        return []
    return _public_market_rows_to_bars(items)


def _resolve_empty_bars_with_public_fallback(
    *,
    cache_key: str | None,
    inflight_owner: bool,
    symbol: str,
    days: int,
    kline: BacktestKline | str,
    limit: int = 0,
) -> list[Bar]:
    bars = _fetch_cloud_collector_bars(symbol, days, kline)
    if not bars:
        bars = _fetch_public_market_bars(symbol, days, kline, limit=limit)
    if bars and limit > 0 and len(bars) > limit:
        bars = bars[-limit:]
    if bars and cache_key:
        _longport_bars_mem_cache_put(cache_key, bars)
    if inflight_owner and cache_key:
        _longport_bars_inflight_resolve(cache_key, bars=bars)
    return bars


def _public_market_quote_last(symbol: str) -> Optional[dict[str, float]]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    try:
        resp = get_public_market_data_service().quote([sym], source="auto")
    except Exception:
        return None
    items = resp.get("items") if isinstance(resp, dict) else None
    if not isinstance(items, list) or not items:
        return None
    item = items[0] if isinstance(items[0], dict) else {}
    try:
        last_f = float(item.get("last", 0.0) or 0.0)
    except Exception:
        return None
    if last_f <= 0:
        return None
    return {
        "last": last_f,
        "change_pct": round(float(item.get("change_pct", 0.0) or 0.0), 2),
        "price_type": str(item.get("price_type") or item.get("source_label") or "public_market"),
        "prev_close": float(item.get("prev_close", 0.0) or 0.0),
    }


def _cloud_collector_quote_last(symbol: str) -> Optional[dict[str, Any]]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    data = _cloud_collector_get_json(
        "/internal/longport/quote",
        {"symbol": sym},
        timeout=min(LONGPORT_GATEWAY_TIMEOUT_SECONDS, 8.0),
    )
    if not isinstance(data, dict) or not bool(data.get("available")):
        return None
    last = _positive_float(data.get("last")) or _positive_float(data.get("last_done"))
    if last is None:
        return None
    prev = _positive_float(data.get("prev_close"))
    out = dict(data)
    out["symbol"] = sym
    out["available"] = True
    out["last"] = last
    if prev is not None:
        out["prev_close"] = prev
    out["source"] = str(out.get("source") or "qqq_cloud_collector")
    out["cloud_quote_fallback"] = True
    return out


def _quote_fallback_last(symbol: str) -> Optional[dict[str, Any]]:
    cloud_q = _cloud_collector_quote_last(symbol)
    if cloud_q is not None and not _broker_quote_looks_stale_for_session(
        symbol,
        cloud_q.get("last"),
        cloud_q.get("prev_close"),
        cloud_q.get("price_type"),
    ):
        return cloud_q
    return _public_market_quote_last(symbol) or cloud_q


def _fetch_cloud_collector_bars(symbol: str, days: int, kline: BacktestKline | str = "1d") -> list[Bar]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    data = _cloud_collector_get_json(
        "/internal/longport/history-bars",
        {"symbol": sym, "days": max(1, int(days or 1)), "kline": str(kline), "fresh": "false"},
        timeout=max(LONGPORT_GATEWAY_TIMEOUT_SECONDS, 20.0),
    )
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or not items:
        return []
    return _history_json_items_to_bars(items)


def _is_fosun_context(qctx: Any) -> bool:
    return qctx.__class__.__name__ == "FosunContexts" or hasattr(qctx, "client") and hasattr(qctx, "sub_account_id")


def _owner_default_broker_provider(owner_id: str | None = None) -> str:
    try:
        owner_id = _effective_market_owner_id(owner_id)
        aid = ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id)
        rec = ACCOUNT_REGISTRY.get_account_record(aid, owner_id=owner_id)
        return str(getattr(rec, "broker_provider", "") or "").strip().lower()
    except Exception:
        return ""


_MARKET_RESERVED_OWNER_IDS = frozenset(
    {"", "admin", "root", "system", "__system__", "null", "undefined", "persist_user"}
)


def _effective_market_owner_id(owner_id: str | None = None) -> str | None:
    """Keep market-data reads out of stale system/persist_user account contexts."""
    requested = str(owner_id or "").strip().lower()
    if requested not in _MARKET_RESERVED_OWNER_IDS:
        return requested
    for candidate in (
        os.getenv("LOCAL_AGENT_OWNER_ID"),
        os.getenv("AUTO_TRADER_OWNER_ID"),
        os.getenv("X_MT_LOCAL_OWNER"),
    ):
        resolved = str(candidate or "").strip().lower()
        if resolved not in _MARKET_RESERVED_OWNER_IDS:
            return resolved
    return None


def _fetch_fosun_push_minute_bars(
    *,
    symbol: str,
    days: int,
    owner_id: str | None,
    qctx: Any | None = None,
    wait_seconds: float = 0.0,
) -> tuple[list[Bar], dict[str, Any]]:
    owner_id = _effective_market_owner_id(owner_id)
    sym = str(symbol or "").strip().upper()
    if sym != "QQQ.US":
        return [], {"enabled": False, "reason": "unsupported_symbol"}
    provider = _owner_default_broker_provider(owner_id)
    if provider not in {"fosun", "fosunwealth"}:
        return [], {"enabled": False, "reason": "not_fosun_default_account", "broker_provider": provider or None}
    if qctx is None:
        qctx, _ = ensure_contexts(owner_id=owner_id)
    if not _is_fosun_context(qctx):
        return [], {"enabled": False, "reason": "not_fosun_context"}
    cache = get_fosun_push_minute_cache()
    account_key = str(owner_id or "__system__")
    client = getattr(qctx, "client", None)
    if client is None:
        return [], {"enabled": False, "reason": "missing_fosun_client"}
    sub_account_id = str(getattr(qctx, "sub_account_id", "") or "").strip()
    if sub_account_id:
        account_key = f"{account_key}:{sub_account_id}"
    status = cache.ensure_subscription(client=client, account_key=account_key, symbol=sym)
    if not cache.get_bars(sym, days=1):
        try:
            seed_resp = client.market.min("usQQQ", count=500)
            cache.seed_minute_payload(symbol=sym, payload=seed_resp, topic="rest_min_seed")
        except Exception as exc:
            status = {**status, "seed_error": str(exc)}
    bars = cache.get_bars(sym, days=max(1, min(3, int(days or 1))), wait_seconds=wait_seconds)
    status = {**status, **cache.status(account_key=account_key, symbol=sym)}
    return bars, status


def _merge_fosun_push_today_bars_if_available(
    *,
    symbol: str,
    kline: BacktestKline | str,
    days: int,
    owner_id: str | None,
    base_bars: list[Bar],
    qctx: Any | None = None,
    wait_seconds: float = 0.0,
) -> tuple[list[Bar], dict[str, Any]]:
    if str(kline or "").strip().lower() != "1m":
        return base_bars, {"enabled": False, "reason": "unsupported_kline"}
    try:
        push_bars, status = _fetch_fosun_push_minute_bars(
            symbol=symbol,
            days=days,
            owner_id=owner_id,
            qctx=qctx,
            wait_seconds=wait_seconds,
        )
    except Exception as exc:
        return base_bars, {"enabled": True, "error": str(exc)}
    if not push_bars:
        return base_bars, status
    merged = _dedupe_merge_bars(base_bars, push_bars)
    out_status = dict(status)
    out_status["bar_count"] = len(push_bars)
    out_status["merged_count"] = len(merged)
    return merged, out_status


def _fetch_bars_from_quote_context(
    quote_ctx: Any,
    symbol: str,
    days: int,
    kline: BacktestKline | str = "1d",
) -> list[Bar]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    end_date = date.today()
    start_date = end_date - timedelta(days=max(1, int(days)))
    period = _resolve_period(kline)
    candles = broker_service.get_history_candlesticks_by_date(
        quote_ctx,
        symbol=sym,
        period=period,
        adjust_type=AdjustType.ForwardAdjust,
        start=start_date,
        end=end_date,
        trade_sessions=TradeSessions.All,
    )
    return [
        Bar(
            date=_coerce_longport_history_timestamp(c.timestamp),
            open=float(c.open),
            high=float(c.high),
            low=float(c.low),
            close=float(c.close),
            volume=float(c.volume),
        )
        for c in candles
    ]


def _fetch_bars_from_configured_market_data_account(
    symbol: str,
    days: int,
    kline: BacktestKline | str,
    *,
    owner_id: str | None,
    calendar_start: date | None = None,
) -> list[Bar] | None:
    try:
        from api.services.account_routing import MARKET_DATA_LONGBRIDGE, MARKET_DATA_PUBLIC, resolve_account_routing

        route = resolve_account_routing(owner_id, root=Path(ROOT))
    except Exception:
        return None

    if route.market_data_account == MARKET_DATA_PUBLIC:
        return _fetch_public_market_bars(str(symbol).strip().upper(), int(days), kline)
    if route.market_data_account == "execution":
        return None
    if route.market_data_account == MARKET_DATA_LONGBRIDGE:
        try:
            from api.services.global_market_fallback import get_global_longbridge_quote_context

            info = get_global_longbridge_quote_context(owner_id)
            if info is None:
                return []
            if calendar_start is not None and _estimate_bars_upper_bound_calendar(days, str(kline)) > 1000:
                with longport_history_priority(PRIORITY_LOW):
                    return _fetch_bars_paginated(
                        symbol, 0, kline, quote_ctx=info.quote_ctx, start_date=calendar_start,
                        owner_id=owner_id,
                    )
            return _fetch_bars_from_quote_context(info.quote_ctx, symbol, days, kline)
        except Exception:
            return []
    try:
        qctx, _ = ensure_contexts(
            account_id=route.market_data_account,
            owner_id=owner_id,
            allow_manual_reconnect=True,
        )
        if calendar_start is not None and _estimate_bars_upper_bound_calendar(days, str(kline)) > 1000:
            with longport_history_priority(PRIORITY_LOW):
                return _fetch_bars_paginated(
                    symbol, 0, kline, quote_ctx=qctx, start_date=calendar_start,
                    owner_id=owner_id,
                )
        return _fetch_bars_from_quote_context(qctx, symbol, days, kline)
    except Exception:
        return []


def _fetch_bars(
    symbol: str,
    days: int,
    kline: BacktestKline = "1d",
    *,
    owner_id: str | None = None,
    account_id: str | None = None,
) -> list[Bar]:
    """获取K线数据（单次请求，最多1000根）"""
    owner_id = _effective_market_owner_id(owner_id)
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    configured_market_bars = _fetch_bars_from_configured_market_data_account(
        sym,
        days,
        kline,
        owner_id=owner_id,
    )
    if configured_market_bars is not None:
        return configured_market_bars
    if account_id is None:
        try:
            from api.services.account_routing import resolve_account_routing

            route = resolve_account_routing(owner_id, root=Path(ROOT))
            if route.market_data_account == "execution":
                account_id = route.execution_account_id
        except Exception:
            pass
    cache_mode = f"single:{str(account_id or 'default').strip().lower()}"
    cache_key = _longport_bars_mem_cache_key(cache_mode, sym, int(days), str(kline))
    cached = _longport_bars_mem_cache_get(cache_key)
    if cached is not None:
        return cached
    if _is_symbol_marked_invalid(sym):
        return _fetch_public_market_bars(sym, int(days), kline)
    inflight_ev, inflight_owner = _longport_bars_inflight_enter(cache_key)
    if not inflight_owner:
        bars, err = _longport_bars_inflight_await(cache_key, inflight_ev, timeout_seconds=25.0)
        if bars is not None:
            if bars:
                _longport_bars_mem_cache_put(cache_key, bars)
            if err:
                raise RuntimeError(err)
            return bars
    try:
        gw = _gateway_get_json(
            "/internal/longport/history-bars",
            {
                "symbol": sym,
                "days": int(days),
                "kline": str(kline),
                **_history_priority_query(),
                **({"account_id": account_id} if account_id else {}),
            },
            timeout=max(LONGPORT_GATEWAY_TIMEOUT_SECONDS, 20.0),
        )
        items = gw.get("items") if isinstance(gw, dict) else None
        if isinstance(items, list) and items:
            out = _history_json_items_to_bars(items)
            if out:
                _longport_bars_mem_cache_put(cache_key, out)
                if inflight_owner:
                    _longport_bars_inflight_resolve(cache_key, bars=out)
                return out

        acquired = acquire_history_slot(timeout=20.0)
        if not acquired:
            raise RuntimeError("longport_history_queue_busy")
        try:
            try:
                qctx, _ = ensure_contexts(account_id=account_id, owner_id=owner_id)
            except Exception as e:
                if _is_longport_connect_error(e):
                    throttled_reset_contexts(lambda: reset_contexts(owner_id=owner_id), _RUNTIME_STATE)
                    public_bars = _resolve_empty_bars_with_public_fallback(
                        cache_key=cache_key,
                        inflight_owner=inflight_owner,
                        symbol=sym,
                        days=int(days),
                        kline=kline,
                    )
                    if public_bars:
                        return public_bars
                    if inflight_owner:
                        _longport_bars_inflight_resolve(cache_key, bars=[])
                    return []
                raise
            end_date = date.today()
            start_date = end_date - timedelta(days=days)
            period = _resolve_period(kline)
            try:
                candles = broker_service.get_history_candlesticks_by_date(
                    qctx,
                    symbol=sym,
                    period=period,
                    adjust_type=AdjustType.ForwardAdjust,
                    start=start_date,
                    end=end_date,
                    trade_sessions=TradeSessions.All,
                )
            except Exception as e:
                if _is_invalid_symbol_error(e):
                    _mark_invalid_symbol(sym, str(e))
                    if inflight_owner:
                        _longport_bars_inflight_resolve(cache_key, bars=[])
                    return []
                raise
        finally:
            release_history_slot()
        out = [
            Bar(
                date=_coerce_longport_history_timestamp(c.timestamp),
                open=float(c.open),
                high=float(c.high),
                low=float(c.low),
                close=float(c.close),
                volume=float(c.volume),
            )
            for c in candles
        ]
        if not out:
            public_bars = _resolve_empty_bars_with_public_fallback(
                cache_key=cache_key,
                inflight_owner=inflight_owner,
                symbol=sym,
                days=int(days),
                kline=kline,
            )
            if public_bars:
                return public_bars
        _longport_bars_mem_cache_put(cache_key, out)
        if inflight_owner:
            _longport_bars_inflight_resolve(cache_key, bars=out)
        return out
    except Exception as e:
        public_bars = _resolve_empty_bars_with_public_fallback(
            cache_key=cache_key,
            inflight_owner=inflight_owner,
            symbol=sym,
            days=int(days),
            kline=kline,
        )
        if public_bars:
            return public_bars
        if inflight_owner:
            _longport_bars_inflight_resolve(cache_key, error=str(e))
        raise


def _fetch_bars_paginated(
    symbol: str,
    periods: int,
    kline: BacktestKline | str = "1d",
    *,
    owner_id: str | None = None,
    account_id: str | None = None,
    quote_ctx: Any | None = None,
    start_date: date | None = None,
) -> list[Bar]:
    """分页获取K线数据，支持超过1000根
    
    通过多次请求获取历史数据，每次请求1000根，然后合并结果。
    使用日期范围分页：先获取最近的数据，然后根据最早日期继续往前获取。
    """
    import logging
    logger = logging.getLogger(__name__)

    owner_id = _effective_market_owner_id(owner_id)
    
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    if _is_symbol_marked_invalid(sym):
        fallback_days = max(30, (date.today() - start_date).days) if start_date is not None else max(30, periods * 2)
        return _fetch_public_market_bars(sym, fallback_days, kline, limit=periods)

    MAX_CANDLES_PER_REQUEST = 1000

    if quote_ctx is not None:
        qctx = quote_ctx
    else:
        try:
            qctx, _ = ensure_contexts(account_id=account_id, owner_id=owner_id)
        except Exception as e:
            if _is_longport_connect_error(e):
                logger.warning("分页获取K线上下文初始化失败: symbol=%s error=%s", sym, e)
                throttled_reset_contexts(lambda: reset_contexts(owner_id=owner_id), _RUNTIME_STATE)
                return _fetch_public_market_bars(sym, max(30, periods * 2), kline, limit=periods)
            raise
    period = _resolve_period(kline)
    all_bars: list[Bar] = []
    
    # 计算每次请求需要覆盖的天数（估算）
    minutes_per_candle = _kline_to_minutes(kline)
    candles_per_request = min(MAX_CANDLES_PER_REQUEST, periods) if start_date is None else MAX_CANDLES_PER_REQUEST
    days_per_request = int((candles_per_request * minutes_per_candle / (60 * 24)) * 1.5) + 1
    days_per_request = max(1, days_per_request)  # 至少1天
    
    current_end_date = date.today()
    remaining_periods = periods
    empty_windows = 0
    max_empty_windows = 3
    no_progress_windows = 0
    max_no_progress_windows = 3
    overlap_retry_date: date | None = None
    terminal_error: Exception | None = None
    
    while True:
        if start_date is not None:
            if current_end_date < start_date:
                break
        elif remaining_periods <= 0 or len(all_bars) >= periods:
            break
        current_start_date = current_end_date - timedelta(days=days_per_request)
        
        try:
            retry_after: float | None = None
            for attempt in range(3):
                acquired = acquire_history_slot(timeout=20.0)
                if not acquired:
                    if attempt == 2:
                        raise RuntimeError("longport_history_queue_busy")
                    continue
                try:
                    candles = broker_service.get_history_candlesticks_by_date(
                        qctx,
                        symbol=sym,
                        period=period,
                        adjust_type=AdjustType.ForwardAdjust,
                        start=current_start_date,
                        end=current_end_date,
                        trade_sessions=TradeSessions.All,
                    )
                    break
                except Exception as exc:
                    if not is_broker_rate_limited(exc):
                        raise
                    if attempt == 2:
                        raise
                    retry_after = broker_rate_limit_retry_after(exc)
                finally:
                    release_history_slot()
                time.sleep(retry_after if retry_after is not None else 0.5 * (2 ** attempt))
            
            if not candles:
                empty_windows += 1
                logger.info(
                    "分页获取K线空窗口: symbol=%s window=%s~%s (%s/%s)",
                    sym,
                    current_start_date,
                    current_end_date,
                    empty_windows,
                    max_empty_windows,
                )
                current_end_date = current_start_date - timedelta(days=1)
                days_per_request = min(_MAX_CALENDAR_DAYS_SINGLE_FETCH, int(days_per_request * 1.5) + 1)
                if empty_windows >= max_empty_windows:
                    break
                continue
            empty_windows = 0
            
            # 转换为 Bar（保留完整时间戳，分钟/小时 K 同日多根不合并）
            bars = [
                Bar(
                    date=_coerce_longport_history_timestamp(c.timestamp),
                    open=float(c.open),
                    high=float(c.high),
                    low=float(c.low),
                    close=float(c.close),
                    volume=float(c.volume),
                )
                for c in candles
            ]
            
            # 去重并合并（按完整 bar 时间，避免仅用日历日）
            existing_ts = {b.date for b in all_bars}
            new_bars = [b for b in bars if b.date not in existing_ts]
            for b in new_bars:
                existing_ts.add(b.date)
            all_bars.extend(new_bars)
            
            all_bars.sort(key=lambda x: x.date)
            
            logger.info(f"分页获取: symbol={sym} 已获取 {len(all_bars)}/{periods} 根K线, 本次 {len(new_bars)} 根")
            
            # A multi-day 1m request can hit the provider's 1,000-bar cap in
            # the middle of its earliest trading day.  Re-query that end date
            # once before moving backwards, otherwise its earlier RTH minutes
            # are skipped forever (for example only 15:20-15:59 is retained).
            if bars:
                earliest_cal = min(_bar_et_datetime(b).date() for b in bars)
                if _intraday_page_needs_overlap_retry(kline, bars) and overlap_retry_date != earliest_cal:
                    current_end_date = earliest_cal
                    overlap_retry_date = earliest_cal
                    logger.info(
                        "kline pagination: retry truncated earliest RTH day symbol=%s day=%s",
                        sym,
                        earliest_cal,
                    )
                else:
                    current_end_date = earliest_cal - timedelta(days=1)
                    overlap_retry_date = None
            else:
                break
            
            remaining_periods = periods - len(all_bars)

            # 小周期（如 4h）在自然日窗口中本就可能 <500 根，不能据此提前停止。
            # 仅在连续无新增时停止，避免误判截断同时防止异常循环。
            if len(new_bars) == 0 and remaining_periods > 0:
                no_progress_windows += 1
                logger.info(
                    "分页获取K线无新增: symbol=%s (%s/%s)",
                    sym,
                    no_progress_windows,
                    max_no_progress_windows,
                )
                if no_progress_windows >= max_no_progress_windows:
                    break
            else:
                no_progress_windows = 0
                
        except Exception as e:
            if _is_invalid_symbol_error(e):
                _mark_invalid_symbol(sym, str(e))
                logger.warning("分页获取K线跳过无效标的: symbol=%s error=%s", sym, e)
                return []
            logger.warning("分页获取K线数据失败: symbol=%s error=%s", sym, e)
            terminal_error = e
            break
    
    # 只返回最近的 periods 根
    if start_date is not None:
        all_bars = _filter_bars_calendar_window(all_bars, start_date)
        if terminal_error is not None and all_bars and not _bars_cover_calendar_start(all_bars, start_date):
            raise RuntimeError(
                f"kline_pagination_incomplete: calendar window start {start_date.isoformat()} not covered"
            ) from terminal_error
    elif len(all_bars) > periods:
        all_bars = all_bars[-periods:]
    if terminal_error is not None and start_date is None and all_bars and len(all_bars) < periods:
        raise RuntimeError(
            f"kline_pagination_incomplete: received {len(all_bars)} of {periods} bars"
        ) from terminal_error
    if not all_bars:
        fallback_days = max(30, (date.today() - start_date).days) if start_date is not None else max(30, periods * 2)
        all_bars = _fetch_public_market_bars(sym, fallback_days, kline, limit=periods)
    
    logger.info(f"分页获取完成: symbol={sym} 共 {len(all_bars)} 根K线")
    return all_bars


def _bar_et_datetime(bar: Bar) -> datetime:
    dt = bar.date if isinstance(bar.date, datetime) else coerce_bar_datetime(bar.date)
    if not isinstance(dt, datetime):
        raise ValueError("invalid bar timestamp")
    return dt.astimezone(_ET) if dt.tzinfo else dt.replace(tzinfo=timezone.utc).astimezone(_ET)


def _coerce_longport_history_timestamp(raw: Any) -> datetime:
    """Convert Longbridge SDK history timestamps from broker UTC+8 wall clock to UTC."""
    if isinstance(raw, datetime):
        parsed = raw
    else:
        parsed = datetime.fromisoformat(str(raw or "").strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_QUOTE_TS_SOURCE_TZ)
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _partial_intraday_rth_days(bars: list[Bar]) -> list[date]:
    by_day: dict[date, set[datetime]] = {}
    for bar in bars:
        try:
            local = _bar_et_datetime(bar)
        except Exception:
            continue
        if (local.hour, local.minute) < (9, 30) or (local.hour, local.minute) >= (16, 0):
            continue
        by_day.setdefault(local.date(), set()).add(local.replace(second=0, microsecond=0))
    return sorted(day for day, minutes in by_day.items() if 0 < len(minutes) < 360)


def _repair_partial_intraday_rth_days(
    symbol: str,
    kline: BacktestKline | str,
    bars: list[Bar],
    *,
    owner_id: str | None = None,
    account_id: str | None = None,
) -> list[Bar]:
    """Repair a few closed RTH days that were truncated by an All-session page."""
    if str(kline or "").strip().lower() != "1m" or not bars:
        return bars
    closed_before = datetime.now(timezone.utc).astimezone(_ET).date()
    repair_days = [day for day in _partial_intraday_rth_days(bars) if day < closed_before][-3:]
    if not repair_days:
        return bars

    logger = logging.getLogger(__name__)
    merged: dict[datetime, Bar] = {bar.date: bar for bar in bars}
    try:
        qctx, _ = ensure_contexts(
            account_id=account_id,
            owner_id=owner_id,
            allow_manual_reconnect=True,
        )
    except Exception as exc:
        logger.warning("kline RTH repair context unavailable symbol=%s: %s", symbol, exc)
        return bars
    for session_day in repair_days:
        try:
            if not acquire_history_slot(timeout=20.0):
                logger.warning("kline RTH repair queue busy symbol=%s day=%s", symbol, session_day)
                continue
            try:
                candles = broker_service.get_history_candlesticks_by_date(
                    qctx,
                    symbol=symbol,
                    period=_resolve_period("1m"),
                    adjust_type=AdjustType.ForwardAdjust,
                    start=session_day,
                    end=session_day,
                    trade_sessions=TradeSessions.Intraday,
                )
            finally:
                release_history_slot()
            recovered = [
                Bar(
                    date=_coerce_longport_history_timestamp(c.timestamp),
                    open=float(c.open),
                    high=float(c.high),
                    low=float(c.low),
                    close=float(c.close),
                    volume=float(c.volume),
                )
                for c in candles
            ]
            recovered_count = sum(
                1
                for bar in recovered
                if _bar_et_datetime(bar).date() == session_day
                and (9, 30) <= (_bar_et_datetime(bar).hour, _bar_et_datetime(bar).minute) < (16, 0)
            )
            if recovered_count < 360:
                logger.warning(
                    "kline RTH repair incomplete symbol=%s day=%s bars=%s",
                    symbol,
                    session_day,
                    recovered_count,
                )
                continue
            for bar in recovered:
                merged[bar.date] = bar
            logger.info("kline RTH repair completed symbol=%s day=%s bars=%s", symbol, session_day, recovered_count)
        except Exception as exc:
            logger.warning("kline RTH repair failed symbol=%s day=%s: %s", symbol, session_day, exc)
    out = list(merged.values())
    out.sort(key=lambda bar: bar.date)
    return out


def _intraday_page_needs_overlap_retry(kline: BacktestKline | str, bars: list[Bar]) -> bool:
    """Detect a provider-capped page whose earliest RTH day is only partial."""
    if str(kline or "").strip().lower() != "1m" or not bars:
        return False
    earliest_day = min(_bar_et_datetime(bar).date() for bar in bars)
    rth_minutes: set[datetime] = set()
    for bar in bars:
        try:
            local = _bar_et_datetime(bar)
        except Exception:
            continue
        if local.date() != earliest_day:
            continue
        if (local.hour, local.minute) >= (9, 30) and (local.hour, local.minute) < (16, 0):
            rth_minutes.add(local)
    # Do not retry calendar-only/weekend pages.  360 permits small provider
    # delays while still identifying a capped partial regular session.
    if 0 < len(rth_minutes) < 360:
        return True
    # A capped page can contain only the tail of the earliest day in the
    # extended session (for example 16:10-19:59 ET), leaving zero RTH bars.
    if len(bars) >= 999:
        earliest = min((_bar_et_datetime(bar) for bar in bars), default=None)
        if earliest is not None and (earliest.hour, earliest.minute) > (4, 5):
            return True
    return False


def _fetch_bars_by_periods(
    symbol: str,
    periods: int,
    kline: BacktestKline = "1d",
    *,
    owner_id: str | None = None,
    account_id: str | None = None,
) -> list[Bar]:
    """根据周期数获取K线数据
    
    如果周期数 <= 1000，使用单次请求
    如果周期数 > 1000，使用分页请求
    """
    MAX_CANDLES_PER_REQUEST = 1000
    owner_id = _effective_market_owner_id(owner_id)
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    if _is_symbol_marked_invalid(sym):
        return _fetch_public_market_bars(sym, max(30, periods * 2), kline, limit=periods)
    
    if periods <= MAX_CANDLES_PER_REQUEST:
        minutes_per_candle = _kline_to_minutes(kline)
        total_minutes = periods * minutes_per_candle
        days_needed = int((total_minutes / (60 * 24)) * 1.2) + 1
        days_needed = max(30, min(_MAX_CALENDAR_DAYS_SINGLE_FETCH, days_needed))

        bars = _fetch_bars(sym, days_needed, kline, owner_id=owner_id, account_id=account_id)
        if len(bars) > periods:
            bars = bars[-periods:]
        # 单次窗口仍不足（缓存/API 截断等）时自动走分页补齐
        if len(bars) < periods:
            return _fetch_bars_paginated(sym, periods, kline, owner_id=owner_id, account_id=account_id)
        return bars
    else:
        # 需要分页获取
        return _fetch_bars_paginated(sym, periods, kline, owner_id=owner_id, account_id=account_id)


def _build_ml_probability_map(
    bars: list[Bar],
    model_type: str = "logreg",
    horizon_days: int = 5,
    transaction_cost_bps: float = 0.0,
    train_ratio: float = 0.7,
    walk_forward_windows: int = 4,
) -> tuple[dict[str, float], dict[str, Any]]:
    """基于历史K线训练分类器，返回 date -> up_probability 与 walk-forward 摘要。"""
    if len(bars) < 100:
        return {}, {"enabled": True, "reason": "insufficient_bars", "bars": len(bars)}
    df = build_ml_feature_frame(
        bars,
        horizon_days=horizon_days,
        transaction_cost_bps=transaction_cost_bps,
    )
    if df is None:
        return {}, {"enabled": True, "reason": "feature_frame_unavailable"}
    if len(df) < 80:
        return {}, {"enabled": True, "reason": "insufficient_samples", "samples": len(df)}

    feature_cols = FEATURE_COLUMNS
    X = df[feature_cols].astype(float).values
    y = df["label"].astype(int).values

    if len(set(y.tolist())) < 2:
        return {}, {"enabled": True, "reason": "single_class_labels", "samples": len(df)}

    wf_probs, wf_summary = walk_forward_probability_map(
        df=df,
        model_type=model_type,
        train_ratio=train_ratio,
        min_train_size=60,
        test_window=20,
        max_windows=walk_forward_windows,
    )

    model = create_ml_classifier(model_type)
    model.fit(X, y)
    probs = model.predict_proba(X)[:, 1]
    base_map = {str(df.iloc[i]["date"]): float(probs[i]) for i in range(len(df))}
    base_map.update(wf_probs)
    return base_map, wf_summary


_ET = ZoneInfo("America/New_York")
_QUOTE_TS_SOURCE_TZ = ZoneInfo(os.getenv("QUOTE_TS_SOURCE_TZ", "Asia/Shanghai"))


def _as_et_datetime(raw: Any) -> Optional[datetime]:
    """Convert various timestamp forms to America/New_York datetime."""
    if raw is None:
        return None
    dt: Optional[datetime] = None
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except Exception:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        # LongPort often returns naive timestamps in broker-side local timezone (commonly UTC+8).
        dt = dt.replace(tzinfo=_QUOTE_TS_SOURCE_TZ)
    return dt.astimezone(_ET)


def _extract_quote_timestamp(quote_obj: Any) -> Optional[datetime]:
    for attr in ("quote_timestamp", "timestamp", "trade_timestamp", "updated_at", "as_of", "time"):
        raw = quote_obj.get(attr) if isinstance(quote_obj, dict) else getattr(quote_obj, attr, None)
        dt = _as_et_datetime(raw)
        if dt is not None:
            return dt
    return None


def _quote_object_for_price_type(q: Any, price_type: str) -> Any:
    return {
        "盘前": getattr(q, "pre_market_quote", None),
        "盘后": getattr(q, "post_market_quote", None),
        "夜盘": getattr(q, "overnight_quote", None),
        "盘中": q,
    }.get(str(price_type or ""), q)


def _is_fresh_for_session(kind: str, quote_ts_et: Optional[datetime], now_et: datetime) -> bool:
    if quote_ts_et is None:
        return False

    today = now_et.date()
    t = quote_ts_et.timetz().replace(tzinfo=None)

    if kind == "盘前":
        return quote_ts_et.date() == today and dt_time(4, 0) <= t < dt_time(9, 30)
    if kind == "盘中":
        return quote_ts_et.date() == today and dt_time(9, 30) <= t < dt_time(16, 0)
    if kind == "盘后":
        return quote_ts_et.date() == today and dt_time(16, 0) <= t < dt_time(20, 0)
    if kind == "夜盘":
        now_t = now_et.timetz().replace(tzinfo=None)
        if now_t < dt_time(4, 0):
            start = datetime.combine(today - timedelta(days=1), dt_time(20, 0), tzinfo=_ET)
            end = datetime.combine(today, dt_time(4, 0), tzinfo=_ET)
        else:
            start = datetime.combine(today, dt_time(20, 0), tzinfo=_ET)
            end = datetime.combine(today + timedelta(days=1), dt_time(4, 0), tzinfo=_ET)
        return start <= quote_ts_et < end
    return False


def _session_kind_et(now_et: datetime) -> str:
    t = now_et.timetz().replace(tzinfo=None)
    if dt_time(4, 0) <= t < dt_time(9, 30):
        return "盘前"
    if dt_time(9, 30) <= t < dt_time(16, 0):
        return "盘中"
    if dt_time(16, 0) <= t < dt_time(20, 0):
        return "盘后"
    return "夜盘"


def _is_us_symbol(symbol: str) -> bool:
    return str(symbol or "").strip().upper().endswith(".US")


def _assert_us_order_session_allowed(symbol: str) -> None:
    """US orders are allowed in pre/regular/post market, but blocked overnight."""
    if not _is_us_symbol(symbol):
        return
    now_et = datetime.now(timezone.utc).astimezone(_ET)
    session = _session_kind_et(now_et)
    if session == "夜盘":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "us_overnight_order_blocked",
                "message": "美股夜盘时段禁止提交订单，仅允许盘前/盘中/盘后下单。",
                "symbol": symbol,
                "session_et": session,
                "now_et": now_et.isoformat(),
            },
        )


def _get_realtime_price(q) -> tuple[float, str]:
    """按美东时段优先取价，并校验时间戳新鲜度。"""
    now_et = datetime.now(timezone.utc).astimezone(_ET)
    session = _session_kind_et(now_et)

    candidates: dict[str, Any] = {
        "盘前": getattr(q, "pre_market_quote", None),
        "盘后": getattr(q, "post_market_quote", None),
        "夜盘": getattr(q, "overnight_quote", None),
        "盘中": q,
    }

    preferred_order = {
        "盘前": ["盘前", "盘中", "夜盘", "盘后"],
        "盘中": ["盘中", "盘前", "盘后", "夜盘"],
        "盘后": ["盘后", "盘中", "夜盘", "盘前"],
        "夜盘": ["夜盘", "盘后", "盘中", "盘前"],
    }[session]

    # First pass: strictly require timestamp freshness for session-specific quotes.
    for kind in preferred_order:
        obj = candidates.get(kind)
        if not obj or not getattr(obj, "last_done", None):
            continue
        if kind == "盘中":
            return float(obj.last_done), kind
        ts = _extract_quote_timestamp(obj)
        if _is_fresh_for_session(kind, ts, now_et):
            return float(obj.last_done), kind

    # Second pass: fallback to any available price to avoid returning zero.
    for kind in preferred_order:
        obj = candidates.get(kind)
        if obj and getattr(obj, "last_done", None):
            return float(obj.last_done), kind

    return float(q.last_done), "盘中"


def _quote_payload_from_fallback(symbol: str, fallback: dict[str, Any] | None, reason: str = "") -> dict[str, Any] | None:
    if not isinstance(fallback, dict):
        return None
    last = _positive_float(fallback.get("last")) or _positive_float(fallback.get("last_done"))
    if last is None:
        return None
    prev = _positive_float(fallback.get("prev_close"))
    chg = ((last - prev) / prev * 100.0) if prev else _positive_float(fallback.get("change_pct")) or 0.0
    out = dict(fallback)
    out.update(
        {
            "symbol": str(symbol or "").strip().upper(),
            "available": True,
            "last": float(last),
            "change_pct": round(float(chg), 2),
            "price_type": str(fallback.get("price_type") or fallback.get("source") or "quote_fallback"),
            "source": str(fallback.get("source") or "quote_fallback"),
            "quote_fallback": True,
        }
    )
    if prev is not None:
        out["prev_close"] = float(prev)
    quote_ts = _extract_quote_timestamp(fallback)
    if quote_ts is not None:
        out["quote_timestamp"] = quote_ts.isoformat()
        out["quote_age_seconds"] = round(
            max(0.0, (datetime.now(timezone.utc).astimezone(_ET) - quote_ts).total_seconds()),
            3,
        )
    if reason:
        out["quote_fallback_reason"] = reason
    return out


def _quote_object_positive(v: Any) -> float | None:
    n = _positive_float(v)
    return float(n) if n is not None and n > 0 else None


def _first_quote_attr(q: Any, *names: str) -> float | None:
    for name in names:
        if isinstance(q, dict):
            v = _quote_object_positive(q.get(name))
        else:
            v = _quote_object_positive(getattr(q, name, None))
        if v is not None:
            return v
    raw = getattr(q, "raw", None)
    if isinstance(raw, dict):
        for name in names:
            v = _quote_object_positive(raw.get(name))
            if v is not None:
                return v
    return None


def _option_quote_payload_from_row(symbol: str, q: Any, *, source: str) -> dict[str, Any] | None:
    last = _first_quote_attr(q, "last_done", "last", "price", "latestClose", "latestClosePrice")
    bid = _first_quote_attr(q, "bid_price", "best_bid", "bid", "bidPrice")
    ask = _first_quote_attr(q, "ask_price", "best_ask", "ask", "askPrice")
    if last is None and bid is not None and ask is not None:
        last = round((bid + ask) / 2.0, 6)
    if last is None:
        return None
    prev = _first_quote_attr(q, "prev_close", "pClose", "previous_close")
    chg = ((last - prev) / prev * 100.0) if prev else 0.0
    out: dict[str, Any] = {
        "symbol": str(symbol or "").strip().upper(),
        "available": True,
        "last": float(last),
        "change_pct": round(float(chg), 2),
        "price_type": "option_quote",
        "source": source,
    }
    if prev is not None:
        out["prev_close"] = float(prev)
    if bid is not None:
        out["bid"] = float(bid)
        out["bid_price"] = float(bid)
    if ask is not None:
        out["ask"] = float(ask)
        out["ask_price"] = float(ask)
    ts = getattr(q, "timestamp", None)
    if ts:
        out["timestamp"] = ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
    return out


def _global_longbridge_option_quote_payload(
    symbol: str,
    *,
    owner_id: str | None,
    reason: str,
) -> dict[str, Any] | None:
    # Never substitute a Longbridge quote for an explicitly selected Futu or
    # another broker account when the adapter connection is unavailable.
    try:
        if owner_id:
            rec = ACCOUNT_REGISTRY.get_account_record(owner_id=owner_id)
            provider = str(getattr(rec, "broker_provider", "") or "").strip().lower()
        else:
            provider = str(ACTIVE_BROKER_ID or "").strip().lower()
        if provider and provider not in {"longbridge", "longport"}:
            return None
    except Exception:
        pass
    sym = str(symbol or "").strip().upper()
    if not _is_us_option_symbol(sym):
        return None
    try:
        info = get_global_longbridge_quote_context(owner_id)
    except Exception:
        info = None
    if info is None:
        return None
    rows: list[Any] = []
    try:
        rows = broker_service.get_option_quotes(info.quote_ctx, [sym])
    except Exception:
        rows = []
    if not rows:
        try:
            rows = broker_get_quotes(info.quote_ctx, [sym])
        except Exception:
            rows = []
    if not rows:
        return None
    payload = _option_quote_payload_from_row(sym, rows[0], source="longbridge_global_option_quote_fallback")
    if payload is None:
        return None
    payload["quote_fallback"] = True
    payload["quote_fallback_reason"] = reason
    payload["fallback_credentials_source"] = info.source
    return payload


def _broker_quote_looks_stale_for_session(symbol: str, last: Any, prev: Any, price_type: Any) -> bool:
    # Extended-session labels and the corresponding freshness rules are specific
    # to US quotes. Applying them to HK/CN/SG regular-session quotes causes valid
    # daytime prices to be replaced while the US market is closed.
    if not _is_us_symbol(symbol):
        return False
    last_f = _positive_float(last)
    prev_f = _positive_float(prev)
    if last_f is None or prev_f is None:
        return False
    pt = str(price_type or "").strip().lower()
    if pt in {"pre", "post", "overnight", "pre_market", "post_market", "盘前", "盘后", "夜盘", "хЬча", "хЬеЛ", "рѕЬтљ"}:
        return False
    session = _session_kind_et(datetime.now(timezone.utc).astimezone(_ET))
    if session in {"鐩樹腑", "盘中", "regular", "rth", "ХЬжа"}:
        return False
    if str(price_type or "").strip():
        return True
    return abs(last_f - prev_f) <= max(prev_f * 0.00005, 0.01)


def _quote_last(symbol: str, *, allow_public: bool = False, owner_id: str | None = None) -> Optional[dict[str, Any]]:
    """获取最新实时价格（支持盘前盘后夜盘）"""
    normalized_owner = _effective_market_owner_id(owner_id)
    try:
        from api.services.account_routing import MARKET_DATA_LONGBRIDGE, MARKET_DATA_PUBLIC, resolve_account_routing

        route = resolve_account_routing(normalized_owner, root=Path(ROOT))
    except Exception:
        route = None

    if route is not None and route.market_data_account == MARKET_DATA_PUBLIC:
        return _quote_fallback_last(symbol)

    if route is not None and route.market_data_account == MARKET_DATA_LONGBRIDGE:
        try:
            from api.services.global_market_fallback import get_global_longbridge_quote_context

            info = get_global_longbridge_quote_context(normalized_owner)
            if info is not None:
                qs = broker_get_quotes(info.quote_ctx, [symbol])
                if qs:
                    q = qs[0]
                    last, price_type = _get_realtime_price(q)
                    prev = float(getattr(q, "prev_close", 0.0) or 0.0)
                    out = {
                        "last": last,
                        "change_pct": round(((last - prev) / prev * 100) if prev else 0.0, 2),
                        "price_type": price_type,
                        "prev_close": prev,
                        "data_source": "longbridge_global",
                    }
                    for key in ("bid", "bid_price", "ask", "ask_price"):
                        value = _first_quote_attr(q, key)
                        if value is not None:
                            out[key] = float(value)
                    return out
        except Exception:
            if allow_public:
                return _quote_fallback_last(symbol)
            return None
        # An explicitly selected global Longbridge source must not silently
        # fall through to the execution account when its read-only context is
        # unavailable.
        return _quote_fallback_last(symbol) if allow_public else None

    data_account_id = None
    if route is not None:
        if route.market_data_account == "execution":
            data_account_id = route.execution_account_id
        elif route.market_data_account not in {MARKET_DATA_PUBLIC, MARKET_DATA_LONGBRIDGE}:
            data_account_id = route.market_data_account

    gateway_params = {"symbol": str(symbol).strip().upper()}
    if data_account_id:
        gateway_params["account_id"] = data_account_id
    gw = _gateway_get_json("/internal/longport/quote", gateway_params)
    if isinstance(gw, dict) and bool(gw.get("available")):
        out = {
            "last": float(gw.get("last", 0.0) or 0.0),
            "change_pct": round(float(gw.get("change_pct", 0.0) or 0.0), 2),
            "price_type": str(gw.get("price_type", "")),
            "prev_close": float(gw.get("prev_close", 0.0) or 0.0),
        }
        for key in ("bid", "bid_price", "ask", "ask_price"):
            if gw.get(key) is not None:
                out[key] = float(gw.get(key) or 0.0)
        return out

    try:
        qctx, _ = ensure_contexts(account_id=data_account_id, owner_id=normalized_owner)
        qs = broker_get_quotes(qctx, [symbol])
        if not qs:
            return _quote_fallback_last(symbol) if allow_public else None
        q = qs[0]
        
        # 获取实时价格（优先盘前盘后）
        last, price_type = _get_realtime_price(q)
        prev = float(q.prev_close)
        chg = ((last - prev) / prev * 100) if prev else 0.0
        
        out = {
            "last": last, 
            "change_pct": round(chg, 2),
            "price_type": price_type,
            "prev_close": prev
        }
        for key in ("bid", "bid_price", "ask", "ask_price"):
            value = _first_quote_attr(q, key)
            if value is not None:
                out[key] = float(value)
        return out
    except Exception:
        return _quote_fallback_last(symbol) if allow_public else None


def _execute_trade_for_auto_trader(
    action: str,
    symbol: str,
    quantity: int,
    price: float,
    confirmation_token: str | None = None,
    owner_id: str | None = None,
    client_request_id: str | None = None,
    account_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为AutoTrader执行交易"""
    try:
        from api import runtime_bridge as rt

        context = account_context if isinstance(account_context, dict) else _auto_trader_signal_account_context(owner_id)
        context_owner = str(context.get("owner_id") or "").strip().lower()
        context_account = str(context.get("account_id") or "").strip()
        context_broker = str(context.get("broker_provider") or "").strip().lower()
        requested_owner = str(owner_id or context_owner).strip().lower()
        missing = [
            key
            for key, value in (
                ("owner_id", context_owner),
                ("account_id", context_account),
                ("broker_provider", context_broker),
            )
            if not value
        ]
        if missing:
            return {
                "success": False,
                "error": "missing_explicit_account_context",
                "missing_account_context_fields": missing,
                "submission_outcome": "not_submitted",
            }
        if requested_owner != context_owner:
            return {
                "success": False,
                "error": "account_context_owner_mismatch",
                "submission_outcome": "not_submitted",
            }

        body = SubmitOrderBody(
            action="buy" if str(action).lower() != "sell" else "sell",
            symbol=symbol,
            quantity=quantity,
            price=price,
            confirmation_token=(str(confirmation_token).strip() if confirmation_token else None),
            account_id=context_account,
            client_request_id=client_request_id,
        )
        return rt.trade_submit_order(body.model_dump(), owner_id=context_owner)
    except Exception as e:
        detail = getattr(e, "detail", None)
        detail_dict = detail if isinstance(detail, dict) else {}
        return {
            "success": False,
            "error": str(detail_dict.get("message") or detail_dict.get("error") or detail or e),
            "submission_outcome": str(detail_dict.get("submission_outcome") or "not_submitted"),
            "transport_error": bool(detail_dict.get("transport_error")),
            "detail": detail_dict or detail,
        }


def _get_order_status_for_auto_trader(order_id: str, owner_id: str | None = None) -> dict[str, Any]:
    try:
        from api import runtime_bridge as rt

        return rt.trade_order_detail(str(order_id or ""), owner_id=owner_id)
    except Exception:
        return {}


def _write_json_file(path: str, payload: dict[str, Any]) -> None:
    """Atomically persist a small runtime/status snapshot for worker diagnostics."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{int(time.time() * 1000)}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        _remove_file_silent(tmp)


def _record_stock_options_swing_launch_failure(
    *,
    owner_id: str | None,
    account_id: str | None,
    broker_provider: str | None,
    result: str,
) -> None:
    """Keep a failed launch visible after the short-lived launcher returns."""
    now = datetime.now(timezone.utc).isoformat()
    payload = _read_json_file(STOCK_OPTIONS_SWING_WORKER_RUNTIME_FILE)
    payload.update(
        {
            "status": "error",
            "mode": "stock_options_swing",
            "error": result,
            "last_error": result,
            "launch_result": result,
            "updated_at": now,
            "worker_running": False,
            "pid": None,
            "owner_id": str(owner_id or "").strip().lower() or None,
            "account_id": str(account_id or "").strip() or None,
            "broker_provider": str(broker_provider or "").strip().lower() or None,
        }
    )
    try:
        _write_json_file(STOCK_OPTIONS_SWING_WORKER_RUNTIME_FILE, payload)
    except Exception:
        pass


def _get_active_orders_for_auto_trader(owner_id: str | None = None) -> dict[str, Any]:
    try:
        from api import runtime_bridge as rt

        out = rt.trade_orders(status="active", owner_id=owner_id)
        return {**out, "available": isinstance(out.get("orders"), list)} if isinstance(out, dict) else {
            "orders": [],
            "available": False,
            "error": "invalid_active_orders_payload",
        }
    except Exception as exc:
        return {"orders": [], "available": False, "error": str(exc)}


def _get_positions_for_auto_trader(owner_id: str | None = None) -> dict[str, Any]:
    """为AutoTrader获取持仓"""
    from api import runtime_bridge as rt

    return rt.trade_positions(owner_id=owner_id)


def _get_account_for_auto_trader(owner_id: str | None = None) -> dict[str, Any]:
    """为AutoTrader获取账户信息"""
    from api import runtime_bridge as rt

    return rt.trade_account(owner_id=owner_id)


def _get_lot_size_for_auto_trader(symbol: str, owner_id: str | None = None) -> int:
    from api import runtime_bridge as rt

    return rt.trade_symbol_lot_size(symbol, owner_id=owner_id)


def _pair_bar_store(owner_id: str | None = None) -> PairBarStore:
    from api.services.account_routing import resolve_account_routing

    def source() -> str:
        owner = _effective_market_owner_id(owner_id)
        route = resolve_account_routing(owner, root=Path(ROOT))
        return json.dumps([owner, route.execution_account_id, route.market_data_account,
                           route.execution_broker_provider, route.market_data_broker_provider])

    return PairBarStore(Path(ROOT) / "data" / "etf_pair_klines", source)


def _auto_trader_scan_audit_context(owner_id: str | None = None) -> dict[str, Any]:
    from api.services.account_routing import resolve_account_routing

    owner = _effective_market_owner_id(owner_id)
    route = resolve_account_routing(owner, root=Path(ROOT))
    account_id = str(route.execution_account_id or "").strip()
    broker_provider = str(route.execution_broker_provider or "").strip().lower()
    if owner:
        account = _resolve_worker_account_context(owner, account_id)
        account_id = str(account.get("account_id") or account_id).strip()
        broker_provider = str(account.get("broker_provider") or broker_provider).strip().lower()
    account_context = {
        "owner_id": owner or None,
        "account_id": account_id or None,
        "broker_provider": broker_provider or None,
    }
    return {
        "path": auto_trader_scan_audit_path(**account_context),
        "account_context": account_context,
    }


def _auto_trader_signal_account_context(owner_id: str | None = None) -> dict[str, str]:
    owner = str(owner_id or "").strip().lower()
    ctx = _resolve_worker_account_context(owner) if owner else {}
    if owner:
        ctx["owner_id"] = owner
    return ctx


auto_trader = AutoTraderService(
    pair_bar_store=_pair_bar_store(),
    scan_audit_context=lambda: _auto_trader_scan_audit_context(),
    account_context=lambda: _auto_trader_signal_account_context(_effective_market_owner_id()),
    fetch_bars=lambda symbol, days, kline: _fetch_bars_calendar_days(symbol, days, kline),  # type: ignore[arg-type]
    quote_last=_quote_last,
    send_feishu=make_feishu_sender(os.path.join(MCP_DIR, "notification_config.json")),
    execute_trade=_execute_trade_for_auto_trader,
    get_positions=_get_positions_for_auto_trader,
    get_account=_get_account_for_auto_trader,
    get_lot_size=_get_lot_size_for_auto_trader,
    get_order_status=_get_order_status_for_auto_trader,
    get_active_orders=_get_active_orders_for_auto_trader,
    signal_store_writable=False,
    config_path=os.path.join(ROOT, "api", "auto_trader_config.json"),
)


_AUTO_TRADER_SERVICE_BY_OWNER_LOCK = threading.RLock()
_AUTO_TRADER_SERVICE_BY_OWNER: dict[str, AutoTraderService] = {}


def _normalize_runtime_owner(owner_id: str | None = None) -> str:
    return str(owner_id or "").strip().lower()


def _auto_trader_config_path_for_owner(owner_id: str | None = None) -> str:
    return auto_trader_config_path_for_owner(_normalize_runtime_owner(owner_id), root=ROOT)


def _auto_trader_service_for_owner(owner_id: str | None = None) -> AutoTraderService:
    owner = _normalize_runtime_owner(owner_id)
    if not owner:
        return auto_trader
    with _AUTO_TRADER_SERVICE_BY_OWNER_LOCK:
        svc = _AUTO_TRADER_SERVICE_BY_OWNER.get(owner)
        if svc is not None:
            return svc
        svc = AutoTraderService(
            pair_bar_store=_pair_bar_store(owner),
            scan_audit_context=lambda: _auto_trader_scan_audit_context(owner),
            account_context=lambda: _auto_trader_signal_account_context(owner),
            # The research workers must use the same market-data context as the
            # owner whose configuration selected the symbols.
            fetch_bars=lambda symbol, days, kline: _fetch_bars_calendar_days(  # type: ignore[arg-type]
                symbol, days, kline, owner_id=owner
            ),
            quote_last=lambda symbol: _quote_last(symbol, owner_id=owner),
            send_feishu=make_feishu_sender(os.path.join(MCP_DIR, "notification_config.json")),
            execute_trade=_execute_trade_for_auto_trader,
            get_positions=lambda: _get_positions_for_auto_trader(owner),
            get_account=lambda: _get_account_for_auto_trader(owner),
            get_lot_size=lambda symbol: _get_lot_size_for_auto_trader(symbol, owner),
            get_order_status=lambda order_id: _get_order_status_for_auto_trader(order_id, owner),
            get_active_orders=lambda: _get_active_orders_for_auto_trader(owner),
            signal_store_writable=False,
            config_path=_auto_trader_config_path_for_owner(owner),
        )
        _AUTO_TRADER_SERVICE_BY_OWNER[owner] = svc
        return svc
_init_fee_schedule_runtime()

_feishu_broadcast_sender = make_feishu_sender(os.path.join(MCP_DIR, "notification_config.json"))
NOTIFICATION_REVERSAL_STATE_FILE = os.path.join(ROOT, ".notification_bottom_reversal_state.json")
_reversal_watch_lock = threading.Lock()


def _load_reversal_watch_state() -> dict[str, Any]:
    try:
        if not os.path.exists(NOTIFICATION_REVERSAL_STATE_FILE):
            return {}
        with open(NOTIFICATION_REVERSAL_STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        sym = data.get("symbols")
        return sym if isinstance(sym, dict) else {}
    except Exception:
        return {}


def _save_reversal_watch_state(symbols_state: dict[str, Any]) -> None:
    try:
        payload = {"symbols": symbols_state, "updated_at": datetime.now().isoformat()}
        tmp = NOTIFICATION_REVERSAL_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, NOTIFICATION_REVERSAL_STATE_FILE)
    except Exception:
        pass


def _reversal_watch_background_loop() -> None:
    """与信号中心同源 bottom_reversal_hint；按 notification_preferences 轮询并发飞书。"""
    from api.signal_center_signals import analyze_signal_center_from_closes

    time.sleep(15)
    while True:
        try:
            prefs = load_notification_preferences()
            br = prefs.get("bottom_reversal_watch")
            if not isinstance(br, dict) or not bool(br.get("enabled")):
                time.sleep(30)
                continue
            symbols = [str(s).strip().upper() for s in (br.get("symbols") or []) if str(s).strip()]
            interval = max(60, int(br.get("poll_interval_seconds") or 300))
            only_edge = bool(br.get("only_on_edge", True))
            cooldown_min = max(0, int(br.get("cooldown_minutes") or 0))
            if not symbols:
                time.sleep(min(interval, 60))
                continue

            with _reversal_watch_lock:
                st = _load_reversal_watch_state()

            now = datetime.now()
            for sym in symbols:
                try:
                    bars = _fetch_bars_calendar_days(sym, 90)
                    if len(bars) < 25:
                        continue
                    closes = [float(b.close) for b in bars]
                    snap = analyze_signal_center_from_closes(closes)
                    if not snap:
                        continue
                    hint = bool(snap["signals"].get("bottom_reversal_hint"))
                    row = st.get(sym)
                    if not isinstance(row, dict):
                        row = {}
                    prev_hint = row.get("last_hint")
                    prev_hint = bool(prev_hint) if prev_hint is not None else None

                    should_notify = False
                    if only_edge:
                        should_notify = hint and prev_hint is not True
                    else:
                        should_notify = hint

                    last_sent_s = row.get("last_sent_iso")
                    if should_notify and cooldown_min > 0 and last_sent_s:
                        try:
                            last_dt = datetime.fromisoformat(str(last_sent_s))
                            if (now - last_dt).total_seconds() < cooldown_min * 60:
                                should_notify = False
                        except Exception:
                            pass

                    row["last_hint"] = hint
                    if should_notify:
                        rsi_v = snap.get("rsi14", "-")
                        text = (
                            "[信号中心·底部反转提示]\n"
                            f"标的: {sym}\n"
                            f"时间: {now.strftime('%Y-%m-%d %H:%M:%S')}\n"
                            f"RSI14≈{rsi_v} | MA5={snap.get('ma5')} | MA20={snap.get('ma20')}\n"
                            "说明: 与页面「信号中心」底部反转提示同源（非投资建议）。"
                        )
                        try:
                            if _feishu_broadcast_sender(text):
                                row["last_sent_iso"] = now.isoformat()
                        except Exception:
                            pass
                    st[sym] = row
                except Exception:
                    continue

            with _reversal_watch_lock:
                _save_reversal_watch_state(st)

            time.sleep(interval)
        except Exception:
            time.sleep(60)


@app.on_event("startup")
def _startup_runtime_monitor() -> None:
    """Continuously refresh owner-scoped runtime health without broker IO."""
    if str(os.getenv("RUNTIME_MONITOR_ENABLED", "true")).strip().lower() not in {"1", "true", "yes", "on"}:
        return
    if not _is_main_process_runtime():
        return
    global _STARTUP_RUNTIME_MONITOR_STARTED
    with _STARTUP_SIDE_EFFECTS_LOCK:
        if _STARTUP_RUNTIME_MONITOR_STARTED:
            return
        _STARTUP_RUNTIME_MONITOR_STARTED = True
        _RUNTIME_MONITOR_STOP.clear()

    def _monitor_loop() -> None:
        from api.services.runtime_monitor_service import refresh_all_runtime_monitors

        interval = max(5.0, float(os.getenv("RUNTIME_MONITOR_INTERVAL_SECONDS", "10")))
        while not _RUNTIME_MONITOR_STOP.is_set():
            try:
                result = refresh_all_runtime_monitors(root=Path(ROOT))
                if result.get("failed"):
                    logging.getLogger(__name__).warning(
                        "runtime monitor refresh had failures: %s", result
                    )
            except Exception:
                logging.getLogger(__name__).exception("runtime monitor refresh failed")
            _RUNTIME_MONITOR_STOP.wait(interval)

    try:
        threading.Thread(target=_monitor_loop, name="runtime-monitor", daemon=True).start()
    except Exception:
        with _STARTUP_SIDE_EFFECTS_LOCK:
            _STARTUP_RUNTIME_MONITOR_STARTED = False
        raise


@app.on_event("shutdown")
def _shutdown_runtime_monitor() -> None:
    global _STARTUP_RUNTIME_MONITOR_STARTED
    _RUNTIME_MONITOR_STOP.set()
    with _STARTUP_SIDE_EFFECTS_LOCK:
        _STARTUP_RUNTIME_MONITOR_STARTED = False


@app.on_event("startup")
def _startup_notification_reversal_watcher() -> None:
    if str(os.getenv("NOTIFICATION_API_REVERSAL_WATCH", "true")).strip().lower() not in {"1", "true", "yes", "on"}:
        return
    if not _is_main_process_runtime():
        return
    global _STARTUP_REVERSAL_WATCHER_STARTED
    with _STARTUP_SIDE_EFFECTS_LOCK:
        if _STARTUP_REVERSAL_WATCHER_STARTED:
            return
        _STARTUP_REVERSAL_WATCHER_STARTED = True
    try:
        t = threading.Thread(target=_reversal_watch_background_loop, name="notification-reversal-watch", daemon=True)
        t.start()
    except Exception:
        with _STARTUP_SIDE_EFFECTS_LOCK:
            _STARTUP_REVERSAL_WATCHER_STARTED = False


@app.on_event("startup")
def _startup_qqq_daily_research() -> None:
    if _is_main_process_runtime():
        from api.services.qqq_daily_research_scheduler import start_scheduler

        start_scheduler(Path(ROOT))


@app.on_event("shutdown")
def _shutdown_qqq_daily_research() -> None:
    from api.services.qqq_daily_research_scheduler import stop_scheduler

    stop_scheduler()


@app.on_event("startup")
def _startup_autostart_auto_trader_worker() -> None:
    """Keep API restarts from silently resuming an auto-trading process.

    Resuming after a process restart is a separate, explicit operational
    decision. The legacy switch is retained for compatibility, but it is no
    longer sufficient by itself; both switches must be enabled.
    """
    autostart = _auto_trader_boot_resume_enabled()
    # Worker processes can outlive the API process (and Uvicorn may execute
    # startup hooks from a spawned server process).  Stale-worker cleanup is
    # intentionally idempotent, so it must not depend on process naming.
    if not autostart:
        _cleanup_stale_workers_on_api_boot()
    if not autostart:
        return
    if not _is_main_process_runtime():
        return
    global _STARTUP_AUTO_TRADER_BOOTSTRAPPED
    with _STARTUP_SIDE_EFFECTS_LOCK:
        if _STARTUP_AUTO_TRADER_BOOTSTRAPPED:
            return
        _STARTUP_AUTO_TRADER_BOOTSTRAPPED = True
    def _autostart_worker_async() -> None:
        global _STARTUP_AUTO_TRADER_BOOTSTRAPPED
        try:
            time.sleep(1.0)
            if _is_auto_trader_supervisor_running():
                return
            owners = _auto_trader_boot_resume_owners()
            if len(owners) != 1:
                logging.getLogger(__name__).warning(
                    "auto-trader boot resume skipped: expected exactly one enabled owner, got %s", owners
                )
                return
            owner = owners[0]
            rec = ACCOUNT_REGISTRY.get_account_record(owner_id=owner)
            if bool(getattr(rec, "manual_disconnected", False)) or str(getattr(rec, "status", "")).lower() == "disconnected":
                logging.getLogger(__name__).warning("auto-trader boot resume skipped: account disconnected owner=%s", owner)
                return
            cfg = _auto_trader_service_for_owner(owner).get_config()
            if bool(cfg.get("enabled")):
                outcome = _sync_auto_trader_worker_with_config(cfg, owner_id=owner)
                logging.getLogger(__name__).info("auto-trader boot resume owner=%s outcome=%s", owner, outcome)
        except Exception:
            with _STARTUP_SIDE_EFFECTS_LOCK:
                _STARTUP_AUTO_TRADER_BOOTSTRAPPED = False

    try:
        t = threading.Thread(
            target=_autostart_worker_async,
            name="auto-trader-autostart",
            daemon=True,
        )
        t.start()
    except Exception:
        with _STARTUP_SIDE_EFFECTS_LOCK:
            _STARTUP_AUTO_TRADER_BOOTSTRAPPED = False


def _auto_trader_boot_resume_enabled() -> bool:
    """Return true only when boot resume was explicitly enabled twice."""
    truthy = {"1", "true", "yes", "on"}
    return (
        str(os.getenv("AUTO_TRADER_AUTOSTART_ON_API_BOOT", "false")).strip().lower() in truthy
        and str(os.getenv("AUTO_TRADER_RESUME_ON_BOOT", "false")).strip().lower() in truthy
    )


def _market_snap(symbols: list[tuple[str, str]], owner_id: str | None = None) -> list[dict[str, Any]]:
    """获取市场快照（支持盘前盘后实时价格）"""
    owner_id = _effective_market_owner_id(owner_id)
    qctx, _ = ensure_contexts(owner_id=owner_id)
    raw = broker_get_quotes(qctx, [s for s, _ in symbols])
    out: list[dict[str, Any]] = []
    for idx, (sym, name) in enumerate(symbols):
        if idx >= len(raw):
            continue
        q = raw[idx]
        
        # 使用实时价格（优先盘前盘后）
        last, price_type = _get_realtime_price(q)
        prev = float(q.prev_close)
        chg = ((last - prev) / prev * 100) if prev else 0
        
        # 根据价格类型选择对应的高低价
        if price_type == '盘后' and hasattr(q, 'post_market_quote') and q.post_market_quote:
            high = float(q.post_market_quote.high) if hasattr(q.post_market_quote, 'high') else float(q.high)
            low = float(q.post_market_quote.low) if hasattr(q.post_market_quote, 'low') else float(q.low)
        elif price_type == '盘前' and hasattr(q, 'pre_market_quote') and q.pre_market_quote:
            high = float(q.pre_market_quote.high) if hasattr(q.pre_market_quote, 'high') else float(q.high)
            low = float(q.pre_market_quote.low) if hasattr(q.pre_market_quote, 'low') else float(q.low)
        else:
            high = float(q.high)
            low = float(q.low)
        
        out.append(
            {
                "symbol": sym,
                "name": name,
                "last": last,
                "prev_close": prev,
                "change_pct": round(chg, 2),
                "high": high,
                "low": low,
                "price_type": price_type,
            }
        )
    return out


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "longport-ui-api"}


def _customer_build_manifest() -> dict[str, Any]:
    manifest_path = os.path.join(ROOT, "customer_build_manifest.json")
    try:
        with open(manifest_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@app.get("/app/version")
def app_version() -> dict[str, Any]:
    manifest = _customer_build_manifest()
    env_version = str(os.getenv("MT_APP_VERSION") or os.getenv("NEXT_PUBLIC_MT_APP_VERSION") or "").strip()
    manifest_version = str(manifest.get("version") or "").strip()
    build_target = str(
        os.getenv("MT_BUILD_TARGET")
        or os.getenv("NEXT_PUBLIC_MT_BUILD_TARGET")
        or manifest.get("build_target")
        or ("customer" if manifest_version else "development")
    ).strip()
    source = "env" if env_version else "customer_build_manifest" if manifest_version else "development"
    return {
        "ok": True,
        "name": "MultiTrading",
        "version": env_version or manifest_version or "development",
        "build_target": build_target or "development",
        "built_at": str(manifest.get("built_at") or ""),
        "source": source,
    }


def _launcher_shutdown_tokens() -> list[str]:
    tokens: list[str] = []
    env_token = str(os.getenv("MULTITRADING_LAUNCHER_SHUTDOWN_TOKEN") or "").strip()
    if env_token:
        tokens.append(env_token)
    runtime_dir = str(os.getenv("MULTITRADING_RUNTIME_DIR") or "").strip()
    if not runtime_dir:
        base = str(os.getenv("LOCALAPPDATA") or "").strip()
        if base:
            runtime_dir = os.path.join(base, "MultiTrading")
    if runtime_dir:
        try:
            token_path = os.path.join(runtime_dir, "launcher_shutdown.token")
            with open(token_path, "r", encoding="utf-8") as f:
                file_token = f.read().strip()
            if file_token:
                tokens.append(file_token)
        except Exception:
            pass
    return tokens


@app.post("/internal/launcher/shutdown")
def internal_launcher_shutdown(
    body: dict[str, Any] | None = Body(default=None),
    x_mt_launcher_token: str | None = Header(default=None, alias="X-MT-Launcher-Token"),
) -> dict[str, Any]:
    submitted = str(x_mt_launcher_token or "").strip()
    if not submitted or not any(hmac.compare_digest(submitted, token) for token in _launcher_shutdown_tokens()):
        raise HTTPException(status_code=403, detail="launcher_shutdown_token_invalid")

    from api import runtime_bridge as rt

    payload = {
        "stop_backend": bool((body or {}).get("stop_backend", True)),
        "stop_frontend": bool((body or {}).get("stop_frontend", True)),
        "stop_feishu_bot": bool((body or {}).get("stop_feishu_bot", True)),
        "stop_auto_trader": bool((body or {}).get("stop_auto_trader", True)),
        "stop_qqq_0dte_live": bool((body or {}).get("stop_qqq_0dte_live", True)),
        "stop_qqq_1dte_live": bool((body or {}).get("stop_qqq_1dte_live", True)),
        "stop_stock_options_swing": bool((body or {}).get("stop_stock_options_swing", True)),
    }
    result = rt.setup_stop_all_services(payload, owner_id=None)
    result["launcher_shutdown"] = True
    return result


def _parse_client_bars_for_backtest(items: list[BacktestBarItem]) -> list[Bar]:
    out: list[Bar] = []
    for x in items:
        try:
            out.append(
                Bar(
                    date=coerce_bar_datetime(x.date),
                    open=float(x.open),
                    high=float(x.high),
                    low=float(x.low),
                    close=float(x.close),
                    volume=float(x.volume),
                )
            )
        except Exception:
            continue
    out.sort(key=lambda b: b.date)
    return out


def _safe_kline_cache_stem(symbol: str) -> str:
    s = str(symbol or "").strip().upper().replace(".", "_").replace("-", "_")
    if not s or len(s) > 64 or not all(c.isalnum() or c == "_" for c in s):
        raise HTTPException(status_code=400, detail="invalid_symbol_for_cache")
    return s


def _kline_server_cache_filename(symbol: str, kline: str, periods: int, days: int) -> str:
    stem = _safe_kline_cache_stem(symbol)
    kl = str(kline or "1d").strip().lower()
    if periods and int(periods) > 0:
        return f"{stem}__{kl}__p{int(periods)}.json"
    return f"{stem}__{kl}__d{max(1, int(days))}.json"


def _kline_server_cache_path(symbol: str, kline: BacktestKline | str, periods: int, days: int) -> str:
    name = _kline_server_cache_filename(symbol, str(kline), periods, days)
    return os.path.normpath(os.path.join(KLINE_SERVER_CACHE_DIR, name))


def _bars_to_cache_items(bars: list[Bar]) -> list[dict[str, Any]]:
    return [
        {
            "date": b.date.isoformat() if hasattr(b.date, "isoformat") else str(b.date)[:10],
            "open": float(b.open),
            "high": float(b.high),
            "low": float(b.low),
            "close": float(b.close),
            "volume": float(b.volume),
        }
        for b in bars
    ]


def _items_to_bars_for_cache(items: list[dict[str, Any]]) -> list[Bar]:
    out: list[Bar] = []
    for x in items:
        if not isinstance(x, dict):
            continue
        try:
            out.append(
                Bar(
                    date=coerce_bar_datetime(x.get("date", "")),
                    open=float(x.get("open", 0.0) or 0.0),
                    high=float(x.get("high", 0.0) or 0.0),
                    low=float(x.get("low", 0.0) or 0.0),
                    close=float(x.get("close", 0.0) or 0.0),
                    volume=float(x.get("volume", 0.0) or 0.0),
                )
            )
        except Exception:
            continue
    out.sort(key=lambda b: b.date)
    return out


def _read_server_kline_cache_file(path: str) -> tuple[list[Bar] | None, dict[str, Any]]:
    try:
        loaded = read_disk_cache(path)
        if loaded is None:
            return None, {}
        raw, _disk_meta = loaded
    except Exception:
        return None, {}
    if not isinstance(raw, dict):
        return None, {}
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    items = raw.get("items")
    if not isinstance(items, list) or not items:
        return None, meta
    bars = _items_to_bars_for_cache(items)
    return (bars if bars else None), meta


def _server_kline_cache_candidate_paths(symbol: str, kline: BacktestKline | str, periods: int, days: int) -> list[str]:
    exact = _kline_server_cache_path(symbol, kline, periods, days)
    base = os.path.abspath(KLINE_SERVER_CACHE_DIR)
    try:
        stem = _safe_kline_cache_stem(symbol)
    except Exception:
        return [exact]
    kl = str(kline or "1d").strip().lower()
    out: list[str] = [exact]
    try:
        for name in sorted(os.listdir(base)):
            if not name.startswith(f"{stem}__{kl}__"):
                continue
            # Disk-cache writes prefer a compact .msgpack sibling and may
            # remove or never create the legacy .json logical file.  Keep
            # returning the logical JSON path so read_disk_cache() resolves
            # both formats consistently.
            if name.endswith(".json"):
                logical_name = name
            elif name.endswith(".msgpack"):
                logical_name = f"{name[:-len('.msgpack')]}.json"
            else:
                continue
            path = os.path.normpath(os.path.join(base, logical_name))
            if path not in out:
                out.append(path)
    except Exception:
        pass
    return out


def _merge_server_kline_calendar_cache(
    symbol: str,
    kline: BacktestKline | str,
    days: int,
    fresh_bars: list[Bar] | None = None,
    *,
    reference_end: date | None = None,
) -> tuple[list[Bar], dict[str, Any]]:
    """Keep long-lived cache history when a provider only returns a recent 1m window.

    The current fetch is written last so a newly fetched bar always wins for an
    identical timestamp.  This prevents a short rolling provider response from
    erasing older local history needed by Lab replays.
    """
    requested_days = max(1, int(days))
    fresh = list(fresh_bars or [])
    fresh_first, fresh_last = _bars_date_bounds(fresh)
    end = reference_end or fresh_last or date.today()
    start = end - timedelta(days=requested_days)
    fresh_window = [b for b in fresh if start <= _bar_calendar_date(b) <= end]
    complete_fresh_rth_days: set[date] = set()
    if str(kline or "").strip().lower() == "1m":
        fresh_rth_minutes: dict[date, set[datetime]] = {}
        for bar in fresh_window:
            try:
                local = _bar_et_datetime(bar)
            except Exception:
                continue
            if (local.hour, local.minute) < (9, 30) or (local.hour, local.minute) >= (16, 0):
                continue
            fresh_rth_minutes.setdefault(local.date(), set()).add(local.replace(second=0, microsecond=0))
        complete_fresh_rth_days = {day for day, minutes in fresh_rth_minutes.items() if len(minutes) >= 360}

    # A complete direct result is authoritative and needs no cache merge.
    if fresh_window and _bars_cover_calendar_start(fresh_window, start):
        fresh_window.sort(key=lambda b: b.date)
        return fresh_window, {
            "merged": False,
            "fresh_bar_count": len(fresh_window),
            "cached_bar_count": 0,
            "cache_files_used": 0,
            "reference_end": end.isoformat(),
        }

    merged_by_timestamp: dict[str, Bar] = {}
    cache_files_used = 0
    cached_bar_count = 0
    for path in _server_kline_cache_candidate_paths(symbol, kline, 0, requested_days):
        cached, _meta = _read_server_kline_cache_file(path)
        if not cached:
            continue
        _cached_first, cached_last = _bars_date_bounds(cached)
        # Do not resurrect a genuinely stale long cache.  A small end skew is
        # expected while a fresh provider window catches up, but a large gap
        # means the two files cannot describe one continuous current history.
        if cached_last is None or (end - cached_last).days > 5:
            continue
        used_here = 0
        for bar in cached:
            bar_day = _bar_calendar_date(bar)
            if not (start <= bar_day <= end):
                continue
            if complete_fresh_rth_days:
                try:
                    if _bar_et_datetime(bar).date() in complete_fresh_rth_days:
                        continue
                except Exception:
                    pass
            merged_by_timestamp[str(bar.date)] = bar
            used_here += 1
        if used_here:
            cache_files_used += 1
            cached_bar_count += used_here

    # Fresh data is inserted last to replace an older cache row at the same minute.
    for bar in fresh_window:
        merged_by_timestamp[str(bar.date)] = bar
    merged = list(merged_by_timestamp.values())
    merged.sort(key=lambda b: b.date)
    return merged, {
        "merged": bool(cache_files_used),
        "fresh_bar_count": len(fresh_window),
        "cached_bar_count": cached_bar_count,
        "cache_files_used": cache_files_used,
        "reference_end": end.isoformat(),
        "fresh_first": fresh_first.isoformat() if fresh_first else None,
    }


def _bar_calendar_date(b: Bar) -> date:
    """Bar 时间戳对应的日历日（用于按自然日窗口过滤）。"""
    dt = b.date
    if isinstance(dt, datetime):
        return dt.date()
    if isinstance(dt, date):
        return dt
    try:
        coerced = coerce_bar_datetime(dt)
        if isinstance(coerced, datetime):
            return coerced.date()
    except Exception:
        pass
    return date.today()


def _estimate_bars_upper_bound_calendar(days: int, kline: str) -> int:
    """估算「日历窗口」内 K 线根数上界，供分页拉取。"""
    d = max(1, min(_MAX_CALENDAR_DAYS_SINGLE_FETCH, int(days)))
    kl = str(kline or "1d").strip().lower()
    if kl == "1w":
        return max(250, int(d / 5) + 20)
    if kl == "1mo":
        return max(250, int(d / 22) + 20)
    mult = {
        "1m": 420,
        "5m": 90,
        "10m": 45,
        "15m": 30,
        "30m": 22,
        "1h": 14,
        "2h": 9,
        "4h": 8,
        "1d": 2,
    }.get(kl, 2)
    est = d * mult + 120
    return max(250, est)


def _filter_bars_calendar_window(bars: list[Bar], start: date) -> list[Bar]:
    out = [b for b in bars if _bar_calendar_date(b) >= start]
    out.sort(key=lambda x: x.date)
    return out


def _bars_cover_calendar_start(bars: list[Bar], start: date, slack_days: int = 5) -> bool:
    """最早一根是否落在窗口起点附近（允许长假/周末导致首根略晚几天）。"""
    if not bars:
        return False
    m = min(_bar_calendar_date(b) for b in bars)
    return m <= start + timedelta(days=slack_days)


def _bars_date_bounds(bars: list[Bar]) -> tuple[date | None, date | None]:
    if not bars:
        return None, None
    dates = [_bar_calendar_date(b) for b in bars]
    return min(dates), max(dates)


def _trim_calendar_bars_to_days(bars: list[Bar], days: int, *, ref_end: date | None = None) -> list[Bar]:
    if not bars:
        return []
    requested_days = max(1, int(days))
    _first, last = _bars_date_bounds(bars)
    end = ref_end or last or date.today()
    start = end - timedelta(days=requested_days)
    out = [b for b in bars if start <= _bar_calendar_date(b) <= end]
    out.sort(key=lambda x: x.date)
    return out


def _calendar_cache_reference_end(loaded: list[tuple[str, list[Bar]]]) -> date:
    all_ends: list[date] = []
    for path, bars in loaded:
        _first, last = _bars_date_bounds(bars)
        if last is None:
            continue
        all_ends.append(last)
    return max(all_ends) if all_ends else date.today()


def _calendar_cache_day_from_path(path: str) -> int:
    m = re.search(r"__d(\d+)\.json$", os.path.basename(str(path)))
    return int(m.group(1)) if m else 0


def _calendar_cache_same_end(a: date | None, b: date | None, slack_days: int = 5) -> bool:
    return a is not None and b is not None and abs((a - b).days) <= slack_days


_CALENDAR_CACHE_REFERENCE_END_SLACK_DAYS = 2
_CALENDAR_CACHE_MAX_END_AGE_DAYS = 7


def _server_kline_calendar_cache_incomplete(
    symbol: str,
    kline: BacktestKline | str,
    days: int,
    bars: list[Bar],
) -> dict[str, Any] | None:
    requested_days = max(1, int(days))
    if requested_days <= 1 or not bars:
        return None
    _first, ref_end = _bars_date_bounds(bars)
    if ref_end is None:
        return None
    current_count = len(bars)
    path = _kline_server_cache_path(symbol, kline, 0, requested_days)
    end_age_days = max(0, (date.today() - ref_end).days)
    if end_age_days > _CALENDAR_CACHE_MAX_END_AGE_DAYS:
        return {
            "reason": "calendar_window_end_stale",
            "days": requested_days,
            "bar_count": current_count,
            "first_date": _first.isoformat() if _first else None,
            "reference_end": ref_end.isoformat(),
            "max_end_age_days": _CALENDAR_CACHE_MAX_END_AGE_DAYS,
            "end_age_days": end_age_days,
            "cache_path": path,
        }
    requested_start = ref_end - timedelta(days=requested_days)
    if not _bars_cover_calendar_start(bars, requested_start):
        return {
            "reason": "calendar_window_start_not_covered",
            "days": requested_days,
            "bar_count": current_count,
            "first_date": _first.isoformat() if _first else None,
            "required_start": requested_start.isoformat(),
            "cache_path": path,
            "reference_end": ref_end.isoformat(),
        }
    shorter_count = 0
    shorter_days = 0
    min_expected_count = 0
    for candidate in _server_kline_cache_candidate_paths(symbol, kline, 0, requested_days):
        cache_days = _calendar_cache_day_from_path(candidate)
        # Very short caches can contain multiple sessions and cannot establish
        # a reliable density threshold for a long calendar window.
        if cache_days < 7 or cache_days >= requested_days:
            continue
        other, _meta = _read_server_kline_cache_file(candidate)
        if not other:
            continue
        _other_first, other_end = _bars_date_bounds(other)
        if not _calendar_cache_same_end(other_end, ref_end, slack_days=1):
            continue
        if len(other) > shorter_count:
            shorter_count = len(other)
            shorter_days = cache_days
            expected = int(len(other) * (requested_days / max(1, cache_days)) * 0.85)
            min_expected_count = max(min_expected_count, expected)
    if shorter_count > current_count or (min_expected_count > 0 and current_count < min_expected_count):
        return {
            "reason": "long_window_less_than_shorter_window",
            "days": requested_days,
            "bar_count": current_count,
            "shorter_days": shorter_days,
            "shorter_bar_count": shorter_count,
            "min_expected_bar_count": min_expected_count,
            "cache_path": path,
            "reference_end": ref_end.isoformat(),
        }
    return None


_USE_SERVER_CACHE_FOR_CALENDAR_FETCH = str(os.getenv("LONGPORT_USE_SERVER_KLINE_CACHE", "1")).strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


def _fetch_bars_calendar_days(
    symbol: str,
    days: int,
    kline: BacktestKline | str = "1d",
    *,
    _skip_gateway: bool = False,
    owner_id: str | None = None,
    account_id: str | None = None,
    use_server_kline_cache: bool | None = None,
    bypass_mem_cache: bool = False,
) -> list[Bar]:
    """按日历天数拉取 K 线：可选先走 LONGPORT 网关（与单次 _fetch_bars 一致），再读服务器缓存，否则分页 SDK 拉取。

    解决：仅分页 SDK 拉取时，API 进程无行情上下文但 Worker 网关有数据 → ML 矩阵 / 研究拉 K 线为 empty 的问题。
    internal_longport_history_bars 在已尝试过网关后应传入 _skip_gateway=True，避免重复请求。
    """
    import logging

    logger = logging.getLogger(__name__)
    owner_id = _effective_market_owner_id(owner_id)
    sym = str(symbol or "").strip().upper()
    if not sym:
        return []
    ds = max(1, min(_MAX_CALENDAR_DAYS_SINGLE_FETCH, int(days)))
    start = date.today() - timedelta(days=ds)
    configured_market_bars = _fetch_bars_from_configured_market_data_account(
        sym,
        ds,
        kline,
        owner_id=owner_id,
        calendar_start=start,
    )
    if configured_market_bars is not None:
        return configured_market_bars
    if account_id is None:
        try:
            from api.services.account_routing import resolve_account_routing

            route = resolve_account_routing(owner_id, root=Path(ROOT))
            if route.market_data_account == "execution":
                account_id = route.execution_account_id
        except Exception:
            pass
    if _is_symbol_marked_invalid(sym):
        return _fetch_public_market_bars(sym, int(days), kline)
    allow_server_cache = _USE_SERVER_CACHE_FOR_CALENDAR_FETCH if use_server_kline_cache is None else bool(use_server_kline_cache)
    base_cache_kind = "calendar_fresh" if (bypass_mem_cache or not allow_server_cache) else "calendar"
    cache_kind = f"{base_cache_kind}:{str(account_id or 'default').strip().lower()}"
    cache_key = _longport_bars_mem_cache_key(cache_kind, sym, ds, str(kline))
    if not bypass_mem_cache:
        cached = _longport_bars_mem_cache_get(cache_key)
        if cached is not None:
            return cached
    inflight_ev, inflight_owner = _longport_bars_inflight_enter(cache_key)
    if not inflight_owner:
        bars, err = _longport_bars_inflight_await(cache_key, inflight_ev, timeout_seconds=25.0)
        if bars is not None:
            if bars:
                _longport_bars_mem_cache_put(cache_key, bars)
            if err:
                raise RuntimeError(err)
            return bars
    try:
        if not _skip_gateway:
            need_est = _estimate_bars_upper_bound_calendar(ds, str(kline))
            gw = _gateway_get_json(
                "/internal/longport/history-bars",
                {
                    "symbol": sym,
                    "days": int(ds),
                    "kline": str(kline),
                    **_history_priority_query(),
                    **({"account_id": account_id} if account_id else {}),
                },
                timeout=max(LONGPORT_GATEWAY_TIMEOUT_SECONDS, 20.0),
            )
            if isinstance(gw, dict) and isinstance(gw.get("items"), list):
                items = gw.get("items") or []
                suspicious_truncation = 999 <= len(items) <= 1010 and need_est > 1100
                if items and not suspicious_truncation:
                    gw_bars = _history_json_items_to_bars(items)
                    if gw_bars:
                        filtered_gw = _filter_bars_calendar_window(gw_bars, start)
                        use_gw = filtered_gw if filtered_gw else gw_bars
                        if use_gw:
                            _longport_bars_mem_cache_put(cache_key, use_gw)
                            if inflight_owner:
                                _longport_bars_inflight_resolve(cache_key, bars=use_gw)
                            return use_gw

        if allow_server_cache:
            try:
                cached = _load_bars_from_server_kline_cache(sym, kline, 0, ds)
                if cached:
                    logger.info(
                        "kline calendar: server cache hit %s %s days=%s bars=%s",
                        sym,
                        kline,
                        ds,
                        len(cached),
                    )
                    _longport_bars_mem_cache_put(cache_key, cached)
                    if inflight_owner:
                        _longport_bars_inflight_resolve(cache_key, bars=cached)
                    return cached
            except Exception as e:
                logger.debug("server kline cache read skipped: %s", e)

        target = _estimate_bars_upper_bound_calendar(ds, str(kline))
        try:
            raw = _fetch_bars_paginated(
                sym, target, kline, owner_id=owner_id, account_id=account_id, start_date=start,
            )
        except Exception as e:
            logger.warning("kline calendar: paginated fetch failed %s, fallback _fetch_bars: %s", sym, e)
            try:
                fallback = _filter_bars_calendar_window(
                    _fetch_bars(sym, ds, kline, owner_id=owner_id, account_id=account_id), start
                )
                if fallback:
                    _longport_bars_mem_cache_put(cache_key, fallback)
                if inflight_owner:
                    _longport_bars_inflight_resolve(cache_key, bars=fallback)
                return fallback
            except Exception as fallback_err:
                if _is_longport_connect_error(fallback_err):
                    logger.warning("kline calendar: fallback fetch failed by connect error %s: %s", sym, fallback_err)
                    throttled_reset_contexts(lambda: reset_contexts(owner_id=owner_id), _RUNTIME_STATE)
                    public_bars = _resolve_empty_bars_with_public_fallback(
                        cache_key=cache_key,
                        inflight_owner=inflight_owner,
                        symbol=sym,
                        days=ds,
                        kline=kline,
                    )
                    if public_bars:
                        return public_bars
                    if inflight_owner:
                        _longport_bars_inflight_resolve(cache_key, bars=[])
                    return []
                raise

        filtered = _filter_bars_calendar_window(raw, start)
        filtered = _repair_partial_intraday_rth_days(
            sym, kline, filtered, owner_id=owner_id, account_id=account_id
        )
        if not filtered:
            public_bars = _resolve_empty_bars_with_public_fallback(
                cache_key=cache_key,
                inflight_owner=inflight_owner,
                symbol=sym,
                days=ds,
                kline=kline,
            )
            if public_bars:
                return public_bars
            if raw:
                _longport_bars_mem_cache_put(cache_key, raw)
            if inflight_owner:
                _longport_bars_inflight_resolve(cache_key, bars=raw)
            return raw
        if not _bars_cover_calendar_start(filtered, start) and len(raw) >= 4990:
            logger.warning(
                "kline calendar: possible truncation sym=%s kline=%s days=%s bars=%s first_date=%s need_start=%s",
                sym,
                kline,
                ds,
                len(filtered),
                min(_bar_calendar_date(b) for b in filtered),
                start,
            )
        _longport_bars_mem_cache_put(cache_key, filtered)
        if inflight_owner:
            _longport_bars_inflight_resolve(cache_key, bars=filtered)
        return filtered
    except Exception as e:
        public_bars = _resolve_empty_bars_with_public_fallback(
            cache_key=cache_key,
            inflight_owner=inflight_owner,
            symbol=sym,
            days=ds,
            kline=kline,
        )
        if public_bars:
            return public_bars
        if inflight_owner:
            _longport_bars_inflight_resolve(cache_key, error=str(e))
        raise


def _write_server_kline_cache_file(
    path: str,
    *,
    symbol: str,
    kline: str,
    periods: int,
    days: int,
    bars: list[Bar],
) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "meta": {
            "symbol": str(symbol).strip().upper(),
            "kline": str(kline),
            "periods": int(periods),
            "days": int(days),
            "bar_count": len(bars),
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "item_date_timezone": "UTC",
            "item_date_note": "items[].date 无时区后缀时按 UTC 墙钟解释（与 LongPort/本仓库回测约定一致）",
        },
        "items": _bars_to_cache_items(bars),
    }
    write_disk_cache(
        path,
        payload,
        ttl_seconds=KLINE_DISK_CACHE_TTL_SECONDS or None,
        cache_kind="server_kline",
    )


def _load_bars_from_server_kline_cache(
    symbol: str,
    kline: BacktestKline,
    periods: int,
    days: int,
) -> list[Bar]:
    paths = _server_kline_cache_candidate_paths(symbol, kline, periods, days)
    loaded: list[tuple[str, list[Bar]]] = []
    for path in paths:
        bars, _meta = _read_server_kline_cache_file(path)
        if bars:
            loaded.append((path, bars))
    if not loaded:
        raise HTTPException(
            status_code=404,
            detail={
                "error": "kline_server_cache_miss",
                "message": "服务器上暂无该组合的 K 线缓存，请先调用 POST /backtest/kline-cache/fetch 或在回测页点击「下载K线到服务器」。",
                "cache_path": paths[0],
            },
        )
    if periods > 0:
        path, bars = max(loaded, key=lambda item: len(item[1]))
        if len(bars) < periods:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "kline_server_cache_incomplete",
                    "message": f"缓存仅 {len(bars)} 根，少于请求的 periods={periods}，请 force_refresh 重新下载。",
                    "bar_count": len(bars),
                    "periods": periods,
                },
            )
        return bars[-periods:] if len(bars) > periods else bars

    exact_path = os.path.normcase(os.path.normpath(paths[0]))
    exact = next(((path, bars) for path, bars in loaded if os.path.normcase(os.path.normpath(path)) == exact_path), None)
    ref_end = _calendar_cache_reference_end(loaded)
    shorter_floor = 0
    for path, bars in loaded:
        cache_days = _calendar_cache_day_from_path(path)
        _first, last = _bars_date_bounds(bars)
        if (
            cache_days > 0
            and cache_days < int(days)
            and _calendar_cache_same_end(last, ref_end, slack_days=_CALENDAR_CACHE_REFERENCE_END_SLACK_DAYS)
        ):
            shorter_floor = max(shorter_floor, len(bars))
    exact_end = _bars_date_bounds(exact[1])[1] if exact else None
    if (
        exact
        and _calendar_cache_same_end(exact_end, ref_end, slack_days=_CALENDAR_CACHE_REFERENCE_END_SLACK_DAYS)
        and len(exact[1]) >= shorter_floor
        and _server_kline_calendar_cache_incomplete(symbol, kline, days, exact[1]) is None
    ):
        return _trim_calendar_bars_to_days(exact[1], days, ref_end=ref_end)

    same_end_candidates: list[tuple[str, list[Bar]]] = []
    for path, bars in loaded:
        _first, last = _bars_date_bounds(bars)
        cache_days = _calendar_cache_day_from_path(path)
        if (
            _calendar_cache_same_end(last, ref_end, slack_days=_CALENDAR_CACHE_REFERENCE_END_SLACK_DAYS)
            and (cache_days == 0 or cache_days >= int(days))
        ):
            same_end_candidates.append((path, bars))
    if same_end_candidates:
        best_path, best_bars = max(same_end_candidates, key=lambda item: len(item[1]))
        if (
            len(best_bars) >= max(shorter_floor, len(exact[1]) if exact else 0)
            and _server_kline_calendar_cache_incomplete(symbol, kline, days, best_bars) is None
        ):
            return _trim_calendar_bars_to_days(best_bars, days, ref_end=ref_end)

    # A larger historical cache and a newer short cache may have complementary
    # ranges.  Merge them instead of forcing Lab to choose one and lose the gap.
    merged, merge_meta = _merge_server_kline_calendar_cache(
        symbol,
        kline,
        days,
        reference_end=ref_end,
    )
    merged_start = ref_end - timedelta(days=max(1, int(days)))
    if (
        merge_meta.get("cache_files_used")
        and merged
        and _bars_cover_calendar_start(merged, merged_start)
        and len(merged) >= shorter_floor
    ):
        return _trim_calendar_bars_to_days(merged, days, ref_end=ref_end)

    best_path = exact[0] if exact else (loaded[0][0] if loaded else paths[0])
    best_count = len(exact[1]) if exact else max((len(bars) for _path, bars in loaded), default=0)
    raise HTTPException(
        status_code=409,
        detail={
            "error": "kline_server_cache_incomplete",
            "message": f"缓存窗口不完整：近 {int(days)} 天缓存少于较短窗口，请 force_refresh 重新下载。",
            "bar_count": best_count,
            "min_expected_bar_count": shorter_floor,
            "days": int(days),
            "reference_end": ref_end.isoformat() if ref_end else None,
            "cache_path": best_path or paths[0],
        },
    )


def _resolve_bars_for_backtest_compare(
    symbol: str,
    periods: int,
    days: int,
    kline: BacktestKline,
    client_bars: list[Bar] | None,
    *,
    use_server_kline_cache: bool = False,
    market_data_source: str = "auto",
) -> list[Bar]:
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol_required")
    if client_bars is not None and len(client_bars) > 0:
        bars = client_bars
        if periods > 0 and len(bars) > periods:
            bars = bars[-periods:]
    elif use_server_kline_cache:
        bars = _load_bars_from_server_kline_cache(sym, kline, periods, days)
    elif str(market_data_source or "auto").strip().lower() not in {"", "auto", "longbridge", "longport"}:
        fetch_days = days if periods <= 0 else max(30, periods * 2)
        bars = _fetch_public_market_bars(sym, fetch_days, kline, limit=periods, source=market_data_source)
        bars = bars[-periods:] if periods > 0 and len(bars) > periods else bars
    elif periods > 0:
        bars = _fetch_bars_by_periods(
            sym,
            periods,
            kline,
            owner_id=_effective_market_owner_id(),
        )
        bars = bars[-periods:] if len(bars) > periods else bars
    else:
        bars = _fetch_bars_calendar_days(sym, days, kline)
    if not bars:
        raise HTTPException(status_code=400, detail="无法获取历史数据")
    return bars


def _backtest_compare_core(
    symbol: str,
    bars: list[Bar],
    *,
    periods: int,
    days: int,
    kline: BacktestKline,
    initial_capital: float,
    execution_mode: Literal["next_open", "bar_close"],
    slippage_bps: float,
    commission_bps: float | None,
    stamp_duty_bps: float | None,
    walk_forward_windows: int,
    ml_filter_enabled: bool,
    ml_model_type: Literal["logreg", "random_forest", "gbdt"],
    ml_threshold: float,
    ml_horizon_days: int,
    ml_train_ratio: float,
    include_trades: bool,
    trade_limit: int,
    trade_offset: int,
    strategy_key: str | None,
    strategy_keys: list[str] | None,
    include_best_kline: bool,
    strategy_params_map: dict[str, dict[str, Any]] | None,
    include_bars_in_response: bool,
) -> dict[str, Any]:
    if execution_mode not in {"next_open", "bar_close"}:
        raise HTTPException(status_code=400, detail="execution_mode 仅支持 next_open / bar_close")
    slippage_bps = max(0.0, min(float(slippage_bps), 200.0))
    if commission_bps is not None:
        commission_bps = max(0.0, min(float(commission_bps), 500.0))
    if stamp_duty_bps is not None:
        stamp_duty_bps = max(0.0, min(float(stamp_duty_bps), 500.0))
    walk_forward_windows = max(1, min(int(walk_forward_windows), 12))
    ml_threshold = max(0.5, min(float(ml_threshold), 0.95))
    ml_horizon_days = max(1, min(int(ml_horizon_days), 30))
    ml_train_ratio = max(0.5, min(float(ml_train_ratio), 0.9))
    trade_limit = max(1, min(int(trade_limit), 500))
    trade_offset = max(0, int(trade_offset))

    ml_prob_map: dict[str, float] = {}
    ml_walk_forward: dict[str, Any] = {}
    if ml_filter_enabled:
        try:
            effective_commission_bps = float(commission_bps) if commission_bps is not None else 3.0
            effective_stamp_duty_bps = float(stamp_duty_bps) if stamp_duty_bps is not None else 0.0
            estimated_round_trip_cost_bps = max(
                0.0,
                (float(slippage_bps) + effective_commission_bps) * 2.0 + effective_stamp_duty_bps,
            )
            ml_prob_map, ml_walk_forward = _build_ml_probability_map(
                bars=bars,
                model_type=ml_model_type,
                horizon_days=ml_horizon_days,
                transaction_cost_bps=estimated_round_trip_cost_bps,
                train_ratio=ml_train_ratio,
                walk_forward_windows=walk_forward_windows,
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"ML过滤器初始化失败: {e}")

    all_strategies = list_strategy_names()
    # Analog Forecast is intentionally kept out of the generic daily strategy
    # registry used by Auto Trader. The backtest center exposes it through a
    # dedicated intraday execution path instead.
    if "analog_forecast" not in all_strategies:
        all_strategies.append("analog_forecast")
    requested_strategy_keys = [
        str(value or "").strip().lower()
        for value in (strategy_keys or [])
        if str(value or "").strip()
    ]
    if requested_strategy_keys:
        unknown = [key for key in requested_strategy_keys if key not in all_strategies]
        if unknown:
            raise HTTPException(status_code=400, detail=f"未知策略: {','.join(unknown)}")
        strategies = list(dict.fromkeys(requested_strategy_keys))
    elif strategy_key:
        s = str(strategy_key).strip().lower()
        if s not in all_strategies:
            raise HTTPException(status_code=400, detail=f"未知策略: {strategy_key}")
        strategies = [s]
    else:
        strategies = all_strategies
    results: list[dict[str, Any]] = []
    curves: dict[str, dict[str, Any]] = {}
    trades_by_strategy: dict[str, list[Any]] = {}

    def _params_for(name: str) -> dict[str, Any] | None:
        if not strategy_params_map:
            return None
        raw = strategy_params_map.get(name)
        return raw if isinstance(raw, dict) else None

    def _run_engine_for(strategy_name: str, bars_slice):
        sp = _params_for(strategy_name)
        if strategy_name == "analog_forecast":
            from api.services.analog_forecast_service import build_analog_strategy_fn

            # Backtest Analog Forecast on the same regular-session universe as
            # the live entry/exit rules unless the caller explicitly opts in
            # to the full extended-hours stream.
            analog_params = {"session_mode": "rth", **(sp if isinstance(sp, dict) else {})}
            sfn = build_analog_strategy_fn(
                symbol=str(symbol),
                kline=str(kline),
                config=analog_params,
                min_prob_up=float(analog_params.get("min_prob_up", 0.62) or 0.62),
                min_analog_agreement=float(analog_params.get("min_analog_agreement", 0.60) or 0.60),
                min_expected_return_bps=float(analog_params.get("min_expected_return_bps", 25.0) or 25.0),
                commission_bps=float(commission_bps if commission_bps is not None else 3.0),
                slippage_bps=float(slippage_bps),
            )
        else:
            sfn = get_strategy(strategy_name, sp)

        def _signal_filter(action: str, bars_so_far: list[Bar], position: int) -> bool:
            if not ml_filter_enabled:
                return True
            if action != "buy":
                return True
            d = str(bars_so_far[-1].date)
            p = ml_prob_map.get(d)
            if p is None:
                return False
            return p >= ml_threshold

        engine = BacktestEngine(
            bars=bars_slice,
            symbol=symbol,
            strategy_name=sfn.__name__,
            strategy_fn=sfn,
            initial_capital=initial_capital,
            execution_mode=execution_mode,
            slippage_bps=slippage_bps,
            commission_bps=commission_bps,
            stamp_duty_bps=stamp_duty_bps,
            signal_filter=_signal_filter if ml_filter_enabled else None,
        )
        return engine.run()

    for sname in strategies:
        try:
            r = _run_engine_for(sname, bars)
            peak = 0.0
            points: list[dict[str, Any]] = []
            for pt in r.equity_curve:
                eq = float(pt["equity"])
                peak = max(peak, eq)
                dd = ((peak - eq) / peak * 100) if peak > 0 else 0.0
                points.append(
                    {
                        "date": pt["date"],
                        "equity": round(eq, 2),
                        "drawdown_pct": round(dd, 2),
                    }
                )
            curves[r.strategy_name] = {"strategy": r.strategy_name, "points": points}
            trades_by_strategy[r.strategy_name] = list(r.trades or [])

            row = {
                "strategy_key": sname,
                "strategy": r.strategy_name,
                "total_return_pct": round(r.total_return_pct, 2),
                "annual_return_pct": round(r.annual_return_pct, 2),
                "max_drawdown_pct": round(r.max_drawdown_pct, 2),
                "sharpe_ratio": round(r.sharpe_ratio, 2),
                "win_rate_pct": round(r.win_rate_pct, 2),
                "profit_factor": round(r.profit_factor, 2),
                "total_trades": r.total_trades,
                "total_commission": round(r.total_commission, 2),
                "total_stamp_duty": round(r.total_stamp_duty, 2),
                "total_cost_pct_initial": round(r.total_cost_pct_initial, 4),
                "fee_breakdown": {k: round(float(v), 2) for k, v in (r.fee_breakdown or {}).items()},
            }
            if include_trades:
                trades_all = [
                    {
                        "symbol": t.symbol,
                        "entry_date": str(t.entry_date),
                        "exit_date": str(t.exit_date),
                        "entry_price": round(float(t.entry_price), 4),
                        "exit_price": round(float(t.exit_price), 4),
                        "quantity": int(t.quantity),
                        "direction": t.direction,
                        "pnl": round(float(t.pnl), 2),
                        "pnl_pct": round(float(t.pnl_pct), 2),
                        "hold_days": int(t.hold_days),
                    }
                    for t in r.trades
                ]
                row["trades"] = trades_all[trade_offset: trade_offset + trade_limit]
                row["trades_pagination"] = {
                    "offset": trade_offset,
                    "limit": trade_limit,
                    "total": len(trades_all),
                    "has_more": (trade_offset + trade_limit) < len(trades_all),
                }

            if walk_forward_windows > 1 and len(bars) >= walk_forward_windows * 40:
                win_size = len(bars) // walk_forward_windows
                wf_returns: list[float] = []
                wf_sharpes: list[float] = []
                wf_drawdowns: list[float] = []
                for i in range(walk_forward_windows):
                    start = i * win_size
                    end = (i + 1) * win_size if i < walk_forward_windows - 1 else len(bars)
                    seg = bars[start:end]
                    if len(seg) < 30:
                        continue
                    wr = _run_engine_for(sname, seg)
                    wf_returns.append(float(wr.total_return_pct))
                    wf_sharpes.append(float(wr.sharpe_ratio))
                    wf_drawdowns.append(float(wr.max_drawdown_pct))
                if wf_returns:
                    row["wf_avg_return_pct"] = round(sum(wf_returns) / len(wf_returns), 2)
                    row["wf_avg_sharpe"] = round(sum(wf_sharpes) / len(wf_sharpes), 2)
                    row["wf_avg_max_drawdown_pct"] = round(sum(wf_drawdowns) / len(wf_drawdowns), 2)
                    row["wf_positive_windows"] = sum(1 for x in wf_returns if x > 0)
                    row["wf_windows"] = len(wf_returns)

            results.append(row)
        except Exception as e:
            results.append({"strategy": sname, "error": str(e)})
    results.sort(
        key=lambda x: (
            x.get("wf_avg_return_pct", -9999),
            x.get("total_return_pct", -9999),
        ),
        reverse=True,
    )
    best_curve = None
    for row in results:
        if "error" in row:
            continue
        best_curve = curves.get(row["strategy"])
        if best_curve:
            break
    best_kline = None
    if include_best_kline and best_curve:
        best_strategy_name = str(best_curve.get("strategy", ""))
        best_trades = trades_by_strategy.get(best_strategy_name, [])
        buy_marks: list[dict[str, Any]] = []
        sell_marks: list[dict[str, Any]] = []
        for t in best_trades:
            buy_marks.append(
                {
                    "date": str(t.entry_date),
                    "price": round(float(t.entry_price), 4),
                    "quantity": int(t.quantity),
                }
            )
            sell_marks.append(
                {
                    "date": str(t.exit_date),
                    "price": round(float(t.exit_price), 4),
                    "quantity": int(t.quantity),
                    "pnl": round(float(t.pnl), 2),
                    "pnl_pct": round(float(t.pnl_pct), 2),
                }
            )
        best_kline = {
            "strategy": best_strategy_name,
            "dates": [str(b.date) for b in bars],
            "ohlc": [
                [
                    round(float(b.open), 4),
                    round(float(b.close), 4),
                    round(float(b.low), 4),
                    round(float(b.high), 4),
                ]
                for b in bars
            ],
            "buy_marks": buy_marks,
            "sell_marks": sell_marks,
        }
    benchmark_curve = None
    if bars:
        base_close = float(bars[0].close) if float(bars[0].close) > 0 else 0.0
        if base_close > 0:
            benchmark_points: list[dict[str, Any]] = []
            for b in bars:
                bench_equity = float(initial_capital) * (float(b.close) / base_close)
                benchmark_points.append(
                    {
                        "date": str(b.date),
                        "equity": round(bench_equity, 2),
                    }
                )
            benchmark_curve = {
                "strategy": "buy_and_hold",
                "points": benchmark_points,
            }
    out: dict[str, Any] = {
        "symbol": symbol,
        "days": days,
        "periods": periods if periods > 0 else len(bars),
        "kline": kline,
        "initial_capital": initial_capital,
        "execution": {
            "mode": execution_mode,
            "slippage_bps": slippage_bps,
            "commission_bps_override": commission_bps,
            "stamp_duty_bps_override": stamp_duty_bps,
        },
        "ml_filter": {
            "enabled": ml_filter_enabled,
            "model_type": ml_model_type,
            "threshold": ml_threshold,
            "horizon_days": ml_horizon_days,
            "train_ratio": ml_train_ratio,
            "probability_coverage": len(ml_prob_map),
            "label_transaction_cost_bps": round(
                max(
                    0.0,
                    (float(slippage_bps) + (float(commission_bps) if commission_bps is not None else 3.0)) * 2.0
                    + (float(stamp_duty_bps) if stamp_duty_bps is not None else 0.0),
                ),
                4,
            ),
            "walk_forward": ml_walk_forward,
        },
        "walk_forward_windows": walk_forward_windows,
        "results": results,
        "best_curve": best_curve,
        "benchmark_curve": benchmark_curve,
        "best_kline": best_kline,
        "strategy_params_applied": strategy_params_map or {},
    }
    if include_bars_in_response:
        out["bars_snapshot"] = [
            {
                "date": b.date.isoformat() if hasattr(b.date, "isoformat") else str(b.date),
                "open": float(b.open),
                "high": float(b.high),
                "low": float(b.low),
                "close": float(b.close),
                "volume": float(b.volume),
            }
            for b in bars
        ]
    return out


def auto_trader_strong_stocks(
    market: Literal["us", "hk", "cn"] = "us",
    limit: int = 8,
    kline: BacktestKline = "1d",
    owner_id: str | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    market_norm = str(market or "us").lower()
    scoped_owner = str(owner_id or "").strip().lower()
    scoped_trader = _auto_trader_service_for_owner(scoped_owner) if scoped_owner else auto_trader
    cache_key = _strong_stocks_cache_key(str(market_norm), max(1, int(limit)), str(kline))
    runtime = _auto_trader_runtime_status()
    # The process-wide runtime snapshot is not account-scoped.  Never use it
    # as the source for an owner-scoped request, otherwise another worker's
    # market can leak into this account's strong-stock list.
    summary = None if scoped_owner else (runtime.get("last_scan_summary") if isinstance(runtime, dict) else None)
    if scoped_owner:
        # The running worker's runtime JSON is account scoped and contains the
        # full ranked rows.  Prefer it over the compact audit snapshot.
        context = _resolve_worker_account_context(scoped_owner)
        scoped_runtime = _auto_trader_worker_runtime_for_owner(scoped_owner)
        scoped_summary = None
        scoped_by_market = scoped_runtime.get("last_scan_summary_by_market") if isinstance(scoped_runtime, dict) else None
        if isinstance(scoped_by_market, dict) and isinstance(scoped_by_market.get(market_norm), dict):
            scoped_summary = scoped_by_market.get(market_norm)
        if not isinstance(scoped_summary, dict):
            scoped_summary = scoped_runtime.get("last_scan_summary") if isinstance(scoped_runtime, dict) else None
        if not isinstance(scoped_summary, dict):
            scoped_status = scoped_trader.get_status()
            scoped_summary = scoped_status.get("last_scan_summary") if isinstance(scoped_status, dict) else None
        if isinstance(scoped_summary, dict):
            summary = scoped_summary
        if not isinstance(summary, dict):
            summary = load_latest_scan_audit(
                owner_id=scoped_owner,
                account_id=context.get("account_id"),
                broker_provider=context.get("broker_provider"),
            )
        if not isinstance(summary, dict) or str(summary.get("scan_round_market") or "").strip().lower() != market_norm:
            audits = load_latest_scan_audits_by_market(
                owner_id=scoped_owner,
                account_id=context.get("account_id"),
                broker_provider=context.get("broker_provider"),
            )
            if isinstance(audits.get(market_norm), dict):
                summary = audits[market_norm]
    # Multi-market workers expose one completed summary per channel.  Select
    # the requested market before falling back to the legacy last summary.
    summary_by_market = runtime.get("last_scan_summary_by_market") if isinstance(runtime, dict) else None
    if not scoped_owner and isinstance(summary_by_market, dict):
        market_summary = summary_by_market.get(market_norm)
        if isinstance(market_summary, dict):
            summary = market_summary
    worker_last_scan_summary_at = summary.get("scan_time") if isinstance(summary, dict) else None
    cached_fresh = None if scoped_owner else _strong_stocks_cache_get(cache_key, allow_stale=False)
    if cached_fresh:
        diagnostics = cached_fresh.get("diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = {}
            cached_fresh["diagnostics"] = diagnostics
        diagnostics["cache_hit"] = True
        diagnostics["cache_stale"] = False
        diagnostics["rate_limited"] = False
        emit_metric(
            event="api.auto_trader.strong_stocks",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline), "source": "cache_fresh"},
            extra={"count": int(cached_fresh.get("count", 0))},
        )
        return _strong_stocks_response_attach_worker_scan_time(cached_fresh, worker_last_scan_summary_at)
    raw_worker_rows = summary.get("strong_stocks", []) if isinstance(summary, dict) else []
    if not isinstance(raw_worker_rows, list):
        raw_worker_rows = []
    summary_scan_mkt = str(summary.get("scan_round_market") or "").strip().lower() if isinstance(summary, dict) else ""
    worker_market_mismatch = bool(summary_scan_mkt and summary_scan_mkt != market_norm)
    if worker_market_mismatch:
        rows = []
    else:
        rows = [x for x in raw_worker_rows if _strong_stock_row_matches_market(x, market_norm)]
    strong_symbols_suffix_filtered = 0
    if (
        not worker_market_mismatch
        and raw_worker_rows
        and isinstance(summary, dict)
        and int(summary.get("strong_count", 0) or 0) > 0
        and not rows
    ):
        strong_symbols_suffix_filtered = len([x for x in raw_worker_rows if isinstance(x, dict)])
    skipped = summary.get("skipped", {}) if isinstance(summary, dict) else {}
    if not isinstance(skipped, dict):
        skipped = {}
    decision_log = summary.get("decision_log", []) if isinstance(summary, dict) else []
    if not isinstance(decision_log, list):
        decision_log = []
    score_error_examples: list[dict[str, Any]] = []
    for row in decision_log:
        if not isinstance(row, dict):
            continue
        reason = str(row.get("reason", ""))
        if "score_error" not in reason:
            continue
        score_error_examples.append(
            {
                "symbol": str(row.get("symbol", "")),
                "side": str(row.get("side", "")),
                "reason": reason,
            }
        )
        if len(score_error_examples) >= 5:
            break
    worker_runtime = runtime.get("worker", {}) if isinstance(runtime, dict) else {}
    if not isinstance(worker_runtime, dict):
        worker_runtime = {}
    source = "worker_last_scan_summary"
    if rows:
        out = {
            "market": market,
            "kline": kline,
            "count": min(len(rows), max(1, int(limit))),
            "items": rows[: max(1, int(limit))],
            "source": source,
            "scan_time": summary.get("scan_time") if isinstance(summary, dict) else None,
            "worker_running": bool(runtime.get("worker_running")) if isinstance(runtime, dict) else False,
            "diagnostics": {
                "strong_count": summary.get("strong_count", 0) if isinstance(summary, dict) else 0,
                "score_error": int(skipped.get("score_error", 0) or 0),
                "no_signal": int(skipped.get("no_signal", 0) or 0),
                "ml_filter": int(skipped.get("ml_filter", 0) or 0),
                "duplicate_guard": int(skipped.get("duplicate_guard", 0) or 0),
                "last_manual_scan_error": worker_runtime.get("last_manual_scan_error"),
                "worker_updated_at": worker_runtime.get("updated_at"),
                "score_error_examples": score_error_examples,
                "invalid_symbol_errors": (summary.get("invalid_symbol_errors", []) if isinstance(summary, dict) else [])[:5],
                "no_signal_diagnostics": summary.get("no_signal_diagnostics", {}) if isinstance(summary, dict) else {},
                "worker_scan_round_market": summary_scan_mkt or None,
                "requested_market": market_norm,
                "worker_market_mismatch": worker_market_mismatch,
                "strong_symbols_suffix_filtered": strong_symbols_suffix_filtered,
                "fallback_used": False,
                "cache_hit": False,
                "cache_stale": False,
                "rate_limited": False,
                "refresh_scheduled": False,
            },
        }
        if not scoped_owner:
            _strong_stocks_cache_put(cache_key, out)
        emit_metric(
            event="api.auto_trader.strong_stocks",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline), "source": source},
            extra={"count": int(out.get("count", 0))},
        )
        return _strong_stocks_response_attach_worker_scan_time(out, worker_last_scan_summary_at)

    refresh_scheduled = False if scoped_owner else _schedule_strong_stocks_refresh(cache_key, market_norm, max(1, int(limit)), str(kline))
    cached_stale = None if scoped_owner else _strong_stocks_cache_get(cache_key, allow_stale=True)
    if cached_stale:
        diagnostics = cached_stale.get("diagnostics")
        if not isinstance(diagnostics, dict):
            diagnostics = {}
            cached_stale["diagnostics"] = diagnostics
        diagnostics["cache_hit"] = True
        diagnostics["cache_stale"] = True
        diagnostics["fallback_used"] = True
        diagnostics["refresh_scheduled"] = refresh_scheduled
        emit_metric(
            event="api.auto_trader.strong_stocks",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline), "source": "cache_stale_async_refresh"},
            extra={"count": int(cached_stale.get("count", 0)), "refresh_scheduled": bool(refresh_scheduled)},
        )
        return _strong_stocks_response_attach_worker_scan_time(cached_stale, worker_last_scan_summary_at)

    out = {
        "market": market,
        "kline": kline,
        "count": 0,
        "items": [],
        "source": "no_data_async_refresh",
        "scan_time": summary.get("scan_time") if isinstance(summary, dict) else None,
        "worker_running": bool(runtime.get("worker_running")) if isinstance(runtime, dict) else False,
        "diagnostics": {
            "strong_count": summary.get("strong_count", 0) if isinstance(summary, dict) else 0,
            "score_error": int(skipped.get("score_error", 0) or 0),
            "no_signal": int(skipped.get("no_signal", 0) or 0),
            "ml_filter": int(skipped.get("ml_filter", 0) or 0),
            "duplicate_guard": int(skipped.get("duplicate_guard", 0) or 0),
            "last_manual_scan_error": worker_runtime.get("last_manual_scan_error"),
            "worker_updated_at": worker_runtime.get("updated_at"),
            "score_error_examples": score_error_examples,
            "invalid_symbol_errors": (summary.get("invalid_symbol_errors", []) if isinstance(summary, dict) else [])[:5],
            "no_signal_diagnostics": summary.get("no_signal_diagnostics", {}) if isinstance(summary, dict) else {},
            "worker_scan_round_market": summary_scan_mkt or None,
            "requested_market": market_norm,
            "worker_market_mismatch": worker_market_mismatch,
            "strong_symbols_suffix_filtered": strong_symbols_suffix_filtered,
            "fallback_used": True,
            "cache_hit": False,
            "cache_stale": False,
            "rate_limited": False,
            "refresh_scheduled": refresh_scheduled,
        },
    }
    emit_metric(
        event="api.auto_trader.strong_stocks",
        ok=True,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        tags={"market": str(market), "kline": str(kline), "source": "no_data_async_refresh"},
        extra={"count": 0, "refresh_scheduled": bool(refresh_scheduled)},
    )
    return _strong_stocks_response_attach_worker_scan_time(out, worker_last_scan_summary_at)


def auto_trader_strategy_score(
    symbol: str,
    days: int = 120,
    kline: BacktestKline = "1d",
) -> dict[str, Any]:
    raise HTTPException(
        status_code=409,
        detail={
            "error": "worker_mode_only",
            "message": "策略打分已迁移到独立进程，API 主进程不再直接调用自动交易引擎。",
            "suggestion": "请通过 worker 运行周期扫描，不在 API 进程做即时评分。",
        },
    )


_AUTO_TRADER_CHART_PERIODS: dict[str, tuple[str, int, int]] = {
    "1m": ("1m", 1, 390),
    "5m": ("5m", 5, 390),
    "15m": ("15m", 15, 390),
    "1h": ("1h", 45, 360),
    "4h": ("4h", 180, 300),
    "1d": ("1d", 365, 365),
    "1w": ("1w", 1825, 260),
    "1mo": ("1mo", 3650, 180),
    # Annual candles are intentionally aggregated from daily bars so the chart
    # always has one candle per calendar year across all instruments.
    "1y": ("1d", 3650, 30),
}


def _aggregate_chart_bars(
    bars: list[Bar],
    bucket_key: Callable[[datetime], tuple[Any, datetime]],
) -> list[Bar]:
    """Aggregate sorted OHLCV bars into chart-period buckets."""
    grouped: dict[Any, Bar] = {}
    for bar in sorted(bars, key=lambda item: item.date):
        raw_date = bar.date if isinstance(bar.date, datetime) else coerce_bar_datetime(bar.date)
        key, bucket_date = bucket_key(raw_date)
        current = grouped.get(key)
        if current is None:
            grouped[key] = Bar(
                date=bucket_date,
                open=float(bar.open),
                high=float(bar.high),
                low=float(bar.low),
                close=float(bar.close),
                volume=float(bar.volume),
            )
            continue
        current.high = max(float(current.high), float(bar.high))
        current.low = min(float(current.low), float(bar.low))
        current.close = float(bar.close)
        current.volume = float(current.volume) + float(bar.volume)
    return [grouped[key] for key in sorted(grouped)]


def _calendar_week_bucket(raw_date: datetime) -> tuple[tuple[int, int], datetime]:
    day = raw_date.date()
    monday = day - timedelta(days=day.weekday())
    iso_year, iso_week, _ = monday.isocalendar()
    return (iso_year, iso_week), datetime.combine(monday, dt_time.min)


def _calendar_month_bucket(raw_date: datetime) -> tuple[tuple[int, int], datetime]:
    return (raw_date.year, raw_date.month), datetime(raw_date.year, raw_date.month, 1)


def _intraday_bucket(minutes: int, symbol: str = "") -> Callable[[datetime], tuple[Any, datetime]]:
    interval = max(1, int(minutes))
    symbol_norm = str(symbol or "").strip().upper()
    is_us = symbol_norm.endswith(".US") or ("." not in symbol_norm and not symbol_norm.isdigit())

    def bucket(raw_date: datetime) -> tuple[int, datetime]:
        # Longbridge timestamps are normalized to UTC. Align US bars to the
        # regular session (09:30 ET); other markets use UTC calendar buckets.
        if is_us:
            local = raw_date.replace(tzinfo=timezone.utc).astimezone(_ET) if raw_date.tzinfo is None else raw_date.astimezone(_ET)
            session_open = datetime.combine(local.date(), dt_time(9, 30), tzinfo=_ET)
        else:
            local = raw_date.replace(tzinfo=timezone.utc) if raw_date.tzinfo is None else raw_date.astimezone(timezone.utc)
            session_open = datetime.combine(local.date(), dt_time.min, tzinfo=timezone.utc)
        bucket_index = max(0, int((local - session_open).total_seconds() // 60) // interval)
        bucket_start = session_open + timedelta(minutes=bucket_index * interval)
        return (local.date().toordinal(), bucket_index), bucket_start.astimezone(timezone.utc).replace(tzinfo=None)

    return bucket


def _chart_bars_match_period(bars: list[Bar], period: str) -> bool:
    """Reject silent provider fallbacks that return daily bars for another period."""
    if len(bars) < 2:
        return False
    ordered = sorted(bars, key=lambda item: item.date)
    gaps = [
        (ordered[idx].date - ordered[idx - 1].date).total_seconds()
        for idx in range(1, len(ordered))
        if isinstance(ordered[idx].date, datetime) and isinstance(ordered[idx - 1].date, datetime)
    ]
    gaps = [gap for gap in gaps if gap > 0]
    if not gaps:
        return False
    period_norm = str(period or "").strip().lower()
    if period_norm == "1w":
        return sum(gap >= 4 * 86400 for gap in gaps) >= max(1, len(gaps) // 2)
    if period_norm == "1mo":
        return sum(gap >= 20 * 86400 for gap in gaps) >= max(1, len(gaps) // 2)
    if period_norm == "4h":
        # A valid intraday series has at least one same-session gap below one day.
        return any(gap <= 8 * 3600 for gap in gaps)
    return True


_AUTO_TRADER_PUBLIC_QUOTE_CACHE_LOCK = threading.RLock()
_AUTO_TRADER_PUBLIC_QUOTE_CACHE: OrderedDict[tuple[str, ...], tuple[float, float, dict[str, Any]]] = OrderedDict()
_AUTO_TRADER_PUBLIC_QUOTE_CACHE_MAX_ENTRIES = max(
    16, int(os.getenv("AUTO_TRADER_PUBLIC_QUOTE_CACHE_MAX_ENTRIES", "128"))
)
_AUTO_TRADER_PUBLIC_QUOTE_INFLIGHT: dict[tuple[str, ...], threading.Event] = {}
_AUTO_TRADER_PUBLIC_QUOTE_TTL_SECONDS = 15.0
_AUTO_TRADER_PUBLIC_QUOTE_EMPTY_TTL_SECONDS = 30.0
_AUTO_TRADER_PUBLIC_QUOTE_WAIT_SECONDS = 8.0


def _auto_trader_public_quotes(normalized: list[str]) -> dict[str, Any]:
    """Read a shared public snapshot without touching Longbridge QuoteContext."""
    key = tuple(normalized)
    now = time.monotonic()
    with _AUTO_TRADER_PUBLIC_QUOTE_CACHE_LOCK:
        cached = _AUTO_TRADER_PUBLIC_QUOTE_CACHE.get(key)
        if cached is not None and cached[0] > now:
            _AUTO_TRADER_PUBLIC_QUOTE_CACHE.move_to_end(key)
            out = dict(cached[2])
            out["cache_hit"] = True
            out["cache_age_seconds"] = round(max(0.0, now - cached[1]), 3)
            return out
        event = _AUTO_TRADER_PUBLIC_QUOTE_INFLIGHT.get(key)
        if event is None:
            event = threading.Event()
            _AUTO_TRADER_PUBLIC_QUOTE_INFLIGHT[key] = event
            refresh_owner = True
        else:
            refresh_owner = False

    if not refresh_owner:
        event.wait(_AUTO_TRADER_PUBLIC_QUOTE_WAIT_SECONDS)
        with _AUTO_TRADER_PUBLIC_QUOTE_CACHE_LOCK:
            cached = _AUTO_TRADER_PUBLIC_QUOTE_CACHE.get(key)
            if cached is not None:
                _AUTO_TRADER_PUBLIC_QUOTE_CACHE.move_to_end(key)
                out = dict(cached[2])
                out["cache_hit"] = True
                out["cache_age_seconds"] = round(max(0.0, time.monotonic() - cached[1]), 3)
                return out
        return {
            "items": [{"symbol": symbol, "available": False, "source": "public_market"} for symbol in normalized],
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "source_mode": "public_fallback",
            "source": "public_fallback",
            "refresh_interval_seconds": int(_AUTO_TRADER_PUBLIC_QUOTE_EMPTY_TTL_SECONDS),
            "longbridge_requested": False,
            "cache_hit": False,
            "reason": "public_quote_refresh_inflight",
        }

    try:
        response = get_public_market_data_service().quote(normalized, source="auto")
        raw_items = response.get("items") if isinstance(response, dict) else []
        by_symbol = {
            str(item.get("symbol") or "").strip().upper(): item
            for item in raw_items
            if isinstance(item, dict) and str(item.get("symbol") or "").strip()
        }
        items: list[dict[str, Any]] = []
        for symbol in normalized:
            public_item = by_symbol.get(symbol)
            if not isinstance(public_item, dict):
                items.append({"symbol": symbol, "available": False, "source": "public_market"})
                continue
            item = {
                "symbol": symbol,
                "last": public_item.get("last"),
                "change_pct": public_item.get("change_pct"),
                "price_type": public_item.get("price_type") or "公共行情",
                "prev_close": public_item.get("prev_close"),
                "source": public_item.get("source") or "public_market",
                "source_label": public_item.get("source_label"),
                "as_of": public_item.get("as_of"),
                "available": public_item.get("last") is not None,
                "realtime": bool(public_item.get("realtime", False)),
                "delayed_or_best_effort": True,
                "cache": bool(public_item.get("cache", False)),
            }
            items.append(item)
        available = any(bool(item.get("available")) for item in items)
        payload = {
            "items": items,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "source_mode": "public_fallback",
            "source": "public_fallback",
            "source_label": ", ".join(
                dict.fromkeys(
                    str(item.get("source_label") or item.get("source") or "公共行情").strip()
                    for item in items
                    if item.get("available")
                )
            )
            or "公共行情",
            "refresh_interval_seconds": int(
                _AUTO_TRADER_PUBLIC_QUOTE_TTL_SECONDS
                if available
                else _AUTO_TRADER_PUBLIC_QUOTE_EMPTY_TTL_SECONDS
            ),
            "longbridge_requested": False,
            "provider_error_count": len(response.get("errors") or []) if isinstance(response, dict) else 1,
        }
    except Exception as exc:
        payload = {
            "items": [{"symbol": symbol, "available": False, "source": "public_market"} for symbol in normalized],
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "source_mode": "public_fallback",
            "source": "public_fallback",
            "source_label": "公共行情",
            "refresh_interval_seconds": int(_AUTO_TRADER_PUBLIC_QUOTE_EMPTY_TTL_SECONDS),
            "longbridge_requested": False,
            "provider_error_count": 1,
            "reason": str(exc)[:300],
        }

    stored_at = time.monotonic()
    ttl = (
        _AUTO_TRADER_PUBLIC_QUOTE_TTL_SECONDS
        if any(bool(item.get("available")) for item in payload["items"])
        else _AUTO_TRADER_PUBLIC_QUOTE_EMPTY_TTL_SECONDS
    )
    with _AUTO_TRADER_PUBLIC_QUOTE_CACHE_LOCK:
        _AUTO_TRADER_PUBLIC_QUOTE_CACHE.pop(key, None)
        _AUTO_TRADER_PUBLIC_QUOTE_CACHE[key] = (stored_at + ttl, stored_at, payload)
        expired = [cache_key for cache_key, item in _AUTO_TRADER_PUBLIC_QUOTE_CACHE.items() if item[0] <= stored_at]
        for cache_key in expired:
            _AUTO_TRADER_PUBLIC_QUOTE_CACHE.pop(cache_key, None)
        while len(_AUTO_TRADER_PUBLIC_QUOTE_CACHE) > _AUTO_TRADER_PUBLIC_QUOTE_CACHE_MAX_ENTRIES:
            _AUTO_TRADER_PUBLIC_QUOTE_CACHE.popitem(last=False)
        waiter = _AUTO_TRADER_PUBLIC_QUOTE_INFLIGHT.pop(key, None)
        if waiter is not None:
            waiter.set()
    out = dict(payload)
    out["cache_hit"] = False
    out["cache_age_seconds"] = 0.0
    return out


def auto_trader_live_quotes(
    symbols: list[str],
    owner_id: str | None = None,
    source: Literal["broker", "public"] = "broker",
) -> dict[str, Any]:
    """Read current quotes for displayed strong stocks without running a scan."""
    normalized = list(dict.fromkeys(str(symbol or "").strip().upper() for symbol in symbols if str(symbol or "").strip()))[:30]
    if not normalized:
        return {
            "items": [],
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "source_mode": "public_fallback" if source == "public" else "broker",
            "longbridge_requested": source != "public",
        }
    if source == "public":
        return _auto_trader_public_quotes(normalized)

    def read_quote(symbol: str) -> dict[str, Any]:
        quote = _quote_last(symbol, allow_public=True, owner_id=owner_id) or {}
        return {
            "symbol": symbol,
            "last": quote.get("last"),
            "change_pct": quote.get("change_pct"),
            "price_type": quote.get("price_type"),
            "prev_close": quote.get("prev_close"),
            "source": quote.get("source") or "realtime_quote",
            "available": quote.get("last") is not None,
        }

    # Quotes can fall back to remote market-data providers. Limit concurrency so
    # opening the page does not monopolize broker connections.
    with ThreadPoolExecutor(max_workers=min(6, len(normalized))) as executor:
        items = list(executor.map(read_quote, normalized))
    return {"items": items, "updated_at": datetime.now(timezone.utc).isoformat()}


def auto_trader_market_chart(symbol: str, period: str = "1d", owner_id: str | None = None) -> dict[str, Any]:
    """Return a bounded OHLC window for the strong-stock detail chart."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol_required")
    selected_period = str(period or "1d").strip().lower()
    profile = _AUTO_TRADER_CHART_PERIODS.get(selected_period)
    if not profile:
        raise HTTPException(status_code=400, detail="unsupported_chart_period")
    kline, days, limit = profile

    def fetch_broker_bars(chart_kline: str) -> list[Bar]:
        try:
            return _fetch_bars_calendar_days(sym, days, chart_kline, owner_id=owner_id)
        except Exception as exc:
            logger.info("auto-trader chart broker fetch unavailable symbol=%s kline=%s: %s", sym, chart_kline, exc)
            return []

    def fetch_public_bars(chart_kline: str) -> list[Bar]:
        try:
            return _fetch_public_market_bars(sym, days, chart_kline, limit=0)
        except Exception as exc:
            logger.info("auto-trader chart public fetch unavailable symbol=%s kline=%s: %s", sym, chart_kline, exc)
            return []

    try:
        # Longbridge supports native weekly/monthly candles. Public providers
        # are only used if the broker source cannot provide the requested
        # period, and their returned spacing is validated to catch daily data
        # silently returned for an unsupported interval.
        if selected_period in {"1w", "1mo"}:
            bars = fetch_broker_bars(selected_period)
            source = "market_data"
            if not _chart_bars_match_period(bars, selected_period):
                bars = fetch_public_bars(selected_period)
                source = "public_market_data"
            if not _chart_bars_match_period(bars, selected_period):
                daily_bars = fetch_broker_bars("1d")
                daily_source = "market_data"
                if not daily_bars:
                    daily_bars = fetch_public_bars("1d")
                    daily_source = "public_market_data"
                if daily_bars:
                    bucket = _calendar_week_bucket if selected_period == "1w" else _calendar_month_bucket
                    bars = _aggregate_chart_bars(daily_bars, bucket)
                    source = f"{daily_source}+daily_aggregation"
                else:
                    bars = []
                    source = "market_data_unavailable"
        elif selected_period == "4h":
            bars = fetch_broker_bars(kline)
            source = "market_data"
            if not _chart_bars_match_period(bars, selected_period):
                hourly_bars = fetch_broker_bars("1h")
                if hourly_bars and _chart_bars_match_period(hourly_bars, selected_period):
                    bars = _aggregate_chart_bars(hourly_bars, _intraday_bucket(240, sym))
                    source = "market_data+hourly_aggregation"
                else:
                    bars = []
                    source = "market_data_unavailable"
        else:
            bars = fetch_broker_bars(kline)
            source = "market_data"
        if selected_period == "1y":
            annual: dict[int, Bar] = {}
            for bar in bars:
                raw_date = bar.date
                year = int(raw_date.year) if hasattr(raw_date, "year") else int(str(raw_date)[:4])
                current = annual.get(year)
                if current is None:
                    annual[year] = Bar(
                        date=datetime(year, 1, 1),
                        open=bar.open,
                        high=bar.high,
                        low=bar.low,
                        close=bar.close,
                        volume=bar.volume,
                    )
                    continue
                current.high = max(float(current.high), float(bar.high))
                current.low = min(float(current.low), float(bar.low))
                current.close = float(bar.close)
                current.volume = float(current.volume) + float(bar.volume)
            bars = [annual[year] for year in sorted(annual)]
            source = f"{source}+annual_aggregation"
        if len(bars) > limit:
            bars = bars[-limit:]
    except Exception as exc:
        logger.warning("auto-trader chart fetch failed symbol=%s period=%s: %s", sym, selected_period, exc)
        raise HTTPException(status_code=502, detail="chart_data_unavailable") from exc
    return {
        "symbol": sym,
        "period": selected_period,
        "kline": selected_period,
        "source_kline": kline,
        "range_days": days,
        "source": source,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "items": [
            {
                "date": bar.date.isoformat() if hasattr(bar.date, "isoformat") else str(bar.date),
                "open": float(bar.open),
                "high": float(bar.high),
                "low": float(bar.low),
                "close": float(bar.close),
                "volume": float(bar.volume),
            }
            for bar in bars
        ],
    }


def auto_trader_strategies() -> dict[str, Any]:
    items = list_strategy_metadata()
    return {"count": len(items), "items": items}


def auto_trader_readonly_diagnostics(symbol: str = "QQQ.US", owner_id: str | None = None) -> dict[str, Any]:
    sym = str(symbol or "QQQ.US").strip().upper() or "QQQ.US"
    cfg = _auto_trader_service_for_owner(owner_id).get_config()
    kline = str(cfg.get("kline") or "1d")

    def item(name: str, ok: bool, value: str, detail: Any = None, **extra: Any) -> dict[str, Any]:
        return {"name": name, "ok": bool(ok), "value": value, "detail": detail, **extra}

    def safe(name: str, fn: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        try:
            return fn()
        except Exception as e:
            return item(name, False, "失败", str(e))

    runtime = _auto_trader_runtime_status()
    safety = _stock_auto_trader_safety_status(owner_id=owner_id, config=cfg)
    account = safety.get("account") if isinstance(safety.get("account"), dict) else {}
    rows: list[dict[str, Any]] = [
        item(
            "账户连接",
            bool(account.get("account_connected")),
            f"{account.get('account_id') or '-'} / {account.get('broker_provider') or '-'}",
            f"quote {'ready' if account.get('quote_ready') else '-'} · trade {'ready' if account.get('trade_ready') else '-'}",
        ),
        item(
            "Worker状态",
            bool(runtime.get("worker_running") or runtime.get("supervisor_running")),
            "运行中" if (runtime.get("worker_running") or runtime.get("supervisor_running")) else "未运行",
            f"worker_pid {runtime.get('worker_pid') or '-'}",
        ),
    ]

    rows.append(
        safe(
            "行情Quote",
            lambda: (
                lambda q: item(
                    "行情Quote",
                    bool(q and q.get("last") is not None),
                    str(q.get("last") if q else "-"),
                    {"symbol": sym, "source": (q or {}).get("source") or (q or {}).get("price_type"), "change_pct": (q or {}).get("change_pct")},
                )
            )(_quote_last(sym, allow_public=True) or {}),
        )
    )
    rows.append(
        safe(
            "K线读取",
            lambda: (
                lambda bars: item(
                    "K线读取",
                    len(bars) > 0,
                    f"{len(bars)} 根",
                    {"symbol": sym, "kline": kline, "last_bar": (bars[-1].date.isoformat() if bars and hasattr(bars[-1].date, "isoformat") else str(bars[-1].date) if bars else None)},
                )
            )(_fetch_bars_calendar_days(sym, 10, kline)),
        )
    )
    rows.append(
        safe(
            "持仓读取",
            lambda: (
                lambda p: item(
                    "持仓读取",
                    bool(p.get("available", True)) and isinstance(p.get("positions"), list),
                    f"{len(p.get('positions') or [])} 条",
                    p.get("error") or "ok",
                )
            )(_get_positions_for_auto_trader(owner_id) or {}),
        )
    )

    signals = auto_trader_signals(status="all", owner_id=owner_id).get("items") or []
    latest_order = next((s for s in signals if isinstance(s, dict) and str(s.get("order_id") or "").strip()), None)
    if latest_order:
        oid = str(latest_order.get("order_id") or "").strip()
        rows.append(safe("订单查询", lambda: (lambda d: item("订单查询", bool(d), oid, d))(_get_order_status_for_auto_trader(oid))))
    else:
        rows.append(item("订单查询", False, "未验证", "没有最近 order_id；不会为体检创建测试订单。", skipped=True))

    notif_path = os.path.join(MCP_DIR, "notification_config.json")
    notif_cfg = _read_json_file(notif_path)
    prefs = load_notification_preferences()
    rows.append(
        item(
            "通知配置",
            bool(notif_cfg or prefs),
            "已读取" if (notif_cfg or prefs) else "未配置",
            {"notification_config": bool(notif_cfg), "preferences": bool(prefs), "path": notif_path},
        )
    )
    return {"ok": True, "symbol": sym, "checked_at": datetime.now().isoformat(), "items": rows}


def auto_trader_pair_backtest(
    market: Literal["us", "hk", "cn"] = "us",
    days: int = 180,
    kline: BacktestKline = "1d",
    initial_capital: float = 100000.0,
) -> dict[str, Any]:
    raise HTTPException(
        status_code=409,
        detail={
            "error": "worker_mode_only",
            "message": "组合回测已从 API 主进程下线，避免触发重型计算导致服务抖动。",
        },
    )


def auto_trader_scan_run(owner_id: str | None = None) -> dict[str, Any]:
    started = time.perf_counter()
    account_context = _auto_trader_signal_account_context(owner_id)
    runtime = _auto_trader_runtime_status()
    # A stopped Worker has no active account context to compare. Return the
    # actionable not-running response first; only reject when a live Worker
    # is actually running under another owner/account.
    if not runtime.get("worker_running") and not runtime.get("supervisor_running"):
        emit_metric(
            event="api.auto_trader.scan_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            extra={"error": "worker_not_running"},
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "worker_not_running",
                "message": "自动交易进程未运行，请先在 Setup 启动自动交易。",
            },
        )
    if account_context and not _runtime_matches_account_context(runtime, account_context):
        emit_metric(
            event="api.auto_trader.scan_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            extra={"error": "worker_account_context_mismatch", "account_context": account_context},
        )
        raise HTTPException(
            status_code=403,
            detail={
                "error": "worker_account_context_mismatch",
                "message": "current_worker_belongs_to_different_owner_account_context",
                "account_context": account_context,
            },
        )
    if not _is_auto_trader_supervisor_running():
        emit_metric(
            event="api.auto_trader.scan_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            extra={"error": "worker_not_running"},
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "worker_not_running",
                "message": "自动交易进程未运行，请先在 Setup 启动自动交易。",
            },
        )
    try:
        with open(AUTO_TRADER_WORKER_TRIGGER_SCAN_FILE, "w", encoding="utf-8") as f:
            f.write(datetime.now().isoformat())
    except Exception as e:
        emit_metric(
            event="api.auto_trader.scan_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            extra={"error": str(e)},
        )
        raise HTTPException(status_code=500, detail=f"manual_scan_trigger_failed: {e}") from e
    out = {"ok": True, "accepted": True, "mode": "worker_triggered"}
    emit_metric(
        event="api.auto_trader.scan_run",
        ok=True,
        elapsed_ms=(time.perf_counter() - started) * 1000.0,
        extra={"accepted": True},
    )
    return out


def _pending_signal_is_active(signal: dict[str, Any]) -> bool:
    """Return whether a pending signal is still actionable.

    Worker memory can outlive the persisted-signal loader, so the API must
    apply the expiry rule to both sources before exposing the action queue.
    """
    if str(signal.get("status") or "").strip().lower() != "pending":
        return False
    raw_expiry = signal.get("expires_at")
    if raw_expiry in (None, ""):
        return True
    try:
        expiry = datetime.fromisoformat(str(raw_expiry))
        now = datetime.now(expiry.tzinfo) if expiry.tzinfo else datetime.now()
        return now <= expiry
    except Exception:
        # An unparsable expiry should not make an actionable signal disappear;
        # the Worker confirm path still performs its own expiry check.
        return True


def auto_trader_signals(status: str = "all", owner_id: str | None = None) -> dict[str, Any]:
    account_context = _auto_trader_signal_account_context(owner_id)
    # For the action list, load the complete persisted set first.  Filtering
    # the disk source to ``pending`` before merging allowed a stale in-memory
    # pending row to resurrect a signal that the Worker had already marked
    # submitted/executed on disk.
    disk_status = "all" if str(status or "").strip().lower() == "pending" else status
    mem_items = [
        s
        for s in auto_trader.list_signals(status=status)
        if _row_matches_account_context(s if isinstance(s, dict) else None, account_context)
    ]
    disk_items = [
        s
        for s in load_persisted_signals(status=disk_status)
        if _row_matches_account_context(s if isinstance(s, dict) else None, account_context)
    ]

    merged: dict[str, dict[str, Any]] = {}
    for s in disk_items:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("signal_id") or "")
        if not sid:
            continue
        merged[sid] = s
    for s in mem_items:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("signal_id") or "")
        if not sid:
            continue
        merged.setdefault(sid, s)

    # `load_persisted_signals(status="pending")` already applies this rule,
    # but the in-memory Worker list does not mutate expired rows on its own.
    # Apply it after merging so stale memory entries cannot reappear in the
    # pending action list. They remain available through status=all/history.
    if str(status or "").strip().lower() == "pending":
        merged = {
            sid: row for sid, row in merged.items()
            if _pending_signal_is_active(row)
        }

    def _sort_key(x: dict[str, Any]) -> str:
        return str(x.get("created_at") or x.get("updated_at") or "")

    items = sorted(merged.values(), key=_sort_key, reverse=True)
    return {"status": status, "items": items, "account_context": account_context or None}


def _enqueue_worker_confirm_legacy_unused(signal_id: str, confirmation_token: str | None = None) -> None:
    """
    将用户确认请求投递给 Worker（文件队列）。
    Worker 消费该队列并调用 AutoTraderService.confirm_and_execute。
    """
    try:
        signal_id = str(signal_id or "").strip()
        if not signal_id:
            return
        queue_file = _auto_trader_confirm_queue_file()
        with _AUTO_TRADER_CONFIRM_QUEUE_LOCK:
            ids: list[str] = []
            if os.path.exists(queue_file):
                try:
                    raw = open(queue_file, "r", encoding="utf-8").read()
                    if raw.strip():
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            sigs = data.get("signal_ids") or data.get("signals") or []
                        else:
                            sigs = data
                        if isinstance(sigs, list):
                            ids = [str(x) for x in sigs if str(x).strip()]
                except Exception:
                    ids = []
            if signal_id not in ids:
                ids.append(signal_id)
            # 小生产：直接覆盖写入，文件队列只期望少量并发
            payload = {"updated_at": datetime.now().isoformat(), "signal_ids": ids[:200]}
            tmp = queue_file + f".tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, queue_file)
    except Exception:
        pass


def _enqueue_worker_confirm(
    signal_id: str,
    confirmation_token: str | None = None,
    account_context: dict[str, str] | None = None,
) -> None:
    try:
        signal_id = str(signal_id or "").strip()
        if not signal_id:
            return
        token = str(confirmation_token or "").strip()
        queue_file = _auto_trader_confirm_queue_file(
            (account_context or {}).get("owner_id") if account_context else None
        )
        with _AUTO_TRADER_CONFIRM_QUEUE_LOCK:
            entries: list[dict[str, Any]] = []
            if os.path.exists(queue_file):
                try:
                    raw = open(queue_file, "r", encoding="utf-8").read()
                    if raw.strip():
                        data = json.loads(raw)
                        if isinstance(data, dict):
                            sigs = data.get("confirmations") or data.get("signal_ids") or data.get("signals") or []
                        else:
                            sigs = data
                        if isinstance(sigs, list):
                            for x in sigs:
                                if isinstance(x, dict):
                                    sid = str(x.get("signal_id") or x.get("id") or "").strip()
                                    queued_token = str(x.get("confirmation_token") or "").strip()
                                    owner = str(x.get("owner_id") or "").strip().lower()
                                    account_id = str(x.get("account_id") or "").strip()
                                    broker_provider = str(x.get("broker_provider") or "").strip().lower()
                                else:
                                    sid = str(x or "").strip()
                                    queued_token = ""
                                    owner = ""
                                    account_id = ""
                                    broker_provider = ""
                                if sid:
                                    entries.append(
                                        {
                                            "signal_id": sid,
                                            "confirmation_token": queued_token,
                                            "owner_id": owner or None,
                                            "account_id": account_id or None,
                                            "broker_provider": broker_provider or None,
                                        }
                                    )
                except Exception:
                    entries = []
            seen: set[str] = set()
            compacted: list[dict[str, Any]] = []
            for item in entries:
                sid = str(item.get("signal_id") or "").strip()
                if not sid or sid in seen:
                    continue
                if sid == signal_id:
                    item["confirmation_token"] = token
                    for key in ("owner_id", "account_id", "broker_provider"):
                        if account_context and account_context.get(key):
                            item[key] = account_context[key]
                seen.add(sid)
                compacted.append(item)
            if signal_id not in seen:
                compacted.append(
                    {
                        "signal_id": signal_id,
                        "confirmation_token": token,
                        **{k: v for k, v in (account_context or {}).items() if v},
                    }
                )
            payload = {"updated_at": datetime.now().isoformat(), "confirmations": compacted[:200]}
            tmp = queue_file + f".tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, queue_file)
    except Exception:
        pass


def auto_trader_confirm(signal_id: str, body: AutoTraderConfirmBody, owner_id: str | None = None) -> dict[str, Any]:
    runtime = _auto_trader_runtime_status()
    if not runtime.get("worker_running"):
        raise HTTPException(
            status_code=409,
            detail={"error": "worker_not_running", "message": "自动交易进程未运行，请先在 Setup 启动自动交易。"},
        )

    account_context = _auto_trader_signal_account_context(owner_id)
    signals = auto_trader_signals(status="all", owner_id=owner_id).get("items")
    scoped_signal = None
    if isinstance(signals, list):
        for item in signals:
            if isinstance(item, dict) and str(item.get("signal_id") or "") == str(signal_id or ""):
                scoped_signal = item
                break
    if owner_id and scoped_signal is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "signal_not_found_for_current_account", "signal_id": signal_id, "account_context": account_context},
        )

    # Reject a token that does not belong to the authenticated owner's L3
    # configuration before it is persisted in the worker queue.
    _ensure_l3_confirmation(body.confirmation_token, owner_id=owner_id)
    _enqueue_worker_confirm(signal_id, body.confirmation_token, account_context)

    # 等待 Worker 落盘更新（避免前端立刻刷新仍看不到已确认状态）
    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            rows = load_persisted_signals(status="all")
        except Exception:
            rows = []
        for s in rows:
            if str(s.get("signal_id") or "") != str(signal_id or ""):
                continue
            if not _row_matches_account_context(s, account_context):
                continue
            st = s.get("status")
            if st and st != "pending":
                return {"ok": True, "signal": s}
        time.sleep(0.5)

    return {"ok": True, "queued": True, "signal_id": signal_id}


def auto_trader_confirm_preview(signal_id: str, owner_id: str | None = None) -> dict[str, Any]:
    account_context = _auto_trader_signal_account_context(owner_id)
    trader = _auto_trader_service_for_owner(owner_id)
    signals = auto_trader_signals(status="all", owner_id=owner_id).get("items")
    scoped_signal = None
    if isinstance(signals, list):
        for item in signals:
            if isinstance(item, dict) and str(item.get("signal_id") or "") == str(signal_id or ""):
                scoped_signal = item
                break
    if owner_id and scoped_signal is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "signal_not_found_for_current_account", "signal_id": signal_id, "account_context": account_context},
        )
    if isinstance(scoped_signal, dict):
        with trader._lock:
            trader._signals[str(signal_id)] = dict(scoped_signal)
    preview = trader.preview_signal_execution(signal_id)
    return {"ok": bool(preview.get("ok")), "preview": preview}


def _load_scoped_auto_trader_signal(signal_id: str, owner_id: str | None = None) -> tuple[dict[str, str], dict[str, Any] | None]:
    account_context = _auto_trader_signal_account_context(owner_id)
    signals = auto_trader_signals(status="all", owner_id=owner_id).get("items")
    if isinstance(signals, list):
        for item in signals:
            if isinstance(item, dict) and str(item.get("signal_id") or "") == str(signal_id or ""):
                return account_context, item
    return account_context, None


def _enqueue_worker_signal_action(
    signal_id: str,
    action: str,
    *,
    account_context: dict[str, str] | None = None,
    resolution: str = "",
    note: str = "",
    sync_first: bool = False,
) -> str:
    request_id = f"signal_action_{uuid4().hex[:16]}"
    row = {
        "request_id": request_id,
        "queued_at": datetime.now().isoformat(),
        "signal_id": str(signal_id or "").strip(),
        "action": str(action or "").strip().lower(),
        "resolution": str(resolution or "").strip().lower() or None,
        "note": str(note or "").strip() or None,
        "sync_first": bool(sync_first),
        **{k: v for k, v in (account_context or {}).items() if v},
    }
    with _AUTO_TRADER_SIGNAL_ACTION_QUEUE_LOCK:
        actions: list[dict[str, Any]] = []
        if os.path.exists(AUTO_TRADER_WORKER_SIGNAL_ACTIONS_FILE):
            try:
                with open(AUTO_TRADER_WORKER_SIGNAL_ACTIONS_FILE, "r", encoding="utf-8") as f:
                    current = json.load(f)
                queued = current.get("actions") if isinstance(current, dict) else current
                if isinstance(queued, list):
                    actions = [dict(x) for x in queued if isinstance(x, dict)]
            except Exception:
                actions = []
        actions.append(row)
        payload = {"updated_at": datetime.now().isoformat(), "actions": actions[-200:]}
        tmp = f"{AUTO_TRADER_WORKER_SIGNAL_ACTIONS_FILE}.tmp.{os.getpid()}.{time.time_ns()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, AUTO_TRADER_WORKER_SIGNAL_ACTIONS_FILE)
    return request_id


def _wait_for_worker_signal_update(
    signal_id: str,
    account_context: dict[str, str],
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout_seconds: float = 15.0,
) -> dict[str, Any] | None:
    deadline = time.time() + max(0.0, timeout_seconds)
    while time.time() < deadline:
        try:
            rows = load_persisted_signals(status="all")
        except Exception:
            rows = []
        for row in rows:
            if not isinstance(row, dict) or str(row.get("signal_id") or "") != str(signal_id or ""):
                continue
            if not _row_matches_account_context(row, account_context):
                continue
            if predicate(row):
                return row
        time.sleep(0.25)
    return None


def auto_trader_signal_sync(signal_id: str, owner_id: str | None = None) -> dict[str, Any]:
    account_context, scoped_signal = _load_scoped_auto_trader_signal(signal_id, owner_id)
    if owner_id and scoped_signal is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "signal_not_found_for_current_account", "signal_id": signal_id, "account_context": account_context},
        )
    runtime = _auto_trader_runtime_status()
    if not runtime.get("worker_running"):
        raise HTTPException(status_code=409, detail={"error": "worker_not_running"})
    if account_context and not _runtime_matches_account_context(runtime, account_context):
        raise HTTPException(status_code=403, detail={"error": "worker_account_context_mismatch"})
    before = str((scoped_signal or {}).get("broker_status_synced_at") or "")
    request_id = _enqueue_worker_signal_action(signal_id, "sync", account_context=account_context)
    updated = _wait_for_worker_signal_update(
        signal_id,
        account_context,
        lambda row: bool(str(row.get("broker_status_synced_at") or ""))
        and str(row.get("broker_status_synced_at") or "") != before,
    )
    if updated is not None:
        return {"ok": True, "result": {"ok": True, "signal": updated}, "request_id": request_id}
    return {"ok": True, "queued": True, "signal_id": signal_id, "request_id": request_id}


def auto_trader_signal_resolve(signal_id: str, body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    account_context, scoped_signal = _load_scoped_auto_trader_signal(signal_id, owner_id)
    if owner_id and scoped_signal is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "signal_not_found_for_current_account", "signal_id": signal_id, "account_context": account_context},
        )
    resolution = str((body or {}).get("resolution") or "").strip().lower()
    note = str((body or {}).get("note") or "").strip()
    sync_first = bool((body or {}).get("sync_first", False))
    if resolution not in {"reviewed", "ignored", "cancelled", "failed"}:
        raise HTTPException(status_code=400, detail={"error": "invalid_resolution", "signal_id": signal_id})
    runtime = _auto_trader_runtime_status()
    if not runtime.get("worker_running"):
        raise HTTPException(status_code=409, detail={"error": "worker_not_running"})
    if account_context and not _runtime_matches_account_context(runtime, account_context):
        raise HTTPException(status_code=403, detail={"error": "worker_account_context_mismatch"})
    request_id = _enqueue_worker_signal_action(
        signal_id,
        "resolve",
        account_context=account_context,
        resolution=resolution,
        note=note,
        sync_first=sync_first,
    )
    updated = _wait_for_worker_signal_update(
        signal_id,
        account_context,
        lambda row: str(row.get("manual_resolution") or "").strip().lower() == resolution,
    )
    if updated is not None:
        return {"ok": True, "signal": updated, "request_id": request_id}
    return {"ok": True, "queued": True, "signal_id": signal_id, "request_id": request_id}


def _put_research_task(task_id: str, row: dict[str, Any]) -> None:
    with _RESEARCH_TASKS_LOCK:
        _RESEARCH_TASKS[task_id] = row
        if len(_RESEARCH_TASKS) > _RESEARCH_TASK_MAX_KEEP:
            keys = sorted(_RESEARCH_TASKS.keys(), key=lambda x: str(_RESEARCH_TASKS[x].get("created_at", "")))
            for k in keys[: max(0, len(_RESEARCH_TASKS) - _RESEARCH_TASK_MAX_KEEP)]:
                _RESEARCH_TASKS.pop(k, None)


def _clamp_progress_pct(v: Any) -> int:
    try:
        n = int(float(v))
    except Exception:
        n = 0
    return max(0, min(100, n))


def _set_task_progress(
    row: dict[str, Any],
    *,
    pct: int,
    stage: str,
    text: str,
) -> None:
    row["progress_pct"] = _clamp_progress_pct(pct)
    row["progress_stage"] = str(stage or "running")
    row["progress_text"] = str(text or "")
    row["progress_updated_at"] = datetime.now().isoformat()


def _update_task_progress_by_elapsed(
    row: dict[str, Any],
    *,
    started_perf: float,
    expected_seconds: float,
    base_pct: int,
    cap_pct: int,
    stage: str,
    text_prefix: str,
) -> None:
    exp = max(1.0, float(expected_seconds))
    ratio = min(1.0, max(0.0, (time.perf_counter() - started_perf) / exp))
    pct = int(round(base_pct + (cap_pct - base_pct) * ratio))
    _set_task_progress(
        row,
        pct=pct,
        stage=stage,
        text=f"{text_prefix}（{pct}%）",
    )


def _get_research_task(task_id: str) -> Optional[dict[str, Any]]:
    with _RESEARCH_TASKS_LOCK:
        row = _RESEARCH_TASKS.get(task_id)
        return dict(row) if isinstance(row, dict) else None


def _list_research_tasks() -> list[dict[str, Any]]:
    with _RESEARCH_TASKS_LOCK:
        out: list[dict[str, Any]] = []
        for row in _RESEARCH_TASKS.values():
            if isinstance(row, dict):
                out.append(dict(row))
        return out


def _queued_task_positions(rows: list[dict[str, Any]]) -> dict[str, int]:
    queued_rows = [
        r for r in rows if str(r.get("status", "")).lower() == "queued" and str(r.get("task_id") or "").strip()
    ]
    queued_rows.sort(key=lambda r: str(r.get("created_at") or ""))
    return {str(r.get("task_id")): i + 1 for i, r in enumerate(queued_rows)}


def _count_active_research_tasks() -> int:
    rows = _list_research_tasks()
    return sum(1 for r in rows if str(r.get("status", "")).lower() in {"queued", "running"})


def _find_duplicate_async_task(task_type: str, params_subset: dict[str, Any]) -> Optional[dict[str, Any]]:
    rows = _list_research_tasks()
    for row in rows:
        if str(row.get("task_type", "")).lower() != str(task_type).lower():
            continue
        status = str(row.get("status", "")).lower()
        if status not in {"queued", "running"}:
            continue
        params = row.get("params")
        if not isinstance(params, dict):
            continue
        same = True
        for k, v in params_subset.items():
            if str(params.get(k)) != str(v):
                same = False
                break
        if same:
            return row
    return None


def _strategy_matrix_task_params(
    cfg: Any,
    *,
    owner_id: str | None,
    market: str,
    kline: str,
    backtest_days: int,
    top_n: int,
    max_strategies: int,
    max_drawdown_limit_pct: float,
    min_symbols_used: int,
    strategy_pool_mode: str,
    matrix_overrides: Optional[dict[str, Any]],
) -> dict[str, Any]:
    """异步策略矩阵任务的去重键与 params 存储：必须包含会影响 run_strategy_param_matrix 结果的配置，否则会误判 duplicate 并长期复用旧结果文件。"""
    c = cfg if isinstance(cfg, dict) else {}
    kl = str(kline or c.get("kline") or "1d")
    try:
        bd = int(backtest_days or c.get("backtest_days", 180) or 180)
    except (TypeError, ValueError):
        bd = 180
    mo = matrix_overrides if isinstance(matrix_overrides, dict) else {}
    mo_sig = json.dumps(mo, sort_keys=True, ensure_ascii=False, default=str) if mo else ""
    return {
        "owner_id": _normalize_runtime_owner(owner_id) or None,
        "market": str(market),
        "top_n": max(8, min(30, int(top_n))),
        "strategy_pool_mode": str(strategy_pool_mode),
        "max_strategies": max(6, min(20, int(max_strategies))),
        "max_drawdown_limit_pct": max(1.0, min(80.0, float(max_drawdown_limit_pct))),
        "min_symbols_used": max(3, min(30, int(min_symbols_used))),
        "kline": kl,
        "backtest_days": bd,
        "matrix_overrides_sig": mo_sig,
    }


def _mark_backend_busy(reason: str) -> None:
    payload = {
        "reason": str(reason or "research"),
        "updated_at": datetime.now().isoformat(),
        "pid": os.getpid(),
    }
    try:
        with open(WATCHDOG_BUSY_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception:
        pass


def _clear_backend_busy() -> None:
    try:
        if os.path.exists(WATCHDOG_BUSY_FILE):
            os.remove(WATCHDOG_BUSY_FILE)
    except Exception:
        pass


def _research_busy_enter(reason: str) -> None:
    global _RESEARCH_BUSY_ACTIVE
    global _RESEARCH_BUSY_HEARTBEAT_THREAD
    with _RESEARCH_BUSY_LOCK:
        _RESEARCH_BUSY_ACTIVE += 1
        _RUNTIME_STATE.research_busy_active = int(_RESEARCH_BUSY_ACTIVE)
        _mark_backend_busy(reason)
        if _RESEARCH_BUSY_ACTIVE == 1:
            _RESEARCH_BUSY_HEARTBEAT_STOP.clear()
            if _RESEARCH_BUSY_HEARTBEAT_THREAD is None or not _RESEARCH_BUSY_HEARTBEAT_THREAD.is_alive():
                def _busy_heartbeat_loop() -> None:
                    while not _RESEARCH_BUSY_HEARTBEAT_STOP.wait(_RESEARCH_BUSY_HEARTBEAT_INTERVAL_SECONDS):
                        with _RESEARCH_BUSY_LOCK:
                            if _RESEARCH_BUSY_ACTIVE <= 0:
                                break
                        _mark_backend_busy("research_busy_heartbeat")

                _RESEARCH_BUSY_HEARTBEAT_THREAD = threading.Thread(
                    target=_busy_heartbeat_loop,
                    name="research_busy_heartbeat",
                    daemon=True,
                )
                _RESEARCH_BUSY_HEARTBEAT_THREAD.start()


def _research_busy_leave() -> None:
    global _RESEARCH_BUSY_ACTIVE
    global _RESEARCH_BUSY_HEARTBEAT_THREAD
    with _RESEARCH_BUSY_LOCK:
        _RESEARCH_BUSY_ACTIVE = max(0, int(_RESEARCH_BUSY_ACTIVE) - 1)
        _RUNTIME_STATE.research_busy_active = int(_RESEARCH_BUSY_ACTIVE)
        if _RESEARCH_BUSY_ACTIVE <= 0:
            _RESEARCH_BUSY_HEARTBEAT_STOP.set()
            _RESEARCH_BUSY_HEARTBEAT_THREAD = None
            _clear_backend_busy()


def _compute_research_snapshot_job(
    market: str,
    kline: str,
    top_n: int,
    backtest_days: int,
    trace_id: str,
    selected_symbols: list[str] | None = None,
    research_options: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    # 在独立计算进程内运行重负载研究，避免阻塞 API 主进程。
    opts = research_options if isinstance(research_options, dict) else {}
    trader = _auto_trader_service_for_owner(owner_id) if owner_id else auto_trader
    with longport_history_priority(PRIORITY_LOW):
        return run_research_snapshot(
            trader=trader,
            market=str(market),
            kline=str(kline),
            top_n=max(1, min(30, int(top_n))),
            backtest_days=max(90, min(365, int(backtest_days))),
            trace_id=str(trace_id or ""),
            selected_symbols=list(selected_symbols or []),
            run_openbb=bool(opts.get("run_openbb", True)),
            openbb_modules=opts.get("openbb_modules") if isinstance(opts.get("openbb_modules"), dict) else None,
            run_tradingagents=bool(opts.get("run_tradingagents", True)),
            run_pair_backtest=bool(opts.get("run_pair_backtest", True)),
            run_ml_diagnostics=bool(opts.get("run_ml_diagnostics", True)),
            owner_id=owner_id,
        )


def _compute_strategy_matrix_job(
    market: str,
    kline: str,
    backtest_days: int,
    top_n: int,
    max_strategies: int,
    max_drawdown_limit_pct: float,
    min_symbols_used: int,
    trace_id: str,
    matrix_overrides: dict[str, Any] | None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    trader = _auto_trader_service_for_owner(owner_id)
    with longport_history_priority(PRIORITY_LOW):
        return run_strategy_param_matrix(
            trader=trader,
            market=str(market),
            kline=str(kline),
            backtest_days=max(60, min(365, int(backtest_days))),
            top_n=max(1, min(30, int(top_n))),
            max_strategies=max(1, min(20, int(max_strategies))),
            max_drawdown_limit_pct=max(1.0, min(80.0, float(max_drawdown_limit_pct))),
            min_symbols_used=max(1, min(30, int(min_symbols_used))),
            trace_id=str(trace_id or ""),
            matrix_overrides=matrix_overrides if isinstance(matrix_overrides, dict) else None,
            cancel_checker=None,
            owner_id=owner_id,
        )


def _compute_ml_matrix_job(
    market: str,
    kline: str,
    top_n: int,
    signal_bars_days: int,
    trace_id: str,
    matrix_overrides: dict[str, Any] | None,
    constraints: dict[str, Any] | None,
    ranking_weights: dict[str, Any] | None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    trader = _auto_trader_service_for_owner(owner_id) if owner_id else auto_trader
    with longport_history_priority(PRIORITY_LOW):
        return run_ml_param_matrix(
            trader=trader,
            market=str(market),
            kline=str(kline),
            top_n=max(1, min(30, int(top_n))),
            signal_bars_days=max(120, min(365, int(signal_bars_days))),
            trace_id=str(trace_id or ""),
            matrix_overrides=matrix_overrides if isinstance(matrix_overrides, dict) else None,
            constraints=constraints if isinstance(constraints, dict) else None,
            ranking_weights=ranking_weights if isinstance(ranking_weights, dict) else None,
            cancel_checker=None,
            owner_id=owner_id,
        )


def _run_research_task(
    task_id: str,
    trace_id: str,
    market: str,
    kline: str,
    top_n: int,
    backtest_days: int,
    selected_symbols: list[str] | None = None,
    research_options: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> None:
    started = time.perf_counter()
    now = datetime.now().isoformat()
    row = _get_research_task(task_id) or {}
    row.update({"status": "running", "started_at": now, "trace_id": str(trace_id or "")})
    _set_task_progress(row, pct=8, stage="running", text="Research 任务已启动")
    _put_research_task(task_id, row)
    _research_busy_enter("research_async")
    try:
        def _is_cancelled() -> bool:
            cur = _get_research_task(task_id) or {}
            return str(cur.get("status", "")).lower() == "cancelled"

        if _is_cancelled():
            row.update({"status": "cancelled", "ended_at": datetime.now().isoformat()})
            _set_task_progress(row, pct=row.get("progress_pct", 8), stage="cancelled", text="任务已取消")
            _put_research_task(task_id, row)
            return

        snap: dict[str, Any]
        compute_executor = _get_research_process_executor()
        if compute_executor is not None:
            fut = compute_executor.submit(
                _compute_research_snapshot_job,
                str(market),
                str(kline),
                int(top_n),
                int(backtest_days),
                str(trace_id or ""),
                list(selected_symbols or []),
                research_options if isinstance(research_options, dict) else {},
                owner_id,
            )
            cancel_marked = False
            while True:
                if _is_cancelled():
                    if fut.cancel():
                        row.update({"status": "cancelled", "ended_at": datetime.now().isoformat()})
                        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="cancelled", text="任务已取消")
                        _put_research_task(task_id, row)
                        return
                    if not cancel_marked:
                        row.update({"status": "cancelling", "cancel_requested_at": datetime.now().isoformat()})
                        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="cancelling", text="收到取消请求，等待计算中断")
                        _put_research_task(task_id, row)
                        cancel_marked = True
                try:
                    snap = fut.result(timeout=1.0)
                    break
                except FuturesTimeoutError:
                    _update_task_progress_by_elapsed(
                        row,
                        started_perf=started,
                        expected_seconds=180.0,
                        base_pct=10,
                        cap_pct=92,
                        stage="running",
                        text_prefix="Research 计算中",
                    )
                    _put_research_task(task_id, row)
                    continue
        else:
            _set_task_progress(row, pct=12, stage="running", text="Research 计算中")
            _put_research_task(task_id, row)
            snap = _compute_research_snapshot_job(
                market=str(market),
                kline=str(kline),
                top_n=int(top_n),
                backtest_days=int(backtest_days),
                trace_id=str(trace_id or ""),
                selected_symbols=list(selected_symbols or []),
                research_options=research_options if isinstance(research_options, dict) else {},
                owner_id=owner_id,
            )
        row.update(
            {
                "status": "completed",
                "ended_at": datetime.now().isoformat(),
                "snapshot": {
                    "version": snap.get("version"),
                    "generated_at": snap.get("generated_at"),
                    "market": snap.get("market"),
                    "kline": snap.get("kline"),
                    "top_n": snap.get("top_n"),
                    "selected_symbols_count": snap.get("selected_symbols_count", 0),
                    "research_options": snap.get("research_options") or {},
                },
            }
        )
        _set_task_progress(row, pct=100, stage="completed", text="Research 任务完成")
        _put_research_task(task_id, row)
        emit_metric(
            event="api.auto_trader.research_run_async",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline)},
            extra={
                "task_id": task_id,
                "trace_id": str(trace_id or ""),
                "top_n": int(top_n),
                "backtest_days": int(backtest_days),
                "selected_symbols_count": len(list(selected_symbols or [])),
                "research_options": research_options if isinstance(research_options, dict) else {},
            },
        )
    except Exception as e:
        row.update(
            {
                "status": "failed",
                "ended_at": datetime.now().isoformat(),
                "error": str(e),
            }
        )
        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="failed", text=f"任务失败: {str(e)}")
        _put_research_task(task_id, row)
        emit_metric(
            event="api.auto_trader.research_run_async",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline)},
            extra={"task_id": task_id, "trace_id": str(trace_id or ""), "error": str(e)},
        )
    finally:
        _research_busy_leave()


def _run_strategy_matrix_task(
    task_id: str,
    trace_id: str,
    market: str,
    kline: str,
    backtest_days: int,
    top_n: int,
    max_strategies: int,
    max_drawdown_limit_pct: float,
    min_symbols_used: int,
    matrix_overrides: Optional[dict[str, Any]],
    owner_id: str | None = None,
) -> None:
    started = time.perf_counter()
    now = datetime.now().isoformat()
    row = _get_research_task(task_id) or {}
    row.update({"status": "running", "started_at": now, "trace_id": str(trace_id or "")})
    _set_task_progress(row, pct=8, stage="running", text="策略矩阵任务已启动")
    _put_research_task(task_id, row)
    _research_busy_enter("strategy_matrix_async")
    try:
        def _is_cancelled() -> bool:
            cur = _get_research_task(task_id) or {}
            return str(cur.get("status", "")).lower() == "cancelled"

        if _is_cancelled():
            row.update({"status": "cancelled", "ended_at": datetime.now().isoformat()})
            _set_task_progress(row, pct=row.get("progress_pct", 8), stage="cancelled", text="任务已取消")
            _put_research_task(task_id, row)
            return
        result: dict[str, Any]
        compute_executor = _get_research_process_executor()
        if compute_executor is not None:
            fut = compute_executor.submit(
                _compute_strategy_matrix_job,
                str(market),
                str(kline),
                int(backtest_days),
                int(top_n),
                int(max_strategies),
                float(max_drawdown_limit_pct),
                int(min_symbols_used),
                str(trace_id or ""),
                matrix_overrides if isinstance(matrix_overrides, dict) else None,
                owner_id,
            )
            cancel_marked = False
            while True:
                if _is_cancelled():
                    if fut.cancel():
                        row.update({"status": "cancelled", "ended_at": datetime.now().isoformat()})
                        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="cancelled", text="任务已取消")
                        _put_research_task(task_id, row)
                        return
                    if not cancel_marked:
                        row.update({"status": "cancelling", "cancel_requested_at": datetime.now().isoformat()})
                        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="cancelling", text="收到取消请求，等待计算中断")
                        _put_research_task(task_id, row)
                        cancel_marked = True
                try:
                    result = fut.result(timeout=1.0)
                    break
                except FuturesTimeoutError:
                    _update_task_progress_by_elapsed(
                        row,
                        started_perf=started,
                        expected_seconds=300.0,
                        base_pct=10,
                        cap_pct=92,
                        stage="running",
                        text_prefix="策略矩阵筛选中",
                    )
                    _put_research_task(task_id, row)
                    continue
        else:
            _set_task_progress(row, pct=12, stage="running", text="策略矩阵筛选中")
            _put_research_task(task_id, row)
            with longport_history_priority(PRIORITY_LOW):
                result = run_strategy_param_matrix(
                    trader=_auto_trader_service_for_owner(owner_id),
                    market=str(market),
                    kline=str(kline),
                    backtest_days=max(60, min(365, int(backtest_days))),
                    top_n=max(1, min(30, int(top_n))),
                    max_strategies=max(6, min(20, int(max_strategies))),
                    max_drawdown_limit_pct=max(1.0, min(80.0, float(max_drawdown_limit_pct))),
                    min_symbols_used=max(1, min(30, int(min_symbols_used))),
                    trace_id=str(trace_id or ""),
                    matrix_overrides=matrix_overrides if isinstance(matrix_overrides, dict) else None,
                    cancel_checker=_is_cancelled,
                    owner_id=owner_id,
                )
        if bool(result.get("cancelled")):
            row.update(
                {
                    "status": "cancelled",
                    "ended_at": datetime.now().isoformat(),
                    "result_summary": {
                        "candidate_count": result.get("candidate_count"),
                    },
                }
            )
            _set_task_progress(row, pct=row.get("progress_pct", 40), stage="cancelled", text="任务已取消")
            _put_research_task(task_id, row)
            return
        if not bool(result.get("ok", True)):
            error = str(result.get("error") or "strategy_matrix_failed")
            row.update(
                {
                    "status": "failed",
                    "ended_at": datetime.now().isoformat(),
                    "error": error,
                    "result_summary": {
                        "candidate_count": result.get("candidate_count", 0),
                    },
                }
            )
            _set_task_progress(row, pct=100, stage="failed", text=f"策略矩阵未完成: {error}")
            _put_research_task(task_id, row)
            emit_metric(
                event="api.auto_trader.research_strategy_matrix_run_async",
                ok=False,
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
                tags={"market": str(market)},
                extra={"task_id": task_id, "trace_id": str(trace_id or ""), "error": error},
            )
            return
        row.update(
            {
                "status": "completed",
                "ended_at": datetime.now().isoformat(),
                "result_summary": {
                    "grid_size": result.get("grid_size"),
                    "strategy_count": result.get("strategy_count"),
                    "candidate_count": result.get("candidate_count"),
                    "best_balanced_strategy": (
                        (result.get("best_balanced") or {}).get("strategy_label")
                        or (result.get("best_balanced") or {}).get("strategy")
                    ),
                },
            }
        )
        _set_task_progress(row, pct=100, stage="completed", text="策略矩阵任务完成")
        _put_research_task(task_id, row)
        emit_metric(
            event="api.auto_trader.research_strategy_matrix_run_async",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market)},
            extra={"task_id": task_id, "trace_id": str(trace_id or ""), "top_n": int(top_n)},
        )
    except Exception as e:
        row.update(
            {
                "status": "failed",
                "ended_at": datetime.now().isoformat(),
                "error": str(e),
            }
        )
        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="failed", text=f"任务失败: {str(e)}")
        _put_research_task(task_id, row)
        emit_metric(
            event="api.auto_trader.research_strategy_matrix_run_async",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market)},
            extra={"task_id": task_id, "trace_id": str(trace_id or ""), "error": str(e)},
        )
    finally:
        _research_busy_leave()


def _run_ml_matrix_task(
    task_id: str,
    trace_id: str,
    market: str,
    kline: str,
    top_n: int,
    signal_bars_days: int,
    matrix_overrides: Optional[dict[str, Any]],
    constraints: Optional[dict[str, Any]],
    ranking_weights: Optional[dict[str, Any]],
    owner_id: str | None = None,
) -> None:
    started = time.perf_counter()
    now = datetime.now().isoformat()
    row = _get_research_task(task_id) or {}
    row.update({"status": "running", "started_at": now, "trace_id": str(trace_id or "")})
    _set_task_progress(row, pct=8, stage="running", text="ML矩阵任务已启动")
    _put_research_task(task_id, row)
    _research_busy_enter("ml_matrix_async")
    try:
        def _is_cancelled() -> bool:
            cur = _get_research_task(task_id) or {}
            return str(cur.get("status", "")).lower() == "cancelled"

        if _is_cancelled():
            row.update({"status": "cancelled", "ended_at": datetime.now().isoformat()})
            _set_task_progress(row, pct=row.get("progress_pct", 8), stage="cancelled", text="任务已取消")
            _put_research_task(task_id, row)
            return
        result: dict[str, Any]
        compute_executor = _get_research_process_executor()
        if compute_executor is not None:
            fut = compute_executor.submit(
                _compute_ml_matrix_job,
                str(market),
                str(kline or "1d"),
                int(top_n),
                int(signal_bars_days),
                str(trace_id or ""),
                matrix_overrides if isinstance(matrix_overrides, dict) else None,
                constraints if isinstance(constraints, dict) else None,
                ranking_weights if isinstance(ranking_weights, dict) else None,
            )
            cancel_marked = False
            while True:
                if _is_cancelled():
                    if fut.cancel():
                        row.update({"status": "cancelled", "ended_at": datetime.now().isoformat()})
                        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="cancelled", text="任务已取消")
                        _put_research_task(task_id, row)
                        return
                    if not cancel_marked:
                        row.update({"status": "cancelling", "cancel_requested_at": datetime.now().isoformat()})
                        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="cancelling", text="收到取消请求，等待计算中断")
                        _put_research_task(task_id, row)
                        cancel_marked = True
                try:
                    result = fut.result(timeout=1.0)
                    break
                except FuturesTimeoutError:
                    _update_task_progress_by_elapsed(
                        row,
                        started_perf=started,
                        expected_seconds=420.0,
                        base_pct=10,
                        cap_pct=92,
                        stage="running",
                        text_prefix="ML矩阵筛选中",
                    )
                    _put_research_task(task_id, row)
                    continue
        else:
            _set_task_progress(row, pct=12, stage="running", text="ML矩阵筛选中")
            _put_research_task(task_id, row)
            with longport_history_priority(PRIORITY_LOW):
                result = run_ml_param_matrix(
                    trader=_auto_trader_service_for_owner(owner_id) if owner_id else auto_trader,
                    market=str(market),
                    kline=str(kline or "1d"),
                    top_n=max(1, min(30, int(top_n))),
                    signal_bars_days=max(300, min(365, int(signal_bars_days))),
                    trace_id=str(trace_id or ""),
                    matrix_overrides=matrix_overrides if isinstance(matrix_overrides, dict) else None,
                    constraints=constraints if isinstance(constraints, dict) else None,
                    ranking_weights=ranking_weights if isinstance(ranking_weights, dict) else None,
                    cancel_checker=_is_cancelled,
                    owner_id=owner_id,
                )
        if bool(result.get("cancelled")):
            row.update(
                {
                    "status": "cancelled",
                    "ended_at": datetime.now().isoformat(),
                    "result_summary": {
                        "evaluated_count": result.get("evaluated_count"),
                    },
                }
            )
            _set_task_progress(row, pct=row.get("progress_pct", 40), stage="cancelled", text="任务已取消")
            _put_research_task(task_id, row)
            return
        row.update(
            {
                "status": "completed",
                "ended_at": datetime.now().isoformat(),
                "result_summary": {
                    "grid_size": result.get("grid_size"),
                    "evaluated_count": result.get("evaluated_count"),
                    "passed_constraints_count": result.get("passed_constraints_count"),
                    "best_model_type": (((result.get("best_balanced") or {}).get("params") or {}).get("model_type")),
                },
            }
        )
        _set_task_progress(row, pct=100, stage="completed", text="ML矩阵任务完成")
        _put_research_task(task_id, row)
        emit_metric(
            event="api.auto_trader.research_ml_matrix_run_async",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline or "1d")},
            extra={"task_id": task_id, "trace_id": str(trace_id or ""), "top_n": int(top_n)},
        )
    except Exception as e:
        row.update(
            {
                "status": "failed",
                "ended_at": datetime.now().isoformat(),
                "error": str(e),
            }
        )
        _set_task_progress(row, pct=row.get("progress_pct", 10), stage="failed", text=f"任务失败: {str(e)}")
        _put_research_task(task_id, row)
        emit_metric(
            event="api.auto_trader.research_ml_matrix_run_async",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline or "1d")},
            extra={"task_id": task_id, "trace_id": str(trace_id or ""), "error": str(e)},
        )
    finally:
        _research_busy_leave()


def _strong_stock_row_matches_market(row: dict[str, Any], market_norm: str) -> bool:
    """
    Worker 返回的 strong_stocks 需按市场过滤。
    兼容股票池无后缀写法：此前仅 .endswith('.US'/.HK/.SH/.SZ) 会把无后缀标的全部滤掉，导致页面「扫描不到强势股」。
    """
    if not isinstance(row, dict):
        return False
    sym = str(row.get("symbol", "") or "").strip().upper()
    if not sym:
        return False
    mk = str(market_norm or "us").strip().lower()
    if sym.endswith(".US"):
        return mk == "us"
    if sym.endswith(".HK"):
        return mk == "hk"
    if sym.endswith(".SH") or sym.endswith(".SZ"):
        return mk == "cn"
    if mk == "us":
        if sym.isdigit():
            return False
        return sym.isalpha() and 1 <= len(sym) <= 5
    if mk == "hk":
        return sym.isdigit() and len(sym) in (4, 5)
    if mk == "cn":
        return sym.isdigit() and len(sym) == 6
    return False


def _strong_stocks_response_attach_worker_scan_time(payload: dict[str, Any], worker_ts: Any) -> dict[str, Any]:
    """强势股接口可能走 API 即时筛选缓存；附带 Worker 最近一次完整扫描时间，便于与 decision_log 对齐排查。"""
    out = dict(payload)
    out["worker_last_scan_summary_at"] = worker_ts
    diag = out.get("diagnostics")
    if isinstance(diag, dict):
        items = out.get("items")
        n_items = len(items) if isinstance(items, list) else 0
        cnt = int(out.get("count", 0) or 0)
        # Worker 摘要可能仍为 strong_count=0（未重启或上轮失败），但 items 已由 api 即时筛选/缓存填充 —— 避免 UI「强势股数 0、表格有行」
        sc = int(diag.get("strong_count", 0) or 0)
        out["diagnostics"] = {
            **diag,
            "worker_last_scan_summary_at": worker_ts,
            "strong_count": max(sc, cnt, n_items),
        }
    return out


def _strong_stocks_cache_key(market: str, limit: int, kline: str) -> str:
    return f"{str(market).lower()}::{int(limit)}::{str(kline).lower()}"


def _strong_stocks_cache_get(key: str, allow_stale: bool = False) -> Optional[dict[str, Any]]:
    now = time.time()
    ttl = _STRONG_STOCKS_CACHE_STALE_SECONDS if allow_stale else _STRONG_STOCKS_CACHE_TTL_SECONDS
    with _STRONG_STOCKS_CACHE_LOCK:
        row = _STRONG_STOCKS_CACHE.get(key)
        if not isinstance(row, dict):
            return None
        ts = float(row.get("ts", 0.0) or 0.0)
        if ts <= 0 or (now - ts) > float(ttl):
            return None
        payload = row.get("payload")
        if not isinstance(payload, dict):
            return None
        return json.loads(json.dumps(payload, ensure_ascii=False, default=str))


def _strong_stocks_cache_put(key: str, payload: dict[str, Any]) -> None:
    with _STRONG_STOCKS_CACHE_LOCK:
        _STRONG_STOCKS_CACHE[key] = {"ts": time.time(), "payload": payload}
        if len(_STRONG_STOCKS_CACHE) > 100:
            keys = sorted(_STRONG_STOCKS_CACHE.keys(), key=lambda x: float(_STRONG_STOCKS_CACHE[x].get("ts", 0.0)))
            for k in keys[: max(0, len(_STRONG_STOCKS_CACHE) - 100)]:
                _STRONG_STOCKS_CACHE.pop(k, None)


def _refresh_strong_stocks_cache_job(cache_key: str, market: str, limit: int, kline: str) -> None:
    started = time.perf_counter()
    try:
        if not _STRONG_STOCKS_SEMAPHORE.acquire(timeout=0.1):
            return
        try:
            with longport_history_priority(PRIORITY_LOW):
                rows = auto_trader.screen_strong_stocks(market=market, limit=max(1, int(limit)), kline=str(kline))
        finally:
            _STRONG_STOCKS_SEMAPHORE.release()
        n = min(len(rows), max(1, int(limit)))
        payload = {
            "market": market,
            "kline": kline,
            "count": n,
            "items": rows[: max(1, int(limit))],
            "source": "api_live_fallback_async",
            "scan_time": datetime.now().isoformat(),
            "worker_running": bool(_auto_trader_runtime_status().get("worker_running")),
            "diagnostics": {
                "strong_count": len(rows),
                "fallback_used": True,
                "cache_hit": False,
                "cache_stale": False,
                "rate_limited": False,
                "async_refresh": True,
            },
        }
        _strong_stocks_cache_put(cache_key, payload)
        emit_metric(
            event="api.auto_trader.strong_stocks_refresh",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": market, "kline": str(kline)},
            extra={"count": int(payload.get("count", 0))},
        )
    except Exception as e:
        emit_metric(
            event="api.auto_trader.strong_stocks_refresh",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": market, "kline": str(kline)},
            extra={"error": str(e)},
        )
    finally:
        with _STRONG_STOCKS_REFRESH_LOCK:
            _STRONG_STOCKS_REFRESH_INFLIGHT.discard(cache_key)


def _schedule_strong_stocks_refresh(cache_key: str, market: str, limit: int, kline: str) -> bool:
    with _STRONG_STOCKS_REFRESH_LOCK:
        if cache_key in _STRONG_STOCKS_REFRESH_INFLIGHT:
            return False
        _STRONG_STOCKS_REFRESH_INFLIGHT.add(cache_key)
    _STRONG_STOCKS_REFRESH_EXECUTOR.submit(_refresh_strong_stocks_cache_job, cache_key, market, max(1, int(limit)), str(kline))
    return True


def auto_trader_metrics_recent(limit: int = 200, event: Optional[str] = None) -> dict[str, Any]:
    rows = read_recent_metrics(limit=limit, event=event)
    return {"count": len(rows), "limit": max(1, min(2000, int(limit))), "event": event, "items": rows}


def auto_trader_metrics_sla(window_minutes: int = 5, limit: int = 2000) -> dict[str, Any]:
    wm = max(1, min(120, int(window_minutes)))
    rows = read_recent_metrics(limit=max(200, min(4000, int(limit))))
    cutoff = time.time() - wm * 60
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        ts = str(row.get("ts", ""))
        try:
            ts_epoch = datetime.fromisoformat(ts).timestamp()
        except Exception:
            continue
        if ts_epoch < cutoff:
            continue
        event = str(row.get("event", ""))
        if not event.startswith("api.auto_trader."):
            continue
        filtered.append(row)

    def _calc(group_rows: list[dict[str, Any]]) -> dict[str, Any]:
        total = len(group_rows)
        errors = sum(1 for x in group_rows if not bool(x.get("ok")))
        lat = sorted(
            [float(x.get("elapsed_ms")) for x in group_rows if isinstance(x.get("elapsed_ms"), (int, float)) and float(x.get("elapsed_ms")) >= 0]
        )
        p95 = lat[int(0.95 * (len(lat) - 1))] if lat else 0.0
        conn_errors = 0
        for x in group_rows:
            extra = x.get("extra")
            err = str(extra.get("error", "")) if isinstance(extra, dict) else ""
            err_low = err.lower()
            if "connection" in err_low or "10054" in err or "10061" in err:
                conn_errors += 1
        return {
            "total": total,
            "errors": errors,
            "error_rate_pct": round((errors / total * 100.0), 3) if total else 0.0,
            "p95_ms": round(float(p95), 3),
            "connection_errors": conn_errors,
        }

    by_market: dict[str, list[dict[str, Any]]] = {"us": [], "hk": [], "cn": [], "unknown": []}
    for row in filtered:
        tags = row.get("tags")
        market = str(tags.get("market", "unknown")).lower() if isinstance(tags, dict) else "unknown"
        if market not in by_market:
            market = "unknown"
        by_market[market].append(row)

    return {
        "window_minutes": wm,
        "overall": _calc(filtered),
        "markets": {k: _calc(v) for k, v in by_market.items()},
    }


@app.get("/ops/restarts/recent")
def ops_restarts_recent(limit: int = 20) -> dict[str, Any]:
    rows = _read_watchdog_restart_events(limit=limit)
    return {"count": len(rows), "limit": max(1, min(500, int(limit))), "items": rows}


@app.get("/research/external/openbb/health")
def research_external_openbb_health(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        owner = get_local_owner(authorization, x_local_owner)
    except HTTPException:
        owner = ""
    cli = OpenBBClient()
    return {"ok": True, "provider": "openbb", "health": cli.ensure_available()}


@app.get("/research/external/openbb/diagnostics")
def research_external_openbb_diagnostics(
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    try:
        owner = get_local_owner(authorization, x_local_owner)
    except HTTPException:
        owner = ""
    cli = OpenBBClient()
    return {"ok": True, "provider": "openbb", "diagnostics": cli.provider_capability_probe()}


@app.post("/research/external/openbb/restart")
def research_external_openbb_restart(
    body: dict[str, Any] | None = Body(default=None),
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    owner = get_local_owner(authorization, x_local_owner)
    clear_cache = str((body or {}).get("clear_cache", "true")).strip().lower() not in {"0", "false", "no", "off"}
    cli = OpenBBClient()
    return {"ok": True, "provider": "openbb", "restart": cli.restart(clear_cache=clear_cache)}


@app.get("/research/external/openbb/market-regime")
def research_external_openbb_market_regime(market: str = "us") -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.market_regime(market=market)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/macro")
def research_external_openbb_macro() -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.macro_indicators()
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/macro-regime")
def research_external_openbb_macro_regime() -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.macro_regime()
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/sec-filings")
def research_external_openbb_sec_filings(symbol: str, limit: int = 5) -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.sec_filings(symbol=symbol, limit=limit)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/insider-trading")
def research_external_openbb_insider_trading(symbol: str, limit: int = 5) -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.sec_insider_trading(symbol=symbol, limit=limit)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/sec-disclosure")
def research_external_openbb_sec_disclosure(symbol: str, limit: int = 5) -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.sec_disclosure_summary(symbol=symbol, limit=limit)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/etf-exposure")
def research_external_openbb_etf_exposure(symbol: str, holdings_limit: int = 10) -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.etf_exposure_summary(symbol=symbol, holdings_limit=holdings_limit)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/options-summary")
def research_external_openbb_options_summary(symbol: str = "QQQ", top: int = 10) -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.options_chain_summary(symbol=symbol, top=top)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/futures-curve")
def research_external_openbb_futures_curve(symbol: str = "NQ") -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.futures_curve(symbol=symbol)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/cftc-cot")
def research_external_openbb_cftc_cot(cftc_id: str = "209742", report_type: str = "financial", days: int = 180) -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.cftc_cot_summary(cftc_id=cftc_id, report_type=report_type, days=days)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/derivatives-risk")
def research_external_openbb_derivatives_risk(symbol: str = "QQQ") -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.derivatives_risk_summary(symbol=symbol)
    return {"ok": True, "provider": "openbb", "item": row}


@app.get("/research/external/openbb/symbol-factor")
def research_external_openbb_symbol_factor(symbol: str, market: str = "us", kline: str = "1d") -> dict[str, Any]:
    cli = OpenBBClient()
    row = cli.symbol_factor(symbol=symbol, market=market, kline=kline)
    return {"ok": True, "provider": "openbb", "item": row}


def auto_trader_research_status() -> dict[str, Any]:
    base = get_research_status()
    rows = _list_research_tasks()
    queued_positions = _queued_task_positions(rows)
    queued = 0
    running = 0
    active_tasks: list[dict[str, Any]] = []
    queued_by_type = {"research": 0, "strategy_matrix": 0, "ml_matrix": 0, "unknown": 0}
    running_by_type = {"research": 0, "strategy_matrix": 0, "ml_matrix": 0, "unknown": 0}
    for row in rows:
        status = str(row.get("status", "")).lower()
        task_type = str(row.get("task_type", "unknown") or "unknown").lower()
        if task_type not in {"research", "strategy_matrix", "ml_matrix"}:
            task_type = "unknown"
        if status == "queued":
            queued += 1
            queued_by_type[task_type] += 1
            task_id = str(row.get("task_id") or "")
            queue_position = int(queued_positions.get(task_id, 0) or 0)
            active_tasks.append(
                {
                    "task_id": task_id,
                    "task_type": task_type,
                    "status": status,
                    "created_at": row.get("created_at"),
                    "started_at": row.get("started_at"),
                    "progress_pct": _clamp_progress_pct(row.get("progress_pct", 0)),
                    "progress_stage": str(row.get("progress_stage") or "queued"),
                    "progress_text": str(row.get("progress_text") or "任务排队中"),
                    "progress_updated_at": row.get("progress_updated_at"),
                    "queue_position": queue_position,
                    "queue_ahead": max(0, queue_position - 1) if queue_position else 0,
                }
            )
        elif status == "running":
            running += 1
            running_by_type[task_type] += 1
            active_tasks.append(
                {
                    "task_id": str(row.get("task_id") or ""),
                    "task_type": task_type,
                    "status": status,
                    "created_at": row.get("created_at"),
                    "started_at": row.get("started_at"),
                    "progress_pct": _clamp_progress_pct(row.get("progress_pct", 10)),
                    "progress_stage": str(row.get("progress_stage") or "running"),
                    "progress_text": str(row.get("progress_text") or "任务运行中"),
                    "progress_updated_at": row.get("progress_updated_at"),
                    "queue_position": 0,
                    "queue_ahead": 0,
                }
            )
    active_tasks.sort(
        key=lambda x: (
            0 if str(x.get("status", "")).lower() == "running" else 1,
            str(x.get("started_at") or x.get("created_at") or ""),
        )
    )
    base["task_queue"] = {
        "queued": queued,
        "running": running,
        "active": queued + running,
        "max_pending": _RESEARCH_TASK_MAX_PENDING,
        "queued_by_type": queued_by_type,
        "running_by_type": running_by_type,
        "active_tasks": active_tasks,
    }
    try:
        cn_public_data = {}
        old_providers = base.get("data_providers") if isinstance(base.get("data_providers"), dict) else {}
        if isinstance(old_providers, dict) and isinstance(old_providers.get("cn_public_data"), dict):
            cn_public_data = old_providers.get("cn_public_data") or {}
        base["data_providers"] = ResearchProviderRouter(LongPortResearchProvider(auto_trader)).provider_status()
        if isinstance(base.get("data_providers"), dict) and cn_public_data:
            base["data_providers"]["cn_public_data"] = cn_public_data
    except Exception as e:
        old_providers = base.get("data_providers") if isinstance(base.get("data_providers"), dict) else {}
        base["data_providers"] = {
            "primary": "longport",
            "openbb_enabled": False,
            "openbb_connected": False,
            "cn_public_data": old_providers.get("cn_public_data") if isinstance(old_providers, dict) else {},
            "provider_status_error": str(e),
        }
    return base


def auto_trader_research_snapshot() -> dict[str, Any]:
    snap = get_research_snapshot()
    if not snap:
        return {"has_snapshot": False, "items": []}
    return {"has_snapshot": True, "snapshot": snap}


def _factor_lab_store_for_owner(owner_id: str | None = None) -> FactorLabStore:
    raw_owner = _normalize_runtime_owner(owner_id)
    owner = "".join(ch for ch in raw_owner if ch.isalnum() or ch in {"_", "-"})[:80]
    base = Path(ROOT) / "data"
    if owner:
        base = base / "owners" / owner
    return FactorLabStore(base / "factor_lab")


def _factor_lab_handoff_store_for_owner(owner_id: str | None = None) -> FactorLabPaperHandoffStore:
    return FactorLabPaperHandoffStore(_factor_lab_store_for_owner(owner_id).root)


def _factor_lab_account(owner_id: str | None, market: str | None = None) -> tuple[Path, str]:
    try:
        return paper_account(_factor_lab_store_for_owner(owner_id).root, market)
    except FactorLabPaperError as exc:
        raise HTTPException(status_code=409, detail={"error": "factor_lab_paper_account_unavailable", "message": str(exc)}) from exc


def _factor_lab_paper_ledger_for_owner(owner_id: str | None = None, market: str | None = None) -> FactorLabPaperLedgerStore:
    root, selected = _factor_lab_account(owner_id, market)
    return FactorLabPaperLedgerStore(root, market=selected)


def auto_trader_factor_lab_catalog() -> dict[str, Any]:
    return {"ok": True, "catalog": factor_catalog()}


def _factor_lab_llm_config(owner_id: str | None) -> dict[str, Any]:
    values: dict[str, str] = dict(os.environ)
    owner = _normalize_runtime_owner(owner_id)
    if owner:
        values.update(resolve_user_env_with_defaults(owner, Path(ROOT)))
    provider = str(values.get("TRADINGAGENTS_LLM_PROVIDER") or "openai").strip().lower()
    model = str(values.get("TRADINGAGENTS_QUICK_MODEL") or values.get("TRADINGAGENTS_DEEP_MODEL") or "").strip()
    timeout = max(5.0, min(float(values.get("TRADINGAGENTS_CHAT_TIMEOUT_SECONDS") or 20), 90.0))
    if provider == "deepseek":
        return {
            "provider": provider,
            "model": model or "deepseek-chat",
            "api_key": str(values.get("DEEPSEEK_API_KEY") or "").strip(),
            "base_url": str(values.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").rstrip("/"),
            "timeout": timeout,
        }
    if provider == "openai":
        return {
            "provider": provider,
            "model": model or "gpt-5.4-mini",
            "api_key": str(values.get("OPENAI_API_KEY") or "").strip(),
            "base_url": str(values.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/"),
            "timeout": timeout,
        }
    return {"provider": provider, "model": model, "api_key": "", "base_url": "", "timeout": timeout}


def _parse_factor_lab_llm_content(content: str) -> Any:
    text = str(content or "").strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines:
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        return json.loads(text)
    except Exception:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _generate_factor_lab_llm_proposals(
    *,
    count: int,
    market: str,
    context: str,
    owner_id: str | None,
    feasibility_report: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cfg = _factor_lab_llm_config(owner_id)
    meta: dict[str, Any] = {
        "requested": int(count),
        "provider": cfg.get("provider"),
        "model": cfg.get("model"),
        "status": "not_requested" if int(count) <= 0 else "unavailable",
        "generated": 0,
    }
    if int(count) <= 0:
        return [], meta

    dynamic_family_lines: list[str] = []
    unsupported_requirements: list[dict[str, Any]] = []
    if isinstance(feasibility_report, dict):
        families = feasibility_report.get("families")
        families = families if isinstance(families, dict) else {}
        for family, row in families.items():
            if not isinstance(row, dict) or str(row.get("status") or "") == "blocked":
                continue
            bounds = row.get("parameter_bounds")
            if not isinstance(bounds, dict):
                continue
            rendered_bounds: list[str] = []
            valid = True
            for name, range_value in bounds.items():
                if not isinstance(range_value, dict):
                    valid = False
                    break
                allowed_values = range_value.get("allowed")
                if isinstance(allowed_values, list):
                    allowed = [str(value) for value in allowed_values if str(value).strip()]
                    if not allowed:
                        valid = False
                        break
                    rendered_bounds.append(f"{name} {{{', '.join(allowed)}}}")
                    continue
                minimum = int(range_value.get("min") or 0)
                maximum = int(range_value.get("max") or 0)
                if maximum < minimum:
                    valid = False
                    break
                rendered_bounds.append(f"{name} {minimum}..{maximum}")
            if valid and rendered_bounds:
                dynamic_family_lines.append(f"- {family}: " + "; ".join(rendered_bounds))
        raw_unsupported = feasibility_report.get("unsupported_research_requirements")
        unsupported_requirements = [row for row in list(raw_unsupported or []) if isinstance(row, dict)]
        meta["preflight"] = {
            "status": feasibility_report.get("status"),
            "research_requirement_status": feasibility_report.get("research_requirement_status"),
            "supported_families": [line.split(":", 1)[0].removeprefix("- ") for line in dynamic_family_lines],
            "unsupported_research_requirements": unsupported_requirements,
        }
        if str(feasibility_report.get("research_requirement_status") or "") == "blocked":
            meta.update({
                "status": "blocked_by_research_requirement",
                "reason": "research_requirement_not_supported_by_current_data",
                "rejected": [],
            })
            return [], meta
        if not dynamic_family_lines:
            meta.update({
                "status": "blocked_by_data_preflight",
                "reason": "no_computable_factor_family",
                "rejected": [],
            })
            return [], meta
    if not cfg.get("api_key") or not cfg.get("base_url") or not cfg.get("model"):
        meta["reason"] = "llm_provider_or_api_key_not_configured"
        return [], meta
    run_id = f"factor-llm-{uuid4().hex[:12]}"
    system_prompt = (
        "You are a quantitative research hypothesis generator. Return JSON only. "
        "Propose economically interpretable factors for cross-sectional stock ranking. "
        "Use only the supplied factor families and parameter bounds. Do not provide trading orders, code, "
        "free-form formulas, unsupported fields, news, or future information."
    )
    static_family_lines = [
        "- momentum: window 2..504",
        "- reversal: window 2..60",
        "- volatility: window 5..252",
        "- volume_ratio: short_window 2..60 and long_window 5..252, short < long",
        "- price_volume_confirm: price_window 2..252 and volume_window 5..252",
        "- volume_growth: window 2..120",
        "- volume_slope: window 3..120",
        "- volume_acceleration: short_window 3..60 and long_window 5..252, short < long",
        "- volume_surprise: window 5..252",
        "- return_slope: window 3..252",
        "- momentum_acceleration: short_window 2..60 and long_window 5..252, short < long",
        "- trend_efficiency: window 2..252",
        "- downside_volatility: window 5..252",
        "- volume_volatility: window 5..252",
        "- volume_persistence: window 5..252",
        "- price_volume_correlation: window 5..252",
        "- price_volume_divergence: window 5..252",
        "- dollar_volume_growth: short_window 2..60 and long_window 5..252, short < long",
        "- amihud_illiquidity: window 5..252",
    ]
    supported_family_lines = dynamic_family_lines or static_family_lines
    unsupported_note = ""
    if unsupported_requirements:
        rendered = "; ".join(
            f"{row.get('category')}: {row.get('reason')}" for row in unsupported_requirements
        )
        unsupported_note = (
            "\nThe research context contains requirements the supplied daily data cannot satisfy: "
            f"{rendered}. Do not claim to implement those requirements. If useful, describe a daily price-volume "
            "candidate only as a limited proxy.\n"
        )
    user_prompt = "".join([
        f"Market: {str(market).upper()}\n",
        f"Return exactly {int(count)} candidates as {{\"factors\": [...]}}.\n",
        "Each candidate needs: id, family, params, direction, hypothesis. hypothesis must be concise Simplified Chinese.\n",
        "Families and parameters allowed by the current data preflight:\n",
        "\n".join(supported_family_lines),
        "\n",
        "direction must be 1 or -1. IDs must contain only letters, digits, dot, underscore, or dash.\n",
        unsupported_note,
        f"Research context: {str(context or 'diverse, interpretable price-volume hypotheses')[:4000]}",
    ])
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        f"{str(cfg['base_url']).rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=float(cfg["timeout"])) as response:
            parsed = json.loads(response.read().decode("utf-8", errors="ignore"))
        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
        raw_content = message.get("content") if isinstance(message, dict) else ""
        content = _parse_factor_lab_llm_content(str(raw_content or ""))
        raw_factors = content.get("factors") if isinstance(content, dict) else content
        if not isinstance(raw_factors, list):
            raise ValueError("llm_response_factors_missing")
        proposals: list[dict[str, Any]] = []
        rejected: list[str] = []
        used_ids: set[str] = set()
        for index, raw in enumerate(raw_factors[: int(count)]):
            if not isinstance(raw, dict):
                rejected.append(f"row_{index}:not_object")
                continue
            candidate = dict(raw)
            raw_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(candidate.get("id") or f"candidate_{index + 1}"))
            factor_id = ("llm_" + raw_id.lstrip("_")[:70])[:80]
            if factor_id in used_ids:
                factor_id = f"{factor_id[:72]}_{index + 1}"
            used_ids.add(factor_id)
            candidate.update({"id": factor_id, "source": "llm", "model": cfg["model"], "run_id": run_id})
            try:
                normalized = normalize_factor_proposal(candidate)
                if isinstance(feasibility_report, dict):
                    candidate_feasibility = factor_proposal_feasibility(normalized, feasibility_report)
                    if candidate_feasibility.get("status") != "computable":
                        rejected.append(f"{factor_id}:data_preflight:{candidate_feasibility.get('reason')}")
                        continue
                proposals.append(normalized)
            except FactorLabError as exc:
                rejected.append(f"{factor_id}:{exc}")
        usage = parsed.get("usage") if isinstance(parsed, dict) and isinstance(parsed.get("usage"), dict) else {}
        meta.update(
            {
                "status": "completed" if proposals else "invalid_response",
                "run_id": run_id,
                "generated": len(proposals),
                "rejected": rejected,
                "usage": {
                    "prompt_tokens": int(usage.get("prompt_tokens") or 0),
                    "completion_tokens": int(usage.get("completion_tokens") or 0),
                    "total_tokens": int(usage.get("total_tokens") or 0),
                },
            }
        )
        return proposals, meta
    except Exception as exc:
        meta.update({"status": "failed", "reason": str(exc)[:300], "run_id": run_id})
        return [], meta


def _factor_lab_request_for_owner(
    body: FactorLabRunBody,
    *,
    owner_id: str | None,
) -> tuple[Any, dict[str, Any]]:
    """Resolve the owner-scoped universe before fetching daily data or calling an LLM."""
    trader = _auto_trader_service_for_owner(owner_id)
    request = body.model_dump(mode="json")
    cfg = trader.get_config() if hasattr(trader, "get_config") else {}
    if not request.get("symbols"):
        universe = cfg.get("universe") if isinstance(cfg.get("universe"), dict) else {}
        configured = universe.get(str(body.market)) if isinstance(universe, dict) else []
        request["symbols"] = [
            str(symbol or "").strip().upper()
            for symbol in list(configured or [])[: int(body.scan_symbols)]
            if str(symbol or "").strip()
        ]
    return trader, request


def _factor_lab_fundamental_context_for_owner(
    *,
    request: dict[str, Any],
    bars_by_symbol: dict[str, list[Any]],
    owner_id: str | None,
    now: datetime,
) -> dict[str, Any]:
    """Load one immutable owner-scoped PIT snapshot and build its panels.

    This path intentionally never falls back to the live fundamental-score
    cache.  A run either names a frozen snapshot or uses the owner-local
    ``latest`` PIT artifact; missing artifacts stay blocked and do not trigger
    a network refresh as a side effect of research.
    """

    mode = str(request.get("fundamental_data_mode") or "off").strip().lower()
    if mode != "pit_us_v1":
        return prepare_factor_lab_fundamental_context(
            bars_by_symbol=bars_by_symbol,
            request=request,
            snapshot=None,
            now=now,
        )
    market = str(request.get("market") or "us").strip().lower()
    store = FactorLabFundamentalStore(_factor_lab_store_for_owner(owner_id).root)
    snapshot_id = str(request.get("fundamental_snapshot_id") or "").strip()
    snapshot = store.get(market, snapshot_id) if snapshot_id else store.latest(market)
    return prepare_factor_lab_fundamental_context(
        bars_by_symbol=bars_by_symbol,
        request=request,
        snapshot=snapshot,
        now=now,
    )


def auto_trader_factor_lab_fundamental_refresh(
    body: FactorLabFundamentalRefreshBody,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Explicitly refresh the owner-scoped PIT fundamental snapshot.

    The refresh endpoint is intentionally separate from Factor Lab preflight
    and run.  A research run must be reproducible from a selected immutable
    snapshot and must never acquire a new provider response as a side effect.
    The first provider is US SEC Company Facts; other markets report an
    explicit unsupported status until a filing-date-aware adapter is added.
    """

    market = str(body.market or "us").strip().lower()
    if market != "us":
        return {
            "ok": False,
            "status": "blocked",
            "market": market,
            "provider": "sec_edgar_xbrl",
            "reason": "pit_provider_not_available_for_market",
            "message": "当前 PIT 基本面刷新首期仅支持美股 SEC；港股/A 股需接入带披露日期的历史财报适配器。",
        }

    symbols = [str(value or "").strip().upper() for value in list(body.symbols or []) if str(value or "").strip()]
    if not symbols:
        trader = _auto_trader_service_for_owner(owner_id)
        cfg = trader.get_config() if hasattr(trader, "get_config") else {}
        universe = cfg.get("universe") if isinstance(cfg, dict) and isinstance(cfg.get("universe"), dict) else {}
        configured = universe.get(market) if isinstance(universe, dict) else []
        symbols = [
            str(value or "").strip().upper()
            for value in list(configured or [])[: int(body.scan_symbols)]
            if str(value or "").strip()
        ]
    # Refresh the complete scan universe; max_symbols is the downstream
    # research-candidate cap, not the number of symbols eligible for scanning.
    symbols = list(dict.fromkeys(symbols))[: int(body.scan_symbols)]
    if len(symbols) < 3:
        return {
            "ok": False,
            "status": "blocked",
            "market": market,
            "reason": "pit_symbols_insufficient",
            "message": "至少需要 3 个标的，才能形成横截面基本面因子。",
            "symbols": symbols,
        }

    started = time.perf_counter()
    _research_busy_enter("factor_lab_pit_refresh")
    try:
        observations, diagnostics = collect_us_sec_pit_observations(
            symbols=symbols,
            sec_user_agent=_sec_edgar_user_agent_for_owner(owner_id),
        )
        store = FactorLabFundamentalStore(_factor_lab_store_for_owner(owner_id).root)
        latest = store.latest(market)
        if not observations:
            # Do not replace a previously usable snapshot with an empty or
            # blocked refresh result.  Return its id so the UI can explain the
            # safe fallback explicitly.
            return {
                "ok": False,
                "status": str(diagnostics.get("status") or "blocked"),
                "market": market,
                "provider": diagnostics.get("provider", "sec_edgar_xbrl"),
                "reason": diagnostics.get("reason") or "pit_refresh_no_observations",
                "diagnostics": diagnostics,
                "symbols": symbols,
                "preserved_snapshot_id": latest.get("snapshot_id") if isinstance(latest, dict) else None,
            }
        snapshot = store.save(
            market=market,
            observations=observations,
            provider_diagnostics=diagnostics,
        )
        emit_metric(
            event="api.auto_trader.factor_lab_pit_refresh",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": market, "provider": "sec_edgar_xbrl"},
            extra={"snapshot_id": snapshot.get("snapshot_id"), "symbols": symbols},
        )
        return {
            "ok": True,
            "status": "computable",
            "market": market,
            "provider": diagnostics.get("provider", "sec_edgar_xbrl"),
            "snapshot": snapshot,
            "diagnostics": diagnostics,
        }
    except Exception as exc:
        emit_metric(
            event="api.auto_trader.factor_lab_pit_refresh",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": market, "provider": "sec_edgar_xbrl"},
            extra={"error": str(exc)},
        )
        raise HTTPException(
            status_code=502,
            detail={"error": "factor_lab_pit_refresh_failed", "message": str(exc)[:300]},
        ) from exc
    finally:
        _research_busy_leave()


def auto_trader_factor_lab_index_refresh(
    body: FactorLabIndexRefreshBody,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Fetch and freeze benchmark daily bars for later beta/relative factors."""

    market = str(body.market or "us").strip().lower()
    symbols = [str(value or "").strip().upper() for value in list(body.symbols or []) if str(value or "").strip()]
    symbols = list(dict.fromkeys(symbols or DEFAULT_INDEX_SYMBOLS.get(market, [])))[:10]
    if not symbols:
        return {"ok": False, "status": "blocked", "reason": "index_symbols_missing", "market": market}
    trader = _auto_trader_service_for_owner(owner_id)
    fetched: dict[str, list[Any]] = {}
    errors: dict[str, str] = {}
    with longport_history_priority(PRIORITY_LOW):
        for symbol in symbols:
            try:
                bars = list(trader._fetch_bars(symbol, int(body.lookback_days), "1d") or [])
                if bars:
                    fetched[symbol] = bars
                else:
                    errors[symbol] = "bars_empty"
            except Exception as exc:
                errors[symbol] = str(exc)[:300]
    if not fetched:
        return {
            "ok": False,
            "status": "blocked",
            "market": market,
            "symbols": symbols,
            "errors": errors,
            "reason": "index_bars_unavailable",
        }
    store = FactorLabIndexStore(_factor_lab_store_for_owner(owner_id).root)
    snapshot = store.save(market=market, bars_by_symbol=fetched)
    return {
        "ok": True,
        "status": "computable",
        "market": market,
        "snapshot": snapshot,
        "errors": errors,
    }


def _factor_lab_preflight_candidate_report(request: dict[str, Any], report: dict[str, Any]) -> dict[str, Any]:
    """Populate deterministic template/manual candidate rows without buying LLM tokens."""
    raw_candidates = list(request.get("proposals") or [])
    if bool(request.get("include_default_factors", True)):
        raw_candidates = [*default_factor_proposals(), *raw_candidates]
    if not raw_candidates:
        return report
    try:
        proposals = normalize_factor_lab_proposals({**request, "include_default_factors": False, "proposals": raw_candidates})
    except FactorLabError:
        # The run endpoint remains the authority for malformed manual proposals.
        # Preflight still provides field/history capability for an LLM-only request.
        return report
    _, populated = attach_factor_proposal_feasibility(proposals, report)
    return populated


def auto_trader_factor_lab_preflight(
    body: FactorLabRunBody,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """Inspect daily-data support before an LLM is allowed to propose factor formulas."""
    started = time.perf_counter()
    run_now = datetime.now(timezone.utc)
    trader, request = _factor_lab_request_for_owner(body, owner_id=owner_id)
    try:
        with longport_history_priority(PRIORITY_LOW):
            fetched = fetch_factor_lab_bars(
                fetch_bars=lambda symbol, days, kline: trader._fetch_bars(symbol, days, kline),
                request=request,
            )
            fundamental_context = _factor_lab_fundamental_context_for_owner(
                request=request,
                bars_by_symbol=fetched.bars_by_symbol,
                owner_id=owner_id,
                now=run_now,
            )
            feasibility = prepare_factor_feasibility_report(
                bars_by_symbol=fetched.bars_by_symbol,
                request=request,
                fetch_errors=fetched.fetch_errors,
                now=run_now,
                fundamental_context=fundamental_context,
            )
        feasibility = _factor_lab_preflight_candidate_report(request, feasibility)
        llm_families = [
            family for family, row in (feasibility.get("families") or {}).items()
            if isinstance(row, dict) and str(row.get("status") or "") != "blocked"
        ]
        llm_generation = {
            # This is a data-capability plan, not an LLM call.  Keeping it in
            # the report lets the UI distinguish "data allows it" from
            # "tokens have already been spent".
            "requested": int(body.llm_generate_count),
            "allowed": (
                bool(llm_families)
                and int(body.llm_generate_count) > 0
                and str(feasibility.get("research_requirement_status") or "") != "blocked"
            ),
            "supported_families": llm_families,
            "token_spend": 0,
            "reason": (
                "research_requirement_not_supported_by_current_data"
                if str(feasibility.get("research_requirement_status") or "") == "blocked"
                else None
            ),
        }
        feasibility = {**feasibility, "llm_generation_plan": llm_generation}
        result = {
            "ok": True,
            "market": request.get("market"),
            "feasibility": feasibility,
            "llm_generation": llm_generation,
        }
        emit_metric(
            event="api.auto_trader.factor_lab_preflight",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(body.market)},
            extra={"owner_scoped": bool(owner_id)},
        )
        return result
    except FactorLabError as exc:
        emit_metric(
            event="api.auto_trader.factor_lab_preflight",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(body.market)},
            extra={"error": str(exc)},
        )
        raise HTTPException(status_code=400, detail={"error": "factor_lab_invalid_request", "message": str(exc)}) from exc
def auto_trader_factor_lab_run(
    body: FactorLabRunBody,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    # Freeze the session boundary for preflight and the subsequent evaluation.
    # This avoids a close-time race in which the same fetched bars are judged
    # against two different completed trading sessions.
    run_now = datetime.now(timezone.utc)
    trader, request = _factor_lab_request_for_owner(body, owner_id=owner_id)
    store = _factor_lab_store_for_owner(owner_id)
    try:
        with longport_history_priority(PRIORITY_LOW):
            # Fetch once, inspect the real data boundary, then expose only that
            # boundary to the LLM.  The same fetched bars are evaluated below.
            fetched = fetch_factor_lab_bars(
                fetch_bars=lambda symbol, days, kline: trader._fetch_bars(symbol, days, kline),
                request=request,
            )
            fundamental_context = _factor_lab_fundamental_context_for_owner(
                request=request,
                bars_by_symbol=fetched.bars_by_symbol,
                owner_id=owner_id,
                now=run_now,
            )
            feasibility = prepare_factor_feasibility_report(
                bars_by_symbol=fetched.bars_by_symbol,
                request=request,
                fetch_errors=fetched.fetch_errors,
                now=run_now,
                fundamental_context=fundamental_context,
            )
            generated, llm_generation = _generate_factor_lab_llm_proposals(
                count=int(body.llm_generate_count),
                market=str(body.market),
                context=str(body.llm_context or ""),
                owner_id=owner_id,
                feasibility_report=feasibility,
            )
            feasibility = {
                **feasibility,
                "llm_generation_plan": {
                    "requested": int(body.llm_generate_count),
                    "allowed": (
                        bool((llm_generation.get("preflight") or {}).get("supported_families"))
                        and str(feasibility.get("research_requirement_status") or "") != "blocked"
                    ),
                    "supported_families": list((llm_generation.get("preflight") or {}).get("supported_families") or []),
                    "generated": int(llm_generation.get("generated") or 0),
                    "status": llm_generation.get("status"),
                    "token_spend": int((llm_generation.get("usage") or {}).get("total_tokens") or 0),
                    "reason": llm_generation.get("reason"),
                },
            }
            request["proposals"] = list(request.get("proposals") or []) + generated
            request["llm_generation"] = llm_generation
            result = run_factor_lab_with_fetcher(
                fetch_bars=lambda symbol, days, kline: trader._fetch_bars(symbol, days, kline),
                request=request,
                store=store,
                fetched=fetched,
                feasibility_report=feasibility,
                fundamental_context=fundamental_context,
                now=run_now,
            )
        emit_metric(
            event="api.auto_trader.factor_lab_run",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(body.market), "mode": "shadow"},
            extra={
                "snapshot_id": result.get("snapshot_id"),
                "selected_factors": [row.get("id") for row in result.get("selected_factors") or []],
            },
        )
        return result
    except FactorLabError as exc:
        emit_metric(
            event="api.auto_trader.factor_lab_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(body.market), "mode": "shadow"},
            extra={"error": str(exc)},
        )
        raise HTTPException(status_code=400, detail={"error": "factor_lab_invalid_request", "message": str(exc)}) from exc


def auto_trader_factor_lab_latest(
    market: Literal["us", "hk", "cn"] = "us",
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    snapshot = _factor_lab_store_for_owner(owner_id).latest(str(market))
    return {"ok": True, "has_snapshot": bool(snapshot), "snapshot": snapshot}


def auto_trader_factor_lab_registry(*, owner_id: str | None = None) -> dict[str, Any]:
    return {"ok": True, "registry": _factor_lab_store_for_owner(owner_id).registry()}


def auto_trader_factor_lab_strategies(action: str, market: str, body: dict[str, Any] | None = None, *, owner_id: str | None = None) -> dict[str, Any]:
    from api.factor_lab_strategy import FactorStrategyStore, StrategyFreezeBody, StrategyRefreshBody, StrategyPublishBody

    research = _factor_lab_store_for_owner(owner_id)
    store = FactorStrategyStore(research.root, market)
    try:
        if action == "list":
            return {"ok": True, "strategies": store.list()}
        if action == "freeze":
            request = StrategyFreezeBody.model_validate({**(body or {}), "market": market})
            return store.freeze(research.latest(market) or {}, request.model_dump())
        if action == "refresh":
            request = StrategyRefreshBody.model_validate({**(body or {}), "market": market})
            trader = _auto_trader_service_for_owner(owner_id)
            with longport_history_priority(PRIORITY_LOW):
                return store.refresh(request.strategy_id, lambda symbol, days, kline: trader._fetch_bars(symbol, days, kline))
        if action == "publish":
            request = StrategyPublishBody.model_validate({**(body or {}), "market": market})
            return store.publish(request.model_dump())
        raise FactorLabError("strategy_action_invalid")
    except (FactorLabError, FactorLabHandoffError, FileLockTimeout) as exc:
        raise HTTPException(status_code=409, detail={"error": "factor_lab_strategy_rejected", "message": str(exc)}) from exc


def auto_trader_factor_lab_experiments(
    limit: int = 50,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    rows = _factor_lab_store_for_owner(owner_id).experiments(limit=max(1, min(500, int(limit))))
    return {"ok": True, "experiments": rows, "count": len(rows)}


def auto_trader_factor_lab_publish_paper_handoff(
    body: FactorLabPaperHandoffBody,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    snapshot = _factor_lab_store_for_owner(owner_id).latest(str(body.market))
    if not snapshot:
        raise HTTPException(status_code=404, detail={"error": "factor_lab_snapshot_not_found"})
    try:
        result = _factor_lab_handoff_store_for_owner(owner_id).publish(snapshot, body.model_dump(mode="json"))
    except FactorLabHandoffError as exc:
        raise HTTPException(
            status_code=400,
            detail={"error": "factor_lab_paper_handoff_rejected", "message": str(exc)},
        ) from exc
    emit_metric(
        event="api.auto_trader.factor_lab_paper_handoff",
        ok=True,
        elapsed_ms=0.0,
        tags={"market": str(body.market), "mode": "paper"},
        extra={
            "handoff_id": (result.get("handoff") or {}).get("handoff_id"),
            "duplicate": bool(result.get("duplicate")),
        },
    )
    return result


def auto_trader_factor_lab_paper_handoffs(
    limit: int = 50,
    *,
    owner_id: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    rows = _factor_lab_handoff_store_for_owner(owner_id).list(limit=max(1, min(500, int(limit))), market=market)
    return {"ok": True, "handoffs": rows, "count": len(rows)}


def _factor_lab_lot_sizes(symbols: list[str], *, market: str, owner_id: str | None) -> dict[str, Any]:
    if market == "us":
        return {symbol: 1 for symbol in symbols}
    try:
        qctx, _ = ensure_contexts(owner_id=owner_id)
        return {str(row.symbol).upper(): getattr(row, "lot_size", None) for row in broker_get_static_info(qctx, symbols)}
    except Exception:
        # A metadata outage must show "unknown", never an executable zero.
        return {}


def auto_trader_factor_lab_lot_preview(body: dict[str, Any], *, owner_id: str | None = None) -> dict[str, Any]:
    from api.factor_lab_sizing import LotPreviewBody, preview_lots

    request = LotPreviewBody.model_validate(body)
    lots = _factor_lab_lot_sizes([row.symbol for row in request.targets], market=request.market, owner_id=owner_id)
    return preview_lots(request, lots)


def auto_trader_factor_lab_consume_paper_handoff(
    handoff_id: str,
    body: FactorLabPaperConsumeBody,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    handoff = _factor_lab_handoff_store_for_owner(owner_id).get(handoff_id)
    if not handoff:
        raise HTTPException(status_code=404, detail={"error": "factor_lab_paper_handoff_not_found"})
    request = body.model_dump(mode="json")
    request["handoff_id"] = handoff_id
    try:
        if handoff.get("market") != body.market:
            raise FactorLabPaperError("paper_handoff_market_mismatch")
        ledger = _factor_lab_paper_ledger_for_owner(owner_id, body.market)
        state = ledger.snapshot()
        if handoff_id not in state.get("processed_handoffs", {}):
            symbols = sorted({row["symbol"] for row in handoff["target_positions"]} | set(state.get("positions", {})))
            missing = [symbol for symbol in symbols if symbol not in request["lot_sizes"]]
            if missing:
                request["lot_sizes"].update(_factor_lab_lot_sizes(missing, market=body.market, owner_id=owner_id))
        return ledger.consume(handoff, request)
    except FactorLabPaperError as exc:
        raise HTTPException(status_code=400, detail={"error": "factor_lab_paper_consume_rejected", "message": str(exc)}) from exc


def auto_trader_factor_lab_paper_ledger(*, owner_id: str | None = None, market: str | None = None) -> dict[str, Any]:
    return {"ok": True, "ledger": _factor_lab_paper_ledger_for_owner(owner_id, market).snapshot()}


def auto_trader_factor_lab_paper_risk(action: str, market: str, body: dict[str, Any] | None = None, *, owner_id: str | None = None) -> dict[str, Any]:
    from api.factor_lab_risk import PaperRiskUpdateBody, PaperRiskResumeBody

    store = _factor_lab_paper_ledger_for_owner(owner_id, market)
    try:
        if action == "configure":
            parsed = PaperRiskUpdateBody.model_validate({**(body or {}), "market": market})
            return store.configure_risk(parsed.model_dump(exclude={"market"}))
        if action == "resume":
            parsed = PaperRiskResumeBody.model_validate({**(body or {}), "market": market})
            return store.resume_risk(parsed.reason)
        if action != "status":
            raise FactorLabPaperError("paper_risk_action_invalid")
        return store.risk_status()
    except FactorLabPaperError as exc:
        raise HTTPException(status_code=409, detail={"error": "factor_lab_paper_risk_rejected", "message": str(exc)}) from exc


def auto_trader_factor_lab_paper_events(
    limit: int = 50,
    *,
    owner_id: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    rows = _factor_lab_paper_ledger_for_owner(owner_id, market).events(limit=max(1, min(500, int(limit))))
    return {"ok": True, "events": rows, "count": len(rows)}


def _factor_lab_broker_quote_payload(symbols: list[str], *, owner_id: str | None, market: str, with_lots: bool) -> dict[str, Any]:
    qctx, _ = ensure_contexts(owner_id=owner_id)
    quotes = broker_get_quotes(qctx, symbols)
    static = {str(row.symbol).upper(): row for row in broker_get_static_info(qctx, symbols)} if with_lots else {}
    payload = {}
    for row in quotes:
        symbol = str(row.symbol).upper()
        stamp = _extract_quote_timestamp(row)
        payload[symbol] = {"price": getattr(row, "last_done", None), "timestamp": stamp.isoformat() if stamp else None}
        if with_lots:
            payload[symbol]["lot_size"] = getattr(static.get(symbol), "lot_size", 1 if market == "us" else None)
    return payload


def _factor_lab_daily_bar_date(value: Any, *, market: str) -> str:
    """Keep an unzoned daily candle on its broker-provided trading date."""
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.date().isoformat()
    timezone_for_market = {"us": ZoneInfo("America/New_York"), "hk": ZoneInfo("Asia/Hong_Kong"), "cn": ZoneInfo("Asia/Shanghai")}[market]
    return parsed.astimezone(timezone_for_market).date().isoformat()


def _factor_lab_broker_daily_closes(
    symbols: list[str], *, market: str, start: date, end: date, owner_id: str | None,
) -> dict[str, dict[str, float]]:
    """Read unadjusted daily closes for Paper NAV recovery from the broker only."""
    if not symbols or start > end:
        return {}
    qctx, _ = ensure_contexts(owner_id=owner_id)
    closes: dict[str, dict[str, float]] = {}
    with longport_history_priority(PRIORITY_HIGH):
        if not acquire_history_slot(timeout=25.0):
            raise FactorLabWorkerError("paper_backfill_history_queue_busy")
        try:
            for symbol in symbols:
                candles = broker_service.get_history_candlesticks_by_date(
                    qctx,
                    symbol=symbol,
                    period=_resolve_period("1d"),
                    # Paper tracks actual held quantities. Adjusted bars would
                    # create an artificial P&L jump without matching share changes.
                    adjust_type=AdjustType.NoAdjust,
                    start=start,
                    end=end,
                    trade_sessions=TradeSessions.All,
                )
                for candle in candles:
                    try:
                        day = _factor_lab_daily_bar_date(candle.timestamp, market=market)
                        close = float(candle.close)
                    except (AttributeError, TypeError, ValueError, OverflowError):
                        continue
                    if close > 0:
                        closes.setdefault(day, {})[symbol] = close
        finally:
            release_history_slot()
    return closes


def _factor_lab_backfill_paper_valuation(ledger: FactorLabPaperLedgerStore, *, market: str, owner_id: str | None) -> dict[str, Any]:
    state = ledger.snapshot()
    history = state.get("equity_history") or []
    if not history:
        return {"status": "no_history_anchor", "updated": False, "dates": []}
    positions = state.get("positions") or {}
    if not positions:
        return {"status": "no_positions", "updated": False, "dates": []}
    anchor = str(history[-1].get("date") or "")
    sessions = completed_market_sessions(market, after_date=anchor)
    if not sessions:
        return {"status": "up_to_date", "updated": False, "dates": []}
    closes = _factor_lab_broker_daily_closes(
        sorted(positions), market=market, start=date.fromisoformat(sessions[0]["date"]),
        end=date.fromisoformat(sessions[-1]["date"]), owner_id=owner_id,
    )
    return ledger.backfill_daily_closes(market=market, sessions=sessions, closes=closes)


def auto_trader_factor_lab_run_paper_worker(*, body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from api.schemas_auto_trader import FactorLabPaperWorkerRunBody

    parsed = FactorLabPaperWorkerRunBody.model_validate(body)
    if not parsed.force and parsed.price_source != "broker_quote":
        raise HTTPException(status_code=400, detail="paper_worker_live_quote_required")
    handoff_store = _factor_lab_handoff_store_for_owner(owner_id)
    ledger = _factor_lab_paper_ledger_for_owner(owner_id, parsed.market)
    def consume(handoff: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        if not parsed.force:
            created = datetime.fromisoformat(str(handoff.get("created_at") or "").replace("Z", "+00:00"))
            if created.tzinfo is None or not 0 <= (now - created).total_seconds() <= parsed.max_handoff_age_days * 86400:
                raise FactorLabWorkerError("handoff_stale_or_future")
            local_date = market_session_state(parsed.market, now=now)["local_time"][:10]
            if str((handoff.get("source") or {}).get("as_of") or "9999") >= local_date:
                raise FactorLabWorkerError("awaiting_next_session")
        prices, lots = parsed.prices, parsed.lot_sizes
        payload = {}
        if parsed.price_source == "broker_quote":
            symbols = sorted({row["symbol"] for row in handoff["target_positions"]} | set(ledger.snapshot().get("positions", {})))
            payload = _factor_lab_broker_quote_payload(symbols, owner_id=owner_id, market=parsed.market, with_lots=True)
            prices, lots = validate_quotes(payload, symbols, now=datetime.now(timezone.utc), max_age_seconds=parsed.max_quote_age_seconds)
        request = {
            "market": parsed.market,
            "price_source": parsed.price_source,
            "prices": prices,
            "lot_sizes": lots,
            "initial_capital": parsed.initial_capital,
            "commission_bps": parsed.commission_bps,
            "slippage_bps": parsed.slippage_bps,
            "max_total_exposure": parsed.max_total_exposure,
            "min_cash_ratio": parsed.min_cash_ratio,
            "handoff_id": handoff.get("handoff_id"),
            "quote_timestamps": {symbol: row["timestamp"] for symbol, row in payload.items()},
            "max_quote_age_seconds": parsed.max_quote_age_seconds,
        }
        if not parsed.force and not market_session_state(parsed.market)["in_session"]:
            raise FactorLabWorkerError("market_session_ended_during_quote_fetch")
        return ledger.consume(handoff, request)

    try:
        ledger.root.mkdir(parents=True, exist_ok=True)
        with FileLock(str(ledger.root / "paper_worker_scan.lock"), timeout=0):
            try:
                backfill = _factor_lab_backfill_paper_valuation(ledger, market=parsed.market, owner_id=owner_id)
            except Exception as exc:
                result = {"ok": False, "status": "error", "scanned": 0, "consumed": 0, "skipped": 0,
                          "errors": 1, "results": [], "backfill": {"status": "error", "updated": False, "error": str(exc)}}
                return _factor_lab_scheduler(owner_id, parsed.market).record(result)
            if backfill.get("status") in {"no_complete_price_days", "position_timeline_required"}:
                result = {"ok": False, "status": "backfill_pending", "scanned": 0, "consumed": 0, "skipped": 0,
                          "errors": 0, "results": [], "backfill": backfill}
                return _factor_lab_scheduler(owner_id, parsed.market).record(result)
            rows = handoff_store.list(limit=500, market=parsed.market)
            result = run_paper_worker_once(market=parsed.market, handoffs=rows, consume=consume, force=parsed.force,
                                          processed_ids=set(ledger.snapshot().get("processed_handoffs", {})))
            result["backfill"] = backfill
            state = ledger.snapshot()
            if result["status"] != "outside_market_session" and parsed.price_source == "broker_quote" and not result["consumed"] and state.get("positions"):
                try:
                    if state.get("market") and state["market"] != parsed.market:
                        raise FactorLabPaperError("paper_ledger_market_mismatch")
                    quotes = _factor_lab_broker_quote_payload(sorted(state["positions"]), owner_id=owner_id, market=parsed.market, with_lots=False)
                    if not parsed.force and not market_session_state(parsed.market)["in_session"]:
                        raise FactorLabWorkerError("market_session_ended_during_quote_fetch")
                    result["valuation"] = ledger.mark_to_market(market=parsed.market, quotes=quotes,
                                                              expected_updated_at=state["updated_at"], max_quote_age_seconds=parsed.max_quote_age_seconds)
                except Exception as exc:
                    result["valuation"] = {"status": "error", "updated": False, "error": str(exc)}
                    result["ok"], result["status"] = False, "error"
                    result["errors"] = result.get("errors", 0) + 1
            result["risk"] = ledger.risk_status()
            if result["risk"]["tripped"] and result["status"] == "completed":
                result["status"] = "risk_blocked"
            return _factor_lab_scheduler(owner_id, parsed.market).record(result)
    except FileLockTimeout as exc:
        raise HTTPException(status_code=409, detail="paper_worker_scan_in_progress") from exc
    except FactorLabPaperError as exc:
        raise HTTPException(status_code=400, detail={"error": "factor_lab_worker_rejected", "message": str(exc)}) from exc


_FACTOR_PAPER_SCHEDULERS: dict[tuple[str, str], PaperWorkerScheduler] = {}
_FACTOR_PAPER_SCHEDULERS_LOCK = threading.RLock()


def _factor_lab_scheduler(owner_id: str | None, market: str | None = None) -> PaperWorkerScheduler:
    owner = _normalize_runtime_owner(owner_id)
    if not owner:
        raise HTTPException(status_code=400, detail="paper_worker_owner_required")
    root, selected = _factor_lab_account(owner, market)
    key = (owner, selected)
    with _FACTOR_PAPER_SCHEDULERS_LOCK:
        if key not in _FACTOR_PAPER_SCHEDULERS:
            _FACTOR_PAPER_SCHEDULERS[key] = PaperWorkerScheduler(
                root,
                lambda config: auto_trader_factor_lab_run_paper_worker(body=config, owner_id=owner),
            )
        return _FACTOR_PAPER_SCHEDULERS[key]


def _restore_factor_lab_paper_worker(owner_id: str | None, market: str | None) -> dict[str, Any]:
    """Resume only a worker that the same owner previously and explicitly enabled."""
    from api.schemas_auto_trader import FactorLabPaperWorkerRunBody

    scheduler = _factor_lab_scheduler(owner_id, market)
    state = scheduler.status()
    config = state.get("config") if isinstance(state.get("config"), dict) else {}
    if state["running"] or not config.get("enabled"):
        return state
    try:
        allowed = FactorLabPaperWorkerRunBody.model_fields
        parsed = FactorLabPaperWorkerRunBody.model_validate({key: value for key, value in config.items() if key in allowed})
        if parsed.force or parsed.price_source != "broker_quote":
            raise ValueError("scheduled_worker_requires_broker_quotes_and_market_session")
        return scheduler.start(parsed.model_dump(mode="json"))
    except Exception as exc:
        scheduler.record({"ok": False, "status": "recovery_error", "error": str(exc), "consumed": 0, "scanned": 0})
        return scheduler.status()


def auto_trader_factor_lab_paper_worker_control(action: str, body: dict[str, Any] | None = None, *, owner_id: str | None = None) -> dict[str, Any]:
    from api.schemas_auto_trader import FactorLabPaperWorkerRunBody

    if action == "start":
        parsed = FactorLabPaperWorkerRunBody.model_validate(body or {})
        if parsed.force or parsed.price_source != "broker_quote":
            raise HTTPException(status_code=400, detail="scheduled_worker_requires_broker_quotes_and_market_session")
        return _factor_lab_scheduler(owner_id, parsed.market).start(parsed.model_dump(mode="json"))
    if action == "status":
        return _restore_factor_lab_paper_worker(owner_id, (body or {}).get("market"))
    scheduler = _factor_lab_scheduler(owner_id, (body or {}).get("market"))
    if action == "stop":
        return scheduler.stop()
    return scheduler.status()


def auto_trader_factor_lab_paper_accounts(*, owner_id: str | None = None) -> dict[str, Any]:
    accounts = []
    for market, currency in PAPER_CURRENCIES.items():
        ledger = _factor_lab_paper_ledger_for_owner(owner_id, market)
        state = ledger.snapshot()
        worker = _factor_lab_scheduler(owner_id, market).status()
        accounts.append({"market": market, "currency": currency, "account_id": f"paper-{market}",
                         "initialized": ledger._state_path().exists(), "equity": state["equity"],
                         "cash": state["cash"], "position_count": len(state.get("positions") or {}),
                         "worker_running": worker["running"]})
    return {"ok": True, "accounts": accounts}


@app.on_event("shutdown")
def _shutdown_factor_paper_schedulers() -> None:
    for scheduler in list(_FACTOR_PAPER_SCHEDULERS.values()):
        scheduler.stop_event.set()


def _fundamental_score_symbols_from_config(market: str) -> list[str]:
    cfg = auto_trader.get_config() if hasattr(auto_trader, "get_config") else {}
    universe = cfg.get("universe") if isinstance(cfg, dict) and isinstance(cfg.get("universe"), dict) else {}
    values = universe.get(str(market or "us").lower()) if isinstance(universe, dict) else []
    rows = values if isinstance(values, list) else []
    out: list[str] = []
    seen: set[str] = set()
    for raw in rows:
        symbol = str(raw or "").strip().upper()
        if symbol and symbol not in seen:
            out.append(symbol)
            seen.add(symbol)
    return out[:30]


def _fmp_api_key_for_owner(owner_id: str | None) -> str:
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return ""
    return str(resolve_user_env_with_defaults(owner, Path(ROOT)).get("FMP_API_KEY") or "").strip()


def _sec_edgar_user_agent_for_owner(owner_id: str | None) -> str:
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return ""
    return str(resolve_user_env_with_defaults(owner, Path(ROOT)).get("SEC_EDGAR_USER_AGENT") or "").strip()


def auto_trader_fundamental_scores(
    market: Optional[str] = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    mk = str(market or (auto_trader.get_config().get("market", "us") if hasattr(auto_trader, "get_config") else "us")).lower()
    return get_cached_fundamental_scores(market=mk, owner_id=owner_id)


def auto_trader_fundamental_scores_refresh(
    body: Optional[AutoTraderFundamentalScoresRefreshBody] = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    cfg = auto_trader.get_config() if hasattr(auto_trader, "get_config") else {}
    market = str(body.market if body and body.market else cfg.get("market", "us")).lower()
    input_symbols = body.symbols if body and isinstance(body.symbols, list) else []
    symbols = [str(value or "").strip().upper() for value in input_symbols if str(value or "").strip()]
    if not symbols:
        symbols = _fundamental_score_symbols_from_config(market)
    if not symbols:
        raise HTTPException(status_code=400, detail={"error": "fundamental_score_symbols_empty", "market": market})
    _research_busy_enter("fundamental_scores_refresh")
    started = time.perf_counter()
    try:
        result = refresh_fundamental_scores(
            symbols=symbols,
            market=market,
            fmp_api_key=_fmp_api_key_for_owner(owner_id),
            owner_id=owner_id,
            sec_user_agent=_sec_edgar_user_agent_for_owner(owner_id),
            force_refresh=bool(body.force_refresh) if body else False,
            max_symbols_per_refresh=body.max_symbols if body else None,
        )
        snapshot = merge_fundamental_profiles_into_research_snapshot(market=market, owner_id=owner_id)
        emit_metric(
            event="api.auto_trader.fundamental_scores_refresh",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": market},
            extra={"symbols": result.get("requested_symbols", []), "summary": result.get("summary", {})},
        )
        return {**result, "research_snapshot": snapshot}
    except Exception as exc:
        emit_metric(
            event="api.auto_trader.fundamental_scores_refresh",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": market},
            extra={"error": str(exc)},
        )
        raise
    finally:
        _research_busy_leave()


def auto_trader_research_snapshot_history_list(
    history_type: str,
    market: Optional[str] = Query(None),
) -> dict[str, Any]:
    return list_research_snapshot_history(market=market, history_type=history_type)


def auto_trader_research_snapshot_history_get(
    history_type: str,
    snapshot_id: str,
    market: Optional[str] = Query(None),
) -> dict[str, Any]:
    raw = get_research_snapshot_history_result(
        market=market,
        history_type=history_type,
        snapshot_id=snapshot_id,
    )
    if not raw:
        raise HTTPException(
            status_code=404,
            detail={"error": "snapshot_history_not_found", "history_type": history_type, "snapshot_id": snapshot_id},
        )
    return raw


def auto_trader_research_run(
    body: Optional[AutoTraderResearchRunBody] = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    trace_id = f"trace-{uuid4().hex[:12]}"
    owner = _normalize_runtime_owner(owner_id)
    trader = _auto_trader_service_for_owner(owner) if owner else auto_trader
    cfg = trader.get_config()
    market = (body.market if body and body.market else cfg.get("market", "us")) or "us"
    kline = (body.kline if body and body.kline else cfg.get("kline", "1d")) or "1d"
    top_n = int(body.top_n if body and body.top_n is not None else cfg.get("top_n", 8) or 8)
    backtest_days = int(
        body.backtest_days if body and body.backtest_days is not None else cfg.get("backtest_days", 180) or 180
    )
    selected_symbols: list[str] = []
    if body and isinstance(body.symbols, list):
        seen: set[str] = set()
        for raw in body.symbols:
            sym = str(raw or "").strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            selected_symbols.append(sym)
    research_options = {
        "run_openbb": bool(body.run_openbb) if body and body.run_openbb is not None else True,
        "openbb_modules": dict(body.openbb_modules) if body and isinstance(body.openbb_modules, dict) else None,
        "run_tradingagents": bool(body.run_tradingagents) if body and body.run_tradingagents is not None else True,
        "run_pair_backtest": bool(body.run_pair_backtest) if body and body.run_pair_backtest is not None else True,
        "run_ml_diagnostics": bool(body.run_ml_diagnostics) if body and body.run_ml_diagnostics is not None else True,
    }
    async_run = bool(body.async_run) if body else False
    if async_run:
        if _count_active_research_tasks() >= _RESEARCH_TASK_MAX_PENDING:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "too_many_pending_tasks",
                    "max_pending": _RESEARCH_TASK_MAX_PENDING,
                },
            )
        dedupe = _find_duplicate_async_task(
            task_type="research",
            params_subset={
                "owner_id": owner or None,
                "market": str(market),
                "kline": str(kline),
                "top_n": max(1, top_n),
                "backtest_days": max(90, backtest_days),
                "symbols": list(selected_symbols),
                "research_options": dict(research_options),
            },
        )
        if isinstance(dedupe, dict):
            return {
                "ok": True,
                "accepted": False,
                "mode": "async",
                "task_id": dedupe.get("task_id"),
                "trace_id": dedupe.get("trace_id"),
                "message": "duplicate_task_reused",
            }
        task_id = f"rs-{uuid4().hex[:12]}"
        row = {
            "task_id": task_id,
            "trace_id": trace_id,
            "task_type": "research",
            "status": "queued",
            "created_at": datetime.now().isoformat(),
            "progress_pct": 0,
            "progress_stage": "queued",
            "progress_text": "任务排队中",
            "progress_updated_at": datetime.now().isoformat(),
            "params": {
                "owner_id": owner or None,
                "market": str(market),
                "kline": str(kline),
                "top_n": max(1, top_n),
                "backtest_days": max(90, backtest_days),
                "symbols": list(selected_symbols),
                "research_options": dict(research_options),
            },
        }
        _put_research_task(task_id, row)
        _RESEARCH_EXECUTOR.submit(
            _run_research_task,
            task_id,
            trace_id,
            str(market),
            str(kline),
            max(1, top_n),
            max(90, backtest_days),
            list(selected_symbols),
            dict(research_options),
            owner,
        )
        emit_metric(
            event="api.auto_trader.research_run",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"mode": "async", "market": str(market), "kline": str(kline)},
            extra={
                "task_id": task_id,
                "trace_id": trace_id,
                "selected_symbols_count": len(selected_symbols),
                "research_options": dict(research_options),
            },
        )
        return {"ok": True, "accepted": True, "mode": "async", "task_id": task_id, "trace_id": trace_id}

    try:
        _research_busy_enter("research_sync")
        with longport_history_priority(PRIORITY_LOW):
            snap = run_research_snapshot(
                trader=trader,
                market=str(market),
                kline=str(kline),
                top_n=max(1, top_n),
                backtest_days=max(90, backtest_days),
                trace_id=trace_id,
                selected_symbols=list(selected_symbols),
                **research_options,
                owner_id=owner,
            )
        emit_metric(
            event="api.auto_trader.research_run",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline)},
            extra={
                "trace_id": trace_id,
                "top_n": max(1, top_n),
                "backtest_days": max(90, backtest_days),
                "selected_symbols_count": len(selected_symbols),
                "research_options": dict(research_options),
            },
        )
        return {"ok": True, "trace_id": trace_id, "snapshot": snap}
    except Exception as e:
        emit_metric(
            event="api.auto_trader.research_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline)},
            extra={"trace_id": trace_id, "error": str(e)},
        )
        raise
    finally:
        _research_busy_leave()


def auto_trader_research_task_status(task_id: str) -> dict[str, Any]:
    row = _get_research_task(task_id)
    if not row:
        raise HTTPException(status_code=404, detail={"error": "task_not_found", "task_id": task_id})
    if str(row.get("status", "")).lower() == "queued":
        rows = _list_research_tasks()
        queued_positions = _queued_task_positions(rows)
        qp = int(queued_positions.get(str(task_id), 0) or 0)
        row["queue_position"] = qp
        row["queue_ahead"] = max(0, qp - 1) if qp else 0
    return row


def auto_trader_research_task_cancel(task_id: str) -> dict[str, Any]:
    row = _get_research_task(task_id)
    if not row:
        raise HTTPException(status_code=404, detail={"error": "task_not_found", "task_id": task_id})
    status = str(row.get("status", "")).lower()
    if status in {"completed", "failed", "cancelled"}:
        return {"ok": True, "task_id": task_id, "status": status, "message": "task_already_finished"}
    row["status"] = "cancelled"
    row["cancelled_at"] = datetime.now().isoformat()
    _set_task_progress(
        row,
        pct=row.get("progress_pct", 0),
        stage="cancelled",
        text="任务已取消",
    )
    _put_research_task(task_id, row)
    return {"ok": True, "task_id": task_id, "status": "cancelled"}


def auto_trader_research_model_compare(top: int = 10) -> dict[str, Any]:
    return get_model_compare(top=max(1, min(50, int(top))))


def auto_trader_research_strategy_matrix_run(
    body: Optional[AutoTraderStrategyMatrixRunBody] = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    trace_id = f"trace-{uuid4().hex[:12]}"
    owner = _normalize_runtime_owner(owner_id)
    trader = _auto_trader_service_for_owner(owner)
    cfg = trader.get_config()
    market = (body.market if body and body.market else cfg.get("market", "us")) or "us"
    kline = str(body.kline if body and body.kline else cfg.get("kline", "1d") or "1d")
    backtest_days = int(
        body.backtest_days if body and body.backtest_days is not None else cfg.get("backtest_days", 180) or 180
    )
    top_n = int(body.top_n if body and body.top_n is not None else cfg.get("top_n", 8) or 8)
    max_strategies = int(body.max_strategies if body and body.max_strategies is not None else 4)
    max_drawdown_limit_pct = float(
        body.max_drawdown_limit_pct if body and body.max_drawdown_limit_pct is not None else 30.0
    )
    min_symbols_used = int(body.min_symbols_used if body and body.min_symbols_used is not None else 3)
    matrix_overrides = body.matrix_overrides if body and isinstance(body.matrix_overrides, dict) else None
    async_run = bool(body.async_run) if body else True
    _sm_pool_mode = "config_subset" if bool((matrix_overrides or {}).get("use_config_strategies_only")) else "all_registered"
    _sm_task_params = _strategy_matrix_task_params(
        cfg,
        owner_id=owner,
        market=str(market),
        kline=kline,
        backtest_days=backtest_days,
        top_n=int(top_n),
        max_strategies=int(max_strategies),
        max_drawdown_limit_pct=float(max_drawdown_limit_pct),
        min_symbols_used=int(min_symbols_used),
        strategy_pool_mode=_sm_pool_mode,
        matrix_overrides=matrix_overrides,
    )

    if async_run:
        if _count_active_research_tasks() >= _RESEARCH_TASK_MAX_PENDING:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "too_many_pending_tasks",
                    "max_pending": _RESEARCH_TASK_MAX_PENDING,
                },
            )
        dedupe = _find_duplicate_async_task(
            task_type="strategy_matrix",
            params_subset=_sm_task_params,
        )
        if isinstance(dedupe, dict):
            return {
                "ok": True,
                "accepted": False,
                "mode": "async",
                "task_id": dedupe.get("task_id"),
                "trace_id": dedupe.get("trace_id"),
                "message": "duplicate_task_reused",
            }
        task_id = f"sm-{uuid4().hex[:12]}"
        row = {
            "task_id": task_id,
            "trace_id": trace_id,
            "task_type": "strategy_matrix",
            "status": "queued",
            "created_at": datetime.now().isoformat(),
            "progress_pct": 0,
            "progress_stage": "queued",
            "progress_text": "任务排队中",
            "progress_updated_at": datetime.now().isoformat(),
            "params": dict(_sm_task_params),
        }
        _put_research_task(task_id, row)
        _RESEARCH_EXECUTOR.submit(
            _run_strategy_matrix_task,
            task_id,
            trace_id,
            str(market),
            kline,
            max(60, min(365, backtest_days)),
            max(8, min(30, top_n)),
            max(6, min(20, max_strategies)),
            max(1.0, min(80.0, max_drawdown_limit_pct)),
            max(3, min(30, min_symbols_used)),
            matrix_overrides,
            owner,
        )
        emit_metric(
            event="api.auto_trader.research_strategy_matrix_run",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"mode": "async", "market": str(market)},
            extra={"task_id": task_id, "trace_id": trace_id},
        )
        return {"ok": True, "accepted": True, "mode": "async", "task_id": task_id, "trace_id": trace_id}

    try:
        _research_busy_enter("strategy_matrix")
        with longport_history_priority(PRIORITY_LOW):
            result = run_strategy_param_matrix(
                trader=trader,
                market=str(market),
                kline=kline,
                backtest_days=max(60, min(365, backtest_days)),
                top_n=max(8, min(30, top_n)),
                max_strategies=max(6, min(20, max_strategies)),
                max_drawdown_limit_pct=max(1.0, min(80.0, max_drawdown_limit_pct)),
                min_symbols_used=max(3, min(30, min_symbols_used)),
                trace_id=trace_id,
                matrix_overrides=matrix_overrides,
                owner_id=owner,
            )
        emit_metric(
            event="api.auto_trader.research_strategy_matrix_run",
            ok=bool(result.get("ok", True)),
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"mode": "sync", "market": str(market)},
            extra={"trace_id": trace_id, "top_n": max(1, min(30, top_n))},
        )
        return {"ok": bool(result.get("ok", True)), "trace_id": trace_id, "result": result}
    except Exception as e:
        emit_metric(
            event="api.auto_trader.research_strategy_matrix_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market)},
            extra={"trace_id": trace_id, "error": str(e)},
        )
        raise
    finally:
        _research_busy_leave()


def auto_trader_research_strategy_matrix_result(market: Optional[str] = Query(None)) -> dict[str, Any]:
    cfg = auto_trader.get_config() if hasattr(auto_trader, "get_config") else {}
    m = str(market or (cfg.get("market") if isinstance(cfg, dict) else None) or "us")
    row = get_strategy_param_matrix_result(m)
    return {"has_result": bool(row), "result": row if row else {}, "market": m}


def auto_trader_research_ml_matrix_run(
    body: Optional[AutoTraderMlMatrixRunBody] = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    started = time.perf_counter()
    trace_id = f"trace-{uuid4().hex[:12]}"
    owner = _normalize_runtime_owner(owner_id)
    trader = _auto_trader_service_for_owner(owner) if owner else auto_trader
    cfg = trader.get_config()
    market = (body.market if body and body.market else cfg.get("market", "us")) or "us"
    kline = (body.kline if body and body.kline else cfg.get("kline", "1d")) or "1d"
    top_n = int(body.top_n if body and body.top_n is not None else cfg.get("top_n", 8) or 8)
    signal_bars_days = int(
        body.signal_bars_days if body and body.signal_bars_days is not None else cfg.get("signal_bars_days", 300) or 300
    )
    matrix_overrides = body.matrix_overrides if body and isinstance(body.matrix_overrides, dict) else None
    constraints = body.constraints if body and isinstance(body.constraints, dict) else None
    ranking_weights = body.ranking_weights if body and isinstance(body.ranking_weights, dict) else None
    async_run = bool(body.async_run) if body else True

    if async_run:
        if _count_active_research_tasks() >= _RESEARCH_TASK_MAX_PENDING:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "too_many_pending_tasks",
                    "max_pending": _RESEARCH_TASK_MAX_PENDING,
                },
            )
        dedupe = _find_duplicate_async_task(
            task_type="ml_matrix",
            params_subset={
                "owner_id": owner or None,
                "market": str(market),
                "kline": str(kline),
                "top_n": max(1, min(30, top_n)),
                "signal_bars_days": max(300, min(365, signal_bars_days)),
            },
        )
        if isinstance(dedupe, dict):
            return {
                "ok": True,
                "accepted": False,
                "mode": "async",
                "task_id": dedupe.get("task_id"),
                "trace_id": dedupe.get("trace_id"),
                "message": "duplicate_task_reused",
            }
        task_id = f"mm-{uuid4().hex[:12]}"
        row = {
            "task_id": task_id,
            "trace_id": trace_id,
            "task_type": "ml_matrix",
            "status": "queued",
            "created_at": datetime.now().isoformat(),
            "progress_pct": 0,
            "progress_stage": "queued",
            "progress_text": "任务排队中",
            "progress_updated_at": datetime.now().isoformat(),
            "params": {
                "owner_id": owner or None,
                "market": str(market),
                "kline": str(kline),
                "top_n": max(1, min(30, top_n)),
                "signal_bars_days": max(300, min(365, signal_bars_days)),
            },
        }
        _put_research_task(task_id, row)
        _RESEARCH_EXECUTOR.submit(
            _run_ml_matrix_task,
            task_id,
            trace_id,
            str(market),
            str(kline),
            max(1, min(30, top_n)),
            max(300, min(365, signal_bars_days)),
            matrix_overrides,
            constraints,
            ranking_weights,
            owner,
        )
        emit_metric(
            event="api.auto_trader.research_ml_matrix_run",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"mode": "async", "market": str(market), "kline": str(kline)},
            extra={"task_id": task_id, "trace_id": trace_id},
        )
        return {"ok": True, "accepted": True, "mode": "async", "task_id": task_id, "trace_id": trace_id}

    try:
        _research_busy_enter("ml_matrix")
        with longport_history_priority(PRIORITY_LOW):
            result = run_ml_param_matrix(
                trader=trader,
                market=str(market),
                kline=str(kline),
                top_n=max(1, min(30, top_n)),
                signal_bars_days=max(300, min(365, signal_bars_days)),
                trace_id=trace_id,
                matrix_overrides=matrix_overrides,
                constraints=constraints,
                ranking_weights=ranking_weights,
                owner_id=owner,
            )
        emit_metric(
            event="api.auto_trader.research_ml_matrix_run",
            ok=True,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"mode": "sync", "market": str(market), "kline": str(kline)},
            extra={"trace_id": trace_id, "top_n": max(1, min(30, top_n))},
        )
        return {"ok": True, "trace_id": trace_id, "result": result}
    except Exception as e:
        emit_metric(
            event="api.auto_trader.research_ml_matrix_run",
            ok=False,
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            tags={"market": str(market), "kline": str(kline)},
            extra={"trace_id": trace_id, "error": str(e)},
        )
        raise
    finally:
        _research_busy_leave()


def auto_trader_research_ml_matrix_result(market: Optional[str] = Query(None)) -> dict[str, Any]:
    cfg = auto_trader.get_config() if hasattr(auto_trader, "get_config") else {}
    m = str(market or (cfg.get("market") if isinstance(cfg, dict) else None) or "us")
    row = get_ml_param_matrix_result(m)
    return {"has_result": bool(row), "result": row if row else {}, "market": m}


def auto_trader_research_ml_matrix_apply_to_config(
    body: Optional[AutoTraderMlMatrixApplyBody] = None,
) -> dict[str, Any]:
    """一键将 ML 矩阵选中的最优（或指定 variant）参数合并到 auto_trader_config.json。"""
    cfg0 = auto_trader.get_config() if hasattr(auto_trader, "get_config") else {}
    mkt = str((cfg0.get("market") if isinstance(cfg0, dict) else None) or "us")
    snapshot_id = str(getattr(body, "snapshot_id", "") or "").strip() if body else ""
    if snapshot_id:
        raw = get_research_snapshot_history_result(
            market=mkt,
            history_type="ml_matrix",
            snapshot_id=snapshot_id,
        )
    else:
        raw = get_ml_param_matrix_result(mkt)
    if not isinstance(raw, dict) or not raw:
        raise HTTPException(status_code=400, detail="no_ml_matrix_result_run_matrix_first")
    if not bool(raw.get("ok")):
        err = str(raw.get("error") or "ml_matrix_not_ok")
        raise HTTPException(status_code=400, detail={"error": err, "message": "ML矩阵上次运行未成功，无法应用"})

    variant = (body.variant if body else "auto") or "auto"
    enable_ml = bool(body.enable_ml_filter) if body else True
    picked, source = resolve_ml_matrix_row_for_apply(raw, variant)
    if not picked or not isinstance(picked.get("params"), dict):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "no_applicable_ml_matrix_row",
                "message": "没有可选中的矩阵行（可先放宽约束或改用 variant=best_score）",
                "variant": variant,
            },
        )

    patch = ml_matrix_row_to_auto_trader_patch(picked)
    if not patch:
        raise HTTPException(status_code=400, detail="invalid_ml_matrix_params")

    payload: dict[str, Any] = {**patch, "ml_filter_enabled": bool(enable_ml)}
    cfg = auto_trader.update_config(payload)
    emit_metric(
        event="api.auto_trader.research_ml_matrix_apply_to_config",
        ok=True,
        tags={"variant": str(variant), "source": str(source)},
        extra={"ml_model_type": patch.get("ml_model_type")},
    )
    return {
        "ok": True,
        "applied_from": source,
        "variant": variant,
        "ml_filter_enabled": bool(enable_ml),
        "patch": patch,
        "picked_summary": {
            "score": picked.get("score"),
            "pass_constraints": picked.get("pass_constraints"),
            "metrics": picked.get("metrics"),
        },
        "config": cfg,
        "message": "已合并 ML 参数到自动交易配置；如需让独立 Worker 生效，请在 Auto Trader 页面手动启动或重启。",
        **manual_worker_sync_notice(),
    }


def auto_trader_research_ab_report() -> dict[str, Any]:
    row = get_factor_ab_report()
    return {"has_report": bool(row), "report": row if row else {}}


def auto_trader_research_ab_report_markdown() -> dict[str, Any]:
    return get_factor_ab_report_markdown()


class TradingAgentsAnalyzeBody(BaseModel):
    symbol: str
    question: Optional[str] = None
    market: Optional[str] = "us"
    async_run: Optional[bool] = True
    # 与前端预设问题标签 id 对齐（mkt/news/fund/risk/position/short）；不传或空列表=完整报告与默认分析师组合
    selected_template_ids: Optional[list[str]] = None


class TradingAgentsChatBody(BaseModel):
    """A bounded conversational turn for MCP-backed TradingAgents chat."""

    symbol: Optional[str] = ""
    market: Optional[str] = "us"
    messages: list[dict[str, Any]] = Field(default_factory=list)
    async_run: Optional[bool] = True
    allow_trade: Optional[bool] = False
    confirmation_token: Optional[str] = None
    confirmed_tool_call: Optional[dict[str, Any]] = None


def _tradingagents_chat_model_config() -> dict[str, Any]:
    provider = str(os.getenv("TRADINGAGENTS_LLM_PROVIDER", "openai")).strip().lower() or "openai"
    quick_model = str(os.getenv("TRADINGAGENTS_QUICK_MODEL", "")).strip()
    deep_model = str(os.getenv("TRADINGAGENTS_DEEP_MODEL", "")).strip()
    timeout = max(5.0, min(float(os.getenv("TRADINGAGENTS_CHAT_TIMEOUT_SECONDS", "20") or 20), 90.0))
    if provider == "deepseek":
        return {
            "provider": provider,
            "api_key": str(os.getenv("DEEPSEEK_API_KEY", "")).strip(),
            "base_url": str(os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")).rstrip("/"),
            "model": quick_model or deep_model or "deepseek-chat",
            "timeout": timeout,
        }
    if provider == "openai":
        return {
            "provider": provider,
            "api_key": str(os.getenv("OPENAI_API_KEY", "")).strip(),
            "base_url": str(os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")).rstrip("/"),
            "model": quick_model or deep_model or "gpt-5.4-mini",
            "timeout": timeout,
        }
    return {"provider": provider, "api_key": "", "base_url": "", "model": quick_model or deep_model, "timeout": timeout}


def _call_tradingagents_chat_completion(
    *,
    symbol: str,
    market: str,
    user_question: str,
    report_markdown: str,
    action: Any = None,
    confidence: Any = None,
) -> Optional[str]:
    cfg = _tradingagents_chat_model_config()
    provider = str(cfg.get("provider") or "")
    api_key = str(cfg.get("api_key") or "")
    model = str(cfg.get("model") or "").strip()
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    if provider not in {"openai", "deepseek"} or not api_key or not model or not base_url:
        return None

    system_prompt = (
        "你是交易研究聊天助手。你必须用简体中文回答。"
        "只回答用户当前问题，不要按模板展开无关模块。"
        "你可以基于给定 TradingAgents 研究材料总结，但不要编造材料里没有的数据。"
        "如果结论不确定，要明确说不确定，并给出需要观察的触发条件。"
        "涉及交易方向时，必须给出偏看涨/偏看跌/中性之一、核心理由和置信度。"
        "回答保持简洁，通常 3-6 个要点即可。"
    )
    if str(market or "").strip().lower() == "cn":
        system_prompt += (
            "A股回答必须显式使用研究材料中的 Fundamental snapshot v2、事件摘要、公司公告和数据源诊断；"
            "如果这些材料缺失，必须说明缺失并降低结论置信度；"
            "不要把公共源表述为券商实盘数据。"
        )
    user_prompt = (
        f"标的：{symbol}\n"
        f"市场：{market}\n"
        f"TradingAgents action：{action or '-'}\n"
        f"TradingAgents confidence：{confidence if confidence is not None else '-'}\n\n"
        f"用户问题：\n{str(user_question or '').strip()[:4000]}\n\n"
        f"可参考研究材料：\n{str(report_markdown or '').strip()[:16000]}"
    )
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=float(cfg.get("timeout") or 20)) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            parsed = json.loads(raw)
        choices = parsed.get("choices") if isinstance(parsed, dict) else None
        if not choices:
            return None
        msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        text = str(content or "").strip()
        return text or None
    except Exception:
        return None


def _trim_tradingagents_tasks() -> None:
    with _TRADINGAGENTS_TASKS_LOCK:
        if len(_TRADINGAGENTS_TASKS) <= _TRADINGAGENTS_TASK_MAX_KEEP:
            return
        items = sorted(
            _TRADINGAGENTS_TASKS.items(),
            key=lambda kv: str(kv[1].get("created_at") or ""),
            reverse=True,
        )
        keep_ids = {task_id for task_id, _ in items[: _TRADINGAGENTS_TASK_MAX_KEEP]}
        remove_ids = [task_id for task_id in _TRADINGAGENTS_TASKS.keys() if task_id not in keep_ids]
        for task_id in remove_ids:
            _TRADINGAGENTS_TASKS.pop(task_id, None)


def _normalize_tradingagents_symbol(symbol: str, market: str) -> str:
    raw = str(symbol or "").strip().upper()
    if not raw:
        return ""
    if "." in raw:
        return raw
    mk = str(market or "us").strip().lower()
    if mk == "hk":
        digits = "".join(ch for ch in raw if ch.isdigit())
        if digits:
            return f"{digits.zfill(5)}.HK"
        return f"{raw}.HK"
    if mk == "cn":
        digits = "".join(ch for ch in raw if ch.isdigit())
        if digits:
            norm = digits.zfill(6)
            if norm.startswith(("6", "9")):
                return f"{norm}.SH"
            return f"{norm}.SZ"
        return f"{raw}.SH"
    return f"{raw}.US"


def _tradingagents_empty_report_markdown(symbol: str, insight: dict[str, Any]) -> str:
    """无 research_report_markdown 时给出可操作的失败说明（避免只显示「暂无可用报告」）。"""
    reason = str(insight.get("reason") or "").strip()
    err = str(insight.get("error") or "").strip()
    lines: list[str] = [
        f"# {symbol} TradingAgents 分析",
        "",
        "暂无可用报告。",
        "",
        "## 排查说明",
    ]
    if reason:
        lines.append(f"- **原因代码**：`{reason}`")
    if err:
        lines.append(f"- **错误信息**：{err[:800]}")
    hints: dict[str, str] = {
        "tradingagents_disabled": "在 **设置** 页开启 TradingAgents（`TRADINGAGENTS_ENABLED`），并保存；同时配置所选 LLM 的 API Key（如 OpenAI 填 `OPENAI_API_KEY`）。",
        "tradingagents_llm_key_missing": "TradingAgents 已启用，但当前 LLM Provider 的 API Key 未配置。请在 **设置** 中填写对应 Key；行情数据已支持 `TRADINGAGENTS_DATA_SOURCE=auto`，无券商时会先走本地公共行情兜底（EastMoney/AkShare/本地缓存/Yahoo/Stooq）。",
        "tradingagents_import_failed": "当前**运行后端的 Python 环境**未安装 `tradingagents`。请在项目根目录激活与 uvicorn 相同的 venv，执行：`pip install -r requirements-tradingagents.txt` 或 `pip install tradingagents`，然后重启 API。",
        "tradingagents_run_failed": "运行失败（常见：API Key 无效/欠费、模型名不可用、网络问题）。请在本账号 **设置** 中核对 Key 与 `TRADINGAGENTS_LLM_PROVIDER`、模型名。若使用 DeepSeek，多智能体场景请用 **`deepseek-chat`**，不要用 `deepseek-reasoner`（思考模式需回传 reasoning_content，易 400）。",
        "tradingagents_timeout": "分析超时。可在设置中增大 `TRADINGAGENTS_TIMEOUT_SECONDS` 后再试。",
        "tradingagents_rate_limited": "触发 LLM 限流，请稍后再试。",
        "tradingagents_rate_limited_cooldown": "处于限流冷却期，请稍后再试。",
        "tradingagents_executor_error": "执行线程异常，请查看后端日志或重试。",
        "insight_empty": "未返回任何分析条目，请重试。",
    }
    if reason in hints:
        lines.append(f"- **建议**：{hints[reason]}")
        if reason == "tradingagents_run_failed" and "reasoning_content" in err.lower():
            lines.append(
                "- **补充**：接口要求「思考模式」下必须把上一轮的 `reasoning_content` 传回；"
                "当前 TradingAgents 链路未兼容。请改用 **`deepseek-chat`** 并保存设置后重试（后端也会自动将 reasoner 降级为 chat，需重启会话/重跑分析）。"
            )
    elif not reason and not err:
        lines.append(
            "- **建议**：确认当前登录用户在 **设置** 中已开启 TradingAgents 并配置 LLM；"
            "数据走 Longbridge 代理时请确认 `TRADINGAGENTS_LONGBRIDGE_API_BASE` 指向本后端（默认 `http://127.0.0.1:8010`）。"
        )
    return "\n".join(lines) + "\n"


def _tradingagents_task_status_view(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": str(task.get("task_id") or ""),
        "status": str(task.get("status") or "pending"),
        "created_at": task.get("created_at"),
        "started_at": task.get("started_at"),
        "ended_at": task.get("ended_at"),
        "input": task.get("input"),
        "error": task.get("error"),
        "progress_pct": _clamp_progress_pct(task.get("progress_pct", 0)),
        "progress_stage": str(task.get("progress_stage") or "queued"),
        "progress_text": str(task.get("progress_text") or "任务排队中"),
        "progress_updated_at": task.get("progress_updated_at"),
        "heartbeat_at": task.get("heartbeat_at"),
        "progress_events": task.get("progress_events") if isinstance(task.get("progress_events"), list) else [],
        "agent_events": task.get("agent_events") if isinstance(task.get("agent_events"), list) else [],
        "agent_statuses": task.get("agent_statuses") if isinstance(task.get("agent_statuses"), dict) else {},
        "latest_report_section": task.get("latest_report_section") if isinstance(task.get("latest_report_section"), dict) else None,
    }


def _set_tradingagents_task_progress(task_id: str, *, pct: int, stage: str, text: str) -> None:
    now = datetime.now().isoformat()
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(task_id)
        if not isinstance(task, dict):
            return
        task["progress_pct"] = _clamp_progress_pct(pct)
        task["progress_stage"] = str(stage or "running")
        task["progress_text"] = str(text or "")
        task["progress_updated_at"] = now
        task["heartbeat_at"] = now
        events = task.setdefault("progress_events", [])
        if isinstance(events, list):
            events.append(
                {
                    "ts": now,
                    "stage": str(stage or "running"),
                    "pct": _clamp_progress_pct(pct),
                    "text": str(text or ""),
                }
            )
            del events[:-30]


def _record_tradingagents_agent_event(task_id: str, event: dict[str, Any]) -> None:
    now = datetime.now().isoformat()
    ev = dict(event or {})
    ev.setdefault("ts", now)
    kind = str(ev.get("kind") or "event")
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(task_id)
        if not isinstance(task, dict):
            return
        task["heartbeat_at"] = now
        events = task.setdefault("agent_events", [])
        if isinstance(events, list):
            events.append(ev)
            del events[:-80]
        if kind == "agent_status":
            statuses = task.setdefault("agent_statuses", {})
            if isinstance(statuses, dict):
                agent = str(ev.get("agent") or "")
                if agent:
                    statuses[agent] = {
                        "team": ev.get("team"),
                        "status": ev.get("status"),
                        "updated_at": ev.get("ts"),
                    }
        elif kind == "report_section":
            task["latest_report_section"] = {
                "section": ev.get("section"),
                "agent": ev.get("agent"),
                "content": ev.get("content"),
                "updated_at": ev.get("ts"),
            }


def _run_tradingagents_task(task_id: str) -> None:
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(task_id)
        if not isinstance(task, dict):
            return
        task["status"] = "running"
        task["started_at"] = datetime.now().isoformat()
        task["progress_pct"] = 8
        task["progress_stage"] = "starting"
        task["progress_text"] = "任务已启动，正在准备上下文"
        task["progress_updated_at"] = task["started_at"]
        task["heartbeat_at"] = task["started_at"]
        task["progress_events"] = [
            {
                "ts": task["started_at"],
                "stage": "starting",
                "pct": 8,
                "text": "task_started",
            }
        ]
        req = dict(task.get("input") or {})
        owner_id = str(req.get("owner_id") or "").strip().lower()
    try:
        _set_tradingagents_task_progress(task_id, pct=12, stage="routing", text="正在理解问题并选择分析范围")
        symbol = str(req.get("symbol") or "").strip().upper()
        market = str(req.get("market") or "us").strip().lower() or "us"
        user_question_raw = str(req.get("question") or "").strip()
        raw_tids = req.get("selected_template_ids")
        if raw_tids is None:
            template_ids: Optional[list[str]] = None
        else:
            tid_list = [str(x).strip().lower() for x in list(raw_tids) if str(x).strip()]
            template_ids = tid_list if tid_list else None
        zh_instruction = (
            "请全程仅使用简体中文输出，禁止输出英文段落；"
            "术语可保留英文缩写但必须附中文说明。"
        )
        question = f"{zh_instruction}\n\n{user_question_raw}" if user_question_raw else zh_instruction
        if not symbol:
            raise ValueError("symbol_required")

        client = TradingAgentsClient(owner_id=owner_id or None)
        effective_template_ids = template_ids
        _set_tradingagents_task_progress(task_id, pct=24, stage="research", text="正在调用 TradingAgents 拉取行情、新闻和研究材料")
        insights = client.insights(
            [symbol],
            market=market,
            kline="1d",
            limit=1,
            template_ids=effective_template_ids,
            user_question=user_question_raw,
            event_callback=lambda event: _record_tradingagents_agent_event(task_id, event),
        )
        _set_tradingagents_task_progress(task_id, pct=72, stage="report", text="TradingAgents 已返回，正在整理研究结果")
        insight = insights[0] if insights else {"symbol": symbol, "available": False, "reason": "insight_empty"}
        decision_text = str(insight.get("decision_text") or "").strip()
        report_md = str(insight.get("research_report_markdown") or "").strip()
        if not report_md:
            if decision_text:
                report_md = f"# {symbol} TradingAgents 分析\n\n{decision_text}\n"
            else:
                report_md = _tradingagents_empty_report_markdown(symbol, insight if isinstance(insight, dict) else {})
        answer_text = report_md
        if user_question_raw:
            answer_text = f"# 针对你的问题\n\n{user_question_raw[:4000]}\n\n{report_md}"
            _set_tradingagents_task_progress(task_id, pct=84, stage="chat", text="正在调用大模型 Chat 生成聚焦回答")
            chat_answer = _call_tradingagents_chat_completion(
                symbol=symbol,
                market=market,
                user_question=user_question_raw,
                report_markdown=report_md,
                action=insight.get("action"),
                confidence=insight.get("confidence"),
            )
            if chat_answer:
                answer_text = chat_answer
        _set_tradingagents_task_progress(task_id, pct=96, stage="finalizing", text="正在写入最终结果")
        result = {
            "symbol": symbol,
            "market": market,
            "question": question,
            "selected_template_ids": insight.get("selected_template_ids") or effective_template_ids,
            "ran_analysts": insight.get("ran_analysts"),
            "available": bool(insight.get("available")),
            "action": insight.get("action"),
            "confidence": insight.get("confidence"),
            "decision_text": decision_text,
            "reason": insight.get("reason"),
            "error": insight.get("error"),
            "generated_at": insight.get("generated_at") or datetime.now().isoformat(),
            "stage_reports": insight.get("stage_reports") or {},
            "a_share_template": insight.get("a_share_template"),
            "fundamental_snapshot_v2": insight.get("fundamental_snapshot_v2"),
            "data_diagnostics": insight.get("data_diagnostics"),
            "insight": insight,
            "assistant_message_markdown": answer_text,
            "report_markdown": report_md,
        }
        with _TRADINGAGENTS_TASKS_LOCK:
            t = _TRADINGAGENTS_TASKS.get(task_id)
            if isinstance(t, dict):
                t["status"] = "done"
                t["result"] = result
                t["ended_at"] = datetime.now().isoformat()
                t["progress_pct"] = 100
                t["progress_stage"] = "done"
                t["progress_text"] = "分析完成"
                t["progress_updated_at"] = t["ended_at"]
                t["heartbeat_at"] = t["ended_at"]
    except Exception as e:
        with _TRADINGAGENTS_TASKS_LOCK:
            t = _TRADINGAGENTS_TASKS.get(task_id)
            if isinstance(t, dict):
                t["status"] = "failed"
                t["error"] = str(e)
                t["ended_at"] = datetime.now().isoformat()
                t["progress_stage"] = "failed"
                t["progress_text"] = f"任务失败: {str(e)}"
                t["progress_updated_at"] = t["ended_at"]
                t["heartbeat_at"] = t["ended_at"]


def _run_tradingagents_chat_task(task_id: str) -> None:
    """Execute one conversational turn in the existing TradingAgents executor."""
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(task_id)
        if not isinstance(task, dict):
            return
        task["status"] = "running"
        task["started_at"] = datetime.now().isoformat()
        task["progress_pct"] = 8
        task["progress_stage"] = "starting"
        task["progress_text"] = "正在准备对话上下文"
        task["progress_updated_at"] = task["started_at"]
        task["heartbeat_at"] = task["started_at"]
        task["progress_events"] = [
            {"ts": task["started_at"], "stage": "starting", "pct": 8, "text": "chat_started"}
        ]
        req = dict(task.get("input") or {})
        owner_id = str(req.get("owner_id") or "").strip().lower()
    try:
        _set_tradingagents_task_progress(task_id, pct=18, stage="routing", text="正在理解问题并选择 MCP 工具")
        from api.services.tradingagents_chat_service import run_tradingagents_chat

        result = run_tradingagents_chat(
            messages=list(req.get("messages") or []),
            symbol=str(req.get("symbol") or ""),
            market=str(req.get("market") or "us"),
            owner_id=owner_id,
            allow_trade=bool(req.get("allow_trade")),
            confirmation_token=str(req.get("confirmation_token") or "").strip() or None,
            confirmed_tool_call=req.get("confirmed_tool_call") if isinstance(req.get("confirmed_tool_call"), dict) else None,
            event_callback=lambda event: _record_tradingagents_agent_event(task_id, event),
        )
        _set_tradingagents_task_progress(task_id, pct=90, stage="finalizing", text="正在整理工具结果")
        with _TRADINGAGENTS_TASKS_LOCK:
            t = _TRADINGAGENTS_TASKS.get(task_id)
            if isinstance(t, dict):
                t["status"] = "done"
                t["result"] = result
                t["ended_at"] = datetime.now().isoformat()
                t["progress_pct"] = 100
                t["progress_stage"] = "done"
                t["progress_text"] = "对话完成"
                t["progress_updated_at"] = t["ended_at"]
                t["heartbeat_at"] = t["ended_at"]
    except Exception as exc:
        with _TRADINGAGENTS_TASKS_LOCK:
            t = _TRADINGAGENTS_TASKS.get(task_id)
            if isinstance(t, dict):
                t["status"] = "failed"
                t["error"] = str(exc)
                t["ended_at"] = datetime.now().isoformat()
                t["progress_stage"] = "failed"
                t["progress_text"] = f"对话失败: {exc}"
                t["progress_updated_at"] = t["ended_at"]
                t["heartbeat_at"] = t["ended_at"]


@app.post("/tradingagents/chat")
def tradingagents_chat(
    body: TradingAgentsChatBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    """Run a conversational turn with project MCP tools."""
    owner_id = _local_request_owner_id(authorization, x_local_owner, x_api_key, feature="tradingagents")
    messages = [
        {
            "role": str(row.get("role") or "user"),
            "content": str(row.get("content") or "")[:8000],
        }
        for row in list(body.messages or [])[-20:]
        if isinstance(row, dict) and str(row.get("role") or "") in {"user", "assistant"}
    ]
    latest_user = next((row["content"] for row in reversed(messages) if row["role"] == "user"), "")
    sym = _normalize_tradingagents_symbol(str(body.symbol or ""), str(body.market or "us"))
    if not sym:
        from api.services.tradingagents_chat_service import _symbol_from_question

        sym = _symbol_from_question(latest_user, "", str(body.market or "us"))
    task_id = f"ta_chat_tools_{uuid4().hex[:10]}"
    now = datetime.now().isoformat()
    task = {
        "task_id": task_id,
        "status": "pending",
        "created_at": now,
        "started_at": None,
        "ended_at": None,
        "progress_pct": 0,
        "progress_stage": "queued",
        "progress_text": "对话任务排队中",
        "progress_updated_at": now,
        "heartbeat_at": now,
        "progress_events": [],
        "agent_events": [],
        "agent_statuses": {},
        "latest_report_section": None,
        "input": {
            "symbol": sym,
            "market": str(body.market or "us").strip().lower() or "us",
            "messages": messages,
            "allow_trade": bool(body.allow_trade),
            "confirmation_token": body.confirmation_token,
            "confirmed_tool_call": body.confirmed_tool_call,
            "owner_id": owner_id,
        },
        "error": None,
        "result": None,
    }
    with _TRADINGAGENTS_TASKS_LOCK:
        _TRADINGAGENTS_TASKS[task_id] = task
    _trim_tradingagents_tasks()
    is_async = bool(body.async_run) if body.async_run is not None else True
    if not is_async:
        _run_tradingagents_chat_task(task_id)
        with _TRADINGAGENTS_TASKS_LOCK:
            current = dict(_TRADINGAGENTS_TASKS.get(task_id) or {})
        return {"ok": True, "async_run": False, "task": _tradingagents_task_status_view(current), "result": current.get("result")}
    _TRADINGAGENTS_EXECUTOR.submit(_run_tradingagents_chat_task, task_id)
    with _TRADINGAGENTS_TASKS_LOCK:
        current = dict(_TRADINGAGENTS_TASKS.get(task_id) or {})
    return {"ok": True, "async_run": True, "task": _tradingagents_task_status_view(current)}


@app.post("/tradingagents/analyze")
def tradingagents_analyze(
    body: TradingAgentsAnalyzeBody,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_request_owner_id(authorization, x_local_owner, x_api_key, feature="tradingagents")
    sym = _normalize_tradingagents_symbol(str(body.symbol or ""), str(body.market or "us"))
    if not sym:
        raise HTTPException(status_code=400, detail="symbol_required")
    task_id = f"ta_chat_{uuid4().hex[:10]}"
    task = {
        "task_id": task_id,
        "status": "pending",
        "created_at": datetime.now().isoformat(),
        "started_at": None,
        "ended_at": None,
        "progress_pct": 0,
        "progress_stage": "queued",
        "progress_text": "任务排队中",
        "progress_updated_at": datetime.now().isoformat(),
        "heartbeat_at": datetime.now().isoformat(),
        "progress_events": [],
        "agent_events": [],
        "agent_statuses": {},
        "latest_report_section": None,
        "input": {
            "symbol": sym,
            "market": str(body.market or "us").strip().lower() or "us",
            "question": str(body.question or "").strip(),
            "selected_template_ids": body.selected_template_ids,
            "owner_id": owner_id,
        },
        "error": None,
        "result": None,
    }
    with _TRADINGAGENTS_TASKS_LOCK:
        _TRADINGAGENTS_TASKS[task_id] = task
    _trim_tradingagents_tasks()
    is_async = bool(body.async_run) if body.async_run is not None else True
    if not is_async:
        _run_tradingagents_task(task_id)
        with _TRADINGAGENTS_TASKS_LOCK:
            current = dict(_TRADINGAGENTS_TASKS.get(task_id) or {})
        return {
            "ok": True,
            "async_run": False,
            "task": _tradingagents_task_status_view(current),
            "result": current.get("result"),
        }
    _TRADINGAGENTS_EXECUTOR.submit(_run_tradingagents_task, task_id)
    with _TRADINGAGENTS_TASKS_LOCK:
        current = dict(_TRADINGAGENTS_TASKS.get(task_id) or {})
    return {"ok": True, "async_run": True, "task": _tradingagents_task_status_view(current)}


@app.get("/tradingagents/tasks/{task_id}")
def tradingagents_task_status(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_request_owner_id(authorization, x_local_owner, x_api_key, feature="tradingagents")
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(str(task_id))
        if not isinstance(task, dict):
            raise HTTPException(status_code=404, detail="task_not_found")
        current = dict(task)
    task_owner = str((current.get("input") or {}).get("owner_id") or "").strip().lower()
    if task_owner and owner_id and task_owner != owner_id:
        raise HTTPException(status_code=404, detail="task_not_found")
    return {"ok": True, "task": _tradingagents_task_status_view(current)}


@app.get("/tradingagents/result/{task_id}")
def tradingagents_task_result(
    task_id: str,
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> dict[str, Any]:
    owner_id = _local_request_owner_id(authorization, x_local_owner, x_api_key, feature="tradingagents")
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(str(task_id))
        if not isinstance(task, dict):
            raise HTTPException(status_code=404, detail="task_not_found")
        current = dict(task)
    task_owner = str((current.get("input") or {}).get("owner_id") or "").strip().lower()
    if task_owner and owner_id and task_owner != owner_id:
        raise HTTPException(status_code=404, detail="task_not_found")
    status = str(current.get("status") or "pending")
    if status not in {"done", "failed"}:
        return {"ok": True, "ready": False, "task": _tradingagents_task_status_view(current)}
    return {
        "ok": True,
        "ready": True,
        "task": _tradingagents_task_status_view(current),
        "result": current.get("result"),
    }


@app.get("/tradingagents/result/{task_id}/download")
def tradingagents_task_result_download(
    task_id: str,
    format: str = "md",
    authorization: str | None = Header(default=None),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
) -> Response:
    owner_id = _local_request_owner_id(authorization, x_local_owner, x_api_key, feature="tradingagents")
    with _TRADINGAGENTS_TASKS_LOCK:
        task = _TRADINGAGENTS_TASKS.get(str(task_id))
        if not isinstance(task, dict):
            raise HTTPException(status_code=404, detail="task_not_found")
        current = dict(task)
    task_owner = str((current.get("input") or {}).get("owner_id") or "").strip().lower()
    if task_owner and owner_id and task_owner != owner_id:
        raise HTTPException(status_code=404, detail="task_not_found")
    status = str(current.get("status") or "pending")
    if status != "done":
        raise HTTPException(status_code=409, detail="task_not_completed")
    result = current.get("result") if isinstance(current.get("result"), dict) else {}
    payload = result if isinstance(result, dict) else {}
    symbol = str(payload.get("symbol") or "symbol")
    fmt = str(format or "md").strip().lower()
    if fmt == "json":
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        filename = f"tradingagents-{symbol}.json"
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    report_md = str(payload.get("report_markdown") or payload.get("assistant_message_markdown") or "").strip()
    if not report_md:
        report_md = f"# {symbol} TradingAgents 报告\n\n暂无内容。\n"
    filename = f"tradingagents-{symbol}.md"
    return Response(
        content=report_md,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/internal/longport/quote")
def internal_longport_quote(
    symbol: str,
    account_id: str | None = Query(default=None),
    data_source: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    identity_headers = _identity_forward_headers(authorization, x_local_owner, x_api_key)
    owner_id = _effective_market_owner_id(
        _optional_request_owner_id(authorization, x_local_owner, x_api_key)
    )
    global_longbridge_requested = str(data_source or "").strip().lower() == "longbridge_global"
    if global_longbridge_requested and not owner_id:
        raise HTTPException(status_code=401, detail="owner_required_for_global_longbridge")
    route = None
    try:
        from api.services.account_routing import resolve_account_routing

        route = resolve_account_routing(owner_id, root=Path(ROOT))
        force_configured_market_data = bool(
            global_longbridge_requested or (not account_id and route.market_data_account != "execution")
        )
    except Exception:
        force_configured_market_data = global_longbridge_requested
    gateway_params = {"symbol": symbol}
    if account_id:
        gateway_params["account_id"] = account_id
    gw = None if force_configured_market_data else _gateway_get_json("/internal/longport/quote", gateway_params, headers=identity_headers)
    # 网关若明确返回「不可用」，必须回退本机 QuoteContext；此前直接 return 会导致
    # Feishu 等仅走 HTTP 代理的客户端永远拿不到 A 股/港股指数（网关对部分市场常返回 available:false）。
    if isinstance(gw, dict):
        av = gw.get("available")
        if av is True or av == 1 or (
            isinstance(av, str) and av.strip().lower() in {"1", "true", "yes", "on"}
        ):
            out = dict(gw)
            out.setdefault("source", "gateway")
            quote_ts = _extract_quote_timestamp(out)
            if quote_ts is not None:
                out["quote_timestamp"] = quote_ts.isoformat()
                out["quote_age_seconds"] = round(
                    max(0.0, (datetime.now(timezone.utc).astimezone(_ET) - quote_ts).total_seconds()),
                    3,
                )
            return out
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise HTTPException(status_code=400, detail="symbol_required")
    if force_configured_market_data:
        selected_market_data = "longbridge_global" if global_longbridge_requested else (
            route.market_data_account if route is not None else "execution"
        )
        if selected_market_data == "public":
            fallback = _quote_fallback_last(sym)
            if fallback is not None:
                out = dict(fallback)
                out.setdefault("symbol", sym)
                out.setdefault("available", True)
                out.setdefault("source", "public_market_data")
                return out
            return {
                "symbol": sym,
                "available": False,
                "reason": "public_market_data_unavailable",
                "source": "public_market_data",
            }
        if selected_market_data == "longbridge_global":
            try:
                from api.services.global_market_fallback import get_global_longbridge_quote_context

                info = get_global_longbridge_quote_context(owner_id)
                if info is not None:
                    qs = broker_get_quotes(info.quote_ctx, [sym])
                    if qs:
                        q = qs[0]
                        last, price_type = _get_realtime_price(q)
                        prev = float(getattr(q, "prev_close", 0.0) or 0.0)
                        return {
                            "symbol": sym,
                            "available": True,
                            "last": float(last),
                            "change_pct": round(((last - prev) / prev * 100) if prev else 0.0, 2),
                            "price_type": price_type,
                            "prev_close": prev,
                            "source": "longbridge_global",
                        }
            except Exception:
                pass
            return {
                "symbol": sym,
                "available": False,
                "reason": "longbridge_global_unavailable",
                "source": "longbridge_global",
            }
        # A named non-default account is the configured quote source. It may
        # have a different broker from the execution account, but it is still
        # read through the existing quote context abstraction.
        account_id = selected_market_data
    try:
        qctx, _ = ensure_contexts(
            account_id=account_id,
            owner_id=owner_id,
            allow_manual_reconnect=True,
        )
    except Exception as e:
        if _is_longport_connect_error(e):
            option_fallback = _global_longbridge_option_quote_payload(
                sym,
                owner_id=owner_id,
                reason="broker_connect_unavailable",
            )
            if option_fallback is not None:
                return option_fallback
            fallback = _quote_payload_from_fallback(sym, _quote_fallback_last(sym), "broker_connect_unavailable")
            if fallback is not None:
                return fallback
            return {
                "symbol": sym,
                "available": False,
                "reason": "broker_connect_unavailable",
                "detail": str(e),
                "source": "broker_sdk",
            }
        raise
    try:
        qs = broker_get_quotes(qctx, [sym])
    except Exception as e:
        if _is_longport_connect_error(e):
            option_fallback = _global_longbridge_option_quote_payload(
                sym,
                owner_id=owner_id,
                reason="broker_quote_unavailable",
            )
            if option_fallback is not None:
                return option_fallback
            fallback = _quote_payload_from_fallback(sym, _quote_fallback_last(sym), "broker_quote_unavailable")
            if fallback is not None:
                return fallback
            return {
                "symbol": sym,
                "available": False,
                "reason": "broker_quote_unavailable",
                "detail": str(e),
                "source": "broker_sdk",
            }
        option_fallback = _global_longbridge_option_quote_payload(
            sym,
            owner_id=owner_id,
            reason="broker_quote_error",
        )
        if option_fallback is not None:
            option_fallback["broker_quote_error"] = str(e)
            return option_fallback
        raise
    if not qs:
        option_fallback = _global_longbridge_option_quote_payload(
            sym,
            owner_id=owner_id,
            reason="quote_empty",
        )
        if option_fallback is not None:
            return option_fallback
        fallback = _quote_payload_from_fallback(sym, _quote_fallback_last(sym), "quote_empty")
        if fallback is not None:
            return fallback
        return {"symbol": sym, "available": False, "reason": "quote_empty", "source": "broker_sdk"}
    q = qs[0]
    last, price_type = _get_realtime_price(q)
    quote_ts = _extract_quote_timestamp(_quote_object_for_price_type(q, price_type))
    if _is_us_option_symbol(sym) and (not last or float(last) <= 0):
        option_fallback = _global_longbridge_option_quote_payload(
            sym,
            owner_id=owner_id,
            reason="broker_option_quote_missing_price",
        )
        if option_fallback is not None:
            return option_fallback
    prev = float(getattr(q, "prev_close", 0.0) or 0.0)
    if _broker_quote_looks_stale_for_session(sym, last, prev, price_type):
        fallback = _quote_payload_from_fallback(sym, _quote_fallback_last(sym), "broker_stale_extended_session_quote")
        if fallback is not None:
            fallback["broker_last"] = float(last)
            fallback["broker_prev_close"] = float(prev)
            fallback["broker_price_type"] = str(price_type)
            return fallback
    chg = ((last - prev) / prev * 100) if prev else 0.0
    out = {
        "symbol": sym,
        "available": True,
        "last": float(last),
        "change_pct": round(float(chg), 2),
        "price_type": str(price_type),
        "prev_close": float(prev),
        "source": "broker_sdk",
    }
    bid = _first_quote_attr(q, "bid_price", "best_bid", "bid", "bidPrice")
    ask = _first_quote_attr(q, "ask_price", "best_ask", "ask", "askPrice")
    if bid is not None:
        out["bid"] = float(bid)
        out["bid_price"] = float(bid)
    if ask is not None:
        out["ask"] = float(ask)
        out["ask_price"] = float(ask)
    if quote_ts is not None:
        out["quote_timestamp"] = quote_ts.isoformat()
        out["quote_age_seconds"] = round(
            max(0.0, (datetime.now(timezone.utc).astimezone(_ET) - quote_ts).total_seconds()),
            3,
        )
    return out


@app.get("/internal/longport/history-bars")
def internal_longport_history_bars(
    symbol: str,
    account_id: str | None = Query(default=None),
    data_source: str | None = Query(default=None),
    days: int = 120,
    kline: str = "1d",
    priority: Optional[str] = None,
    fresh: bool = False,
    authorization: str | None = Header(default=None),
    x_api_key: str | None = Header(default=None, alias="X-Api-Key"),
    x_local_owner: str | None = Header(default=None, alias="X-MT-Local-Owner"),
) -> dict[str, Any]:
    with using_priority_param(priority):
        sym = str(symbol or "").strip().upper()
        if not sym:
            raise HTTPException(status_code=400, detail="symbol_required")
        raw_days = max(1, min(3650, int(days)))
        ds = raw_days if fresh else max(10, raw_days)
        need_est = _estimate_bars_upper_bound_calendar(ds, str(kline))
        owner_id = _effective_market_owner_id(
            _optional_request_owner_id(authorization, x_local_owner, x_api_key)
        )
        global_longbridge_requested = str(data_source or "").strip().lower() == "longbridge_global"
        if global_longbridge_requested and not owner_id:
            raise HTTPException(status_code=401, detail="owner_required_for_global_longbridge")
        try:
            from api.services.account_routing import resolve_account_routing

            route = resolve_account_routing(owner_id, root=Path(ROOT))
            force_configured_market_data = bool(
                global_longbridge_requested or (not account_id and route.market_data_account != "execution")
            )
        except Exception:
            force_configured_market_data = global_longbridge_requested
        identity_headers = _identity_forward_headers(authorization, x_local_owner, x_api_key)
        if not fresh and not force_configured_market_data:
            gw = _gateway_get_json(
                "/internal/longport/history-bars",
                {
                    "symbol": sym,
                    "days": int(ds),
                    "kline": str(kline),
                    **_history_priority_query(),
                    **({"account_id": account_id} if account_id else {}),
                },
                headers=identity_headers,
            )
            if isinstance(gw, dict) and isinstance(gw.get("items"), list):
                items = gw.get("items") or []
                # 网关/单次接口常见「顶满 ~1000 根」截断：条数卡在千根附近且估算窗口需要更多根时，改用本地分页对齐拉取
                suspicious_truncation = 999 <= len(items) <= 1010 and need_est > 1100
                if items and not suspicious_truncation:
                    out = dict(gw)
                    out.setdefault("source", "gateway")
                    # 网关透传的旧数据未必说明无时区 date 的墙钟含义，交给 Worker 做安全探测。
                    out.setdefault("item_date_timezone", "auto")
                    out.setdefault("item_date_semantics", "upstream_wall_clock_unverified")
                    if sym == "QQQ.US" and str(kline).strip().lower() == "1m":
                        gw_bars = _history_json_items_to_bars(items)
                        merged_bars, push_status = _merge_fosun_push_today_bars_if_available(
                            symbol=sym,
                            kline=kline,
                            days=ds,
                            owner_id=owner_id,
                            base_bars=gw_bars,
                            wait_seconds=0.2,
                        )
                        if len(merged_bars) > len(gw_bars):
                            out["items"] = [
                                {
                                    "date": b.date.isoformat() if hasattr(b.date, "isoformat") else str(b.date),
                                    "open": float(b.open),
                                    "high": float(b.high),
                                    "low": float(b.low),
                                    "close": float(b.close),
                                    "volume": float(b.volume),
                                }
                                for b in merged_bars
                            ]
                            out["count"] = len(merged_bars)
                            out["available"] = True
                            out["source"] = "gateway+fosun_push_minute_cache"
                            out["fosun_push_minute_cache"] = push_status
                    if sym == "QQQ.US" and str(kline).strip().lower() == "1m":
                        try:
                            from api.services.qqq_daily_research_capture import capture_underlying_payload

                            capture_underlying_payload({**out, "symbol": sym, "kline": str(kline)}, root=Path(ROOT))
                        except Exception:
                            logging.getLogger(__name__).warning("Daily research gateway minute capture unavailable", exc_info=True)
                    return out

        try:
            if global_longbridge_requested:
                info = get_global_longbridge_quote_context(owner_id)
                bars = _fetch_bars_from_quote_context(info.quote_ctx, sym, ds, kline) if info else []
            else:
                bars = _fetch_bars_calendar_days(
                    sym,
                    ds,
                    kline,
                    _skip_gateway=True,
                    account_id=account_id,
                    owner_id=owner_id,
                    use_server_kline_cache=False if fresh else None,
                    bypass_mem_cache=bool(fresh),
                )
        except Exception as e:
            if _is_longport_connect_error(e):
                throttled_reset_contexts(lambda: reset_contexts(owner_id=owner_id), _RUNTIME_STATE)
                bars = []
            else:
                raise
        source = "longbridge_global" if global_longbridge_requested else (
            "broker_sdk_fresh" if fresh else "broker_sdk_or_cache"
        )
        push_status: dict[str, Any] | None = None
        if not global_longbridge_requested and sym == "QQQ.US" and str(kline).strip().lower() == "1m":
            bars, push_status = _merge_fosun_push_today_bars_if_available(
                symbol=sym,
                kline=kline,
                days=ds,
                owner_id=owner_id,
                base_bars=bars,
                wait_seconds=0.3 if fresh else 0.1,
            )
            if push_status.get("bar_count"):
                source = f"{source}+fosun_push_minute_cache"
        if not bars:
            source = "empty"
        payload = {
            "symbol": sym,
            "kline": str(kline),
            "days": ds,
            "available": bool(bars),
            "count": len(bars),
            "source": source,
            # _fetch_bars_calendar_days / _history_json_items_to_bars 会把带时区时间统一为 UTC 后
            # 再转成 naive datetime；消费者必须按 UTC 墙钟解释 items[].date。
            "item_date_timezone": "UTC",
            "item_date_semantics": "normalized_utc_wall_clock",
            "items": [
                {
                    "date": b.date.isoformat() if hasattr(b.date, "isoformat") else str(b.date),
                    "open": float(b.open),
                    "high": float(b.high),
                    "low": float(b.low),
                    "close": float(b.close),
                    "volume": float(b.volume),
                }
                for b in bars
            ],
        }
        if push_status is not None:
            payload["fosun_push_minute_cache"] = push_status
        if sym == "QQQ.US" and str(kline).strip().lower() == "1m":
            try:
                from api.services.qqq_daily_research_capture import capture_underlying_payload

                capture_underlying_payload(payload, root=Path(ROOT))
            except Exception:
                logging.getLogger(__name__).warning("Daily research minute capture unavailable", exc_info=True)
        return payload


app.include_router(setup_router)
app.include_router(agent_strategy_lab_router)
app.include_router(audit_router)
app.include_router(auto_trading_router)
app.include_router(workflow_router)
app.include_router(auto_trader_router)
app.include_router(backtests_router)
app.include_router(cloud_collector_status_router)
app.include_router(notifications_router)
app.include_router(fees_risk_router)
app.include_router(market_data_router)
app.include_router(market_news_router)
app.include_router(finance_calendar_router)
app.include_router(options_trade_router)
app.include_router(qqq_0dte_quote_collector_router)
app.include_router(qqq_0dte_strategy_router)
app.include_router(dashboard_market_router)
app.include_router(backtest_router)
