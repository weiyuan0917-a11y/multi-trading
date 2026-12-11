from __future__ import annotations

import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config.live_settings import live_settings
from mcp_server.risk_manager import load_config, save_config
from runtime_process_utils import is_pid_alive, read_pid_file

from api.auto_trader_research import get_research_status
from api.etf_pair_worker import EtfPairWorkerManager
from api.auto_trader import (
    AutoTraderService,
    _is_us_option_symbol,
    _normalize_symbol,
    POSITION_MANAGEMENT_PROFILE_CATALOG,
    auto_trader_managed_positions_path,
    auto_trader_worker_positions_path,
    _load_managed_positions_ledger,
    _load_worker_positions_ledger,
    _worker_ledger_recorded_buy_symbols,
    _position_management_profile,
    _save_managed_positions_ledger,
    archive_legacy_unscoped_signals,
    load_persisted_signals,
    load_latest_scan_audit,
    prune_persisted_signals,
    summarize_legacy_unscoped_signals,
)
from api.brokers import BrokerCredentials, capability_summary, worker_capability_result
from api.schemas_auto_trader import (
    AutoTraderConfirmBody,
    AutoTraderConfigBody,
    AutoTraderFundamentalScoresRefreshBody,
    AutoTraderImportBody,
    AutoTraderImportConfigBody,
    AutoTraderMlMatrixApplyBody,
    AutoTraderMlMatrixRunBody,
    AutoTraderResearchRunBody,
    AutoTraderRollbackBody,
    AutoTraderStrategyMatrixRunBody,
    AutoTraderTemplateApplyBody,
    FactorLabPaperConsumeBody,
    FactorLabFundamentalRefreshBody,
    FactorLabIndexRefreshBody,
    FactorLabPaperHandoffBody,
    FactorLabRunBody,
)
from api.schemas_backtest import BacktestCompareBody, BacktestKline, BacktestKlineCacheFetchBody
from api.schemas_fees_risk import (
    FeeBrokerActiveBody,
    FeeBrokerCreateBody,
    FeeBrokerDisplayNameBody,
    FeeScheduleBody,
)
from api.schemas_options_trade import OptionBacktestBody, OptionOrderBody, SubmitOrderBody, SyntheticOptionPathBody
from api.schemas_qqq_0dte import Qqq0dteBacktestBody, Qqq0dteMatrixBody, Qqq0dteResolveContractBody
from api.schemas_setup import (
    SetupAccountRegisterBody,
    SetupCnMarketDataInstallBody,
    SetupConfigBody,
    SetupRiskConfigBody,
    SetupStartBody,
    SetupStopAllBody,
    SetupStopBody,
)
from api.services import (
    apply_agent_policy_update,
    apply_auto_trader_config_update,
    apply_template_with_sync,
    apply_setup_env_updates,
    build_fee_schedule_response,
    build_risk_config_response,
    build_auto_trader_config_policy,
    build_auto_trader_status_response,
    redact_auto_trader_secrets_for_client,
    build_broker_diagnostics_response,
    build_longport_diagnostics_response,
    build_setup_config_response,
    build_setup_services_status,
    collect_broker_context_snapshot,
    collect_longport_context_snapshot,
    estimate_fees,
    import_config_with_rollback,
    build_option_legs_or_400,
    build_option_submit_response,
    preview_rollback_safe,
    preview_template_safe,
    rollback_config_with_sync,
    start_services,
    stop_all_services,
    stop_services,
)
from api.services.trade_permissions import l3_confirmation_status, resolve_l3_confirmation_token
from api.services.option_short_guard import is_opening_short_options_allowed, validate_option_sell_covered
from api.services.backtest_task_service import (
    cancel_backtest_task,
    get_backtest_events,
    get_backtest_task,
    list_backtest_tasks,
    run_sync_backtest_task,
)
from api.services.analog_forecast_service import run_analog_backtest, warm_analog_forecast_cache
from api.services.cn_market_data_service import get_cn_market_data_service
from api.services.public_market_data_service import get_public_market_data_service
from api.services.worker_instance_registry import (
    get_worker_instance_registry,
    multi_account_live_workers_enabled,
)

_SETUP_SERVICES_STATUS_CACHE_TTL_SECONDS = 2.0
_setup_services_status_cache_lock = threading.Lock()
_setup_services_status_cache_by_owner: dict[str, tuple[float, dict[str, Any]]] = {}
_DASHBOARD_MARKET_CACHE_LOCK = threading.Lock()
_DASHBOARD_MARKET_CACHE: dict[str, list[dict[str, Any]]] = {"cn_hk": [], "us": []}


def _env_bool(key: str, default: str = "0") -> bool:
    return str(os.getenv(key, default)).strip().lower() in {"1", "true", "yes", "on"}


def _m():
    # 延迟导入，避免在模块加载阶段触发循环依赖。
    from api import main as m

    return m


def _normalize_broker_provider(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return "longbridge" if raw in {"longport"} else raw


def _normalize_owner_id(value: Any) -> str:
    raw = str(value or "").strip().lower()
    return "".join(ch for ch in raw if ch.isalnum() or ch in {"_", "-"})[:80]


def _position_currency(position: Any, symbol: Any) -> str:
    """Return a native position currency without inventing an FX conversion."""
    raw = getattr(position, "raw", None)
    candidates = (
        getattr(position, "currency", None),
        raw.get("currency") if isinstance(raw, dict) else None,
        raw.get("settlementCurrency") if isinstance(raw, dict) else None,
    )
    for value in candidates:
        currency = str(value or "").strip().upper()
        if currency:
            return currency
    suffix = str(symbol or "").strip().upper().rsplit(".", 1)[-1]
    return {"US": "USD", "HK": "HKD", "SH": "CNY", "SZ": "CNY", "SG": "SGD"}.get(suffix, "")


def _owner_data_dir(owner_id: str | None, *parts: str) -> str:
    m = _m()
    owner = _normalize_owner_id(owner_id)
    if not owner:
        return os.path.join(m.ROOT, "data", *parts)
    return os.path.join(m.ROOT, "data", "owners", owner, *parts)


def _read_json_path(path: str) -> dict[str, Any]:
    try:
        if not os.path.isfile(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_path(path: str, payload: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def _stamp_config_owner_context(cfg: dict[str, Any], owner_id: str | None) -> dict[str, Any]:
    owner = _normalize_owner_id(owner_id)
    if not owner:
        return cfg
    out = dict(cfg)
    out["owner_id"] = owner
    try:
        rec = _m().ACCOUNT_REGISTRY.get_account_record(
            account_id=(str(out.get("account_id") or "").strip() or None),
            owner_id=owner,
        )
        out["account_id"] = str(getattr(rec, "account_id", "") or "").strip() or out.get("account_id")
        out["broker_provider"] = str(getattr(rec, "broker_provider", "") or "").strip().lower() or out.get("broker_provider")
    except Exception:
        out.setdefault("account_id", None)
        out.setdefault("broker_provider", None)
    return out


def _legacy_config_matches_owner_context(disk: dict[str, Any] | None, owner_id: str | None) -> bool:
    owner = _normalize_owner_id(owner_id)
    if not owner or not isinstance(disk, dict):
        return False
    legacy_owner = _normalize_owner_id(disk.get("owner_id"))
    if legacy_owner:
        return legacy_owner == owner
    account_id = str(disk.get("account_id") or "").strip()
    if not account_id:
        return False
    try:
        rec = _m().ACCOUNT_REGISTRY.get_account_record(account_id=account_id, owner_id=owner)
    except Exception:
        return False
    rec_account = str(getattr(rec, "account_id", "") or "").strip()
    if rec_account != account_id:
        return False
    expected_broker = _normalize_broker_provider(disk.get("broker_provider"))
    if expected_broker:
        rec_broker = _normalize_broker_provider(getattr(rec, "broker_provider", ""))
        if rec_broker and rec_broker != expected_broker:
            return False
    return True


def _stock_auto_trader_safety_status(owner_id: str | None, config: dict[str, Any] | None = None) -> dict[str, Any]:
    m = _m()
    cfg = dict(config or {})
    owner = str(owner_id or "").strip().lower()
    checks: list[dict[str, Any]] = []

    def add_check(check_id: str, ok: bool, severity: str, message: str, **extra: Any) -> None:
        row: dict[str, Any] = {"id": check_id, "ok": bool(ok), "severity": severity, "message": message}
        if extra:
            row.update(extra)
        checks.append(row)

    add_check("explicit_owner", bool(owner), "danger", "启动股票自动交易必须携带 owner。")

    rec = None
    account_error = None
    if owner:
        try:
            rec = m.ACCOUNT_REGISTRY.get_account_record(owner_id=owner)
        except Exception as e:
            account_error = str(e)
    account_id = str(getattr(rec, "account_id", "") or "").strip() if rec is not None else ""
    broker_provider = _normalize_broker_provider(getattr(rec, "broker_provider", "") if rec is not None else "")
    account_connected = bool(
        rec is not None
        and not bool(getattr(rec, "manual_disconnected", False))
        and str(getattr(rec, "status", "") or "").strip().lower() == "ready"
        and getattr(rec, "quote_ctx", None) is not None
        and getattr(rec, "trade_ctx", None) is not None
    )
    add_check(
        "default_account_ready",
        bool(rec is not None and account_connected and account_id and broker_provider),
        "danger",
        "默认账户必须存在且处于连接状态。",
        account_id=account_id or None,
        broker_provider=broker_provider or None,
        error=account_error,
    )

    legacy = summarize_legacy_unscoped_signals()
    legacy_count = int(legacy.get("count") or 0)
    add_check(
        "legacy_unscoped_signals_archived",
        legacy_count == 0,
        "danger",
        "主信号文件里不能存在缺少 owner/account/broker 的旧实盘信号。",
        count=legacy_count,
        symbols=legacy.get("symbols") or [],
        archive_path=legacy.get("archive_path"),
    )

    legacy_autostart_on_boot = _env_bool("AUTO_TRADER_AUTOSTART_ON_API_BOOT", "false")
    explicit_resume_on_boot = _env_bool("AUTO_TRADER_RESUME_ON_BOOT", "false")
    autostart_on_boot = legacy_autostart_on_boot and explicit_resume_on_boot
    add_check(
        "api_boot_resume_mode",
        True,
        "info",
        "API 启动恢复默认关闭；只有旧开关与新的显式恢复开关同时开启，且通过 owner/account 校验后才允许恢复。",
        enabled=autostart_on_boot,
        legacy_switch=legacy_autostart_on_boot,
        explicit_resume_switch=explicit_resume_on_boot,
    )

    auto_execute = bool(cfg.get("auto_execute", True))
    auto_sell_enabled = bool(cfg.get("auto_sell_enabled", True))
    dry_run_mode = bool(cfg.get("dry_run_mode", False))
    position_management = _stock_position_management_config(cfg)
    external_exit_execution = bool(
        position_management.get("enabled")
        and position_management.get("mode") == "exit_only"
        and position_management.get("execution_enabled")
    )
    add_check(
        "managed_position_sell_only",
        True,
        "info",
        "自动卖出仅处理 Worker 托管仓位；已授权时可处理 exit-only 外部托管仓位。",
        auto_sell_enabled=auto_sell_enabled,
        external_position_exit_execution=external_exit_execution,
    )

    danger_failed = [c for c in checks if not c.get("ok") and c.get("severity") == "danger"]
    warn_failed = [c for c in checks if not c.get("ok") and c.get("severity") == "warn"]
    can_start_worker = not danger_failed
    return {
        "ok": can_start_worker and not warn_failed,
        "can_start_worker": can_start_worker,
        "can_manual_scan": can_start_worker,
        "level": "danger" if danger_failed else ("warn" if warn_failed else "ok"),
        "checks": checks,
        "account": {
            "owner_id": owner or None,
            "account_id": account_id or None,
            "broker_provider": broker_provider or None,
            "account_connected": account_connected,
            "quote_ready": bool(getattr(rec, "quote_ctx", None) is not None) if rec is not None else False,
            "trade_ready": bool(getattr(rec, "trade_ctx", None) is not None) if rec is not None else False,
            "status": getattr(rec, "status", None) if rec is not None else None,
            "manual_disconnected": bool(getattr(rec, "manual_disconnected", False)) if rec is not None else False,
            "last_error": getattr(rec, "last_error", None) if rec is not None else account_error,
        },
        "legacy_unscoped_signals": legacy,
        "autostart_on_api_boot": autostart_on_boot,
        "auto_execute": auto_execute,
        "auto_sell_enabled": auto_sell_enabled,
        "dry_run_mode": dry_run_mode,
        "external_position_exit_execution": external_exit_execution,
    }


def _assert_stock_auto_trader_safety(owner_id: str | None, config: dict[str, Any] | None = None) -> dict[str, Any]:
    safety = _stock_auto_trader_safety_status(owner_id=owner_id, config=config)
    if not bool(safety.get("can_start_worker")):
        raise _m().HTTPException(
            status_code=409,
            detail={
                "error": "auto_trader_safety_blocked",
                "message": "股票自动交易安全检查未通过，已拒绝启动/扫描。",
                "safety": safety,
            },
        )
    return safety


def _broker_credentials_from_setup_body(m: Any, parsed: SetupAccountRegisterBody, broker_provider: str):
    raw_credentials = dict(parsed.credentials or {})
    provider = str(broker_provider or "").strip().lower()
    if provider == "itiger":
        provider = "tiger"

    if provider == "tiger":
        tiger_id = str(raw_credentials.get("tiger_id") or parsed.tiger_id or "").strip()
        account = str(
            raw_credentials.get("account")
            or raw_credentials.get("tiger_account")
            or parsed.tiger_account
            or ""
        ).strip()
        license_value = str(raw_credentials.get("license") or parsed.tiger_license or "").strip()
        extras = {
            "env": raw_credentials.get("env") or parsed.tiger_env or "PAPER",
            "private_key": raw_credentials.get("private_key") or parsed.tiger_private_key or "",
            "private_key_path": raw_credentials.get("private_key_path") or parsed.tiger_private_key_path or "",
            "props_path": raw_credentials.get("props_path") or parsed.tiger_props_path or "",
            "secret_key": raw_credentials.get("secret_key") or parsed.tiger_secret_key or "",
            "token_path": raw_credentials.get("token_path") or parsed.tiger_token_path or "",
        }
        extras.update(
            {
                str(k): v
                for k, v in raw_credentials.items()
                if str(k)
                not in {
                    "tiger_id",
                    "account",
                    "tiger_account",
                    "license",
                    "env",
                    "private_key",
                    "private_key_path",
                    "props_path",
                    "secret_key",
                    "token_path",
                }
            }
        )
        if not tiger_id or not account or not license_value:
            raise m.HTTPException(
                status_code=400,
                detail="missing_broker_credentials (need tiger_id/account/license for tiger)",
            )
        if not extras.get("private_key") and not extras.get("private_key_path") and not extras.get("props_path"):
            raise m.HTTPException(
                status_code=400,
                detail="missing_broker_credentials (need private_key, private_key_path, or props_path for tiger)",
            )
        return BrokerCredentials(app_key=tiger_id, app_secret=license_value, access_token=account, extras=extras)

    if provider in {"fosun", "fosunwealth"}:
        api_key = str(raw_credentials.get("api_key") or raw_credentials.get("fosun_api_key") or parsed.fosun_api_key or "").strip()
        base_url = str(raw_credentials.get("base_url") or raw_credentials.get("fosun_base_url") or parsed.fosun_base_url or "").strip()
        sub_account_id = str(
            raw_credentials.get("sub_account_id")
            or raw_credentials.get("fosun_sub_account_id")
            or parsed.fosun_sub_account_id
            or ""
        ).strip()
        server_public_key = str(
            raw_credentials.get("server_public_key")
            or raw_credentials.get("fosun_server_public_key")
            or parsed.fosun_server_public_key
            or ""
        ).strip()
        client_private_key = str(
            raw_credentials.get("client_private_key")
            or raw_credentials.get("fosun_client_private_key")
            or parsed.fosun_client_private_key
            or ""
        ).strip()
        extras = {
            "base_url": base_url,
            "sub_account_id": sub_account_id,
            "client_id": raw_credentials.get("client_id") or raw_credentials.get("fosun_client_id") or parsed.fosun_client_id or "",
            "server_public_key": server_public_key,
            "client_private_key": client_private_key,
            "sdk_type": raw_credentials.get("sdk_type") or raw_credentials.get("fosun_sdk_type") or parsed.fosun_sdk_type or "",
            "apply_account_id": raw_credentials.get("apply_account_id") or raw_credentials.get("fosun_apply_account_id") or parsed.fosun_apply_account_id or "",
            "option_apply_account_id": raw_credentials.get("option_apply_account_id")
            or raw_credentials.get("fosun_option_apply_account_id")
            or parsed.fosun_option_apply_account_id
            or "",
        }
        extras.update(
            {
                str(k): v
                for k, v in raw_credentials.items()
                if str(k)
                not in {
                    "api_key",
                    "fosun_api_key",
                    "base_url",
                    "fosun_base_url",
                    "sub_account_id",
                    "fosun_sub_account_id",
                    "client_id",
                    "fosun_client_id",
                    "server_public_key",
                    "fosun_server_public_key",
                    "client_private_key",
                    "fosun_client_private_key",
                    "sdk_type",
                    "fosun_sdk_type",
                    "apply_account_id",
                    "fosun_apply_account_id",
                    "option_apply_account_id",
                    "fosun_option_apply_account_id",
                }
            }
        )
        if not api_key or not base_url or not sub_account_id:
            raise m.HTTPException(
                status_code=400,
                detail="missing_broker_credentials (need api_key/base_url/sub_account_id for fosun)",
            )
        if not server_public_key or not client_private_key:
            raise m.HTTPException(
                status_code=400,
                detail="missing_broker_credentials (need server_public_key/client_private_key PEM for fosun SDK)",
            )
        return BrokerCredentials(app_key=api_key, app_secret="", access_token=sub_account_id, extras=extras)

    if provider == "usmart":
        trade_host = str(raw_credentials.get("trade_host") or raw_credentials.get("usmart_trade_host") or parsed.usmart_trade_host or "").strip()
        quote_host = str(raw_credentials.get("quote_host") or raw_credentials.get("usmart_quote_host") or parsed.usmart_quote_host or "").strip()
        x_channel = str(raw_credentials.get("x_channel") or raw_credentials.get("usmart_x_channel") or parsed.usmart_x_channel or "").strip()
        phone_number = str(raw_credentials.get("phone_number") or raw_credentials.get("usmart_phone_number") or parsed.usmart_phone_number or "").strip()
        login_password = str(
            raw_credentials.get("login_password")
            or raw_credentials.get("usmart_login_password")
            or parsed.usmart_login_password
            or ""
        ).strip()
        trade_password = str(
            raw_credentials.get("trade_password")
            or raw_credentials.get("usmart_trade_password")
            or parsed.usmart_trade_password
            or ""
        ).strip()
        server_public_key = str(
            raw_credentials.get("server_public_key")
            or raw_credentials.get("usmart_server_public_key")
            or parsed.usmart_server_public_key
            or ""
        ).strip()
        client_private_key = str(
            raw_credentials.get("client_private_key")
            or raw_credentials.get("usmart_client_private_key")
            or parsed.usmart_client_private_key
            or ""
        ).strip()
        extras = {
            "trade_host": trade_host,
            "quote_host": quote_host,
            "x_lang": raw_credentials.get("x_lang") or raw_credentials.get("usmart_x_lang") or parsed.usmart_x_lang or "1",
            "x_channel": x_channel,
            "area_code": raw_credentials.get("area_code") or raw_credentials.get("usmart_area_code") or parsed.usmart_area_code or "86",
            "phone_number": phone_number,
            "login_password": login_password,
            "trade_password": trade_password,
            "server_public_key": server_public_key,
            "client_private_key": client_private_key,
            "timeout_seconds": raw_credentials.get("timeout_seconds")
            or raw_credentials.get("usmart_timeout_seconds")
            or parsed.usmart_timeout_seconds
            or "",
        }
        extras.update(
            {
                str(k): v
                for k, v in raw_credentials.items()
                if str(k)
                not in {
                    "trade_host",
                    "usmart_trade_host",
                    "quote_host",
                    "usmart_quote_host",
                    "x_lang",
                    "usmart_x_lang",
                    "x_channel",
                    "usmart_x_channel",
                    "area_code",
                    "usmart_area_code",
                    "phone_number",
                    "usmart_phone_number",
                    "login_password",
                    "usmart_login_password",
                    "trade_password",
                    "usmart_trade_password",
                    "server_public_key",
                    "usmart_server_public_key",
                    "client_private_key",
                    "usmart_client_private_key",
                    "timeout_seconds",
                    "usmart_timeout_seconds",
                }
            }
        )
        missing = [
            name
            for name, value in {
                "trade_host": trade_host,
                "quote_host": quote_host,
                "x_channel": x_channel,
                "phone_number": phone_number,
                "login_password": login_password,
                "trade_password": trade_password,
                "server_public_key": server_public_key,
                "client_private_key": client_private_key,
            }.items()
            if not value
        ]
        if missing:
            raise m.HTTPException(
                status_code=400,
                detail=f"missing_broker_credentials (need {','.join(missing)} for usmart)",
            )
        return BrokerCredentials(app_key=x_channel, app_secret=login_password, access_token=phone_number, extras=extras)

    if provider in {"futu", "futunn"}:
        host = str(raw_credentials.get("opend_host") or raw_credentials.get("futu_opend_host") or parsed.futu_opend_host or getattr(m.live_settings, "FUTU_OPEND_HOST", "127.0.0.1") or "127.0.0.1").strip()
        port_raw = raw_credentials.get("opend_port") or raw_credentials.get("futu_opend_port") or parsed.futu_opend_port or getattr(m.live_settings, "FUTU_OPEND_PORT", 11111)
        try:
            port = int(port_raw)
        except Exception:
            port = 11111
        encrypt = raw_credentials.get("opend_encrypt")
        if encrypt is None:
            encrypt = raw_credentials.get("futu_opend_encrypt")
        if encrypt is None:
            encrypt = parsed.futu_opend_encrypt
        if encrypt is None:
            encrypt = getattr(m.live_settings, "FUTU_OPEND_ENCRYPT", False)
        if isinstance(encrypt, str):
            encrypt = encrypt.strip().lower() in {"1", "true", "yes", "on"}
        market = str(raw_credentials.get("trade_market") or raw_credentials.get("futu_trade_market") or parsed.futu_trade_market or getattr(m.live_settings, "FUTU_TRADE_MARKET", "US") or "US").strip().upper()
        env = str(raw_credentials.get("trade_env") or raw_credentials.get("futu_trade_env") or parsed.futu_trade_env or getattr(m.live_settings, "FUTU_TRADE_ENV", "SIMULATE") or "SIMULATE").strip().upper()
        firm = str(raw_credentials.get("security_firm") or raw_credentials.get("futu_security_firm") or parsed.futu_security_firm or getattr(m.live_settings, "FUTU_SECURITY_FIRM", "FUTUSECURITIES") or "FUTUSECURITIES").strip().upper()
        acc_id = str(raw_credentials.get("acc_id") or raw_credentials.get("futu_trade_acc_id") or parsed.futu_trade_acc_id or getattr(m.live_settings, "FUTU_TRADE_ACC_ID", "") or "").strip()
        extras = {
            "opend_host": host,
            "opend_port": port,
            "opend_encrypt": bool(encrypt),
            "trade_market": market,
            "trade_env": env,
            "security_firm": firm,
            "acc_id": acc_id,
        }
        extras.update({str(k): v for k, v in raw_credentials.items() if str(k) not in {
            "opend_host", "futu_opend_host", "opend_port", "futu_opend_port", "opend_encrypt", "futu_opend_encrypt",
            "trade_market", "futu_trade_market", "trade_env", "futu_trade_env", "security_firm", "futu_security_firm",
            "acc_id", "futu_trade_acc_id",
        }})
        return BrokerCredentials(app_key="", app_secret="", access_token=acc_id, extras=extras)

    # The account edit form puts explicitly entered Longbridge values on the
    # top-level fields, while _merge_existing_account_credentials restores
    # blank fields into the nested credentials object.  Prefer the explicit
    # top-level value so an updated Token can never be shadowed by the old
    # encrypted value that was restored for the other fields.
    key = str(
        parsed.longport_app_key
        or raw_credentials.get("app_key")
        or raw_credentials.get("longport_app_key")
        or m.live_settings.LONGPORT_APP_KEY
        or ""
    ).strip()
    secret = str(
        parsed.longport_app_secret
        or raw_credentials.get("app_secret")
        or raw_credentials.get("longport_app_secret")
        or m.live_settings.LONGPORT_APP_SECRET
        or ""
    ).strip()
    token = str(
        parsed.longport_access_token
        or raw_credentials.get("access_token")
        or raw_credentials.get("longport_access_token")
        or m.live_settings.LONGPORT_ACCESS_TOKEN
        or ""
    ).strip()
    if not key or not secret or not token:
        raise m.HTTPException(
            status_code=400,
            detail="missing_broker_credentials (need app_key/app_secret/access_token or configured LongPort env)",
        )
    extras = {
        str(k): v
        for k, v in raw_credentials.items()
        if str(k) not in {"app_key", "app_secret", "access_token", "longport_app_key", "longport_app_secret", "longport_access_token"}
    }
    return BrokerCredentials(app_key=key, app_secret=secret, access_token=token, extras=extras)


def _merge_existing_account_credentials(body: dict[str, Any], rec: Any) -> dict[str, Any]:
    """Preserve stored secrets when an edit form leaves credential fields blank."""
    merged = dict(body or {})
    supplied = dict(merged.get("credentials") or {})
    creds = getattr(rec, "credentials", None)
    extras = dict(getattr(creds, "extras", None) or {})
    provider = _normalize_broker_provider(getattr(rec, "broker_provider", merged.get("broker_provider")))
    existing: dict[str, Any]
    if provider == "tiger":
        existing = {
            "tiger_id": getattr(creds, "app_key", ""), "account": getattr(creds, "access_token", ""),
            "license": getattr(creds, "app_secret", ""), "env": extras.get("env"),
            "private_key": extras.get("private_key"), "private_key_path": extras.get("private_key_path"),
            "props_path": extras.get("props_path"), "secret_key": extras.get("secret_key"), "token_path": extras.get("token_path"),
        }
    elif provider == "fosun":
        existing = {
            "api_key": getattr(creds, "app_key", ""), "base_url": extras.get("base_url"),
            "sub_account_id": extras.get("sub_account_id") or getattr(creds, "access_token", ""),
            "client_id": extras.get("client_id"), "server_public_key": extras.get("server_public_key"),
            "client_private_key": extras.get("client_private_key"), "sdk_type": extras.get("sdk_type"),
            "apply_account_id": extras.get("apply_account_id"), "option_apply_account_id": extras.get("option_apply_account_id"),
        }
    elif provider == "usmart":
        existing = {
            "trade_host": extras.get("trade_host"), "quote_host": extras.get("quote_host"), "x_lang": extras.get("x_lang"),
            "x_channel": extras.get("x_channel") or getattr(creds, "app_key", ""), "area_code": extras.get("area_code"),
            "phone_number": extras.get("phone_number") or getattr(creds, "access_token", ""),
            "login_password": extras.get("login_password") or getattr(creds, "app_secret", ""),
            "trade_password": extras.get("trade_password"), "server_public_key": extras.get("server_public_key"),
            "client_private_key": extras.get("client_private_key"), "timeout_seconds": extras.get("timeout_seconds"),
        }
    elif provider == "futu":
        existing = dict(extras)
        existing.setdefault("acc_id", getattr(creds, "access_token", ""))
    elif provider == "longbridge":
        # Longbridge's legacy setup payload keeps credentials at the top level.
        # The edit form intentionally receives redacted/blank secret fields, so
        # restore those values before _broker_credentials_from_setup_body parses it.
        existing = {
            "longport_app_key": getattr(creds, "app_key", ""),
            "longport_app_secret": getattr(creds, "app_secret", ""),
            "longport_access_token": getattr(creds, "access_token", ""),
            **extras,
        }
    else:
        existing = {
            "app_key": getattr(creds, "app_key", ""), "app_secret": getattr(creds, "app_secret", ""),
            "access_token": getattr(creds, "access_token", ""), **extras,
        }
    for key, value in existing.items():
        current = supplied.get(key)
        if (current is None or (isinstance(current, str) and not current.strip())) and value is not None and value != "":
            supplied[key] = value
    merged["credentials"] = supplied
    return merged


def _longbridge_market_data_ready(m: Any, owner_id: str | None = None) -> bool:
    if _env_bool("PUBLIC_MARKET_DATA_ONLY", "0"):
        return False
    owner = str(owner_id or "").strip()
    if owner:
        try:
            rec = m.ACCOUNT_REGISTRY.get_account_record(owner_id=owner)
            active = str(getattr(rec, "broker_provider", "") or "").strip().lower()
            if active == "longport":
                active = "longbridge"
            if active != "longbridge":
                return False
            creds = getattr(rec, "credentials", None)
            if getattr(rec, "manual_disconnected", False):
                return False
            return bool(
                str(getattr(creds, "app_key", "") or "").strip()
                and str(getattr(creds, "app_secret", "") or "").strip()
                and str(getattr(creds, "access_token", "") or "").strip()
            )
        except Exception:
            return False
    try:
        active = str(getattr(m, "ACTIVE_BROKER_ID", "") or m.live_settings.active_broker()).strip().lower()
    except Exception:
        active = "longbridge"
    if active == "longport":
        active = "longbridge"
    if active != "longbridge":
        return False
    try:
        rec = m.ACCOUNT_REGISTRY.get_account_record(getattr(m, "DEFAULT_ACCOUNT_ID", None))
        creds = getattr(rec, "credentials", None)
        if getattr(rec, "manual_disconnected", False):
            return False
        return bool(
            str(getattr(creds, "app_key", "") or "").strip()
            and str(getattr(creds, "app_secret", "") or "").strip()
            and str(getattr(creds, "access_token", "") or "").strip()
        )
    except Exception:
        try:
            return not bool(m.live_settings.missing_longport_fields())
        except Exception:
            key = str(os.getenv("LONGPORT_APP_KEY", "")).strip()
            secret = str(os.getenv("LONGPORT_APP_SECRET", "")).strip()
            token = str(os.getenv("LONGPORT_ACCESS_TOKEN", "")).strip()
            return bool(key and secret and token)


def _owner_quote_context(m: Any, owner_id: str | None) -> Any | None:
    owner = str(owner_id or "").strip()
    if not owner:
        return None
    try:
        from api.services.account_routing import (
            MARKET_DATA_EXECUTION,
            MARKET_DATA_LONGBRIDGE,
            MARKET_DATA_PUBLIC,
            resolve_account_routing,
        )

        route = resolve_account_routing(owner)
        account_id = route.market_data_account
        if account_id == MARKET_DATA_PUBLIC:
            return None
        if account_id == MARKET_DATA_LONGBRIDGE:
            from api.services.global_market_fallback import get_global_longbridge_quote_context

            info = get_global_longbridge_quote_context(owner)
            return info.quote_ctx if info is not None else None
        if account_id == MARKET_DATA_EXECUTION:
            account_id = route.execution_account_id
        qctx, _ = m.ensure_contexts(
            account_id=account_id,
            owner_id=owner,
            allow_manual_reconnect=True,
        )
        return qctx
    except Exception:
        return None


_MARKET_SOURCE_LABELS = {
    "longbridge": "Longbridge",
    "longport": "Longbridge",
    "polygon": "Polygon.io market data",
    "twelvedata": "Twelve Data market data",
    "tencent_hk": "Tencent HK public",
    "tencent_index": "Tencent A-share index",
    "mootdx": "mootdx / Tongdaxin public",
    "eastmoney": "EastMoney public",
    "yahoo": "Yahoo Finance public",
    "akshare": "AkShare public",
    "stooq": "Stooq public",
    "cn_local_cache": "Local CN cache",
    "hk_local_cache": "Local HK last-good cache",
    "us_local_cache": "Local US last-good cache",
}


def _market_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        if isinstance(v, str):
            v = v.replace(",", "").replace("%", "").strip()
            if not v or v in {"-", "--", "nan", "None"}:
                return None
        out = float(v)
        if out == out and abs(out) != float("inf"):
            return out
    except Exception:
        pass
    return None


def _normalize_market_snap_row(row: Any, symbol: str, name: str, default_source: str) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    sym = str(symbol or row.get("symbol") or "").strip().upper()
    if not sym:
        return None
    last = _market_float(row.get("last"))
    if last is None:
        last = _market_float(row.get("price") or row.get("close") or row.get("last_done"))
    if last is None:
        return None
    prev = _market_float(row.get("prev_close") or row.get("previous_close"))
    change_pct = _market_float(row.get("change_pct"))
    if change_pct is None and prev and prev > 0:
        change_pct = round((last - prev) / prev * 100.0, 2)
    if change_pct is None:
        change_pct = 0.0

    source = str(row.get("source") or default_source or "public").strip().lower()
    source_label = str(row.get("source_label") or _MARKET_SOURCE_LABELS.get(source, source or "public")).strip()
    out = dict(row)
    out.update(
        {
            "symbol": sym,
            "name": str(name or row.get("name") or sym),
            "last": last,
            "change_pct": round(float(change_pct), 2),
            "source": source,
            "source_label": source_label,
            "price_type": str(row.get("price_type") or source_label or "public snapshot"),
        }
    )
    if prev is not None:
        out["prev_close"] = prev
    return out


def _public_market_snap_resilient(symbols: list[tuple[str, str]], overall_timeout: float = 7.5) -> list[dict[str, Any]]:
    """Fetch public quotes per symbol so one slow provider cannot empty the whole market panel."""
    if not symbols:
        return []
    svc = get_public_market_data_service()
    ordered_symbols = [(str(sym).strip().upper(), name) for sym, name in symbols if str(sym or "").strip()]

    def _fallback_one(sym: str, name: str) -> dict[str, Any] | None:
        # Last-good cache is local and fast. It keeps dashboard/market usable when public HTTP sources stall.
        if sym.endswith(".US"):
            try:
                item = getattr(svc, "_us_cache_quote")(sym)
            except Exception:
                item = None
            row = _normalize_market_snap_row(item, sym, name, "us_local_cache")
            if row:
                return row
        if sym.endswith(".HK"):
            try:
                item = getattr(svc, "_hk_cache_quote")(sym)
            except Exception:
                item = None
            row = _normalize_market_snap_row(item, sym, name, "hk_local_cache")
            if row:
                return row
        return None

    def _fetch_one(sym: str, name: str) -> dict[str, Any] | None:
        resp = svc.quote([sym], source="auto")
        items = resp.get("items") if isinstance(resp, dict) else None
        if not isinstance(items, list) or not items:
            return None
        return _normalize_market_snap_row(items[0], sym, name, "public")

    rows_by_symbol: dict[str, dict[str, Any]] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, min(6, len(symbols))))
    futures = {pool.submit(_fetch_one, sym, name): (sym, name) for sym, name in ordered_symbols}
    try:
        for future in as_completed(futures, timeout=max(1.0, float(overall_timeout))):
            sym, _name = futures[future]
            try:
                row = future.result(timeout=0.1)
            except Exception:
                row = None
            if row:
                rows_by_symbol[sym] = row
    except FuturesTimeoutError:
        pass
    finally:
        for future in futures:
            if not future.done():
                future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)

    for sym, name in ordered_symbols:
        if sym in rows_by_symbol:
            continue
        row = _fallback_one(sym, name)
        if row:
            rows_by_symbol[sym] = row
    return [rows_by_symbol[sym] for sym, _ in ordered_symbols if sym in rows_by_symbol]


def _market_snap_group_status(rows: list[dict[str, Any]], symbols: list[tuple[str, str]]) -> dict[str, Any]:
    requested = [str(sym).strip().upper() for sym, _ in symbols]
    available = {str(row.get("symbol") or "").strip().upper() for row in rows if isinstance(row, dict)}
    source_counts: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        source = str(row.get("source_label") or row.get("source") or "unknown")
        source_counts[source] = source_counts.get(source, 0) + 1
    return {
        "requested": len(requested),
        "available": len(available),
        "missing_symbols": [sym for sym in requested if sym not in available],
        "sources": source_counts,
        "public_fallback_used": any(str(row.get("source") or "").lower() not in {"longbridge", "longport"} for row in rows if isinstance(row, dict)),
        "broker_required": False,
    }


