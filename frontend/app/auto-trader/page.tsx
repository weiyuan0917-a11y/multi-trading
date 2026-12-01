"use client";

import Link from "next/link";
import dynamic from "next/dynamic";
import { useEffect, useRef, useState } from "react";
import { RefreshCw, X } from "lucide-react";
import { localAgentGet as apiGet, localAgentPost as apiPost, localAgentWebSocketUrl } from "@/lib/local-agent-api";
import { FALLBACK_STRATEGY_CATALOG, type StrategyCatalogItem } from "@/lib/backtest-strategy-catalog";
import { PageShell } from "@/components/ui/page-shell";
import { buildSwrOptions, SWR_INTERVALS } from "@/lib/swr-config";
import useSWR from "swr";

const ReactECharts = dynamic(() => import("echarts-for-react"), { ssr: false });

type AutoConfig = {
  enabled: boolean;
  auto_execute: boolean;
  pair_mode_allow_auto_execute?: boolean;
  dry_run_mode?: boolean;
  active_template?: string;
  signal_relaxed_mode?: boolean;
  auto_prune_invalid_symbols?: boolean;
  observer_mode_enabled?: boolean;
  observer_no_signal_rounds?: number;
  auto_sell_enabled?: boolean;
  position_management?: {
    enabled?: boolean;
    allow_import?: boolean;
    mode?: string;
    execution_enabled?: boolean;
    replay_enabled?: boolean;
    default_profile?: string;
    require_manual_confirm?: boolean;
    block_new_entries_same_symbol?: boolean;
    max_imported_positions?: number;
    max_imported_notional?: number;
  };
  sell_full_position?: boolean;
  sell_order_quantity?: number;
  sell_strategy_scope?: "original_or_risk_exit" | "current_best_strategy";
  same_symbol_max_sells_per_day?: number;
  same_symbol_cooldown_minutes?: number;
  same_symbol_max_trades_per_day?: number;
  avoid_add_to_existing_position?: boolean;
  market: "us" | "hk" | "cn";
  enabled_markets?: Array<"us" | "hk" | "cn">;
  market_configs?: Partial<Record<"us" | "hk" | "cn", Partial<{
    interval_seconds: number;
    top_n: number;
    kline: AutoConfig["kline"];
    order_quantity: number;
    auto_execute: boolean;
  }>>>;
  pair_mode: boolean;
  interval_seconds: number;
  top_n: number;
  kline: "1m" | "5m" | "10m" | "30m" | "1h" | "2h" | "4h" | "1d";
  backtest_days: number;
  signal_bars_days: number;
  order_quantity: number;
  entry_rule?: "strategy_cross" | "breakout" | "mean_reversion" | "analog_forecast" | "fundamental_auto";
  analog_forecast?: {
    history_days?: number;
    observation_minutes?: number;
    forecast_horizons_minutes?: number[];
    top_k?: number;
    min_candidate_days?: number;
    min_prob_up?: number;
    min_analog_agreement?: number;
    min_expected_return_bps?: number;
    session_mode?: "rth" | "all";
    min_distance_score?: number;
    min_effective_sample_size?: number;
    require_horizon_agreement?: boolean;
    signal_mode?: "strict" | "score";
    min_signal_score?: number;
    use_vwap_filter?: boolean;
  };
  fundamental_auto_max_age_minutes?: number;
  fundamental_auto_growth_threshold?: number;
  fundamental_auto_value_threshold?: number;
  breakout_lookback_bars?: number;
  breakout_volume_ratio?: number;
  mean_reversion_rsi_threshold?: number;
  mean_reversion_deviation_pct?: number;
  exit_rules?: string[];
  rule_priority?: string[];
  hard_stop_pct?: number;
  take_profit_pct?: number;
  time_stop_hours?: number;
  sizer?: {
    type?: "fixed" | "risk_percent" | "volatility";
    quantity?: number;
    risk_pct?: number;
    target_vol_pct?: number;
  };
  cost_model?: {
    commission_bps?: number;
    slippage_bps?: number;
  };
  max_daily_trades: number;
  max_position_value: number;
  max_total_exposure: number;
  min_cash_ratio: number;
  same_direction_max_new_orders_per_scan?: number;
  max_concurrent_long_positions?: number;
  ml_filter_enabled?: boolean;
  ml_model_type?: "logreg" | "random_forest" | "gbdt";
  ml_threshold?: number;
  ml_horizon_days?: number;
  ml_train_ratio?: number;
  ml_walk_forward_windows?: number;
  ml_filter_cache_minutes?: number;
  research_allocation_enabled?: boolean;
  research_allocation_max_age_minutes?: number;
  research_allocation_snapshot_id?: string;
  research_allocation_notional_scale?: number;
  /** 将策略参数矩阵结果中 matrix_score 前 3 名变体（含 strategy_params）并入扫描评分 */
  merge_strategy_matrix_top3?: boolean;
  merge_strategy_matrix_top3_snapshot_id?: string;
  strategies: string[];
  /** 各策略参与评分/回测时使用的参数（与后端 cfg.strategy_params_map 一致） */
  strategy_params_map?: Record<string, Record<string, unknown>>;
  pair_pool: {
    us: Record<string, string>;
    hk: Record<string, string>;
    cn: Record<string, string>;
  };
  universe: {
    us: string[];
    hk: string[];
    cn: string[];
  };
};

type SignalItem = {
  signal_id: string;
  status: string;
  symbol: string;
  action: string;
  quantity: number;
  requested_quantity?: number;
  filled_quantity?: number;
  avg_fill_price?: number;
  order_id?: string;
  order_status?: string;
  error?: string;
  manual_resolution?: string;
  manual_resolution_note?: string;
  risk_quantity_adjustment?: any;
  suggested_price?: number;
  strategy?: string;
  strategy_label?: string;
  strategy_params?: Record<string, unknown>;
  strategy_score?: number;
  created_at: string;
  expires_at: string;
  auto_executed?: boolean;
  execution_result?: any;
  reason?: string;
  trace?: any;
};

const isActionablePendingSignal = (signal: SignalItem): boolean => {
  if (String(signal.status || "").toLowerCase() !== "pending") return false;
  if (!signal.expires_at) return true;
  const expiry = Date.parse(signal.expires_at);
  return !Number.isFinite(expiry) || expiry >= Date.now();
};

type TemplateItem = {
  name: "trend" | "mean_reversion" | "defensive";
  label: string;
  description?: string;
  config?: Partial<AutoConfig>;
};

type ConfigBackupItem = {
  id: string;
  created_at: string;
  reason?: string;
  active_template?: string;
  market?: string;
  kline?: string;
};

type StrategyOption = {
  name: string;
  label?: string;
  description?: string;
  category?: string;
  risk_level?: string;
  default_params?: Record<string, any>;
};

type AutoMarket = "us" | "hk" | "cn";
const AUTO_MARKET_NAMES: Record<AutoMarket, string> = { us: "美股", hk: "港股", cn: "A股" };

type NoSignalExample = {
  symbol?: string;
  reason?: string;
  reason_label?: string;
  entry_rule?: string;
  strategy?: string;
  strategy_label?: string;
  strategy_score?: number;
  bar_count?: number;
  required_bars?: number;
  kline?: string;
  last_bar_time?: string;
  last_close?: number;
  current_signal?: string;
  previous_signal?: string | null;
  relaxed_mode?: boolean;
  prev_high?: number;
  volume_ratio?: number;
  volume_ratio_threshold?: number;
  rsi14?: number;
  rsi_threshold?: number;
  deviation_pct?: number;
  deviation_threshold?: number;
};

type NoSignalDiagnostics = {
  buy_no_signal_count?: number;
  total_no_signal_count?: number;
  top_reason?: string;
  top_reason_label?: string;
  reason_counts?: Record<string, number>;
  entry_rule_counts?: Record<string, number>;
  strategy_signal_counts?: Record<string, number>;
  strict_cross_waiting_count?: number;
  latest_bar_count?: number;
  examples?: NoSignalExample[];
  suggestions?: string[];
};

type ScanDiagnostics = {
  scan_time?: string | null;
  /** Worker 最近一次完整扫描写入 last_scan_summary 的时间；与 decision_log 同源 */
  worker_last_scan_summary_at?: string | null;
  strong_count?: number;
  score_error?: number;
  no_signal?: number;
  ml_filter?: number;
  duplicate_guard?: number;
  last_manual_scan_error?: string | null;
  worker_updated_at?: string | null;
  /** Worker 内定时调度线程状态（与手动触发扫描区分） */
  scheduler_scan_in_progress?: boolean;
  scheduler_scan_started_at?: string | null;
  scheduler_scan_finished_at?: string | null;
  scheduler_last_error?: string | null;
  score_error_examples?: Array<{ symbol?: string; side?: string; reason?: string }>;
  invalid_symbol_errors?: string[];
  /** /auto-trader/strong-stocks 与 Worker 摘要对齐用 */
  worker_scan_round_market?: string | null;
  requested_market?: string | null;
  worker_market_mismatch?: boolean;
  strong_symbols_suffix_filtered?: number;
  no_signal_diagnostics?: NoSignalDiagnostics;
  enabled_markets?: AutoMarket[];
  market_summaries?: Record<string, any>;
};

type ApiHealthSnapshot = {
  window_minutes: number;
  total: number;
  errors: number;
  error_rate_pct: number;
  p95_ms: number;
  connection_errors: number;
  markets?: Record<
    string,
    {
      total: number;
      errors: number;
      error_rate_pct: number;
      p95_ms: number;
      connection_errors: number;
    }
  >;
};

type RestartEventItem = {
  ts?: string;
  event?: string;
  reason_code?: string;
  message?: string;
  fail_count?: number;
  pid_before?: number;
  pid_after?: number;
  unknown_pids?: number[];
  error?: string;
};

type RestartEventsResult = {
  count?: number;
  limit?: number;
  items?: RestartEventItem[];
};

type AutoTraderSafetyCheck = {
  id?: string;
  ok?: boolean;
  severity?: "danger" | "warn" | "info" | string;
  message?: string;
  count?: number;
  symbols?: string[];
  archive_path?: string;
  account_id?: string | null;
  broker_provider?: string | null;
  error?: string | null;
};

type AutoTraderSafety = {
  ok?: boolean;
  can_start_worker?: boolean;
  can_manual_scan?: boolean;
  level?: "ok" | "warn" | "danger" | string;
  checks?: AutoTraderSafetyCheck[];
  account?: {
    owner_id?: string | null;
    account_id?: string | null;
    broker_provider?: string | null;
    account_connected?: boolean;
    quote_ready?: boolean;
    trade_ready?: boolean;
    status?: string | null;
    manual_disconnected?: boolean;
    last_error?: string | null;
  };
  legacy_unscoped_signals?: {
    count?: number;
    pending_count?: number;
    executed_count?: number;
    failed_count?: number;
    latest_at?: string | null;
    symbols?: string[];
    archive_path?: string;
    persist_path?: string;
    archive_available?: boolean;
  };
  autostart_on_api_boot?: boolean;
  auto_execute?: boolean;
  auto_sell_enabled?: boolean;
  dry_run_mode?: boolean;
};

type RestoredOpenPositionItem = {
  symbol?: string;
  quantity?: number;
  current_price?: number;
  cost_price?: number;
  opened_at?: string | null;
  last_buy_signal_id?: string | null;
  last_buy_order_id?: string | null;
  strategy?: string | null;
  strategy_label?: string | null;
  strategy_score?: number | null;
  owner_id?: string | null;
  account_id?: string | null;
  broker_provider?: string | null;
};

type RestoredOpenPositionsMeta = {
  restored?: boolean;
  source?: string | null;
  count?: number;
  saved_at?: string | null;
  reason?: string | null;
  owner_id?: string | null;
  account_id?: string | null;
  broker_provider?: string | null;
  snapshot_account_id?: string | null;
  snapshot_broker_provider?: string | null;
};

const AUTO_TRADER_UI_CACHE_KEY = "lp_auto_trader_ui_cache_v1";
const AUTO_TRADER_L3_TOKEN_SESSION_KEY = "lp_auto_trader_l3_confirmation_token_v1";

type AutoTraderUiCache = {
  liveStrongStocks?: any[];
  scanDiagnostics?: ScanDiagnostics | null;
};

function readAutoTraderUiCache(): AutoTraderUiCache | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(AUTO_TRADER_UI_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as AutoTraderUiCache) : null;
  } catch {
    return null;
  }
}

function writeAutoTraderUiCache(cache: AutoTraderUiCache): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(AUTO_TRADER_UI_CACHE_KEY, JSON.stringify(cache));
  } catch {
    // ignore cache write errors
  }
}

function readL3ConfirmationTokenSession(): string {
  if (typeof window === "undefined") return "";
  try {
    return window.sessionStorage.getItem(AUTO_TRADER_L3_TOKEN_SESSION_KEY) || "";
  } catch {
    return "";
  }
}

function writeL3ConfirmationTokenSession(token: string): void {
  if (typeof window === "undefined") return;
  try {
    const clean = token.trim();
    if (clean) {
      window.sessionStorage.setItem(AUTO_TRADER_L3_TOKEN_SESSION_KEY, clean);
    } else {
      window.sessionStorage.removeItem(AUTO_TRADER_L3_TOKEN_SESSION_KEY);
    }
  } catch {
    // ignore session storage errors
  }
}

const EXIT_RULE_OPTIONS = [
  { key: "hard_stop", label: "硬止损" },
  { key: "take_profit", label: "止盈" },
  { key: "strategy_sell", label: "策略反转卖出" },
  { key: "time_stop", label: "时间止损" },
];

const joinSymbols = (rows?: string[]) => (rows || []).join("\n");
const joinPairs = (rows?: Record<string, string>) =>
  Object.entries(rows || {})
    .map(([a, b]) => `${a}=${b}`)
    .join("\n");
const parseSymbols = (text: string) =>
  Array.from(
    new Set(
      text
        .split(/[\n,]/g)
        .map((x) => x.trim().toUpperCase())
        .filter(Boolean)
    )
  );
const parsePairs = (text: string): Record<string, string> => {
  const out: Record<string, string> = {};
  text
    .split(/\n/g)
    .map((x) => x.trim().toUpperCase())
    .filter(Boolean)
    .forEach((line) => {
      const [left, right] = line.split("=").map((x) => x.trim());
      if (left && right && left !== right) out[left] = right;
    });
  return out;
};

const formatParamValue = (v: unknown): string => {
  if (v === null || v === undefined) return "";
  if (typeof v === "boolean" || typeof v === "number") return String(v);
  if (typeof v === "string") return v.length > 48 ? `${v.slice(0, 45)}…` : v;
  try {
    const j = JSON.stringify(v);
    return j.length > 56 ? `${j.slice(0, 53)}…` : j;
  } catch {
    return String(v);
  }
};

/** 参与评分策略标签旁展示的参数字符串（k=v 逗号分隔） */
const formatStrategyParamsParen = (
  strategyName: string,
  strategyParamsMap: Record<string, Record<string, unknown>> | undefined,
  defaultParams: Record<string, any> | undefined
): string => {
  const fromMap = strategyParamsMap?.[strategyName];
  const raw =
    fromMap && typeof fromMap === "object" && Object.keys(fromMap).length
      ? fromMap
      : defaultParams && typeof defaultParams === "object" && Object.keys(defaultParams).length
        ? defaultParams
        : null;
  if (!raw) return "";
  const parts = Object.entries(raw)
    .filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `${k}=${formatParamValue(v)}`);
  return parts.length ? parts.join(", ") : "";
};

/** 信号行：从 strategy_params 或 trace 内嵌对象格式化为括号内展示串 */
const formatStrategyParamsRecord = (raw: Record<string, unknown> | undefined | null): string => {
  if (!raw || typeof raw !== "object") return "";
  const parts = Object.entries(raw)
    .filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `${k}=${formatParamValue(v)}`);
  return parts.length ? parts.join(", ") : "";
};

const signalStrategyParams = (s: SignalItem): Record<string, unknown> | undefined => {
  const top = s.strategy_params;
  if (top && typeof top === "object" && Object.keys(top).length) return top;
  const tr = s.trace?.strategy_params;
  if (tr && typeof tr === "object" && Object.keys(tr).length) return tr as Record<string, unknown>;
  return undefined;
};

const INPUT_CLS =
  "w-full rounded-lg border border-slate-700/80 bg-slate-950/70 px-3 py-2 text-sm text-slate-100 outline-none ring-0 placeholder:text-slate-500 focus:border-cyan-400/70 focus:shadow-[0_0_0_1px_rgba(34,211,238,0.35)]";
/** 市场下拉：字号为常规输入框 text-sm 的两倍，便于辨认 */
const MARKET_SELECT_CLS = INPUT_CLS.replace("text-sm", "text-[1.75rem] font-medium");
const PANEL_TITLE_CLS = "text-sm font-semibold tracking-wide text-slate-100";
const SUB_TITLE_CLS = "text-[11px] uppercase tracking-[0.14em] text-slate-400";
const SUMMARY_CARD_CLS = "rounded-lg border border-slate-700/70 bg-slate-900/70 p-3 shadow-[0_8px_24px_rgba(2,6,23,0.25)]";

function SummaryCard({
  title,
  children,
  valueClassName = "text-cyan-300",
}: {
  title: string;
  children: React.ReactNode;
  valueClassName?: string;
}) {
  return (
    <div className={SUMMARY_CARD_CLS}>
      <div className={SUB_TITLE_CLS}>{title}</div>
      <div className={`mt-1 text-xl font-semibold ${valueClassName}`}>{children}</div>
    </div>
  );
}

const formatTime = (value?: string | null) => {
  if (!value) return "-";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString("zh-CN", { hour12: false });
};

/** API 策略元数据与回测页 fallback 目录统一为勾选区用的 StrategyOption */
const catalogItemsToStrategyOptions = (items: StrategyCatalogItem[]): StrategyOption[] =>
  items.map((x) => ({
    name: x.name,
    label: x.label,
    description: x.description,
    default_params: x.default_params as Record<string, any>,
  }));

const TEMPLATE_LABEL_MAP: Record<string, string> = {
  trend: "趋势",
  mean_reversion: "均值回归",
  analog_forecast: "历史相似日",
  defensive: "防守",
  custom: "自定义",
};

const FIELD_LABEL_MAP: Record<string, string> = {
  active_template: "当前模板",
  entry_rule: "入场规则",
  breakout_lookback_bars: "突破回看周期",
  breakout_volume_ratio: "突破量能阈值",
  mean_reversion_rsi_threshold: "均值回归RSI阈值",
  mean_reversion_deviation_pct: "均值回归偏离阈值",
  exit_rules: "出场规则",
  rule_priority: "规则优先级",
  sizer: "仓位模型",
  cost_model: "成本模型",
  hard_stop_pct: "硬止损(%)",
  take_profit_pct: "止盈(%)",
  time_stop_hours: "时间止损(小时)",
  dry_run_mode: "演练模式",
  auto_execute: "自动执行",
  signal_relaxed_mode: "宽松信号模式",
  ml_filter_enabled: "ML过滤开关",
  ml_model_type: "ML模型",
  ml_threshold: "ML阈值",
  ml_horizon_days: "ML预测周期",
  ml_train_ratio: "ML训练比例",
  ml_walk_forward_windows: "ML Walk-forward窗口数",
  ml_filter_cache_minutes: "ML缓存分钟",
  research_allocation_enabled: "运用Research分配",
  research_allocation_max_age_minutes: "分配快照最大有效(分钟)",
  research_allocation_snapshot_id: "分配快照选择",
  research_allocation_notional_scale: "分配名义倍数",
  merge_strategy_matrix_top3: "并入矩阵优选前三",
  merge_strategy_matrix_top3_snapshot_id: "策略矩阵快照选择",
  strategy_params_map: "策略内参数映射",
};
const MATRIX_PROFILE_LABEL: Record<string, string> = {
  aggressive: "激进",
  balanced: "平衡",
  defensive: "保守",
  ranked: "排序",
  none: "无结果",
};

const TOKEN_LABEL_MAP: Record<string, string> = {
  strategy_cross: "策略交叉",
  breakout: "突破",
  mean_reversion: "均值回归",
  analog_forecast: "历史相似日",
  hard_stop: "硬止损",
  take_profit: "止盈",
  strategy_sell: "策略反转卖出",
  time_stop: "时间止损",
  fixed: "固定仓位",
  risk_percent: "风险比例仓位",
  volatility: "波动率仓位",
  buy: "买入",
  sell: "卖出",
  skipped: "跳过",
  pending: "待确认",
  executed: "已执行",
  simulated: "演练",
  failed: "失败",
  submitted: "已提交",
  executing: "执行中",
  partially_filled: "部分成交",
  cancelled: "已取消",
  canceled: "已取消",
  rejected: "已拒绝",
  reviewed: "已复核",
  ignored: "已忽略",
};

const mapToken = (v: any): any => {
  if (typeof v !== "string") return v;
  return TOKEN_LABEL_MAP[v] || v;
};

const safeStringify = (v: any): string => {
  try {
    return JSON.stringify(v);
  } catch {
    return '"[不可序列化]"';
  }
};

const formatTemplateName = (name?: string) => TEMPLATE_LABEL_MAP[name || "custom"] || name || "自定义";

const formatEntryRuleName = (name?: string) =>
  ({
    strategy_cross: "策略交叉信号",
    breakout: "突破入场",
    mean_reversion: "均值回归入场",
    fundamental_auto: "基本面自动优选",
  })[String(name || "strategy_cross")] || String(name || "策略交叉信号");

const formatSizerName = (name?: string) =>
  ({
    fixed: "固定股数",
    risk_percent: "净值风险比例",
    volatility: "波动率仓位",
  })[String(name || "fixed")] || String(name || "固定股数");

const klineLabel = (kline?: string) =>
  ({
    "1m": "1分钟K",
    "5m": "5分钟K",
    "10m": "10分钟K",
    "30m": "30分钟K",
    "1h": "1小时K",
    "2h": "2小时K",
    "4h": "4小时K",
    "1d": "日K",
  })[String(kline || "")] || String(kline || "-").toUpperCase();

type StrongStockChartPeriod = "1m" | "5m" | "1h" | "4h" | "1d" | "1w" | "1mo" | "1y";

const STRONG_STOCK_CHART_PERIODS: Array<{ value: StrongStockChartPeriod; label: string }> = [
  { value: "1m", label: "分时K" },
  { value: "5m", label: "5分钟" },
  { value: "1h", label: "1小时" },
  { value: "4h", label: "4小时" },
  { value: "1d", label: "1天" },
  { value: "1w", label: "1周" },
  { value: "1mo", label: "1月" },
  { value: "1y", label: "年K" },
];

const formatQuotePrice = (value: unknown) => {
  const price = Number(value);
  if (!Number.isFinite(price)) return "-";
  if (Math.abs(price) >= 100) return price.toFixed(2);
  if (Math.abs(price) >= 1) return price.toFixed(3);
  return price.toFixed(4);
};

const barsWindowLabel = (kline?: string, bars?: number) => {
  const n = Number(bars || 0);
  if (!Number.isFinite(n) || n <= 0) return "-";
  const minutesMap: Record<string, number> = { "1m": 1, "5m": 5, "10m": 10, "30m": 30, "1h": 60, "2h": 120, "4h": 240 };
  if (kline === "1d") return `约 ${n} 个交易日`;
  const minutes = minutesMap[String(kline || "")];
  if (!minutes) return `${n} 根K线`;
  const totalMinutes = n * minutes;
  if (totalMinutes < 60) return `约 ${totalMinutes} 分钟`;
  const hours = totalMinutes / 60;
  return Number.isInteger(hours) ? `约 ${hours} 小时` : `约 ${hours.toFixed(1)} 小时`;
};

const entryRuleConditionLines = (cfg: AutoConfig): string[] => {
  const rule = cfg.entry_rule || "strategy_cross";
  if (rule === "fundamental_auto") {
    return [
      "每轮扫描只读取缓存的结构化基本面快照，不在实盘扫描中调用 LLM 或新增网络请求。",
      `增长/质量分数达到 ${Math.round((cfg.fundamental_auto_growth_threshold ?? 0.65) * 100)}% 且占优时使用突破入场。`,
      `估值/超卖分数达到 ${Math.round((cfg.fundamental_auto_value_threshold ?? 0.65) * 100)}% 且占优时使用均值回归；方向冲突或数据缺失回退到策略交叉。`,
    ];
  }
  if (rule === "breakout") {
    const lookback = cfg.breakout_lookback_bars ?? 20;
    const vol = cfg.breakout_volume_ratio ?? 1.2;
    return [
      `最新收盘价必须突破前 ${lookback} 根K线高点（${barsWindowLabel(cfg.kline, lookback)}）。`,
      `本根成交量 / 前 ${lookback} 根均量需要 >= ${Number(vol).toFixed(2)} 倍。`,
      "强势股筛选、ML过滤、同标的冷却、持仓数上限等风控仍会继续拦截。",
    ];
  }
  if (rule === "mean_reversion") {
    return [
      `RSI14 需要 <= ${cfg.mean_reversion_rsi_threshold ?? 35}。`,
      `现价相对 MA20 的向下偏离需要 >= ${cfg.mean_reversion_deviation_pct ?? 2}%。`,
      "更适合震荡回落后的反弹，不是追涨突破逻辑。",
    ];
  }
  if (rule === "analog_forecast") {
    const analog = cfg.analog_forecast || {};
    return [
      `使用 ${analog.top_k ?? 20} 个历史相似交易日估计未来 ${analog.forecast_horizons_minutes?.join("/") ?? "30/60"} 分钟分布。`,
      `上涨概率需要 >= ${Math.round((analog.min_prob_up ?? 0.62) * 100)}%，相似日方向一致性需要 >= ${Math.round((analog.min_analog_agreement ?? 0.60) * 100)}%。`,
      `预期收益至少 ${analog.min_expected_return_bps ?? 25} bps，并扣除手续费、滑点和安全边际。`,
      `相似度质量门槛：distance_score >= ${analog.min_distance_score ?? 0}，有效样本数 >= ${analog.min_effective_sample_size ?? 0}。`,
      analog.require_horizon_agreement ? "已开启多周期确认：所有预测周期的期望收益都必须为正。" : "多周期确认关闭：以主预测周期和综合质量门槛为准。",
      analog.signal_mode === "score" ? `综合评分模式，最低分数 ${analog.min_signal_score ?? 0.65}。` : "严格阈值模式，适合先做基准回测。",
    ];
  }
  return [
    "先在下方“候选评分策略”里选出当前最佳策略。",
    cfg.signal_relaxed_mode
      ? "宽松模式：当前K线只要是 buy 就可触发。"
      : "严格模式：只有从非 buy 切换到 buy 的新信号才触发。",
    "下方勾选的策略越多，参与评分的候选越多，但最终仍只按最佳策略的买入信号触发。",
  ];
};

const entryRuleTuningTips = (cfg: AutoConfig): string[] => {
  const rule = cfg.entry_rule || "strategy_cross";
  if (rule === "fundamental_auto") {
    return [
      `基本面快照最长使用 ${cfg.fundamental_auto_max_age_minutes ?? 1440} 分钟，过期后不会盲目选择策略。`,
      "基本面只负责选择策略家族，实际买入仍需通过 K 线信号、成交量、ML 与风险保护。",
      "每个标的的选择结果、分数、数据时间和回退原因都会写入扫描审计。",
    ];
  }
  if (rule === "breakout") {
    return [
      "1小时K + 20根回看约等于突破最近20小时高点，信号天然偏少。",
      "想增加触发：可把回看周期降到 10-14，或把量能阈值从 1.20 降到 1.00-1.10。",
      "如果仍很少，可切到“策略交叉信号”并开启宽松模式，用评分策略自己的 buy 信号触发。",
    ];
  }
  if (rule === "mean_reversion") {
    return [
      "想增加触发：可把 RSI 阈值从 35 提到 40，或把偏离阈值从 2% 降到 1%-1.5%。",
      "如果市场正在单边上行，均值回归本身会减少买点，可切回趋势/突破模板。",
    ];
  }
  if (rule === "analog_forecast") {
    return [
      "建议使用 5 分钟或 1 分钟 K 线；日线无法构造盘中相似路径。",
      "历史样本不足、相似日分歧过大或预期收益不足成本时会自动放弃交易。",
      "先保持演练模式，确认 walk-forward 和 paper 结果后再考虑实盘。",
    ];
  }
  return [
    "想增加触发：开启宽松模式，或减少参与评分策略中的过严策略，只保留你信任的 2-4 个。",
    "如果本轮无信号很多，先看决策链路里的 entry_miss 原因，再决定调策略参数还是调风控。",
  ];
};

