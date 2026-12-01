/**
 * strategy_config 按 strategy_variant 的字段白名单（与后端 Qqq0dteConfig / 回测表单一致）。
 * 用于写入 live_worker_config.json 前剔除其它策略的无关键。
 */
import { STRATEGY_CONFIG_BACKEND_DEFAULTS } from "./strategy-config-defaults";

export type QqqStrategyVariant =
  | "reaction_zone"
  | "reaction_zone_pro"
  | "morning_strangle"
  | "morning_strangle_pro"
  | "morning_double_strangle"
  | "morning_directional"
  | "gamma_scalping"
  | "gamma_pro"
  | "opening_orb_retest_pro"
  | "oa_orb_credit_60m_0dte"
  | "iron_butterfly"
  | "iron_condor"
  | "multi_strategy";

const STRATEGY_CONFIG_KEYS_REACTION_ZONE = new Set<string>([
  "strategy_variant",
  "symbol",
  "assume_bars_timezone",
  "rth_open_hour",
  "rth_open_minute",
  "rth_close_hour",
  "rth_close_minute",
  "no_trade_first_minutes",
  "restricted_opening_minutes",
  "no_new_trades_after_enabled",
  "no_new_trades_after_hour_et",
  "no_new_trades_after_minute_et",
  "max_hold_minutes",
  "max_trades_per_day",
  "reaction_zone_entry_start_hhmm_et",
  "reaction_zone_entry_end_hhmm_et",
  "reaction_zone_force_close_hhmm_et",
  "reaction_zone_half_width_pct",
  "psychological_step",
  "psychological_levels_max",
  "volume_lookback_bars",
  "volume_spike_multiplier",
  "breakout_hold_bars",
  "reversal_pullback_pct",
  "gap_threshold_pct",
  "strike_step",
  "call_strikes_otm",
  "put_strikes_otm",
  "risk_free_rate",
  "dividend_yield",
  "vol_window_bars",
  "min_sigma",
  "option_expiry_hour_et",
  "option_expiry_minute_et",
  "take_profit_pct",
  "stop_loss_pct",
  "option_slippage_pct",
  "initial_option_contracts",
  "contract_multiplier",
  "log_decisions",
]);

const STRATEGY_CONFIG_KEYS_MORNING_STRANGLE = new Set<string>([
  "strategy_variant",
  "symbol",
  "assume_bars_timezone",
  "rth_open_hour",
  "rth_open_minute",
  "rth_close_hour",
  "rth_close_minute",
  "max_trades_per_day",
  "strangle_entry_start_hhmm_et",
  "strangle_entry_end_hhmm_et",
  "strangle_force_close_hhmm_et",
  "strangle_range_pct",
  "strangle_take_profit_return",
  "strangle_stop_loss_return",
  "strangle_stop_loss_cooldown_minutes",
  "strangle_leg_take_profit_pct",
  "strangle_long_leg_take_profit_pct",
  "strangle_short_leg_take_profit_pct",
  "strangle_leg_stop_loss_pct",
  "strangle_underlying_field",
  "strike_step",
  "call_strikes_otm",
  "put_strikes_otm",
  "risk_free_rate",
  "dividend_yield",
  "vol_window_bars",
  "min_sigma",
  "option_expiry_hour_et",
  "option_expiry_minute_et",
  "option_slippage_pct",
  "initial_option_contracts",
  "contract_multiplier",
  "log_decisions",
]);

const STRATEGY_CONFIG_KEYS_MORNING_DIRECTIONAL = new Set<string>([
  "strategy_variant",
  "symbol",
  "assume_bars_timezone",
  "rth_open_hour",
  "rth_open_minute",
  "rth_close_hour",
  "rth_close_minute",
  "max_trades_per_day",
  "strangle_entry_start_hhmm_et",
  "strangle_entry_end_hhmm_et",
  "strangle_force_close_hhmm_et",
  "strangle_underlying_field",
  "directional_down_pct",
  "directional_up_pct",
  "directional_take_profit_return",
  "directional_stop_loss_pct",
  "strike_step",
  "call_strikes_otm",
  "put_strikes_otm",
  "risk_free_rate",
  "dividend_yield",
  "vol_window_bars",
  "min_sigma",
  "option_expiry_hour_et",
  "option_expiry_minute_et",
  "option_slippage_pct",
  "initial_option_contracts",
  "contract_multiplier",
  "log_decisions",
]);

