"""可配置参数：关键位、闸门、信号阈值、出场与回测。"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any


@dataclass
class Qqq0dteConfig:
    """QQQ 0DTE 策略参数（可 JSON 序列化后给 API）。"""

    symbol: str = "QQQ.US"
    # 标的 K 线时间解释：naive datetime 视为该时区（服务器 K 线缓存 JSON 多为无时区 ISO，按 UTC 墙钟存）
    assume_bars_timezone: str = "UTC"

    # 会话
    rth_open_hour: int = 9
    rth_open_minute: int = 30
    rth_close_hour: int = 16
    rth_close_minute: int = 0
    no_trade_first_minutes: int = 2
    restricted_opening_minutes: int = 5
    # 美东时间：超过该时刻后禁止新开仓（平仓不受影响）；关闭则不限
    no_new_trades_after_enabled: bool = False
    no_new_trades_after_hour_et: int = 12
    no_new_trades_after_minute_et: int = 0
    max_hold_minutes: int = 60
    max_trades_per_day: int = 2
    reaction_zone_entry_start_hhmm_et: str = "09:35"
    reaction_zone_entry_end_hhmm_et: str = "15:30"
    reaction_zone_force_close_hhmm_et: str = "15:45"

    # 反应区（占价位比例）
    reaction_zone_half_width_pct: float = 0.0008
    # 心理整数网格步长（如 2.5 → 570, 572.5…）
    psychological_step: float = 2.5
    psychological_levels_max: int = 12

    # 成交量
    volume_lookback_bars: int = 20
    volume_spike_multiplier: float = 2.0

    # 形态确认
    breakout_hold_bars: int = 2
    reversal_pullback_pct: float = 0.0015

    # Reaction Zone Pro: anti-chase filters on top of reaction-zone signals.
    reaction_zone_pro_max_chase_pct: float = 0.0015
    reaction_zone_pro_max_vwap_deviation_pct: float = 0.004
    reaction_zone_pro_wick_ratio_max: float = 0.45
    reaction_zone_pro_overheat_lookback_bars: int = 4
    reaction_zone_pro_overheat_move_pct: float = 0.003
    reaction_zone_pro_require_pullback_confirm: bool = False
    reaction_zone_pro_pullback_tolerance_pct: float = 0.0008
    reaction_zone_pro_require_vwap_direction: bool = True
    reaction_zone_pro_vwap_direction_tolerance_pct: float = 0.0005
    reaction_zone_pro_neutralize_repaired_opening_bias: bool = True
    reaction_zone_pro_dynamic_bias_enabled: bool = True
    reaction_zone_pro_dynamic_bias_min_minutes: int = 8
    reaction_zone_pro_dynamic_bias_break_pct: float = 0.001
    reaction_zone_pro_dynamic_bias_volume_ratio_min: float = 1.2
    reaction_zone_pro_dynamic_bias_vwap_confirm: bool = True

    # Opening ORB Retest Pro: 5-minute opening range breakout followed by a
    # level retest. The strategy emits one defined-direction option intent;
    # multi-leg debit spreads remain a future execution-model extension.
    orb_retest_entry_start_hhmm_et: str = "09:36"
    orb_retest_entry_end_hhmm_et: str = "10:15"
    orb_retest_force_close_hhmm_et: str = "15:45"
    orb_retest_opening_range_minutes: int = 5
    orb_retest_breakout_buffer_pct: float = 0.0002
    orb_retest_retest_tolerance_pct: float = 0.0008
    orb_retest_breakout_confirm_bars: int = 2
    orb_retest_volume_ratio_min: float = 1.2
    orb_retest_vwap_tolerance_pct: float = 0.0003
    orb_retest_max_chase_pct: float = 0.0015
    orb_retest_overheat_lookback_bars: int = 3
    orb_retest_overheat_move_pct: float = 0.003
    orb_retest_call_otm_steps: int = 0
    orb_retest_put_otm_steps: int = 0
    orb_retest_max_hold_minutes: int = 20
    orb_retest_hard_stop_loss_pct: float = 0.35
    orb_retest_take_profit_return: float = 0.60

    # Option Alpha 风格 ORB 公开规则研究模板。它只用于研究和回测，
    # 通过 controller 映射到现有 ORB 单腿执行代理；信用价差执行另行实现。
    oa_orb_min_range_pct: float = 0.002
    oa_orb_public_rule_version: str = "2026-10-public-example"

    # Actual credit spread model; kept separate from the single-leg research proxy.
    oa_credit_entry_start_hhmm_et: str = "10:30"
    oa_credit_entry_end_hhmm_et: str = "12:00"
    oa_credit_force_close_hhmm_et: str = "15:30"
    oa_credit_opening_range_minutes: int = 60
    oa_credit_confirm_bars: int = 2
    oa_credit_breakout_buffer_pct: float = 0.0002
    oa_credit_min_range_pct: float = 0.002
    oa_credit_wing_width: float = 2.0
    oa_credit_short_otm_distance: float = 1.0
    oa_credit_min_net_credit: float = 0.30
    oa_credit_max_risk_usd: float = 250.0
    oa_credit_max_quote_age_seconds: int = 30
    oa_credit_max_quote_skew_seconds: int = 5
    oa_credit_max_leg_spread: float = 0.15
    oa_credit_slippage_per_leg: float = 0.02
    oa_credit_take_profit_fraction: float = 0.50
    oa_credit_stop_loss_multiple: float = 2.0
    oa_credit_max_hold_minutes: int = 120
    oa_credit_order_timeout_seconds: int = 60

    # 四腿组合研究模板。它们只进入统一配置和研究流程；在独立的
    # 原生四腿下单、组合持仓和券商核对完成前，不允许当前 Worker 加载。
    iron_butterfly_entry_start_hhmm_et: str = "10:00"
    iron_butterfly_entry_end_hhmm_et: str = "14:30"
    iron_butterfly_force_close_hhmm_et: str = "15:45"
    iron_butterfly_center_offset: float = 0.0
    iron_butterfly_wing_width: float = 2.0
    iron_butterfly_min_net_credit: float = 0.30
    iron_butterfly_max_risk_usd: float = 250.0
    iron_butterfly_max_quote_age_seconds: int = 30
    iron_butterfly_max_quote_skew_seconds: int = 5
    iron_butterfly_max_leg_spread: float = 0.15
    iron_butterfly_slippage_per_leg: float = 0.02
    iron_butterfly_take_profit_fraction: float = 0.50
    iron_butterfly_stop_loss_multiple: float = 2.0
    iron_butterfly_max_hold_minutes: int = 120
    iron_butterfly_order_timeout_seconds: int = 60
    iron_butterfly_require_all_legs_filled: bool = True

    iron_condor_entry_start_hhmm_et: str = "10:00"
    iron_condor_entry_end_hhmm_et: str = "14:30"
    iron_condor_force_close_hhmm_et: str = "15:45"
    iron_condor_short_put_otm_distance: float = 2.0
    iron_condor_short_call_otm_distance: float = 2.0
    iron_condor_put_wing_width: float = 2.0
    iron_condor_call_wing_width: float = 2.0
    iron_condor_min_net_credit: float = 0.30
    iron_condor_max_risk_usd: float = 250.0
    iron_condor_max_quote_age_seconds: int = 30
    iron_condor_max_quote_skew_seconds: int = 5
    iron_condor_max_leg_spread: float = 0.15
    iron_condor_slippage_per_leg: float = 0.02
    iron_condor_take_profit_fraction: float = 0.50
    iron_condor_stop_loss_multiple: float = 2.0
    iron_condor_max_hold_minutes: int = 120
    iron_condor_order_timeout_seconds: int = 60
    iron_condor_require_all_legs_filled: bool = True

    # Shared Pro market-state gate: skip quiet/choppy conditions and require
    # a directional trend aligned with the proposed Call/Put entry.
    pro_market_regime_enabled: bool = True
    pro_market_regime_lookback_bars: int = 6
    pro_market_regime_min_range_pct: float = 0.001
    pro_market_regime_min_efficiency: float = 0.45

    # Shared exits for reaction-zone Pro, morning-strangle Pro and Gamma Pro.
    pro_strategy_invalidation_enabled: bool = True
    pro_strategy_invalidation_confirm_bars: int = 2
    pro_strategy_invalidation_vwap_tolerance_pct: float = 0.0005
    pro_trailing_profit_enabled: bool = True
    pro_trailing_activation_return: float = 0.20
    pro_trailing_drawdown_ratio: float = 0.30

    # 缺口阈值（相对昨收比例）
    gap_threshold_pct: float = 0.002

    # 选约：OTM 方向上的行权价步长（QQQ 常见 1 点）
    strike_step: float = 1.0
    call_strikes_otm: int = 0
    put_strikes_otm: int = 0

    # 定价（合成）
    risk_free_rate: float = 0.052
    dividend_yield: float = 0.0
    vol_window_bars: int = 30
    min_sigma: float = 0.12
    # 0DTE：到期时刻（美东）默认 16:00
    option_expiry_hour_et: int = 16
    option_expiry_minute_et: int = 0

    # 出场
    take_profit_pct: float = 0.40
    stop_loss_pct: float = 0.35
    # 滑点：按期权价的比例恶化成交价（买入 +，卖出 -）
    option_slippage_pct: float = 0.05

    # 回测
    initial_option_contracts: int = 1
    contract_multiplier: int = 100

    # 日志
    log_decisions: bool = True

    # 策略变体：reaction_zone=反应区+成交量单边；morning_strangle=早盘宽跨；
    # morning_double_strangle=早盘双宽跨；morning_directional=早盘涨跌幅阈值单边；
    # gamma_scalping=开盘突破/回归的剥头皮
    strategy_variant: str = "reaction_zone"
    # Multi Strategy: evaluate variants in order while flat; the first strategy
    # that opens a position becomes the entry strategy for that position.
    multi_strategy_variants: str = "morning_strangle_pro,reaction_zone_pro,gamma_pro"
    # Candidate score diagnostics; disabling this only hides score snapshots.
    multi_strategy_scoring_shadow_enabled: bool = True
    # When enabled, valid candidates are selected by score descending, then by
    # their configured order as the deterministic tie-breaker.
    multi_strategy_scoring_priority_enabled: bool = True
    # Option-flow metrics are collected into diagnostics first. They remain
    # shadow-only until enough live observations justify enabling priority use.
    option_flow_shadow_enabled: bool = True
    option_flow_priority_enabled: bool = False
    option_flow_db_path: str = ""
    option_flow_lookback_minutes: int = 5
    option_flow_max_age_seconds: float = 180.0
    option_flow_min_contracts: int = 4
    option_flow_score_max_adjustment: float = 0.12
    # Post-signal flow gate records support/conflict evidence independently
    # from the active veto switch below.
    option_flow_signal_filter_shadow_enabled: bool = True
    # When enabled, a strong directional conflict vetoes this entry signal.
    # Keep disabled by default so existing deployments remain observation-only.
    option_flow_signal_filter_enabled: bool = False
    # Greeks are first observed in shadow mode; enable explicitly before they
    # contribute conflict/support evidence to the active entry gate.
    option_flow_signal_filter_greeks_enabled: bool = False
    option_flow_signal_filter_greeks_min_contracts: int = 4
    option_flow_signal_filter_delta_threshold: float = 0.25
    option_flow_signal_filter_gamma_threshold: float = 0.25
    option_flow_signal_filter_min_evidence: int = 2
    option_flow_signal_filter_direction_threshold: float = 0.35
    option_flow_signal_filter_neutral_direction_threshold: float = 0.55
    option_flow_signal_filter_velocity_ratio: float = 1.25
    option_flow_signal_filter_top_strike_share: float = 0.20
    option_flow_signal_filter_neutral_balance: float = 0.35
    option_flow_rt_context: dict[str, Any] = field(default_factory=dict)
    # Multi Strategy: optional per-variant overrides.  Keys absent from an
    # override inherit the shared Qqq0dteConfig value for backward compatibility.
    multi_strategy_strategy_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 早盘宽跨（美东绝对时刻，格式 "HH:MM"，如 09:35）
    strangle_entry_start_hhmm_et: str = "09:35"
    strangle_entry_end_hhmm_et: str = "10:00"
    strangle_force_close_hhmm_et: str = "12:00"
    # 相对前收涨跌幅绝对值不超过该值才开仓（如 0.003 = 0.3%）
    strangle_range_pct: float = 0.003
    # 组合权利金盈亏率阈值：(已实现平仓金额 + 剩余腿 bid 合计 - 原始两腿开仓 ask 合计) / 原始两腿开仓 ask 合计；不含手续费
    strangle_take_profit_return: float = 1.0
    # 组合止损阈值：当组合盈亏率 <= -该值触发平仓；0 表示关闭该规则
    strangle_stop_loss_return: float = 0.0
    # 组合止损冷静期（分钟）：开仓后该时长内不触发组合止损；0 表示不启用
    strangle_stop_loss_cooldown_minutes: int = 0
    # 单腿止盈/止损（相对该腿开仓成本 call_entry_px/put_entry_px）；0 表示关闭该规则。与组合止盈、强平时刻独立判断。
    # strangle_leg_take_profit_pct 为旧字段；新配置优先使用长腿/短腿止盈，缺省时兼容旧字段。
    strangle_leg_take_profit_pct: float = 0.0
    strangle_long_leg_take_profit_pct: float = 0.0
    strangle_short_leg_take_profit_pct: float = 0.0
    strangle_leg_stop_loss_pct: float = 0.0
    # 回测无真实 bid：用 K 线哪一档近似标的现价（open/high/low/close）；实盘应以行情 bid 为准
    strangle_underlying_field: str = "low"

    # Morning Strangle Pro: wait for the opening range, infer direction, then put
    # the near OTM leg on the expected move side and the far OTM leg on the other side.
    strangle_pro_near_leg_otm_steps: int = 1
    strangle_pro_far_leg_otm_steps: int = 7
    strangle_pro_opening_range_minutes: int = 5
    strangle_pro_max_opening_range_pct: float = 0.012
    strangle_pro_min_opening_range_pct: float = 0.0
    strangle_pro_breakout_buffer_pct: float = 0.0002
    strangle_pro_breakout_confirm_bars: int = 2
    strangle_pro_false_break_reclaim_pct: float = 0.0
    strangle_pro_overheat_lookback_bars: int = 3
    strangle_pro_overheat_move_pct: float = 0.003
    strangle_pro_direction_confidence_threshold: float = 0.60
    strangle_pro_volume_ratio_min: float = 1.0
    strangle_pro_vwap_max_deviation_pct: float = 0.006
    strangle_pro_underlying_field: str = "close"
    strangle_pro_dynamic_bias_enabled: bool = True
    strangle_pro_dynamic_bias_min_minutes: int = 8
    strangle_pro_dynamic_bias_break_pct: float = 0.001
    strangle_pro_dynamic_bias_volume_ratio_min: float = 1.2
    strangle_pro_dynamic_bias_vwap_confirm: bool = True

    # 早盘双宽跨：Call/Put 各一条长腿和一条短腿。长短腿由 OTM 步长配置显式指定。
    # 单腿止盈按四条腿分别配置；单腿止损不拆；组合止盈/止损按四条腿合计权利金口径。
    double_strangle_call_long_strikes_otm: int = 2
    double_strangle_call_short_strikes_otm: int = 1
    double_strangle_put_long_strikes_otm: int = 2
    double_strangle_put_short_strikes_otm: int = 1
    double_strangle_call_long_leg_take_profit_pct: float = 1.0
    double_strangle_call_short_leg_take_profit_pct: float = 0.35
    double_strangle_put_long_leg_take_profit_pct: float = 1.0
    double_strangle_put_short_leg_take_profit_pct: float = 0.35
    double_strangle_single_leg_stop_loss_pct: float = 0.35
    double_strangle_combo_take_profit_pct: float = 0.60
    double_strangle_combo_stop_loss_pct: float = 0.30
    double_strangle_max_total_debit: float = 0.0
    double_strangle_require_all_legs_filled: bool = True

    # 早盘方向单：与宽跨共用 strangle_entry_* 开仓窗、strangle_force_close_hhmm_et 强平、strangle_underlying_field
    # 相对前收 chg：chg <= -directional_down_pct 买入 Call；chg >= directional_up_pct 买入 Put（默认均为 1%）
    directional_down_pct: float = 0.01
    directional_up_pct: float = 0.01
    # 单腿权利金盈亏率 (bid−ask 近似)/ask，不含手续费；默认 1.0=+100%
    directional_take_profit_return: float = 1.0
    # 单腿止损：亏损比例 ≥ 该阈值则平仓，(last 盯市价−entry)/entry ≤ −threshold；0 表示关闭（与宽跨单腿止损口径一致）
    directional_stop_loss_pct: float = 0.0

    # Gamma Scalping（单腿）
    gamma_entry_start_hhmm_et: str = "09:30"
    gamma_entry_end_hhmm_et: str = "10:00"
    gamma_force_close_hhmm_et: str = "14:00"
    gamma_max_hold_minutes: int = 15
    gamma_hard_stop_loss_pct: float = 0.30
    gamma_take_profit_min_return: float = 0.50
    gamma_take_profit_max_return: float = 1.00
    # 选约以近 ATM 或 1-2 档 OTM 近似 Delta 0.40-0.45（当前无链上 Greeks）
    gamma_call_otm_steps: int = 1
    gamma_put_otm_steps: int = 1
    # True：开盘窗口内 spot>=昨高 → long_call；spot<=昨低 → long_put（与 VWAP 回归分支独立）
    gamma_require_breakout_prev_day: bool = True
    gamma_require_vix_rising: bool = True
    gamma_vix_rising_min_pct: float = 0.30
    gamma_enable_vwap_reversion: bool = True
    gamma_vwap_deviation_pct: float = 0.003
    gamma_require_leader_confirmation: bool = True
    gamma_leader_min_move_pct: float = 0.60
    gamma_leader_lag_minutes: int = 2
    gamma_leader_lag_pct: float = 0.10
    # 实盘轮询时填充的实时上下文（百分数口径，如 +0.5 表示 +0.5%）
    gamma_vix_symbol: str = "VIX.US"
    gamma_leader_symbol_1: str = "NVDA.US"
    gamma_leader_symbol_2: str = "TSLA.US"
    gamma_rt_vix_change_pct: float = 0.0
    gamma_rt_qqq_change_pct: float = 0.0
    gamma_rt_leader1_change_pct: float = 0.0
    gamma_rt_leader2_change_pct: float = 0.0

    # Gamma Pro（单腿，突破/假突破/午后续航）
    gamma_pro_entry_start_hhmm_et: str = "10:00"
    gamma_pro_entry_end_hhmm_et: str = "15:30"
    gamma_pro_midday_skip_start_hhmm_et: str = "12:00"
    gamma_pro_midday_skip_end_hhmm_et: str = "13:00"
    gamma_pro_afternoon_start_hhmm_et: str = "13:30"
    gamma_pro_force_close_hhmm_et: str = "15:45"
    gamma_pro_max_hold_minutes: int = 45
    gamma_pro_hard_stop_loss_pct: float = 0.30
    gamma_pro_take_profit_return: float = 0.60
    gamma_pro_call_otm_steps: int = 1
    gamma_pro_put_otm_steps: int = 1
    gamma_pro_require_leader_confirmation: bool = True
    gamma_pro_breakout_confirm_bars: int = 2
    gamma_pro_vwap_max_deviation_pct: float = 0.006
    gamma_pro_overheat_lookback_bars: int = 3
    gamma_pro_overheat_move_pct: float = 0.003
    # 假突破判定：当前 bar 穿越关键位后收回关键位内，且量能未放大（基于 volume_spike_multiplier）
    gamma_pro_enable_false_breakout_reversal: bool = True
    # 午后续航：回踩 VWAP 的允许偏离（如 0.0015 = 0.15%）
    gamma_pro_vwap_pullback_pct: float = 0.0015

    def to_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.__dataclass_fields__}
        return d

    def for_variant(self, variant: str) -> Qqq0dteConfig:
        """Return the effective config for one strategy in multi mode."""
        name = str(variant or "").strip().lower()
        raw = self.multi_strategy_strategy_configs.get(name, {})
        if not isinstance(raw, dict):
            raw = {}
        known = set(self.__dataclass_fields__) - {"multi_strategy_strategy_configs"}
        overrides = {k: v for k, v in raw.items() if k in known}
        overrides["strategy_variant"] = name or self.strategy_variant
        return replace(self, **overrides)

    @classmethod
    def from_dict(cls, d: dict) -> Qqq0dteConfig:
        if not d:
            return cls()
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})
