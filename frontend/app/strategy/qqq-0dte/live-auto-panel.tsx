"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Check, Play, RefreshCw, Save, Square } from "lucide-react";
import { localAgentGet as apiGet, localAgentPost as apiPost, localAgentPut as apiPut } from "@/lib/local-agent-api";
import { StrategyConfigJsonTextarea } from "./strategy-config-json-textarea";
import { stringifyStrategyConfigWithHints, stripStrategyConfigHashComments } from "./strategy-config-json-hints";
import { coerceStrategyVariant, completeStrategyConfigByVariant } from "./strategy-config-variant-keys";
import {
  DEFAULT_MULTI_STRATEGY_VARIANTS_TEXT,
  MultiStrategyVariantsControl,
  parseMultiStrategyVariants,
  qqq0dteStrategyVariantLabel,
} from "./multi-strategy-variants-control";
import { StatusBadge } from "@/components/ui/status-badge";
import { CreditSpreadPanel } from "@/components/credit-spread-panel";

type LiveResolve = {
  strike_window: number;
  standard_only: boolean;
  max_strike_diff: number;
};

export type QqqLiveWorkerVariant = "0dte" | "1dte";

const QQQ_WORKSPACE_TABS = [
  { id: "runtime", label: "今日运行", hint: "行情、信号与风险" },
  { id: "config", label: "策略配置", hint: "参数、发布与保存" },
  { id: "records", label: "交易记录", hint: "开平仓与成交回执" },
  { id: "diagnostics", label: "诊断日志", hint: "决策、恢复与原始状态" },
] as const;

type QqqWorkspaceTab = (typeof QQQ_WORKSPACE_TABS)[number]["id"];
type WorkerAction = "idle" | "starting" | "stopping";

type LiveWorkerConfig = {
  account_id?: string;
  api_base_url: string;
  symbol: string;
  stock_options_mode?: boolean;
  stock_pool?: string[];
  history_days: number;
  kline: string;
  poll_seconds: number;
  dry_run: boolean;
  /** Iron butterfly/condor local four-leg simulator switch. No broker order is sent. */
  iron_spread_local_simulation_enabled?: boolean;
  confirmation_token: string | null;
  expiry_date: string | null;
  /** 无 expiry_date 时相对美东「交易日日期」的偏移天数：0=当日，1=次日到期 */
  expiry_offset_days?: number;
  /** 无时区 K 线 date 的墙钟解释；会覆盖 strategy_config.assume_bars_timezone（Worker 内统一用此时区） */
  kline_wall_clock_timezone: string;
  resolve: LiveResolve;
  strategy_config: Record<string, unknown>;
};

type ServicesStatus = {
  qqq_0dte_live_running?: boolean;
  qqq_0dte_live_tracking?: string;
  qqq_0dte_live_pid?: number | null;
  qqq_0dte_live_runtime?: {
    runtime?: Record<string, unknown>;
    pid?: number | null;
    worker_running?: boolean;
    state?: string;
    state_label?: string;
    state_severity?: string;
    runtime_status?: string | null;
  };
  qqq_1dte_live_running?: boolean;
  qqq_1dte_live_tracking?: string;
  qqq_1dte_live_pid?: number | null;
  qqq_1dte_live_runtime?: {
    runtime?: Record<string, unknown>;
    pid?: number | null;
    worker_running?: boolean;
    state?: string;
    state_label?: string;
    state_severity?: string;
    runtime_status?: string | null;
  };
};

type WorkerModuleStatus = {
  module?: {
    running?: boolean;
    pid?: number | null;
    runtime?: ServicesStatus["qqq_0dte_live_runtime"] | ServicesStatus["qqq_1dte_live_runtime"];
  };
};

const servicesStatusCache: Partial<Record<QqqLiveWorkerVariant, ServicesStatus>> = {};

type OptionFlowCollectorStatus = {
  flow?: {
    enabled?: boolean;
    priority_enabled?: boolean;
    available?: boolean;
    reason?: string;
    latest_minute_et?: string | null;
    contracts_used?: number;
    contracts_observed?: number;
    lookback_minutes?: number;
    latest_age_seconds?: number;
    expiry?: string;
  };
  quality_by_underlying?: Record<string, {
    greeks_coverage_pct?: number;
    bid_ask_coverage_pct?: number;
    total_contracts?: number;
    latest_age_seconds?: number | null;
  }>;
  quality_by_expiry?: Record<string, {
    greeks_coverage_pct?: number;
    bid_ask_coverage_pct?: number;
    total_contracts?: number;
    latest_age_seconds?: number | null;
  }>;
  request_usage?: {
    usage_pct?: number | null;
    estimated_cost?: number;
    daily_limit?: number;
    remaining?: number | null;
    state?: string;
  };
};

type OptionFlowProcessStatus = {
  runtime?: { worker_running?: boolean; state?: string; pid?: number | null };
};

type CollectorQueryState = "loading" | "ready" | "timeout" | "error";

function collectorRequestTimedOut(error: unknown): boolean {
  return error instanceof Error && (error.message.includes("请求超时") || error.name === "TimeoutError");
}

type FastQuoteResponse = {
  available?: boolean;
  symbol?: string;
  source?: string;
  last?: number | string | null;
  last_done?: number | string | null;
  prev_close?: number | string | null;
  change_pct?: number | string | null;
  change_basis_price?: number | string | null;
  change_basis_source?: string | null;
  prev_close_source?: string | null;
  timestamp?: string | null;
  error?: string;
  message?: string;
  [key: string]: unknown;
};

type SnapshotMetrics = {
  realized_pnl?: number;
  return_pct?: number | null;
  closed_trades?: number;
};

type SnapshotRun = {
  id?: string;
  created_at?: string;
  request?: Record<string, unknown>;
  strategy_config?: Record<string, unknown>;
  metrics?: SnapshotMetrics;
};

type TopSnapshotsResponse = {
  sort?: string;
  top_n?: number;
  total_stored?: number;
  runs?: SnapshotRun[];
};

type PublishedStrategyApproval = {
  approval_id?: string;
  approved_at?: string;
  candidate_id?: string;
  strategy_config?: Record<string, unknown>;
  diff?: Array<Record<string, unknown>>;
  publish_state?: string;
  worker_reload_required?: boolean;
};

type AgentStrategyLabStatus = {
  ok?: boolean;
  last_approval?: PublishedStrategyApproval | null;
};

/** GET /strategy/qqq-0dte/strategy-recommendation（Worker 写入，约每 10 分钟更新） */
type StrategyRecommendationResponse = {
  ok?: boolean;
  error?: string;
  message?: string;
  recommended_variant?: string;
  recommended_name_zh?: string;
  confidence?: {
    level?: string;
    label?: string;
    score_gap?: number;
  };
  reasons?: string[];
  warnings?: string[];
  scores?: Record<string, number>;
  features?: Record<string, unknown>;
  option_quality?: Record<string, unknown>;
  disclaimer?: string;
  generated_at?: string;
  scan_interval_seconds?: number;
  source?: string;
  note?: string;
};

type LiveWorkerDecisionLogLine = {
  message?: string;
  as_of?: string;
  extra?: Record<string, unknown>;
};

type LiveWorkerDecisionRow = {
  decision_id?: string;
  at?: string;
  symbol?: string;
  session_date?: string;
  bar_utc?: string;
  bar_naive_wall?: string;
  action?: Record<string, unknown>;
  logs?: LiveWorkerDecisionLogLine[];
};

type LiveWorkerDecisionTailResponse = {
  ok?: boolean;
  error?: string;
  items?: LiveWorkerDecisionRow[];
  path?: string;
  returned?: number;
};

type LiveWorkerDecisionArchiveResponse = LiveWorkerDecisionTailResponse & {
  archive_dir?: string;
  archive_date?: string | null;
  available_dates?: string[];
};

type OptionTradeRecord = {
  id?: string;
  module?: string;
  at?: string;
  ts?: number;
  event?: string | null;
  action?: string;
  mode?: "simulated" | "live" | string;
  dry_run?: boolean;
  symbol?: string;
  underlying?: string | null;
  side?: string | null;
  contracts?: number | null;
  price?: number | null;
  notional?: number | null;
  order_id?: string | null;
  order_status?: string | null;
  source?: string | null;
  position_group_id?: string | null;
  combo_mode?: string | null;
  reason?: string | null;
  reasons?: unknown;
  close_reason?: string | null;
  exit_reason?: string | null;
  strategy_variant?: string | null;
  entry_strategy_variant?: string | null;
  account_id?: string | null;
  broker_provider?: string | null;
};

type OptionTradeRecordsResponse = {
  ok?: boolean;
  error?: string;
  items?: OptionTradeRecord[];
  path?: string;
  paths?: string[];
  decision_tail_path?: string;
  decision_tail_paths?: string[];
  existing_paths?: string[];
  returned?: number;
};

function liveWorkerDecisionPrimaryLine(row: LiveWorkerDecisionRow): string {
  const logs = row.logs || [];
  for (let i = logs.length - 1; i >= 0; i--) {
    const m = logs[i]?.message;
    if (m) return m;
  }
  const a = row.action && typeof row.action === "object" ? row.action : {};
  return typeof a.action === "string" ? a.action : "—";
}

function liveWorkerActionLabel(row: LiveWorkerDecisionRow): string {
  const a = row.action;
  if (!a || typeof a !== "object") return "—";
  const kind = typeof a.action === "string" ? a.action : "?";
  if (kind === "entry" && a.ok === false) return "entry（失败）";
  if (kind === "exit" && a.ok === false) return "exit（失败）";
  return kind;
}

function asRecord(v: unknown): Record<string, unknown> | null {
  return v && typeof v === "object" && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

function compactRecord(v: Record<string, unknown> | null): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  if (!v) return out;
  for (const [key, val] of Object.entries(v)) {
    if (val !== null && val !== undefined && val !== "") out[key] = val;
  }
  return out;
}

function asNumber(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : typeof v === "string" && v.trim() !== "" && Number.isFinite(Number(v)) ? Number(v) : null;
}

function asString(v: unknown): string {
  return typeof v === "string" ? v : "";
}

function formatPct(v: unknown): string {
  const n = asNumber(v);
  return n == null ? "—" : `${n >= 0 ? "+" : ""}${n.toFixed(2)}%`;
}

function recommendationConfidenceClass(level: unknown): string {
  const v = String(level || "").toLowerCase();
  if (v === "high") return "border-emerald-400/40 bg-emerald-400/10 text-emerald-100";
  if (v === "medium") return "border-cyan-400/40 bg-cyan-400/10 text-cyan-100";
  return "border-amber-300/40 bg-amber-300/10 text-amber-100";
}

function strategyRecommendationFeature(rec: StrategyRecommendationResponse | null, key: string): unknown {
  const f = rec?.features;
  return f && typeof f === "object" ? f[key] : undefined;
}

function strategyRecommendationWindowText(rec: StrategyRecommendationResponse | null): string {
  const variant = String(rec?.recommended_variant || "");
  const windows = strategyRecommendationFeature(rec, "time_windows");
  if (!variant || !windows || typeof windows !== "object") return "";
  const w = asRecord((windows as Record<string, unknown>)[variant]);
  if (!w) return "";
  const state = String(w.state || "");
  const label = state === "open" ? "窗口内" : state === "before" ? "未到窗口" : state === "after" ? "已过窗口" : state || "未知";
  return `${label} ${String(w.now || "??:??")} ET · ${String(w.start || "??:??")}-${String(w.end || "??:??")}`;
}

function formatBeijingMinute(value: unknown): string {
  const s = asString(value);
  if (!s) return "";
  const d = new Date(s);
  if (!Number.isFinite(d.getTime())) return s;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(d);
}

function formatTradeDateTime(value: unknown): string {
  const s = asString(value);
  if (!s) return "—";
  const d = new Date(s);
  if (!Number.isFinite(d.getTime())) return s;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(d);
}

function optionFlowReasonLabel(reason: unknown): string {
  const value = String(reason || "").trim().toLowerCase();
  if (value === "db_missing") return "等待首批报价";
  if (value === "no_window_rows") return "等待连续分钟数据";
  if (value === "insufficient_contracts") return "有效合约不足";
  if (value === "stale") return "最近报价已过期";
  if (value === "db_error" || value === "calculation_error") return "数据计算异常";
  if (value === "disabled") return "影子评分已关闭";
  return value || "等待数据";
}

function compactEtMinute(value: unknown): string {
  const text = asString(value);
  if (!text) return "—";
  return text.replace("T", " ").replace(/([+-]\d\d:\d\d|Z)$/, "");
}

function parseUtcDateTime(value: unknown): Date | null {
  const s = asString(value);
  if (!s) return null;
  const normalized = /(?:z|[+-]\d{2}:?\d{2})$/i.test(s) ? s : `${s}Z`;
  const d = new Date(normalized);
  return Number.isFinite(d.getTime()) ? d : null;
}

type MultiStrategyTuningField = {
  key: string;
  label: string;
  kind?: "text" | "number" | "percent" | "boolean" | "json";
  step?: number;
  min?: number;
};