const STRATEGY_CONFIG_KEYS_REACTION_ZONE_PRO = new Set<string>([
  ...STRATEGY_CONFIG_KEYS_REACTION_ZONE,
  "reaction_zone_pro_max_chase_pct",
  "reaction_zone_pro_max_vwap_deviation_pct",
  "reaction_zone_pro_wick_ratio_max",
  "reaction_zone_pro_overheat_lookback_bars",
  "reaction_zone_pro_overheat_move_pct",
  "reaction_zone_pro_require_pullback_confirm",
  "reaction_zone_pro_pullback_tolerance_pct",
  "reaction_zone_pro_require_vwap_direction",
  "reaction_zone_pro_vwap_direction_tolerance_pct",
  "reaction_zone_pro_neutralize_repaired_opening_bias",
  "reaction_zone_pro_dynamic_bias_enabled",
  "reaction_zone_pro_dynamic_bias_min_minutes",
  "reaction_zone_pro_dynamic_bias_break_pct",
  "reaction_zone_pro_dynamic_bias_volume_ratio_min",
  "reaction_zone_pro_dynamic_bias_vwap_confirm",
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
]);

const STRATEGY_CONFIG_KEYS_MORNING_STRANGLE_PRO = new Set<string>([
  ...STRATEGY_CONFIG_KEYS_MORNING_STRANGLE,
]);
STRATEGY_CONFIG_KEYS_MORNING_STRANGLE_PRO.delete("call_strikes_otm");
STRATEGY_CONFIG_KEYS_MORNING_STRANGLE_PRO.delete("put_strikes_otm");
[
  "strangle_pro_near_leg_otm_steps",
  "strangle_pro_far_leg_otm_steps",
  "strangle_pro_opening_range_minutes",
  "strangle_pro_max_opening_range_pct",
  "strangle_pro_min_opening_range_pct",
  "strangle_pro_breakout_buffer_pct",
  "strangle_pro_breakout_confirm_bars",
  "strangle_pro_false_break_reclaim_pct",
  "strangle_pro_direction_confidence_threshold",
  "strangle_pro_volume_ratio_min",
  "strangle_pro_vwap_max_deviation_pct",
  "strangle_pro_overheat_lookback_bars",
  "strangle_pro_overheat_move_pct",
  "strangle_pro_dynamic_bias_enabled",
  "strangle_pro_dynamic_bias_min_minutes",
  "strangle_pro_dynamic_bias_break_pct",
  "strangle_pro_dynamic_bias_volume_ratio_min",
  "strangle_pro_dynamic_bias_vwap_confirm",
  "strangle_pro_underlying_field",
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
].forEach((key) => STRATEGY_CONFIG_KEYS_MORNING_STRANGLE_PRO.add(key));

const STRATEGY_CONFIG_KEYS_MORNING_DOUBLE_STRANGLE = new Set<string>([
  "strategy_variant",
  "symbol",
  "assume_bars_timezone",
  "rth_open_hour",
  "rth_open_minute",
  "rth_close_hour",
  "rth_close_minute",
  "max_trades_per_day",
  "strangle_entry_start_hhmm_et",
  "strangle_entry_end_hhmm_et",
  "strangle_force_close_hhmm_et",
  "strangle_range_pct",
  "strangle_stop_loss_cooldown_minutes",
  "strangle_underlying_field",
  "double_strangle_call_long_strikes_otm",
  "double_strangle_call_short_strikes_otm",
  "double_strangle_put_long_strikes_otm",
  "double_strangle_put_short_strikes_otm",
  "double_strangle_call_long_leg_take_profit_pct",
  "double_strangle_call_short_leg_take_profit_pct",
  "double_strangle_put_long_leg_take_profit_pct",
  "double_strangle_put_short_leg_take_profit_pct",
  "double_strangle_single_leg_stop_loss_pct",
  "double_strangle_combo_take_profit_pct",
  "double_strangle_combo_stop_loss_pct",
  "double_strangle_max_total_debit",
  "double_strangle_require_all_legs_filled",
  "strike_step",
  "risk_free_rate",
  "dividend_yield",
  "vol_window_bars",
  "min_sigma",
  "option_expiry_hour_et",
  "option_expiry_minute_et",
  "option_slippage_pct",
  "initial_option_contracts",
  "contract_multiplier",
  "log_decisions",
]);