const RESEARCH_ALLOC_REASON_ZH: Record<string, string> = {
  disabled: "未开启",
  no_snapshot: "无快照",
  snapshot_stale: "快照过期",
  market_mismatch: "与当前市场不一致",
  empty_plan: "分配表为空",
  no_weights: "无有效权重",
  ok: "本轮已按权重裁剪买量",
  invalid_generated_at: "快照时间无效",
};

const formatResearchAllocReason = (r?: string) => RESEARCH_ALLOC_REASON_ZH[String(r || "")] || r || "-";

const formatDiffValue = (v: any): string => {
  if (Array.isArray(v)) return safeStringify(v.map(mapToken));
  if (v && typeof v === "object") {
    const copy: Record<string, any> = {};
    Object.entries(v).forEach(([k, vv]) => {
      copy[FIELD_LABEL_MAP[k] || k] = mapToken(vv);
    });
    return safeStringify(copy);
  }
  return safeStringify(mapToken(v));
};

const humanizeReason = (reason?: unknown) => {
  if (typeof reason !== "string" || !reason) return "-";
  if (reason.startsWith("entry_miss:")) {
    const code = reason.slice("entry_miss:".length);
    return `入场未命中：${noSignalReasonLabel(code)}`;
  }
  if (reason.startsWith("exit_miss:")) {
    const code = reason.slice("exit_miss:".length);
    if (code === "no_exit_rule_hit") return "出场未命中：未触发任何卖出规则";
    if (code === "no_sell_signal") return "出场未命中：策略未给出卖出信号";
    return `出场未命中：${code}`;
  }
  if (reason.startsWith("guard_block:")) {
    const code = reason.slice("guard_block:".length);
    if (code.startsWith("symbol_cooldown")) return "风控拦截：同标的冷却中";
    if (code.startsWith("symbol_daily_limit")) return "风控拦截：同标的日内次数达上限";
    if (code === "existing_position_block") return "风控拦截：已有持仓，禁止自动加仓";
    if (code.startsWith("same_direction_new_order_limit")) return "风控拦截：单轮同向下单数已达上限";
    if (code.startsWith("max_concurrent_long_positions")) return "风控拦截：并发持仓数已达上限";
    return `风控拦截：${code}`;
  }
  if (reason === "has_active_signal") return "跳过：已有活跃信号";
  if (reason === "score_empty") return "跳过：策略评分为空";
  if (reason === "score_error") return "跳过：策略评分失败";
  if (reason === "dry_run_mode") return "演练模式：仅生成信号，不下单";
  if (reason === "strong_stock_best_strategy_signal") return "强势股最佳策略触发";
  if (reason === "position_best_strategy_sell_signal") return "持仓最佳策略卖出触发";
  if (reason === "breakout_confirmed") return "突破入场：突破前高且量能确认";
  if (reason === "mean_reversion_signal") return "均值回归入场：超跌+偏离满足";
  if (reason === "analog_forecast_signal") return "历史相似日入场：概率、共识和预期收益满足";
  if (reason === "analog_forecast_invalidated") return "历史相似日失效：预测分布转弱";
  if (reason === "dry_run_buy_signal") return "演练买入信号";
  if (reason === "dry_run_sell_signal") return "演练卖出信号";
  return reason;
};

const noSignalReasonLabel = (reason?: unknown) => {
  const code = String(reason || "").trim();
  if (code === "no_buy_signal") return "策略当前未给出买入信号";
  if (code === "insufficient_bars") return "K线数据不足";
  if (code === "no_breakout") return "未突破前高";
  if (code === "breakout_no_volume") return "突破但量能不足";
  if (code === "no_mean_reversion_signal") return "均值回归条件未满足";
  if (code === "analog_forecast_filters_not_met") return "历史相似日条件未满足";
  if (code === "analog_requires_intraday_bars") return "历史相似日策略需要分钟级K线";
  if (code === "insufficient_sessions" || code === "insufficient_candidate_days") return "历史相似日样本不足";
  if (code === "exception") return "入场判断异常";
  return code || "-";
};

const countSummary = (counts?: Record<string, number>, labeler: (key: string) => string = (key) => key) => {
  const entries = Object.entries(counts || {})
    .filter(([, v]) => Number(v) > 0)
    .sort((a, b) => Number(b[1]) - Number(a[1]));
  if (!entries.length) return "-";
  return entries.map(([k, v]) => `${labeler(k)} ${v}`).join(" / ");
};

const compactEntryTrace = (d: any) => {
  const trace = d?.trace || {};
  const meta = trace?.entry_meta || {};
  const parts: string[] = [];
  if (trace?.strategy_label || trace?.strategy) parts.push(`策略 ${trace.strategy_label || trace.strategy}`);
  if (trace?.entry_rule || meta?.entry_rule) parts.push(`规则 ${formatEntryRuleName(trace.entry_rule || meta.entry_rule)}`);
  if (meta?.kline) parts.push(`周期 ${klineLabel(meta.kline)}`);
  if (meta?.bar_count != null) parts.push(`K线 ${meta.bar_count}/${meta.required_bars || "-"}`);
  if (meta?.current_signal || meta?.previous_signal) {
    parts.push(`信号 ${mapToken(meta.previous_signal || "-")} -> ${mapToken(meta.current_signal || "-")}`);
  }
  if (meta?.strict_cross_waiting) parts.push("严格模式等待新交叉");
  if (meta?.last_close != null) parts.push(`收盘 ${meta.last_close}`);
  if (meta?.volume_ratio != null) parts.push(`量能 ${meta.volume_ratio}/${meta.volume_ratio_threshold ?? "-"}`);
  if (meta?.rsi14 != null) parts.push(`RSI ${meta.rsi14}/${meta.rsi_threshold ?? "-"}`);
  if (meta?.deviation_pct != null) parts.push(`偏离 ${meta.deviation_pct}%/${meta.deviation_threshold ?? "-"}%`);
  return parts.join(" · ");
};

const orderErrorText = (row: SignalItem) => {
  const exec = (row as any)?.execution_result || {};
  return String(row.error || exec?.error || exec?.trade_record?.error || exec?.trade_record?.result?.error || "");
};

const orderExceptionExplanation = (row: SignalItem): { summary: string; next: string } | null => {
  const pc = (row as any)?.position_consistency || {};
  const status = String(row.status || "").toLowerCase();
  const broker = String(brokerStatusOf(row) || "").toLowerCase();
  const text = `${orderErrorText(row)} ${pc?.reason || ""} ${broker}`.toLowerCase();
  if (!needsOrderAttention(row) && !pc?.reason && !orderErrorText(row)) return null;
  if (row.manual_resolution) return { summary: `已人工处理：${row.manual_resolution}`, next: row.manual_resolution_note || "无需重复处理。" };
  if (text.includes("confirmation_token")) {
    return { summary: "确认 token 与当前账户的 L3 配置不匹配，订单没有通过校验。", next: "在 Setup 中核对当前登录账户的 L3 等级、敏感交易开关和确认 Token；确认页输入必须与该账户配置的 Token 完全一致（至少 32 个字符）。" };
  }
  if (text.includes("positions_unconfirmed") || text.includes("proxy_positions_unavailable")) {
    return { summary: "持仓读取未确认，系统为防止重复买入或裸卖而拦截。", next: "先点 Sync；仍失败就检查当前 worker 绑定账户和券商持仓接口。" };
  }
  if (text.includes("positions_unavailable") || text.includes("longbridge_access_token_expired")) {
    return { summary: "券商持仓接口暂不可用，系统无法确认可卖数量，因此没有提交卖单。", next: "更新并保存当前账户的 Longbridge Access Token，然后重新连接券商并点 Sync；连接恢复后再确认信号。" };
  }
  if (text.includes("buy_filled_but_no_broker_position")) {
    return { summary: "买单显示成交，但券商持仓里暂时没读到对应仓位。", next: "通常是持仓同步延迟、账户不一致或持仓接口失败；确认券商实际有仓位后可标记 Reviewed。" };
  }
  if (text.includes("sell_filled_but_position_not_reduced")) {
    return { summary: "卖单显示成交，但持仓校验没有看到仓位减少。", next: "先 Sync 复核；券商已卖出则标记 Reviewed，未卖出则查看券商订单详情。" };
  }
  if (text.includes("no_available_position")) {
    return { summary: "卖出风控拦截：没有可卖持仓。", next: "检查标的、账户和持仓数量，确认不是选错账户。" };
  }
  if (text.includes("risk_budget_too_small") || text.includes("风控拦截")) {
    return { summary: "风控拦截，系统认为当前资金或仓位限制不允许下单。", next: "查看数量裁剪和风控配置，必要时调小单笔金额或放宽限额。" };
  }
  if (["submitted", "executing", "partially_filled"].includes(status) || ["submitted", "executing", "partially_filled"].includes(broker)) {
    return { summary: "订单还在提交/成交过程中，暂未形成最终结果。", next: "稍等后点 Sync 更新券商状态。" };
  }
  if (["failed", "cancelled", "canceled", "rejected"].includes(status) || ["failed", "cancelled", "canceled", "rejected"].includes(broker)) {
    return { summary: `订单被券商返回为${String(mapToken(broker || status))}。`, next: "展开详情查看券商原始回包，按拒单原因处理。" };
  }
  if (pc?.reason) return { summary: `持仓校验异常：${pc.reason}`, next: "点 Sync 复核；确认券商实际状态后再人工标记。" };
  return { summary: humanizeReason(orderErrorText(row) || row.error), next: "查看券商详情或后端日志里的原始错误。" };
};

const signalReplayLines = (s: SignalItem): string[] => {
  const trace = s.trace || {};
  const meta = trace.entry_meta || trace.exit_meta || {};
  const lines = [
    `动作：${String(mapToken(s.action))} ${s.symbol}，数量 ${quantityLabel(s)}${s.suggested_price != null ? `，建议价 ${s.suggested_price}` : ""}`,
    `原因：${humanizeReason(s.reason)}`,
    trace.strategy_label || trace.strategy || s.strategy_label || s.strategy ? `策略：${trace.strategy_label || trace.strategy || s.strategy_label || s.strategy}` : "",
    trace.entry_rule || meta.entry_rule ? `入场规则：${formatEntryRuleName(trace.entry_rule || meta.entry_rule)}` : "",
    meta.kline || meta.bar_count != null ? `K线：${klineLabel(meta.kline)} ${meta.bar_count ?? "-"}/${meta.required_bars ?? "-"}` : "",
    meta.previous_signal || meta.current_signal ? `信号变化：${String(mapToken(meta.previous_signal || "-"))} -> ${String(mapToken(meta.current_signal || "-"))}` : "",
    meta.strict_cross_waiting ? "严格模式：上一根已经是 buy，本轮等待新的交叉触发。" : "",
    meta.last_close != null ? `最新收盘：${meta.last_close}${meta.last_bar_time ? `（${formatTime(meta.last_bar_time)}）` : ""}` : "",
    meta.volume_ratio != null ? `量能：${meta.volume_ratio}/${meta.volume_ratio_threshold ?? "-"}` : "",
    meta.rsi14 != null ? `RSI：${meta.rsi14}/${meta.rsi_threshold ?? "-"}` : "",
    meta.deviation_pct != null ? `偏离：${meta.deviation_pct}%/${meta.deviation_threshold ?? "-"}%` : "",
    formatStrategyParamsRecord(signalStrategyParams(s)) ? `参数：${formatStrategyParamsRecord(signalStrategyParams(s))}` : "",
  ].filter(Boolean);
  return Array.from(new Set(lines));
};

const quantityLabel = (row: SignalItem) => {
  const requested = Number(row.requested_quantity ?? row.risk_quantity_adjustment?.requested_quantity ?? row.quantity);
  const submitted = Number(row.quantity);
  if (Number.isFinite(requested) && Number.isFinite(submitted) && requested > 0 && requested !== submitted) {
    return `${submitted} / 原 ${requested}`;
  }
  return String(row.quantity ?? "-");
};

const quantityAdjustmentLabel = (row: SignalItem) => {
  const adj = row.risk_quantity_adjustment;
  if (!adj || !adj.adjusted) return "";
  const requested = adj.requested_quantity ?? row.requested_quantity;
  const submitted = adj.submitted_quantity ?? row.quantity;
  const binding = adj.binding_limit || "risk";
  return `原计划 ${requested}，因 ${binding} 裁剪为 ${submitted}`;
};

const fillLabel = (row: SignalItem) => {
  const exec = row.execution_result?.trade_record || {};
  const filled = row.filled_quantity ?? exec.filled_quantity;
  const avg = row.avg_fill_price ?? exec.avg_fill_price;
  if (filled !== undefined && filled !== null && avg !== undefined && avg !== null) {
    return `成交 ${filled} @ ${avg}`;
  }
  return "";
};

const orderIdOf = (row: SignalItem) => {
  const exec = row.execution_result || {};
  return row.order_id || exec?.trade_record?.order_id || exec?.trade_record?.result?.order_id || exec?.order_id || "";
};

const brokerStatusOf = (row: SignalItem) => {
  const exec = row.execution_result || {};
  return row.order_status || exec?.trade_record?.order_status || exec?.trade_record?.result?.status || "";
};

const statusTone = (status?: string) => {
  const s = String(status || "").toLowerCase();
  if (["executed", "filled"].includes(s)) return "border-emerald-500/40 bg-emerald-950/40 text-emerald-200";
  if (["submitted", "executing", "partially_filled", "partialfilled"].includes(s)) return "border-amber-500/40 bg-amber-950/40 text-amber-200";
  if (["failed", "cancelled", "canceled"].includes(s)) return "border-rose-500/40 bg-rose-950/40 text-rose-200";
  if (["reviewed", "ignored"].includes(s)) return "border-slate-500/40 bg-slate-800/60 text-slate-200";
  if (s === "simulated") return "border-fuchsia-500/40 bg-fuchsia-950/40 text-fuchsia-200";
  return "border-slate-600/60 bg-slate-900/60 text-slate-300";
};

const needsOrderAttention = (row: SignalItem) => {
  const s = String(row.status || "").toLowerCase();
  if (["failed", "cancelled", "canceled", "submitted", "executing", "partially_filled"].includes(s)) return true;
  return Boolean(row.error) && !row.manual_resolution;
};

const orderDiagnosticText = (row: SignalItem) => {
  const pc = (row as any)?.position_consistency || {};
  const detail = (row as any)?.broker_order_detail || {};
  const parts = [
    row.error ? `错误 ${humanizeReason(row.error)}` : "",
    pc?.reason ? `持仓校验 ${pc.reason}：实际 ${pc.actual_quantity ?? "-"} / 预期 ${pc.expected_quantity ?? "-"}` : "",
    detail?.status || detail?.order_status ? `券商状态 ${detail.status || detail.order_status}` : "",
  ].filter(Boolean);
  return parts.join(" · ");
};

const liveChainStatus = (
  status: any,
  cfg: AutoConfig | null,
  safety: AutoTraderSafety | null,
  workerUiRunning: boolean,
  readonlyDiag?: any
) => {
  const runtime = status?.runtime || {};
  const worker = runtime?.worker || {};
  const lss = status?.last_scan_summary || {};
  const enabledMarkets = (cfg?.enabled_markets?.length ? cfg.enabled_markets : [cfg?.market || "us"]) as AutoMarket[];
  const summaries = status?.last_scan_summary_by_market || {};
  const marketSummary = (market: AutoMarket) => summaries?.[market] || (market === lss?.scan_round_market ? lss : {});
  const marketStatus = enabledMarkets.map((market) => {
    const summary = marketSummary(market);
    return `${AUTO_MARKET_NAMES[market]} ${klineLabel(cfg?.market_configs?.[market]?.kline || cfg?.kline)} · 强势股 ${summary?.strong_count ?? summary?.strong_stocks?.length ?? "-"} · 队列 ${summary?.buy_scan_target_count ?? "-"}`;
  });
  const account = safety?.account || {};
  const positionProbe = Array.isArray(readonlyDiag?.items)
    ? readonlyDiag.items.find((x: any) => x?.name === "持仓读取")
    : null;
  const hasCurrentPositionProbe = Boolean(positionProbe && readonlyDiag?.checked_at);
  const statusPositionAvailable =
    typeof status?.positions_available === "boolean" ? status.positions_available : undefined;
  const workerPositionAvailable =
    typeof worker?.positions_available === "boolean" ? worker.positions_available : undefined;
  const positionsOk = hasCurrentPositionProbe
    ? Boolean(positionProbe.ok)
    : statusPositionAvailable !== undefined
      ? statusPositionAvailable
      : workerPositionAvailable !== false;
  const positionDetail = hasCurrentPositionProbe
    ? `${typeof positionProbe.detail === "string" ? positionProbe.detail : safeStringify(positionProbe.detail)}${
        workerPositionAvailable === false && worker?.positions_unavailable_reason
          ? ` · Worker上次：${worker.positions_unavailable_reason}`
          : ""
      }`
    : status?.positions_unavailable_reason || worker?.positions_unavailable_reason || "-";
  const orderAttention = Number(lss?.failed_signals || 0) + Number(lss?.skipped?.duplicate_guard || 0);
  return [
    {
      label: "账户",
      ok: Boolean(account.account_connected),
      value: `${account.account_id || status?.account_id || worker?.account_id || "-"} / ${account.broker_provider || status?.broker_provider || worker?.broker_provider || "-"}`,
      detail: `${account.quote_ready ? "行情 ready" : "行情 -"} · ${account.trade_ready ? "交易 ready" : "交易 -"}`,
    },
    {
      label: "Worker",
      ok: workerUiRunning,
      value: workerUiRunning ? "运行中" : "未运行",
      detail: workerUiRunning
        ? `pid ${runtime.worker_pid || worker.pid || "-"} · 更新 ${formatTime(scanDiagnosticsTime(worker, lss))}`
        : `历史快照 · 最后更新 ${formatTime(scanDiagnosticsTime(worker, lss))}`,
    },
    {
      label: "行情/K线",
      ok: Boolean(
        lss.scan_time ||
          scanDiagnosticsTime(worker, lss) ||
          enabledMarkets.some((market) => Boolean(marketSummary(market)?.scan_time || marketSummary(market)?.updated_at))
      ),
      value: enabledMarkets.map((market) => `${AUTO_MARKET_NAMES[market]} · ${klineLabel(cfg?.market_configs?.[market]?.kline || cfg?.kline)}`).join(" / "),
      detail: marketStatus.join("；"),
    },
    {
      label: "持仓",
      ok: positionsOk,
      value: positionsOk ? "可读取" : "不可读取",
      detail: positionDetail,
    },
    {
      label: "订单",
      ok: orderAttention <= 0,
      value: orderAttention > 0 ? `需关注 ${orderAttention}` : "无异常",
      detail: `本轮创建 ${lss.created_signals ?? 0} · 执行 ${lss.executed_signals ?? 0} · 失败 ${lss.failed_signals ?? 0}`,
    },
  ];
};

const scanDiagnosticsTime = (worker: any, lss: any) => worker?.updated_at || worker?.last_scan_at || lss?.scan_time || null;

const humanizeBackupReason = (reason?: unknown) => {
  if (typeof reason !== "string" || !reason) return "-";
  if (reason === "update_config") return "配置更新自动备份";
  if (reason.startsWith("rollback_from:")) return `回滚前备份（来源 ${reason.replace("rollback_from:", "")}）`;
  return reason;
};

const humanizeRestartReasonCode = (code?: unknown) => {
  const v = String(code || "");
  if (!v) return "-";
  if (v === "health_timeout") return "健康检查连续失败";
  if (v === "port_conflict") return "端口被非托管进程占用";
  if (v === "restart_exception") return "重启过程异常";
  if (v === "backend_busy") return "后端繁忙保护（跳过重启）";
  if (v === "duplicate_watchdog_instance") return "重复 watchdog 实例退出";
  if (v === "pause_file") return "收到暂停标记，守护退出";
  return v;
};

const isTransientRequestError = (err: any): boolean => {
  const msg = String(err?.message || err || "").toLowerCase();
  return (
    msg.includes("请求超时") ||
    msg.includes("failed to fetch") ||
    msg.includes("networkerror") ||
    msg.includes("aborterror") ||
    msg.includes("signal is aborted") ||
    msg.includes("aborted without reason") ||
    msg.includes("operation was aborted") ||
    msg.includes("本地后端正在重启") ||
    msg.includes("local_agent_temporarily_unavailable")
  );
};

const TRANSIENT_PAGE_BUNDLE_NOTICE =
  "服务预热中或网络短时抖动，正在自动重试。你可以继续操作，数据会在后台恢复后自动刷新。";
const PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS = 15_000;
const PUBLIC_QUOTE_FALLBACK_MAX_INTERVAL_MS = 60_000;

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