def _merge_market_rows_by_symbol(
    preferred: list[dict[str, Any]],
    fallback: list[dict[str, Any]],
    symbols: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    preferred_by_symbol = {
        str(row.get("symbol") or "").strip().upper(): dict(row)
        for row in preferred
        if isinstance(row, dict) and str(row.get("symbol") or "").strip()
    }
    fallback_by_symbol = {
        str(row.get("symbol") or "").strip().upper(): dict(row)
        for row in fallback
        if isinstance(row, dict) and str(row.get("symbol") or "").strip()
    }
    out: list[dict[str, Any]] = []
    for sym, _name in symbols:
        key = str(sym or "").strip().upper()
        if key in preferred_by_symbol:
            out.append(preferred_by_symbol[key])
        elif key in fallback_by_symbol:
            cached = dict(fallback_by_symbol[key])
            cached["stale"] = True
            cached["price_type"] = str(cached.get("price_type") or cached.get("source_label") or "cached snapshot")
            out.append(cached)
    return out


def _dashboard_market_cache_update(
    group: str,
    rows: list[dict[str, Any]],
    symbols: list[tuple[str, str]],
) -> list[dict[str, Any]]:
    valid_rows = [dict(row) for row in rows if isinstance(row, dict) and _market_float(row.get("last")) is not None]
    with _DASHBOARD_MARKET_CACHE_LOCK:
        cached = [dict(row) for row in _DASHBOARD_MARKET_CACHE.get(group, []) if isinstance(row, dict)]
        merged = _merge_market_rows_by_symbol(valid_rows, cached, symbols)
        if merged:
            _DASHBOARD_MARKET_CACHE[group] = [dict(row) for row in merged]
        return merged


def _market_snap_with_public_fallback(
    m: Any,
    symbols: list[tuple[str, str]],
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    names_by_symbol = {str(sym).strip().upper(): name for sym, name in symbols}
    rows_by_symbol: dict[str, dict[str, Any]] = {}
    if _longbridge_market_data_ready(m, owner_id=owner_id):
        try:
            for row in m._market_snap(symbols, owner_id=owner_id) or []:
                if not isinstance(row, dict):
                    continue
                sym = str(row.get("symbol") or "").strip().upper()
                norm = _normalize_market_snap_row(row, sym, names_by_symbol.get(sym, ""), "longbridge")
                if norm:
                    rows_by_symbol[sym] = norm
            if len(rows_by_symbol) >= len(symbols):
                return [rows_by_symbol[str(sym).strip().upper()] for sym, _ in symbols if str(sym).strip().upper() in rows_by_symbol]
        except Exception:
            rows_by_symbol = {}

    missing = [(sym, name) for sym, name in symbols if str(sym or "").strip().upper() not in rows_by_symbol]
    if missing:
        for row in _public_market_snap_resilient(missing):
            sym = str(row.get("symbol") or "").strip().upper()
            norm = _normalize_market_snap_row(row, sym, names_by_symbol.get(sym, ""), "public")
            if sym and norm:
                rows_by_symbol[sym] = norm
    return [rows_by_symbol[str(sym).strip().upper()] for sym, _ in symbols if str(sym).strip().upper() in rows_by_symbol]


def _get_zone(name: str):
    key = name or "America/New_York"
    try:
        return ZoneInfo(key)
    except ZoneInfoNotFoundError:
        return timezone.utc


def _is_rth_bar(dt: datetime, *, tz_name: str, open_hour: int, open_minute: int, close_hour: int, close_minute: int) -> bool:
    ny = _get_zone("America/New_York")
    base = dt
    if base.tzinfo is None:
        base = base.replace(tzinfo=_get_zone(tz_name))
    et = base.astimezone(ny)
    t = et.timetz().replace(tzinfo=None)
    start = datetime(et.year, et.month, et.day, max(0, min(23, int(open_hour))), max(0, min(59, int(open_minute)))).time()
    end = datetime(et.year, et.month, et.day, max(0, min(23, int(close_hour))), max(0, min(59, int(close_minute)))).time()
    return start <= t < end


def _filter_rth_bars_for_qqq_0dte(bars: list[Any], cfg: Any) -> tuple[list[Any], int, int]:
    tz_name = str(getattr(cfg, "assume_bars_timezone", "America/New_York") or "America/New_York")
    open_hour = int(getattr(cfg, "rth_open_hour", 9))
    open_minute = int(getattr(cfg, "rth_open_minute", 30))
    close_hour = int(getattr(cfg, "rth_close_hour", 16))
    close_minute = int(getattr(cfg, "rth_close_minute", 0))
    out: list[Any] = []
    non_rth = 0
    for b in bars:
        dt = getattr(b, "date", None)
        if not isinstance(dt, datetime):
            non_rth += 1
            continue
        if _is_rth_bar(
            dt,
            tz_name=tz_name,
            open_hour=open_hour,
            open_minute=open_minute,
            close_hour=close_hour,
            close_minute=close_minute,
        ):
            out.append(b)
        else:
            non_rth += 1
    return out, len(out), non_rth


def _normalize_quantity_by_lot_size(qctx: Any, symbol: str, quantity: int) -> tuple[int, int]:
    """
    将下单数量修正为最小交易单位（lot_size）的整数倍。
    返回 (normalized_quantity, lot_size)。
    """
    qty = max(1, int(quantity))
    sym = str(symbol).strip().upper()
    # 用户要求：美股不做自动手数修正，保持原始数量。
    if sym.endswith(".US"):
        return qty, 1
    m = _m()
    lot_size = 1
    try:
        st = m.broker_get_static_info(qctx, [sym])
        if st:
            lot_size = max(1, int(getattr(st[0], "lot_size", 1) or 1))
    except Exception:
        lot_size = 1
    if lot_size <= 1:
        return qty, 1
    if qty % lot_size == 0:
        return qty, lot_size
    # Floor to a whole lot so normalization never increases pre-checked exposure.
    if qty < lot_size:
        raise m.HTTPException(
            status_code=400,
            detail={
                "error": "quantity_below_lot_size",
                "symbol": sym,
                "requested_quantity": qty,
                "lot_size": lot_size,
            },
        )
    normalized = (qty // lot_size) * lot_size
    return normalized, lot_size


def setup_config(owner_id: str) -> dict[str, Any]:
    m = _m()
    from pathlib import Path

    from config.user_env_store import apply_light_session_env_for_user, resolve_user_env_with_defaults

    root = Path(m.ROOT)
    apply_light_session_env_for_user(owner_id, root)
    env_data = resolve_user_env_with_defaults(owner_id, root)
    out = build_setup_config_response(env_data=env_data, feishu_cfg={}, mask_secret=m._mask_secret)
    try:
        from api.services.account_routing import routing_status

        out["routing"] = routing_status(owner_id, root=root)
    except Exception as e:
        out["routing"] = {"warnings": [f"routing_status_error:{e}"]}
    return out


def setup_save_config(body: dict[str, Any], owner_id: str) -> dict[str, Any]:
    m = _m()
    from pathlib import Path

    from config.user_env_store import apply_full_session_env_for_user, resolve_user_env_with_defaults, save_user_env

    root = Path(m.ROOT)
    parsed = SetupConfigBody.model_validate(body if isinstance(body, dict) else {})
    payload = parsed.model_dump()
    env_data = dict(resolve_user_env_with_defaults(owner_id, root))
    changed = apply_setup_env_updates(payload=payload, env_data=env_data, env_var_map=m.ENV_VAR_MAP)
    llm_api_key_raw = str(payload.get("llm_api_key") or "").strip()
    if llm_api_key_raw:
        provider = str(payload.get("tradingagents_llm_provider") or env_data.get("TRADINGAGENTS_LLM_PROVIDER") or "openai").strip().lower()
        provider_key_map = {
            "openai": "OPENAI_API_KEY",
            "anthropic": "ANTHROPIC_API_KEY",
            "google": "GOOGLE_API_KEY",
            "xai": "XAI_API_KEY",
            "deepseek": "DEEPSEEK_API_KEY",
            "openrouter": "OPENROUTER_API_KEY",
            "qwen": "DASHSCOPE_API_KEY",
            "glm": "ZHIPUAI_API_KEY",
            "azure": "AZURE_OPENAI_API_KEY",
        }
        target_env_key = provider_key_map.get(provider)
        if target_env_key:
            env_data[target_env_key] = llm_api_key_raw
            os.environ[target_env_key] = llm_api_key_raw
            changed.append(target_env_key)
    save_user_env(owner_id, env_data, root)
    apply_full_session_env_for_user(owner_id, root)
    try:
        from api.services.account_routing import routing_status

        routing = routing_status(owner_id, root=root)
    except Exception as e:
        routing = {"warnings": [f"routing_status_error:{e}"]}
    return {
        "ok": True,
        "changed": changed,
        "restart_recommended": bool(changed),
        "routing": routing,
    }


def setup_risk_config(body: dict[str, Any]) -> dict[str, Any]:
    parsed = SetupRiskConfigBody.model_validate(body if isinstance(body, dict) else {})
    cfg = load_config()
    updates = parsed.model_dump(exclude_none=True)
    for k, v in updates.items():
        setattr(cfg, k, v)
    save_config(cfg)
    return {"ok": True, "risk_config": cfg.to_dict()}


def setup_services_status(owner_id: str | None = None) -> dict[str, Any]:
    now_mono = time.monotonic()
    cache_key = str(owner_id or "").strip().lower()
    with _setup_services_status_cache_lock:
        cached = _setup_services_status_cache_by_owner.get(cache_key)
        if cached and now_mono < cached[0]:
            return cached[1]

    m = _m()
    auto_runtime_raw = m._auto_trader_runtime_status()
    auto_context = _auto_trader_status_context(owner_id)
    auto_runtime = (
        auto_runtime_raw
        if (not auto_context or _runtime_matches_account_context(auto_runtime_raw, auto_context))
        else _context_mismatch_runtime(auto_runtime_raw, auto_context)
    )
    try:
        out = build_setup_services_status(
            managed_processes=m._managed_processes,
            feishu_pid_file=m.FEISHU_PID_FILE,
            auto_trader_supervisor_pid_file=m.AUTO_TRADER_SUPERVISOR_PID_FILE,
            auto_runtime=auto_runtime,
            qqq_0dte_live_worker_pid_file=m.QQQ_0DTE_LIVE_WORKER_PID_FILE,
            qqq_0dte_live_runtime=m._qqq_0dte_live_runtime_status(owner_id=owner_id),
            qqq_0dte_live_pid_validator=lambda pid: m._is_qqq_live_worker_pid_for_instance(pid, "0dte"),
            qqq_1dte_live_worker_pid_file=m.QQQ_1DTE_LIVE_WORKER_PID_FILE,
            qqq_1dte_live_runtime=m._qqq_1dte_live_runtime_status(owner_id=owner_id),
            qqq_1dte_live_pid_validator=lambda pid: m._is_qqq_live_worker_pid_for_instance(pid, "1dte"),
            stock_options_swing_worker_pid_file=m.STOCK_OPTIONS_SWING_WORKER_PID_FILE,
            stock_options_swing_runtime=m._stock_options_swing_runtime_status(owner_id=owner_id),
            stock_options_swing_pid_validator=m._is_stock_options_swing_worker_script_pid,
        )
        with _setup_services_status_cache_lock:
            _setup_services_status_cache_by_owner[cache_key] = (
                time.monotonic() + _SETUP_SERVICES_STATUS_CACHE_TTL_SECONDS,
                out,
            )
        return out
    except Exception:
        with _setup_services_status_cache_lock:
            cached = _setup_services_status_cache_by_owner.get(cache_key)
            if cached:
                return cached[1]
        raise


def setup_worker_instances(owner_id: str | None = None, *, active_only: bool = False) -> dict[str, Any]:
    """Return the requesting owner's isolated worker instances and their status."""
    owner = _normalize_owner_id(owner_id)
    if not owner:
        raise _m().HTTPException(status_code=401, detail="unauthorized")
    instances = get_worker_instance_registry().list_instances(
        owner_id=owner,
        active_only=bool(active_only),
    )
    return {
        "ok": True,
        "owner_id": owner,
        "multi_account_live_workers_enabled": multi_account_live_workers_enabled(),
        "instances": instances,
        "active_count": sum(
            1 for row in instances if str(row.get("state") or "").lower() in {"starting", "running", "stopping"}
        ),
    }


def setup_public_ip() -> dict[str, Any]:
    providers = [
        "https://api.ipify.org",
        "https://ifconfig.me/ip",
    ]
    errors: list[str] = []
    for url in providers:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "MultiTrading/1.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                text = resp.read(128).decode("utf-8", errors="ignore").strip()
            if text:
                return {"ok": True, "ip": text, "source": url}
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            errors.append(f"{url}: {e}")
    return {"ok": False, "ip": "", "source": "", "error": "; ".join(errors[-2:])}


def _apply_owner_env(owner_id: str | None) -> None:
    owner = str(owner_id or "").strip()
    if not owner:
        return
    try:
        from config.user_env_store import apply_light_session_env_for_user

        apply_light_session_env_for_user(owner, Path(_m().ROOT))
    except Exception:
        pass


def cn_market_data_provider_status(owner_id: str | None = None) -> dict[str, Any]:
    _apply_owner_env(owner_id)
    return get_cn_market_data_service().provider_status()


def public_market_data_provider_status(owner_id: str | None = None) -> dict[str, Any]:
    _apply_owner_env(owner_id)
    return get_public_market_data_service().provider_status()


def market_data_provider_status(owner_id: str | None = None) -> dict[str, Any]:
    _apply_owner_env(owner_id)
    cn = get_cn_market_data_service().provider_status()
    public = get_public_market_data_service().provider_status()
    out = dict(cn)
    out["public_market"] = public
    return out


def cn_market_data_quote(*, symbols: str | list[str], source: str = "auto") -> dict[str, Any]:
    return get_cn_market_data_service().quote(symbols=symbols, source=source)


def public_market_data_quote(*, symbols: str | list[str], source: str = "auto") -> dict[str, Any]:
    return get_public_market_data_service().quote(symbols=symbols, source=source)


def cn_market_data_klines(
    *,
    symbol: str,
    period: str = "1d",
    adjust: str = "qfq",
    days: int = 180,
    limit: int = 0,
    source: str = "auto",
) -> dict[str, Any]:
    return get_cn_market_data_service().klines(
        symbol=symbol,
        period=period,
        adjust=adjust,
        days=days,
        limit=limit,
        source=source,
    )


def cn_market_data_valuation(*, symbol: str, source: str = "auto") -> dict[str, Any]:
    return get_cn_market_data_service().valuation(symbol=symbol, source=source)


def public_market_data_klines(
    *,
    symbol: str,
    period: str = "1d",
    days: int = 180,
    limit: int = 0,
    source: str = "auto",
) -> dict[str, Any]:
    return get_public_market_data_service().klines(
        symbol=symbol,
        period=period,
        days=days,
        limit=limit,
        source=source,
    )


def cn_market_data_universe(*, market: str = "cn") -> dict[str, Any]:
    return get_cn_market_data_service().universe(market=market)


def setup_install_cn_market_data_provider(body: dict[str, Any]) -> dict[str, Any]:
    m = _m()
    parsed = SetupCnMarketDataInstallBody.model_validate(body if isinstance(body, dict) else {})
    provider_map = {
        "mootdx": ["tdxpy", "prettytable", "mootdx"],
        "akshare": ["akshare"],
        "baostock": ["baostock"],
        "tushare": ["tushare"],
        "all": ["tdxpy", "prettytable", "mootdx", "akshare", "baostock", "tushare"],
    }
    package_flags = {
        "mootdx": ["--no-deps"],
    }
    allowed = {"mootdx", "tdxpy", "prettytable", "akshare", "baostock", "tushare"}
    requested: list[str] = []
    provider = str(parsed.provider or "").strip().lower()
    if provider:
        requested.extend(provider_map.get(provider, []))
    if parsed.packages:
        requested.extend(str(x or "").strip().lower() for x in parsed.packages)
    packages: list[str] = []
    for pkg in requested:
        if pkg in allowed and pkg not in packages:
            packages.append(pkg)
    if not packages:
        raise m.HTTPException(status_code=400, detail="no_allowed_packages_requested")

    is_customer_build = str(os.getenv("MT_BUILD_TARGET", "")).strip().lower() == "customer"
    is_frozen_backend = bool(getattr(getattr(m, "sys", None), "frozen", False))
    if is_customer_build or is_frozen_backend:
        return {
            "ok": False,
            "packages": packages,
            "installed": [],
            "error": "runtime_package_install_disabled_customer_build",
            "hint": "Customer edition is packaged as Backend.exe and does not include a writable Python/pip environment. Bundle these providers at build time, or use built-in public/cache sources.",
            "provider_status": get_cn_market_data_service().provider_status(),
        }

    installed: list[dict[str, Any]] = []
    try:
        for pkg in packages:
            cmd = [m.sys.executable, "-m", "pip", "install", *(package_flags.get(pkg) or []), pkg]
            proc = m.subprocess.run(
                cmd,
                cwd=m.ROOT,
                capture_output=True,
                text=True,
                timeout=600,
            )
            installed.append(
                {
                    "package": pkg,
                    "cmd": " ".join(cmd),
                    "returncode": int(proc.returncode),
                    "stdout_tail": str(proc.stdout or "")[-3000:],
                    "stderr_tail": str(proc.stderr or "")[-3000:],
                }
            )
            if int(proc.returncode) != 0:
                break
    except Exception as exc:
        return {
            "ok": False,
            "packages": packages,
            "installed": installed,
            "error": str(exc),
            "hint": "请确认后端 Python 环境可访问 pip 和网络，或在终端手动安装。",
        }
    ok = bool(installed) and all(int(x.get("returncode") or 0) == 0 for x in installed)
    return {
        "ok": ok,
        "packages": packages,
        "installed": installed,
        "returncode": 0 if ok else int((installed[-1] if installed else {}).get("returncode") or 1),
        "stdout_tail": "\n".join(str(x.get("stdout_tail") or "") for x in installed)[-6000:],
        "stderr_tail": "\n".join(str(x.get("stderr_tail") or "") for x in installed)[-6000:],
        "restart_recommended": ok,
        "provider_status": get_cn_market_data_service().provider_status(),
    }


def setup_longport_diagnostics(probe: bool = False, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    owner = str(owner_id or "").strip()
    probe_ok = None
    probe_error = None
    accounts: list[dict[str, Any]] = []
    default_account_id: str | None = None
    broker_provider = str(getattr(m, "ACTIVE_BROKER_ID", "longbridge") or "longbridge")

    if owner:
        try:
            accounts = m.ACCOUNT_REGISTRY.list_accounts(owner_id=owner) if hasattr(m, "ACCOUNT_REGISTRY") else []
        except Exception:
            accounts = []
        if accounts:
            try:
                default_account_id = m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner)
            except Exception:
                default_account_id = str(accounts[0].get("account_id") or "").strip() or None
            default_row = next(
                (
                    row
                    for row in accounts
                    if isinstance(row, dict)
                    and str(row.get("account_id") or "").strip() == str(default_account_id or "").strip()
                ),
                accounts[0],
            )
            broker_provider = str(default_row.get("broker_provider") or broker_provider)
        if probe:
            if not default_account_id:
                probe_ok = False
                probe_error = "account_not_registered"
            else:
                try:
                    m.ACCOUNT_REGISTRY.ensure_contexts(default_account_id, owner_id=owner)
                    probe_ok = True
                except Exception as e:
                    probe_ok = False
                    probe_error = str(e)
            try:
                accounts = m.ACCOUNT_REGISTRY.list_accounts(owner_id=owner) if hasattr(m, "ACCOUNT_REGISTRY") else []
            except Exception:
                accounts = []
    else:
        if probe:
            try:
                m.ensure_contexts()
                probe_ok = True
            except Exception as e:
                probe_ok = False
                probe_error = str(e)
        runtime_ctx = m._collect_longport_runtime_state()
        accounts = runtime_ctx.get("accounts") if isinstance(runtime_ctx.get("accounts"), list) else []
        default_account_id = runtime_ctx.get("default_account_id")
        broker_provider = str(runtime_ctx.get("broker_provider") or broker_provider)

    active_connections = sum(
        int(bool(row.get("quote_ready"))) + int(bool(row.get("trade_ready")))
        for row in accounts
        if isinstance(row, dict)
    )
    usage_pct = round(active_connections / max(1, int(m.LONGPORT_CONNECTION_LIMIT)) * 100, 2)
    quote_ready = any(bool(row.get("quote_ready")) for row in accounts if isinstance(row, dict))
    trade_ready = any(bool(row.get("trade_ready")) for row in accounts if isinstance(row, dict))
    default_row = next(
        (
            row
            for row in accounts
            if isinstance(row, dict) and str(row.get("account_id") or "").strip() == str(default_account_id or "").strip()
        ),
        accounts[0] if accounts else {},
    )
    last_error = default_row.get("last_error") if isinstance(default_row, dict) else None
    last_init_at = default_row.get("last_init_at") if isinstance(default_row, dict) else None

    show_aux_processes = bool(accounts) or not owner
    mcp_pid = read_pid_file(m.MCP_PID_FILE) if show_aux_processes else None
    feishu_pid = read_pid_file(m.FEISHU_PID_FILE) if show_aux_processes else None
    auto_trader_pid = read_pid_file(m.AUTO_TRADER_PID_FILE) if show_aux_processes else None
    auto_trader_supervisor_pid = read_pid_file(m.AUTO_TRADER_SUPERVISOR_PID_FILE) if show_aux_processes else None
    out = build_broker_diagnostics_response(
        connection_limit=m.LONGPORT_CONNECTION_LIMIT,
        active_connections=active_connections,
        usage_pct=usage_pct,
        quote_ready=quote_ready,
        trade_ready=trade_ready,
        last_error=last_error,
        last_init_at=last_init_at,
        probe_requested=probe,
        probe_ok=probe_ok,
        probe_error=probe_error,
        mcp_pid=mcp_pid,
        feishu_pid=feishu_pid,
        auto_trader_pid=auto_trader_pid,
        auto_trader_supervisor_pid=auto_trader_supervisor_pid,
        mcp_running=is_pid_alive(mcp_pid),
        feishu_running=is_pid_alive(feishu_pid),
        auto_trader_running=is_pid_alive(auto_trader_pid),
        auto_trader_supervisor_running=is_pid_alive(auto_trader_supervisor_pid),
        mcp_pid_file=m.MCP_PID_FILE,
        feishu_pid_file=m.FEISHU_PID_FILE,
        auto_trader_pid_file=m.AUTO_TRADER_PID_FILE,
        auto_trader_supervisor_pid_file=m.AUTO_TRADER_SUPERVISOR_PID_FILE,
        auto_trader_supervisor_status_file=m.AUTO_TRADER_SUPERVISOR_STATUS_FILE,
        auto_trader_worker_runtime_file=m.AUTO_TRADER_WORKER_RUNTIME_FILE,
        gateway_enabled=m._gateway_enabled(),
        broker_provider=broker_provider,
    )
    if owner and not accounts:
        out["alert_level"] = "notice"
        out["recommendations"] = ["当前 owner 尚未注册券商账户，请先在“账户与券商”中配置 Broker API。"]
        out["note"] = "诊断已按当前 owner 隔离；未注册券商账户时不会复用其他 owner 的 API 连接。"
    out["owner_id"] = owner or None
    out["owner_scoped"] = bool(owner)
    out["account_registered"] = bool(accounts)
    out["default_account_id"] = default_account_id
    out["accounts"] = accounts
    return out


def setup_accounts(owner_id: str) -> dict[str, Any]:
    m = _m()
    items = m.ACCOUNT_REGISTRY.list_accounts(owner_id=owner_id) if hasattr(m, "ACCOUNT_REGISTRY") else []
    default_account_id = None
    if items:
        try:
            default_account_id = (
                m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id) if hasattr(m, "ACCOUNT_REGISTRY") else None
            )
        except Exception:
            default_account_id = None
    for item in items:
        if isinstance(item, dict):
            item["capabilities"] = capability_summary(item.get("broker_provider"))
    return {"ok": True, "default_account_id": default_account_id, "accounts": items}


def setup_account_detail(account_id: str, owner_id: str) -> dict[str, Any]:
    m = _m()
    aid = str(account_id or "").strip()
    if not aid:
        raise m.HTTPException(status_code=400, detail="account_id_required")
    try:
        rec = m.ACCOUNT_REGISTRY.get_account_record(account_id=aid, owner_id=owner_id)
    except Exception as e:
        raise m.HTTPException(status_code=404, detail=str(e))

    creds = getattr(rec, "credentials", None)
    extras = dict(getattr(creds, "extras", None) or {})
    provider = _normalize_broker_provider(getattr(rec, "broker_provider", ""))
    credential_payload: dict[str, Any] = {}
    if provider in {"longbridge", "longport"}:
        credential_payload = {
            "longport_app_key_configured": bool(getattr(creds, "app_key", "")),
            "longport_app_secret_configured": bool(getattr(creds, "app_secret", "")),
            "longport_access_token_configured": bool(getattr(creds, "access_token", "")),
        }
    elif provider in {"tiger", "itiger"}:
        credential_payload = {
            "tiger_env": str(extras.get("env") or ""),
            "tiger_id_configured": bool(getattr(creds, "app_key", "")),
            "tiger_account_configured": bool(getattr(creds, "access_token", "")),
            "tiger_license_configured": bool(getattr(creds, "app_secret", "")),
            "tiger_private_key_configured": bool(extras.get("private_key") or extras.get("private_key_path") or extras.get("props_path")),
        }
    elif provider in {"fosun", "fosunwealth"}:
        credential_payload = {
            "fosun_base_url": str(extras.get("base_url") or ""),
            "fosun_sdk_type": str(extras.get("sdk_type") or ""),
            "fosun_api_key_configured": bool(getattr(creds, "app_key", "")),
            "fosun_sub_account_id_configured": bool(extras.get("sub_account_id") or getattr(creds, "access_token", "")),
            "fosun_server_public_key_configured": bool(extras.get("server_public_key")),
            "fosun_client_private_key_configured": bool(extras.get("client_private_key")),
        }
    elif provider == "usmart":
        credential_payload = {
            "usmart_trade_host": str(extras.get("trade_host") or ""),
            "usmart_quote_host": str(extras.get("quote_host") or ""),
            "usmart_x_lang": str(extras.get("x_lang") or ""),
            "usmart_area_code": str(extras.get("area_code") or ""),
            "usmart_timeout_seconds": str(extras.get("timeout_seconds") or ""),
            "usmart_x_channel_configured": bool(getattr(creds, "app_key", "") or extras.get("x_channel")),
            "usmart_phone_number_configured": bool(getattr(creds, "access_token", "") or extras.get("phone_number")),
            "usmart_login_password_configured": bool(getattr(creds, "app_secret", "") or extras.get("login_password")),
            "usmart_trade_password_configured": bool(extras.get("trade_password")),
            "usmart_server_public_key_configured": bool(extras.get("server_public_key")),
            "usmart_client_private_key_configured": bool(extras.get("client_private_key")),
        }
    elif provider in {"futu", "futunn"}:
        credential_payload = {
            "futu_opend_host": str(extras.get("opend_host") or "127.0.0.1"),
            "futu_opend_port": str(extras.get("opend_port") or 11111),
            "futu_opend_encrypt": bool(extras.get("opend_encrypt", False)),
            "futu_trade_market": str(extras.get("trade_market") or "US"),
            "futu_trade_env": str(extras.get("trade_env") or "SIMULATE"),
            "futu_security_firm": str(extras.get("security_firm") or "FUTUSECURITIES"),
            "futu_trade_acc_id_configured": bool(extras.get("acc_id") or getattr(creds, "access_token", "")),
        }

    return {
        "ok": True,
        "account": {
            "owner_id": str(getattr(rec, "owner_id", "") or owner_id),
            "account_id": str(getattr(rec, "account_id", "") or aid),
            "broker_provider": provider,
            "is_default": bool(getattr(rec, "is_default", False)),
            "status": str(getattr(rec, "status", "") or ""),
            "last_error": getattr(rec, "last_error", None),
            "last_init_at": getattr(rec, "last_init_at", None),
            "manual_disconnected": bool(getattr(rec, "manual_disconnected", False)),
            "credentials": credential_payload,
            "capabilities": capability_summary(provider),
        },
    }


def _sync_fee_runtime_after_account_change(owner_id: str | None = None) -> None:
    try:
        from api.services import fee_broker_profiles as fbp

        fbp.sync_runtime_fee_from_accounts(owner_id=owner_id, persist_effective_mirror=False)
    except Exception:
        pass


def _clear_setup_services_status_cache(owner_id: str | None = None) -> None:
    owner = str(owner_id or "").strip().lower()
    with _setup_services_status_cache_lock:
        if owner:
            _setup_services_status_cache_by_owner.pop(owner, None)
        else:
            _setup_services_status_cache_by_owner.clear()


def _broker_connect_error_detail(
    err: Exception | str,
    *,
    account_id: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    detail = str(err or "").strip()
    lower = detail.lower()
    message = "券商连接失败，请检查 Broker API 配置、网络连接和券商账户状态。"
    hint = "请在“账户与券商”里重新保存凭证后再点击连接。"
    reason = "broker_connect_failed"
    error = "broker_connect_error"

    if "account_not_found" in lower or "default_account_not_set" in lower:
        error = "broker_account_error"
        reason = "broker_account_not_found"
        message = "当前登录用户下没有找到这个券商账户。"
        hint = "请先在“账户与券商”里注册该账户，或确认当前登录用户名与原来配置账户时一致。"
    elif "token empty" in lower or "401001" in lower or "access_token" in lower and "required" in lower:
        reason = "longbridge_access_token_missing"
        message = "券商连接失败：Longbridge Access Token 为空。"
        hint = "请重新填写 Longbridge App Key、App Secret、Access Token，勾选覆盖后保存，再点击连接。"
    elif "app_key" in lower and "required" in lower:
        reason = "longbridge_app_key_missing"
        message = "券商连接失败：Longbridge App Key 为空。"
        hint = "请重新填写 Longbridge App Key、App Secret、Access Token，勾选覆盖后保存。"
    elif "app_secret" in lower and "required" in lower:
        reason = "longbridge_app_secret_missing"
        message = "券商连接失败：Longbridge App Secret 为空。"
        hint = "请重新填写 Longbridge App Key、App Secret、Access Token，勾选覆盖后保存。"
    elif "credentials_required" in lower or "missing_broker_credentials" in lower:
        reason = "broker_credentials_missing"
        message = "券商连接失败：券商 API 凭证不完整。"
        hint = "请重新填写该券商要求的所有 API 字段，保存后再连接。"
    elif "longbridge_access_token_expired" in lower:
        reason = "longbridge_access_token_expired"
        message = "券商连接失败：Longbridge Access Token 已过期。"
        hint = "请到 Longbridge 开发者后台重新生成 Access Token，然后覆盖保存。"
    elif "breaker_open" in lower:
        reason = "broker_connect_breaker_open"
        message = "券商连接刚刚失败过，系统正在短暂保护中。"
        hint = "请确认凭证无误后稍等几十秒再连接，或覆盖保存凭证后重试。"
    elif "connect_in_progress" in lower:
        reason = "broker_connect_in_progress"
        message = "券商连接正在建立中，系统已避免重复连接。"
        hint = "请稍等几秒后刷新；如果 VPN 或网络刚切换，请等网络稳定后再连接券商。"

    payload: dict[str, Any] = {
        "error": error,
        "reason": reason,
        "message": message,
        "hint": hint,
        "detail": detail,
    }
    if account_id:
        payload["account_id"] = str(account_id)
    if owner_id:
        payload["owner_id"] = str(owner_id)
    return payload


def _sync_trading_worker_configs_to_account(owner_id: str | None, account_id: str | None) -> list[dict[str, Any]]:
    owner = _normalize_owner_id(owner_id)
    aid = str(account_id or "").strip()
    if not owner or not aid:
        return []

    m = _m()
    try:
        rec = m.ACCOUNT_REGISTRY.get_account_record(account_id=aid, owner_id=owner)
    except Exception as e:
        return [{"module": "all", "status": f"error:{e}"}]

    ctx = {
        "owner_id": owner,
        "account_id": str(getattr(rec, "account_id", "") or aid).strip() or aid,
        "broker_provider": _normalize_broker_provider(getattr(rec, "broker_provider", "")),
    }
    results: list[dict[str, Any]] = []

    for module, write_one in (
        ("qqq_0dte", lambda: _write_json_path(_qqq_live_worker_config_path("0dte", owner), {**qqq_0dte_live_worker_config_get(owner_id=owner), **ctx})),
        ("qqq_1dte", lambda: _write_json_path(_qqq_live_worker_config_path("1dte", owner), {**qqq_1dte_live_worker_config_get(owner_id=owner), **ctx})),
        ("stock_options_swing", lambda: _write_json_path(_stock_options_swing_config_path(owner), {**stock_options_swing_config_get(owner_id=owner), **ctx})),
    ):
        try:
            write_one()
            results.append({"module": module, "status": "synced", **ctx})
        except Exception as e:
            results.append({"module": module, "status": f"error:{e}", **ctx})
    return results


def setup_account_register(body: dict[str, Any], owner_id: str) -> dict[str, Any]:
    m = _m()
    raw_body = dict(body) if isinstance(body, dict) else {}
    parsed = SetupAccountRegisterBody.model_validate(raw_body)
    account_id = str(parsed.account_id or "").strip()
    if not account_id:
        raise m.HTTPException(status_code=400, detail="account_id_required")
    broker_provider = str(parsed.broker_provider or "longbridge").strip().lower() or "longbridge"
    existing_was_connected = False
    if bool(parsed.overwrite):
        try:
            existing = m.ACCOUNT_REGISTRY.get_account_record(account_id=account_id, owner_id=owner_id)
        except Exception:
            existing = None
        if existing is not None:
            existing_was_connected = bool(
                not getattr(existing, "manual_disconnected", False)
                and str(getattr(existing, "status", "") or "").strip().lower() == "ready"
                and getattr(existing, "quote_ctx", None) is not None
                and getattr(existing, "trade_ctx", None) is not None
            )
            raw_body = _merge_existing_account_credentials(raw_body, existing)
            parsed = SetupAccountRegisterBody.model_validate(raw_body)
    credentials = _broker_credentials_from_setup_body(m, parsed, broker_provider)
    try:
        rec = m.ACCOUNT_REGISTRY.register_account(
            owner_id=owner_id,
            account_id=account_id,
            broker_provider=broker_provider,
            credentials=credentials,
            is_default=bool(parsed.is_default),
            overwrite=bool(parsed.overwrite),
        )
    except ValueError as e:
        raise m.HTTPException(status_code=400, detail=str(e))
    if owner_id == "__system__" and hasattr(m, "_sync_runtime_state_from_default_account"):
        m._sync_runtime_state_from_default_account()
    auto_stop_results = (
        _stop_auto_workers_after_account_connect(m, account_switched=True, owner_id=owner_id)
        if existing_was_connected and rec.status != "ready"
        else []
    )
    _sync_fee_runtime_after_account_change(owner_id)
    return {
        "ok": True,
        "account": {
            "account_id": rec.account_id,
            "broker_provider": rec.broker_provider,
            "is_default": rec.is_default,
            "status": rec.status,
        },
        "default_account_id": m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id),
        "auto_stopped_processes": auto_stop_results,
    }


def setup_account_connect(account_id: str, owner_id: str) -> dict[str, Any]:
    m = _m()
    aid = str(account_id or "").strip()
    if not aid:
        raise m.HTTPException(status_code=400, detail="account_id_required")
    try:
        previous_default_account_id = m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id)
    except Exception:
        previous_default_account_id = None
    account_switched = bool(previous_default_account_id) and str(previous_default_account_id) != aid
    try:
        qctx, tctx, rec = m.ACCOUNT_REGISTRY.connect_account(aid, owner_id=owner_id)
    except ValueError as e:
        _clear_setup_services_status_cache(owner_id)
        raise m.HTTPException(
            status_code=400,
            detail=_broker_connect_error_detail(e, account_id=aid, owner_id=owner_id),
        )
    except Exception as e:
        _clear_setup_services_status_cache(owner_id)
        raise m.HTTPException(
            status_code=400,
            detail=_broker_connect_error_detail(e, account_id=aid, owner_id=owner_id),
        )
    auto_stop_results = _stop_auto_workers_after_account_connect(
        m, account_switched=account_switched, owner_id=owner_id
    )
    sync_account_id = rec.account_id
    try:
        from api.services.account_routing import resolve_account_routing

        sync_account_id = (
            resolve_account_routing(owner_id, root=Path(m.ROOT)).execution_account_id
            or rec.account_id
        )
    except Exception:
        # Keep the legacy behavior if routing configuration is unavailable.
        sync_account_id = rec.account_id
    synced_worker_configs = _sync_trading_worker_configs_to_account(
        owner_id=owner_id,
        account_id=sync_account_id,
    )
    try:
        default_account_id = m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id)
    except Exception:
        default_account_id = rec.account_id
    out = {
        "ok": True,
        "account_id": aid,
        "default_account_id": default_account_id,
        "is_default": bool(rec.is_default),
        "quote_ready": qctx is not None,
        "trade_ready": tctx is not None,
        "status": rec.status,
        "last_error": rec.last_error,
        "last_init_at": rec.last_init_at,
        "manual_disconnected": bool(rec.manual_disconnected),
        "account_switched": account_switched,
        "previous_default_account_id": previous_default_account_id,
        "auto_stopped_processes": auto_stop_results,
        "auto_stopped_workers": auto_stop_results,
        "synced_worker_configs": synced_worker_configs,
    }
    _sync_fee_runtime_after_account_change(owner_id)
    _clear_setup_services_status_cache(owner_id)
    return out


def _invoke_worker_stop(stop_fn: Any, owner_id: str | None) -> Any:
    """Stop an owner-scoped worker while retaining compatibility with old callbacks."""
    try:
        return stop_fn(timeout_seconds=5.0, owner_id=owner_id)
    except TypeError:
        return stop_fn(timeout_seconds=5.0)


def _stop_auto_workers_after_account_connect(
    m: Any,
    *,
    account_switched: bool,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    runtime = {}
    try:
        runtime = m._auto_trader_runtime_status()
    except Exception:
        runtime = {}
    worker = runtime.get("worker") if isinstance(runtime, dict) else {}
    worker_status = runtime.get("worker_status") if isinstance(runtime, dict) else {}
    worker_has_account = bool(
        str((worker if isinstance(worker, dict) else {}).get("account_id") or "").strip()
        or str((worker_status if isinstance(worker_status, dict) else {}).get("account_id") or "").strip()
    )
    auto_trader_running = bool((runtime if isinstance(runtime, dict) else {}).get("worker_running")) or bool(
        (runtime if isinstance(runtime, dict) else {}).get("supervisor_running")
    )
    stop_auto_trader_for_missing_context = bool(auto_trader_running and not worker_has_account)
    if not account_switched and not stop_auto_trader_for_missing_context:
        return []

    process_stops: list[tuple[str, Any]] = [
        ("auto_trader", getattr(m, "_stop_auto_trader_worker", None)),
        ("qqq_0dte", getattr(m, "_stop_qqq_0dte_live_worker", None)),
        ("qqq_1dte", getattr(m, "_stop_qqq_1dte_live_worker", None)),
        ("stock_options_swing", getattr(m, "_stop_stock_options_swing_worker", None)),
    ]
    if not account_switched:
        process_stops = [process_stops[0]]
    stop_targets = [(process_name, stop_fn) for process_name, stop_fn in process_stops if callable(stop_fn)]
    if not stop_targets:
        return []

    auto_stop_results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=len(stop_targets)) as pool:
        futures = {
            pool.submit(_invoke_worker_stop, stop_fn, owner_id): process_name
            for process_name, stop_fn in stop_targets
        }
        for fut in as_completed(futures):
            process_name = futures[fut]
            try:
                stop_status = str(fut.result())
            except Exception as e:
                stop_status = f"error:{e}"
            reason = "account_switched" if account_switched else "missing_account_context"
            auto_stop_results.append(
                {
                    "process": process_name,
                    "stop_status": stop_status,
                    "reason": reason,
                }
            )
    return auto_stop_results


def setup_account_disconnect(account_id: str, owner_id: str) -> dict[str, Any]:
    m = _m()
    aid = str(account_id or "").strip()
    if not aid:
        raise m.HTTPException(status_code=400, detail="account_id_required")
    try:
        rec = m.ACCOUNT_REGISTRY.disconnect_account(aid, owner_id=owner_id)
    except ValueError as e:
        raise m.HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise m.HTTPException(status_code=400, detail=str(e))
    auto_stop_results: list[dict[str, Any]] = []
    all_accounts_disconnected = not bool(m.ACCOUNT_REGISTRY.has_connected_account(owner_id=owner_id))
    if all_accounts_disconnected:
        process_stops: list[tuple[str, Any]] = [
            ("auto_trader", getattr(m, "_stop_auto_trader_worker", None)),
            ("qqq_0dte", getattr(m, "_stop_qqq_0dte_live_worker", None)),
            ("qqq_1dte", getattr(m, "_stop_qqq_1dte_live_worker", None)),
            ("stock_options_swing", getattr(m, "_stop_stock_options_swing_worker", None)),
        ]
        stop_targets = [(process_name, stop_fn) for process_name, stop_fn in process_stops if callable(stop_fn)]

        # 仅在“全部账户都断连”时并行停止所有自动交易进程。
        if stop_targets:
            with ThreadPoolExecutor(max_workers=len(stop_targets)) as pool:
                futures = {
                    pool.submit(_invoke_worker_stop, stop_fn, owner_id): process_name
                    for process_name, stop_fn in stop_targets
                }
                for fut in as_completed(futures):
                    process_name = futures[fut]
                    try:
                        stop_status = str(fut.result())
                    except Exception as e:
                        stop_status = f"error:{e}"
                    auto_stop_results.append(
                        {
                            "process": process_name,
                            "stop_status": stop_status,
                        }
                    )
    out = {
        "ok": True,
        "account_id": aid,
        "quote_ready": rec.quote_ctx is not None,
        "trade_ready": rec.trade_ctx is not None,
        "status": rec.status,
        "last_error": rec.last_error,
        "manual_disconnected": bool(rec.manual_disconnected),
        "all_accounts_disconnected": all_accounts_disconnected,
        "auto_stopped_processes": auto_stop_results,
        # 兼容历史前端字段，后续可移除。
        "auto_stopped_workers": auto_stop_results,
    }
    _sync_fee_runtime_after_account_change(owner_id)
    _clear_setup_services_status_cache(owner_id)
    return out