const STRATEGY_CONFIG_KEYS_GAMMA_COMMON = new Set<string>([
  "strategy_variant",
  "symbol",
  "assume_bars_timezone",
  "rth_open_hour",
  "rth_open_minute",
  "rth_close_hour",
  "rth_close_minute",
  "max_trades_per_day",
  "strangle_underlying_field",
  "strike_step",
  "call_strikes_otm",
  "put_strikes_otm",
  "risk_free_rate",
  "dividend_yield",
  "vol_window_bars",
  "min_sigma",
  "option_expiry_hour_et",
  "option_expiry_minute_et",
  "option_slippage_pct",
  "initial_option_contracts",
  "contract_multiplier",
  "log_decisions",
  "volume_lookback_bars",
  "volume_spike_multiplier",
  "gamma_leader_min_move_pct",
  "gamma_leader_lag_minutes",
  "gamma_leader_lag_pct",
  "gamma_leader_symbol_1",
  "gamma_leader_symbol_2",
  "gamma_rt_qqq_change_pct",
  "gamma_rt_leader1_change_pct",
  "gamma_rt_leader2_change_pct",
]);

const STRATEGY_CONFIG_KEYS_GAMMA_SCALPING = new Set<string>([
  ...STRATEGY_CONFIG_KEYS_GAMMA_COMMON,
  "gamma_entry_start_hhmm_et",
  "gamma_entry_end_hhmm_et",
  "gamma_force_close_hhmm_et",
  "gamma_max_hold_minutes",
  "gamma_hard_stop_loss_pct",
  "gamma_take_profit_min_return",
  "gamma_take_profit_max_return",
  "gamma_call_otm_steps",
  "gamma_put_otm_steps",
  "gamma_require_breakout_prev_day",
  "gamma_require_vix_rising",
  "gamma_vix_rising_min_pct",
  "gamma_enable_vwap_reversion",
  "gamma_vwap_deviation_pct",
  "gamma_require_leader_confirmation",
  "gamma_vix_symbol",
  "gamma_rt_vix_change_pct",
]);

const STRATEGY_CONFIG_KEYS_GAMMA_PRO = new Set<string>([
  ...STRATEGY_CONFIG_KEYS_GAMMA_COMMON,
  "gamma_pro_entry_start_hhmm_et",
  "gamma_pro_entry_end_hhmm_et",
  "gamma_pro_midday_skip_start_hhmm_et",
  "gamma_pro_midday_skip_end_hhmm_et",
  "gamma_pro_afternoon_start_hhmm_et",
  "gamma_pro_force_close_hhmm_et",
  "gamma_pro_max_hold_minutes",
  "gamma_pro_hard_stop_loss_pct",
  "gamma_pro_take_profit_return",
  "gamma_pro_call_otm_steps",
  "gamma_pro_put_otm_steps",
  "gamma_pro_require_leader_confirmation",
  "gamma_pro_breakout_confirm_bars",
  "gamma_pro_vwap_max_deviation_pct",
  "gamma_pro_overheat_lookback_bars",
  "gamma_pro_overheat_move_pct",
  "gamma_pro_enable_false_breakout_reversal",
  "gamma_pro_vwap_pullback_pct",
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
]);

