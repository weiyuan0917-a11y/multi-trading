"""Typed form adapter and isolated drafts for existing QQQ strategy configs."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

from api.services import agent_strategy_lab_service as lab
from api.services.strategy_plan_service import _safe_parameters
from api.services.strategy_version_service import StrategyVersionError, create_strategy_version
from api.services.strategy_workspace_repository import mapping_id
from mcp_server.strategy_qqq_0dte.config import Qqq0dteConfig


class PlanConfigError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


TEMPLATES = {
    "oa_orb_credit_60m_0dte": ("Option Alpha 风格 ORB 60 分钟信用价差", "oa_credit"),
    "iron_butterfly": ("铁蝶（四腿信用价差）", "iron_butterfly"),
    "iron_condor": ("铁鹰（四腿信用价差）", "iron_condor"),
    "opening_orb_retest_pro": ("ORB 开盘区间回踩突破 Pro", "orb_retest"),
    "reaction_zone_pro": ("反应区 Pro", "reaction_zone"),
    "reaction_zone": ("反应区", "reaction_zone"),
    "gamma_pro": ("Gamma Pro", "gamma_pro"),
    "gamma_scalping": ("Gamma 剥头皮", "gamma"),
    "morning_strangle_pro": ("早盘宽跨 Pro", "strangle"),
    "morning_strangle": ("早盘宽跨", "strangle"),
    "morning_double_strangle": ("早盘双宽跨", "strangle"),
    "morning_directional": ("早盘方向单", "strangle"),
    "multi_strategy": ("多策略优选", ""),
}
DEFAULTS = Qqq0dteConfig().to_dict()
_DRAFT_STORE_LOCK = threading.RLock()


def _field(key: str, label: str, group: str, kind: str = "number",
           minimum: float = 0, maximum: float = 1000, unit: str = "") -> dict[str, Any]:
    return {"key": key, "label": label, "group": group, "kind": kind,
            "min": minimum, "max": maximum, "unit": unit,
            "step": 1 if isinstance(DEFAULTS[key], int) and not isinstance(DEFAULTS[key], bool) else 0.01}


COMMON_FIELDS = [
    _field("max_trades_per_day", "每日开仓上限", "基础限制", minimum=1, maximum=100, unit="次"),
    _field("initial_option_contracts", "策略请求合约数（仍受执行限制）", "基础限制", minimum=1, maximum=100, unit="张"),
    _field("no_new_trades_after_enabled", "启用统一停止开仓时刻", "基础限制", "boolean"),
    _field("no_new_trades_after_hour_et", "停止开仓小时（美东）", "基础限制", maximum=23),
    _field("no_new_trades_after_minute_et", "停止开仓分钟（美东）", "基础限制", maximum=59),
    _field("option_flow_shadow_enabled", "记录期权流", "期权流", "boolean"),
    _field("option_flow_priority_enabled", "期权流参与候选排序", "期权流", "boolean"),
    _field("option_flow_signal_filter_shadow_enabled", "记录入场过滤判断", "期权流", "boolean"),
    _field("option_flow_signal_filter_enabled", "启用入场过滤", "期权流", "boolean"),
    _field("option_flow_lookback_minutes", "观察窗口", "期权流", minimum=2, maximum=120, unit="分钟"),
    _field("option_flow_max_age_seconds", "允许的数据年龄", "期权流", minimum=1, maximum=600, unit="秒"),
    _field("option_flow_min_contracts", "最少有效合约数", "期权流", minimum=1, maximum=1000),
    _field("option_flow_signal_filter_min_evidence", "最少冲突证据数", "期权流", minimum=1, maximum=3),
    _field("option_flow_signal_filter_direction_threshold", "方向阈值", "期权流", minimum=0.01, maximum=1),
    _field("option_flow_signal_filter_velocity_ratio", "成交加速倍数", "期权流", minimum=1, maximum=20),
    _field("option_flow_signal_filter_top_strike_share", "集中行权价占比", "期权流", "percent", minimum=1, maximum=100, unit="%"),
    _field("option_flow_signal_filter_greeks_enabled", "Greeks 参与过滤判断", "期权流", "boolean"),
]
PRO_FIELDS = [
    _field("pro_market_regime_enabled", "启用市场状态过滤", "信号保护", "boolean"),
    _field("pro_strategy_invalidation_enabled", "启用策略失效退出", "退出管理", "boolean"),
    _field("pro_trailing_profit_enabled", "启用移动止盈", "退出管理", "boolean"),
    _field("pro_trailing_activation_return", "移动止盈启动收益率", "退出管理", "percent", maximum=1000, unit="%"),
    _field("pro_trailing_drawdown_ratio", "盈利回撤比例", "退出管理", "percent", maximum=100, unit="%"),
]


def template_fields(variant: str) -> list[dict[str, Any]]:
    if variant not in TEMPLATES:
        raise PlanConfigError("不支持的策略模板。")
    fields = list(COMMON_FIELDS)
    prefix = TEMPLATES[variant][1]
    if not prefix:
        return fields
    fields.extend(_field(f"{prefix}_{suffix}_hhmm_et", label, "交易时段", "time") for suffix, label in
                  (("entry_start", "允许入场开始（美东）"), ("entry_end", "允许入场结束（美东）"), ("force_close", "强制退出（美东）")))
    if variant == "oa_orb_credit_60m_0dte":
        fields.extend([
            _field("oa_credit_opening_range_minutes", "开盘区间长度", "入场条件", minimum=60, maximum=120, unit="分钟"),
            _field("oa_credit_confirm_bars", "突破确认 K 线数", "入场条件", minimum=1, maximum=20),
            _field("oa_credit_breakout_buffer_pct", "突破缓冲", "入场条件", "percent", maximum=5, unit="%"),
            _field("oa_credit_min_range_pct", "最小开盘区间幅度", "入场条件", "percent", maximum=10, unit="%"),
            _field("oa_credit_wing_width", "保护翼宽", "价差选约", minimum=.5, maximum=20, unit="美元"),
            _field("oa_credit_short_otm_distance", "卖出腿最小虚值距离", "价差选约", maximum=20, unit="美元"),
            _field("oa_credit_min_net_credit", "最低组合净收入（每股）", "价差选约", minimum=.01, maximum=20, unit="美元"),
            _field("oa_credit_max_risk_usd", "组合最大风险（含往返费用）", "风险限制", minimum=1, maximum=10000, unit="美元"),
            _field("oa_credit_max_quote_age_seconds", "报价最大年龄", "报价质量", minimum=1, maximum=60, unit="秒"),
            _field("oa_credit_max_quote_skew_seconds", "两腿报价最大时间差", "报价质量", minimum=1, maximum=10, unit="秒"),
            _field("oa_credit_max_leg_spread", "单腿最大买卖价差", "报价质量", minimum=.01, maximum=1, unit="美元"),
            _field("oa_credit_slippage_per_leg", "每腿不利滑点", "成本", maximum=1, unit="美元"),
            _field("oa_credit_take_profit_fraction", "净收入止盈比例", "组合退出", "percent", minimum=1, maximum=99, unit="%"),
            _field("oa_credit_stop_loss_multiple", "平仓净支出止损倍数", "组合退出", minimum=1, maximum=10),
            _field("oa_credit_max_hold_minutes", "最大组合持仓时间", "组合退出", minimum=1, maximum=300, unit="分钟"),
            _field("oa_credit_order_timeout_seconds", "未完成委托撤单等待时间", "订单管理", minimum=10, maximum=300, unit="秒"),
        ])
        return fields
    if variant in {"iron_butterfly", "iron_condor"}:
        prefix = variant
        fields.extend([
            _field(f"{prefix}_min_net_credit", "最低组合净收入（每股）", "四腿选约", minimum=.01, maximum=20, unit="美元"),
            _field(f"{prefix}_max_risk_usd", "组合最大风险（含往返费用）", "风险限制", minimum=1, maximum=10000, unit="美元"),
            _field(f"{prefix}_max_quote_age_seconds", "报价最大年龄", "报价质量", minimum=1, maximum=60, unit="秒"),
            _field(f"{prefix}_max_quote_skew_seconds", "四腿报价最大时间差", "报价质量", minimum=1, maximum=10, unit="秒"),
            _field(f"{prefix}_max_leg_spread", "单腿最大买卖价差", "报价质量", minimum=.01, maximum=1, unit="美元"),
            _field(f"{prefix}_slippage_per_leg", "每腿不利滑点", "成本", maximum=1, unit="美元"),
            _field(f"{prefix}_take_profit_fraction", "净收入止盈比例", "组合退出", "percent", minimum=1, maximum=99, unit="%"),
            _field(f"{prefix}_stop_loss_multiple", "平仓净支出止损倍数", "组合退出", minimum=1, maximum=10),
            _field(f"{prefix}_max_hold_minutes", "最大组合持仓时间", "组合退出", minimum=1, maximum=390, unit="分钟"),
            _field(f"{prefix}_order_timeout_seconds", "未完成委托撤单等待时间", "订单管理", minimum=10, maximum=300, unit="秒"),
            _field(f"{prefix}_require_all_legs_filled", "必须四腿全部成交", "订单管理", "boolean"),
        ])
        if variant == "iron_butterfly":
            fields.extend([
                _field("iron_butterfly_center_offset", "中心行权价偏移", "四腿选约", minimum=-20, maximum=20, unit="美元"),
                _field("iron_butterfly_wing_width", "两侧保护翼宽", "四腿选约", minimum=.5, maximum=20, unit="美元"),
            ])
        else:
            fields.extend([
                _field("iron_condor_short_put_otm_distance", "卖出 Put 虚值距离", "四腿选约", minimum=.5, maximum=50, unit="美元"),
                _field("iron_condor_short_call_otm_distance", "卖出 Call 虚值距离", "四腿选约", minimum=.5, maximum=50, unit="美元"),
                _field("iron_condor_put_wing_width", "Put 保护翼宽", "四腿选约", minimum=.5, maximum=20, unit="美元"),
                _field("iron_condor_call_wing_width", "Call 保护翼宽", "四腿选约", minimum=.5, maximum=20, unit="美元"),
            ])
        return fields
    if variant in {"opening_orb_retest_pro", "gamma_pro", "gamma_scalping"}:
        fields.extend([
            _field(f"{prefix}_max_hold_minutes", "最大持仓时长", "退出管理", minimum=1, maximum=390, unit="分钟"),
            _field(f"{prefix}_hard_stop_loss_pct", "单腿硬止损", "退出管理", "percent", maximum=100, unit="%"),
            _field(f"{prefix}_take_profit_min_return" if variant == "gamma_scalping" else f"{prefix}_take_profit_return", "止盈收益率下限" if variant == "gamma_scalping" else "止盈收益率", "退出管理", "percent", maximum=1000, unit="%"),
            _field(f"{prefix}_call_otm_steps", "Call 虚值步数", "选约", maximum=50),
            _field(f"{prefix}_put_otm_steps", "Put 虚值步数", "选约", maximum=50),
        ])
    elif variant.startswith("reaction_zone"):
        fields.extend([
            _field("max_hold_minutes", "最大持仓时长", "退出管理", minimum=1, maximum=390, unit="分钟"),
            _field("take_profit_pct", "止盈收益率", "退出管理", "percent", maximum=1000, unit="%"),
            _field("stop_loss_pct", "止损收益率", "退出管理", "percent", maximum=100, unit="%"),
            _field("reaction_zone_half_width_pct", "反应区半宽", "信号保护", "percent", maximum=5, unit="%"),
            _field("volume_spike_multiplier", "放量倍数", "信号保护", minimum=0.1, maximum=20),
        ])
    elif variant == "morning_directional":
        fields.extend([
            _field("directional_take_profit_return", "止盈收益率", "退出管理", "percent", maximum=1000, unit="%"),
            _field("directional_stop_loss_pct", "止损收益率（0 关闭）", "退出管理", "percent", maximum=100, unit="%"),
            _field("directional_down_pct", "下跌触发幅度", "信号保护", "percent", maximum=20, unit="%"),
            _field("directional_up_pct", "上涨触发幅度", "信号保护", "percent", maximum=20, unit="%"),
        ])
    else:
        fields.extend([
            _field("strangle_take_profit_return", "组合止盈收益率", "退出管理", "percent", maximum=1000, unit="%"),
            _field("strangle_stop_loss_return", "组合止损收益率（0 关闭）", "退出管理", "percent", maximum=100, unit="%"),
            _field("strangle_stop_loss_cooldown_minutes", "组合止损冷静期", "退出管理", maximum=390, unit="分钟"),
        ])
    if variant == "opening_orb_retest_pro":
        fields.extend([
            _field("orb_retest_opening_range_minutes", "开盘区间长度", "信号保护", minimum=1, maximum=60, unit="分钟"),
            _field("orb_retest_breakout_confirm_bars", "突破确认 K 线数", "信号保护", minimum=1, maximum=20),
            _field("orb_retest_retest_tolerance_pct", "回踩容差", "信号保护", "percent", maximum=5, unit="%"),
            _field("orb_retest_volume_ratio_min", "最低量比", "信号保护", minimum=0.1, maximum=20),
        ])
    if variant.endswith("_pro"):
        fields.extend(PRO_FIELDS)
    return fields


def _context(owner_id: str, instance: str, root: Path | None) -> tuple[Path, Path]:
    if instance not in {"0dte", "1dte"} or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{2,79}", owner_id):
        raise PlanConfigError("无效的用户或策略实例。")
    root = (root or lab.default_root()).resolve()
    directory = root / "data" / "owners" / owner_id
    if not directory.resolve().is_relative_to(root):
        raise PlanConfigError("无效的配置目录。")
    return root, directory


def _read(path: Path, *, optional: bool = False) -> dict[str, Any]:
    if optional and not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, OSError):
        raise PlanConfigError(f"{path.name} 无法读取，请先核对原有配置或草稿。", 409) from None


def _base(directory: Path, instance: str, owner_id: str) -> dict[str, Any]:
    value = _read(directory / f"qqq_{instance}" / "live_worker_config.json")
    if value.get("owner_id") not in (None, "", owner_id) or not isinstance(value.get("strategy_config"), dict):
        raise PlanConfigError("配置归属或策略参数无效，请先在原有策略页核对。", 409)
    return value


def _fingerprint(value: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _base_revision(config: dict[str, Any]) -> str:
    # Arming observations is expected between validation and approval. All
    # execution settings, account bindings and strategy parameters stay pinned.
    try:
        return _fingerprint({key: value for key, value in config.items() if key != "shadow_candidate"})
    except ValueError:
        raise PlanConfigError("原配置包含无效数值，请先在原策略页核对。", 409) from None


def _write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _draft_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    # Serialize initialization before taking the cross-process byte lock.
    with _DRAFT_STORE_LOCK, (directory / "draft.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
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


def editor_state(*, owner_id: str, instance: str, root: Path | None = None) -> dict[str, Any]:
    _, directory = _context(owner_id, instance, root)
    config = _base(directory, instance, owner_id)
    draft = _read(directory / "strategy_plans" / instance / "draft.json", optional=True)
    return {"ok": True, "instance": instance, "owner_id": owner_id,
            "base_revision": _base_revision(config), "account_id": config.get("account_id"),
            "parameters": _safe_parameters(config["strategy_config"]),
            "templates": [{"id": key, "label": value[0], "fields": template_fields(key)} for key, value in TEMPLATES.items() if instance == "0dte" or key != "oa_orb_credit_60m_0dte"],
            "defaults": {key: DEFAULTS[key] for key in {"strategy_variant", "multi_strategy_variants"} | {field["key"] for variant in TEMPLATES for field in template_fields(variant)}},
            "draft": draft or None}


def _convert(field: dict[str, Any], value: Any) -> Any:
    kind = field["kind"]
    if kind == "boolean":
        if type(value) is not bool:
            raise PlanConfigError(f"{field['label']} 必须是开启或关闭。")
        return value
    if kind == "time":
        if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
            raise PlanConfigError(f"{field['label']} 必须是 HH:MM。")
        return value
    if type(value) not in (int, float) or not math.isfinite(value) or not field["min"] <= value <= field["max"]:
        raise PlanConfigError(f"{field['label']} 必须在 {field['min']} 至 {field['max']} 之间。")
    if type(DEFAULTS[field["key"]]) is int and value != int(value):
        raise PlanConfigError(f"{field['label']} 必须是整数。")
    return float(value) / 100 if kind == "percent" else int(value) if type(DEFAULTS[field["key"]]) is int else float(value)


def _adapt(config: dict[str, Any], body: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    variant = body.get("template_id")
    if not isinstance(variant, str) or variant not in TEMPLATES:
        raise PlanConfigError("请选择现有策略模板。")
    changes = body.get("changes", {})
    if not isinstance(changes, dict) or len(changes) > 300:
        raise PlanConfigError("修改参数格式无效。")
    original = config["strategy_config"]
    target = copy.deepcopy(original)
    if variant != original.get("strategy_variant", DEFAULTS["strategy_variant"]):
        target["strategy_variant"] = variant
    variants = str(target.get("multi_strategy_variants", DEFAULTS["multi_strategy_variants"])).split(",")
    variants = [name.strip() for name in variants if name.strip()]
    if variant == "multi_strategy" and (not variants or any(name not in TEMPLATES or name in {"multi_strategy", "oa_orb_credit_60m_0dte"} for name in variants)):
        raise PlanConfigError("现有多策略列表无法映射，请先在原策略页核对。")
    field_map = {field["key"]: field for field in template_fields(variant)}
    if variant == "multi_strategy":
        for name in variants:
            for field in template_fields(name):
                field_map[f"multi_strategy_strategy_configs.{name}.{field['key']}"] = field
    # Shared edits must take effect before comparing inherited override values;
    # the JSON object's insertion order must not change the resulting strategy.
    for key in sorted(changes, key=lambda item: ("." in item, item)):
        value = changes[key]
        field = field_map.get(key)
        if not field:
            raise PlanConfigError(f"不允许通过统一表单修改参数：{key}")
        converted = _convert(field, value)
        current: Any = target
        for part in key.split(".")[:-1]:
            if part in current and not isinstance(current[part], dict):
                raise PlanConfigError("原有独立策略配置格式无效。", 409)
            current = current.get(part, {})
        leaf = key.split(".")[-1]
        inherited = target.get(leaf, DEFAULTS[leaf]) if "." in key else DEFAULTS[leaf]
        if converted != current.get(leaf, inherited):
            destination = target
            for part in key.split(".")[:-1]:
                destination = destination.setdefault(part, {})
            destination[leaf] = converted
    # Validate the engine's effective config, including variant overrides.
    cfg = Qqq0dteConfig.from_dict(target)
    if variant == "oa_orb_credit_60m_0dte":
        from mcp_server.strategy_qqq_0dte.credit_spread import validate_config
        try:
            validate_config(cfg)
        except ValueError as exc:
            raise PlanConfigError(str(exc)) from None
    if variant == "iron_butterfly" and cfg.iron_butterfly_wing_width <= 0:
        raise PlanConfigError("铁蝶：保护翼宽必须大于 0。")
    if variant == "iron_condor" and any(value <= 0 for value in (
        cfg.iron_condor_short_put_otm_distance,
        cfg.iron_condor_short_call_otm_distance,
        cfg.iron_condor_put_wing_width,
        cfg.iron_condor_call_wing_width,
    )):
        raise PlanConfigError("铁鹰：卖出腿虚值距离和两侧保护翼宽必须大于 0。")
    for name in variants if variant == "multi_strategy" else [variant]:
        effective = cfg.for_variant(name) if variant == "multi_strategy" else cfg
        prefix = TEMPLATES[name][1]
        start, end, close = [getattr(effective, f"{prefix}_{suffix}_hhmm_et") for suffix in ("entry_start", "entry_end", "force_close")]
        if not all(isinstance(value, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in (start, end, close)) or not start < end < close:
            raise PlanConfigError(f"{TEMPLATES[name][0]}：入场开始须早于入场结束，入场结束须早于强制退出。")
        if effective.option_flow_signal_filter_enabled and not (effective.option_flow_shadow_enabled and effective.option_flow_signal_filter_shadow_enabled):
            raise PlanConfigError(f"{TEMPLATES[name][0]}：启用入场过滤时，必须同时记录期权流及过滤判断。")
        if effective.option_flow_priority_enabled and not effective.option_flow_shadow_enabled:
            raise PlanConfigError("期权流参与排序时，必须同时记录期权流。")
    return target, lab.build_config_diff(original, target)


def preview_config(body: dict[str, Any], *, owner_id: str, instance: str, root: Path | None = None) -> dict[str, Any]:
    if instance != "0dte" and body.get("template_id") == "oa_orb_credit_60m_0dte":
        raise PlanConfigError("信用价差模板仅支持 QQQ 0DTE。")
    _, directory = _context(owner_id, instance, root)
    config = _base(directory, instance, owner_id)
    if body.get("base_revision") != _base_revision(config):
        raise PlanConfigError("账户或原配置已变化，请重新载入后核对修改。", 409)
    target, diff = _adapt(config, body)
    return {"ok": True, "instance": instance, "base_revision": body["base_revision"],
            "target_hash": lab._strategy_config_fingerprint(target), "diff": diff,
            "parameters": _safe_parameters(target), "orders_sent": False, "worker_started": False}


def save_draft(body: dict[str, Any], *, owner_id: str, instance: str, root: Path | None = None) -> dict[str, Any]:
    root, directory = _context(owner_id, instance, root)
    draft_dir = directory / "strategy_plans" / instance
    with _draft_lock(draft_dir):
        old = _read(draft_dir / "draft.json", optional=True)
        if type(body.get("revision")) is not int or body["revision"] != old.get("revision", 0):
            raise PlanConfigError("草稿已在其他页面更新，请重新载入。", 409)
        preview = preview_config(body, owner_id=owner_id, instance=instance, root=root)
        draft = {"revision": old.get("revision", 0) + 1, "owner_id": owner_id, "instance": instance,
                 "updated_at": lab._now_iso(), "template_id": body["template_id"],
                 "base_revision": preview["base_revision"], "target_hash": preview["target_hash"],
                 "changes": body.get("changes", {}), "diff": preview["diff"]}
        _write(draft_dir / "draft.json", draft)
    return {"ok": True, "draft": draft, "orders_sent": False, "worker_started": False}


def submit_draft(body: dict[str, Any], *, owner_id: str, instance: str, root: Path | None = None) -> dict[str, Any]:
    root, directory = _context(owner_id, instance, root)
    draft_dir = directory / "strategy_plans" / instance
    with _draft_lock(draft_dir):
        draft = _read(draft_dir / "draft.json")
        if type(body.get("revision")) is not int or body["revision"] != draft.get("revision"):
            raise PlanConfigError("草稿版本已变化，请重新载入。", 409)
        preview = preview_config(draft, owner_id=owner_id, instance=instance, root=root)
        if not preview["diff"]:
            raise PlanConfigError("草稿没有参数变化，无需提交验证。")
        run_id = "aslp_" + _fingerprint({"owner": owner_id, "instance": instance, "draft": {key: value for key, value in draft.items() if key != "submission"}})[:20]
        candidate_id = f"plan_{draft['revision']}"
        run_path = directory / "agent_strategy_lab" / "plan_runs" / f"{run_id}.json"
        if not run_path.exists():
            config = _base(directory, instance, owner_id)
            if _base_revision(config) != draft["base_revision"]:
                raise PlanConfigError("账户或原配置已变化，请重新载入后核对修改。", 409)
            target, _ = _adapt(config, draft)
            patch = {key: value for key, value in target.items() if key not in config["strategy_config"] or value != config["strategy_config"][key]}
            origin = {"owner_id": owner_id, "instance": instance, "revision": draft["revision"],
                      "base_revision": draft["base_revision"], "target_hash": preview["target_hash"]}
            plan_id = mapping_id("plan", owner_id, instance, "default")
            experiment_id = mapping_id("experiment", owner_id, instance, run_id)
            workspace_candidate_id = mapping_id("candidate", owner_id, instance, run_id, candidate_id)
            parent_version_id = mapping_id(
                "version",
                plan_id,
                lab._strategy_config_fingerprint(_safe_parameters(config["strategy_config"])),
                "legacy_live_worker_config",
                f"data/owners/{owner_id}/qqq_{instance}/live_worker_config.json",
            )
            try:
                version = create_strategy_version(
                    owner_id=owner_id,
                    instance=instance,
                    plan_id=plan_id,
                    config=target,
                    origin="draft_submit",
                    operation="draft_submit",
                    source_ref=f"run:{run_id}:candidate:{candidate_id}",
                    idempotency_key=f"draft_submit:{run_id}:{candidate_id}",
                    parent_version_id=parent_version_id,
                    experiment_id=experiment_id,
                    candidate_id=workspace_candidate_id,
                    metadata={"template_id": draft["template_id"], "revision": draft["revision"]},
                    root=root,
                )
            except StrategyVersionError as exc:
                raise PlanConfigError(str(exc), exc.status) from exc
            candidate = {"candidate_id": candidate_id, "title": f"{TEMPLATES[draft['template_id']][0]} · 配置草稿 {draft['revision']}",
                         "generator": "user_plan", "strategy_config": target, "strategy_config_patch": patch,
                         "plan_origin": origin, "strategy_version_id": version["version_id"],
                         "workspace_candidate_id": workspace_candidate_id,
                         "validation": {"passed": False, "blockers": ["请先运行候选验证。"]}}
            run = {"schema": lab.LAB_SCHEMA_VERSION, "run_id": run_id, "owner_id": owner_id, "instance": instance,
                   "created_at": lab._now_iso(), "status": "pending_validation", "plan_origin": origin,
                   "experiment_id": experiment_id, "strategy_version_id": version["version_id"],
                   "request": {"instance": instance, "strategy_variant": draft["template_id"],
                               "validation_windows_days": [60, 120, 180], "kline": "1m", "rth_only": True,
                               "validation_mode": "real_option_walk_forward"},
                   "candidates": [candidate], "pipeline": [{"stage": "validation", "label": "候选验证", "status": "pending"}]}
            _write(run_path, run)
        else:
            # A legacy submission may already exist without the phase-two
            # version link. Add the link once while preserving its candidate
            # and validation history.
            existing_run = _read(run_path)
            existing_candidates = existing_run.get("candidates") if isinstance(existing_run.get("candidates"), list) else []
            existing_candidate = next((row for row in existing_candidates if isinstance(row, dict) and str(row.get("candidate_id") or "") == candidate_id), None)
            if isinstance(existing_candidate, dict) and not existing_candidate.get("strategy_version_id") and isinstance(existing_candidate.get("strategy_config"), dict):
                workspace_candidate_id = mapping_id("candidate", owner_id, instance, run_id, candidate_id)
                try:
                    version = create_strategy_version(
                        owner_id=owner_id,
                        instance=instance,
                        plan_id=mapping_id("plan", owner_id, instance, "default"),
                        config=existing_candidate["strategy_config"],
                        origin="legacy_draft_submit",
                        operation="draft_submit",
                        source_ref=f"run:{run_id}:candidate:{candidate_id}",
                        idempotency_key=f"draft_submit:{run_id}:{candidate_id}",
                        experiment_id=mapping_id("experiment", owner_id, instance, run_id),
                        candidate_id=workspace_candidate_id,
                        root=root,
                    )
                except StrategyVersionError as exc:
                    raise PlanConfigError(str(exc), exc.status) from exc
                existing_candidate["strategy_version_id"] = version["version_id"]
                existing_candidate["workspace_candidate_id"] = workspace_candidate_id
                existing_run["strategy_version_id"] = version["version_id"]
                _write(run_path, existing_run)
        submission = {"run_id": run_id, "candidate_id": candidate_id,
                      "href": f"/agent-strategy-lab?instance={instance}&run_id={run_id}"}
        if draft.get("submission") != submission:
            _write(draft_dir / "draft.json", {**draft, "submission": submission})
    return {"ok": True, **submission, "orders_sent": False, "worker_started": False}


def check_plan_candidate(run: dict[str, Any], candidate: dict[str, Any], *, root: Path,
                         owner_id: str | None, approving: bool = False) -> None:
    origin = candidate.get("plan_origin") or run.get("plan_origin")
    if not origin:
        return
    try:
        if not isinstance(origin, dict) or origin.get("owner_id") != owner_id or run.get("owner_id") != owner_id or origin.get("instance") != run.get("instance"):
            raise PlanConfigError("策略草稿归属不匹配。", 403)
        _, directory = _context(owner_id, run["instance"], root)
        config = _base(directory, run["instance"], owner_id)
        draft = _read(directory / "strategy_plans" / run["instance"] / "draft.json")
        if draft.get("revision") != origin.get("revision") or draft.get("target_hash") != origin.get("target_hash"):
            raise PlanConfigError("草稿已更新，请重新提交候选验证。", 409)
        if _base_revision(config) != origin.get("base_revision"):
            raise PlanConfigError("账户或原配置已变化，请重新载入并验证草稿。", 409)
        target = {**config["strategy_config"], **candidate.get("strategy_config_patch", {})}
        if lab._strategy_config_fingerprint(target) != origin.get("target_hash") or lab._strategy_config_fingerprint(candidate.get("strategy_config")) != origin.get("target_hash"):
            raise PlanConfigError("候选参数与配置草稿不一致，请返回统一配置编辑。", 409)
        if approving and (not candidate.get("validation", {}).get("passed") or candidate.get("plan_validated_hash") != origin.get("target_hash")):
            raise PlanConfigError("配置草稿必须通过对应参数的候选验证后才能批准。", 409)
    except PlanConfigError as exc:
        raise lab.AgentStrategyLabError(f"strategy_plan_conflict:{exc}") from exc


def check_plan_revalidation(run: dict[str, Any], candidate: dict[str, Any], payload: dict[str, Any], *, root: Path, owner_id: str | None) -> None:
    if not (candidate.get("plan_origin") or run.get("plan_origin")):
        return
    check_plan_candidate(run, candidate, root=root, owner_id=owner_id)
    if payload.get("instance", run["instance"]) != run["instance"] or any(payload.get(key) is not None for key in ("edited_strategy_config_patch", "strategy_config_patch_override")):
        raise lab.AgentStrategyLabError("strategy_plan_conflict:请返回统一配置编辑参数或切换实例，再重新提交验证。")


def plan_approval_history(root: Path, owner_id: str) -> list[dict[str, Any]]:
    """Do not overwrite unreadable history or copy another owner's fallback."""
    try:
        value = _read(root / "data" / "owners" / owner_id / "agent_strategy_lab" / "approvals.json", optional=True)
        rows = value.get("approvals", [])
        if not isinstance(rows, list) or any(not isinstance(row, dict) or row.get("owner_id") not in (None, "", owner_id) for row in rows):
            raise PlanConfigError("审批历史格式或归属异常，请先核对后再批准。", 409)
        return rows
    except PlanConfigError as exc:
        raise lab.AgentStrategyLabError(f"strategy_plan_conflict:{exc}") from exc