def setup_account_delete(account_id: str, owner_id: str) -> dict[str, Any]:
    m = _m()
    aid = str(account_id or "").strip()
    if not aid:
        raise m.HTTPException(status_code=400, detail="account_id_required")
    try:
        deleting_rec = m.ACCOUNT_REGISTRY.get_account_record(aid, owner_id=owner_id)
    except ValueError as e:
        raise m.HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise m.HTTPException(status_code=400, detail=str(e))

    was_connected = bool(
        deleting_rec is not None
        and not bool(getattr(deleting_rec, "manual_disconnected", False))
        and str(getattr(deleting_rec, "status", "") or "").strip().lower() != "disconnected"
    )
    try:
        was_default = str(m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id)) == aid
    except Exception:
        was_default = False

    try:
        rec = m.ACCOUNT_REGISTRY.delete_account(aid, owner_id=owner_id)
    except ValueError as e:
        raise m.HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise m.HTTPException(status_code=400, detail=str(e))

    try:
        remaining_accounts = m.ACCOUNT_REGISTRY.list_accounts(owner_id=owner_id)
    except Exception:
        remaining_accounts = []
    try:
        default_account_id = m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id) if remaining_accounts else None
    except Exception:
        default_account_id = None

    auto_stop_results: list[dict[str, Any]] = []
    all_accounts_disconnected = not bool(m.ACCOUNT_REGISTRY.has_connected_account(owner_id=owner_id))
    if was_connected and all_accounts_disconnected:
        process_stops: list[tuple[str, Any]] = [
            ("auto_trader", getattr(m, "_stop_auto_trader_worker", None)),
            ("qqq_0dte", getattr(m, "_stop_qqq_0dte_live_worker", None)),
            ("qqq_1dte", getattr(m, "_stop_qqq_1dte_live_worker", None)),
            ("stock_options_swing", getattr(m, "_stop_stock_options_swing_worker", None)),
        ]
        stop_targets = [(process_name, stop_fn) for process_name, stop_fn in process_stops if callable(stop_fn)]
        if stop_targets:
            with ThreadPoolExecutor(max_workers=len(stop_targets)) as pool:
                futures = {
                    pool.submit(_invoke_worker_stop, stop_fn, owner_id): process_name
                    for process_name, stop_fn in stop_targets
                }
                for fut in as_completed(futures):
                    process_name = futures[fut]
                    try:
                        stop_status = str(fut.result())
                    except Exception as e:
                        stop_status = f"error:{e}"
                    auto_stop_results.append(
                        {
                            "process": process_name,
                            "stop_status": stop_status,
                            "reason": "account_deleted",
                        }
                    )

    if remaining_accounts and owner_id == "__system__" and hasattr(m, "_sync_runtime_state_from_default_account"):
        try:
            m._sync_runtime_state_from_default_account()
        except Exception:
            pass
    _sync_fee_runtime_after_account_change(owner_id)
    _clear_setup_services_status_cache(owner_id)
    return {
        "ok": True,
        "account_id": aid,
        "broker_provider": str(getattr(rec, "broker_provider", "") or ""),
        "deleted": True,
        "was_default": was_default,
        "was_connected": was_connected,
        "default_account_id": default_account_id,
        "remaining_accounts": remaining_accounts,
        "all_accounts_disconnected": all_accounts_disconnected,
        "auto_stopped_processes": auto_stop_results,
        "auto_stopped_workers": auto_stop_results,
    }