const STRATEGY_CONFIG_KEYS_OPENING_ORB_RETEST_PRO = new Set<string>([
  "strategy_variant", "symbol", "assume_bars_timezone", "rth_open_hour", "rth_open_minute",
  "rth_close_hour", "rth_close_minute", "max_trades_per_day", "strike_step",
  "risk_free_rate", "dividend_yield", "vol_window_bars", "min_sigma", "option_expiry_hour_et",
  "option_expiry_minute_et", "option_slippage_pct", "initial_option_contracts", "contract_multiplier",
  "log_decisions", "pro_market_regime_enabled", "pro_market_regime_lookback_bars",
  "pro_market_regime_min_range_pct", "pro_market_regime_min_efficiency", "pro_strategy_invalidation_enabled",
  "pro_strategy_invalidation_confirm_bars", "pro_strategy_invalidation_vwap_tolerance_pct",
  "pro_trailing_profit_enabled", "pro_trailing_activation_return", "pro_trailing_drawdown_ratio",
  "orb_retest_entry_start_hhmm_et", "orb_retest_entry_end_hhmm_et", "orb_retest_force_close_hhmm_et",
  "orb_retest_opening_range_minutes", "orb_retest_breakout_buffer_pct", "orb_retest_retest_tolerance_pct",
  "orb_retest_breakout_confirm_bars", "orb_retest_volume_ratio_min", "orb_retest_vwap_tolerance_pct",
  "orb_retest_max_chase_pct", "orb_retest_overheat_lookback_bars", "orb_retest_overheat_move_pct",
  "orb_retest_call_otm_steps", "orb_retest_put_otm_steps", "orb_retest_max_hold_minutes",
  "orb_retest_hard_stop_loss_pct", "orb_retest_take_profit_return",
]);

const STRATEGY_CONFIG_KEYS_MULTI_STRATEGY = new Set<string>([
  ...STRATEGY_CONFIG_KEYS_REACTION_ZONE_PRO,
  ...STRATEGY_CONFIG_KEYS_MORNING_STRANGLE,
  ...STRATEGY_CONFIG_KEYS_MORNING_STRANGLE_PRO,
  ...STRATEGY_CONFIG_KEYS_MORNING_DOUBLE_STRANGLE,
  ...STRATEGY_CONFIG_KEYS_MORNING_DIRECTIONAL,
  ...STRATEGY_CONFIG_KEYS_GAMMA_SCALPING,
  ...STRATEGY_CONFIG_KEYS_GAMMA_PRO,
  ...STRATEGY_CONFIG_KEYS_OPENING_ORB_RETEST_PRO,
  "multi_strategy_variants",
  "multi_strategy_strategy_configs",
  "multi_strategy_scoring_shadow_enabled",
  "multi_strategy_scoring_priority_enabled",
  "option_flow_shadow_enabled",
  "option_flow_priority_enabled",
  "option_flow_db_path",
  "option_flow_lookback_minutes",
  "option_flow_max_age_seconds",
  "option_flow_min_contracts",
  "option_flow_score_max_adjustment",
  "option_flow_signal_filter_shadow_enabled",
  "option_flow_signal_filter_enabled",
  "option_flow_signal_filter_greeks_enabled",
  "option_flow_signal_filter_greeks_min_contracts",
  "option_flow_signal_filter_delta_threshold",
  "option_flow_signal_filter_gamma_threshold",
  "option_flow_signal_filter_min_evidence",
  "option_flow_signal_filter_direction_threshold",
  "option_flow_signal_filter_neutral_direction_threshold",
  "option_flow_signal_filter_velocity_ratio",
  "option_flow_signal_filter_top_strike_share",
  "option_flow_signal_filter_neutral_balance",
]);