// Fields that are valid Qqq0dteConfig options but are not part of one of the
// strategy-specific panels above. Keeping them in a schema makes every
// persisted strategy parameter editable without relying on raw JSON.
const COMPLETE_QQQ_PARAMETER_FIELDS: MultiStrategyTuningField[] = [
  { key: "symbol", label: "交易标的", kind: "text" },
  { key: "assume_bars_timezone", label: "K 线时区", kind: "text" },
  { key: "rth_open_hour", label: "美股开盘小时", kind: "number", min: 0, step: 1 },
  { key: "rth_open_minute", label: "美股开盘分钟", kind: "number", min: 0, step: 1 },
  { key: "rth_close_hour", label: "美股收盘小时", kind: "number", min: 0, step: 1 },
  { key: "rth_close_minute", label: "美股收盘分钟", kind: "number", min: 0, step: 1 },
  { key: "no_trade_first_minutes", label: "开盘禁入分钟", kind: "number", min: 0, step: 1 },
  { key: "restricted_opening_minutes", label: "开盘限制分钟", kind: "number", min: 0, step: 1 },
  { key: "max_hold_minutes", label: "通用最长持有（分钟）", kind: "number", min: 1, step: 1 },
  { key: "max_trades_per_day", label: "每日最大开仓次数", kind: "number", min: 1, step: 1 },
  { key: "no_new_trades_after_enabled", label: "启用停止开新仓时间", kind: "boolean" },
  { key: "no_new_trades_after_hour_et", label: "停止开新仓小时（ET）", kind: "number", min: 0, step: 1 },
  { key: "no_new_trades_after_minute_et", label: "停止开新仓分钟（ET）", kind: "number", min: 0, step: 1 },
  { key: "reaction_zone_entry_start_hhmm_et", label: "反应区开仓开始", kind: "text" },
  { key: "reaction_zone_entry_end_hhmm_et", label: "反应区开仓结束", kind: "text" },
  { key: "reaction_zone_force_close_hhmm_et", label: "反应区强制平仓", kind: "text" },
  { key: "psychological_step", label: "心理价位步长", kind: "number", min: 0, step: 0.01 },
  { key: "psychological_levels_max", label: "心理价位最大数量", kind: "number", min: 1, step: 1 },
  { key: "volume_lookback_bars", label: "成交量回看 K 数", kind: "number", min: 2, step: 1 },
  { key: "volume_spike_multiplier", label: "成交量突增倍数", kind: "number", min: 0, step: 0.1 },
  { key: "gap_threshold_pct", label: "跳空阈值（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "take_profit_pct", label: "通用止盈（%）", kind: "percent", min: 0, step: 1 },
  { key: "stop_loss_pct", label: "通用止损（%）", kind: "percent", min: 0, step: 1 },
  { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
  { key: "call_strikes_otm", label: "Call OTM 档数", kind: "number", min: 0, step: 1 },
  { key: "put_strikes_otm", label: "Put OTM 档数", kind: "number", min: 0, step: 1 },
  { key: "initial_option_contracts", label: "初始期权张数", kind: "number", min: 1, step: 1 },
  { key: "log_decisions", label: "记录决策日志", kind: "boolean" },
  { key: "breakout_hold_bars", label: "突破保持 K 数", kind: "number", min: 1, step: 1 },
  { key: "reversal_pullback_pct", label: "反转回踩阈值（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "reaction_zone_pro_overheat_lookback_bars", label: "反应区 Pro 过热回看 K 数", kind: "number", min: 1, step: 1 },
  { key: "reaction_zone_pro_overheat_move_pct", label: "反应区 Pro 过热涨跌幅（%）", kind: "percent", min: 0, step: 0.05 },
  { key: "risk_free_rate", label: "无风险利率（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "dividend_yield", label: "股息率（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "vol_window_bars", label: "波动率回看 K 数", kind: "number", min: 2, step: 1 },
  { key: "min_sigma", label: "最低波动率", kind: "number", min: 0, step: 0.01 },
  { key: "option_expiry_hour_et", label: "期权到期小时（ET）", kind: "number", min: 0, step: 1 },
  { key: "option_expiry_minute_et", label: "期权到期分钟（ET）", kind: "number", min: 0, step: 1 },
  { key: "option_slippage_pct", label: "期权滑点（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "contract_multiplier", label: "合约乘数", kind: "number", min: 1, step: 1 },
  { key: "option_flow_db_path", label: "期权流数据库路径", kind: "text" },
  { key: "option_flow_lookback_minutes", label: "期权流回看分钟", kind: "number", min: 1, step: 1 },
  { key: "option_flow_max_age_seconds", label: "期权流最大延迟（秒）", kind: "number", min: 0, step: 1 },
  { key: "option_flow_min_contracts", label: "期权流最小合约数", kind: "number", min: 0, step: 1 },
  { key: "option_flow_score_max_adjustment", label: "期权流评分最大修正", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_min_evidence", label: "期权流过滤最小证据数", kind: "number", min: 0, step: 1 },
  { key: "option_flow_signal_filter_direction_threshold", label: "期权流方向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_neutral_direction_threshold", label: "期权流中性方向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_velocity_ratio", label: "期权流速度比", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_top_strike_share", label: "期权流主力执行价占比", kind: "percent", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_neutral_balance", label: "期权流中性平衡阈值", kind: "number", min: 0, step: 0.01 },
  { key: "strangle_leg_take_profit_pct", label: "宽跨单腿止盈（%）", kind: "percent", min: 0, step: 1 },
  { key: "double_strangle_require_all_legs_filled", label: "双宽跨要求全部腿成交", kind: "boolean" },
  { key: "gamma_vix_rising_min_pct", label: "Gamma VIX 最小上行（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "gamma_leader_min_move_pct", label: "Gamma 龙头最小涨跌幅（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "gamma_leader_lag_minutes", label: "Gamma 龙头领先分钟", kind: "number", min: 0, step: 1 },
  { key: "gamma_leader_lag_pct", label: "Gamma 龙头滞后阈值（%）", kind: "percent", min: 0, step: 0.01 },
  { key: "gamma_vix_symbol", label: "Gamma VIX 标的", kind: "text" },
  { key: "gamma_leader_symbol_1", label: "Gamma 龙头标的 1", kind: "text" },
  { key: "gamma_leader_symbol_2", label: "Gamma 龙头标的 2", kind: "text" },
  { key: "gamma_rt_vix_change_pct", label: "实时 VIX 变化（%）", kind: "percent", step: 0.01 },
  { key: "gamma_rt_qqq_change_pct", label: "实时 QQQ 变化（%）", kind: "percent", step: 0.01 },
  { key: "gamma_rt_leader1_change_pct", label: "实时龙头 1 变化（%）", kind: "percent", step: 0.01 },
  { key: "gamma_rt_leader2_change_pct", label: "实时龙头 2 变化（%）", kind: "percent", step: 0.01 },
  { key: "option_flow_rt_context", label: "期权流实时上下文 JSON", kind: "json" },
];

const OPTION_FLOW_DECISION_FIELDS: MultiStrategyTuningField[] = [
  { key: "option_flow_shadow_enabled", label: "启用期权流影子评分", kind: "boolean" },
  { key: "option_flow_priority_enabled", label: "期权流参与策略排序", kind: "boolean" },
  { key: "option_flow_signal_filter_shadow_enabled", label: "启用期权流信号过滤观察", kind: "boolean" },
  { key: "option_flow_signal_filter_enabled", label: "期权流参与策略过滤", kind: "boolean" },
  { key: "option_flow_signal_filter_greeks_enabled", label: "Greeks 参与期权流过滤", kind: "boolean" },
  { key: "option_flow_signal_filter_greeks_min_contracts", label: "Greeks 最小合约数", kind: "number", min: 1, step: 1 },
  { key: "option_flow_signal_filter_delta_threshold", label: "Delta 流向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_gamma_threshold", label: "Gamma 流向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_min_evidence", label: "期权流过滤最小证据数", kind: "number", min: 1, step: 1 },
  { key: "option_flow_signal_filter_direction_threshold", label: "期权流方向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_neutral_direction_threshold", label: "期权流中性方向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_velocity_ratio", label: "期权流速度比", kind: "number", min: 1, step: 0.01 },
  { key: "option_flow_signal_filter_top_strike_share", label: "期权流主力执行价占比", kind: "percent", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_neutral_balance", label: "期权流中性平衡阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_score_max_adjustment", label: "期权流评分最大修正", kind: "number", min: 0, step: 0.01 },
];

const OPTION_FLOW_GLOBAL_PARAMETER_FIELDS: MultiStrategyTuningField[] = [
  { key: "option_flow_db_path", label: "期权流数据库路径", kind: "text" },
  { key: "option_flow_lookback_minutes", label: "期权流回看分钟", kind: "number", min: 1, step: 1 },
  { key: "option_flow_max_age_seconds", label: "期权流最大延迟（秒）", kind: "number", min: 0, step: 1 },
  { key: "option_flow_min_contracts", label: "期权流最小合约数", kind: "number", min: 0, step: 1 },
  { key: "option_flow_signal_filter_greeks_min_contracts", label: "Greeks 最小合约数", kind: "number", min: 1, step: 1 },
  { key: "option_flow_signal_filter_delta_threshold", label: "Delta 流向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_gamma_threshold", label: "Gamma 流向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_min_evidence", label: "期权流过滤最小证据数", kind: "number", min: 1, step: 1 },
  { key: "option_flow_signal_filter_direction_threshold", label: "期权流方向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_neutral_direction_threshold", label: "期权流中性方向阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_velocity_ratio", label: "期权流速度比", kind: "number", min: 1, step: 0.01 },
  { key: "option_flow_signal_filter_top_strike_share", label: "期权流主力执行价占比", kind: "percent", min: 0, step: 0.01 },
  { key: "option_flow_signal_filter_neutral_balance", label: "期权流中性平衡阈值", kind: "number", min: 0, step: 0.01 },
  { key: "option_flow_score_max_adjustment", label: "期权流评分最大修正", kind: "number", min: 0, step: 0.01 },
];

function OptionFlowGlobalParameters({
  config,
  onChange,
}: {
  config: Record<string, unknown>;
  onChange: (patch: Record<string, unknown>) => void;
}) {
  const renderField = (field: MultiStrategyTuningField) => {
    const kind = field.kind || "number";
    const raw = config[field.key];
    const numeric = typeof raw === "number" ? raw : Number(raw);
    const display = kind === "text"
      ? raw ?? ""
      : kind === "percent" && Number.isFinite(numeric)
      ? numeric * 100
      : Number.isFinite(numeric) ? numeric : raw ?? "";
    return (
      <label key={field.key} className={kind === "text" ? "space-y-1 sm:col-span-2" : "space-y-1"}>
        <span className="text-[11px] text-slate-500">{field.label}</span>
        <input
          className="input-base w-full text-xs"
          type={kind === "text" ? "text" : "number"}
          min={field.min}
          step={field.step}
          value={String(display)}
          onChange={(e) => {
            if (kind === "text") {
              onChange({ [field.key]: e.target.value });
              return;
            }
            const next = Number(e.target.value);
            if (Number.isFinite(next)) onChange({ [field.key]: kind === "percent" ? next / 100 : next });
          }}
        />
      </label>
    );
  };

  return (
    <details className="mt-3 rounded border border-slate-700/70 bg-slate-950/25 p-3">
      <summary className="cursor-pointer list-none">
        <span className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11px] font-medium text-slate-200">公共参数（所有候选策略继承）</span>
          <span className="text-[10px] text-slate-500">点击折叠/展开 · 候选策略未覆盖时使用这里的值</span>
        </span>
      </summary>
      <div className="mt-3 text-[10px] font-medium uppercase tracking-wide text-slate-500">数据采集</div>
      <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
        {OPTION_FLOW_GLOBAL_PARAMETER_FIELDS.slice(0, 4).map(renderField)}
      </div>
      <div className="mt-3 text-[10px] font-medium uppercase tracking-wide text-slate-500">评分与过滤阈值</div>
      <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3">
        {OPTION_FLOW_GLOBAL_PARAMETER_FIELDS.slice(4).map(renderField)}
      </div>
    </details>
  );
}

const PUBLIC_QQQ_PARAMETER_KEYS = new Set([
  "rth_open_hour", "rth_open_minute", "rth_close_hour", "rth_close_minute", "max_trades_per_day",
  "strike_step", "risk_free_rate", "dividend_yield", "vol_window_bars", "min_sigma",
  "option_expiry_hour_et", "option_expiry_minute_et", "option_slippage_pct", "initial_option_contracts",
  "contract_multiplier", "log_decisions", "option_flow_db_path", "option_flow_lookback_minutes",
  "option_flow_max_age_seconds", "option_flow_min_contracts",
]);

const PUBLIC_QQQ_PARAMETER_SECTIONS = [
  {
    title: "执行与风险基线",
    keys: ["max_trades_per_day", "initial_option_contracts", "strike_step", "contract_multiplier", "log_decisions"],
  },
  {
    title: "定价与交易日",
    keys: [
      "rth_open_hour", "rth_open_minute", "rth_close_hour", "rth_close_minute", "risk_free_rate", "dividend_yield",
      "vol_window_bars", "min_sigma", "option_expiry_hour_et", "option_expiry_minute_et", "option_slippage_pct",
    ],
  },
  {
    title: "期权流采集默认值",
    keys: ["option_flow_db_path", "option_flow_lookback_minutes", "option_flow_max_age_seconds", "option_flow_min_contracts"],
  },
];

const STRATEGY_EXTRA_PARAMETER_KEYS: Record<string, string[]> = {
  reaction_zone: [
    "reaction_zone_entry_start_hhmm_et", "reaction_zone_entry_end_hhmm_et", "reaction_zone_force_close_hhmm_et",
    "reaction_zone_half_width_pct", "psychological_step", "psychological_levels_max", "volume_lookback_bars",
    "volume_spike_multiplier", "breakout_hold_bars", "reversal_pullback_pct", "gap_threshold_pct",
    "max_hold_minutes", "take_profit_pct", "stop_loss_pct",
  ],
  reaction_zone_pro: [
    "reaction_zone_force_close_hhmm_et", "psychological_step", "psychological_levels_max", "breakout_hold_bars",
    "reversal_pullback_pct", "gap_threshold_pct", "max_hold_minutes", "take_profit_pct", "stop_loss_pct",
    "reaction_zone_pro_overheat_lookback_bars", "reaction_zone_pro_overheat_move_pct",
  ],
  morning_strangle: [
    "strangle_entry_start_hhmm_et", "strangle_entry_end_hhmm_et", "strangle_force_close_hhmm_et", "strangle_range_pct",
    "strangle_take_profit_return", "strangle_stop_loss_return", "strangle_stop_loss_cooldown_minutes",
    "strangle_leg_take_profit_pct", "strangle_long_leg_take_profit_pct", "strangle_short_leg_take_profit_pct",
    "strangle_leg_stop_loss_pct", "strangle_underlying_field",
  ],
  morning_strangle_pro: ["strangle_leg_take_profit_pct", "strangle_leg_stop_loss_pct"],
  morning_double_strangle: [
    "strangle_entry_start_hhmm_et", "strangle_entry_end_hhmm_et", "strangle_force_close_hhmm_et", "strangle_underlying_field",
    "double_strangle_call_long_strikes_otm", "double_strangle_call_short_strikes_otm",
    "double_strangle_put_long_strikes_otm", "double_strangle_put_short_strikes_otm",
    "double_strangle_call_long_leg_take_profit_pct", "double_strangle_call_short_leg_take_profit_pct",
    "double_strangle_put_long_leg_take_profit_pct", "double_strangle_put_short_leg_take_profit_pct",
    "double_strangle_single_leg_stop_loss_pct", "double_strangle_combo_take_profit_pct",
    "double_strangle_combo_stop_loss_pct", "double_strangle_max_total_debit", "double_strangle_require_all_legs_filled",
  ],
  morning_directional: [
    "strangle_entry_start_hhmm_et", "strangle_entry_end_hhmm_et", "strangle_force_close_hhmm_et", "strangle_underlying_field",
    "directional_down_pct", "directional_up_pct", "directional_take_profit_return", "directional_stop_loss_pct",
  ],
  gamma_scalping: [
    "gamma_entry_start_hhmm_et", "gamma_entry_end_hhmm_et", "gamma_force_close_hhmm_et", "gamma_max_hold_minutes",
    "gamma_hard_stop_loss_pct", "gamma_take_profit_min_return", "gamma_take_profit_max_return", "gamma_call_otm_steps",
    "gamma_put_otm_steps", "gamma_require_breakout_prev_day", "gamma_require_vix_rising", "gamma_vix_rising_min_pct",
    "gamma_enable_vwap_reversion", "gamma_vwap_deviation_pct", "gamma_require_leader_confirmation", "gamma_leader_min_move_pct",
    "gamma_leader_lag_minutes", "gamma_leader_lag_pct", "gamma_vix_symbol", "gamma_leader_symbol_1", "gamma_leader_symbol_2",
    "gamma_rt_vix_change_pct", "gamma_rt_qqq_change_pct", "gamma_rt_leader1_change_pct", "gamma_rt_leader2_change_pct",
  ],
  gamma_pro: [],
  opening_orb_retest_pro: ["orb_retest_force_close_hhmm_et"],
};

function CompleteQqqParameterEditor({
  config,
  onChange,
}: {
  config: Record<string, unknown>;
  onChange: (patch: Record<string, unknown>) => void;
}) {
  const publicFields = COMPLETE_QQQ_PARAMETER_FIELDS.filter(
    (field) => PUBLIC_QQQ_PARAMETER_KEYS.has(field.key) && !field.key.startsWith("option_flow_")
  );
  const renderField = (field: MultiStrategyTuningField) => {
    const kind = field.kind || "number";
    const raw = config[field.key];
    if (kind === "boolean") {
      return (
        <label key={field.key} className="flex items-center gap-2 rounded border border-slate-700/70 bg-slate-950/35 px-2 py-2 text-xs text-slate-300">
          <input type="checkbox" className="h-4 w-4 rounded border-slate-600" checked={Boolean(raw)} onChange={(e) => onChange({ [field.key]: e.target.checked })} />
          <span>{field.label}</span>
        </label>
      );
    }
    if (kind === "json") {
      const value = raw && typeof raw === "object" ? JSON.stringify(raw, null, 2) : String(raw || "{}");
      return (
        <label key={field.key} className="space-y-1 sm:col-span-2 xl:col-span-3">
          <span className="text-[11px] text-slate-500">{field.label}</span>
          <textarea className="input-base min-h-20 w-full font-mono text-xs" defaultValue={value} key={`${field.key}:${value}`} onBlur={(e) => {
            try {
              const parsed = JSON.parse(e.target.value);
              if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) onChange({ [field.key]: parsed });
            } catch { /* Keep invalid JSON editable until corrected. */ }
          }} spellCheck={false} />
        </label>
      );
    }
    const numeric = typeof raw === "number" ? raw : Number(raw);
    const display = kind === "percent" && Number.isFinite(numeric) ? numeric * 100 : (Number.isFinite(numeric) ? numeric : raw ?? "");
    return (
      <label key={field.key} className="space-y-1">
        <span className="text-[11px] text-slate-500">{field.label}</span>
        <input className="input-base w-full text-xs" type={kind === "text" ? "text" : "number"} min={field.min} step={field.step} value={String(display)} onChange={(e) => {
          if (kind === "text") onChange({ [field.key]: e.target.value });
          else {
            const next = Number(e.target.value);
            if (Number.isFinite(next)) onChange({ [field.key]: kind === "percent" ? next / 100 : next });
          }
        }} />
      </label>
    );
  };
  return (
    <details className="rounded-lg border border-slate-700/60 bg-slate-900/25 p-3">
      <summary className="cursor-pointer list-none">
        <span className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs font-semibold text-slate-200">运行基线与执行设置</span>
          <span className="text-[10px] text-slate-500">公共参数 · 点击折叠/展开</span>
        </span>
      </summary>
      <p className="mt-2 text-[11px] leading-snug text-slate-500">所有策略共用的交易时段、定价、合约和日志设置；策略入场与专属风控在下方候选策略区域配置。</p>
      <div className="mt-3 space-y-4">
        {PUBLIC_QQQ_PARAMETER_SECTIONS.map((section) => {
          const fields = publicFields.filter((field) => section.keys.includes(field.key));
          if (!fields.length) return null;
          return (
            <details key={section.title} className="rounded-md border border-slate-800/80 bg-slate-950/20 p-2" open={section.title === "执行与风险基线"}>
              <summary className="cursor-pointer text-[11px] font-medium text-cyan-200">{section.title}（{fields.length} 项）</summary>
              <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2 xl:grid-cols-3">{fields.map(renderField)}</div>
            </details>
          );
        })}
      </div>
    </details>
  );
}

const CREDIT_SPREAD_PARAMETER_FIELDS: Record<string, MultiStrategyTuningField[]> = {
  oa_orb_credit_60m_0dte: [
    { key: "oa_credit_entry_start_hhmm_et", label: "信用价差入场开始（美东）", kind: "text" },
    { key: "oa_credit_entry_end_hhmm_et", label: "信用价差入场结束（美东）", kind: "text" },
    { key: "oa_credit_force_close_hhmm_et", label: "组合强制平仓（美东）", kind: "text" },
    { key: "oa_credit_opening_range_minutes", label: "ORB 开盘区间（分钟）", kind: "number", min: 1, step: 1 },
    { key: "oa_credit_confirm_bars", label: "突破确认 K 线数", kind: "number", min: 1, step: 1 },
    { key: "oa_credit_breakout_buffer_pct", label: "突破缓冲（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "oa_credit_min_range_pct", label: "最小开盘区间（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "oa_credit_wing_width", label: "保护翼宽（美元）", kind: "number", min: 0.5, step: 0.5 },
    { key: "oa_credit_short_otm_distance", label: "卖出腿最小虚值距离（美元）", kind: "number", min: 0, step: 0.5 },
    { key: "oa_credit_min_net_credit", label: "最低净收入（每股美元）", kind: "number", min: 0, step: 0.01 },
    { key: "oa_credit_max_risk_usd", label: "最大组合风险（美元）", kind: "number", min: 1, step: 10 },
    { key: "oa_credit_max_quote_age_seconds", label: "报价最大年龄（秒）", kind: "number", min: 1, step: 1 },
    { key: "oa_credit_max_quote_skew_seconds", label: "两腿报价最大时间差（秒）", kind: "number", min: 1, step: 1 },
    { key: "oa_credit_max_leg_spread", label: "单腿最大买卖价差（美元）", kind: "number", min: 0.01, step: 0.01 },
    { key: "oa_credit_slippage_per_leg", label: "每腿滑点（美元）", kind: "number", min: 0, step: 0.01 },
    { key: "oa_credit_take_profit_fraction", label: "净收入止盈比例（%）", kind: "percent", min: 0, step: 1 },
    { key: "oa_credit_stop_loss_multiple", label: "止损净支出倍数", kind: "number", min: 0.1, step: 0.1 },
    { key: "oa_credit_max_hold_minutes", label: "最大组合持仓（分钟）", kind: "number", min: 1, step: 1 },
    { key: "oa_credit_order_timeout_seconds", label: "委托超时撤单（秒）", kind: "number", min: 1, step: 1 },
  ],
  iron_butterfly: [
    { key: "iron_butterfly_entry_start_hhmm_et", label: "铁蝶入场开始（美东）", kind: "text" },
    { key: "iron_butterfly_entry_end_hhmm_et", label: "铁蝶入场结束（美东）", kind: "text" },
    { key: "iron_butterfly_force_close_hhmm_et", label: "铁蝶组合强制平仓（美东）", kind: "text" },
    { key: "iron_butterfly_center_offset", label: "中心行权价偏移（美元）", kind: "number", step: 0.5 },
    { key: "iron_butterfly_wing_width", label: "两侧保护翼宽（美元）", kind: "number", min: 0.5, step: 0.5 },
    { key: "iron_butterfly_min_net_credit", label: "最低净收入（每股美元）", kind: "number", min: 0, step: 0.01 },
    { key: "iron_butterfly_max_risk_usd", label: "最大组合风险（美元）", kind: "number", min: 1, step: 10 },
    { key: "iron_butterfly_max_quote_age_seconds", label: "四腿报价最大年龄（秒）", kind: "number", min: 1, step: 1 },
    { key: "iron_butterfly_max_quote_skew_seconds", label: "四腿报价最大时间差（秒）", kind: "number", min: 1, step: 1 },
    { key: "iron_butterfly_max_leg_spread", label: "单腿最大买卖价差（美元）", kind: "number", min: 0.01, step: 0.01 },
    { key: "iron_butterfly_slippage_per_leg", label: "每腿滑点（美元）", kind: "number", min: 0, step: 0.01 },
    { key: "iron_butterfly_take_profit_fraction", label: "净收入止盈比例（%）", kind: "percent", min: 0, step: 1 },
    { key: "iron_butterfly_stop_loss_multiple", label: "止损净支出倍数", kind: "number", min: 0.1, step: 0.1 },
    { key: "iron_butterfly_max_hold_minutes", label: "最大组合持仓（分钟）", kind: "number", min: 1, step: 1 },
    { key: "iron_butterfly_order_timeout_seconds", label: "委托超时撤单（秒）", kind: "number", min: 1, step: 1 },
    { key: "iron_butterfly_require_all_legs_filled", label: "必须四腿全部成交", kind: "boolean" },
  ],
  iron_condor: [
    { key: "iron_condor_entry_start_hhmm_et", label: "铁鹰入场开始（美东）", kind: "text" },
    { key: "iron_condor_entry_end_hhmm_et", label: "铁鹰入场结束（美东）", kind: "text" },
    { key: "iron_condor_force_close_hhmm_et", label: "铁鹰组合强制平仓（美东）", kind: "text" },
    { key: "iron_condor_short_put_otm_distance", label: "卖出 Put 虚值距离（美元）", kind: "number", min: 0.5, step: 0.5 },
    { key: "iron_condor_short_call_otm_distance", label: "卖出 Call 虚值距离（美元）", kind: "number", min: 0.5, step: 0.5 },
    { key: "iron_condor_put_wing_width", label: "Put 保护翼宽（美元）", kind: "number", min: 0.5, step: 0.5 },
    { key: "iron_condor_call_wing_width", label: "Call 保护翼宽（美元）", kind: "number", min: 0.5, step: 0.5 },
    { key: "iron_condor_min_net_credit", label: "最低净收入（每股美元）", kind: "number", min: 0, step: 0.01 },
    { key: "iron_condor_max_risk_usd", label: "最大组合风险（美元）", kind: "number", min: 1, step: 10 },
    { key: "iron_condor_max_quote_age_seconds", label: "四腿报价最大年龄（秒）", kind: "number", min: 1, step: 1 },
    { key: "iron_condor_max_quote_skew_seconds", label: "四腿报价最大时间差（秒）", kind: "number", min: 1, step: 1 },
    { key: "iron_condor_max_leg_spread", label: "单腿最大买卖价差（美元）", kind: "number", min: 0.01, step: 0.01 },
    { key: "iron_condor_slippage_per_leg", label: "每腿滑点（美元）", kind: "number", min: 0, step: 0.01 },
    { key: "iron_condor_take_profit_fraction", label: "净收入止盈比例（%）", kind: "percent", min: 0, step: 1 },
    { key: "iron_condor_stop_loss_multiple", label: "止损净支出倍数", kind: "number", min: 0.1, step: 0.1 },
    { key: "iron_condor_max_hold_minutes", label: "最大组合持仓（分钟）", kind: "number", min: 1, step: 1 },
    { key: "iron_condor_order_timeout_seconds", label: "委托超时撤单（秒）", kind: "number", min: 1, step: 1 },
    { key: "iron_condor_require_all_legs_filled", label: "必须四腿全部成交", kind: "boolean" },
  ],
};

function CreditSpreadParameterEditor({
  variant,
  config,
  onChange,
}: {
  variant: string;
  config: Record<string, unknown>;
  onChange: (patch: Record<string, unknown>) => void;
}) {
  const fields = CREDIT_SPREAD_PARAMETER_FIELDS[variant] || [];
  if (!fields.length) return null;
  return (
    <details className="rounded-lg border border-cyan-500/30 bg-cyan-950/10 p-3" open>
      <summary className="cursor-pointer list-none">
        <span className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-xs font-semibold text-cyan-100">{qqq0dteStrategyVariantLabel(variant)} 独有参数（{fields.length} 项）</span>
          <span className="text-[10px] text-slate-500">表单修改会同步到 strategy_config</span>
        </span>
      </summary>
      <div className="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
        {fields.map((field) => {
          const kind = field.kind || "number";
          const raw = config[field.key];
          if (kind === "boolean") {
            return (
              <label key={field.key} className="flex items-center gap-2 rounded border border-slate-700/70 bg-slate-950/35 px-2 py-2 text-xs text-slate-300">
                <input type="checkbox" className="h-4 w-4 rounded border-slate-600" checked={Boolean(raw)} onChange={(e) => onChange({ [field.key]: e.target.checked })} />
                <span>{field.label}</span>
              </label>
            );
          }
          const numeric = typeof raw === "number" ? raw : Number(raw);
          const display = kind === "percent" && Number.isFinite(numeric) ? numeric * 100 : (Number.isFinite(numeric) && kind !== "text" ? numeric : raw ?? "");
          return (
            <label key={field.key} className="space-y-1">
              <span className="text-[11px] text-slate-500">{field.label}</span>
              <input
                className="input-base w-full text-xs"
                type={kind === "text" ? "text" : "number"}
                min={field.min}
                step={field.step}
                value={String(display)}
                onChange={(e) => {
                  if (kind === "text") onChange({ [field.key]: e.target.value });
                  else {
                    const next = Number(e.target.value);
                    if (Number.isFinite(next)) onChange({ [field.key]: kind === "percent" ? next / 100 : next });
                  }
                }}
              />
            </label>
          );
        })}
      </div>
    </details>
  );
}

const MULTI_STRATEGY_TUNING_FIELDS: Record<string, MultiStrategyTuningField[]> = {
  morning_strangle_pro: [
    { key: "strangle_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "strangle_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "strangle_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "strangle_range_pct", label: "前收波动上限（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_underlying_field", label: "兼容标的价格字段", kind: "text" },
    { key: "strangle_pro_opening_range_minutes", label: "开盘区间分钟", kind: "number", min: 1 },
    { key: "strangle_pro_near_leg_otm_steps", label: "近腿 OTM 档数", kind: "number", min: 0 },
    { key: "strangle_pro_far_leg_otm_steps", label: "远腿 OTM 档数", kind: "number", min: 0 },
    { key: "strangle_pro_breakout_confirm_bars", label: "突破确认 K 数", kind: "number", min: 1 },
    { key: "strangle_pro_direction_confidence_threshold", label: "方向置信度", kind: "number", min: 0, step: 0.05 },
    { key: "strangle_pro_volume_ratio_min", label: "量能比下限", kind: "number", min: 0, step: 0.1 },
    { key: "strangle_pro_max_opening_range_pct", label: "最大开盘区间（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_pro_min_opening_range_pct", label: "最小开盘区间（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_pro_breakout_buffer_pct", label: "突破缓冲（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "strangle_pro_false_break_reclaim_pct", label: "假突破收回容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "strangle_pro_vwap_max_deviation_pct", label: "VWAP 最大偏离（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_pro_overheat_lookback_bars", label: "过热回看 K 数", kind: "number", min: 1 },
    { key: "strangle_pro_overheat_move_pct", label: "过热涨跌幅（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_pro_dynamic_bias_min_minutes", label: "动态方向等待（分钟）", kind: "number", min: 0 },
    { key: "strangle_pro_dynamic_bias_break_pct", label: "动态方向突破（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "strangle_pro_dynamic_bias_volume_ratio_min", label: "动态方向量能比", kind: "number", min: 0, step: 0.1 },
    { key: "strangle_pro_dynamic_bias_enabled", label: "启用动态方向", kind: "boolean" },
    { key: "strangle_pro_dynamic_bias_vwap_confirm", label: "动态方向需 VWAP 确认", kind: "boolean" },
    { key: "strangle_pro_underlying_field", label: "标的价格字段", kind: "text" },
    { key: "strangle_short_leg_take_profit_pct", label: "短腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_leg_take_profit_pct", label: "兼容单腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_leg_stop_loss_pct", label: "单腿止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_long_leg_take_profit_pct", label: "长腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_take_profit_return", label: "组合止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_stop_loss_return", label: "组合止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_stop_loss_cooldown_minutes", label: "止损冷静期（分钟）", kind: "number", min: 0 },
    { key: "pro_market_regime_enabled", label: "启用市场状态过滤", kind: "boolean" },
    { key: "pro_market_regime_lookback_bars", label: "市场状态回看 K 数", kind: "number", min: 3 },
    { key: "pro_market_regime_min_range_pct", label: "最小波动范围（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_market_regime_min_efficiency", label: "最小趋势效率", kind: "number", min: 0, step: 0.05 },
    { key: "pro_strategy_invalidation_enabled", label: "启用策略失效保护", kind: "boolean" },
    { key: "pro_strategy_invalidation_confirm_bars", label: "失效确认 K 数", kind: "number", min: 1 },
    { key: "pro_strategy_invalidation_vwap_tolerance_pct", label: "失效 VWAP 容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_trailing_profit_enabled", label: "启用移动止盈", kind: "boolean" },
    { key: "pro_trailing_activation_return", label: "移动止盈启动收益（%）", kind: "percent", min: 0, step: 1 },
    { key: "pro_trailing_drawdown_ratio", label: "移动止盈回撤比例（%）", kind: "percent", min: 0, step: 1 },
  ],
  reaction_zone_pro: [
    { key: "reaction_zone_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "reaction_zone_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "reaction_zone_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "reaction_zone_half_width_pct", label: "反应区宽度（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "psychological_step", label: "心理价位步长", kind: "number", min: 0, step: 0.01 },
    { key: "psychological_levels_max", label: "心理价位最大数量", kind: "number", min: 1 },
    { key: "breakout_hold_bars", label: "突破保持 K 数", kind: "number", min: 1 },
    { key: "reversal_pullback_pct", label: "反转回踩阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gap_threshold_pct", label: "跳空阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "max_hold_minutes", label: "最长持有（分钟）", kind: "number", min: 1 },
    { key: "reaction_zone_pro_max_chase_pct", label: "最大追价（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "reaction_zone_pro_max_vwap_deviation_pct", label: "VWAP 最大偏离（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "reaction_zone_pro_wick_ratio_max", label: "影线比例上限（%）", kind: "percent", min: 0, step: 1 },
    { key: "reaction_zone_pro_pullback_tolerance_pct", label: "回踩容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "reaction_zone_pro_dynamic_bias_enabled", label: "启用动态方向", kind: "boolean" },
    { key: "reaction_zone_pro_dynamic_bias_min_minutes", label: "动态方向等待（分钟）", kind: "number", min: 0 },
    { key: "reaction_zone_pro_dynamic_bias_break_pct", label: "动态方向突破（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "reaction_zone_pro_dynamic_bias_volume_ratio_min", label: "动态方向量能比", kind: "number", min: 0, step: 0.1 },
    { key: "reaction_zone_pro_dynamic_bias_vwap_confirm", label: "动态方向需 VWAP 确认", kind: "boolean" },
    { key: "reaction_zone_pro_neutralize_repaired_opening_bias", label: "缺口修复后撤销偏见", kind: "boolean" },
    { key: "reaction_zone_pro_require_vwap_direction", label: "要求 VWAP 方向确认", kind: "boolean" },
    { key: "reaction_zone_pro_vwap_direction_tolerance_pct", label: "VWAP 方向容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "volume_spike_multiplier", label: "量能放大倍数", kind: "number", min: 0, step: 0.1 },
    { key: "reaction_zone_pro_require_pullback_confirm", label: "要求回踩确认", kind: "boolean" },
    { key: "pro_strategy_invalidation_confirm_bars", label: "失效确认 K 数", kind: "number", min: 1 },
    { key: "pro_market_regime_enabled", label: "启用市场状态过滤", kind: "boolean" },
    { key: "pro_market_regime_lookback_bars", label: "市场状态回看 K 数", kind: "number", min: 3 },
    { key: "pro_market_regime_min_range_pct", label: "最小波动范围（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_market_regime_min_efficiency", label: "最小趋势效率", kind: "number", min: 0, step: 0.05 },
    { key: "pro_strategy_invalidation_enabled", label: "启用策略失效保护", kind: "boolean" },
    { key: "pro_strategy_invalidation_vwap_tolerance_pct", label: "失效 VWAP 容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_trailing_profit_enabled", label: "启用移动止盈", kind: "boolean" },
    { key: "pro_trailing_activation_return", label: "移动止盈启动收益（%）", kind: "percent", min: 0, step: 1 },
    { key: "pro_trailing_drawdown_ratio", label: "移动止盈回撤比例（%）", kind: "percent", min: 0, step: 1 },
  ],
  gamma_pro: [
    { key: "strangle_underlying_field", label: "标的价格字段", kind: "text" },
    { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
    { key: "call_strikes_otm", label: "默认 Call OTM 档数", kind: "number", min: 0 },
    { key: "put_strikes_otm", label: "默认 Put OTM 档数", kind: "number", min: 0 },
    { key: "gamma_pro_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "gamma_pro_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "gamma_pro_midday_skip_start_hhmm_et", label: "午间暂停开始", kind: "text" },
    { key: "gamma_pro_midday_skip_end_hhmm_et", label: "午间暂停结束", kind: "text" },
    { key: "gamma_pro_afternoon_start_hhmm_et", label: "午后续航开始", kind: "text" },
    { key: "gamma_pro_call_otm_steps", label: "Call OTM 档数", kind: "number", min: 0 },
    { key: "gamma_pro_put_otm_steps", label: "Put OTM 档数", kind: "number", min: 0 },
    { key: "gamma_pro_breakout_confirm_bars", label: "突破确认 K 数", kind: "number", min: 0 },
    { key: "gamma_pro_vwap_pullback_pct", label: "VWAP 回踩容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_leader_min_move_pct", label: "龙头最小涨跌幅（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_leader_lag_minutes", label: "龙头领先分钟", kind: "number", min: 0 },
    { key: "gamma_leader_lag_pct", label: "龙头滞后阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_leader_symbol_1", label: "Gamma 龙头标的 1", kind: "text" },
    { key: "gamma_leader_symbol_2", label: "Gamma 龙头标的 2", kind: "text" },
    { key: "gamma_rt_qqq_change_pct", label: "实时 QQQ 变化（%）", kind: "percent", step: 0.01 },
    { key: "gamma_rt_leader1_change_pct", label: "实时龙头 1 变化（%）", kind: "percent", step: 0.01 },
    { key: "gamma_rt_leader2_change_pct", label: "实时龙头 2 变化（%）", kind: "percent", step: 0.01 },
    { key: "gamma_pro_vwap_max_deviation_pct", label: "VWAP 最大偏离（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "gamma_pro_overheat_lookback_bars", label: "过热回看 K 数", kind: "number", min: 1 },
    { key: "gamma_pro_overheat_move_pct", label: "过热涨跌幅（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "gamma_pro_enable_false_breakout_reversal", label: "启用假突破反向", kind: "boolean" },
    { key: "gamma_pro_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "gamma_pro_max_hold_minutes", label: "最长持有（分钟）", kind: "number", min: 1 },
    { key: "gamma_pro_hard_stop_loss_pct", label: "硬止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "gamma_pro_take_profit_return", label: "止盈收益率（%）", kind: "percent", min: 0, step: 1 },
    { key: "gamma_pro_require_leader_confirmation", label: "要求龙头确认", kind: "boolean" },
    { key: "volume_lookback_bars", label: "成交量回看 K 数", kind: "number", min: 2 },
    { key: "volume_spike_multiplier", label: "成交量突增倍数", kind: "number", min: 0.5, step: 0.1 },
    { key: "pro_market_regime_enabled", label: "启用市场状态过滤", kind: "boolean" },
    { key: "pro_market_regime_lookback_bars", label: "市场状态回看 K 数", kind: "number", min: 3 },
    { key: "pro_market_regime_min_range_pct", label: "最小波动范围（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_market_regime_min_efficiency", label: "最小趋势效率", kind: "number", min: 0, step: 0.05 },
    { key: "pro_strategy_invalidation_enabled", label: "启用策略失效保护", kind: "boolean" },
    { key: "pro_strategy_invalidation_confirm_bars", label: "失效确认 K 数", kind: "number", min: 1 },
    { key: "pro_strategy_invalidation_vwap_tolerance_pct", label: "失效 VWAP 容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_trailing_profit_enabled", label: "启用移动止盈", kind: "boolean" },
    { key: "pro_trailing_activation_return", label: "移动止盈启动收益（%）", kind: "percent", min: 0, step: 1 },
    { key: "pro_trailing_drawdown_ratio", label: "移动止盈回撤比例（%）", kind: "percent", min: 0, step: 1 },
  ],
  opening_orb_retest_pro: [
    { key: "orb_retest_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "orb_retest_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "orb_retest_opening_range_minutes", label: "开盘区间分钟", kind: "number", min: 1 },
    { key: "orb_retest_breakout_confirm_bars", label: "突破确认 K 数", kind: "number", min: 1 },
    { key: "orb_retest_breakout_buffer_pct", label: "突破缓冲（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "orb_retest_retest_tolerance_pct", label: "回踩容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "orb_retest_volume_ratio_min", label: "量能比下限", kind: "number", min: 0, step: 0.1 },
    { key: "orb_retest_vwap_tolerance_pct", label: "VWAP 容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "orb_retest_max_chase_pct", label: "最大追价（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "orb_retest_overheat_lookback_bars", label: "过热回看 K 数", kind: "number", min: 1 },
    { key: "orb_retest_overheat_move_pct", label: "过热涨跌幅（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "orb_retest_max_hold_minutes", label: "最长持有（分钟）", kind: "number", min: 1 },
    { key: "orb_retest_hard_stop_loss_pct", label: "硬止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "orb_retest_take_profit_return", label: "止盈收益率（%）", kind: "percent", min: 0, step: 1 },
    { key: "orb_retest_call_otm_steps", label: "Call OTM 档数", kind: "number", min: 0 },
    { key: "orb_retest_put_otm_steps", label: "Put OTM 档数", kind: "number", min: 0 },
    { key: "pro_market_regime_enabled", label: "启用市场状态过滤", kind: "boolean" },
    { key: "pro_market_regime_lookback_bars", label: "市场状态回看 K 数", kind: "number", min: 3 },
    { key: "pro_market_regime_min_range_pct", label: "最小波动范围（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_market_regime_min_efficiency", label: "最小趋势效率", kind: "number", min: 0, step: 0.05 },
    { key: "pro_strategy_invalidation_enabled", label: "启用策略失效保护", kind: "boolean" },
    { key: "pro_strategy_invalidation_confirm_bars", label: "失效确认 K 数", kind: "number", min: 1 },
    { key: "pro_strategy_invalidation_vwap_tolerance_pct", label: "失效 VWAP 容差（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "pro_trailing_profit_enabled", label: "启用移动止盈", kind: "boolean" },
    { key: "pro_trailing_activation_return", label: "移动止盈启动收益（%）", kind: "percent", min: 0, step: 1 },
    { key: "pro_trailing_drawdown_ratio", label: "移动止盈回撤比例（%）", kind: "percent", min: 0, step: 1 },
  ],
  morning_strangle: [
    { key: "strangle_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "strangle_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "strangle_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "strangle_range_pct", label: "前收波动上限（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_take_profit_return", label: "组合止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_stop_loss_return", label: "组合止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_stop_loss_cooldown_minutes", label: "止损冷静期（分钟）", kind: "number", min: 0 },
    { key: "strangle_leg_take_profit_pct", label: "兼容单腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_long_leg_take_profit_pct", label: "长腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_short_leg_take_profit_pct", label: "短腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_leg_stop_loss_pct", label: "单腿止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "strangle_underlying_field", label: "标的价格字段", kind: "text" },
    { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
    { key: "call_strikes_otm", label: "Call OTM 档数", kind: "number", min: 0 },
    { key: "put_strikes_otm", label: "Put OTM 档数", kind: "number", min: 0 },
  ],
  reaction_zone: [
    { key: "reaction_zone_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "reaction_zone_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "reaction_zone_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "reaction_zone_half_width_pct", label: "反应区宽度（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "psychological_step", label: "心理价位步长", kind: "number", min: 0, step: 0.01 },
    { key: "psychological_levels_max", label: "心理价位最大数量", kind: "number", min: 1 },
    { key: "breakout_hold_bars", label: "突破保持 K 数", kind: "number", min: 1 },
    { key: "reversal_pullback_pct", label: "反转回踩阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gap_threshold_pct", label: "跳空阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "max_hold_minutes", label: "最长持有（分钟）", kind: "number", min: 1 },
    { key: "volume_spike_multiplier", label: "量能放大倍数", kind: "number", min: 0, step: 0.1 },
    { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
    { key: "call_strikes_otm", label: "Call OTM 档数", kind: "number", min: 0 },
    { key: "put_strikes_otm", label: "Put OTM 档数", kind: "number", min: 0 },
    { key: "take_profit_pct", label: "通用止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "stop_loss_pct", label: "通用止损（%）", kind: "percent", min: 0, step: 1 },
  ],
  gamma_scalping: [
    { key: "strangle_underlying_field", label: "标的价格字段", kind: "text" },
    { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
    { key: "call_strikes_otm", label: "默认 Call OTM 档数", kind: "number", min: 0 },
    { key: "put_strikes_otm", label: "默认 Put OTM 档数", kind: "number", min: 0 },
    { key: "gamma_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "gamma_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "gamma_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "gamma_vwap_deviation_pct", label: "VWAP 偏离阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_max_hold_minutes", label: "最长持有（分钟）", kind: "number", min: 1 },
    { key: "gamma_hard_stop_loss_pct", label: "硬止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "gamma_take_profit_min_return", label: "最低止盈收益率（%）", kind: "percent", min: 0, step: 1 },
    { key: "gamma_take_profit_max_return", label: "最高止盈收益率（%）", kind: "percent", min: 0, step: 1 },
    { key: "gamma_call_otm_steps", label: "Call OTM 档数", kind: "number", min: 0 },
    { key: "gamma_put_otm_steps", label: "Put OTM 档数", kind: "number", min: 0 },
    { key: "gamma_require_breakout_prev_day", label: "要求突破前日高低点", kind: "boolean" },
    { key: "gamma_require_vix_rising", label: "要求 VIX 上升", kind: "boolean" },
    { key: "gamma_vix_rising_min_pct", label: "VIX 最小涨幅（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_enable_vwap_reversion", label: "启用 VWAP 回归", kind: "boolean" },
    { key: "gamma_require_leader_confirmation", label: "要求龙头确认", kind: "boolean" },
    { key: "gamma_leader_min_move_pct", label: "龙头最小涨跌幅（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_leader_lag_minutes", label: "龙头领先分钟", kind: "number", min: 0 },
    { key: "gamma_leader_lag_pct", label: "龙头滞后阈值（%）", kind: "percent", min: 0, step: 0.01 },
    { key: "gamma_vix_symbol", label: "Gamma VIX 标的", kind: "text" },
    { key: "gamma_leader_symbol_1", label: "Gamma 龙头标的 1", kind: "text" },
    { key: "gamma_leader_symbol_2", label: "Gamma 龙头标的 2", kind: "text" },
    { key: "gamma_rt_vix_change_pct", label: "实时 VIX 变化（%）", kind: "percent", step: 0.01 },
    { key: "gamma_rt_qqq_change_pct", label: "实时 QQQ 变化（%）", kind: "percent", step: 0.01 },
    { key: "gamma_rt_leader1_change_pct", label: "实时龙头 1 变化（%）", kind: "percent", step: 0.01 },
    { key: "gamma_rt_leader2_change_pct", label: "实时龙头 2 变化（%）", kind: "percent", step: 0.01 },
    { key: "volume_lookback_bars", label: "成交量回看 K 数", kind: "number", min: 2 },
    { key: "volume_spike_multiplier", label: "成交量突增倍数", kind: "number", min: 0, step: 0.1 },
  ],
  morning_double_strangle: [
    { key: "strangle_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "strangle_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "strangle_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "strangle_range_pct", label: "前收波动上限（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "strangle_stop_loss_cooldown_minutes", label: "止损冷静期（分钟）", kind: "number", min: 0 },
    { key: "strangle_underlying_field", label: "标的价格字段", kind: "text" },
    { key: "double_strangle_call_long_strikes_otm", label: "Call 长腿 OTM", kind: "number", min: 1 },
    { key: "double_strangle_call_short_strikes_otm", label: "Call 短腿 OTM", kind: "number", min: 0 },
    { key: "double_strangle_put_long_strikes_otm", label: "Put 长腿 OTM", kind: "number", min: 1 },
    { key: "double_strangle_put_short_strikes_otm", label: "Put 短腿 OTM", kind: "number", min: 0 },
    { key: "double_strangle_call_long_leg_take_profit_pct", label: "Call 长腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_call_short_leg_take_profit_pct", label: "Call 短腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_put_long_leg_take_profit_pct", label: "Put 长腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_put_short_leg_take_profit_pct", label: "Put 短腿止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_single_leg_stop_loss_pct", label: "单腿止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_combo_take_profit_pct", label: "组合止盈（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_combo_stop_loss_pct", label: "组合止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "double_strangle_max_total_debit", label: "最大组合权利金", kind: "number", min: 0, step: 0.01 },
    { key: "double_strangle_require_all_legs_filled", label: "要求四腿全部成交", kind: "boolean" },
    { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
  ],
  morning_directional: [
    { key: "strangle_entry_start_hhmm_et", label: "开仓开始", kind: "text" },
    { key: "strangle_entry_end_hhmm_et", label: "开仓结束", kind: "text" },
    { key: "strangle_force_close_hhmm_et", label: "强制平仓", kind: "text" },
    { key: "strangle_underlying_field", label: "标的价格字段", kind: "text" },
    { key: "directional_down_pct", label: "下跌阈值（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "directional_up_pct", label: "上涨阈值（%）", kind: "percent", min: 0, step: 0.05 },
    { key: "directional_take_profit_return", label: "止盈收益率（%）", kind: "percent", min: 0, step: 1 },
    { key: "directional_stop_loss_pct", label: "止损（%）", kind: "percent", min: 0, step: 1 },
    { key: "strike_step", label: "行权价步长", kind: "number", min: 0.01, step: 0.5 },
    { key: "call_strikes_otm", label: "Call OTM 档数", kind: "number", min: 0 },
    { key: "put_strikes_otm", label: "Put OTM 档数", kind: "number", min: 0 },
  ],
};

function MultiStrategyTuningControl({
  baseConfig,
  variants,
  optionFlowSupported,
  onChange,
}: {
  baseConfig: Record<string, unknown>;
  variants: string[];
  optionFlowSupported: boolean;
  onChange: (next: Record<string, Record<string, unknown>>) => void;
}) {
  const raw = asRecord(baseConfig.multi_strategy_strategy_configs);
  const overrides = raw
    ? Object.fromEntries(Object.entries(raw).filter(([, value]) => asRecord(value))) as Record<string, Record<string, unknown>>
    : {};
  const [editingVariant, setEditingVariant] = useState(variants[0] || "");
  const variant = variants.includes(editingVariant) ? editingVariant : variants[0] || "";
  const effective = { ...baseConfig, ...(overrides[variant] || {}) };
  const override = overrides[variant] || {};
  const hasOptionFlowOverride = optionFlowSupported && OPTION_FLOW_DECISION_FIELDS.some((field) => Object.prototype.hasOwnProperty.call(override, field.key));
  const fields = MULTI_STRATEGY_TUNING_FIELDS[variant] || [];
  const setField = (key: string, value: unknown) => {
    onChange({ ...overrides, [variant]: { ...override, [key]: value } });
  };
  const clearField = (key: string) => {
    const next = { ...override };
    delete next[key];
    onChange({ ...overrides, [variant]: next });
  };
  const setOptionFlowOverride = (enabled: boolean) => {
    const next = { ...override };
    for (const field of OPTION_FLOW_DECISION_FIELDS) {
      if (enabled) next[field.key] = effective[field.key];
      else delete next[field.key];
    }
    onChange({ ...overrides, [variant]: next });
  };
  const replaceJson = (text: string) => {
    try {
      const parsed = JSON.parse(text);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) onChange({ ...overrides, [variant]: parsed });
    } catch {
      // Keep the textarea editable; validation happens again on the next edit.
    }
  };

  return (
    <details className="space-y-3 rounded-md border border-cyan-500/25 bg-cyan-950/10 p-3" open>
      <summary className="cursor-pointer list-none">
        <span className="text-sm font-medium text-cyan-100">候选策略独立调参（点击折叠/展开）</span>
      </summary>
      <div className="flex flex-wrap items-end justify-between gap-2">
        <p className="text-[11px] text-slate-400">可覆盖当前策略的全部相关参数；未覆盖字段继承公共配置。</p>
        <label className="space-y-1">
          <span className="block text-[11px] text-slate-500">当前候选策略</span>
          <select className="input-base min-w-52 text-sm" value={variant} onChange={(e) => setEditingVariant(e.target.value)}>
            {variants.map((item) => (
              <option key={item} value={item}>{qqq0dteStrategyVariantLabel(item)}</option>
            ))}
          </select>
        </label>
      </div>
      <details className="rounded border border-cyan-500/20 bg-slate-950/20 p-2" open>
        <summary className="cursor-pointer text-[11px] font-medium text-cyan-100">{qqq0dteStrategyVariantLabel(variant)} 策略参数（{fields.length} 项）</summary>
      <div className="grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-3">
        {fields.map((field) => {
          const inherited = !Object.prototype.hasOwnProperty.call(override, field.key);
          const kind = field.kind || "number";
          if (kind === "boolean") {
            return (
              <label key={field.key} className="flex items-center gap-2 rounded border border-slate-700/70 bg-slate-950/35 px-2 py-2 text-xs text-slate-300">
                <input type="checkbox" className="h-4 w-4" checked={Boolean(effective[field.key])} onChange={(e) => setField(field.key, e.target.checked)} />
                <span>{field.label}</span>
                {inherited ? <span className="ml-auto text-[10px] text-slate-500">继承</span> : null}
              </label>
            );
          }
          const rawValue = effective[field.key];
  const displayValue = kind === "percent" && typeof rawValue === "number" ? Number((rawValue * 100).toFixed(6)) : rawValue ?? "";
          return (
            <label key={field.key} className="space-y-1">
              <span className="flex items-center justify-between text-[11px] text-slate-500"><span>{field.label}</span>{inherited ? <span>继承</span> : <button type="button" className="text-cyan-300 hover:text-cyan-100" onClick={() => clearField(field.key)}>恢复继承</button>}</span>
              <input
                className="input-base w-full text-xs"
                type={kind === "text" ? "text" : "number"}
                min={field.min}
                step={field.step}
                value={String(displayValue)}
                onChange={(e) => {
                  if (kind === "text") setField(field.key, e.target.value);
                  else {
                    const n = Number(e.target.value);
                    if (Number.isFinite(n)) setField(field.key, kind === "percent" ? n / 100 : n);
                  }
                }}
              />
            </label>
          );
        })}
      </div>
      </details>
      {optionFlowSupported ? (
        <details className="border-t border-slate-700/70 pt-3" open={hasOptionFlowOverride}>
          <summary className="cursor-pointer text-[11px] font-medium text-amber-100">
            期权流决策参数覆盖（{hasOptionFlowOverride ? "已覆盖" : "继承公共参数"}）
          </summary>
          <label className="flex items-start gap-3 rounded border border-amber-500/25 bg-amber-950/10 px-3 py-2">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 accent-amber-400"
              checked={hasOptionFlowOverride}
              onChange={(e) => setOptionFlowOverride(e.target.checked)}
            />
            <span>
              <span className="block text-xs font-medium text-amber-100">覆盖此策略的期权流决策参数</span>
              <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">未开启时，继承上方“期权流评分”的公共开关、采集参数、评分与过滤阈值，避免重复配置。</span>
              </span>
          </label>
          {hasOptionFlowOverride ? (
            <div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-3">
              {OPTION_FLOW_DECISION_FIELDS.map((field) => {
                const kind = field.kind || "number";
                if (kind === "boolean") {
                  return (
                    <label key={field.key} className="flex items-center gap-2 rounded border border-slate-700/70 bg-slate-950/35 px-2 py-2 text-xs text-slate-300">
                      <input type="checkbox" className="h-4 w-4" checked={Boolean(effective[field.key])} onChange={(e) => setField(field.key, e.target.checked)} />
                      <span>{field.label}</span>
                    </label>
                  );
                }
                const rawValue = effective[field.key];
                const displayValue = kind === "percent" && typeof rawValue === "number" ? Number((rawValue * 100).toFixed(6)) : rawValue ?? "";
                return (
                  <label key={field.key} className="space-y-1">
                    <span className="text-[11px] text-slate-500">{field.label}</span>
                    <input className="input-base w-full text-xs" type="number" min={field.min} step={field.step} value={String(displayValue)} onChange={(e) => {
                      const n = Number(e.target.value);
                      if (Number.isFinite(n)) setField(field.key, kind === "percent" ? n / 100 : n);
                    }} />
                  </label>
                );
              })}
            </div>
          ) : null}
        </details>
      ) : null}
      <details>
        <summary className="cursor-pointer text-[11px] text-slate-400">高级覆盖 JSON（当前策略）</summary>
        <textarea
          className="input-base mt-2 min-h-28 w-full font-mono text-[11px]"
          defaultValue={JSON.stringify(override, null, 2)}
          key={`${variant}:${JSON.stringify(override)}`}
          onBlur={(e) => replaceJson(e.target.value)}
          spellCheck={false}
        />
      </details>
    </details>
  );
}

function formatDateTimeInZone(date: Date | null, timeZone: string): string {
  if (!date) return "-";
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(date);
}

function formatLastBarTimes(lastBarUtc: unknown): { utc: string; et: string } {
  const d = parseUtcDateTime(lastBarUtc);
  if (!d) {
    const raw = asString(lastBarUtc);
    return { utc: raw || "-", et: "-" };
  }
  return {
    utc: formatDateTimeInZone(d, "UTC"),
    et: formatDateTimeInZone(d, "America/New_York"),
  };
}

function optionTradeActionLabel(value: unknown, side: unknown): string {
  const action = String(value || "").toLowerCase();
  const s = String(side || "").toLowerCase();
  if (action === "open" || s === "buy") return "开仓";
  if (action === "close" || s === "sell") return "平仓";
  if (action === "import") return "导入持仓";
  if (action === "manual_close") return "手动关闭";
  return action || "记录";
}

function optionTradeModeLabel(row: OptionTradeRecord): string {
  if (row.dry_run || row.mode === "simulated") return "模拟";
  return "实盘";
}

function optionTradeSideLabel(value: unknown): string {
  const s = String(value || "").toLowerCase();
  if (s === "buy") return "买入";
  if (s === "sell") return "卖出";
  return s || "—";
}

function optionTradeStrategyVariant(value: unknown): string {
  const v = String(value || "").trim().toLowerCase();
  if (!v) return "";
  const variants = [
    "iron_butterfly",
    "iron_condor",
    "morning_double_strangle",
    "morning_directional",
    "morning_strangle_pro",
    "opening_orb_retest_pro",
    "reaction_zone_pro",
    "gamma_scalping",
    "morning_strangle",
    "reaction_zone",
    "gamma_pro",
    "multi_strategy",
  ];
  return variants.find((x) => v === x || v.startsWith(`${x}_`) || v.includes(x)) || v;
}

function optionTradeStrategyOrReasonLabel(row: OptionTradeRecord): string {
  const action = String(row.action || "").toLowerCase();
  const side = String(row.side || "").toLowerCase();
  if (action === "import") return "导入";
  if (action === "manual_close") return "手动关闭";
  if (action === "open" || side === "buy") {
    const variant = optionTradeStrategyVariant(row.strategy_variant || row.entry_strategy_variant || row.combo_mode);
    return variant ? qqq0dteStrategyVariantLabel(variant) : "—";
  }
  const reasonText = [
    row.close_reason,
    row.exit_reason,
    row.reason,
    Array.isArray(row.reasons) ? row.reasons.join(" ") : row.reasons,
    row.event,
    row.source,
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();
  if (/(take_profit|profit|tp|止盈)/.test(reasonText)) return "止盈";
  if (/(strategy_invalidated|thesis_invalidated|策略失效)/.test(reasonText)) return "策略失效平仓";
  if (/(stop_loss|hard_stop|loss|sl|止损)/.test(reasonText)) return "止损";
  if (/(force_close|time_exit|timeout|expiry|expired|cutoff|session_end|dte_exit|强制|时间|到期)/.test(reasonText)) return "强制平仓";
  if (action === "close" || side === "sell") return "平仓";
  return "—";
}

function orderLifecycleStateLabel(value: unknown): string {
  const state = String(value || "").trim().toLowerCase();
  if (state === "submitted") return "已提交";
  if (state === "active") return "挂单中";
  if (state === "filled") return "已成交";
  if (state === "uncertain") return "状态不确定";
  if (state === "rejected") return "已拒绝";
  if (state === "cancelled") return "已取消";
  if (state === "cancel_requested") return "撤单中";
  if (state === "manual_review") return "人工复核";
  if (state === "unknown") return "未知";
  return state || "—";
}

function orderLifecycleEventLabel(value: unknown): string {
  const event = String(value || "").trim().toLowerCase();
  if (event === "entry_submitted") return "入场单提交";
  if (event === "entry_reconciliation") return "入场核对";
  if (event === "entry_active_orders_cancelled") return "未成交单撤单";
  if (event === "entry_submit_failed_after_order_ids") return "提交异常";
  if (event === "manual_review_lock") return "复核锁定";
  return event || "—";
}

function orderLifecycleToneClass(value: unknown): string {
  const state = String(value || "").trim().toLowerCase();
  if (state === "manual_review" || state === "rejected") return "text-rose-200";
  if (state === "uncertain" || state === "active" || state === "cancel_requested" || state === "submitted") return "text-amber-200";
  if (state === "filled" || state === "cancelled") return "text-emerald-300";
  return "text-slate-300";
}

export function qqq0dteStrategyDisplayName(strategy_config: Record<string, unknown> | undefined | null): string {
  if (!strategy_config || typeof strategy_config !== "object") return "反应区";
  const v = strategy_config.strategy_variant;
  if (v === "morning_strangle") return "早盘宽跨";
  if (v === "morning_strangle_pro") return "早盘宽跨 Pro";
  if (v === "opening_orb_retest_pro") return "ORB 开盘区间回踩突破 Pro";
  if (v === "oa_orb_credit_60m_0dte") return "Option Alpha 风格 ORB 60 分钟信用价差";
  if (v === "iron_butterfly") return "铁蝶（四腿信用价差，研究/模拟）";
  if (v === "iron_condor") return "铁鹰（四腿信用价差，研究/模拟）";
  if (v === "morning_double_strangle") return "早盘双宽跨";
  if (v === "morning_directional") return "早盘方向单";
  if (v === "gamma_scalping") return "Gamma 剥头皮";
  if (v === "gamma_pro") return "Gamma Pro";
  if (v === "multi_strategy") return "多策略优选";
  if (v === "reaction_zone_pro") return "反应区 Pro";
  if (v === "reaction_zone") return "反应区";
  if (typeof v === "string" && v.trim()) return v.trim();
  return "反应区";
}

function snapshotOptionLabel(run: SnapshotRun, idx: number, sortKey: string): string {
  const strat = qqq0dteStrategyDisplayName(run.strategy_config);
  const m = run.metrics || {};
  const pnl = Number(m.realized_pnl ?? 0);
  const rp = m.return_pct;
  const main =
    sortKey === "return_pct" && rp != null && Number.isFinite(Number(rp))
      ? `盈亏率 ${Number(rp).toFixed(2)}%`
      : `PnL ${pnl.toFixed(2)}`;
  const day = typeof run.created_at === "string" ? run.created_at.slice(0, 10) : "?";
  const idShort = (run.id || "").slice(0, 6);
  return `#${idx + 1} ${strat} · ${main} · ${day} · ${idShort}`;
}

function stableJson(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map((item) => stableJson(item)).join(",")}]`;
  if (value && typeof value === "object") {
    const record = value as Record<string, unknown>;
    return `{${Object.keys(record)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${stableJson(record[key])}`)
      .join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}

function shortConfigHash(value: unknown): string {
  const input = stableJson(value);
  let hash = 2166136261;
  for (let i = 0; i < input.length; i += 1) {
    hash ^= input.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  return (hash >>> 0).toString(16).padStart(8, "0");
}

function defaultLiveConfig(variant: QqqLiveWorkerVariant): LiveWorkerConfig {
  return {
    api_base_url: "http://127.0.0.1:8010",
    symbol: "QQQ.US",
    stock_options_mode: variant === "1dte",
    stock_pool: variant === "1dte" ? ["QQQ.US"] : [],
    history_days: 2,
    kline: "1m",
    poll_seconds: 30,
    dry_run: true,
    iron_spread_local_simulation_enabled: true,
    confirmation_token: null,
    expiry_date: null,
    expiry_offset_days: variant === "1dte" ? 1 : 0,
    kline_wall_clock_timezone: "auto",
    resolve: { strike_window: 5, standard_only: false, max_strike_diff: 1.5 },
    strategy_config: {},
  };
}

function mergeConfig(server: Partial<LiveWorkerConfig> | undefined, variant: QqqLiveWorkerVariant): LiveWorkerConfig {
  const base = defaultLiveConfig(variant);
  if (!server || typeof server !== "object") return { ...base, strategy_config: {} };
  const r = server.resolve;
  const kwtz =
    typeof server.kline_wall_clock_timezone === "string" && server.kline_wall_clock_timezone.trim()
      ? server.kline_wall_clock_timezone.trim()
      : base.kline_wall_clock_timezone;
  const offRaw = server.expiry_offset_days;
  const off =
    typeof offRaw === "number" && Number.isFinite(offRaw)
      ? Math.max(0, Math.floor(offRaw))
      : base.expiry_offset_days ?? 0;
  return {
    ...base,
    ...server,
    expiry_offset_days: off,
    kline_wall_clock_timezone: kwtz,
    resolve: {
      ...base.resolve,
      ...(typeof r === "object" && r !== null ? r : {}),
    },
    strategy_config: pruneLiveWorkerStrategyConfig(
      server.strategy_config &&
        typeof server.strategy_config === "object" &&
        !Array.isArray(server.strategy_config)
        ? { ...(server.strategy_config as Record<string, unknown>) }
        : {}
    ),
  };
}

function parseStrategyConfigObject(raw: string): Record<string, unknown> {
  try {
    const cleaned = stripStrategyConfigHashComments(raw || "");
    const o = JSON.parse(cleaned || "{}") as unknown;
    if (typeof o !== "object" || o === null || Array.isArray(o)) return {};
    return o as Record<string, unknown>;
  } catch {
    return {};
  }
}

/** 按 strategy_variant 白名单筛选并补齐默认值，写入 live_worker_config 时保留本策略完整字段 */
function pruneLiveWorkerStrategyConfig(sc: Record<string, unknown>): Record<string, unknown> {
  const v = coerceStrategyVariant(sc.strategy_variant);
  return completeStrategyConfigByVariant(v, { ...sc, strategy_variant: v });
}

/** 发布版本只比较会改变交易逻辑的参数；日志开关属于观测配置，不改变策略版本。 */
function comparablePublishedStrategyConfig(sc: Record<string, unknown>): Record<string, unknown> {
  const normalized = pruneLiveWorkerStrategyConfig(sc);
  const { log_decisions: _logDecisions, ...strategyIdentity } = normalized;
  return strategyIdentity;
}

function numFromSc(sc: Record<string, unknown>, key: string, fallback: number): number {
  const v = sc[key];
  if (typeof v === "number" && Number.isFinite(v)) return v;
  if (typeof v === "string" && v.trim() !== "" && Number.isFinite(Number(v))) return Number(v);
  return fallback;
}

function strFromSc(sc: Record<string, unknown>, key: string, fallback: string): string {
  const v = sc[key];
  if (typeof v === "string") return v;
  if (typeof v === "number" && Number.isFinite(v)) return String(v);
  return fallback;
}

function boolFromSc(sc: Record<string, unknown>, key: string, fallback: boolean): boolean {
  const v = sc[key];
  if (typeof v === "boolean") return v;
  return fallback;
}

function normalizeStockPoolText(value: unknown, fallbackSymbol: string): string {
  const fallback = (fallbackSymbol || "QQQ.US").trim().toUpperCase();
  if (Array.isArray(value)) {
    const out = value.map((x) => String(x || "").trim().toUpperCase()).filter(Boolean);
    return (out.length ? out : [fallback]).join(", ");
  }
  if (typeof value === "string" && value.trim()) return value;
  return fallback;
}

function parseStockPoolInput(value: string, fallbackSymbol: string): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of String(value || "").split(/[\s,;，；]+/)) {
    let sym = raw.trim().toUpperCase();
    if (!sym) continue;
    if (!sym.includes(".")) sym = `${sym}.US`;
    if (seen.has(sym)) continue;
    seen.add(sym);
    out.push(sym);
  }
  if (!out.length) out.push((fallbackSymbol || "QQQ.US").trim().toUpperCase());
  return out;
}

function syncStrategyTimezone(sc: Record<string, unknown>, timezone: string): Record<string, unknown> {
  const tz = String(timezone || "").trim();
  if (tz.toLowerCase() === "auto") return { ...sc };
  const resolved = tz || "Asia/Shanghai";
  return { ...sc, assume_bars_timezone: resolved };
}

export function Qqq0dteLiveAutoPanel({
  liveVariant = "0dte",
  pageSymbol,
  pageKline,
  strategyConfig,
  onWorkerStrategyVariantChange,
}: {
  liveVariant?: QqqLiveWorkerVariant;
  pageSymbol: string;
  pageKline: string;
  strategyConfig: Record<string, unknown> | null;
  /** Reports the strategy variant currently loaded from/saved to the Worker config. */
  onWorkerStrategyVariantChange?: (variant: string | null) => void;
}) {
  const liveApiBase = useMemo(
    () => (liveVariant === "1dte" ? "/strategy/qqq-1dte" : "/strategy/qqq-0dte"),
    [liveVariant]
  );
  const workerModuleApiBase = liveVariant === "1dte" ? "/auto-trading/options-1dte" : "/auto-trading/options-0dte";
  const strategyApiBase = "/strategy/qqq-0dte";
  const dataDirLabel = liveVariant === "1dte" ? "data/qqq_1dte" : "data/qqq_0dte";

  const [draft, setDraft] = useState<LiveWorkerConfig>(() => ({
    ...defaultLiveConfig(liveVariant),
    strategy_config: {},
  }));
  const [strategyJson, setStrategyJson] = useState("{}");
  const [cfgLoading, setCfgLoading] = useState(false);
  const [cfgErr, setCfgErr] = useState("");
  const [cfgMsg, setCfgMsg] = useState("");
  const [jsonInlineErr, setJsonInlineErr] = useState("");
  const [pinSaving, setPinSaving] = useState(false);
  const [svc, setSvc] = useState<ServicesStatus | null>(() => servicesStatusCache[liveVariant] || null);
  const [optionFlowCollector, setOptionFlowCollector] = useState<OptionFlowCollectorStatus | null>(null);
  const [optionFlowProcess, setOptionFlowProcess] = useState<OptionFlowProcessStatus | null>(null);
  const [optionFlowProcessState, setOptionFlowProcessState] = useState<CollectorQueryState>("loading");
  const [optionFlowMetricsState, setOptionFlowMetricsState] = useState<CollectorQueryState>("loading");
  const [svcLoading, setSvcLoading] = useState(false);
  const [svcErr, setSvcErr] = useState("");
  const [fastQuote, setFastQuote] = useState<FastQuoteResponse | null>(null);
  const [opLoading, setOpLoading] = useState(false);
  const [workerAction, setWorkerAction] = useState<WorkerAction>("idle");
  const [workspaceTab, setWorkspaceTab] = useState<QqqWorkspaceTab>("runtime");
  const [density, setDensity] = useState<"standard" | "compact" | "cautious">("standard");

  const [snapshotSort, setSnapshotSort] = useState<"realized_pnl" | "return_pct">("realized_pnl");
  const [topSnapshots, setTopSnapshots] = useState<TopSnapshotsResponse | null>(null);
  const [snapshotsLoading, setSnapshotsLoading] = useState(false);
  const [snapshotsErr, setSnapshotsErr] = useState("");
  const [snapshotPickIndex, setSnapshotPickIndex] = useState(0);
  const [syncSnapshotRequestFields, setSyncSnapshotRequestFields] = useState(true);
  const [legacySnapshotOpen, setLegacySnapshotOpen] = useState(false);
  const [publishedStrategy, setPublishedStrategy] = useState<AgentStrategyLabStatus | null>(null);
  const [publishedStrategyLoading, setPublishedStrategyLoading] = useState(false);

  const [strategyRec, setStrategyRec] = useState<StrategyRecommendationResponse | null>(null);
  const [strategyRecLoading, setStrategyRecLoading] = useState(false);

  const [decisionLogOpen, setDecisionLogOpen] = useState(false);
  const [decisionTail, setDecisionTail] = useState<LiveWorkerDecisionTailResponse | null>(null);
  const [decisionTailErr, setDecisionTailErr] = useState("");
  const [decisionTailLoading, setDecisionTailLoading] = useState(false);
  const [decisionArchive, setDecisionArchive] = useState<LiveWorkerDecisionArchiveResponse | null>(null);
  const [decisionArchiveDate, setDecisionArchiveDate] = useState("");
  const [decisionArchiveErr, setDecisionArchiveErr] = useState("");
  const [decisionArchiveLoading, setDecisionArchiveLoading] = useState(false);
  const [tradeRecords, setTradeRecords] = useState<OptionTradeRecordsResponse | null>(null);
  const [tradeRecordsErr, setTradeRecordsErr] = useState("");
  const [tradeRecordsLoading, setTradeRecordsLoading] = useState(false);
  const [tradeRecordsExpanded, setTradeRecordsExpanded] = useState(false);
  const statusInFlightRef = useRef(false);
  const collectorProcessInFlightRef = useRef(false);
  const collectorMetricsInFlightRef = useRef<Set<QqqLiveWorkerVariant>>(new Set());
  const activeFlowVariantRef = useRef(liveVariant);
  activeFlowVariantRef.current = liveVariant;
  const quoteInFlightRef = useRef(false);
  const decisionTailInFlightRef = useRef(false);
  const tradeRecordsInFlightRef = useRef(false);

  const tradeRecordItems = useMemo(() => tradeRecords?.items || [], [tradeRecords]);
  const visibleTradeRecordItems = useMemo(
    () => (tradeRecordsExpanded ? tradeRecordItems : tradeRecordItems.slice(0, 5)),
    [tradeRecordItems, tradeRecordsExpanded]
  );

  const strategyConfigParsed = useMemo(() => parseStrategyConfigObject(strategyJson), [strategyJson]);
  const currentStrategyVariant = strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone");
  const localIronSimulationStrategy = currentStrategyVariant === "iron_butterfly" || currentStrategyVariant === "iron_condor";
  const ironSimulationDisabled = localIronSimulationStrategy && draft.iron_spread_local_simulation_enabled === false;
  const isMultiStrategyMode = currentStrategyVariant === "multi_strategy";
  const publishedApproval = publishedStrategy?.last_approval || null;
  const publishedStrategyConfig = publishedApproval?.strategy_config;
  const publishedConfigMatches = Boolean(
    publishedStrategyConfig &&
      Object.keys(publishedStrategyConfig).length &&
      stableJson(comparablePublishedStrategyConfig(publishedStrategyConfig)) === stableJson(comparablePublishedStrategyConfig(strategyConfigParsed))
  );
  const savedStrategyConfig = draft.strategy_config && typeof draft.strategy_config === "object" ? draft.strategy_config : {};
  const strategyConfigDirty = stableJson(comparablePublishedStrategyConfig(savedStrategyConfig)) !== stableJson(comparablePublishedStrategyConfig(strategyConfigParsed));
  const loadedConfigHash = shortConfigHash(savedStrategyConfig);

  const patchStrategyConfig = useCallback((patch: Record<string, unknown>) => {
    setStrategyJson((prev) => {
      const cur = parseStrategyConfigObject(prev);
      const next = { ...cur, ...patch };
      return stringifyStrategyConfigWithHints(next);
    });
  }, []);

  const fetchStrategyRecommendation = useCallback(async () => {
    setStrategyRecLoading(true);
    try {
      const r = await apiGet<StrategyRecommendationResponse>(`${liveApiBase}/strategy-recommendation`, {
        cacheTtlMs: 0,
        timeoutMs: 12000,
        retries: 0,
      });
      setStrategyRec(r);
    } catch {
      setStrategyRec({
        ok: false,
        message: "无法加载系统推荐（请确认 API 已启动并可访问）。",
      });
    } finally {
      setStrategyRecLoading(false);
    }
  }, [liveApiBase]);

  const fetchDecisionTail = useCallback(async () => {
    if (decisionTailInFlightRef.current) return;
    decisionTailInFlightRef.current = true;
    setDecisionTailLoading(true);
    setDecisionTailErr("");
    try {
      const r = await apiGet<LiveWorkerDecisionTailResponse>(`${liveApiBase}/live-worker-decision-tail?limit=20`, {
        cacheTtlMs: 5000,
        timeoutMs: 12000,
        retries: 0,
      });
      if (r && typeof r === "object" && r.ok === false) {
        setDecisionTailErr(typeof r.error === "string" ? r.error : "无法读取决策日志");
        setDecisionTail(null);
        return;
      }
      setDecisionTail(r && typeof r === "object" ? r : null);
    } catch (e: unknown) {
      setDecisionTailErr(e instanceof Error ? e.message : String(e));
      setDecisionTail(null);
    } finally {
      setDecisionTailLoading(false);
      decisionTailInFlightRef.current = false;
    }
  }, [liveApiBase]);

  const fetchDecisionArchive = useCallback(async (requestedDate?: string) => {
    setDecisionArchiveLoading(true);
    setDecisionArchiveErr("");
    try {
      const dateQuery = requestedDate ? `&session_date=${encodeURIComponent(requestedDate)}` : "";
      const r = await apiGet<LiveWorkerDecisionArchiveResponse>(`${liveApiBase}/live-worker-decision-archive?limit=100${dateQuery}`, {
        cacheTtlMs: 0,
        timeoutMs: 12000,
        retries: 0,
      });
      if (r && typeof r === "object" && r.ok === false) {
        setDecisionArchiveErr(typeof r.error === "string" ? r.error : "无法读取历史决策归档");
        setDecisionArchive(null);
        return;
      }
      setDecisionArchive(r && typeof r === "object" ? r : null);
      if (!requestedDate && r?.archive_date) setDecisionArchiveDate(r.archive_date);
    } catch (e: unknown) {
      setDecisionArchiveErr(e instanceof Error ? e.message : String(e));
      setDecisionArchive(null);
    } finally {
      setDecisionArchiveLoading(false);
    }
  }, [liveApiBase]);

  const fetchTradeRecords = useCallback(async () => {
    if (tradeRecordsInFlightRef.current) return;
    tradeRecordsInFlightRef.current = true;
    setTradeRecordsLoading(true);
    setTradeRecordsErr("");
    try {
      const r = await apiGet<OptionTradeRecordsResponse>(`${liveApiBase}/live-worker-trade-records?limit=50`, {
        cacheTtlMs: 10000,
        timeoutMs: 12000,
        retries: 0,
      });
      if (r && typeof r === "object" && r.ok === false) {
        setTradeRecordsErr(typeof r.error === "string" ? r.error : "无法读取交易记录");
        setTradeRecords(null);
        return;
      }
      setTradeRecords(r && typeof r === "object" ? r : null);
    } catch (e: unknown) {
      setTradeRecordsErr(e instanceof Error ? e.message : String(e));
      setTradeRecords(null);
    } finally {
      setTradeRecordsLoading(false);
      tradeRecordsInFlightRef.current = false;
    }
  }, [liveApiBase]);

  useEffect(() => {
    void fetchStrategyRecommendation();
    const t = window.setInterval(() => void fetchStrategyRecommendation(), 600_000);
    return () => window.clearInterval(t);
  }, [fetchStrategyRecommendation]);

  useEffect(() => {
    if (!decisionLogOpen) return;
    void fetchDecisionTail();
    void fetchDecisionArchive();
    const t = window.setInterval(() => {
      if (!document.hidden) {
        void fetchDecisionTail();
        void fetchDecisionArchive(decisionArchiveDate || undefined);
      }
    }, 45_000);
    return () => window.clearInterval(t);
  }, [decisionArchiveDate, decisionLogOpen, fetchDecisionArchive, fetchDecisionTail]);

  useEffect(() => {
    void fetchTradeRecords();
    const t = window.setInterval(() => {
      if (!document.hidden) void fetchTradeRecords();
    }, tradeRecordsExpanded ? 30_000 : 60_000);
    return () => window.clearInterval(t);
  }, [fetchTradeRecords, tradeRecordsExpanded]);

  const applyDraftStrategyFromJson = useCallback((cfg: LiveWorkerConfig) => {
    try {
      const sc = cfg.strategy_config && Object.keys(cfg.strategy_config).length ? cfg.strategy_config : {};
      setStrategyJson(stringifyStrategyConfigWithHints(sc));
    } catch {
      setStrategyJson("{}");
    }
  }, []);

  const reportWorkerStrategyVariant = useCallback((cfg: LiveWorkerConfig | null | undefined) => {
    const raw = cfg?.strategy_config?.strategy_variant;
    const variant = typeof raw === "string" && raw.trim() ? raw.trim() : null;
    onWorkerStrategyVariantChange?.(variant);
  }, [onWorkerStrategyVariantChange]);

  const loadConfig = useCallback(async () => {
    setCfgErr("");
    setCfgLoading(true);
    try {
      const r = await apiGet<{ config?: LiveWorkerConfig }>(`${liveApiBase}/live-worker-config`, {
        cacheTtlMs: 0,
        timeoutMs: 15000,
        retries: 1,
      });
      const cfg = mergeConfig(r?.config, liveVariant);
      setDraft(cfg);
      applyDraftStrategyFromJson(cfg);
      reportWorkerStrategyVariant(cfg);
    } catch (e: unknown) {
      setCfgErr(e instanceof Error ? e.message : String(e));
    } finally {
      setCfgLoading(false);
    }
  }, [applyDraftStrategyFromJson, liveApiBase, liveVariant, reportWorkerStrategyVariant]);

  const refreshStatus = useCallback(async (): Promise<ServicesStatus | null> => {
    if (statusInFlightRef.current) return null;
    statusInFlightRef.current = true;
    setSvcLoading(true);
    setSvcErr("");
    try {
      const moduleStatus = await apiGet<WorkerModuleStatus>(workerModuleApiBase + "/status", {
          // Worker state must not be served from the generic GET cache while
          // a start/stop confirmation poll is in progress.
          cacheTtlMs: 0,
          timeoutMs: 10000,
          retries: 1,
        });
      const module = moduleStatus?.module || {};
      const r: ServicesStatus = liveVariant === "1dte"
        ? {
            qqq_1dte_live_running: Boolean(module.running),
            qqq_1dte_live_pid: module.pid ?? null,
            qqq_1dte_live_runtime: module.runtime,
          }
        : {
            qqq_0dte_live_running: Boolean(module.running),
            qqq_0dte_live_pid: module.pid ?? null,
            qqq_0dte_live_runtime: module.runtime,
          };
      servicesStatusCache[liveVariant] = r;
      setSvc(r);
      setSvcErr("");
      return r;
    } catch (e: unknown) {
      // 保留最近一次成功状态，避免单次请求失败造成“运行中/已停止”闪烁。
      setSvcErr(e instanceof Error ? e.message : String(e));
      return null;
    } finally {
      setSvcLoading(false);
      statusInFlightRef.current = false;
    }
  }, [liveVariant, workerModuleApiBase]);

  const refreshCollectorProcess = useCallback(async () => {
    if (collectorProcessInFlightRef.current) return;
    collectorProcessInFlightRef.current = true;
    setOptionFlowProcessState((previous) => previous === "ready" ? previous : "loading");
    try {
      const response = await apiGet<OptionFlowProcessStatus>(
        "/strategy/qqq-0dte/quote-collector/process-status",
        { cacheTtlMs: 0, timeoutMs: 5000, retries: 0 },
      );
      setOptionFlowProcess(response);
      setOptionFlowProcessState("ready");
    } catch (error: unknown) {
      setOptionFlowProcess(null);
      setOptionFlowProcessState(collectorRequestTimedOut(error) ? "timeout" : "error");
    } finally {
      collectorProcessInFlightRef.current = false;
    }
  }, []);

  const refreshCollectorMetrics = useCallback(async () => {
    const requestedVariant = liveVariant;
    if (collectorMetricsInFlightRef.current.has(requestedVariant)) return;
    collectorMetricsInFlightRef.current.add(requestedVariant);
    setOptionFlowMetricsState((previous) => previous === "ready" ? previous : "loading");
    try {
      const response = await apiGet<OptionFlowCollectorStatus>(
        `/strategy/qqq-0dte/quote-collector/flow-metrics?instance=${requestedVariant}`,
        { cacheTtlMs: 0, timeoutMs: 120000, retries: 0 },
      );
      if (activeFlowVariantRef.current === requestedVariant) {
        setOptionFlowCollector(response);
        setOptionFlowMetricsState("ready");
      }
    } catch (error: unknown) {
      if (activeFlowVariantRef.current === requestedVariant) {
        setOptionFlowCollector(null);
        setOptionFlowMetricsState(collectorRequestTimedOut(error) ? "timeout" : "error");
      }
    } finally {
      collectorMetricsInFlightRef.current.delete(requestedVariant);
    }
  }, [liveVariant]);

  const fetchFastQuote = useCallback(async () => {
    const symbol = String(draft.symbol || pageSymbol || "QQQ.US").trim().toUpperCase();
    if (!symbol) return;
    if (quoteInFlightRef.current) return;
    quoteInFlightRef.current = true;
    try {
      const r = await apiGet<FastQuoteResponse>(`/internal/longport/quote?symbol=${encodeURIComponent(symbol)}`, {
        cacheTtlMs: 1500,
        timeoutMs: 5000,
        retries: 0,
      });
      setFastQuote(r && typeof r === "object" ? r : null);
    } catch {
      setFastQuote((prev) => (prev?.available ? prev : null));
    } finally {
      quoteInFlightRef.current = false;
    }
  }, [draft.symbol, pageSymbol]);

  useEffect(() => {
    void loadConfig();
  }, [loadConfig]);

  useEffect(() => {
    try {
      const stored = localStorage.getItem(`qqq_live_density_${liveVariant}`);
      if (stored === "compact" || stored === "cautious" || stored === "standard") setDensity(stored);
    } catch {
      /* ignore unavailable storage */
    }
  }, [liveVariant]);

  useEffect(() => {
    try {
      localStorage.setItem(`qqq_live_density_${liveVariant}`, density);
    } catch {
      /* ignore unavailable storage */
    }
  }, [density, liveVariant]);

  useEffect(() => {
    void refreshStatus();
    void refreshCollectorProcess();
    const t = window.setInterval(() => {
      if (!document.hidden) {
        void refreshStatus();
        void refreshCollectorProcess();
      }
    }, 15_000);
    const onVisibilityChange = () => {
      if (!document.hidden) {
        void refreshStatus();
        void refreshCollectorProcess();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      window.clearInterval(t);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [refreshStatus, refreshCollectorProcess]);

  useEffect(() => {
    setOptionFlowCollector(null);
    setOptionFlowMetricsState("loading");
    void refreshCollectorMetrics();
    const timer = window.setInterval(() => {
      if (!document.hidden) void refreshCollectorMetrics();
    }, 60_000);
    return () => window.clearInterval(timer);
  }, [refreshCollectorMetrics]);

  useEffect(() => {
    void fetchFastQuote();
    const t = window.setInterval(() => {
      if (!document.hidden) void fetchFastQuote();
    }, 2000);
    return () => window.clearInterval(t);
  }, [fetchFastQuote]);

  const fetchTopSnapshots = useCallback(async () => {
    setSnapshotsErr("");
    setSnapshotsLoading(true);
    try {
      const r = await apiGet<TopSnapshotsResponse>(
        `${strategyApiBase}/snapshots/top?top=5&sort=${encodeURIComponent(snapshotSort)}`,
        { cacheTtlMs: 0, timeoutMs: 30000, retries: 1 }
      );
      setTopSnapshots(r);
      const maxIdx = Math.max(0, (r?.runs?.length || 1) - 1);
      setSnapshotPickIndex((prev) => Math.max(0, Math.min(prev, maxIdx)));
    } catch (e: unknown) {
      setSnapshotsErr(e instanceof Error ? e.message : String(e));
      setTopSnapshots(null);
    } finally {
      setSnapshotsLoading(false);
    }
  }, [snapshotSort]);

  useEffect(() => {
    if (legacySnapshotOpen) void fetchTopSnapshots();
  }, [fetchTopSnapshots, legacySnapshotOpen]);

  const fetchPublishedStrategy = useCallback(async () => {
    setPublishedStrategyLoading(true);
    try {
      const status = await apiGet<AgentStrategyLabStatus>(`/agent-strategy-lab/status?instance=${encodeURIComponent(liveVariant)}`, {
        cacheTtlMs: 0,
        timeoutMs: 12000,
        retries: 0,
      });
      setPublishedStrategy(status && typeof status === "object" ? status : null);
    } catch {
      setPublishedStrategy(null);
    } finally {
      setPublishedStrategyLoading(false);
    }
  }, [liveVariant]);

  useEffect(() => {
    void fetchPublishedStrategy();
    const timer = window.setInterval(() => {
      if (!document.hidden) void fetchPublishedStrategy();
    }, 60_000);
    return () => window.clearInterval(timer);
  }, [fetchPublishedStrategy]);

  const applySelectedTopSnapshot = () => {
    const runs = topSnapshots?.runs || [];
    const run = runs[snapshotPickIndex];
    if (!run) {
      setCfgErr("没有可选快照，请先跑回测并保存快照，或点击刷新。");
      return;
    }
    const sc = run.strategy_config;
    if (!sc || typeof sc !== "object" || Array.isArray(sc)) {
      setCfgErr("该条快照缺少 strategy_config，无法同步。");
      return;
    }
    const nextSc = pruneLiveWorkerStrategyConfig({ ...sc });
    setStrategyJson(stringifyStrategyConfigWithHints(nextSc));
    setDraft((d) => {
      let next: LiveWorkerConfig = { ...d, strategy_config: nextSc };
      if (syncSnapshotRequestFields && run.request && typeof run.request === "object" && !Array.isArray(run.request)) {
        const req = run.request;
        if (typeof req.symbol === "string" && req.symbol.trim()) {
          next = { ...next, symbol: req.symbol.trim().toUpperCase() };
        }
        if (typeof req.kline === "string" && req.kline.trim()) {
          next = { ...next, kline: req.kline.trim() };
        }
        if (Number.isFinite(Number(req.days))) {
          next = { ...next, history_days: Math.max(1, Math.min(60, Math.floor(Number(req.days)))) };
        }
      }
      return next;
    });
    setCfgErr("");
    setCfgMsg(
      `已载入 TOP5 第 ${snapshotPickIndex + 1} 条快照的 strategy_config${syncSnapshotRequestFields ? "，并已按快照 request 更新标的/K 线/历史天数（若存在）" : ""}。请点「保存配置」写入 live_worker_config.json。`
    );
    window.setTimeout(() => setCfgMsg(""), 8000);
  };

  const buildBodyForApi = useCallback((strategyJsonOverride?: string): LiveWorkerConfig | null => {
    try {
      const cleaned = stripStrategyConfigHashComments(strategyJsonOverride ?? strategyJson ?? "");
      const parsed = JSON.parse(cleaned || "{}") as unknown;
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        setCfgErr("策略 JSON 必须是对象");
        setJsonInlineErr("JSON 必须是对象（最外层请用 { ... }）");
        return null;
      }
      setCfgErr("");
      setJsonInlineErr("");
      const v = coerceStrategyVariant((parsed as Record<string, unknown>).strategy_variant);
      const filtered = syncStrategyTimezone(
        completeStrategyConfigByVariant(v, { ...(parsed as Record<string, unknown>), strategy_variant: v }),
        draft.kline_wall_clock_timezone
      );
      const stockPool = liveVariant === "1dte" ? parseStockPoolInput(normalizeStockPoolText(draft.stock_pool, draft.symbol), draft.symbol) : draft.stock_pool;
      return { ...draft, stock_pool: stockPool, symbol: stockPool?.[0] || draft.symbol, strategy_config: filtered };
    } catch {
      setCfgErr("策略 JSON 解析失败");
      setJsonInlineErr("JSON 解析失败，请检查逗号、引号与括号是否匹配。");
      return null;
    }
  }, [draft, liveVariant, strategyJson]);

  const saveConfig = async (strategyJsonOverride?: string, successMessage = "") => {
    setCfgMsg("");
    setCfgErr("");
    const body = buildBodyForApi(strategyJsonOverride);
    if (!body) return;
    setOpLoading(true);
    setPinSaving(true);
    try {
      await apiPut(`${liveApiBase}/live-worker-config`, body, { timeoutMs: 15000, retries: 0 });
      // 写后回读校验，避免“点了但未落盘”的错觉
      const verify = await apiGet<{ config?: LiveWorkerConfig }>(`${liveApiBase}/live-worker-config`, {
        cacheTtlMs: 0,
        timeoutMs: 15000,
        retries: 0,
      });
      const saved = mergeConfig(verify?.config, liveVariant);
      setDraft(saved);
      applyDraftStrategyFromJson(saved);
      reportWorkerStrategyVariant(saved);
      const wanted = JSON.stringify(body.strategy_config ?? {});
      const got = JSON.stringify(saved.strategy_config ?? {});
      if (wanted !== got) {
        setCfgErr("保存后校验失败：配置文件中的 strategy_config 与当前编辑内容不一致（可能被其它操作覆盖）。");
        return;
      }
      setCfgMsg(successMessage || `已固定并写入 ${dataDirLabel}/live_worker_config.json`);
      setTimeout(() => setCfgMsg(""), 4000);
    } catch (e: unknown) {
      setCfgErr(e instanceof Error ? e.message : String(e));
    } finally {
      setOpLoading(false);
      setPinSaving(false);
    }
  };

  const restorePublishedConfig = async () => {
    if (!publishedStrategyConfig || !Object.keys(publishedStrategyConfig).length) {
      setCfgErr("当前没有可恢复的发布版本策略参数。");
      return;
    }
    const restoredConfig = pruneLiveWorkerStrategyConfig({ ...publishedStrategyConfig });
    const restoredJson = stringifyStrategyConfigWithHints(restoredConfig);
    if (publishedConfigMatches) {
      setCfgMsg("当前配置已经与发布版本一致，无需恢复。");
      window.setTimeout(() => setCfgMsg(""), 4000);
      return;
    }
    if (!confirm("确认恢复当前发布版本的策略参数？当前未发布的策略参数修改将被覆盖，但不会启动 Worker 或提交订单。")) {
      return;
    }
    await saveConfig(restoredJson, "已恢复并保存当前发布版本，当前配置与发布版本一致。");
  };

  const syncFromPage = () => {
    setCfgErr("");
    if (strategyConfig === null) {
      setCfgErr("当前页「高级策略 JSON」无效，无法同步；请先修正 JSON。");
      return;
    }
    const pruned = syncStrategyTimezone(pruneLiveWorkerStrategyConfig({ ...strategyConfig }), draft.kline_wall_clock_timezone);
    setDraft((d) => ({
      ...d,
      symbol: pageSymbol.trim() || d.symbol,
      kline: pageKline || d.kline,
      strategy_config: pruned,
    }));
    try {
      setStrategyJson(stringifyStrategyConfigWithHints(pruned));
    } catch {
      setStrategyJson("{}");
    }
    setCfgMsg("已从本页表单同步标的、K 线与策略参数（尚未写入服务器文件，请点「保存配置」）");
    setTimeout(() => setCfgMsg(""), 5000);
  };

  useEffect(() => {
    try {
      const cleaned = stripStrategyConfigHashComments(strategyJson || "");
      const parsed = JSON.parse(cleaned || "{}") as unknown;
      if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
        setJsonInlineErr("JSON 必须是对象（最外层请用 { ... }）");
        return;
      }
      setJsonInlineErr("");
    } catch {
      setJsonInlineErr("JSON 解析失败，请检查逗号、引号与括号是否匹配。");
    }
  }, [strategyJson]);

  const startWorker = async () => {
    setCfgErr("");
    if (!localIronSimulationStrategy && !draft.dry_run && !String(draft.confirmation_token || "").trim()) {
      setCfgErr("非模拟模式需要提供 L3 confirmation_token（与 Setup 中 OPENCLAW_MCP_L3_CONFIRMATION_TOKEN 一致）。");
      return;
    }
    if (
      !localIronSimulationStrategy &&
      !draft.dry_run &&
      !confirm(
        "当前为实盘模式（dry_run 已关闭），Worker 可能在信号触发时真实下单。已确认保存最新配置并理解风险？"
      )
    ) {
      return;
    }
    const who = liveVariant === "1dte" ? "股票期权" : "QQQ 0DTE";
    if (!confirm(localIronSimulationStrategy ? `将仅启动 ${who} 四腿本地模拟 Worker，不会向券商提交四腿订单。继续？` : `将仅启动 ${who} 实盘 Worker，不会启动飞书或股票 Auto Trader。继续？`)) return;
    setWorkerAction("starting");
    setOpLoading(true);
    setCfgMsg("启动中：正在保存配置并等待 Worker 进程上线…");
    try {
      const body = buildBodyForApi();
      if (!body) {
        setOpLoading(false);
        return;
      }
      await apiPut(`${liveApiBase}/live-worker-config`, body, {
        timeoutMs: 15000,
        retries: 0,
      });
      setDraft(body);
      reportWorkerStrategyVariant(body);
      await apiPost(workerModuleApiBase + "/start", { start_feishu_bot: false }, { timeoutMs: 15000, retries: 0 });
      setCfgMsg("启动中：已发送启动命令，正在等待 Worker 进入运行中…");
      void refreshStatus();
    } catch (e: unknown) {
      setCfgErr(e instanceof Error ? e.message : String(e));
      setWorkerAction("idle");
    } finally {
      setOpLoading(false);
    }
  };

  const stopWorker = async () => {
    const who = liveVariant === "1dte" ? "股票期权" : "QQQ 0DTE";
    if (!confirm(`停止 ${who} 实盘 Worker？`)) return;
    setWorkerAction("stopping");
    setOpLoading(true);
    setCfgMsg("停止中：正在等待 Worker 退出…");
    try {
      await apiPost(workerModuleApiBase + "/stop", {}, { timeoutMs: 15000, retries: 0 });
      setCfgMsg("停止中：已发送停止命令，正在确认 Worker 已退出…");
      void refreshStatus();
    } catch (e: unknown) {
      setCfgErr(e instanceof Error ? e.message : String(e));
      setWorkerAction("idle");
    } finally {
      setOpLoading(false);
    }
  };

  const restartWorker = async () => {
    if (!qRunning) {
      await startWorker();
      return;
    }
    if (!confirm(`重启 ${liveVariant === "1dte" ? "1DTE 股票期权" : "QQQ 0DTE"} Worker？当前运行进程会先停止，再按已保存配置重新启动。`)) return;
    setWorkerAction("stopping");
    setOpLoading(true);
    setCfgMsg("重启中：正在停止旧 Worker…");
    try {
      await apiPost(workerModuleApiBase + "/stop", {}, { timeoutMs: 15000, retries: 0 });
      const startedAt = Date.now();
      let stopped = false;
      while (Date.now() - startedAt < 15_000) {
        const status = await refreshStatus();
        const running = liveVariant === "1dte" ? Boolean(status?.qqq_1dte_live_running) : Boolean(status?.qqq_0dte_live_running);
        if (!running) { stopped = true; break; }
        await new Promise((resolve) => window.setTimeout(resolve, 500));
      }
      if (!stopped) throw new Error("旧 Worker 未能在 15 秒内停止");
      setWorkerAction("starting");
      setCfgMsg("重启中：正在按当前保存配置启动 Worker…");
      await apiPost(workerModuleApiBase + "/start", { start_feishu_bot: false }, { timeoutMs: 15000, retries: 0 });
      void refreshStatus();
    } catch (e: unknown) {
      setCfgErr(e instanceof Error ? e.message : String(e));
      setWorkerAction("idle");
    } finally {
      setOpLoading(false);
    }
  };

  const clearManualReviewLock = async () => {
    if (
      !confirm(
        "确认开始安全解锁核验？系统将读取券商订单和持仓；只有相关订单已进入终态且相关合约没有持仓时才会解除锁定。"
      )
    ) {
      return;
    }
    setOpLoading(true);
    setCfgErr("");
    try {
      const result = await apiPost<{
        ok?: boolean;
        cleared?: boolean;
        error?: string;
        message?: string;
      }>(
        `${liveApiBase}/live-worker-manual-review/clear`,
        { confirmed: true, note: "cleared_from_live_panel" },
        { timeoutMs: 15000, retries: 0 }
      );
      if (result?.ok !== true) {
        throw new Error(result?.message || `安全核验未通过：${result?.error || "unknown"}`);
      }
      setCfgMsg(
        result.cleared
          ? "券商订单与持仓核验通过，已解除人工复核锁定；worker 下一轮状态刷新后生效。"
          : result.message || "当前没有需要解除的人工复核锁定。"
      );
      setTimeout(() => setCfgMsg(""), 5000);
      void refreshStatus();
    } catch (e: unknown) {
      setCfgErr(e instanceof Error ? e.message : String(e));
    } finally {
      setOpLoading(false);
    }
  };

  const qRunning = liveVariant === "1dte" ? Boolean(svc?.qqq_1dte_live_running) : Boolean(svc?.qqq_0dte_live_running);
  const qPid = liveVariant === "1dte" ? svc?.qqq_1dte_live_pid : svc?.qqq_0dte_live_pid;
  const qTracking = liveVariant === "1dte" ? svc?.qqq_1dte_live_tracking : svc?.qqq_0dte_live_tracking;
  const qRuntime = liveVariant === "1dte" ? svc?.qqq_1dte_live_runtime : svc?.qqq_0dte_live_runtime;
  const qStatusKnown = svc !== null;
  const workerActionBusy = workerAction !== "idle";
  useEffect(() => {
    if (workerAction === "starting" && qRunning) {
      setWorkerAction("idle");
      setCfgMsg("Worker 已进入运行中。");
    }
    if (workerAction === "stopping" && !qRunning && qStatusKnown) {
      setWorkerAction("idle");
      setCfgMsg("Worker 已停止。");
    }
  }, [qRunning, qStatusKnown, workerAction]);
  useEffect(() => {
    if (workerAction === "idle") return;
    const startedAt = Date.now();
    const timer = window.setInterval(() => {
      if (document.hidden) return;
      void refreshStatus();
      if (Date.now() - startedAt > 30_000) setWorkerAction("idle");
    }, 1_000);
    return () => window.clearInterval(timer);
  }, [refreshStatus, workerAction]);
  const qRuntimeLabel = liveVariant === "1dte" ? "qqq_1dte_live_runtime" : "qqq_0dte_live_runtime";
  const panelTitle = liveVariant === "1dte" ? "实盘自动交易（股票期权）" : "实盘自动交易（QQQ 0DTE）";
  const qRuntimeInner = asRecord(qRuntime?.runtime);
  const qRuntimeRunning = qRuntime?.worker_running === true || qRunning;
  const qRuntimeStateLabel = asString(qRuntime?.state_label) || (qRuntimeRunning ? "进程存活" : "已停止");
  const qRuntimeStatus = asString(qRuntime?.runtime_status) || "—";
  const qRuntimeError = asString(qRuntimeInner?.error);
  const qRuntimeSeverity = asString(qRuntime?.state_severity);
  const qStatusText = workerAction === "starting" ? "启动中" : workerAction === "stopping" ? "停止中" : svcLoading ? "刷新…" : svc ? qRuntimeStateLabel : "状态未知";
  const qStatusClass =
    !svc
      ? "text-amber-300"
      : qRuntimeSeverity === "good"
        ? "font-medium text-emerald-400"
        : qRuntimeSeverity === "bad"
          ? "font-medium text-rose-300"
          : qRuntimeSeverity === "warn"
            ? "font-medium text-amber-300"
            : "text-slate-500";
  const qProcessText = qRuntimeRunning ? "存活" : "已停止";
  const qProcessClass = qRuntimeRunning ? "text-emerald-400" : "text-slate-500";
  const qOwnerId = asString(qRuntimeInner?.owner_id) || "—";
  const qAccountId = asString(qRuntimeInner?.account_id) || "—";
  const qBrokerProvider = asString(qRuntimeInner?.broker_provider) || "—";
  const qBarsSource = asString(qRuntimeInner?.bars_source) || "—";
  const qKlineTimeBasis = asRecord(qRuntimeInner?.kline_time_basis);
  const qKlineEffectiveTimezone = asString(qKlineTimeBasis?.effective_timezone) || "—";
  const qKlineTimeDetection = asString(qKlineTimeBasis?.detection);
  const qKlineTimeBasisText =
    qKlineTimeDetection === "declared_metadata"
      ? "接口时间语义"
      : qKlineTimeDetection === "source_normalized_utc"
        ? "本地规范化来源"
        : qKlineTimeDetection === "freshness_probe"
          ? "最新 K 线校验"
          : qKlineTimeDetection === "manual_fallback"
            ? "手动回退"
            : qKlineTimeDetection === "unknown_fallback"
              ? "来源未确认"
              : "—";
  const qKlineEntrySafe = qKlineTimeBasis?.entry_safe === true;
  const qBarsDiagnostics = asRecord(qRuntimeInner?.bars_diagnostics);
  const qFosunBarsDiag = asRecord(qBarsDiagnostics?.fosun_push_minute_cache);
  const qFosunBarsDeniedCodes = Array.isArray(qFosunBarsDiag?.subscription_denied_codes)
    ? qFosunBarsDiag.subscription_denied_codes.map(String).filter(Boolean)
    : [];
  const qFosunBarsText = qFosunBarsDiag
    ? qFosunBarsDiag.subscription_denied === true
      ? `复兴K线订阅被拒：${qFosunBarsDeniedCodes.join(", ") || asString(qFosunBarsDiag.code) || "未知代码"}`
      : qFosunBarsDiag.subscribed === true
        ? `复兴K线订阅成功 · bars ${asNumber(qFosunBarsDiag.today_bar_count) ?? 0}`
        : `复兴K线订阅中 · ${asString(qFosunBarsDiag.reason || qFosunBarsDiag.last_error) || "等待数据"}`
    : "";
  const qFosunBarsClass = qFosunBarsDiag?.subscription_denied === true ? "text-rose-300" : "text-slate-500";
  const qQuoteSource = asString(qRuntimeInner?.realtime_quote_source) || "—";
  const qBarsToday = asNumber(qRuntimeInner?.bars_today);
  const qLastBarTimes = formatLastBarTimes(qRuntimeInner?.last_bar);
  const qLastBar = asString(qRuntimeInner?.last_bar_naive_wall) || asString(qRuntimeInner?.last_bar) || "—";
  const qLastLoopAt = asString(qRuntimeInner?.last_loop_at) || "—";
  const qLastLoopAgeSeconds = (() => {
    if (qLastLoopAt === "—") return null;
    const ts = Date.parse(qLastLoopAt);
    return Number.isFinite(ts) ? Math.max(0, Math.round((Date.now() - ts) / 1000)) : null;
  })();
  const qRuntimeQuote = asRecord(qRuntimeInner?.realtime_quote);
  const fastQuoteRecord =
    fastQuote?.available === true && (asNumber(fastQuote.last) != null || asNumber(fastQuote.last_done) != null)
      ? compactRecord(asRecord(fastQuote))
      : null;
  const qQuote = fastQuoteRecord ? { ...compactRecord(qRuntimeQuote), ...fastQuoteRecord, realtime_display_source: "fast_quote_poll" } : qRuntimeQuote;
  const qQuoteAvailable = qQuote?.available === true;
  const qQuoteLast = asNumber(qQuote?.last);
  const qQuoteChangePct = formatPct(qQuote?.change_pct);
  const qQuoteBasis = asNumber(qQuote?.change_basis_price ?? qQuote?.prev_close);
  const qQuoteBasisSource = asString(qQuote?.change_basis_source ?? qQuote?.prev_close_source);
  const qQuoteDisplaySource = fastQuoteRecord ? asString(fastQuoteRecord.source) || "internal_longport_fast_quote" : qQuoteSource;
  const qQuoteKlineOverlay = qQuote?.quote_kline_overlay === true;
  const qQuoteKlineOverlaySource = asString(qQuote?.quote_kline_overlay_source);
  const qQuoteBeforeKlineOverlay = asNumber(qQuote?.quote_last_before_kline_overlay);
  const qQuoteBasisSourceText =
    qQuoteBasisSource === "official_prev_close"
      ? "官方昨收"
      : qQuoteBasisSource === "current_rth_session_close"
        ? "当日RTH收盘"
      : qQuoteBasisSource === "rth_prev_session_close"
        ? "上一交易日RTH收盘"
        : qQuoteBasisSource === "kline_prev_session_close"
          ? "K线昨收"
          : qQuoteBasisSource || "—";
  const qQuoteAvailText = qQuoteAvailable ? "可用" : "不可用";
  const qQuoteAvailClass = qQuoteAvailable ? "text-emerald-300" : "text-amber-300";
  const qLastAction = asRecord(qRuntimeInner?.last_action);
  const qDecisionReason =
    asString(qLastAction?.reason) ||
    asString(qLastAction?.decision_reason) ||
    asString(qLastAction?.message) ||
    asString(qLastAction?.status_message) ||
    "暂无结构化原因";
  const qMultiScoreRows = Array.isArray(qLastAction?.multi_strategy_score_shadow)
    ? qLastAction.multi_strategy_score_shadow.map(asRecord).filter((x): x is Record<string, unknown> => Boolean(x))
    : [];
  const qMultiScoreSelected = asString(qLastAction?.multi_strategy_score_selected_variant) || "—";
  const qMultiScoreUpdatedAt = asString(qLastAction?.multi_strategy_score_updated_at) || "—";
  const optionFlowShadowEnabled = boolFromSc(strategyConfigParsed, "option_flow_shadow_enabled", true);
  const optionFlowPriorityEnabled = boolFromSc(strategyConfigParsed, "option_flow_priority_enabled", false);
  const optionFlowSignalFilterShadowEnabled = boolFromSc(
    strategyConfigParsed,
    "option_flow_signal_filter_shadow_enabled",
    true,
  );
  const optionFlowSignalFilterEnabled = boolFromSc(
    strategyConfigParsed,
    "option_flow_signal_filter_enabled",
    false,
  );
  const optionFlowSignalFilterLast = asRecord(qLastAction?.option_flow_signal_filter_shadow);
  const optionFlowSignalFilterVerdict = asString(optionFlowSignalFilterLast?.verdict);
  const optionFlowSignalFilterVerdictLabel =
    optionFlowSignalFilterVerdict === "support"
      ? "最近：支持"
      : optionFlowSignalFilterVerdict === "conflict"
        ? "最近：冲突"
        : optionFlowSignalFilterVerdict === "neutral"
          ? "最近：中性"
          : optionFlowSignalFilterVerdict === "unavailable"
            ? "最近：无数据"
            : "";
  const optionFlowSignalFilterVerdictClass =
    optionFlowSignalFilterVerdict === "support"
      ? "border-emerald-500/35 text-emerald-200"
      : optionFlowSignalFilterVerdict === "conflict"
        ? "border-rose-500/35 text-rose-200"
        : "border-slate-600 text-slate-300";
  const optionFlowCollectorRunning = optionFlowProcessState === "ready" && optionFlowProcess?.runtime?.worker_running === true;
  const optionFlowCollectorStopped = optionFlowProcessState === "ready" && optionFlowProcess?.runtime?.worker_running === false;
  const optionFlowMetrics = optionFlowCollector?.flow;
  const optionFlowSymbol = String(draft.symbol || pageSymbol || "QQQ.US").toUpperCase();
  const optionFlowExpiry = asString(optionFlowMetrics?.expiry);
  const optionFlowQuality =
    (optionFlowExpiry ? optionFlowCollector?.quality_by_expiry?.[`${optionFlowSymbol}:${optionFlowExpiry}`] : undefined) ||
    optionFlowCollector?.quality_by_underlying?.[optionFlowSymbol];
  const optionFlowUsage = optionFlowCollector?.request_usage;
  const optionFlowSupported = liveVariant === "0dte" || liveVariant === "1dte";
  const optionFlowReady = optionFlowSupported && optionFlowShadowEnabled && optionFlowMetricsState === "ready" && optionFlowMetrics?.available === true;
  const optionFlowStateLabel = !optionFlowShadowEnabled
    ? "已关闭"
    : optionFlowProcessState === "timeout"
      ? "状态查询超时"
      : optionFlowProcessState === "error"
        ? "状态查询失败"
        : optionFlowCollectorStopped
          ? "采集器未启动"
          : optionFlowProcessState === "loading"
            ? "状态查询中"
    : optionFlowReady
      ? "数据就绪"
      : optionFlowMetricsState === "loading" || optionFlowMetricsState === "timeout"
        ? "数据计算中"
      : optionFlowMetricsState === "error"
        ? "数据查询失败"
      : optionFlowCollectorRunning
        ? "预热中"
        : "状态查询中";
  const optionFlowStateClass = !optionFlowSupported
    ? "border-slate-600 bg-slate-900 text-slate-400"
    : !optionFlowShadowEnabled
    ? "border-slate-600 bg-slate-900 text-slate-400"
    : optionFlowCollectorStopped || optionFlowProcessState === "error"
      ? "border-rose-400/35 bg-rose-400/10 text-rose-100"
    : optionFlowProcessState === "timeout" || optionFlowProcessState === "loading"
      ? "border-amber-400/40 bg-amber-400/10 text-amber-100"
    : optionFlowReady
      ? "border-emerald-400/40 bg-emerald-400/10 text-emerald-100"
    : optionFlowMetricsState === "error"
      ? "border-rose-400/35 bg-rose-400/10 text-rose-100"
    : optionFlowCollectorRunning
      ? "border-amber-400/40 bg-amber-400/10 text-amber-100"
      : "border-slate-600 bg-slate-900 text-slate-400";
  const optionFlowStatusDetail = !optionFlowSupported
    ? "当前策略不支持期权流过滤"
    : !optionFlowShadowEnabled
      ? "不计算期权流影子分"
    : optionFlowProcessState === "timeout"
      ? "进程状态请求超时，无法确认采集器是否运行"
    : optionFlowProcessState === "error"
      ? "进程状态暂时无法读取"
    : optionFlowCollectorStopped
      ? "真实报价采集器当前未运行"
    : optionFlowMetricsState === "timeout"
      ? "期权流指标计算超时，稍后自动重试"
    : optionFlowMetricsState === "error"
      ? "期权流指标暂时无法读取，稍后自动重试"
    : optionFlowMetricsState === "loading"
      ? "正在计算期权流与数据质量指标"
    : optionFlowReady
    ? `${liveVariant.toUpperCase()} · 到期 ${optionFlowExpiry || "—"} · 有效合约 ${optionFlowMetrics?.contracts_used ?? 0} · 最近分钟 ${compactEtMinute(optionFlowMetrics?.latest_minute_et)}`
    : optionFlowCollectorRunning
      ? `${liveVariant.toUpperCase()} · 到期 ${optionFlowExpiry || "—"} · ${optionFlowReasonLabel(optionFlowMetrics?.reason)} · ${Math.max(2, Number(optionFlowMetrics?.lookback_minutes) || 5) * 2} 分钟窗口`
      : "正在确认采集器状态";
  const qDataHealth = !qQuoteAvailable
    ? { label: "行情不可用", detail: "无法确认最新标的价格", className: "text-rose-200" }
    : qLastLoopAgeSeconds != null && qLastLoopAgeSeconds > 180
      ? { label: "循环延迟", detail: `最近循环 ${qLastLoopAgeSeconds}s 前`, className: "text-amber-200" }
      : optionFlowSupported && optionFlowShadowEnabled && !optionFlowReady
        ? { label: optionFlowStateLabel, detail: optionFlowStatusDetail, className: "text-amber-200" }
        : { label: "数据正常", detail: `行情可用 · 最近循环 ${qLastLoopAgeSeconds ?? "—"}s`, className: "text-emerald-200" };
  const qIntradaySafety = asRecord(qRuntimeInner?.intraday_safety);
  const qIntradaySummary = asRecord(qRuntimeInner?.intraday_safety_summary);
  const qIntradaySafetyEnabled = qIntradaySummary?.enabled === true || qIntradaySafety?.enabled === true;
  const qIntradaySafetyText = qIntradaySafetyEnabled ? "已开启" : qIntradaySafety || qIntradaySummary ? "已关闭" : "未上报";
  const qIntradaySafetyClass = qIntradaySafetyEnabled ? "text-emerald-300" : "text-amber-300";
  const qIntradaySpreadPct = asNumber(qIntradaySummary?.max_bid_ask_spread_pct ?? qIntradaySafety?.max_bid_ask_spread_pct);
  const qIntradayLatestEntry = asString(qIntradaySummary?.latest_entry_hhmm_et ?? qIntradaySafety?.latest_entry_hhmm_et) || "—";
  const qIntradayLastReason = asString(qIntradaySummary?.last_reason) || "—";
  const qIntradayLastBlocked = qIntradaySummary?.last_blocked === true;
  const qIntradayUnmanagedCount = asNumber(qIntradaySummary?.unmanaged_positions_count) ?? 0;
  const qIntradayPostEntryActive = asNumber(qIntradaySummary?.post_entry_active_orders) ?? 0;
  const qIntradayForceCloseActive = asNumber(qIntradaySummary?.force_close_active_orders) ?? 0;
  const qIntradayManualReview = qIntradaySummary?.post_entry_manual_review_required === true;
  const qIntradayQualityBlocks = Array.isArray(qIntradaySummary?.quality_blocks) ? qIntradaySummary.quality_blocks.map(String) : [];
  const qReconExpected = asNumber(qIntradaySummary?.reconciliation_expected_contracts) ?? 0;
  const qReconFilled = asNumber(qIntradaySummary?.reconciliation_filled_contracts) ?? 0;
  const qReconUncertain = qIntradaySummary?.reconciliation_uncertain === true;
  const qReconAllFilled = qIntradaySummary?.reconciliation_all_filled === true;
  const qLifecycle = asRecord(qIntradaySummary?.order_lifecycle);
  const qLifecycleLatest = asRecord(qLifecycle?.latest);
  const qLifecycleState = asString(qLifecycle?.latest_state) || asString(qLifecycleLatest?.state) || "—";
  const qLifecycleEvent = asString(qLifecycle?.latest_event) || asString(qLifecycleLatest?.event) || "—";
  const qLifecycleAt = asString(qLifecycle?.latest_at) || asString(qLifecycleLatest?.at) || "—";
  const qLifecycleNeedsAttention = qLifecycle?.needs_attention === true;
  const qLifecyclePendingOrders = Array.isArray(qLifecycle?.pending_order_ids)
    ? qLifecycle.pending_order_ids.map(String).filter(Boolean)
    : [];
  const qLifecycleRecent = Array.isArray(qLifecycle?.recent)
    ? qLifecycle.recent.map(asRecord).filter((x): x is Record<string, unknown> => Boolean(x)).slice(-3).reverse()
    : [];
  const qLifecycleOrders = Array.isArray(qLifecycleLatest?.order_ids)
    ? qLifecycleLatest.order_ids.map(String).filter(Boolean)
    : [];
  const qManualReviewLocked = qIntradaySummary?.manual_review_locked === true;
  const qManualReviewReason = asString(qIntradaySummary?.manual_review_reason) || "—";
  const qManualReviewCreatedAt = asString(qIntradaySummary?.manual_review_created_at) || "—";
  const qManualReviewOrderIds = Array.isArray(qIntradaySummary?.manual_review_order_ids)
    ? qIntradaySummary.manual_review_order_ids.map(String).filter(Boolean)
    : [];
  const qManualReviewSymbols = Array.isArray(qIntradaySummary?.manual_review_expected_symbols)
    ? qIntradaySummary.manual_review_expected_symbols.map(String).filter(Boolean)
    : [];
  const qLastActionText = asString(qLastAction?.action) || "—";
  const recCurrentVariant = asString(strategyRecommendationFeature(strategyRec, "current_strategy_variant"));
  const recMatchesCurrent = strategyRecommendationFeature(strategyRec, "recommended_matches_current_strategy") === true;
  const recSameTimeVol = asNumber(strategyRecommendationFeature(strategyRec, "same_time_volume_ratio_today_vs_recent_days"));
  const recWindowText = strategyRecommendationWindowText(strategyRec);
  const recWarnings = Array.isArray(strategyRec?.warnings) ? strategyRec.warnings : [];
  const recOptionQuality = asRecord(strategyRec?.option_quality);
  const recOptionQualityStatus = asString(recOptionQuality?.status) || "not_checked";
  const recOptionQualityNote = asString(recOptionQuality?.note);
  const recConfidenceLevel = asString(strategyRec?.confidence?.level) || "low";
  const recConfidenceLabel = asString(strategyRec?.confidence?.label) || (recConfidenceLevel === "high" ? "高" : recConfidenceLevel === "medium" ? "中" : "低");
  const qRestored = asRecord(qRuntimeInner?.restored_open_position);
  const qRestoreOn = qRestored?.restored === true;
  const qRestoreReason = asString(qRestored?.reason);
  const qRestoreAccountId = asString(qRestored?.account_id) || qAccountId;
  const qRestoreBrokerProvider = asString(qRestored?.broker_provider) || qBrokerProvider;
  const qRestoreMode = asString(qRestored?.mode) || "—";
  const qRestoreSource = asString(qRestored?.source) || "—";
  const qRestoreCall = asString(qRestored?.call_symbol);
  const qRestorePut = asString(qRestored?.put_symbol);
  const qRestoreSingle = asString(qRestored?.symbol);
  const qRestoreEntryTime = asString(qRestored?.entry_time) || "—";
  const qRestoreContracts = asNumber(qRestored?.contracts);
  const qSnapshotPath = asString(qRuntimeInner?.open_state_snapshot_path) || "—";
  const qSnapshotSavedAt = asString(qRuntimeInner?.open_state_snapshot_saved_at) || "—";
  const qRestoreSummary =
    qRestoreMode === "strangle"
      ? `${qRestoreCall || "—"} / ${qRestorePut || "—"}`
      : qRestoreSingle || "—";

  return (
    <div className={`panel space-y-4 border-emerald-500/25 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-emerald-950/20 ${density === "compact" ? "live-density-compact" : density === "cautious" ? "live-density-cautious" : ""}`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="section-title text-emerald-200/90">{panelTitle}</div>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-slate-400">
            后台进程轮询 K 线并调用 <span className="font-mono text-slate-300">resolve-contract</span> 与{" "}
            <span className="font-mono text-slate-300">POST /options/order</span>
            ；与 LongPort Launcher / Setup 共用启停。首次请复制{" "}
            <span className="font-mono text-cyan-300/90">live_worker_config.example.json</span> 为{" "}
            <span className="font-mono text-cyan-300/90">{dataDirLabel}/live_worker_config.json</span> 或直接在本页保存。
          </p>
        </div>
        <div className="flex flex-col items-end gap-1 text-xs">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-slate-500">进程</span>
            <StatusBadge tone={qProcessText === "存活" ? "success" : "neutral"}>{qProcessText}</StatusBadge>
            <span className="text-slate-600">|</span>
            <span className="text-slate-500">运行态</span>
            <StatusBadge tone={qRunning ? "success" : qRuntimeStatus === "config_error" ? "danger" : "warning"}>{qStatusText}</StatusBadge>
            {qPid != null ? (
              <span className="rounded border border-slate-600 bg-slate-950/60 px-2 py-0.5 font-mono text-slate-300">
                pid {qPid}
              </span>
            ) : null}
            {qTracking ? (
              <span className="text-slate-600" title="tracking">
                {qTracking}
              </span>
            ) : null}
            <label className="ml-1 inline-flex items-center gap-1.5 text-[10px] text-slate-500">
              密度
              <select className="rounded border border-slate-700 bg-slate-950/70 px-1.5 py-1 text-[10px] text-slate-300" value={density} onChange={(e) => setDensity(e.target.value as typeof density)}>
                <option value="standard">标准</option>
                <option value="compact">紧凑</option>
                <option value="cautious">审慎</option>
              </select>
            </label>
          </div>
          <button type="button" className="inline-flex items-center gap-1 text-cyan-400/90 underline-offset-2 hover:underline" onClick={() => { void refreshStatus(); void refreshCollectorProcess(); void refreshCollectorMetrics(); }}>
            <RefreshCw size={13} />
            刷新状态
          </button>
          {svcErr ? <span className="max-w-xs truncate text-[10px] text-amber-300/90">状态刷新失败，显示最近一次结果</span> : null}
        </div>
      </div>

      {cfgErr ? <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-sm text-rose-200">{cfgErr}</div> : null}
      {qRuntimeStatus === "config_error" && qRuntimeError ? (
        <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-sm text-rose-200">
          Worker 启动被配置校验拦截：{qRuntimeError}
        </div>
      ) : null}
      {cfgMsg ? <div className="rounded-lg border border-emerald-500/35 bg-emerald-950/25 px-3 py-2 text-sm text-emerald-100">{cfgMsg}</div> : null}
      {strategyConfigDirty && qRunning ? (
        <div className="rounded-lg border border-amber-500/40 bg-amber-950/25 px-3 py-2 text-sm text-amber-100">
          当前策略配置有未保存修改；Worker 仍按已加载版本运行。保存后请手动重启 Worker 才会生效。
        </div>
      ) : null}

      <div className="grid grid-cols-2 gap-2 md:grid-cols-3 xl:grid-cols-5">
        <div className="metric-card border-emerald-400/25">
          <div className="field-label">Worker</div>
          <div className={`mt-1 text-lg font-semibold ${qRunning ? "text-emerald-200" : "text-amber-200"}`}>{qStatusText}</div>
          <div className="mt-1 text-[11px] text-slate-500">{qPid != null ? `PID ${qPid}` : "未获取 PID"}</div>
        </div>
        <div className="metric-card border-cyan-400/25">
          <div className="field-label">标的行情</div>
          <div className={`mt-1 text-lg font-semibold ${qQuoteAvailable ? "text-cyan-200" : "text-amber-200"}`}>{qQuoteAvailable ? (qQuoteLast != null ? qQuoteLast.toFixed(2) : "可用") : "不可用"}</div>
          <div className="mt-1 truncate text-[11px] text-slate-500" title={qLastLoopAt}>最近循环 {qLastLoopAt}</div>
        </div>
        <div className="metric-card border-violet-400/25">
          <div className="field-label">期权流</div>
          <div className={`mt-1 text-lg font-semibold ${optionFlowReady ? "text-emerald-200" : "text-amber-200"}`}>{optionFlowStateLabel}</div>
          <div className="mt-1 truncate text-[11px] text-slate-500">{optionFlowStatusDetail}</div>
        </div>
        <div className="metric-card border-cyan-400/25">
          <div className="field-label">数据健康</div>
          <div className={`mt-1 text-lg font-semibold ${qDataHealth.className}`}>{qDataHealth.label}</div>
          <div className="mt-1 truncate text-[11px] text-slate-500">{qDataHealth.detail}</div>
        </div>
        <div className="metric-card border-amber-400/25">
          <div className="field-label">最近决策</div>
          <div className="mt-1 truncate text-lg font-semibold text-slate-100" title={qLastActionText}>{qLastActionText}</div>
          <div className="mt-1 text-[11px] text-slate-500">{qManualReviewLocked ? "人工复核锁定" : "正常监控"}</div>
        </div>
      </div>

      <div className="rounded-lg border border-slate-700/80 bg-slate-950/45 px-3 py-2">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
          <span className="font-semibold text-slate-200">最近决策依据</span>
          <span className="text-slate-400">{qDecisionReason}</span>
          {optionFlowSupported && optionFlowSignalFilterVerdictLabel ? (
            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${optionFlowSignalFilterVerdictClass}`}>{optionFlowSignalFilterVerdictLabel}</span>
          ) : null}
          {optionFlowSupported ? (
            <span className={`rounded border px-1.5 py-0.5 text-[10px] ${optionFlowSignalFilterEnabled ? "border-emerald-500/35 text-emerald-200" : "border-amber-500/35 text-amber-200"}`}>
              {optionFlowSignalFilterEnabled ? "期权流过滤已启用" : optionFlowSignalFilterShadowEnabled ? "期权流过滤观察模式" : "期权流过滤已关闭"}
            </span>
          ) : null}
        </div>
      </div>

      {optionFlowSupported && (optionFlowQuality || optionFlowUsage) ? (
        <div className="grid grid-cols-2 gap-2 rounded-lg border border-violet-500/25 bg-violet-950/10 p-3 text-xs md:grid-cols-4">
          <div><div className="text-slate-500">Greeks 覆盖率</div><div className="mt-1 font-mono text-violet-100">{optionFlowQuality?.greeks_coverage_pct == null ? "—" : `${Number(optionFlowQuality.greeks_coverage_pct).toFixed(1)}%`}</div></div>
          <div><div className="text-slate-500">买卖价覆盖率</div><div className="mt-1 font-mono text-slate-200">{optionFlowQuality?.bid_ask_coverage_pct == null ? "—" : `${Number(optionFlowQuality.bid_ask_coverage_pct).toFixed(1)}%`}</div></div>
          <div><div className="text-slate-500">有效合约</div><div className="mt-1 font-mono text-slate-200">{optionFlowQuality?.total_contracts ?? optionFlowMetrics?.contracts_used ?? "—"}</div></div>
          <div><div className="text-slate-500">API 用量</div><div className="mt-1 font-mono text-slate-200">{optionFlowUsage?.usage_pct == null ? "—" : `${Number(optionFlowUsage.usage_pct).toFixed(1)}%`}{optionFlowUsage?.estimated_cost == null ? "" : ` · $${Number(optionFlowUsage.estimated_cost).toFixed(2)}`}</div></div>
        </div>
      ) : null}

      <div className="strategy-action-bar sticky bottom-3 z-20 flex flex-wrap gap-2 rounded-lg border border-slate-700/80 bg-slate-950/90 p-2 shadow-xl backdrop-blur">
        <button type="button" className="btn-secondary inline-flex items-center gap-1.5" disabled={cfgLoading || opLoading} onClick={() => void loadConfig()}>
          <RefreshCw size={15} />
          重新加载配置
        </button>
        {strategyConfig !== null ? (
          <button type="button" className="btn-secondary inline-flex items-center gap-1.5" disabled={opLoading} onClick={() => syncFromPage()}>
            <Check size={15} />
            从本页表单同步策略
          </button>
        ) : null}
        <button type="button" className="btn-primary inline-flex items-center gap-1.5" disabled={opLoading} onClick={() => void saveConfig()}>
          <Save size={15} />
          保存配置
        </button>
        <button type="button" className="btn-primary inline-flex items-center gap-1.5 disabled:opacity-40" title={ironSimulationDisabled ? "请先启用四腿本地模拟" : localIronSimulationStrategy ? "四腿仅写入本地模拟账本，不向券商提交订单" : undefined} disabled={opLoading || workerActionBusy || qRunning || ironSimulationDisabled || (svcLoading && !qStatusKnown)} onClick={() => void startWorker()}>
          <Play size={15} />
          {ironSimulationDisabled ? "本地模拟已关闭" : localIronSimulationStrategy ? "启动四腿本地模拟" : workerAction === "starting" ? "启动中…" : !qStatusKnown ? "读取状态…" : qRunning ? "运行中" : "启动 Worker"}
        </button>
        <button type="button" className="btn-secondary inline-flex items-center gap-1.5 border-cyan-400/35 text-cyan-100" title={ironSimulationDisabled ? "请先启用四腿本地模拟" : localIronSimulationStrategy ? "四腿仅写入本地模拟账本，不向券商提交订单" : undefined} disabled={opLoading || workerActionBusy || ironSimulationDisabled || !qStatusKnown} onClick={() => void restartWorker()}>
          <RefreshCw size={15} />
          重启 Worker
        </button>
        <button
          type="button"
          className="btn-secondary inline-flex items-center gap-1.5 border-rose-500/40 text-rose-200 hover:bg-rose-950/40"
          disabled={opLoading || workerActionBusy || !qRunning}
          onClick={() => void stopWorker()}
        >
          <Square size={14} />
          {workerAction === "stopping" ? "停止中…" : "停止 Worker"}
        </button>
        {qManualReviewLocked ? (
          <button
            type="button"
            className="btn-secondary border-amber-400/55 bg-amber-950/30 text-amber-100 hover:bg-amber-900/45"
            disabled={opLoading}
            onClick={() => void clearManualReviewLock()}
          >
            核验并解除人工复核锁
          </button>
        ) : null}
      </div>

      <div className="grid grid-cols-1 gap-px overflow-hidden rounded-lg border border-slate-700 bg-slate-700 md:grid-cols-2 xl:grid-cols-5">
        <div className="bg-slate-950/55 px-3 py-2">
          <div className="text-[11px] text-slate-500">Worker 状态</div>
          <div className={`mt-1 text-sm ${qStatusClass}`}>{qStatusText}</div>
          <div className="mt-1 text-[10px] font-mono text-slate-500">runtime.status = {qRuntimeStatus}</div>
        </div>
        <div className="bg-slate-950/55 px-3 py-2">
          <div className="text-[11px] text-slate-500">行情与分时</div>
          <div className={`mt-1 text-sm ${qQuoteAvailClass}`}>
            Quote {qQuoteAvailText}
            {qQuoteLast != null ? ` · ${qQuoteLast.toFixed(2)} · ${qQuoteChangePct}` : ""}
          </div>
          <div className="mt-1 text-[10px] text-slate-400">
            基准价 {qQuoteBasis != null ? qQuoteBasis.toFixed(2) : "—"} · {qQuoteBasisSourceText}
          </div>
          <div className="mt-1 text-[10px] text-slate-500">
            quote={fastQuoteRecord ? `秒级 ${qQuoteDisplaySource}` : qQuoteDisplaySource} · bars={qBarsSource}
          </div>
          {qQuoteKlineOverlay ? (
            <div className="mt-1 text-[10px] text-cyan-300/90">
              当前价已用最新K线close兜底
              {qQuoteBeforeKlineOverlay != null ? `：${qQuoteBeforeKlineOverlay.toFixed(2)} -> ${qQuoteLast?.toFixed(2) ?? "—"}` : ""}
              {qQuoteKlineOverlaySource ? ` · ${qQuoteKlineOverlaySource}` : ""}
            </div>
          ) : null}
          {qFosunBarsText ? <div className={`mt-1 text-[10px] ${qFosunBarsClass}`}>{qFosunBarsText}</div> : null}
        </div>
        <div className="bg-slate-950/55 px-3 py-2">
          <div className="text-[11px] text-slate-500">当日进度</div>
          <div className="mt-1 text-sm text-slate-200">bars_today {qBarsToday ?? "—"}</div>
          <div className="mt-1 text-[10px] text-slate-500">last_bar UTC {qLastBarTimes.utc}</div>
          <div className="mt-1 text-[10px] text-slate-500">美东 ET {qLastBarTimes.et}</div>
          {qLastBar !== qLastBarTimes.utc ? <div className="mt-1 text-[10px] text-slate-600">raw {qLastBar}</div> : null}
          <div className={`mt-1 text-[10px] ${qKlineEntrySafe ? "text-emerald-300" : "text-amber-300"}`}>
            时间墙钟 {qKlineEffectiveTimezone} · {qKlineTimeBasisText}
            {!qKlineEntrySafe && qKlineTimeDetection ? " · 已保护新开仓" : ""}
          </div>
        </div>
        <div className="bg-slate-950/55 px-3 py-2">
          <div className="text-[11px] text-slate-500">上下文</div>
          <div className="mt-1 text-sm text-slate-200">owner {qOwnerId}</div>
          <div className="mt-1 break-all text-[10px] text-slate-500">account {qAccountId}</div>
          <div className="mt-1 text-[10px] text-slate-500">broker {qBrokerProvider} · last_action {qLastActionText} · loop {qLastLoopAt}</div>
        </div>
        <div className="bg-slate-950/55 px-3 py-2">
          <div className="text-[11px] text-slate-500">断连恢复</div>
          <div className={`mt-1 text-sm ${qRestoreOn ? "text-emerald-300" : "text-slate-400"}`}>
            {qRestoreOn ? "已恢复持仓" : "本次启动未恢复"}
          </div>
          <div className="mt-1 text-[10px] text-slate-500">
            {qRestoreOn
              ? `source=${qRestoreSource} · mode=${qRestoreMode} · contracts=${qRestoreContracts ?? "—"}`
              : qRestoreReason
                ? `reason=${qRestoreReason}`
                : `snapshot ${qSnapshotSavedAt}`}
          </div>
          <div className="mt-1 break-all text-[10px] text-slate-500">
            account {qRestoreAccountId} · broker {qRestoreBrokerProvider}
          </div>
          {qRestoreOn ? (
            <>
              <div className="mt-1 break-all font-mono text-[10px] text-slate-400">{qRestoreSummary}</div>
              <div className="mt-1 text-[10px] text-slate-500">entry {qRestoreEntryTime}</div>
            </>
          ) : (
            <div className="mt-1 break-all text-[10px] text-slate-600">{qSnapshotPath}</div>
          )}
        </div>
      </div>

      {qMultiScoreRows.length ? (
        <div className="rounded-lg border border-cyan-500/25 bg-slate-950/45 p-3">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div>
              <div className="text-sm font-semibold text-cyan-100">实时多策略评分</div>
              <div className="mt-0.5 text-[11px] text-slate-500">按最近一根已处理 K 线更新 · 更新时间 {qMultiScoreUpdatedAt}</div>
            </div>
            <div className="text-xs text-amber-200">当前选择：{qMultiScoreSelected}</div>
          </div>
          <div className="mt-2">
            <div className="multi-score-table divide-y divide-slate-800 rounded border border-slate-800">
              <div className="multi-score-header grid grid-cols-[1.25fr_.55fr_.65fr_2fr] items-center gap-2 bg-slate-900/70 px-2.5 py-1.5 text-[10px] text-slate-500">
                <span>候选策略</span><span>评分</span><span>信号</span><span>确认项 / 阻断项</span>
              </div>
              {qMultiScoreRows.map((row, index) => {
                const variant = asString(row.variant) || `candidate-${index + 1}`;
                const positive = Array.isArray(row.positive_checks) ? row.positive_checks.map(String) : [];
                const negative = Array.isArray(row.negative_checks) ? row.negative_checks.map(String) : [];
                const checks = [...positive.map((x) => `+${x}`), ...negative.map((x) => `-${x}`)];
                const selected = variant === qMultiScoreSelected;
                return (
                  <div key={`${variant}-${index}`} className={`multi-score-row grid min-h-9 grid-cols-[1.25fr_.55fr_.65fr_2fr] items-center gap-2 px-2.5 py-1 text-[11px] ${selected ? "bg-cyan-950/25" : "bg-slate-950/20"}`}>
                    <span className={`truncate ${selected ? "font-medium text-cyan-100" : "text-slate-300"}`} title={variant}>{variant}{selected ? " · 已选" : ""}</span>
                    <span className="font-mono text-slate-200">{asNumber(row.score)?.toFixed(4) ?? "—"}</span>
                    <span className={row.has_signal === true ? "text-emerald-300" : "text-slate-500"}>{row.has_signal === true ? "有效" : "无信号"}</span>
                    <span className="truncate text-slate-500" title={checks.join(" · ")}>{checks.join(" · ") || "—"}</span>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      ) : null}

      <div className="sticky top-0 z-10 -mx-1 flex gap-1 overflow-x-auto border-y border-slate-700 bg-slate-900/95 px-1 py-1.5 backdrop-blur">
        {QQQ_WORKSPACE_TABS.map((tab) => {
          const active = workspaceTab === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={active}
              className={`min-w-[132px] border px-3 py-2 text-left text-xs transition-colors ${
                active
                  ? "border-emerald-400/45 bg-emerald-400/10 text-emerald-50"
                  : "border-transparent text-slate-400 hover:border-slate-700 hover:bg-slate-950/50 hover:text-slate-200"
              }`}
              onClick={() => setWorkspaceTab(tab.id)}
            >
              <span className="block font-medium">{tab.label}</span>
              <span className="mt-0.5 block text-[10px] text-slate-500">{tab.hint}</span>
            </button>
          );
        })}
      </div>

      {liveVariant === "0dte" && (workspaceTab === "runtime" || workspaceTab === "records") && (draft.strategy_config.strategy_variant === "oa_orb_credit_60m_0dte" || qRuntimeInner?.execution_model === "orb_native_vertical_credit.v1") && (draft.account_id || qAccountId !== "—") ? <CreditSpreadPanel accountId={draft.account_id || qAccountId} confirmationToken={draft.confirmation_token} /> : null}
      {workspaceTab === "records" ? (
      <div className="rounded-lg border border-cyan-500/25 bg-slate-950/35 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="text-sm font-semibold text-cyan-100">开平仓交易记录</div>
            <div className="mt-1 text-[11px] text-slate-500">
              同时显示模拟模式和实盘模式的开仓、平仓记录；来源为本地 execution ledger，并补充 worker 决策日志中的模拟预览。
            </div>
          </div>
          <button type="button" className="text-xs text-cyan-400/90 underline-offset-2 hover:underline" onClick={() => void fetchTradeRecords()}>
            {tradeRecordsLoading ? "刷新中..." : "刷新记录"}
          </button>
        </div>
        {tradeRecordsErr ? <div className="mt-2 text-xs text-rose-300">{tradeRecordsErr}</div> : null}
        <div className="mt-3 overflow-x-auto">
          <table className="min-w-full text-left text-xs">
            <thead className="text-slate-400">
              <tr>
                <th className="py-2 pr-3">时间</th>
                <th className="py-2 pr-3">模式</th>
                <th className="py-2 pr-3">动作</th>
                <th className="py-2 pr-3">策略/原因</th>
                <th className="py-2 pr-3">合约</th>
                <th className="py-2 pr-3">方向</th>
                <th className="py-2 pr-3">数量</th>
                <th className="py-2 pr-3">价格</th>
                <th className="py-2 pr-3">订单号</th>
                <th className="py-2 pr-3">账户</th>
              </tr>
            </thead>
            <tbody>
              {visibleTradeRecordItems.map((row, idx) => {
                const mode = optionTradeModeLabel(row);
                const actionLabel = optionTradeActionLabel(row.action, row.side);
                const actionClass = actionLabel === "开仓" ? "text-emerald-300" : actionLabel === "平仓" ? "text-amber-200" : "text-slate-300";
                let strategyOrReason = optionTradeStrategyOrReasonLabel(row);
                if (strategyOrReason === "—" && actionLabel === "开仓") strategyOrReason = liveVariant === "1dte" ? "股票期权日内" : "QQQ 0DTE";
                return (
                  <tr key={row.id || `${row.order_id || row.symbol || "trade"}-${row.ts || idx}`} className="border-t border-slate-800">
                    <td className="whitespace-nowrap py-2 pr-3 text-slate-300">{formatTradeDateTime(row.at)}</td>
                    <td className="py-2 pr-3">
                      <span className={`rounded-full border px-2 py-0.5 text-[10px] ${mode === "模拟" ? "border-cyan-300/35 bg-cyan-300/10 text-cyan-100" : "border-rose-300/35 bg-rose-300/10 text-rose-100"}`}>
                        {mode}
                      </span>
                    </td>
                    <td className={`py-2 pr-3 font-medium ${actionClass}`}>{actionLabel}</td>
                    <td className="whitespace-nowrap py-2 pr-3 text-slate-300">{strategyOrReason}</td>
                    <td className="max-w-[240px] truncate py-2 pr-3 font-mono text-slate-100" title={row.symbol || ""}>
                      {row.symbol || "—"}
                    </td>
                    <td className="py-2 pr-3 text-slate-300">{optionTradeSideLabel(row.side)}</td>
                    <td className="py-2 pr-3 text-slate-300">{row.contracts ?? "—"}</td>
                    <td className="py-2 pr-3 text-slate-300">{row.price == null ? "—" : row.price.toFixed(2)}</td>
                    <td className="max-w-[190px] truncate py-2 pr-3 font-mono text-slate-500" title={row.order_id || ""}>
                      {row.order_id || "—"}
                    </td>
                    <td className="whitespace-nowrap py-2 pr-3 text-slate-500">
                      {row.account_id || qAccountId || "—"}
                      {row.broker_provider ? ` · ${row.broker_provider}` : ""}
                    </td>
                  </tr>
                );
              })}
              {!tradeRecordsLoading && !tradeRecordItems.length ? (
                <tr>
                  <td className="py-3 text-slate-500" colSpan={10}>
                    暂无开平仓记录。模拟模式产生交易意图后会写入本地记录；实盘模式成交后会显示订单号和成交价格。
                  </td>
                </tr>
              ) : null}
              {tradeRecordsLoading && !tradeRecordItems.length ? (
                <tr>
                  <td className="py-3 text-slate-500" colSpan={10}>
                    加载交易记录中...
                  </td>
                </tr>
              ) : null}
            </tbody>
          </table>
        </div>
        {tradeRecordItems.length > 5 ? (
          <div className="mt-3 flex justify-center">
            <button
              type="button"
              className="rounded-md border border-cyan-400/30 bg-cyan-400/10 px-3 py-1.5 text-xs text-cyan-100 hover:bg-cyan-400/15"
              onClick={() => setTradeRecordsExpanded((v) => !v)}
            >
              {tradeRecordsExpanded ? "收起记录" : `查看更多（剩余 ${Math.max(0, tradeRecordItems.length - 5)} 条）`}
            </button>
          </div>
        ) : null}
        <div className="mt-2 text-[10px] text-slate-600">
          returned {tradeRecords?.returned ?? 0} · {tradeRecords?.path || `${dataDirLabel}/live_worker_execution_ledger.jsonl`}
        </div>
      </div>
      ) : null}

      {workspaceTab === "runtime" ? (
        <div className="rounded-lg border border-cyan-400/25 bg-cyan-950/10 p-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="text-sm font-semibold text-cyan-100">
                {liveVariant === "1dte" ? "日内实盘保护（股票期权）" : "日内实盘保护（QQQ 0DTE）"}
              </div>
              <div className="mt-1 text-[11px] text-slate-500">
                只读展示当前 Worker 的行情、持仓、订单和成交核验保护状态；不会在此模块触发下单。
              </div>
            </div>
            <span className={`rounded-full border px-2 py-0.5 text-xs ${qIntradaySafetyEnabled ? "border-emerald-400/35 bg-emerald-400/10" : "border-amber-300/35 bg-amber-300/10"} ${qIntradaySafetyClass}`}>
              {qIntradaySafetyText}
            </span>
          </div>
          <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-3 xl:grid-cols-6">
            <div className="rounded-md border border-slate-700 bg-slate-950/35 px-3 py-2">
              <div className="text-[11px] text-slate-500">期权链门槛</div>
              <div className="mt-1 text-sm text-slate-200">
                价差 ≤ {qIntradaySpreadPct == null ? "—" : `${(qIntradaySpreadPct * 100).toFixed(1)}%`}
              </div>
              <div className="mt-1 text-[10px] text-slate-500">最晚开仓 {qIntradayLatestEntry} ET</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950/35 px-3 py-2">
              <div className="text-[11px] text-slate-500">最近拦截</div>
              <div className={`mt-1 text-sm ${qIntradayLastBlocked ? "text-amber-200" : "text-slate-300"}`}>
                {qIntradayLastBlocked ? "已拦截" : "无拦截"}
              </div>
              <div className="mt-1 break-all font-mono text-[10px] text-slate-500">{qIntradayLastReason}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950/35 px-3 py-2">
              <div className="text-[11px] text-slate-500">托管仓位</div>
              <div className={`mt-1 text-sm ${qIntradayUnmanagedCount > 0 ? "text-amber-200" : "text-emerald-300"}`}>
                未托管 {qIntradayUnmanagedCount}
              </div>
              <div className="mt-1 text-[10px] text-slate-500">检测到未托管同标的期权会阻断新开仓</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950/35 px-3 py-2">
              <div className="text-[11px] text-slate-500">订单执行</div>
              <div className={`mt-1 text-sm ${qIntradayManualReview || qIntradayPostEntryActive > 0 ? "text-amber-200" : "text-slate-300"}`}>
                active {qIntradayPostEntryActive} · 强平撤单 {qIntradayForceCloseActive}
              </div>
              <div className="mt-1 text-[10px] text-slate-500">{qIntradayManualReview ? "需要人工复核" : "未发现未完成入场单"}</div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950/35 px-3 py-2">
              <div className="text-[11px] text-slate-500">成交回执</div>
              <div className={`mt-1 text-sm ${qReconUncertain ? "text-amber-200" : qReconAllFilled ? "text-emerald-300" : "text-slate-300"}`}>
                {qReconExpected > 0 ? `${qReconFilled}/${qReconExpected} 张` : "未上报"}
              </div>
              <div className="mt-1 text-[10px] text-slate-500">
                {qReconUncertain ? "状态不确定，已触发复核保护" : qReconAllFilled ? "订单与持仓已核对" : "等待下一次入场回执"}
              </div>
            </div>
            <div className="rounded-md border border-slate-700 bg-slate-950/35 px-3 py-2">
              <div className="text-[11px] text-slate-500">订单生命周期</div>
              <div className={`mt-1 text-sm ${orderLifecycleToneClass(qLifecycleState)}`}>
                {orderLifecycleStateLabel(qLifecycleState)}
              </div>
              <div className="mt-1 break-all font-mono text-[10px] text-slate-500">
                {orderLifecycleEventLabel(qLifecycleEvent)} · {formatBeijingMinute(qLifecycleAt) || qLifecycleAt}
              </div>
              <div className={`mt-1 text-[10px] ${qLifecycleNeedsAttention ? "text-amber-200" : "text-slate-500"}`}>
                {qLifecycleNeedsAttention ? "需要检查订单状态" : "无待处理生命周期事件"}
              </div>
              {(qLifecyclePendingOrders.length > 0 ? qLifecyclePendingOrders : qLifecycleOrders).length > 0 ? (
                <div
                  className="mt-1 truncate font-mono text-[10px] text-slate-600"
                  title={(qLifecyclePendingOrders.length > 0 ? qLifecyclePendingOrders : qLifecycleOrders).join(", ")}
                >
                  {(qLifecyclePendingOrders.length > 0 ? qLifecyclePendingOrders : qLifecycleOrders).join(", ")}
                </div>
              ) : null}
            </div>
          </div>
          {qLifecycleRecent.length > 0 ? (
            <div className="mt-2 rounded-md border border-slate-700/80 bg-slate-950/25 px-3 py-2">
              <div className="mb-1 text-[11px] font-semibold text-slate-400">最近订单事件</div>
              <div className="grid grid-cols-1 gap-1 md:grid-cols-3">
                {qLifecycleRecent.map((event, idx) => {
                  const state = asString(event.state);
                  const orderIds = Array.isArray(event.order_ids) ? event.order_ids.map(String).filter(Boolean) : [];
                  const reason = asString(event.reason);
                  return (
                    <div key={`${asString(event.at)}-${idx}`} className="rounded border border-slate-800 bg-slate-950/35 px-2 py-1.5">
                      <div className={`text-xs font-semibold ${orderLifecycleToneClass(state)}`}>{orderLifecycleStateLabel(state)}</div>
                      <div className="mt-0.5 text-[10px] text-slate-500">
                        {orderLifecycleEventLabel(event.event)} · {formatBeijingMinute(event.at) || asString(event.at) || "—"}
                      </div>
                      <div className="mt-0.5 truncate font-mono text-[10px] text-slate-600" title={orderIds.join(", ") || reason}>
                        {orderIds.length > 0 ? orderIds.join(", ") : reason || "—"}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          ) : null}
          {qIntradayQualityBlocks.length > 0 ? (
            <div className="mt-2 rounded-md border border-amber-300/25 bg-amber-300/10 px-3 py-2 text-xs text-amber-100">
              期权链质量阻断：{qIntradayQualityBlocks.join(" · ")}
            </div>
          ) : null}
          <div
            className={`mt-2 rounded-md border px-3 py-2 ${
              qManualReviewLocked ? "border-rose-400/35 bg-rose-950/25" : "border-emerald-400/25 bg-emerald-950/15"
            }`}
          >
            {qManualReviewLocked ? (
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="text-sm font-semibold text-rose-100">人工复核锁定</div>
                  <div className="mt-1 text-xs leading-relaxed text-rose-100/80">
                    worker 已暂停新的日内期权开仓。请先在券商后台核对成交、撤单和当前持仓，再决定是否解除。
                  </div>
                  <div className="mt-2 break-all font-mono text-[10px] text-rose-100/70">
                    reason={qManualReviewReason} · created={qManualReviewCreatedAt}
                  </div>
                  {qManualReviewOrderIds.length > 0 ? (
                    <div className="mt-1 break-all font-mono text-[10px] text-rose-100/70">orders={qManualReviewOrderIds.join(", ")}</div>
                  ) : null}
                  {qManualReviewSymbols.length > 0 ? (
                    <div className="mt-1 break-all font-mono text-[10px] text-rose-100/70">symbols={qManualReviewSymbols.join(", ")}</div>
                  ) : null}
                </div>
                <div className="max-w-xs text-right text-[10px] leading-relaxed text-amber-100/75">
                  请使用顶部“核验并解除人工复核锁”按钮。系统会先复核券商订单终态和相关持仓，核验不通过时不会解锁。
                </div>
              </div>
            ) : (
              <div>
                <div className="text-sm font-semibold text-emerald-100">人工复核正常</div>
                <div className="mt-1 text-xs leading-relaxed text-emerald-100/75">
                  当前没有复核锁定；仅当检测到未托管持仓、入场成交状态不确定、持仓无法核对等特殊场景时才会转为红色锁定。
                </div>
              </div>
            )}
          </div>
        </div>
      ) : null}

      {workspaceTab === "runtime" ? (
      <div className="rounded-lg border border-amber-500/30 bg-amber-950/15 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-sm font-semibold text-amber-100/95">系统推荐策略（仅供参考）</div>
          <div className="flex items-center gap-2">
            {strategyRecLoading ? <span className="text-xs text-slate-500">加载中…</span> : null}
            <button
              type="button"
              className="text-xs text-cyan-400/90 underline-offset-2 hover:underline"
              onClick={() => void fetchStrategyRecommendation()}
            >
              立即刷新
            </button>
          </div>
        </div>
        <p className="mt-1 text-[11px] leading-snug text-slate-500">
          优先展示<strong>实盘 Worker</strong>约每 <span className="font-mono">10 分钟</span> 写入的 JSON；若尚无文件，后端会用同套规则<strong>即时拉行情/K 线</strong>计算。
          依据包括现价、相对前收涨跌、前交易日高低、同时间段量能比、VIX 和当前配置阈值等；<strong>不参与下单</strong>，与下方 strategy_variant 无关。Worker 失败时可查看{" "}
          <span className="font-mono">{dataDirLabel}/strategy_recommendation_error.json</span>。
        </p>
        {strategyRec?.ok === false ? (
          <p className="mt-2 text-xs text-amber-200/90">
            {strategyRec.message || strategyRec.error || "暂无推荐数据"}
          </p>
        ) : strategyRec?.recommended_name_zh ? (
          <div className="mt-2 space-y-2 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-slate-500">当前推荐</span>
              <span className="font-medium text-cyan-200">{strategyRec.recommended_name_zh}</span>
              {strategyRec.recommended_variant ? (
                <span className="ml-2 font-mono text-[10px] text-slate-500">({strategyRec.recommended_variant})</span>
              ) : null}
              <span className={`rounded-full border px-2 py-0.5 text-[10px] ${recommendationConfidenceClass(recConfidenceLevel)}`}>
                置信度 {recConfidenceLabel}
              </span>
              {recCurrentVariant ? (
                <span
                  className={`rounded-full border px-2 py-0.5 text-[10px] ${
                    recMatchesCurrent ? "border-emerald-400/35 bg-emerald-400/10 text-emerald-100" : "border-amber-300/35 bg-amber-300/10 text-amber-100"
                  }`}
                >
                  {recMatchesCurrent ? "与当前实盘策略一致" : `当前实盘：${qqq0dteStrategyDisplayName({ strategy_variant: recCurrentVariant })}`}
                </span>
              ) : null}
            </div>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
              <div className="rounded-md border border-amber-200/10 bg-slate-950/35 px-2 py-1.5">
                <div className="text-[10px] text-slate-500">适用窗口</div>
                <div className="mt-0.5 text-slate-200">{recWindowText || "—"}</div>
              </div>
              <div className="rounded-md border border-amber-200/10 bg-slate-950/35 px-2 py-1.5">
                <div className="text-[10px] text-slate-500">同时间段量能</div>
                <div className="mt-0.5 text-slate-200">{recSameTimeVol == null ? "—" : `${recSameTimeVol.toFixed(2)}×`}</div>
              </div>
              <div className="rounded-md border border-amber-200/10 bg-slate-950/35 px-2 py-1.5">
                <div className="text-[10px] text-slate-500">期权链检查</div>
                <div className="mt-0.5 text-slate-200">{recOptionQualityStatus === "not_checked" ? "未检查，下单前再校验" : recOptionQualityStatus}</div>
              </div>
            </div>
            {strategyRec.generated_at ? (
              <p className="font-mono text-[10px] text-slate-500">生成时间（北京时间）：{formatBeijingMinute(strategyRec.generated_at)}</p>
            ) : null}
            {strategyRec.source ? (
              <p className="text-[10px] text-slate-500">
                来源：
                {strategyRec.source === "worker_file"
                  ? "Worker 定时写入"
                  : strategyRec.source === "api_on_demand"
                    ? "API 即时计算（无 Worker 文件时）"
                    : strategyRec.source}
              </p>
            ) : null}
            {strategyRec.note ? <p className="text-[10px] text-slate-500">{strategyRec.note}</p> : null}
            {recWarnings.length > 0 ? (
              <div className="rounded-md border border-amber-300/25 bg-amber-300/10 px-2 py-1.5 text-amber-100">
                <div className="text-[10px] font-semibold">注意事项</div>
                <ul className="mt-1 list-inside list-disc space-y-0.5">
                  {recWarnings.map((x, i) => (
                    <li key={i}>{x}</li>
                  ))}
                </ul>
              </div>
            ) : null}
            {strategyRec.reasons && strategyRec.reasons.length > 0 ? (
              <ul className="list-inside list-disc space-y-0.5 text-slate-300">
                {strategyRec.reasons.map((x, i) => (
                  <li key={i}>{x}</li>
                ))}
              </ul>
            ) : null}
            {strategyRec.scores && Object.keys(strategyRec.scores).length > 0 ? (
              <p className="font-mono text-[10px] text-slate-500">
                启发式得分：{" "}
                {Object.entries(strategyRec.scores)
                  .map(([k, v]) => `${k}=${Number(v).toFixed(1)}`)
                  .join(" · ")}
              </p>
            ) : null}
            {recOptionQualityNote ? <p className="text-[10px] leading-snug text-slate-500">{recOptionQualityNote}</p> : null}
            {strategyRec.disclaimer ? <p className="text-[10px] leading-snug text-slate-500">{strategyRec.disclaimer}</p> : null}
          </div>
        ) : (
          <p className="mt-2 text-xs text-slate-500">尚无推荐内容，启动 Worker 后等待最多约 10 分钟或点击「立即刷新」。</p>
        )}
      </div>
      ) : null}

      {workspaceTab === "config" ? (
      <>
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-700 pb-3">
        <div>
          <div className="text-sm font-semibold text-emerald-100">当前策略配置</div>
          <div className="mt-1 text-xs text-slate-500">先调整可读表单，再保存并手动重启 Worker 使新版本生效。</div>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className="rounded border border-slate-600 bg-slate-950/50 px-2 py-1 text-slate-300">{qqq0dteStrategyDisplayName(strategyConfigParsed)}</span>
          <StatusBadge tone={strategyConfigDirty ? "warning" : "success"}>
            {strategyConfigDirty ? "有未保存修改" : "配置已保存"}
          </StatusBadge>
          <span className="rounded border border-slate-700 bg-slate-950/50 px-2 py-1 font-mono text-[10px] text-slate-500" title="当前已加载 strategy_config 的稳定指纹">
            版本 {loadedConfigHash}
          </span>
          <StatusBadge tone={publishedConfigMatches ? "success" : "warning"}>
            {publishedConfigMatches ? "已与发布版本一致" : "存在未发布或未同步修改"}
          </StatusBadge>
        </div>
      </div>
      <div className="grid grid-cols-2 gap-2 md:grid-cols-4">
        <div className="rounded-md border border-slate-700/80 bg-slate-950/30 px-3 py-2">
          <div className="text-[10px] uppercase tracking-wide text-slate-500">模式</div>
          <div className="mt-1 text-sm font-semibold text-cyan-100">{liveVariant === "1dte" ? "1DTE 股票池" : "0DTE 单标的"}</div>
        </div>
        <div className="rounded-md border border-slate-700/80 bg-slate-950/30 px-3 py-2">
          <div className="text-[10px] uppercase tracking-wide text-slate-500">标的</div>
          <div className="mt-1 truncate text-sm font-semibold text-slate-200">{liveVariant === "1dte" ? normalizeStockPoolText(draft.stock_pool, draft.symbol) : draft.symbol || "—"}</div>
        </div>
        <div className="rounded-md border border-slate-700/80 bg-slate-950/30 px-3 py-2">
          <div className="text-[10px] uppercase tracking-wide text-slate-500">行情</div>
          <div className="mt-1 text-sm font-semibold text-slate-200">{draft.kline} · {draft.poll_seconds}s</div>
        </div>
        <div className={`rounded-md border px-3 py-2 ${qRunning ? "border-emerald-400/30 bg-emerald-950/15" : "border-amber-400/25 bg-amber-950/10"}`}>
          <div className="text-[10px] uppercase tracking-wide text-slate-500">Worker</div>
          <div className={`mt-1 text-sm font-semibold ${qRunning ? "text-emerald-200" : "text-amber-200"}`}>{qRunning ? "运行中" : "已停止"}</div>
        </div>
      </div>
      <details className="rounded-lg border border-slate-700/70 bg-slate-950/15 p-3" open>
        <summary className="cursor-pointer list-none">
          <span className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-slate-200">Worker 运行参数</span>
            <span className="text-[10px] text-slate-500">标的、周期、到期日与安全模式 · 点击折叠/展开</span>
          </span>
        </summary>
      <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
        <label className="space-y-1">
          <div className="field-label">API 基址（Worker 请求用）</div>
          <input
            className="input-base font-mono text-sm"
            value={draft.api_base_url}
            onChange={(e) => setDraft((d) => ({ ...d, api_base_url: e.target.value.trim() }))}
          />
        </label>
        <label className="space-y-1">
          <div className="field-label">标的</div>
          <input
            className="input-base"
            value={draft.symbol}
            onChange={(e) =>
              setDraft((d) => {
                const symbol = e.target.value.trim().toUpperCase();
                return {
                  ...d,
                  symbol,
                  stock_pool: liveVariant === "1dte" ? parseStockPoolInput(normalizeStockPoolText(d.stock_pool, symbol), symbol) : d.stock_pool,
                };
              })
            }
          />
        </label>
        {liveVariant === "1dte" ? (
          <>
            <label className="flex cursor-pointer items-center gap-2 pt-7">
              <input
                type="checkbox"
                className="h-4 w-4 rounded border-slate-600"
                checked={draft.stock_options_mode !== false}
                onChange={(e) => setDraft((d) => ({ ...d, stock_options_mode: e.target.checked }))}
              />
              <span className="text-sm text-slate-300">股票池模式</span>
            </label>
            <label className="space-y-1 md:col-span-2 lg:col-span-3">
              <div className="field-label">股票池（逗号或换行分隔）</div>
              <textarea
                className="input-base min-h-20 w-full font-mono text-sm"
                value={normalizeStockPoolText(draft.stock_pool, draft.symbol)}
                onChange={(e) => {
                  const pool = parseStockPoolInput(e.target.value, draft.symbol);
                  setDraft((d) => ({ ...d, stock_pool: pool, symbol: pool[0] || d.symbol }));
                }}
                placeholder="QQQ.US, NVDA.US, TSLA.US"
              />
              <p className="text-[11px] leading-snug text-slate-500">
                Worker 会逐个拉取股票池标的的分时线和期权链，每个标的独立生成信号、独立保存恢复快照；默认保留 QQQ.US。
              </p>
            </label>
          </>
        ) : null}
        <label className="space-y-1">
          <div className="field-label">拉历史天数（轮询）</div>
          <input
            className="input-base"
            type="number"
            min={1}
            max={60}
            value={draft.history_days}
            onChange={(e) => setDraft((d) => ({ ...d, history_days: Math.max(1, Math.floor(Number(e.target.value) || 1)) }))}
          />
        </label>
        <label className="space-y-1">
          <div className="field-label">K 线周期（与 Worker 一致）</div>
          <select className="input-base" value={draft.kline} onChange={(e) => setDraft((d) => ({ ...d, kline: e.target.value }))}>
            <option value="1m">1分K</option>
            <option value="5m">5分K</option>
            <option value="10m">10分K</option>
            <option value="30m">30分K</option>
            <option value="1h">1小时K</option>
            <option value="1d">日K</option>
          </select>
        </label>
        <label className="space-y-1">
          <div className="field-label">轮询间隔（秒）</div>
          <input
            className="input-base"
            type="number"
            min={5}
            max={600}
            value={draft.poll_seconds}
            onChange={(e) => setDraft((d) => ({ ...d, poll_seconds: Math.max(5, Math.floor(Number(e.target.value) || 30)) }))}
          />
        </label>
        <label className="space-y-1 md:col-span-2 lg:col-span-3">
          <div className="field-label">K 线无时区时间按此时区解释（覆盖策略 JSON 里的 assume_bars_timezone）</div>
          <select
            className="input-base"
            value={draft.kline_wall_clock_timezone}
            onChange={(e) => {
              const timezone = e.target.value;
              setDraft((d) => ({
                ...d,
                kline_wall_clock_timezone: timezone,
                strategy_config: timezone === "auto" ? d.strategy_config || {} : syncStrategyTimezone(d.strategy_config || {}, timezone),
              }));
              if (timezone !== "auto") {
                patchStrategyConfig({ assume_bars_timezone: timezone });
              }
            }}
          >
            <option value="auto">自动识别（推荐：按行情来源与最新 K 线校验）</option>
            <option value="Asia/Shanghai">Asia/Shanghai（境内网关常见：北京时间墙钟）</option>
            <option value="UTC">UTC（无时区字段实为 UTC 墙钟时选）</option>
            <option value="America/New_York">America/New_York（美东墙钟）</option>
          </select>
          <p className="text-[11px] leading-snug text-slate-500">
            自动识别优先读取行情接口的时间语义；无法确认时会保留手动设置，但自动模式会阻断新开仓并在运行态写明原因。手动选项仅用于明确知道上游墙钟含义的旧来源。
          </p>
        </label>
        <label className="space-y-1">
          <div className="field-label">到期日 YYYY-MM-DD（留空则按下方「偏移天数」相对美东交易日解析）</div>
          <input
            className="input-base font-mono"
            placeholder="可选"
            value={draft.expiry_date ?? ""}
            onChange={(e) => {
              const t = e.target.value.trim();
              setDraft((d) => ({ ...d, expiry_date: t ? t : null }));
            }}
          />
        </label>
        <label className="space-y-1">
          <div className="field-label">到期偏移天数（无固定到期日时；0=美东当日，1=下一自然日等）</div>
          <input
            className="input-base"
            type="number"
            min={0}
            max={30}
            value={draft.expiry_offset_days ?? 0}
            onChange={(e) =>
              setDraft((d) => ({
                ...d,
                expiry_offset_days: Math.max(0, Math.min(30, Math.floor(Number(e.target.value) || 0))),
              }))
            }
          />
        </label>
        <label className="flex cursor-pointer items-center gap-2 md:col-span-2">
          <input
            type="checkbox"
            className="h-4 w-4 rounded border-slate-600"
            checked={draft.dry_run}
            onChange={(e) => setDraft((d) => ({ ...d, dry_run: e.target.checked }))}
          />
          <span className="text-sm text-slate-300">模拟模式（dry_run：仅记录意图，不下真实单）</span>
        </label>
        <label className="space-y-1 md:col-span-2">
          <div className="field-label">L3 确认令牌（实盘下单必填，见 Setup / OPENCLAW_MCP_L3_CONFIRMATION_TOKEN）</div>
          <input
            className="input-base font-mono text-sm"
            type="password"
            autoComplete="off"
            placeholder="dry_run 时可不填"
            value={draft.confirmation_token ?? ""}
            onChange={(e) => {
              const t = e.target.value;
              setDraft((d) => ({ ...d, confirmation_token: t.trim() ? t : null }));
            }}
          />
        </label>
        {localIronSimulationStrategy ? (
          <label className="flex cursor-pointer items-start gap-2 rounded-md border border-cyan-400/25 bg-cyan-950/15 px-3 py-2 md:col-span-2">
            <input
              type="checkbox"
              className="mt-0.5 h-4 w-4 accent-cyan-400"
              checked={draft.iron_spread_local_simulation_enabled !== false}
              onChange={(e) => setDraft((d) => ({ ...d, iron_spread_local_simulation_enabled: e.target.checked }))}
            />
            <span className="text-sm text-cyan-100">启用四腿本地模拟（使用同步报价记账，四腿成交/恢复/平仓均不发送券商订单）</span>
          </label>
        ) : null}
      </div>

      </details>

      <details className="rounded-lg border border-slate-700/70 bg-slate-950/15 p-3" open={liveVariant === "1dte"}>
        <summary className="cursor-pointer list-none">
          <span className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-slate-200">期权合约解析参数</span>
            <span className="text-[10px] text-slate-500">行权价窗口与标准合约限制 · 点击展开</span>
          </span>
        </summary>
      <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
        <label className="space-y-1">
          <div className="field-label">解析：行权价半宽</div>
          <input
            className="input-base"
            type="number"
            min={0.5}
            step={0.5}
            value={draft.resolve.strike_window}
            onChange={(e) =>
              setDraft((d) => ({
                ...d,
                resolve: { ...d.resolve, strike_window: Math.max(0.5, Number(e.target.value) || 5) },
              }))
            }
          />
        </label>
        <label className="flex cursor-pointer items-center gap-2 pt-7">
          <input
            type="checkbox"
            className="h-4 w-4 rounded border-slate-600"
            checked={draft.resolve.standard_only}
            onChange={(e) => setDraft((d) => ({ ...d, resolve: { ...d.resolve, standard_only: e.target.checked } }))}
          />
          <span className="text-sm text-slate-300">仅标准合约</span>
        </label>
        <label className="space-y-1">
          <div className="field-label">与请求行权价最大偏差</div>
          <input
            className="input-base"
            type="number"
            min={0.01}
            step={0.1}
            value={draft.resolve.max_strike_diff}
            onChange={(e) =>
              setDraft((d) => ({
                ...d,
                resolve: { ...d.resolve, max_strike_diff: Math.max(0.01, Number(e.target.value) || 1.5) },
              }))
            }
          />
        </label>
      </div>
      </details>

      <div className="rounded-lg border border-emerald-400/25 bg-emerald-500/10 px-3 py-3">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div className="field-label text-emerald-100">策略版本发布</div>
            <p className="mt-1 text-[11px] leading-relaxed text-emerald-100/70">
              当前配置由策略中心的候选验证、发布预览和审批记录统一追踪。发布不会启动 Worker 或提交订单。
            </p>
          </div>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="btn-secondary text-xs" disabled={publishedStrategyLoading} onClick={() => void fetchPublishedStrategy()}>
              {publishedStrategyLoading ? "检查中…" : "刷新发布状态"}
            </button>
            {publishedApproval ? (
              <button
                type="button"
                className="btn-secondary border-amber-300/40 bg-amber-300/10 text-amber-100 hover:bg-amber-300/15 disabled:opacity-50"
                disabled={publishedStrategyLoading || pinSaving || publishedConfigMatches}
                onClick={() => void restorePublishedConfig()}
                title={publishedConfigMatches ? "当前配置已经与发布版本一致" : "覆盖当前未发布修改并恢复已发布策略参数"}
              >
                恢复当前发布版本
              </button>
            ) : null}
            <a
              href={`/strategy-plans?section=experiments&instance=${liveVariant === "1dte" ? "1dte" : "0dte"}`}
              className="btn-primary text-xs"
            >
              前往策略中心实验与验证
            </a>
          </div>
        </div>
        {publishedApproval ? (
          <div className="mt-3 grid grid-cols-1 gap-2 text-xs sm:grid-cols-3">
            <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
              <div className="text-emerald-100/60">已发布候选</div>
              <div className="mt-1 break-all font-semibold text-emerald-50">{publishedApproval.candidate_id || "—"}</div>
            </div>
            <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
              <div className="text-emerald-100/60">策略版本</div>
              <div className="mt-1 font-semibold text-emerald-50">{qqq0dteStrategyDisplayName(publishedStrategyConfig)}</div>
              <div className="mt-1 text-[10px] text-emerald-100/60">{formatBeijingMinute(publishedApproval.approved_at) || "时间未知"}</div>
            </div>
            <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
              <div className="text-emerald-100/60">加载状态</div>
              <div className="mt-1 font-semibold text-emerald-50">{publishedConfigMatches ? "当前表单与发布版本一致" : "当前配置与发布版本有差异"}</div>
              <div className="mt-1 text-[10px] text-emerald-100/60">发布后需手动重启 Worker 才会加载</div>
            </div>
          </div>
        ) : (
          <div className="mt-3 rounded-md border border-amber-300/25 bg-amber-300/10 px-3 py-2 text-xs text-amber-100">
            暂无策略中心发布记录。请在候选验证通过后进入“发布预览”。
          </div>
        )}
      </div>

      <details
        className="rounded-lg border border-indigo-500/25 bg-indigo-950/20 px-3 py-3"
        open={legacySnapshotOpen}
        onToggle={(event) => setLegacySnapshotOpen(event.currentTarget.open)}
      >
        <summary className="cursor-pointer select-none text-sm font-medium text-indigo-200/90">历史回测快照兼容导入（高级）</summary>
        <div className="mt-3 space-y-3">
        <p className="text-[11px] leading-relaxed text-slate-500">
          仅用于旧回测快照的兼容导入，不包含策略中心的候选验证、审批和发布来源。
        </p>
        <p className="text-[11px] leading-relaxed text-slate-500">
          与页面「快照 TOP」同源：按{" "}
          <span className="font-mono text-slate-400">GET {strategyApiBase}/snapshots/top?top=5</span> 拉取；将选中条的{" "}
          <span className="font-mono text-slate-400">strategy_config</span> 一键填入下方文本框。需先在回测/矩阵中勾选保存快照。
        </p>
        {snapshotsErr ? <div className="text-xs text-rose-300">{snapshotsErr}</div> : null}
        <div className="flex flex-wrap items-end gap-2">
          <label className="space-y-1">
            <div className="text-[11px] text-slate-500">排序</div>
            <select
              className="input-base text-sm"
              value={snapshotSort}
              onChange={(e) => setSnapshotSort(e.target.value === "return_pct" ? "return_pct" : "realized_pnl")}
            >
              <option value="realized_pnl">按已实现盈亏（realized_pnl）</option>
              <option value="return_pct">按盈亏率（return_pct；旧快照无分母时排后）</option>
            </select>
          </label>
          <label className="space-y-1 min-w-[220px] flex-1">
            <div className="text-[11px] text-slate-500">选择快照</div>
            <select
              className="input-base w-full text-sm"
              value={snapshotPickIndex}
              onChange={(e) => setSnapshotPickIndex(Math.max(0, Math.min(4, Number(e.target.value) || 0)))}
              disabled={!topSnapshots?.runs?.length}
            >
              {(topSnapshots?.runs || []).length === 0 ? (
                <option value={0}>暂无快照</option>
              ) : (
                (topSnapshots?.runs || []).map((run, idx) => (
                  <option key={run.id || idx} value={idx}>
                    {snapshotOptionLabel(run, idx, snapshotSort)}
                  </option>
                ))
              )}
            </select>
          </label>
          <button type="button" className="btn-secondary text-sm" disabled={snapshotsLoading} onClick={() => void fetchTopSnapshots()}>
            {snapshotsLoading ? "刷新中…" : "刷新 TOP5"}
          </button>
          <button
            type="button"
            className="btn-primary text-sm"
            disabled={opLoading || !(topSnapshots?.runs || []).length}
            onClick={() => applySelectedTopSnapshot()}
          >
            一键同步到 strategy_config
          </button>
        </div>
        <label className="flex cursor-pointer items-center gap-2">
          <input
            type="checkbox"
            className="h-4 w-4 rounded border-slate-600"
            checked={syncSnapshotRequestFields}
            onChange={(e) => setSyncSnapshotRequestFields(e.target.checked)}
          />
          <span className="text-xs text-slate-400">同时用快照里的标的、K 线周期、日历天数（request）更新上方 Worker 字段</span>
        </label>
        </div>
      </details>

      <div className="space-y-1">
        <div className="field-label">strategy_config（写入 live_worker_config.json；可与表单「高级 JSON」一致）</div>
        <p className="text-[11px] leading-snug text-slate-500">
          每行字段后可带行尾注释，格式为 <span className="font-mono text-purple-400/90"># 含义说明 #</span>
          （紫色段为说明）；保存/启动前会自动剥离，落盘仍为标准 JSON。
        </p>
        <details className="mb-2 rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2" open>
          <summary className="cursor-pointer select-none text-sm text-slate-300">
            可读表单（折叠）· 修改后同步到下方 JSON；落盘仍点「确定并固定」
          </summary>
          <div className="mt-3 space-y-4 text-xs">
            {jsonInlineErr ? (
              <p className="text-rose-300">当前策略 JSON 无效，无法使用表单：请先在文本框中修正为合法对象。</p>
            ) : (
              <>
                <label className="block space-y-1">
                  <span className="text-[11px] text-slate-500">策略变体 strategy_variant</span>
                  <select
                    className="input-base w-full max-w-md text-sm"
                    value={currentStrategyVariant}
                    onChange={(e) => {
                      const v = coerceStrategyVariant(e.target.value);
                      const cur = parseStrategyConfigObject(strategyJson);
                      const filtered = syncStrategyTimezone(
                        completeStrategyConfigByVariant(v, { ...cur, strategy_variant: v }),
                        draft.kline_wall_clock_timezone
                      );
                      setStrategyJson(stringifyStrategyConfigWithHints(filtered));
                      setDraft((d) => ({ ...d, strategy_config: filtered }));
                    }}
                  >
                    <option value="reaction_zone">反应区 reaction_zone</option>
                    <option value="reaction_zone_pro">反应区 Pro reaction_zone_pro</option>
                    <option value="morning_strangle">早盘宽跨 morning_strangle</option>
                    <option value="morning_strangle_pro">早盘宽跨 Pro morning_strangle_pro</option>
                    <option value="opening_orb_retest_pro">ORB 开盘区间回踩突破 Pro opening_orb_retest_pro</option>
                    {liveVariant === "0dte" ? <option value="oa_orb_credit_60m_0dte">Option Alpha 风格 ORB 60 分钟信用价差</option> : null}
                    {liveVariant === "0dte" ? <option value="iron_butterfly">铁蝶（四腿信用价差，研究/模拟） iron_butterfly</option> : null}
                    {liveVariant === "0dte" ? <option value="iron_condor">铁鹰（四腿信用价差，研究/模拟） iron_condor</option> : null}
                    <option value="morning_double_strangle">早盘双宽跨 morning_double_strangle</option>
                    <option value="morning_directional">早盘方向单 morning_directional</option>
                    <option value="gamma_scalping">Gamma 剥头皮 gamma_scalping</option>
                    <option value="gamma_pro">Gamma Pro gamma_pro</option>
                    <option value="multi_strategy">多策略优选 multi_strategy</option>
                  </select>
                </label>
                {localIronSimulationStrategy ? (
                  <div className="max-w-2xl rounded-md border border-amber-300/30 bg-amber-300/10 px-3 py-2 text-[11px] leading-relaxed text-amber-100">
                    <strong className="font-medium">本地模拟：</strong>Worker 会用四腿同步报价写入本地组合账本，支持重启恢复、组合平仓和四腿数量核对；当前不会向券商提交四腿订单。
                  </div>
                ) : null}
                {isMultiStrategyMode ? (
                  <div className="space-y-3">
                    <MultiStrategyVariantsControl
                      className="max-w-2xl"
                      value={strFromSc(strategyConfigParsed, "multi_strategy_variants", DEFAULT_MULTI_STRATEGY_VARIANTS_TEXT)}
                      onChange={(nextValue) => patchStrategyConfig({ multi_strategy_variants: nextValue })}
                    />
                    <label className="flex max-w-2xl items-start gap-3 rounded-md border border-cyan-500/25 bg-cyan-950/15 px-3 py-2">
                      <input
                        className="mt-0.5 h-4 w-4 accent-cyan-400"
                        type="checkbox"
                        checked={boolFromSc(strategyConfigParsed, "multi_strategy_scoring_shadow_enabled", true)}
                        onChange={(e) => patchStrategyConfig({ multi_strategy_scoring_shadow_enabled: e.target.checked })}
                      />
                      <span>
                        <span className="block text-[11px] font-medium text-cyan-100">记录多策略评分影子数据</span>
                        <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">
                          保存各候选策略的评分、确认项和阻断项，用于复盘；不改变当前按评分优先的入场选择。
                        </span>
                      </span>
                    </label>
                    <label className="flex max-w-2xl items-start gap-3 rounded-md border border-amber-500/25 bg-amber-950/15 px-3 py-2">
                      <input
                        className="mt-0.5 h-4 w-4 accent-amber-400"
                        type="checkbox"
                        checked={boolFromSc(strategyConfigParsed, "multi_strategy_scoring_priority_enabled", true)}
                        onChange={(e) => patchStrategyConfig({ multi_strategy_scoring_priority_enabled: e.target.checked })}
                      />
                      <span>
                        <span className="block text-[11px] font-medium text-amber-100">按评分优先入场</span>
                        <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">
                          有效信号按评分从高到低选择；评分相同则按上方候选策略顺序选择。
                        </span>
                      </span>
                    </label>
                    {optionFlowSupported ? (
                      <div className="max-w-2xl border-y border-slate-700/70 py-3">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="text-xs font-medium text-slate-200">期权流评分</span>
                          <span className={`rounded-full border px-2 py-0.5 text-[11px] ${optionFlowStateClass}`}>
                            {optionFlowStateLabel}
                          </span>
                        </div>
                        <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
                          <label className="flex min-h-16 items-start gap-3 border-l-2 border-cyan-500/50 bg-cyan-950/10 px-3 py-2">
                            <input
                              className="mt-0.5 h-4 w-4 accent-cyan-400"
                              type="checkbox"
                              checked={optionFlowShadowEnabled}
                              onChange={(e) => patchStrategyConfig({
                                option_flow_shadow_enabled: e.target.checked,
                                ...(e.target.checked ? {} : {
                                  option_flow_priority_enabled: false,
                                  option_flow_signal_filter_enabled: false,
                                }),
                              })}
                            />
                            <span>
                              <span className="block text-[11px] font-medium text-cyan-100">期权流影子评分</span>
                              <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">记录成交量速度、Call/Put 失衡与集中行权价。</span>
                            </span>
                          </label>
                          <label className={`flex min-h-16 items-start gap-3 border-l-2 px-3 py-2 ${optionFlowShadowEnabled ? "border-amber-500/50 bg-amber-950/10" : "border-slate-700 bg-slate-950/20 opacity-60"}`}>
                            <input
                              className="mt-0.5 h-4 w-4 accent-amber-400"
                              type="checkbox"
                              checked={optionFlowPriorityEnabled}
                              disabled={!optionFlowShadowEnabled}
                              onChange={(e) => patchStrategyConfig({ option_flow_priority_enabled: e.target.checked })}
                            />
                            <span>
                              <span className="block text-[11px] font-medium text-amber-100">参与策略排序</span>
                              <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">开启后使用期权流修正候选分数；数据不可用时自动退回基础分。</span>
                            </span>
                          </label>
                          <label className={`flex min-h-14 items-start gap-3 border-l-2 px-3 py-2 sm:col-span-2 ${optionFlowShadowEnabled ? "border-emerald-500/50 bg-emerald-950/10" : "border-slate-700 bg-slate-950/20 opacity-60"}`}>
                            <input
                              className="mt-0.5 h-4 w-4 accent-emerald-400"
                              type="checkbox"
                              checked={optionFlowSignalFilterShadowEnabled}
                              disabled={!optionFlowShadowEnabled}
                              onChange={(e) => patchStrategyConfig({
                                option_flow_signal_filter_shadow_enabled: e.target.checked,
                                ...(e.target.checked ? {} : { option_flow_signal_filter_enabled: false }),
                              })}
                            />
                            <span className="min-w-0 flex-1">
                              <span className="flex flex-wrap items-center gap-2 text-[11px] font-medium text-emerald-100">
                                信号过滤观察
                                <span className={`rounded border px-1.5 py-0.5 text-[10px] ${optionFlowSignalFilterEnabled ? "border-rose-500/40 text-rose-200" : "border-emerald-500/30 text-emerald-200"}`}>
                                  {optionFlowSignalFilterEnabled ? "过滤生效" : "影子模式"}
                                </span>
                                {optionFlowSignalFilterVerdictLabel ? (
                                  <span className={`rounded border px-1.5 py-0.5 text-[10px] ${optionFlowSignalFilterVerdictClass}`}>
                                    {optionFlowSignalFilterVerdictLabel}
                                  </span>
                                ) : null}
                              </span>
                              <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">
                                {optionFlowSignalFilterEnabled ? "记录支持、冲突与 would_block；冲突证据达到阈值时阻断入场。" : "记录支持、冲突与 would_block；当前不会阻断入场。"}
                              </span>
                            </span>
                          </label>
                          <label className={`flex min-h-14 items-start gap-3 border-l-2 px-3 py-2 sm:col-span-2 ${optionFlowShadowEnabled && optionFlowSignalFilterShadowEnabled ? "border-rose-500/50 bg-rose-950/10" : "border-slate-700 bg-slate-950/20 opacity-60"}`}>
                            <input
                              className="mt-0.5 h-4 w-4 accent-rose-400"
                              type="checkbox"
                              checked={optionFlowSignalFilterEnabled}
                              disabled={!optionFlowShadowEnabled || !optionFlowSignalFilterShadowEnabled}
                              onChange={(e) => patchStrategyConfig({ option_flow_signal_filter_enabled: e.target.checked })}
                            />
                            <span className="min-w-0 flex-1">
                              <span className="flex flex-wrap items-center gap-2 text-[11px] font-medium text-rose-100">
                                参与策略过滤
                                <span className={`rounded border px-1.5 py-0.5 text-[10px] ${optionFlowSignalFilterEnabled ? "border-rose-500/40 text-rose-200" : "border-slate-600 text-slate-400"}`}>
                                  {optionFlowSignalFilterEnabled ? "过滤生效" : "观察模式"}
                                </span>
                              </span>
                              <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">
                                开启后，达到冲突证据阈值的入场信号会被阻断；期权流不可用时自动放行。
                              </span>
                            </span>
                          </label>
                          <label className={`flex min-h-14 items-start gap-3 border-l-2 px-3 py-2 sm:col-span-2 ${optionFlowShadowEnabled && optionFlowSignalFilterShadowEnabled ? "border-violet-500/50 bg-violet-950/10" : "border-slate-700 bg-slate-950/20 opacity-60"}`}>
                            <input
                              className="mt-0.5 h-4 w-4 accent-violet-400"
                              type="checkbox"
                              checked={boolFromSc(strategyConfigParsed, "option_flow_signal_filter_greeks_enabled", false)}
                              disabled={!optionFlowShadowEnabled || !optionFlowSignalFilterShadowEnabled}
                              onChange={(e) => patchStrategyConfig({ option_flow_signal_filter_greeks_enabled: e.target.checked })}
                            />
                            <span className="min-w-0 flex-1">
                              <span className="block text-[11px] font-medium text-violet-100">Greeks 参与期权流过滤</span>
                              <span className="mt-0.5 block text-[11px] leading-snug text-slate-400">使用 Delta/Gamma 流向作为支持或冲突证据；具体阈值见下方公共参数。</span>
                            </span>
                          </label>
                        </div>
                        <OptionFlowGlobalParameters config={strategyConfigParsed} onChange={patchStrategyConfig} />
                        <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-[11px] text-slate-400">
                          <span>{optionFlowStatusDetail}</span>
                          <span className={optionFlowSignalFilterEnabled ? "text-rose-200" : "text-slate-400"}>
                            {optionFlowSignalFilterEnabled ? "信号过滤已生效" : optionFlowPriorityEnabled ? "排序修正已配置" : "仅记录，不影响入场"}
                          </span>
                        </div>
                      </div>
                    ) : null}
                    <MultiStrategyTuningControl
                      baseConfig={strategyConfigParsed}
                      variants={parseMultiStrategyVariants(strFromSc(strategyConfigParsed, "multi_strategy_variants", DEFAULT_MULTI_STRATEGY_VARIANTS_TEXT))}
                      optionFlowSupported={optionFlowSupported}
                      onChange={(next) => patchStrategyConfig({ multi_strategy_strategy_configs: next })}
                    />
                  </div>
                ) : null}

                <CompleteQqqParameterEditor
                  config={strategyConfigParsed}
                  onChange={patchStrategyConfig}
                />

                <CreditSpreadParameterEditor
                  variant={strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone")}
                  config={strategyConfigParsed}
                  onChange={patchStrategyConfig}
                />

                {["reaction_zone_pro", "morning_strangle_pro", "gamma_pro", "opening_orb_retest_pro"].includes(strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone")) ? (
                  <div className="rounded-md border border-amber-500/25 bg-amber-950/10 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-amber-100/90">行情状态保护</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "pro_market_regime_enabled", true)}
                          onChange={(e) => patchStrategyConfig({ pro_market_regime_enabled: e.target.checked })}
                        />
                        <span className="text-slate-300">跳过低波动、震荡和逆短线趋势的入场</span>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">行情回看 K 数 pro_market_regime_lookback_bars</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          min={3}
                          step={1}
                          value={Math.max(3, Math.floor(numFromSc(strategyConfigParsed, "pro_market_regime_lookback_bars", 6)))}
                          onChange={(e) => patchStrategyConfig({ pro_market_regime_lookback_bars: Math.max(3, Math.floor(Number(e.target.value) || 3)) })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">最低有效振幅（%）pro_market_regime_min_range_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          min={0}
                          step={0.05}
                          value={numFromSc(strategyConfigParsed, "pro_market_regime_min_range_pct", 0.001) * 100}
                          onChange={(e) => patchStrategyConfig({ pro_market_regime_min_range_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">趋势效率阈值 pro_market_regime_min_efficiency</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          min={0}
                          max={1}
                          step={0.05}
                          value={numFromSc(strategyConfigParsed, "pro_market_regime_min_efficiency", 0.45)}
                          onChange={(e) => patchStrategyConfig({ pro_market_regime_min_efficiency: Math.max(0, Math.min(1, Number(e.target.value) || 0)) })}
                        />
                      </label>
                    </div>
                  </div>
                ) : null}

                {["reaction_zone", "reaction_zone_pro"].includes(strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone")) ? (
                  <div className="rounded-md border border-indigo-500/20 bg-indigo-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-indigo-200/80">
                      {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "reaction_zone_pro" ? "反应区 Pro" : "反应区"}
                    </div>
                    <div className="rounded border border-sky-500/20 bg-sky-950/10 p-2">
                      <div className="mb-2 text-[11px] font-medium text-sky-200/90">时间窗口（美东）</div>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">开仓开始 reaction_zone_entry_start_hhmm_et</span>
                          <input
                            className="input-base w-full font-mono text-xs"
                            placeholder="09:35"
                            value={strFromSc(strategyConfigParsed, "reaction_zone_entry_start_hhmm_et", "09:35")}
                            onChange={(e) => patchStrategyConfig({ reaction_zone_entry_start_hhmm_et: e.target.value })}
                          />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">开仓结束 reaction_zone_entry_end_hhmm_et</span>
                          <input
                            className="input-base w-full font-mono text-xs"
                            placeholder="15:30"
                            value={strFromSc(strategyConfigParsed, "reaction_zone_entry_end_hhmm_et", "15:30")}
                            onChange={(e) => patchStrategyConfig({ reaction_zone_entry_end_hhmm_et: e.target.value })}
                          />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">最晚强平 reaction_zone_force_close_hhmm_et</span>
                          <input
                            className="input-base w-full font-mono text-xs"
                            placeholder="15:45"
                            value={strFromSc(strategyConfigParsed, "reaction_zone_force_close_hhmm_et", "15:45")}
                            onChange={(e) => patchStrategyConfig({ reaction_zone_force_close_hhmm_et: e.target.value })}
                          />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">开盘禁开（分钟）no_trade_first_minutes</span>
                          <input
                            className="input-base w-full"
                            type="number"
                            step={1}
                            min={0}
                            value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "no_trade_first_minutes", 2)))}
                            onChange={(e) =>
                              patchStrategyConfig({ no_trade_first_minutes: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                            }
                          />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">保护等待（分钟）restricted_opening_minutes</span>
                          <input
                            className="input-base w-full"
                            type="number"
                            step={1}
                            min={0}
                            value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "restricted_opening_minutes", 5)))}
                            onChange={(e) =>
                              patchStrategyConfig({ restricted_opening_minutes: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                            }
                          />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">最长持仓（分钟）max_hold_minutes</span>
                          <input
                            className="input-base w-full"
                            type="number"
                            step={1}
                            min={1}
                            value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "max_hold_minutes", 60)))}
                            onChange={(e) =>
                              patchStrategyConfig({ max_hold_minutes: Math.max(1, Math.floor(Number(e.target.value) || 1)) })
                            }
                          />
                        </label>
                        <label className="flex cursor-pointer items-end gap-2 pb-2">
                          <input
                            type="checkbox"
                            className="h-4 w-4 rounded border-slate-600"
                            checked={boolFromSc(strategyConfigParsed, "no_new_trades_after_enabled", false)}
                            onChange={(e) => patchStrategyConfig({ no_new_trades_after_enabled: e.target.checked })}
                          />
                          <span className="text-slate-300">启用新开仓截止</span>
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">截止小时 no_new_trades_after_hour_et</span>
                          <input
                            className="input-base w-full"
                            type="number"
                            step={1}
                            min={0}
                            max={23}
                            value={Math.max(0, Math.min(23, Math.floor(numFromSc(strategyConfigParsed, "no_new_trades_after_hour_et", 12))))}
                            onChange={(e) =>
                              patchStrategyConfig({ no_new_trades_after_hour_et: Math.max(0, Math.min(23, Math.floor(Number(e.target.value) || 0))) })
                            }
                          />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">截止分钟 no_new_trades_after_minute_et</span>
                          <input
                            className="input-base w-full"
                            type="number"
                            step={1}
                            min={0}
                            max={59}
                            value={Math.max(0, Math.min(59, Math.floor(numFromSc(strategyConfigParsed, "no_new_trades_after_minute_et", 0))))}
                            onChange={(e) =>
                              patchStrategyConfig({ no_new_trades_after_minute_et: Math.max(0, Math.min(59, Math.floor(Number(e.target.value) || 0))) })
                            }
                          />
                        </label>
                      </div>
                    </div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">反应区半宽（占价 %）reaction_zone_half_width_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_half_width_pct", 0.0008) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_half_width_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">心理价位步长 psychological_step</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.5}
                          min={0.01}
                          value={numFromSc(strategyConfigParsed, "psychological_step", 2.5)}
                          onChange={(e) =>
                            patchStrategyConfig({ psychological_step: Math.max(0.01, Number(e.target.value) || 2.5) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">心理价位最多条数 psychological_levels_max</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={1}
                          value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "psychological_levels_max", 12)))}
                          onChange={(e) =>
                            patchStrategyConfig({ psychological_levels_max: Math.max(1, Math.floor(Number(e.target.value) || 12)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">放量倍数 volume_spike_multiplier</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.1}
                          min={0.1}
                          value={numFromSc(strategyConfigParsed, "volume_spike_multiplier", 2)}
                          onChange={(e) =>
                            patchStrategyConfig({ volume_spike_multiplier: Math.max(0.1, Number(e.target.value) || 2) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">成交量回看根数 volume_lookback_bars</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={1}
                          value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "volume_lookback_bars", 20)))}
                          onChange={(e) =>
                            patchStrategyConfig({ volume_lookback_bars: Math.max(1, Math.floor(Number(e.target.value) || 20)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">缺口阈值（%）gap_threshold_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "gap_threshold_pct", 0.002) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ gap_threshold_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">止盈（%）take_profit_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "take_profit_pct", 0.4) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">止损（%）stop_loss_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "stop_loss_pct", 0.35) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "reaction_zone_pro" ? (
                  <div className="rounded-md border border-emerald-500/20 bg-emerald-950/10 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-emerald-200/80">反应区 Pro 防追单与动态方向</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">最大追单距离（%）reaction_zone_pro_max_chase_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_pro_max_chase_pct", 0.0015) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_max_chase_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">VWAP 最大偏离（%）reaction_zone_pro_max_vwap_deviation_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.05}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_pro_max_vwap_deviation_pct", 0.004) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_max_vwap_deviation_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">反向影线比例上限（%）reaction_zone_pro_wick_ratio_max×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          max={100}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_pro_wick_ratio_max", 0.45) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_wick_ratio_max: Math.max(0, Math.min(1, (Number(e.target.value) || 0) / 100)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">动态方向突破阈值（%）reaction_zone_pro_dynamic_bias_break_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_pro_dynamic_bias_break_pct", 0.001) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_dynamic_bias_break_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">动态方向等待时间（分钟）reaction_zone_pro_dynamic_bias_min_minutes</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "reaction_zone_pro_dynamic_bias_min_minutes", 8)))}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_dynamic_bias_min_minutes: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">动态方向量能比 reaction_zone_pro_dynamic_bias_volume_ratio_min</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_pro_dynamic_bias_volume_ratio_min", 1.2)}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_dynamic_bias_volume_ratio_min: Math.max(0, Number(e.target.value) || 0) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">VWAP 方向容差（%）reaction_zone_pro_vwap_direction_tolerance_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "reaction_zone_pro_vwap_direction_tolerance_pct", 0.0005) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ reaction_zone_pro_vwap_direction_tolerance_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "reaction_zone_pro_require_pullback_confirm", false)}
                          onChange={(e) => patchStrategyConfig({ reaction_zone_pro_require_pullback_confirm: e.target.checked })}
                        />
                        <span className="text-slate-300">要求回踩确认</span>
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "reaction_zone_pro_require_vwap_direction", true)}
                          onChange={(e) => patchStrategyConfig({ reaction_zone_pro_require_vwap_direction: e.target.checked })}
                        />
                        <span className="text-slate-300">开仓方向必须顺着 VWAP</span>
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "reaction_zone_pro_neutralize_repaired_opening_bias", true)}
                          onChange={(e) => patchStrategyConfig({ reaction_zone_pro_neutralize_repaired_opening_bias: e.target.checked })}
                        />
                        <span className="text-slate-300">开盘缺口修复后撤销原方向偏见</span>
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "reaction_zone_pro_dynamic_bias_enabled", true)}
                          onChange={(e) => patchStrategyConfig({ reaction_zone_pro_dynamic_bias_enabled: e.target.checked })}
                        />
                        <span className="text-slate-300">启用动态方向修正</span>
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "reaction_zone_pro_dynamic_bias_vwap_confirm", true)}
                          onChange={(e) => patchStrategyConfig({ reaction_zone_pro_dynamic_bias_vwap_confirm: e.target.checked })}
                        />
                        <span className="text-slate-300">动态方向需 VWAP 确认</span>
                      </label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "morning_strangle" ? (
                  <div className="rounded-md border border-indigo-500/20 bg-indigo-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-indigo-200/80">早盘宽跨</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓开始（美东 HH:MM）strangle_entry_start_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          placeholder="09:35"
                          value={strFromSc(strategyConfigParsed, "strangle_entry_start_hhmm_et", "09:35")}
                          onChange={(e) => patchStrategyConfig({ strangle_entry_start_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓结束 strangle_entry_end_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          placeholder="12:00"
                          value={strFromSc(strategyConfigParsed, "strangle_entry_end_hhmm_et", "10:00")}
                          onChange={(e) => patchStrategyConfig({ strangle_entry_end_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">强制平仓 strangle_force_close_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          placeholder="14:00"
                          value={strFromSc(strategyConfigParsed, "strangle_force_close_hhmm_et", "12:00")}
                          onChange={(e) => patchStrategyConfig({ strangle_force_close_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">相对前收最大偏离（%）strangle_range_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_range_pct", 0.003) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_range_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">组合止盈盈亏率（%）strangle_take_profit_return×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_take_profit_return", 1) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_take_profit_return: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">
                          组合止损盈亏率（%）strangle_stop_loss_return×100；0=关闭
                        </span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_stop_loss_return", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({
                              strangle_stop_loss_return: Math.max(0, (Number(e.target.value) || 0) / 100),
                            })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">
                          组合止损冷静期（分钟）strangle_stop_loss_cooldown_minutes；0=关闭
                        </span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_stop_loss_cooldown_minutes", 0)}
                          onChange={(e) =>
                            patchStrategyConfig({
                              strangle_stop_loss_cooldown_minutes: Math.max(0, Math.floor(Number(e.target.value) || 0)),
                            })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">
                          长腿单腿止盈（%）OTM 档数较大；0=沿用旧单腿止盈 strangle_long_leg_take_profit_pct×100
                        </span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_long_leg_take_profit_pct", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({
                              strangle_long_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100),
                            })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">
                          短腿单腿止盈（%）OTM 档数较小；相同档数两腿都按短腿 strangle_short_leg_take_profit_pct×100
                        </span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_short_leg_take_profit_pct", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({
                              strangle_short_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100),
                            })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">
                          单腿止损（%）相对该腿开仓成本；0=关闭 strangle_leg_stop_loss_pct×100
                        </span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_leg_stop_loss_pct", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({
                              strangle_leg_stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100),
                            })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">回测标的价字段 strangle_underlying_field</span>
                        <select
                          className="input-base w-full text-sm"
                          value={strFromSc(strategyConfigParsed, "strangle_underlying_field", "low")}
                          onChange={(e) => patchStrategyConfig({ strangle_underlying_field: e.target.value })}
                        >
                          <option value="open">open</option>
                          <option value="high">high</option>
                          <option value="low">low</option>
                          <option value="close">close</option>
                        </select>
                      </label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "morning_strangle_pro" ? (
                  <div className="rounded-md border border-violet-500/25 bg-violet-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-violet-100/90">早盘宽跨 Pro</div>
                    <p className="text-[10px] leading-snug text-slate-500">
                      Pro 会先等开盘区间形成，再判断偏多/偏空；方向侧使用近腿 OTM，另一侧使用远腿 OTM。
                    </p>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓开始（美东 HH:MM）strangle_entry_start_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          placeholder="09:35"
                          value={strFromSc(strategyConfigParsed, "strangle_entry_start_hhmm_et", "09:35")}
                          onChange={(e) => patchStrategyConfig({ strangle_entry_start_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓结束 strangle_entry_end_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          placeholder="10:00"
                          value={strFromSc(strategyConfigParsed, "strangle_entry_end_hhmm_et", "10:00")}
                          onChange={(e) => patchStrategyConfig({ strangle_entry_end_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">强制平仓 strangle_force_close_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          placeholder="12:00"
                          value={strFromSc(strategyConfigParsed, "strangle_force_close_hhmm_et", "12:00")}
                          onChange={(e) => patchStrategyConfig({ strangle_force_close_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">方向侧近腿 OTM strangle_pro_near_leg_otm_steps</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "strangle_pro_near_leg_otm_steps", 1)))}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_near_leg_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">非方向侧远腿 OTM strangle_pro_far_leg_otm_steps</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "strangle_pro_far_leg_otm_steps", 7)))}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_far_leg_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开盘区间分钟 strangle_pro_opening_range_minutes</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={1}
                          value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "strangle_pro_opening_range_minutes", 5)))}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_opening_range_minutes: Math.max(1, Math.floor(Number(e.target.value) || 5)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开盘区间最大宽度（%）strangle_pro_max_opening_range_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.05}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_max_opening_range_pct", 0.012) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_max_opening_range_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开盘区间最小宽度（%）strangle_pro_min_opening_range_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.05}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_min_opening_range_pct", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_min_opening_range_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">突破缓冲（%）strangle_pro_breakout_buffer_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_breakout_buffer_pct", 0.0002) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_breakout_buffer_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">突破确认 K 数 strangle_pro_breakout_confirm_bars</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "strangle_pro_breakout_confirm_bars", 2)))}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_breakout_confirm_bars: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">假突破收回容差（%）strangle_pro_false_break_reclaim_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_false_break_reclaim_pct", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_false_break_reclaim_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">方向置信度阈值 strangle_pro_direction_confidence_threshold</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.05}
                          min={0}
                          max={1}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_direction_confidence_threshold", 0.6)}
                          onChange={(e) =>
                            patchStrategyConfig({
                              strangle_pro_direction_confidence_threshold: Math.max(0, Math.min(1, Number(e.target.value) || 0)),
                            })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">量能比下限 strangle_pro_volume_ratio_min</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_volume_ratio_min", 1)}
                          onChange={(e) => patchStrategyConfig({ strangle_pro_volume_ratio_min: Math.max(0, Number(e.target.value) || 0) })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">VWAP 最大偏离（%）strangle_pro_vwap_max_deviation_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.05}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_vwap_max_deviation_pct", 0.006) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_vwap_max_deviation_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">过热回看 K 数 strangle_pro_overheat_lookback_bars</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={1}
                          value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "strangle_pro_overheat_lookback_bars", 3)))}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_overheat_lookback_bars: Math.max(1, Math.floor(Number(e.target.value) || 1)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">过热涨跌幅（%）strangle_pro_overheat_move_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.05}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_overheat_move_pct", 0.003) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_overheat_move_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">动态修正等待（分钟）strangle_pro_dynamic_bias_min_minutes</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "strangle_pro_dynamic_bias_min_minutes", 8)))}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_dynamic_bias_min_minutes: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">动态修正突破确认（%）strangle_pro_dynamic_bias_break_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_dynamic_bias_break_pct", 0.001) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_dynamic_bias_break_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">动态修正量能比 strangle_pro_dynamic_bias_volume_ratio_min</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_pro_dynamic_bias_volume_ratio_min", 1.2)}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_pro_dynamic_bias_volume_ratio_min: Math.max(0, Number(e.target.value) || 0) })
                          }
                        />
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "strangle_pro_dynamic_bias_enabled", true)}
                          onChange={(e) => patchStrategyConfig({ strangle_pro_dynamic_bias_enabled: e.target.checked })}
                        />
                        <span className="text-slate-300">启用动态方向修正</span>
                      </label>
                      <label className="flex cursor-pointer items-end gap-2 pb-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "strangle_pro_dynamic_bias_vwap_confirm", true)}
                          onChange={(e) => patchStrategyConfig({ strangle_pro_dynamic_bias_vwap_confirm: e.target.checked })}
                        />
                        <span className="text-slate-300">动态修正要求 VWAP</span>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Pro 判断价位 strangle_pro_underlying_field</span>
                        <select
                          className="input-base w-full text-sm"
                          value={strFromSc(strategyConfigParsed, "strangle_pro_underlying_field", "close")}
                          onChange={(e) => patchStrategyConfig({ strangle_pro_underlying_field: e.target.value })}
                        >
                          <option value="close">close</option>
                          <option value="open">open</option>
                          <option value="high">high</option>
                          <option value="low">low</option>
                        </select>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">近腿止盈（%）strangle_short_leg_take_profit_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={5}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_short_leg_take_profit_pct", 0.6) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_short_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">远腿止盈（%）strangle_long_leg_take_profit_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={5}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_long_leg_take_profit_pct", 1.2) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_long_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">组合止盈盈亏率（%）strangle_take_profit_return×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_take_profit_return", 1) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_take_profit_return: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">组合止损盈亏率（%）strangle_stop_loss_return×100；0=关闭</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_stop_loss_return", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_stop_loss_return: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">组合止损冷静期（分钟）strangle_stop_loss_cooldown_minutes</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "strangle_stop_loss_cooldown_minutes", 0)}
                          onChange={(e) =>
                            patchStrategyConfig({ strangle_stop_loss_cooldown_minutes: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "opening_orb_retest_pro" ? (
                  <div className="rounded-md border border-cyan-500/25 bg-cyan-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-cyan-100/90">ORB 开盘区间回踩突破 Pro</div>
                    <p className="text-[10px] leading-snug text-slate-500">先确认 5 分钟开盘区间突破，再等待回踩突破位；不追第一根突破 K 线。</p>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">开仓开始 orb_retest_entry_start_hhmm_et</span><input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "orb_retest_entry_start_hhmm_et", "09:36")} onChange={(e) => patchStrategyConfig({ orb_retest_entry_start_hhmm_et: e.target.value })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">开仓结束 orb_retest_entry_end_hhmm_et</span><input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "orb_retest_entry_end_hhmm_et", "10:15")} onChange={(e) => patchStrategyConfig({ orb_retest_entry_end_hhmm_et: e.target.value })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">强制平仓 orb_retest_force_close_hhmm_et</span><input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "orb_retest_force_close_hhmm_et", "15:45")} onChange={(e) => patchStrategyConfig({ orb_retest_force_close_hhmm_et: e.target.value })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">开盘区间分钟 orb_retest_opening_range_minutes</span><input className="input-base w-full" type="number" min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "orb_retest_opening_range_minutes", 5)))} onChange={(e) => patchStrategyConfig({ orb_retest_opening_range_minutes: Math.max(1, Math.floor(Number(e.target.value) || 5)) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">突破确认 K 数 orb_retest_breakout_confirm_bars</span><input className="input-base w-full" type="number" min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "orb_retest_breakout_confirm_bars", 2)))} onChange={(e) => patchStrategyConfig({ orb_retest_breakout_confirm_bars: Math.max(1, Math.floor(Number(e.target.value) || 1)) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">回踩容差（%）orb_retest_retest_tolerance_pct</span><input className="input-base w-full" type="number" min={0} step={0.01} value={numFromSc(strategyConfigParsed, "orb_retest_retest_tolerance_pct", 0.0008) * 100} onChange={(e) => patchStrategyConfig({ orb_retest_retest_tolerance_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">量能比下限 orb_retest_volume_ratio_min</span><input className="input-base w-full" type="number" min={0} step={0.1} value={numFromSc(strategyConfigParsed, "orb_retest_volume_ratio_min", 1.2)} onChange={(e) => patchStrategyConfig({ orb_retest_volume_ratio_min: Math.max(0, Number(e.target.value) || 0) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">最大追价距离（%）orb_retest_max_chase_pct</span><input className="input-base w-full" type="number" min={0} step={0.01} value={numFromSc(strategyConfigParsed, "orb_retest_max_chase_pct", 0.0015) * 100} onChange={(e) => patchStrategyConfig({ orb_retest_max_chase_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">Call OTM 步数 orb_retest_call_otm_steps</span><input className="input-base w-full" type="number" min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "orb_retest_call_otm_steps", 0)))} onChange={(e) => patchStrategyConfig({ orb_retest_call_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">Put OTM 步数 orb_retest_put_otm_steps</span><input className="input-base w-full" type="number" min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "orb_retest_put_otm_steps", 0)))} onChange={(e) => patchStrategyConfig({ orb_retest_put_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })} /></label>
                      <label className="space-y-1"><span className="text-[11px] text-slate-500">最长持有（分钟）orb_retest_max_hold_minutes</span><input className="input-base w-full" type="number" min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "orb_retest_max_hold_minutes", 20)))} onChange={(e) => patchStrategyConfig({ orb_retest_max_hold_minutes: Math.max(1, Math.floor(Number(e.target.value) || 1)) })} /></label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "morning_double_strangle" ? (
                  <div className="rounded-md border border-indigo-500/20 bg-indigo-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-indigo-200/80">早盘双宽跨</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓开始（美东 HH:MM）strangle_entry_start_hhmm_et</span>
                        <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "strangle_entry_start_hhmm_et", "09:35")} onChange={(e) => patchStrategyConfig({ strangle_entry_start_hhmm_et: e.target.value })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓结束 strangle_entry_end_hhmm_et</span>
                        <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "strangle_entry_end_hhmm_et", "10:00")} onChange={(e) => patchStrategyConfig({ strangle_entry_end_hhmm_et: e.target.value })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">强制平仓 strangle_force_close_hhmm_et</span>
                        <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "strangle_force_close_hhmm_et", "12:00")} onChange={(e) => patchStrategyConfig({ strangle_force_close_hhmm_et: e.target.value })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">相对前收最大偏离（%）strangle_range_pct×100</span>
                        <input className="input-base w-full" type="number" step={0.01} min={0} value={numFromSc(strategyConfigParsed, "strangle_range_pct", 0.003) * 100} onChange={(e) => patchStrategyConfig({ strangle_range_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Call 长腿 OTM double_strangle_call_long_strikes_otm</span>
                        <input className="input-base w-full" type="number" step={1} min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "double_strangle_call_long_strikes_otm", 2)))} onChange={(e) => patchStrategyConfig({ double_strangle_call_long_strikes_otm: Math.max(1, Math.floor(Number(e.target.value) || 2)) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Call 短腿 OTM double_strangle_call_short_strikes_otm</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "double_strangle_call_short_strikes_otm", 1)))} onChange={(e) => patchStrategyConfig({ double_strangle_call_short_strikes_otm: Math.max(0, Math.floor(Number(e.target.value) || 1)) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Put 长腿 OTM double_strangle_put_long_strikes_otm</span>
                        <input className="input-base w-full" type="number" step={1} min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "double_strangle_put_long_strikes_otm", 2)))} onChange={(e) => patchStrategyConfig({ double_strangle_put_long_strikes_otm: Math.max(1, Math.floor(Number(e.target.value) || 2)) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Put 短腿 OTM double_strangle_put_short_strikes_otm</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "double_strangle_put_short_strikes_otm", 1)))} onChange={(e) => patchStrategyConfig({ double_strangle_put_short_strikes_otm: Math.max(0, Math.floor(Number(e.target.value) || 1)) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Call 长腿止盈（%）</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_call_long_leg_take_profit_pct", 1) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_call_long_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Call 短腿止盈（%）</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_call_short_leg_take_profit_pct", 0.35) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_call_short_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Put 长腿止盈（%）</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_put_long_leg_take_profit_pct", 1) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_put_long_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Put 短腿止盈（%）</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_put_short_leg_take_profit_pct", 0.35) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_put_short_leg_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">单腿止损（%）double_strangle_single_leg_stop_loss_pct×100</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_single_leg_stop_loss_pct", 0.35) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_single_leg_stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">四腿组合止盈（%）double_strangle_combo_take_profit_pct×100</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_combo_take_profit_pct", 0.6) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_combo_take_profit_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">四腿组合止损（%）double_strangle_combo_stop_loss_pct×100</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_combo_stop_loss_pct", 0.3) * 100} onChange={(e) => patchStrategyConfig({ double_strangle_combo_stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">四腿总权利金上限 double_strangle_max_total_debit，0=不限制</span>
                        <input className="input-base w-full" type="number" step={0.01} min={0} value={numFromSc(strategyConfigParsed, "double_strangle_max_total_debit", 0)} onChange={(e) => patchStrategyConfig({ double_strangle_max_total_debit: Math.max(0, Number(e.target.value) || 0) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">回测标的价字段 strangle_underlying_field</span>
                        <select className="input-base w-full text-sm" value={strFromSc(strategyConfigParsed, "strangle_underlying_field", "low")} onChange={(e) => patchStrategyConfig({ strangle_underlying_field: e.target.value })}>
                          <option value="open">open</option>
                          <option value="high">high</option>
                          <option value="low">low</option>
                          <option value="close">close</option>
                        </select>
                      </label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "morning_directional" ? (
                  <div className="rounded-md border border-indigo-500/20 bg-indigo-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-indigo-200/80">早盘方向单（与宽跨共用时间窗）</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓开始 strangle_entry_start_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          value={strFromSc(strategyConfigParsed, "strangle_entry_start_hhmm_et", "09:35")}
                          onChange={(e) => patchStrategyConfig({ strangle_entry_start_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓结束 strangle_entry_end_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          value={strFromSc(strategyConfigParsed, "strangle_entry_end_hhmm_et", "10:00")}
                          onChange={(e) => patchStrategyConfig({ strangle_entry_end_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">强制平仓 strangle_force_close_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          value={strFromSc(strategyConfigParsed, "strangle_force_close_hhmm_et", "12:00")}
                          onChange={(e) => patchStrategyConfig({ strangle_force_close_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">标的价字段 strangle_underlying_field</span>
                        <select
                          className="input-base w-full text-sm"
                          value={strFromSc(strategyConfigParsed, "strangle_underlying_field", "low")}
                          onChange={(e) => patchStrategyConfig({ strangle_underlying_field: e.target.value })}
                        >
                          <option value="open">open</option>
                          <option value="high">high</option>
                          <option value="low">low</option>
                          <option value="close">close</option>
                        </select>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">下跌阈值（%）directional_down_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "directional_down_pct", 0.01) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ directional_down_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">上涨阈值（%）directional_up_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "directional_up_pct", 0.01) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ directional_up_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1 sm:col-span-2">
                        <span className="text-[11px] text-slate-500">单腿止盈盈亏率（%）directional_take_profit_return×100</span>
                        <input
                          className="input-base w-full max-w-xs"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "directional_take_profit_return", 1) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ directional_take_profit_return: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1 sm:col-span-2">
                        <span className="text-[11px] text-slate-500">单腿止损（%）directional_stop_loss_pct×100，0 关闭</span>
                        <input
                          className="input-base w-full max-w-xs"
                          type="number"
                          step={1}
                          min={0}
                          max={95}
                          value={numFromSc(strategyConfigParsed, "directional_stop_loss_pct", 0) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ directional_stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                    </div>
                  </div>
                ) : null}

                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "gamma_scalping" ? (
                  <div className="rounded-md border border-indigo-500/20 bg-indigo-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-indigo-200/80">Gamma 剥头皮</div>
                    <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓开始 gamma_entry_start_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          value={strFromSc(strategyConfigParsed, "gamma_entry_start_hhmm_et", "09:30")}
                          onChange={(e) => patchStrategyConfig({ gamma_entry_start_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">开仓结束 gamma_entry_end_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          value={strFromSc(strategyConfigParsed, "gamma_entry_end_hhmm_et", "10:00")}
                          onChange={(e) => patchStrategyConfig({ gamma_entry_end_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">强制平仓 gamma_force_close_hhmm_et</span>
                        <input
                          className="input-base w-full font-mono text-xs"
                          value={strFromSc(strategyConfigParsed, "gamma_force_close_hhmm_et", "14:00")}
                          onChange={(e) => patchStrategyConfig({ gamma_force_close_hhmm_et: e.target.value })}
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">最长持有（分钟）gamma_max_hold_minutes</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={1}
                          value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "gamma_max_hold_minutes", 15)))}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_max_hold_minutes: Math.max(1, Math.floor(Number(e.target.value) || 15)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">硬止损（%）gamma_hard_stop_loss_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "gamma_hard_stop_loss_pct", 0.3) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_hard_stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">止盈下限（%）gamma_take_profit_min_return×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "gamma_take_profit_min_return", 0.5) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_take_profit_min_return: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">止盈上限（%）gamma_take_profit_max_return×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "gamma_take_profit_max_return", 1) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_take_profit_max_return: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Call OTM 步数 gamma_call_otm_steps</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "gamma_call_otm_steps", 1)))}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_call_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">Put OTM 步数 gamma_put_otm_steps</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={1}
                          min={0}
                          value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "gamma_put_otm_steps", 1)))}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_put_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })
                          }
                        />
                      </label>
                      <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "gamma_require_breakout_prev_day", true)}
                          onChange={(e) => patchStrategyConfig({ gamma_require_breakout_prev_day: e.target.checked })}
                        />
                        <span className="text-slate-300">要求突破昨高/低 gamma_require_breakout_prev_day</span>
                      </label>
                      <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "gamma_require_vix_rising", true)}
                          onChange={(e) => patchStrategyConfig({ gamma_require_vix_rising: e.target.checked })}
                        />
                        <span className="text-slate-300">要求 VIX 上行 gamma_require_vix_rising</span>
                      </label>
                      <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "gamma_enable_vwap_reversion", true)}
                          onChange={(e) => patchStrategyConfig({ gamma_enable_vwap_reversion: e.target.checked })}
                        />
                        <span className="text-slate-300">启用 VWAP 回归 gamma_enable_vwap_reversion</span>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">VWAP 偏离阈值（%）gamma_vwap_deviation_pct×100</span>
                        <input
                          className="input-base w-full"
                          type="number"
                          step={0.01}
                          min={0}
                          value={numFromSc(strategyConfigParsed, "gamma_vwap_deviation_pct", 0.003) * 100}
                          onChange={(e) =>
                            patchStrategyConfig({ gamma_vwap_deviation_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })
                          }
                        />
                      </label>
                      <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                        <input
                          type="checkbox"
                          className="h-4 w-4 rounded border-slate-600"
                          checked={boolFromSc(strategyConfigParsed, "gamma_require_leader_confirmation", true)}
                          onChange={(e) => patchStrategyConfig({ gamma_require_leader_confirmation: e.target.checked })}
                        />
                        <span className="text-slate-300">要求龙头确认 gamma_require_leader_confirmation</span>
                      </label>
                    </div>
                  </div>
                ) : null}
                {strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone") === "gamma_pro" ? (
                  <div className="rounded-md border border-indigo-500/20 bg-indigo-950/15 p-2 space-y-2">
                    <div className="text-[11px] font-medium text-indigo-200/80">Gamma Pro</div>
                    <p className="text-[10px] leading-snug text-slate-500">参数分三组，可点击标题折叠。</p>
                    <details className="rounded border border-indigo-500/20 bg-slate-950/30 px-2 py-1" open>
                      <summary className="cursor-pointer select-none text-[11px] font-medium text-indigo-100/90">入场信号与时间窗</summary>
                      <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">开仓开始 gamma_pro_entry_start_hhmm_et</span>
                          <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "gamma_pro_entry_start_hhmm_et", "10:00")} onChange={(e) => patchStrategyConfig({ gamma_pro_entry_start_hhmm_et: e.target.value })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">开仓结束 gamma_pro_entry_end_hhmm_et</span>
                          <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "gamma_pro_entry_end_hhmm_et", "15:30")} onChange={(e) => patchStrategyConfig({ gamma_pro_entry_end_hhmm_et: e.target.value })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">午间暂停开始 gamma_pro_midday_skip_start_hhmm_et</span>
                          <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "gamma_pro_midday_skip_start_hhmm_et", "12:00")} onChange={(e) => patchStrategyConfig({ gamma_pro_midday_skip_start_hhmm_et: e.target.value })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">午间暂停结束 gamma_pro_midday_skip_end_hhmm_et</span>
                          <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "gamma_pro_midday_skip_end_hhmm_et", "13:00")} onChange={(e) => patchStrategyConfig({ gamma_pro_midday_skip_end_hhmm_et: e.target.value })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">午后信号开始 gamma_pro_afternoon_start_hhmm_et</span>
                          <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "gamma_pro_afternoon_start_hhmm_et", "13:30")} onChange={(e) => patchStrategyConfig({ gamma_pro_afternoon_start_hhmm_et: e.target.value })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">Call OTM 步数 gamma_pro_call_otm_steps</span>
                          <input className="input-base w-full" type="number" step={1} min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "gamma_pro_call_otm_steps", 1)))} onChange={(e) => patchStrategyConfig({ gamma_pro_call_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">Put OTM 步数 gamma_pro_put_otm_steps</span>
                          <input className="input-base w-full" type="number" step={1} min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "gamma_pro_put_otm_steps", 1)))} onChange={(e) => patchStrategyConfig({ gamma_pro_put_otm_steps: Math.max(0, Math.floor(Number(e.target.value) || 0)) })} />
                        </label>
                        <label className="space-y-1 sm:col-span-2">
                          <span className="text-[11px] text-slate-500">VWAP 回踩容差（%）gamma_pro_vwap_pullback_pct×100</span>
                          <input className="input-base w-full" type="number" step={0.01} min={0} value={numFromSc(strategyConfigParsed, "gamma_pro_vwap_pullback_pct", 0.0015) * 100} onChange={(e) => patchStrategyConfig({ gamma_pro_vwap_pullback_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">突破确认 K 数 gamma_pro_breakout_confirm_bars</span>
                          <input className="input-base w-full" type="number" step={1} min={0} value={Math.max(0, Math.floor(numFromSc(strategyConfigParsed, "gamma_pro_breakout_confirm_bars", 2)))} onChange={(e) => patchStrategyConfig({ gamma_pro_breakout_confirm_bars: Math.max(0, Math.floor(Number(e.target.value) || 0)) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">VWAP 最大偏离（%）gamma_pro_vwap_max_deviation_pct×100</span>
                          <input className="input-base w-full" type="number" step={0.05} min={0} value={numFromSc(strategyConfigParsed, "gamma_pro_vwap_max_deviation_pct", 0.006) * 100} onChange={(e) => patchStrategyConfig({ gamma_pro_vwap_max_deviation_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">过热回看 K 数 gamma_pro_overheat_lookback_bars</span>
                          <input className="input-base w-full" type="number" step={1} min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "gamma_pro_overheat_lookback_bars", 3)))} onChange={(e) => patchStrategyConfig({ gamma_pro_overheat_lookback_bars: Math.max(1, Math.floor(Number(e.target.value) || 1)) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">过热涨跌幅（%）gamma_pro_overheat_move_pct×100</span>
                          <input className="input-base w-full" type="number" step={0.05} min={0} value={numFromSc(strategyConfigParsed, "gamma_pro_overheat_move_pct", 0.003) * 100} onChange={(e) => patchStrategyConfig({ gamma_pro_overheat_move_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                        </label>
                        <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                          <input type="checkbox" className="h-4 w-4 rounded border-slate-600" checked={boolFromSc(strategyConfigParsed, "gamma_pro_enable_false_breakout_reversal", true)} onChange={(e) => patchStrategyConfig({ gamma_pro_enable_false_breakout_reversal: e.target.checked })} />
                          <span className="text-slate-300">启用假突破反向 gamma_pro_enable_false_breakout_reversal</span>
                        </label>
                      </div>
                    </details>
                    <details className="rounded border border-indigo-500/20 bg-slate-950/30 px-2 py-1" open>
                      <summary className="cursor-pointer select-none text-[11px] font-medium text-indigo-100/90">风控出场</summary>
                      <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">强制平仓 gamma_pro_force_close_hhmm_et</span>
                          <input className="input-base w-full font-mono text-xs" value={strFromSc(strategyConfigParsed, "gamma_pro_force_close_hhmm_et", "15:45")} onChange={(e) => patchStrategyConfig({ gamma_pro_force_close_hhmm_et: e.target.value })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">最长持有（分钟）gamma_pro_max_hold_minutes</span>
                          <input className="input-base w-full" type="number" step={1} min={1} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "gamma_pro_max_hold_minutes", 45)))} onChange={(e) => patchStrategyConfig({ gamma_pro_max_hold_minutes: Math.max(1, Math.floor(Number(e.target.value) || 45)) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">硬止损（%）gamma_pro_hard_stop_loss_pct×100</span>
                          <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "gamma_pro_hard_stop_loss_pct", 0.3) * 100} onChange={(e) => patchStrategyConfig({ gamma_pro_hard_stop_loss_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">止盈阈值（%）gamma_pro_take_profit_return×100</span>
                          <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "gamma_pro_take_profit_return", 0.6) * 100} onChange={(e) => patchStrategyConfig({ gamma_pro_take_profit_return: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                        </label>
                      </div>
                    </details>
                    <details className="rounded border border-indigo-500/20 bg-slate-950/30 px-2 py-1">
                      <summary className="cursor-pointer select-none text-[11px] font-medium text-indigo-100/90">过滤与确认</summary>
                      <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <label className="flex cursor-pointer items-center gap-2 sm:col-span-2">
                          <input type="checkbox" className="h-4 w-4 rounded border-slate-600" checked={boolFromSc(strategyConfigParsed, "gamma_pro_require_leader_confirmation", true)} onChange={(e) => patchStrategyConfig({ gamma_pro_require_leader_confirmation: e.target.checked })} />
                          <span className="text-slate-300">要求龙头确认 gamma_pro_require_leader_confirmation</span>
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">成交量回看 volume_lookback_bars</span>
                          <input className="input-base w-full" type="number" step={1} min={2} value={Math.max(2, Math.floor(numFromSc(strategyConfigParsed, "volume_lookback_bars", 20)))} onChange={(e) => patchStrategyConfig({ volume_lookback_bars: Math.max(2, Math.floor(Number(e.target.value) || 20)) })} />
                        </label>
                        <label className="space-y-1">
                          <span className="text-[11px] text-slate-500">突增倍数 volume_spike_multiplier</span>
                          <input className="input-base w-full" type="number" step={0.1} min={0.5} value={numFromSc(strategyConfigParsed, "volume_spike_multiplier", 2)} onChange={(e) => patchStrategyConfig({ volume_spike_multiplier: Math.max(0.1, Number(e.target.value) || 2) })} />
                        </label>
                      </div>
                    </details>
                  </div>
                ) : null}
                {["reaction_zone_pro", "morning_strangle_pro", "gamma_pro", "opening_orb_retest_pro", "multi_strategy"].includes(
                  strFromSc(strategyConfigParsed, "strategy_variant", "reaction_zone"),
                ) ? (
                  <details className="rounded border border-emerald-500/20 bg-slate-950/30 px-2 py-1" open>
                    <summary className="cursor-pointer select-none text-[11px] font-medium text-emerald-100/90">Pro 共用平仓保护</summary>
                    <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label className="flex cursor-pointer items-center gap-2">
                        <input type="checkbox" className="h-4 w-4 rounded border-slate-600" checked={boolFromSc(strategyConfigParsed, "pro_strategy_invalidation_enabled", true)} onChange={(e) => patchStrategyConfig({ pro_strategy_invalidation_enabled: e.target.checked })} />
                        <span className="text-slate-300">启用策略失效退出</span>
                      </label>
                      <label className="flex cursor-pointer items-center gap-2">
                        <input type="checkbox" className="h-4 w-4 rounded border-slate-600" checked={boolFromSc(strategyConfigParsed, "pro_trailing_profit_enabled", true)} onChange={(e) => patchStrategyConfig({ pro_trailing_profit_enabled: e.target.checked })} />
                        <span className="text-slate-300">启用浮盈回撤保护</span>
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">失效确认 K 数 pro_strategy_invalidation_confirm_bars</span>
                        <input className="input-base w-full" type="number" step={1} min={1} max={10} value={Math.max(1, Math.floor(numFromSc(strategyConfigParsed, "pro_strategy_invalidation_confirm_bars", 2)))} onChange={(e) => patchStrategyConfig({ pro_strategy_invalidation_confirm_bars: Math.max(1, Math.floor(Number(e.target.value) || 2)) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">VWAP 失效容差（%）pro_strategy_invalidation_vwap_tolerance_pct×100</span>
                        <input className="input-base w-full" type="number" step={0.01} min={0} value={numFromSc(strategyConfigParsed, "pro_strategy_invalidation_vwap_tolerance_pct", 0.0005) * 100} onChange={(e) => patchStrategyConfig({ pro_strategy_invalidation_vwap_tolerance_pct: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">回撤保护启动收益（%）pro_trailing_activation_return×100</span>
                        <input className="input-base w-full" type="number" step={1} min={0} value={numFromSc(strategyConfigParsed, "pro_trailing_activation_return", 0.2) * 100} onChange={(e) => patchStrategyConfig({ pro_trailing_activation_return: Math.max(0, (Number(e.target.value) || 0) / 100) })} />
                      </label>
                      <label className="space-y-1">
                        <span className="text-[11px] text-slate-500">最高浮盈允许回撤（%）pro_trailing_drawdown_ratio×100</span>
                        <input className="input-base w-full" type="number" step={1} min={0} max={100} value={numFromSc(strategyConfigParsed, "pro_trailing_drawdown_ratio", 0.3) * 100} onChange={(e) => patchStrategyConfig({ pro_trailing_drawdown_ratio: Math.max(0, Math.min(1, (Number(e.target.value) || 0) / 100)) })} />
                      </label>
                    </div>
                  </details>
                ) : null}
              </>
            )}
          </div>
        </details>
        <StrategyConfigJsonTextarea value={strategyJson} onChange={setStrategyJson} minHeightClass="min-h-[140px]" />
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="btn-primary text-sm disabled:opacity-40"
            disabled={opLoading || pinSaving || !!jsonInlineErr}
            onClick={() => void saveConfig()}
          >
            {pinSaving ? "固定中…" : "确定并固定（写入 live_worker_config）"}
          </button>
          <span className="text-[11px] text-slate-500">
            注意：仅在点击“确定并固定”后才会落盘；否则切换页面/重新加载会回到文件中的旧值。
          </span>
        </div>
        {jsonInlineErr ? <div className="text-[11px] text-rose-300">{jsonInlineErr}</div> : null}
      </div>
      </>
      ) : null}

      {workspaceTab === "diagnostics" ? (
      <>
      <details
        className="rounded-lg border border-emerald-500/20 bg-slate-950/40 px-3 py-2"
        onToggle={(e) => setDecisionLogOpen(e.currentTarget.open)}
      >
        <summary className="cursor-pointer select-none text-sm text-slate-300">
          实盘决策日志（最近 20 条）· 来自 Worker 写入的 JSONL
        </summary>
        <div className="mt-2 space-y-2 text-xs">
          <p className="text-[11px] leading-relaxed text-slate-500">
            展开后每 30 秒自动刷新。可查看策略日志里的{" "}
            <span className="font-mono text-slate-400">skip_strangle_range</span>、
            <span className="font-mono text-slate-400">skip_strangle_entry_window</span>、
            <span className="font-mono text-slate-400">enter_strangle</span>，以及{" "}
            <span className="font-mono text-slate-400">entry</span> 下单是否 <span className="font-mono text-slate-400">ok</span>。
          </p>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="btn-secondary text-sm" disabled={decisionTailLoading} onClick={() => void fetchDecisionTail()}>
              {decisionTailLoading ? "加载中…" : "立即刷新"}
            </button>
            {decisionTail?.path ? (
              <span className="max-w-xl truncate font-mono text-[10px] text-slate-600" title={decisionTail.path}>
                {decisionTail.path}
              </span>
            ) : null}
          </div>
          {decisionTailErr ? <div className="text-[11px] text-rose-300">{decisionTailErr}</div> : null}
          {decisionLogOpen && !decisionTailLoading && !decisionTailErr && !(decisionTail?.items || []).length ? (
            <p className="text-[11px] text-slate-500">
              尚无记录：请确认 API 与 Worker 已更新到含决策日志的版本并已重启；若 API 读的 <span className="font-mono">{dataDirLabel}/</span>{" "}
              与 Worker 写入目录不是同一项目根，也会一直为空。展开后等待至多约 2 分钟（noop 心跳）或重启 Worker 后应至少出现{" "}
              <span className="font-mono">worker_started</span>。
            </p>
          ) : null}
          <div className="max-h-72 space-y-2 overflow-y-auto rounded border border-slate-800 bg-slate-950/60 p-2">
            {[...(decisionTail?.items || [])].reverse().map((row, idx) => (
              <div key={`${row.at || ""}-${row.bar_utc || ""}-${idx}`} className="border-b border-slate-800/80 pb-2 last:border-0 last:pb-0">
                <div className="flex flex-wrap items-baseline justify-between gap-1">
                  <span className="font-mono text-[10px] text-slate-500">{row.bar_naive_wall || row.bar_utc || row.at || "?"}</span>
                  <span
                    className={
                      liveWorkerActionLabel(row).includes("失败")
                        ? "text-rose-300"
                        : liveWorkerActionLabel(row) === "entry"
                          ? "text-emerald-300"
                          : liveWorkerActionLabel(row) === "hold"
                            ? "text-slate-400"
                            : "text-slate-300"
                    }
                  >
                    {liveWorkerActionLabel(row)}
                  </span>
                </div>
                <div className="mt-0.5 text-[11px] text-slate-200">{liveWorkerDecisionPrimaryLine(row)}</div>
                {row.action && typeof row.action === "object" && row.action.ok === false && row.action.detail != null ? (
                  <pre className="mt-1 max-h-24 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] text-amber-200/90">
                    {(() => {
                      try {
                        return JSON.stringify(row.action.detail).slice(0, 500);
                      } catch {
                        return String(row.action.detail);
                      }
                    })()}
                  </pre>
                ) : null}
              </div>
            ))}
          </div>
          <details className="rounded border border-slate-800 bg-slate-950/40 px-2 py-2">
            <summary className="cursor-pointer text-[11px] text-slate-300">
              历史决策归档（按美东交易日保存，不受尾日志截断影响）
            </summary>
            <div className="mt-2 space-y-2">
              <div className="flex flex-wrap items-center gap-2">
                <select
                  className="input-base h-8 min-w-[150px] text-xs"
                  value={decisionArchiveDate}
                  onChange={(e) => {
                    const next = e.target.value;
                    setDecisionArchiveDate(next);
                    void fetchDecisionArchive(next || undefined);
                  }}
                >
                  <option value="">最新归档</option>
                  {(decisionArchive?.available_dates || []).map((day) => (
                    <option key={day} value={day}>{day}</option>
                  ))}
                </select>
                <button type="button" className="btn-secondary text-xs" disabled={decisionArchiveLoading} onClick={() => void fetchDecisionArchive(decisionArchiveDate || undefined)}>
                  {decisionArchiveLoading ? "加载中…" : "刷新归档"}
                </button>
                {decisionArchive?.path ? (
                  <span className="max-w-xl truncate font-mono text-[10px] text-slate-600" title={decisionArchive.path}>
                    {decisionArchive.path}
                  </span>
                ) : null}
              </div>
              {decisionArchiveErr ? <div className="text-[11px] text-rose-300">{decisionArchiveErr}</div> : null}
              {!decisionArchiveLoading && !decisionArchiveErr && !(decisionArchive?.items || []).length ? (
                <div className="text-[11px] text-slate-500">暂无该交易日归档；新版本 Worker 重启后会自动补齐仍在尾日志中的记录。</div>
              ) : null}
              <div className="max-h-80 space-y-2 overflow-y-auto rounded border border-slate-800 bg-slate-950/60 p-2">
                {[...(decisionArchive?.items || [])].reverse().map((row, idx) => (
                  <div key={`${row.decision_id || row.at || ""}-${idx}`} className="border-b border-slate-800/80 pb-2 last:border-0 last:pb-0">
                    <div className="flex flex-wrap items-baseline justify-between gap-1">
                      <span className="font-mono text-[10px] text-slate-500">{row.bar_naive_wall || row.bar_utc || row.at || "?"}</span>
                      <span className="text-[10px] text-slate-400">{row.session_date || decisionArchive?.archive_date || ""}</span>
                    </div>
                    <div className="mt-0.5 text-[11px] text-slate-200">{liveWorkerActionLabel(row)} · {liveWorkerDecisionPrimaryLine(row)}</div>
                  </div>
                ))}
              </div>
            </div>
          </details>
        </div>
      </details>

      {qRuntime ? (
        <details className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2">
          <summary className="cursor-pointer text-xs text-slate-400">调试：原始 setup 状态 JSON · {qRuntimeLabel}</summary>
          <pre className="mt-2 max-h-48 overflow-auto text-[11px] text-slate-500">{JSON.stringify(qRuntime, null, 2)}</pre>
        </details>
      ) : null}

      {cfgLoading ? <p className="text-xs text-slate-500">正在加载配置文件…</p> : null}
      </>
      ) : null}
    </div>
  );
}