def setup_start_services(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    parsed = SetupStartBody.model_validate(body if isinstance(body, dict) else {})

    def _assert_qqq_worker_config_valid_for_start(instance: str, worker_cfg: dict[str, Any]) -> None:
        from api.qqq_0dte_live_worker import _validate_0dte_config
        from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

        strategy_cfg = worker_cfg.get("strategy_config") if isinstance(worker_cfg.get("strategy_config"), dict) else {}
        cfg = Qqq0dteConfig.from_dict(strategy_cfg)
        validation = _validate_0dte_config(worker_cfg, cfg)
        if bool(validation.get("valid")):
            return
        errors = [str(item).strip() for item in (validation.get("errors") or []) if str(item).strip()]
        label = "QQQ 0DTE" if instance == "0dte" else "QQQ 1DTE"
        friendly_errors: list[str] = []
        for error in errors:
            if error == "gamma_pro_afternoon_start_hhmm_et must be before gamma_pro_force_close_hhmm_et":
                afternoon = strategy_cfg.get("gamma_pro_afternoon_start_hhmm_et")
                force_close = strategy_cfg.get("gamma_pro_force_close_hhmm_et")
                friendly_errors.append(
                    f"Gamma Pro 午后入场开始时间 ({afternoon}) 必须早于强制平仓时间 ({force_close})"
                )
            elif " entry start must be before entry end" in error:
                variant = error.split(" entry start", 1)[0]
                friendly_errors.append(f"策略 {variant} 的入场开始时间必须早于入场结束时间")
            elif " entry end must be before force close" in error:
                variant = error.split(" entry end", 1)[0]
                friendly_errors.append(f"策略 {variant} 的入场结束时间必须早于强制平仓时间")
            elif error == "max_trades_per_day must be at least 1":
                friendly_errors.append("每日最大交易次数 max_trades_per_day 必须至少为 1")
            elif error == "max_hold_minutes must be positive":
                friendly_errors.append("最大持仓分钟数 max_hold_minutes 必须大于 0")
            else:
                friendly_errors.append(error)
        reason = "；".join(friendly_errors) or "未知配置错误"
        raise m.HTTPException(
            status_code=400,
            detail={
                "error": "qqq_worker_config_invalid",
                "message": f"{label} Worker 无法启动：配置校验失败。{reason}",
                "instance": instance,
                "errors": errors,
                "friendly_errors": friendly_errors,
                "strategy_variant": validation.get("strategy_variant"),
                "variants": validation.get("variants") or [],
            },
        )

    def _assert_account_connected_for_start(name: str, account_id: str | None = None) -> Any:
        if not account_id:
            try:
                from api.services.account_routing import resolve_account_routing

                account_id = resolve_account_routing(owner_id, root=Path(m.ROOT)).execution_account_id
            except Exception:
                account_id = None
        try:
            rec = m.ACCOUNT_REGISTRY.get_account_record(account_id=account_id, owner_id=owner_id)
        except ValueError as e:
            raise m.HTTPException(status_code=400, detail=f"{name}_account_not_ready: {e}")
        connected = bool(
            not getattr(rec, "manual_disconnected", False)
            and str(getattr(rec, "status", "") or "").strip().lower() == "ready"
            and getattr(rec, "quote_ctx", None) is not None
            and getattr(rec, "trade_ctx", None) is not None
        )
        if not connected:
            raise m.HTTPException(
                status_code=409,
                detail={
                    "error": "worker_account_not_connected",
                    "message": f"{name} Worker 无法启动：账户 {rec.account_id} 尚未建立完整行情/交易连接。",
                    "worker": name,
                    "account_id": rec.account_id,
                    "status": getattr(rec, "status", None),
                    "quote_ready": getattr(rec, "quote_ctx", None) is not None,
                    "trade_ready": getattr(rec, "trade_ctx", None) is not None,
                },
            )
        capability = worker_capability_result(getattr(rec, "broker_provider", ""), name)
        if not bool(capability.get("supported")):
            raise m.HTTPException(
                status_code=409,
                detail={
                    "error": "broker_capability_missing",
                    "message": f"{name} Worker 无法启动：券商 {capability['broker_provider']} 缺少 {', '.join(capability['missing'])}。",
                    "account_id": rec.account_id,
                    **capability,
                },
            )
        return rec

    needs_auto_trading_account = bool(
        parsed.enable_auto_trader
        or parsed.enable_qqq_0dte_live
        or parsed.enable_qqq_1dte_live
        or parsed.enable_stock_options_swing
    )
    if needs_auto_trading_account:
        if not str(owner_id or "").strip():
            raise m.HTTPException(status_code=401, detail="unauthorized")
        try:
            default_account_id = m.ACCOUNT_REGISTRY.get_default_account_id(owner_id=owner_id)
        except Exception:
            default_account_id = None
        execution_account_id = default_account_id
        try:
            from api.services.account_routing import resolve_account_routing

            execution_account_id = resolve_account_routing(owner_id, root=Path(m.ROOT)).execution_account_id or default_account_id
        except Exception:
            pass
        if execution_account_id:
            _sync_trading_worker_configs_to_account(owner_id=owner_id, account_id=execution_account_id)
            _clear_setup_services_status_cache(owner_id)
        if bool(parsed.enable_auto_trader):
            _assert_account_connected_for_start("auto_trader", None)
            _assert_stock_auto_trader_safety(
                owner_id=owner_id,
                config=m._auto_trader_service_for_owner(owner_id).get_config(),
            )
        if bool(parsed.enable_qqq_0dte_live):
            cfg0 = qqq_0dte_live_worker_config_get(owner_id=owner_id)
            _assert_qqq_worker_config_valid_for_start("0dte", cfg0)
            cfg0_account_id = str((cfg0 or {}).get("account_id") or "").strip() or None
            _assert_account_connected_for_start("qqq_0dte", cfg0_account_id)
        if bool(parsed.enable_qqq_1dte_live):
            cfg1 = qqq_1dte_live_worker_config_get(owner_id=owner_id)
            _assert_qqq_worker_config_valid_for_start("1dte", cfg1)
            cfg1_account_id = str((cfg1 or {}).get("account_id") or "").strip() or None
            _assert_account_connected_for_start("qqq_1dte", cfg1_account_id)
        if bool(parsed.enable_stock_options_swing):
            cfgs = stock_options_swing_config_get(owner_id=owner_id)
            cfgs_account_id = str((cfgs or {}).get("account_id") or "").strip() or None
            _assert_account_connected_for_start("stock_options_swing", cfgs_account_id)
    result = start_services(
        start_feishu_bot=bool(parsed.start_feishu_bot),
        enable_auto_trader=bool(parsed.enable_auto_trader),
        enable_qqq_0dte_live=bool(parsed.enable_qqq_0dte_live),
        enable_qqq_1dte_live=bool(parsed.enable_qqq_1dte_live),
        enable_stock_options_swing=bool(parsed.enable_stock_options_swing),
        auto_trader=m._auto_trader_service_for_owner(owner_id),
        start_auto_trader_worker=m._start_auto_trader_worker,
        start_qqq_0dte_live_worker=m._start_qqq_0dte_live_worker,
        start_qqq_1dte_live_worker=m._start_qqq_1dte_live_worker,
        start_stock_options_swing_worker=m._start_stock_options_swing_worker,
        managed_processes=m._managed_processes,
        root=m.ROOT,
        mcp_dir=m.MCP_DIR,
        win_subprocess_silent_kwargs=m._win_subprocess_silent_kwargs,
        owner_id=owner_id,
    )
    _clear_setup_services_status_cache(owner_id)
    return result


def setup_stop_services(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    parsed = SetupStopBody.model_validate(body if isinstance(body, dict) else {})
    requested = {
        "stocks": bool(parsed.stop_auto_trader),
        "options-0dte": bool(parsed.stop_qqq_0dte_live),
        "options-1dte": bool(parsed.stop_qqq_1dte_live),
        "options-swing": bool(parsed.stop_stock_options_swing),
    }
    # Stop is a defensive operation. If a global worker is still alive after an
    # account switch, allow the current owner to stop it even when the runtime
    # snapshot belongs to the previous account context.
    result = stop_services(
        stop_auto_trader=bool(parsed.stop_auto_trader),
        stop_qqq_0dte_live=bool(parsed.stop_qqq_0dte_live),
        stop_qqq_1dte_live=bool(parsed.stop_qqq_1dte_live),
        stop_stock_options_swing=bool(parsed.stop_stock_options_swing),
        stop_feishu_bot=bool(parsed.stop_feishu_bot),
        auto_trader=m._auto_trader_service_for_owner(owner_id),
        stop_auto_trader_worker=m._stop_auto_trader_worker,
        stop_qqq_0dte_live_worker=m._stop_qqq_0dte_live_worker,
        stop_qqq_1dte_live_worker=m._stop_qqq_1dte_live_worker,
        stop_stock_options_swing_worker=m._stop_stock_options_swing_worker,
        stop_feishu_bot_managed_or_pidfile=m._stop_feishu_bot_managed_or_pidfile,
        wait_auto_trader_stopped=m._wait_auto_trader_processes_stopped,
        stop_confirm_timeout_seconds=8.0,
        owner_id=owner_id,
    )
    _clear_setup_services_status_cache(owner_id)
    return result


def setup_stop_all_services(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    parsed = SetupStopAllBody.model_validate(body if isinstance(body, dict) else {})
    return stop_all_services(
        stop_backend=bool(parsed.stop_backend),
        stop_frontend=bool(parsed.stop_frontend),
        stop_feishu_bot=bool(parsed.stop_feishu_bot),
        stop_auto_trader=bool(parsed.stop_auto_trader),
        stop_qqq_0dte_live=bool(parsed.stop_qqq_0dte_live),
        stop_qqq_1dte_live=bool(parsed.stop_qqq_1dte_live),
        stop_stock_options_swing=bool(parsed.stop_stock_options_swing),
        auto_trader=m._auto_trader_service_for_owner(owner_id),
        stop_auto_trader_worker=m._stop_auto_trader_worker,
        stop_qqq_0dte_live_worker=m._stop_qqq_0dte_live_worker,
        stop_qqq_1dte_live_worker=m._stop_qqq_1dte_live_worker,
        stop_stock_options_swing_worker=m._stop_stock_options_swing_worker,
        stop_feishu_bot_managed_or_pidfile=m._stop_feishu_bot_managed_or_pidfile,
        watchdog_pause_file=m.WATCHDOG_PAUSE_FILE,
        watchdog_pid_file=m.WATCHDOG_PID_FILE,
        read_pid_file=read_pid_file,
        is_pid_alive=is_pid_alive,
        win_subprocess_silent_kwargs=m._win_subprocess_silent_kwargs,
        owner_id=owner_id,
    )


def setup_restart_all_services(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    from api.services.setup_process_control_service import schedule_system_restart

    parent_pid = None
    if os.name == "nt" and str(os.getenv("MULTITRADING_LAUNCHER_SHUTDOWN_TOKEN") or "").strip():
        parent_pid = os.getppid()
    options = SetupStopAllBody.model_validate(body if isinstance(body, dict) else {})
    restart = schedule_system_restart(root=m.ROOT, parent_pid=parent_pid,
                                      backend_pid=os.getpid() if options.stop_backend else None)
    result = setup_stop_all_services(body, owner_id=owner_id)
    result["restart"] = restart
    result["message"] = "重启命令已发送"
    return result


AUTO_TRADING_MODULES: dict[str, dict[str, Any]] = {
    "stocks": {
        "id": "stocks",
        "kind": "stock",
        "label": "股票自动交易",
        "legacy_status_path": "/auto-trader/status",
        "legacy_start_flag": "enable_auto_trader",
        "legacy_stop_flag": "stop_auto_trader",
    },
    "options-0dte": {
        "id": "options-0dte",
        "kind": "option",
        "label": "期权 0DTE",
        "legacy_status_path": "/strategy/qqq-0dte/live-worker-config",
        "legacy_start_flag": "enable_qqq_0dte_live",
        "legacy_stop_flag": "stop_qqq_0dte_live",
        "instance": "0dte",
    },
    "options-1dte": {
        "id": "options-1dte",
        "kind": "option",
        "label": "股票期权日内交易",
        "legacy_status_path": "/strategy/qqq-1dte/live-worker-config",
        "legacy_start_flag": "enable_qqq_1dte_live",
        "legacy_stop_flag": "stop_qqq_1dte_live",
        "instance": "1dte",
    },
    "options-swing": {
        "id": "options-swing",
        "kind": "option",
        "label": "股票期权中长线交易",
        "legacy_status_path": "/strategy/stock-options-swing/live-worker-config",
        "legacy_start_flag": "enable_stock_options_swing",
        "legacy_stop_flag": "stop_stock_options_swing",
        "instance": "stock_options_swing",
    },
}


def _auto_trading_module(module_id: str) -> dict[str, Any]:
    mid = str(module_id or "").strip().lower()
    meta = AUTO_TRADING_MODULES.get(mid)
    if not meta:
        raise _m().HTTPException(status_code=404, detail={"error": "unknown_auto_trading_module", "module_id": module_id})
    return meta


def _runtime_inner(runtime: Any) -> dict[str, Any]:
    if isinstance(runtime, dict) and isinstance(runtime.get("runtime"), dict):
        return runtime.get("runtime") or {}
    return runtime if isinstance(runtime, dict) else {}


def _runtime_matches_account_context(runtime: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(runtime, dict):
        return False
    ctx = context if isinstance(context, dict) else {}
    inner = _runtime_inner(runtime)
    worker = runtime.get("worker") if isinstance(runtime.get("worker"), dict) else {}
    status = runtime.get("status") if isinstance(runtime.get("status"), dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(
            runtime.get(key)
            or inner.get(key)
            or worker.get(key)
            or status.get(key)
            or ""
        ).strip().lower()
        if current and (not got or got != current):
            return False
    return True


def _auto_trader_service(owner_id: str | None = None) -> AutoTraderService:
    m = _m()
    factory = getattr(m, "_auto_trader_service_for_owner", None)
    if callable(factory):
        return factory(owner_id)
    return m.auto_trader


_ETF_PAIR_WORKER_MANAGER: EtfPairWorkerManager | None = None
_ETF_PAIR_WORKER_MANAGER_LOCK = threading.Lock()


def _etf_pair_worker_manager() -> EtfPairWorkerManager:
    global _ETF_PAIR_WORKER_MANAGER
    if _ETF_PAIR_WORKER_MANAGER is None:
        with _ETF_PAIR_WORKER_MANAGER_LOCK:
            if _ETF_PAIR_WORKER_MANAGER is None:
                _ETF_PAIR_WORKER_MANAGER = EtfPairWorkerManager(_auto_trader_service)
    return _ETF_PAIR_WORKER_MANAGER


def etf_pair_worker_status(owner_id: str | None = None) -> dict[str, Any]:
    return _etf_pair_worker_manager().status(owner_id)


def etf_pair_worker_start(owner_id: str | None = None) -> dict[str, Any]:
    return _etf_pair_worker_manager().start(owner_id)


def etf_pair_worker_stop(owner_id: str | None = None) -> dict[str, Any]:
    return _etf_pair_worker_manager().stop(owner_id)


def _auto_trader_status_context(owner_id: str | None = None) -> dict[str, str]:
    m = _m()
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return {}
    try:
        return m._auto_trader_signal_account_context(owner)
    except Exception:
        return {"owner_id": owner}


def _context_mismatch_runtime(raw: dict[str, Any] | None, context: dict[str, str]) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    if not bool(raw.get("worker_running") or raw.get("supervisor_running")):
        return {
            "status": "stopped",
            "context_mismatch": False,
            "updated_at": raw.get("updated_at"),
            "worker_running": False,
            "worker_pid": None,
            "context": context,
        }
    return {
        "status": "context_mismatch",
        "context_mismatch": True,
        "updated_at": raw.get("updated_at"),
        "worker_running": False,
        "worker_pid": None,
        "context": context,
    }


def _auto_trading_l3_status(config: dict[str, Any] | None = None, owner_id: str | None = None) -> dict[str, Any]:
    return l3_confirmation_status(
        owner_id=owner_id,
        root=Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[1]),
        config_token=str((config or {}).get("confirmation_token") or "").strip() or None,
    )


def _configured_l3_confirmation_token(config: dict[str, Any] | None = None, owner_id: str | None = None) -> str:
    return resolve_l3_confirmation_token(
        str((config or {}).get("confirmation_token") or "").strip() or None,
        owner_id=owner_id,
        root=Path(os.getenv("MULTITRADING_ROOT") or Path(__file__).resolve().parents[1]),
    )


def _auto_trading_option_config(module_id: str, owner_id: str | None = None) -> dict[str, Any]:
    if module_id == "options-swing":
        return stock_options_swing_config_get(owner_id=owner_id)
    meta = _auto_trading_module(module_id)
    inst = str(meta.get("instance") or "")
    return qqq_live_worker_config_get(inst, owner_id=owner_id)


def _auto_trading_option_runtime(module_id: str, services: dict[str, Any]) -> dict[str, Any]:
    if module_id == "options-swing":
        return services.get("stock_options_swing_runtime") if isinstance(services.get("stock_options_swing_runtime"), dict) else {}
    if module_id == "options-1dte":
        return services.get("qqq_1dte_live_runtime") if isinstance(services.get("qqq_1dte_live_runtime"), dict) else {}
    return services.get("qqq_0dte_live_runtime") if isinstance(services.get("qqq_0dte_live_runtime"), dict) else {}


def _auto_trading_module_running(module_id: str, services: dict[str, Any]) -> bool:
    if module_id == "stocks":
        return bool(services.get("auto_trader_scheduler_running") or services.get("auto_trader_supervisor_running"))
    if module_id == "options-swing":
        return bool(services.get("stock_options_swing_running"))
    if module_id == "options-1dte":
        return bool(services.get("qqq_1dte_live_running"))
    return bool(services.get("qqq_0dte_live_running"))


def _auto_trading_module_pid(module_id: str, services: dict[str, Any]) -> int | None:
    key = {
        "stocks": "auto_trader_worker_pid",
        "options-0dte": "qqq_0dte_live_pid",
        "options-1dte": "qqq_1dte_live_pid",
        "options-swing": "stock_options_swing_pid",
    }.get(module_id)
    raw = services.get(key or "")
    try:
        return int(raw) if raw is not None and str(raw).strip().isdigit() else None
    except Exception:
        return None


def _auto_trading_module_status_from_services(
    module_id: str,
    services: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    meta = _auto_trading_module(module_id)
    services = services if isinstance(services, dict) else setup_services_status(owner_id=owner_id)
    running = _auto_trading_module_running(module_id, services)
    runtime = services.get("auto_trader_runtime") if module_id == "stocks" else _auto_trading_option_runtime(module_id, services)
    runtime = runtime if isinstance(runtime, dict) else {}
    cfg: dict[str, Any] = {}
    status_extra: dict[str, Any] = {}
    if module_id == "stocks":
        try:
            st = auto_trader_status(owner_id=owner_id)
            cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
            status_extra = {
                "daily_trade_count": st.get("daily_trade_count"),
                "pending_signals": st.get("pending_signals"),
                "executed_signals": st.get("executed_signals"),
                "last_scan_at": st.get("last_scan_at"),
                "last_scan_summary": st.get("last_scan_summary"),
            }
        except Exception:
            cfg = {}
    else:
        cfg = _auto_trading_option_config(module_id, owner_id=owner_id)
    inner = _runtime_inner(runtime)
    return {
        "id": meta["id"],
        "kind": meta["kind"],
        "label": meta["label"],
        "running": running,
        "pid": _auto_trading_module_pid(module_id, services),
        "runtime": runtime,
        "last_error": runtime.get("last_error") or inner.get("last_error"),
        "updated_at": runtime.get("updated_at") or inner.get("updated_at") or inner.get("loop_started"),
        "l3": _auto_trading_l3_status(cfg, owner_id=owner_id),
        **status_extra,
    }


def auto_trading_modules() -> dict[str, Any]:
    return {"ok": True, "items": [dict(v) for v in AUTO_TRADING_MODULES.values()]}


def auto_trading_status(owner_id: str | None = None) -> dict[str, Any]:
    services = setup_services_status(owner_id=owner_id)
    modules = [_auto_trading_module_status_from_services(mid, services, owner_id=owner_id) for mid in AUTO_TRADING_MODULES]
    return {
        "ok": True,
        "modules": modules,
        "running_count": sum(1 for m in modules if m.get("running")),
        "any_running": any(bool(m.get("running")) for m in modules),
        "source": "auto_trading_unified",
    }


def auto_trading_module_status(module_id: str, owner_id: str | None = None) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    # Option workers have dedicated runtime files and PID records. Avoid the
    # aggregate services snapshot here because it performs process discovery
    # for every worker and is too expensive for UI polling.
    if mid != "stocks":
        if mid == "options-0dte":
            runtime = _m()._qqq_0dte_live_runtime_status(owner_id=owner_id)
            running_key, pid_key, runtime_key = "qqq_0dte_live_running", "qqq_0dte_live_pid", "qqq_0dte_live_runtime"
        elif mid == "options-1dte":
            runtime = _m()._qqq_1dte_live_runtime_status(owner_id=owner_id)
            running_key, pid_key, runtime_key = "qqq_1dte_live_running", "qqq_1dte_live_pid", "qqq_1dte_live_runtime"
        else:
            runtime = _m()._stock_options_swing_runtime_status(owner_id=owner_id)
            running_key, pid_key, runtime_key = "stock_options_swing_running", "stock_options_swing_pid", "stock_options_swing_runtime"
        lightweight_services = {
            running_key: bool(runtime.get("worker_running")),
            pid_key: runtime.get("pid"),
            runtime_key: runtime,
        }
        return {
            "ok": True,
            "module": _auto_trading_module_status_from_services(mid, lightweight_services, owner_id=owner_id),
            "source": "lightweight_worker_status",
        }
    return {
        "ok": True,
        "module": _auto_trading_module_status_from_services(mid, owner_id=owner_id),
    }


def _auto_trading_setup_start_body(module_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    meta = _auto_trading_module(module_id)
    out = {
        "start_feishu_bot": False,
        "enable_auto_trader": False,
        "enable_qqq_0dte_live": False,
        "enable_qqq_1dte_live": False,
        "enable_stock_options_swing": False,
    }
    out[str(meta["legacy_start_flag"])] = True
    if isinstance(body, dict) and "start_feishu_bot" in body:
        out["start_feishu_bot"] = bool(body.get("start_feishu_bot"))
    return out


def _auto_trading_setup_stop_body(module_id: str) -> dict[str, Any]:
    meta = _auto_trading_module(module_id)
    out = {
        "stop_feishu_bot": False,
        "stop_auto_trader": False,
        "stop_qqq_0dte_live": False,
        "stop_qqq_1dte_live": False,
        "stop_stock_options_swing": False,
    }
    out[str(meta["legacy_stop_flag"])] = True
    return out


def auto_trading_module_start(module_id: str, body: dict[str, Any] | None = None, owner_id: str | None = None) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    result = setup_start_services(_auto_trading_setup_start_body(mid, body), owner_id=owner_id)
    started = result.get("started") if isinstance(result, dict) else None
    module_result = started.get(str(_auto_trading_module(mid)["legacy_start_flag"])) if isinstance(started, dict) else None
    failed = isinstance(module_result, str) and module_result not in {"started", "already_running"}
    if failed:
        raise _m().HTTPException(
            status_code=409,
            detail={
                "error": "worker_start_failed",
                "message": str(module_result),
                "module_id": mid,
                "start_result": module_result,
                "result": result,
            },
        )
    return {
        "ok": True,
        "module_id": mid,
        "action": "start",
        "result": result,
        "module": auto_trading_module_status(mid, owner_id=owner_id).get("module"),
        "status_source": "start_command_submitted",
    }


def auto_trading_module_stop(module_id: str, body: dict[str, Any] | None = None, owner_id: str | None = None) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    result = setup_stop_services(_auto_trading_setup_stop_body(mid), owner_id=owner_id)
    return {
        "ok": True,
        "module_id": mid,
        "action": "stop",
        "result": result,
        "module": _auto_trading_module_status_from_services(mid, owner_id=owner_id),
    }


def auto_trading_module_restart(module_id: str, body: dict[str, Any] | None = None, owner_id: str | None = None) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    stopped = setup_stop_services(_auto_trading_setup_stop_body(mid), owner_id=owner_id)
    started = setup_start_services(_auto_trading_setup_start_body(mid, body), owner_id=owner_id)
    return {
        "ok": True,
        "module_id": mid,
        "action": "restart",
        "stopped": stopped,
        "started": started,
        "module": _auto_trading_module_status_from_services(mid, owner_id=owner_id),
    }


def auto_trading_module_risk_summary(module_id: str, owner_id: str | None = None) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    if mid == "stocks":
        st = auto_trader_status(owner_id=owner_id)
        cfg = st.get("config") if isinstance(st.get("config"), dict) else {}
        summary = {
            "auto_execute": bool(cfg.get("auto_execute")),
            "dry_run_mode": bool(cfg.get("dry_run_mode")),
            "max_daily_trades": cfg.get("max_daily_trades"),
            "daily_trade_count": st.get("daily_trade_count"),
            "max_position_value": cfg.get("max_position_value"),
            "max_total_exposure": cfg.get("max_total_exposure"),
            "daily_loss_limit_pct": st.get("daily_loss_limit_pct") or cfg.get("daily_loss_limit_pct"),
            "daily_loss_pct": st.get("daily_loss_pct"),
            "daily_loss_circuit_triggered": bool(st.get("daily_loss_circuit_triggered")),
            "consecutive_loss_stop_triggered": bool(st.get("consecutive_loss_stop_triggered")),
        }
    else:
        cfg = _auto_trading_option_config(mid, owner_id=owner_id)
        runtime = _runtime_inner(_auto_trading_option_runtime(mid, setup_services_status(owner_id=owner_id)))
        if mid == "options-swing":
            strat = cfg.get("strategy") if isinstance(cfg.get("strategy"), dict) else {}
            summary = {
                "dry_run": bool(cfg.get("dry_run")),
                "auto_submit_orders": bool(cfg.get("auto_submit_orders")),
                "managed_positions_only": bool(cfg.get("managed_positions_only")),
                "skip_existing_broker_positions": bool(cfg.get("skip_existing_broker_positions")),
                "stock_pool": cfg.get("stock_pool") if isinstance(cfg.get("stock_pool"), list) else [],
                "account_id": cfg.get("account_id"),
                "poll_seconds": cfg.get("poll_seconds"),
                "history_days": cfg.get("history_days"),
                "kline": cfg.get("kline"),
                "strategy": strat,
                "candidate_count": runtime.get("candidate_count"),
                "managed_positions": runtime.get("managed_positions"),
                "unmanaged_positions": runtime.get("unmanaged_positions"),
                "warnings": runtime.get("warnings"),
                "scheduler": runtime.get("scheduler"),
            }
        else:
            strat = cfg.get("strategy_config") if isinstance(cfg.get("strategy_config"), dict) else {}
            summary = {
                "dry_run": bool(cfg.get("dry_run")),
                "symbol": cfg.get("symbol"),
                "stock_options_mode": bool(cfg.get("stock_options_mode")),
                "stock_pool": cfg.get("stock_pool") if isinstance(cfg.get("stock_pool"), list) else [],
                "account_id": cfg.get("account_id"),
                "poll_seconds": cfg.get("poll_seconds"),
                "trade_bar_freshness_seconds": cfg.get("trade_bar_freshness_seconds"),
                "expiry_offset_days": cfg.get("expiry_offset_days"),
                "strategy_config": strat,
                "last_position": runtime.get("position") or runtime.get("open_position"),
                "last_decision": runtime.get("decision") or runtime.get("last_decision"),
            }
    return {
        "ok": True,
        "module_id": mid,
        "risk": summary,
        "l3": _auto_trading_l3_status(cfg if isinstance(cfg, dict) else {}, owner_id=owner_id),
    }


def auto_trading_module_events(module_id: str, limit: int = 50, owner_id: str | None = None) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    lim = max(1, min(200, int(limit)))
    if mid == "stocks":
        metrics = auto_trader_metrics_recent(limit=lim, event=None)
        items = metrics.get("items") if isinstance(metrics.get("items"), list) else metrics.get("metrics")
        if not isinstance(items, list):
            items = []
        return {"ok": True, "module_id": mid, "items": items[:lim], "source": "/auto-trader/metrics/recent"}
    if mid == "options-swing":
        tail = stock_options_swing_decision_tail_get(limit=lim, owner_id=owner_id)
        source = "/strategy/stock-options-swing/live-worker-decision-tail"
    elif mid == "options-1dte":
        tail = qqq_1dte_live_worker_decision_tail_get(limit=lim, owner_id=owner_id)
        source = "/strategy/qqq-1dte/live-worker-decision-tail"
    else:
        tail = qqq_0dte_live_worker_decision_tail_get(limit=lim, owner_id=owner_id)
        source = "/strategy/qqq-0dte/live-worker-decision-tail"
    items = tail.get("items") if isinstance(tail.get("items"), list) else []
    return {"ok": bool(tail.get("ok", True)), "module_id": mid, "items": items, "source": source, "path": tail.get("path")}


def auto_trading_module_confirm(module_id: str, body: dict[str, Any]) -> dict[str, Any]:
    mid = _auto_trading_module(module_id)["id"]
    payload = body if isinstance(body, dict) else {}
    token = str(payload.get("confirmation_token") or "").strip()
    if mid == "stocks":
        signal_id = str(payload.get("signal_id") or "").strip()
        if not signal_id:
            raise _m().HTTPException(status_code=400, detail={"error": "signal_id_required"})
        return {
            "ok": True,
            "module_id": mid,
            "result": auto_trader_confirm(signal_id, {"confirmation_token": token}, owner_id=payload.get("owner_id")),
        }
    _m()._ensure_l3_confirmation(token, owner_id=payload.get("owner_id"))
    return {
        "ok": True,
        "module_id": mid,
        "confirmed": True,
        "message": "L3 confirmation accepted for this module. Option live orders continue to use the module worker config token.",
        "l3": _auto_trading_l3_status(_auto_trading_option_config(mid, owner_id=payload.get("owner_id")), owner_id=payload.get("owner_id")),
    }


def fees_schedule(broker_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.services import fee_broker_profiles as fbp

    listed = fbp.list_broker_profiles()
    bid = (broker_id or listed["active_broker_id"]).strip()
    try:
        sched = fbp.get_schedule_for_broker(bid)
    except HTTPException:
        raise
    out = build_fee_schedule_response(sched)
    out["broker_id"] = bid
    out["active_broker_id"] = listed["active_broker_id"]
    out["effective_broker_id"] = listed.get("effective_broker_id", listed["active_broker_id"])
    out["fee_source"] = listed.get("fee_source")
    out["manual_fee_broker_id"] = listed.get("manual_fee_broker_id")
    return out


def fees_schedule_default() -> dict[str, Any]:
    m = _m()
    return build_fee_schedule_response(m.get_default_fee_schedule())


def fees_schedule_save(body: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.services import fee_broker_profiles as fbp

    parsed = FeeScheduleBody.model_validate(body if isinstance(body, dict) else {})
    try:
        updated = fbp.save_schedule_for_broker(parsed.broker_id, parsed.schedule)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"费用配置格式错误: {e}") from e
    listed = fbp.list_broker_profiles()
    res_bid = (parsed.broker_id or listed.get("effective_broker_id") or listed["active_broker_id"]).strip()
    return {
        "ok": True,
        "version": str(updated.get("version", "1.0")),
        "schedule": updated,
        "broker_id": res_bid,
        "active_broker_id": listed["active_broker_id"],
        "effective_broker_id": listed.get("effective_broker_id", listed["active_broker_id"]),
        "manual_fee_broker_id": listed.get("manual_fee_broker_id"),
        "fee_source": listed.get("fee_source"),
    }


def fees_brokers_list() -> dict[str, Any]:
    from api.services import fee_broker_profiles as fbp

    return fbp.list_broker_profiles()


def fees_brokers_create(body: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.services import fee_broker_profiles as fbp

    parsed = FeeBrokerCreateBody.model_validate(body if isinstance(body, dict) else {})
    try:
        return fbp.add_broker_profile(parsed.broker_id, parsed.display_name, parsed.copy_from)
    except HTTPException:
        raise


def fees_brokers_set_active(body: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.services import fee_broker_profiles as fbp

    parsed = FeeBrokerActiveBody.model_validate(body if isinstance(body, dict) else {})
    try:
        return fbp.set_active_broker(parsed.broker_id)
    except HTTPException:
        raise


def fees_brokers_patch_display_name(broker_id: str, body: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.services import fee_broker_profiles as fbp

    parsed = FeeBrokerDisplayNameBody.model_validate(body if isinstance(body, dict) else {})
    try:
        return fbp.update_broker_display_name(broker_id.strip(), parsed.display_name)
    except HTTPException:
        raise


def fees_brokers_delete(broker_id: str) -> dict[str, Any]:
    from fastapi import HTTPException

    from api.services import fee_broker_profiles as fbp

    try:
        return fbp.delete_broker_profile(broker_id.strip())
    except HTTPException:
        raise


def fees_estimate(
    *,
    asset_class: Literal["stock", "us_option"] = "stock",
    market: Literal["HK", "US", "CN", "OTHER"] = "US",
    side: Literal["buy", "sell"] = "buy",
    quantity: int = 100,
    price: float = 1.0,
) -> dict[str, Any]:
    m = _m()
    return estimate_fees(
        asset_class=asset_class,
        market=market,
        side=side,
        quantity=quantity,
        price=price,
        estimate_stock_order_fee=m.estimate_stock_order_fee,
        estimate_us_option_order_fee=m.estimate_us_option_order_fee,
    )


def risk_config() -> dict[str, Any]:
    return build_risk_config_response(load_config=load_config)


def dashboard_summary(owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    qctx = _owner_quote_context(m, owner_id)
    cn_hk_symbols = [
        ("000001.SH", "上证综指"),
        ("399001.SZ", "深证成指"),
        ("HSI.HK", "恒生指数"),
        ("HSTECH.HK", "恒生科技"),
    ]
    us_symbols = [
        ("SPY.US", "标普500"),
        ("QQQ.US", "纳指100"),
        ("DIA.US", "道指"),
    ]
    pool = m.ThreadPoolExecutor(max_workers=4)
    try:
        fut_analysis = pool.submit(m.get_comprehensive_analysis, qctx)
        fut_sectors = pool.submit(m.get_sector_rotation, 5, qctx)
        fut_cn_hk = pool.submit(
            _market_snap_with_public_fallback,
            m,
            cn_hk_symbols,
            owner_id,
        )
        fut_us = pool.submit(
            _market_snap_with_public_fallback,
            m,
            us_symbols,
            owner_id,
        )
        try:
            # get_comprehensive_analysis 内并发拉 CBOE/LongPort 等，冷启动常 >3s；过短会整段退化为空 indicators
            analysis = fut_analysis.result(timeout=15.0)
        except Exception:
            analysis = {
                "market_environment": "数据刷新中",
                "strategy_recommendation": "建议稍后重试",
                "score": 0,
                "indicators": {},
                "analysis_time": m.datetime.now().isoformat(),
                "data_source": "fallback",
            }
        try:
            sectors = fut_sectors.result(timeout=10.0)
        except Exception:
            sectors = {
                "data_source": "fallback",
                "data_source_label": "兜底",
                "top_performers": [],
                "bottom_performers": [],
            }
        try:
            cn_hk = fut_cn_hk.result(timeout=6.0)
        except Exception:
            cn_hk = []
        cn_hk = _dashboard_market_cache_update("cn_hk", cn_hk, cn_hk_symbols)
        try:
            us = fut_us.result(timeout=6.0)
        except Exception:
            us = []
        us = _dashboard_market_cache_update("us", us, us_symbols)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    return {
        "markets": {"cn_hk": cn_hk, "us": us},
        "market_data_status": {
            "cn_hk": _market_snap_group_status(cn_hk, cn_hk_symbols),
            "us": _market_snap_group_status(us, us_symbols),
        },
        "analysis": analysis,
        "sector_data_source": sectors.get("data_source", "unknown"),
        "sector_data_source_label": sectors.get("data_source_label", "未知"),
        "sector_age_seconds": sectors.get("age_seconds"),
        "sector_last_refresh_ts": sectors.get("last_refresh_ts"),
        "sector_top3": sectors.get("top_performers", [])[:3],
        "sector_bottom3": sectors.get("bottom_performers", [])[:3],
    }


def market_analysis(owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    return m.get_comprehensive_analysis(_owner_quote_context(m, owner_id))


def market_sectors(days: int = 5, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    return m.get_sector_rotation(days, _owner_quote_context(m, owner_id))


def signals(symbol: str = "RXRX.US") -> dict[str, Any]:
    m = _m()
    from api.signal_center_signals import analyze_signal_center_from_closes

    bars = m._fetch_bars_calendar_days(symbol, 90)
    data_status = "fresh"
    if len(bars) < 25:
        fallback = m._fetch_public_market_bars(symbol, 240, "1d", limit=180, source="auto")
        if len(fallback) > len(bars):
            bars = fallback
            data_status = "public_fallback_or_stale"
    if len(bars) < 25:
        raise m.HTTPException(status_code=400, detail="历史数据不足")
    closes = [float(b.close) for b in bars]
    snap = analyze_signal_center_from_closes(closes)
    if not snap:
        raise m.HTTPException(status_code=400, detail="历史数据不足")
    signal_flags = snap["signals"]
    rt = m._quote_last(symbol, allow_public=True)
    latest_price = closes[-1]
    latest_price_type = "K线收盘"
    latest_price_source = "kline_close"
    if rt and float(rt.get("last", 0) or 0) > 0:
        latest_price = float(rt["last"])
        latest_price_type = str(rt.get("price_type", "盘中"))
        latest_price_source = "realtime_quote"
    return {
        "symbol": symbol,
        "latest_close": closes[-1],
        "latest_price": round(float(latest_price), 4),
        "latest_price_type": latest_price_type,
        "latest_price_source": latest_price_source,
        "bar_count": len(bars),
        "bar_as_of": bars[-1].date.isoformat() if hasattr(bars[-1].date, "isoformat") else str(bars[-1].date),
        "data_status": data_status,
        "rsi14": snap["rsi14"],
        "ma5": snap["ma5"],
        "ma20": snap["ma20"],
        "signals": signal_flags,
    }


def backtest_strategies_catalog() -> dict[str, Any]:
    m = _m()
    items = m.list_strategy_metadata()
    if not any(str(item.get("name") or "").strip().lower() == "analog_forecast" for item in items):
        items.append(
            {
                "name": "analog_forecast",
                "label": "Analog Forecast 历史相似日",
                "description": "使用常规盘分钟级走势与历史相似交易日的后续收益分布生成信号；需要分钟级 K 线。回测默认只使用 09:30-16:00 ET。",
                "category": "intraday_analog",
                "risk_level": "medium",
                "default_params": {
                    "history_days": 750,
                    "observation_minutes": 30,
                    "decision_interval_minutes": 15,
                    "session_mode": "rth",
                    "calculation_mode": "lightweight",
                    "top_k": 20,
                    "min_candidate_days": 20,
                    "min_prob_up": 0.62,
                    "min_analog_agreement": 0.60,
                    "min_expected_return_bps": 25.0,
                    "min_distance_score": 0.0,
                    "min_effective_sample_size": 0.0,
                    "require_horizon_agreement": False,
                    "signal_mode": "strict",
                    "min_signal_score": 0.65,
                },
            }
        )
    return {"items": items}


def backtest_compare(
    *,
    symbol: str = "RXRX.US",
    days: int = 180,
    periods: int = 0,
    kline: BacktestKline = "1d",
    initial_capital: float = 100000.0,
    execution_mode: Literal["next_open", "bar_close"] = "next_open",
    slippage_bps: float = 3.0,
    commission_bps: float | None = None,
    stamp_duty_bps: float | None = None,
    walk_forward_windows: int = 1,
    ml_filter_enabled: bool = False,
    ml_model_type: Literal["logreg", "random_forest", "gbdt"] = "logreg",
    ml_threshold: float = 0.55,
    ml_horizon_days: int = 5,
    ml_train_ratio: float = 0.7,
    include_trades: bool = False,
    trade_limit: int = 50,
    trade_offset: int = 0,
    strategy_key: str | None = None,
    strategy_keys: list[str] | None = None,
    include_best_kline: bool = False,
    use_server_kline_cache: bool = False,
    market_data_source: str = "auto",
) -> dict[str, Any]:
    m = _m()
    sym = str(symbol or "").strip().upper()
    bars = m._resolve_bars_for_backtest_compare(
        sym,
        periods,
        days,
        kline,
        None,
        use_server_kline_cache=bool(use_server_kline_cache),
        market_data_source=market_data_source,
    )
    return m._backtest_compare_core(
        sym,
        bars,
        periods=periods,
        days=days,
        kline=kline,
        initial_capital=initial_capital,
        execution_mode=execution_mode,
        slippage_bps=slippage_bps,
        commission_bps=commission_bps,
        stamp_duty_bps=stamp_duty_bps,
        walk_forward_windows=walk_forward_windows,
        ml_filter_enabled=ml_filter_enabled,
        ml_model_type=ml_model_type,
        ml_threshold=ml_threshold,
        ml_horizon_days=ml_horizon_days,
        ml_train_ratio=ml_train_ratio,
        include_trades=include_trades,
        trade_limit=trade_limit,
        trade_offset=trade_offset,
        strategy_key=strategy_key,
        strategy_keys=strategy_keys,
        include_best_kline=include_best_kline,
        strategy_params_map=None,
        include_bars_in_response=False,
    )


def backtest_compare_post(body: dict[str, Any]) -> dict[str, Any]:
    m = _m()
    parsed = BacktestCompareBody.model_validate(body if isinstance(body, dict) else {})
    sym = str(parsed.symbol or "").strip().upper()
    client_list = m._parse_client_bars_for_backtest(parsed.bars) if parsed.bars else []
    client_bars = client_list if client_list else None
    bars = m._resolve_bars_for_backtest_compare(
        sym,
        parsed.periods,
        parsed.days,
        parsed.kline,
        client_bars,
        use_server_kline_cache=bool(parsed.use_server_kline_cache),
        market_data_source=parsed.market_data_source,
    )

    sp_map = parsed.strategy_params if isinstance(parsed.strategy_params, dict) else None
    return m._backtest_compare_core(
        sym,
        bars,
        periods=parsed.periods,
        days=parsed.days,
        kline=parsed.kline,
        initial_capital=parsed.initial_capital,
        execution_mode=parsed.execution_mode,
        slippage_bps=parsed.slippage_bps,
        commission_bps=parsed.commission_bps,
        stamp_duty_bps=parsed.stamp_duty_bps,
        walk_forward_windows=parsed.walk_forward_windows,
        ml_filter_enabled=parsed.ml_filter_enabled,
        ml_model_type=parsed.ml_model_type,
        ml_threshold=parsed.ml_threshold,
        ml_horizon_days=parsed.ml_horizon_days,
        ml_train_ratio=parsed.ml_train_ratio,
        include_trades=parsed.include_trades,
        trade_limit=parsed.trade_limit,
        trade_offset=parsed.trade_offset,
        strategy_key=parsed.strategy_key,
        strategy_keys=parsed.strategy_keys,
        include_best_kline=parsed.include_best_kline,
        strategy_params_map=sp_map,
        include_bars_in_response=bool(parsed.include_bars_in_response),
    )


def backtest_analog(body: dict[str, Any]) -> dict[str, Any]:
    """Run the analog strategy with the same market-data resolution as compare."""
    payload = body if isinstance(body, dict) else {}
    symbol = str(payload.get("symbol") or "QQQ.US").strip().upper()
    kline = str(payload.get("kline") or "5m").strip().lower()
    if kline in {"1d", "day", "d"}:
        raise _m().HTTPException(status_code=400, detail="analog_forecast 需要分钟级 K 线")
    days = max(30, min(3650, int(payload.get("days", 750) or 750)))
    periods = max(0, int(payload.get("periods", 0) or 0))
    client_bars = _parse_client_bars_for_backtest(payload.get("bars", [])) if payload.get("bars") else None
    bars = _resolve_bars_for_backtest_compare(
        symbol,
        periods,
        days,
        kline,
        client_bars,
        use_server_kline_cache=bool(payload.get("use_server_kline_cache", False)),
        market_data_source=str(payload.get("market_data_source") or "auto"),
    )
    analog_cfg = payload.get("analog_forecast") if isinstance(payload.get("analog_forecast"), dict) else {}
    return run_analog_backtest(
        bars,
        symbol=symbol,
        kline=kline,
        config=analog_cfg,
        initial_capital=float(payload.get("initial_capital", 100000.0) or 100000.0),
        position_size=float(payload.get("position_size", 0.95) or 0.95),
        commission_bps=float(payload.get("commission_bps", 3.0) or 3.0),
        slippage_bps=float(payload.get("slippage_bps", 5.0) or 5.0),
    )
def backtest_kline_cache_fetch(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    parsed = BacktestKlineCacheFetchBody.model_validate(body if isinstance(body, dict) else {})
    sym = str(parsed.symbol or "").strip().upper()
    resolved_owner_id = str(owner_id or "").strip().lower() or None
    if not sym:
        raise m.HTTPException(status_code=400, detail="symbol_required")
    periods = max(0, int(parsed.periods or 0))
    days = max(1, min(3650, int(parsed.days or 180)))
    kline = parsed.kline
    source = str(parsed.source or "auto").strip().lower() or "auto"
    # A signed-in local user has an account-specific Longbridge context.  Do not
    # let a stale shared gateway response overwrite that user's manual refill.
    skip_gateway_for_owner = bool(resolved_owner_id)
    path = m._kline_server_cache_path(sym, kline, periods, days)
    if not parsed.force_refresh:
        bars0, meta0 = m._read_server_kline_cache_file(path)
        if bars0 and (periods <= 0 or len(bars0) >= periods):
            use = bars0[-periods:] if periods > 0 and len(bars0) > periods else bars0
            incomplete = (
                m._server_kline_calendar_cache_incomplete(sym, kline, days, use)
                if periods <= 0 and hasattr(m, "_server_kline_calendar_cache_incomplete")
                else None
            )
            if not incomplete:
                return {
                    "ok": True,
                    "cached": True,
                    "symbol": sym,
                    "kline": str(kline),
                    "periods": periods,
                    "days": days,
                    "bar_count": len(use),
                    "cache_path": path,
                    "source": source,
                    "meta": meta0,
                }
            meta0 = dict(meta0 or {})
            meta0["auto_repair_reason"] = incomplete
            force_refresh_due_to_incomplete = True
        else:
            force_refresh_due_to_incomplete = False
    else:
        force_refresh_due_to_incomplete = False
    if force_refresh_due_to_incomplete and source in {"auto", "longbridge", "longport"} and periods <= 0:
        bars = m._fetch_bars_calendar_days(
            sym,
            days,
            kline,
            _skip_gateway=True,
            owner_id=resolved_owner_id,
            use_server_kline_cache=False,
            bypass_mem_cache=True,
        )
        repaired_from = "auto_repair_incomplete_cache"
    elif source not in {"auto", "longbridge", "longport"}:
        fetch_days = days if periods <= 0 else max(days, periods * 2)
        bars = m._fetch_public_market_bars(sym, fetch_days, kline, limit=periods, source=source)
        bars = bars[-periods:] if periods > 0 and len(bars) > periods else bars
        repaired_from = ""
    elif periods > 0:
        bars = m._fetch_bars_by_periods(sym, periods, kline)
        bars = bars[-periods:] if len(bars) > periods else bars
        repaired_from = ""
    else:
        bars = m._fetch_bars_calendar_days(
            sym,
            days,
            kline,
            _skip_gateway=skip_gateway_for_owner,
            owner_id=resolved_owner_id,
            use_server_kline_cache=False if parsed.force_refresh else None,
            bypass_mem_cache=bool(parsed.force_refresh),
        )
        repaired_from = ""
    if not bars:
        raise m.HTTPException(status_code=400, detail="无法获取历史数据")
    if periods > 0 and len(bars) < periods:
        raise m.HTTPException(
            status_code=409,
            detail={
                "error": "kline_server_cache_incomplete",
                "message": f"历史K线仅获取 {len(bars)} 根，少于请求的 periods={periods}，已保留现有缓存。",
                "bar_count": len(bars),
                "periods": periods,
                "cache_path": path,
            },
        )
    merge_meta: dict[str, Any] = {}
    if periods <= 0 and hasattr(m, "_merge_server_kline_calendar_cache"):
        bars, merge_meta = m._merge_server_kline_calendar_cache(sym, kline, days, bars)
    incomplete = (
        m._server_kline_calendar_cache_incomplete(sym, kline, days, bars)
        if periods <= 0 and hasattr(m, "_server_kline_calendar_cache_incomplete")
        else None
    )
    if incomplete:
        raise m.HTTPException(
            status_code=409,
            detail={
                "error": "kline_server_cache_incomplete",
                "message": "历史K线未覆盖所选日期窗口，已保留现有缓存；请检查行情权限或稍后重试。",
                **incomplete,
            },
        )
    m._write_server_kline_cache_file(path, symbol=sym, kline=str(kline), periods=periods, days=days, bars=bars)
    analog_cache_warming = False
    if str(kline).strip().lower() in {"1m", "5m", "10m", "15m", "30m", "1h"} and len(bars) >= 100:
        # The download endpoint should return promptly. Candidate-day feature
        # construction continues in the background and is reused by the next
        # backtest or auto-trader scan.
        threading.Thread(
            target=warm_analog_forecast_cache,
            kwargs={"bars": list(bars), "symbol": sym, "kline": str(kline), "config": {"session_mode": "rth"}},
            name=f"analog-cache-{sym}-{kline}",
            daemon=True,
        ).start()
        analog_cache_warming = True
    return {
        "ok": True,
        "cached": False,
        "repaired": bool(repaired_from),
        "symbol": sym,
        "kline": str(kline),
        "periods": periods,
        "days": days,
        "bar_count": len(bars),
        "cache_path": path,
        "source": source,
        "owner_id": resolved_owner_id,
        "gateway_bypassed": skip_gateway_for_owner,
        "server_cache_bypassed": bool(parsed.force_refresh),
        "analog_cache_warming": analog_cache_warming,
        "merged_from_server_cache": bool(merge_meta.get("merged")),
        "meta": {
            "saved_at": m.datetime.now(m.timezone.utc).isoformat(),
            "bar_count": len(bars),
            "source": source,
            "repair": repaired_from,
            "merge": merge_meta,
        },
    }


def backtest_kline_cache_status(
    *,
    symbol: str,
    kline: BacktestKline = "1d",
    periods: int = 0,
    days: int = 180,
) -> dict[str, Any]:
    m = _m()
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise m.HTTPException(status_code=400, detail="symbol_required")
    periods = max(0, int(periods))
    days = max(1, min(3650, int(days)))
    path = m._kline_server_cache_path(sym, kline, periods, days)
    bars, meta = m._read_server_kline_cache_file(path)
    incomplete = (
        m._server_kline_calendar_cache_incomplete(sym, kline, days, bars)
        if bars and periods <= 0
        else None
    )
    ok = bool(bars) and (periods <= 0 or len(bars) >= periods) and not incomplete
    return {
        "exists": bool(bars),
        "ready": bool(ok),
        "symbol": sym,
        "kline": str(kline),
        "periods": periods,
        "days": days,
        "bar_count": len(bars) if bars else 0,
        "cache_path": path,
        "meta": meta,
        "incomplete": incomplete,
    }


def backtest_kline_cache_delete(
    *,
    symbol: str,
    kline: BacktestKline = "1d",
    periods: int = 0,
    days: int = 180,
) -> dict[str, Any]:
    m = _m()
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise m.HTTPException(status_code=400, detail="symbol_required")
    periods = max(0, int(periods))
    days = max(1, min(3650, int(days)))
    path = m._kline_server_cache_path(sym, kline, periods, days)
    base = m.os.path.abspath(m.KLINE_SERVER_CACHE_DIR)
    abspath = m.os.path.abspath(path)
    if not abspath.startswith(base + m.os.sep) and abspath != base:
        raise m.HTTPException(status_code=400, detail="invalid_cache_path")
    removed = False
    try:
        if m.os.path.isfile(path):
            m.os.remove(path)
            removed = True
        binary_path = m.disk_cache_binary_path(path)
        if m.os.path.isfile(binary_path):
            m.os.remove(binary_path)
            removed = True
    except OSError:
        pass
    return {"ok": True, "removed": removed, "cache_path": path}


def _is_trade_gateway_success(payload: Any, *, required_keys: tuple[str, ...] = ()) -> bool:
    if not isinstance(payload, dict):
        return False
    if required_keys and not all(k in payload for k in required_keys):
        return False
    if payload.get("ok") is False:
        return False
    return True


def _owner_headers(owner_id: str | None) -> dict[str, str] | None:
    owner = _normalize_owner_id(owner_id)
    return {"X-MT-Local-Owner": owner} if owner else None


def _raise_broker_connect_http_error(m: Any, err: Exception | str) -> None:
    raise m.HTTPException(status_code=503, detail=_broker_connect_error_detail(err))


def _should_retry_broker_connect_error(err: Exception | str) -> bool:
    text = str(err or "").lower()
    return "breaker_open" not in text and "connect_in_progress" not in text


def _with_trade_context_retry(
    operation_name: str,
    *,
    account_id: str | None,
    owner_id: str | None,
    fn: Any,
) -> Any:
    m = _m()
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            return fn()
        except Exception as e:
            last_err = e
            if not m._is_longport_connect_error(e):
                raise
            if not _should_retry_broker_connect_error(e):
                break
            if attempt >= 1:
                try:
                    m.ACCOUNT_REGISTRY.mark_broker_connect_error(e, account_id=account_id, owner_id=owner_id)
                except Exception:
                    pass
                break
            try:
                # ponytail: stale broker sockets recover faster if we clear them before opening the breaker.
                m.reset_contexts(account_id=account_id, owner_id=owner_id)
            except Exception:
                pass
    _raise_broker_connect_http_error(m, last_err or RuntimeError(f"{operation_name}_failed"))


def trade_account(account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    gw = m._gateway_get_json(
        "/trade/account",
        {"account_id": account_id} if account_id else None,
        headers=_owner_headers(owner_id),
    )
    if _is_trade_gateway_success(gw, required_keys=("net_assets", "buy_power", "currency")):
        return gw
    def _load() -> dict[str, Any]:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        bl = m.broker_get_account_balance(tctx)
        if not bl:
            raise m.HTTPException(status_code=400, detail="账户信息为空")
        b = bl[0]
        return {"net_assets": float(b.net_assets), "buy_power": float(b.buy_power), "cash": float(getattr(b, "cash", b.buy_power)), "currency": str(b.currency)}

    return _with_trade_context_retry("trade_account", account_id=account_id, owner_id=owner_id, fn=_load)
    _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
    bl = m.broker_get_account_balance(tctx)
    if not bl:
        raise m.HTTPException(status_code=400, detail="账户信息为空")
    b = bl[0]
    return {"net_assets": float(b.net_assets), "buy_power": float(b.buy_power), "currency": str(b.currency)}


def options_expiries(symbol: str, account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    qctx, _ = m.ensure_contexts(account_id, owner_id=owner_id)
    try:
        out = m.fetch_option_expiries(qctx, symbol)
    except Exception as primary_error:
        try:
            from api.services.global_market_fallback import get_global_longbridge_quote_context

            info = get_global_longbridge_quote_context(owner_id)
        except Exception:
            info = None
        if info is None or info.quote_ctx is qctx:
            raise primary_error
        out = m.fetch_option_expiries(info.quote_ctx, symbol)
        if isinstance(out, dict):
            out = dict(out)
            out["source"] = "longbridge_global_option_chain_fallback"
            out["market_data_fallback"] = True
        return out
    expiries = out.get("expiries") if isinstance(out, dict) else None
    if isinstance(expiries, list) and expiries:
        return out
    try:
        from api.services.global_market_fallback import get_global_longbridge_quote_context

        info = get_global_longbridge_quote_context(owner_id)
    except Exception:
        info = None
    if info is not None and info.quote_ctx is not qctx:
        try:
            fallback = m.fetch_option_expiries(info.quote_ctx, symbol)
            if isinstance(fallback, dict):
                fallback = dict(fallback)
                fallback["source"] = "longbridge_global_option_chain_fallback"
                fallback["market_data_fallback"] = True
                return fallback
        except Exception:
            pass
    return out


def options_depth(symbol: str, account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    from mcp_server.options_service import fetch_option_full_depth

    m = _m()
    sym = str(symbol or "").strip().upper()
    qctx, _ = m.ensure_contexts(account_id, owner_id=owner_id)
    snapshot = fetch_option_full_depth(
        qctx,
        sym,
        market_data_fallback_owner_id=owner_id,
    )
    return {"symbol": sym, **snapshot}


def options_chain(
    *,
    symbol: str,
    account_id: str | None = None,
    owner_id: str | None = None,
    expiry_date: str | None = None,
    min_strike: float | None = None,
    max_strike: float | None = None,
    standard_only: bool = False,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    m = _m()
    qctx, _ = m.ensure_contexts(account_id, owner_id=owner_id)
    return m.fetch_option_chain(
        quote_ctx=qctx,
        symbol=symbol,
        expiry_date=expiry_date,
        min_strike=min_strike,
        max_strike=max_strike,
        standard_only=standard_only,
        limit=limit,
        offset=offset,
        market_data_fallback_owner_id=owner_id,
    )


def options_fee_estimate(body: dict[str, Any]) -> dict[str, Any]:
    m = _m()
    parsed = OptionOrderBody.model_validate(body if isinstance(body, dict) else {})
    legs = build_option_legs_or_400(body=parsed, build_order_legs=m.build_order_legs)
    estimate = m.estimate_option_fee_for_legs(legs)
    return {"estimate": estimate}


def options_order(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    request_body = body if isinstance(body, dict) else {}
    parsed = OptionOrderBody.model_validate(request_body)
    m._ensure_l3_confirmation(parsed.confirmation_token, owner_id=owner_id)
    qctx, tctx = m.ensure_contexts(parsed.account_id, owner_id=owner_id)
    bl = m.broker_get_account_balance(tctx)
    b = bl[0] if bl else None
    available_cash = float(b.buy_power) if b else 0.0
    legs = build_option_legs_or_400(body=parsed, build_order_legs=m.build_order_legs)
    has_buy_leg = any(str((leg.get("side") if isinstance(leg, dict) else getattr(leg, "side", "")) or "").strip().lower() == "buy" for leg in legs)
    purpose = str(parsed.order_purpose or request_body.get("order_purpose") or "manual").strip().lower()
    if has_buy_leg and purpose != "exit":
        from api.services.runtime_monitor_service import entry_risk_check, record_risk_block

        monitor = entry_risk_check(
            owner_id=owner_id,
            instance=str(parsed.instance or request_body.get("instance") or "0dte"),
        )
        if monitor.get("monitor_present") and not bool(monitor.get("open_entries_allowed", True)):
            reasons = [str(item) for item in monitor.get("reasons") or []]
            reason = reasons[0] if reasons else "runtime_risk_block"
            record_risk_block(owner_id=owner_id, instance=str(parsed.instance or request_body.get("instance") or "0dte"), reason=reason, symbol=parsed.symbol)
            raise m.HTTPException(
                status_code=409,
                detail={
                    "error": "runtime_entry_blocked",
                    "message": "运行监控已阻止新的开仓；已有持仓的平仓流程仍可继续。",
                    "reasons": reasons,
                    "runtime_state": monitor.get("state"),
                },
            )
    positions_result = m.svc_get_option_positions(tctx, qctx)
    positions = positions_result.get("positions") if isinstance(positions_result, dict) else []
    sell_guard = validate_option_sell_covered(
        legs=legs,
        positions=[x for x in (positions or []) if isinstance(x, dict)] if isinstance(positions, list) else [],
        allow_opening_short_options=is_opening_short_options_allowed(body if isinstance(body, dict) else {}),
    )
    if sell_guard.get("blocked"):
        raise m.HTTPException(
            status_code=400,
            detail={
                "error": "option_sell_uncovered",
                "message": "Option sell order blocked because broker position is insufficient; refusing to open short options.",
                "guard": sell_guard,
            },
        )
    submit_result = m.submit_option_order_with_risk(
        trade_ctx=tctx,
        legs=legs,
        available_cash=available_cash,
        max_loss_threshold=parsed.max_loss_threshold,
        max_capital_usage=parsed.max_capital_usage,
    )
    return build_option_submit_response(submit_result)


def options_orders(
    status: str = "all",
    account_id: str | None = None,
    owner_id: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    purpose: str = "safety",
) -> dict[str, Any]:
    from api.services.order_query_service import ORDER_QUERY_META, order_query_policy
    m = _m()
    _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
    with order_query_policy(purpose):
        result = m.svc_get_option_orders(tctx, status=status, from_date=start_date, to_date=end_date)
        meta = ORDER_QUERY_META.get()
        return {**result, "order_query": meta} if meta else result


def options_positions(account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    qctx, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
    return m.svc_get_option_positions(tctx, qctx)


def options_pnl_calendar(
    *,
    from_date: str,
    to_date: str,
    tz: str = "America/New_York",
    symbol: str | None = None,
    summary_only: bool = False,
    refresh_recent_days: int = 0,
    account_id: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    tctx = None
    broker_error_detail: dict[str, Any] | None = None
    account_context: dict[str, str] = {}
    owner = _normalize_owner_id(owner_id)
    if owner:
        account_context["owner_id"] = owner
    if account_id:
        account_context["account_id"] = str(account_id).strip()
    try:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        try:
            rec = m.ACCOUNT_REGISTRY.get_account_record(account_id, owner_id=owner_id)
            account_context["account_id"] = str(getattr(rec, "account_id", "") or account_context.get("account_id") or "").strip()
            account_context["broker_provider"] = str(getattr(rec, "broker_provider", "") or "").strip().lower()
            if not account_context.get("owner_id"):
                account_context["owner_id"] = str(getattr(rec, "owner_id", "") or "").strip().lower()
        except Exception:
            pass
    except Exception as e:
        if not m._is_longport_connect_error(e):
            raise
        broker_error_detail = _broker_connect_error_detail(e, account_id=account_id, owner_id=owner_id)
    result = m.svc_get_option_pnl_calendar(
        tctx,
        from_date=str(from_date).strip(),
        to_date=str(to_date).strip(),
        tz_name=str(tz or "America/New_York").strip() or "America/New_York",
        symbol_query=str(symbol or "").strip() or None,
        summary_only=bool(summary_only),
        refresh_recent_days=max(0, min(14, int(refresh_recent_days or 0))),
        owner_id=owner_id,
        account_context={k: v for k, v in account_context.items() if v},
    )
    if broker_error_detail and isinstance(result, dict):
        debug = result.setdefault("debug", {})
        if isinstance(debug, dict):
            debug["broker_connect_unavailable"] = True
            debug["broker_connect_error"] = broker_error_detail
    return result


def _parse_option_expiry_iso(expiry_raw: str) -> datetime:
    s = str(expiry_raw or "").strip()
    if not s:
        raise ValueError("expiry 不能为空")
    if s.endswith("Z"):
        s = s[:-1]
    if "T" in s or (len(s) > 10 and s[10] in " T"):
        dt = datetime.fromisoformat(s.replace(" ", "T"))
        return dt.replace(tzinfo=None) if dt.tzinfo else dt
    return datetime.combine(date.fromisoformat(s[:10]), datetime.min.time())


def options_synthetic_path(body: dict[str, Any]) -> dict[str, Any]:
    from mcp_server.synthetic_option_pricing import (
        build_synthetic_option_path,
        periods_per_year_for_kline,
        synthetic_path_to_dict_rows,
        synthetic_vertical_spread_path,
    )

    m = _m()
    parsed = SyntheticOptionPathBody.model_validate(body if isinstance(body, dict) else {})
    sym = str(parsed.symbol or "").strip().upper()
    bars = m._resolve_bars_for_backtest_compare(
        sym,
        parsed.periods,
        parsed.days,
        parsed.kline,
        None,
        use_server_kline_cache=bool(parsed.use_server_kline_cache),
    )
    exp = _parse_option_expiry_iso(parsed.expiry)
    ppy = periods_per_year_for_kline(parsed.kline)
    common: dict[str, Any] = {
        "expiry": exp,
        "right": parsed.right,
        "rate": parsed.rate,
        "div_yield": parsed.div_yield,
        "vol_window": parsed.vol_window,
        "periods_per_year": ppy,
        "kline": parsed.kline,
        "min_sigma": parsed.min_sigma,
        "spot_source": parsed.spot_source,
    }
    if parsed.structure == "single":
        path = build_synthetic_option_path(bars, strike=float(parsed.strike or 0), **common)
        rows: list[dict[str, Any]] = synthetic_path_to_dict_rows(path)
    else:
        rows = synthetic_vertical_spread_path(
            bars,
            long_strike=float(parsed.long_strike or 0),
            short_strike=float(parsed.short_strike or 0),
            **common,
        )
    total = len(rows)
    cap = int(parsed.max_rows)
    truncated = total > cap
    if truncated:
        rows = rows[-cap:]
    return {
        "symbol": sym,
        "kline": parsed.kline,
        "periods": parsed.periods,
        "days": parsed.days,
        "structure": parsed.structure,
        "bar_count_total": total,
        "rows_returned": len(rows),
        "truncated": truncated,
        "model": "black_scholes_european_rolling_hv",
        "disclaimer": "理论价路径，非期权历史成交；未建模 IV 曲面、价差与滑点。",
        "rows": rows,
    }


def qqq_0dte_backtest(body: dict[str, Any]) -> dict[str, Any]:
    m = _m()
    from mcp_server.strategy_qqq_0dte.backtest import run_qqq_0dte_backtest
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

    parsed = Qqq0dteBacktestBody.model_validate(body if isinstance(body, dict) else {})
    sym = str(parsed.symbol or "").strip().upper()
    bars_raw = m._resolve_bars_for_backtest_compare(
        sym,
        parsed.periods,
        parsed.days,
        parsed.kline,
        None,
        use_server_kline_cache=bool(parsed.use_server_kline_cache),
    )
    cfg = Qqq0dteConfig.from_dict(parsed.strategy_config if isinstance(parsed.strategy_config, dict) else {})
    cfg.symbol = sym
    bar_count_total = len(bars_raw)
    if bool(parsed.rth_only):
        bars, bar_count_rth, bar_count_non_rth = _filter_rth_bars_for_qqq_0dte(list(bars_raw), cfg)
    else:
        bars = list(bars_raw)
        bar_count_rth = sum(
            1
            for b in bars
            if isinstance(getattr(b, "date", None), datetime)
            and _is_rth_bar(
                b.date,
                tz_name=cfg.assume_bars_timezone,
                open_hour=cfg.rth_open_hour,
                open_minute=cfg.rth_open_minute,
                close_hour=cfg.rth_close_hour,
                close_minute=cfg.rth_close_minute,
            )
        )
        bar_count_non_rth = len(bars) - bar_count_rth
    result = run_qqq_0dte_backtest(bars, cfg)
    result["rth_only"] = bool(parsed.rth_only)
    result["bar_count_total"] = int(bar_count_total)
    result["bar_count_rth"] = int(bar_count_rth)
    result["bar_count_non_rth"] = int(bar_count_non_rth)

    result["snapshot"] = {"saved": False}
    if bool(parsed.save_snapshot):
        from mcp_server.strategy_qqq_0dte.snapshot_store import append_backtest_snapshot

        st = result.get("stats") if isinstance(result.get("stats"), dict) else {}
        metrics = {
            "realized_pnl": result.get("realized_pnl"),
            "total_fee": result.get("total_fee"),
            "bar_count": result.get("bar_count"),
            "open_events": result.get("open_events"),
            "close_events": result.get("close_events"),
            "closed_trades": st.get("closed_trades"),
            "wins": st.get("wins"),
            "losses": st.get("losses"),
            "win_rate_pct": st.get("win_rate_pct"),
            "return_pct": result.get("return_pct"),
            "open_premium_debit_usd": result.get("open_premium_debit_usd"),
        }
        snap = append_backtest_snapshot(
            request_meta={
                "symbol": sym,
                "days": int(parsed.days),
                "periods": int(parsed.periods),
                "kline": str(parsed.kline),
                "use_server_kline_cache": bool(parsed.use_server_kline_cache),
                "rth_only": bool(parsed.rth_only),
            },
            strategy_config=result.get("config") if isinstance(result.get("config"), dict) else {},
            metrics=metrics,
        )
        result["snapshot"] = {
            "saved": True,
            "id": snap.get("id"),
            "created_at": snap.get("created_at"),
        }

    return result


def qqq_0dte_matrix(body: dict[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException

    m = _m()
    from mcp_server.strategy_qqq_0dte.matrix_runner import grid_combination_count, run_parameter_matrix

    parsed = Qqq0dteMatrixBody.model_validate(body if isinstance(body, dict) else {})
    grid = parsed.grid
    for k, vals in grid.items():
        if not isinstance(vals, list) or len(vals) == 0:
            raise HTTPException(status_code=400, detail=f"grid[{k!r}] 必须为非空列表")

    ncomb = grid_combination_count(grid)
    if ncomb == 0:
        raise HTTPException(status_code=400, detail="网格组合数为 0")
    max_c = int(parsed.max_combinations)
    if ncomb > max_c:
        raise HTTPException(
            status_code=400,
            detail=f"组合数 {ncomb} 超过上限 {max_c}，请缩小 grid 或提高 max_combinations（≤10000）",
        )

    sym = str(parsed.symbol or "").strip().upper()
    bars_raw = m._resolve_bars_for_backtest_compare(
        sym,
        parsed.periods,
        parsed.days,
        parsed.kline,
        None,
        use_server_kline_cache=bool(parsed.use_server_kline_cache),
    )
    base = dict(parsed.strategy_config) if isinstance(parsed.strategy_config, dict) else {}
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

    cfg_base = Qqq0dteConfig.from_dict(base)
    cfg_base.symbol = sym
    bar_count_total = len(bars_raw)
    if bool(parsed.rth_only):
        bars, bar_count_rth, bar_count_non_rth = _filter_rth_bars_for_qqq_0dte(list(bars_raw), cfg_base)
    else:
        bars = list(bars_raw)
        bar_count_rth = sum(
            1
            for b in bars
            if isinstance(getattr(b, "date", None), datetime)
            and _is_rth_bar(
                b.date,
                tz_name=cfg_base.assume_bars_timezone,
                open_hour=cfg_base.rth_open_hour,
                open_minute=cfg_base.rth_open_minute,
                close_hour=cfg_base.rth_close_hour,
                close_minute=cfg_base.rth_close_minute,
            )
        )
        bar_count_non_rth = len(bars) - bar_count_rth
    grid_norm = {str(k): list(vals) for k, vals in grid.items()}
    rows = run_parameter_matrix(
        list(bars),
        base_strategy_config=base,
        grid=grid_norm,
        symbol=sym,
        suppress_logs=bool(parsed.suppress_logs),
    )

    sort_key = str(parsed.sort_by)
    if sort_key == "return_pct":

        def _rk(r: dict[str, Any]) -> tuple[bool, float, float]:
            rp = r.get("return_pct")
            pnl = float(r.get("realized_pnl") or 0.0)
            if rp is None:
                return (False, -1e18, pnl)
            return (True, float(rp), pnl)

        rows.sort(key=_rk, reverse=True)
    else:
        rows.sort(key=lambda r: float(r.get("realized_pnl") or 0.0), reverse=True)

    top_n = int(parsed.top_n)
    return {
        "symbol": sym,
        "days": int(parsed.days),
        "periods": int(parsed.periods),
        "kline": str(parsed.kline),
        "rth_only": bool(parsed.rth_only),
        "bar_count_total": int(bar_count_total),
        "bar_count_rth": int(bar_count_rth),
        "bar_count_non_rth": int(bar_count_non_rth),
        "bar_count_first": int(rows[0]["bar_count"]) if rows else 0,
        "combinations_run": ncomb,
        "sort_by": sort_key,
        "top": rows[:top_n],
        "disclaimer": "样本内网格易过拟合；回测为合成期权价，排名仅供参考。",
    }


def _qqq_live_worker_data_subdir(instance: str) -> str:
    return "qqq_1dte" if instance == "1dte" else "qqq_0dte"


def qqq_live_worker_default_config(instance: str = "0dte") -> dict[str, Any]:
    """与 api/qqq_0dte_live_worker 读取的 JSON 结构一致；用于缺省与 GET 归并。1DTE 默认 expiry_offset_days=1。"""
    out: dict[str, Any] = {
        "api_base_url": "http://127.0.0.1:8010",
        "account_id": None,
        "symbol": "QQQ.US",
        "stock_options_mode": bool(instance == "1dte"),
        "stock_pool": ["QQQ.US"] if instance == "1dte" else [],
        "history_days": 2,
        "kline": "1m",
        "poll_seconds": 30,
        "trade_bar_freshness_seconds": 90,
        "quote_collector_db_path": None,
        "entry_data_quality_guard": {
            "enabled": True,
            "block_degraded": True,
            "max_age_seconds": 180,
            "min_chain_contracts": 4,
        },
        "skip_historical_bars_on_startup": True,
        "restore_open_positions_on_startup": True,
        # Passive baseline shadow keeps a journal even before a Lab candidate
        # is validated and armed. It never reaches contract resolution or OMS.
        "shadow_baseline_enabled": True,
        "dry_run": True,
        "confirmation_token": None,
        "expiry_date": None,
        "expiry_offset_days": 1 if instance == "1dte" else 0,
        "kline_wall_clock_timezone": "Asia/Shanghai",
        "resolve": {"strike_window": 5.0, "standard_only": False, "max_strike_diff": 1.5},
        "strategy_config": {
            # 1DTE uses the same conservative flow veto as the live worker;
            # 0DTE keeps the legacy observation-only default below.
            "option_flow_signal_filter_enabled": bool(instance == "1dte"),
        } if instance == "1dte" else {},
    }
    if instance == "1dte":
        out["intraday_safety"] = {
            "enabled": True,
            "max_bid_ask_spread_pct": 0.18,
            "min_bid": 0.01,
            "min_ask": 0.01,
            "min_mid": 0.03,
            "min_volume": 0,
            "min_open_interest": 0,
            "require_bid": True,
            "latest_entry_hhmm_et": "15:00",
            "block_entry_when_unmanaged_positions": True,
            "block_market_order": True,
            "post_entry_check_delay_seconds": 1.0,
            "cancel_open_entry_orders_after_submit": True,
            "cancel_active_orders_at_force_close": True,
        }
    return out


def qqq_0dte_live_worker_default_config() -> dict[str, Any]:
    return qqq_live_worker_default_config("0dte")


def _qqq_live_worker_config_path(instance: str, owner_id: str | None = None) -> str:
    m = _m()
    sub = _qqq_live_worker_data_subdir(instance)
    owner = _normalize_owner_id(owner_id)
    if owner:
        return _owner_data_dir(owner, sub, "live_worker_config.json")
    return os.path.join(m.ROOT, "data", sub, "live_worker_config.json")


def qqq_live_worker_config_get(instance: str, owner_id: str | None = None) -> dict[str, Any]:
    sub = _qqq_live_worker_data_subdir(instance)
    path = _qqq_live_worker_config_path(instance, owner_id)
    legacy_path = os.path.join(_m().ROOT, "data", sub, "live_worker_config.json")
    base = qqq_live_worker_default_config(instance)
    if _normalize_owner_id(owner_id):
        base = _stamp_config_owner_context(base, owner_id)
    if _normalize_owner_id(owner_id) and not os.path.isfile(path) and os.path.isfile(legacy_path):
        disk = _read_json_path(legacy_path)
        if _legacy_config_matches_owner_context(disk, owner_id):
            disk = _stamp_config_owner_context(disk, owner_id)
            _write_json_path(path, disk)
    if not os.path.isfile(path):
        return dict(base)
    try:
        with open(path, "r", encoding="utf-8") as f:
            disk = json.load(f)
        if not isinstance(disk, dict):
            return dict(base)
        merged = dict(base)
        merged.update({k: v for k, v in disk.items() if k not in {"resolve", "strategy_config"}})
        if isinstance(disk.get("resolve"), dict):
            r0 = dict(base["resolve"])
            r0.update(disk["resolve"])
            merged["resolve"] = r0
        if isinstance(disk.get("strategy_config"), dict):
            merged["strategy_config"] = disk["strategy_config"]
        else:
            merged["strategy_config"] = {}
        return _stamp_config_owner_context(merged, owner_id) if _normalize_owner_id(owner_id) else merged
    except Exception:
        return dict(base)


def qqq_0dte_live_worker_config_get(owner_id: str | None = None) -> dict[str, Any]:
    return qqq_live_worker_config_get("0dte", owner_id=owner_id)


def qqq_1dte_live_worker_config_get(owner_id: str | None = None) -> dict[str, Any]:
    return qqq_live_worker_config_get("1dte", owner_id=owner_id)


def qqq_live_worker_config_put(instance: str, body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    path = _qqq_live_worker_config_path(instance, owner_id)
    cur = qqq_live_worker_config_get(instance, owner_id=owner_id)
    if not isinstance(body, dict):
        body = {}
    for k, v in body.items():
        if k == "strategy_config":
            if isinstance(v, dict):
                cur["strategy_config"] = v
            continue
        if k == "resolve":
            if isinstance(v, dict):
                r = dict(cur.get("resolve") or {})
                r.update(v)
                cur["resolve"] = r
            continue
        if k == "intraday_safety":
            if isinstance(v, dict):
                r = dict(cur.get("intraday_safety") or {})
                r.update(v)
                cur["intraday_safety"] = r
            continue
        if k == "expiry_offset_days":
            try:
                cur["expiry_offset_days"] = int(v)
            except Exception:
                cur["expiry_offset_days"] = int(qqq_live_worker_default_config(instance)["expiry_offset_days"])
            continue
        if k in {"confirmation_token", "expiry_date"} and (v == "" or v is None):
            cur[k] = None
            continue
        cur[k] = v
    if not isinstance(cur.get("strategy_config"), dict):
        cur["strategy_config"] = {}
    if not isinstance(cur.get("resolve"), dict):
        cur["resolve"] = dict(qqq_live_worker_default_config(instance)["resolve"])
    if instance == "1dte" and not isinstance(cur.get("intraday_safety"), dict):
        cur["intraday_safety"] = dict(qqq_live_worker_default_config(instance).get("intraday_safety") or {})
    cur = _stamp_config_owner_context(cur, owner_id) if _normalize_owner_id(owner_id) else cur
    _write_json_path(path, cur)
    return {"ok": True, "config": cur}


def qqq_0dte_live_worker_config_put(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    return qqq_live_worker_config_put("0dte", body if isinstance(body, dict) else {}, owner_id=owner_id)


def qqq_1dte_live_worker_config_put(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    return qqq_live_worker_config_put("1dte", body if isinstance(body, dict) else {}, owner_id=owner_id)


def qqq_live_worker_manual_review_lock_clear(
    instance: str,
    body: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    if not isinstance(body, dict) or body.get("confirmed") is not True:
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_lock_clear_confirmation_required",
            "message": "必须明确确认已完成券商订单和持仓复核后才能解除锁定",
        }
    sub = _qqq_live_worker_data_subdir(instance)
    legacy_path = os.path.join(m.ROOT, "data", sub, "live_worker_manual_review_lock.json")
    # Registry-launched workers write safety locks inside their instance
    # directory. Resolve that artifact first so a clear request verifies and
    # removes the lock that is actually blocking the active worker.
    # Resolve the latest persisted instance artifact, including a stopped
    # instance.  The lock is historical safety state and may outlive the
    # process that created it.
    path = _owner_worker_artifact_path(
        m,
        f"qqq_{instance}",
        "manual_review_lock",
        legacy_path,
        owner_id,
    )
    context: dict[str, str] = {}
    if str(owner_id or "").strip():
        try:
            context = m._qqq_live_status_account_context(instance, owner_id)
        except Exception:
            context = {"owner_id": str(owner_id or "").strip().lower()}
    previous: dict[str, Any] | None = None
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            previous = loaded if isinstance(loaded, dict) else None
        except Exception:
            previous = None
    if previous is None:
        return {
            "ok": True,
            "cleared": False,
            "error": "manual_review_lock_not_found",
            "message": "当前没有找到人工复核锁定",
            "context": context or None,
            "path": path,
        }
    if previous and context:
        try:
            matches_context = bool(m._manual_review_lock_matches_context(previous, context))
        except Exception:
            matches_context = False
        if not matches_context:
            return {
                "ok": False,
                "cleared": False,
                "error": "manual_review_lock_context_mismatch",
                "previous": previous,
                "context": context,
                "path": path,
            }

    def _status_key(value: Any) -> str:
        return str(value or "").strip().rsplit(".", 1)[-1].replace("_", "").replace(" ", "").lower()

    def _row_number(row: dict[str, Any], *names: str) -> float:
        for name in names:
            value = row.get(name)
            if value not in (None, ""):
                try:
                    return float(value)
                except (TypeError, ValueError):
                    continue
        return 0.0

    def _symbol(value: Any) -> str:
        return str(value or "").strip().upper()

    raw_order_ids = [
        str(value).strip()
        for value in (previous.get("order_ids") if isinstance(previous.get("order_ids"), list) else [])
        if str(value).strip()
    ]
    # `inferred:*` values are internal position-reconciliation IDs, not broker
    # order IDs. Old lock files may contain them, so exclude them from the
    # broker terminal-state check while retaining them in verification output.
    ignored_internal_order_ids = sorted(value for value in raw_order_ids if value.lower().startswith("inferred:"))
    expected_order_ids = {value for value in raw_order_ids if not value.lower().startswith("inferred:")}
    expected_symbols = {
        _symbol(value)
        for value in (previous.get("expected_symbols") if isinstance(previous.get("expected_symbols"), list) else [])
        if _symbol(value)
    }
    if not expected_order_ids or not expected_symbols:
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_lock_missing_verification_context",
            "message": "锁定记录缺少订单号或合约信息，无法安全核验",
            "previous": previous,
            "ignored_internal_order_ids": ignored_internal_order_ids,
            "context": context or None,
            "path": path,
        }

    account_id = str((context or {}).get("account_id") or "").strip() or None
    now_et = datetime.now(ZoneInfo("America/New_York"))
    created_at = str(previous.get("created_at") or "")[:10]
    try:
        start_date = date.fromisoformat(created_at).isoformat()
    except ValueError:
        start_date = now_et.date().isoformat()
    end_date = now_et.date().isoformat()

    try:
        orders_result = options_orders(
            status="all",
            account_id=account_id,
            owner_id=owner_id,
            start_date=start_date,
            end_date=end_date,
        )
    except Exception as exc:
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_order_query_failed",
            "message": f"券商订单查询失败，未解除锁定：{exc}",
            "verification": {"stage": "orders", "start_date": start_date, "end_date": end_date},
            "previous": previous,
            "context": context or None,
            "path": path,
        }

    order_rows = orders_result.get("orders") if isinstance(orders_result, dict) else None
    if not isinstance(order_rows, list):
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_order_query_invalid",
            "message": "券商订单查询返回格式无效，未解除锁定",
            "verification": {"stage": "orders", "response": orders_result},
            "previous": previous,
            "context": context or None,
            "path": path,
        }

    orders_by_id = {
        str(row.get("order_id") or "").strip(): row
        for row in order_rows
        if isinstance(row, dict) and str(row.get("order_id") or "").strip()
    }
    missing_order_ids = sorted(expected_order_ids - set(orders_by_id))
    order_checks: list[dict[str, Any]] = []
    non_terminal: list[dict[str, Any]] = []
    for order_id in sorted(expected_order_ids):
        row = orders_by_id.get(order_id)
        if row is None:
            continue
        key = _status_key(row.get("status"))
        filled_qty = _row_number(row, "filled_quantity", "filled_qty", "executed_quantity")
        if key in {"filled", "fullyfilled", "done"}:
            state = "filled"
        elif key in {"canceled", "cancelled", "rejected", "failed", "expired", "withdrawn"}:
            state = "cancelled_or_rejected"
        elif key in {"partialfilled", "partiallyfilled"} or filled_qty > 0:
            state = "partial_or_active"
        elif key in {"new", "waittonew", "confirmed", "submitted", "pending", "replaced"}:
            state = "active_or_pending"
        else:
            state = "unknown"
        check = {
            "order_id": order_id,
            "symbol": _symbol(row.get("symbol")),
            "status": str(row.get("status") or ""),
            "filled_quantity": filled_qty,
            "state": state,
        }
        order_checks.append(check)
        if state not in {"filled", "cancelled_or_rejected"}:
            non_terminal.append(check)

    if missing_order_ids or non_terminal:
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_order_not_terminal",
            "message": "仍有订单未进入可确认的终态，未解除锁定",
            "verification": {
                "stage": "orders",
                "start_date": start_date,
                "end_date": end_date,
                "missing_order_ids": missing_order_ids,
                "ignored_internal_order_ids": ignored_internal_order_ids,
                "orders": order_checks,
            },
            "previous": previous,
            "context": context or None,
            "path": path,
        }

    try:
        positions_result = options_positions(account_id=account_id, owner_id=owner_id)
    except Exception as exc:
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_position_query_failed",
            "message": f"券商持仓查询失败，未解除锁定：{exc}",
            "verification": {"stage": "positions", "orders": order_checks},
            "previous": previous,
            "context": context or None,
            "path": path,
        }

    position_rows = positions_result.get("positions") if isinstance(positions_result, dict) else None
    if not isinstance(position_rows, list):
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_position_query_invalid",
            "message": "券商持仓查询返回格式无效，未解除锁定",
            "verification": {"stage": "positions", "orders": order_checks, "response": positions_result},
            "previous": previous,
            "context": context or None,
            "path": path,
        }

    residual_positions = [
        {
            "symbol": _symbol(row.get("symbol")),
            "quantity": _row_number(row, "quantity", "qty", "available_quantity"),
        }
        for row in position_rows
        if isinstance(row, dict)
        and _symbol(row.get("symbol")) in expected_symbols
        and _row_number(row, "quantity", "qty", "available_quantity") > 0
    ]
    verification = {
        "stage": "complete",
        "start_date": start_date,
        "end_date": end_date,
        "orders": order_checks,
        "ignored_internal_order_ids": ignored_internal_order_ids,
        "residual_positions": residual_positions,
    }
    if residual_positions:
        return {
            "ok": False,
            "cleared": False,
            "error": "manual_review_residual_position",
            "message": "相关期权仍有券商持仓，未解除锁定",
            "verification": verification,
            "previous": previous,
            "context": context or None,
            "path": path,
        }

    cleared = False
    try:
        if os.path.isfile(path):
            os.remove(path)
            cleared = True
    except Exception as e:
        raise _m().HTTPException(status_code=500, detail={"error": "manual_review_lock_clear_failed", "message": str(e)})
    note = str(body.get("note") or "").strip()
    lifecycle_legacy_path = os.path.join(m.ROOT, "data", sub, "live_worker_order_lifecycle.jsonl")
    lifecycle_path = _owner_worker_artifact_path(
        m,
        f"qqq_{instance}",
        "order_lifecycle",
        lifecycle_legacy_path,
        owner_id,
    )
    # A lifecycle file is created by this operation, so an active instance
    # resolver may legitimately return a not-yet-existing path. Prefer that
    # path over the legacy fallback while retaining stale-instance lookup.
    resolver = getattr(m, "_worker_instance_artifact", None)
    if callable(resolver):
        try:
            resolved_lifecycle = str(
                resolver(
                    f"qqq_{instance}",
                    "order_lifecycle",
                    lifecycle_path,
                    owner_id=owner_id,
                )
                or lifecycle_path
            )
            if resolved_lifecycle:
                lifecycle_path = resolved_lifecycle
        except Exception:
            pass
    try:
        with open(lifecycle_path, "a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "at": datetime.now(timezone.utc).isoformat(),
                        "event": "manual_review_lock_cleared",
                        "state": "cleared",
                        "reason": str(previous.get("reason") or "manual_review_required"),
                        "order_ids": sorted(expected_order_ids),
                        "expected_symbols": sorted(expected_symbols),
                        "verification": verification,
                        "note": note or None,
                        **(context or {}),
                    },
                    ensure_ascii=False,
                    default=str,
                )
                + "\n"
            )
    except Exception:
        pass
    return {
        "ok": True,
        "cleared": cleared,
        "previous": previous,
        "context": context or None,
        "note": note or None,
        "cleared_at": datetime.now(timezone.utc).isoformat(),
        "verification": verification,
        "path": path,
    }


def qqq_0dte_live_worker_manual_review_lock_clear(
    body: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return qqq_live_worker_manual_review_lock_clear("0dte", body, owner_id=owner_id)


def qqq_1dte_live_worker_manual_review_lock_clear(
    body: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return qqq_live_worker_manual_review_lock_clear("1dte", body, owner_id=owner_id)


def stock_options_swing_default_config() -> dict[str, Any]:
    return {
        "api_base_url": "http://127.0.0.1:8010",
        "account_id": None,
        "symbol": "QQQ.US",
        "stock_pool": ["QQQ.US", "NVDA.US", "AAPL.US", "MSFT.US", "TSLA.US"],
        "history_days": 260,
        "kline": "1d",
        "poll_seconds": 3600,
        "scan_time_hhmm_et": "10:00",
        "second_scan_time_hhmm_et": "15:30",
        "dry_run": True,
        "auto_submit_orders": False,
        "live_submit_confirmed_at": None,
        "live_submit_confirmed_by": None,
        "confirmation_token": None,
        "contracts": 1,
        "strategy": {
            "strategy_variant": "swing_trend_call",
            "mode": "long_call",
            "trend_fast_ma": 20,
            "trend_slow_ma": 50,
            "long_ma": 200,
            "min_trend_score": 3,
            "min_price_above_slow_ma_pct": 0.0,
            "max_price_above_fast_ma_pct": 0.12,
            "min_dte": 45,
            "target_dte": 90,
            "max_dte": 180,
            "target_delta_min": 0.35,
            "target_delta_max": 0.7,
            "fallback_otm_pct": 0.03,
            "spread_width_pct": 0.05,
            "max_spread_debit": 600.0,
            "min_open_interest": 50,
            "min_option_volume": 1,
            "max_bid_ask_spread_pct": 0.18,
            "take_profit_pct": 0.8,
            "stop_loss_pct": 0.45,
            "dte_exit_days": 21,
            "earnings_blackout_days": 7,
            "trend_exit_below_ma": 50,
            "trend_exit_confirm_bars": 2,
        },
        "managed_positions_only": True,
        "strict_account_ledger_match": True,
        "allow_import_existing_positions": False,
        "skip_existing_broker_positions": True,
        "broker_position_reconcile_grace_seconds": 86400,
        "symbol_blacklist": [],
        "event_blackouts": [],
        "risk": {
            "max_contracts_per_order": 1,
            "max_open_contracts": 10,
            "max_premium_per_order": 800.0,
            "max_premium_per_symbol": 1500.0,
            "max_total_option_premium": 4000.0,
            "max_new_premium_per_day": 1500.0,
        },
    }


def _normalize_qqq_dte_budget_config(value: Any) -> dict[str, Any]:
    """Keep DTE budget settings stable when config is edited through the API."""
    source = value if isinstance(value, dict) else {}
    if isinstance(value, bool):
        enabled = value
    else:
        enabled = str(source.get("enabled", False)).strip().lower() in {"1", "true", "yes", "on"}

    def dte_key(raw_key: Any) -> int | None:
        text = str(raw_key or "").strip().lower()
        if text.endswith("dte"):
            text = text[:-3].strip()
        try:
            parsed = int(text)
        except (TypeError, ValueError):
            return None
        return parsed if 0 <= parsed <= 365 else None

    def numeric_map(raw: Any, *, integer: bool) -> dict[str, int | float]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, int | float] = {}
        for raw_key, raw_value in raw.items():
            key = dte_key(raw_key)
            if key is None:
                continue
            if isinstance(raw_value, dict):
                raw_value = raw_value.get("budget" if integer else "ratio", raw_value.get("value"))
            try:
                number = float(raw_value)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(number) or number < 0:
                continue
            result[str(key)] = max(0, int(number)) if integer else number
        return result

    direct = {key: raw_value for key, raw_value in source.items() if dte_key(key) is not None}
    budgets = numeric_map(source.get("budgets") or source.get("budget") or direct, integer=True)
    ratios = numeric_map(source.get("ratios"), integer=False)
    return {"enabled": enabled, "budgets": budgets, "ratios": ratios}


def _normalize_qqq_strategy_core_manifest_config(value: Any) -> dict[str, Any]:
    """Normalize fixed core and rotating discovery settings for the API."""
    source = value if isinstance(value, dict) else {}
    enabled = str(source.get("enabled", True)).strip().lower() in {"1", "true", "yes", "on"}

    def bounded(name: str, default: int, lower: int, upper: int) -> int:
        try:
            parsed = int(source.get(name, default))
        except (TypeError, ValueError):
            parsed = default
        return max(lower, min(upper, parsed))

    minimum = bounded("min_size", 4, 1, 32)
    maximum = bounded("max_size", 8, minimum, 32)
    size = bounded("size", 6, minimum, maximum)
    discovery_size = bounded("discovery_size", 24, 0, 200)
    rotation_step = bounded("rotation_step", 4, 1, 200)
    by_dte: dict[str, int] = {}
    raw_by_dte = source.get("by_dte") if isinstance(source.get("by_dte"), dict) else {}
    for raw_key, raw_value in raw_by_dte.items():
        text = str(raw_key or "").strip().lower()
        if text.endswith("dte"):
            text = text[:-3].strip()
        try:
            dte = int(text)
        except (TypeError, ValueError):
            continue
        if dte < 0 or dte > 365:
            continue
        if isinstance(raw_value, dict):
            raw_value = raw_value.get("size", raw_value.get("core_size", raw_value.get("value")))
        try:
            value_int = int(raw_value)
        except (TypeError, ValueError):
            continue
        by_dte[str(dte)] = max(minimum, min(maximum, value_int))
    return {
        "enabled": enabled,
        "size": size,
        "min_size": minimum,
        "max_size": maximum,
        "by_dte": by_dte,
        "discovery_size": discovery_size,
        "rotation_step": rotation_step,
    }


def qqq_0dte_quote_collector_default_config() -> dict[str, Any]:
    from api.services.qqq_0dte_quote_store import DEFAULT_DB_PATH

    return {
        "enabled": True,
        "underlying": "QQQ.US",
        "underlyings": [
            {"underlying": "QQQ.US", "enabled": True, "expiry_mode": "selected_dtes", "selected_dtes": [0, 1]},
            {"underlying": "SPY.US", "enabled": True, "expiry_mode": "zero_dte"},
            {"underlying": "SPX.US", "enabled": True, "expiry_mode": "zero_dte"},
            {"underlying": "VIX.US", "enabled": True, "expiry_mode": "nearest"},
            {"underlying": "TSLA.US", "enabled": True, "expiry_mode": "nearest"},
            {"underlying": "NVDA.US", "enabled": True, "expiry_mode": "nearest"},
        ],
        "full_chain": False,
        "strike_window": 15,
        "greeks_risk_free_rate": 0.04,
        "greeks_dividend_yield": 0.005,
        "poll_seconds": 60,
        "chain_refresh_seconds": 600,
        "collect_start_hhmm_et": "09:25",
        "collect_end_hhmm_et": "16:15",
        "include_calls": True,
        "include_puts": True,
        "standard_only": False,
        "fallback_depth": True,
        "option_quote_fallback_enabled": False,
        "depth_fallback_max_symbols_per_poll": 80,
        "depth_fallback_cycle_max_symbols_per_poll": 80,
        "depth_fallback_mode": "tiered",
        "depth_fallback_broad_refresh_seconds": 300,
        "depth_fallback_hot_strike_window": 2,
        "depth_fallback_hot_max_symbols_per_poll": 10,
        "depth_fallback_selected_min_symbols_per_poll": 16,
        "dte_budget": {"enabled": False, "budgets": {}, "ratios": {}},
        "strategy_core_manifest": {
            "enabled": True,
            "size": 6,
            "min_size": 4,
            "max_size": 8,
            "by_dte": {},
            "discovery_size": 24,
            "rotation_step": 4,
        },
        "fresh_quote_depth_refresh_enabled": True,
        "fresh_quote_depth_refresh_max_age_seconds": 60,
        "fresh_quote_depth_refresh_strike_window": 2,
        "fresh_quote_depth_refresh_max_symbols_per_poll": 16,
        "strategy_core_partial_retry_enabled": True,
        "strategy_core_partial_retry_count": 1,
        "strategy_core_partial_retry_backoff_seconds": 0.1,
        "selected_quote_max_age_seconds": 60,
        "selected_quote_min_bid_size": 1,
        "selected_quote_min_ask_size": 1,
        "request_min_interval_seconds": 0.15,
        "request_timeout_seconds": 12,
        "request_max_retries": 2,
        "request_backoff_seconds": 0.5,
        "request_adaptive_throttle_enabled": True,
        "request_adaptive_max_interval_seconds": 2.0,
        "request_adaptive_increase_factor": 2.0,
        "request_adaptive_decay_factor": 0.9,
        "request_adaptive_decay_after_successes": 20,
        "request_adaptive_backoff_seconds": 0.5,
        "request_shared_budget_enabled": True,
        "request_shared_budget_path": os.path.join(_m().ROOT, "data", "option_quotes", "shared_request_budget.sqlite3"),
        "request_shared_budget_interval_seconds": 0.15,
        "request_shared_budget_lock_timeout_seconds": 2.0,
        "request_quota_enabled": True,
        "request_quota_daily_limit": 0,
        "request_cost_per_request": 0.0,
        "request_quota_warn_pct": 0.70,
        "request_quota_degrade_pct": 0.85,
        "request_quota_core_underlyings": ["QQQ.US", "SPY.US"],
        "db_path": DEFAULT_DB_PATH,
        "account_id": None,
        "broker_provider": None,
        # Longbridge option quote timestamps are timezone-less in the current
        # SDK and are broker-side Asia/Shanghai wall-clock values.
        "provider_quote_timezone": "Asia/Shanghai",
    }


def qqq_0dte_quote_collector_config_path(owner_id: str | None = None) -> str:
    m = _m()
    owner = _normalize_owner_id(owner_id)
    if owner:
        return _owner_data_dir(owner, "qqq_0dte_quote_collector", "collector_config.json")
    return os.path.join(m.ROOT, "data", "qqq_0dte_quote_collector", "collector_config.json")


def qqq_0dte_quote_collector_config_get(owner_id: str | None = None) -> dict[str, Any]:
    path = qqq_0dte_quote_collector_config_path(owner_id)
    legacy_path = os.path.join(_m().ROOT, "data", "qqq_0dte_quote_collector", "collector_config.json")
    base = qqq_0dte_quote_collector_default_config()
    data = _read_json_path(path)
    if not data and path != legacy_path:
        data = _read_json_path(legacy_path)
    out = {**base, **(data if isinstance(data, dict) else {})}
    out["dte_budget"] = _normalize_qqq_dte_budget_config(out.get("dte_budget"))
    out["strategy_core_manifest"] = _normalize_qqq_strategy_core_manifest_config(out.get("strategy_core_manifest"))
    # Migrate the legacy single-underlying config without changing its file in place.
    configured = out.get("underlyings")
    if isinstance(data, dict) and "underlyings" not in data and data.get("underlying"):
        configured = None
    if not isinstance(configured, list) or not configured:
        legacy = str(out.get("underlying") or "QQQ.US").strip().upper()
        if "." not in legacy:
            legacy += ".US"
        out["underlyings"] = [{"underlying": legacy, "enabled": True, "expiry_mode": "zero_dte"}]
    owner = _normalize_owner_id(owner_id)
    if owner:
        out["owner_id"] = owner
    return out


def qqq_0dte_quote_collector_config_put(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    cur = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    patch = dict(body if isinstance(body, dict) else {})
    allowed = set(qqq_0dte_quote_collector_default_config()) | {"owner_id"}
    for key in list(patch):
        if key not in allowed:
            patch.pop(key, None)
    next_cfg = {**cur, **patch}
    next_cfg["dte_budget"] = _normalize_qqq_dte_budget_config(next_cfg.get("dte_budget"))
    next_cfg["strategy_core_manifest"] = _normalize_qqq_strategy_core_manifest_config(next_cfg.get("strategy_core_manifest"))
    next_cfg["underlying"] = str(next_cfg.get("underlying") or "QQQ.US").strip().upper()
    if "." not in next_cfg["underlying"]:
        next_cfg["underlying"] += ".US"
    next_cfg["full_chain"] = str(next_cfg.get("full_chain", False)).strip().lower() in {"1", "true", "yes", "on"}
    next_cfg["strike_window"] = max(1, min(100, int(next_cfg.get("strike_window") or 15)))
    try:
        greeks_risk_free_rate = float(next_cfg.get("greeks_risk_free_rate"))
    except (TypeError, ValueError):
        greeks_risk_free_rate = 0.04
    try:
        greeks_dividend_yield = float(next_cfg.get("greeks_dividend_yield"))
    except (TypeError, ValueError):
        greeks_dividend_yield = 0.005
    next_cfg["greeks_risk_free_rate"] = max(-0.1, min(0.3, greeks_risk_free_rate))
    next_cfg["greeks_dividend_yield"] = max(0.0, min(0.3, greeks_dividend_yield))
    next_cfg["poll_seconds"] = max(5, min(3600, int(next_cfg.get("poll_seconds") or 60)))
    next_cfg["chain_refresh_seconds"] = max(
        60,
        min(3600, int(next_cfg.get("chain_refresh_seconds") or 600)),
    )
    next_cfg["depth_fallback_max_symbols_per_poll"] = max(
        0,
        min(500, int(next_cfg.get("depth_fallback_max_symbols_per_poll") or 0)),
    )
    next_cfg["depth_fallback_mode"] = str(next_cfg.get("depth_fallback_mode") or "tiered").strip().lower()
    if next_cfg["depth_fallback_mode"] not in {"legacy", "tiered"}:
        next_cfg["depth_fallback_mode"] = "tiered"
    try:
        next_cfg["depth_fallback_broad_refresh_seconds"] = max(
            60,
            min(3600, int(next_cfg.get("depth_fallback_broad_refresh_seconds") or 300)),
        )
    except (TypeError, ValueError):
        next_cfg["depth_fallback_broad_refresh_seconds"] = 300
    try:
        next_cfg["depth_fallback_hot_strike_window"] = max(
            0,
            min(20, int(next_cfg.get("depth_fallback_hot_strike_window") or 2)),
        )
    except (TypeError, ValueError):
        next_cfg["depth_fallback_hot_strike_window"] = 2
    try:
        next_cfg["depth_fallback_hot_max_symbols_per_poll"] = max(
            0,
            min(100, int(next_cfg.get("depth_fallback_hot_max_symbols_per_poll") or 10)),
        )
    except (TypeError, ValueError):
        next_cfg["depth_fallback_hot_max_symbols_per_poll"] = 10
    try:
        next_cfg["depth_fallback_selected_min_symbols_per_poll"] = max(
            0,
            min(
                100,
                int(
                    next_cfg.get("depth_fallback_selected_min_symbols_per_poll", 16)
                ),
            ),
        )
    except (TypeError, ValueError):
        next_cfg["depth_fallback_selected_min_symbols_per_poll"] = 16
    try:
        next_cfg["depth_fallback_cycle_max_symbols_per_poll"] = max(
            0,
            min(500, int(next_cfg.get("depth_fallback_cycle_max_symbols_per_poll") or next_cfg.get("depth_fallback_max_symbols_per_poll") or 80)),
        )
    except (TypeError, ValueError):
        next_cfg["depth_fallback_cycle_max_symbols_per_poll"] = 80
    next_cfg["fresh_quote_depth_refresh_enabled"] = str(
        next_cfg.get("fresh_quote_depth_refresh_enabled", True)
    ).strip().lower() in {"1", "true", "yes", "on"}
    next_cfg["fresh_quote_depth_refresh_max_age_seconds"] = max(
        1,
        min(90, int(next_cfg.get("fresh_quote_depth_refresh_max_age_seconds") or 60)),
    )
    next_cfg["fresh_quote_depth_refresh_strike_window"] = max(
        0,
        min(20, int(next_cfg.get("fresh_quote_depth_refresh_strike_window") or 2)),
    )
    next_cfg["fresh_quote_depth_refresh_max_symbols_per_poll"] = max(
        0,
        min(100, int(next_cfg.get("fresh_quote_depth_refresh_max_symbols_per_poll", 16))),
    )
    next_cfg["strategy_core_partial_retry_enabled"] = str(
        next_cfg.get("strategy_core_partial_retry_enabled", True)
    ).strip().lower() in {"1", "true", "yes", "on"}
    next_cfg["strategy_core_partial_retry_count"] = max(
        0, min(2, int(next_cfg.get("strategy_core_partial_retry_count") or 1))
    )
    next_cfg["strategy_core_partial_retry_backoff_seconds"] = max(
        0.0, min(2.0, float(next_cfg.get("strategy_core_partial_retry_backoff_seconds") or 0.1))
    )
    next_cfg["selected_quote_max_age_seconds"] = max(
        1,
        min(90, int(next_cfg.get("selected_quote_max_age_seconds") or 60)),
    )
    next_cfg["selected_quote_min_bid_size"] = max(
        1,
        min(100000, int(next_cfg.get("selected_quote_min_bid_size") or 1)),
    )
    next_cfg["selected_quote_min_ask_size"] = max(
        1,
        min(100000, int(next_cfg.get("selected_quote_min_ask_size") or 1)),
    )
    next_cfg["option_quote_fallback_enabled"] = str(
        next_cfg.get("option_quote_fallback_enabled", False)
    ).strip().lower() in {"1", "true", "yes", "on"}
    next_cfg["request_min_interval_seconds"] = max(0.0, min(5.0, float(next_cfg.get("request_min_interval_seconds") or 0.15)))
    next_cfg["request_timeout_seconds"] = max(1, min(60, int(next_cfg.get("request_timeout_seconds") or 12)))
    next_cfg["request_max_retries"] = max(0, min(5, int(next_cfg.get("request_max_retries") or 2)))
    next_cfg["request_backoff_seconds"] = max(0.0, min(30.0, float(next_cfg.get("request_backoff_seconds") or 0.5)))
    next_cfg["request_adaptive_throttle_enabled"] = str(
        next_cfg.get("request_adaptive_throttle_enabled", True)
    ).strip().lower() in {"1", "true", "yes", "on"}
    next_cfg["request_adaptive_max_interval_seconds"] = max(
        0.0,
        min(10.0, float(next_cfg.get("request_adaptive_max_interval_seconds") or 2.0)),
    )
    next_cfg["request_adaptive_increase_factor"] = max(
        1.1,
        min(4.0, float(next_cfg.get("request_adaptive_increase_factor") or 2.0)),
    )
    next_cfg["request_adaptive_decay_factor"] = max(
        0.5,
        min(0.99, float(next_cfg.get("request_adaptive_decay_factor") or 0.9)),
    )
    next_cfg["request_adaptive_decay_after_successes"] = max(
        1,
        min(100, int(next_cfg.get("request_adaptive_decay_after_successes") or 20)),
    )
    next_cfg["request_adaptive_backoff_seconds"] = max(
        0.0,
        min(30.0, float(next_cfg.get("request_adaptive_backoff_seconds") or 0.5)),
    )
    next_cfg["request_shared_budget_enabled"] = str(
        next_cfg.get("request_shared_budget_enabled", True)
    ).strip().lower() in {"1", "true", "yes", "on"}
    next_cfg["request_shared_budget_path"] = str(
        next_cfg.get("request_shared_budget_path") or os.path.join(_m().ROOT, "data", "option_quotes", "shared_request_budget.sqlite3")
    ).strip()
    next_cfg["request_shared_budget_interval_seconds"] = max(
        0.0,
        min(5.0, float(next_cfg.get("request_shared_budget_interval_seconds") or 0.15)),
    )
    next_cfg["request_shared_budget_lock_timeout_seconds"] = max(
        0.1,
        min(10.0, float(next_cfg.get("request_shared_budget_lock_timeout_seconds") or 2.0)),
    )
    next_cfg["provider_quote_timezone"] = str(next_cfg.get("provider_quote_timezone") or "Asia/Shanghai").strip()
    normalized_underlyings: list[dict[str, Any]] = []
    seen: set[str] = set()
    raw_underlyings = next_cfg.get("underlyings")
    if not isinstance(raw_underlyings, list):
        raw_underlyings = [{"underlying": next_cfg["underlying"], "enabled": True}]
    for item in raw_underlyings:
        if isinstance(item, str):
            symbol, enabled, extras = item, True, {}
        elif isinstance(item, dict):
            symbol = item.get("underlying") or item.get("symbol")
            enabled = bool(item.get("enabled", True))
            extras = {k: v for k, v in item.items() if k not in {"underlying", "symbol", "enabled"}}
        else:
            continue
        symbol = str(symbol or "").strip().upper()
        if not symbol:
            continue
        if "." not in symbol:
            symbol += ".US"
        if symbol in seen:
            continue
        seen.add(symbol)
        mode = str(extras.get("expiry_mode") or "zero_dte").strip().lower()
        if mode not in {"zero_dte", "nearest", "selected_dtes", "all_within_days"}:
            mode = "zero_dte"
        selected_raw = extras.get("selected_dtes")
        selected_values = selected_raw if isinstance(selected_raw, list) else str(selected_raw or "").split(",")
        selected_dtes: list[int] = []
        for value in selected_values:
            try:
                dte = int(value)
            except (TypeError, ValueError):
                continue
            if 0 <= dte <= 365 and dte not in selected_dtes:
                selected_dtes.append(dte)
        try:
            expiry_days = max(0, min(90, int(extras.get("expiry_days") or 7)))
        except (TypeError, ValueError):
            expiry_days = 7
        normalized_underlyings.append(
            {
                "underlying": symbol,
                "enabled": enabled,
                "expiry_mode": mode,
                "selected_dtes": sorted(selected_dtes)[:10],
                "expiry_days": expiry_days,
                **{k: v for k, v in extras.items() if k not in {"expiry_mode", "selected_dtes", "expiry_days"}},
            }
        )
    if not normalized_underlyings:
        normalized_underlyings = [{"underlying": next_cfg["underlying"], "enabled": True, "expiry_mode": "zero_dte", "selected_dtes": [], "expiry_days": 7}]
    next_cfg["underlyings"] = normalized_underlyings
    next_cfg["underlying"] = normalized_underlyings[0]["underlying"]
    owner = _normalize_owner_id(owner_id)
    if owner:
        next_cfg["owner_id"] = owner
    path = qqq_0dte_quote_collector_config_path(owner_id)
    _write_json_path(path, next_cfg)
    return {"ok": True, "path": path, "config": next_cfg}


def qqq_0dte_quote_collector_process_status(owner_id: str | None = None) -> dict[str, Any]:
    return {"ok": True, "runtime": _m()._qqq_0dte_quote_collector_runtime_status(owner_id=owner_id)}


def _collector_entry_gate_from_quality(
    quality: dict[str, Any] | None,
    depth_schedule: dict[str, Any] | None = None,
    *,
    max_age_seconds: float = 180.0,
) -> dict[str, Any]:
    """Normalize selected/core quote evidence into the runtime entry gate.

    Full-chain breadth remains a research diagnostic. The entry gate only uses
    the contracts explicitly reserved for the selected/core lanes, their
    verified depth count, and executable quote freshness.
    """
    snapshot = quality if isinstance(quality, dict) else {}
    schedule = depth_schedule if isinstance(depth_schedule, dict) else {}
    selected_count = max(0, int(schedule.get("selected_contract_count") or 0))
    selected_age_ok = max(0, int(schedule.get("selected_quote_age_ok_count") or 0))
    selected_pass = max(0, int(schedule.get("selected_quote_gate_pass_count") or 0))
    core_count = max(0, int(schedule.get("worker_priority_symbols") or 0))
    core_pass = max(0, int(schedule.get("worker_priority_executable") or 0))
    candidate_count = max(selected_count, core_count)
    valid_depth_count = max(selected_pass, core_pass)
    age_raw = snapshot.get("executable_latest_age_seconds")
    try:
        executable_age = float(age_raw) if age_raw is not None else None
    except (TypeError, ValueError):
        executable_age = None
    freshness_ok = executable_age is not None and 0.0 <= executable_age <= max(1.0, float(max_age_seconds))
    blocks: list[str] = []
    if candidate_count <= 0:
        blocks.append("selected_core_contracts_missing")
    elif valid_depth_count <= 0:
        blocks.append("selected_core_valid_depth_missing")
    elif valid_depth_count < candidate_count:
        blocks.append("selected_core_valid_depth_incomplete")
    if selected_count and selected_age_ok < selected_count:
        blocks.append("selected_core_quotes_stale")
    if executable_age is None:
        blocks.append("selected_core_freshness_missing")
    elif executable_age < 0.0:
        blocks.append("selected_core_quote_time_in_future")
    elif executable_age > max_age_seconds:
        blocks.append("selected_core_quotes_stale")
    if int(snapshot.get("provider_future_executable_contracts") or 0) > 0:
        blocks.append("selected_core_provider_time_in_future")

    if blocks:
        status = "blocked"
    elif candidate_count and valid_depth_count < candidate_count:
        status = "degraded"
    else:
        status = "ready"
    return {
        "status": status,
        "blocked": status == "blocked",
        "scope": "selected_core_contracts",
        "selected_contract_count": selected_count,
        "selected_quote_age_ok_count": selected_age_ok,
        "selected_quote_gate_pass_count": selected_pass,
        "core_contract_count": core_count,
        "core_valid_depth_count": core_pass,
        "candidate_contract_count": candidate_count,
        "valid_depth_contract_count": valid_depth_count,
        "selected_quote_gate_coverage_pct": schedule.get("selected_quote_gate_coverage_pct"),
        "executable_latest_age_seconds": executable_age,
        "max_age_seconds": max_age_seconds,
        "freshness_ok": freshness_ok,
        "blocks": sorted(set(blocks)),
        "source": "collector_runtime_depth_schedule",
    }


def _collector_research_release_quality(quality: dict[str, Any] | None) -> dict[str, Any]:
    """Expose research breadth and release evidence independently of entry gate."""
    snapshot = quality if isinstance(quality, dict) else {}
    layers = snapshot.get("quality_layers") if isinstance(snapshot.get("quality_layers"), dict) else {}
    research_status = str(snapshot.get("status") or "unknown")
    layer_statuses = [
        str((layers.get(name) or {}).get("status") or "unknown")
        for name in ("point_in_time", "executable_quotes")
    ]
    release_status = (
        "blocked"
        if any(value == "blocked" for value in layer_statuses)
        else "unknown"
        if any(value == "unknown" for value in layer_statuses)
        else "degraded"
        if any(value == "degraded" for value in layer_statuses)
        else "ready"
    )
    return {
        "research_status": research_status,
        "release_status": release_status,
        "breadth_status": str(snapshot.get("breadth_status") or "unknown"),
        "freshness_status": str(snapshot.get("freshness_status") or "unknown"),
        "quality_layers": layers,
    }


def qqq_0dte_quote_collector_runtime(
    owner_id: str | None = None,
    instance: str = "0dte",
) -> dict[str, Any]:
    m = _m()
    rt = m._qqq_0dte_quote_collector_runtime_status(owner_id=owner_id)
    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    from api.services.qqq_0dte_quote_store import (
        collector_telemetry_summary,
        quote_chain_metrics,
        quote_data_quality,
        quote_store_summary,
    )
    from api.services.qqq_0dte_option_flow import compute_option_flow_metrics
    from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig

    now_et = datetime.now(ZoneInfo("America/New_York"))
    today = now_et.date().isoformat()
    instance_key = "1dte" if str(instance or "").strip().lower() == "1dte" else "0dte"
    loop = rt.get("runtime") if isinstance(rt, dict) and isinstance(rt.get("runtime"), dict) else rt
    runtime_rows = loop.get("underlying_results") if isinstance(loop, dict) else []
    configured_underlyings = cfg.get("underlyings") if isinstance(cfg.get("underlyings"), list) else []
    enabled_symbols = [
        str(item.get("underlying") or "").strip().upper()
        for item in configured_underlyings
        if isinstance(item, dict) and bool(item.get("enabled", True)) and str(item.get("underlying") or "").strip()
    ]
    worker_raw = (
        qqq_1dte_live_worker_config_get(owner_id=owner_id)
        if instance_key == "1dte"
        else qqq_0dte_live_worker_config_get(owner_id=owner_id)
    )
    strategy_raw = worker_raw.get("strategy_config") if isinstance(worker_raw.get("strategy_config"), dict) else {}
    strategy_cfg = Qqq0dteConfig.from_dict(strategy_raw)
    flow_enabled = bool(getattr(strategy_cfg, "option_flow_shadow_enabled", True))
    strategy_symbol = str(strategy_cfg.symbol or "QQQ.US").strip().upper()
    flow_symbol = strategy_symbol if strategy_symbol in enabled_symbols else (enabled_symbols[0] if enabled_symbols else strategy_symbol)
    flow_expiry = today
    if instance_key == "1dte":
        explicit_expiry = str(worker_raw.get("expiry_date") or "").strip()
        if explicit_expiry:
            flow_expiry = explicit_expiry
        else:
            try:
                offset = max(0, int(worker_raw.get("expiry_offset_days", 1) or 1))
            except (TypeError, ValueError):
                offset = 1
            collected_expiries: list[date] = []
            for row in runtime_rows if isinstance(runtime_rows, list) else []:
                if not isinstance(row, dict) or str(row.get("underlying") or "").strip().upper() != flow_symbol:
                    continue
                values = row.get("expiry_dates") if isinstance(row.get("expiry_dates"), list) else [row.get("expiry")]
                for value in values:
                    try:
                        parsed = date.fromisoformat(str(value or ""))
                    except ValueError:
                        continue
                    if parsed >= now_et.date() and parsed not in collected_expiries:
                        collected_expiries.append(parsed)
            collected_expiries.sort()
            if collected_expiries:
                flow_expiry = collected_expiries[min(offset, len(collected_expiries) - 1)].isoformat()
            else:
                fallback = now_et.date()
                moved = 0
                while moved < offset:
                    fallback += timedelta(days=1)
                    if fallback.weekday() < 5:
                        moved += 1
                flow_expiry = fallback.isoformat()
    if flow_enabled:
        flow = compute_option_flow_metrics(
            underlying=flow_symbol,
            expiry=flow_expiry,
            as_of=now_et,
            db_path=str(getattr(strategy_cfg, "option_flow_db_path", "") or cfg.get("db_path") or "").strip() or None,
            lookback_minutes=max(2, int(getattr(strategy_cfg, "option_flow_lookback_minutes", 5) or 5)),
            max_age_seconds=max(0.0, float(getattr(strategy_cfg, "option_flow_max_age_seconds", 180.0) or 180.0)),
            min_contracts=max(1, int(getattr(strategy_cfg, "option_flow_min_contracts", 4) or 4)),
        )
        chain_for_flow = quote_chain_metrics(
            db_path=str(getattr(strategy_cfg, "option_flow_db_path", "") or cfg.get("db_path") or "").strip() or None,
            day_et=today,
            underlying=flow_symbol,
            expiry=flow_expiry,
            as_of=now_et,
        )
        if int(chain_for_flow.get("chain_contracts") or 0) > 0:
            flow["chain_metrics"] = chain_for_flow
    else:
        flow = {
            "available": False,
            "reason": "disabled",
            "underlying": flow_symbol,
            "expiry": flow_expiry,
            "as_of_et": now_et.isoformat(),
        }
    flow["enabled"] = flow_enabled
    flow["instance"] = instance_key
    flow["expiry"] = flow_expiry
    flow["priority_enabled"] = bool(getattr(strategy_cfg, "option_flow_priority_enabled", False))
    flow["greeks_filter_enabled"] = bool(getattr(strategy_cfg, "option_flow_signal_filter_greeks_enabled", False))
    flow["signal_filter_shadow_enabled"] = bool(
        getattr(strategy_cfg, "option_flow_signal_filter_shadow_enabled", True)
    )
    flow["signal_filter_enabled"] = bool(
        getattr(strategy_cfg, "option_flow_signal_filter_enabled", False)
    )
    db_path = str(cfg.get("db_path") or "")
    telemetry = collector_telemetry_summary(
        db_path,
        day_et=today,
        owner_id=_normalize_owner_id(owner_id) or _normalize_owner_id(cfg.get("owner_id")),
    )
    if not telemetry.get("ok"):
        collector_alerts = [{
            "level": "warning",
            "type": "collector_telemetry_unavailable",
            "reason": telemetry.get("error") or "telemetry_unavailable",
        }]
    else:
        collector_alerts = []
    stores_by_underlying = {
        symbol: quote_store_summary(db_path, day_et=today, underlying=symbol)
        for symbol in enabled_symbols
    }
    quality_by_underlying = {
        symbol: quote_data_quality(db_path, day_et=today, underlying=symbol, as_of=now_et)
        for symbol in enabled_symbols
    }
    for symbol, quality in quality_by_underlying.items():
        quality_status = str(quality.get("status") or "")
        if quality_status in {"blocked", "degraded"}:
            collector_alerts.append(
                {
                    "level": "error" if quality_status == "blocked" else "warning",
                    "type": "data_quality",
                    "underlying": symbol,
                    "status": quality_status,
                    "reasons": quality.get("reasons") or [],
                }
            )
    chain_metrics_by_underlying = {
        symbol: quote_chain_metrics(db_path, day_et=today, underlying=symbol, as_of=now_et)
        for symbol in enabled_symbols
    }
    quality_by_expiry: dict[str, dict[str, Any]] = {}
    depth_schedule_by_expiry: dict[str, dict[str, Any]] = {}
    configured_by_symbol = {
        str(item.get("underlying") or "").strip().upper(): item
        for item in configured_underlyings
        if isinstance(item, dict)
    }
    for runtime_row in runtime_rows if isinstance(runtime_rows, list) else []:
        if not isinstance(runtime_row, dict):
            continue
        runtime_symbol = str(runtime_row.get("underlying") or "").strip().upper()
        for expiry_result in runtime_row.get("expiry_results") if isinstance(runtime_row.get("expiry_results"), list) else []:
            if not isinstance(expiry_result, dict):
                continue
            runtime_expiry = str(expiry_result.get("expiry") or "").strip()
            runtime_schedule = expiry_result.get("depth_schedule")
            if runtime_symbol and runtime_expiry and isinstance(runtime_schedule, dict):
                depth_schedule_by_expiry[f"{runtime_symbol}:{runtime_expiry}"] = runtime_schedule
    for row in runtime_rows if isinstance(runtime_rows, list) else []:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("underlying") or "").strip().upper()
        expiry_dates = row.get("expiry_dates") if isinstance(row.get("expiry_dates"), list) else [row.get("expiry")]
        configured = configured_by_symbol.get(symbol) or {}
        selected_mode = str(configured.get("expiry_mode") or row.get("expiry_mode") or "").strip().lower()
        selected_dtes = configured.get("selected_dtes") if isinstance(configured.get("selected_dtes"), list) else []
        for index, expiry in enumerate(expiry_dates):
            expiry_key = str(expiry or "").strip()
            if symbol and expiry_key:
                quality = quote_data_quality(
                    db_path,
                    day_et=today,
                    underlying=symbol,
                    expiry=expiry_key,
                    as_of=now_et,
                )
                if selected_mode == "selected_dtes" and index < len(selected_dtes):
                    try:
                        quality["dte"] = max(0, int(selected_dtes[index]))
                    except (TypeError, ValueError):
                        pass
                expiry_key_full = f"{symbol}:{expiry_key}"
                quality["entry_gate"] = _collector_entry_gate_from_quality(
                    quality,
                    depth_schedule_by_expiry.get(expiry_key_full),
                )
                quality.update(_collector_research_release_quality(quality))
                quality_by_expiry[expiry_key_full] = quality
    if isinstance(loop, dict):
        request_usage = loop.get("request_usage") if isinstance(loop.get("request_usage"), dict) else {}
        if str(request_usage.get("state") or "") in {"warning", "degraded", "critical"}:
            collector_alerts.append(
                {
                    "level": "error" if request_usage.get("state") == "critical" else "warning",
                    "type": "request_quota",
                    "state": request_usage.get("state"),
                    "usage_pct": request_usage.get("usage_pct"),
                    "remaining": request_usage.get("remaining"),
                    "estimated_cost": request_usage.get("estimated_cost"),
                }
            )
        for row in runtime_rows if isinstance(runtime_rows, list) else []:
            if not isinstance(row, dict):
                continue
            request_stats = row.get("request_stats") if isinstance(row.get("request_stats"), dict) else {}
            failures = int(request_stats.get("failures") or 0)
            timeouts = int(request_stats.get("timeouts") or 0)
            if failures or timeouts:
                collector_alerts.append(
                    {
                        "level": "error" if failures else "warning",
                        "type": "request_health",
                        "underlying": row.get("underlying"),
                        "failures": failures,
                        "timeouts": timeouts,
                        "last_error": request_stats.get("last_error"),
                    }
                )
    matching_quality = quality_by_expiry.get(f"{flow_symbol}:{flow_expiry}")
    if not matching_quality:
        dte_target = 1 if instance_key == "1dte" else 0
        matching_quality = next(
            (
                value
                for value in quality_by_expiry.values()
                if int(value.get("dte") or -1) == dte_target
            ),
            None,
        )
    entry_gate = (
        dict(matching_quality.get("entry_gate") or {})
        if isinstance(matching_quality, dict)
        else _collector_entry_gate_from_quality(None)
    )
    if not bool(rt.get("worker_running")):
        entry_gate["blocks"] = sorted(set([*(entry_gate.get("blocks") or []), "collector_not_running"]))
        entry_gate["status"] = "blocked"
        entry_gate["blocked"] = True
    research_quality = (
        _collector_research_release_quality(matching_quality)
        if isinstance(matching_quality, dict)
        else {"research_status": "unknown", "release_status": "blocked", "breadth_status": "unknown", "freshness_status": "unknown", "quality_layers": {}}
    )
    return {
        "ok": True,
        "config": cfg,
        "runtime": rt,
        "store": quote_store_summary(db_path, day_et=today),
        "stores_by_underlying": stores_by_underlying,
        "quality_by_underlying": quality_by_underlying,
        "chain_metrics_by_underlying": chain_metrics_by_underlying,
        "quality_by_expiry": quality_by_expiry,
        "entry_gate": entry_gate,
        "research_quality": research_quality,
        "release_quality": {
            "status": research_quality.get("release_status", "unknown"),
            "breadth_status": research_quality.get("breadth_status", "unknown"),
            "freshness_status": research_quality.get("freshness_status", "unknown"),
        },
        "collector_alerts": collector_alerts,
        "telemetry": telemetry,
        "request_usage": request_usage if isinstance(loop, dict) else {},
        "flow_instance": instance_key,
        "flow": flow,
    }


def qqq_0dte_quote_collector_start(owner_id: str | None = None) -> dict[str, Any]:
    owner = _normalize_owner_id(owner_id)
    if not owner:
        raise _m().HTTPException(status_code=401, detail="unauthorized")
    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner)
    # An empty legacy config now means that the worker should resolve its
    # market-data route from MARKET_DATA_ACCOUNT_ID. Do not force the API
    # process to validate that route through its own account context: spawned
    # workers may use the owner-scoped Longbridge user-env fallback when a
    # Windows DPAPI record is unavailable in the child process.
    configured_account_id = str((cfg or {}).get("account_id") or "").strip() or None
    if configured_account_id:
        try:
            rec = _m().ACCOUNT_REGISTRY.get_account_record(account_id=configured_account_id, owner_id=owner)
        except ValueError as e:
            raise _m().HTTPException(status_code=400, detail=f"quote_collector_account_not_ready: {e}")
        if bool(rec.manual_disconnected) or str(rec.status or "").strip().lower() == "disconnected":
            raise _m().HTTPException(
                status_code=400,
                detail=f"quote_collector_account_disconnected_manual_connect_required: {rec.account_id}",
            )
    result = _m()._start_qqq_0dte_quote_collector(owner_id=owner)
    return {"ok": True, "action": "start", "result": result, "runtime": qqq_0dte_quote_collector_process_status(owner_id=owner)["runtime"]}


def qqq_0dte_quote_collector_stop(owner_id: str | None = None) -> dict[str, Any]:
    owner = _normalize_owner_id(owner_id)
    result = _m()._stop_qqq_0dte_quote_collector(owner_id=owner or None)
    try:
        runtime = qqq_0dte_quote_collector_process_status(owner_id=owner)["runtime"]
    except AttributeError:
        # Keep the action response usable for older/test bridge shims that only
        # expose the richer runtime reader. The normal path remains process-only
        # and therefore does not calculate option-flow metrics.
        runtime = qqq_0dte_quote_collector_runtime(owner_id=owner)
    return {"ok": True, "action": "stop", "result": result, "runtime": runtime}


def qqq_0dte_quote_collector_store_summary(
    day: str | None = None,
    underlying: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    from api.services.qqq_0dte_quote_store import quote_store_summary

    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    day_key = str(day or "").strip() or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    return quote_store_summary(
        str(cfg.get("db_path") or ""),
        day_et=day_key,
        underlying=str(underlying or "").strip().upper() or None,
    )


def qqq_0dte_quote_collector_telemetry(
    day: str | None = None,
    owner_id: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Return owner-scoped cycle, request-attempt, and chain-snapshot evidence."""
    from api.services.qqq_0dte_quote_store import collector_telemetry_summary

    owner = _normalize_owner_id(owner_id)
    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner)
    day_key = str(day or "").strip() or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    return collector_telemetry_summary(
        str(cfg.get("db_path") or ""),
        day_et=day_key,
        owner_id=owner or _normalize_owner_id(cfg.get("owner_id")),
        limit=limit,
    )


def qqq_0dte_quote_collector_data_quality(
    day: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    from api.services.qqq_0dte_quote_store import quote_data_quality

    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    day_key = str(day or "").strip() or datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    return quote_data_quality(
        str(cfg.get("db_path") or ""),
        day_et=day_key,
        underlying=str(underlying or "").strip().upper() or None,
        expiry=str(expiry or "").strip() or None,
        as_of=datetime.now(ZoneInfo("America/New_York")),
    )


def _quote_collector_parse_as_of(value: str | None) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _m().HTTPException(status_code=400, detail="invalid_as_of_datetime") from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def qqq_0dte_quote_collector_history(
    day: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    option_symbol: str | None = None,
    as_of: str | None = None,
    limit: int = 500,
    offset: int = 0,
    owner_id: str | None = None,
) -> dict[str, Any]:
    from api.services.qqq_0dte_quote_store import query_quote_snapshots

    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    return query_quote_snapshots(
        str(cfg.get("db_path") or ""),
        day_et=str(day or "").strip() or None,
        underlying=str(underlying or "").strip().upper() or None,
        expiry=str(expiry or "").strip() or None,
        option_symbol=str(option_symbol or "").strip().upper() or None,
        as_of=_quote_collector_parse_as_of(as_of),
        limit=limit,
        offset=offset,
    )


def qqq_0dte_quote_collector_chain_metrics(
    day: str | None = None,
    underlying: str | None = None,
    expiry: str | None = None,
    as_of: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    from api.services.qqq_0dte_quote_store import quote_chain_metrics

    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    parsed_as_of = _quote_collector_parse_as_of(as_of)
    return quote_chain_metrics(
        str(cfg.get("db_path") or ""),
        day_et=str(day or "").strip() or None,
        underlying=str(underlying or "").strip().upper() or None,
        expiry=str(expiry or "").strip() or None,
        as_of=parsed_as_of,
    )


def qqq_0dte_quote_collector_replay(
    as_of: str,
    underlying: str,
    expiry: str | None = None,
    limit: int = 500,
    owner_id: str | None = None,
) -> dict[str, Any]:
    from api.services.qqq_0dte_quote_store import replay_quote_chain

    parsed_as_of = _quote_collector_parse_as_of(as_of)
    if parsed_as_of is None:
        raise _m().HTTPException(status_code=400, detail="as_of_required")
    cfg = qqq_0dte_quote_collector_config_get(owner_id=owner_id)
    symbol = str(underlying or "").strip().upper()
    if not symbol:
        raise _m().HTTPException(status_code=400, detail="underlying_required")
    return replay_quote_chain(
        str(cfg.get("db_path") or ""),
        as_of=parsed_as_of,
        underlying=symbol,
        expiry=str(expiry or "").strip() or None,
        limit=limit,
    )


def _stock_options_swing_config_path(owner_id: str | None = None) -> str:
    m = _m()
    owner = _normalize_owner_id(owner_id)
    if owner:
        return _owner_data_dir(owner, "stock_options_swing", "live_worker_config.json")
    return os.path.join(m.ROOT, "data", "stock_options_swing", "live_worker_config.json")


def stock_options_swing_config_get(owner_id: str | None = None) -> dict[str, Any]:
    path = _stock_options_swing_config_path(owner_id)
    legacy_path = os.path.join(_m().ROOT, "data", "stock_options_swing", "live_worker_config.json")
    base = stock_options_swing_default_config()
    if _normalize_owner_id(owner_id):
        base = _stamp_config_owner_context(base, owner_id)
    if _normalize_owner_id(owner_id) and not os.path.isfile(path) and os.path.isfile(legacy_path):
        disk = _read_json_path(legacy_path)
        if _legacy_config_matches_owner_context(disk, owner_id):
            disk = _stamp_config_owner_context(disk, owner_id)
            _write_json_path(path, disk)
    if not os.path.isfile(path):
        return dict(base)
    try:
        with open(path, "r", encoding="utf-8") as f:
            disk = json.load(f)
        if not isinstance(disk, dict):
            return dict(base)
        merged = dict(base)
        merged.update({k: v for k, v in disk.items() if k not in {"strategy", "risk"}})
        if isinstance(disk.get("strategy"), dict):
            strat = dict(base["strategy"])
            strat.update(disk["strategy"])
            merged["strategy"] = strat
        if isinstance(disk.get("risk"), dict):
            risk = dict(base["risk"])
            risk.update(disk["risk"])
            merged["risk"] = risk
        return _stamp_config_owner_context(merged, owner_id) if _normalize_owner_id(owner_id) else merged
    except Exception:
        return dict(base)


def stock_options_swing_config_put(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    path = _stock_options_swing_config_path(owner_id)
    cur = stock_options_swing_config_get(owner_id=owner_id)
    payload = body if isinstance(body, dict) else {}
    before_live_submit = (not bool(cur.get("dry_run", True))) and bool(cur.get("auto_submit_orders", False))
    after_dry_run = bool(payload.get("dry_run", cur.get("dry_run", True)))
    after_auto_submit = bool(payload.get("auto_submit_orders", cur.get("auto_submit_orders", False)))
    after_live_submit = (not after_dry_run) and after_auto_submit
    if after_live_submit and not _configured_l3_confirmation_token(
        {"confirmation_token": payload.get("confirmation_token") or cur.get("confirmation_token")},
        owner_id=owner_id,
    ):
        raise HTTPException(status_code=400, detail="confirmation_token_required_for_live_auto_submit")
    if after_live_submit and not before_live_submit:
        phrase = str(payload.get("live_submit_confirm") or "").strip()
        if phrase != "CONFIRM_LIVE_AUTO_SUBMIT":
            raise HTTPException(status_code=400, detail="live_auto_submit_second_confirmation_required")
    for k, v in payload.items():
        if k == "live_submit_confirm":
            continue
        if k == "strategy":
            if isinstance(v, dict):
                strat = dict(cur.get("strategy") or {})
                strat.update(v)
                cur["strategy"] = strat
            continue
        if k == "risk":
            if isinstance(v, dict):
                risk = dict(cur.get("risk") or {})
                risk.update(v)
                cur["risk"] = risk
            continue
        if k == "confirmation_token" and (v == "" or v is None):
            cur[k] = None
            continue
        cur[k] = v
    cur_live_submit = (not bool(cur.get("dry_run", True))) and bool(cur.get("auto_submit_orders", False))
    if cur_live_submit:
        cur["live_submit_confirmed_at"] = datetime.now(timezone.utc).isoformat()
        cur["live_submit_confirmed_by"] = "local_ui"
    else:
        cur["live_submit_confirmed_at"] = None
        cur["live_submit_confirmed_by"] = None
    if not isinstance(cur.get("strategy"), dict):
        cur["strategy"] = dict(stock_options_swing_default_config()["strategy"])
    cur = _stamp_config_owner_context(cur, owner_id) if _normalize_owner_id(owner_id) else cur
    _write_json_path(path, cur)
    return {"ok": True, "config": cur}


def _stock_options_swing_append_ledger(event: dict[str, Any]) -> dict[str, Any]:
    m = _m()
    fallback = os.path.join(m.ROOT, "data", "stock_options_swing", "live_worker_execution_ledger.jsonl")
    owner_id = str(event.get("owner_id") or "").strip().lower() or None
    path = m._worker_instance_artifact(
        "stock_options_swing",
        "execution_ledger",
        fallback,
        owner_id=owner_id,
    )
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    payload = dict(event)
    payload.setdefault("at", datetime.now(timezone.utc).isoformat())
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, default=str))
        f.write("\n")
    return {"ok": True, "path": path, "event": payload}


def stock_options_swing_refresh_positions_runtime(owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    cfg = stock_options_swing_config_get(owner_id=owner_id)
    path = m.STOCK_OPTIONS_SWING_WORKER_RUNTIME_FILE
    try:
        from api import stock_options_swing_worker as sw

        sw._API_BASE_URL = str(cfg.get("api_base_url") or sw._API_BASE_URL).strip().rstrip("/")
        sw._API_LOCAL_OWNER = str(owner_id or cfg.get("owner_id") or sw._API_LOCAL_OWNER or "").strip().lower()
        sw._API_ACCOUNT_ID = str(cfg.get("account_id") or sw._API_ACCOUNT_ID or "").strip()
        sw._API_BROKER_PROVIDER = str(cfg.get("broker_provider") or sw._API_BROKER_PROVIDER or "").strip().lower()
        sw.LEDGER_FILE = _m()._worker_instance_artifact(
            "stock_options_swing",
            "execution_ledger",
            os.path.join(m.ROOT, "data", "stock_options_swing", "live_worker_execution_ledger.jsonl"),
            owner_id=owner_id,
        )
        snapshot = sw.build_position_management_snapshot(cfg)
    except Exception as e:
        return {"ok": False, "error": str(e), "path": path}

    existing: dict[str, Any] = {}
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                disk = json.load(f)
            if isinstance(disk, dict):
                existing = disk
        except Exception:
            existing = {}
    merged = dict(existing)
    merged.update(snapshot)
    merged["updated_at"] = datetime.now(timezone.utc).isoformat()
    merged["position_snapshot_refreshed_by"] = "manual_position_refresh"
    pid = read_pid_file(m.STOCK_OPTIONS_SWING_WORKER_PID_FILE)
    pid_is_worker = bool(pid and m._is_stock_options_swing_worker_script_pid(pid))
    merged["worker_running"] = pid_is_worker
    if pid_is_worker:
        merged["pid"] = pid
    else:
        merged.pop("pid", None)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(merged, f, ensure_ascii=False, indent=2, default=str)
            f.write("\n")
        os.replace(tmp, path)
    except Exception as e:
        return {"ok": False, "error": str(e), "path": path, "snapshot": snapshot}
    return {"ok": True, "path": path, "runtime": merged}


def stock_options_swing_position_action(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    payload = body if isinstance(body, dict) else {}
    action = str(payload.get("action") or "").strip().lower()
    option_symbol = str(payload.get("symbol") or payload.get("option_symbol") or "").strip().upper()
    underlying = str(payload.get("underlying") or "").strip().upper()
    if underlying and "." not in underlying:
        underlying = f"{underlying}.US"
    if not option_symbol and action in {"import", "unmanage"}:
        raise HTTPException(status_code=400, detail="option_symbol_required")
    cfg = stock_options_swing_config_get(owner_id=owner_id)
    if action == "import":
        result = _stock_options_swing_append_ledger(
            {
                "event": "imported_existing_position",
                "option_symbol": option_symbol,
                "symbol": option_symbol,
                "underlying": underlying,
                "quantity": payload.get("quantity"),
                "cost_price": payload.get("cost_price"),
                "current_price": payload.get("current_price"),
                "source": "manual_ui_import",
                "owner_id": owner_id,
                "account_id": cfg.get("account_id"),
                "broker_provider": cfg.get("broker_provider"),
            }
        )
        result["refresh"] = stock_options_swing_refresh_positions_runtime(owner_id=owner_id)
        return result
    if action == "unmanage":
        result = _stock_options_swing_append_ledger(
            {
                "event": "closed",
                "option_symbol": option_symbol,
                "symbol": option_symbol,
                "underlying": underlying,
                "source": "manual_ui_unmanage",
                "owner_id": owner_id,
                "account_id": cfg.get("account_id"),
                "broker_provider": cfg.get("broker_provider"),
            }
        )
        result["refresh"] = stock_options_swing_refresh_positions_runtime(owner_id=owner_id)
        return result
    if action in {"blacklist", "unblacklist"}:
        target = underlying
        if not target and option_symbol:
            import re

            m = re.match(r"^([A-Z0-9]+?)(\d{6}|\d{8})[CP]\d+\.US$", option_symbol)
            if m:
                root = re.sub(r"\d+$", "", m.group(1)) or m.group(1)
                target = f"{root}.US"
        if not target:
            raise HTTPException(status_code=400, detail="underlying_required")
        cur = stock_options_swing_config_get(owner_id=owner_id)
        rows = cur.get("symbol_blacklist") if isinstance(cur.get("symbol_blacklist"), list) else []
        values = {str(x or "").strip().upper() for x in rows if str(x or "").strip()}
        if action == "blacklist":
            values.add(target)
        else:
            values.discard(target)
        result = stock_options_swing_config_put({"symbol_blacklist": sorted(values)}, owner_id=owner_id)
        result["refresh"] = stock_options_swing_refresh_positions_runtime(owner_id=owner_id)
        return result
    raise HTTPException(status_code=400, detail="unsupported_action")


def _row_matches_runtime_account_context(row: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(row, dict):
        return False
    ctx = context if isinstance(context, dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(row.get(key) or "").strip().lower()
        if current and (not got or got != current):
            return False
    return True


def _qqq_live_status_context(instance: str, owner_id: str | None = None) -> dict[str, str]:
    m = _m()
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return {}
    try:
        return m._qqq_live_status_account_context(instance, owner)
    except Exception:
        return {"owner_id": owner}


def _stock_options_swing_status_context(owner_id: str | None = None) -> dict[str, str]:
    m = _m()
    owner = str(owner_id or "").strip().lower()
    if not owner:
        return {}
    try:
        return m._stock_options_swing_status_account_context(owner)
    except Exception:
        return {"owner_id": owner}


def qqq_live_worker_decision_tail_get(instance: str, limit: int = 20, owner_id: str | None = None) -> dict[str, Any]:
    """读取指定实例 Worker 的决策尾 JSONL。"""
    m = _m()
    sub = _qqq_live_worker_data_subdir(instance)
    legacy_path = os.path.join(m.ROOT, "data", sub, "live_worker_decision_tail.jsonl")
    # Workers launched through the instance registry write to an owner/account
    # scoped artifact.  Prefer that artifact for an authenticated owner; the
    # shared legacy path remains a compatibility fallback for older workers.
    path = (
        _owner_worker_artifact_path(
            m,
            f"qqq_{instance}",
            "decision_tail",
            legacy_path,
            owner_id,
        )
        if owner_id
        else legacy_path
    )
    lim = max(1, min(500, int(limit)))
    context = _qqq_live_status_context(instance, owner_id)
    if not os.path.isfile(path):
        return {"ok": True, "items": [], "path": path, "returned": 0, "account_context": context or None}
    try:
        items = [
            row
            for row in _read_jsonl_tail(path, lim, min_scan=max(100, lim))
            if _row_matches_runtime_account_context(row, context)
        ]
        items = items[-lim:]
        return {"ok": True, "items": items, "path": path, "returned": len(items), "account_context": context or None}
    except Exception as e:
        return {"ok": False, "error": str(e), "items": [], "path": path, "returned": 0}


def _decision_archive_dates(archive_dir: str) -> list[str]:
    dates: list[str] = []
    try:
        for name in os.listdir(archive_dir):
            if not name.endswith(".jsonl"):
                continue
            raw = name[:-6]
            try:
                parsed = date.fromisoformat(raw)
            except ValueError:
                continue
            if parsed.isoformat() == raw:
                dates.append(raw)
    except Exception:
        return []
    return sorted(set(dates), reverse=True)


def qqq_live_worker_decision_archive_get(
    instance: str,
    session_date: str | None = None,
    limit: int = 100,
    owner_id: str | None = None,
) -> dict[str, Any]:
    """按美东交易日读取 Worker 的完整决策归档（尾日志之外的历史记录）。"""
    m = _m()
    sub = _qqq_live_worker_data_subdir(instance)
    legacy_path = os.path.join(m.ROOT, "data", sub, "live_worker_decision_tail.jsonl")
    tail_path = (
        _owner_worker_artifact_path(
            m,
            f"qqq_{instance}",
            "decision_tail",
            legacy_path,
            owner_id,
        )
        if owner_id
        else legacy_path
    )
    archive_dir = os.path.join(os.path.dirname(os.path.abspath(tail_path)), "decision_archive")
    available_dates = _decision_archive_dates(archive_dir)
    requested = str(session_date or "").strip()
    if requested:
        try:
            parsed = date.fromisoformat(requested)
        except ValueError:
            return {
                "ok": False,
                "error": "invalid_session_date",
                "message": "session_date 必须是 YYYY-MM-DD",
                "items": [],
                "path": os.path.join(archive_dir, f"{requested}.jsonl"),
                "archive_dir": archive_dir,
                "available_dates": available_dates,
                "returned": 0,
            }
        requested = parsed.isoformat()
    archive_date = requested or (available_dates[0] if available_dates else "")
    path = os.path.join(archive_dir, f"{archive_date}.jsonl") if archive_date else ""
    lim = max(1, min(500, int(limit)))
    context = _qqq_live_status_context(instance, owner_id)
    if not path or not os.path.isfile(path):
        return {
            "ok": True,
            "items": [],
            "path": path,
            "archive_dir": archive_dir,
            "archive_date": archive_date or None,
            "available_dates": available_dates,
            "returned": 0,
            "account_context": context or None,
        }
    try:
        items = [
            row
            for row in _read_jsonl_tail(path, lim, min_scan=max(300, lim * 2))
            if _row_matches_runtime_account_context(row, context)
        ][-lim:]
        return {
            "ok": True,
            "items": items,
            "path": path,
            "archive_dir": archive_dir,
            "archive_date": archive_date,
            "available_dates": available_dates,
            "returned": len(items),
            "account_context": context or None,
        }
    except Exception as e:
        return {
            "ok": False,
            "error": str(e),
            "items": [],
            "path": path,
            "archive_dir": archive_dir,
            "archive_date": archive_date,
            "available_dates": available_dates,
            "returned": 0,
            "account_context": context or None,
        }


def qqq_0dte_live_worker_decision_tail_get(limit: int = 20, owner_id: str | None = None) -> dict[str, Any]:
    return qqq_live_worker_decision_tail_get("0dte", limit, owner_id=owner_id)


def qqq_0dte_live_worker_decision_archive_get(
    session_date: str | None = None,
    limit: int = 100,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return qqq_live_worker_decision_archive_get("0dte", session_date, limit, owner_id=owner_id)


def qqq_1dte_live_worker_decision_tail_get(limit: int = 20, owner_id: str | None = None) -> dict[str, Any]:
    return qqq_live_worker_decision_tail_get("1dte", limit, owner_id=owner_id)


def qqq_1dte_live_worker_decision_archive_get(
    session_date: str | None = None,
    limit: int = 100,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return qqq_live_worker_decision_archive_get("1dte", session_date, limit, owner_id=owner_id)


def stock_options_swing_decision_tail_get(limit: int = 20, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    path = os.path.join(m.ROOT, "data", "stock_options_swing", "live_worker_decision_tail.jsonl")
    lim = max(1, min(100, int(limit)))
    context = _stock_options_swing_status_context(owner_id)
    if not os.path.isfile(path):
        return {"ok": True, "items": [], "path": path, "returned": 0, "account_context": context or None}
    try:
        chunk = 512 * 1024
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            if sz <= chunk:
                f.seek(0)
                raw = f.read().decode("utf-8", errors="ignore")
            else:
                f.seek(max(0, sz - chunk))
                raw = f.read().decode("utf-8", errors="ignore")
                nl = raw.find("\n")
                if nl >= 0:
                    raw = raw[nl + 1 :]
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        items: list[Any] = []
        for ln in lines[-max(lim, 100):]:
            try:
                obj = json.loads(ln)
            except Exception:
                obj = {"raw": ln}
            if isinstance(obj, dict) and _row_matches_runtime_account_context(obj, context):
                items.append(obj)
        items = items[-lim:]
        return {"ok": True, "items": items, "path": path, "returned": len(items), "account_context": context or None}
    except Exception as e:
        return {"ok": False, "error": str(e), "items": [], "path": path, "returned": 0}


def _read_jsonl_tail(path: str, limit: int, *, min_scan: int = 300) -> list[dict[str, Any]]:
    if not os.path.isfile(path):
        return []
    scan = max(max(1, int(limit)), int(min_scan))
    try:
        chunk = 512 * 1024
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            parts: list[bytes] = []
            newline_count = 0
            while pos > 0 and newline_count <= scan:
                read_size = min(chunk, pos)
                pos -= read_size
                f.seek(pos)
                part = f.read(read_size)
                parts.append(part)
                newline_count += part.count(b"\n")
        raw_bytes = b"".join(reversed(parts))
        if pos > 0:
            first_newline = raw_bytes.find(b"\n")
            raw_bytes = raw_bytes[first_newline + 1 :] if first_newline >= 0 else b""
        raw = raw_bytes.decode("utf-8", errors="ignore")
        out: list[dict[str, Any]] = []
        for line in [ln.strip() for ln in raw.splitlines() if ln.strip()][-scan:]:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if isinstance(row, dict):
                out.append(row)
        return out
    except Exception:
        return []


def _trade_row_matches_context(row: dict[str, Any] | None, context: dict[str, str] | None) -> bool:
    if not isinstance(row, dict):
        return False
    ctx = context if isinstance(context, dict) else {}
    for key in ("owner_id", "account_id", "broker_provider"):
        current = str(ctx.get(key) or "").strip().lower()
        got = str(row.get(key) or "").strip().lower()
        if current and got and got != current:
            return False
    return True


def _dedupe_existing_ordered_paths(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for path in paths:
        raw = str(path or "").strip()
        if not raw:
            continue
        key = os.path.normcase(os.path.abspath(raw))
        if key in seen:
            continue
        seen.add(key)
        out.append(raw)
    return out


def _owner_worker_artifact_path(
    m: Any,
    worker_type: str,
    artifact: str,
    fallback: str,
    owner_id: str | None,
) -> str:
    """Resolve the newest worker-instance artifact, with legacy fallback.

    A stopped worker remains the source of truth for its historical ledger.
    Looking only at an active instance causes the UI to fall back to the old
    shared path and hide the last session after a restart or process exit.
    """
    resolver = getattr(m, "_worker_instance_artifact", None)
    if callable(resolver) and owner_id:
        try:
            resolved = str(resolver(worker_type, artifact, fallback, owner_id=owner_id) or "").strip()
            # _worker_instance_artifact may return the legacy fallback when
            # there is no active instance.  Keep searching persisted stale
            # instances in that case so historical logs are not hidden.
            if (
                resolved
                and os.path.isfile(resolved)
                and os.path.normcase(os.path.abspath(resolved))
                != os.path.normcase(os.path.abspath(str(fallback or "")))
            ):
                return resolved
        except Exception:
            pass
    registry = getattr(m, "WORKER_INSTANCE_REGISTRY", None)
    if registry is not None and owner_id:
        try:
            instances = registry.list_instances(owner_id=owner_id)
            candidates = [
                row for row in instances
                if str(row.get("worker_type") or "").strip() == str(worker_type or "").strip()
                and isinstance(row.get("paths"), dict)
                and os.path.isfile(str(row["paths"].get(artifact) or ""))
            ]
            candidates.sort(key=lambda row: str(row.get("updated_at") or row.get("created_at") or ""), reverse=True)
            if candidates:
                return str(candidates[0]["paths"][artifact])
        except Exception:
            pass
    return fallback


def _existing_ordered_paths(paths: list[str]) -> list[str]:
    return [path for path in paths if os.path.isfile(path)]


def _trade_ts(row: dict[str, Any]) -> int:
    raw_ts = row.get("ts")
    try:
        if raw_ts is not None and str(raw_ts).strip():
            ts = int(float(str(raw_ts).strip()))
            if ts > 0:
                return ts
    except Exception:
        pass
    raw_at = str(row.get("at") or row.get("time") or row.get("created_at") or "").strip()
    if raw_at:
        try:
            dt = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            pass
    return 0


def _trade_at(row: dict[str, Any], ts: int) -> str:
    raw_at = str(row.get("at") or row.get("time") or row.get("created_at") or "").strip()
    if raw_at:
        try:
            parsed = datetime.fromisoformat(raw_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            if ts > 0 and abs(int(parsed.timestamp()) - ts) > 300:
                return datetime.fromtimestamp(ts, timezone.utc).isoformat()
        except Exception:
            pass
        return raw_at
    if ts > 0:
        return datetime.fromtimestamp(ts, timezone.utc).isoformat()
    return datetime.now(timezone.utc).isoformat()


def _normalize_option_side(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if "buy" in raw or raw in {"b", "long"}:
        return "buy"
    if "sell" in raw or raw in {"s", "short"}:
        return "sell"
    return raw


def _option_underlying_from_symbol(symbol: str) -> str | None:
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    if "." in sym and not any(ch.isdigit() for ch in sym.split(".", 1)[0]):
        return sym
    import re

    m = re.match(r"^([A-Z]+)(?:\d{6}|\d{8})[CP]\d+\.US$", sym)
    if m:
        return f"{m.group(1)}.US"
    return None


def _option_order_response_legs(obj: Any) -> list[dict[str, Any]]:
    if not isinstance(obj, dict):
        return []
    would_submit = obj.get("would_submit")
    if isinstance(would_submit, dict):
        legs = _option_order_response_legs(would_submit)
        if legs:
            return legs
    legs = obj.get("legs")
    if isinstance(legs, list):
        return [x for x in legs if isinstance(x, dict)]
    mode = str(obj.get("mode") or "").strip().lower()
    if mode == "single_leg":
        leg = obj.get("order")
        return [leg] if isinstance(leg, dict) else []
    if mode == "multi_leg":
        result = obj.get("result")
        if isinstance(result, dict) and isinstance(result.get("legs_submitted"), list):
            return [x for x in result["legs_submitted"] if isinstance(x, dict)]
    sym = str(obj.get("symbol") or "").strip().upper()
    side = _normalize_option_side(obj.get("side"))
    if sym and side:
        return [obj]
    return []


def _option_trade_record_from_leg(
    leg: dict[str, Any],
    *,
    module_id: str,
    event: str | None = None,
    default_at: str | None = None,
    default_ts: int | None = None,
    default_dry_run: bool | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(leg, dict):
        return None
    symbol = str(leg.get("symbol") or leg.get("option_symbol") or "").strip().upper()
    side = _normalize_option_side(leg.get("side"))
    evt = str(event or leg.get("event") or "").strip()
    if not side:
        if evt.startswith("entry") or evt == "imported_existing_position":
            side = "buy"
        elif evt.startswith("exit") or evt in {"closed", "spread_closed", "broker_position_missing_marked_closed"}:
            side = "sell"
    qty_raw = leg.get("contracts", leg.get("quantity", leg.get("qty")))
    try:
        qty = int(abs(float(qty_raw or 0)))
    except Exception:
        qty = 0
    price_raw = leg.get("price", leg.get("cost_price", leg.get("current_price")))
    try:
        price = float(price_raw) if price_raw is not None and str(price_raw).strip() != "" else None
    except Exception:
        price = None
    if not symbol and not evt:
        return None
    ts = int(default_ts or 0) or _trade_ts(leg)
    at = str(default_at or "").strip() or _trade_at(leg, ts)
    order_id = str(leg.get("order_id") or "").strip()
    dry = bool(default_dry_run) or bool(leg.get("dry_run")) or order_id.startswith("dry_run:") or evt.endswith("_dry_run")
    action = "open" if side == "buy" else "close" if side == "sell" else "event"
    if evt == "imported_existing_position":
        action = "import"
    elif evt in {"manual_close", "broker_manual_close", "closed", "broker_position_missing_marked_closed"} or str(leg.get("close_reason") or "") == "manual_close":
        action = "manual_close"
    underlying = str(leg.get("underlying") or "").strip().upper() or (_option_underlying_from_symbol(symbol) or "")
    out: dict[str, Any] = {
        "id": "|".join([module_id, order_id or evt or "event", symbol, side, str(ts)]),
        "module": module_id,
        "at": at,
        "ts": ts,
        "event": evt or leg.get("source") or None,
        "action": action,
        "mode": "simulated" if dry else "live",
        "dry_run": dry,
        "symbol": symbol,
        "underlying": underlying or None,
        "side": side or None,
        "contracts": qty or None,
        "price": price,
        "notional": round(float(qty or 0) * float(price or 0.0) * 100.0, 2) if qty and price is not None else None,
        "order_id": order_id or None,
        "order_status": leg.get("order_status") or leg.get("status"),
        "source": leg.get("source"),
        "position_group_id": leg.get("position_group_id"),
        "combo_mode": leg.get("combo_mode") or leg.get("structure"),
        "reason": leg.get("reason"),
        "reasons": leg.get("reasons"),
        "close_reason": leg.get("close_reason"),
        "exit_reason": leg.get("exit_reason"),
        "strategy_variant": leg.get("strategy_variant"),
        "entry_strategy_variant": leg.get("entry_strategy_variant"),
        "owner_id": leg.get("owner_id"),
        "account_id": leg.get("account_id"),
        "broker_provider": leg.get("broker_provider"),
    }
    if isinstance(extra, dict):
        for key, value in extra.items():
            if value is not None and out.get(key) is None:
                out[key] = value
    return out


def _option_trade_records_from_qqq_decision(row: dict[str, Any], *, module_id: str) -> list[dict[str, Any]]:
    action = row.get("action") if isinstance(row.get("action"), dict) else None
    detail = action.get("detail") if isinstance(action, dict) and isinstance(action.get("detail"), dict) else None
    if not isinstance(detail, dict):
        return []
    order = detail.get("order")
    legs = _option_order_response_legs(order)
    if not legs:
        return []
    event = str(action.get("action") or detail.get("step") or "").strip() if isinstance(action, dict) else str(detail.get("step") or "")
    default_ts = _trade_ts(row)
    default_at = _trade_at(row, default_ts)
    dry = bool(order.get("dry_run")) if isinstance(order, dict) else False
    log_extra: dict[str, Any] = {}
    logs = row.get("logs")
    if isinstance(logs, list):
        for item in reversed(logs):
            if isinstance(item, dict) and isinstance(item.get("extra"), dict):
                log_extra = item["extra"]
                break
    common = {
        "owner_id": row.get("owner_id"),
        "account_id": row.get("account_id"),
        "broker_provider": row.get("broker_provider"),
        "source": "decision_tail",
        "reason": action.get("reason") or detail.get("reason") or log_extra.get("reason"),
        "close_reason": detail.get("close_reason") or action.get("close_reason"),
        "exit_reason": detail.get("exit_reason") or action.get("exit_reason") or action.get("close_reason"),
        "strategy_variant": detail.get("strategy_variant") or detail.get("entry_strategy_variant") or action.get("strategy_variant") or action.get("entry_strategy_variant") or log_extra.get("strategy_variant"),
        "entry_strategy_variant": detail.get("entry_strategy_variant") or action.get("entry_strategy_variant") or action.get("strategy_variant") or log_extra.get("entry_strategy_variant"),
    }
    out = []
    for leg in legs:
        merged = {**common, **leg}
        rec = _option_trade_record_from_leg(
            merged,
            module_id=module_id,
            event=event,
            default_at=default_at,
            default_ts=default_ts,
            default_dry_run=dry,
        )
        if rec is not None:
            out.append(rec)
    return out


def _option_trade_records_from_swing_event(row: dict[str, Any]) -> list[dict[str, Any]]:
    event = str(row.get("event") or "").strip()
    default_ts = _trade_ts(row)
    default_at = _trade_at(row, default_ts)
    dry = event.endswith("_dry_run") or bool(row.get("dry_run"))
    common = {
        "event": event,
        "at": default_at,
        "ts": default_ts,
        "underlying": row.get("underlying"),
        "owner_id": row.get("owner_id"),
        "account_id": row.get("account_id"),
        "broker_provider": row.get("broker_provider"),
        "position_group_id": row.get("position_group_id"),
        "structure": row.get("structure"),
        "source": row.get("source"),
        "reason": row.get("reason"),
        "reasons": row.get("reasons"),
        "strategy_variant": row.get("strategy_variant"),
        "entry_strategy_variant": row.get("entry_strategy_variant"),
    }
    signal = row.get("signal")
    if isinstance(signal, dict):
        common["strategy_variant"] = common.get("strategy_variant") or signal.get("strategy_variant") or "swing_trend_call"
    candidates: list[dict[str, Any]] = []
    response_legs = _option_order_response_legs(row.get("response"))
    if response_legs:
        candidates.extend(response_legs)
    preview_legs = _option_order_response_legs(row.get("order_preview"))
    if preview_legs:
        candidates.extend(preview_legs)
    row_legs = row.get("legs")
    if isinstance(row_legs, list):
        candidates.extend([x for x in row_legs if isinstance(x, dict)])
    if not candidates:
        candidates.append(row)
    out: list[dict[str, Any]] = []
    for idx, leg in enumerate(candidates):
        merged = {**common, **leg}
        if not str(merged.get("order_id") or "").strip() and dry:
            sym = str(merged.get("symbol") or merged.get("option_symbol") or "").strip().upper() or "option"
            side = _normalize_option_side(merged.get("side")) or ("sell" if event.startswith("exit") else "buy")
            merged["order_id"] = f"dry_run:{sym}:{side}:{default_ts}:{idx}"
        rec = _option_trade_record_from_leg(
            merged,
            module_id="options-swing",
            event=event,
            default_at=default_at,
            default_ts=default_ts,
            default_dry_run=dry,
        )
        if rec is not None:
            out.append(rec)
    return out


def _option_fee_value(row: dict[str, Any]) -> float:
    for key in ("fee", "fees", "commission", "commission_fee"):
        value = row.get(key)
        try:
            if value is not None and str(value).strip() != "":
                return abs(float(value))
        except (TypeError, ValueError):
            continue
    return 0.0


def _enrich_option_trade_pnl(records: list[dict[str, Any]]) -> None:
    """Pair option fills FIFO so the execution ledger exposes realized PnL."""
    lots: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    ordered = sorted(records, key=lambda row: int(row.get("ts") or 0))
    for row in ordered:
        action = str(row.get("action") or "").strip().lower()
        symbol = str(row.get("symbol") or "").strip().upper()
        side = str(row.get("side") or "").strip().lower()
        try:
            quantity = abs(float(row.get("contracts") or 0))
            price = float(row.get("price")) if row.get("price") is not None else None
        except (TypeError, ValueError):
            quantity, price = 0.0, None
        if not symbol or side not in {"buy", "sell"} or quantity <= 0 or price is None:
            continue
        group = str(row.get("position_group_id") or "").strip()
        key = (symbol, group, str(row.get("owner_id") or "").strip().lower())
        if action in {"open", "import"}:
            lots.setdefault(key, []).append({"side": side, "quantity": quantity, "price": price, "fee_per_contract": _option_fee_value(row) / quantity})
            continue
        if action not in {"close", "manual_close"}:
            continue
        candidates = lots.get(key) or []
        owner_key = str(row.get("owner_id") or "").strip().lower()
        if not candidates:
            candidates = lots.get((symbol, "", owner_key), [])
        if not candidates:
            candidates = [lot for (lot_symbol, _lot_group, lot_owner), bucket in lots.items() if lot_symbol == symbol and lot_owner == owner_key for lot in bucket]
        remaining = quantity
        gross = 0.0
        fees = _option_fee_value(row)
        entry_notional = 0.0
        matched_quantity = 0.0
        for lot in candidates:
            if remaining <= 0:
                break
            if lot["side"] == side or lot["quantity"] <= 0:
                continue
            matched = min(remaining, float(lot["quantity"]))
            direction = 1.0 if lot["side"] == "buy" and side == "sell" else -1.0
            gross += direction * (price - float(lot["price"])) * matched * 100.0
            entry_notional += float(lot["price"]) * matched * 100.0
            fees += float(lot.get("fee_per_contract") or 0.0) * matched
            lot["quantity"] -= matched
            remaining -= matched
            matched_quantity += matched
        if matched_quantity > 0:
            row["entry_price"] = round(entry_notional / (matched_quantity * 100.0), 6)
            row["exit_price"] = round(price, 6)
            row["gross_pnl"] = round(gross, 4)
            row["fees"] = round(fees, 4)
            row["net_pnl"] = round(gross - fees, 4)
            row["pnl_source"] = "execution_ledger_fifo"
            row["pnl_quantity"] = matched_quantity
            row["pnl_status"] = "matched"
        else:
            row["pnl_status"] = "missing_entry"


def option_auto_trade_records_get(module_id: str, limit: int = 50, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    mid = str(module_id or "").strip().lower()
    lim = max(1, min(200, int(limit)))
    owner = _normalize_owner_id(owner_id)
    if mid in {"options-0dte", "qqq_0dte", "0dte"}:
        module = "options-0dte"
        sub = "qqq_0dte"
        context = _qqq_live_status_context("0dte", owner_id)
        ledger_paths = []
        decision_paths = []
        if owner:
            legacy_ledger = _owner_data_dir(owner, sub, "live_worker_execution_ledger.jsonl")
            legacy_decision = _owner_data_dir(owner, sub, "live_worker_decision_tail.jsonl")
            ledger_paths.append(_owner_worker_artifact_path(m, "qqq_0dte", "execution_ledger", legacy_ledger, owner))
            decision_paths.append(_owner_worker_artifact_path(m, "qqq_0dte", "decision_tail", legacy_decision, owner))
            ledger_paths.append(legacy_ledger)
            decision_paths.append(legacy_decision)
        ledger_paths.append(os.path.join(m.ROOT, "data", sub, "live_worker_execution_ledger.jsonl"))
        decision_paths.append(os.path.join(m.ROOT, "data", sub, "live_worker_decision_tail.jsonl"))
    elif mid in {"options-1dte", "qqq_1dte", "1dte"}:
        module = "options-1dte"
        sub = "qqq_1dte"
        context = _qqq_live_status_context("1dte", owner_id)
        ledger_paths = []
        decision_paths = []
        if owner:
            legacy_ledger = _owner_data_dir(owner, sub, "live_worker_execution_ledger.jsonl")
            legacy_decision = _owner_data_dir(owner, sub, "live_worker_decision_tail.jsonl")
            ledger_paths.append(_owner_worker_artifact_path(m, "qqq_1dte", "execution_ledger", legacy_ledger, owner))
            decision_paths.append(_owner_worker_artifact_path(m, "qqq_1dte", "decision_tail", legacy_decision, owner))
            ledger_paths.append(legacy_ledger)
            decision_paths.append(legacy_decision)
        ledger_paths.append(os.path.join(m.ROOT, "data", sub, "live_worker_execution_ledger.jsonl"))
        decision_paths.append(os.path.join(m.ROOT, "data", sub, "live_worker_decision_tail.jsonl"))
    elif mid in {"options-swing", "stock_options_swing", "swing"}:
        module = "options-swing"
        context = _stock_options_swing_status_context(owner_id)
        ledger_paths = []
        decision_paths = []
        if owner:
            ledger_paths.append(_owner_data_dir(owner, "stock_options_swing", "live_worker_execution_ledger.jsonl"))
            decision_paths.append(_owner_data_dir(owner, "stock_options_swing", "live_worker_decision_tail.jsonl"))
        ledger_paths.append(os.path.join(m.ROOT, "data", "stock_options_swing", "live_worker_execution_ledger.jsonl"))
        decision_paths.append(os.path.join(m.ROOT, "data", "stock_options_swing", "live_worker_decision_tail.jsonl"))
    else:
        return {"ok": False, "error": f"unsupported_module:{module_id}", "items": [], "returned": 0}

    ledger_paths = _dedupe_existing_ordered_paths(ledger_paths)
    decision_paths = _dedupe_existing_ordered_paths(decision_paths)
    existing_ledger_paths = _existing_ordered_paths(ledger_paths)
    existing_decision_paths = _existing_ordered_paths(decision_paths)
    source_counts: dict[str, int] = {}

    records: list[dict[str, Any]] = []
    if module == "options-swing":
        for ledger_path in ledger_paths:
            before = len(records)
            for row in _read_jsonl_tail(ledger_path, lim, min_scan=max(300, lim * 8)):
                if not _trade_row_matches_context(row, context):
                    continue
                records.extend(_option_trade_records_from_swing_event(row))
            if len(records) > before:
                source_counts[ledger_path] = len(records) - before
    else:
        for ledger_path in ledger_paths:
            before = len(records)
            for row in _read_jsonl_tail(ledger_path, lim, min_scan=max(300, lim * 6)):
                if not _trade_row_matches_context(row, context):
                    continue
                rec = _option_trade_record_from_leg(row, module_id=module, event=str(row.get("event") or row.get("source") or "execution_ledger"))
                if rec is not None:
                    records.append(rec)
            if len(records) > before:
                source_counts[ledger_path] = len(records) - before
        for decision_path in decision_paths:
            before = len(records)
            for row in _read_jsonl_tail(decision_path, lim, min_scan=max(300, lim * 6)):
                if not _trade_row_matches_context(row, context):
                    continue
                records.extend(_option_trade_records_from_qqq_decision(row, module_id=module))
            if len(records) > before:
                source_counts[decision_path] = len(records) - before

    dedup: dict[str, dict[str, Any]] = {}
    for rec in records:
        order_id = str(rec.get("order_id") or "").strip()
        key = "|".join(
            [
                order_id or str(rec.get("id") or ""),
                str(rec.get("symbol") or ""),
                str(rec.get("side") or ""),
                "" if order_id else str(rec.get("ts") or ""),
            ]
        )
        if not key.strip("|"):
            continue
        if key not in dedup:
            dedup[key] = rec
        else:
            for field, value in rec.items():
                if value is not None and value != "" and dedup[key].get(field) in (None, "", []):
                    dedup[key][field] = value
    _enrich_option_trade_pnl(list(dedup.values()))
    items = sorted(dedup.values(), key=lambda x: int(x.get("ts") or 0), reverse=True)[:lim]
    primary_ledger_path = (existing_ledger_paths or ledger_paths or [""])[0]
    primary_decision_path = (existing_decision_paths or decision_paths or [""])[0]
    return {
        "ok": True,
        "module": module,
        "items": items,
        "returned": len(items),
        "path": primary_ledger_path,
        "paths": ledger_paths,
        "decision_tail_path": primary_decision_path,
        "decision_tail_paths": decision_paths,
        "existing_paths": [*existing_ledger_paths, *existing_decision_paths],
        "source_counts": source_counts,
        "account_context": context or None,
    }


def qqq_0dte_live_worker_trade_records_get(limit: int = 50, owner_id: str | None = None) -> dict[str, Any]:
    return option_auto_trade_records_get("options-0dte", limit, owner_id=owner_id)


def qqq_1dte_live_worker_trade_records_get(limit: int = 50, owner_id: str | None = None) -> dict[str, Any]:
    return option_auto_trade_records_get("options-1dte", limit, owner_id=owner_id)


def stock_options_swing_trade_records_get(limit: int = 50, owner_id: str | None = None) -> dict[str, Any]:
    return option_auto_trade_records_get("options-swing", limit, owner_id=owner_id)


def _qqq_live_strategy_recommendation_compute_live(instance: str) -> dict[str, Any] | None:
    """
    与 Worker 相同启发式：用 live_worker_config 的标的/时区/K 线 + 当前行情即时计算。
    在 Worker 未写入 JSON 时由 GET 接口回退调用，避免「必须开 Worker 才能看到推荐」。
    """
    try:
        m = _m()
        from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig
        from mcp_server.strategy_qqq_0dte.session_us import ny_date
        from mcp_server.strategy_qqq_0dte.strategy_recommendation import compute_strategy_recommendation

        raw = qqq_live_worker_config_get(instance)
        sym = str(raw.get("symbol") or "QQQ.US").strip().upper()
        days = max(1, int(raw.get("history_days", 2)))
        kline = str(raw.get("kline", "1m"))
        strat = raw.get("strategy_config") if isinstance(raw.get("strategy_config"), dict) else {}
        cfg = Qqq0dteConfig.from_dict(strat)
        kwtz = raw.get("kline_wall_clock_timezone")
        if isinstance(kwtz, str) and kwtz.strip():
            cfg.assume_bars_timezone = kwtz.strip()

        bars = m._fetch_bars(sym, days, kline)  # type: ignore[arg-type]
        today_d = ny_date(datetime.now(timezone.utc), cfg.assume_bars_timezone)

        gw = m._gateway_get_json("/internal/longport/quote", {"symbol": sym}) or {}
        if not isinstance(gw, dict):
            gw = {}
        last = gw.get("last")
        prev = gw.get("prev_close")
        chg_pct = None
        try:
            if prev is not None and float(prev) > 0 and last is not None:
                chg_pct = round((float(last) - float(prev)) / float(prev) * 100.0, 4)
        except Exception:
            chg_pct = gw.get("change_pct")

        rt_fields: dict[str, Any] = {
            "realtime_quote": {
                "available": bool(gw.get("available", False)),
                "last": last,
                "prev_close": prev,
                "change_pct": chg_pct,
                "timestamp": gw.get("timestamp"),
            }
        }

        vix_sym = str(getattr(cfg, "gamma_vix_symbol", "VIX.US") or "VIX.US").strip().upper()
        vgw = m._gateway_get_json("/internal/longport/quote", {"symbol": vix_sym}) or {}
        vix_chg = 0.0
        if isinstance(vgw, dict) and vgw.get("available"):
            try:
                pv = float(vgw.get("prev_close") or 0.0)
                lv = vgw.get("last")
                if pv > 0 and lv is not None:
                    vix_chg = (float(lv) - pv) / pv * 100.0
            except Exception:
                try:
                    vix_chg = float(vgw.get("change_pct") or 0.0)
                except Exception:
                    vix_chg = 0.0

        payload = compute_strategy_recommendation(
            symbol=sym,
            cfg=cfg,
            bars=bars,
            today_d=today_d,
            rt_fields=rt_fields,
            vix_change_pct=vix_chg,
        )
        payload["source"] = "api_on_demand"
        payload["note"] = (
            "由后端在缺少 Worker 生成文件时即时拉取行情与 K 线计算，规则与 Worker 一致；不参与下单。"
        )
        return payload
    except Exception:
        return None


def qqq_live_strategy_recommendation_get(instance: str) -> dict[str, Any]:
    """优先读 Worker 写入的 JSON；若无文件则尝试与 Worker 等价的即时计算。"""
    m = _m()
    sub = _qqq_live_worker_data_subdir(instance)
    path = os.path.join(m.ROOT, "data", sub, "strategy_recommendation.json")
    disclaimer = (
        "本推荐根据 QQQ（及配置标的）行情快照与 K 线统计生成，仅供参考，不构成投资建议，且不触发任何实盘下单。"
    )
    err_hint = f"data/{sub}/strategy_recommendation_error.json"
    fallback: dict[str, Any] = {
        "ok": False,
        "error": "unavailable",
        "message": f"暂无系统推荐：请确认 LongPort 已连接且可拉取行情；若已启动 Worker，可查看 {err_hint}。",
        "disclaimer": disclaimer,
        "scan_interval_seconds": 600,
    }
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                out = dict(data)
                out["ok"] = bool(data.get("ok", True))
                out["source"] = "worker_file"
                return out
        except Exception as e:
            fallback = {**fallback, "error": "read_failed", "message": str(e)}

    computed = _qqq_live_strategy_recommendation_compute_live(instance)
    if computed:
        out = dict(computed)
        out["ok"] = True
        return out

    return fallback


def qqq_0dte_strategy_recommendation_get() -> dict[str, Any]:
    return qqq_live_strategy_recommendation_get("0dte")


def qqq_1dte_strategy_recommendation_get() -> dict[str, Any]:
    return qqq_live_strategy_recommendation_get("1dte")


def qqq_0dte_resolve_contract(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    from mcp_server.strategy_qqq_0dte.live_contract import fetch_and_resolve_0dte_leg

    parsed = Qqq0dteResolveContractBody.model_validate(body if isinstance(body, dict) else {})
    qctx, _ = m.ensure_contexts(owner_id=owner_id)
    return fetch_and_resolve_0dte_leg(
        qctx,
        str(parsed.symbol).strip(),
        float(parsed.strike),
        str(parsed.right),
        expiry_date=parsed.expiry_date,
        strike_window=float(parsed.strike_window),
        standard_only=bool(parsed.standard_only),
        max_strike_diff=float(parsed.max_strike_diff),
        use_bid_for_sell_limit=bool(parsed.use_bid_for_sell_limit),
        use_ask_for_buy_limit=bool(parsed.use_ask_for_buy_limit),
        require_full_depth=bool(parsed.require_full_depth),
        market_data_fallback_owner_id=owner_id,
    )


def options_backtest(body: dict[str, Any]) -> dict[str, Any]:
    m = _m()
    parsed = OptionBacktestBody.model_validate(body if isinstance(body, dict) else {})
    sym = str(parsed.symbol or "").strip().upper()
    bars = m._resolve_bars_for_backtest_compare(
        sym,
        parsed.periods,
        parsed.days,
        parsed.kline,
        None,
        use_server_kline_cache=bool(parsed.use_server_kline_cache),
    )
    return m.svc_run_option_backtest(
        sym,
        parsed.template,
        holding_bars=parsed.holding_days,
        contracts=parsed.contracts,
        width_pct=parsed.width_pct,
        bars=bars,
        days=parsed.days,
        kline=parsed.kline,
        periods=parsed.periods,
    )


def backtests_create(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    payload = body if isinstance(body, dict) else {}
    kind = str(payload.get("kind") or payload.get("type") or "").strip().lower()
    request = payload.get("request") if isinstance(payload.get("request"), dict) else payload.get("payload")
    if not isinstance(request, dict):
        request = {k: v for k, v in payload.items() if k not in {"kind", "type", "request", "payload"}}
    if kind in {"options_combo", "option_combo", "options"}:
        return run_sync_backtest_task(
            kind="options_combo",
            source_module="options",
            request=dict(request),
            runner=options_backtest,
            owner_id=owner_id,
        )
    if kind in {"qqq_0dte_strategy", "qqq-0dte-strategy", "options-0dte"}:
        return run_sync_backtest_task(
            kind="qqq_0dte_strategy",
            source_module="auto-trading/options-0dte",
            request=dict(request),
            runner=qqq_0dte_backtest,
            owner_id=owner_id,
        )
    raise HTTPException(
        status_code=400,
        detail={
            "error": "unsupported_backtest_kind",
            "supported": ["options_combo", "qqq_0dte_strategy"],
        },
    )


def backtests_list(limit: int = 50, kind: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    return {"ok": True, "items": list_backtest_tasks(limit=limit, kind=kind, owner_id=owner_id), "limit": max(1, min(200, int(limit)))}


def backtests_get(task_id: str, owner_id: str | None = None) -> dict[str, Any]:
    return get_backtest_task(task_id, owner_id=owner_id)


def backtests_events(task_id: str, owner_id: str | None = None) -> dict[str, Any]:
    task = get_backtest_task(task_id, owner_id=owner_id)
    return {"ok": bool(task), "task_id": task_id, "events": get_backtest_events(task_id, owner_id=owner_id)}


def backtests_cancel(task_id: str, owner_id: str | None = None) -> dict[str, Any]:
    task = cancel_backtest_task(task_id, owner_id=owner_id)
    if not task:
        return {"ok": False, "task_id": task_id, "status": "not_found"}
    return {
        "ok": True,
        "task_id": task_id,
        "status": task.get("status"),
        "cancelled": bool(task.get("cancelled_now")),
    }


def trade_positions(
    account_id: str | None = None,
    owner_id: str | None = None,
    *,
    include_quotes: bool = True,
) -> dict[str, Any]:
    m = _m()
    gw = m._gateway_get_json(
        "/trade/positions",
        {"account_id": account_id} if account_id else None,
        headers=_owner_headers(owner_id),
    )
    if _is_trade_gateway_success(gw) and isinstance(gw.get("positions"), list):
        return gw
    def _load() -> dict[str, Any]:
        qctx, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        pos = m.broker_get_stock_positions(tctx)
        positions = [
            p
            for ch in (getattr(pos, "channels", []) or [])
            for p in (getattr(ch, "positions", []) or [])
        ]
        quote_by_symbol: dict[str, tuple[float, str]] = {}
        if include_quotes and positions:
            try:
                quotes = m.broker_get_quotes(qctx, [str(getattr(p, "symbol", "")) for p in positions]) or []
                for quote in quotes:
                    quote_symbol = str(getattr(quote, "symbol", None) or getattr(quote, "sym", None) or "").strip().upper()
                    if not quote_symbol and isinstance(quote, dict):
                        quote_symbol = str(quote.get("symbol") or quote.get("sym") or "").strip().upper()
                    if quote_symbol:
                        quote_by_symbol[quote_symbol] = m._get_realtime_price(quote)
            except Exception:
                quote_by_symbol = {}
        rows: list[dict[str, Any]] = []
        for p in positions:
            cur, price_type = quote_by_symbol.get(str(getattr(p, "symbol", "")).strip().upper(), (0.0, "-"))
            qty = float(p.quantity)
            cost = float(p.cost_price)
            value = qty * cur
            pnl = value - qty * cost
            rows.append(
                {
                    "symbol": p.symbol,
                    "currency": _position_currency(p, p.symbol),
                    "quantity": qty,
                    "cost_price": cost,
                    "current_price": cur,
                    "pnl": round(pnl, 2),
                    "price_type": price_type,
                }
            )
        return {"positions": rows}

    return _with_trade_context_retry("trade_positions", account_id=account_id, owner_id=owner_id, fn=_load)


def trade_symbol_lot_size(symbol: str, owner_id: str | None = None) -> int:
    """读取证券最小交易单位，供 AutoTrader 在生成买入数量时做整手修正。"""
    sym = str(symbol or "").strip().upper()
    if not sym or sym.endswith(".US"):
        return 1
    try:
        qctx, _ = _m().ensure_contexts(owner_id=owner_id)
        rows = _m().broker_get_static_info(qctx, [sym]) or []
        if rows:
            return max(1, int(getattr(rows[0], "lot_size", 1) or 1))
    except Exception:
        pass
    return 1
    qctx, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
    pos = m.broker_get_stock_positions(tctx)
    rows: list[dict[str, Any]] = []
    for ch in pos.channels:
        for p in ch.positions:
            cur = 0.0
            price_type = "-"
            try:
                q = m.broker_get_quotes(qctx, [p.symbol])
                if q:
                    cur, price_type = m._get_realtime_price(q[0])
            except Exception:
                pass
            qty = float(p.quantity)
            cost = float(p.cost_price)
            value = qty * cur
            pnl = value - qty * cost
            rows.append(
                {
                    "symbol": p.symbol,
                    "quantity": qty,
                    "cost_price": cost,
                    "current_price": cur,
                    "pnl": round(pnl, 2),
                    "price_type": price_type,
                }
            )
    return {"positions": rows}


def _order_raw_value(row: Any, *names: str) -> Any:
    for name in names:
        val = getattr(row, name, None)
        if val not in (None, ""):
            return val
    raw = getattr(row, "raw", None)
    if isinstance(raw, dict):
        for name in names:
            val = raw.get(name)
            if val not in (None, ""):
                return val
    return None


def _order_float_value(row: Any, *names: str) -> float:
    val = _order_raw_value(row, *names)
    try:
        return float(val) if val not in (None, "") else 0.0
    except Exception:
        return 0.0


def _order_filled_quantity(row: Any) -> float:
    return _order_float_value(
        row,
        "filled_quantity",
        "filled_qty",
        "executed_quantity",
        "dealt_quantity",
        "filledQuantity",
        "filledQty",
        "filled_quantity",
        "dealQuantity",
    )


def _order_avg_fill_price(row: Any) -> float:
    return _order_float_value(
        row,
        "avg_fill_price",
        "average_fill_price",
        "executed_price",
        "dealt_avg_price",
        "filledPrice",
        "avgFilledPrice",
        "dealAvgPrice",
    )


def _order_time_value(row: Any) -> Any:
    return _order_raw_value(
        row,
        "datetime",
        "time",
        "created_at",
        "updated_at",
        "submitted_at",
        "filled_at",
        "executed_at",
        "created_time",
        "updated_time",
        "submitted_time",
        "order_time",
        "timestamp",
    )


def _order_to_dict(row: Any, fallback_order_id: str | None = None) -> dict[str, Any]:
    return {
        "order_id": str(_order_raw_value(row, "order_id", "orderId", "id") or fallback_order_id or ""),
        "symbol": str(_order_raw_value(row, "symbol") or ""),
        "side": str(_order_raw_value(row, "side") or ""),
        "quantity": _order_float_value(row, "quantity", "submitted_quantity", "submittedQuantity"),
        "price": _order_float_value(row, "price", "submitted_price", "submittedPrice") or None,
        "status": str(_order_raw_value(row, "status", "order_status", "orderStatus") or ""),
        "filled_quantity": _order_filled_quantity(row),
        "avg_fill_price": _order_avg_fill_price(row),
        "time": _order_time_value(row),
    }


def trade_orders(status: str = "all", account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    query = {"status": status}
    if account_id:
        query["account_id"] = account_id
    gw = m._gateway_get_json("/trade/orders", query, headers=_owner_headers(owner_id))
    if _is_trade_gateway_success(gw) and isinstance(gw.get("orders"), list):
        return gw
    def _load() -> dict[str, Any]:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        allowed = {"active": {"New", "PartialFilled"}, "filled": {"Filled"}, "cancelled": {"Canceled"}}.get(status)
        orders = []
        for o in m.broker_get_today_orders(tctx):
            s = str(o.status)
            if allowed and s not in allowed:
                continue
            orders.append(_order_to_dict(o))
        return {"orders": orders}

    return _with_trade_context_retry("trade_orders", account_id=account_id, owner_id=owner_id, fn=_load)
    _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
    allowed = {"active": {"New", "PartialFilled"}, "filled": {"Filled"}, "cancelled": {"Canceled"}}.get(status)
    orders = []
    for o in m.broker_get_today_orders(tctx):
        s = str(o.status)
        if allowed and s not in allowed:
            continue
        orders.append(
            {
                "order_id": o.order_id,
                "symbol": o.symbol,
                "side": str(o.side),
                "quantity": float(o.quantity),
                "price": float(o.price) if o.price else None,
                "status": s,
            }
        )
    return {"orders": orders}


def trade_pnl_calendar(
    *,
    from_date: str,
    to_date: str,
    tz: str = "America/New_York",
    symbol: str | None = None,
    account_id: str | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    tctx = None
    ctx: dict[str, str] = {}
    owner = _normalize_owner_id(owner_id)
    if owner:
        ctx["owner_id"] = owner
    if account_id:
        ctx["account_id"] = str(account_id).strip()
    try:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        try:
            record = m.ACCOUNT_REGISTRY.get_account_record(account_id, owner_id=owner_id)
            ctx["account_id"] = str(getattr(record, "account_id", "") or ctx.get("account_id") or "").strip()
            ctx["broker_provider"] = str(getattr(record, "broker_provider", "") or "").strip().lower()
            if not ctx.get("owner_id"):
                ctx["owner_id"] = str(getattr(record, "owner_id", "") or "").strip().lower()
        except Exception:
            pass
    except Exception as exc:
        if not m._is_longport_connect_error(exc):
            raise
    positions_result = trade_positions(account_id=account_id, owner_id=owner_id)
    positions = positions_result.get("positions") if isinstance(positions_result, dict) else []
    return m.svc_get_stock_pnl_calendar(
        tctx,
        from_date=str(from_date).strip(),
        to_date=str(to_date).strip(),
        tz_name=str(tz or "America/New_York").strip() or "America/New_York",
        symbol_query=str(symbol or "").strip() or None,
        owner_id=owner_id,
        account_context=ctx,
        positions=positions if isinstance(positions, list) else [],
    )


def trade_order_detail(order_id: str, account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    oid = str(order_id or "").strip()
    if not oid:
        return {}
    orders = trade_orders(status="all", account_id=account_id, owner_id=owner_id).get("orders")
    if isinstance(orders, list):
        for row in orders:
            if isinstance(row, dict) and str(row.get("order_id") or "").strip() == oid:
                return dict(row)
    m = _m()

    def _load() -> dict[str, Any]:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        return _order_to_dict(m.broker_get_order_detail(tctx, oid), fallback_order_id=oid)

    return _with_trade_context_retry("trade_order_detail", account_id=account_id, owner_id=owner_id, fn=_load)


def trade_submit_order(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    parsed = SubmitOrderBody.model_validate(body if isinstance(body, dict) else {})
    m._ensure_l3_confirmation(parsed.confirmation_token, owner_id=owner_id)
    qctx, tctx = m.ensure_contexts(parsed.account_id, owner_id=owner_id)
    normalized_qty, lot_size = _normalize_quantity_by_lot_size(qctx, parsed.symbol, parsed.quantity)
    qty_adjusted = int(normalized_qty) != int(parsed.quantity)
    payload = parsed.model_dump(exclude_none=True)
    payload["quantity"] = int(normalized_qty)
    m._assert_us_order_session_allowed(parsed.symbol)
    cp = float(parsed.price) if parsed.price is not None else 0.0
    if parsed.action == "buy" and parsed.price is not None and (not math.isfinite(cp) or cp <= 0):
        raise m.HTTPException(
            status_code=400,
            detail={"error": "invalid_order_price", "message": "买单价格必须是有限的正数。"},
        )
    if parsed.action == "buy" and cp <= 0:
        try:
            qs = m.broker_get_quotes(qctx, [parsed.symbol])
            if qs:
                quote = qs[0]
                quote_price, quote_kind = m._get_realtime_price(quote)
                cp = float(quote_price)
                quote_obj = m._quote_object_for_price_type(quote, quote_kind)
                quote_ts = m._extract_quote_timestamp(quote_obj)
                now_et = m.datetime.now(m.timezone.utc).astimezone(m._ET)
                if quote_ts is None or not m._is_fresh_for_session(quote_kind, quote_ts, now_et):
                    raise ValueError("stale broker quote")
            else:
                cp = 0.0
        except Exception as exc:
            raise m.HTTPException(
                status_code=503,
                detail={
                    "error": "stock_order_risk_data_unavailable",
                    "message": "无法取得新鲜有效的券商报价，市价买单已阻止。",
                    "reason": "quote_unavailable_or_stale",
                },
            ) from exc
        if not math.isfinite(cp) or cp <= 0:
            raise m.HTTPException(
                status_code=503,
                detail={
                    "error": "stock_order_risk_data_unavailable",
                    "message": "券商报价缺失或无效，市价买单已阻止。",
                    "reason": "quote_unavailable_or_stale",
                },
            )
    if parsed.action == "buy":
        try:
            bl = m.broker_get_account_balance(tctx)
            b = bl[0] if bl else None
            ta = float(b.net_assets) if b is not None else float("nan")
            ac = float(b.buy_power) if b is not None else float("nan")
            if not math.isfinite(ta) or ta <= 0 or not math.isfinite(ac) or ac < 0:
                raise ValueError("invalid account balance")
            positions = m.broker_get_stock_positions(tctx)
            if positions is None or not hasattr(positions, "channels"):
                raise ValueError("invalid stock positions response")
            ev = 0.0
            for ch in positions.channels:
                for p in ch.positions:
                    if p.symbol == parsed.symbol:
                        quantity = float(p.quantity)
                        cost_price = float(p.cost_price)
                        if not math.isfinite(quantity) or quantity < 0 or not math.isfinite(cost_price) or cost_price < 0:
                            raise ValueError("invalid position valuation")
                        ev = m.trade_value(parsed.symbol, quantity, cost_price)
                        if not math.isfinite(float(ev)) or float(ev) < 0:
                            raise ValueError("invalid position value")
        except Exception as exc:
            raise m.HTTPException(
                status_code=503,
                detail={
                    "error": "stock_order_risk_data_unavailable",
                    "message": "账户余额或持仓估值不可用，买单已阻止。",
                    "reason": "account_or_position_data_unavailable",
                },
            ) from exc
        rr = m.get_manager().full_check_before_order(
            symbol=parsed.symbol,
            action=parsed.action,
            quantity=int(normalized_qty),
            price=cp,
            total_assets=ta,
            available_cash=ac,
            existing_position_value=ev,
        )
        if not rr["passed"]:
            raise m.HTTPException(status_code=400, detail={"risk_blocks": rr["blocks"]})
    ok, gw = m._gateway_post_json(
        "/trade/order",
        payload,
        timeout=max(m.LONGPORT_GATEWAY_TIMEOUT_SECONDS, 12.0),
    )
    if ok and isinstance(gw, dict) and gw.get("order_id"):
        if qty_adjusted:
            gw["requested_quantity"] = int(parsed.quantity)
            gw["submitted_quantity"] = int(normalized_qty)
            gw["lot_size"] = int(lot_size)
            gw["quantity_adjusted"] = True
        return gw
    if bool(m._gateway_enabled()):
        unknown = bool(
            isinstance(gw, dict)
            and (
                gw.get("transport_error")
                or str(gw.get("submission_outcome") or "").strip().lower() == "unknown"
                or (ok and not gw.get("order_id"))
            )
        )
        detail = {
            "error": "stock_order_submission_outcome_unknown" if unknown else "stock_order_gateway_rejected",
            "message": "Gateway order result is unknown; direct resubmission is blocked." if unknown else "Gateway rejected the order.",
            "submission_outcome": "unknown" if unknown else "not_submitted",
            "transport_error": bool(isinstance(gw, dict) and gw.get("transport_error")),
            "gateway_response": gw if isinstance(gw, dict) else {},
        }
        raise m.HTTPException(status_code=503 if unknown else 502, detail=detail)
    from api.services.trade_safety import is_broker_price_rejection

    try:
        resp = m.broker_submit_stock_order(
            tctx,
            symbol=parsed.symbol,
            order_type="limit" if parsed.price else "market",
            side=parsed.action,
            submitted_quantity=int(normalized_qty),
            time_in_force="day",
            submitted_price=(None if not parsed.price else m.Decimal(str(parsed.price))),
            remark=(f"mt-{parsed.client_request_id}"[:64] if parsed.client_request_id else None),
            client_request_id=parsed.client_request_id,
        )
    except Exception as exc:
        if not is_broker_price_rejection(exc):
            raise
        raise m.HTTPException(status_code=422, detail={
            "error": "broker_price_tick_rejected", "message": str(exc),
            "submission_outcome": "not_submitted", "broker_code": 602035,
        }) from exc
    out: dict[str, Any] = {"order_id": resp.order_id}
    if qty_adjusted:
        out.update(
            {
                "requested_quantity": int(parsed.quantity),
                "submitted_quantity": int(normalized_qty),
                "lot_size": int(lot_size),
                "quantity_adjusted": True,
            }
        )
    return out


def trade_cancel_order(order_id: str, account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    payload: dict[str, Any] = {}
    if account_id:
        payload["account_id"] = account_id
    ok, gw = m._gateway_post_json(
        f"/trade/order/{order_id}/cancel",
        payload,
        timeout=max(m.LONGPORT_GATEWAY_TIMEOUT_SECONDS, 10.0),
    )
    if ok and isinstance(gw, dict) and bool(gw.get("ok")):
        return gw
    _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
    m.broker_cancel_order(tctx, order_id)
    return {"ok": True, "order_id": order_id, "account_id": account_id}


def trade_account(account_id: str | None = None, owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    gw = m._gateway_get_json(
        "/trade/account",
        {"account_id": account_id} if account_id else None,
        headers=_owner_headers(owner_id),
    )
    if _is_trade_gateway_success(gw, required_keys=("net_assets", "buy_power", "currency")):
        return gw

    def _load() -> dict[str, Any]:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        bl = m.broker_get_account_balance(tctx)
        if not bl:
            raise m.HTTPException(status_code=400, detail="account_balance_empty")
        b = bl[0]
        return {"net_assets": float(b.net_assets), "buy_power": float(b.buy_power), "cash": float(getattr(b, "cash", b.buy_power)), "currency": str(b.currency)}

    return _with_trade_context_retry("trade_account", account_id=account_id, owner_id=owner_id, fn=_load)


def trade_positions(
    account_id: str | None = None,
    owner_id: str | None = None,
    *,
    include_quotes: bool = True,
) -> dict[str, Any]:
    m = _m()
    gw = m._gateway_get_json(
        "/trade/positions",
        {"account_id": account_id} if account_id else None,
        headers=_owner_headers(owner_id),
    )
    if _is_trade_gateway_success(gw) and isinstance(gw.get("positions"), list):
        return gw

    def _load() -> dict[str, Any]:
        qctx, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        pos = m.broker_get_stock_positions(tctx)
        positions = [
            p
            for ch in (getattr(pos, "channels", []) or [])
            for p in (getattr(ch, "positions", []) or [])
        ]
        quote_by_symbol: dict[str, tuple[float, str]] = {}
        if include_quotes and positions:
            try:
                quotes = m.broker_get_quotes(qctx, [str(getattr(p, "symbol", "")) for p in positions]) or []
                for quote in quotes:
                    if isinstance(quote, dict):
                        quote_symbol = str(quote.get("symbol") or quote.get("sym") or "").strip().upper()
                    else:
                        quote_symbol = str(getattr(quote, "symbol", None) or getattr(quote, "sym", None) or "").strip().upper()
                    if quote_symbol:
                        quote_by_symbol[quote_symbol] = m._get_realtime_price(quote)
            except Exception:
                quote_by_symbol = {}
        rows: list[dict[str, Any]] = []
        for p in positions:
            cur, price_type = quote_by_symbol.get(str(getattr(p, "symbol", "")).strip().upper(), (0.0, "-"))
            qty = float(p.quantity)
            cost = float(p.cost_price)
            value = qty * cur
            pnl = value - qty * cost
            rows.append(
                {
                    "symbol": p.symbol,
                    "currency": _position_currency(p, p.symbol),
                    "quantity": qty,
                    "cost_price": cost,
                    "current_price": cur,
                    "pnl": round(pnl, 2),
                    "price_type": price_type,
                }
            )
        return {"positions": rows}

    return _with_trade_context_retry("trade_positions", account_id=account_id, owner_id=owner_id, fn=_load)


def trade_orders(status: str = "all", account_id: str | None = None, owner_id: str | None = None, purpose: str = "safety") -> dict[str, Any]:
    from api.services.order_query_service import ORDER_QUERY_META, order_query_policy, order_status_name, order_status_matches
    m = _m()
    query = {"status": status, "purpose": purpose}
    if account_id:
        query["account_id"] = account_id
    gw = m._gateway_get_json("/trade/orders", query, headers=_owner_headers(owner_id))
    if _is_trade_gateway_success(gw) and isinstance(gw.get("orders"), list):
        return gw

    def _load() -> dict[str, Any]:
        _, tctx = m.ensure_contexts(account_id, owner_id=owner_id)
        orders = []
        for o in m.broker_get_today_orders(tctx):
            s = order_status_name(o.status)
            if not order_status_matches(s, status):
                continue
            orders.append({**_order_to_dict(o), "status": s})
        return {"orders": orders}

    with order_query_policy(purpose):
        result = _with_trade_context_retry("trade_orders", account_id=account_id, owner_id=owner_id, fn=_load)
        meta = ORDER_QUERY_META.get()
        return {**result, "order_query": meta} if meta else result


def auto_trader_status(owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    trader = _auto_trader_service(owner_id)
    cfg = trader.get_config()
    runtime_raw = (
        m._auto_trader_worker_runtime_for_owner(owner_id)
        if owner_id and hasattr(m, "_auto_trader_worker_runtime_for_owner")
        else m._auto_trader_runtime_status()
    )
    if not isinstance(runtime_raw, dict) or not runtime_raw:
        runtime_raw = m._auto_trader_runtime_status()
    context = _auto_trader_status_context(owner_id)
    runtime = (
        runtime_raw
        if (not context or _runtime_matches_account_context(runtime_raw, context))
        else _context_mismatch_runtime(runtime_raw, context)
    )
    if context and not isinstance(runtime.get("last_scan_summary"), dict):
        latest_audit = load_latest_scan_audit(
            owner_id=context.get("owner_id"),
            account_id=context.get("account_id"),
            broker_provider=context.get("broker_provider"),
        )
        if latest_audit:
            runtime = dict(runtime)
            runtime["last_scan_summary"] = latest_audit
            runtime["last_scan_summary_source"] = "persisted_scan_audit"
    out = build_auto_trader_status_response(
        status=trader.get_status(),
        runtime=runtime,
        research=get_research_status(),
        config=cfg,
    )
    out["safety"] = _stock_auto_trader_safety_status(owner_id=owner_id, config=cfg)
    return out


def _auto_trader_managed_positions_path(owner_id: str | None = None) -> str:
    """Return the account-scoped stock adoption ledger path."""
    context = _auto_trader_status_context(owner_id)
    return auto_trader_managed_positions_path(
        owner_id=context.get("owner_id") or owner_id,
        account_id=context.get("account_id"),
        broker_provider=context.get("broker_provider"),
        root=_m().ROOT,
    )


def _load_auto_trader_managed_positions(owner_id: str | None = None) -> dict[str, Any]:
    path = _auto_trader_managed_positions_path(owner_id)
    data = _load_managed_positions_ledger(path)
    return {"path": path, **data}


def _auto_trader_worker_positions_path(owner_id: str | None = None) -> str:
    context = _auto_trader_status_context(owner_id)
    return auto_trader_worker_positions_path(
        owner_id=context.get("owner_id") or owner_id,
        account_id=context.get("account_id"),
        broker_provider=context.get("broker_provider"),
        root=_m().ROOT,
    )


def _load_auto_trader_worker_positions(owner_id: str | None = None) -> dict[str, Any]:
    path = _auto_trader_worker_positions_path(owner_id)
    data = _load_worker_positions_ledger(path)
    return {"path": path, **data}


def _save_auto_trader_managed_positions(owner_id: str | None, ledger: dict[str, Any]) -> None:
    path = str(ledger.get("path") or _auto_trader_managed_positions_path(owner_id))
    _save_managed_positions_ledger(path, ledger, _auto_trader_status_context(owner_id) or None)


def _stock_position_management_config(config: dict[str, Any] | None) -> dict[str, Any]:
    raw = (config or {}).get("position_management")
    return dict(raw) if isinstance(raw, dict) else {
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
    }


def _load_auto_trader_config_for_position_management(owner_id: str | None) -> dict[str, Any]:
    """Read the scoped config without constructing the full trader service."""
    m = _m()
    factory = getattr(m, "_auto_trader_config_path_for_owner", None)
    path = str(factory(owner_id) if callable(factory) else "").strip()
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _worker_managed_symbols_from_signal_store(owner_id: str | None) -> set[str]:
    """Identify Worker-owned symbols without broker IO or service startup.

    The durable fill ledger is authoritative. Persisted signals remain a
    compatibility fallback for positions created before the ledger existed.
    """
    owner = _normalize_owner_id(owner_id)
    worker_ledger = _load_auto_trader_worker_positions(owner_id)
    if worker_ledger.get("error"):
        return set()
    worker_positions = worker_ledger.get("positions") if isinstance(worker_ledger.get("positions"), dict) else {}
    recorded_symbols = _worker_ledger_recorded_buy_symbols(worker_ledger)
    worker_symbols = {
        _normalize_symbol(symbol)
        for symbol, row in worker_positions.items()
        if _normalize_symbol(symbol)
        and isinstance(row, dict)
        and float(row.get("quantity") or 0) > 0
        and (not owner or _normalize_owner_id(row.get("owner_id")) in {"", owner})
    }
    open_by_symbol: dict[str, dict[str, Any]] = {}
    context = _auto_trader_status_context(owner_id)
    for row in load_persisted_signals(status="all"):
        if not isinstance(row, dict):
            continue
        row_owner = _normalize_owner_id(row.get("owner_id"))
        if owner and row_owner != owner:
            continue
        if any(
            str(row.get(key) or "").strip().lower() != str(context.get(key) or "").strip().lower()
            for key in ("account_id", "broker_provider")
            if context.get(key)
        ):
            continue
        symbol = _normalize_symbol(row.get("symbol"))
        if symbol in recorded_symbols:
            continue
        action = str(row.get("action") or "").strip().lower()
        status = str(row.get("status") or "").strip().lower()
        quantity = float(row.get("quantity") or 0)
        if not symbol or _is_us_option_symbol(symbol) or quantity <= 0:
            continue
        if status not in {"executed", "simulated"}:
            continue
        if action == "buy":
            open_by_symbol[symbol] = row
        elif action == "sell":
            open_by_symbol.pop(symbol, None)
    return worker_symbols | set(open_by_symbol)


def _position_management_profile_catalog() -> list[dict[str, Any]]:
    return [
        {"id": key, **{k: v for k, v in value.items() if k == "label" or k.endswith("_pct") or k.endswith("_hours")}}
        for key, value in POSITION_MANAGEMENT_PROFILE_CATALOG.items()
    ]


def _position_reconciliation_fields(
    broker_row: dict[str, Any],
    adopted: dict[str, Any] | None,
) -> dict[str, Any]:
    broker_qty = max(0.0, float(broker_row.get("quantity") or 0))
    adopted_qty = max(0.0, float((adopted or {}).get("quantity") or 0))
    cost = float((adopted or {}).get("cost_price") or broker_row.get("cost_price") or broker_row.get("avg_cost") or 0)
    current = float(broker_row.get("current_price") or broker_row.get("last_price") or 0)
    pnl = float(broker_row.get("pnl") or 0)
    if not pnl and cost > 0 and current > 0:
        pnl = (current - cost) * broker_qty
    pnl_pct = ((current - cost) / cost * 100.0) if cost > 0 and current > 0 else None
    if adopted is None:
        status = "unmanaged"
    elif broker_qty <= 0:
        status = "broker_missing"
    elif abs(broker_qty - adopted_qty) > 1e-9:
        status = "quantity_mismatch"
    elif cost <= 0:
        status = "cost_unavailable"
    else:
        status = "ok"
    return {
        "broker_quantity": broker_qty,
        "managed_quantity": adopted_qty if adopted is not None else None,
        "quantity_delta": round(broker_qty - adopted_qty, 6) if adopted is not None else None,
        "cost_price": cost or None,
        "current_price": current or None,
        "unrealized_pnl": round(pnl, 4) if current > 0 and cost > 0 else None,
        "unrealized_pnl_pct": round(pnl_pct, 4) if pnl_pct is not None else None,
        "reconciliation_status": status,
    }


def _position_management_broker_row(symbol: str, owner_id: str | None) -> dict[str, Any] | None:
    """Validate one stock holding without fetching quotes for every holding."""
    m = _m()
    normalized = _normalize_symbol(symbol)
    context = _auto_trader_status_context(owner_id)
    account_id = str(context.get("account_id") or "").strip() or None
    gateway = m._gateway_get_json(
        "/trade/positions",
        {"account_id": account_id} if account_id else None,
        timeout=2.0,
        headers=_owner_headers(owner_id),
    )
    if _is_trade_gateway_success(gateway) and isinstance(gateway.get("positions"), list):
        for row in gateway["positions"]:
            if isinstance(row, dict) and _normalize_symbol(row.get("symbol")) == normalized:
                return dict(row)

    def _load() -> dict[str, Any] | None:
        _, trade_ctx = m.ensure_contexts(account_id, owner_id=owner_id)
        payload = m.broker_get_stock_positions(trade_ctx)
        for channel in getattr(payload, "channels", []) or []:
            for position in getattr(channel, "positions", []) or []:
                if _normalize_symbol(getattr(position, "symbol", "")) != normalized:
                    continue
                return {
                    "symbol": normalized,
                    "quantity": float(getattr(position, "quantity", 0) or 0),
                    "cost_price": float(getattr(position, "cost_price", 0) or 0),
                    "currency": _position_currency(position, normalized),
                    "current_price": 0.0,
                }
        return None

    return _with_trade_context_retry(
        "position_management_broker_row",
        account_id=account_id,
        owner_id=owner_id,
        fn=_load,
    )


def auto_trader_position_management_snapshot(owner_id: str | None = None) -> dict[str, Any]:
    """Classify broker stock positions without changing Worker behavior."""
    context = _auto_trader_status_context(owner_id)
    ledger = _load_auto_trader_managed_positions(owner_id)
    managed = ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {}
    config = _load_auto_trader_config_for_position_management(owner_id)
    try:
        # The management panel only needs quantities and cost to authorize an
        # import. Quote enrichment is deliberately skipped here because the
        # direct broker fallback can otherwise issue one quote request per
        # holding and make the panel appear frozen.
        broker_payload = trade_positions(owner_id=owner_id, include_quotes=True)
        broker_rows = broker_payload.get("positions", []) if isinstance(broker_payload, dict) else []
        available = isinstance(broker_rows, list)
        broker_error = broker_payload.get("error") if isinstance(broker_payload, dict) else None
    except Exception as exc:
        broker_rows, available, broker_error = [], False, str(exc)
    worker_symbols = _worker_managed_symbols_from_signal_store(owner_id)
    worker_ledger = _load_auto_trader_worker_positions(owner_id)
    worker_positions = worker_ledger.get("positions") if isinstance(worker_ledger.get("positions"), dict) else {}
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(broker_rows, list):
        for raw in broker_rows:
            if not isinstance(raw, dict):
                continue
            symbol = _normalize_symbol(raw.get("symbol"))
            quantity = float(raw.get("quantity") or 0)
            if not symbol or quantity <= 0 or _is_us_option_symbol(symbol):
                continue
            seen.add(symbol)
            adopted = managed.get(symbol) if isinstance(managed.get(symbol), dict) else None
            worker_row = worker_positions.get(symbol) if isinstance(worker_positions.get(symbol), dict) else None
            state = "managed" if adopted else ("worker_managed" if symbol in worker_symbols else "unmanaged")
            ownership_row = adopted or worker_row
            rows.append({
                **raw,
                "symbol": symbol,
                "quantity": quantity,
                "management_state": state,
                "management_source": adopted.get("source") if adopted else ("worker_ledger" if state == "worker_managed" else None),
                "management_profile": adopted.get("profile") if adopted else None,
                "management_profile_config": adopted.get("profile_config") if adopted else None,
                "managed_at": adopted.get("managed_at") if adopted else None,
                "account_context": context or None,
                **_position_reconciliation_fields(raw, ownership_row),
            })
    # 保留台账中券商暂时未返回的仓位，便于用户处理断连/外部平仓，而不重新导入。
    for symbol, adopted in managed.items():
        sym = _normalize_symbol(symbol)
        if sym and sym not in seen and isinstance(adopted, dict):
            rows.append({
                **adopted,
                "symbol": sym,
                "quantity": 0,
                "management_state": "missing_at_broker",
                "broker_quantity": 0,
                "managed_quantity": float(adopted.get("quantity") or 0),
                "quantity_delta": -float(adopted.get("quantity") or 0),
                "reconciliation_status": "broker_missing",
            })
    rows.sort(key=lambda row: str(row.get("symbol") or ""))
    counts = {state: sum(1 for row in rows if row.get("management_state") == state) for state in ("worker_managed", "managed", "unmanaged", "missing_at_broker")}
    return {
        "ok": True,
        "available": available,
        "error": broker_error,
        "account_context": context or None,
        "config": _stock_position_management_config(config),
        "profiles": _position_management_profile_catalog(),
        "items": rows,
        "counts": counts,
        "ledger_path": ledger.get("path"),
        "worker_ledger_path": worker_ledger.get("path"),
        "worker_ledger_error": worker_ledger.get("error"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def auto_trader_position_management_action(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    payload = body if isinstance(body, dict) else {}
    action = str(payload.get("action") or "").strip().lower()
    symbol = _normalize_symbol(payload.get("symbol"))
    if action not in {"import", "unmanage", "update_profile", "reconcile"}:
        raise HTTPException(status_code=400, detail="unsupported_position_management_action")
    if action != "reconcile" and (not symbol or _is_us_option_symbol(symbol)):
        raise HTTPException(status_code=400, detail="stock_symbol_required")
    cfg = _load_auto_trader_config_for_position_management(owner_id)
    pm = _stock_position_management_config(cfg)
    account_context = _auto_trader_status_context(owner_id) or {}
    if action == "import" and not bool(pm.get("allow_import", False)):
        raise HTTPException(status_code=409, detail="position_import_disabled")
    if action == "reconcile":
        snapshot = auto_trader_position_management_snapshot(owner_id)
        ledger = _load_auto_trader_managed_positions(owner_id)
        events = ledger.setdefault("events", [])
        target = symbol or None
        for item in snapshot.get("items", []):
            if not isinstance(item, dict) or item.get("management_state") not in {"managed", "missing_at_broker"}:
                continue
            if target and item.get("symbol") != target:
                continue
            if item.get("reconciliation_status") in {"ok", "unmanaged"}:
                continue
            events.append({
                "event": "managed_position_reconciliation_mismatch",
                "at": datetime.now(timezone.utc).isoformat(),
                "symbol": item.get("symbol"),
                "reconciliation_status": item.get("reconciliation_status"),
                "broker_quantity": item.get("broker_quantity"),
                "managed_quantity": item.get("managed_quantity"),
                **account_context,
            })
        _save_auto_trader_managed_positions(owner_id, ledger)
        return {"ok": True, "action": action, "snapshot": auto_trader_position_management_snapshot(owner_id)}
    # Only an import needs a fresh broker snapshot. Profile changes and
    # unmanage operations are ledger-only and must not block on quote/trade IO.
    broker_row = None
    if action == "import":
        broker_row = _position_management_broker_row(symbol, owner_id)
        if not broker_row:
            raise HTTPException(status_code=409, detail="broker_position_not_found")
    ledger = _load_auto_trader_managed_positions(owner_id)
    positions = ledger.setdefault("positions", {})
    events = ledger.setdefault("events", [])
    now = datetime.now(timezone.utc).isoformat()
    if action == "import":
        max_positions = max(1, int(pm.get("max_imported_positions") or 10))
        if symbol not in positions and len(positions) >= max_positions:
            raise HTTPException(status_code=409, detail="max_imported_positions_reached")
        quantity = float(payload.get("quantity") or broker_row.get("quantity") or 0)
        broker_quantity = float(broker_row.get("quantity") or 0)
        if quantity <= 0 or quantity > broker_quantity:
            raise HTTPException(status_code=400, detail="invalid_import_quantity")
        cost_price = float(payload.get("cost_price") or broker_row.get("cost_price") or 0)
        max_notional = float(pm.get("max_imported_notional") or 0)
        if max_notional > 0:
            existing_notional = sum(
                float(item.get("quantity") or 0) * float(item.get("cost_price") or 0)
                for key, item in positions.items()
                if key != symbol and isinstance(item, dict)
            )
            if existing_notional + quantity * cost_price > max_notional:
                raise HTTPException(status_code=409, detail="max_imported_notional_reached")
        profile_id, profile_cfg = _position_management_profile(payload.get("profile") or pm.get("default_profile"))
        row = {
            "symbol": symbol,
            "quantity": quantity,
            "cost_price": cost_price,
            "current_price": float(broker_row.get("current_price") or 0),
            "market": broker_row.get("market"),
            "currency": broker_row.get("currency"),
            "source": "manual_ui_import",
            "profile": profile_id,
            "profile_config": profile_cfg,
            "note": str(payload.get("note") or "").strip() or None,
            "managed_at": now,
            **account_context,
        }
        positions[symbol] = row
        events.append({"event": "imported_existing_position", "at": now, **row})
    elif action == "update_profile":
        existing = positions.get(symbol)
        if not isinstance(existing, dict):
            raise HTTPException(status_code=404, detail="managed_position_not_found")
        profile_id, profile_cfg = _position_management_profile(payload.get("profile"))
        existing["profile"] = profile_id
        existing["profile_config"] = profile_cfg
        existing["updated_at"] = now
        positions[symbol] = existing
        events.append({"event": "managed_position_profile_updated", "at": now, "symbol": symbol, "profile": profile_id, **account_context})
    else:
        existing = positions.pop(symbol, None)
        events.append({"event": "unmanage_requested", "at": now, "symbol": symbol, "previous": existing, **account_context})
    _save_auto_trader_managed_positions(owner_id, ledger)
    return {
        "ok": True,
        "action": action,
        "symbol": symbol,
        "updated_at": now,
        "snapshot": None,
        "message": "托管台账已更新，请刷新持仓对账。",
    }


def auto_trader_position_management_events(owner_id: str | None = None, limit: int = 200) -> dict[str, Any]:
    ledger = _load_auto_trader_managed_positions(owner_id)
    events = ledger.get("events") if isinstance(ledger.get("events"), list) else []
    return {
        "ok": True,
        "events": list(reversed(events[-max(1, min(500, int(limit))):])),
        "account_context": _auto_trader_status_context(owner_id) or None,
        "ledger_path": ledger.get("path"),
    }


def auto_trader_config(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    m = _m()
    trader = _auto_trader_service(owner_id)
    parsed = AutoTraderConfigBody.model_validate(body if isinstance(body, dict) else {})
    payload = {k: v for k, v in parsed.model_dump().items() if v is not None}
    confirmation = str(payload.pop("position_management_live_confirm", "") or "").strip()
    current_pm = _stock_position_management_config(trader.get_config())
    next_pm = payload.get("position_management") if isinstance(payload.get("position_management"), dict) else {}
    if "max_imported_positions" in next_pm:
        try:
            max_imported_positions = int(next_pm.get("max_imported_positions"))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="max_imported_positions_must_be_integer")
        if not 1 <= max_imported_positions <= 200:
            raise HTTPException(status_code=422, detail="max_imported_positions_out_of_range")
        next_pm = {**next_pm, "max_imported_positions": max_imported_positions}
        payload["position_management"] = next_pm
    enabling_execution = bool(next_pm.get("execution_enabled", current_pm.get("execution_enabled", False))) and not bool(current_pm.get("execution_enabled", False))
    if enabling_execution and confirmation != "ENABLE_MANAGED_POSITION_EXIT":
        raise HTTPException(status_code=400, detail="managed_position_exit_second_confirmation_required")
    return apply_auto_trader_config_update(
        payload=payload,
        update_config=trader.update_config,
        sync_worker=lambda cfg: m._sync_auto_trader_worker_with_config(cfg, owner_id=owner_id),
    )


def auto_trader_templates() -> dict[str, Any]:
    m = _m()
    return {"items": m.auto_trader.list_templates()}


def auto_trader_config_policy() -> dict[str, Any]:
    m = _m()
    return build_auto_trader_config_policy(locked_fields=m.AGENT_POLICY_LOCKED_FIELDS, field_rules=m.AGENT_POLICY_FIELD_RULES)


def auto_trader_config_agent_update(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    m = _m()
    trader = _auto_trader_service(owner_id)
    parsed = AutoTraderConfigBody.model_validate(body if isinstance(body, dict) else {})
    raw_payload = {k: v for k, v in parsed.model_dump().items() if v is not None}
    next_pm = raw_payload.get("position_management") if isinstance(raw_payload.get("position_management"), dict) else {}
    current_pm = _stock_position_management_config(trader.get_config())
    if bool(next_pm.get("execution_enabled", current_pm.get("execution_enabled", False))) and not bool(current_pm.get("execution_enabled", False)):
        raise HTTPException(status_code=400, detail="managed_position_exit_must_be_enabled_from_local_ui")
    return apply_agent_policy_update(
        raw_payload=raw_payload,
        current_config=trader.get_config(),
        validate_update=m._validate_agent_policy_update,
        locked_fields=m.AGENT_POLICY_LOCKED_FIELDS,
        allowed_field_rules=m.AGENT_POLICY_FIELD_RULES,
        update_config=trader.update_config,
        sync_worker=lambda cfg: m._sync_auto_trader_worker_with_config(cfg, owner_id=owner_id),
    )


def auto_trader_template_apply(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    trader = _auto_trader_service(owner_id)
    parsed = AutoTraderTemplateApplyBody.model_validate(body if isinstance(body, dict) else {})
    return apply_template_with_sync(
        template_name=parsed.name,
        apply_template=trader.apply_template,
        sync_worker=lambda cfg: m._sync_auto_trader_worker_with_config(cfg, owner_id=owner_id),
    )


def auto_trader_template_preview(
    name: Literal["trend", "mean_reversion", "defensive"],
    owner_id: str | None = None,
) -> dict[str, Any]:
    trader = _auto_trader_service(owner_id)
    return preview_template_safe(template_name=name, preview_template=trader.preview_template)


def auto_trader_export_config(owner_id: str | None = None) -> dict[str, Any]:
    trader = _auto_trader_service(owner_id)
    return {"config": redact_auto_trader_secrets_for_client(trader.get_config())}


def auto_trader_import_config(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    from fastapi import HTTPException

    m = _m()
    trader = _auto_trader_service(owner_id)
    parsed = AutoTraderImportBody.model_validate(body if isinstance(body, dict) else {})
    imported_pm = (parsed.config or {}).get("position_management") if isinstance(parsed.config, dict) else None
    if isinstance(imported_pm, dict) and bool(imported_pm.get("execution_enabled", False)):
        raise HTTPException(status_code=400, detail="managed_position_exit_must_be_enabled_from_local_ui")
    return import_config_with_rollback(
        config_obj=dict(parsed.config or {}),
        current_config=trader.get_config(),
        validate_import_config=lambda cfg: AutoTraderImportConfigBody.model_validate(cfg).model_dump(exclude_none=True),
        update_config=trader.update_config,
        sync_worker=lambda cfg: m._sync_auto_trader_worker_with_config(cfg, owner_id=owner_id),
    )


def auto_trader_config_backups(owner_id: str | None = None) -> dict[str, Any]:
    trader = _auto_trader_service(owner_id)
    return {"items": trader.list_config_backups()}


def auto_trader_config_rollback(body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    trader = _auto_trader_service(owner_id)
    parsed = AutoTraderRollbackBody.model_validate(body if isinstance(body, dict) else {})
    return rollback_config_with_sync(
        backup_id=parsed.backup_id,
        rollback_config=trader.rollback_config,
        sync_worker=lambda cfg: m._sync_auto_trader_worker_with_config(cfg, owner_id=owner_id),
    )


def auto_trader_config_rollback_preview(backup_id: str, owner_id: str | None = None) -> dict[str, Any]:
    trader = _auto_trader_service(owner_id)
    return preview_rollback_safe(backup_id=backup_id, preview_rollback=trader.preview_rollback)


def auto_trader_strong_stocks(
    market: Literal["us", "hk", "cn"] = "us",
    limit: int = 8,
    kline: BacktestKline = "1d",
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_strong_stocks(market=market, limit=limit, kline=kline, owner_id=owner_id)


def auto_trader_strategy_score(
    symbol: str,
    days: int = 120,
    kline: BacktestKline = "1d",
) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_strategy_score(symbol=symbol, days=days, kline=kline)


def auto_trader_live_quotes(
    symbols: list[str],
    owner_id: str | None = None,
    source: Literal["broker", "public"] = "broker",
) -> dict[str, Any]:
    return _m().auto_trader_live_quotes(symbols=symbols, owner_id=owner_id, source=source)


def auto_trader_market_chart(symbol: str, period: str = "1d", owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_market_chart(symbol=symbol, period=period, owner_id=owner_id)


def auto_trader_strategies() -> dict[str, Any]:
    m = _m()
    return m.auto_trader_strategies()


def auto_trader_readonly_diagnostics(symbol: str = "QQQ.US", owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_readonly_diagnostics(symbol=symbol, owner_id=owner_id)


def auto_trader_pair_backtest(
    market: Literal["us", "hk", "cn"] = "us",
    days: int = 180,
    kline: BacktestKline = "1d",
    initial_capital: float = 100000.0,
) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_pair_backtest(market=market, days=days, kline=kline, initial_capital=initial_capital)


def auto_trader_scan_run(owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    trader = _auto_trader_service(owner_id)
    _assert_stock_auto_trader_safety(owner_id=owner_id, config=trader.get_config())
    return m.auto_trader_scan_run(owner_id=owner_id)


def auto_trader_signals(status: str = "all", owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_signals(status=status, owner_id=owner_id)


def auto_trader_archive_legacy_unscoped_signals(reason: str = "manual") -> dict[str, Any]:
    m = _m()
    result = archive_legacy_unscoped_signals(reason=reason)
    removed = 0
    try:
        removed = m.auto_trader.drop_signals(list(result.get("archived_signal_ids") or []))
    except Exception:
        removed = 0
    result["memory_removed_count"] = removed
    return result


def auto_trader_prune_signals(reason: str = "manual") -> dict[str, Any]:
    m = _m()
    result = prune_persisted_signals(reason=reason)
    try:
        removed = m.auto_trader.drop_signals(list(result.get("archived_signal_ids") or []))
    except Exception:
        removed = 0
    result["memory_removed_count"] = removed
    return result


def auto_trader_confirm(signal_id: str, body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    m = _m()
    parsed = AutoTraderConfirmBody.model_validate(body if isinstance(body, dict) else {})
    return m.auto_trader_confirm(signal_id=signal_id, body=parsed, owner_id=owner_id)


def auto_trader_confirm_preview(signal_id: str, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_confirm_preview(signal_id=signal_id, owner_id=owner_id)


def auto_trader_signal_sync(signal_id: str, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_signal_sync(signal_id=signal_id, owner_id=owner_id)


def auto_trader_signal_resolve(signal_id: str, body: dict[str, Any], owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_signal_resolve(signal_id=signal_id, body=body, owner_id=owner_id)


def auto_trader_metrics_recent(limit: int = 200, event: str | None = None) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_metrics_recent(limit=limit, event=event)


def auto_trader_metrics_sla(window_minutes: int = 5, limit: int = 2000) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_metrics_sla(window_minutes=window_minutes, limit=limit)


def auto_trader_research_status() -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_status()


def auto_trader_research_snapshot() -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_snapshot()


def auto_trader_fundamental_scores(
    market: str | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return _m().auto_trader_fundamental_scores(market=market, owner_id=owner_id)


def auto_trader_fundamental_scores_refresh(
    body: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    parsed = AutoTraderFundamentalScoresRefreshBody.model_validate(body if isinstance(body, dict) else {}) if body is not None else None
    return m.auto_trader_fundamental_scores_refresh(body=parsed, owner_id=owner_id)


def auto_trader_research_snapshot_history_list(history_type: str, market: Literal["us", "hk", "cn"] = "us") -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_snapshot_history_list(history_type=history_type, market=market)


def auto_trader_research_snapshot_history_get(
    history_type: str,
    snapshot_id: str,
    market: Literal["us", "hk", "cn"] = "us",
) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_snapshot_history_get(
        history_type=history_type,
        snapshot_id=snapshot_id,
        market=market,
    )


def auto_trader_research_run(
    body: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    parsed = AutoTraderResearchRunBody.model_validate(body if isinstance(body, dict) else {}) if body is not None else None
    return m.auto_trader_research_run(body=parsed, owner_id=owner_id)


def auto_trader_research_task_status(task_id: str) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_task_status(task_id=task_id)


def auto_trader_research_task_cancel(task_id: str) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_task_cancel(task_id=task_id)


def auto_trader_research_model_compare(top: int = 10) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_model_compare(top=top)


def auto_trader_factor_lab_catalog() -> dict[str, Any]:
    return _m().auto_trader_factor_lab_catalog()


def auto_trader_factor_lab_fundamental_refresh(
    body: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    parsed = FactorLabFundamentalRefreshBody.model_validate(body if isinstance(body, dict) else {})
    return _m().auto_trader_factor_lab_fundamental_refresh(body=parsed, owner_id=owner_id)


def auto_trader_factor_lab_index_refresh(
    body: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    parsed = FactorLabIndexRefreshBody.model_validate(body if isinstance(body, dict) else {})
    return _m().auto_trader_factor_lab_index_refresh(body=parsed, owner_id=owner_id)


def auto_trader_factor_lab_preflight(
    body: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    parsed = FactorLabRunBody.model_validate(body if isinstance(body, dict) else {})
    return _m().auto_trader_factor_lab_preflight(body=parsed, owner_id=owner_id)


def auto_trader_factor_lab_run(
    body: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    parsed = FactorLabRunBody.model_validate(body if isinstance(body, dict) else {})
    return _m().auto_trader_factor_lab_run(body=parsed, owner_id=owner_id)


def auto_trader_factor_lab_latest(
    market: Literal["us", "hk", "cn"] = "us",
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_latest(market=market, owner_id=owner_id)


def auto_trader_factor_lab_registry(*, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_registry(owner_id=owner_id)


def auto_trader_factor_lab_experiments(
    limit: int = 50,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_experiments(limit=limit, owner_id=owner_id)


def auto_trader_factor_lab_publish_paper_handoff(
    body: dict[str, Any],
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    parsed = FactorLabPaperHandoffBody.model_validate(body)
    return _m().auto_trader_factor_lab_publish_paper_handoff(body=parsed, owner_id=owner_id)


def auto_trader_factor_lab_paper_handoffs(
    limit: int = 50,
    *,
    owner_id: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_paper_handoffs(limit=limit, owner_id=owner_id, market=market)


def auto_trader_factor_lab_consume_paper_handoff(
    handoff_id: str,
    body: dict[str, Any],
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    parsed = FactorLabPaperConsumeBody.model_validate(body)
    return _m().auto_trader_factor_lab_consume_paper_handoff(handoff_id=handoff_id, body=parsed, owner_id=owner_id)


def auto_trader_factor_lab_paper_ledger(*, owner_id: str | None = None, market: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_paper_ledger(owner_id=owner_id, market=market)


def auto_trader_factor_lab_paper_accounts(*, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_paper_accounts(owner_id=owner_id)


def auto_trader_factor_lab_strategies(action: str, market: str, body: dict[str, Any] | None = None, *, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_strategies(action, market, body, owner_id=owner_id)


def auto_trader_factor_lab_live(action: str, body: dict[str, Any], *, owner_id: str) -> dict[str, Any]:
    from api.factor_lab_live_runtime import factor_live_action
    return factor_live_action(action, body, owner_id=owner_id)


def auto_trader_factor_lab_live_accounts(*, owner_id: str) -> dict[str, Any]:
    return {"ok": True, "accounts": [{key: row.get(key) for key in ("account_id", "broker_provider", "status")}
        for row in _m().ACCOUNT_REGISTRY.list_accounts(owner_id=owner_id)]}


def auto_trader_factor_lab_paper_risk(action: str, market: str, body: dict[str, Any] | None = None, *, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_paper_risk(action, market, body, owner_id=owner_id)


def auto_trader_factor_lab_lot_preview(body: dict[str, Any], *, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_lot_preview(body, owner_id=owner_id)


def auto_trader_factor_lab_paper_events(
    limit: int = 50,
    *,
    owner_id: str | None = None,
    market: str | None = None,
) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_paper_events(limit=limit, owner_id=owner_id, market=market)


def auto_trader_factor_lab_run_paper_worker(body: dict[str, Any], *, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_run_paper_worker(body=body, owner_id=owner_id)


def auto_trader_factor_lab_paper_worker_control(action: str, body: dict[str, Any] | None = None, *, owner_id: str | None = None) -> dict[str, Any]:
    return _m().auto_trader_factor_lab_paper_worker_control(action, body, owner_id=owner_id)


def auto_trader_research_strategy_matrix_run(
    body: dict[str, Any] | None = None,
    *,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    parsed = AutoTraderStrategyMatrixRunBody.model_validate(body if isinstance(body, dict) else {}) if body is not None else None
    return m.auto_trader_research_strategy_matrix_run(body=parsed, owner_id=owner_id)


def auto_trader_research_strategy_matrix_result(market: str | None = None) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_strategy_matrix_result(market=market)


def auto_trader_research_ml_matrix_run(
    body: dict[str, Any] | None = None,
    owner_id: str | None = None,
) -> dict[str, Any]:
    m = _m()
    parsed = AutoTraderMlMatrixRunBody.model_validate(body if isinstance(body, dict) else {}) if body is not None else None
    return m.auto_trader_research_ml_matrix_run(body=parsed, owner_id=owner_id)


def auto_trader_research_ml_matrix_result(market: str | None = None) -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_ml_matrix_result(market=market)


def auto_trader_research_ml_matrix_apply_to_config(body: dict[str, Any] | None = None) -> dict[str, Any]:
    m = _m()
    parsed = AutoTraderMlMatrixApplyBody.model_validate(body if isinstance(body, dict) else {}) if body is not None else None
    return m.auto_trader_research_ml_matrix_apply_to_config(body=parsed)


def auto_trader_research_ab_report() -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_ab_report()


def auto_trader_research_ab_report_markdown() -> dict[str, Any]:
    m = _m()
    return m.auto_trader_research_ab_report_markdown()