export function allowedKeysForStrategyVariant(v: QqqStrategyVariant): Set<string> {
  if (v === "oa_orb_credit_60m_0dte") return new Set([
    "strategy_variant", "symbol", "assume_bars_timezone", "max_trades_per_day", "initial_option_contracts",
    "no_new_trades_after_enabled", "no_new_trades_after_hour_et", "no_new_trades_after_minute_et",
    ...Object.keys(STRATEGY_CONFIG_BACKEND_DEFAULTS).filter(key => key.startsWith("oa_credit_") || key.startsWith("option_flow_")),
  ]);
  if (v === "iron_butterfly" || v === "iron_condor") return new Set([
    "strategy_variant", "symbol", "assume_bars_timezone", "max_trades_per_day", "initial_option_contracts",
    "no_new_trades_after_enabled", "no_new_trades_after_hour_et", "no_new_trades_after_minute_et",
    ...Object.keys(STRATEGY_CONFIG_BACKEND_DEFAULTS).filter(key => key.startsWith(`${v}_`) || key.startsWith("option_flow_")),
  ]);
  if (v === "multi_strategy") return STRATEGY_CONFIG_KEYS_MULTI_STRATEGY;
  if (v === "reaction_zone_pro") return STRATEGY_CONFIG_KEYS_REACTION_ZONE_PRO;
  if (v === "morning_strangle") return STRATEGY_CONFIG_KEYS_MORNING_STRANGLE;
  if (v === "morning_strangle_pro") return STRATEGY_CONFIG_KEYS_MORNING_STRANGLE_PRO;
  if (v === "morning_double_strangle") return STRATEGY_CONFIG_KEYS_MORNING_DOUBLE_STRANGLE;
  if (v === "morning_directional") return STRATEGY_CONFIG_KEYS_MORNING_DIRECTIONAL;
  if (v === "gamma_scalping") return STRATEGY_CONFIG_KEYS_GAMMA_SCALPING;
  if (v === "gamma_pro") return STRATEGY_CONFIG_KEYS_GAMMA_PRO;
  if (v === "opening_orb_retest_pro") return STRATEGY_CONFIG_KEYS_OPENING_ORB_RETEST_PRO;
  return STRATEGY_CONFIG_KEYS_REACTION_ZONE;
}

export function filterStrategyConfigByVariant(
  variant: QqqStrategyVariant,
  config: Record<string, unknown>
): Record<string, unknown> {
  const allow = allowedKeysForStrategyVariant(variant);
  const out: Record<string, unknown> = {};
  for (const k of allow) {
    if (Object.prototype.hasOwnProperty.call(config, k)) {
      out[k] = config[k];
    }
  }
  return out;
}

/**
 * 补齐当前策略白名单键：优先用传入 config，其次用后端默认值。
 * 这样写入 live_worker_config.json 时可得到“本策略键齐全”的 strategy_config。
 */
export function completeStrategyConfigByVariant(
  variant: QqqStrategyVariant,
  config: Record<string, unknown>
): Record<string, unknown> {
  const allow = allowedKeysForStrategyVariant(variant);
  const out: Record<string, unknown> = {};
  for (const k of allow) {
    if (Object.prototype.hasOwnProperty.call(config, k)) {
      out[k] = config[k];
      continue;
    }
    if (Object.prototype.hasOwnProperty.call(STRATEGY_CONFIG_BACKEND_DEFAULTS, k)) {
      out[k] = STRATEGY_CONFIG_BACKEND_DEFAULTS[k];
    }
  }
  out.strategy_variant = variant;
  return out;
}

/** 解析 JSON / 下拉值中的 strategy_variant，未知则回落 reaction_zone */
export function coerceStrategyVariant(raw: unknown): QqqStrategyVariant {
  const s = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  if (
    s === "morning_strangle" ||
    s === "morning_strangle_pro" ||
    s === "morning_double_strangle" ||
    s === "morning_directional" ||
    s === "gamma_scalping" ||
    s === "gamma_pro" ||
    s === "opening_orb_retest_pro" ||
    s === "oa_orb_credit_60m_0dte" ||
    s === "iron_butterfly" ||
    s === "iron_condor" ||
    s === "multi_strategy" ||
    s === "reaction_zone_pro" ||
    s === "reaction_zone"
  ) {
    return s;
  }
  return "reaction_zone";
}