export default function AutoTraderPage() {
  const [cachedSeed] = useState<AutoTraderUiCache | null>(() => readAutoTraderUiCache());
  const [status, setStatus] = useState<any>(null);
  const [cfg, setCfg] = useState<AutoConfig | null>(null);
  const [signals, setSignals] = useState<SignalItem[]>([]);
  const [executedSignals, setExecutedSignals] = useState<SignalItem[]>([]);
  const [error, setError] = useState("");
  const [softNotice, setSoftNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [restartingWorker, setRestartingWorker] = useState(false);
  const [stoppingWorker, setStoppingWorker] = useState(false);
  const [readonlyDiagBusy, setReadonlyDiagBusy] = useState(false);
  const [readonlyDiag, setReadonlyDiag] = useState<any>(null);
  const [archivingLegacySignals, setArchivingLegacySignals] = useState(false);
  const [saving, setSaving] = useState(false);
  const [switchingTemplate, setSwitchingTemplate] = useState(false);
  const [confirming, setConfirming] = useState<Record<string, boolean>>({});
  const [orderActionBusy, setOrderActionBusy] = useState<Record<string, boolean>>({});
  const [l3ConfirmationToken, setL3ConfirmationToken] = useState(() => readL3ConfirmationTokenSession());
  const [templates, setTemplates] = useState<TemplateItem[]>([]);
  const [backups, setBackups] = useState<ConfigBackupItem[]>([]);
  const [strategyOptions, setStrategyOptions] = useState<StrategyOption[]>([]);
  const [compactMode, setCompactMode] = useState(true);
  const [researchSnapshotHistory, setResearchSnapshotHistory] = useState<any[]>([]);
  const [strategyMatrixSnapshotHistory, setStrategyMatrixSnapshotHistory] = useState<any[]>([]);
  type MlApplyVariant = "auto" | "balanced" | "high_precision" | "high_coverage" | "best_score";
  const [mlMatrixSnapshotHistory, setMlMatrixSnapshotHistory] = useState<any[]>([]);
  const [mlApplyVariant, setMlApplyVariant] = useState<MlApplyVariant>("auto");
  const [mlApplySnapshotId, setMlApplySnapshotId] = useState<string>("");
  const [mlApplyBusy, setMlApplyBusy] = useState(false);
  /** 策略内参编辑弹层：策略 id，null 表示关闭 */
  const [strategyParamsModal, setStrategyParamsModal] = useState<string | null>(null);
  const [universeInput, setUniverseInput] = useState({ us: "", hk: "", cn: "" });
  const [pairInput, setPairInput] = useState({ us: "", hk: "", cn: "" });
  const [liveStrongStocks, setLiveStrongStocks] = useState<any[]>(
    Array.isArray(cachedSeed?.liveStrongStocks) ? cachedSeed!.liveStrongStocks! : []
  );
  const [quotesUpdatedAt, setQuotesUpdatedAt] = useState<string | null>(null);
  const [quoteTransport, setQuoteTransport] = useState<"connecting" | "push" | "fallback">("connecting");
  const [quoteDepthAvailable, setQuoteDepthAvailable] = useState<boolean | null>(null);
  const [quoteFallbackIntervalSeconds, setQuoteFallbackIntervalSeconds] = useState(
    PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS / 1000
  );
  const [quoteFallbackSourceLabel, setQuoteFallbackSourceLabel] = useState("");
  const [selectedStrongStock, setSelectedStrongStock] = useState<{ symbol: string; market: AutoMarket } | null>(null);
  const [strongStockChartPeriod, setStrongStockChartPeriod] = useState<StrongStockChartPeriod>("1d");
  const [scanDiagnostics, setScanDiagnostics] = useState<ScanDiagnostics | null>(cachedSeed?.scanDiagnostics || null);
  const lastGoodStrongStocksRef = useRef<any[]>(
    Array.isArray(cachedSeed?.liveStrongStocks) ? cachedSeed!.liveStrongStocks! : []
  );
  const lastGoodStrongStocksContextRef = useRef<{ market: string; kline: string } | null>(null);
  const lastGoodScanDiagnosticsRef = useRef<ScanDiagnostics | null>(cachedSeed?.scanDiagnostics || null);
  const quoteFallbackDelayRef = useRef(PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS);
  const [apiHealth, setApiHealth] = useState<ApiHealthSnapshot | null>(null);
  const [restartEvents, setRestartEvents] = useState<RestartEventItem[]>([]);
  const [positionActionBusy, setPositionActionBusy] = useState<Record<string, boolean>>({});
  const [positionManagementConfigBusy, setPositionManagementConfigBusy] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  // 用于防止自动刷新覆盖用户正在编辑的配置
  const isEditingRef = useRef(false);
  const restartRefreshTimersRef = useRef<number[]>([]);

  /** 与 autoBundle 同步逻辑一致；首屏 bootstrap 只 setCfg 不同步会导致文本框空白误保存清空股票池 */
  const syncPoolStateFromConfig = (nextCfg: AutoConfig | null) => {
    if (!nextCfg) return;
    if (nextCfg.universe) {
      setUniverseInput({
        us: joinSymbols(nextCfg.universe.us),
        hk: joinSymbols(nextCfg.universe.hk),
        cn: joinSymbols(nextCfg.universe.cn),
      });
    }
    if (nextCfg.pair_pool) {
      setPairInput({
        us: joinPairs(nextCfg.pair_pool.us),
        hk: joinPairs(nextCfg.pair_pool.hk),
        cn: joinPairs(nextCfg.pair_pool.cn),
      });
    }
  };

  const buildScanDiagnostics = (st: any, live?: any): ScanDiagnostics => {
    const sch = st?.runtime?.worker?.scheduler ?? st?.runtime?.scheduler;
    const summarySc = Number(st?.last_scan_summary?.strong_count ?? 0);
    const diagSc = Number(live?.diagnostics?.strong_count ?? 0);
    const liveCnt = Number(live?.count ?? 0);
    const liveItemsLen = Array.isArray(live?.items) ? live.items.length : 0;
    // 接口可能返回 items 但 diagnostics.strong_count 仍来自未更新的 Worker 摘要；与列表取 max 避免「数 0、表有行」
    const strongCountAligned = Math.max(summarySc, diagSc, liveCnt, liveItemsLen);
    const configuredMarkets = Array.isArray(st?.config?.enabled_markets) && st.config.enabled_markets.length
      ? st.config.enabled_markets
      : [st?.config?.market || "us"];
    return {
    scan_time: live?.scan_time ?? st?.last_scan_summary?.scan_time ?? null,
    worker_last_scan_summary_at: live?.worker_last_scan_summary_at ?? (st?.last_scan_summary?.scan_time as string | null) ?? null,
    strong_count: strongCountAligned,
    score_error: live?.diagnostics?.score_error ?? st?.last_scan_summary?.skipped?.score_error ?? 0,
    no_signal: live?.diagnostics?.no_signal ?? st?.last_scan_summary?.skipped?.no_signal ?? 0,
    ml_filter: live?.diagnostics?.ml_filter ?? st?.last_scan_summary?.skipped?.ml_filter ?? 0,
    duplicate_guard: live?.diagnostics?.duplicate_guard ?? st?.last_scan_summary?.skipped?.duplicate_guard ?? 0,
    last_manual_scan_error: live?.diagnostics?.last_manual_scan_error ?? st?.runtime?.worker?.last_manual_scan_error ?? null,
    worker_updated_at: live?.diagnostics?.worker_updated_at ?? st?.runtime?.worker?.updated_at ?? null,
    scheduler_scan_in_progress: Boolean(sch?.scan_in_progress),
    scheduler_scan_started_at: sch?.scan_started_at ?? null,
    scheduler_scan_finished_at: sch?.scan_finished_at ?? null,
    scheduler_last_error: sch?.last_error ?? null,
    score_error_examples:
      live?.diagnostics?.score_error_examples ??
      (st?.last_scan_summary?.decision_log || [])
        .filter((x: any) => String(x?.reason || "").includes("score_error"))
        .slice(0, 5)
        .map((x: any) => ({ symbol: x?.symbol, side: x?.side, reason: x?.reason })),
    invalid_symbol_errors: live?.diagnostics?.invalid_symbol_errors ?? (st?.last_scan_summary?.invalid_symbol_errors || []).slice(0, 5),
    no_signal_diagnostics: live?.diagnostics?.no_signal_diagnostics ?? st?.last_scan_summary?.no_signal_diagnostics ?? undefined,
    worker_scan_round_market: live?.diagnostics?.worker_scan_round_market ?? null,
    requested_market: live?.diagnostics?.requested_market ?? null,
    worker_market_mismatch: Boolean(live?.diagnostics?.worker_market_mismatch),
    strong_symbols_suffix_filtered: Number(live?.diagnostics?.strong_symbols_suffix_filtered || 0),
    enabled_markets: configuredMarkets,
    market_summaries: live?.diagnostics?.market_summaries || st?.last_scan_summary_by_market || {},
  };
  };

  const applyStatusSnapshot = (st: any) => {
    if (!st) return;
    setStatus(st);
    const nextCfg = st?.config || null;
    if (nextCfg && !isEditingRef.current) {
      setCfg(nextCfg);
      syncPoolStateFromConfig(nextCfg);
    }
  };

  const statusLooksRunning = (st: any): boolean => {
    const runtime = st?.runtime || {};
    if (typeof runtime?.worker_running === "boolean") return runtime.worker_running;
    return st?.running === true;
  };

  const clearRestartRefreshTimers = () => {
    for (const timer of restartRefreshTimersRef.current) {
      window.clearTimeout(timer);
    }
    restartRefreshTimersRef.current = [];
  };

  const schedulePostRestartRefresh = () => {
    if (typeof window === "undefined") return;
    clearRestartRefreshTimers();
    for (const delayMs of [2000, 5000, 10000, 20000]) {
      const timer = window.setTimeout(async () => {
        try {
          const st = await apiGet<any>("/auto-trader/status", { timeoutMs: 12000, retries: 0, cacheTtlMs: 0 });
          applyStatusSnapshot(st);
          await mutateAutoBundle();
          if (statusLooksRunning(st)) {
            setSoftNotice("");
            setError("");
          }
        } catch (err: any) {
          if (!isTransientRequestError(err)) setError(String(err?.message || err));
        }
      }, delayMs);
      restartRefreshTimersRef.current.push(timer);
    }
  };

  useEffect(() => {
    let disposed = false;
    // 首屏先快速拉 status，避免页面其余重接口拖慢按钮可用时间。
    void apiGet<any>("/auto-trader/status", { timeoutMs: 8000, retries: 0, cacheTtlMs: 3000 })
      .then((st) => {
        if (disposed || !st) return;
        applyStatusSnapshot(st);
      })
      .catch(() => {
        // ignore bootstrap errors; full bundle polling will retry
      });
    return () => {
      disposed = true;
    };
  }, []);

  useEffect(() => {
    return () => clearRestartRefreshTimers();
  }, []);

  useEffect(() => {
    writeL3ConfirmationTokenSession(l3ConfirmationToken);
  }, [l3ConfirmationToken]);

  // Research allocation history：仅在启用时拉取
  useEffect(() => {
    if (!cfg?.market) return;
    if (!cfg?.research_allocation_enabled) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await apiGet<any>(
          `/auto-trader/research/snapshots?type=research&market=${encodeURIComponent(cfg.market)}`,
          { timeoutMs: 12000, retries: 0 }
        );
        const rows = Array.isArray(res?.snapshots) ? res.snapshots : [];
        if (!cancelled) setResearchSnapshotHistory(rows);
      } catch {
        // ignore
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cfg?.market, cfg?.research_allocation_enabled]);

  // TOP3 matrix merge history：仅在启用时拉取
  useEffect(() => {
    if (!cfg?.market) return;
    if (!cfg?.merge_strategy_matrix_top3) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await apiGet<any>(
          `/auto-trader/research/snapshots?type=strategy_matrix&market=${encodeURIComponent(cfg.market)}`,
          { timeoutMs: 12000, retries: 0 }
        );
        const rows = Array.isArray(res?.snapshots) ? res.snapshots : [];
        if (!cancelled) setStrategyMatrixSnapshotHistory(rows);
      } catch {
        // ignore
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cfg?.market, cfg?.merge_strategy_matrix_top3]);

  // ML 矩阵快照 history：用于“ML应用到AutoTrader”
  useEffect(() => {
    if (!cfg?.market) return;
    let cancelled = false;
    (async () => {
      try {
        const res = await apiGet<any>(
          `/auto-trader/research/snapshots?type=ml_matrix&market=${encodeURIComponent(cfg.market)}`,
          { timeoutMs: 12000, retries: 0 }
        );
        const rows = Array.isArray(res?.snapshots) ? res.snapshots : [];
        if (!cancelled) setMlMatrixSnapshotHistory(rows);
      } catch {
        // ignore: 默认允许“使用最新 ML 结果”
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cfg?.market]);

  const { data: autoBundle, error: autoBundleError, mutate: mutateAutoBundle } = useSWR(
    "/auto-trader/page-bundle",
    async () => {
      const [st, sg, execSg, tpl, bkp] = await Promise.all([
        apiGet<any>("/auto-trader/status", { timeoutMs: 10000, retries: 0, cacheTtlMs: 3000 }),
        apiGet<any>("/auto-trader/signals?status=pending", { timeoutMs: 12000, retries: 1 }),
        apiGet<any>("/auto-trader/signals?status=executed", { timeoutMs: 12000, retries: 1 }),
        apiGet<any>("/auto-trader/templates", { timeoutMs: 10000, retries: 0 }),
        apiGet<any>("/auto-trader/config/backups", { timeoutMs: 12000, retries: 1 }),
      ]);
      let nextStrategyOptions: StrategyOption[] = catalogItemsToStrategyOptions(FALLBACK_STRATEGY_CATALOG);
      try {
        const stg = await apiGet<any>("/auto-trader/strategies", { timeoutMs: 10000, retries: 0 });
        const raw = stg?.items || [];
        if (Array.isArray(raw) && raw.length > 0) nextStrategyOptions = raw;
      } catch {}
      let nextApiHealth: ApiHealthSnapshot | null = null;
      try {
        const sla = await apiGet<any>("/auto-trader/metrics/sla?window_minutes=5&limit=2000", {
          timeoutMs: 10000,
          retries: 0,
        });
        const overall = sla?.overall || {};
        nextApiHealth = {
          window_minutes: Number(sla?.window_minutes || 5),
          total: Number(overall?.total || 0),
          errors: Number(overall?.errors || 0),
          error_rate_pct: Number(overall?.error_rate_pct || 0),
          p95_ms: Number(overall?.p95_ms || 0),
          connection_errors: Number(overall?.connection_errors || 0),
          markets: sla?.markets || {},
        };
      } catch {}
      let nextRestartEvents: RestartEventItem[] = [];
      try {
        const restarts = await apiGet<RestartEventsResult>("/ops/restarts/recent?limit=10", {
          timeoutMs: 8000,
          retries: 0,
        });
        nextRestartEvents = Array.isArray(restarts?.items) ? restarts.items : [];
      } catch {}
      const configuredMarkets = Array.isArray(st?.config?.enabled_markets) && st.config.enabled_markets.length
        ? st.config.enabled_markets
        : [st?.config?.market || "us"];
      const enabledMarkets = Array.from(new Set(configuredMarkets)).filter((m): m is AutoMarket => ["us", "hk", "cn"].includes(String(m)));
      const marketRequests = enabledMarkets.map(async (market) => {
        const channel = st?.config?.market_configs?.[market] || {};
        const limit = Number(channel.top_n ?? st?.config?.top_n ?? 8);
        const kline = String(channel.kline ?? st?.config?.kline ?? "1d");
        try {
          const live = await apiGet<any>(
            `/auto-trader/strong-stocks?market=${encodeURIComponent(market)}&limit=${limit}&kline=${encodeURIComponent(kline)}`,
            { timeoutMs: 12000, retries: 1 }
          );
          return { market, live, items: (Array.isArray(live?.items) ? live.items : []).map((item: any) => ({ ...item, market })) };
        } catch {
          return { market, live: null, items: [] };
        }
      });
      const marketResults = await Promise.all(marketRequests);
      const summaryByMarket = st?.last_scan_summary_by_market || {};
      const mergedStrongStocks = marketResults.flatMap((result) => {
        if (result.items.length) return result.items;
        const summary = summaryByMarket?.[result.market] || {};
        return (Array.isArray(summary.strong_stocks) ? summary.strong_stocks : []).map((item: any) => ({ ...item, market: result.market }));
      });
      const liveDiagnostics = marketResults.map((result) => result.live?.diagnostics || {}).filter(Boolean);
      const mergedDiagnostics = liveDiagnostics.length
        ? {
            strong_count: marketResults.reduce((sum, result) => sum + Number(result.live?.count ?? result.live?.diagnostics?.strong_count ?? result.items.length ?? 0), 0),
            score_error: liveDiagnostics.reduce((sum, diag) => sum + Number(diag.score_error || 0), 0),
            no_signal: liveDiagnostics.reduce((sum, diag) => sum + Number(diag.no_signal || 0), 0),
            ml_filter: liveDiagnostics.reduce((sum, diag) => sum + Number(diag.ml_filter || 0), 0),
            duplicate_guard: liveDiagnostics.reduce((sum, diag) => sum + Number(diag.duplicate_guard || 0), 0),
            market_summaries: Object.fromEntries(marketResults.map((result) => [result.market, result.live?.diagnostics || summaryByMarket?.[result.market] || {}])),
          }
        : null;
      const nextScanDiagnostics = buildScanDiagnostics(st, mergedDiagnostics ? { diagnostics: mergedDiagnostics, items: mergedStrongStocks, count: mergedStrongStocks.length } : undefined);
      return {
        st,
        sg,
        execSg,
        tpl,
        bkp,
        nextStrategyOptions,
        nextApiHealth,
        nextRestartEvents,
        nextLiveStrongStocks: mergedStrongStocks,
        nextScanDiagnostics,
      };
    },
    buildSwrOptions(SWR_INTERVALS.mediumPoll.refreshInterval, SWR_INTERVALS.mediumPoll.dedupingInterval)
  );

  const {
    data: positionManagement,
    error: positionManagementError,
    isValidating: positionManagementRefreshing,
    mutate: mutatePositionManagement,
  } = useSWR(
    "/auto-trader/positions",
    () => apiGet<any>("/auto-trader/positions", { timeoutMs: 12000, retries: 0, cacheTtlMs: 0 }),
    buildSwrOptions(SWR_INTERVALS.mediumPoll.refreshInterval, SWR_INTERVALS.mediumPoll.dedupingInterval)
  );

  useEffect(() => {
    if (!autoBundle || isEditingRef.current) return;
    setSoftNotice((current) => (current === TRANSIENT_PAGE_BUNDLE_NOTICE ? "" : current));
    const st = autoBundle.st;
    setStatus(st);
    const nextCfg = st?.config || null;
    setCfg(nextCfg);
    syncPoolStateFromConfig(nextCfg);
    setSignals(autoBundle.sg?.items || []);
    setExecutedSignals(autoBundle.execSg?.items || []);
    setTemplates(autoBundle.tpl?.items || []);
    setBackups(autoBundle.bkp?.items || []);
    setStrategyOptions(autoBundle.nextStrategyOptions);
    setApiHealth(autoBundle.nextApiHealth);
    setRestartEvents(autoBundle.nextRestartEvents);
    const nextStrongStocks = Array.isArray(autoBundle.nextLiveStrongStocks) ? autoBundle.nextLiveStrongStocks : [];
    const configuredMarkets = Array.isArray(st?.config?.enabled_markets) && st.config.enabled_markets.length
      ? st.config.enabled_markets
      : [st?.config?.market || "us"];
    const currentMarket = configuredMarkets.join(",");
    const currentKline = String(st?.config?.kline || "1d");
    if (nextStrongStocks.length > 0) {
      setLiveStrongStocks(nextStrongStocks);
      lastGoodStrongStocksRef.current = nextStrongStocks;
      lastGoodStrongStocksContextRef.current = { market: currentMarket, kline: currentKline };
    } else if (
      lastGoodStrongStocksRef.current.length > 0 &&
      lastGoodStrongStocksContextRef.current?.market === currentMarket &&
      lastGoodStrongStocksContextRef.current?.kline === currentKline
    ) {
      // 抖动或短时空结果时保留上次有效强势股，避免页面“闪空”。
      setLiveStrongStocks(lastGoodStrongStocksRef.current);
    } else {
      setLiveStrongStocks([]);
      lastGoodStrongStocksRef.current = [];
      lastGoodStrongStocksContextRef.current = { market: currentMarket, kline: currentKline };
    }
    const nextDiag = (autoBundle.nextScanDiagnostics || null) as ScanDiagnostics | null;
    if (nextDiag) {
      setScanDiagnostics(nextDiag);
      lastGoodScanDiagnosticsRef.current = nextDiag;
    } else if (lastGoodScanDiagnosticsRef.current) {
      setScanDiagnostics(lastGoodScanDiagnosticsRef.current);
    } else {
      setScanDiagnostics(null);
    }
    writeAutoTraderUiCache({
      liveStrongStocks: lastGoodStrongStocksRef.current,
      scanDiagnostics: lastGoodScanDiagnosticsRef.current,
    });
  }, [autoBundle]);

  useEffect(() => {
    if (!autoBundleError) return;
    const msg = String((autoBundleError as any)?.message || autoBundleError || "");
    if (isTransientRequestError(autoBundleError)) {
      setSoftNotice(TRANSIENT_PAGE_BUNDLE_NOTICE);
      return;
    }
    setError(msg);
  }, [autoBundleError]);

  const liveStrongStockSymbols = liveStrongStocks
    .map((item) => String(item?.symbol || "").trim().toUpperCase())
    .filter(Boolean)
    .join(",");

  useEffect(() => {
    if (!liveStrongStockSymbols) return;
    let disposed = false;
    let socket: WebSocket | null = null;
    let reconnectTimer: number | null = null;
    quoteFallbackDelayRef.current = PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS;
    setQuoteFallbackIntervalSeconds(PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS / 1000);
    setQuoteFallbackSourceLabel("");
    const applyQuotes = (items: any[], updatedAt?: string) => {
      const quotes = new Map<string, any>(items.map((quote: any) => [String(quote?.symbol || "").toUpperCase(), quote]));
      setLiveStrongStocks((rows) => rows.map((row) => {
        const quote = quotes.get(String(row?.symbol || "").toUpperCase());
        if (!quote?.available) return row;
        return {
          ...row,
          last: quote.last ?? row.last,
          change_pct: quote.change_pct ?? row.change_pct,
          price_type: quote.price_type || row.price_type,
          price_source: quote.source || row.price_source,
          bid: quote.bid ?? row.bid,
          ask: quote.ask ?? row.ask,
          quote_updated_at: quote.updated_at || updatedAt,
        };
      }));
      if (updatedAt || items.some((item) => item?.updated_at)) setQuotesUpdatedAt(updatedAt || items[0]?.updated_at || new Date().toISOString());
    };
    const connect = async () => {
      if (disposed || (typeof document !== "undefined" && document.hidden)) return;
      setQuoteTransport("connecting");
      try {
        const ticket = await apiPost<any>("/auto-trader/live-quote-stream/ticket", {}, { timeoutMs: 8000, retries: 0 });
        if (disposed || !ticket?.ticket) throw new Error("quote_stream_ticket_unavailable");
        socket = new WebSocket(localAgentWebSocketUrl(`/auto-trader/live-quote-stream?ticket=${encodeURIComponent(ticket.ticket)}`));
        socket.onopen = () => socket?.send(JSON.stringify({ symbols: liveStrongStockSymbols.split(",") }));
        socket.onmessage = (event) => {
          if (disposed) return;
          try {
            const message = JSON.parse(String(event.data || "{}"));
            if (message?.type === "ready") {
              applyQuotes(Array.isArray(message.quotes) ? message.quotes : []);
              if (message.available) {
                setQuoteDepthAvailable(message.depth_available !== false);
                setQuoteTransport("push");
                setQuoteFallbackSourceLabel("");
              } else {
                setQuoteTransport("fallback");
                socket?.close();
              }
            } else if (message?.type === "quote" && message.quote) {
              applyQuotes([message.quote], message.quote.updated_at);
              setQuoteTransport("push");
              setQuoteFallbackSourceLabel("");
            }
          } catch {
            // Ignore one malformed frame and keep the last valid quote on screen.
          }
        };
        socket.onclose = () => {
          if (disposed) return;
          setQuoteTransport("fallback");
          reconnectTimer = window.setTimeout(() => void connect(), 15000);
        };
        socket.onerror = () => socket?.close();
      } catch {
        if (disposed) return;
        setQuoteTransport("fallback");
        reconnectTimer = window.setTimeout(() => void connect(), 15000);
      }
    };
    void connect();
    return () => {
      disposed = true;
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
      socket?.close();
    };
  }, [liveStrongStockSymbols]);

  useEffect(() => {
    if (!liveStrongStockSymbols || quoteTransport !== "fallback") return;
    let disposed = false;
    let refreshing = false;
    let timer: number | null = null;
    const clampRefreshInterval = (rawSeconds: unknown) => {
      const seconds = Number(rawSeconds);
      if (!Number.isFinite(seconds) || seconds <= 0) return quoteFallbackDelayRef.current;
      return Math.max(
        PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS,
        Math.min(PUBLIC_QUOTE_FALLBACK_MAX_INTERVAL_MS, Math.round(seconds * 1000))
      );
    };
    const scheduleNext = (delayMs: number) => {
      if (disposed) return;
      timer = window.setTimeout(() => void refreshQuotes(), delayMs);
    };
    const refreshQuotes = async () => {
      if (disposed || refreshing) return;
      if (typeof document !== "undefined" && document.hidden) {
        scheduleNext(quoteFallbackDelayRef.current);
        return;
      }
      refreshing = true;
      let nextDelayMs = quoteFallbackDelayRef.current;
      try {
        const params = new URLSearchParams();
        liveStrongStockSymbols.split(",").forEach((symbol) => params.append("symbols", symbol));
        // Push is unavailable, so explicitly bypass Longbridge Quote REST. The
        // server returns shared, cached public-market data for this mode.
        params.set("source", "public");
        const response = await apiGet<any>(`/auto-trader/live-quotes?${params.toString()}`, { timeoutMs: 10000, retries: 0, cacheTtlMs: 0 });
        if (disposed || !Array.isArray(response?.items)) return;
        const quotes = new Map<string, any>(response.items.map((quote: any) => [String(quote?.symbol || "").toUpperCase(), quote]));
        setLiveStrongStocks((rows) => rows.map((row) => {
          const quote = quotes.get(String(row?.symbol || "").toUpperCase());
          return quote?.available ? { ...row, last: quote.last, change_pct: quote.change_pct ?? row.change_pct, price_type: quote.price_type || row.price_type, price_source: quote.source || row.price_source, quote_updated_at: response.updated_at } : row;
        }));
        if (response.items.some((quote: any) => quote?.available)) {
          setQuotesUpdatedAt(response.updated_at || new Date().toISOString());
        }
        setQuoteFallbackSourceLabel(String(response?.source_label || "公共行情"));
        nextDelayMs = clampRefreshInterval(response?.refresh_interval_seconds);
      } catch {
        // Preserve the last displayed quote and back off if the public provider
        // is also briefly unavailable.
        nextDelayMs = Math.min(
          PUBLIC_QUOTE_FALLBACK_MAX_INTERVAL_MS,
          Math.max(PUBLIC_QUOTE_FALLBACK_MIN_INTERVAL_MS, quoteFallbackDelayRef.current * 2)
        );
      } finally {
        refreshing = false;
        quoteFallbackDelayRef.current = nextDelayMs;
        setQuoteFallbackIntervalSeconds(Math.round(nextDelayMs / 1000));
        scheduleNext(nextDelayMs);
      }
    };
    void refreshQuotes();
    return () => {
      disposed = true;
      if (timer !== null) window.clearTimeout(timer);
    };
  }, [liveStrongStockSymbols, quoteTransport]);

  const strongStockChartKey = selectedStrongStock
    ? `/auto-trader/market-chart?symbol=${encodeURIComponent(selectedStrongStock.symbol)}&period=${strongStockChartPeriod}`
    : null;
  const { data: strongStockChart, error: strongStockChartError, isLoading: strongStockChartLoading, mutate: mutateStrongStockChart } = useSWR(
    strongStockChartKey,
    (url: string) => apiGet<any>(url, { timeoutMs: 20000, retries: 0, cacheTtlMs: 0 }),
    // Chart periods are independent datasets. Do not carry a failed period's
    // data/error state into the next period while it is loading.
    buildSwrOptions(15000, 5000, { keepPreviousData: false })
  );

  const load = async (force = false) => {
    if (isEditingRef.current && !force) return;
    await mutateAutoBundle();
  };

  const safety = (status?.safety || null) as AutoTraderSafety | null;
  const workerUiRunning = statusLooksRunning(status);
  const safetyBlocksStart = Boolean(safety && safety.can_start_worker === false);
  const safetyBlocksScan = Boolean(safety && safety.can_manual_scan === false);
  const legacyUnscopedCount = Number(safety?.legacy_unscoped_signals?.count || 0);
  const safetyBlockingChecks = (safety?.checks || []).filter((x) => x && x.ok === false);
  const safetyBlockMessage =
    safetyBlockingChecks.map((x) => x.message || x.id).filter(Boolean).join("；") ||
    "股票自动交易安全检查未通过。";
  const liveChainRows = liveChainStatus(status, cfg, safety, workerUiRunning, readonlyDiag);
  const configuredMaxImportedPositions = Math.max(
    1,
    Math.min(200, Number(cfg?.position_management?.max_imported_positions || 10))
  );
  const latestOrderIssues = executedSignals
    .filter((x) => needsOrderAttention(x) || Boolean(orderDiagnosticText(x)))
    .slice(0, 3);
  // Keep the action queue safe even while an older API/Worker process is still
  // serving an in-memory pending signal that has passed its expiry time.
  const actionableSignals = signals.filter(isActionablePendingSignal);
  const expiredPendingSignalCount = Math.max(0, signals.length - actionableSignals.length);
  const marketNames: Record<"us" | "hk" | "cn", string> = { us: "美股", hk: "港股", cn: "A股" };
  const enabledMarkets = (cfg?.enabled_markets?.length ? cfg.enabled_markets : [cfg?.market || "us"]) as Array<"us" | "hk" | "cn">;
  const updateMarketChannels = (nextMarkets: Array<"us" | "hk" | "cn">) => {
    if (!cfg || nextMarkets.length === 0) return;
    const first = nextMarkets[0];
    setCfg({ ...cfg, enabled_markets: nextMarkets, market: first });
  };
  const updateMarketChannel = (market: "us" | "hk" | "cn", patch: Record<string, unknown>) => {
    if (!cfg) return;
    const current = cfg.market_configs?.[market] || {};
    setCfg({
      ...cfg,
      market_configs: { ...(cfg.market_configs || {}), [market]: { ...current, ...patch } },
    });
  };

  useEffect(() => {
    if (!strategyParamsModal) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setStrategyParamsModal(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [strategyParamsModal]);

  // 当用户开始编辑配置时调用
  const startEditing = () => {
    isEditingRef.current = true;
  };

  // 当用户保存或取消编辑时调用
  const stopEditing = () => {
    isEditingRef.current = false;
  };

  const saveConfig = async () => {
    if (!cfg) return;
    setSaving(true);
    try {
      let universe = {
        us: parseSymbols(universeInput.us),
        hk: parseSymbols(universeInput.hk),
        cn: parseSymbols(universeInput.cn),
      };
      const universeInputsAllEmpty =
        universe.us.length === 0 && universe.hk.length === 0 && universe.cn.length === 0;
      const cfgU = cfg.universe;
      const cfgHasUniverse =
        !!cfgU &&
        (cfgU.us?.length || 0) + (cfgU.hk?.length || 0) + (cfgU.cn?.length || 0) > 0;
      if (universeInputsAllEmpty && cfgHasUniverse && cfgU) {
        universe = {
          us: [...(cfgU.us || [])],
          hk: [...(cfgU.hk || [])],
          cn: [...(cfgU.cn || [])],
        };
      }

      let pair_pool = {
        us: parsePairs(pairInput.us),
        hk: parsePairs(pairInput.hk),
        cn: parsePairs(pairInput.cn),
      };
      const pairInputsAllEmpty =
        Object.keys(pair_pool.us).length === 0 &&
        Object.keys(pair_pool.hk).length === 0 &&
        Object.keys(pair_pool.cn).length === 0;
      const cfgP = cfg.pair_pool;
      const cfgHasPairs =
        !!cfgP &&
        Object.keys(cfgP.us || {}).length +
          Object.keys(cfgP.hk || {}).length +
          Object.keys(cfgP.cn || {}).length >
          0;
      if (pairInputsAllEmpty && cfgHasPairs && cfgP) {
        pair_pool = {
          us: { ...(cfgP.us || {}) },
          hk: { ...(cfgP.hk || {}) },
          cn: { ...(cfgP.cn || {}) },
        };
      }

      const payload = {
        ...cfg,
        universe,
        pair_pool,
      };
      const d = await apiPost<any>("/auto-trader/config", payload);
      setCfg(d?.config || cfg);
      await load();
      setError("");
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setSaving(false);
      stopEditing(); // 保存完成后恢复自动刷新
    }
  };

  const applyMlMatrixToConfig = async () => {
    if (!cfg) return;
    // 覆盖当前配置前先恢复自动刷新，避免用户误把页面卡在编辑态。
    stopEditing();
    if (
      !confirm(
        "将 ML 矩阵选中的最优（或指定 variant）参数合并到自动交易配置，并默认开启 ML 过滤。\n若使用独立 Worker，请重启 Worker 后生效。\n是否继续？"
      )
    ) {
      return;
    }
    setMlApplyBusy(true);
    try {
      const res = await apiPost<any>("/auto-trader/research/ml-matrix/apply-to-config", {
        variant: mlApplyVariant,
        enable_ml_filter: true,
        snapshot_id: mlApplySnapshotId || undefined,
      });
      setError("");
      setSoftNotice(String(res?.message || "已应用 ML 最优参数到 AutoTrader"));
      await load(true);
    } catch (e: any) {
      let detail = String(e?.message || e);
      try {
        const j = JSON.parse(detail);
        const d = j?.detail;
        if (typeof d === "string") detail = d;
        else if (d && typeof d === "object") detail = JSON.stringify(d, null, 2);
      } catch {
        // keep
      }
      setError(`应用 ML 配置失败: ${detail}`);
    } finally {
      setMlApplyBusy(false);
    }
  };

  const applyTemplate = async (name: TemplateItem["name"]) => {
    let preview: any = null;
    try {
      preview = await apiGet<any>(`/auto-trader/template/preview?name=${encodeURIComponent(name)}`);
    } catch (e: any) {
      setError(String(e.message || e));
      return;
    }
    const diffRows = Object.entries(preview?.diff || {}).map(([k, v]: any) => {
      const from = formatDiffValue(v?.from ?? null);
      const to = formatDiffValue(v?.to ?? null);
      return `${FIELD_LABEL_MAP[k] || k}: ${from} -> ${to}`;
    });
    const diffText = diffRows.length ? diffRows.slice(0, 12).join("\n") : "无参数变化";
    if (!confirm(`模板预览：${preview?.label || name}\n\n${diffText}\n\n确认继续？`)) return;
    if (!confirm("二次确认：将写入配置并覆盖对应参数，是否执行？")) return;
    setSwitchingTemplate(true);
    try {
      await apiPost<any>("/auto-trader/template/apply", { name });
      // 父级 panel 的 onClick 会在首个 await 后冒泡触发 startEditing，导致 SWR 刷新被跳过、本地 cfg 仍含旧 active_template；保存时会把旧模板写回服务端。
      stopEditing();
      await load(true);
      setError("");
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setSwitchingTemplate(false);
    }
  };

  const exportConfig = async () => {
    try {
      const data = await apiGet<any>("/auto-trader/config/export");
      const blob = new Blob([JSON.stringify(data?.config || {}, null, 2)], { type: "application/json;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `auto-trader-config-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.json`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e: any) {
      setError(String(e.message || e));
    }
  };

  const importConfig = async (file?: File | null) => {
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text);
      await apiPost<any>("/auto-trader/config/import", { config: parsed });
      stopEditing();
      await load(true);
      setError("");
    } catch (e: any) {
      setError(`导入失败: ${String(e.message || e)}`);
    }
  };

  const rollbackConfig = async (backupId: string) => {
    let preview: any = null;
    try {
      preview = await apiGet<any>(`/auto-trader/config/rollback/preview?backup_id=${encodeURIComponent(backupId)}`);
    } catch (e: any) {
      setError(String(e.message || e));
      return;
    }
    const diffRows = Object.entries(preview?.diff || {}).map(([k, v]: any) => {
      const from = formatDiffValue(v?.from ?? null);
      const to = formatDiffValue(v?.to ?? null);
      return `${FIELD_LABEL_MAP[k] || k}: ${from} -> ${to}`;
    });
    const diffText = diffRows.length ? diffRows.slice(0, 12).join("\n") : "无参数变化";
    if (!confirm(`回滚预览 ${backupId}\n\n${diffText}\n\n确认继续？`)) return;
    if (!confirm("二次确认：将覆盖当前配置，是否执行回滚？")) return;
    try {
      await apiPost<any>("/auto-trader/config/rollback", { backup_id: backupId });
      stopEditing();
      await load(true);
      setError("");
    } catch (e: any) {
      setError(String(e.message || e));
    }
  };

  const runScan = async () => {
    if (safetyBlocksScan) {
      setError(safetyBlockMessage);
      return;
    }
    setBusy(true);
    try {
      let recoveredAfterTimeout = false;
      try {
        await apiPost<any>("/auto-trader/scan/run", {}, { timeoutMs: 12000, retries: 0 });
      } catch (startErr: any) {
        if (!isTransientRequestError(startErr)) throw startErr;
        // 超时后主动探测 worker 运行态；若在运行则视为请求大概率已被接收，避免误报失败。
        const st = await apiGet<any>("/auto-trader/status", { timeoutMs: 8000, retries: 0, cacheTtlMs: 0 });
        if (!st?.running) throw startErr;
        recoveredAfterTimeout = true;
        setError("手动扫描请求超时，已自动切换为后台跟踪模式；若 Worker 正常将很快开始扫描。");
      }
      // 手动扫描完成后需要强制刷新，避免被“编辑中”状态拦截
      await load(true);
      if (!recoveredAfterTimeout) {
        setError("");
      }
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setBusy(false);
    }
  };

  const restartWorker = async () => {
    if (!cfg) return;
    if (!cfg.enabled) {
      setError("请先开启“启用自动扫描”，再重启 Worker。");
      return;
    }
    if (safetyBlocksStart) {
      setError(safetyBlockMessage);
      return;
    }
    const confirmed = window.confirm(
      "确认启动/重启股票自动交易 Worker？该操作会连接券商，并可能按当前配置执行自动交易。"
    );
    if (!confirmed) return;
    const secondConfirmed = window.confirm(
      "二次确认：如果当前配置开启自动执行且关闭演练模式，可能提交真实订单。确认继续？"
    );
    if (!secondConfirmed) return;

    const getRestartStatus = async () => {
      try {
        return await apiGet<any>("/auto-trader/status", { timeoutMs: 15000, retries: 0, cacheTtlMs: 0 });
      } catch (err: any) {
        if (isTransientRequestError(err)) return null;
        throw err;
      }
    };

    setRestartingWorker(true);
    setError("");
    setSoftNotice("正在重启 Worker，若券商接口较慢会自动进入后台确认。");
    try {
      try {
        await apiPost<any>(
          "/setup/services/stop",
          { stop_auto_trader: true, stop_feishu_bot: false },
          { timeoutMs: 60000, retries: 0 }
        );
      } catch (stopErr: any) {
        if (!isTransientRequestError(stopErr)) throw stopErr;
        setSoftNotice("停止 Worker 响应较慢，已继续用状态轮询确认。");
      }

      let stopped = false;
      for (let i = 0; i < 20; i++) {
        const st = await getRestartStatus();
        if (st) applyStatusSnapshot(st);
        if (st && !st.running) {
          stopped = true;
          break;
        }
        await sleep(1000);
      }
      if (!stopped) {
        setSoftNotice("暂时没有确认旧 Worker 完全退出，将继续发起启动；后端有重复启动保护。");
      }

      try {
        await apiPost<any>(
          "/setup/services/start",
          { enable_auto_trader: true, start_feishu_bot: false },
          { timeoutMs: 60000, retries: 0 }
        );
      } catch (startErr: any) {
        if (!isTransientRequestError(startErr)) throw startErr;
        setSoftNotice("启动 Worker 请求超时，已切换为后台状态确认；请稍后刷新查看运行状态。");
      }

      let confirmedRunning = false;
      let latestStatus: any = null;
      for (let i = 0; i < 20; i++) {
        const st = await getRestartStatus();
        if (st) {
          latestStatus = st;
          applyStatusSnapshot(st);
        }
        if (statusLooksRunning(st)) {
          confirmedRunning = true;
          break;
        }
        await sleep(1000);
      }

      if (latestStatus) applyStatusSnapshot(latestStatus);
      await load(true).catch((err: any) => {
        if (!isTransientRequestError(err)) throw err;
      });
      setError("");
      setSoftNotice(
        confirmedRunning
          ? "Worker 已重启并确认运行，正在刷新页面状态。"
          : "重启请求已发出，正在后台继续确认状态。"
      );
      schedulePostRestartRefresh();
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setRestartingWorker(false);
    }
    return;
  };

  const managePosition = async (symbol: string, action: "import" | "unmanage" | "update_profile", profile?: string) => {
    const label = action === "import" ? "托管" : action === "update_profile" ? "更新档案" : "取消托管";
    if (!confirm(`${label} ${symbol}？\n\n股票托管第一阶段仅允许退出方向，不会自动加仓。`)) return;
    const key = `${action}:${symbol}`;
    setPositionActionBusy((prev) => ({ ...prev, [key]: true }));
    setSoftNotice(`${symbol} 正在更新托管台账，请等待券商持仓校验完成...`);
    try {
      await apiPost<any>("/auto-trader/positions/action", { action, symbol, ...(profile ? { profile } : {}) }, { timeoutMs: 30000, retries: 0 });
      // The action endpoint updates the scoped ledger. Refresh only the
      // position panel; reloading the full auto-trader bundle also scans
      // strong stocks and makes a simple adoption click feel frozen.
      void mutatePositionManagement();
      setSoftNotice(`${symbol} 已${label}`);
      setError("");
    } catch (e: any) {
      setError(`${label}失败：${String(e?.message || e)}`);
    } finally {
      setPositionActionBusy((prev) => ({ ...prev, [key]: false }));
    }
  };

  const savePositionManagementSetting = async (
    patch: Partial<NonNullable<AutoConfig["position_management"]>>,
    confirmation = ""
  ) => {
    if (!cfg || positionManagementConfigBusy) return;
    const previous = { ...(cfg.position_management || {}) };
    const next = { ...previous, ...patch };
    startEditing();
    setPositionManagementConfigBusy(true);
    setCfg({ ...cfg, position_management: next });
    setSoftNotice("正在保存持仓托管配置...");
    try {
      const result = await apiPost<any>(
        "/auto-trader/config",
        {
          position_management: next,
          ...(confirmation ? { position_management_live_confirm: confirmation } : {}),
        },
        { timeoutMs: 45000, retries: 0 }
      );
      const saved = result?.config?.position_management || next;
      setCfg((current) => current ? { ...current, position_management: saved } : current);
      void mutatePositionManagement();
      setError("");
      setSoftNotice("持仓托管配置已保存，可以执行托管操作。");
    } catch (e: any) {
      setCfg((current) => current ? { ...current, position_management: previous } : current);
      setError(`持仓托管配置保存失败：${String(e?.message || e)}`);
      setSoftNotice("");
    } finally {
      setPositionManagementConfigBusy(false);
      stopEditing();
    }
  };

  const stopWorker = async () => {
    if (!cfg) return;
    const confirmed = window.confirm(
      "确认停止股票自动交易 Worker？停止后将不再扫描或提交新的股票订单，已保存的自动交易配置不会被修改。"
    );
    if (!confirmed) return;

    const secondConfirmed = window.confirm(
      "二次确认：这只停止股票自动交易 Worker，不会停止飞书、期权 Worker 或前后端服务。确认继续？"
    );
    if (!secondConfirmed) return;

    setStoppingWorker(true);
    setError("");
    setSoftNotice("正在停止股票自动交易 Worker，并核验其退出状态。");
    try {
      try {
        await apiPost<any>(
          "/setup/services/stop",
          { stop_auto_trader: true, stop_feishu_bot: false },
          { timeoutMs: 60000, retries: 0 }
        );
      } catch (stopErr: any) {
        if (!isTransientRequestError(stopErr)) throw stopErr;
        setSoftNotice("停止请求响应较慢，正在继续核验 Worker 状态。");
      }

      let confirmedStopped = false;
      let latestStatus: any = null;
      for (let i = 0; i < 12; i++) {
        try {
          const st = await apiGet<any>("/auto-trader/status", { timeoutMs: 8000, retries: 0, cacheTtlMs: 0 });
          latestStatus = st;
          applyStatusSnapshot(st);
          if (!st?.running) {
            confirmedStopped = true;
            break;
          }
        } catch (statusErr: any) {
          if (!isTransientRequestError(statusErr)) throw statusErr;
        }
        await sleep(1000);
      }

      if (latestStatus) applyStatusSnapshot(latestStatus);
      await load(true).catch((err: any) => {
        if (!isTransientRequestError(err)) throw err;
      });
      setError("");
      setSoftNotice(
        confirmedStopped
          ? "股票自动交易 Worker 已停止；已保存的配置保持不变。"
          : "停止请求已发出，正在后台继续确认 Worker 是否完全退出。"
      );
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setStoppingWorker(false);
    }
  };

  const archiveLegacyUnscopedSignals = async () => {
    if (legacyUnscopedCount <= 0) return;
    setArchivingLegacySignals(true);
    try {
      const res = await apiPost<any>("/auto-trader/signals/archive-legacy-unscoped", {}, { timeoutMs: 12000, retries: 0 });
      await load(true);
      setError(`已归档旧无账户信号 ${Number(res?.archived_count || 0)} 条。`);
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setArchivingLegacySignals(false);
    }
  };

  const toggleStrategy = (name: string) => {
    if (!cfg) return;
    const s = new Set(cfg.strategies || []);
    if (s.has(name)) s.delete(name);
    else s.add(name);
    setCfg({ ...cfg, strategies: Array.from(s) });
  };

  const patchStrategyParam = (strategyName: string, paramKey: string, raw: string) => {
    if (!cfg) return;
    startEditing();
    const base = { ...(cfg.strategy_params_map || {}) };
    const prev = (
      base[strategyName] && typeof base[strategyName] === "object" ? base[strategyName] : {}
    ) as Record<string, unknown>;
    const cur = { ...prev };
    const t = raw.trim();
    if (t === "") delete cur[paramKey];
    else {
      const n = Number(t);
      if (!Number.isFinite(n)) return;
      cur[paramKey] = n;
    }
    if (Object.keys(cur).length === 0) delete base[strategyName];
    else base[strategyName] = cur;
    setCfg({ ...cfg, strategy_params_map: base });
  };

  const resetStrategyParams = (strategyName: string) => {
    if (!cfg) return;
    startEditing();
    const base = { ...(cfg.strategy_params_map || {}) };
    delete base[strategyName];
    setCfg({ ...cfg, strategy_params_map: base });
  };

  const paramKeysForStrategy = (name: string): string[] => {
    const opt = strategyOptions.find((x) => x.name === name);
    const defaults = opt?.default_params;
    const saved = cfg?.strategy_params_map?.[name];
    const keys = new Set<string>();
    if (defaults && typeof defaults === "object") Object.keys(defaults).forEach((k) => keys.add(k));
    if (saved && typeof saved === "object") Object.keys(saved).forEach((k) => keys.add(k));
    return Array.from(keys).sort();
  };

  const displayParamInputValue = (name: string, key: string): string => {
    const opt = strategyOptions.find((x) => x.name === name);
    const defaults = (opt?.default_params || {}) as Record<string, unknown>;
    const saved = cfg?.strategy_params_map?.[name] as Record<string, unknown> | undefined;
    const hasSaved = saved && Object.prototype.hasOwnProperty.call(saved, key);
    const v = hasSaved ? saved![key] : defaults[key];
    if (v === undefined || v === null) return "";
    const n = Number(v);
    return Number.isFinite(n) ? String(n) : String(v);
  };

  const strategyCandidates = strategyOptions.length
    ? strategyOptions.map((x) => x.name)
    : Array.from(new Set(cfg?.strategies || []));

  const confirmSignal = async (signalId: string) => {
    if (!workerUiRunning) {
      setError("Worker 当前未运行，确认请求不会提交订单。请先启动 Worker 后重试。");
      return;
    }
    setConfirming((x) => ({ ...x, [signalId]: true }));
    try {
      const previewRes = await apiGet<any>(`/auto-trader/signals/${encodeURIComponent(signalId)}/confirm-preview`);
      const preview = previewRes?.preview || {};
      const lines = [
        `Confirm order for signal ${signalId}?`,
        "",
        `Symbol: ${preview.symbol || "-"}`,
        `Side: ${preview.action === "buy" ? "Buy" : preview.action === "sell" ? "Sell" : preview.action || "-"}`,
        `Requested quantity: ${preview.requested_quantity ?? "-"}`,
        `Submitted quantity: ${preview.submitted_quantity ?? "-"}`,
        `Reference price: ${preview.price ?? "-"}`,
        `Estimated order value: ${preview.estimated_order_value ?? "-"}`,
      ];
      if (preview.account_id || preview.broker_provider) {
        lines.push(`Execution account: ${preview.account_id || "-"} / ${preview.broker_provider || "-"}`);
      }
      if (preview.quantity_adjusted) lines.push(`Quantity clipped by: ${preview.risk_quantity?.binding_limit || "risk"}`);
      if (preview.action === "sell" && preview.risk_quantity) {
        lines.push(`Live available position: ${preview.risk_quantity.available_quantity ?? 0}`);
        if (preview.risk_quantity.position_checked_at) {
          lines.push(`Position checked at: ${preview.risk_quantity.position_checked_at}`);
        }
      }
      const precheckReason = preview.passed === false && preview.error === "positions_unavailable"
        ? `持仓接口暂不可用：${preview.positions_error || "请检查券商连接和 Access Token"}`
        : (preview.reason || preview.error || "unknown");
      if (preview.passed === false) {
        lines.push("", `Precheck failed: ${precheckReason}`);
      }
      if (!confirm(lines.join("\n"))) return;
      if (preview.passed === false) {
        setError(`预检未通过，未提交订单：${precheckReason}`);
        return;
      }
      let token = l3ConfirmationToken.trim();
      if (!token && typeof window !== "undefined") {
        token = (window.prompt("请输入 L3 确认 Token") || "").trim();
        if (token) setL3ConfirmationToken(token);
      }
      if (!token) {
        setError("L3 确认 Token 不能为空，请输入后再确认下单。");
        return;
      }
      const confirmResult = await apiPost<any>(
        `/auto-trader/signals/${encodeURIComponent(signalId)}/confirm`,
        { confirmation_token: token }
      );
      if (confirmResult?.ok === false) {
        throw new Error(String(confirmResult?.error || "确认下单失败"));
      }
      setSoftNotice(
        confirmResult?.queued
          ? "确认请求已写入 Worker 队列，正在等待 Worker 回写执行结果…"
          : "确认请求已提交，正在刷新信号状态。"
      );
      setError("");
      // The API may acknowledge the file queue before the Worker consumes it.
      // Poll the signal itself for a bounded period so a dead/mismatched
      // Worker cannot leave the page looking frozen indefinitely.
      let terminal: any = null;
      for (let attempt = 0; attempt < 20; attempt += 1) {
        await new Promise((resolve) => setTimeout(resolve, 1500));
        try {
          const snapshot = await apiGet<any>("/auto-trader/signals?status=all", { timeoutMs: 8000, retries: 0, cacheTtlMs: 0 });
          const row = (snapshot?.items || []).find((x: any) => String(x?.signal_id || "") === signalId);
          const status = String(row?.status || "").toLowerCase();
          if (row && status && !["pending", "executing"].includes(status)) {
            terminal = row;
            break;
          }
          if (status === "executing") setSoftNotice("Worker 已接收确认请求，正在提交卖单…");
        } catch {
          // A transient refresh failure should not turn a successfully queued
          // confirmation into a false error; the timeout below remains clear.
        }
      }
      if (terminal) {
        const status = String(terminal.status || "").toLowerCase();
        if (["submitted", "executed", "filled"].includes(status)) {
          setSoftNotice(`卖单已提交（${terminal.order_id || "订单号待回写"}），请查看订单记录。`);
        } else {
          setError(`确认下单未成功：${terminal.error || status || "Worker 返回失败"}`);
          setSoftNotice("");
        }
      } else {
        setError("确认请求已入队，但 30 秒内 Worker 未回写执行结果；请检查 Worker 状态、账号上下文和诊断日志。未确认已提交卖单。");
        setSoftNotice("");
      }
      await load();
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setConfirming((x) => ({ ...x, [signalId]: false }));
    }
  };

  const syncSignalOrder = async (signalId: string) => {
    setOrderActionBusy((x) => ({ ...x, [`sync:${signalId}`]: true }));
    try {
      const res = await apiPost<any>(`/auto-trader/signals/${encodeURIComponent(signalId)}/sync`, {});
      await load();
      const result = res?.result || {};
      setError(result?.ok === false ? String(result?.error || "订单同步失败") : "");
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setOrderActionBusy((x) => ({ ...x, [`sync:${signalId}`]: false }));
    }
  };

  const runReadonlyDiagnostics = async () => {
    const symbol = (cfg?.universe?.us || []).find(Boolean) || "QQQ.US";
    setReadonlyDiagBusy(true);
    try {
      const res = await apiGet<any>(`/auto-trader/diagnostics/readonly?symbol=${encodeURIComponent(symbol)}`, {
        timeoutMs: 45000,
        retries: 0,
        cacheTtlMs: 0,
      });
      setReadonlyDiag(res);
      setError("");
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setReadonlyDiagBusy(false);
    }
  };

  const resolveSignalOrder = async (signalId: string, resolution: "reviewed" | "ignored" | "failed" | "cancelled") => {
    const note = window.prompt(`Mark ${signalId} as ${resolution}. Optional note:`, "");
    if (note === null) return;
    setOrderActionBusy((x) => ({ ...x, [`resolve:${signalId}`]: true }));
    try {
      await apiPost<any>(`/auto-trader/signals/${encodeURIComponent(signalId)}/resolve`, {
        resolution,
        note,
        sync_first: true,
      });
      await load();
      setError("");
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setOrderActionBusy((x) => ({ ...x, [`resolve:${signalId}`]: false }));
    }
  };

  return (
    <PageShell>
      <div className="panel border-cyan-500/20 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-indigo-950/30">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-1">
            <h1 className="text-2xl font-bold tracking-tight text-white">Auto Trader 控制台</h1>
            <p className="text-sm text-slate-300">
              {cfg?.auto_execute ? "全自动交易模式" : "半自动交易模式"} · 策略择优 · ETF 配对组合 · 风控保护
            </p>
          </div>
          <div className="flex flex-wrap gap-2 pt-1">
            <span
              className={`inline-flex items-center rounded-full px-3 py-1 text-xs font-medium ${
                workerUiRunning
                  ? "bg-emerald-500/20 text-emerald-400 ring-1 ring-emerald-500/30"
                  : "bg-slate-500/20 text-slate-400 ring-1 ring-slate-500/30"
              }`}
            >
              {workerUiRunning ? "运行中" : "未运行"}
            </span>
            <span className="inline-flex items-center rounded-full bg-blue-500/20 px-3 py-1 text-xs font-medium text-blue-300 ring-1 ring-blue-500/30">
              {cfg?.enabled ? "自动扫描已启用" : "自动扫描未启用"}
            </span>
            <span className="inline-flex items-center rounded-full bg-fuchsia-500/20 px-3 py-1 text-xs font-medium text-fuchsia-300 ring-1 ring-fuchsia-500/30">
              {cfg?.pair_mode ? "ETF配对模式" : "强势股模式"}
            </span>
            {cfg?.auto_execute ? (
              <span className="inline-flex items-center rounded-full bg-amber-500/20 px-3 py-1 text-xs font-medium text-amber-300 ring-1 ring-amber-500/30">
                全自动
              </span>
            ) : (
              <span className="inline-flex items-center rounded-full bg-slate-500/20 px-3 py-1 text-xs font-medium text-slate-300 ring-1 ring-slate-500/30">
                半自动
              </span>
            )}
            <div className="ml-1 inline-flex rounded-lg border border-slate-700/80 bg-slate-900/70 p-0.5">
              <button
                type="button"
                onClick={() => setCompactMode(true)}
                className={`rounded-md px-2 py-1 text-xs transition ${
                  compactMode ? "bg-cyan-500/20 text-cyan-200" : "text-slate-400 hover:text-slate-200"
                }`}
                title="聚焦常用参数，隐藏大部分高级设置"
              >
                简洁模式
              </button>
              <button
                type="button"
                onClick={() => setCompactMode(false)}
                className={`rounded-md px-2 py-1 text-xs transition ${
                  !compactMode ? "bg-indigo-500/20 text-indigo-200" : "text-slate-400 hover:text-slate-200"
                }`}
                title="显示全部参数与高级配置"
              >
                专家模式
              </button>
            </div>
          </div>
        </div>
        <div className="mt-4 grid grid-cols-2 gap-3 md:grid-cols-6">
      <SummaryCard title="待确认信号" valueClassName="text-amber-300">{actionableSignals.length}</SummaryCard>
          <SummaryCard title="已执行信号" valueClassName="text-emerald-300">{executedSignals.length}</SummaryCard>
          <SummaryCard title="今日交易">
            {status?.daily_trade_count ?? 0} / {cfg?.max_daily_trades ?? 5}
          </SummaryCard>
          <SummaryCard title="本轮强势股">
            {enabledMarkets.length > 1
              ? enabledMarkets.map((market) => `${marketNames[market]} ${Number((status as any)?.last_scan_summary_by_market?.[market]?.strong_count ?? (status as any)?.last_scan_summary_by_market?.[market]?.strong_stocks?.length ?? 0)}`).join(" · ")
              : Math.max(
                  Number(scanDiagnostics?.strong_count ?? 0),
                  liveStrongStocks.length,
                  Number((status as any)?.last_scan_summary?.strong_count ?? 0)
                )}
          </SummaryCard>
          <div className={SUMMARY_CARD_CLS}>
            <div className={SUB_TITLE_CLS}>上次扫描</div>
            <div className="mt-1 text-sm font-semibold text-slate-200">{formatTime(status?.last_scan_at)}</div>
          </div>
          <div className={SUMMARY_CARD_CLS}>
            <div className={SUB_TITLE_CLS}>API健康(5分钟)</div>
            {apiHealth ? (
              <div className="space-y-1">
                <div
                  className={`mt-1 text-sm font-semibold ${
                    apiHealth.error_rate_pct <= 5
                      ? "text-emerald-300"
                      : apiHealth.error_rate_pct <= 20
                        ? "text-amber-300"
                        : "text-rose-300"
                  }`}
                >
                  错误率 {apiHealth.error_rate_pct}%
                </div>
                <div className="text-xs text-slate-300">p95: {apiHealth.p95_ms}ms</div>
                <div className="text-xs text-slate-400">
                  样本 {apiHealth.total} / 连接异常 {apiHealth.connection_errors}
                </div>
                <div className="text-[11px] text-slate-400">
                  US {apiHealth.markets?.us?.error_rate_pct ?? "-"}% · HK {apiHealth.markets?.hk?.error_rate_pct ?? "-"}% · CN {apiHealth.markets?.cn?.error_rate_pct ?? "-"}%
                </div>
              </div>
            ) : (
              <div className="mt-1 text-xs text-slate-400">暂无数据</div>
            )}
          </div>
        </div>
      </div>

      {error ? (
        <div className="panel border-rose-200 bg-rose-50 text-rose-700">
          <div className={SUB_TITLE_CLS}>错误信息</div>
          <div className="mt-1 text-sm">{error}</div>
        </div>
      ) : null}
      {!error && softNotice ? (
        <div className="panel border-amber-300/60 bg-amber-50 text-amber-800">
          <div className={SUB_TITLE_CLS}>提示</div>
          <div className="mt-1 text-sm">{softNotice}</div>
        </div>
      ) : null}

      <div className="panel space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className={PANEL_TITLE_CLS}>实盘链路诊断</div>
            <div className="mt-1 text-xs text-slate-500">只读体检不会启动 Worker、不会提交订单。</div>
          </div>
          <button
            type="button"
            className="rounded-lg border border-cyan-500/40 px-3 py-2 text-xs font-medium text-cyan-200 hover:bg-cyan-500/10 disabled:opacity-50"
            onClick={runReadonlyDiagnostics}
            disabled={readonlyDiagBusy }
          >
            {readonlyDiagBusy ? "体检中..." : "只读体检"}
          </button>
        </div>
        <div className="grid gap-2 text-xs text-slate-300 md:grid-cols-5">
          {liveChainRows.map((row) => (
            <div
              key={row.label}
              className={`rounded-lg border p-3 ${
                row.ok ? "border-emerald-500/30 bg-emerald-950/10" : "border-amber-500/40 bg-amber-950/20"
              }`}
            >
              <div className="text-slate-500">{row.label}</div>
              <div className={row.ok ? "mt-1 font-medium text-emerald-300" : "mt-1 font-medium text-amber-200"}>
                {row.value}
              </div>
              <div className="mt-1 break-all text-slate-400">{row.detail}</div>
            </div>
          ))}
        </div>
        {readonlyDiag?.items?.length ? (
          <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3 text-xs text-slate-300">
            <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-400">
              <span>
                体检标的：<span className="text-slate-200">{readonlyDiag.symbol || "-"}</span>
              </span>
              <span>
                时间：<span className="text-slate-200">{formatTime(readonlyDiag.checked_at)}</span>
              </span>
            </div>
            <div className="mt-2 grid gap-2 md:grid-cols-3">
              {readonlyDiag.items.map((x: any) => (
                <div
                  key={x.name}
                  className={`rounded border p-2 ${
                    x.ok
                      ? "border-emerald-500/30 bg-emerald-950/10"
                      : x.skipped
                        ? "border-slate-600/60 bg-slate-900/50"
                        : "border-amber-500/40 bg-amber-950/20"
                  }`}
                >
                  <div className="text-slate-500">{x.name}</div>
                  <div className={x.ok ? "mt-1 text-emerald-300" : x.skipped ? "mt-1 text-slate-300" : "mt-1 text-amber-200"}>
                    {x.value || "-"}
                  </div>
                  <div className="mt-1 max-h-20 overflow-auto break-all text-slate-500">
                    {typeof x.detail === "string" ? x.detail : safeStringify(x.detail)}
                  </div>
                </div>
              ))}
            </div>
          </div>
        ) : null}
        <div className="grid gap-2 text-xs text-slate-400 md:grid-cols-3">
          <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3">
            <div className="text-slate-500">策略实际配置</div>
            <div className="mt-1 text-slate-200">
              {formatEntryRuleName(cfg?.entry_rule)} · {klineLabel(cfg?.kline)}
            </div>
            <div className="mt-1">
              模板 {formatTemplateName(cfg?.active_template || "custom")} · {cfg?.signal_relaxed_mode ? "宽松" : "严格"}
            </div>
          </div>
          <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3">
            <div className="text-slate-500">最近完整扫描</div>
            <div className="mt-1 text-slate-200">{formatTime(status?.last_scan_summary?.scan_time)}</div>
            <div className="mt-1">
              跳过：无信号 {status?.last_scan_summary?.skipped?.no_signal ?? 0} / 风控 {status?.last_scan_summary?.skipped?.duplicate_guard ?? 0} / ML {status?.last_scan_summary?.skipped?.ml_filter ?? 0}
            </div>
            <div className="mt-1">
              API列表 {formatTime(scanDiagnostics?.scan_time || null)} · Worker {formatTime(scanDiagnostics?.worker_last_scan_summary_at || null)}
            </div>
          </div>
          <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3">
            <div className="text-slate-500">最近订单异常</div>
            {latestOrderIssues.length ? (
              <div className="mt-1 space-y-1">
                {latestOrderIssues.map((s) => (
                  <div key={`diag-${s.signal_id}`} className="truncate" title={orderDiagnosticText(s) || s.error || ""}>
                    <span className="text-cyan-300">{s.symbol}</span> · {s.status} · {orderDiagnosticText(s) || humanizeReason(s.error)}
                  </div>
                ))}
              </div>
            ) : (
              <div className="mt-1 text-emerald-300">暂无需要处理的订单</div>
            )}
          </div>
        </div>
      </div>

      {safety ? (
        <div
          className={`panel space-y-3 ${
            safety.level === "danger"
              ? "border-rose-500/40 bg-rose-950/20"
              : safety.level === "warn"
                ? "border-amber-500/40 bg-amber-950/20"
                : "border-emerald-500/30 bg-emerald-950/10"
          }`}
        >
          <div className="flex flex-wrap items-start justify-between gap-3">
            <div>
              <div className={PANEL_TITLE_CLS}>实盘安全闸门</div>
              <div className="mt-1 text-sm text-slate-300">
                {safety.can_start_worker === false ? (
                  <span className="text-rose-300">启动已拦截</span>
                ) : (
                  <span className="text-emerald-300">允许启动</span>
                )}
                <span className="mx-2 text-slate-600">|</span>
                owner <span className="text-slate-100">{safety.account?.owner_id || "-"}</span>
                <span className="mx-2 text-slate-600">|</span>
                account <span className="text-slate-100">{safety.account?.account_id || "-"}</span>
                <span className="mx-2 text-slate-600">|</span>
                broker <span className="text-slate-100">{safety.account?.broker_provider || "-"}</span>
              </div>
            </div>
            {legacyUnscopedCount > 0 ? (
              <button
                className="rounded-lg border border-amber-400/50 bg-amber-500/15 px-3 py-2 text-xs font-medium text-amber-100 hover:bg-amber-500/25 disabled:opacity-50"
                onClick={archiveLegacyUnscopedSignals}
                disabled={archivingLegacySignals || restartingWorker || busy}
                title={safety.legacy_unscoped_signals?.archive_path || undefined}
              >
                {archivingLegacySignals ? "归档中..." : `归档旧无账户信号 ${legacyUnscopedCount}`}
              </button>
            ) : null}
          </div>
          <div className="grid gap-2 text-xs text-slate-300 md:grid-cols-3">
            <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3">
              <div className="text-slate-500">账户连接</div>
              <div className={safety.account?.account_connected ? "mt-1 text-emerald-300" : "mt-1 text-rose-300"}>
                {safety.account?.status || "-"}
              </div>
              <div className="mt-1 text-slate-500">
                quote {safety.account?.quote_ready ? "ready" : "-"} · trade {safety.account?.trade_ready ? "ready" : "-"}
              </div>
            </div>
            <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3">
              <div className="text-slate-500">旧信号</div>
              <div className={legacyUnscopedCount > 0 ? "mt-1 text-rose-300" : "mt-1 text-emerald-300"}>
                unscoped {legacyUnscopedCount}
              </div>
              <div className="mt-1 truncate text-slate-500">
                {safety.legacy_unscoped_signals?.symbols?.slice(0, 5).join(", ") || "clean"}
              </div>
            </div>
            <div className="rounded-lg border border-slate-700/70 bg-slate-950/40 p-3">
              <div className="text-slate-500">启动保护</div>
              <div className={safety.autostart_on_api_boot ? "mt-1 text-rose-300" : "mt-1 text-emerald-300"}>
                API boot autostart {safety.autostart_on_api_boot ? "on" : "off"}
              </div>
              <div className="mt-1 text-slate-500">
                auto_execute {safety.auto_execute ? "on" : "off"} · dry_run {safety.dry_run_mode ? "on" : "off"}
              </div>
            </div>
          </div>
          {safetyBlockingChecks.length > 0 ? (
            <div className="space-y-1 text-xs">
              {safetyBlockingChecks.map((check, idx) => (
                <div key={`${check.id || "check"}-${idx}`} className="text-rose-200">
                  {check.message || check.id}
                  {typeof check.count === "number" ? ` (${check.count})` : ""}
                  {check.error ? ` · ${check.error}` : ""}
                </div>
              ))}
            </div>
          ) : (
            <div className="text-xs text-emerald-300">当前没有阻断项；自动卖出只会处理本 worker 管理的持仓。</div>
          )}
        </div>
      ) : null}

      {(() => {
        const pm = positionManagement || status?.position_management;
        const items = Array.isArray(pm?.items) ? pm.items : [];
        const pmCfg = { ...(pm?.config || {}), ...(cfg?.position_management || {}) };
        // The config request is authoritative; the independently refreshed
        // position snapshot can briefly contain the previous switch value.
        const serverAllowsImport = Boolean(pmCfg.allow_import);
        const counts = pm?.counts || {};
        const maxImportedPositions = Math.max(1, Math.min(200, Number(pmCfg.max_imported_positions || 10)));
        const managedCount = Number(counts.managed || 0);
        return (
          <div className="panel space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className={PANEL_TITLE_CLS}>股票持仓托管</div>
                <div className="mt-1 text-xs text-slate-400">
                  默认只读；人工确认后才可接管外部持仓。第一阶段仅支持退出托管，不会自动加仓。
                </div>
              </div>
              <div className="text-xs text-slate-400">
                Worker {counts.worker_managed || 0} · 已托管 {counts.managed || 0} · 未托管 {counts.unmanaged || 0}
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <span className={`rounded-full border px-2 py-1 ${pmCfg.enabled ? "border-amber-500/40 text-amber-200" : "border-slate-700 text-slate-400"}`}>
                退出托管配置 {pmCfg.enabled ? "已开启" : "未开启"}
              </span>
              <span className={`rounded-full border px-2 py-1 ${pmCfg.execution_enabled ? "border-rose-500/40 text-rose-200" : "border-slate-700 text-slate-400"}`}>
                退出执行 {pmCfg.execution_enabled ? "已授权" : "未授权"}
              </span>
              <span className="rounded-full border border-slate-700 px-2 py-1 text-slate-400">
                导入 {pmCfg.allow_import ? "已允许" : "需先在配置中开启"}
              </span>
              <span className={`rounded-full border px-2 py-1 ${managedCount >= maxImportedPositions ? "border-amber-500/40 text-amber-200" : "border-slate-700 text-slate-400"}`}>
                托管容量 {managedCount} / {maxImportedPositions}
              </span>
              <span className="text-slate-500">账户：{pm?.account_context?.account_id || "-"} · 券商：{pm?.account_context?.broker_provider || "-"}</span>
            </div>
            <div className="rounded-lg border border-cyan-500/20 bg-cyan-950/10 p-3 text-xs text-cyan-100/80">
              已接入退出信号计算。外部仓位始终只允许卖出且不超过托管数量；启用真实退出执行前必须在本地配置中输入二次确认短语。
            </div>
            {positionManagementError ? (
              <div className="rounded-lg border border-rose-500/30 bg-rose-950/20 p-3 text-xs text-rose-200">
                托管面板读取失败：{String(positionManagementError?.message || positionManagementError)}。请检查账户连接后点击刷新。
              </div>
            ) : !positionManagement ? (
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/30 p-3 text-xs text-slate-400">
                {positionManagementRefreshing ? "正在读取券商持仓..." : "正在准备托管面板..."}
              </div>
            ) : null}
            {positionManagement && !pm?.available ? (
              <div className="rounded-lg border border-amber-500/30 bg-amber-950/20 p-3 text-xs text-amber-200">
                当前无法读取券商持仓，仅显示历史托管台账；不会执行任何接管动作。
              </div>
            ) : positionManagement && items.length === 0 ? (
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/30 p-3 text-xs text-slate-500">当前账户没有可展示的股票持仓。</div>
            ) : (
              <div className="overflow-x-auto rounded-lg border border-slate-700/70">
                <table className="min-w-full text-left text-xs">
                  <thead className="bg-slate-900/70 text-slate-500">
                    <tr>
                      <th className="px-3 py-2">标的</th>
                      <th className="px-3 py-2">数量</th>
                      <th className="px-3 py-2">成本 / 现价</th>
                      <th className="px-3 py-2">状态</th>
                      <th className="px-3 py-2 text-right">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((row: any) => {
                      const symbol = String(row?.symbol || "");
                      const state = String(row?.management_state || "unmanaged");
                      const action = state === "managed" || state === "missing_at_broker" ? "unmanage" : "import";
                      const profileId = String(row?.management_profile || "");
                      const busyKey = `${action}:${symbol}`;
                      return (
                        <tr key={symbol} className="border-t border-slate-800/80">
                          <td className="px-3 py-2 font-medium text-slate-200">{symbol}</td>
                          <td className="px-3 py-2 text-slate-300">{row?.quantity ?? 0}</td>
                          <td className="px-3 py-2 text-slate-400">{row?.cost_price ?? "-"} / {row?.current_price ?? "-"}<div className="mt-1 text-[10px] text-slate-500">浮盈亏 {row?.unrealized_pnl == null ? "-" : Number(row.unrealized_pnl).toFixed(2)} · 对账 {row?.reconciliation_status || "-"}</div></td>
                          <td className="px-3 py-2">
                            <span className={state === "managed" ? "text-amber-200" : state === "worker_managed" ? "text-emerald-300" : state === "missing_at_broker" ? "text-rose-300" : "text-slate-400"}>
                              {state === "managed" ? "已托管" : state === "worker_managed" ? "Worker 托管" : state === "missing_at_broker" ? "券商未返回" : "未托管"}
                            </span>
                          </td>
                          <td className="px-3 py-2 text-right">
                            {state === "worker_managed" ? null : (
                              <div className="flex flex-wrap items-center justify-end gap-1">
                              {state === "managed" ? (
                                <select
                                  className="rounded border border-slate-700 bg-slate-950 px-2 py-1 text-[11px] text-slate-300"
                                  value={profileId}
                                  onChange={(event) => void managePosition(symbol, "update_profile", event.target.value)}
                                  disabled={Boolean(positionActionBusy[`update_profile:${symbol}`])}
                                  aria-label={`${symbol} 托管档案`}
                                >
                                  {(Array.isArray(pm?.profiles) ? pm.profiles : []).map((profile: any) => <option key={String(profile.id)} value={String(profile.id)}>{String(profile.label || profile.id)}</option>)}
                                </select>
                              ) : null}
                              <button
                                type="button"
                                className="rounded border border-cyan-500/40 px-2 py-1 text-cyan-200 hover:bg-cyan-500/10 disabled:opacity-50"
                                disabled={positionManagementConfigBusy || Boolean(positionActionBusy[busyKey])} title={positionManagementConfigBusy ? "正在保存托管配置" : action === "import" && !serverAllowsImport ? "请先开启上方的外部持仓导入开关" : undefined}
                                onClick={() => {
                                  if (action === "import" && !serverAllowsImport) {
                                    setError("请先开启“允许人工导入外部股票持仓”，等待显示保存成功后再执行托管。");
                                    return;
                                  }
                                  void managePosition(symbol, action as "import" | "unmanage");
                                }}
                              >
                                {positionActionBusy[busyKey] ? "处理中..." : action === "import" ? "托管" : state === "missing_at_broker" ? "清理台账" : "取消托管"}
                              </button>
                              </div>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        );
      })()}

      {cfg?.enabled && !workerUiRunning && !restartingWorker ? (
        <div className="panel border-amber-500/40 bg-amber-950/30 text-amber-100">
          <div className="text-sm font-medium text-amber-200">独立 Worker 未在运行</div>
          <p className="mt-1 text-xs text-amber-100/90">
            配置里已启用自动扫描，但扫描/下单在<strong className="text-amber-200">独立进程</strong>中执行。请<strong>保存一次配置</strong>（或重启
            API）以自动拉起 Supervisor；也可到{" "}
            <Link href="/setup" className="text-cyan-300 underline hover:text-cyan-200">
              设置 → 启动服务
            </Link>{" "}
            手动启动自动交易进程。仅启动 API 不会持续更新「worker 更新时间」。
          </p>
        </div>
      ) : null}

      <div className="panel space-y-3">
        <div className={PANEL_TITLE_CLS}>运行状态</div>
        <div className="text-sm">
          扫描线程：{workerUiRunning ? <span className="text-emerald-400">运行中</span> : <span className="text-slate-400">未运行</span>}
          <span className="ml-2 text-xs text-slate-500">
            （Worker 定时调度；与下方「跳过统计」是否递增无必然关系）
          </span>
        </div>
        {(() => {
          const lss = (status as any)?.last_scan_summary;
          if (!lss?.scan_time) return null;
          const n =
            typeof lss.buy_scan_target_count === "number"
              ? lss.buy_scan_target_count
              : lss.pair_mode
                ? undefined
                : typeof lss.strong_count === "number"
                  ? lss.strong_count
                  : undefined;
          return (
            <div className="text-xs text-slate-400">
              上轮买入扫描队列标的数：
              <span className="text-slate-200">{n === undefined ? "—" : n}</span>
              {lss.pair_mode ? (
                <span className="text-slate-500">（配对模式，取自 pair_pool）</span>
              ) : (
                <span className="text-slate-500">（非配对：来自强势股筛选结果）</span>
              )}
            </div>
          );
        })()}
        <div className="text-sm">交易模式：{cfg?.auto_execute ? <span className="text-amber-400">全自动（信号生成后立即执行）</span> : <span className="text-slate-400">半自动（需人工确认）</span>}</div>
        <div className="text-sm">演练模式：{cfg?.dry_run_mode ? <span className="text-fuchsia-300">开启（只生成信号，不下单）</span> : <span className="text-slate-400">关闭</span>}</div>
        <div className="text-sm">
          Research 分配（执行层）：
          {cfg?.research_allocation_enabled ? (
            <span className="text-cyan-300">配置已开启</span>
          ) : (
            <span className="text-slate-400">关闭</span>
          )}
          {" · "}
          上轮扫描：
          <span className="text-slate-200">
            {formatResearchAllocReason((status as any)?.last_scan_summary?.research_allocation?.scan_reason)}
          </span>
          {(status as any)?.last_scan_summary?.research_allocation?.scan_applied ? (
            <span className="text-emerald-300">
              {" "}
              （已应用 · 表内标的数 {(status as any)?.last_scan_summary?.research_allocation?.weights_symbol_count ?? 0}）
            </span>
          ) : null}
          {(status as any)?.last_scan_summary?.research_allocation?.snapshot_meta?.generated_at ? (
            <span className="text-xs text-slate-500">
              {" "}
              · 快照 {formatTime((status as any).last_scan_summary.research_allocation.snapshot_meta.generated_at)}
            </span>
          ) : null}
        </div>
        {(status as any)?.research_allocation?.worker_last ? (
          <div className="text-xs text-slate-500">
            Worker 最近分配上下文：{formatResearchAllocReason((status as any).research_allocation.worker_last.reason)} · 标的数{" "}
            {(status as any).research_allocation.worker_last.symbol_count ?? "-"}
          </div>
        ) : null}
        <div className="text-sm">当前入场规则：<span className="text-cyan-300">{formatEntryRuleName(cfg?.entry_rule)}</span></div>
        <div className="text-sm">配置模板：<span className="text-slate-300">{formatTemplateName(cfg?.active_template || "custom")}</span></div>
        <div className="text-sm">信号模式：{cfg?.signal_relaxed_mode ? <span className="text-cyan-300">宽松（当前为buy即触发）</span> : <span className="text-slate-300">严格（仅新触发 buy）</span>}</div>
        <div className="text-sm">自动卖出：{cfg?.auto_sell_enabled ? <span className="text-rose-300">开启</span> : <span className="text-slate-400">关闭</span>}</div>
        <div className="text-sm">上次扫描：{formatTime(status?.last_scan_at)}</div>
        <div className="text-sm">
          连续无信号：<span className="text-amber-300">{status?.consecutive_no_signal_rounds ?? 0}</span>
          {" | "}
          观察模式：{cfg?.observer_mode_enabled !== false ? <span className="text-emerald-300">开启</span> : <span className="text-slate-400">关闭</span>}
          {" | "}
          阈值N：<span className="text-cyan-300">{cfg?.observer_no_signal_rounds ?? 3}</span>
        </div>
        <div className="text-sm">
          连亏停机：
          {status?.consecutive_loss_stop_enabled === false ? (
            <span className="text-slate-400">关闭</span>
          ) : (
            <span className={status?.consecutive_loss_stop_triggered ? "text-rose-300" : "text-emerald-300"}>
              {status?.consecutive_loss_stop_triggered ? "已触发" : "监控中"}
            </span>
          )}
          {" | "}
          连亏计数：<span className="text-amber-300">{status?.consecutive_loss_count ?? 0}</span> /{" "}
          <span className="text-cyan-300">{status?.consecutive_loss_stop_count ?? 3}</span>
          {" | "}
          最近估算盈亏：<span className="text-slate-300">{typeof status?.last_trade_pnl_estimate === "number" ? status.last_trade_pnl_estimate.toFixed(2) : "-"}</span>
        </div>
        {status?.consecutive_loss_stop_reason ? (
          <div className="text-xs text-rose-300">
            连亏停机原因：{status.consecutive_loss_stop_reason}
            {status?.consecutive_loss_stop_at ? `（${formatTime(status.consecutive_loss_stop_at)}）` : ""}
          </div>
        ) : null}
        {status?.last_observer_push_at ? (
          <div className="text-xs text-slate-400">上次观察提示推送：{formatTime(status.last_observer_push_at)}</div>
        ) : null}
        {(() => {
          const restoredMeta = (status?.restored_open_positions_meta || (status as any)?.runtime?.worker?.restored_open_positions_meta || null) as RestoredOpenPositionsMeta | null;
          const restored = Boolean(restoredMeta?.restored);
          const restoredRows = restored
            ? (((status?.restored_open_positions || (status as any)?.runtime?.worker?.restored_open_positions || []) as RestoredOpenPositionItem[]) || [])
            : [];
          const snapshotPath = (status?.open_state_snapshot_path || (status as any)?.runtime?.worker?.open_state_snapshot_path || null) as string | null;
          const runtimeWorker = ((status as any)?.runtime?.worker || {}) as Record<string, unknown>;
          const ownerId = String(restoredMeta?.owner_id || (status as any)?.owner_id || runtimeWorker.owner_id || "-");
          const accountId = String(restoredMeta?.account_id || (status as any)?.account_id || runtimeWorker.account_id || "-");
          const brokerProvider = String(restoredMeta?.broker_provider || (status as any)?.broker_provider || runtimeWorker.broker_provider || "-");
          return (
            <div className="rounded-lg border border-slate-700/70 bg-slate-900/50 p-3 text-xs text-slate-300">
              <div className="font-medium text-slate-200">断连恢复</div>
              <div className="mt-1 text-sm">
                {restored ? <span className="text-emerald-300">本次启动已恢复</span> : <span className="text-slate-400">本次启动未恢复</span>}
              </div>
              <div className="mt-1 text-slate-400">
                来源 <span className="text-slate-200">{restoredMeta?.source || "-"}</span>
                {" | "}
                数量 <span className="text-slate-200">{typeof restoredMeta?.count === "number" ? restoredMeta.count : restoredRows.length}</span>
                {" | "}
                快照 <span className="text-slate-200">{formatTime(restoredMeta?.saved_at || null)}</span>
              </div>
              <div className="mt-1 break-all text-slate-400">
                owner <span className="text-slate-200">{ownerId}</span>
                {" | "}
                account <span className="text-slate-200">{accountId}</span>
                {" | "}
                broker <span className="text-slate-200">{brokerProvider}</span>
              </div>
              {restoredMeta?.reason ? (
                <div className="mt-1 text-amber-300">
                  恢复保护：{restoredMeta.reason}
                  {restoredMeta.snapshot_account_id ? ` | snapshot_account ${restoredMeta.snapshot_account_id}` : ""}
                  {restoredMeta.snapshot_broker_provider ? ` | snapshot_broker ${restoredMeta.snapshot_broker_provider}` : ""}
                </div>
              ) : null}
              {snapshotPath ? <div className="mt-1 break-all text-slate-500">{snapshotPath}</div> : null}
              {restoredRows.length ? (
                <div className="mt-2 space-y-1">
                  {restoredRows.slice(0, 8).map((row, idx) => (
                    <div key={`${String(row?.symbol || "UNKNOWN")}-${idx}`} className="rounded border border-slate-700/70 bg-slate-950/60 px-2 py-1">
                      <div className="text-slate-200">
                        {row?.symbol || "-"} <span className="text-slate-500">x {typeof row?.quantity === "number" ? row.quantity : "-"}</span>
                      </div>
                      <div className="mt-0.5 text-slate-400">
                        开仓 {formatTime(row?.opened_at || null)}
                        {" | "}
                        成本 <span className="text-slate-300">{typeof row?.cost_price === "number" ? row.cost_price.toFixed(2) : "-"}</span>
                        {" | "}
                        现价 <span className="text-slate-300">{typeof row?.current_price === "number" ? row.current_price.toFixed(2) : "-"}</span>
                      </div>
                      <div className="mt-0.5 text-slate-500">
                        策略 {row?.strategy_label || row?.strategy || "-"}
                        {typeof row?.strategy_score === "number" ? ` | score ${row.strategy_score}` : ""}
                        {row?.last_buy_signal_id ? ` | signal ${row.last_buy_signal_id}` : ""}
                      </div>
                      <div className="mt-0.5 break-all text-slate-600">
                        account {row?.account_id || accountId} | broker {row?.broker_provider || brokerProvider}
                      </div>
                    </div>
                  ))}
                </div>
              ) : restored ? (
                <div className="mt-2 text-slate-500">已恢复，但当前没有可展示的持仓明细。</div>
              ) : null}
            </div>
          );
        })()}
        {status?.last_scan_summary?.skipped ? (
          <div className="rounded-lg border border-slate-700/70 bg-slate-900/50 p-3 text-xs text-slate-300">
            <div className="font-medium text-slate-200">上次扫描跳过统计</div>
            <div className="mt-1">
              无信号: {status.last_scan_summary.skipped.no_signal ?? 0} | 评分失败: {status.last_scan_summary.skipped.score_error ?? 0} | 已有活跃信号: {status.last_scan_summary.skipped.has_active_signal ?? 0} | 异常: {status.last_scan_summary.skipped.exception ?? 0}
            </div>
            <div className="mt-1">
              防重单拦截: {status.last_scan_summary.skipped.duplicate_guard ?? 0} | ML过滤拦截: {status.last_scan_summary.skipped.ml_filter ?? 0}
            </div>
            {(() => {
              const lss = status.last_scan_summary as any;
              const sk = lss?.skipped || {};
              const sumSkip =
                (sk.no_signal ?? 0) +
                (sk.score_error ?? 0) +
                (sk.has_active_signal ?? 0) +
                (sk.exception ?? 0) +
                (sk.duplicate_guard ?? 0) +
                (sk.ml_filter ?? 0);
              const buyN =
                typeof lss?.buy_scan_target_count === "number"
                  ? lss.buy_scan_target_count
                  : lss?.pair_mode
                    ? undefined
                    : typeof lss?.strong_count === "number"
                      ? lss.strong_count
                      : 0;
              if (sumSkip === 0 && buyN === 0) {
                return (
                  <div className="mt-2 text-amber-200/90">
                    本轮未对任何买入标的跑策略评分（队列为空），故跳过计数均为 0；「连续无信号」仍会累加。请检查：非配对模式下股票池/强势股是否为空或 K
                    线不足；配对模式下 <code className="text-amber-100">pair_pool</code> 是否配置。
                  </div>
                );
              }
              if (sumSkip === 0 && typeof buyN === "number" && buyN > 0) {
                return (
                  <div className="mt-2 text-slate-400">
                    跳过计数为 0：上轮各标的未命中买入条件且未触发拦截（若已开启自动卖出，卖出侧可能在其他分支产生日志）。
                  </div>
                );
              }
              return null;
            })()}
            {(status?.last_scan_summary?.invalid_symbol_errors?.length || 0) > 0 ? (
              <div className="mt-2 text-rose-300">
                无效代码: {status.last_scan_summary.invalid_symbol_errors.slice(0, 3).join(" ; ")}
              </div>
            ) : null}
            {(status?.last_scan_summary?.pruned_invalid_symbols?.length || 0) > 0 ? (
              <div className="mt-1 text-emerald-300">
                已自动剔除: {status.last_scan_summary.pruned_invalid_symbols.join(", ")}
              </div>
            ) : null}
            {(() => {
              const diag: NoSignalDiagnostics | undefined =
                (status?.last_scan_summary as any)?.no_signal_diagnostics || scanDiagnostics?.no_signal_diagnostics;
              if (!diag || Number(diag.buy_no_signal_count || 0) <= 0) return null;
              const examples = Array.isArray(diag.examples) ? diag.examples.slice(0, 4) : [];
              return (
                <div className="mt-3 rounded-lg border border-amber-400/25 bg-amber-500/10 p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <div className="font-medium text-amber-100">买入无信号诊断</div>
                    <span className="rounded-full border border-amber-400/30 bg-amber-400/10 px-2 py-0.5 text-[11px] text-amber-100">
                      主因：{diag.top_reason_label || noSignalReasonLabel(diag.top_reason)}
                    </span>
                    {Number(diag.strict_cross_waiting_count || 0) > 0 ? (
                      <span className="rounded-full border border-cyan-400/30 bg-cyan-400/10 px-2 py-0.5 text-[11px] text-cyan-100">
                        严格模式等待新交叉 {diag.strict_cross_waiting_count}
                      </span>
                    ) : null}
                  </div>
                  <div className="mt-2 grid gap-2 text-[11px] text-slate-300 md:grid-cols-3">
                    <div>原因分布：{countSummary(diag.reason_counts, noSignalReasonLabel)}</div>
                    <div>入场规则：{countSummary(diag.entry_rule_counts, formatEntryRuleName)}</div>
                    <div>策略输出：{countSummary(diag.strategy_signal_counts, (k) => String(mapToken(k)))}</div>
                  </div>
                  {(diag.suggestions || []).length > 0 ? (
                    <div className="mt-2 grid gap-1 text-[11px] leading-relaxed text-amber-100/90 md:grid-cols-2">
                      {(diag.suggestions || []).slice(0, 4).map((tip, idx) => (
                        <div key={`no-signal-tip-${idx}`}>· {tip}</div>
                      ))}
                    </div>
                  ) : null}
                  {examples.length > 0 ? (
                    <div className="mt-2 grid gap-1">
                      {examples.map((ex, idx) => (
                        <div key={`${ex.symbol || "sym"}-${idx}`} className="rounded border border-slate-700/70 bg-slate-950/40 px-2 py-1 text-[11px] text-slate-400">
                          <span className="text-cyan-200">{ex.symbol || "-"}</span>
                          {" · "}
                          <span className="text-amber-100">{ex.reason_label || noSignalReasonLabel(ex.reason)}</span>
                          {" · "}
                          <span>策略 {ex.strategy_label || ex.strategy || "-"}</span>
                          {" · "}
                          <span>K线 {ex.bar_count ?? "-"}/{ex.required_bars ?? "-"}</span>
                          {ex.current_signal || ex.previous_signal ? (
                            <>
                              {" · "}
                              <span>信号 {String(mapToken(ex.previous_signal || "-"))} -&gt; {String(mapToken(ex.current_signal || "-"))}</span>
                            </>
                          ) : null}
                          {ex.last_close != null ? (
                            <>
                              {" · "}
                              <span>收盘 {ex.last_close}</span>
                            </>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  ) : null}
                </div>
              );
            })()}
          </div>
        ) : null}
        {(status?.last_scan_summary?.decision_log || []).length > 0 ? (
          <div className="rounded-lg border border-slate-700/70 bg-slate-900/50 p-3 text-xs text-slate-300">
            <div className="font-medium text-slate-200">本轮决策链路（为何买/卖/跳过）</div>
            <div className="mt-1 text-slate-400">
              数据时间（Worker 完整扫描）：{" "}
              <span className="text-slate-200">{formatTime(status?.last_scan_summary?.scan_time)}</span>
            </div>
            <div className="mt-1 text-slate-400">
              {(() => {
                const byMarket = status?.last_scan_summary?.scan_round_in_day_by_market || {};
                const us = byMarket?.us ?? "-";
                const hk = byMarket?.hk ?? "-";
                const cn = byMarket?.cn ?? "-";
                return (
                  <>
                    今日扫描轮次：{" "}
                    <span className="text-slate-200">US {us}</span>
                    {" / "}
                    <span className="text-slate-200">HK {hk}</span>
                    {" / "}
                    <span className="text-slate-200">CN {cn}</span>
                  </>
                );
              })()}
            </div>
            <p className="mt-1 leading-relaxed text-slate-500">
              说明：列表仅随独立 Worker 每次<strong className="text-slate-400">完整扫描</strong>更新。上方「本轮强势股」可能来自
              API 即时筛选与短周期缓存刷新，与决策链时间不同步属正常现象。
            </p>
            <div className="mt-2 max-h-48 space-y-1 overflow-auto pr-1">
              {(status.last_scan_summary.decision_log || []).slice(0, 30).map((d: any, idx: number) => {
                const traceLine = compactEntryTrace(d);
                return (
                  <div key={`${String(d?.symbol || "UNKNOWN")}-${idx}`} className="rounded border border-slate-700/70 bg-slate-900/70 px-2 py-1">
                    <div>
                      <span className="text-cyan-300">{String(d?.symbol || "-")}</span>
                      {" | "}
                      <span className="text-slate-200">{TOKEN_LABEL_MAP[String(d?.side || "")] || String(d?.side || "-")}</span>
                      {" | "}
                      <span className={d?.result === "skipped" ? "text-amber-300" : d?.result === "executed" ? "text-emerald-300" : "text-blue-300"}>
                        {TOKEN_LABEL_MAP[String(d?.result || "")] || String(d?.result || "-")}
                      </span>
                      {" | "}
                      <span>{humanizeReason(d?.reason)}</span>
                    </div>
                    {traceLine ? <div className="mt-0.5 text-[11px] leading-relaxed text-slate-500">{traceLine}</div> : null}
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}
      </div>

      {!compactMode ? (
        <div className="panel space-y-3">
          <details className="group rounded-lg border border-slate-700/70 bg-slate-900/30">
          <summary className="flex cursor-pointer list-none items-center justify-between gap-2 px-3 py-2">
            <div className="flex items-center gap-2">
              <div className={PANEL_TITLE_CLS}>最近重启原因（Watchdog）</div>
              <div className="text-xs text-slate-400">最近 10 条</div>
            </div>
            <span className="text-xs text-slate-400 group-open:hidden">展开</span>
            <span className="hidden text-xs text-slate-400 group-open:inline">收起</span>
          </summary>
          <div className="border-t border-slate-800/80 p-3">
            {!restartEvents.length ? (
              <div className="text-sm text-slate-400">暂无重启事件（当前窗口内可能没有发生重启）。</div>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[780px] text-xs">
                  <thead className="text-left text-slate-400">
                    <tr>
                      <th className="px-2 py-2">时间</th>
                      <th className="px-2 py-2">事件</th>
                      <th className="px-2 py-2">原因码</th>
                      <th className="px-2 py-2">PID变化</th>
                      <th className="px-2 py-2">失败计数</th>
                      <th className="px-2 py-2">摘要</th>
                    </tr>
                  </thead>
                  <tbody>
                    {restartEvents.map((x, idx) => (
                      <tr key={`${x.ts || "na"}-${x.event || "event"}-${idx}`} className="border-t border-slate-800/80 text-slate-300">
                        <td className="px-2 py-2">{formatTime(x.ts)}</td>
                        <td className="px-2 py-2">
                          <span className="rounded bg-slate-800 px-2 py-0.5 text-[11px] text-cyan-300">
                            {x.event || "-"}
                          </span>
                        </td>
                        <td className="px-2 py-2">{humanizeRestartReasonCode(x.reason_code)}</td>
                        <td className="px-2 py-2">
                          {typeof x.pid_before === "number" || typeof x.pid_after === "number"
                            ? `${x.pid_before ?? "-"} -> ${x.pid_after ?? "-"}`
                            : "-"}
                        </td>
                        <td className="px-2 py-2">{typeof x.fail_count === "number" ? x.fail_count : "-"}</td>
                        <td className="px-2 py-2 text-slate-400">{x.message || x.error || "-"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
          </details>
        </div>
      ) : null}

      {cfg ? (
        <div className="panel space-y-4" onClick={startEditing}>
          <div className={PANEL_TITLE_CLS}>基础配置 <span className="text-xs font-normal text-amber-400">{isEditingRef.current ? "(编辑中，自动刷新已暂停)" : ""}</span></div>
          <div className="rounded-lg border border-cyan-500/30 bg-cyan-950/20 p-3">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="text-sm font-semibold text-cyan-100">当前实盘策略总览</div>
                <div className="mt-1 text-xs leading-relaxed text-slate-400">
                  这一块展示真正决定“会不会产生买入信号”的配置；下面的候选策略只负责评分和选择最佳策略。
                </div>
              </div>
              <div className="flex flex-wrap gap-2 text-[11px]">
                <span className="rounded-full border border-cyan-400/40 bg-cyan-500/10 px-2.5 py-1 text-cyan-100">
                  {formatTemplateName(cfg.active_template || "custom")}
                </span>
                <span className="rounded-full border border-slate-600 bg-slate-900/60 px-2.5 py-1 text-slate-200">
                  {formatEntryRuleName(cfg.entry_rule)}
                </span>
                <span className="rounded-full border border-slate-600 bg-slate-900/60 px-2.5 py-1 text-slate-200">
                  {klineLabel(cfg.kline)}
                </span>
              </div>
            </div>
            <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-3">
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/50 p-3">
                <div className="text-[11px] uppercase tracking-[0.14em] text-slate-500">入场触发</div>
                <div className="mt-1 text-lg font-semibold text-slate-100">{formatEntryRuleName(cfg.entry_rule)}</div>
                <div className="mt-1 text-xs leading-relaxed text-slate-400">
                  {entryRuleConditionLines(cfg)[0]}
                </div>
              </div>
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/50 p-3">
                <div className="text-[11px] uppercase tracking-[0.14em] text-slate-500">候选评分策略</div>
                <div className="mt-1 text-lg font-semibold text-cyan-200">{(cfg.strategies || []).length} 个</div>
                <div className="mt-1 line-clamp-2 text-xs leading-relaxed text-slate-400">
                  {(cfg.strategies || []).slice(0, 5).join(", ") || "未选择"}
                  {(cfg.strategies || []).length > 5 ? " ..." : ""}
                </div>
              </div>
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/50 p-3">
                <div className="text-[11px] uppercase tracking-[0.14em] text-slate-500">仓位与出场</div>
                <div className="mt-1 text-lg font-semibold text-slate-100">{formatSizerName(cfg.sizer?.type)}</div>
                <div className="mt-1 text-xs leading-relaxed text-slate-400">
                  止损 {cfg.hard_stop_pct ?? 6}% · 止盈 {cfg.take_profit_pct ?? 12}% · 时间 {cfg.time_stop_hours ?? 72}小时
                </div>
              </div>
            </div>
            <div className="mt-3 rounded-lg border border-amber-400/20 bg-amber-500/10 p-3 text-xs leading-relaxed text-amber-100/90">
              <div className="font-medium text-amber-100">1小时K信号偏少时优先看这里</div>
              <div className="mt-1 grid gap-1 md:grid-cols-2">
                {entryRuleTuningTips(cfg).slice(0, 4).map((tip, idx) => (
                  <div key={`entry-tip-${idx}`}>· {tip}</div>
                ))}
              </div>
            </div>
          </div>
          <div className="text-sm font-medium text-slate-200">运行与市场配置</div>
          <div className="grid grid-cols-1 gap-2 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3 md:grid-cols-4">
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={cfg.enabled}
                onChange={(e) => setCfg({ ...cfg, enabled: e.target.checked })}
              />
              启用自动扫描
            </label>
            <label className="flex items-center gap-2 text-sm" title={cfg.pair_mode ? "已含 ETF 配对模式下的自动下单放行" : undefined}>
              <input
                type="checkbox"
                checked={
                  cfg.pair_mode ? !!cfg.auto_execute && !!cfg.pair_mode_allow_auto_execute : !!cfg.auto_execute
                }
                onChange={(e) => {
                  const v = e.target.checked;
                  if (cfg.pair_mode) {
                    setCfg({ ...cfg, auto_execute: v, pair_mode_allow_auto_execute: v });
                  } else {
                    setCfg({ ...cfg, auto_execute: v });
                  }
                }}
              />
              全自动执行（无需确认）
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={cfg.pair_mode}
                onChange={(e) => {
                  const on = e.target.checked;
                  setCfg({
                    ...cfg,
                    pair_mode: on,
                    ...(on && cfg.auto_execute ? { pair_mode_allow_auto_execute: true } : {}),
                  });
                }}
              />
              ETF配对模式
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={!!cfg.signal_relaxed_mode}
                onChange={(e) => setCfg({ ...cfg, signal_relaxed_mode: e.target.checked })}
              />
              宽松信号模式
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={cfg.auto_prune_invalid_symbols !== false}
                onChange={(e) => setCfg({ ...cfg, auto_prune_invalid_symbols: e.target.checked })}
              />
              自动剔除无效代码
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={cfg.observer_mode_enabled !== false}
                onChange={(e) => setCfg({ ...cfg, observer_mode_enabled: e.target.checked })}
              />
              观察模式提示
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={!!cfg.auto_sell_enabled}
                onChange={(e) => setCfg({ ...cfg, auto_sell_enabled: e.target.checked })}
              />
              启用自动卖出
            </label>
            <label className="flex items-center gap-2 text-sm md:col-span-2">
              <input
                type="checkbox"
                checked={!!cfg.position_management?.allow_import}
                onChange={(e) => {
                  const allowImport = e.target.checked;
                  void savePositionManagementSetting({
                    ...(allowImport ? { enabled: true } : {}),
                    allow_import: allowImport,
                  });
                }}
                disabled={positionManagementConfigBusy}
              />
              <span>允许人工导入外部股票持仓（仅托管台账，不自动卖出）<span className="ml-2 text-xs text-amber-300/80">开启后立即保存</span></span>
            </label>
            <label className="flex items-start gap-2 text-sm md:col-span-2">
              <input
                type="checkbox"
                checked={!!cfg.position_management?.execution_enabled}
                onChange={(e) => {
                  if (e.target.checked) {
                    const phrase = window.prompt("启用外部持仓退出执行前，请输入 ENABLE_MANAGED_POSITION_EXIT 进行二次确认。", "");
                    if (phrase !== "ENABLE_MANAGED_POSITION_EXIT") {
                      setError("未通过外部持仓退出执行二次确认，开关保持关闭。");
                      return;
                    }
                    void savePositionManagementSetting({ execution_enabled: true }, "ENABLE_MANAGED_POSITION_EXIT");
                    return;
                  }
                  void savePositionManagementSetting({ execution_enabled: false });
                }}
                disabled={positionManagementConfigBusy}
              />
              <span>
                <span className="block">允许外部股票持仓退出执行</span>
                <span className="mt-0.5 block text-xs text-rose-300/80">默认关闭；仅限 exit-only 卖出，仍受风险控制和托管数量上限约束。</span>
              </span>
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">最多托管标的数</div>
              <input
                key={`max-imported-positions-${configuredMaxImportedPositions}`}
                className={INPUT_CLS}
                type="number"
                min={1}
                max={200}
                step={1}
                defaultValue={configuredMaxImportedPositions}
                disabled={positionManagementConfigBusy}
                aria-label="最多托管标的数"
                onBlur={(e) => {
                  const nextValue = Math.max(1, Math.min(200, Math.trunc(Number(e.currentTarget.value)) || configuredMaxImportedPositions));
                  e.currentTarget.value = String(nextValue);
                  if (nextValue !== configuredMaxImportedPositions) {
                    void savePositionManagementSetting({ max_imported_positions: nextValue });
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") e.currentTarget.blur();
                }}
              />
              <div className="text-[11px] leading-snug text-slate-500">范围 1–200，离开输入框或按回车后立即保存。</div>
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={!!cfg.dry_run_mode}
                onChange={(e) => setCfg({ ...cfg, dry_run_mode: e.target.checked })}
              />
              只读演练模式（不下单）
            </label>

            <label className="space-y-1 text-sm md:col-span-2">
              <div className="text-xs font-medium text-amber-200">L3 确认 Token（半自动确认下单）</div>
              <input
                className={INPUT_CLS}
                type="password"
                value={l3ConfirmationToken}
                onChange={(e) => setL3ConfirmationToken(e.target.value)}
                placeholder="OPENCLAW_MCP_L3_CONFIRMATION_TOKEN"
                autoComplete="off"
              />
              <div className="text-[11px] leading-snug text-slate-400">
                仅随“确认执行”请求提交，不写入 Auto Trader 配置。
              </div>
            </label>

            <div className="rounded-lg border border-cyan-400/20 bg-cyan-500/5 p-3 md:col-span-2">
              <div className="mb-2 flex items-center justify-between">
                <div className="text-xs font-medium text-cyan-200">启用交易市场</div>
                <div className="text-[11px] text-slate-500">同一 Worker 按市场通道依次扫描</div>
              </div>
              <div className="grid grid-cols-3 gap-2">
                {(["us", "hk", "cn"] as const).map((market) => {
                  const checked = enabledMarkets.includes(market);
                  return (
                    <label key={market} className={`flex cursor-pointer items-center gap-2 rounded-md border px-2 py-2 text-sm ${checked ? "border-cyan-400/50 bg-cyan-400/10 text-cyan-100" : "border-slate-700/70 bg-slate-950/30 text-slate-400"}`}>
                      <input
                        type="checkbox"
                        checked={checked}
                        onChange={(e) => {
                          const next = e.target.checked
                            ? [...enabledMarkets, market]
                            : enabledMarkets.filter((item) => item !== market);
                          updateMarketChannels(Array.from(new Set(next)) as Array<"us" | "hk" | "cn">);
                        }}
                      />
                      {marketNames[market]}
                    </label>
                  );
                })}
              </div>
            </div>

            <div className="rounded-lg border border-slate-700/70 bg-slate-950/30 p-3 md:col-span-4">
              <div className="mb-2 text-xs font-medium text-slate-300">市场通道参数</div>
              <div className="grid grid-cols-1 gap-2 lg:grid-cols-3">
                {enabledMarkets.map((market) => {
                  const channel = cfg.market_configs?.[market] || {};
                  return (
                    <div key={market} className="rounded-md border border-slate-700/60 bg-slate-900/50 p-2">
                      <div className="mb-2 flex items-center justify-between text-sm text-slate-200">
                        <span>{marketNames[market]}</span>
                        <span className="text-[11px] text-emerald-300">已启用</span>
                      </div>
                      <div className="grid grid-cols-3 gap-2">
                        <label className="space-y-1 text-[11px] text-slate-400">
                          <span>间隔</span>
                          <input className={INPUT_CLS} type="number" min={30} value={channel.interval_seconds ?? cfg.interval_seconds} onChange={(e) => updateMarketChannel(market, { interval_seconds: Number(e.target.value) })} />
                        </label>
                        <label className="space-y-1 text-[11px] text-slate-400">
                          <span>数量</span>
                          <input className={INPUT_CLS} type="number" min={1} max={30} value={channel.top_n ?? cfg.top_n} onChange={(e) => updateMarketChannel(market, { top_n: Number(e.target.value) })} />
                        </label>
                        <label className="space-y-1 text-[11px] text-slate-400">
                          <span>K线</span>
                          <select className={INPUT_CLS} value={channel.kline ?? cfg.kline} onChange={(e) => updateMarketChannel(market, { kline: e.target.value })}>
                            {(["1m", "5m", "10m", "30m", "1h", "2h", "4h", "1d"] as const).map((value) => <option key={value} value={value}>{value}</option>)}
                          </select>
                        </label>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>

            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">扫描间隔(秒)</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.interval_seconds}
                onChange={(e) => setCfg({ ...cfg, interval_seconds: Number(e.target.value) })}
                placeholder="扫描间隔(秒)"
              />
            </label>

            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">强势股数量</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.top_n}
                onChange={(e) => setCfg({ ...cfg, top_n: Number(e.target.value) })}
                placeholder="强势股数量"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">观察提示阈值N（连续无信号轮数）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={50}
                value={cfg.observer_no_signal_rounds ?? 3}
                onChange={(e) => setCfg({ ...cfg, observer_no_signal_rounds: Number(e.target.value) })}
                placeholder="连续N轮无信号触发提醒"
              />
            </label>
          </div>

          <details className="rounded-lg border border-slate-700/70 bg-slate-900/30 p-3" open={!compactMode}>
            <summary className="cursor-pointer list-none text-sm font-semibold tracking-wide text-slate-100">
              风控配置
              <span className="ml-2 text-xs font-normal text-slate-400">
                {compactMode ? "（默认折叠）" : "（已展开）"}
              </span>
            </summary>
            <div className="mt-3 grid grid-cols-1 gap-2 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3 md:grid-cols-4">
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">每日最大交易次数</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.max_daily_trades}
                onChange={(e) => setCfg({ ...cfg, max_daily_trades: Number(e.target.value) })}
                placeholder="每日最大交易次数"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">单个持仓最大市值($)</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.max_position_value}
                onChange={(e) => setCfg({ ...cfg, max_position_value: Number(e.target.value) })}
                placeholder="单个持仓最大市值"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">总仓位上限(%)</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={(cfg.max_total_exposure || 0.5) * 100}
                onChange={(e) => setCfg({ ...cfg, max_total_exposure: Number(e.target.value) / 100 })}
                placeholder="总仓位上限"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">最小现金比例(%)</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={(cfg.min_cash_ratio || 0.3) * 100}
                onChange={(e) => setCfg({ ...cfg, min_cash_ratio: Number(e.target.value) / 100 })}
                placeholder="最小现金比例"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">单轮同向最多新单（买）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={20}
                value={cfg.same_direction_max_new_orders_per_scan ?? 2}
                onChange={(e) =>
                  setCfg({ ...cfg, same_direction_max_new_orders_per_scan: Number(e.target.value) })
                }
                placeholder="默认 2"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">最多并发多头持仓数</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={200}
                value={cfg.max_concurrent_long_positions ?? 8}
                onChange={(e) => setCfg({ ...cfg, max_concurrent_long_positions: Number(e.target.value) })}
                placeholder="默认 8"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">同标的冷却(分钟)</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                max={240}
                value={cfg.same_symbol_cooldown_minutes ?? 30}
                onChange={(e) => setCfg({ ...cfg, same_symbol_cooldown_minutes: Number(e.target.value) })}
                placeholder="同标的冷却分钟数"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">同标的日内次数上限</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={20}
                value={cfg.same_symbol_max_trades_per_day ?? 1}
                onChange={(e) => setCfg({ ...cfg, same_symbol_max_trades_per_day: Number(e.target.value) })}
                placeholder="同标的日内次数上限"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">同标的日内卖出上限</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={20}
                value={cfg.same_symbol_max_sells_per_day ?? 1}
                onChange={(e) => setCfg({ ...cfg, same_symbol_max_sells_per_day: Number(e.target.value) })}
                placeholder="同标的日内卖出上限"
              />
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={cfg.avoid_add_to_existing_position !== false}
                onChange={(e) => setCfg({ ...cfg, avoid_add_to_existing_position: e.target.checked })}
              />
              已有持仓时禁止自动加仓
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={cfg.sell_full_position !== false}
                onChange={(e) => setCfg({ ...cfg, sell_full_position: e.target.checked })}
              />
              自动卖出时默认清仓
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">自动卖出股数（非清仓模式）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                value={cfg.sell_order_quantity ?? 100}
                onChange={(e) => setCfg({ ...cfg, sell_order_quantity: Number(e.target.value) })}
                placeholder="非清仓模式下每次卖出股数"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">自动卖出策略归属</div>
              <select
                className={INPUT_CLS}
                value={cfg.sell_strategy_scope ?? "original_or_risk_exit"}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    sell_strategy_scope: e.target.value as AutoConfig["sell_strategy_scope"],
                  })
                }
              >
                <option value="original_or_risk_exit">原买入策略管理</option>
                <option value="current_best_strategy">当前最佳策略接管</option>
              </select>
            </label>
          </div>

          <div className="grid grid-cols-1 gap-2 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3 md:grid-cols-4">
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">K线周期</div>
              <select
                className={INPUT_CLS}
                value={cfg.kline}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    kline: e.target.value as AutoConfig["kline"],
                  })
                }
              >
                <option value="1m">1分K</option>
                <option value="5m">5分K</option>
                <option value="10m">10分K</option>
                <option value="30m">30分K</option>
                <option value="1h">1小时K</option>
                <option value="2h">2小时K</option>
                <option value="4h">4小时K</option>
                <option value="1d">日K</option>
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">评分回测天数</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.backtest_days}
                onChange={(e) => setCfg({ ...cfg, backtest_days: Number(e.target.value) })}
                placeholder="评分回测天数"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">信号检测天数</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.signal_bars_days}
                onChange={(e) => setCfg({ ...cfg, signal_bars_days: Number(e.target.value) })}
                placeholder="信号检测天数"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">每次下单数量</div>
              <input
                className={INPUT_CLS}
                type="number"
                value={cfg.order_quantity}
                onChange={(e) => setCfg({ ...cfg, order_quantity: Number(e.target.value) })}
                placeholder="每次下单数量"
              />
            </label>
            <label className="flex items-center gap-2 text-sm">
              <input
                type="checkbox"
                checked={!!cfg.ml_filter_enabled}
                onChange={(e) => setCfg({ ...cfg, ml_filter_enabled: e.target.checked })}
              />
              启用ML买入过滤
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">ML模型</div>
              <select
                className={INPUT_CLS}
                value={cfg.ml_model_type || "logreg"}
                onChange={(e) =>
                  setCfg({ ...cfg, ml_model_type: e.target.value as "logreg" | "random_forest" | "gbdt" })
                }
              >
                <option value="logreg">Logistic Regression</option>
                <option value="random_forest">Random Forest</option>
                <option value="gbdt">GBDT</option>
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">ML阈值</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.5}
                max={0.95}
                step={0.01}
                value={cfg.ml_threshold ?? 0.6}
                onChange={(e) => setCfg({ ...cfg, ml_threshold: Number(e.target.value) })}
                placeholder="默认 0.60"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">ML预测周期(天)</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={30}
                value={cfg.ml_horizon_days ?? 5}
                onChange={(e) => setCfg({ ...cfg, ml_horizon_days: Number(e.target.value) })}
                placeholder="默认 5"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">ML训练比例</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.5}
                max={0.9}
                step={0.05}
                value={cfg.ml_train_ratio ?? 0.7}
                onChange={(e) => setCfg({ ...cfg, ml_train_ratio: Number(e.target.value) })}
                placeholder="默认 0.7"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">ML WF窗口数</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={10}
                step={1}
                value={cfg.ml_walk_forward_windows ?? 4}
                onChange={(e) => setCfg({ ...cfg, ml_walk_forward_windows: Number(e.target.value) })}
                title="实盘 ML 概率估计使用的 walk-forward 段数，上限 10"
                placeholder="默认 4"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">ML缓存分钟</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                max={1440}
                value={cfg.ml_filter_cache_minutes ?? 15}
                onChange={(e) => setCfg({ ...cfg, ml_filter_cache_minutes: Number(e.target.value) })}
                placeholder="默认 15"
              />
            </label>
              {!!cfg.ml_filter_enabled ? (
                <label className="space-y-1 text-sm md:col-span-4">
                  <div className="text-xs text-slate-400">ML应用到AutoTrader（覆盖当前 ML 参数）</div>
                  <div className="mt-1 flex flex-wrap items-center gap-2">
                    <select
                      className={INPUT_CLS}
                      style={{ maxWidth: 340 }}
                      value={mlApplySnapshotId}
                      onChange={(e) => setMlApplySnapshotId(e.target.value)}
                      title="选择要应用的 ML 矩阵快照（不选则应用最新结果）"
                      disabled={mlApplyBusy}
                    >
                      <option value="">使用最新 ML 结果</option>
                      {mlMatrixSnapshotHistory.map((s: any) => (
                        <option key={String(s?.snapshot_id || "")} value={String(s?.snapshot_id || "")}>
                          {String(s?.kline || "-").toUpperCase()} sig{String(s?.signal_bars_days_requested ?? "-")} ·{" "}
                          {s?.generated_at ? formatTime(String(s?.generated_at || "")) : "-"}
                        </option>
                      ))}
                    </select>
                    <select
                      className={INPUT_CLS}
                      style={{ maxWidth: 220 }}
                      value={mlApplyVariant}
                      onChange={(e) => setMlApplyVariant(e.target.value as MlApplyVariant)}
                      title="来自哪一条 variant"
                      disabled={mlApplyBusy}
                    >
                      <option value="auto">应用来源：自动（推荐）</option>
                      <option value="balanced">平衡 best_balanced</option>
                      <option value="high_precision">高精确 best_high_precision</option>
                      <option value="high_coverage">高覆盖 best_high_coverage</option>
                      <option value="best_score">整表最高分 best_score</option>
                    </select>
                    <button
                      className="rounded-lg bg-gradient-to-r from-amber-600 to-orange-600 px-3 py-2 text-xs font-medium text-white shadow hover:opacity-90 disabled:opacity-50"
                      onClick={applyMlMatrixToConfig}
                      disabled={mlApplyBusy}
                      title="写入配置文件；Worker 需从配置读取更新（如独立 Worker，建议重启）"
                    >
                      {mlApplyBusy ? "应用中…" : "应用ML最优到AutoTrader"}
                    </button>
                  </div>
                  <div className="text-[11px] text-slate-500">
                    写入后将覆盖 `ml_model_type / ml_threshold / ml_horizon_days / ml_train_ratio / ml_walk_forward_windows`。
                  </div>
                </label>
              ) : null}
            <label className="flex flex-col gap-1 text-sm md:col-span-2">
              <span className="flex items-start gap-2">
                <input
                  type="checkbox"
                  className="mt-1"
                  checked={!!cfg.research_allocation_enabled}
                  onChange={(e) => setCfg({ ...cfg, research_allocation_enabled: e.target.checked })}
                />
                <span className="flex min-w-0 flex-col gap-0.5">
                  <span className="font-medium text-slate-200">运用 Research 分配</span>
                  <span className="text-[11px] leading-snug text-slate-500">
                    按快照 <code className="text-cyan-400/90">allocation_plan</code> 权重裁剪买入数量
                  </span>
                </span>
              </span>
              <span className="text-xs text-slate-500">
                需先运行 Research 生成快照；买入股数 = min(原仓位模型数量, 账户权益×权重×倍数/现价)，且受单标的市值上限约束。标的不在分配表中则仍用原数量。
              </span>
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">分配快照最大有效（分钟，0=不检查）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                max={10080}
                value={cfg.research_allocation_max_age_minutes ?? 0}
                onChange={(e) => setCfg({ ...cfg, research_allocation_max_age_minutes: Number(e.target.value) })}
                placeholder="0 表示永不过期"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">分配快照选择</div>
              <select
                className={INPUT_CLS}
                value={cfg.research_allocation_snapshot_id ?? ""}
                disabled={!cfg.research_allocation_enabled}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    research_allocation_snapshot_id: e.target.value ? String(e.target.value) : undefined,
                  })
                }
              >
                <option value="">使用最新 Research 快照</option>
                {researchSnapshotHistory.map((s: any) => (
                  <option key={String(s?.snapshot_id || "")} value={String(s?.snapshot_id || "")}>
                    {String(s?.backtest_days_requested ?? "-")}
                    (使用={String(s?.backtest_days_used ?? "-")})
                    {s?.kline ? ` · ${String(s?.kline || "").toUpperCase()}` : ""}
                    {s?.generated_at ? ` · ${formatTime(String(s?.generated_at || ""))}` : ""}
                  </option>
                ))}
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">分配名义倍数（0.01–3）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.01}
                max={3}
                step={0.05}
                value={cfg.research_allocation_notional_scale ?? 1}
                onChange={(e) => setCfg({ ...cfg, research_allocation_notional_scale: Number(e.target.value) })}
                placeholder="默认 1"
              />
            </label>
            </div>
          </details>

          <details className="rounded-lg border border-slate-700/70 bg-slate-900/30 p-3" open={!compactMode}>
            <summary className="cursor-pointer list-none text-sm font-semibold tracking-wide text-slate-100">
              策略触发与评分配置
              <span className="ml-2 text-xs font-normal text-slate-400">
                {compactMode ? "（默认折叠）" : "（已展开）"}
              </span>
            </summary>
            <div className="mt-3 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3">
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="text-sm font-medium text-slate-200">策略模板（一键切换）</div>
                <div className="mt-0.5 text-xs text-slate-500">
                  模板会同时改入场规则、止损止盈、仓位模型等参数。当前模板：<span className="text-cyan-300">{formatTemplateName(cfg.active_template || "custom")}</span>
                </div>
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              {templates.map((t) => (
                <button
                  key={t.name}
                  type="button"
                  className="rounded-lg border border-cyan-500/40 bg-cyan-500/10 px-3 py-1.5 text-xs text-cyan-200 hover:bg-cyan-500/20 disabled:opacity-50"
                  onClick={(e) => {
                    e.stopPropagation();
                    void applyTemplate(t.name);
                  }}
                  disabled={switchingTemplate}
                  title={t.description || ""}
                >
                  {switchingTemplate ? "切换中..." : `应用模板：${t.label}`}
                </button>
              ))}
              <button
                className="rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-1.5 text-xs text-emerald-200 hover:bg-emerald-500/20"
                onClick={exportConfig}
              >
                导出配置
              </button>
              <button
                className="rounded-lg border border-violet-500/40 bg-violet-500/10 px-3 py-1.5 text-xs text-violet-200 hover:bg-violet-500/20"
                onClick={() => fileInputRef.current?.click()}
              >
                导入配置
              </button>
              <input
                ref={fileInputRef}
                type="file"
                accept="application/json,.json"
                className="hidden"
                onChange={(e) => importConfig(e.target.files?.[0] || null)}
              />
            </div>
            <div className="mt-3 text-xs text-slate-400">配置备份（最近 {backups.length} 份，可一键回滚）</div>
            <div className="mt-2 flex flex-wrap gap-2">
              {backups.slice(0, 6).map((b, idx) => (
                <button
                  key={String(b?.id || `backup-${idx}`)}
                  className="rounded border border-slate-600 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-800/70"
                  onClick={() => b?.id && rollbackConfig(String(b.id))}
                  title={`${String(b?.created_at || "-")} | ${humanizeBackupReason(b?.reason)}`}
                >
                  回滚 {String(b?.id || "未知").slice(0, 10)}
                </button>
              ))}
            </div>
          </div>
            <div className="mt-3 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="text-sm font-medium text-slate-200">买入触发规则</div>
                  <div className="mt-0.5 text-xs leading-relaxed text-slate-500">
                    这里才是生成买入信号的主开关。下方“参与评分策略”负责选哪个策略最好，不等于每个策略都会直接下单。
                  </div>
                </div>
                <div className="rounded-full border border-cyan-400/30 bg-cyan-500/10 px-3 py-1 text-xs text-cyan-100">
                  当前：{formatEntryRuleName(cfg.entry_rule)}
                </div>
              </div>
              <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-4">
              <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">买入触发规则</div>
              <select
                className={INPUT_CLS}
                value={cfg.entry_rule || "strategy_cross"}
                onChange={(e) => setCfg({ ...cfg, entry_rule: e.target.value as AutoConfig["entry_rule"], active_template: "custom" })}
              >
                <option value="strategy_cross">策略交叉信号</option>
                <option value="breakout">Breakout 突破入场</option>
                <option value="mean_reversion">Mean Reversion 均值回归入场</option>
                <option value="analog_forecast">Analog Forecast 历史相似日</option>
                <option value="fundamental_auto">基本面自动优选（缓存驱动）</option>
              </select>
            </label>
            {cfg.entry_rule === "fundamental_auto" && (
              <>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">基本面快照最长有效期（分钟）</div>
                  <input
                    className={INPUT_CLS}
                    type="number"
                    min={0}
                    max={10080}
                    value={cfg.fundamental_auto_max_age_minutes ?? 1440}
                    onChange={(e) => setCfg({ ...cfg, fundamental_auto_max_age_minutes: Number(e.target.value) })}
                  />
                </label>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">增长/质量优选阈值（0-1）</div>
                  <input
                    className={INPUT_CLS}
                    type="number"
                    min={0}
                    max={1}
                    step={0.05}
                    value={cfg.fundamental_auto_growth_threshold ?? 0.65}
                    onChange={(e) => setCfg({ ...cfg, fundamental_auto_growth_threshold: Number(e.target.value) })}
                  />
                </label>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">估值/超卖优选阈值（0-1）</div>
                  <input
                    className={INPUT_CLS}
                    type="number"
                    min={0}
                    max={1}
                    step={0.05}
                    value={cfg.fundamental_auto_value_threshold ?? 0.65}
                    onChange={(e) => setCfg({ ...cfg, fundamental_auto_value_threshold: Number(e.target.value) })}
                  />
                </label>
              </>
            )}
            {cfg.entry_rule === "analog_forecast" && (
              <>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">行情范围</div>
                  <select
                    className={INPUT_CLS}
                    value={cfg.analog_forecast?.session_mode ?? "rth"}
                    onChange={(e) => setCfg({ ...cfg, analog_forecast: { ...(cfg.analog_forecast || {}), session_mode: e.target.value as "rth" | "all" } })}
                  >
                    <option value="rth">RTH 常规盘</option>
                    <option value="all">ALL 含扩展时段</option>
                  </select>
                </label>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">最低相似度分数</div>
                  <input className={INPUT_CLS} type="number" min={0} max={1} step={0.05} value={cfg.analog_forecast?.min_distance_score ?? 0} onChange={(e) => setCfg({ ...cfg, analog_forecast: { ...(cfg.analog_forecast || {}), min_distance_score: Number(e.target.value) } })} />
                </label>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">最低有效样本数</div>
                  <input className={INPUT_CLS} type="number" min={0} step={1} value={cfg.analog_forecast?.min_effective_sample_size ?? 0} onChange={(e) => setCfg({ ...cfg, analog_forecast: { ...(cfg.analog_forecast || {}), min_effective_sample_size: Number(e.target.value) } })} />
                </label>
                <label className="flex items-center gap-2 self-end pb-2 text-sm text-slate-300">
                  <input type="checkbox" checked={Boolean(cfg.analog_forecast?.require_horizon_agreement)} onChange={(e) => setCfg({ ...cfg, analog_forecast: { ...(cfg.analog_forecast || {}), require_horizon_agreement: e.target.checked } })} />
                  开启多周期同向确认
                </label>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">信号模式</div>
                  <select className={INPUT_CLS} value={cfg.analog_forecast?.signal_mode ?? "strict"} onChange={(e) => setCfg({ ...cfg, analog_forecast: { ...(cfg.analog_forecast || {}), signal_mode: e.target.value as "strict" | "score" } })}>
                    <option value="strict">严格阈值</option>
                    <option value="score">综合评分</option>
                  </select>
                </label>
                <label className="space-y-1 text-sm">
                  <div className="text-xs text-slate-400">最低综合评分</div>
                  <input className={INPUT_CLS} type="number" min={0} max={1} step={0.05} value={cfg.analog_forecast?.min_signal_score ?? 0.65} onChange={(e) => setCfg({ ...cfg, analog_forecast: { ...(cfg.analog_forecast || {}), min_signal_score: Number(e.target.value) } })} />
                </label>
              </>
            )}
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">Breakout 回看周期（bars）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={5}
                max={240}
                value={cfg.breakout_lookback_bars ?? 20}
                onChange={(e) => setCfg({ ...cfg, breakout_lookback_bars: Number(e.target.value) })}
                placeholder="默认 20"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">Breakout 量能阈值（倍）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                step={0.1}
                value={cfg.breakout_volume_ratio ?? 1.2}
                onChange={(e) => setCfg({ ...cfg, breakout_volume_ratio: Number(e.target.value) })}
                placeholder="默认 1.2"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">均值回归 RSI 阈值</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                max={80}
                step={0.5}
                value={cfg.mean_reversion_rsi_threshold ?? 35}
                onChange={(e) => setCfg({ ...cfg, mean_reversion_rsi_threshold: Number(e.target.value) })}
                placeholder="默认 35"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">均值回归偏离阈值（%）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                max={30}
                step={0.1}
                value={cfg.mean_reversion_deviation_pct ?? 2}
                onChange={(e) => setCfg({ ...cfg, mean_reversion_deviation_pct: Number(e.target.value) })}
                placeholder="默认 2%"
              />
            </label>
              </div>
              <div className="mt-3 grid gap-2 md:grid-cols-2">
                <div className="rounded-lg border border-slate-700/70 bg-slate-950/50 p-3">
                  <div className="text-xs font-medium text-slate-200">当前触发条件</div>
                  <div className="mt-2 space-y-1 text-xs leading-relaxed text-slate-400">
                    {entryRuleConditionLines(cfg).map((line, idx) => (
                      <div key={`entry-condition-${idx}`}>· {line}</div>
                    ))}
                  </div>
                </div>
                <div className="rounded-lg border border-amber-400/20 bg-amber-500/10 p-3">
                  <div className="text-xs font-medium text-amber-100">调参方向</div>
                  <div className="mt-2 space-y-1 text-xs leading-relaxed text-amber-100/85">
                    {entryRuleTuningTips(cfg).map((line, idx) => (
                      <div key={`entry-tuning-${idx}`}>· {line}</div>
                    ))}
                  </div>
                </div>
              </div>
            </div>

            <div className="mt-3 grid grid-cols-1 gap-2 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3 md:grid-cols-4">
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">仓位模型 Sizer</div>
              <select
                className={INPUT_CLS}
                value={cfg.sizer?.type || "fixed"}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    sizer: { ...(cfg.sizer || {}), type: e.target.value as "fixed" | "risk_percent" | "volatility" },
                  })
                }
              >
                <option value="fixed">固定股数</option>
                <option value="risk_percent">净值风险比例</option>
                <option value="volatility">波动率仓位</option>
              </select>
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">固定仓位股数</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                value={cfg.sizer?.quantity ?? cfg.order_quantity ?? 100}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    sizer: { ...(cfg.sizer || {}), quantity: Number(e.target.value) },
                  })
                }
                placeholder="固定仓位股数"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">风险比例（risk_percent）%</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.1}
                step={0.1}
                value={((cfg.sizer?.risk_pct ?? 0.01) * 100).toFixed(2)}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    sizer: { ...(cfg.sizer || {}), risk_pct: Number(e.target.value) / 100 },
                  })
                }
                placeholder="例如 1 表示 1%"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">目标波动率（volatility）%</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.1}
                step={0.1}
                value={((cfg.sizer?.target_vol_pct ?? 0.02) * 100).toFixed(2)}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    sizer: { ...(cfg.sizer || {}), target_vol_pct: Number(e.target.value) / 100 },
                  })
                }
                placeholder="例如 2 表示 2%"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">硬止损阈值（%）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.1}
                step={0.1}
                value={cfg.hard_stop_pct ?? 6}
                onChange={(e) => setCfg({ ...cfg, hard_stop_pct: Number(e.target.value) })}
                placeholder="默认 6%"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">止盈阈值（%）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0.1}
                step={0.1}
                value={cfg.take_profit_pct ?? 12}
                onChange={(e) => setCfg({ ...cfg, take_profit_pct: Number(e.target.value) })}
                placeholder="默认 12%"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">时间止损（小时）</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={1}
                value={cfg.time_stop_hours ?? 72}
                onChange={(e) => setCfg({ ...cfg, time_stop_hours: Number(e.target.value) })}
                placeholder="默认 72 小时"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">手续费(bps)</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                value={cfg.cost_model?.commission_bps ?? 3}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    cost_model: { ...(cfg.cost_model || {}), commission_bps: Number(e.target.value) },
                  })
                }
                placeholder="默认 3"
              />
            </label>
            <label className="space-y-1 text-sm">
              <div className="text-xs text-slate-400">滑点(bps)</div>
              <input
                className={INPUT_CLS}
                type="number"
                min={0}
                value={cfg.cost_model?.slippage_bps ?? 5}
                onChange={(e) =>
                  setCfg({
                    ...cfg,
                    cost_model: { ...(cfg.cost_model || {}), slippage_bps: Number(e.target.value) },
                  })
                }
                placeholder="默认 5"
              />
            </label>
          </div>

            <div className="mt-3 space-y-1 rounded-lg border border-slate-700/70 bg-slate-900/40 p-3">
            <div className="text-sm text-slate-300">出场规则 ExitRules（按优先级从上到下）</div>
            <div className="mt-1 flex flex-wrap gap-3 text-sm">
              {EXIT_RULE_OPTIONS.map((rule) => (
                <label
                  key={rule.key}
                  className={`flex items-center gap-2 rounded-full border px-3 py-1.5 transition ${
                    (cfg.exit_rules || []).includes(rule.key)
                      ? "border-rose-400/50 bg-rose-500/10 text-rose-200"
                      : "border-slate-700 bg-slate-900/60 text-slate-300"
                  }`}
                >
                  <input
                    type="checkbox"
                    checked={(cfg.exit_rules || []).includes(rule.key)}
                    onChange={() => {
                      const curr = new Set(cfg.exit_rules || []);
                      if (curr.has(rule.key)) curr.delete(rule.key);
                      else curr.add(rule.key);
                      const next = Array.from(curr);
                      setCfg({
                        ...cfg,
                        exit_rules: next,
                        rule_priority: next,
                      });
                    }}
                  />
                  <span className="text-xs">{rule.label}</span>
                </label>
              ))}
            </div>
          </div>

            <div className="mt-3 space-y-1">
            <div className="text-sm text-slate-300">参与评分策略</div>
            <p className="text-[11px] leading-snug text-slate-500">
              勾选表示参与评分；点击右侧<strong className="text-slate-400">「编辑」</strong>在弹窗中修改内参（写入{" "}
              <code className="text-cyan-400/90">strategy_params_map</code>）。留空字段表示使用策略默认。与「并入矩阵优选前三」变体
              <span className="text-slate-400">并行综合评分</span>。
            </p>
            <div className="mt-2 grid grid-cols-2 gap-2">
              {strategyCandidates.map((s) => {
                const opt = strategyOptions.find((x) => x.name === s);
                const label = opt?.label || s;
                const paramStr = formatStrategyParamsParen(s, cfg.strategy_params_map, opt?.default_params);
                const tip = [opt?.description || "", paramStr ? `当前参数: ${paramStr}` : ""].filter(Boolean).join("\n");
                const on = (cfg.strategies || []).includes(s);
                return (
                  <div
                    key={s}
                    className={`flex min-w-0 items-start gap-2 rounded-lg border px-2.5 py-2 transition ${
                      on ? "border-cyan-500/35 bg-cyan-500/[0.07]" : "border-slate-700/80 bg-slate-900/40"
                    }`}
                  >
                    <label className="flex min-w-0 flex-1 cursor-pointer items-start gap-2">
                      <input
                        type="checkbox"
                        className="mt-0.5 shrink-0"
                        checked={on}
                        onChange={() => toggleStrategy(s)}
                      />
                      <span className="min-w-0 text-xs leading-snug" title={tip || undefined}>
                        <span className={`font-medium ${on ? "text-cyan-100" : "text-slate-200"}`}>{label}</span>
                        <span className="ml-1 font-mono text-[10px] text-slate-500">{s}</span>
                        {paramStr ? (
                          <span className="mt-0.5 block truncate text-[10px] font-normal text-slate-500">
                            {paramStr}
                          </span>
                        ) : null}
                      </span>
                    </label>
                    <button
                      type="button"
                      className="shrink-0 rounded-md border border-cyan-500/40 bg-slate-900/80 px-2.5 py-1 text-[11px] font-medium text-cyan-200 hover:border-cyan-400/70 hover:bg-cyan-500/10"
                      onClick={(e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        startEditing();
                        setStrategyParamsModal(s);
                      }}
                    >
                      编辑
                    </button>
                  </div>
                );
              })}
            </div>
            <label className="mt-3 flex flex-col gap-1 text-sm md:col-span-2">
              <span className="flex items-start gap-2">
                <input
                  type="checkbox"
                  className="mt-1"
                  checked={!!cfg.merge_strategy_matrix_top3}
                  onChange={(e) => setCfg({ ...cfg, merge_strategy_matrix_top3: e.target.checked })}
                />
                <span className="flex min-w-0 flex-col gap-0.5">
                  <span className="font-medium text-slate-200">并入矩阵优选前 3 策略参与评分</span>
                  <span className="text-[11px] leading-snug text-slate-500">
                    读取当前已保存的「策略参数矩阵」结果（<code className="text-cyan-400/90">matrix_score</code> 排名），将前 3
                    条变体连同 <code className="text-cyan-400/90">strategy_params</code> 与上方勾选策略一起回测评分；需在{" "}
                    <Link className="text-cyan-300 underline hover:text-cyan-200" href="/research">
                      股票研究中心
                    </Link>{" "}
                    先跑完矩阵。
                  </span>
                </span>
              </span>
            </label>
            {cfg.merge_strategy_matrix_top3 ? (
              <label className="mt-2 space-y-1 text-sm md:col-span-2">
                <div className="text-xs text-slate-400">策略矩阵快照选择</div>
                <select
                  className={INPUT_CLS}
                  value={cfg.merge_strategy_matrix_top3_snapshot_id ?? ""}
                  disabled={!cfg.merge_strategy_matrix_top3}
                  onChange={(e) =>
                    setCfg({
                      ...cfg,
                      merge_strategy_matrix_top3_snapshot_id: e.target.value ? String(e.target.value) : undefined,
                    })
                  }
                >
                  <option value="">使用最新策略矩阵快照</option>
                  {strategyMatrixSnapshotHistory.map((s: any) => (
                    <option key={String(s?.snapshot_id || "")} value={String(s?.snapshot_id || "")}>
                      {String(s?.backtest_days_requested ?? "-")}
                      {s?.kline ? ` · ${String(s?.kline || "").toUpperCase()}` : ""}
                      {s?.profile_tag
                        ? ` · ${MATRIX_PROFILE_LABEL[String(s.profile_tag)] || String(s.profile_tag)}`
                        : ""}
                      {s?.generated_at ? ` · ${formatTime(String(s?.generated_at || ""))}` : ""}
                    </option>
                  ))}
                </select>
              </label>
            ) : null}
          </div>

            <div className="mt-3 space-y-1">
            <div className="text-sm text-slate-300">股票池（可编辑，逗号或换行分隔）</div>
            <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
              <div className="space-y-1">
                <div className="text-xs text-slate-400">美股 US</div>
                <textarea
                  className={`${INPUT_CLS} h-36 text-xs`}
                  value={universeInput.us}
                  onChange={(e) => setUniverseInput((x) => ({ ...x, us: e.target.value }))}
                />
              </div>
              <div className="space-y-1">
                <div className="text-xs text-slate-400">港股 HK</div>
                <textarea
                  className={`${INPUT_CLS} h-36 text-xs`}
                  value={universeInput.hk}
                  onChange={(e) => setUniverseInput((x) => ({ ...x, hk: e.target.value }))}
                />
              </div>
              <div className="space-y-1">
                <div className="text-xs text-slate-400">A股 CN</div>
                <textarea
                  className={`${INPUT_CLS} h-36 text-xs`}
                  value={universeInput.cn}
                  onChange={(e) => setUniverseInput((x) => ({ ...x, cn: e.target.value }))}
                />
              </div>
            </div>
          </div>

            <div className="mt-3 space-y-1">
            <div className="text-sm text-slate-300">ETF配对池（每行 LONG=INVERSE，例如 SPY.US=SH.US）</div>
            <div className="grid grid-cols-1 gap-2 md:grid-cols-3">
              <div className="space-y-1">
                <div className="text-xs text-slate-400">美股 US</div>
                <textarea
                  className={`${INPUT_CLS} h-28 text-xs`}
                  value={pairInput.us}
                  onChange={(e) => setPairInput((x) => ({ ...x, us: e.target.value }))}
                />
              </div>
              <div className="space-y-1">
                <div className="text-xs text-slate-400">港股 HK</div>
                <textarea
                  className={`${INPUT_CLS} h-28 text-xs`}
                  value={pairInput.hk}
                  onChange={(e) => setPairInput((x) => ({ ...x, hk: e.target.value }))}
                />
              </div>
              <div className="space-y-1">
                <div className="text-xs text-slate-400">A股 CN</div>
                <textarea
                  className={`${INPUT_CLS} h-28 text-xs`}
                  value={pairInput.cn}
                  onChange={(e) => setPairInput((x) => ({ ...x, cn: e.target.value }))}
                />
              </div>
            </div>
          </div>

          </details>

          <div className="flex flex-wrap gap-2">
            <button
              className="rounded-lg bg-gradient-to-r from-cyan-500 to-blue-500 px-3 py-2 text-sm font-medium text-white shadow hover:opacity-90 disabled:opacity-50"
              onClick={saveConfig}
              disabled={saving }
            >
              {saving ? "保存中..." : "保存配置"}
            </button>
            <button
              className="rounded-lg bg-gradient-to-r from-blue-600 to-indigo-600 px-3 py-2 text-sm font-medium text-white shadow hover:opacity-90 disabled:opacity-50"
              onClick={runScan}
              disabled={busy  || safetyBlocksScan}
            >
              {busy ? "扫描中..." : "手动扫描"}
            </button>
            <button
              className="rounded-lg bg-gradient-to-r from-emerald-500 to-teal-600 px-3 py-2 text-sm font-medium text-white shadow hover:opacity-90 disabled:opacity-50"
              onClick={restartWorker}
              disabled={saving || busy || restartingWorker || stoppingWorker || !cfg?.enabled  || safetyBlocksStart} title={!cfg?.enabled ? "请先开启“启用自动扫描”" : "重启 worker（重新加载配置），不影响飞书"}
            >
              {restartingWorker ? "重启中..." : "重启 Worker"}
            </button>
            <button
              className="rounded-lg border border-rose-400/70 bg-rose-950/70 px-3 py-2 text-sm font-medium text-rose-100 shadow hover:bg-rose-900/80 disabled:cursor-not-allowed disabled:opacity-50"
              onClick={stopWorker}
              disabled={saving || busy || restartingWorker || stoppingWorker || !cfg}
              title={workerUiRunning ? "停止股票自动交易 Worker，不修改已保存配置" : "强制核验并停止残留的股票自动交易 Worker，不修改已保存配置"}
            >
              {stoppingWorker ? "停止中..." : "停止 Worker"}
            </button>
          </div>
        </div>
      ) : (
        <div className="panel">加载配置中...</div>
      )}

      <div className="panel space-y-2 rounded-lg border border-indigo-500/30 bg-indigo-950/20 p-4">
        <div className={PANEL_TITLE_CLS}>股票研究中心</div>
        <p className="mt-1 text-sm text-slate-300">
          Research、策略矩阵与 A/B 报告已迁移至独立页面，请在侧栏进入{" "}
          <Link className="text-cyan-300 underline hover:text-cyan-200" href="/research">
            股票研究中心
          </Link>
          。
        </p>
      </div>

      <div className="panel space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <div className={PANEL_TITLE_CLS}>本轮强势股</div>
          <span className="rounded-full border border-cyan-500/30 px-2 py-0.5 text-xs text-cyan-200">
            {enabledMarkets.map((market) => `${marketNames[market]} · ${cfg?.market_configs?.[market]?.kline || cfg?.kline || "1d"}`).join(" / ")}
          </span>
        </div>
        <div className="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3 text-xs text-slate-300">
          <div className="flex flex-wrap gap-x-4 gap-y-1">
            <span title="强势股接口返回的列表刷新时间（含 API 缓存/即时筛选）">
              列表刷新：{formatTime(scanDiagnostics?.scan_time || status?.last_scan_summary?.scan_time)}
            </span>
            <span title="与下方「决策链路」同源，仅 Worker 完整扫描后更新">
              Worker完整扫描：{formatTime(scanDiagnostics?.worker_last_scan_summary_at || status?.last_scan_summary?.scan_time)}
            </span>
            <span className={quoteTransport === "push" ? "text-emerald-300" : "text-amber-300"} title="长桥推送不可用时，改用不访问长桥 Quote 的公共行情缓存，并自动降低刷新频率">
              实时报价：{quotesUpdatedAt ? formatTime(quotesUpdatedAt) : "连接中"} · {quoteTransport === "push" ? quoteDepthAvailable === false ? "长桥 Quote 推送（无 Depth 权限）" : "长桥 Quote/Depth 推送" : quoteTransport === "fallback" ? `公共行情备用 · ${quoteFallbackIntervalSeconds}秒刷新${quoteFallbackSourceLabel ? ` · ${quoteFallbackSourceLabel}` : ""}` : "正在连接推送"}
            </span>
            <span>worker更新时间：{formatTime(scanDiagnostics?.worker_updated_at || undefined)}</span>
            <span className="text-cyan-300">
              强势股数：{enabledMarkets.length > 1
                ? enabledMarkets.map((market) => `${marketNames[market]} ${Number((status as any)?.last_scan_summary_by_market?.[market]?.strong_count ?? liveStrongStocks.filter((x: any) => x.market === market).length ?? 0)}`).join(" · ")
                : Math.max(Number(scanDiagnostics?.strong_count ?? 0), liveStrongStocks.length)}
            </span>
            <span className="text-amber-300">评分失败：{scanDiagnostics?.score_error ?? 0}</span>
            <span>无信号：{scanDiagnostics?.no_signal ?? 0}</span>
            <span>ML过滤：{scanDiagnostics?.ml_filter ?? 0}</span>
            <span>风控拦截：{scanDiagnostics?.duplicate_guard ?? 0}</span>
          </div>
          {(status as any)?.runtime?.worker?.scan_in_progress ? (
            <div className="mt-2 text-cyan-300">
              Worker 正在执行完整扫描（开始于 {formatTime((status as any)?.runtime?.worker?.scan_started_at)}），期间按钮响应可能变慢。
            </div>
          ) : null}
          {workerUiRunning && scanDiagnostics?.scheduler_scan_in_progress ? (
            <div className="mt-2 text-amber-300" title="定时调度线程正在执行 run_scan_once；若长时间不变可能是行情/K 线请求阻塞">
              定时调度扫描进行中（开始于 {formatTime(scanDiagnostics.scheduler_scan_started_at)}）
              {scanDiagnostics.scheduler_scan_finished_at
                ? ` · 上轮结束 ${formatTime(scanDiagnostics.scheduler_scan_finished_at)}`
                : null}
            </div>
          ) : null}
          {scanDiagnostics?.scheduler_last_error ? (
            <div className="mt-2 break-all text-rose-300" title="定时调度上一轮 run_scan_once 抛错（已记录日志）">
              定时调度上次失败：{scanDiagnostics.scheduler_last_error}
            </div>
          ) : null}
          {scanDiagnostics?.last_manual_scan_error ? (
            <div className="mt-2 text-rose-300">手动扫描错误：{scanDiagnostics.last_manual_scan_error}</div>
          ) : null}
          {scanDiagnostics?.score_error_examples?.length ? (
            <div className="mt-2">
              <div className="text-amber-300">最近评分失败样本（最多5条）</div>
              <div className="mt-1 space-y-1">
                {scanDiagnostics.score_error_examples.map((row, idx) => (
                  <div key={`${row.symbol || "unknown"}-${idx}`} className="text-slate-300">
                    {row.symbol || "-"} {row.side ? `(${row.side})` : ""} - {row.reason || "score_error"}
                  </div>
                ))}
              </div>
            </div>
          ) : null}
          {scanDiagnostics?.invalid_symbol_errors?.length ? (
            <div className="mt-2">
              <div className="text-amber-300">无效标的样本（最多5条）</div>
              <div className="mt-1 space-y-1">
                {scanDiagnostics.invalid_symbol_errors.map((msg, idx) => (
                  <div key={`invalid-${idx}`} className="text-slate-300">
                    {msg}
                  </div>
                ))}
              </div>
            </div>
          ) : null}
          {scanDiagnostics?.worker_market_mismatch ? (
            <div className="mt-2 text-amber-300">
              强势股接口请求的市场（{scanDiagnostics.requested_market || "?"}
              ）与 Worker 最近一次完整扫描市场（{scanDiagnostics.worker_scan_round_market || "?"}
              ）不一致，已不展示另一市场的强势股列表。请在 Auto Trader 配置中切换「市场」并保存，或等待当前市场完成扫描。
            </div>
          ) : null}
          {scanDiagnostics?.strong_symbols_suffix_filtered ? (
            <div className="mt-2 text-amber-200/90">
              上一轮摘要中强势股有 {scanDiagnostics.strong_symbols_suffix_filtered}{" "}
              条，但因代码格式与当前市场过滤规则不匹配全部被排除。请检查股票池代码是否带交易所后缀（如 AAPL.US、00700.HK）。
            </div>
          ) : null}
        </div>
        {liveStrongStocks.length ? (
          <div className="overflow-x-auto rounded-lg border border-slate-700/70">
            <table className="w-full min-w-[1120px] text-sm">
              <thead className="bg-slate-900/70 text-left text-slate-300">
                <tr>
                  {enabledMarkets.length > 1 ? <th className="px-3 py-2">市场</th> : null}
                  <th className="px-3 py-2">代码</th>
                  <th className="px-3 py-2">现价</th>
                  <th className="px-3 py-2">买一</th>
                  <th className="px-3 py-2">卖一</th>
                  <th className="px-3 py-2">价格类型</th>
                  <th className="px-3 py-2">价格源</th>
                  <th className="px-3 py-2">当日涨跌%</th>
                  <th className="px-3 py-2">5日%</th>
                  <th className="px-3 py-2">20日%</th>
                  <th className="px-3 py-2">强度分数</th>
                </tr>
              </thead>
              <tbody>
                {liveStrongStocks.map((x: any, index: number) => (
                  <tr
                    key={`${x.market || cfg?.market || "us"}-${x.symbol}-${index}`}
                    className="cursor-pointer border-t border-slate-800/90 hover:bg-cyan-950/25 focus-visible:outline focus-visible:outline-2 focus-visible:outline-cyan-400"
                    role="button"
                    tabIndex={0}
                    aria-label={`查看 ${x.symbol} K线图`}
                    onClick={() => setSelectedStrongStock({ symbol: String(x.symbol), market: (x.market || cfg?.market || "us") as AutoMarket })}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        setSelectedStrongStock({ symbol: String(x.symbol), market: (x.market || cfg?.market || "us") as AutoMarket });
                      }
                    }}
                  >
                    {enabledMarkets.length > 1 ? <td className="px-3 py-2 text-xs text-cyan-200">{marketNames[(x.market || cfg?.market || "us") as AutoMarket] || x.market || "-"}</td> : null}
                    <td className="px-3 py-2 font-medium text-cyan-100">{x.symbol}</td>
                    <td className="px-3 py-2 font-mono text-slate-100">{formatQuotePrice(x.last)}</td>
                    <td className="px-3 py-2 font-mono text-emerald-300">{formatQuotePrice(x.bid)}</td>
                    <td className="px-3 py-2 font-mono text-rose-300">{formatQuotePrice(x.ask)}</td>
                    <td className="px-3 py-2 text-xs text-slate-300">{x.price_type ?? "-"}</td>
                    <td className="px-3 py-2 text-xs text-slate-400">{x.price_source ?? "-"}</td>
                    <td className={`px-3 py-2 ${Number(x.change_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>{x.change_pct ?? "-"}</td>
                    <td className={`px-3 py-2 ${Number(x.ret5_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>{x.ret5_pct ?? "-"}</td>
                    <td className={`px-3 py-2 ${Number(x.ret20_pct) >= 0 ? "text-emerald-400" : "text-rose-400"}`}>{x.ret20_pct ?? "-"}</td>
                    <td className="px-3 py-2 text-cyan-300">{x.strength_score ?? "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <div className="text-sm text-slate-400">暂无数据，先点击"手动扫描"</div>
        )}
      </div>

      {selectedStrongStock ? (() => {
        const bars = Array.isArray(strongStockChart?.items) ? strongStockChart.items : [];
        const dates = bars.map((bar: any) => String(bar.date || "").replace("T", " ").slice(0, 16));
        const chartOption = {
          animation: false,
          backgroundColor: "transparent",
          tooltip: { trigger: "axis", axisPointer: { type: "cross" } },
          grid: [{ left: 58, right: 24, top: 32, height: "58%" }, { left: 58, right: 24, top: "75%", height: "13%" }],
          xAxis: [
            { type: "category", data: dates, boundaryGap: true, axisLine: { lineStyle: { color: "#475569" } }, axisLabel: { color: "#94a3b8", hideOverlap: true } },
            { type: "category", gridIndex: 1, data: dates, boundaryGap: true, axisLine: { lineStyle: { color: "#475569" } }, axisLabel: { show: false } },
          ],
          yAxis: [
            { scale: true, splitLine: { lineStyle: { color: "rgba(71,85,105,.35)" } }, axisLabel: { color: "#94a3b8" } },
            { gridIndex: 1, splitLine: { show: false }, axisLabel: { color: "#64748b" } },
          ],
          dataZoom: [{ type: "inside", xAxisIndex: [0, 1], start: 55, end: 100 }, { type: "slider", xAxisIndex: [0, 1], bottom: 2, height: 18, borderColor: "#334155", fillerColor: "rgba(6,182,212,.16)", textStyle: { color: "#94a3b8" } }],
          series: [
            { name: "K线", type: "candlestick", data: bars.map((bar: any) => [bar.open, bar.close, bar.low, bar.high]), itemStyle: { color: "#ef4444", color0: "#10b981", borderColor: "#ef4444", borderColor0: "#10b981" } },
            { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, data: bars.map((bar: any) => ({ value: bar.volume, itemStyle: { color: Number(bar.close) >= Number(bar.open) ? "rgba(239,68,68,.55)" : "rgba(16,185,129,.55)" } })) },
          ],
        };
        return (
          <div className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/80 p-3" role="dialog" aria-modal="true" aria-label={`${selectedStrongStock.symbol} K线图`}>
            <div className="flex h-[min(760px,calc(100vh-24px))] w-full max-w-6xl flex-col rounded-lg border border-slate-700 bg-slate-900 shadow-2xl">
              <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-700 px-4 py-3">
                <div>
                  <div className="text-base font-semibold text-slate-100">{selectedStrongStock.symbol} K线</div>
                  <div className="mt-0.5 text-xs text-slate-400">{marketNames[selectedStrongStock.market]} · {strongStockChart?.source || "行情数据"} · {strongStockChart?.updated_at ? formatTime(strongStockChart.updated_at) : "加载中"}</div>
                </div>
                <div className="flex flex-wrap items-center gap-1">
                  {STRONG_STOCK_CHART_PERIODS.map((item) => (
                    <button key={item.value} type="button" onClick={() => setStrongStockChartPeriod(item.value)} className={`rounded border px-2 py-1 text-xs ${strongStockChartPeriod === item.value ? "border-cyan-400 bg-cyan-500/15 text-cyan-100" : "border-slate-700 text-slate-300 hover:bg-slate-800"}`}>
                      {item.label}
                    </button>
                  ))}
                  <button type="button" title="刷新 K线" aria-label="刷新 K线" onClick={() => void mutateStrongStockChart()} className="ml-1 rounded border border-slate-700 p-1.5 text-slate-300 hover:bg-slate-800"><RefreshCw size={15} /></button>
                  <button type="button" title="关闭 K线图" aria-label="关闭 K线图" onClick={() => setSelectedStrongStock(null)} className="rounded border border-slate-700 p-1.5 text-slate-300 hover:bg-slate-800"><X size={16} /></button>
                </div>
              </div>
              <div className="min-h-0 flex-1 p-3">
                {strongStockChartLoading ? <div className="flex h-full items-center justify-center text-sm text-slate-400">正在加载 K线数据...</div> : null}
                {strongStockChartError ? <div className="flex h-full items-center justify-center text-sm text-rose-300">K线数据暂不可用，请稍后刷新。</div> : null}
                {!strongStockChartLoading && !strongStockChartError && bars.length === 0 ? <div className="flex h-full items-center justify-center text-sm text-slate-400">该周期暂无可用 K线数据。</div> : null}
                {!strongStockChartLoading && !strongStockChartError && bars.length > 0 ? <ReactECharts option={chartOption} style={{ height: "100%", width: "100%" }} notMerge lazyUpdate /> : null}
              </div>
            </div>
          </div>
        );
      })() : null}

      {(actionableSignals.length > 0 || !cfg?.auto_execute) && (
        <div className="panel space-y-2">
          <div className={PANEL_TITLE_CLS}>
            待确认信号{cfg?.auto_execute ? "（托管退出需人工确认）" : "（半自动模式）"}
          </div>
          <div className="grid grid-cols-1 gap-2 rounded-lg border border-amber-500/30 bg-amber-950/20 p-3 md:grid-cols-[minmax(260px,420px)_1fr]">
            <label className="space-y-1">
              <div className="text-xs font-medium text-amber-200">L3 确认 Token</div>
              <input
                className={INPUT_CLS}
                type="password"
                value={l3ConfirmationToken}
                onChange={(e) => setL3ConfirmationToken(e.target.value)}
                placeholder="OPENCLAW_MCP_L3_CONFIRMATION_TOKEN"
                autoComplete="off"
              />
            </label>
            <div className="flex items-end text-xs leading-relaxed text-amber-100/80">
              {cfg?.auto_execute
                ? "全自动交易仍会对启用人工确认的托管退出信号暂停，确认后才提交券商卖单。"
                : "用于半自动确认下单，仅随本次确认请求提交，不写入配置文件。"}
            </div>
          </div>
          {!actionableSignals.length ? (
            <div className="text-sm text-slate-400">
              当前无待确认信号{expiredPendingSignalCount > 0 ? `（已隐藏 ${expiredPendingSignalCount} 条过期信号，历史记录中仍可查看）` : ""}
            </div>
          ) : (
            <div className="overflow-x-auto rounded-lg border border-slate-700/70">
              <table className="w-full min-w-[1100px] text-sm">
                <thead className="bg-slate-900/70 text-left text-slate-300">
                  <tr>
                    <th className="px-3 py-2">信号ID</th>
                    <th className="px-3 py-2">标的</th>
                    <th className="px-3 py-2">方向</th>
                    <th className="px-3 py-2">数量</th>
                    <th className="px-3 py-2">建议价</th>
                    <th className="px-3 py-2">策略</th>
                    <th className="px-3 py-2">评分</th>
                    <th className="px-3 py-2">触发原因</th>
                    <th className="px-3 py-2">创建时间</th>
                    <th className="px-3 py-2">到期时间</th>
                    <th className="px-3 py-2">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {actionableSignals.map((s) => {
                    const stratPs = formatStrategyParamsRecord(signalStrategyParams(s));
                    const replay = signalReplayLines(s);
                    return (
                      <tr key={s.signal_id} className="border-t border-slate-800/90 hover:bg-slate-900/40">
                        <td className="px-3 py-2 font-medium text-slate-100">{s.signal_id}</td>
                        <td className="px-3 py-2">{s.symbol}</td>
                        <td className="px-3 py-2">{s.action === "buy" ? "买入" : s.action === "sell" ? "卖出" : s.action}</td>
                        <td className="px-3 py-2">
                          <div>{quantityLabel(s)}</div>
                          {quantityAdjustmentLabel(s) ? (
                            <div className="mt-0.5 text-[10px] text-amber-300">{quantityAdjustmentLabel(s)}</div>
                          ) : null}
                        </td>
                        <td className="px-3 py-2">{s.suggested_price ?? "-"}</td>
                        <td className="max-w-[220px] px-3 py-2">
                          <div className="text-sm text-slate-200">{s.strategy_label || s.strategy || "-"}</div>
                          {stratPs ? (
                            <div className="mt-0.5 break-words text-[10px] leading-snug text-slate-500" title={stratPs}>
                              ({stratPs})
                            </div>
                          ) : null}
                        </td>
                        <td className="px-3 py-2 text-cyan-300">{s.strategy_score ?? "-"}</td>
                        <td className="px-3 py-2 text-xs text-slate-300" title={safeStringify(s.trace || {})}>
                          {humanizeReason(s.reason)}
                          {replay.length ? (
                            <details className="mt-1 max-w-[320px] text-[10px] text-slate-400">
                              <summary className="cursor-pointer text-cyan-300">策略信号回放</summary>
                              <div className="mt-1 space-y-0.5">
                                {replay.map((line) => (
                                  <div key={line}>{line}</div>
                                ))}
                              </div>
                            </details>
                          ) : null}
                        </td>
                        <td className="px-3 py-2">{formatTime(s.created_at)}</td>
                        <td className="px-3 py-2">{formatTime(s.expires_at)}</td>
                        <td className="px-3 py-2">
                          <button
                            className="rounded-lg bg-gradient-to-r from-emerald-600 to-teal-600 px-2.5 py-1.5 text-xs text-white shadow hover:opacity-90 disabled:opacity-50"
                            onClick={() => confirmSignal(s.signal_id)}
                            disabled={!!confirming[s.signal_id]  || !workerUiRunning} title={!workerUiRunning ? "Worker 未运行，请先启动 Worker" : undefined}
                          >
                            {confirming[s.signal_id] ? "确认中..." : "确认下单"}
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {executedSignals.length > 0 && (
        <div className="panel space-y-2">
          <div className={PANEL_TITLE_CLS}>Order results</div>
          <div className="overflow-x-auto rounded-lg border border-slate-700/70">
            <table className="w-full min-w-[1200px] text-sm">
              <thead className="bg-slate-900/70 text-left text-slate-300">
                <tr>
                  <th className="px-3 py-2">Signal</th>
                  <th className="px-3 py-2">Symbol</th>
                  <th className="px-3 py-2">Side</th>
                  <th className="px-3 py-2">Quantity</th>
                  <th className="px-3 py-2">Fill</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2">Broker</th>
                  <th className="px-3 py-2">Order ID</th>
                  <th className="px-3 py-2">Strategy</th>
                  <th className="px-3 py-2">Updated</th>
                  <th className="px-3 py-2">Actions</th>
                </tr>
              </thead>
              <tbody>
                {executedSignals.slice(0, 20).map((s) => {
                  const stratPs = formatStrategyParamsRecord(signalStrategyParams(s));
                  const orderId = orderIdOf(s) || "-";
                  const brokerStatus = brokerStatusOf(s) || "-";
                  const attention = needsOrderAttention(s);
                  const syncBusy = !!orderActionBusy[`sync:${s.signal_id}`];
                  const resolveBusy = !!orderActionBusy[`resolve:${s.signal_id}`];
                  const exec = (s as any)?.execution_result || {};
                  const errorText = orderErrorText(s);
                  const orderDiag = orderDiagnosticText(s);
                  const explanation = orderExceptionExplanation(s);
                  const replay = signalReplayLines(s);
                  const pc = (s as any)?.position_consistency;
                  const brokerDetail = (s as any)?.broker_order_detail;
                  return (
                    <tr key={s.signal_id} className="border-t border-slate-800/90 hover:bg-slate-900/40">
                      <td className="px-3 py-2 font-medium text-slate-100">{s.signal_id}</td>
                      <td className="px-3 py-2">{s.symbol}</td>
                      <td className="px-3 py-2">{s.action === "buy" ? "Buy" : s.action === "sell" ? "Sell" : s.action}</td>
                      <td className="px-3 py-2">
                        <div>{quantityLabel(s)}</div>
                        {quantityAdjustmentLabel(s) ? (
                          <div className="mt-0.5 text-[10px] text-amber-300">{quantityAdjustmentLabel(s)}</div>
                        ) : null}
                      </td>
                      <td className="px-3 py-2">
                        {fillLabel(s) ? <span className="text-emerald-300">{fillLabel(s)}</span> : <span className="text-slate-500">-</span>}
                      </td>
                      <td className="px-3 py-2">
                        <div className="flex flex-col gap-1">
                          <span className={`inline-flex w-fit rounded-full border px-2 py-0.5 text-xs ${statusTone(s.status)}`}>
                            {s.status || "unknown"}
                          </span>
                          {attention && !s.manual_resolution ? <span className="text-[10px] text-amber-300">Needs review</span> : null}
                          {s.manual_resolution ? <span className="text-[10px] text-slate-400">Resolved: {s.manual_resolution}</span> : null}
                        </div>
                      </td>
                      <td className="px-3 py-2">
                        <span className={`inline-flex w-fit rounded-full border px-2 py-0.5 text-xs ${statusTone(brokerStatus)}`}>
                          {brokerStatus}
                        </span>
                      </td>
                      <td className="max-w-[150px] break-all px-3 py-2 font-mono text-xs text-slate-300">{orderId}</td>
                      <td className="max-w-[220px] px-3 py-2">
                        <div className="text-sm text-slate-200">{s.strategy_label || s.strategy || "-"}</div>
                        {stratPs ? (
                          <div className="mt-0.5 break-words text-[10px] leading-snug text-slate-500" title={stratPs}>
                            ({stratPs})
                          </div>
                        ) : null}
                      </td>
                      <td className="px-3 py-2">{formatTime((s as any).updated_at || s.created_at)}</td>
                      <td className="px-3 py-2">
                        <div className="flex flex-wrap gap-1.5">
                          <button
                            className="rounded border border-cyan-500/40 px-2 py-1 text-xs text-cyan-200 hover:bg-cyan-500/10 disabled:opacity-50"
                            onClick={() => syncSignalOrder(s.signal_id)}
                            disabled={syncBusy  || !orderId || orderId === "-"}
                            title={errorText || undefined}
                          >
                            {syncBusy ? "Syncing" : "Sync"}
                          </button>
                          {attention ? (
                            <>
                              <button
                                className="rounded border border-emerald-500/40 px-2 py-1 text-xs text-emerald-200 hover:bg-emerald-500/10 disabled:opacity-50"
                                onClick={() => resolveSignalOrder(s.signal_id, "reviewed")}
                                disabled={resolveBusy }
                              >
                                Reviewed
                              </button>
                              <button
                                className="rounded border border-slate-500/50 px-2 py-1 text-xs text-slate-200 hover:bg-slate-500/10 disabled:opacity-50"
                                onClick={() => resolveSignalOrder(s.signal_id, "ignored")}
                                disabled={resolveBusy }
                              >
                                Ignore
                              </button>
                            </>
                          ) : null}
                        </div>
                        {errorText || orderDiag ? (
                          <div className="mt-1 max-w-[240px] truncate text-[10px] text-rose-300" title={[errorText, orderDiag].filter(Boolean).join(" · ")}>
                            {orderDiag || errorText}
                          </div>
                        ) : null}
                        {explanation ? (
                          <div className="mt-1 max-w-[280px] rounded border border-amber-500/30 bg-amber-950/20 p-2 text-[10px] leading-relaxed text-amber-100">
                            <div>{explanation.summary}</div>
                            <div className="mt-0.5 text-amber-200/80">建议：{explanation.next}</div>
                          </div>
                        ) : null}
                        {replay.length ? (
                          <details className="mt-1 max-w-[280px] text-[10px] text-slate-400">
                            <summary className="cursor-pointer text-cyan-300">策略信号回放</summary>
                            <div className="mt-1 space-y-0.5">
                              {replay.map((line) => (
                                <div key={line}>{line}</div>
                              ))}
                            </div>
                          </details>
                        ) : null}
                        {pc || brokerDetail ? (
                          <details className="mt-1 max-w-[260px] text-[10px] text-slate-400">
                            <summary className="cursor-pointer text-cyan-300">详情</summary>
                            {pc ? (
                              <div className="mt-1">
                                持仓校验：实际 {pc.actual_quantity ?? "-"} / 预期 {pc.expected_quantity ?? "-"}
                                {pc.expected_after_quantity != null ? ` / 预期卖后 ${pc.expected_after_quantity}` : ""}
                              </div>
                            ) : null}
                            {brokerDetail ? (
                              <pre className="mt-1 max-h-28 overflow-auto whitespace-pre-wrap break-all rounded bg-slate-950/70 p-2">
                                {safeStringify(brokerDetail)}
                              </pre>
                            ) : null}
                          </details>
                        ) : null}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {cfg && strategyParamsModal ? (
        <div
          className="fixed inset-0 z-[100] flex items-center justify-center bg-black/65 p-4"
          role="dialog"
          aria-modal="true"
          aria-labelledby="strategy-params-modal-title"
          onClick={() => setStrategyParamsModal(null)}
        >
          <div
            className="max-h-[85vh] w-full max-w-lg overflow-y-auto rounded-xl border border-slate-600/90 bg-slate-950 p-4 shadow-2xl shadow-black/50"
            onClick={(e) => e.stopPropagation()}
          >
            {(() => {
              const sn = strategyParamsModal;
              const opt = strategyOptions.find((x) => x.name === sn);
              const label = opt?.label || sn;
              const keys = paramKeysForStrategy(sn);
              return (
                <>
                  <div className="flex flex-wrap items-start justify-between gap-2 border-b border-slate-700/80 pb-3">
                    <div>
                      <h2 id="strategy-params-modal-title" className="text-sm font-semibold text-slate-100">
                        自定义参数 · {label}
                      </h2>
                      <p className="mt-0.5 font-mono text-[11px] text-slate-500">{sn}</p>
                    </div>
                    <button
                      type="button"
                      className="rounded-lg border border-slate-600 px-2.5 py-1 text-xs text-slate-300 hover:bg-slate-800"
                      onClick={() => setStrategyParamsModal(null)}
                    >
                      关闭
                    </button>
                  </div>
                  <p className="mt-3 text-[11px] leading-snug text-slate-500">
                    修改会立即写入当前配置（保存配置后落盘）。留空表示使用策略默认。
                  </p>
                  <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
                    <button
                      type="button"
                      className="rounded border border-amber-600/50 px-2 py-1 text-[11px] text-amber-200/90 hover:bg-amber-500/10"
                      onClick={() => {
                        resetStrategyParams(sn);
                      }}
                    >
                      恢复默认
                    </button>
                  </div>
                  {keys.length === 0 ? (
                    <p className="mt-4 text-sm text-slate-500">暂无参数字段定义（使用代码内默认）。</p>
                  ) : (
                    <div className="mt-4 grid grid-cols-1 gap-3 sm:grid-cols-2">
                      {keys.map((pk) => (
                        <label key={pk} className="flex flex-col gap-1 text-xs text-slate-400">
                          <span className="text-slate-500">{pk}</span>
                          <input
                            type="number"
                            step="any"
                            className={`${INPUT_CLS} py-2 text-sm`}
                            value={displayParamInputValue(sn, pk)}
                            placeholder="默认"
                            onChange={(e) => patchStrategyParam(sn, pk, e.target.value)}
                          />
                        </label>
                      ))}
                    </div>
                  )}
                  <div className="mt-5 flex justify-end border-t border-slate-700/80 pt-3">
                    <button
                      type="button"
                      className="rounded-lg bg-cyan-600 px-4 py-2 text-sm font-medium text-white hover:bg-cyan-500"
                      onClick={() => setStrategyParamsModal(null)}
                    >
                      完成
                    </button>
                  </div>
                </>
              );
            })()}
          </div>
        </div>
      ) : null}
    </PageShell>
  );
}
