"use client";

import { Fragment, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { Maximize2, Minimize2, PanelLeftClose, PanelLeftOpen } from "lucide-react";

import { ShadowJournalCard } from "@/components/shadow-journal-card";
import { QqqDailyResearchCard } from "@/components/qqq-daily-research-card";
import { PageShell } from "@/components/ui/page-shell";
import { OptionStrategyWorkspace } from "@/components/option-strategy-workspace";
import { StrategyRuntimeMonitor } from "@/components/strategy-runtime-monitor";
import { readStrategyContext, readLabView, sectionForLabView, strategyWorkspaceHref, switchStrategyInstance, selectionForCompletedRun, strategyInstanceLabels, type StrategyContext } from "@/lib/option-strategy-workspace";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";
import { useOptionStrategySnapshot } from "@/lib/use-option-strategy-snapshot";
import {
  DEFAULT_MULTI_STRATEGY_VARIANTS_TEXT,
  MultiStrategyVariantsControl,
  parseMultiStrategyVariants,
  qqq0dteStrategyVariantLabel,
} from "../strategy/qqq-0dte/multi-strategy-variants-control";
import { STRATEGY_CONFIG_FIELD_HINTS } from "../strategy/qqq-0dte/strategy-config-json-hints";

type LabInstance = "0dte" | "1dte" | "stock_options_swing";
type LabView = "validation" | "matrix" | "replay" | "diagnostics" | "approvals" | "journal";
type LabStrategyVariant =
  | "reaction_zone"
  | "reaction_zone_pro"
  | "morning_strangle"
  | "morning_strangle_pro"
  | "morning_double_strangle"
  | "morning_directional"
  | "gamma_scalping"
  | "gamma_pro"
  | "opening_orb_retest_pro"
  | "oa_orb_60m_0dte"
  | "oa_orb_credit_60m_0dte"
  | "multi_strategy"
  | "swing_trend_call"
  | "swing_pullback_call"
  | "swing_breakout_call"
  | "swing_event_filtered_call";
type CandidateGenerator = "deterministic" | "tradingagents";
type ResearchDimension =
  | "risk_controls"
  | "time_window"
  | "combined"
  | "leg_gap"
  | "reaction_zone_width"
  | "volume_confirmation"
  | "holding_time"
  | "vwap_filter"
  | "tp_sl"
  | "gamma_scenario";

const PRO_PROTECTION_DEFAULTS = {
  pro_market_regime_enabled: true,
  pro_market_regime_lookback_bars: 6,
  pro_market_regime_min_range_pct: 0.001,
  pro_market_regime_min_efficiency: 0.45,
  pro_strategy_invalidation_enabled: true,
  pro_strategy_invalidation_confirm_bars: 2,
  pro_strategy_invalidation_vwap_tolerance_pct: 0.0005,
  pro_trailing_profit_enabled: true,
  pro_trailing_activation_return: 0.2,
  pro_trailing_drawdown_ratio: 0.3,
};

const PRO_PROTECTION_STRATEGIES = new Set<LabStrategyVariant>(["reaction_zone_pro", "morning_strangle_pro", "gamma_pro", "opening_orb_retest_pro", "multi_strategy"]);

type DataQualityCheck = {
  id?: string;
  severity?: "ok" | "info" | "warn" | "error" | string;
  title?: string;
  detail?: string;
  value?: any;
};

type ValidationRow = {
  days?: number | string | string[];
  kind?: string;
  train_days?: string[];
  validation_days?: string[];
  ok?: boolean;
  error?: string;
  metrics?: Record<string, any>;
};

type LabCandidate = {
  plan_origin?: { revision: number; instance: string };
  candidate_id?: string;
  title?: string;
  generator?: string;
  generator_mode?: string;
  agent_action?: string;
  confidence?: number;
  reasoning?: string[];
  strategy_config_patch?: Record<string, any>;
  strategy_config?: Record<string, any>;
  research_controls?: Record<string, any>;
  matrix_research?: Record<string, any>;
  validation?: {
    passed?: boolean;
    selection_passed?: boolean;
    holdout_passed?: boolean;
    mode?: string;
    summary?: Record<string, any>;
    rows?: ValidationRow[];
    holdout?: ValidationRow & { metrics?: Record<string, any> };
    holdout_summary?: Record<string, any>;
    walk_forward?: Record<string, any>;
    blockers?: string[];
    gate?: Record<string, any>;
  };
  safety_note?: string;
};

type LabRun = {
  run_id?: string;
  created_at?: string;
  instance?: LabInstance | string;
  status?: string;
  request?: Record<string, any>;
  pipeline?: Array<{ stage?: string; label?: string; status?: string; mode?: string }>;
  data_quality?: {
    ok?: boolean;
    summary?: Record<string, any>;
    checks?: DataQualityCheck[];
    current_config?: Record<string, any>;
  };
  candidates?: LabCandidate[];
  approvals?: any[];
  approved_candidate_id?: string;
  strategy_diagnostics?: Record<string, any>;
  correlation_heatmap?: Record<string, any>;
  auto_tune?: {
    mode?: string;
    protocol?: string;
    validation_mode?: string;
    attempts?: Array<Record<string, any>>;
    selected_passed?: boolean;
    selected_selection_passed?: boolean;
    selected_holdout_passed?: boolean;
    selected_rank?: number;
    selected_grid_params?: Record<string, any>;
    selected_robustness?: Record<string, any>;
    selected_cost_stress?: Array<Record<string, any>>;
    journal_feedback?: Record<string, any>;
    feedback_reasons?: string[];
    note?: string;
  };
  disclaimer?: string;
};

type LabStatus = {
  ok?: boolean;
  instance?: string;
  data_quality?: {
    ok?: boolean;
    summary?: Record<string, any>;
    checks?: DataQualityCheck[];
    current_config?: Record<string, any>;
  };
  last_run?: LabRun | null;
  last_approval?: Record<string, any> | null;
  approval_history?: LabApproval[];
  deployment?: Record<string, any>;
  capabilities?: Record<string, any>;
};

type DiffRow = {
  field?: string;
  before?: any;
  after?: any;
};

type LabApproval = {
  approval_id?: string;
  approved_at?: string;
  approved_by?: string;
  run_id?: string;
  candidate_id?: string;
  instance?: string;
  live_config_path?: string;
  strategy_config?: Record<string, any>;
  strategy_config_patch?: Record<string, any>;
  previous_strategy_config?: Record<string, any>;
  previous_config?: Record<string, any>;
  next_config?: Record<string, any>;
  validation_summary?: Record<string, any>;
  diff?: DiffRow[];
  publish_state?: string;
  worker_reload_required?: boolean;
};

type ApprovalSnapshotRow = {
  field: string;
  value: any;
  before?: any;
  after?: any;
  changed: boolean;
};

type DiffPreview = {
  ok?: boolean;
  run_id?: string;
  candidate_id?: string;
  instance?: string;
  live_config_path?: string;
  strategy_config_patch?: Record<string, any>;
  diff?: DiffRow[];
  force?: boolean;
};

type LabTask = {
  task_id?: string;
  status?: "queued" | "running" | "completed" | "failed" | string;
  created_at?: string;
  updated_at?: string;
  completed_at?: string;
  instance?: string;
  progress_pct?: number;
  progress_stage?: string;
  progress_text?: string;
  error?: string;
  run_id?: string;
  run?: LabRun | null;
  matrix_result?: MatrixStudyResult | null;
  request?: Record<string, any>;
  events?: Array<{ ts?: string; stage?: string; pct?: number; text?: string }>;
};

type CandidateEditState = {
  candidateId: string;
  patchText: string;
  error?: string;
};

type MatrixStudySort = "balanced" | "win_rate" | "realized_pnl";

type MatrixStudyRow = {
  grid_params?: Record<string, any>;
  strategy_config?: Record<string, any>;
  realized_pnl?: number;
  return_pct?: number;
  total_fee?: number;
  closed_trades?: number;
  wins?: number;
  losses?: number;
  win_rate_pct?: number;
};

type MatrixStudyResult = {
  symbol?: string;
  days?: number;
  bar_count_rth?: number;
  combinations_run?: number;
  screening_combinations?: number;
  full_combinations?: number;
  screen_days?: number;
  full_days?: number;
  cache_hit?: boolean;
  snapshot_id?: string;
  assistant_insight?: { source?: string; available?: boolean; text?: string; note?: string };
  disclaimer?: string;
  top?: MatrixStudyRow[];
};

type MatrixSnapshot = {
  snapshot_id?: string;
  created_at?: string;
  instance?: string;
  symbol?: string;
  cache_key?: string;
  cache_hit?: boolean;
  source?: {
    run_id?: string;
    candidate_id?: string;
    candidate_title?: string;
    preset_id?: string;
    preset_title?: string;
  };
  request?: {
    grid?: Record<string, Array<number | string | boolean>>;
    strategy_config?: Record<string, any>;
    symbol?: string;
    screen_days?: number;
    full_days?: number;
    kline?: string;
    rth_only?: boolean;
    use_server_kline_cache?: boolean;
    top_k?: number;
    generate_llm_insight?: boolean;
    snapshot_context?: Record<string, any>;
  };
  result?: MatrixStudyResult;
};

type MatrixPreset = {
  id: string;
  strategyVariant: LabStrategyVariant;
  title: string;
  description: string;
  grid: Record<string, Array<number | string>>;
};

type MatrixParameterOption = {
  field: string;
  label: string;
  description: string;
  unit: string;
  defaultValues: Array<number | string | boolean>;
};

type MatrixGridDraftRow = {
  id: string;
  field: string;
  valuesText: string;
};

type MatrixGridValidation =
  | { ok: true; grid: Record<string, Array<number | string | boolean>>; combinations: number; variableAxes: number; fixedParameters: number }
  | { ok: false; error: string; combinations: number; variableAxes: number; fixedParameters: number };

const MATRIX_MAX_VARIABLE_AXES = 4;
const MATRIX_MAX_TOTAL_PARAMETERS = 16;

const MATRIX_LEGACY_FIELD_ALIASES: Record<string, string> = {
  gamma_hard_stop_loss_pct_ui: "gamma_pro_hard_stop_loss_pct_ui",
  gamma_take_profit_min_return_ui: "gamma_pro_take_profit_return_ui",
  gamma_vwap_deviation_pct_ui: "gamma_pro_vwap_max_deviation_pct_ui",
};

function matrixGridRowsFromGrid(grid: Record<string, Array<number | string | boolean>>): MatrixGridDraftRow[] {
  return Object.entries(grid).map(([field, values], index) => ({
    id: `${field}-${index}`,
    field,
    valuesText: values.join(", "),
  }));
}

function parseMatrixGridValues(valuesText: string): Array<number | string | boolean> {
  const seen = new Set<string>();
  const values: Array<number | string | boolean> = [];
  for (const raw of valuesText.split(/[,;，；\n]/)) {
    const token = raw.trim();
    if (!token) continue;
    const lower = token.toLowerCase();
    const value: number | string | boolean =
      lower === "true" ? true : lower === "false" ? false : Number.isFinite(Number(token)) ? Number(token) : token;
    const key = JSON.stringify(value);
    if (!seen.has(key)) {
      seen.add(key);
      values.push(value);
    }
  }
  return values;
}

function validateMatrixGridDraft(rows: MatrixGridDraftRow[]): MatrixGridValidation {
  const active = rows.filter((row) => row.field.trim() || row.valuesText.trim());
  if (!active.length) return { ok: false, error: "请至少保留一个研究参数轴", combinations: 0, variableAxes: 0, fixedParameters: 0 };
  if (active.length > MATRIX_MAX_TOTAL_PARAMETERS) return { ok: false, error: `最多保留 ${MATRIX_MAX_TOTAL_PARAMETERS} 个研究参数（其中动态轴最多 ${MATRIX_MAX_VARIABLE_AXES} 个）`, combinations: 0, variableAxes: 0, fixedParameters: 0 };
  const grid: Record<string, Array<number | string | boolean>> = {};
  let combinations = 1;
  let variableAxes = 0;
  let fixedParameters = 0;
  for (const row of active) {
    const field = row.field.trim();
    if (!/^[A-Za-z][A-Za-z0-9_]*$/.test(field)) {
      return { ok: false, error: `字段名无效：${field || "未填写"}`, combinations: 0, variableAxes, fixedParameters };
    }
    if (grid[field]) return { ok: false, error: `字段重复：${field}`, combinations: 0, variableAxes, fixedParameters };
    const values = parseMatrixGridValues(row.valuesText);
    if (!values.length) return { ok: false, error: `${MATRIX_FIELD_LABELS[field] || field} 至少需要一个候选值`, combinations: 0, variableAxes, fixedParameters };
    if (values.length > 10) return { ok: false, error: `${MATRIX_FIELD_LABELS[field] || field} 最多填写 10 个候选值`, combinations: 0, variableAxes, fixedParameters };
    if (values.length > 1) variableAxes += 1;
    else fixedParameters += 1;
    if (variableAxes > MATRIX_MAX_VARIABLE_AXES) {
      return { ok: false, error: `动态研究轴最多 ${MATRIX_MAX_VARIABLE_AXES} 个；只有一个候选值的固定参数不计入该限制`, combinations: 0, variableAxes, fixedParameters };
    }
    combinations *= values.length;
    if (combinations > 100) return { ok: false, error: `当前组合数 ${combinations} 超过上限 100`, combinations, variableAxes, fixedParameters };
    grid[field] = values;
  }
  return { ok: true, grid, combinations, variableAxes, fixedParameters };
}

const INSTANCE_OPTIONS: Array<{ value: LabInstance; label: string }> = [
  { value: "0dte", label: strategyInstanceLabels["0dte"] },
  { value: "1dte", label: strategyInstanceLabels["1dte"] },
  { value: "stock_options_swing", label: strategyInstanceLabels["stock_options_swing"] },
];

const INTRADAY_STRATEGY_OPTIONS: Array<{ value: LabStrategyVariant; label: string; description: string }> = [
  { value: "reaction_zone", label: "反应区", description: "关键价位反应区 + 成交量确认的单腿策略" },
  { value: "reaction_zone_pro", label: "反应区 Pro", description: "反应区单腿策略，增加防追单、VWAP 偏离、影线和短线过热过滤" },
  { value: "morning_strangle", label: "早盘宽跨", description: "窄幅震荡假设，双买 Call + Put" },
  { value: "morning_strangle_pro", label: "早盘宽跨 Pro", description: "按开盘区间判断方向，自动把近腿放在方向侧" },
  { value: "morning_double_strangle", label: "早盘双宽跨", description: "Call/Put 各两条腿，验证四腿步长和分腿止盈" },
  { value: "morning_directional", label: "早盘方向单", description: "涨跌幅阈值触发单腿方向" },
  { value: "gamma_scalping", label: "Gamma Scalping", description: "开盘突破 / VWAP 回归的短持仓单腿策略" },
  { value: "gamma_pro", label: "Gamma Pro", description: "突破、假突破反向和午后续航的增强 Gamma 策略" },
  { value: "opening_orb_retest_pro", label: "ORB 开盘区间回踩突破 Pro", description: "5 分钟开盘区间突破后等待回踩确认，再执行单腿方向交易" },
  { value: "oa_orb_60m_0dte", label: "Option Alpha 风格 ORB 60 分钟", description: "公开规则研究模板：60 分钟 ORB、10:30-12:00 入场；当前使用单腿执行代理，仅限研究" },
  { value: "oa_orb_credit_60m_0dte", label: "Option Alpha 风格 ORB 60 分钟信用价差", description: "QQQ 两腿信用价差；同期报价、组合风险、原生组合委托和独立验证" },
  { value: "multi_strategy", label: "多策略优选", description: "候选策略按顺序同时判断，谁先触发入场就使用谁" },
];

const LAB_VIEWS: Array<{ value: LabView; label: string }> = [
  { value: "validation", label: "候选验证" },
  { value: "matrix", label: "参数矩阵" },
  { value: "replay", label: "真实回放" },
  { value: "diagnostics", label: "诊断分析" },
  { value: "approvals", label: "审批版本" },
  { value: "journal", label: "交易复盘" },
];

const MATRIX_PRESETS: MatrixPreset[] = [
  {
    id: "reaction-zone-pro-core",
    strategyVariant: "reaction_zone_pro",
    title: "反应区 Pro 核心参数",
    description: "比较反应区宽度、心理价位步长与成交量确认，不改变实盘配置。",
    grid: {
      reaction_zone_width_pct: [0.08, 0.1, 0.12],
      psychological_step: [1, 2.5, 5],
      volume_spike_multiplier: [1.5, 2, 2.5],
    },
  },
  {
    id: "morning-strangle-pro-core",
    strategyVariant: "morning_strangle_pro",
    title: "早盘宽跨 Pro 核心参数",
    description: "比较开盘区间、近腿 OTM 与远腿 OTM 的组合。",
    grid: {
      strangle_pro_near_leg_otm_steps: [0, 1, 2],
      strangle_pro_far_leg_otm_steps: [5, 7, 9],
      strangle_pro_opening_range_minutes: [5, 8, 10],
    },
  },
  {
    id: "gamma-pro-core",
    strategyVariant: "gamma_pro",
    title: "Gamma Pro 风控参数",
    description: "比较止损、止盈与突破确认根数，保留其他策略参数不变。",
    grid: {
      gamma_pro_hard_stop_loss_pct_ui: [25, 30, 35],
      gamma_pro_take_profit_return_ui: [40, 50, 60],
      gamma_pro_breakout_confirm_bars: [0, 1, 2],
    },
  },
  {
    id: "opening-orb-retest-pro-core",
    strategyVariant: "opening_orb_retest_pro",
    title: "ORB 开盘区间回踩突破 Pro 核心参数",
    description: "比较 ORB 突破确认、回踩容差和量能门槛，保留其他策略参数不变。",
    grid: {
      orb_retest_opening_range_minutes: [5, 8, 10],
      orb_retest_retest_tolerance_pct_ui: [0.05, 0.08, 0.12],
      orb_retest_volume_ratio_min: [1, 1.2, 1.5],
    },
  },
  {
    id: "oa-orb-60m-core",
    strategyVariant: "oa_orb_60m_0dte",
    title: "Option Alpha 风格 ORB 60 分钟核心参数",
    description: "仅用于公开规则研究；比较区间长度、突破确认和量能门槛，不发布到 Worker。",
    grid: {
      orb_retest_opening_range_minutes: [60, 75, 90],
      orb_retest_breakout_confirm_bars: [1, 2, 3],
      orb_retest_volume_ratio_min: [1, 1.2, 1.5],
    },
  },
];

const SHARED_PRO_MATRIX_PARAMETER_OPTIONS: MatrixParameterOption[] = [
  {
    field: "pro_market_regime_enabled",
    label: "共用保护：行情状态过滤开关",
      description: "四个 Pro 共用；关闭后不再跳过低波动、震荡和方向冲突的入场信号。",
    unit: "开/关",
    defaultValues: [true, false],
  },
  {
    field: "pro_market_regime_lookback_bars",
    label: "共用保护：行情状态回看 K 线数",
      description: "四个 Pro 共用；用最近多少根 1 分钟 K 线判断趋势、震荡与方向效率。",
    unit: "根",
    defaultValues: [4, 6, 8],
  },
  {
    field: "pro_market_regime_min_range_pct_ui",
    label: "共用保护：最小波动幅度",
      description: "四个 Pro 共用；回看窗口波动小于该幅度时不入场，用来过滤低波动行情。",
    unit: "%",
    defaultValues: [0.05, 0.1, 0.15],
  },
  {
    field: "pro_market_regime_min_efficiency",
    label: "共用保护：趋势效率阈值",
      description: "四个 Pro 共用；0-1，越高越要求行情单边、有方向性，低于阈值视作震荡。",
    unit: "0-1",
    defaultValues: [0.35, 0.45, 0.55],
  },
  {
    field: "pro_strategy_invalidation_enabled",
    label: "共用保护：策略失效退出开关",
      description: "四个 Pro 共用；入场依据被反向价格与 VWAP 连续否定时提前退出。",
    unit: "开/关",
    defaultValues: [true, false],
  },
  {
    field: "pro_strategy_invalidation_confirm_bars",
    label: "共用保护：策略失效确认 K 线数",
      description: "四个 Pro 共用；失效条件连续成立多少根 1 分钟 K 线后才退出。",
    unit: "根",
    defaultValues: [1, 2, 3],
  },
  {
    field: "pro_strategy_invalidation_vwap_tolerance_pct_ui",
    label: "共用保护：失效 VWAP 容差",
      description: "四个 Pro 共用；价格反向穿越 VWAP 时允许的容差，越小越敏感。",
    unit: "%",
    defaultValues: [0.02, 0.05, 0.08],
  },
  {
    field: "pro_trailing_profit_enabled",
    label: "共用保护：浮盈回撤保护开关",
      description: "四个 Pro 共用；启用后，已出现的浮盈回撤到保护线时平仓。",
    unit: "开/关",
    defaultValues: [true, false],
  },
  {
    field: "pro_trailing_activation_return_ui",
    label: "共用保护：浮盈保护启动收益",
      description: "四个 Pro 共用；期权收益达到该比例后开始记录峰值并启用回撤保护。",
    unit: "%",
    defaultValues: [15, 20, 30],
  },
  {
    field: "pro_trailing_drawdown_ratio_ui",
    label: "共用保护：允许浮盈回撤",
      description: "四个 Pro 共用；相对最高浮盈允许回撤的比例，越小越早锁定利润。",
    unit: "%",
    defaultValues: [20, 30, 40],
  },
];

const MATRIX_PARAMETER_OPTIONS: Partial<Record<LabStrategyVariant, MatrixParameterOption[]>> = {
  reaction_zone_pro: [
    {
      field: "reaction_zone_width_pct",
      label: "反应区半宽",
      description: "标的价格附近被视作反应区的单侧宽度；更大时触发更少但区间更宽。",
      unit: "%",
      defaultValues: [0.08, 0.1, 0.12],
    },
    {
      field: "psychological_step",
      label: "心理价位步长",
      description: "用于生成整数或半整数心理价位网格的间距。",
      unit: "价格点",
      defaultValues: [1, 2.5, 5],
    },
    {
      field: "volume_spike_multiplier",
      label: "成交量突增倍数",
      description: "当前成交量相对近期均量达到该倍数后，才视作放量确认。",
      unit: "倍",
      defaultValues: [1.5, 2, 2.5],
    },
    {
      field: "reaction_zone_entry_start_hhmm_et",
      label: "开仓开始时间（美东）",
      description: "反应区 Pro 允许产生新开仓信号的开始时间。",
      unit: "HH:MM",
      defaultValues: ["09:30", "09:35", "09:45"],
    },
    {
      field: "reaction_zone_entry_end_hhmm_et",
      label: "开仓结束时间（美东）",
      description: "反应区 Pro 最晚允许产生新开仓信号的时间。",
      unit: "HH:MM",
      defaultValues: ["15:00", "15:15", "15:30"],
    },
    {
      field: "reaction_zone_force_close_hhmm_et",
      label: "最晚强制平仓时间（美东）",
      description: "反应区 Pro 在该时刻及之后强制退出。",
      unit: "HH:MM",
      defaultValues: ["15:30", "15:40", "15:45"],
    },
    {
      field: "reaction_zone_pro_max_chase_pct_ui",
      label: "最大追单距离",
      description: "突破后价格距反应区中心超过该距离时不追单，减少高位买入或低位追空。",
      unit: "%",
      defaultValues: [0.1, 0.15, 0.2],
    },
    {
      field: "reaction_zone_pro_max_vwap_deviation_pct_ui",
      label: "最大 VWAP 偏离",
      description: "价格偏离 VWAP 过大时跳过，避免短线过热位置入场。",
      unit: "%",
      defaultValues: [0.25, 0.4, 0.6],
    },
    {
      field: "reaction_zone_pro_wick_ratio_max",
      label: "反向影线比例上限",
      description: "入场 K 线反向影线占整根 K 线的最大比例；更小会更严格过滤反转风险。",
      unit: "0-1",
      defaultValues: [0.3, 0.45, 0.6],
    },
    {
      field: "reaction_zone_pro_overheat_lookback_bars",
      label: "短线过热回看 K 线数",
      description: "用最近多少根 1 分钟 K 线判断价格是否已快速单向运动。",
      unit: "根",
      defaultValues: [3, 4, 6],
    },
    {
      field: "reaction_zone_pro_overheat_move_pct_ui",
      label: "短线过热最大涨跌幅",
      description: "回看窗口同向涨跌超过该比例时不追单。",
      unit: "%",
      defaultValues: [0.2, 0.3, 0.45],
    },
    {
      field: "reaction_zone_pro_require_pullback_confirm",
      label: "回踩确认开关",
      description: "是否要求突破后先回踩反应区附近，再确认继续向原方向入场。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    {
      field: "reaction_zone_pro_pullback_tolerance_pct_ui",
      label: "回踩确认容差",
      description: "回踩时允许价格偏离反应区边界的最大距离。",
      unit: "%",
      defaultValues: [0.04, 0.08, 0.12],
    },
    {
      field: "reaction_zone_pro_require_vwap_direction",
      label: "VWAP 方向确认开关",
      description: "是否要求买 Call 位于 VWAP 上方、买 Put 位于 VWAP 下方。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    {
      field: "reaction_zone_pro_vwap_direction_tolerance_pct_ui",
      label: "VWAP 方向容差",
      description: "价格贴近 VWAP 时允许的方向判断容差，避免刚好贴线被误拦截。",
      unit: "%",
      defaultValues: [0.02, 0.05, 0.08],
    },
    {
      field: "reaction_zone_pro_neutralize_repaired_opening_bias",
      label: "开盘偏向修复中性化开关",
      description: "低开后站回开盘价/VWAP，或高开后跌回时，是否取消早盘方向偏向。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    {
      field: "reaction_zone_pro_dynamic_bias_enabled",
      label: "日内动态 Bias 开关",
      description: "是否允许根据盘中行情把早盘偏多或偏空判断翻转。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    {
      field: "reaction_zone_pro_dynamic_bias_min_minutes",
      label: "动态 Bias 最短等待时间",
      description: "开盘后至少等待多少分钟，才允许重新判断盘中方向。",
      unit: "分钟",
      defaultValues: [5, 8, 12],
    },
    {
      field: "reaction_zone_pro_dynamic_bias_break_pct_ui",
      label: "动态 Bias 突破幅度",
      description: "价格相对开盘价或前收的突破达到该幅度后，才可确认日内翻多或翻空。",
      unit: "%",
      defaultValues: [0.05, 0.1, 0.15],
    },
    {
      field: "reaction_zone_pro_dynamic_bias_volume_ratio_min",
      label: "动态 Bias 最低量能比",
      description: "确认日内方向翻转所需的当前成交量相对近期均量下限。",
      unit: "倍",
      defaultValues: [1, 1.2, 1.5],
    },
    {
      field: "reaction_zone_pro_dynamic_bias_vwap_confirm",
      label: "动态 Bias VWAP 确认开关",
      description: "确认盘中方向翻转时，是否同时要求价格处于 VWAP 对应方向。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    ...SHARED_PRO_MATRIX_PARAMETER_OPTIONS,
  ],
  morning_strangle_pro: [
    {
      field: "strangle_pro_near_leg_otm_steps",
      label: "方向侧近腿 OTM 档数",
      description: "系统判断方向后，方向侧 Call 或 Put 使用的近腿行权价距离。",
      unit: "档",
      defaultValues: [0, 1, 2],
    },
    {
      field: "strangle_pro_far_leg_otm_steps",
      label: "非方向侧远腿 OTM 档数",
      description: "非方向侧腿使用的更远行权价距离，通常应大于近腿档数。",
      unit: "档",
      defaultValues: [5, 7, 9],
    },
    {
      field: "strangle_pro_opening_range_minutes",
      label: "开盘区间长度",
      description: "开盘后先等待这段时间形成区间，再判断突破方向。",
      unit: "分钟",
      defaultValues: [5, 8, 10],
    },
    {
      field: "strangle_pro_breakout_confirm_bars",
      label: "突破确认 K 线数",
      description: "突破开盘区间后需要连续确认的 1 分钟 K 线数；0 表示立即允许。",
      unit: "根",
      defaultValues: [0, 1, 2],
    },
    {
      field: "strangle_pro_direction_confidence_threshold",
      label: "方向置信度阈值",
      description: "方向评分达到该阈值后才允许开仓；数值越高越保守。",
      unit: "0-1",
      defaultValues: [0.5, 0.6, 0.7],
    },
    {
      field: "strangle_pro_max_opening_range_pct_ui",
      label: "开盘区间最大宽度",
      description: "开盘区间过宽时跳过，防止在波动已过度扩张后追单。",
      unit: "%",
      defaultValues: [0.8, 1.2, 1.6],
    },
    {
      field: "strangle_pro_breakout_buffer_pct_ui",
      label: "突破额外缓冲",
      description: "价格越过开盘区间后还需额外超过的幅度，用于降低假突破。",
      unit: "%",
      defaultValues: [0.01, 0.02, 0.04],
    },
    {
      field: "strangle_entry_start_hhmm_et",
      label: "开仓开始时间（美东）",
      description: "早盘宽跨 Pro 允许产生新开仓信号的开始时间。",
      unit: "HH:MM",
      defaultValues: ["09:35", "09:40", "09:45"],
    },
    {
      field: "strangle_entry_end_hhmm_et",
      label: "开仓结束时间（美东）",
      description: "早盘宽跨 Pro 最晚允许产生新开仓信号的时间。",
      unit: "HH:MM",
      defaultValues: ["10:00", "10:15", "10:30"],
    },
    {
      field: "strangle_force_close_hhmm_et",
      label: "最晚强制平仓时间（美东）",
      description: "早盘宽跨 Pro 在该时刻及之后强制退出。",
      unit: "HH:MM",
      defaultValues: ["11:30", "12:00", "13:00"],
    },
    {
      field: "strangle_pro_min_opening_range_pct_ui",
      label: "开盘区间最小宽度",
      description: "开盘区间低于该幅度时跳过，避免低波动环境中过早开仓。",
      unit: "%",
      defaultValues: [0, 0.1, 0.2],
    },
    {
      field: "strangle_pro_false_break_reclaim_pct_ui",
      label: "假突破收回容差",
      description: "突破后回到关键位内超过该容差时，判为假突破并跳过。",
      unit: "%",
      defaultValues: [0, 0.02, 0.05],
    },
    {
      field: "strangle_pro_overheat_lookback_bars",
      label: "短线过热回看 K 线数",
      description: "用最近多少根 1 分钟 K 线判断是否已出现快速单向运动。",
      unit: "根",
      defaultValues: [2, 3, 5],
    },
    {
      field: "strangle_pro_overheat_move_pct_ui",
      label: "短线过热最大涨跌幅",
      description: "回看窗口内同向变化超过该比例时不追单。",
      unit: "%",
      defaultValues: [0.2, 0.3, 0.45],
    },
    {
      field: "strangle_pro_volume_ratio_min",
      label: "最低量能比",
      description: "当前成交量相对近期均量达到该倍数后，方向突破才允许参与。",
      unit: "倍",
      defaultValues: [0.8, 1, 1.2],
    },
    {
      field: "strangle_pro_vwap_max_deviation_pct_ui",
      label: "最大 VWAP 偏离",
      description: "价格偏离 VWAP 过大时跳过，避免在短线过热位置追单。",
      unit: "%",
      defaultValues: [0.4, 0.6, 0.8],
    },
    {
      field: "strangle_pro_underlying_field",
      label: "方向判断价格字段",
      description: "回测时使用 1 分钟 K 线的哪一档价格来判断方向。",
      unit: "价格字段",
      defaultValues: ["open", "close", "high", "low"],
    },
    {
      field: "strangle_pro_dynamic_bias_enabled",
      label: "日内动态 Bias 开关",
      description: "是否允许开仓前按实时行情修正早盘方向判断。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    {
      field: "strangle_pro_dynamic_bias_min_minutes",
      label: "动态 Bias 最短等待时间",
      description: "开盘后至少等待多少分钟，才允许使用盘中方向修正。",
      unit: "分钟",
      defaultValues: [5, 8, 12],
    },
    {
      field: "strangle_pro_dynamic_bias_break_pct_ui",
      label: "动态 Bias 突破幅度",
      description: "反向突破开盘区间、开盘价或前收达到该幅度后，才可修正方向。",
      unit: "%",
      defaultValues: [0.05, 0.1, 0.15],
    },
    {
      field: "strangle_pro_dynamic_bias_volume_ratio_min",
      label: "动态 Bias 最低量能比",
      description: "动态方向修正所需的当前成交量相对近期均量下限。",
      unit: "倍",
      defaultValues: [1, 1.2, 1.5],
    },
    {
      field: "strangle_pro_dynamic_bias_vwap_confirm",
      label: "动态 Bias VWAP 确认开关",
      description: "方向修正时，是否要求价格同时处于 VWAP 对应方向。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    ...SHARED_PRO_MATRIX_PARAMETER_OPTIONS,
  ],
  gamma_pro: [
    {
      field: "gamma_pro_hard_stop_loss_pct_ui",
      label: "硬止损",
      description: "期权相对开仓成本的最大允许亏损，触及后立即执行止损退出。",
      unit: "%",
      defaultValues: [25, 30, 35],
    },
    {
      field: "gamma_pro_take_profit_return_ui",
      label: "最低止盈收益",
      description: "期权收益达到该比例后，普通止盈条件才可触发。",
      unit: "%",
      defaultValues: [40, 50, 60],
    },
    {
      field: "gamma_pro_breakout_confirm_bars",
      label: "突破确认 K 线数",
      description: "真突破后需要连续站稳的 1 分钟 K 线数；0 表示突破即允许。",
      unit: "根",
      defaultValues: [0, 1, 2],
    },
    {
      field: "gamma_pro_max_hold_minutes",
      label: "最长持仓时间",
      description: "单笔 Gamma Pro 持仓达到该时长后按时间规则退出。",
      unit: "分钟",
      defaultValues: [30, 45, 60],
    },
    {
      field: "gamma_pro_call_otm_steps",
      label: "Call OTM 档数",
      description: "买入 Call 时相对 ATM 向外选择的行权价档数。",
      unit: "档",
      defaultValues: [0, 1, 2],
    },
    {
      field: "gamma_pro_put_otm_steps",
      label: "Put OTM 档数",
      description: "买入 Put 时相对 ATM 向外选择的行权价档数。",
      unit: "档",
      defaultValues: [0, 1, 2],
    },
    {
      field: "gamma_pro_vwap_max_deviation_pct_ui",
      label: "最大 VWAP 偏离",
      description: "Gamma Pro 入场价格距 VWAP 超过该幅度时跳过，避免在短线过热位置追单。",
      unit: "%",
      defaultValues: [0.4, 0.6, 0.8],
    },
    {
      field: "gamma_pro_entry_start_hhmm_et",
      label: "开仓开始时间（美东）",
      description: "Gamma Pro 允许寻找新开仓信号的开始时间；不影响已有持仓的退出。",
      unit: "HH:MM",
      defaultValues: ["09:45", "10:00", "10:15"],
    },
    {
      field: "gamma_pro_entry_end_hhmm_et",
      label: "开仓结束时间（美东）",
      description: "Gamma Pro 最晚允许产生新开仓信号的时间。",
      unit: "HH:MM",
      defaultValues: ["15:00", "15:15", "15:30"],
    },
    {
      field: "gamma_pro_midday_skip_start_hhmm_et",
      label: "午间跳过开始（美东）",
      description: "午间暂停新开仓窗口的开始时间，用于研究是否避开低质量时段。",
      unit: "HH:MM",
      defaultValues: ["11:30", "12:00", "12:30"],
    },
    {
      field: "gamma_pro_midday_skip_end_hhmm_et",
      label: "午间跳过结束（美东）",
      description: "午间暂停新开仓窗口的结束时间。",
      unit: "HH:MM",
      defaultValues: ["12:30", "13:00", "13:30"],
    },
    {
      field: "gamma_pro_afternoon_start_hhmm_et",
      label: "午后续航开始（美东）",
      description: "午后 VWAP 回踩续航分支开始参与判断的时间。",
      unit: "HH:MM",
      defaultValues: ["13:00", "13:30", "14:00"],
    },
    {
      field: "gamma_pro_force_close_hhmm_et",
      label: "最晚强制平仓时间（美东）",
      description: "Gamma Pro 在该时刻及之后强制退出，防止 0DTE 临近收盘风险。",
      unit: "HH:MM",
      defaultValues: ["15:30", "15:40", "15:45"],
    },
    {
      field: "gamma_pro_overheat_lookback_bars",
      label: "短线过热回看 K 线数",
      description: "用最近多少根 1 分钟 K 线评估是否已快速单向拉升或下跌。",
      unit: "根",
      defaultValues: [2, 3, 5],
    },
    {
      field: "gamma_pro_overheat_move_pct_ui",
      label: "短线过热最大涨跌幅",
      description: "回看窗口内同向变化超过该比例时不追单。",
      unit: "%",
      defaultValues: [0.2, 0.3, 0.45],
    },
    {
      field: "gamma_pro_enable_false_breakout_reversal",
      label: "假突破反转分支开关",
      description: "突破后迅速收回关键位内时，是否允许反向信号参与入场判断。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    {
      field: "gamma_pro_vwap_pullback_pct_ui",
      label: "午后 VWAP 回踩容差",
      description: "午后续航分支允许价格回踩 VWAP 的最大距离。",
      unit: "%",
      defaultValues: [0.08, 0.15, 0.25],
    },
    {
      field: "gamma_pro_require_leader_confirmation",
      label: "龙头联动确认开关",
      description: "是否要求配置的龙头标的同步确认 QQQ 的方向，关闭会增加信号数量。",
      unit: "开/关",
      defaultValues: [true, false],
    },
    ...SHARED_PRO_MATRIX_PARAMETER_OPTIONS,
  ],
  opening_orb_retest_pro: [
    {
      field: "orb_retest_opening_range_minutes",
      label: "ORB 开盘区间长度",
      description: "开盘后用于形成 ORB 高低点的分钟数。",
      unit: "分钟",
      defaultValues: [5, 8, 10],
    },
    {
      field: "orb_retest_breakout_confirm_bars",
      label: "ORB 突破确认 K 数",
      description: "突破开盘区间后需要确认的 1 分钟 K 线数。",
      unit: "根",
      defaultValues: [1, 2, 3],
    },
    {
      field: "orb_retest_retest_tolerance_pct_ui",
      label: "ORB 回踩容差",
      description: "价格回踩突破位时允许的最大相对距离。",
      unit: "%",
      defaultValues: [0.05, 0.08, 0.12],
    },
    {
      field: "orb_retest_volume_ratio_min",
      label: "ORB 最低量能比",
      description: "突破/回踩确认所需的成交量相对近期均量下限。",
      unit: "倍",
      defaultValues: [1, 1.2, 1.5],
    },
    {
      field: "orb_retest_vwap_tolerance_pct_ui",
      label: "ORB VWAP 容差",
      description: "方向信号相对 VWAP 的允许偏离范围。",
      unit: "%",
      defaultValues: [0.02, 0.03, 0.05],
    },
    {
      field: "orb_retest_max_chase_pct_ui",
      label: "ORB 最大追单距离",
      description: "回踩确认后价格偏离突破位过大时跳过，避免追高/追低。",
      unit: "%",
      defaultValues: [0.1, 0.15, 0.25],
    },
    {
      field: "orb_retest_max_hold_minutes",
      label: "ORB 最长持仓",
      description: "单笔 ORB 期权持仓达到该时长后退出。",
      unit: "分钟",
      defaultValues: [15, 20, 30],
    },
    {
      field: "orb_retest_hard_stop_loss_pct_ui",
      label: "ORB 硬止损",
      description: "期权相对开仓成本的最大允许亏损。",
      unit: "%",
      defaultValues: [25, 35, 45],
    },
    {
      field: "orb_retest_take_profit_return_ui",
      label: "ORB 止盈收益",
      description: "期权收益达到该比例后触发止盈。",
      unit: "%",
      defaultValues: [40, 60, 80],
    },
    {
      field: "orb_retest_entry_start_hhmm_et",
      label: "ORB 入场开始（美东）",
      description: "ORB 允许产生新开仓信号的开始时间。",
      unit: "HH:MM",
      defaultValues: ["09:36", "09:38", "09:40"],
    },
    {
      field: "orb_retest_entry_end_hhmm_et",
      label: "ORB 入场结束（美东）",
      description: "ORB 最晚允许产生新开仓信号的时间。",
      unit: "HH:MM",
      defaultValues: ["10:00", "10:15", "10:30"],
    },
    {
      field: "orb_retest_force_close_hhmm_et",
      label: "ORB 强制平仓（美东）",
      description: "ORB 在该时刻及之后强制退出。",
      unit: "HH:MM",
      defaultValues: ["15:30", "15:45", "15:55"],
    },
    ...SHARED_PRO_MATRIX_PARAMETER_OPTIONS,
  ],
  oa_orb_60m_0dte: [
    {
      field: "orb_retest_opening_range_minutes",
      label: "公开 ORB 开盘区间长度",
      description: "Option Alpha 风格公开规则研究参数；默认 60 分钟，当前仍使用单腿执行代理。",
      unit: "分钟",
      defaultValues: [60, 75, 90],
    },
    {
      field: "orb_retest_breakout_confirm_bars",
      label: "公开 ORB 突破确认 K 数",
      description: "突破 60 分钟区间后需要连续确认的 1 分钟 K 线数。",
      unit: "根",
      defaultValues: [1, 2, 3],
    },
    {
      field: "oa_orb_min_range_pct",
      label: "公开 ORB 最小区间幅度",
      description: "开盘区间相对低点的最小幅度，默认 0.2%；不足时只记录为无信号。",
      unit: "%",
      defaultValues: [0.15, 0.2, 0.3],
    },
    ...SHARED_PRO_MATRIX_PARAMETER_OPTIONS,
  ],
};

const MATRIX_FIELD_LABELS: Record<string, string> = Object.fromEntries(
  Object.values(MATRIX_PARAMETER_OPTIONS)
    .flatMap((options) => options || [])
    .map((option) => [option.field, option.label]),
);

function matrixParameterOptionsFor(strategyVariant?: LabStrategyVariant): MatrixParameterOption[] {
  return strategyVariant ? MATRIX_PARAMETER_OPTIONS[strategyVariant] || [] : [];
}

function matrixParameterOptionFor(strategyVariant: LabStrategyVariant | undefined, field: string): MatrixParameterOption | undefined {
  return matrixParameterOptionsFor(strategyVariant).find((option) => option.field === field);
}

const SWING_STRATEGY_OPTIONS: Array<{ value: LabStrategyVariant; label: string; description: string }> = [
  { value: "swing_trend_call", label: "趋势买入 Call", description: "日线多头排列和趋势分触发，验证 DTE、止盈止损和预算" },
  { value: "swing_pullback_call", label: "回调买入 Call", description: "大趋势向上但不过度远离 MA20，减少追高" },
  { value: "swing_breakout_call", label: "突破买入 Call", description: "近期新高和强趋势触发，止损更严格" },
  { value: "swing_event_filtered_call", label: "事件过滤趋势 Call", description: "更长 DTE 和事件窗口过滤，降低财报/宏观跳空风险" },
];

const STRATEGY_OPTIONS = [...INTRADAY_STRATEGY_OPTIONS, ...SWING_STRATEGY_OPTIONS];

const GENERATOR_OPTIONS: Array<{ value: CandidateGenerator; label: string }> = [
  { value: "deterministic", label: "规则生成器" },
  { value: "tradingagents", label: "TradingAgents 入口" },
];

const RESEARCH_DIMENSION_OPTIONS: Array<{ value: ResearchDimension; label: string; description: string }> = [
  { value: "risk_controls", label: "风控优先", description: "验证步长、止盈止损，不主动改时间" },
  { value: "leg_gap", label: "Leg gap", description: "Double strangle only: compare long/short leg gap = 1/2/3; timing unchanged" },
  { value: "time_window", label: "时间窗口优先", description: "验证入场窗口和强平时间，不主动改 TP/SL" },
  { value: "combined", label: "综合候选", description: "时间、步长和风控一起变化，需二次归因" },
];

function researchDimensionOptionsFor(strategy: LabStrategyVariant, instance?: LabInstance): Array<{ value: ResearchDimension; label: string; description: string }> {
  if (instance === "stock_options_swing") {
    return [
      { value: "risk_controls", label: "预算 / 风控", description: "验证权利金预算、价差结构、止盈止损、bid/ask spread 和趋势门槛。" },
      { value: "leg_gap", label: "价差宽度 / OTM", description: "比较 Debit Spread 宽度、OTM 百分比和持有周期。" },
      { value: "time_window", label: "DTE / 持有周期", description: "验证目标 DTE、到期前退出 DTE 和趋势退出确认。" },
      { value: "combined", label: "综合候选", description: "同时变化 DTE、价差结构、预算和退出规则，需二次归因。" },
    ];
  }
  if (strategy === "reaction_zone" || strategy === "reaction_zone_pro") {
    return [
      { value: "reaction_zone_width", label: "反应区宽度", description: "验证反应区半宽、突破确认、回撤阈值和选约档数。" },
      { value: "volume_confirmation", label: "量能确认", description: "验证量能放大倍数和突破确认 K 数，判断是否过度过滤。" },
      { value: "holding_time", label: "持仓时间", description: "验证 no-trade 开盘过滤、最长持仓、快速止盈和止损。" },
      { value: "combined", label: "综合候选", description: "同时变化反应区、量能、持仓、TP/SL 和选约档数。" },
    ];
  }
  if (strategy === "gamma_scalping") {
    return [
      { value: "time_window", label: "时间窗口", description: "验证早盘 Gamma 入场窗口和强平时间。" },
      { value: "vwap_filter", label: "VWAP 过滤", description: "验证 VWAP 偏离阈值，判断信号是否太稀疏或太宽松。" },
      { value: "tp_sl", label: "止盈止损", description: "验证快出、runner、硬止损和最长持仓分钟数。" },
      { value: "combined", label: "综合候选", description: "同时变化窗口、VWAP、TP/SL、持仓和 OTM 档数。" },
    ];
  }
  if (strategy === "morning_strangle_pro") {
    return [
      { value: "leg_gap", label: "近腿 / 远腿", description: "验证方向侧近腿和非方向侧远腿 OTM 档数。" },
      { value: "time_window", label: "开盘区间 / 时间窗", description: "验证开盘区间分钟、入场窗口和强平时间。" },
      { value: "volume_confirmation", label: "方向确认", description: "验证突破缓冲、置信度、量能比和 VWAP 偏离过滤。" },
      { value: "combined", label: "综合候选", description: "同时变化近远腿、开盘区间、确认过滤和风控。" },
    ];
  }
  if (strategy === "gamma_pro") {
    return [
      { value: "gamma_scenario", label: "场景分段", description: "分开验证早盘突破、假突破反向和午后续航。" },
      { value: "vwap_filter", label: "VWAP 回踩", description: "验证 VWAP 回踩阈值和续航入场质量。" },
      { value: "tp_sl", label: "止盈止损", description: "验证 TP、硬止损、最长持仓和 OTM 档数。" },
      { value: "time_window", label: "时间窗口", description: "验证 Gamma Pro 入场、午间暂停、午后续航和强平时间。" },
      { value: "combined", label: "综合候选", description: "同时变化场景、窗口、VWAP、TP/SL 和选约档数。" },
    ];
  }
  if (strategy === "opening_orb_retest_pro" || strategy === "oa_orb_60m_0dte") {
    return [
      { value: "time_window", label: strategy === "oa_orb_60m_0dte" ? "公开 ORB 时间窗口" : "ORB 时间窗口", description: "验证开盘区间长度、入场窗口和强制平仓时间。" },
      { value: "volume_confirmation", label: "突破 / 量能确认", description: "验证突破确认 K 数、回踩容差、量能比和 VWAP 过滤。" },
      { value: "tp_sl", label: "止盈止损", description: "验证 ORB 单腿止盈、硬止损和最长持仓时间。" },
      { value: "combined", label: "综合候选", description: "同时变化 ORB 区间、确认过滤、选约和退出规则。" },
    ];
  }
  if (strategy === "multi_strategy") {
    return [
      { value: "risk_controls", label: "候选顺序", description: "验证当前候选策略顺序：谁先触发入场就使用谁，具体选约和出场规则由胜出策略决定。" },
      { value: "time_window", label: "时间窗口", description: "优先验证偏早/偏晚入场策略的顺序敏感性，不手写参数。" },
      { value: "combined", label: "综合候选", description: "同时比较多策略默认顺序、早盘优先和 Gamma/反应区优先三类候选。" },
    ];
  }
  return RESEARCH_DIMENSION_OPTIONS;
}

const PIPELINE = [
  "智能体研究层",
  "回测与验证层",
  "人工确认 / 自动审批闸门",
  "live_worker_config 草稿",
  "QQQ 实盘 worker",
  "券商 API 下单",
];

const VALIDATION_WINDOWS_DAYS = [60, 120, 180];

function toneClass(tone?: string): string {
  const s = String(tone || "").toLowerCase();
  if (s === "ok" || s === "completed" || s === "passed") return "border-emerald-400/35 bg-emerald-400/10 text-emerald-100";
  if (s === "warn" || s === "waiting_for_human") return "border-amber-300/40 bg-amber-300/10 text-amber-100";
  if (s === "error" || s === "failed" || s === "blocked") return "border-rose-400/40 bg-rose-400/10 text-rose-100";
  return "border-slate-600 bg-slate-800/70 text-slate-300";
}

function actionLabel(action?: string): string {
  const a = String(action || "");
  if (a === "skip") return "建议跳过";
  if (a === "reduce_size") return "建议降尺寸";
  if (a === "normal_size") return "正常尺寸";
  return a || "-";
}

function fmt(value: any, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return value === null || value === undefined || value === "" ? "-" : String(value);
  return n.toLocaleString(undefined, { maximumFractionDigits: digits });
}

function matrixGridText(gridParams?: Record<string, any>): string {
  if (!gridParams || typeof gridParams !== "object") return "-";
  return Object.entries(gridParams)
    .map(([key, value]) => `${MATRIX_FIELD_LABELS[key] || key}: ${fmt(value, 4)}`)
    .join(" | ");
}

function matrixBalancedScore(row: MatrixStudyRow): number {
  const closed = Math.max(0, Number(row.closed_trades || 0));
  const winRate = Math.max(0, Math.min(100, Number(row.win_rate_pct || 0)));
  const returnPct = Math.max(-200, Math.min(200, Number(row.return_pct || 0)));
  const pnl = Math.max(-250, Math.min(250, Number(row.realized_pnl || 0)));
  const sampleFactor = 0.4 + 0.6 * Math.min(1, closed / 30);
  return (winRate * 0.4 + returnPct * 0.25 + (pnl / 5) * 0.15 + Math.min(closed, 30) / 30 * 20) * sampleFactor;
}

function replayEtTime(value: any): string {
  const raw = String(value || "").trim();
  if (!raw) return "-";
  return raw.replace("T", " ").replace(/(?:Z|[+-]\d{2}:\d{2})$/, "").slice(0, 16);
}

function metricText(value: any, suffix = "", digits = 2): string {
  if (value === null || value === undefined || value === "") return "-";
  return `${fmt(value, digits)}${suffix}`;
}

function heatCellClass(value: any): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "bg-slate-800/70 text-slate-500";
  if (n >= 0.7) return "bg-rose-500/25 text-rose-100";
  if (n >= 0.3) return "bg-amber-500/20 text-amber-100";
  if (n <= -0.3) return "bg-cyan-500/20 text-cyan-100";
  return "bg-emerald-500/15 text-emerald-100";
}

function CorrelationHeatmap({ heatmap }: { heatmap?: Record<string, any> | null }) {
  const labels = Array.isArray(heatmap?.labels) ? heatmap?.labels : [];
  const matrix = Array.isArray(heatmap?.matrix) ? heatmap?.matrix : [];
  if (labels.length < 2 || matrix.length < 2) return null;
  return (
    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-xs font-semibold text-slate-300">候选相关性热力图</div>
          <div className="mt-1 text-[10px] text-slate-500">按每日 PnL 序列估算，红色越深代表候选走势越相似。</div>
        </div>
        <span className="tag-muted">{String(heatmap?.basis || "daily_pnl_usd")}</span>
      </div>
      <div className="mt-3 overflow-x-auto">
        <table className="min-w-[520px] text-left text-[11px]">
          <thead>
            <tr>
              <th className="px-2 py-1 text-slate-500">候选</th>
              {labels.map((label: any, idx: number) => (
                <th key={`h-${idx}`} className="max-w-24 truncate px-2 py-1 text-slate-500" title={String(label?.label || label?.id || idx)}>
                  {idx + 1}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {labels.map((label: any, rIdx: number) => (
              <tr key={`hr-${rIdx}`} className="border-t border-slate-800">
                <td className="max-w-48 truncate px-2 py-1 text-slate-300" title={String(label?.label || label?.id || rIdx)}>
                  {rIdx + 1}. {String(label?.label || label?.id || "-")}
                </td>
                {labels.map((_: any, cIdx: number) => {
                  const value = Array.isArray(matrix[rIdx]) ? matrix[rIdx][cIdx] : null;
                  return (
                    <td key={`hc-${rIdx}-${cIdx}`} className={`px-2 py-1 text-center ${heatCellClass(value)}`}>
                      {value === null || value === undefined ? "-" : fmt(value, 2)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

function csvValue(value: any): string {
  const s = value === null || value === undefined ? "" : String(value);
  return /[",\r\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function shortTime(value: any): string {
  return String(value || "").replace("T", " ").slice(0, 19);
}

function tradeDetailEntryTime(item: any): string {
  return shortTime(item?.entry_time_et ?? item?.entry_at ?? item?.entry_date);
}

function tradeDetailExitTime(item: any): string {
  return shortTime(item?.exit_time_et ?? item?.exit_at ?? item?.exit_date);
}

function tradeDetailNetPnl(item: any): number | null {
  const value = item?.net_pnl ?? item?.pnl_usd;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function tradeDetailReturnPct(item: any): number | null {
  if (item?.execution_model === "orb_native_vertical_credit.v1") {
    const risk = Number(item.capital_at_risk_usd);
    const pnl = tradeDetailNetPnl(item);
    return risk > 0 && pnl !== null ? pnl / risk * 100 : null;
  }
  const rawReturn = item?.return_pct;
  const explicit = rawReturn === null || rawReturn === undefined || rawReturn === "" ? Number.NaN : Number(rawReturn);
  if (Number.isFinite(explicit)) return explicit;
  const rawLossPct = item?.loss_pct;
  const lossPct = rawLossPct === null || rawLossPct === undefined || rawLossPct === "" ? Number.NaN : Number(rawLossPct);
  if (Number.isFinite(lossPct)) return lossPct;
  const netPnl = tradeDetailNetPnl(item);
  const entryCost = tradeDetailEntryCost(item);
  return netPnl !== null && entryCost !== null && entryCost > 0 ? (netPnl / entryCost) * 100 : null;
}

function tradeDetailFee(item: any): number | null {
  const direct = Number(item?.fee ?? item?.total_fee);
  if (Number.isFinite(direct)) return direct;
  const commission = Number(item?.estimated_commission);
  const slippage = Number(item?.estimated_slippage);
  const total = (Number.isFinite(commission) ? commission : 0) + (Number.isFinite(slippage) ? slippage : 0);
  return Number.isFinite(total) && (Number.isFinite(commission) || Number.isFinite(slippage)) ? total : null;
}

function tradeDetailEntryCost(item: any): number | null {
  const direct = Number(item?.entry_cost_usd);
  if (Number.isFinite(direct)) return direct;
  const premium = Number(item?.estimated_entry_premium ?? item?.entry_price);
  const contracts = Number(item?.contracts);
  if (Number.isFinite(premium) && Number.isFinite(contracts) && premium > 0 && contracts > 0) return premium * contracts * 100;
  return Number.isFinite(premium) ? premium : null;
}

function tradeDetailExitValue(item: any): number | null {
  const value = Number(item?.exit_cash_after_fee_usd ?? item?.exit_credit_usd ?? item?.exit_price);
  return Number.isFinite(value) ? value : null;
}

function tradeDetailLabel(item: any): string {
  const option = item?.option_symbol || item?.symbol;
  if (option) return String(option);
  const side = item?.side ? String(item.side) : "";
  const strike = item?.strike === null || item?.strike === undefined ? "" : fmt(item.strike);
  return [side, strike].filter(Boolean).join(" ") || "-";
}

function ClosedTradeDetailsTable({ details }: { details: any[] }) {
  if (!details.length) return null;
  return (
    <div className="table-shell overflow-auto rounded-md border border-slate-800">
      <table className="min-w-[1180px] text-left text-[11px]">
        <thead className="bg-slate-900/80 text-slate-300">
          <tr>
            <th className="px-2 py-1.5">#</th>
            <th className="px-2 py-1.5">合约 / 标的</th>
            <th className="px-2 py-1.5">入场时间</th>
            <th className="px-2 py-1.5">平仓时间</th>
            <th className="px-2 py-1.5">入场价</th>
            <th className="px-2 py-1.5">平仓价</th>
            <th className="px-2 py-1.5">QQQ 入场</th>
            <th className="px-2 py-1.5">QQQ 平仓</th>
            <th className="px-2 py-1.5">净盈亏</th>
            <th className="px-2 py-1.5">收益率</th>
            <th className="px-2 py-1.5">手续费</th>
            <th className="px-2 py-1.5">平仓原因</th>
          </tr>
        </thead>
        <tbody>
          {details.map((item: any, idx: number) => {
            const pnl = tradeDetailNetPnl(item);
            const returnPct = tradeDetailReturnPct(item);
            return (
              <tr key={`closed-trade-${idx}`} className="border-t border-slate-800">
                <td className="px-2 py-1.5 text-slate-500">{idx + 1}</td>
                <td className="px-2 py-1.5 font-mono text-slate-200">
                  {item?.short_symbol ? <><div>卖出 {item.short_symbol}</div><div>保护 {item.protection_symbol}</div></> : <div>{tradeDetailLabel(item)}</div>}
                  <div className="text-slate-500">
                    {item?.right ? String(item.right).toUpperCase() : ""}
                    {item?.contracts ? ` · ${fmt(item.contracts, 0)} 张` : ""}
                  </div>
                  {item?.short_quote && <details className="mt-1 text-slate-400"><summary className="cursor-pointer">两腿报价</summary><div>卖出腿 Bid/Ask：{fmt(item.short_quote.bid)} / {fmt(item.short_quote.ask)}</div><div>保护腿 Bid/Ask：{fmt(item.protection_quote.bid)} / {fmt(item.protection_quote.ask)}</div><div>最大风险：{fmt(item.capital_at_risk_usd)} USD</div></details>}
                </td>
                <td className="px-2 py-1.5 font-mono text-slate-300">{tradeDetailEntryTime(item) || "-"}</td>
                <td className="px-2 py-1.5 font-mono text-slate-300">{tradeDetailExitTime(item) || "-"}</td>
                <td className="px-2 py-1.5 text-slate-300">{fmt(item?.entry_price ?? item?.estimated_entry_premium)}</td>
                <td className="px-2 py-1.5 text-slate-300">{fmt(item?.exit_price ?? item?.exit_cash_after_fee_usd ?? item?.exit_credit_usd)}</td>
                <td className="px-2 py-1.5 text-slate-300">{fmt(item?.underlying_entry_px ?? item?.entry_spot)}</td>
                <td className="px-2 py-1.5 text-slate-300">{fmt(item?.underlying_exit_px ?? item?.exit_spot)}</td>
                <td className={`px-2 py-1.5 ${pnl !== null && pnl >= 0 ? "text-emerald-200" : "text-rose-200"}`}>{fmt(pnl)}</td>
                <td className={`px-2 py-1.5 ${returnPct !== null && returnPct >= 0 ? "text-emerald-200" : "text-rose-200"}`}>
                  {returnPct === null ? "-" : `${fmt(returnPct)}%`}
                </td>
                <td className="px-2 py-1.5 text-slate-300">{fmt(tradeDetailFee(item))}</td>
                <td className="px-2 py-1.5 text-slate-300">{lossCloseReasonLabel(item)}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function shortJson(value: any): string {
  try {
    return JSON.stringify(value ?? {}, null, 2);
  } catch {
    return "{}";
  }
}

function parseJsonObject(text: string): Record<string, any> {
  const parsed = JSON.parse(text || "{}");
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("请输入 JSON 对象。");
  }
  return parsed as Record<string, any>;
}

function normalizeEditablePatch(candidate: LabCandidate | undefined): Record<string, any> {
  const patch = candidate?.strategy_config_patch;
  return patch && typeof patch === "object" && !Array.isArray(patch) ? patch : {};
}

function inlineValue(value: any): string {
  if (value === null || value === undefined || value === "") return "-";
  if (typeof value === "object") {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

function normalizeSymbols(value: any): string[] {
  const raw = Array.isArray(value) ? value : String(value || "").split(/[\s,;，；]+/);
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    let symbol = String(item || "").trim().toUpperCase();
    if (!symbol) continue;
    if (!symbol.includes(".")) symbol = `${symbol}.US`;
    if (!seen.has(symbol)) {
      seen.add(symbol);
      out.push(symbol);
    }
  }
  return out;
}

function formatBeijingTime(value?: string): string {
  const raw = String(value || "").trim();
  if (!raw) return "-";
  const dt = new Date(raw);
  if (Number.isNaN(dt.getTime())) return raw;
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(dt);
}

function instanceLabel(value?: string): string {
  const raw = String(value || "").toLowerCase();
  if (raw === "stock_options_swing") return "股票期权中长线";
  if (raw === "1dte") return "股票期权日内";
  if (raw === "0dte") return "QQQ 0DTE";
  return value || "-";
}

function strategyLabel(value?: string): string {
  const raw = String(value || "");
  return STRATEGY_OPTIONS.find((item) => item.value === raw)?.label || raw || "-";
}

function multiStrategyOrderText(value: any): string {
  const variants = parseMultiStrategyVariants(String(value || ""));
  return variants.map((item, index) => `${index + 1}. ${qqq0dteStrategyVariantLabel(item)}`).join(" -> ");
}

function researchDimensionLabel(value?: string): string {
  const raw = String(value || "");
  return RESEARCH_DIMENSION_OPTIONS.find((item) => item.value === raw)?.label || raw || "风控优先";
}

function researchDimensionDisplay(value: ResearchDimension, instance?: LabInstance, strategy?: LabStrategyVariant): { label: string; description: string } {
  const base = researchDimensionOptionsFor(strategy || "morning_strangle", instance).find((item) => item.value === value)
    || RESEARCH_DIMENSION_OPTIONS.find((item) => item.value === value);
  if (instance === "stock_options_swing") {
    if (value === "time_window") {
      return {
        label: "持有周期 / DTE 优先",
        description: "验证目标 DTE、最小/最大 DTE、到期前退出 DTE 和趋势退出确认，不主动改入场时间。",
      };
    }
    if (value === "risk_controls") {
      return {
        label: "风控优先",
        description: "验证权利金预算、价差结构、止盈止损、bid/ask spread 和趋势门槛。",
      };
    }
    if (value === "leg_gap") {
      return {
        label: "价差宽度 / OTM 优先",
        description: "中长线下用于比较 Debit Spread 宽度、OTM 百分比和持有周期；不是 0DTE 双宽跨 leg gap。",
      };
    }
    if (value === "combined") {
      return {
        label: "综合候选",
        description: "同时变化 DTE、价差结构、预算和退出规则，适合探索但需要二次归因。",
      };
    }
  }
  return {
    label: base?.label || researchDimensionLabel(value),
    description: base?.description || "验证步长、止盈止损，不主动改时间",
  };
}

function statusLabel(value?: string): string {
  const raw = String(value || "");
  if (raw === "completed") return "已完成";
  if (raw === "approved") return "已审批";
  if (raw === "failed") return "失败";
  if (raw === "running") return "运行中";
  if (raw === "queued") return "排队中";
  return raw || "-";
}

function runSummary(run?: LabRun | null): string {
  if (!run) return "暂无运行记录";
  const total = run.candidates?.length || 0;
  const passed = (run.candidates || []).filter((candidate) => Boolean(candidate.validation?.passed)).length;
  const patch = run.candidates?.[0]?.strategy_config_patch || {};
  const strategyPatch = patch.strategy && typeof patch.strategy === "object" ? patch.strategy : {};
  const variant = String(run.candidates?.[0]?.strategy_config?.strategy_variant || strategyPatch.strategy_variant || run.request?.strategy_variant || "");
  return `${formatBeijingTime(run.created_at)} 北京时间 · ${instanceLabel(String(run.instance || ""))} · ${strategyLabel(variant)} · ${passed}/${total} 通过 · ${statusLabel(run.status)}`;
}

function approvalSummary(item?: LabApproval | null): string {
  if (!item) return "暂无审批记录";
  return `${formatBeijingTime(item.approved_at)} 北京时间 · 候选 ${item.candidate_id || "-"} · ${item.diff?.length || 0} 个字段变化`;
}

const FIELD_LABELS: Record<string, string> = {
  strategy_variant: "策略变体",
  multi_strategy_variants: "多策略候选顺序",
  max_trades_per_day: "最大开仓次数",
  initial_option_contracts: "每次张数",
  call_strikes_otm: "Call OTM 步长",
  put_strikes_otm: "Put OTM 步长",
  strangle_entry_start_hhmm_et: "宽跨入场开始",
  strangle_entry_end_hhmm_et: "宽跨入场结束",
  strangle_force_close_hhmm_et: "强制平仓时间",
  strangle_range_pct: "允许偏离前收",
  strangle_take_profit_return: "组合止盈",
  strangle_stop_loss_return: "组合止损",
  strangle_stop_loss_cooldown_minutes: "组合止损冷却",
  strangle_long_leg_take_profit_pct: "远腿单腿止盈",
  strangle_short_leg_take_profit_pct: "近腿单腿止盈",
  strangle_leg_stop_loss_pct: "单腿止损",
  strangle_pro_near_leg_otm_steps: "Pro 方向侧近腿 OTM",
  strangle_pro_far_leg_otm_steps: "Pro 非方向侧远腿 OTM",
  strangle_pro_opening_range_minutes: "Pro 开盘区间分钟",
  strangle_pro_max_opening_range_pct: "Pro 开盘区间最大宽度",
  strangle_pro_min_opening_range_pct: "Pro 开盘区间最小宽度",
  strangle_pro_breakout_buffer_pct: "Pro 突破缓冲",
  strangle_pro_direction_confidence_threshold: "Pro 方向置信度阈值",
  strangle_pro_volume_ratio_min: "Pro 量能比下限",
  strangle_pro_vwap_max_deviation_pct: "Pro VWAP 最大偏离",
  strangle_pro_dynamic_bias_enabled: "早盘宽跨 Pro：启用动态方向修正",
  strangle_pro_dynamic_bias_min_minutes: "早盘宽跨 Pro：修正等待分钟",
  strangle_pro_dynamic_bias_break_pct: "早盘宽跨 Pro：反向突破比例",
  strangle_pro_dynamic_bias_volume_ratio_min: "早盘宽跨 Pro：修正量能比下限",
  strangle_pro_dynamic_bias_vwap_confirm: "早盘宽跨 Pro：修正需 VWAP 确认",
  strangle_pro_underlying_field: "Pro 判断价位",
  double_strangle_call_long_strikes_otm: "双宽跨 Call 长腿步长",
  double_strangle_call_short_strikes_otm: "双宽跨 Call 短腿步长",
  double_strangle_put_long_strikes_otm: "双宽跨 Put 长腿步长",
  double_strangle_put_short_strikes_otm: "双宽跨 Put 短腿步长",
  double_strangle_call_long_leg_take_profit_pct: "Call 长腿止盈",
  double_strangle_call_short_leg_take_profit_pct: "Call 短腿止盈",
  double_strangle_put_long_leg_take_profit_pct: "Put 长腿止盈",
  double_strangle_put_short_leg_take_profit_pct: "Put 短腿止盈",
  double_strangle_single_leg_stop_loss_pct: "双宽跨单腿止损",
  double_strangle_combo_take_profit_pct: "双宽跨组合止盈",
  double_strangle_combo_stop_loss_pct: "双宽跨组合止损",
  double_strangle_max_total_debit: "双宽跨最大总权利金",
  directional_down_pct: "方向单下跌阈值",
  directional_up_pct: "方向单上涨阈值",
  directional_take_profit_return: "方向单止盈",
  directional_stop_loss_pct: "方向单止损",
  reaction_zone_half_width_pct: "反应区半宽",
  reaction_zone_entry_start_hhmm_et: "反应区入场开始",
  reaction_zone_entry_end_hhmm_et: "反应区入场结束",
  reaction_zone_force_close_hhmm_et: "反应区强平时间",
  reaction_zone_pro_max_chase_pct: "Pro 最大追单距离",
  reaction_zone_pro_max_vwap_deviation_pct: "Pro VWAP 最大偏离",
  reaction_zone_pro_wick_ratio_max: "Pro 影线比例上限",
  reaction_zone_pro_overheat_lookback_bars: "Pro 过热回看 K 数",
  reaction_zone_pro_overheat_move_pct: "Pro 过热涨跌幅",
  reaction_zone_pro_require_pullback_confirm: "Pro 要求回踩确认",
  reaction_zone_pro_pullback_tolerance_pct: "Pro 回踩容差",
  reaction_zone_pro_dynamic_bias_enabled: "反应区 Pro：启用日内翻空/翻多",
  reaction_zone_pro_dynamic_bias_min_minutes: "反应区 Pro：翻多/翻空等待分钟",
  reaction_zone_pro_dynamic_bias_break_pct: "反应区 Pro：翻向突破比例",
  reaction_zone_pro_dynamic_bias_volume_ratio_min: "反应区 Pro：翻向量能比下限",
  reaction_zone_pro_dynamic_bias_vwap_confirm: "反应区 Pro：翻向需 VWAP 确认",
  reaction_zone_pro_require_vwap_direction: "反应区 Pro：开仓顺 VWAP",
  reaction_zone_pro_vwap_direction_tolerance_pct: "反应区 Pro：VWAP 方向容差",
  reaction_zone_pro_neutralize_repaired_opening_bias: "反应区 Pro：缺口修复撤销原偏见",
  pro_strategy_invalidation_enabled: "三个 Pro：启用策略失效退出",
  pro_strategy_invalidation_confirm_bars: "三个 Pro：失效确认 K 数",
  pro_strategy_invalidation_vwap_tolerance_pct: "三个 Pro：VWAP 失效容差",
  pro_trailing_profit_enabled: "三个 Pro：启用浮盈回撤保护",
  pro_trailing_activation_return: "三个 Pro：回撤保护启动收益",
  pro_trailing_drawdown_ratio: "三个 Pro：最高浮盈允许回撤",
  volume_spike_multiplier: "量能放大倍数",
  no_trade_first_minutes: "开盘禁开分钟",
  restricted_opening_minutes: "开盘保护等待",
  no_new_trades_after_enabled: "启用新开仓截止",
  no_new_trades_after_hour_et: "新开仓截止小时",
  no_new_trades_after_minute_et: "新开仓截止分钟",
  breakout_hold_bars: "突破确认 K 数",
  reversal_pullback_pct: "反向回撤阈值",
  max_hold_minutes: "最长持仓分钟",
  take_profit_pct: "单腿止盈",
  stop_loss_pct: "单腿止损",
  gamma_entry_start_hhmm_et: "Gamma 入场开始",
  gamma_entry_end_hhmm_et: "Gamma 入场结束",
  gamma_force_close_hhmm_et: "Gamma 强平时间",
  gamma_max_hold_minutes: "Gamma 最长持仓",
  gamma_hard_stop_loss_pct: "Gamma 硬止损",
  gamma_take_profit_min_return: "Gamma 最小止盈",
  gamma_take_profit_max_return: "Gamma 最大止盈",
  gamma_call_otm_steps: "Gamma Call OTM",
  gamma_put_otm_steps: "Gamma Put OTM",
  gamma_require_breakout_prev_day: "要求突破前日高低",
  gamma_require_vix_rising: "要求 VIX 同向",
  gamma_vix_rising_min_pct: "VIX 最小变化",
  gamma_enable_vwap_reversion: "启用 VWAP 回归",
  gamma_vwap_deviation_pct: "VWAP 偏离阈值",
  gamma_require_leader_confirmation: "要求龙头确认",
  gamma_leader_min_move_pct: "龙头最小变化",
  gamma_leader_lag_minutes: "龙头滞后分钟",
  gamma_leader_lag_pct: "龙头滞后阈值",
  gamma_pro_entry_start_hhmm_et: "Gamma Pro 入场开始",
  gamma_pro_entry_end_hhmm_et: "Gamma Pro 入场结束",
  gamma_pro_midday_skip_start_hhmm_et: "Gamma Pro 午间暂停开始",
  gamma_pro_midday_skip_end_hhmm_et: "Gamma Pro 午间暂停结束",
  gamma_pro_afternoon_start_hhmm_et: "Gamma Pro 午后续航开始",
  gamma_pro_force_close_hhmm_et: "Gamma Pro 强平时间",
  gamma_pro_max_hold_minutes: "Gamma Pro 最长持仓",
  gamma_pro_hard_stop_loss_pct: "Gamma Pro 硬止损",
  gamma_pro_take_profit_return: "Gamma Pro 止盈",
  gamma_pro_call_otm_steps: "Gamma Pro Call OTM",
  gamma_pro_put_otm_steps: "Gamma Pro Put OTM",
  gamma_pro_require_leader_confirmation: "Gamma Pro 龙头确认",
  gamma_pro_enable_false_breakout_reversal: "Gamma Pro 假突破反向",
  gamma_pro_vwap_pullback_pct: "Gamma Pro VWAP 回踩",
  orb_retest_entry_start_hhmm_et: "ORB 入场开始",
  orb_retest_entry_end_hhmm_et: "ORB 入场结束",
  orb_retest_force_close_hhmm_et: "ORB 强制平仓",
  orb_retest_opening_range_minutes: "ORB 开盘区间分钟",
  orb_retest_breakout_buffer_pct: "ORB 突破缓冲",
  orb_retest_retest_tolerance_pct: "ORB 回踩容差",
  orb_retest_breakout_confirm_bars: "ORB 突破确认 K 数",
  orb_retest_volume_ratio_min: "ORB 最低量能比",
  orb_retest_vwap_tolerance_pct: "ORB VWAP 容差",
  orb_retest_max_chase_pct: "ORB 最大追单距离",
  orb_retest_overheat_lookback_bars: "ORB 过热回看 K 数",
  orb_retest_overheat_move_pct: "ORB 过热涨跌幅",
  orb_retest_call_otm_steps: "ORB Call OTM",
  orb_retest_put_otm_steps: "ORB Put OTM",
  orb_retest_max_hold_minutes: "ORB 最长持仓",
  orb_retest_hard_stop_loss_pct: "ORB 硬止损",
  orb_retest_take_profit_return: "ORB 止盈",
  "strategy.strategy_variant": "中长线策略",
  "strategy.mode": "期权结构",
  "strategy.trend_fast_ma": "快线 MA",
  "strategy.trend_slow_ma": "慢线 MA",
  "strategy.long_ma": "长线 MA",
  "strategy.min_trend_score": "最小趋势分",
  "strategy.max_price_above_fast_ma_pct": "距快线最大偏离",
  "strategy.min_dte": "最小 DTE",
  "strategy.target_dte": "目标 DTE",
  "strategy.max_dte": "最大 DTE",
  "strategy.fallback_otm_pct": "OTM 百分比",
  "strategy.spread_width_pct": "价差宽度",
  "strategy.max_spread_debit": "价差最大净权利金",
  "strategy.max_spread_debit_to_width_pct": "净权利金/价差上限",
  "strategy.spread_min_hold_days_before_stop": "价差止损最小持有天数",
  "strategy.sim_spread_slippage_pct": "价差模拟滑点",
  "strategy.max_bid_ask_spread_pct": "最大 bid/ask spread",
  "strategy.take_profit_pct": "止盈",
  "strategy.stop_loss_pct": "止损",
  "strategy.dte_exit_days": "到期前退出 DTE",
  "strategy.earnings_blackout_days": "财报黑窗天数",
  "strategy.trend_exit_below_ma": "跌破 MA 退出",
  "strategy.trend_exit_confirm_bars": "趋势退出确认",
  "risk.max_contracts_per_order": "单笔最大张数",
  "risk.max_open_contracts": "最大总张数",
  "risk.max_premium_per_order": "单笔预算",
  "risk.max_premium_per_symbol": "单标的预算",
  "risk.max_total_option_premium": "总预算",
  "risk.max_new_premium_per_day": "今日新增预算",
};

function fieldLabel(field?: string): string {
  return FIELD_LABELS[String(field || "")] || String(field || "-");
}

function fieldHint(field?: string): string {
  const raw = String(field || "");
  return STRATEGY_CONFIG_FIELD_HINTS[raw] || STRATEGY_CONFIG_FIELD_HINTS[raw.replace(/^(strategy|risk)\./, "")] || "";
}

function candidateValue(candidate: LabCandidate | undefined, key: string): any {
  const patch = candidate?.strategy_config_patch || {};
  if (Object.prototype.hasOwnProperty.call(patch, key)) return patch[key];
  const strategyPatch = patch.strategy && typeof patch.strategy === "object" ? patch.strategy : {};
  const riskPatch = patch.risk && typeof patch.risk === "object" ? patch.risk : {};
  if (Object.prototype.hasOwnProperty.call(strategyPatch, key)) return strategyPatch[key];
  if (Object.prototype.hasOwnProperty.call(riskPatch, key)) return riskPatch[key];
  return candidate?.strategy_config?.[key];
}

function valueFromDiffOrCandidate(candidate: LabCandidate | undefined, diffRows: DiffRow[] | undefined, key: string): any {
  const row = (diffRows || []).find((item) => item.field === key || item.field === `strategy.${key}` || item.field === `risk.${key}`);
  if (row && Object.prototype.hasOwnProperty.call(row, "after")) return row.after;
  return candidateValue(candidate, key);
}

function changedFieldSet(candidate: LabCandidate | undefined, diffRows?: DiffRow[]): Set<string> {
  if (diffRows) return new Set(diffRows.map((row) => String(row.field || "")).filter(Boolean));
  const patch = candidate?.strategy_config_patch || {};
  const keys = new Set(Object.keys(patch));
  const strategy = patch.strategy && typeof patch.strategy === "object" ? patch.strategy : {};
  const risk = patch.risk && typeof patch.risk === "object" ? patch.risk : {};
  Object.keys(strategy).forEach((key) => {
    keys.add(key);
    keys.add(`strategy.${key}`);
  });
  Object.keys(risk).forEach((key) => {
    keys.add(key);
    keys.add(`risk.${key}`);
  });
  return keys;
}

function ratioPct(value: any, digits = 0): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return `${fmt(n * 100, digits)}%`;
}

function lossThreshold(value: any, digits = 0): string {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "关闭";
  return `-${ratioPct(n, digits)}`;
}

function validationRow(candidate: LabCandidate, days: number): ValidationRow | undefined {
  return (candidate.validation?.rows || []).find((row) => Number(row.days) === days);
}

function validationDaysText(days: ValidationRow["days"]): string {
  if (Array.isArray(days)) return days.length ? days.join(" - ") : "-";
  return days === null || days === undefined || days === "" ? "-" : String(days);
}

function compactValidationDate(value: string): string {
  const match = /^(?:\d{4}-)?(\d{2})-(\d{2})/.exec(value.trim());
  return match ? `${match[1]}/${match[2]}` : value.trim();
}

function validationWindowLabel(row: ValidationRow | undefined, index: number, fallbackDays?: number): string {
  if (Array.isArray(row?.days) && row.days.length) {
    const values = row.days.map((item) => String(item)).filter(Boolean);
    const first = compactValidationDate(values[0]);
    const last = compactValidationDate(values[values.length - 1]);
    return `${index + 1}窗 ${first}${last !== first ? `-${last}` : ""}`;
  }
  return Number.isFinite(fallbackDays) ? `${fallbackDays}天` : `${index + 1}窗`;
}

function candidateEntryValidationWindows(candidate: LabCandidate): Array<{ label: string; row?: ValidationRow }> {
  const rows = candidate.validation?.rows || [];
  if (rows.some((row) => Array.isArray(row.days))) {
    return rows.slice(0, 3).map((row, index) => ({ label: validationWindowLabel(row, index), row }));
  }
  return [60, 120, 180].map((days, index) => ({
    label: validationWindowLabel(validationRow(candidate, days), index, days),
    row: validationRow(candidate, days),
  }));
}

function validationMetricText(candidate: LabCandidate, days: number, key: string, suffix = ""): string {
  const row = validationRow(candidate, days);
  if (!row) return "-";
  if (!row.ok) return "失败";
  const value = row.metrics?.[key];
  return value === null || value === undefined ? "-" : `${fmt(value)}${suffix}`;
}

function noTradeReasonLabel(reason?: string): string {
  const raw = String(reason || "").trim();
  const labels: Record<string, string> = {
    insufficient_daily_bars: "K线不足",
    no_daily_bars_for_stock_pool: "股票池无K线",
    no_entry_signal: "无入场信号",
    trend_score_low: "趋势分不足",
    below_slow_ma_threshold: "未站稳慢线",
    extended_above_fast_ma: "偏离快线过大",
    pullback_trend_not_confirmed: "回调趋势未确认",
    pullback_wait_for_cooldown: "等待回调冷却",
    pullback_rsi_too_hot: "RSI偏热",
    breakout_not_confirmed: "未确认突破",
    event_filtered_rsi_too_hot: "事件过滤偏热",
    premium_over_budget: "权利金超预算",
    spread_debit_too_high_vs_width: "价差净权利金占比过高",
    no_bars: "没有K线",
    no_accepted_entry: "无有效入场",
    no_exit_before_window_end: "未形成退出",
    no_closed_trades: "无闭合交易",
    approx_no_closed_trades_in_at_least_one_window: "存在无交易窗口",
    approx_return_unavailable: "收益不可用",
    skip_gamma_entry_window: "Gamma不在入场窗口",
    skip_gamma_no_prev_close: "Gamma缺少前收",
    skip_gamma_vix_not_rising: "Gamma被VIX过滤",
    skip_gamma_vwap_wait: "Gamma等待VWAP确认",
    skip_gamma_no_entry_signal: "Gamma无突破/VWAP信号",
    skip_gamma_leader_gate: "Gamma被龙头确认过滤",
    skip_gamma_pro_entry_window: "Gamma Pro不在入场窗口",
    skip_gamma_pro_midday_pause: "Gamma Pro午间暂停",
    skip_gamma_pro_no_entry_signal: "Gamma Pro无突破/假突破/续航信号",
    skip_gamma_pro_leader_gate: "Gamma Pro被龙头确认过滤",
    skip_orb_retest_entry_window: "ORB不在入场窗口",
    skip_orb_retest_past_force_close: "ORB已过强平时间",
    skip_orb_retest_opening_range_wait: "ORB等待开盘区间完成",
    skip_orb_retest_no_confirmed_retest: "ORB未形成确认回踩",
    skip_orb_retest_volume: "ORB被量能过滤",
    skip_orb_retest_vwap: "ORB被VWAP过滤",
    skip_orb_retest_chase: "ORB被追单过滤",
    skip_orb_retest_overheat: "ORB被过热过滤",
    skip_orb_retest_market_regime: "ORB被行情状态过滤",
    skip_oa_orb_range: "公开 ORB 区间幅度不足",
    hold_position: "已有持仓，继续持有",
    hold_strangle: "已有宽跨持仓，继续持有",
    hold_double_strangle: "已有双宽跨持仓，继续持有",
    hold_gamma: "已有Gamma持仓，继续持有",
    hold_gamma_pro: "已有Gamma Pro持仓，继续持有",
    hold_directional: "已有方向单持仓，继续持有",
    enter_call: "开仓Call",
    enter_put: "开仓Put",
    enter_strangle: "开仓宽跨",
    enter_double_strangle: "开仓双宽跨",
    enter_gamma: "开仓Gamma",
    enter_gamma_pro: "开仓Gamma Pro",
    enter_opening_orb_retest_pro: "开仓开盘区间回踩突破 Pro",
    enter_oa_orb_60m_0dte: "开仓公开 ORB 60 分钟研究模板",
    enter_directional_call: "开仓方向Call",
    enter_directional_put: "开仓方向Put",
    exit_double_strangle: "双宽跨退出",
    skip_strangle_entry_window: "宽跨不在入场窗口",
    skip_strangle_no_prev_close: "宽跨缺少前收",
    skip_strangle_past_force_close: "宽跨已过强平时间",
    skip_strangle_range: "宽跨价格区间不满足",
    skip_directional_entry_window: "方向单不在入场窗口",
    skip_directional_no_prev_close: "方向单缺少前收",
    skip_directional_past_force_close: "方向单已过强平时间",
    skip_directional_threshold: "方向单涨跌幅未达阈值",
    skip_double_strangle_entry_window: "双宽跨不在入场窗口",
    skip_double_strangle_no_prev_close: "双宽跨缺少前收",
    skip_double_strangle_past_force_close: "双宽跨已过强平时间",
    skip_double_strangle_range: "双宽跨价格区间不满足",
    skip_double_strangle_invalid_steps: "双宽跨腿数配置无效",
    skip_double_strangle_max_debit: "双宽跨权利金超预算",
    skip_max_trades_day: "达到当日最大交易次数",
    skip_historical_bars_on_startup: "启动阶段跳过历史K线",
    skip_existing_broker_positions: "已存在券商持仓",
    skip_no_trade_opening: "开盘保护期不交易",
    skip_stale_trade_signal: "交易信号已过期",
    skip_unconfirmed_kline_time_basis: "K 线时间语义未确认",
    skip_not_rth: "非正常交易时段",
    skip_past_new_trade_cutoff: "已过新开仓截止时间",
    skip_start_hhmm_et: "早于允许交易开始时间",
    skip_end_hhmm_et: "晚于允许交易结束时间",
  };
  return labels[raw] || raw || "无交易";
}

function exitReasonLabel(reason?: string): string {
  const raw = String(reason || "").trim();
  const labels: Record<string, string> = {
    take_profit: "止盈",
    stop_loss: "止损",
    trend_exit: "趋势退出",
    time_exit: "时间退出",
    unknown: "未知",
  };
  return labels[raw] || raw || "-";
}

function replayExitReasonLabel(reason?: string): string {
  const raw = String(reason || "").trim();
  const code = raw.split(":", 1)[0].toLowerCase();
  const labels: Record<string, string> = {
    real_stop_loss: "真实期权价格触发止损",
    real_take_profit: "真实期权价格触发止盈",
    real_profit_drawdown: "真实期权价格触发浮盈回撤保护",
    real_combo_take_profit: "真实多腿组合价格触发止盈",
    real_combo_stop_loss: "真实多腿组合价格触发止损",
    real_time_exit_after_unconfirmed_price_exit: "真实价格未确认原平仓信号，按最大持仓时间退出",
    take_profit: "止盈平仓",
    leg_take_profit: "单腿止盈平仓",
    strangle_take_profit: "组合止盈平仓",
    stop_loss: "止损平仓",
    leg_stop_loss: "单腿止损平仓",
    strangle_stop_loss: "组合止损平仓",
    trend_exit: "趋势转弱退出",
    strategy_invalid: "策略失效退出",
    profit_drawdown: "浮盈回撤保护退出",
    profit_retracement: "浮盈回撤保护退出",
    time_exit: "到达最晚平仓时间",
    force_close: "到达强制平仓时间",
    forced_exit: "强制平仓",
    risk_exit: "风控退出",
  };
  return labels[code] || exitReasonLabel(raw);
}

function replayEntryReasonLabel(reason?: string, strategy?: string): string {
  const raw = String(reason || "").trim().toLowerCase();
  const signals: string[] = [];
  if (raw.includes("bullish") || raw.includes("long_call")) signals.push("方向看多");
  if (raw.includes("bearish") || raw.includes("long_put")) signals.push("方向看空");
  if (raw.includes("breakout")) signals.push("突破确认");
  if (raw.includes("vwap")) signals.push("VWAP 条件通过");
  if (raw.includes("confirm")) signals.push("K 线确认通过");
  if (raw.includes("confidence")) signals.push("方向置信度通过");
  return signals.length ? `策略开仓：${signals.join("，")}` : `策略开仓条件满足${strategy ? `（${strategy}）` : ""}`;
}

function replayEntryReasonTooltip(reason?: string, strategy?: string): string {
  const raw = String(reason || "").trim();
  if (!raw) return `策略：${strategy || "当前候选"}\n开仓条件：策略信号已满足`;
  const labels: Record<string, string> = {
    direction: "方向",
    confirm_bars: "连续确认 K 线",
    entry_underlying: "入场标的价",
    underlying: "标的价",
    last: "最新标的价",
    vwap: "VWAP",
    confidence: "方向置信度",
    direction_confidence: "方向置信度",
    threshold: "阈值",
    entry_threshold: "开仓阈值",
    breakout_threshold: "突破阈值",
    breakout_confirm_bars: "突破确认 K 线",
  };
  const valueLabel = (key: string, value: string) => {
    if (key === "direction") return value === "bullish" ? "看多" : value === "bearish" ? "看空" : value;
    return value;
  };
  const metrics = Array.from(raw.matchAll(/([A-Za-z][A-Za-z0-9_]*)=([^,:]+)/g)).map((match) => {
    const key = match[1];
    return `${labels[key] || key}：${valueLabel(key, match[2])}`;
  });
  return [`策略：${strategy || "当前候选"}`, `开仓信号：${raw.split(":", 1)[0]}`, ...metrics].join("\n");
}

function replayExitReasonSummary(reason?: string): string {
  const raw = String(reason || "").trim();
  const code = raw.split(":", 1)[0].toLowerCase();
  if (code === "real_time_exit_after_unconfirmed_price_exit") {
    return "真实期权价未触发原止盈/止损/浮盈保护，继续持有至最大持仓时间后退出";
  }
  if (code === "strategy_invalidated") {
    const direction = /direction=(bullish|bearish)/i.exec(raw)?.[1];
    const bars = /confirm_bars=(\d+)/i.exec(raw)?.[1];
    const entry = /entry_underlying=([\d.]+)/i.exec(raw)?.[1];
    const last = /last=([\d.]+)/i.exec(raw)?.[1];
    const directionText = direction === "bullish" ? "原看多逻辑失效" : direction === "bearish" ? "原看空逻辑失效" : "策略方向逻辑失效";
    const details = [bars ? `连续确认 ${bars} 根 K 线` : "", entry ? `入场标的 ${entry}` : "", last ? `最新标的 ${last}` : ""].filter(Boolean);
    return `策略失效退出：${directionText}${details.length ? `，${details.join("，")}` : ""}`;
  }
  if (code === "trailing_profit" || code === "profit_drawdown" || code === "profit_retracement") {
    const current = /current_R=([-\d.]+)/i.exec(raw)?.[1];
    const peak = /peak_R=([-\d.]+)/i.exec(raw)?.[1];
    const floor = /\)=([-\d.]+)/i.exec(raw)?.[1];
    const details = [current ? `当前收益 ${current}` : "", peak ? `峰值收益 ${peak}` : "", floor ? `保护线 ${floor}` : ""].filter(Boolean);
    return `浮盈回撤保护退出${details.length ? `：${details.join("，")}` : ""}`;
  }
  if (code === "take_profit") {
    const gammaR = /gamma_pro_R=([-\d.]+)>=([-\d.]+)/i.exec(raw);
    return gammaR ? `止盈平仓：Gamma Pro 收益 R=${gammaR[1]}，达到阈值 ${gammaR[2]}` : replayExitReasonLabel(raw);
  }
  return replayExitReasonLabel(raw);
}

function lossCloseReasonLabel(item: any): string {
  const rawReason = String(item?.exit_reason || "").trim();
  const reason = rawReason.startsWith("real_") ? replayExitReasonLabel(rawReason) : exitReasonLabel(rawReason);
  const pnl = Number(item?.net_pnl);
  if ((rawReason === "take_profit" || rawReason === "real_take_profit") && Number.isFinite(pnl) && pnl <= 0) {
    return "止盈触发，扣费后亏损";
  }
  return reason;
}

function downloadTradeDetailsCsv(candidate: LabCandidate, row: ValidationRow): void {
  const rows = Array.isArray(row.metrics?.trade_details) ? row.metrics.trade_details : [];
  if (!rows.length) return;
  const headers = [
    "序号",
    "合约/标的",
    "入场时间",
    "平仓时间",
    "平仓原因",
    "本笔收益率",
    "净盈亏",
    "毛盈亏",
    "手续费/滑点",
    "入场成本/权利金",
    "平仓价格/回收",
    "QQQ入场",
    "QQQ平仓",
    "方向/认购认沽",
    "行权价",
    "合约数",
  ];
  const lines = [
    headers.map(csvValue).join(","),
    ...rows.map((item: any, idx: number) =>
      [
        idx + 1,
        tradeDetailLabel(item),
        tradeDetailEntryTime(item),
        tradeDetailExitTime(item),
        lossCloseReasonLabel(item),
        tradeDetailReturnPct(item) ?? "",
        tradeDetailNetPnl(item) ?? "",
        item.gross_pnl ?? item.pnl_usd ?? "",
        tradeDetailFee(item) ?? "",
        tradeDetailEntryCost(item) ?? "",
        tradeDetailExitValue(item) ?? "",
        item.underlying_entry_px ?? item.entry_spot ?? "",
        item.underlying_exit_px ?? item.exit_spot ?? "",
        [item.side, item.right].filter(Boolean).join(" / "),
        item.strike ?? "",
        item.contracts,
      ].map(csvValue).join(",")
    ),
  ];
  const blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  const cid = String(candidate.candidate_id || "candidate").replace(/[^\w.-]+/g, "_");
  a.href = url;
  a.download = `${cid}_${row.days || "window"}d_trades.csv`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

function validationNoTradeReason(candidate: LabCandidate, days: number): string {
  return validationNoTradeReasonForRow(validationRow(candidate, days));
}

function validationNoTradeReasonForRow(row: ValidationRow | undefined): string {
  if (!row || !row.metrics) return "";
  const closed = Number(row.metrics?.closed_trades);
  if (!Number.isFinite(closed) || closed > 0) return "";
  const primary =
    row.metrics?.primary_no_trade_reason ||
    row.metrics?.primary_signal_reason ||
    Object.keys(row.metrics?.no_trade_reason_counts || {})[0] ||
    Object.keys(row.metrics?.signal_reason_counts || {})[0] ||
    "no_closed_trades";
  return noTradeReasonLabel(primary);
}

function validationWindowReturnTextForRow(row: ValidationRow | undefined): string {
  if (!row?.metrics) return row?.error || "-";
  const reason = validationNoTradeReasonForRow(row);
  if (reason) return "无交易";
  const value = row.metrics.capital_return_pct ?? row.metrics.return_pct;
  return value === null || value === undefined ? "-" : `${fmt(value)}%`;
}

function validationWindowSubtextForRow(row: ValidationRow | undefined): string {
  if (!row?.metrics) return row?.error || "未测量";
  const closed = Number(row.metrics.closed_trades);
  const bars = Number(row.metrics.bar_count);
  const reason = validationNoTradeReasonForRow(row);
  if (reason) return reason;
  const closedText = Number.isFinite(closed) ? `闭合 ${fmt(closed, 0)} 笔` : "闭合 -";
  const winRate = Number(row.metrics.win_rate_pct);
  const winText = Number.isFinite(winRate) ? `胜 ${fmt(winRate)}%` : "胜 -";
  const barText = Number.isFinite(bars) && bars > 0 ? `K线 ${fmt(bars, 0)}` : "";
  const statusText = row.ok === false ? "验证未通过" : "";
  return [closedText, winText, barText, statusText].filter(Boolean).join(" · ");
}

function validationWindowReturnText(candidate: LabCandidate, days: number): string {
  return validationWindowReturnTextForRow(validationRow(candidate, days));
}

function validationWindowSubtext(candidate: LabCandidate, days: number): string {
  return validationWindowSubtextForRow(validationRow(candidate, days));
}

function candidateTotalClosedTrades(candidate: LabCandidate): number {
  const rowClosedTrades = candidateMeasuredClosedTrades(candidate);
  const rowTotal = rowClosedTrades.reduce((sum, closed) => sum + closed, 0);
  const summaryValue = Number(candidate.validation?.summary?.total_closed_trades);
  // Older runs summarized only passing windows. Prefer measured rows whenever
  // their total disagrees with the saved summary.
  if (rowClosedTrades.length && (!Number.isFinite(summaryValue) || Math.max(0, summaryValue) !== rowTotal)) return rowTotal;
  return Number.isFinite(summaryValue) ? Math.max(0, summaryValue) : rowTotal;
}

function candidateMeasuredClosedTrades(candidate: LabCandidate): number[] {
  return (candidate.validation?.rows || [])
    .map((row) => Number(row.metrics?.closed_trades))
    .filter((closed) => Number.isFinite(closed))
    .map((closed) => Math.max(0, closed));
}

function candidateMinimumClosedTrades(candidate: LabCandidate): number {
  const rowClosedTrades = candidateMeasuredClosedTrades(candidate);
  const rowMinimum = rowClosedTrades.length ? Math.min(...rowClosedTrades) : null;
  const summaryValue = Number(candidate.validation?.summary?.min_closed_trades);
  if (rowMinimum !== null && (!Number.isFinite(summaryValue) || Math.max(0, summaryValue) !== rowMinimum)) return rowMinimum;
  return Number.isFinite(summaryValue) ? Math.max(0, summaryValue) : rowMinimum ?? 0;
}

function candidateNoTradeWindows(candidate: LabCandidate): number[] {
  const fromSummary = candidate.validation?.summary?.no_trade_windows_days;
  const summaryDays = Array.isArray(fromSummary)
    ? fromSummary.map((item) => Number(item)).filter((item) => Number.isFinite(item) && item > 0)
    : [];
  const rowDays = (candidate.validation?.rows || [])
    .filter((row) => {
      const closed = Number(row.metrics?.closed_trades);
      return Number.isFinite(closed) && closed <= 0;
    })
    .map((row) => Number(row.days))
    .filter((item) => Number.isFinite(item) && item > 0);
  return Array.from(new Set([...summaryDays, ...rowDays]));
}

function candidateAverageReturn(candidate: LabCandidate): number | null {
  const summary = candidate.validation?.summary || {};
  const rows = candidate.validation?.rows || [];
  const rowReturns = rows
    .map((row) => {
      const closed = Number(row.metrics?.closed_trades);
      if (!Number.isFinite(closed) || closed <= 0) return Number.NaN;
      const raw = row.metrics?.capital_return_pct ?? row.metrics?.return_pct;
      return raw === null || raw === undefined || raw === "" ? Number.NaN : Number(raw);
    })
    .filter((value) => Number.isFinite(value));
  const rowAverage = rowReturns.length ? rowReturns.reduce((sum, value) => sum + value, 0) / rowReturns.length : null;
  const rowTotal = candidateMeasuredClosedTrades(candidate).reduce((sum, closed) => sum + closed, 0);
  const summaryTotal = Number(summary.total_closed_trades);
  const rawSummaryValue = summary.avg_capital_return_pct ?? summary.avg_return_pct;
  const summaryValue = rawSummaryValue === null || rawSummaryValue === undefined || rawSummaryValue === "" ? Number.NaN : Number(rawSummaryValue);
  // A stale summary is not authoritative when rows contain measured returns.
  // Use the row average until the run is recomputed server-side.
  if (rowReturns.length && (!Number.isFinite(summaryTotal) || Math.max(0, summaryTotal) !== rowTotal)) return rowAverage;
  if (Number.isFinite(summaryValue)) return summaryValue;
  return rowAverage;
}

function candidateMetricAverage(candidate: LabCandidate, summaryKey: string, rowKey: string): number | null {
  const rowValues = (candidate.validation?.rows || [])
    .map((row) => {
      const raw = row.metrics?.[rowKey];
      return raw === null || raw === undefined || raw === "" ? Number.NaN : Number(raw);
    })
    .filter((value) => Number.isFinite(value));
  // Real-option walk-forward summaries may only contain gate fields. Use all
  // measured windows so a failed-but-measured window remains visible.
  if (rowValues.length) return rowValues.reduce((sum, value) => sum + value, 0) / rowValues.length;
  const summaryValue = Number(candidate.validation?.summary?.[summaryKey]);
  return Number.isFinite(summaryValue) ? summaryValue : null;
}

function candidateWorstDrawdown(candidate: LabCandidate): number | null {
  const summaryValue = Number(candidate.validation?.summary?.worst_drawdown_usd);
  const rowValues = (candidate.validation?.rows || [])
    .map((row) => Number(row.metrics?.max_drawdown_usd))
    .filter((value) => Number.isFinite(value));
  const rowWorst = rowValues.length ? Math.min(...rowValues) : null;
  if (rowWorst !== null && (!Number.isFinite(summaryValue) || summaryValue !== rowWorst)) return rowWorst;
  return Number.isFinite(summaryValue) ? summaryValue : rowWorst;
}

function candidateMaxConsecutiveLosses(candidate: LabCandidate): number | null {
  const summaryValue = Number(candidate.validation?.summary?.max_consecutive_losses);
  const rowValues = (candidate.validation?.rows || [])
    .map((row) => Number(row.metrics?.max_consecutive_losses))
    .filter((value) => Number.isFinite(value));
  const rowMax = rowValues.length ? Math.max(...rowValues) : null;
  if (rowMax !== null && (!Number.isFinite(summaryValue) || summaryValue !== rowMax)) return rowMax;
  return Number.isFinite(summaryValue) ? summaryValue : rowMax;
}

function candidateAvgReturnText(candidate: LabCandidate): string {
  const totalClosed = candidateTotalClosedTrades(candidate);
  const value = candidateAverageReturn(candidate);
  if (value === null) {
    return totalClosed > 0 ? "-" : "无交易";
  }
  return `${fmt(value)}%`;
}

function countSummary(counts: any, limit = 4): string {
  if (!counts || typeof counts !== "object") return "-";
  const rows = Object.entries(counts)
    .map(([key, value]) => ({ key, value: Number(value) }))
    .filter((item) => Number.isFinite(item.value) && item.value > 0)
    .sort((a, b) => b.value - a.value)
    .slice(0, limit);
  return rows.length ? rows.map((item) => `${noTradeReasonLabel(item.key)} ${fmt(item.value, 0)}`).join(" · ") : "-";
}

function compactPatchText(patch: any): string {
  if (!patch || typeof patch !== "object") return "";
  const strategy = patch.strategy && typeof patch.strategy === "object" ? patch.strategy : {};
  const risk = patch.risk && typeof patch.risk === "object" ? patch.risk : {};
  const parts: string[] = [];
  Object.entries(strategy).forEach(([key, value]) => parts.push(`${fieldLabel(`strategy.${key}`)}=${inlineValue(value)}`));
  Object.entries(risk).forEach(([key, value]) => parts.push(`${fieldLabel(`risk.${key}`)}=${inlineValue(value)}`));
  return parts.join("，");
}

function isRecord(value: any): value is Record<string, any> {
  return Boolean(value && typeof value === "object" && !Array.isArray(value));
}

function isSensitiveSnapshotField(field: string): boolean {
  return /(^|\.)(api[_-]?key|confirmation[_-]?token|token|secret|password|account[_-]?id|broker[_-]?account)(\.|$)/i.test(field);
}

function flattenConfigRows(value: any, prefix = ""): Array<{ field: string; value: any }> {
  if (!isRecord(value)) return [];
  return Object.entries(value).flatMap(([key, item]) => {
    const field = prefix ? `${prefix}.${key}` : key;
    if (isSensitiveSnapshotField(field)) return [];
    if (isRecord(item)) return flattenConfigRows(item, field);
    return [{ field, value: item }];
  });
}

function approvalStrategySnapshot(approval?: LabApproval | null): Record<string, any> {
  if (!approval) return {};
  const next = isRecord(approval.next_config) ? approval.next_config : {};
  if (String(approval.instance || "") === "stock_options_swing") {
    const grouped: Record<string, any> = {};
    if (isRecord(next.strategy)) grouped.strategy = next.strategy;
    if (isRecord(next.risk)) grouped.risk = next.risk;
    if (Object.keys(grouped).length) return grouped;
  }
  if (isRecord(approval.strategy_config)) return approval.strategy_config;
  if (isRecord(next.strategy_config)) return next.strategy_config;
  return {};
}

function diffForField(rows: DiffRow[] | undefined, field: string): DiffRow | undefined {
  const raw = String(field || "");
  const stripped = raw.replace(/^(strategy|risk)\./, "");
  return (rows || []).find((row) => {
    const f = String(row.field || "");
    return f === raw || f === stripped || f.replace(/^(strategy|risk)\./, "") === stripped;
  });
}

function approvalSnapshotRows(approval?: LabApproval | null): ApprovalSnapshotRow[] {
  const source = approvalStrategySnapshot(approval);
  const rows = flattenConfigRows(source).map((row) => {
    const diff = diffForField(approval?.diff, row.field);
    return {
      field: row.field,
      value: row.value,
      before: diff?.before,
      after: diff?.after ?? row.value,
      changed: Boolean(diff),
    };
  });
  return rows.sort((a, b) => {
    if (a.changed !== b.changed) return a.changed ? -1 : 1;
    return a.field.localeCompare(b.field);
  });
}

function approvalPatchRows(approval?: LabApproval | null): ApprovalSnapshotRow[] {
  const patch = isRecord(approval?.strategy_config_patch) ? approval?.strategy_config_patch : {};
  return flattenConfigRows(patch).map((row) => {
    const diff = diffForField(approval?.diff, row.field);
    return {
      field: row.field,
      value: row.value,
      before: diff?.before,
      after: diff?.after ?? row.value,
      changed: Boolean(diff),
    };
  });
}

function suggestedAdjustments(value: any): any[] {
  return Array.isArray(value) ? value.filter((item) => item && typeof item === "object") : [];
}

function safeJsonObject(value: string): Record<string, any> {
  try {
    const parsed = JSON.parse(value);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed : {};
  } catch {
    return {};
  }
}

function primitivePatchEntries(value: string): Array<{ key: string; value: any; type: "number" | "boolean" | "string" }> {
  const parsed = safeJsonObject(value);
  return Object.entries(parsed)
    .filter(([, item]) => item === null || ["string", "number", "boolean"].includes(typeof item))
    .map(([key, item]) => ({
      key,
      value: item,
      type: typeof item === "boolean" ? "boolean" : typeof item === "number" ? "number" : "string",
    }));
}

function patchWithPrimitiveValue(jsonText: string, key: string, rawValue: string, type: "number" | "boolean" | "string"): string {
  const parsed = safeJsonObject(jsonText);
  if (type === "boolean") {
    parsed[key] = rawValue === "true";
  } else if (type === "number") {
    const n = Number(rawValue);
    parsed[key] = Number.isFinite(n) ? n : rawValue;
  } else {
    parsed[key] = rawValue;
  }
  return shortJson(parsed);
}

function diagnosticsFromMetrics(metrics: any): Record<string, any> {
  return metrics?.diagnostics && typeof metrics.diagnostics === "object" ? metrics.diagnostics : {};
}

function topDiagnosticItems(value: any): any[] {
  return Array.isArray(value) ? value.filter((item) => item && typeof item === "object") : [];
}

function scenarioLabel(value?: string): string {
  const raw = String(value || "");
  const labels: Record<string, string> = {
    breakout_focus: "突破优先",
    mixed_breakout_reversal: "突破/假突破混合",
    afternoon_continuation_focus: "午后续航优先",
    mixed_gamma_pro: "Gamma Pro 综合",
  };
  return labels[raw] || raw || "-";
}

function symbolNoTradeText(item: any): string {
  if (!item || typeof item !== "object") return "-";
  const bits = [
    noTradeReasonLabel(item.reason),
    item.primary_signal_reason ? `信号过滤：${noTradeReasonLabel(item.primary_signal_reason)}` : "",
    Number(item.entry_signals || 0) > 0 ? `信号 ${fmt(item.entry_signals, 0)}` : "",
    Number(item.budget_blocks || 0) > 0 ? `预算过滤 ${fmt(item.budget_blocks, 0)}` : "",
  ].filter(Boolean);
  const block = item.last_budget_block && typeof item.last_budget_block === "object" ? item.last_budget_block : null;
  if (block?.estimated_premium) {
    bits.push(`估算权利金 $${fmt(block.estimated_premium)} / 上限 $${fmt(block.max_premium_per_order)}`);
  }
  return bits.join(" · ");
}

function validationModeText(candidate: LabCandidate, days: number): string {
  const row = validationRow(candidate, days);
  const mode = String(row?.metrics?.mode || candidate.validation?.summary?.mode || "");
  if (mode === "approx_option_path" || mode === "approx_option_backtest") return "粗略";
  if (mode === "research_only") return "研究";
  return "";
}

function swingModeLabel(value: any): string {
  const raw = String(value || "long_call");
  if (raw === "call_debit_spread") return "Debit Spread";
  return "Long Call";
}

function candidateStepText(candidate: LabCandidate): string {
  const variant = String(candidateValue(candidate, "strategy_variant") || candidate.strategy_config?.strategy_variant || "");
  if (variant === "multi_strategy") {
    return multiStrategyOrderText(candidateValue(candidate, "multi_strategy_variants"));
  }
  if (variant.startsWith("swing_")) {
    return `${inlineValue(candidateValue(candidate, "min_dte"))}/${inlineValue(candidateValue(candidate, "target_dte"))}/${inlineValue(candidateValue(candidate, "max_dte"))} DTE`;
  }
  if (variant === "reaction_zone" || variant === "reaction_zone_pro") {
    const pro = variant === "reaction_zone_pro" ? ` · chase ${ratioPct(candidateValue(candidate, "reaction_zone_pro_max_chase_pct"), 2)}` : "";
    return `${inlineValue(candidateValue(candidate, "reaction_zone_entry_start_hhmm_et"))}-${inlineValue(candidateValue(candidate, "reaction_zone_entry_end_hhmm_et"))} · 半宽 ${ratioPct(candidateValue(candidate, "reaction_zone_half_width_pct"), 2)} · C${inlineValue(candidateValue(candidate, "call_strikes_otm"))}/P${inlineValue(candidateValue(candidate, "put_strikes_otm"))}${pro}`;
  }
  if (variant === "morning_double_strangle") {
    return `CL ${inlineValue(candidateValue(candidate, "double_strangle_call_long_strikes_otm"))} / CS ${inlineValue(candidateValue(candidate, "double_strangle_call_short_strikes_otm"))} · PL ${inlineValue(candidateValue(candidate, "double_strangle_put_long_strikes_otm"))} / PS ${inlineValue(candidateValue(candidate, "double_strangle_put_short_strikes_otm"))}`;
  }
  if (variant === "morning_strangle_pro") {
    return `${inlineValue(candidateValue(candidate, "strangle_entry_start_hhmm_et"))}-${inlineValue(candidateValue(candidate, "strangle_entry_end_hhmm_et"))} · 近${inlineValue(candidateValue(candidate, "strangle_pro_near_leg_otm_steps"))}/远${inlineValue(candidateValue(candidate, "strangle_pro_far_leg_otm_steps"))}`;
  }
  if (variant === "gamma_scalping") {
    return `${inlineValue(candidateValue(candidate, "gamma_entry_start_hhmm_et"))}-${inlineValue(candidateValue(candidate, "gamma_entry_end_hhmm_et"))} · C${inlineValue(candidateValue(candidate, "gamma_call_otm_steps"))}/P${inlineValue(candidateValue(candidate, "gamma_put_otm_steps"))}`;
  }
  if (variant === "gamma_pro") {
    return `${inlineValue(candidateValue(candidate, "gamma_pro_entry_start_hhmm_et"))}-${inlineValue(candidateValue(candidate, "gamma_pro_entry_end_hhmm_et"))} · C${inlineValue(candidateValue(candidate, "gamma_pro_call_otm_steps"))}/P${inlineValue(candidateValue(candidate, "gamma_pro_put_otm_steps"))}`;
  }
  if (variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") {
    return `${inlineValue(candidateValue(candidate, "orb_retest_entry_start_hhmm_et"))}-${inlineValue(candidateValue(candidate, "orb_retest_entry_end_hhmm_et"))} · ORB${inlineValue(candidateValue(candidate, "orb_retest_opening_range_minutes"))}m · C${inlineValue(candidateValue(candidate, "orb_retest_call_otm_steps"))}/P${inlineValue(candidateValue(candidate, "orb_retest_put_otm_steps"))}`;
  }
  return `C ${inlineValue(candidateValue(candidate, "call_strikes_otm"))} / P ${inlineValue(candidateValue(candidate, "put_strikes_otm"))}`;
}

function candidateComboText(candidate: LabCandidate): { tp: string; sl: string } {
  const variant = String(candidateValue(candidate, "strategy_variant") || candidate.strategy_config?.strategy_variant || "");
  if (variant === "multi_strategy") {
    return {
      tp: "胜出策略",
      sl: "胜出策略",
    };
  }
  if (variant.startsWith("swing_")) {
    return {
      tp: ratioPct(candidateValue(candidate, "take_profit_pct")),
      sl: lossThreshold(candidateValue(candidate, "stop_loss_pct")),
    };
  }
  if (variant === "morning_double_strangle") {
    return {
      tp: ratioPct(candidateValue(candidate, "double_strangle_combo_take_profit_pct")),
      sl: lossThreshold(candidateValue(candidate, "double_strangle_combo_stop_loss_pct")),
    };
  }
  if (variant === "reaction_zone" || variant === "reaction_zone_pro") {
    return {
      tp: ratioPct(candidateValue(candidate, "take_profit_pct")),
      sl: lossThreshold(candidateValue(candidate, "stop_loss_pct")),
    };
  }
  if (variant === "gamma_scalping") {
    return {
      tp: `${ratioPct(candidateValue(candidate, "gamma_take_profit_min_return"))}-${ratioPct(candidateValue(candidate, "gamma_take_profit_max_return"))}`,
      sl: lossThreshold(candidateValue(candidate, "gamma_hard_stop_loss_pct")),
    };
  }
  if (variant === "gamma_pro") {
    return {
      tp: ratioPct(candidateValue(candidate, "gamma_pro_take_profit_return")),
      sl: lossThreshold(candidateValue(candidate, "gamma_pro_hard_stop_loss_pct")),
    };
  }
  if (variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") {
    return {
      tp: ratioPct(candidateValue(candidate, "orb_retest_take_profit_return")),
      sl: lossThreshold(candidateValue(candidate, "orb_retest_hard_stop_loss_pct")),
    };
  }
  return {
    tp: ratioPct(candidateValue(candidate, "strangle_take_profit_return")),
    sl: lossThreshold(candidateValue(candidate, "strangle_stop_loss_return")),
  };
}

function candidateLegTpText(candidate: LabCandidate): string[] {
  const variant = String(candidateValue(candidate, "strategy_variant") || candidate.strategy_config?.strategy_variant || "");
  if (variant === "multi_strategy") {
    return [
      "按候选顺序逐个判断",
      "胜出策略负责选约、入场和出场",
    ];
  }
  if (variant.startsWith("swing_")) {
    const debitCap = candidateValue(candidate, "max_spread_debit_to_width_pct");
    const minHold = candidateValue(candidate, "spread_min_hold_days_before_stop");
    return [
      `${swingModeLabel(candidateValue(candidate, "mode"))} · 趋势分 ${inlineValue(candidateValue(candidate, "min_trend_score"))}`,
      `OTM ${ratioPct(candidateValue(candidate, "fallback_otm_pct"), 1)} · 宽度 ${ratioPct(candidateValue(candidate, "spread_width_pct"), 1)}${debitCap !== null && debitCap !== undefined && debitCap !== "" ? ` · 净权利金≤${ratioPct(debitCap)}` : ""}${minHold ? ` · 止损${inlineValue(minHold)}天后` : ""}`,
    ];
  }
  if (variant === "morning_double_strangle") {
    return [
      `CL ${ratioPct(candidateValue(candidate, "double_strangle_call_long_leg_take_profit_pct"))} / CS ${ratioPct(candidateValue(candidate, "double_strangle_call_short_leg_take_profit_pct"))}`,
      `PL ${ratioPct(candidateValue(candidate, "double_strangle_put_long_leg_take_profit_pct"))} / PS ${ratioPct(candidateValue(candidate, "double_strangle_put_short_leg_take_profit_pct"))}`,
    ];
  }
  if (variant === "reaction_zone" || variant === "reaction_zone_pro") {
    if (variant === "reaction_zone_pro") {
      return [
        `VWAP ${ratioPct(candidateValue(candidate, "reaction_zone_pro_max_vwap_deviation_pct"), 2)} / 顺势${candidateValue(candidate, "reaction_zone_pro_require_vwap_direction") === false ? "关" : "开"}`,
        `影线 ${ratioPct(candidateValue(candidate, "reaction_zone_pro_wick_ratio_max"), 0)}`,
      ];
    }
    return [
      `量能 ${inlineValue(candidateValue(candidate, "volume_spike_multiplier"))}x`,
      `最长 ${inlineValue(candidateValue(candidate, "max_hold_minutes"))}m`,
    ];
  }
  if (variant === "gamma_scalping") {
    return [
      `VIX ${candidateValue(candidate, "gamma_require_vix_rising") === false ? "关闭" : `${inlineValue(candidateValue(candidate, "gamma_vix_rising_min_pct"))}%`}`,
      `VWAP偏离 ${ratioPct(candidateValue(candidate, "gamma_vwap_deviation_pct"), 2)}`,
    ];
  }
  if (variant === "gamma_pro") {
    return [
      `最长 ${inlineValue(candidateValue(candidate, "gamma_pro_max_hold_minutes"))}m`,
      `VWAP回踩 ${ratioPct(candidateValue(candidate, "gamma_pro_vwap_pullback_pct"), 2)}`,
    ];
  }
  if (variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") {
    return [
      `回踩容差 ${ratioPct(candidateValue(candidate, "orb_retest_retest_tolerance_pct"), 2)}`,
      `量能 ${inlineValue(candidateValue(candidate, "orb_retest_volume_ratio_min"))}x · 最长 ${inlineValue(candidateValue(candidate, "orb_retest_max_hold_minutes"))}m`,
    ];
  }
  if (variant === "morning_strangle_pro") {
    return [
      `开盘区间 ${inlineValue(candidateValue(candidate, "strangle_pro_opening_range_minutes"))}m`,
      `近腿止盈 ${ratioPct(candidateValue(candidate, "strangle_short_leg_take_profit_pct"))} · 远腿止盈 ${ratioPct(candidateValue(candidate, "strangle_long_leg_take_profit_pct"))}`,
    ];
  }
  return [
    `长 ${ratioPct(candidateValue(candidate, "strangle_long_leg_take_profit_pct"))}`,
    `短 ${ratioPct(candidateValue(candidate, "strangle_short_leg_take_profit_pct"))}`,
  ];
}

function candidateLegSlText(candidate: LabCandidate): { sl: string; note: string } {
  const variant = String(candidateValue(candidate, "strategy_variant") || candidate.strategy_config?.strategy_variant || "");
  if (variant === "multi_strategy") {
    return {
      sl: "胜出策略",
      note: "entry_strategy_variant 归因",
    };
  }
  if (variant.startsWith("swing_")) {
    return {
      sl: `MA${inlineValue(candidateValue(candidate, "trend_exit_below_ma"))}`,
      note: `${inlineValue(candidateValue(candidate, "trend_exit_confirm_bars"))} 根确认`,
    };
  }
  if (variant === "morning_double_strangle") {
    return {
      sl: lossThreshold(candidateValue(candidate, "double_strangle_single_leg_stop_loss_pct")),
      note: `冷却 ${inlineValue(candidateValue(candidate, "strangle_stop_loss_cooldown_minutes"))}m`,
    };
  }
  if (variant === "reaction_zone" || variant === "reaction_zone_pro") {
    return {
      sl: lossThreshold(candidateValue(candidate, "stop_loss_pct")),
      note: `break ${inlineValue(candidateValue(candidate, "breakout_hold_bars"))}`,
    };
  }
  if (variant === "gamma_scalping") {
    return {
      sl: lossThreshold(candidateValue(candidate, "gamma_hard_stop_loss_pct")),
      note: `hold ${inlineValue(candidateValue(candidate, "gamma_max_hold_minutes"))}m`,
    };
  }
  if (variant === "gamma_pro") {
    return {
      sl: lossThreshold(candidateValue(candidate, "gamma_pro_hard_stop_loss_pct")),
      note: `hold ${inlineValue(candidateValue(candidate, "gamma_pro_max_hold_minutes"))}m`,
    };
  }
  return {
    sl: lossThreshold(candidateValue(candidate, "strangle_leg_stop_loss_pct")),
    note: `冷却 ${inlineValue(candidateValue(candidate, "strangle_stop_loss_cooldown_minutes"))}m`,
  };
}

function candidateSummaryLabels(candidate: LabCandidate): { primary: string; combo: string; detail: string; risk: string } {
  const variant = String(candidateValue(candidate, "strategy_variant") || candidate.strategy_config?.strategy_variant || "");
  if (variant === "multi_strategy") {
    return { primary: "候选顺序", combo: "胜出策略", detail: "入场归因", risk: "共用风控" };
  }
  if (variant.startsWith("swing_")) {
    return { primary: "DTE", combo: "TP / SL", detail: "结构", risk: "回撤 / 连亏" };
  }
  if (variant === "reaction_zone" || variant === "reaction_zone_pro") {
    return {
      primary: variant === "reaction_zone_pro" ? "Pro 反应区 / 选约" : "反应区 / 选约",
      combo: "TP / SL",
      detail: variant === "reaction_zone_pro" ? "时间 / VWAP" : "时间 / 量能",
      risk: "止损 / 确认",
    };
  }
  if (variant === "gamma_scalping") {
    return { primary: "入场窗口 / OTM", combo: "TP / SL", detail: "VIX / VWAP", risk: "止损 / 持仓" };
  }
  if (variant === "gamma_pro") {
    return { primary: "入场窗口 / OTM", combo: "TP / SL", detail: "续航 / VWAP", risk: "止损 / 持仓" };
  }
  if (variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") {
    return { primary: "ORB 区间 / OTM", combo: "TP / SL", detail: "突破 / 回踩", risk: "量能 / 持仓" };
  }
  if (variant === "morning_directional") {
    return { primary: "Call/Put 步长", combo: "TP / SL", detail: "方向阈值", risk: "单腿 SL" };
  }
  if (variant === "morning_double_strangle") {
    return { primary: "四腿步长", combo: "组合 TP / SL", detail: "分腿 TP", risk: "单腿 SL" };
  }
  if (variant === "morning_strangle_pro") {
    return { primary: "时间窗 / 近远腿", combo: "组合 TP / SL", detail: "方向确认", risk: "单腿 SL" };
  }
  return { primary: "Call/Put 步长", combo: "组合 TP / SL", detail: "单腿 TP", risk: "单腿 SL" };
}

function riskSummary(candidate: LabCandidate | undefined, diffRows?: DiffRow[]): string[] {
  if (!candidate) return ["未找到候选参数。"];
  const fields = changedFieldSet(candidate, diffRows);
  const hasAny = (keys: string[]) => keys.some((key) => fields.has(key));
  const get = (key: string) => valueFromDiffOrCandidate(candidate, diffRows, key);
  const lines: string[] = [];
  const variant = String(get("strategy_variant") || "");

  if (variant === "multi_strategy") {
    lines.push(
      `多策略优选顺序：${multiStrategyOrderText(get("multi_strategy_variants"))}；空仓时按顺序评估，谁先产生入场信号就由谁入场，后续选约和出场规则由胜出的策略负责。`
    );
  }

  if (variant.startsWith("swing_")) {
    if (hasAny(["strategy.strategy_variant", "strategy.mode", "strategy.min_trend_score", "strategy.trend_fast_ma", "strategy.trend_slow_ma", "strategy.long_ma"])) {
      lines.push(
        `中长线策略：${strategyLabel(variant)}，结构 ${swingModeLabel(get("mode"))}，趋势分 ${inlineValue(get("min_trend_score"))}，MA ${inlineValue(get("trend_fast_ma"))}/${inlineValue(get("trend_slow_ma"))}/${inlineValue(get("long_ma"))}。`
      );
    }
    if (
      hasAny([
        "strategy.min_dte",
        "strategy.target_dte",
        "strategy.max_dte",
        "strategy.fallback_otm_pct",
        "strategy.spread_width_pct",
        "strategy.max_spread_debit",
        "strategy.max_spread_debit_to_width_pct",
        "strategy.spread_min_hold_days_before_stop",
      ])
    ) {
      lines.push(
        `选约口径：DTE ${inlineValue(get("min_dte"))}/${inlineValue(get("target_dte"))}/${inlineValue(get("max_dte"))}，OTM ${ratioPct(get("fallback_otm_pct"), 1)}，价差宽度 ${ratioPct(get("spread_width_pct"), 1)}，净权利金上限 $${inlineValue(get("max_spread_debit"))}，净权利金/价差≤${ratioPct(get("max_spread_debit_to_width_pct"))}，价差止损至少持有 ${inlineValue(get("spread_min_hold_days_before_stop"))} 天。`
      );
    }
    if (hasAny(["strategy.take_profit_pct", "strategy.stop_loss_pct", "strategy.dte_exit_days"])) {
      lines.push(`退出规则：止盈 ${ratioPct(get("take_profit_pct"))}，止损 ${lossThreshold(get("stop_loss_pct"))}，到期前 ${inlineValue(get("dte_exit_days"))} DTE 退出。`);
    }
    if (hasAny(["strategy.trend_exit_below_ma", "strategy.trend_exit_confirm_bars"])) {
      lines.push(`趋势破坏：跌破 MA${inlineValue(get("trend_exit_below_ma"))} 且连续 ${inlineValue(get("trend_exit_confirm_bars"))} 根确认后退出。`);
    }
    if (hasAny(["risk.max_contracts_per_order", "risk.max_open_contracts", "risk.max_premium_per_order", "risk.max_premium_per_symbol", "risk.max_total_option_premium", "risk.max_new_premium_per_day"])) {
      lines.push(
        `预算：单笔 ${inlineValue(get("max_contracts_per_order"))} 张 / $${inlineValue(get("max_premium_per_order"))}，今日新增 $${inlineValue(get("max_new_premium_per_day"))}，单标的 $${inlineValue(get("max_premium_per_symbol"))}，总预算 $${inlineValue(get("max_total_option_premium"))}。`
      );
    }
  }

  if (hasAny(["call_strikes_otm", "put_strikes_otm"])) {
    lines.push(`选约步长：Call ${inlineValue(get("call_strikes_otm"))} OTM，Put ${inlineValue(get("put_strikes_otm"))} OTM；近一步通常成本和 Gamma 更高，远一步通常更依赖较大波动。`);
  }
  if (
    hasAny([
      "double_strangle_call_long_strikes_otm",
      "double_strangle_call_short_strikes_otm",
      "double_strangle_put_long_strikes_otm",
      "double_strangle_put_short_strikes_otm",
    ])
  ) {
    lines.push(
      `双宽跨步长：Call 长/短 ${inlineValue(get("double_strangle_call_long_strikes_otm"))}/${inlineValue(get("double_strangle_call_short_strikes_otm"))}，Put 长/短 ${inlineValue(get("double_strangle_put_long_strikes_otm"))}/${inlineValue(get("double_strangle_put_short_strikes_otm"))}。`
    );
  }
  if (hasAny(["strangle_take_profit_return"])) {
    lines.push(`组合止盈：${ratioPct(get("strangle_take_profit_return"))}；阈值越低越快落袋，也可能错过后续扩大收益。`);
  }
  if (hasAny(["double_strangle_combo_take_profit_pct", "double_strangle_combo_stop_loss_pct"])) {
    lines.push(
      `双宽跨组合风控：止盈 ${ratioPct(get("double_strangle_combo_take_profit_pct"))}，止损 ${lossThreshold(get("double_strangle_combo_stop_loss_pct"))}。`
    );
  }
  if (hasAny(["strangle_long_leg_take_profit_pct", "strangle_short_leg_take_profit_pct"])) {
    if (String(candidateValue(candidate, "strategy_variant") || candidate.strategy_config?.strategy_variant || "") === "morning_strangle_pro") {
      lines.push(`单腿止盈：近腿 ${ratioPct(get("strangle_short_leg_take_profit_pct"))}，远腿 ${ratioPct(get("strangle_long_leg_take_profit_pct"))}。`);
    } else {
      lines.push(`单腿止盈：长腿 ${ratioPct(get("strangle_long_leg_take_profit_pct"))}，短腿 ${ratioPct(get("strangle_short_leg_take_profit_pct"))}。`);
    }
  }
  if (
    hasAny([
      "double_strangle_call_long_leg_take_profit_pct",
      "double_strangle_call_short_leg_take_profit_pct",
      "double_strangle_put_long_leg_take_profit_pct",
      "double_strangle_put_short_leg_take_profit_pct",
    ])
  ) {
    lines.push(
      `双宽跨单腿止盈：Call 长/短 ${ratioPct(get("double_strangle_call_long_leg_take_profit_pct"))}/${ratioPct(get("double_strangle_call_short_leg_take_profit_pct"))}，Put 长/短 ${ratioPct(get("double_strangle_put_long_leg_take_profit_pct"))}/${ratioPct(get("double_strangle_put_short_leg_take_profit_pct"))}。`
    );
  }
  if (hasAny(["strangle_stop_loss_return", "strangle_leg_stop_loss_pct", "strangle_stop_loss_cooldown_minutes"])) {
    lines.push(`止损保护：组合 ${lossThreshold(get("strangle_stop_loss_return"))}，单腿 ${lossThreshold(get("strangle_leg_stop_loss_pct"))}，冷却 ${inlineValue(get("strangle_stop_loss_cooldown_minutes"))} 分钟。`);
  }
  if (hasAny(["double_strangle_single_leg_stop_loss_pct"])) {
    lines.push(`双宽跨单腿止损：${lossThreshold(get("double_strangle_single_leg_stop_loss_pct"))}，不区分长腿/短腿。`);
  }
  if (hasAny(["directional_down_pct", "directional_up_pct"])) {
    lines.push(`方向触发：下跌 ${ratioPct(get("directional_down_pct"), 2)} / 上涨 ${ratioPct(get("directional_up_pct"), 2)}。`);
  }
  if (hasAny(["directional_take_profit_return", "directional_stop_loss_pct"])) {
    lines.push(`方向单风控：止盈 ${ratioPct(get("directional_take_profit_return"))}，止损 ${lossThreshold(get("directional_stop_loss_pct"))}。`);
  }
  if (hasAny(["max_trades_per_day", "initial_option_contracts"])) {
    lines.push(`交易频率与尺寸：最多开仓 ${inlineValue(get("max_trades_per_day"))} 次，每次 ${inlineValue(get("initial_option_contracts"))} 张。`);
  }
  if (hasAny(["strangle_entry_start_hhmm_et", "strangle_entry_end_hhmm_et", "strangle_force_close_hhmm_et"])) {
    lines.push(`时间窗口：${inlineValue(get("strangle_entry_start_hhmm_et"))} - ${inlineValue(get("strangle_entry_end_hhmm_et"))} 入场，${inlineValue(get("strangle_force_close_hhmm_et"))} 强平。`);
  }
  if (variant === "reaction_zone" || variant === "reaction_zone_pro") {
    if (
      hasAny([
        "reaction_zone_entry_start_hhmm_et",
        "reaction_zone_entry_end_hhmm_et",
        "reaction_zone_force_close_hhmm_et",
        "no_trade_first_minutes",
        "restricted_opening_minutes",
        "max_hold_minutes",
        "no_new_trades_after_enabled",
        "no_new_trades_after_hour_et",
        "no_new_trades_after_minute_et",
      ])
    ) {
      const cutoff = get("no_new_trades_after_enabled")
        ? `；新开仓截止 ${inlineValue(get("no_new_trades_after_hour_et"))}:${String(inlineValue(get("no_new_trades_after_minute_et"))).padStart(2, "0")}`
        : "";
      lines.push(
        `反应区时间窗口：${inlineValue(get("reaction_zone_entry_start_hhmm_et"))} - ${inlineValue(get("reaction_zone_entry_end_hhmm_et"))} 入场，${inlineValue(get("reaction_zone_force_close_hhmm_et"))} 强平；开盘禁开 ${inlineValue(get("no_trade_first_minutes"))} 分钟，保护等待 ${inlineValue(get("restricted_opening_minutes"))} 分钟，最长持仓 ${inlineValue(get("max_hold_minutes"))} 分钟${cutoff}。`
      );
    }
  }
  if (variant === "reaction_zone_pro" && hasAny(["reaction_zone_pro_max_chase_pct", "reaction_zone_pro_max_vwap_deviation_pct", "reaction_zone_pro_wick_ratio_max"])) {
    lines.push(
      `Reaction Zone Pro：最大追单 ${ratioPct(get("reaction_zone_pro_max_chase_pct"), 2)}，VWAP 偏离 ${ratioPct(get("reaction_zone_pro_max_vwap_deviation_pct"), 2)}，影线上限 ${ratioPct(get("reaction_zone_pro_wick_ratio_max"), 0)}。`
    );
  }
  if (variant === "reaction_zone_pro" && hasAny(["reaction_zone_pro_require_pullback_confirm", "reaction_zone_pro_pullback_tolerance_pct"])) {
    lines.push(
      `回踩确认：${get("reaction_zone_pro_require_pullback_confirm") ? "开启" : "关闭"}，容差 ${ratioPct(get("reaction_zone_pro_pullback_tolerance_pct"), 2)}。`
    );
  }
  if (variant === "reaction_zone_pro" && hasAny(["reaction_zone_pro_require_vwap_direction", "reaction_zone_pro_vwap_direction_tolerance_pct", "reaction_zone_pro_neutralize_repaired_opening_bias"])) {
    lines.push(
      `VWAP 顺势过滤：${get("reaction_zone_pro_require_vwap_direction") === false ? "关闭" : "开启"}，容差 ${ratioPct(get("reaction_zone_pro_vwap_direction_tolerance_pct"), 2)}；缺口修复撤销原偏见：${get("reaction_zone_pro_neutralize_repaired_opening_bias") === false ? "关闭" : "开启"}。`
    );
  }
  if ((variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") && hasAny(["orb_retest_entry_start_hhmm_et", "orb_retest_entry_end_hhmm_et", "orb_retest_force_close_hhmm_et", "orb_retest_opening_range_minutes"])) {
    lines.push(
      `ORB 时间窗口：${inlineValue(get("orb_retest_entry_start_hhmm_et"))} - ${inlineValue(get("orb_retest_entry_end_hhmm_et"))} 入场，${inlineValue(get("orb_retest_force_close_hhmm_et"))} 强平；开盘区间 ${inlineValue(get("orb_retest_opening_range_minutes"))} 分钟。`
    );
  }
  if ((variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") && hasAny(["orb_retest_breakout_confirm_bars", "orb_retest_retest_tolerance_pct", "orb_retest_volume_ratio_min", "orb_retest_vwap_tolerance_pct", "orb_retest_max_chase_pct", "oa_orb_min_range_pct"])) {
    lines.push(
      `ORB 入场确认：突破确认 ${inlineValue(get("orb_retest_breakout_confirm_bars"))} 根，回踩容差 ${ratioPct(get("orb_retest_retest_tolerance_pct"), 2)}，量能 ${inlineValue(get("orb_retest_volume_ratio_min"))}x，VWAP 容差 ${ratioPct(get("orb_retest_vwap_tolerance_pct"), 2)}，最大追单 ${ratioPct(get("orb_retest_max_chase_pct"), 2)}${variant === "oa_orb_60m_0dte" ? `，最小区间 ${ratioPct(get("oa_orb_min_range_pct"), 2)}` : ""}。`
    );
  }
  if ((variant === "opening_orb_retest_pro" || variant === "oa_orb_60m_0dte") && hasAny(["orb_retest_take_profit_return", "orb_retest_hard_stop_loss_pct", "orb_retest_max_hold_minutes", "orb_retest_call_otm_steps", "orb_retest_put_otm_steps"])) {
    lines.push(
      `ORB 单腿风控：止盈 ${ratioPct(get("orb_retest_take_profit_return"))}，硬止损 ${lossThreshold(get("orb_retest_hard_stop_loss_pct"))}，最长持仓 ${inlineValue(get("orb_retest_max_hold_minutes"))} 分钟；Call/Put OTM ${inlineValue(get("orb_retest_call_otm_steps"))}/${inlineValue(get("orb_retest_put_otm_steps"))}。`
    );
  }

  const summary = candidate.validation?.summary || {};
  if (Object.keys(summary).length) {
    const totalClosed = candidateTotalClosedTrades(candidate);
    const noTradeWindows = candidateNoTradeWindows(candidate);
    const avgReturn = candidateAverageReturn(candidate);
    if (totalClosed <= 0 || avgReturn === null || avgReturn === undefined) {
      const reason = noTradeReasonLabel(summary.primary_no_trade_reason || candidate.validation?.blockers?.[0]);
      lines.push(`验证摘要：存在无交易窗口，主要原因 ${reason}；最大回撤 ${fmt(candidateWorstDrawdown(candidate))}，最长连亏 ${fmt(candidateMaxConsecutiveLosses(candidate), 0)}。`);
    } else {
      const partial = noTradeWindows.length ? `，其中 ${noTradeWindows.map((days) => `${days}天`).join("/")} 无交易` : "";
      lines.push(`验证摘要：多窗口平均资金效率 ${fmt(avgReturn)}%，总闭合 ${fmt(totalClosed, 0)} 笔${partial}；最大回撤 ${fmt(candidateWorstDrawdown(candidate))}，最长连亏 ${fmt(candidateMaxConsecutiveLosses(candidate), 0)}。`);
    }
  }
  if (candidate.validation?.blockers?.length) {
    lines.push(`未通过原因：${candidate.validation.blockers.join(" · ")}`);
  }
  return lines.length ? lines : ["本候选没有检测到会改变实盘草稿的关键参数。"];
}

function pipelineStatus(run?: LabRun | null, label?: string): string {
  const rows = run?.pipeline || [];
  const found = rows.find((x) => String(x.label || "") === label || String(x.stage || "") === label);
  return found?.status || "pending";
}

export default function AgentStrategyLabPage() {
  return <Suspense fallback={<PageShell><p role="status">正在读取策略中心…</p></PageShell>}><AgentStrategyLabContent /></Suspense>;
}

function AgentStrategyLabContent() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const searchKey = searchParams.toString();
  const appliedUrl = useRef<string | null>(null);
  const linkInFlight = useRef(true);
  const deferUrlWrite = useRef(false);
  const linkedCandidate = useRef("");
  const [linkRevision, setLinkRevision] = useState(0);
  const [activeView, setActiveView] = useState<LabView>("validation");
  const [instance, setInstance] = useState<LabInstance>("0dte");
  const [strategyVariant, setStrategyVariant] = useState<LabStrategyVariant>("morning_strangle");
  const [multiStrategyVariants, setMultiStrategyVariants] = useState(DEFAULT_MULTI_STRATEGY_VARIANTS_TEXT);
  const [candidateGenerator, setCandidateGenerator] = useState<CandidateGenerator>("deterministic");
  const [researchDimension, setResearchDimension] = useState<ResearchDimension>("risk_controls");
  const [candidateCount, setCandidateCount] = useState(3);
  const [selectedWindows, setSelectedWindows] = useState<number[]>([60, 120, 180]);
  const [status, setStatus] = useState<LabStatus | null>(null);
  const [run, setRun] = useState<LabRun | null>(null);
  const [runs, setRuns] = useState<LabRun[]>([]);
  const [selectedRecord, setSelectedRecord] = useState("latest");
  const [linkReady, setLinkReady] = useState(false);
  const linkedRun = useRef<{ instance: string; runId: string } | null>(null);
  const loadSequence = useRef(0);
  const [loading, setLoading] = useState(false);
  const [running, setRunning] = useState(false);
  const [paramsCollapsed, setParamsCollapsed] = useState(false);
  const [resultsFullscreen, setResultsFullscreen] = useState(false);
  const [labLogLines, setLabLogLines] = useState<string[]>([]);
  const labLogRef = useRef<HTMLDivElement | null>(null);
  const labLogKeyRef = useRef("");
  const [task, setTask] = useState<LabTask | null>(null);
  const [cacheLoading, setCacheLoading] = useState(false);
  const [cacheResults, setCacheResults] = useState<Array<Record<string, any>>>([]);
  const [approvingId, setApprovingId] = useState("");
  const [diffLoadingId, setDiffLoadingId] = useState("");
  const [revalidatingId, setRevalidatingId] = useState("");
  const [autoTuningId, setAutoTuningId] = useState("");
  const [realReplayId, setRealReplayId] = useState("");
  const [realReplayMode, setRealReplayMode] = useState<"coverage" | "dual_real" | "">("");
  const [realReplayByCandidate, setRealReplayByCandidate] = useState<Record<string, any>>({});
  const [shadowTrialId, setShadowTrialId] = useState("");
  const [shadowObservationId, setShadowObservationId] = useState("");
  const [diffPreview, setDiffPreview] = useState<DiffPreview | null>(null);
  const diffRunId = useRef("");
  const [selectedCandidateId, setSelectedCandidateId] = useState("");
  const [expandedValidationWindowKey, setExpandedValidationWindowKey] = useState("");
  const [candidateEdits, setCandidateEdits] = useState<Record<string, Record<string, any>>>({});
  const [candidateEdit, setCandidateEdit] = useState<CandidateEditState | null>(null);
  const [matrixSourceCandidateId, setMatrixSourceCandidateId] = useState("");
  const [matrixPresetId, setMatrixPresetId] = useState("gamma-pro-core");
  const [matrixSort, setMatrixSort] = useState<MatrixStudySort>("balanced");
  const [matrixMinClosedTrades, setMatrixMinClosedTrades] = useState(10);
  const [matrixGridDraft, setMatrixGridDraft] = useState<MatrixGridDraftRow[]>(() => matrixGridRowsFromGrid(MATRIX_PRESETS[2].grid));
  const [matrixAddAxisField, setMatrixAddAxisField] = useState("");
  const [matrixLoading, setMatrixLoading] = useState(false);
  const [matrixUseLlmInsight, setMatrixUseLlmInsight] = useState(false);
  const [matrixPromotingRank, setMatrixPromotingRank] = useState(0);
  const [matrixResult, setMatrixResult] = useState<MatrixStudyResult | null>(null);
  const [matrixSnapshots, setMatrixSnapshots] = useState<MatrixSnapshot[]>([]);
  const [matrixSnapshotsLoading, setMatrixSnapshotsLoading] = useState(false);
  const [selectedMatrixSnapshotId, setSelectedMatrixSnapshotId] = useState("");
  const [rollbackLoading, setRollbackLoading] = useState(false);
  const [switchLoading, setSwitchLoading] = useState(false);
  const [strategyConfigOverride, setStrategyConfigOverride] = useState<Record<string, boolean | number>>(PRO_PROTECTION_DEFAULTS);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  const { snapshot: workspaceSnapshot } = useOptionStrategySnapshot(instance);

  const latestRun = run || status?.last_run || null;
  const dataQuality = latestRun?.data_quality || status?.data_quality || null;
  const checks = dataQuality?.checks || [];
  const candidates = latestRun?.candidates || [];
  const candidateIds = candidates.map((candidate) => String(candidate.candidate_id || "")).filter(Boolean);
  const candidateIdsKey = candidateIds.join("|");
  const latestRunId = String(latestRun?.run_id || "");
  useEffect(() => {
    if (appliedUrl.current === searchKey) return;
    const initial = appliedUrl.current === null;
    appliedUrl.current = searchKey;
    deferUrlWrite.current = true;
    const params = new URLSearchParams(searchKey);
    const requested = readStrategyContext(params);
    setActiveView(readLabView(params));
    linkedCandidate.current = requested.candidateId || "";
    if (initial || requested.instance !== instance || (requested.runId && requested.runId !== latestRunId)) {
      ++loadSequence.current;
      linkInFlight.current = true;
      linkedRun.current = requested.runId ? { instance: requested.instance, runId: requested.runId } : null;
      setStatus(null); setRun(null); setRuns([]); setSelectedRecord("latest");
      setSelectedCandidateId(""); setDiffPreview(null); setCandidateEdit(null);
      setCandidateEdits({}); setRealReplayByCandidate({}); setMatrixResult(null); setMatrixSnapshots([]);
      setInstance(requested.instance);
      setLinkRevision(value => value + 1);
    } else {
      if (requested.candidateId && !candidateIds.includes(requested.candidateId)) {
        linkInFlight.current = true;
        setSelectedCandidateId(requested.candidateId);
        setDiffPreview(null);
        setCandidateEdit(null);
        setError("指定候选不属于当前研究记录，请从总览重新选择。");
      } else {
        linkInFlight.current = false;
        if (requested.candidateId) setSelectedCandidateId(requested.candidateId);
      }
    }
    setLinkReady(true);
    // URL changes initiate navigation; state changes write their own URL below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [searchKey]);

  useEffect(() => {
    if (deferUrlWrite.current) { deferUrlWrite.current = false; return; }
    if (!linkReady || linkInFlight.current || !status) return;
    if (selectedCandidateId && !candidateIds.includes(selectedCandidateId)) return;
    const requested = readStrategyContext(new URLSearchParams(searchKey));
    const context: StrategyContext = { instance, runId: latestRunId || undefined, candidateId: selectedCandidateId || undefined,
      experimentView: activeView === "approvals" || activeView === "journal" ? requested.experimentView : activeView };
    const href = strategyWorkspaceHref(sectionForLabView(activeView), context);
    const nextSearch = href.split("?")[1];
    linkedRun.current = latestRunId ? { instance, runId: latestRunId } : null;
    linkedCandidate.current = selectedCandidateId;
    if (window.location.search.slice(1) !== nextSearch) {
      appliedUrl.current = nextSearch;
      window.history.replaceState(null, "", href);
    }
  }, [activeView, instance, latestRunId, selectedCandidateId, linkReady, status, searchKey]);

  useEffect(() => {
    if (diffPreview && (diffRunId.current !== latestRunId || diffPreview.candidate_id !== selectedCandidateId)) setDiffPreview(null);
  }, [diffPreview, latestRunId, selectedCandidateId]);

  function navigateInstance(next: LabInstance) {
    router.push(strategyWorkspaceHref(sectionForLabView(activeView), switchStrategyInstance({ instance }, next)));
  }
  const currentConfig = dataQuality?.current_config || status?.data_quality?.current_config || {};
  const strategyConfig =
    instance === "stock_options_swing"
      ? currentConfig?.strategy && typeof currentConfig.strategy === "object"
        ? currentConfig.strategy
        : {}
      : currentConfig?.strategy_config && typeof currentConfig.strategy_config === "object"
        ? currentConfig.strategy_config
        : {};
  const proProtectionConfigSignature = JSON.stringify(
    Object.fromEntries(Object.keys(PRO_PROTECTION_DEFAULTS).map((key) => [key, strategyConfig?.[key]]))
  );
  const loadedProProtectionConfigSignature = useRef("");
  const cacheSymbol = String(currentConfig?.symbol || strategyConfig?.symbol || "QQQ.US").trim().toUpperCase() || "QQQ.US";
  const cacheKline = String(currentConfig?.kline || (instance === "stock_options_swing" ? "1d" : "1m")).trim() || "1m";
  const cacheSymbols =
    instance === "stock_options_swing"
      ? normalizeSymbols([currentConfig?.symbol || "QQQ.US", ...normalizeSymbols(currentConfig?.stock_pool || [])])
      : [cacheSymbol];
  const showProProtectionControls = instance === "0dte" && PRO_PROTECTION_STRATEGIES.has(strategyVariant);
  const auxiliaryCacheSymbols =
    instance === "stock_options_swing"
      ? normalizeSymbols(["QQQ.US", "SPY.US", ...normalizeSymbols(currentConfig?.stock_pool || [])])
      : normalizeSymbols([cacheSymbol, "VIX.US", "NVDA.US", "TSLA.US", "AAPL.US", "MSFT.US"]);
  const approvalHistory = status?.approval_history || (status?.last_approval ? [status.last_approval as LabApproval] : []);
  const legacyDeployment = status?.deployment || {};
  const canonicalRelease = workspaceSnapshot?.canonical?.current_release;
  const canonicalActivation = workspaceSnapshot?.canonical?.current_activation;
  // Keep the old Lab status shape for action controls while replacing its
  // version identities with the canonical snapshot relationships.
  const deployment = canonicalRelease ? {
    ...legacyDeployment,
    expected_release: {
      ...(legacyDeployment.expected_release || {}),
      ...canonicalRelease,
      release_id: canonicalRelease.legacy_release_id || canonicalRelease.release_id,
      config_hash: canonicalRelease.config_hash || canonicalRelease.version_config_hash,
      strategy_version_id: canonicalRelease.version_id,
    },
    runtime: canonicalActivation ? {
      ...(legacyDeployment.runtime || {}),
      strategy_release_release_id: canonicalActivation.legacy_release_id || canonicalActivation.release_id,
      strategy_release_config_hash: canonicalActivation.actual_config_hash,
      strategy_version_id: canonicalActivation.version_id,
      loaded_at: canonicalActivation.loaded_at,
    } : legacyDeployment.runtime,
    control: {
      ...(legacyDeployment.control || {}),
      strategy_version_id: workspaceSnapshot.canonical.current_version?.version_id || canonicalRelease.version_id,
      canonical_release_id: canonicalRelease.release_id,
      runtime_activation_id: canonicalActivation?.activation_id || legacyDeployment.control?.runtime_activation_id,
      version_loaded: workspaceSnapshot.canonical.deployment_status === "running_current" || legacyDeployment.control?.version_loaded,
    },
  } : legacyDeployment;
  const matrixSourceCandidate =
    candidates.find((candidate) => String(candidate.candidate_id || "") === matrixSourceCandidateId) || candidates[0] || null;
  const matrixSourceCandidateKey = String(matrixSourceCandidate?.candidate_id || "");
  const matrixSourceVariant = String(matrixSourceCandidate?.strategy_config?.strategy_variant || "") as LabStrategyVariant;
  const compatibleMatrixPresets = MATRIX_PRESETS.filter((preset) => preset.strategyVariant === matrixSourceVariant);
  const matrixPreset = compatibleMatrixPresets.find((preset) => preset.id === matrixPresetId) || compatibleMatrixPresets[0] || null;
  const matrixParameterOptions = matrixParameterOptionsFor(matrixSourceVariant);
  const matrixAvailableAxisOptions = matrixParameterOptions.filter((option) => !matrixGridDraft.some((row) => row.field === option.field));
  const matrixGridValidation = useMemo(() => validateMatrixGridDraft(matrixGridDraft), [matrixGridDraft]);
  const matrixRows = useMemo(() => {
    const raw = Array.isArray(matrixResult?.top) ? matrixResult.top : [];
    const filtered = raw.filter((row) => Number(row.closed_trades || 0) >= matrixMinClosedTrades);
    const rankingRows = filtered.length ? filtered : raw;
    return rankingRows
      .map((row) => ({ ...row, balanced_score: matrixBalancedScore(row) }))
      .sort((left, right) => {
        if (matrixSort === "win_rate") {
          return Number(right.win_rate_pct || 0) - Number(left.win_rate_pct || 0)
            || Number(right.closed_trades || 0) - Number(left.closed_trades || 0);
        }
        if (matrixSort === "realized_pnl") return Number(right.realized_pnl || 0) - Number(left.realized_pnl || 0);
        return Number(right.balanced_score || 0) - Number(left.balanced_score || 0);
      });
  }, [matrixMinClosedTrades, matrixResult?.top, matrixSort]);
  const selectedMatrixSnapshot = matrixSnapshots.find((item) => String(item.snapshot_id || "") === selectedMatrixSnapshotId) || null;
  const approvalForCandidate = useCallback(
    (candidateId: string, sameRunOnly = false): LabApproval | null => {
      const cid = String(candidateId || "");
      if (!cid) return null;
      const rows = approvalHistory.filter((item) => String(item.candidate_id || "") === cid);
      if (sameRunOnly) {
        return rows.find((item) => latestRunId && String(item.run_id || "") === latestRunId) || null;
      }
      return rows.find((item) => !latestRunId || String(item.run_id || "") !== latestRunId) || null;
    },
    [approvalHistory, latestRunId]
  );

  const openCandidateEdit = useCallback((candidate: LabCandidate) => {
    if (candidate.plan_origin) {
      setError("该候选来自统一配置草稿，请返回策略计划修改参数并重新提交。");
      return;
    }
    const cid = String(candidate.candidate_id || "");
    if (!cid) return;
    setSelectedCandidateId(cid);
    setCandidateEdit({
      candidateId: cid,
      patchText: shortJson(candidateEdits[cid] || normalizeEditablePatch(candidate)),
    });
  }, [candidateEdits]);

  const saveCandidateEdit = useCallback(() => {
    if (!candidateEdit?.candidateId) return;
    try {
      const patch = parseJsonObject(candidateEdit.patchText);
      setCandidateEdits((prev) => ({ ...prev, [candidateEdit.candidateId]: patch }));
      setCandidateEdit(null);
      setMessage("候选编辑已保存到本页；点击重新验证会使用编辑后的字段。");
      setError("");
    } catch (e: any) {
      setCandidateEdit((prev) => (prev ? { ...prev, error: e?.message || "JSON 格式不正确" } : prev));
    }
  }, [candidateEdit]);

  const strategyOptions = useMemo(
    () => (instance === "stock_options_swing" ? SWING_STRATEGY_OPTIONS : INTRADAY_STRATEGY_OPTIONS.filter(item => instance === "0dte" || item.value !== "oa_orb_credit_60m_0dte")),
    [instance]
  );
  const researchDimensionOptions = useMemo(
    () => researchDimensionOptionsFor(strategyVariant, instance),
    [instance, strategyVariant]
  );

  useEffect(() => {
    const valid = strategyOptions.some((item) => item.value === strategyVariant);
    if (!valid) setStrategyVariant(instance === "stock_options_swing" ? "swing_trend_call" : "morning_strangle");
  }, [instance, strategyOptions, strategyVariant]);

  useEffect(() => {
    const valid = researchDimensionOptions.some((item) => item.value === researchDimension);
    if (!valid) setResearchDimension(researchDimensionOptions[0]?.value || "risk_controls");
  }, [researchDimension, researchDimensionOptions]);

  useEffect(() => {
    if (instance !== "0dte" || loadedProProtectionConfigSignature.current === proProtectionConfigSignature) return;
    loadedProProtectionConfigSignature.current = proProtectionConfigSignature;
    setStrategyConfigOverride(
      Object.fromEntries(
        Object.entries(PRO_PROTECTION_DEFAULTS).map(([key, fallback]) => [key, typeof strategyConfig?.[key] === typeof fallback ? strategyConfig[key] : fallback])
      ) as Record<string, boolean | number>
    );
  }, [instance, proProtectionConfigSignature, strategyConfig]);

  const load = useCallback(async () => {
    if (!linkReady) return;
    const sequence = ++loadSequence.current;
    const target = linkedRun.current?.instance === instance ? linkedRun.current : null;
    setLoading(true);
    setError("");
    try {
      const [statusResp, runsResp, snapshotsResp, linkedResp] = await Promise.all([
        apiGet<LabStatus>(`/agent-strategy-lab/status?instance=${instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 20000 }),
        apiGet<{ ok?: boolean; items?: LabRun[] }>(`/agent-strategy-lab/runs?instance=${instance}&limit=10`, {
          cacheTtlMs: 0,
          retries: 0,
          timeoutMs: 20000,
        }),
        apiGet<{ ok?: boolean; items?: MatrixSnapshot[] }>(`/agent-strategy-lab/matrix/snapshots?instance=${instance}&limit=30`, {
          cacheTtlMs: 0,
          retries: 0,
          timeoutMs: 20000,
        }),
        target ? apiGet<{ run?: LabRun }>(`/agent-strategy-lab/runs/${encodeURIComponent(target.runId)}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 20000 }) : Promise.resolve(null),
      ]);
      if (sequence !== loadSequence.current) return;
      if (target && (!linkedResp?.run || linkedResp.run.instance !== instance)) throw new Error("指定候选不存在或实例不匹配，请返回策略计划重新提交。");
      const selected = linkedResp?.run || statusResp?.last_run || null;
      if (selected?.instance && selected.instance !== instance) throw new Error("研究记录实例不匹配。");
      const candidateId = linkedCandidate.current;
      if (candidateId && !(selected?.candidates || []).some(item => item.candidate_id === candidateId)) throw new Error("指定候选不属于此研究记录，请从总览重新选择。");
      setSelectedCandidateId(candidateId || String(selected?.candidates?.[0]?.candidate_id || ""));
      linkInFlight.current = false;
      setStatus(statusResp);
      setRun(selected);
      setRuns(linkedResp?.run ? [linkedResp.run, ...(runsResp?.items || []).filter(item => item.run_id !== linkedResp.run?.run_id)] : runsResp?.items || []);
      if (target && selected) {
        setSelectedRecord(`run:${selected.run_id}`);
        linkedRun.current = { instance, runId: String(selected.run_id || "") };
      }
      setMatrixSnapshots(snapshotsResp?.items || []);
    } catch (e: any) {
      if (sequence !== loadSequence.current) return;
      setError(e?.message || "加载失败");
    } finally {
      if (sequence === loadSequence.current) setLoading(false);
    }
  }, [instance, linkReady, linkRevision]);

  const refreshMatrixSnapshots = useCallback(async () => {
    setMatrixSnapshotsLoading(true);
    try {
      const resp = await apiGet<{ ok?: boolean; items?: MatrixSnapshot[] }>(`/agent-strategy-lab/matrix/snapshots?instance=${instance}&limit=30`, {
        cacheTtlMs: 0,
        retries: 0,
        timeoutMs: 20000,
      });
      setMatrixSnapshots(resp?.items || []);
    } catch (e: any) {
      setError(e?.message || "刷新矩阵快照失败");
    } finally {
      setMatrixSnapshotsLoading(false);
    }
  }, [instance]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (linkInFlight.current) return;
    if (!candidateIdsKey) {
      setSelectedCandidateId((prev) => (prev ? "" : prev));
      return;
    }
    const ids = candidateIdsKey.split("|");
    if (!selectedCandidateId || !ids.includes(selectedCandidateId)) setSelectedCandidateId(ids[0] || "");
  }, [candidateIdsKey, selectedCandidateId]);

  useEffect(() => {
    if (!candidateIdsKey) {
      setMatrixSourceCandidateId((prev) => (prev ? "" : prev));
      setMatrixResult(null);
      return;
    }
    const ids = candidateIdsKey.split("|");
    if (!matrixSourceCandidateId || !ids.includes(matrixSourceCandidateId)) setMatrixSourceCandidateId(ids[0] || "");
  }, [candidateIdsKey, matrixSourceCandidateId]);

  useEffect(() => {
    const ids = matrixSnapshots.map((item) => String(item.snapshot_id || "")).filter(Boolean);
    if (!ids.length) {
      setSelectedMatrixSnapshotId("");
      return;
    }
    if (!selectedMatrixSnapshotId || !ids.includes(selectedMatrixSnapshotId)) setSelectedMatrixSnapshotId(ids[0]);
  }, [matrixSnapshots, selectedMatrixSnapshotId]);

  useEffect(() => {
    const source = candidates.find((candidate) => String(candidate.candidate_id || "") === matrixSourceCandidateId) || candidates[0];
    const variant = String(source?.strategy_config?.strategy_variant || "");
    const preset = MATRIX_PRESETS.find((item) => item.strategyVariant === variant);
    if (preset && preset.id !== matrixPresetId) setMatrixPresetId(preset.id);
  }, [candidates, matrixPresetId, matrixSourceCandidateId]);

  useEffect(() => {
    setMatrixGridDraft(matrixPreset ? matrixGridRowsFromGrid(matrixPreset.grid) : []);
    setMatrixAddAxisField("");
    setMatrixResult(null);
  }, [matrixPreset?.id, matrixSourceCandidateKey]);

  useEffect(() => {
    if (matrixSourceVariant !== "gamma_pro") return;
    setMatrixGridDraft((previous) => previous.map((row) => {
      const replacement = MATRIX_LEGACY_FIELD_ALIASES[row.field];
      return replacement ? { ...row, field: replacement } : row;
    }));
  }, [matrixSourceVariant]);

  useEffect(() => {
    if (!task?.task_id || !["queued", "running"].includes(String(task.status || ""))) return;
    let cancelled = false;
    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const resp = await apiGet<{ ok?: boolean; task?: LabTask }>(`/agent-strategy-lab/tasks/${task.task_id}`, {
            cacheTtlMs: 0,
            retries: 0,
            timeoutMs: 20000,
          });
          if (cancelled || !resp?.task) return;
          setTask(resp.task);
          if (resp.task.status === "completed") {
            if (resp.task.run) {
              if (resp.task.run.instance && resp.task.run.instance !== instance) throw new Error("任务返回的研究记录实例不匹配。");
              const completed = selectionForCompletedRun(resp.task.run, { runId: linkedRun.current?.runId, candidateId: linkedCandidate.current });
              // Set the refresh target before load() captures it; the new task must not reopen an older run.
              linkedRun.current = completed.runId ? { instance, runId: completed.runId } : null;
              linkedCandidate.current = completed.candidateId;
              setRun(resp.task.run);
              setSelectedCandidateId(completed.candidateId);
              setSelectedRecord(completed.runId ? `run:${completed.runId}` : "latest");
              setDiffPreview(null);
              if (resp.task.matrix_result) {
                setMatrixResult(resp.task.matrix_result);
                setMatrixLoading(false);
              }
              setRunning(false);
              setAutoTuningId("");
              await load();
              setMessage(resp.task.run.auto_tune ? "一键调参完成：已按多窗口验证结果选择组合并生成新候选。请先查看验证闸门，再决定是否进入真实回放。" : "Lab 后台任务完成，候选参数和验证结果已生成。");
              return;
            }
            if (resp.task.matrix_result) {
              setMatrixResult(resp.task.matrix_result);
              setMatrixLoading(false);
              await load();
              setMessage(resp.task.matrix_result.cache_hit ? "已复用相同数据和参数的矩阵缓存。" : "参数矩阵研究完成：已完成粗筛与复验，可查看排名和研究摘要。");
              return;
            }
            if (resp.task.run) setRun(resp.task.run);
            setRunning(false);
            setMessage("Lab 后台任务完成，候选参数和验证结果已生成。");
            await load();
          } else if (resp.task.status === "failed") {
            setRunning(false);
            setMatrixLoading(false);
            setAutoTuningId("");
            setError(resp.task.error || "Lab 后台任务失败");
          }
        } catch (e: any) {
          if (!cancelled) setError(e?.message || "查询 Lab 任务失败");
        }
      })();
    }, 2500);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [instance, load, task?.status, task?.task_id]);

  const createRun = useCallback(async () => {
    setRunning(true);
    setTask(null);
    setDiffPreview(null);
    setCandidateEdit(null);
    setCandidateEdits({});
    setError("");
    setMessage("");
    try {
      const resp = await apiPost<{ ok?: boolean; async_run?: boolean; task?: LabTask }>(
        "/agent-strategy-lab/tasks",
        {
          instance,
          strategy_variant: strategyVariant,
          candidate_generator: candidateGenerator,
          research_dimension: researchDimension,
          multi_strategy_variants: strategyVariant === "multi_strategy" ? multiStrategyVariants : undefined,
          strategy_config_override: showProProtectionControls ? strategyConfigOverride : undefined,
          validation_windows_days: selectedWindows.length ? selectedWindows : [60],
          max_candidates: candidateCount,
          kline: cacheKline,
          use_server_kline_cache: true,
          rth_only: true,
        },
        { timeoutMs: 30000, retries: 0 }
      );
      if (!resp?.task?.task_id) throw new Error("Lab task 没有返回 task_id");
      setTask(resp.task);
      setMessage("Lab 后台任务已创建，页面会自动刷新进度。");
    } catch (e: any) {
      setRunning(false);
      setError(e?.message || "运行 Lab 失败");
    }
  }, [cacheKline, candidateCount, candidateGenerator, instance, multiStrategyVariants, researchDimension, selectedWindows, showProProtectionControls, strategyConfigOverride, strategyVariant]);

  const toggleWindow = useCallback((days: number) => {
    setSelectedWindows((prev) => {
      const has = prev.includes(days);
      const next = has ? prev.filter((x) => x !== days) : [...prev, days];
      return next.length ? next.sort((a, b) => a - b) : [days];
    });
  }, []);

  const downloadMissingKlineCache = useCallback(async () => {
    setCacheLoading(true);
    setError("");
    setMessage("");
    setCacheResults([]);
    const rows: Array<Record<string, any>> = [];
    try {
      const windows = instance === "stock_options_swing" ? Array.from(new Set([...VALIDATION_WINDOWS_DAYS, 260])) : VALIDATION_WINDOWS_DAYS;
      for (const symbol of cacheSymbols) {
        for (const days of windows) {
          try {
            const resp = await apiPost<Record<string, any>>(
              "/backtest/kline-cache/fetch",
              {
                symbol,
                periods: 0,
                days,
                kline: instance === "stock_options_swing" ? "1d" : cacheKline,
                // A manual QQQ 0DTE refill must advance the shared 1m cache, not silently reuse an older window.
                force_refresh: instance === "0dte" && cacheKline === "1m",
                source: "auto",
              },
              { timeoutMs: 600000, retries: 0 }
            );
            rows.push({ symbol, days, ...resp });
          } catch (e: any) {
            rows.push({ symbol, days, ok: false, error: e?.message || "下载失败" });
          }
          setCacheResults([...rows]);
        }
      }
      const totalBars = rows.reduce((sum, row) => sum + Number(row.bar_count || 0), 0);
      const failed = rows.filter((row) => row.ok === false).length;
      setMessage(
        instance === "stock_options_swing"
          ? `股票池K线缓存检查完成：${cacheSymbols.length} 个股票 × ${windows.length} 个窗口，共 ${fmt(totalBars, 0)} 根${failed ? `，失败 ${failed} 项` : ""}。`
          : `K线缓存检查完成：${cacheSymbol} ${cacheKline}，${rows.length} 个窗口，共 ${fmt(totalBars, 0)} 根。`
      );
      await load();
    } catch (e: any) {
      setError(e?.message || "下载K线缓存失败");
      if (rows.length) setCacheResults(rows);
    } finally {
      setCacheLoading(false);
    }
  }, [cacheKline, cacheSymbol, cacheSymbols, instance, load]);

  const downloadAuxiliaryKlineCache = useCallback(async () => {
    setCacheLoading(true);
    setError("");
    setMessage("");
    setCacheResults([]);
    const rows: Array<Record<string, any>> = [];
    try {
      const windows = instance === "stock_options_swing" ? [260] : [60, 120, 180];
      const kline = instance === "stock_options_swing" ? "1d" : cacheKline;
      for (const symbol of auxiliaryCacheSymbols) {
        for (const days of windows) {
          try {
            const resp = await apiPost<Record<string, any>>(
              "/backtest/kline-cache/fetch",
              {
                symbol,
                periods: 0,
                days,
                kline,
                force_refresh: false,
                source: "auto",
              },
              { timeoutMs: 600000, retries: 0 }
            );
            rows.push({ symbol, days, auxiliary: true, ...resp });
          } catch (e: any) {
            rows.push({ symbol, days, auxiliary: true, ok: false, error: e?.message || "辅助缓存下载失败" });
          }
          setCacheResults([...rows]);
        }
      }
      const totalBars = rows.reduce((sum, row) => sum + Number(row.bar_count || 0), 0);
      const failed = rows.filter((row) => row.ok === false).length;
      setMessage(`辅助数据缓存检查完成：${auxiliaryCacheSymbols.length} 个标的 × ${windows.length} 个窗口，共 ${fmt(totalBars, 0)} 根${failed ? `，失败 ${failed} 项` : ""}。`);
      await load();
    } catch (e: any) {
      setError(e?.message || "辅助数据缓存下载失败");
      if (rows.length) setCacheResults(rows);
    } finally {
      setCacheLoading(false);
    }
  }, [auxiliaryCacheSymbols, cacheKline, instance, load]);

  const approve = useCallback(
    async (candidateId: string, force = false) => {
      if (!latestRun?.run_id || !candidateId) return;
      setApprovingId(candidateId);
      setError("");
      setMessage("");
      try {
        await apiPost(`/agent-strategy-lab/runs/${latestRun.run_id}/approve`, {
          candidate_id: candidateId,
          force,
        });
        setDiffPreview(null);
        setActiveView("approvals");
        setMessage("候选已批准并记录发布版本。请在本工作区核对受控加载条件、Worker 实际版本与运行风险。");
        await load();
      } catch (e: any) {
        setError(e?.message || "审批写入失败");
      } finally {
        setApprovingId("");
      }
    },
    [latestRun?.run_id, load]
  );

  const previewDiff = useCallback(
    async (candidateId: string, force = false) => {
      if (!latestRun?.run_id || !candidateId) return;
      setDiffLoadingId(candidateId);
      setError("");
      setMessage("");
      try {
        const resp = await apiGet<DiffPreview>(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(candidateId)}/diff`,
          { cacheTtlMs: 0, retries: 0, timeoutMs: 20000 }
        );
        diffRunId.current = String(latestRun.run_id);
        setDiffPreview({ ...resp, force });
        setSelectedCandidateId(candidateId);
        setActiveView("approvals");
      } catch (e: any) {
        setError(e?.message || "读取审批差异失败");
      } finally {
        setDiffLoadingId("");
      }
    },
    [latestRun?.run_id]
  );

  const revalidateCandidate = useCallback(
    async (candidateId: string) => {
      if (!latestRun?.run_id || !candidateId) return;
      const editedPatch = candidateEdits[candidateId];
      setRunning(true);
      setRevalidatingId(candidateId);
      setTask(null);
      setDiffPreview(null);
      setCandidateEdit(null);
      setError("");
      setMessage("");
      try {
        const resp = await apiPost<{ ok?: boolean; async_run?: boolean; task?: LabTask }>(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(candidateId)}/revalidate`,
          {
            instance,
            validation_windows_days: selectedWindows.length ? selectedWindows : [60, 120, 180],
            kline: "1m",
            use_server_kline_cache: true,
            rth_only: true,
            ...(editedPatch ? { edited_strategy_config_patch: editedPatch } : {}),
          },
          { timeoutMs: 30000, retries: 0 }
        );
        if (!resp?.task?.task_id) throw new Error("重新验证任务没有返回 task_id");
        setTask(resp.task);
        setMessage(editedPatch ? "已创建候选重新验证任务：使用编辑后的字段重新跑回测。" : "已创建候选重新验证任务：复用该候选原始参数，只重新跑回测。");
      } catch (e: any) {
        setRunning(false);
        setError(e?.message || "重新验证候选失败");
      } finally {
        setRevalidatingId("");
      }
    },
    [candidateEdits, instance, latestRun?.run_id, selectedWindows]
  );

  const autoTuneCandidate = useCallback(
    async (candidateId: string) => {
      if (!latestRun?.run_id || !candidateId || instance !== "0dte") return;
      setRunning(true);
      setAutoTuningId(candidateId);
      setTask(null);
      setDiffPreview(null);
      setError("");
      setMessage("");
      try {
        const resp = await apiPost<{ ok?: boolean; async_run?: boolean; task?: LabTask }>(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(candidateId)}/auto-tune`,
          {
            instance: "0dte",
            validation_windows_days: selectedWindows.length ? selectedWindows : [60, 120, 180],
            kline: "1m",
            use_server_kline_cache: true,
            rth_only: true,
            top_k: 8,
          },
          { timeoutMs: 30000, retries: 0 },
        );
        if (!resp?.task?.task_id) throw new Error("一键调参任务没有返回 task_id");
        setTask(resp.task);
        setMessage("一键调参已开始：系统会先批量筛选，再对候选逐一做多窗口验证和成本压力测试，并参考交易复盘约束。不会发布配置或下单。 ");
      } catch (e: any) {
        setRunning(false);
        setAutoTuningId("");
        setError(e?.message || "一键调参失败");
      }
    },
    [instance, latestRun?.run_id, selectedWindows],
  );

  const runMatrixStudy = useCallback(async () => {
    if (instance !== "0dte" || !matrixSourceCandidate || !matrixPreset) return;
    const gridValidation = matrixGridValidation;
    if (!gridValidation.ok) {
      setError(gridValidation.error);
      return;
    }
    const baseConfig = matrixSourceCandidate.strategy_config;
    if (!baseConfig || typeof baseConfig !== "object") {
      setError("所选候选没有可用于矩阵研究的策略参数。");
      return;
    }
    setMatrixLoading(true);
    setMatrixResult(null);
    setError("");
    setMessage("");
    try {
      const result = await apiPost<{ ok?: boolean; async_run?: boolean; task?: LabTask }>(
        "/agent-strategy-lab/matrix/tasks",
        {
          symbol: String(baseConfig.symbol || cacheSymbol || "QQQ.US"),
          instance: "0dte",
          screen_days: 60,
          full_days: Math.max(120, ...selectedWindows),
          kline: "1m",
          use_server_kline_cache: true,
          rth_only: true,
          strategy_config: baseConfig,
          grid: gridValidation.grid,
          top_k: 5,
          generate_llm_insight: matrixUseLlmInsight,
          snapshot_context: {
            source_run_id: latestRun?.run_id || "",
            source_candidate_id: matrixSourceCandidateKey,
            source_candidate_title: matrixSourceCandidate?.title || matrixSourceCandidateKey,
            preset_id: matrixPreset.id,
            preset_title: matrixPreset.title,
            sort_mode: matrixSort,
            min_closed_trades: matrixMinClosedTrades,
            validation_windows_days: selectedWindows,
          },
        },
        { timeoutMs: 30000, retries: 0 }
      );
      if (!result?.task?.task_id) throw new Error("参数矩阵任务没有返回 task_id");
      setTask(result.task);
      setMessage("参数矩阵已转入后台：先进行 60 天粗筛，再对前 5 组进行长窗口复验。可离开当前页面，任务会持续执行。");
      /*
      setMatrixResult(result);
      setMessage(`参数矩阵研究完成：已跑 ${fmt(result.combinations_run, 0)} 组样本内组合。请先复验，再进行真实行情回放。`);
      */
    } catch (e: any) {
      setError(e?.message || "参数矩阵研究失败");
    } finally {
      // The task poller clears this after the background computation finishes.
    }
  }, [cacheSymbol, instance, latestRun?.run_id, matrixGridValidation, matrixMinClosedTrades, matrixPreset, matrixSort, matrixSourceCandidate, matrixSourceCandidateKey, matrixUseLlmInsight, selectedWindows]);

  const restoreMatrixSnapshot = useCallback((snapshot: MatrixSnapshot) => {
    const request = snapshot.request;
    if (!request?.grid || !Object.keys(request.grid).length) {
      setError("该矩阵快照没有可恢复的参数轴。");
      return;
    }
    const context = request.snapshot_context || {};
    setMatrixGridDraft(matrixGridRowsFromGrid(request.grid));
    setMatrixSort(context.sort_mode === "win_rate" || context.sort_mode === "realized_pnl" ? context.sort_mode : "balanced");
    setMatrixMinClosedTrades(Math.max(1, Math.min(100, Number(context.min_closed_trades || 10))));
    setMatrixResult(snapshot.result || null);
    setSelectedMatrixSnapshotId(String(snapshot.snapshot_id || ""));
    setError("");
    setMessage("已恢复该历史研究的参数轴、排序方式和最低平仓笔数；尚未修改实盘策略配置。");
  }, []);

  const rerunMatrixSnapshot = useCallback(async (snapshot: MatrixSnapshot) => {
    const request = snapshot.request;
    if (!request?.strategy_config || !request?.grid || !Object.keys(request.grid).length) {
      setError("该矩阵快照缺少策略配置或参数轴，无法重新运行。");
      return;
    }
    setMatrixLoading(true);
    setTask(null);
    setError("");
    setMessage("");
    try {
      const result = await apiPost<{ ok?: boolean; async_run?: boolean; task?: LabTask }>(
        "/agent-strategy-lab/matrix/tasks",
        {
          ...request,
          snapshot_context: {
            ...(request.snapshot_context || {}),
            rerun_of_snapshot_id: snapshot.snapshot_id || "",
          },
        },
        { timeoutMs: 30000, retries: 0 }
      );
      if (!result?.task?.task_id) throw new Error("矩阵快照重新运行未返回 task_id");
      setTask(result.task);
      setSelectedMatrixSnapshotId(String(snapshot.snapshot_id || ""));
      setMessage("已基于该矩阵快照重新运行：会使用当前 K 线重新计算，并在完成后新增一条历史快照。");
    } catch (e: any) {
      setMatrixLoading(false);
      setError(e?.message || "矩阵快照重新运行失败");
    }
  }, []);

  const promoteMatrixSnapshotRow = useCallback(
    async (snapshot: MatrixSnapshot, row: MatrixStudyRow, rank: number) => {
      const sourceRunId = String(snapshot.source?.run_id || snapshot.request?.snapshot_context?.source_run_id || "");
      const sourceCandidateId = String(snapshot.source?.candidate_id || snapshot.request?.snapshot_context?.source_candidate_id || "");
      if (!sourceRunId || !sourceCandidateId || !row.strategy_config) {
        setError("该矩阵快照缺少来源候选或策略配置，无法生成候选草稿。");
        return;
      }
      const context = snapshot.request?.snapshot_context || {};
      const snapshotWindows = Array.isArray(context.validation_windows_days)
        ? context.validation_windows_days.map((value: any) => Number(value)).filter((value: number) => Number.isFinite(value) && value > 0)
        : [];
      setRunning(true);
      setMatrixPromotingRank(rank);
      setTask(null);
      setError("");
      setMessage("");
      try {
        const resp = await apiPost<{ ok?: boolean; task?: LabTask }>(
          `/agent-strategy-lab/runs/${encodeURIComponent(sourceRunId)}/candidates/${encodeURIComponent(sourceCandidateId)}/revalidate`,
          {
            instance: "0dte",
            validation_windows_days: snapshotWindows.length ? snapshotWindows : (selectedWindows.length ? selectedWindows : [60, 120, 180]),
            kline: snapshot.request?.kline || "1m",
            use_server_kline_cache: snapshot.request?.use_server_kline_cache !== false,
            rth_only: snapshot.request?.rth_only !== false,
            edited_strategy_config_patch: row.strategy_config,
            matrix_research: {
              source: "agent_strategy_lab_matrix_snapshot",
              snapshot_id: snapshot.snapshot_id || "",
              source_snapshot_created_at: snapshot.created_at || "",
              preset_id: snapshot.source?.preset_id || context.preset_id || "",
              preset_title: snapshot.source?.preset_title || context.preset_title || "",
              rank,
              score: matrixBalancedScore(row),
              grid_params: row.grid_params || {},
              sample_days: snapshot.result?.days || snapshot.request?.full_days || 0,
              combinations_run: snapshot.result?.combinations_run || 0,
              sort_mode: context.sort_mode || "balanced",
              min_closed_trades: context.min_closed_trades || 10,
            },
          },
          { timeoutMs: 30000, retries: 0 }
        );
        if (!resp?.task?.task_id) throw new Error("候选草稿任务没有返回 task_id");
        setTask(resp.task);
        setActiveView("validation");
        setMessage("已从历史矩阵快照创建候选草稿并开始重新验证；该操作不会发布实盘配置或启动 Worker。");
      } catch (e: any) {
        setRunning(false);
        setError(e?.message || "从矩阵快照生成候选草稿失败");
      } finally {
        setMatrixPromotingRank(0);
      }
    },
    [selectedWindows]
  );

  const promoteMatrixRow = useCallback(
    async (row: MatrixStudyRow, rank: number) => {
      if (!latestRun?.run_id || !matrixSourceCandidateKey || !row.strategy_config) return;
      setRunning(true);
      setMatrixPromotingRank(rank);
      setTask(null);
      setError("");
      setMessage("");
      try {
        const resp = await apiPost<{ ok?: boolean; task?: LabTask }>(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(matrixSourceCandidateKey)}/revalidate`,
          {
            instance: "0dte",
            validation_windows_days: selectedWindows.length ? selectedWindows : [60, 120, 180],
            kline: "1m",
            use_server_kline_cache: true,
            rth_only: true,
            edited_strategy_config_patch: row.strategy_config,
            matrix_research: {
              source: "agent_strategy_lab_matrix_mvp",
              preset_id: matrixPreset?.id || "",
              preset_title: matrixPreset?.title || "",
              rank,
              score: matrixBalancedScore(row),
              grid_params: row.grid_params || {},
              sample_days: matrixResult?.days || Math.max(60, ...selectedWindows),
              combinations_run: matrixResult?.combinations_run || 0,
              sort_mode: matrixSort,
              min_closed_trades: matrixMinClosedTrades,
            },
          },
          { timeoutMs: 30000, retries: 0 }
        );
        if (!resp?.task?.task_id) throw new Error("候选草稿任务没有返回 task_id");
        setTask(resp.task);
        setActiveView("validation");
        setMessage("已从矩阵结果创建候选草稿并开始重新验证；尚未发布到实盘配置。完成后请进行真实行情回放。 ");
      } catch (e: any) {
        setRunning(false);
        setError(e?.message || "生成候选草稿失败");
      } finally {
        setMatrixPromotingRank(0);
      }
    },
    [latestRun?.run_id, matrixMinClosedTrades, matrixPreset, matrixResult?.combinations_run, matrixResult?.days, matrixSort, matrixSourceCandidateKey, selectedWindows]
  );

  const runRealOptionReplay = useCallback(
    async (candidateId: string, dualReal = false) => {
      if (!latestRun?.run_id || !candidateId) return;
      setRealReplayId(candidateId);
      setRealReplayMode(dualReal ? "dual_real" : "coverage");
      setError("");
      setMessage("");
      try {
        const result = await apiPost<any>(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(candidateId)}/real-option-replay`,
          dualReal ? { drive_mode: "dual_real" } : {},
          { timeoutMs: 120000, retries: 0 },
        );
        setRealReplayByCandidate((current) => ({ ...current, [candidateId]: result }));
        setMessage(dualReal ? "双真实行情回测完成。真实期权分钟价已参与止盈、止损和浮盈回撤判断。" : "真实覆盖期验证完成。只统计真实期权分钟数据覆盖日期内的信号，未使用理论价格回退。");
      } catch (err: any) {
        setError(String(err?.message || err || "真实期权价格回放失败"));
      } finally {
        setRealReplayId("");
        setRealReplayMode("");
      }
    },
    [latestRun?.run_id],
  );

  const runShadowTrial = useCallback(
    async (candidateId: string) => {
      if (!latestRun?.run_id || !candidateId) return;
      setShadowTrialId(candidateId);
      setError("");
      setMessage("");
      try {
        await apiPost(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(candidateId)}/shadow-trial`,
          {},
          { timeoutMs: 120000, retries: 0 },
        );
        setMessage("只读影子评估完成：已按真实标的与期权分钟数据重放，不写入实盘配置、不启动 Worker、不会发送订单。");
        await load();
      } catch (err: any) {
        setError(String(err?.message || err || "只读影子评估失败"));
      } finally {
        setShadowTrialId("");
      }
    },
    [latestRun?.run_id, load],
  );

  const armShadowObservation = useCallback(
    async (candidateId: string) => {
      if (!latestRun?.run_id || !candidateId) return;
      setShadowObservationId(candidateId);
      setError("");
      setMessage("");
      try {
        await apiPost(
          `/agent-strategy-lab/runs/${encodeURIComponent(latestRun.run_id)}/candidates/${encodeURIComponent(candidateId)}/shadow-observation`,
          {},
          { timeoutMs: 20000, retries: 0 },
        );
        setActiveView("approvals");
        setMessage("已设为连续影子观察候选。活跃策略配置没有变化；已运行的 Worker 会在下一轮读取后开始记录候选信号，不会发送订单。");
        await load();
      } catch (err: any) {
        setError(String(err?.message || err || "启动连续影子观察失败"));
      } finally {
        setShadowObservationId("");
      }
    },
    [latestRun?.run_id, load],
  );

  const rollbackLastApproval = useCallback(async () => {
    const latestApproval = approvalHistory[0];
    if (!latestApproval?.approval_id) return;
    setRollbackLoading(true);
    setError("");
    setMessage("");
    try {
      await apiPost("/agent-strategy-lab/approvals/rollback", {
        instance,
        approval_id: latestApproval.approval_id,
      });
      setMessage("已回滚到上一次策略发布前配置；不会启动 Worker、不会下单。已运行的 Worker 仍需由你手动重启后才会读取回滚版本。");
      await load();
    } catch (e: any) {
      setError(e?.message || "回滚审批失败");
    } finally {
      setRollbackLoading(false);
    }
  }, [approvalHistory, instance, load]);

  const requestControlledSwitch = useCallback(async () => {
    setSwitchLoading(true);
    setError("");
    setMessage("");
    try {
      await apiPost(
        "/agent-strategy-lab/deployment-control/switch",
        { instance, position_policy: "preserve_owned_positions" },
        { timeoutMs: 20000, retries: 0 },
      );
      setMessage("受控切换请求已提交。Worker 会在安全点核对持仓归属并加载已发布版本。");
      await load();
    } catch (e: any) {
      setError(e?.message || "提交受控切换失败");
    } finally {
      setSwitchLoading(false);
    }
  }, [instance, load]);

  const summaryCards = useMemo(() => {
    const s = dataQuality?.summary || {};
    return [
      { label: "数据状态", value: dataQuality?.ok ? "可研究" : "需检查", tone: dataQuality?.ok ? "ok" : "warn" },
      { label: "检查项", value: `${fmt(s.checks_total, 0)} 项`, tone: "info" },
      { label: "警告", value: fmt(s.warnings, 0), tone: Number(s.warnings || 0) ? "warn" : "ok" },
      { label: "最新日志", value: s.latest_decision_age_minutes == null ? "-" : `${fmt(s.latest_decision_age_minutes)} 分钟前`, tone: "info" },
    ];
  }, [dataQuality]);

  const activeStrategy = STRATEGY_OPTIONS.find((x) => x.value === strategyVariant);
  const activeGenerator = GENERATOR_OPTIONS.find((x) => x.value === candidateGenerator);
  const activeResearchDimension = researchDimensionDisplay(researchDimension, instance, strategyVariant);
  const passedCount = candidates.filter((candidate) => Boolean(candidate.validation?.passed)).length;
  const blockedCount = Math.max(0, candidates.length - passedCount);
  const diffCandidate = diffPreview
    ? candidates.find((candidate) => String(candidate.candidate_id || "") === String(diffPreview.candidate_id || ""))
    : undefined;
  const selectedCandidate =
    candidates.find((candidate) => String(candidate.candidate_id || "") === selectedCandidateId) || (linkInFlight.current ? null : candidates[0]) || null;
  const selectedCandidateKey = String(selectedCandidate?.candidate_id || "");
  const selectedReplay = selectedCandidateKey ? realReplayByCandidate[selectedCandidateKey] : null;
  const latestApproval = approvalHistory[0] || null;
  const selectedApproval = selectedRecord.startsWith("approval:")
    ? approvalHistory.find((item) => `approval:${item.approval_id}` === selectedRecord) || latestApproval
    : latestApproval;
  const selectedApprovalSnapshotRows = approvalSnapshotRows(selectedApproval);
  const selectedApprovalPatchRows = approvalPatchRows(selectedApproval);
  const selectedApprovalValidation = selectedApproval?.validation_summary || {};
  const currentRunApproval = approvalHistory.find((item) => latestRunId && String(item.run_id || "") === latestRunId) || null;
  const progressPct = Math.max(0, Math.min(100, Number(task?.progress_pct || 0)));
  const selectedWindowsLabel = selectedWindows.join(" / ");

  useEffect(() => {
    const events = Array.isArray(task?.events) ? task.events : [];
    const key = [task?.task_id, task?.status, task?.progress_pct, task?.progress_stage, task?.progress_text, latestRunId, message, error].join("|");
    if (key === labLogKeyRef.current) return;
    labLogKeyRef.current = key;
    const stamp = new Date().toLocaleTimeString("zh-CN", { hour12: false });
    const eventText = events.length ? String(events[events.length - 1]?.text || events[events.length - 1]?.stage || "") : "";
    const line = error
      ? `${stamp} · 任务异常：${error}`
      : eventText
        ? `${stamp} · ${eventText}`
        : running
          ? `${stamp} · Strategy Lab 运行中：${task?.progress_text || task?.progress_stage || "等待任务进度"}`
          : latestRun
            ? `${stamp} · 最近运行：${statusLabel(latestRun.status)} · ${candidates.length} 个候选`
            : `${stamp} · 已载入研究配置：${strategyVariant}`;
    setLabLogLines((prev) => [...prev.slice(-39), line]);
  }, [candidates.length, error, latestRun, latestRunId, message, running, strategyVariant, task]);

  useEffect(() => {
    const node = labLogRef.current;
    if (node) node.scrollTo({ top: node.scrollHeight, behavior: "smooth" });
  }, [labLogLines.length]);

  useEffect(() => {
    if (!resultsFullscreen) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setResultsFullscreen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [resultsFullscreen]);

  const selectRecord = useCallback(
    (value: string) => {
      setSelectedRecord(value);
      if (value.startsWith("run:")) {
        const runId = value.slice("run:".length);
        const found = runs.find((item) => String(item.run_id || "") === runId);
        if (found) { setRun(found); setSelectedCandidateId(String(found.candidates?.[0]?.candidate_id || "")); linkedCandidate.current = ""; }
      } else if (value === "latest") { setRun(status?.last_run || null); setSelectedCandidateId(String(status?.last_run?.candidates?.[0]?.candidate_id || "")); linkedCandidate.current = ""; }
    },
    [runs, status?.last_run]
  );

  const workspaceContext: StrategyContext = linkInFlight.current ? readStrategyContext(searchParams) : { instance, runId: latestRunId || undefined, candidateId: selectedCandidateKey || undefined, experimentView: activeView === "approvals" || activeView === "journal" ? readStrategyContext(searchParams).experimentView : activeView };
  const experimentWorkspace = activeView !== "approvals" && activeView !== "journal";

  return (
    <PageShell>
      <OptionStrategyWorkspace section={sectionForLabView(activeView)} context={workspaceContext} candidate={selectedCandidate ? { validation: selectedCandidate.validation, pending: latestRun?.status === "pending_validation" && selectedCandidate.validation?.passed !== true } : undefined} />
      {candidates.some(candidate => candidate.plan_origin) && <div className="panel text-sm text-cyan-200">当前候选来自计划参数草稿。请先验证候选，再到“发布与运行”核对审批结果与加载状态。<a className="ml-2 underline" href={strategyWorkspaceHref("plan", workspaceContext)}>返回计划与参数</a></div>}
      <div className="workspace-control-strip" aria-label="实验工作区控制">
        {experimentWorkspace && <button type="button" className="btn-secondary h-9 px-3 text-xs" onClick={() => setParamsCollapsed((value) => !value)} title={paramsCollapsed ? "展开参数栏" : "折叠参数栏"}>
          {paramsCollapsed ? <PanelLeftOpen size={15} aria-hidden /> : <PanelLeftClose size={15} aria-hidden />}
          {paramsCollapsed ? "展开参数" : "折叠参数"}
        </button>}
        <button type="button" className="btn-secondary h-9 px-3 text-xs" onClick={() => setResultsFullscreen((value) => !value)} title={resultsFullscreen ? "退出结果全屏" : "结果区全屏"}>
          {resultsFullscreen ? <Minimize2 size={15} aria-hidden /> : <Maximize2 size={15} aria-hidden />}
          {resultsFullscreen ? "退出全屏" : "结果全屏"}
        </button>
      </div>
      <div className="space-y-4">
        <div className="page-header items-start">
          <div>
            <h1 className="page-title">{activeView === "approvals" ? "发布与运行" : activeView === "journal" ? "复盘与迭代" : "实验与验证"}</h1>
            <p className="mt-2 max-w-4xl text-sm leading-6 text-slate-400">
              {activeView === "approvals" ? "集中核对审批记录、发布版本、Worker 实际加载和运行风险。" : activeView === "journal" ? "按研究记录查看回放、观察与成交反馈，区分不同证据口径。" : "围绕当前候选生成参数、验证回测、矩阵研究与真实行情回放。"}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <span className={`rounded-full border px-3 py-1 ${toneClass(dataQuality?.ok ? "ok" : "warn")}`}>
              数据 {dataQuality?.ok ? "可用" : "待检查"}
            </span>
            <span className="tag-muted">
              {passedCount}/{candidates.length || 0} 通过
            </span>
          </div>
        </div>

        <div className={`workspace-three-column lab-workspace${paramsCollapsed || !experimentWorkspace ? " is-params-collapsed" : ""}${resultsFullscreen ? " is-results-fullscreen" : ""}`}>
        <aside className="workspace-sidebar workspace-params space-y-3">
          <div className="panel space-y-3"><div className="section-title">研究参数</div><label className="block text-xs text-slate-400">实例<select className="input-base mt-1" value={instance} onChange={(e) => navigateInstance(e.target.value as LabInstance)}>{INSTANCE_OPTIONS.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}</select></label><label className="block text-xs text-slate-400">策略<select className="input-base mt-1" value={strategyVariant} onChange={(e) => setStrategyVariant(e.target.value as LabStrategyVariant)}>{strategyOptions.map((item) => <option key={item.value} value={item.value}>{item.label}</option>)}</select></label><label className="block text-xs text-slate-400">研究维度<select className="input-base mt-1" value={researchDimension} onChange={(e) => setResearchDimension(e.target.value as ResearchDimension)}>{researchDimensionOptions.map((item) => <option key={item.value} value={item.value}>{researchDimensionDisplay(item.value, instance, strategyVariant).label}</option>)}</select></label><label className="block text-xs text-slate-400">候选数量<select className="input-base mt-1" value={candidateCount} onChange={(e) => setCandidateCount(Math.max(1, Math.min(3, Math.floor(Number(e.target.value) || 1))))}><option value={1}>1 个候选</option><option value={2}>2 个候选</option><option value={3}>3 个候选</option></select></label><div className="text-xs text-slate-400">验证窗口：<span className="text-slate-200">{selectedWindows.length || 1} 个</span></div></div>
        </aside>
        <main className="workspace-main">
        {experimentWorkspace && <nav className="flex min-h-11 gap-1 overflow-x-auto border-b border-slate-800" aria-label="实验与验证视图">
          {LAB_VIEWS.filter(view => view.value !== "approvals" && view.value !== "journal").map((view) => (
            <button
              key={view.value}
              type="button"
              className={`min-w-max border-b-2 px-4 py-2.5 text-sm font-semibold transition-colors ${
                activeView === view.value
                  ? "border-cyan-300 text-cyan-100"
                  : "border-transparent text-slate-400 hover:border-slate-600 hover:text-slate-200"
              }`}
              aria-current={activeView === view.value ? "page" : undefined}
              onClick={() => setActiveView(view.value)}
            >
              {view.label}
            </button>
          ))}
        </nav>}

        {activeView === "approvals" && <section className="panel space-y-3" aria-label="当前候选发布审核">
          <h2 className="section-title">当前候选发布审核</h2>
          <p className="text-xs text-slate-400">{selectedCandidate?.title || selectedCandidateKey || "尚未选择候选"} · 核对验证与差异后再人工批准。</p>
          {selectedCandidate && !diffPreview && <button type="button" className="btn-secondary text-xs" disabled={running || !selectedCandidate.validation?.passed || !!candidateEdits[selectedCandidateKey] || !!diffLoadingId} onClick={() => void previewDiff(selectedCandidateKey)}>查看发布差异</button>}
          {selectedCandidate && !selectedCandidate.validation?.passed && <a className="text-xs text-cyan-300 underline" href={strategyWorkspaceHref("experiments", workspaceContext)}>返回实验与验证核对候选 →</a>}
        {diffPreview ? (
          <div className="mb-4 rounded-lg border border-cyan-400/30 bg-cyan-500/10 p-4">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="text-sm font-semibold text-cyan-100">发布前参数差异</div>
                <div className="mt-1 text-xs text-cyan-100/75">
                  仅展示候选实际改动字段 · {diffPreview.candidate_id || "-"} · {diffPreview.live_config_path || "live_worker_config.json"}
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="btn-primary text-xs"
                  disabled={Boolean(approvingId) || diffRunId.current !== latestRunId || diffPreview.candidate_id !== selectedCandidateId || linkInFlight.current}
                  onClick={() => void approve(String(diffPreview.candidate_id || ""), Boolean(diffPreview.force))}
                >
                  {approvingId ? "发布中..." : diffPreview.force ? "确认强制发布" : "批准并记录发布版本"}
                </button>
                <button type="button" className="btn-secondary text-xs" disabled={Boolean(approvingId)} onClick={() => setDiffPreview(null)}>
                  取消
                </button>
              </div>
            </div>
            <div className="mt-3 rounded-lg border border-cyan-300/20 bg-slate-950/40 p-3">
              <div className="text-xs font-semibold text-cyan-100">审批前风险摘要</div>
              <ul className="mt-2 space-y-1 text-xs leading-5 text-cyan-100/80">
                {riskSummary(diffCandidate, diffPreview.diff).map((line, idx) => (
                  <li key={`diff-risk-${idx}`}>{line}</li>
                ))}
              </ul>
            </div>
            <div className="mt-3 table-shell rounded-lg">
              <table className="min-w-full text-left text-xs">
                <thead className="table-head">
                  <tr>
                    <th className="px-2 py-1.5">字段</th>
                    <th className="px-2 py-1.5">含义</th>
                    <th className="px-2 py-1.5">当前</th>
                    <th className="px-2 py-1.5">写入后</th>
                  </tr>
                </thead>
                <tbody>
                  {diffPreview.diff?.length ? (
                    diffPreview.diff.map((row) => (
                      <tr key={row.field || `${row.before}-${row.after}`} className="border-t border-slate-800">
                        <td className="px-2 py-1.5 font-mono text-cyan-100">{row.field || "-"}</td>
                        <td className="px-2 py-1.5 text-slate-300">{fieldLabel(row.field)}</td>
                        <td className="px-2 py-1.5 font-mono text-slate-300">{inlineValue(row.before)}</td>
                        <td className="px-2 py-1.5 font-mono text-slate-100">{inlineValue(row.after)}</td>
                      </tr>
                    ))
                  ) : (
                    <tr>
                      <td className="px-2 py-3 text-slate-400" colSpan={4}>
                        没有检测到候选 patch 字段变化。
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}

        </section>}

        {activeView === "approvals" && (instance === "0dte" || instance === "1dte") && <StrategyRuntimeMonitor key={instance} instance={instance} />}

        <section className="panel" hidden={activeView !== "validation"}>
          <div className="flex flex-col gap-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="section-title">研究配置</div>
                <p className="mt-1 text-xs text-slate-500">只保留影响本次 Lab 运行的选项。</p>
              </div>
              <span className="tag-muted">
                {activeResearchDimension.label} · {candidateCount} 候选 × {selectedWindows.length || 1} 窗口
              </span>
            </div>

            <div className="grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-[1fr_1.1fr_1.1fr_1.15fr_0.9fr]">
              <select className="input-base" value={instance} onChange={(e) => navigateInstance(e.target.value as LabInstance)} aria-label="实例">
                {INSTANCE_OPTIONS.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </select>
              <select className="input-base" value={strategyVariant} onChange={(e) => setStrategyVariant(e.target.value as LabStrategyVariant)} aria-label="策略">
                {strategyOptions.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </select>
              <select className="input-base" value={researchDimension} onChange={(e) => setResearchDimension(e.target.value as ResearchDimension)} aria-label="研究维度">
                {researchDimensionOptions.map((item) => (
                  <option key={item.value} value={item.value}>
                    {researchDimensionDisplay(item.value, instance, strategyVariant).label}
                  </option>
                ))}
              </select>
              <select className="input-base" value={candidateGenerator} onChange={(e) => setCandidateGenerator(e.target.value as CandidateGenerator)} aria-label="候选来源">
                {GENERATOR_OPTIONS.map((item) => (
                  <option key={item.value} value={item.value}>
                    {item.label}
                  </option>
                ))}
              </select>
              <select
                className="input-base"
                value={candidateCount}
                onChange={(e) => setCandidateCount(Math.max(1, Math.min(3, Math.floor(Number(e.target.value) || 1))))}
                aria-label="候选数量"
              >
                <option value={1}>1 个候选</option>
                <option value={2}>2 个候选</option>
                <option value={3}>3 个候选</option>
              </select>
            </div>
            <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 px-3 py-2 text-xs leading-5 text-slate-400">
              <span className="font-semibold text-slate-300">研究维度：</span>
              {activeResearchDimension?.description || "验证步长、止盈止损，不主动改时间"}
            </div>

            {instance !== "stock_options_swing" && strategyVariant === "multi_strategy" ? (
              <div className="rounded-lg border border-violet-500/25 bg-violet-950/15 p-3">
                <MultiStrategyVariantsControl
                  value={multiStrategyVariants}
                  onChange={setMultiStrategyVariants}
                />
                <p className="mt-2 text-[11px] leading-5 text-slate-500">
                  LAB 会用这组顺序生成多策略优选候选；具体选约、入场和出场规则仍由胜出的候选策略自身参数决定。
                </p>
              </div>
            ) : null}

            {showProProtectionControls ? (
              <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
                <details className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <summary className="cursor-pointer text-xs font-semibold text-slate-200">行情状态保护</summary>
                  <p className="mt-1 text-[11px] leading-5 text-slate-500">本次候选验证会跳过低波动、震荡或短线方向冲突的入场。</p>
                  <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
                    {[
                      ["pro_market_regime_lookback_bars", "回看 K 线数", 1],
                      ["pro_market_regime_min_range_pct", "最小振幅比例", 0.0001],
                      ["pro_market_regime_min_efficiency", "趋势效率下限", 0.01],
                    ].map(([key, label, step]) => (
                      <label key={String(key)} className="text-xs text-slate-400">
                        {label}
                        <input
                          type="number"
                          className="input-base mt-1 w-full"
                          step={Number(step)}
                          value={Number(strategyConfigOverride[String(key)])}
                          onChange={(e) => setStrategyConfigOverride((prev) => ({ ...prev, [String(key)]: Number(e.target.value) }))}
                          disabled={running}
                        />
                      </label>
                    ))}
                    <label className="flex items-center gap-2 self-end rounded-md border border-slate-700 px-3 py-2 text-xs text-slate-300">
                      <input
                        type="checkbox"
                        checked={Boolean(strategyConfigOverride.pro_market_regime_enabled)}
                        onChange={(e) => setStrategyConfigOverride((prev) => ({ ...prev, pro_market_regime_enabled: e.target.checked }))}
                        disabled={running}
                      />
                      启用行情状态保护
                    </label>
                  </div>
                </details>

                <details className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <summary className="cursor-pointer text-xs font-semibold text-slate-200">Pro 共用平仓保护</summary>
                  <p className="mt-1 text-[11px] leading-5 text-slate-500">本次候选验证和审批草稿会使用策略失效退出与浮盈回撤保护。</p>
                  <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
                    {[
                      ["pro_strategy_invalidation_confirm_bars", "失效确认 K 线数", 1],
                      ["pro_strategy_invalidation_vwap_tolerance_pct", "VWAP 失效容差", 0.0001],
                      ["pro_trailing_activation_return", "回撤保护启动收益", 0.01],
                      ["pro_trailing_drawdown_ratio", "最高浮盈允许回撤", 0.01],
                    ].map(([key, label, step]) => (
                      <label key={String(key)} className="text-xs text-slate-400">
                        {label}
                        <input
                          type="number"
                          className="input-base mt-1 w-full"
                          step={Number(step)}
                          value={Number(strategyConfigOverride[String(key)])}
                          onChange={(e) => setStrategyConfigOverride((prev) => ({ ...prev, [String(key)]: Number(e.target.value) }))}
                          disabled={running}
                        />
                      </label>
                    ))}
                    <label className="flex items-center gap-2 rounded-md border border-slate-700 px-3 py-2 text-xs text-slate-300">
                      <input
                        type="checkbox"
                        checked={Boolean(strategyConfigOverride.pro_strategy_invalidation_enabled)}
                        onChange={(e) => setStrategyConfigOverride((prev) => ({ ...prev, pro_strategy_invalidation_enabled: e.target.checked }))}
                        disabled={running}
                      />
                      启用策略失效退出
                    </label>
                    <label className="flex items-center gap-2 rounded-md border border-slate-700 px-3 py-2 text-xs text-slate-300">
                      <input
                        type="checkbox"
                        checked={Boolean(strategyConfigOverride.pro_trailing_profit_enabled)}
                        onChange={(e) => setStrategyConfigOverride((prev) => ({ ...prev, pro_trailing_profit_enabled: e.target.checked }))}
                        disabled={running}
                      />
                      启用浮盈回撤保护
                    </label>
                  </div>
                </details>
              </div>
            ) : null}

            {instance === "stock_options_swing" ? (
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="text-xs font-semibold text-slate-200">生成时点建议</div>
                  <span className="rounded-full border border-cyan-300/30 bg-cyan-400/10 px-2 py-0.5 text-[11px] text-cyan-100">
                    中长线 · 收盘后优先
                  </span>
                </div>
                <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-3">
                  <div className="rounded-md border border-slate-800 bg-slate-950/45 p-3">
                    <div className="text-xs font-semibold text-cyan-100">正式生成</div>
                    <div className="mt-1 text-xs leading-5 text-slate-400">
                      优先在美股收盘后 30-90 分钟运行；日线、成交量和趋势信号更完整。
                    </div>
                  </div>
                  <div className="rounded-md border border-slate-800 bg-slate-950/45 p-3">
                    <div className="text-xs font-semibold text-slate-300">次日盘前</div>
                    <div className="mt-1 text-xs leading-5 text-slate-400">
                      适合复核昨日候选、补 K 线、检查期权链和托管持仓，不建议频繁改参数。
                    </div>
                  </div>
                  <div className="rounded-md border border-amber-300/25 bg-amber-300/10 p-3">
                    <div className="text-xs font-semibold text-amber-100">盘中谨慎</div>
                    <div className="mt-1 text-xs leading-5 text-amber-100/75">
                      盘中可重新验证，但不要只因短时波动审批中长线配置；切换账户或股票池后先刷新持仓。
                    </div>
                  </div>
                </div>
              </div>
            ) : (
              <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
                <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <div className="text-xs font-semibold text-slate-300">盘前</div>
                  <div className="mt-1 text-xs leading-5 text-slate-500">
                    只做 K 线缓存、数据质量、配置检查；可用“用此候选重新验证”复核历史候选。
                  </div>
                </div>
                <div className="rounded-lg border border-cyan-300/30 bg-cyan-400/10 p-3">
                  <div className="text-xs font-semibold text-cyan-100">正式生成候选</div>
                  <div className="mt-1 text-xs leading-5 text-cyan-100/75">
                    建议美东 09:45-10:00，北京时间 21:45-22:00。
                  </div>
                </div>
                <div className="rounded-lg border border-amber-300/30 bg-amber-300/10 p-3">
                  <div className="text-xs font-semibold text-amber-100">二次确认</div>
                  <div className="mt-1 text-xs leading-5 text-amber-100/75">
                    行情分歧或首次未通过时，美东 10:05-10:15 再跑一次。
                  </div>
                </div>
              </div>
            )}

            <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-700/70 bg-slate-950/35 px-3 py-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-xs font-semibold text-slate-400">回测窗口</span>
                {VALIDATION_WINDOWS_DAYS.map((days) => (
                  <label
                    key={days}
                    className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 text-xs ${
                      selectedWindows.includes(days)
                        ? "border-cyan-300/40 bg-cyan-400/10 text-cyan-100"
                        : "border-slate-700 bg-slate-950/35 text-slate-300"
                    }`}
                  >
                    <input
                      type="checkbox"
                      className="h-3.5 w-3.5 rounded border-slate-600"
                      checked={selectedWindows.includes(days)}
                      onChange={() => toggleWindow(days)}
                      disabled={running}
                    />
                    {days}天
                  </label>
                ))}
                <button type="button" className="btn-secondary text-xs" onClick={() => setSelectedWindows([60])} disabled={running}>
                  快速
                </button>
                <button type="button" className="btn-secondary text-xs" onClick={() => setSelectedWindows([60, 120, 180])} disabled={running}>
                  完整
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                <span className="hidden text-xs text-slate-500 md:inline">
                  {activeStrategy?.label || "-"} · {activeResearchDimension?.label || "-"} · {activeGenerator?.label || "-"} · {selectedWindowsLabel || "-"}天
                </span>
                <button type="button" className="btn-secondary" onClick={() => void load()} disabled={loading || running}>
                  {loading ? "刷新中..." : "刷新"}
                </button>
                <button type="button" className="btn-secondary" onClick={() => void downloadMissingKlineCache()} disabled={loading || running || cacheLoading}>
                  {cacheLoading ? "下载中..." : "补K线"}
                </button>
                <button type="button" className="btn-secondary" onClick={() => void downloadAuxiliaryKlineCache()} disabled={loading || running || cacheLoading}>
                  {cacheLoading ? "检查中..." : "补辅助数据"}
                </button>
                <button type="button" className="btn-primary" onClick={() => void createRun()} disabled={running}>
                  {running ? "验证中..." : "生成候选并验证"}
                </button>
              </div>
            </div>
          </div>
        </section>

        <section className="panel" hidden={activeView !== "matrix"}>
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div>
              <div className="section-title">参数矩阵研究</div>
              <p className="mt-1 max-w-3xl text-xs leading-5 text-slate-500">
                第一阶段只做样本内参数筛选：使用 QQQ 1 分钟 K 线与合成期权定价批量比较组合。它不会写入实盘配置，也不会启动 Worker 或发送订单。
              </p>
            </div>
            <span className="tag-muted">研究闭环第 1 步</span>
          </div>

          {!candidates.length ? (
            <div className="mt-4 border border-slate-700/70 bg-slate-950/35 p-4 text-sm text-slate-400">
              请先在“候选验证”生成至少一个候选，再选择其策略参数作为矩阵研究基线。
            </div>
          ) : instance === "stock_options_swing" ? (
            <div className="mt-4 border border-amber-300/30 bg-amber-300/10 p-4 text-sm text-amber-100">
              参数矩阵研究面向 QQQ 日内策略；股票期权中长线请使用对应的日线验证流程。
            </div>
          ) : instance === "1dte" ? (
            <div className="mt-4 border border-amber-300/30 bg-amber-300/10 p-4 text-sm leading-6 text-amber-100">
              1DTE 验证只接受按下一美国交易日到期映射的真实期权报价；当前合成定价器和参数矩阵按 0DTE 当日到期计算，不能用于 1DTE。缺少真实期权或对应 QQQ 分钟数据时会明确阻塞，不会用合成结果代替验证。
            </div>
          ) : !matrixPreset ? (
            <div className="mt-4 border border-amber-300/30 bg-amber-300/10 p-4 text-sm text-amber-100">
              当前候选的策略不是 MVP 支持的 Pro 策略。请选择反应区 Pro、早盘宽跨 Pro、Gamma Pro 或开盘区间回踩突破 Pro 候选后再运行。
            </div>
          ) : (
            <>
              <div className="mt-4 grid grid-cols-1 gap-3 xl:grid-cols-[1.3fr_1fr_0.7fr_0.7fr_auto]">
                <label className="text-xs text-slate-400">
                  基线候选
                  <select
                    className="input-base mt-1 w-full"
                    value={matrixSourceCandidateKey}
                    onChange={(event) => {
                      setMatrixSourceCandidateId(event.target.value);
                      setMatrixResult(null);
                    }}
                    aria-label="参数矩阵基线候选"
                  >
                    {candidates.map((candidate) => {
                      const cid = String(candidate.candidate_id || "");
                      return <option key={`matrix-${cid}`} value={cid}>{candidate.title || cid}</option>;
                    })}
                  </select>
                </label>
                <label className="text-xs text-slate-400">
                  参数网格
                  <select
                    className="input-base mt-1 w-full"
                    value={matrixPreset.id}
                    onChange={(event) => {
                      setMatrixPresetId(event.target.value);
                      setMatrixResult(null);
                    }}
                    aria-label="参数矩阵预设"
                  >
                    {compatibleMatrixPresets.map((preset) => <option key={preset.id} value={preset.id}>{preset.title}</option>)}
                  </select>
                </label>
                <label className="text-xs text-slate-400">
                  最低平仓笔数
                  <input
                    className="input-base mt-1 w-full"
                    type="number"
                    min={1}
                    max={100}
                    step={1}
                    value={matrixMinClosedTrades}
                    onChange={(event) => setMatrixMinClosedTrades(Math.max(1, Math.min(100, Math.floor(Number(event.target.value) || 1))))}
                  />
                </label>
                <label className="text-xs text-slate-400">
                  排序方式
                  <select className="input-base mt-1 w-full" value={matrixSort} onChange={(event) => setMatrixSort(event.target.value as MatrixStudySort)}>
                    <option value="balanced">综合评分</option>
                    <option value="win_rate">胜率优先</option>
                    <option value="realized_pnl">收益优先</option>
                  </select>
                </label>
                <label className="flex items-center gap-2 self-end pb-3 text-xs text-slate-300">
                  <input type="checkbox" checked={matrixUseLlmInsight} onChange={(event) => setMatrixUseLlmInsight(event.target.checked)} />
                  完成后用 LLM 解读
                </label>
                <button type="button" className="btn-primary self-end" disabled={matrixLoading || running} onClick={() => void runMatrixStudy()}>
                  {matrixLoading ? "矩阵计算中..." : "运行参数矩阵"}
                </button>
              </div>

              <div className="mt-3 border border-slate-800 bg-slate-950/35 p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="text-sm font-semibold text-slate-200">研究参数轴</div>
                    <div className="mt-1 text-[11px] text-slate-500">从当前策略的可用参数列表中选择研究轴，再填写候选值。预设只作为初始模板，不会修改实盘策略配置。</div>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className={`tag-muted ${matrixGridValidation.ok ? "text-emerald-200" : "text-rose-200"}`}>
                      {matrixGridValidation.ok
                        ? `${matrixGridValidation.combinations} 组组合 · 动态轴 ${matrixGridValidation.variableAxes}/${MATRIX_MAX_VARIABLE_AXES} · 固定参数 ${matrixGridValidation.fixedParameters}`
                        : matrixGridValidation.error}
                    </span>
                    <button
                      type="button"
                      className="btn-secondary"
                      disabled={matrixLoading || running}
                      onClick={() => setMatrixGridDraft(matrixGridRowsFromGrid(matrixPreset.grid))}
                    >
                      恢复预设
                    </button>
                  </div>
                </div>
                <div className="mt-3 space-y-2">
                  {matrixGridDraft.map((row) => {
                    const option = matrixParameterOptionFor(matrixSourceVariant, row.field);
                    const selectedElsewhere = new Set(matrixGridDraft.filter((item) => item.id !== row.id).map((item) => item.field));
                    return (
                      <div key={row.id} className="grid grid-cols-1 gap-2 sm:grid-cols-[minmax(280px,1fr)_minmax(260px,1.3fr)_auto]">
                        <label className="text-[11px] text-slate-500">
                          研究参数
                          <select
                            className="input-base mt-1 w-full text-xs"
                            value={row.field}
                            disabled={matrixLoading || running}
                            onChange={(event) => {
                              const next = matrixParameterOptionFor(matrixSourceVariant, event.target.value);
                              setMatrixGridDraft((prev) => prev.map((item) => item.id === row.id
                                ? { ...item, field: event.target.value, valuesText: next ? next.defaultValues.join(", ") : item.valuesText }
                                : item));
                            }}
                          >
                            {!option && row.field ? <option value={row.field}>当前未收录参数：{row.field}</option> : null}
                            {matrixParameterOptions.map((item) => (
                              <option key={item.field} value={item.field} disabled={selectedElsewhere.has(item.field)}>
                                {item.label}（{item.unit}）
                              </option>
                            ))}
                          </select>
                          <span className="mt-1 block min-h-8 leading-4 text-slate-500" title={option ? `${option.description}\n字段：${option.field}` : row.field}>
                            {option ? option.description : "该历史参数不在当前策略的可选列表中；请更换为列表里的参数。"}
                          </span>
                        </label>
                        <label className="text-[11px] text-slate-500">
                          候选值（逗号分隔）{option ? `，单位：${option.unit}` : ""}
                          <input
                            className="input-base mt-1 w-full font-mono text-xs"
                            value={row.valuesText}
                            placeholder={option ? option.defaultValues.join(", ") : "请选择参数"}
                            disabled={matrixLoading || running}
                            onChange={(event) => setMatrixGridDraft((prev) => prev.map((item) => item.id === row.id ? { ...item, valuesText: event.target.value } : item))}
                          />
                        </label>
                        <button
                          type="button"
                          className="btn-secondary self-end"
                          disabled={matrixLoading || running || matrixGridDraft.length <= 1}
                          onClick={() => setMatrixGridDraft((prev) => prev.filter((item) => item.id !== row.id))}
                        >
                          删除
                        </button>
                      </div>
                    );
                  })}
                </div>
                <div className="mt-3 flex flex-wrap items-end gap-2">
                  <label className="min-w-[280px] text-[11px] text-slate-500">
                    添加研究参数轴
                    <select
                      className="input-base mt-1 w-full text-xs"
                      value={matrixAddAxisField}
                      disabled={matrixLoading || running || matrixGridValidation.variableAxes >= MATRIX_MAX_VARIABLE_AXES || matrixGridDraft.length >= MATRIX_MAX_TOTAL_PARAMETERS || !matrixAvailableAxisOptions.length}
                      onChange={(event) => setMatrixAddAxisField(event.target.value)}
                    >
                      <option value="">请选择要添加的参数</option>
                      {matrixAvailableAxisOptions.map((option) => (
                        <option key={`add-${option.field}`} value={option.field}>
                          {option.label}（{option.unit}）
                        </option>
                      ))}
                    </select>
                  </label>
                  <button
                    type="button"
                    className="btn-secondary"
                    disabled={matrixLoading || running || matrixGridValidation.variableAxes >= MATRIX_MAX_VARIABLE_AXES || matrixGridDraft.length >= MATRIX_MAX_TOTAL_PARAMETERS || !matrixAddAxisField}
                    onClick={() => {
                      const next = matrixParameterOptionFor(matrixSourceVariant, matrixAddAxisField);
                      if (!next || matrixGridDraft.some((row) => row.field === next.field)) return;
                      setMatrixGridDraft((prev) => [...prev, {
                        id: `axis-${next.field}-${Date.now()}`,
                        field: next.field,
                        valuesText: next.defaultValues.join(", "),
                      }]);
                      setMatrixAddAxisField("");
                    }}
                  >
                    添加参数轴
                  </button>
                  <span className={`pb-2 text-[11px] ${matrixGridValidation.variableAxes >= MATRIX_MAX_VARIABLE_AXES ? "text-amber-200" : "text-slate-500"}`}>
                    {matrixGridValidation.variableAxes >= MATRIX_MAX_VARIABLE_AXES
                      ? `动态研究轴已达 ${MATRIX_MAX_VARIABLE_AXES} 个；只有一个候选值的固定参数不占用动态轴名额。`
                      : `还可添加 ${Math.max(0, MATRIX_MAX_VARIABLE_AXES - matrixGridValidation.variableAxes)} 个动态研究轴；单值固定参数不计入该数量。`}
                  </span>
                </div>
              </div>

              <div className="mt-3 border border-cyan-300/20 bg-cyan-400/5 px-3 py-2 text-xs leading-5 text-cyan-100/85">
                {matrixPreset.description} 当前{matrixGridValidation.ok ? `共 ${matrixGridValidation.combinations} 组组合` : "参数轴尚未填写完整"}，使用最近 {Math.max(60, ...selectedWindows)} 天的 RTH 1 分钟标的 K 线。
              </div>

              {matrixLoading && task ? (
                <div className="mt-3 border border-amber-300/20 bg-amber-400/5 px-3 py-2 text-sm text-amber-100">
                  后台进度 {Math.max(0, Number(task.progress_pct || 0))}%：{task.progress_text || "准备中"}
                </div>
              ) : null}

              {matrixResult ? (
                <div className="mt-4">
                  {matrixResult.assistant_insight?.text ? (
                    <details className="mb-3 border border-slate-800 bg-slate-950/30 px-3 py-2 text-sm text-slate-300">
                      <summary className="cursor-pointer text-cyan-100">研究摘要{matrixResult.assistant_insight.source === "llm" ? "（LLM）" : "（规则）"}</summary>
                      <p className="mt-2 whitespace-pre-wrap leading-6">{matrixResult.assistant_insight.text}</p>
                      {matrixResult.assistant_insight.note ? <p className="mt-2 text-xs text-slate-500">{matrixResult.assistant_insight.note}</p> : null}
                    </details>
                  ) : null}
                  <div className="grid grid-cols-2 gap-3 border-y border-slate-800 py-3 text-sm md:grid-cols-4">
                    <div><div className="text-xs text-slate-500">已运行组合</div><div className="mt-1 font-semibold text-slate-100">{fmt(matrixResult.combinations_run, 0)}</div></div>
                    <div><div className="text-xs text-slate-500">RTH K 线</div><div className="mt-1 font-semibold text-slate-100">{fmt(matrixResult.bar_count_rth, 0)}</div></div>
                    <div><div className="text-xs text-slate-500">研究样本</div><div className="mt-1 font-semibold text-slate-100">{fmt(matrixResult.days, 0)} 天</div></div>
                    <div><div className="text-xs text-slate-500">可比较结果</div><div className="mt-1 font-semibold text-slate-100">{fmt(matrixRows.length, 0)}</div></div>
                  </div>
                  {matrixRows.length === 0 ? (
                    <div className="py-4 text-sm text-amber-100">没有组合达到最低平仓笔数，请降低门槛或扩大研究窗口。</div>
                  ) : (
                    <div className="mt-3 overflow-x-auto border border-slate-800">
                      <table className="min-w-[1120px] w-full text-left text-xs">
                        <thead className="bg-slate-950/70 text-slate-400">
                          <tr>
                            <th className="px-3 py-3">排名</th>
                            <th className="px-3 py-3">参数组合</th>
                            <th className="px-3 py-3 text-right">平仓笔数</th>
                            <th className="px-3 py-3 text-right">胜率</th>
                            <th className="px-3 py-3 text-right">实现收益</th>
                            <th className="px-3 py-3 text-right">收益率</th>
                            <th className="px-3 py-3 text-right">综合分</th>
                            <th className="px-3 py-3">下一步</th>
                          </tr>
                        </thead>
                        <tbody>
                          {matrixRows.slice(0, 20).map((row, index) => {
                            const rank = index + 1;
                            const gridText = matrixGridText(row.grid_params);
                            return (
                              <tr key={`${rank}-${JSON.stringify(row.grid_params || {})}`} className="border-t border-slate-800/80 text-slate-200">
                                <td className="px-3 py-3 font-semibold text-cyan-100">#{rank}</td>
                                <td className="max-w-[360px] px-3 py-3 leading-5" title={gridText}>{gridText}</td>
                                <td className="px-3 py-3 text-right">{fmt(row.closed_trades, 0)}</td>
                                <td className="px-3 py-3 text-right">{fmt(row.win_rate_pct)}%</td>
                                <td className={`px-3 py-3 text-right font-semibold ${Number(row.realized_pnl || 0) >= 0 ? "text-emerald-200" : "text-rose-200"}`}>${fmt(row.realized_pnl)}</td>
                                <td className={`px-3 py-3 text-right ${Number(row.return_pct || 0) >= 0 ? "text-emerald-200" : "text-rose-200"}`}>{fmt(row.return_pct)}%</td>
                                <td className="px-3 py-3 text-right">{fmt(row.balanced_score)}</td>
                                <td className="px-3 py-3">
                                  <button
                                    type="button"
                                    className="btn-secondary text-xs"
                                    disabled={running || matrixPromotingRank > 0 || !row.strategy_config}
                                    onClick={() => void promoteMatrixRow(row, rank)}
                                  >
                                    {matrixPromotingRank === rank ? "创建中..." : "生成候选草稿"}
                                  </button>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  )}
                  <p className="mt-3 text-[11px] leading-5 text-slate-500">
                    综合评分平衡收益、胜率与样本量，仅用于缩小研究范围。点击“生成候选草稿”后会重新进行候选验证；通过后仍需在“真实回放”完成双真实行情验证，才能进入人工审批。
                  </p>
                </div>
              ) : null}

              <div className="mt-6 border border-slate-800 bg-slate-950/30 p-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <div className="section-title text-base">矩阵快照</div>
                    <p className="mt-1 text-xs leading-5 text-slate-500">按时间保存的历史研究。查看不会重新计算；恢复只还原参数轴；重新运行会按最新 K 线建立新快照。</p>
                  </div>
                  <button type="button" className="btn-secondary text-xs" disabled={matrixSnapshotsLoading} onClick={() => void refreshMatrixSnapshots()}>
                    {matrixSnapshotsLoading ? "刷新中..." : "刷新快照"}
                  </button>
                </div>

                {!matrixSnapshots.length ? (
                  <div className="mt-3 border border-dashed border-slate-700 px-3 py-4 text-sm text-slate-500">尚无矩阵快照。完成一次参数矩阵研究后，会自动保留在这里。</div>
                ) : (
                  <div className="mt-3 grid grid-cols-1 gap-3 xl:grid-cols-[minmax(280px,0.72fr)_minmax(0,1.28fr)]">
                    <div className="max-h-[420px] space-y-2 overflow-y-auto pr-1">
                      {matrixSnapshots.map((snapshot) => {
                        const sid = String(snapshot.snapshot_id || "");
                        const isSelected = sid === selectedMatrixSnapshotId;
                        const sourceTitle = snapshot.source?.candidate_title || snapshot.source?.preset_title || snapshot.symbol || "QQQ 0DTE";
                        return (
                          <button
                            key={sid}
                            type="button"
                            className={`w-full border px-3 py-2 text-left text-xs transition ${isSelected ? "border-cyan-300/50 bg-cyan-400/10 text-cyan-50" : "border-slate-800 bg-slate-950/40 text-slate-300 hover:border-slate-600"}`}
                            onClick={() => {
                              setSelectedMatrixSnapshotId(sid);
                              setMatrixResult(snapshot.result || null);
                            }}
                          >
                            <div className="flex items-center justify-between gap-2 font-semibold"><span>{formatBeijingTime(snapshot.created_at)} 北京时间</span><span className={snapshot.cache_hit ? "text-amber-200" : "text-emerald-200"}>{snapshot.cache_hit ? "缓存复用" : "已计算"}</span></div>
                            <div className="mt-1 truncate text-slate-400" title={sourceTitle}>{sourceTitle}</div>
                            <div className="mt-1 text-slate-500">{fmt(snapshot.result?.combinations_run, 0)} 组 · {fmt(snapshot.result?.days, 0)} 天 · {fmt(snapshot.result?.bar_count_rth, 0)} 根 RTH K 线</div>
                          </button>
                        );
                      })}
                    </div>

                    <div className="border border-slate-800 bg-slate-950/45 p-3">
                      {!selectedMatrixSnapshot ? (
                        <div className="py-5 text-sm text-slate-500">请选择一条矩阵快照查看结果。</div>
                      ) : (
                        <>
                          <div className="flex flex-wrap items-start justify-between gap-3">
                            <div>
                              <div className="text-sm font-semibold text-slate-100">{formatBeijingTime(selectedMatrixSnapshot.created_at)} 的研究结果</div>
                              <div className="mt-1 text-xs text-slate-500">来源候选：{selectedMatrixSnapshot.source?.candidate_title || selectedMatrixSnapshot.source?.candidate_id || "历史候选未命名"}</div>
                            </div>
                            <div className="flex flex-wrap gap-2">
                              <button type="button" className="btn-secondary text-xs" onClick={() => restoreMatrixSnapshot(selectedMatrixSnapshot)}>恢复参数轴</button>
                              <button type="button" className="btn-primary text-xs" disabled={matrixLoading || running} onClick={() => void rerunMatrixSnapshot(selectedMatrixSnapshot)}>
                                基于快照重新运行
                              </button>
                            </div>
                          </div>
                          <div className="mt-3 grid grid-cols-2 gap-2 text-xs md:grid-cols-4">
                            <div className="border border-slate-800 px-2 py-2"><div className="text-slate-500">组合</div><div className="mt-1 font-semibold text-slate-100">{fmt(selectedMatrixSnapshot.result?.combinations_run, 0)}</div></div>
                            <div className="border border-slate-800 px-2 py-2"><div className="text-slate-500">样本</div><div className="mt-1 font-semibold text-slate-100">{fmt(selectedMatrixSnapshot.result?.days, 0)} 天</div></div>
                            <div className="border border-slate-800 px-2 py-2"><div className="text-slate-500">动态轴</div><div className="mt-1 font-semibold text-slate-100">{Object.values(selectedMatrixSnapshot.request?.grid || {}).filter((values) => values.length > 1).length}</div></div>
                            <div className="border border-slate-800 px-2 py-2"><div className="text-slate-500">网格参数</div><div className="mt-1 font-semibold text-slate-100">{Object.keys(selectedMatrixSnapshot.request?.grid || {}).length}</div></div>
                          </div>
                          <div className="mt-3 overflow-x-auto border border-slate-800">
                            <table className="min-w-[850px] w-full text-left text-xs">
                              <thead className="bg-slate-950/70 text-slate-400"><tr><th className="px-3 py-2">排名</th><th className="px-3 py-2">参数组合</th><th className="px-3 py-2 text-right">平仓</th><th className="px-3 py-2 text-right">胜率</th><th className="px-3 py-2 text-right">收益</th><th className="px-3 py-2">下一步</th></tr></thead>
                              <tbody>
                                {(selectedMatrixSnapshot.result?.top || []).slice(0, 5).map((row, index) => {
                                  const rank = index + 1;
                                  return (
                                    <tr key={`${selectedMatrixSnapshot.snapshot_id}-${rank}`} className="border-t border-slate-800/80 text-slate-200">
                                      <td className="px-3 py-2 font-semibold text-cyan-100">#{rank}</td>
                                      <td className="max-w-[340px] px-3 py-2 leading-5" title={matrixGridText(row.grid_params)}>{matrixGridText(row.grid_params)}</td>
                                      <td className="px-3 py-2 text-right">{fmt(row.closed_trades, 0)}</td>
                                      <td className="px-3 py-2 text-right">{fmt(row.win_rate_pct)}%</td>
                                      <td className={`px-3 py-2 text-right font-semibold ${Number(row.realized_pnl || 0) >= 0 ? "text-emerald-200" : "text-rose-200"}`}>${fmt(row.realized_pnl)}</td>
                                      <td className="px-3 py-2"><button type="button" className="btn-secondary text-xs" disabled={running || matrixPromotingRank > 0 || !row.strategy_config} onClick={() => void promoteMatrixSnapshotRow(selectedMatrixSnapshot, row, rank)}>{matrixPromotingRank === rank ? "创建中..." : "生成候选草稿"}</button></td>
                                    </tr>
                                  );
                                })}
                              </tbody>
                            </table>
                          </div>
                          <details className="mt-3 text-xs text-slate-500">
                            <summary className="cursor-pointer text-slate-300">查看保存的参数轴</summary>
                            <pre className="mt-2 max-h-40 overflow-auto border border-slate-800 bg-slate-950 p-2 text-[11px] leading-5">{JSON.stringify(selectedMatrixSnapshot.request?.grid || {}, null, 2)}</pre>
                          </details>
                        </>
                      )}
                    </div>
                  </div>
                )}
              </div>
            </>
          )}
        </section>

        <section className="panel" hidden={activeView !== "replay"}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="section-title">真实覆盖期验证</div>
              <div className="mt-1 text-xs text-slate-500">{instanceLabel(instance)} · 真实期权分钟数据</div>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <select
                className="input-base min-w-56"
                value={selectedCandidateKey}
                onChange={(event) => setSelectedCandidateId(event.target.value)}
                aria-label="真实回放候选"
              >
                {candidates.map((candidate) => {
                  const cid = String(candidate.candidate_id || "");
                  return <option key={`replay-${cid}`} value={cid}>候选 {cid}</option>;
                })}
              </select>
              <button
                type="button"
                className="btn-primary"
                disabled={instance === "stock_options_swing" || !selectedCandidateKey || running || Boolean(realReplayId)}
                onClick={() => void runRealOptionReplay(selectedCandidateKey)}
              >
                {realReplayId === selectedCandidateKey && realReplayMode === "coverage" ? "验证中..." : "开始真实回放"}
              </button>
              <button
                type="button"
                className="btn-secondary"
                disabled={instance === "stock_options_swing" || !selectedCandidateKey || running || Boolean(realReplayId)}
                onClick={() => void runRealOptionReplay(selectedCandidateKey, true)}
              >
                {realReplayId === selectedCandidateKey && realReplayMode === "dual_real" ? "回测中..." : "双真实行情回测"}
              </button>
            </div>
          </div>

          {!candidates.length ? (
            <div className="mt-4 rounded-lg border border-slate-700/70 bg-slate-950/35 p-4 text-sm text-slate-400">
              暂无候选，请先在候选验证中生成候选。
            </div>
          ) : instance === "stock_options_swing" ? (
            <div className="mt-4 rounded-lg border border-amber-300/30 bg-amber-300/10 p-4 text-sm text-amber-100">
              真实期权分钟回放适用于 QQQ 0DTE / 1DTE；股票期权中长线使用日线验证结果。
            </div>
          ) : selectedReplay?.results ? (
            <div className="mt-4 grid grid-cols-1 gap-3">
              {selectedReplay.results.map((row: any) => {
                const replay = row?.replay || {};
                const underlying = replay?.underlying_history || row?.underlying_history || {};
                const optionHistory = row?.option_history || {};
                const optionExpiryRange = Array.isArray(optionHistory.expiry_date_range) ? optionHistory.expiry_date_range : [];
                const optionSignalRange = Array.isArray(optionHistory.signal_date_range) ? optionHistory.signal_date_range : [];
                const closedLegs = Number(replay.closed_legs);
                const winRatePct = closedLegs > 0 ? Number(replay.wins || 0) / closedLegs * 100 : null;
                return (
                  <div key={`${selectedCandidateKey}-real-${row?.mode || "coverage"}`} className={`rounded-lg border p-4 text-sm text-slate-200 ${row?.error || selectedReplay?.ok === false ? "border-amber-300/30 bg-amber-400/5" : "border-emerald-300/25 bg-emerald-400/5"}`}>
                    <div className="font-semibold text-emerald-100">
                      {Array.isArray(replay.history_date_range) && replay.history_date_range.length === 2
                        ? `${replay.history_date_range[0]} 至 ${replay.history_date_range[1]}`
                        : "真实覆盖范围未知"}
                    </div>
                    {replay.dual_real ? <div className="mt-2 text-xs font-medium text-cyan-200">双真实行情驱动：QQQ 入场信号 + 真实期权逐分钟退出判断</div> : null}
                    {row?.error ? (
                      <div className="mt-3 break-words text-rose-200">{String(row.error)}</div>
                    ) : (
                      <div className="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
                        <div><div className="text-xs text-slate-500">估算净收益</div><div className="mt-1 text-lg font-semibold">${fmt(replay.net_pnl ?? replay.gross_pnl)}</div></div>
                        <div><div className="text-xs text-slate-500">毛收益 / 成本</div><div className="mt-1 text-lg font-semibold">${fmt(replay.gross_pnl)} / ${fmt(Number(replay.estimated_commission || 0) + Number(replay.estimated_slippage || 0))}</div></div>
                        <div><div className="text-xs text-slate-500">覆盖期信号</div><div className="mt-1 text-lg font-semibold">{fmt(replay.entry_bundles, 0)}</div></div>
                        <div><div className="text-xs text-slate-500">可结算腿</div><div className="mt-1 text-lg font-semibold">{fmt(replay.closed_legs, 0)}</div></div>
                        <div><div className="text-xs text-slate-500">胜率</div><div className="mt-1 text-lg font-semibold">{winRatePct == null ? "-" : `${fmt(winRatePct)}%`}</div></div>
                        <div><div className="text-xs text-slate-500">信号覆盖率</div><div className="mt-1">{replay.signal_coverage_rate_pct == null ? "-" : `${fmt(replay.signal_coverage_rate_pct)}%`}</div></div>
                        <div><div className="text-xs text-slate-500">合约匹配率</div><div className="mt-1">{replay.contract_match_rate_pct == null ? "-" : `${fmt(replay.contract_match_rate_pct)}%`}</div></div>
                        <div><div className="text-xs text-slate-500">缺失数据</div><div className="mt-1">{Array.isArray(replay.missing) ? replay.missing.length : 0}</div></div>
                      </div>
                    )}
                    <div className="mt-3 border-t border-slate-800 pt-3 text-xs leading-5 text-slate-400">
                      {instance === "1dte" ? (
                        <div className="mb-1 text-cyan-100/80">
                          到期映射：信号日后的下一美国交易日 · 期权到期日 {optionExpiryRange.length === 2 ? `${optionExpiryRange[0]} 至 ${optionExpiryRange[1]}` : "-"} · 信号日 {optionSignalRange.length === 2 ? `${optionSignalRange[0]} 至 ${optionSignalRange[1]}` : "-"}
                        </div>
                      ) : null}
                      标的 K 线覆盖：{Array.isArray(underlying.date_range) && underlying.date_range.length === 2 ? `${underlying.date_range[0]} 至 ${underlying.date_range[1]}` : "-"} · 真实交易日 {fmt(underlying.covered_real_days, 0)} / {fmt(underlying.required_real_days, 0)}
                      {Array.isArray(underlying.missing_real_days) && underlying.missing_real_days.length ? ` · 缺失 ${underlying.missing_real_days.length} 日：${underlying.missing_real_days.slice(0, 5).join("、")}${underlying.missing_real_days.length > 5 ? "…" : ""}` : ""}
                    </div>
                    {replay.dual_real && replay.execution_quality ? (
                      <div className="mt-3 grid grid-cols-2 gap-2 rounded-lg border border-amber-300/20 bg-amber-300/5 p-3 text-xs text-amber-100 md:grid-cols-4">
                        <div>成交时效：≤ {fmt(replay.execution_quality.max_fill_latency_minutes, 0)} 分钟</div>
                        <div>路径最大断档：≤ {fmt(replay.execution_quality.max_option_bar_gap_minutes, 0)} 分钟</div>
                        <div>拒绝延迟/缺失成交：{fmt(Number(replay.execution_quality.entries_rejected_stale_or_missing || 0) + Number(replay.execution_quality.exits_rejected_stale_or_missing || 0), 0)}</div>
                        <div>拒绝价格断档：{fmt(replay.execution_quality.price_paths_rejected_for_gaps, 0)}</div>
                      </div>
                    ) : null}
                    {Array.isArray(replay.trades) && replay.trades.length ? (
                      <details className="mt-3 border-t border-slate-800 pt-3">
                        <summary className="cursor-pointer text-sm font-medium text-emerald-100">逐笔真实回放明细（{replay.trades.length} 腿）</summary>
                        <div className="mt-3 overflow-x-auto">
                          <table className="min-w-[1500px] text-left text-xs">
                            <thead className="border-b border-slate-700 text-slate-400">
                              <tr>
                                <th className="px-2 py-2 font-medium">策略</th>
                                <th className="px-2 py-2 font-medium">合约</th>
                                <th className="px-2 py-2 font-medium">标的开仓信号（美东）</th>
                                <th className="px-2 py-2 font-medium">期权开仓成交（美东）</th>
                                <th className="px-2 py-2 font-medium">开仓原因</th>
                                <th className="px-2 py-2 font-medium">标的平仓信号（美东）</th>
                                <th className="px-2 py-2 font-medium">期权平仓成交（美东）</th>
                                <th className="px-2 py-2 font-medium">张数</th>
                                <th className="px-2 py-2 font-medium">估算净收益</th>
                                <th className="px-2 py-2 font-medium">平仓原因</th>
                              </tr>
                            </thead>
                            <tbody>
                              {replay.trades.map((trade: any, index: number) => (
                                <tr key={`${trade.option_symbol || "leg"}-${trade.entry_at || index}-${index}`} className="border-b border-slate-800/80 align-top text-slate-200">
                                  <td className="px-2 py-2">{trade.strategy || selectedCandidateKey}</td>
                                  <td className="px-2 py-2 whitespace-nowrap">{trade.option_symbol || "-"}</td>
                                  <td className="px-2 py-2 whitespace-nowrap">{replayEtTime(trade.entry_signal_at)}<br />{trade.underlying_entry_px == null ? "-" : `$${fmt(trade.underlying_entry_px)}`}</td>
                                  <td className="px-2 py-2 whitespace-nowrap" title={`成交来源：${trade.entry_price_source || "分钟开盘价"}；信号后 ${fmt(trade.entry_latency_seconds, 0)} 秒`} >{replayEtTime(trade.entry_at)}<br />${fmt(trade.entry_price)}</td>
                                  <td className="max-w-64 break-words px-2 py-2" title={replayEntryReasonTooltip(trade.entry_reason, trade.strategy || selectedCandidateKey)}>{replayEntryReasonLabel(trade.entry_reason, trade.strategy || selectedCandidateKey)}</td>
                                  <td className="px-2 py-2 whitespace-nowrap" title={trade.original_exit_signal_at && trade.original_exit_signal_at !== trade.exit_signal_at ? `原策略平仓信号：${replayEtTime(trade.original_exit_signal_at)}` : ""}>{replayEtTime(trade.underlying_exit_at || trade.exit_signal_at)}<br />{trade.underlying_exit_px == null ? "-" : `$${fmt(trade.underlying_exit_px)}`}</td>
                                  <td className="px-2 py-2 whitespace-nowrap" title={`成交来源：${trade.exit_price_source || "分钟开盘价"}；触发后 ${fmt(trade.exit_latency_seconds, 0)} 秒`}>{replayEtTime(trade.exit_at)}<br />${fmt(trade.exit_price)}</td>
                                  <td className="px-2 py-2">{fmt(trade.contracts, 0)}</td>
                                  <td className={`px-2 py-2 font-medium ${Number(trade.net_pnl ?? trade.gross_pnl) >= 0 ? "text-emerald-200" : "text-rose-200"}`} title={`毛收益 $${fmt(trade.gross_pnl)}；估算佣金 $${fmt(trade.estimated_commission)}；估算滑点 $${fmt(trade.estimated_slippage)}`}>{Number(trade.net_pnl ?? trade.gross_pnl) >= 0 ? "+" : ""}${fmt(trade.net_pnl ?? trade.gross_pnl)}</td>
                                  <td className="max-w-72 break-words px-2 py-2" title={trade.exit_reason || trade.reason || ""}>{replayExitReasonSummary(trade.exit_reason || trade.reason)}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </details>
                    ) : null}
                  </div>
                );
              })}
            </div>
          ) : (
            <div className="mt-4 rounded-lg border border-slate-700/70 bg-slate-950/35 p-4 text-sm text-slate-400">
              尚未运行当前候选的真实覆盖期验证。
            </div>
          )}
        </section>

        <div hidden={activeView !== "journal"} className="space-y-4">
          {instance === "0dte" && activeView === "journal" ? <QqqDailyResearchCard /> : null}
          <ShadowJournalCard
            assetClass="options"
            title="期权交易日志 / 影子账户分析"
            description="只分析期权成交记录；支持 CSV 历史导入，也支持只读读取当前券商期权订单。这里不启动 worker，也不会提交或撤销订单。"
          />
        </div>

        {error ? <div className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-4 py-3 text-sm text-rose-100">{error}</div> : null}
        {message ? <div className="rounded-lg border border-emerald-400/35 bg-emerald-500/10 px-4 py-3 text-sm text-emerald-100">{message}</div> : null}
        {activeView === "validation" && instance === "stock_options_swing" ? (
          <div className="rounded-lg border border-amber-300/35 bg-amber-300/10 px-4 py-3 text-sm text-amber-100">
            股票期权中长线会做粗略验证：用股票日线模拟入场信号，并用历史波动率近似 IV 的理论期权路径估算收益；这仍不是真实期权历史成交回测。审批需要人工确认，且不会启动 worker 或下单。
          </div>
        ) : null}

        {activeView === "validation" && cacheResults.length ? (
          <div className="rounded-lg border border-cyan-400/25 bg-cyan-500/10 px-4 py-3 text-xs text-cyan-100">
            <div className="font-semibold">
              服务器 K 线缓存：{instance === "stock_options_swing" ? `${cacheSymbols.length} 个股票 · 1d` : `${cacheSymbol} · ${cacheKline}`}
            </div>
            <div className="mt-2 grid grid-cols-1 gap-2 md:grid-cols-3 xl:grid-cols-4">
              {cacheResults.map((row) => (
                <div key={`${String(row.symbol || cacheSymbol)}-${String(row.days)}`} className={`rounded-md border p-2 ${row.ok === false ? "border-rose-300/30 bg-rose-500/10 text-rose-100" : "border-cyan-300/20 bg-slate-950/35"}`}>
                  <div>
                    <span className="font-mono">{String(row.symbol || cacheSymbol)}</span> · {row.days} 天 · {row.ok === false ? "失败" : row.repaired ? "已修复" : row.cached ? "已有缓存" : "已下载"}
                  </div>
                  <div className="mt-1 text-cyan-100/75">{row.ok === false ? String(row.error || "-") : `${fmt(row.bar_count, 0)} 根`}</div>
                </div>
              ))}
            </div>
          </div>
        ) : null}

        <section className="grid grid-cols-1 gap-4 xl:grid-cols-3" hidden={activeView !== "validation"}>
          <div className="panel">
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="section-title">运行状态</div>
                <p className="mt-1 text-xs text-slate-500">异步任务进度和最近一次 Lab 结果。</p>
              </div>
              <span className={`rounded-full border px-2 py-1 text-xs ${toneClass(task?.status || latestRun?.status || "pending")}`}>
                {task?.status || latestRun?.status || "未运行"}
              </span>
            </div>
            <div className="mt-4">
              <div className="flex items-end justify-between gap-3">
                <div>
                  <div className="text-2xl font-semibold text-slate-100">{fmt(progressPct, 0)}%</div>
                  <div className="mt-1 text-xs text-slate-500">{task?.progress_stage || task?.progress_text || latestRun?.run_id || "等待创建任务"}</div>
                </div>
                <div className="text-right text-xs text-slate-500">
                  <div>通过 {passedCount}</div>
                  <div>阻断 {blockedCount}</div>
                </div>
              </div>
              <div className="mt-3 h-2 overflow-hidden rounded-full bg-slate-950/70">
                <div className="h-full rounded-full bg-cyan-300 transition-all" style={{ width: `${progressPct}%` }} />
              </div>
              {task?.task_id ? <div className="mt-3 break-all font-mono text-xs text-slate-500">{task.task_id}</div> : null}
            </div>
          </div>

          <div className="panel">
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="section-title">数据质量</div>
                <p className="mt-1 text-xs text-slate-500">日志、ledger、推荐快照与配置完整性。</p>
              </div>
              <span className={`rounded-full border px-2 py-1 text-xs ${toneClass(dataQuality?.ok ? "ok" : "warn")}`}>
                {dataQuality?.ok ? "可进入研究" : "需检查"}
              </span>
            </div>
            <div className="mt-4 grid grid-cols-2 gap-2">
              {summaryCards.map((item) => (
                <div key={item.label} className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <div className="text-xs text-slate-500">{item.label}</div>
                  <div className="mt-1 text-lg font-semibold text-slate-100">{item.value}</div>
                </div>
              ))}
            </div>
          </div>

          <div className="panel">
            <div className="flex items-start justify-between gap-3">
              <div>
                <div className="section-title">审批状态</div>
                <p className="mt-1 text-xs text-slate-500">只写入草稿，不启动 worker。</p>
              </div>
              <span className={`rounded-full border px-2 py-1 text-xs ${toneClass(currentRunApproval ? "ok" : latestApproval ? "warn" : "pending")}`}>
                {currentRunApproval ? "本次已审批" : latestApproval ? "仅有历史审批" : "待审批"}
              </span>
            </div>
            {latestApproval ? (
              <div className="mt-4 space-y-3">
                <div className="rounded-lg border border-emerald-400/25 bg-emerald-500/10 p-3">
                  <div className="text-xs text-emerald-100/70">{currentRunApproval ? "本次审批候选" : "最近历史审批候选"}</div>
                  <div className="mt-1 break-all font-mono text-sm text-emerald-100">{latestApproval.candidate_id || "-"}</div>
                  {latestRunId && String(latestApproval.run_id || "") !== latestRunId ? (
                    <div className="mt-1 text-xs text-amber-100/80">来自历史运行：{String(latestApproval.run_id || "-")}</div>
                  ) : null}
                  <div className="mt-1 text-xs text-emerald-100/70">{latestApproval.diff?.length || 0} 个字段变化</div>
                </div>
                <button
                  type="button"
                  className="w-full rounded-xl border border-amber-300/40 bg-amber-300/10 px-3 py-2 text-xs font-semibold text-amber-100 disabled:opacity-50"
                  disabled={rollbackLoading}
                  onClick={() => void rollbackLastApproval()}
                >
                  {rollbackLoading ? "回滚中..." : "回滚上一版"}
                </button>
              </div>
            ) : (
              <div className="mt-4 rounded-lg border border-slate-700/70 bg-slate-950/35 p-3 text-sm text-slate-400">
                先选择一个验证通过的候选，再查看 diff 并确认写入。
              </div>
            )}
          </div>
        </section>

        <div hidden={activeView !== "diagnostics"}>
          <CorrelationHeatmap heatmap={latestRun?.correlation_heatmap || latestRun?.strategy_diagnostics?.correlation_heatmap} />
        </div>

        <section className="panel" hidden={activeView !== "diagnostics"}>
          <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="section-title">安全管线</div>
              <p className="mt-1 text-xs text-slate-500">前四步在 Lab 内完成；worker 与券商 API 始终保持 not_touched。</p>
            </div>
            <span className="tag-muted">
              {instanceLabel(instance)} · {activeStrategy?.label || "-"} · {activeResearchDimension?.label || "-"} · {activeGenerator?.label || "-"}
            </span>
          </div>
          <div className="grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-6">
            {PIPELINE.map((label, idx) => {
              const statusText =
                label === "智能体研究层"
                  ? pipelineStatus(latestRun, "智能体研究层")
                  : label === "回测与验证层"
                    ? pipelineStatus(latestRun, "确定性回测层")
                    : label === "人工确认 / 自动审批闸门"
                      ? pipelineStatus(latestRun, "人工确认 / 自动审批闸门")
                      : label === "QQQ 实盘 worker"
                        ? pipelineStatus(latestRun, "QQQ 实盘 worker")
                        : label === "券商 API 下单"
                          ? "not_touched"
                          : currentRunApproval
                            ? "draft_written"
                            : "pending";
              return (
                <div key={label} className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <div className="text-[11px] text-slate-500">Step {idx + 1}</div>
                  <div className="mt-1 min-h-10 text-sm font-semibold text-slate-100">{label}</div>
                  <div className={`mt-3 inline-flex rounded-full border px-2 py-0.5 text-[11px] ${toneClass(statusText)}`}>{statusText}</div>
                </div>
              );
            })}
          </div>
        </section>

        <section className="grid grid-cols-1 gap-4" hidden={activeView !== "diagnostics" && activeView !== "approvals"}>
          <div className="panel" hidden={activeView !== "diagnostics"}>
            <div className="mb-4 flex items-center justify-between gap-3">
              <div>
                <div className="section-title">数据质量明细</div>
                <p className="mt-1 text-xs text-slate-500">只显示真正需要你判断的输入健康状况。</p>
              </div>
              <span className="tag-muted">{checks.length} checks</span>
            </div>
            <div className="max-h-[24rem] space-y-2 overflow-auto pr-1">
              {checks.length ? (
                checks.map((check) => (
                  <div key={check.id || check.title} className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                    <div className="flex items-center justify-between gap-3">
                      <div className="text-sm font-semibold text-slate-100">{check.title || check.id}</div>
                      <span className={`rounded-full border px-2 py-0.5 text-[11px] ${toneClass(check.severity)}`}>{check.severity || "info"}</span>
                    </div>
                    <div className="mt-1 text-xs leading-5 text-slate-400">{check.detail || "-"}</div>
                  </div>
                ))
              ) : (
                <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3 text-sm text-slate-400">暂无数据质量结果。</div>
              )}
            </div>
          </div>

          <div className="panel" hidden={activeView !== "approvals"}>
            <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
              <div>
                <div className="section-title">发布到实战闭环</div>
                <p className="mt-1 text-xs text-slate-500">版本只在 Worker 实际写入运行态后才视为已加载；影子和回滚建议均不控制交易。</p>
              </div>
              <span className={`rounded-full border px-2 py-1 text-xs ${toneClass(deployment.version_match ? "ok" : deployment.state === "runtime_version_mismatch" ? "warn" : "pending")}`}>
                {deployment.label || "等待发布版本"}
              </span>
            </div>
            <div className="grid grid-cols-1 gap-3 xl:grid-cols-4">
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs text-slate-500">当前发布版本</div>
                <div className="mt-2 break-all font-mono text-sm text-slate-100">{deployment.expected_release?.release_id || "未发布"}</div>
                <div className="mt-2 text-xs text-slate-400">候选：{deployment.expected_release?.candidate_id || "-"}</div>
                <div className="mt-1 font-mono text-[11px] text-slate-500">{deployment.expected_release?.config_hash || ""}</div>
              </div>
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs text-slate-500">Worker 实际加载</div>
                <div className="mt-2 break-all font-mono text-sm text-slate-100">{deployment.runtime?.strategy_release_release_id || "尚未确认"}</div>
                <div className="mt-2 text-xs text-slate-400">运行状态：{deployment.control?.runtime?.process_alive || deployment.runtime?.worker_running ? "运行中" : "未检测到运行态"}</div>
                <div className="mt-1 font-mono text-[11px] text-slate-500">{deployment.runtime?.strategy_release_config_hash || ""}</div>
              </div>
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs text-slate-500">候选影子评估</div>
                <div className="mt-2 text-sm font-semibold text-slate-100">{deployment.shadow?.latest_trial ? "已完成最近一次" : "尚未运行"}</div>
                <div className="mt-2 text-xs leading-5 text-slate-400">{deployment.shadow?.latest_trial?.note || "在候选入口运行“只读影子评估”，不会写入配置或发送订单。"}</div>
                <div className="mt-2 border-t border-slate-800 pt-2 text-xs leading-5 text-cyan-100/80">
                  {deployment.shadow?.observation?.status === "not_armed"
                    ? "连续观察未设置"
                    : `连续观察：${fmt(deployment.shadow?.observation?.observation_days, 0)}/${fmt(deployment.shadow?.observation?.min_observation_days, 0)} 天，${fmt(deployment.shadow?.observation?.exit_signals, 0)}/${fmt(deployment.shadow?.observation?.min_closed_signals, 0)} 个逻辑平仓信号`}
                </div>
              </div>
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs text-slate-500">实盘结果与回滚建议</div>
                <div className="mt-2 text-sm font-semibold text-slate-100">
                  {deployment.live_feedback?.status === "ready" ? `${fmt(deployment.live_feedback?.gross_pnl_usd)} USD / ${fmt(deployment.live_feedback?.closed_legs, 0)} 腿` : "等待版本化成交"}
                </div>
                <div className={`mt-2 text-xs leading-5 ${deployment.rollback_advisory?.recommended ? "text-amber-100" : "text-slate-400"}`}>
                  {deployment.rollback_advisory?.message || "建议只供人工复核，系统不会自动回滚或控制 Worker。"}
                </div>
              </div>
            </div>
            <div className="mt-3 rounded-lg border border-cyan-400/20 bg-cyan-950/10 p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <div className="text-sm font-semibold text-cyan-100">版本加载确认与受控切换</div>
                  <p className="mt-1 text-xs leading-5 text-slate-400">
                    发布版本先记录为目标版本，Worker 只会在受控请求和安全点同时满足时切换；已有持仓会保留归属信息并参与恢复校验。
                  </p>
                </div>
                <span className={`rounded-full border px-2 py-1 text-xs ${toneClass(deployment.control?.version_loaded ? "ok" : "pending")}`}>
                  {deployment.control?.version_loaded ? "版本已加载确认" : "等待 Worker 加载确认"}
                </span>
              </div>
              <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
                <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <div className="text-xs text-slate-500">持仓归属</div>
                  <div className="mt-2 text-sm font-semibold text-slate-100">
                    {deployment.control?.position_ownership === "owned"
                      ? "已确认属于当前账户与实例"
                      : deployment.control?.position_ownership === "none"
                        ? "当前无待恢复持仓"
                        : deployment.control?.position_ownership === "foreign"
                          ? "发现其他账户或实例持仓"
                          : "归属待确认"}
                  </div>
                  <div className="mt-1 text-xs leading-5 text-slate-400">{deployment.control?.switch_reason || "等待控制状态"}</div>
                </div>
                <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <div className="text-xs text-slate-500">恢复流程</div>
                  <div className="mt-2 text-sm font-semibold text-slate-100">
                    {deployment.control?.restore?.state === "ready"
                      ? "可按归属快照恢复"
                      : deployment.control?.restore?.state === "blocked"
                        ? "归属校验未通过"
                        : "无待恢复状态"}
                  </div>
                  <div className="mt-1 text-xs leading-5 text-slate-400">
                    Worker 重启或切换时会核对账户、券商、实例和持仓快照；核对失败会保持旧版本。
                  </div>
                </div>
                <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                  <div className="text-xs text-slate-500">受控切换</div>
                  <div className="mt-2 flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      className="btn-primary text-xs"
                      disabled={
                        switchLoading ||
                        Boolean(deployment.control?.version_loaded) ||
                        !Boolean(deployment.control?.switch_allowed) ||
                        ["requested", "applied"].includes(String(deployment.control?.request?.state || ""))
                      }
                      onClick={() => void requestControlledSwitch()}
                    >
                      {switchLoading ? "提交中..." : "请求加载已发布版本"}
                    </button>
                    {deployment.control?.request?.state ? (
                      <span className="text-xs text-slate-400">请求状态：{deployment.control.request.state}</span>
                    ) : null}
                  </div>
                  <div className="mt-2 text-xs leading-5 text-slate-400">
                    {deployment.control?.version_loaded
                      ? "当前运行版本与发布版本一致，无需再次切换。"
                      : deployment.control?.position_ownership === "foreign" || deployment.control?.position_ownership === "unverified"
                        ? "持仓归属未确认，系统会禁用切换。"
                        : "切换请求会使用‘保留已归属持仓’策略。"}
                  </div>
                </div>
              </div>
            </div>
            {Array.isArray(deployment.comparison?.versions) && deployment.comparison.versions.length ? (
              <div className="mt-3 overflow-x-auto rounded-lg border border-slate-700/70 bg-slate-950/35">
                <table className="min-w-[760px] text-left text-xs">
                  <thead className="table-head"><tr><th className="px-3 py-2">版本</th><th className="px-3 py-2">候选</th><th className="px-3 py-2">历史验证收益</th><th className="px-3 py-2">历史闭合</th><th className="px-3 py-2">实盘毛收益</th><th className="px-3 py-2">实盘胜率</th></tr></thead>
                  <tbody>
                    {deployment.comparison.versions.map((row: any) => (
                      <tr key={row.release_id} className="border-t border-slate-800">
                        <td className="px-3 py-2 font-mono text-slate-200">{row.release_id || "-"}{row.is_current ? "（当前）" : ""}</td>
                        <td className="px-3 py-2 text-slate-300">{row.candidate_id || "-"}</td>
                        <td className="px-3 py-2 text-slate-300">{row.validation_avg_return_pct == null ? "-" : `${fmt(row.validation_avg_return_pct)}%`}</td>
                        <td className="px-3 py-2 text-slate-300">{fmt(row.validation_closed_trades, 0)}</td>
                        <td className="px-3 py-2 text-slate-300">{row.live_gross_pnl_usd == null ? "等待版本化成交" : `$${fmt(row.live_gross_pnl_usd)}`}</td>
                        <td className="px-3 py-2 text-slate-300">{row.live_win_rate_pct == null ? "-" : `${fmt(row.live_win_rate_pct)}%`}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
            {Array.isArray(deployment.comparison?.market_regime_breakdown) && deployment.comparison.market_regime_breakdown.length ? (
              <div className="mt-3 text-xs leading-5 text-slate-400">行情状态拆分来自历史验证：{deployment.comparison.market_regime_breakdown.map((row: any) => `${row.scenario || row.label || "行情"} ${row.closed_trades ?? row.trades ?? 0} 笔`).join(" · ")}</div>
            ) : null}
          </div>

          <div className="panel" hidden={activeView !== "approvals"}>
            <div className="mb-4 flex items-center justify-between gap-3">
              <div>
                <div className="section-title">运行与审批记录</div>
                <p className="mt-1 text-xs text-slate-500">用下拉选择历史记录，下面显示中文摘要。</p>
              </div>
              <span className="tag-muted">{runs.length} 次运行 / {approvalHistory.length} 次审批</span>
            </div>

            <select className="input-base" value={selectedRecord} onChange={(event) => selectRecord(event.target.value)} aria-label="选择运行或审批记录">
              <option value="latest">最近运行：{runSummary(latestRun)}</option>
              {runs.map((item) => (
                <option key={`run:${item.run_id}`} value={`run:${item.run_id}`}>
                  运行：{runSummary(item)}
                </option>
              ))}
              {approvalHistory.map((item) => (
                <option key={`approval:${item.approval_id}`} value={`approval:${item.approval_id}`}>
                  审批：{approvalSummary(item)}
                </option>
              ))}
            </select>

            <div className="mt-4 grid grid-cols-1 gap-3 lg:grid-cols-2">
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs font-semibold text-slate-400">运行摘要</div>
                <div className="mt-2 text-sm font-semibold text-slate-100">{runSummary(latestRun)}</div>
                <div className="mt-2 grid grid-cols-3 gap-2 text-xs">
                  <div>
                    <div className="text-slate-500">状态</div>
                    <div className="mt-1 text-slate-200">{statusLabel(latestRun?.status)}</div>
                  </div>
                  <div>
                    <div className="text-slate-500">候选</div>
                    <div className="mt-1 text-slate-200">{candidates.length || 0}</div>
                  </div>
                  <div>
                    <div className="text-slate-500">通过</div>
                    <div className="mt-1 text-slate-200">{passedCount}</div>
                  </div>
                </div>
                <div className="mt-2 break-all font-mono text-[11px] text-slate-500">{latestRun?.run_id || "暂无 run_id"}</div>
              </div>

              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs font-semibold text-slate-400">审批摘要</div>
                <div className="mt-2 text-sm font-semibold text-slate-100">{approvalSummary(selectedApproval)}</div>
                <div className="mt-2 grid grid-cols-2 gap-2 text-xs">
                  <div>
                    <div className="text-slate-500">字段变化</div>
                    <div className="mt-1 text-slate-200">{selectedApproval?.diff?.length || 0}</div>
                  </div>
                  <div>
                    <div className="text-slate-500">写入目标</div>
                    <div className="mt-1 truncate text-slate-200">{selectedApproval?.live_config_path ? "live_worker_config" : "-"}</div>
                  </div>
                </div>
                <div className="mt-2 break-all font-mono text-[11px] text-slate-500">{selectedApproval?.approval_id || "暂无 approval_id"}</div>
              </div>
            </div>

            {selectedApproval ? (
              <div className="mt-4 rounded-lg border border-emerald-400/25 bg-emerald-500/10 p-3">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div>
                    <div className="text-sm font-semibold text-emerald-100">审批通过候选快照</div>
                    <div className="mt-1 text-xs leading-5 text-emerald-100/75">
                      展示这条审批真正写入后的策略参数；只显示策略相关字段，不展示 API key、token 或账户信息。
                    </div>
                  </div>
                  <span className="rounded-full border border-emerald-300/35 bg-emerald-300/10 px-2 py-0.5 text-xs text-emerald-100">
                    {selectedApprovalSnapshotRows.length} 个参数
                  </span>
                </div>

                {Object.keys(selectedApprovalValidation).length ? (
                  <div className="mt-3 grid grid-cols-2 gap-2 text-xs md:grid-cols-4">
                    <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
                      <div className="text-emerald-100/60">平均资金效率</div>
                      <div className="mt-1 font-semibold text-emerald-50">
                        {selectedApprovalValidation.avg_capital_return_pct === null || selectedApprovalValidation.avg_capital_return_pct === undefined
                          ? selectedApprovalValidation.avg_return_pct === null || selectedApprovalValidation.avg_return_pct === undefined
                            ? "-"
                            : `${fmt(selectedApprovalValidation.avg_return_pct)}%`
                          : `${fmt(selectedApprovalValidation.avg_capital_return_pct)}%`}
                      </div>
                    </div>
                    <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
                      <div className="text-emerald-100/60">闭合交易</div>
                      <div className="mt-1 font-semibold text-emerald-50">
                        {fmt(selectedApprovalValidation.total_closed_trades ?? selectedApprovalValidation.min_closed_trades, 0)}
                      </div>
                    </div>
                    <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
                      <div className="text-emerald-100/60">最大回撤</div>
                      <div className="mt-1 font-semibold text-emerald-50">{fmt(selectedApprovalValidation.worst_drawdown_usd)}</div>
                    </div>
                    <div className="rounded-md border border-emerald-300/20 bg-slate-950/35 p-2">
                      <div className="text-emerald-100/60">最长连亏</div>
                      <div className="mt-1 font-semibold text-emerald-50">{fmt(selectedApprovalValidation.max_consecutive_losses, 0)}</div>
                    </div>
                  </div>
                ) : null}

                <div className="mt-3 grid grid-cols-1 gap-3 xl:grid-cols-[0.9fr_1.1fr]">
                  <div className="rounded-lg border border-emerald-300/20 bg-slate-950/35 p-3">
                    <div className="mb-2 flex items-center justify-between gap-2">
                      <div className="text-xs font-semibold text-emerald-100">本次写入字段</div>
                      <span className="text-[11px] text-emerald-100/60">{selectedApprovalPatchRows.length} 项</span>
                    </div>
                    <div className="max-h-72 overflow-auto rounded-md border border-slate-800">
                      <table className="min-w-full text-left text-xs">
                        <thead className="table-head">
                          <tr>
                            <th className="px-2 py-1.5">字段</th>
                            <th className="px-2 py-1.5">含义</th>
                            <th className="px-2 py-1.5">写入值</th>
                          </tr>
                        </thead>
                        <tbody>
                          {selectedApprovalPatchRows.length ? (
                            selectedApprovalPatchRows.map((row) => (
                              <tr key={`approval-patch-${row.field}`} className="border-t border-slate-800">
                                <td className="px-2 py-1.5 font-mono text-emerald-100">{row.field}</td>
                                <td className="px-2 py-1.5 text-slate-300">{fieldLabel(row.field)}</td>
                                <td className="px-2 py-1.5 font-mono text-slate-100">{inlineValue(row.after)}</td>
                              </tr>
                            ))
                          ) : (
                            <tr>
                              <td className="px-2 py-3 text-slate-400" colSpan={3}>
                                这条审批没有保存单独 patch；请看右侧完整快照。
                              </td>
                            </tr>
                          )}
                        </tbody>
                      </table>
                    </div>
                  </div>

                  <div className="rounded-lg border border-emerald-300/20 bg-slate-950/35 p-3">
                    <div className="mb-2 flex items-center justify-between gap-2">
                      <div className="text-xs font-semibold text-emerald-100">审批后完整策略参数</div>
                      <span className="text-[11px] text-emerald-100/60">高亮为本次变化</span>
                    </div>
                    <div className="max-h-72 overflow-auto rounded-md border border-slate-800">
                      <table className="min-w-[720px] text-left text-xs">
                        <thead className="table-head">
                          <tr>
                            <th className="px-2 py-1.5">字段</th>
                            <th className="px-2 py-1.5">含义</th>
                            <th className="px-2 py-1.5">审批前</th>
                            <th className="px-2 py-1.5">审批后</th>
                          </tr>
                        </thead>
                        <tbody>
                          {selectedApprovalSnapshotRows.length ? (
                            selectedApprovalSnapshotRows.map((row) => (
                              <tr
                                key={`approval-snapshot-${row.field}`}
                                className={`border-t border-slate-800 ${row.changed ? "bg-emerald-400/10" : ""}`}
                              >
                                <td className="px-2 py-1.5 font-mono text-emerald-100">{row.field}</td>
                                <td className="px-2 py-1.5 text-slate-300">{fieldLabel(row.field)}</td>
                                <td className="px-2 py-1.5 font-mono text-slate-400">{row.changed ? inlineValue(row.before) : "-"}</td>
                                <td className="px-2 py-1.5 font-mono text-slate-100">{inlineValue(row.after)}</td>
                              </tr>
                            ))
                          ) : (
                            <tr>
                              <td className="px-2 py-3 text-slate-400" colSpan={4}>
                                这条历史审批没有可展示的策略参数快照。
                              </td>
                            </tr>
                          )}
                        </tbody>
                      </table>
                    </div>
                  </div>
                </div>
              </div>
            ) : null}
          </div>
        </section>

      <section className="panel" hidden={activeView !== "validation"}>
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div>
            <div className="section-title">候选参数与验证结果</div>
            <p className="mt-1 text-xs text-slate-500">核对参数、样本口径与验证结果；发布差异与人工批准统一在“发布与运行”中完成。</p>
          </div>
          <span className="tag-muted">{candidates.length} candidates</span>
        </div>

        {candidates.length ? (
          <div className="mb-4 rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="text-sm font-semibold text-slate-100">候选入口</div>
                <div className="mt-1 text-xs text-slate-500">
                  点击一个候选后，下方只展示该候选的完整详情、诊断和 diff 入口。
                </div>
              </div>
              <span className="tag-muted">不会触发下单</span>
            </div>
            <div className="grid gap-3 lg:grid-cols-3">
              {candidates.map((candidate) => {
                const cid = String(candidate.candidate_id || "");
                const passed = Boolean(candidate.validation?.passed);
                const selected = String(selectedCandidate?.candidate_id || "") === cid;
                const currentApproval = approvalForCandidate(cid, true);
                const historicalApproval = !currentApproval ? approvalForCandidate(cid, false) : null;
                const hasEdit = Boolean(candidateEdits[cid]);
                const comboText = candidateComboText(candidate);
                const legTpText = candidateLegTpText(candidate);
                const legSlText = candidateLegSlText(candidate);
                const summaryLabels = candidateSummaryLabels(candidate);
                const summary = candidate.validation?.summary || {};
                return (
                  <div
                    key={`${cid}-entry`}
                    role="button"
                    tabIndex={0}
                    onClick={() => setSelectedCandidateId(cid)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        setSelectedCandidateId(cid);
                      }
                    }}
                    className={`min-w-0 cursor-pointer rounded-lg border p-4 transition ${
                      selected
                        ? "border-cyan-300/70 bg-cyan-400/10 shadow-[0_0_0_1px_rgba(103,232,249,0.22)]"
                        : "border-slate-700 bg-slate-950/45 hover:border-cyan-400/45 hover:bg-slate-950/70"
                    }`}
                  >
                    <div className="flex items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="truncate text-base font-semibold text-slate-100">{candidate.title || cid}</div>
                        <div className="mt-1 truncate font-mono text-[10px] text-slate-500">{cid}</div>
                      </div>
                      <span className={`shrink-0 rounded-full border px-2 py-0.5 text-xs ${toneClass(passed ? "passed" : "blocked")}`}>
                        {passed ? "通过" : "未通过"}
                      </span>
                    </div>

                    <div className="mt-3 grid grid-cols-2 gap-2 text-xs">
                      <div className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                        <div className="text-slate-500">{summaryLabels.primary}</div>
                        <div className="mt-1 font-mono text-slate-200">{candidateStepText(candidate)}</div>
                      </div>
                      <div className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                        <div className="text-slate-500">{summaryLabels.combo}</div>
                        <div className="mt-1 text-slate-200">{comboText.tp} / {comboText.sl}</div>
                      </div>
                      <div className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                        <div className="text-slate-500">{summaryLabels.detail}</div>
                        <div className="mt-1 text-slate-200">{legTpText[0]}</div>
                        <div className="mt-1 text-slate-500">{legTpText[1]}</div>
                      </div>
                      <div className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                        <div className="text-slate-500">{summaryLabels.risk}</div>
                        <div className="mt-1 text-slate-200">
                          {instance === "stock_options_swing" ? fmt(candidateWorstDrawdown(candidate)) : legSlText.sl}
                        </div>
                        <div className="mt-1 text-slate-500">
                          {instance === "stock_options_swing" ? `连亏 ${fmt(candidateMaxConsecutiveLosses(candidate), 0)}` : legSlText.note}
                        </div>
                      </div>
                    </div>

                    <div className="mt-3 grid grid-cols-3 gap-2 text-[11px] text-slate-300">
                      {candidateEntryValidationWindows(candidate).map(({ label, row }, index) => (
                        <div key={`${cid}-entry-${label}-${index}`} className="rounded-md border border-slate-800 bg-slate-950/35 p-2">
                          <div className="text-slate-500">{label}</div>
                          <div className="mt-1">{validationWindowReturnTextForRow(row)}</div>
                          <div className="mt-1 text-[10px] text-slate-500">窗口资金效率</div>
                          <div className="mt-1 text-[10px] text-slate-500">{validationWindowSubtextForRow(row)}</div>
                        </div>
                      ))}
                    </div>

                    <div className="mt-3 flex flex-wrap items-center gap-2">
                      {selected ? <span className="rounded-full border border-cyan-300/35 bg-cyan-400/10 px-2 py-1 text-xs text-cyan-100">当前详情</span> : null}
                      {hasEdit ? <span className="rounded-full border border-amber-300/35 bg-amber-300/10 px-2 py-1 text-xs text-amber-100">本地已编辑</span> : null}
                      {currentApproval ? <span className="rounded-full border border-emerald-400/35 bg-emerald-400/10 px-2 py-1 text-xs text-emerald-100">本次已审批</span> : null}
                      {historicalApproval ? <span className="rounded-full border border-amber-300/35 bg-amber-300/10 px-2 py-1 text-xs text-amber-100">历史审批</span> : null}
                    </div>

                    <div className="mt-4 flex flex-wrap gap-2">
                      <button
                        type="button"
                        className="btn-secondary text-xs"
                        onClick={(event) => {
                          event.stopPropagation();
                          setSelectedCandidateId(cid);
                        }}
                      >
                        查看详情
                      </button>
                      <button
                        type="button"
                        className="btn-secondary text-xs"
                        onClick={(event) => {
                          event.stopPropagation();
                          openCandidateEdit(candidate);
                        }}
                      >
                        编辑字段
                      </button>
                      <button
                        type="button"
                        className="btn-secondary text-xs"
                        disabled={running || Boolean(approvingId) || Boolean(diffLoadingId)}
                        onClick={(event) => {
                          event.stopPropagation();
                          void previewDiff(cid, false);
                        }}
                      >
                        发布预览
                      </button>
                      <button
                        type="button"
                        className="rounded-xl border border-cyan-300/35 bg-cyan-400/10 px-3 py-2 text-xs font-semibold text-cyan-100 disabled:opacity-50"
                        disabled={running || Boolean(revalidatingId)}
                        onClick={(event) => {
                          event.stopPropagation();
                          void revalidateCandidate(cid);
                        }}
                      >
                        {revalidatingId === cid ? "重新验证中..." : "重新验证"}
                      </button>
                      {instance === "0dte" ? (
                        <button
                          type="button"
                          className="rounded-xl border border-fuchsia-300/40 bg-fuchsia-400/10 px-3 py-2 text-xs font-semibold text-fuchsia-100 disabled:opacity-50"
                          disabled={running || Boolean(autoTuningId) || hasEdit || !!candidate.plan_origin || candidate.strategy_config?.strategy_variant === "oa_orb_credit_60m_0dte"}
                          title={hasEdit ? "请先重新验证本地编辑，再开始一键调参" : "围绕当前候选自动搜索参数并进行多窗口复验"}
                          onClick={(event) => {
                            event.stopPropagation();
                            void autoTuneCandidate(cid);
                          }}
                        >
                          {autoTuningId === cid ? "一键调参中..." : "一键调参"}
                        </button>
                      ) : null}
                      {instance === "0dte" || instance === "1dte" ? (
                        <button
                          type="button"
                          className="rounded-xl border border-emerald-300/35 bg-emerald-400/10 px-3 py-2 text-xs font-semibold text-emerald-100 disabled:opacity-50"
                          onClick={(event) => {
                            event.stopPropagation();
                            setSelectedCandidateId(cid);
                            setActiveView("replay");
                          }}
                        >
                          打开真实回放
                        </button>
                      ) : null}
                      {instance === "0dte" || instance === "1dte" ? (
                        <button
                          type="button"
                          className="rounded-xl border border-violet-300/35 bg-violet-400/10 px-3 py-2 text-xs font-semibold text-violet-100 disabled:opacity-50"
                          disabled={Boolean(shadowTrialId) || !passed || hasEdit}
                          onClick={(event) => {
                            event.stopPropagation();
                            void runShadowTrial(cid);
                          }}
                        >
                          {shadowTrialId === cid ? "影子评估中..." : "只读影子评估"}
                        </button>
                      ) : null}
                      {instance === "0dte" || instance === "1dte" ? (
                        <button
                          type="button"
                          className="rounded-xl border border-amber-300/35 bg-amber-300/10 px-3 py-2 text-xs font-semibold text-amber-100 disabled:opacity-50"
                          disabled={Boolean(shadowObservationId) || !passed || hasEdit}
                          onClick={(event) => {
                            event.stopPropagation();
                            void armShadowObservation(cid);
                          }}
                        >
                          {shadowObservationId === cid ? "设置中..." : "连续影子观察"}
                        </button>
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        ) : null}

        {candidates.some((candidate) => Array.isArray(candidate.validation?.summary?.parameter_matrix) && candidate.validation.summary.parameter_matrix.length) ? (
          <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <div className="text-sm font-semibold text-slate-100">参数敏感性矩阵</div>
                <div className="mt-1 text-xs text-slate-500">按候选实际改动字段横向比较多窗口平均资金效率、闭合笔数和主要拦截原因。</div>
              </div>
              <span className="tag-muted">研究参考</span>
            </div>
            <div className="table-shell overflow-auto rounded-lg">
              <table className="min-w-[980px] text-left text-xs">
                <thead className="table-head">
                  <tr>
                    <th className="px-3 py-2">候选</th>
                    <th className="px-3 py-2">字段</th>
                    <th className="px-3 py-2">取值</th>
                    <th className="px-3 py-2">多窗口平均资金效率</th>
                    <th className="px-3 py-2">闭合</th>
                    <th className="px-3 py-2">主因</th>
                  </tr>
                </thead>
                <tbody>
                  {candidates.flatMap((candidate) => {
                    const cid = String(candidate.candidate_id || "");
                    const rows = Array.isArray(candidate.validation?.summary?.parameter_matrix) ? candidate.validation.summary.parameter_matrix : [];
                    return rows.map((row: any, idx: number) => (
                      <tr key={`${cid}-matrix-${idx}`} className="border-t border-slate-800">
                        <td className="px-3 py-2">
                          <button
                            type="button"
                            className="text-left font-semibold text-cyan-100 hover:text-cyan-50"
                            onClick={() => setSelectedCandidateId(cid)}
                          >
                            {candidate.title || cid}
                          </button>
                          <div className="font-mono text-[10px] text-slate-500">{cid}</div>
                        </td>
                        <td className="px-3 py-2 text-slate-200">{fieldLabel(row.field)}</td>
                        <td className="px-3 py-2 font-mono text-slate-300">{inlineValue(row.value)}</td>
                        <td className="px-3 py-2 text-slate-200">{row.avg_capital_return_pct === null || row.avg_capital_return_pct === undefined ? "-" : `${fmt(row.avg_capital_return_pct)}%`}</td>
                        <td className="px-3 py-2 text-slate-200">{fmt(row.total_closed_trades, 0)}</td>
                        <td className="px-3 py-2 text-slate-400">{noTradeReasonLabel(row.primary_no_trade_reason)}</td>
                      </tr>
                    ));
                  })}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}

        <div className="grid gap-4">
          {selectedCandidate ? (
            [selectedCandidate].map((candidate) => {
              const validation = candidate.validation || {};
              const passed = Boolean(validation.passed);
              const cid = String(candidate.candidate_id || "");
              const currentApproval = approvalForCandidate(cid, true);
              const historicalApproval = !currentApproval ? approvalForCandidate(cid, false) : null;
              const hasEdit = Boolean(candidateEdits[cid]);
              const summary = validation.summary || {};
              const totalClosedTrades = candidateTotalClosedTrades(candidate);
              const minimumClosedTrades = candidateMinimumClosedTrades(candidate);
              const noTradeWindows = candidateNoTradeWindows(candidate);
              const averageTradePnl = candidateMetricAverage(candidate, "avg_trade_pnl_usd", "avg_trade_pnl_usd");
              const averageWin = candidateMetricAverage(candidate, "avg_win_usd", "avg_win_usd");
              const averageLoss = candidateMetricAverage(candidate, "avg_loss_usd", "avg_loss_usd");
              const averagePayoff = candidateMetricAverage(candidate, "avg_payoff_ratio", "payoff_ratio");
              const averageProfitFactor = candidateMetricAverage(candidate, "avg_profit_factor", "profit_factor");
              const averageTradesPerDay = candidateMetricAverage(candidate, "avg_trades_per_day", "trades_per_day");
              const averageDailyReturn = candidateMetricAverage(candidate, "avg_daily_return_pct", "avg_daily_return_pct");
              const averageCostTurnover = candidateMetricAverage(candidate, "avg_cost_turnover_return_pct", "cost_turnover_return_pct");
              const worstDrawdown = candidateWorstDrawdown(candidate);
              const maxConsecutiveLosses = candidateMaxConsecutiveLosses(candidate);
              const hasValidationTradeDetails = (validation.rows || []).some((row) => Array.isArray(row.metrics?.trade_details) && row.metrics.trade_details.length > 0);
              const hasResearchControls = Boolean(candidate.research_controls && typeof candidate.research_controls === "object" && Object.keys(candidate.research_controls).length);
              const aggregateSuggestions = suggestedAdjustments(summary.suggested_adjustments);
              const hasSwingDiagnostics =
                instance === "stock_options_swing" &&
                (aggregateSuggestions.length > 0 ||
                  Boolean(summary.primary_no_trade_reason) ||
                  Boolean((validation.rows || []).some((row) => row.metrics?.diagnostics || row.metrics?.symbols_no_trade?.length || row.metrics?.symbols_skipped?.length)));
              const hasIntradayDiagnostics =
                instance !== "stock_options_swing" &&
                (aggregateSuggestions.length > 0 ||
                  Boolean(summary.primary_no_trade_reason) ||
                  Boolean(summary.scenario_breakdown?.length) ||
                  Boolean((validation.rows || []).some((row) =>
                    diagnosticsFromMetrics(row.metrics).top_blockers?.length ||
                    row.metrics?.scenario_breakdown?.length ||
                    row.metrics?.longest_loss_streak_trades?.length
                  )));
              return (
                <div key={cid} className="min-w-0 rounded-lg border border-slate-700/70 bg-slate-950/35 p-4">
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div>
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="text-base font-semibold text-slate-100">{candidate.title || cid}</h2>
                        <span className={`rounded-full border px-2 py-0.5 text-xs ${toneClass(passed ? "passed" : "blocked")}`}>
                          {passed ? "验证通过" : "验证未通过"}
                        </span>
                        {candidate.validation?.mode === "real_option_walk_forward" ? (
                          <span className="rounded-full border border-cyan-400/35 bg-cyan-400/10 px-2 py-0.5 text-xs text-cyan-100">
                            真实期权 · Walk-forward
                          </span>
                        ) : null}
                        {validation.mode === "real_option_required_for_1dte" ? (
                          <span className="rounded-full border border-amber-300/35 bg-amber-300/10 px-2 py-0.5 text-xs text-amber-100">
                            1DTE 真实行情验证必需
                          </span>
                        ) : null}
                        {candidate.validation?.mode === "real_option_walk_forward" ? (
                          <span className={`rounded-full border px-2 py-0.5 text-xs ${toneClass(candidate.validation?.holdout_passed ? "passed" : "blocked")}`}>
                            隔离测试 {candidate.validation?.holdout_passed ? "通过" : "未通过"}
                          </span>
                        ) : null}
                        <span className="rounded-full border border-slate-600 bg-slate-800/70 px-2 py-0.5 text-xs text-slate-300">
                          {actionLabel(candidate.agent_action)}
                        </span>
                        {candidate.generator ? (
                          <span className="rounded-full border border-cyan-400/30 bg-cyan-400/10 px-2 py-0.5 text-xs text-cyan-100">
                            {candidate.generator === "tradingagents" ? "TradingAgents" : "规则生成"}
                          </span>
                        ) : null}
                        {currentApproval ? (
                          <span className="rounded-full border border-emerald-400/35 bg-emerald-400/10 px-2 py-0.5 text-xs text-emerald-100">
                            本次已审批
                          </span>
                        ) : null}
                        {hasEdit ? (
                          <span className="rounded-full border border-amber-300/35 bg-amber-300/10 px-2 py-0.5 text-xs text-amber-100">
                            本地已编辑
                          </span>
                        ) : null}
                        {historicalApproval ? (
                          <span className="rounded-full border border-amber-300/35 bg-amber-300/10 px-2 py-0.5 text-xs text-amber-100">
                            历史审批
                          </span>
                        ) : null}
                      </div>
                      <div className="mt-1 text-xs text-slate-500">confidence {fmt(Number(candidate.confidence || 0) * 100, 0)}%</div>
                      {candidate.validation?.mode === "real_option_walk_forward" ? (
                        <div className="mt-1 text-xs text-cyan-100/75">
                          滚动验证 {candidate.validation?.selection_passed ? "通过" : "未通过"} · 最终 holdout 独立评估
                          {candidate.validation?.holdout?.metrics?.return_pct != null ? ` · holdout ${fmt(Number(candidate.validation.holdout.metrics.return_pct), 2)}%` : ""}
                        </div>
                      ) : null}
                      {run?.auto_tune && String(run.run_id || "") === String(latestRunId || "") ? (
                        <div className="mt-1 text-xs text-fuchsia-200/80">
                          一键调参：复验 {run.auto_tune.attempts?.length || 0} 组，选择第 {run.auto_tune.selected_rank || "-"} 组
                          {run.auto_tune.validation_mode === "real_option_walk_forward" ? (
                            <span className="ml-2 text-cyan-200">· 真实期权 Walk-forward</span>
                          ) : null}
                          {run.auto_tune.validation_mode === "real_option_walk_forward" ? (
                            <span className={`ml-2 ${run.auto_tune.selected_holdout_passed ? "text-emerald-200" : "text-amber-200"}`}>
                              · 隔离测试 {run.auto_tune.selected_holdout_passed ? "通过" : "未通过"}
                            </span>
                          ) : null}
                          {run.auto_tune.selected_cost_stress?.length ? (
                            <span className="ml-2 text-slate-400">
                              · 成本压力 {run.auto_tune.selected_cost_stress.every((item) => item?.passed) ? "通过" : "未通过"}
                            </span>
                          ) : null}
                          {run.auto_tune.selected_robustness?.worst_return_pct != null ? (
                            <span className="ml-2 text-slate-400">
                              · 最差窗口 {fmt(Number(run.auto_tune.selected_robustness.worst_return_pct), 2)}%
                            </span>
                          ) : null}
                          {run.auto_tune.journal_feedback?.available ? (
                            <span className="ml-2 text-slate-400">· 已纳入复盘约束</span>
                          ) : null}
                        </div>
                      ) : null}
                    </div>
                    <div className="flex w-full flex-wrap gap-2 sm:w-auto">
                      <button
                        type="button"
                        className="btn-secondary text-xs"
                        onClick={() => openCandidateEdit(candidate)}
                      >
                        编辑字段
                      </button>
                      <button
                        type="button"
                        className="btn-secondary text-xs"
                        disabled={running || !passed || Boolean(approvingId) || Boolean(diffLoadingId) || hasEdit}
                        onClick={() => void previewDiff(cid, false)}
                      >
                        {hasEdit ? "先重新验证编辑" : diffLoadingId === cid ? "读取差异..." : "查看发布差异"}
                      </button>
                      <button
                        type="button"
                        className="rounded-xl border border-cyan-300/35 bg-cyan-400/10 px-3 py-2 text-xs font-semibold text-cyan-100 disabled:opacity-50"
                        disabled={running || Boolean(revalidatingId)}
                        onClick={() => void revalidateCandidate(cid)}
                      >
                        {revalidatingId === cid ? "重新验证中..." : "用此候选重新验证"}
                      </button>
                      {instance === "0dte" ? (
                        <button
                          type="button"
                          className="rounded-xl border border-fuchsia-300/40 bg-fuchsia-400/10 px-3 py-2 text-xs font-semibold text-fuchsia-100 disabled:opacity-50"
                          disabled={running || Boolean(autoTuningId) || hasEdit || !!candidate.plan_origin || candidate.strategy_config?.strategy_variant === "oa_orb_credit_60m_0dte"}
                          title={hasEdit ? "请先重新验证本地编辑，再开始一键调参" : "围绕当前候选自动搜索参数并进行多窗口复验"}
                          onClick={() => void autoTuneCandidate(cid)}
                        >
                          {autoTuningId === cid ? "一键调参中..." : "一键调参"}
                        </button>
                      ) : null}
                      {!passed && !candidate.plan_origin && candidate.strategy_config?.strategy_variant !== "oa_orb_credit_60m_0dte" ? (
                        <button
                          type="button"
                          className="rounded-xl border border-amber-300/40 bg-amber-300/10 px-3 py-2 text-xs font-semibold text-amber-100 disabled:opacity-50"
                          disabled={Boolean(approvingId) || Boolean(diffLoadingId)}
                          onClick={() => void previewDiff(cid, true)}
                        >
                          查看强制发布差异
                        </button>
                      ) : null}
                    </div>
                  </div>

                  <div className="mt-4 grid grid-cols-2 gap-2 xl:grid-cols-3">
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">多窗口平均资金效率</div>
                      <div className="mt-1 text-lg font-semibold text-slate-100">
                        {candidateAvgReturnText(candidate)}
                      </div>
                      <div className="mt-1 text-[10px] text-slate-500">各窗口“累计净收益 / 平均单次开仓成本”的算术平均</div>
                      {String(summary.mode || "") === "approx_option_backtest" ? <div className="mt-1 text-[10px] text-amber-200">粗略模型</div> : null}
                      {totalClosedTrades > 0 && noTradeWindows.length ? (
                        <div className="mt-1 text-[10px] text-amber-200">
                          部分窗口无交易：{noTradeWindows.map((days) => `${days}天`).join("、")}
                        </div>
                      ) : null}
                      {totalClosedTrades <= 0 && summary.primary_no_trade_reason ? (
                        <div className="mt-1 text-[10px] text-amber-200">{noTradeReasonLabel(summary.primary_no_trade_reason)}</div>
                      ) : null}
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">多窗口平均日均收益率</div>
                      <div className="mt-1 text-lg font-semibold text-slate-100">
                        {averageDailyReturn === null ? "-" : `${fmt(averageDailyReturn)}%`}
                      </div>
                      <div className="mt-1 text-[10px] text-slate-500">按窗口平均：有交易日每日净收益 / 每日开仓成本</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">多窗口平均成本周转</div>
                      <div className="mt-1 text-lg font-semibold text-slate-100">
                        {averageCostTurnover === null ? "-" : `${fmt(averageCostTurnover)}%`}
                      </div>
                      <div className="mt-1 text-[10px] text-slate-500">按窗口平均：累计净收益 / 累计开仓成本</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">最少 / 总平仓</div>
                      <div className="mt-1 text-lg font-semibold text-slate-100">{fmt(minimumClosedTrades, 0)} / {fmt(totalClosedTrades, 0)}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">最大回撤</div>
                      <div className="mt-1 text-lg font-semibold text-slate-100">{fmt(candidateWorstDrawdown(candidate))}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">最长连亏</div>
                      <div className="mt-1 text-lg font-semibold text-slate-100">{fmt(candidateMaxConsecutiveLosses(candidate), 0)}</div>
                    </div>
                  </div>

                  {validation.blockers?.length ? (
                    <div className="mt-3 rounded-md border border-rose-400/25 bg-rose-500/10 p-2 text-xs text-rose-100">
                      {validation.blockers.join(" · ")}
                    </div>
                  ) : null}
                  {String(summary.mode || "") === "approx_option_backtest" ? (
                    <div className="mt-3 rounded-md border border-amber-300/25 bg-amber-300/10 p-2 text-xs text-amber-100">
                      粗略验证：股票日线触发信号 + 理论 Call/Call Debit Spread 路径估算，并加入买卖价差和滑点；不代表真实期权历史成交价格。
                    </div>
                  ) : null}

                  {hasIntradayDiagnostics ? (
                    <div className="mt-3 rounded-lg border border-cyan-300/20 bg-cyan-400/5 p-3">
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <div className="text-xs font-semibold text-cyan-100">策略诊断与调参建议</div>
                          <div className="mt-1 text-[11px] text-slate-500">只解释本次 Lab 验证，不会自动写入实盘配置。</div>
                        </div>
                        <div className="text-[11px] text-slate-400">
                          {summary.primary_no_trade_reason ? `主因：${noTradeReasonLabel(summary.primary_no_trade_reason)}` : "含逐窗口诊断"}
                        </div>
                      </div>
                      <div className="mt-3 grid grid-cols-1 gap-2 lg:grid-cols-2">
                        <div className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                          <div className="text-xs font-semibold text-slate-200">主要拦截</div>
                          <div className="mt-1 text-[11px] leading-5 text-slate-400">{countSummary(summary.no_trade_reason_counts)}</div>
                        </div>
                        <div className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                          <div className="text-xs font-semibold text-slate-200">全部决策消息</div>
                          <div className="mt-1 text-[11px] leading-5 text-slate-400">{countSummary(summary.decision_message_counts)}</div>
                        </div>
                      </div>
                      {aggregateSuggestions.length ? (
                        <div className="mt-3 grid grid-cols-1 gap-2 lg:grid-cols-2">
                          {aggregateSuggestions.slice(0, 4).map((item, idx) => {
                            const patchText = compactPatchText(item.suggested_patch);
                            return (
                              <div key={`${cid}-intraday-suggestion-${idx}`} className="rounded-md border border-slate-700/70 bg-slate-950/45 p-2">
                                <div className="text-xs font-semibold text-slate-100">{item.title || "建议调整"}</div>
                                <div className="mt-1 text-[11px] leading-5 text-slate-400">{item.reason || "-"}</div>
                                {patchText ? <div className="mt-1 font-mono text-[11px] leading-5 text-cyan-100">{patchText}</div> : null}
                                {item.caution ? <div className="mt-1 text-[11px] leading-5 text-amber-200">{item.caution}</div> : null}
                              </div>
                            );
                          })}
                        </div>
                      ) : null}
                      {Array.isArray(summary.scenario_breakdown) && summary.scenario_breakdown.length ? (
                        <div className="mt-3 rounded-md border border-slate-800 bg-slate-950/45 p-2">
                          <div className="mb-2 text-xs font-semibold text-slate-200">Gamma Pro 场景拆分</div>
                          <div className="table-shell overflow-auto rounded-md">
                            <table className="min-w-[720px] text-left text-[11px]">
                              <thead className="table-head">
                                <tr>
                                  <th className="px-2 py-1.5">场景</th>
                                  <th className="px-2 py-1.5">场景平均资金效率</th>
                                  <th className="px-2 py-1.5">闭合 / 入场</th>
                                  <th className="px-2 py-1.5">无信号</th>
                                  <th className="px-2 py-1.5">午间暂停</th>
                                  <th className="px-2 py-1.5">龙头过滤</th>
                                </tr>
                              </thead>
                              <tbody>
                                {summary.scenario_breakdown.map((item: any, idx: number) => (
                                  <tr key={`${cid}-scenario-${idx}`} className="border-t border-slate-800">
                                    <td className="px-2 py-1.5 text-slate-200">{scenarioLabel(item.scenario)}</td>
                                    <td className="px-2 py-1.5 text-slate-200">{item.avg_return_pct === null || item.avg_return_pct === undefined ? "-" : `${fmt(item.avg_return_pct)}%`}</td>
                                    <td className="px-2 py-1.5 text-slate-300">{fmt(item.closed_trades, 0)} / {fmt(item.open_events, 0)}</td>
                                    <td className="px-2 py-1.5 text-slate-400">{fmt(item.skip_no_entry_signal, 0)}</td>
                                    <td className="px-2 py-1.5 text-slate-400">{fmt(item.skip_midday_pause, 0)}</td>
                                    <td className="px-2 py-1.5 text-slate-400">{fmt(item.skip_leader_gate, 0)}</td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        </div>
                      ) : null}
                      <div className="mt-3 space-y-2">
                        {(validation.rows || []).map((row) => {
                          const diag = diagnosticsFromMetrics(row.metrics);
                          const blockers = topDiagnosticItems(diag.top_blockers);
                          const messages = topDiagnosticItems(diag.top_messages);
                          const rowSuggestions = suggestedAdjustments(diag.suggested_adjustments);
                          const lossStreakTrades = Array.isArray(row.metrics?.longest_loss_streak_trades) ? row.metrics.longest_loss_streak_trades : [];
                          const tradeDetails = Array.isArray(row.metrics?.trade_details) ? row.metrics.trade_details : [];
                          if (!blockers.length && !messages.length && !rowSuggestions.length && !lossStreakTrades.length && !tradeDetails.length) return null;
                          return (
                            <details key={`${cid}-intraday-diag-${row.days}`} className="rounded-md border border-slate-800 bg-slate-950/40 p-2">
                              <summary className="flex cursor-pointer flex-wrap items-center justify-between gap-2 text-xs font-semibold text-slate-200">
                                {row.days} 天诊断：{row.metrics?.primary_no_trade_reason ? noTradeReasonLabel(row.metrics.primary_no_trade_reason) : `闭合 ${fmt(row.metrics?.closed_trades, 0)} 笔`}
                                {tradeDetails.length ? (
                                  <button
                                    type="button"
                                    className="rounded-lg border border-slate-600 bg-slate-900/80 px-2 py-1 text-[11px] font-semibold text-slate-200 hover:border-cyan-300/50 hover:text-cyan-100"
                                    onClick={(event) => {
                                      event.preventDefault();
                                      event.stopPropagation();
                                      downloadTradeDetailsCsv(candidate, row);
                                    }}
                                  >
                                    下载交易明细
                                  </button>
                                ) : null}
                              </summary>
                              <div className="mt-2 grid grid-cols-1 gap-2 text-[11px] leading-5 text-slate-400 lg:grid-cols-3">
                                <div>
                                  <div className="font-semibold text-slate-300">拦截原因</div>
                                  {blockers.length ? blockers.map((item, idx) => (
                                    <div key={`${cid}-blocker-${row.days}-${idx}`}>{noTradeReasonLabel(item.reason)} {fmt(item.count, 0)}</div>
                                  )) : <div>-</div>}
                                </div>
                                <div>
                                  <div className="font-semibold text-slate-300">决策消息</div>
                                  {messages.length ? messages.map((item, idx) => (
                                    <div key={`${cid}-message-${row.days}-${idx}`}>{noTradeReasonLabel(item.reason)} {fmt(item.count, 0)}</div>
                                  )) : <div>-</div>}
                                </div>
                                <div>
                                  <div className="font-semibold text-slate-300">本窗口建议</div>
                                  {rowSuggestions.length ? rowSuggestions.slice(0, 3).map((item, idx) => (
                                    <div key={`${cid}-row-intraday-suggestion-${row.days}-${idx}`}>
                                      <span className="text-slate-200">{item.title || "建议"}</span>
                                      {item.suggested_patch ? <div className="font-mono text-cyan-100">{compactPatchText(item.suggested_patch)}</div> : null}
                                    </div>
                                  )) : <div>-</div>}
                                </div>
                              </div>
                              {lossStreakTrades.length ? (
                                <div className="mt-3 overflow-auto rounded-md border border-slate-800">
                                  <table className="min-w-[1080px] text-left text-[11px]">
                                    <thead className="bg-slate-900/80 text-slate-300">
                                      <tr>
                                        <th className="px-2 py-1.5">#</th>
                                        <th className="px-2 py-1.5">入场时间</th>
                                        <th className="px-2 py-1.5">平仓时间</th>
                                        <th className="px-2 py-1.5">平仓原因</th>
                                        <th className="px-2 py-1.5">本笔亏损率</th>
                                        <th className="px-2 py-1.5">净亏损</th>
                                        <th className="px-2 py-1.5">入场成本</th>
                                        <th className="px-2 py-1.5">平仓回收</th>
                                        <th className="px-2 py-1.5">QQQ 入场</th>
                                        <th className="px-2 py-1.5">QQQ 平仓</th>
                                        <th className="px-2 py-1.5">方向 / 行权价</th>
                                      </tr>
                                    </thead>
                                    <tbody>
                                      {lossStreakTrades.map((item: any, idx: number) => (
                                        <tr key={`${cid}-loss-streak-${row.days}-${idx}`} className="border-t border-slate-800">
                                          <td className="px-2 py-1.5 text-slate-500">{idx + 1}</td>
                                          <td className="px-2 py-1.5 font-mono text-slate-300">{String(item.entry_time_et || "-").replace("T", " ").slice(0, 19)}</td>
                                          <td className="px-2 py-1.5 font-mono text-slate-300">{String(item.exit_time_et || "-").replace("T", " ").slice(0, 19)}</td>
                                          <td className="px-2 py-1.5 text-slate-300">{lossCloseReasonLabel(item)}</td>
                                          <td className="px-2 py-1.5 text-rose-200">{item.loss_pct === null || item.loss_pct === undefined ? "-" : `${fmt(item.loss_pct)}%`}</td>
                                          <td className="px-2 py-1.5 text-rose-200">{fmt(item.net_pnl)}</td>
                                          <td className="px-2 py-1.5 text-slate-300">{fmt(item.entry_cost_usd)}</td>
                                          <td className="px-2 py-1.5 text-slate-300">{fmt(item.exit_cash_after_fee_usd ?? item.exit_credit_usd)}</td>
                                          <td className="px-2 py-1.5 text-slate-300">{fmt(item.underlying_entry_px)}</td>
                                          <td className="px-2 py-1.5 text-slate-300">{fmt(item.underlying_exit_px)}</td>
                                          <td className="px-2 py-1.5 font-mono text-slate-400">{String(item.side || "-")} {item.strike === null || item.strike === undefined ? "" : fmt(item.strike)}</td>
                                        </tr>
                                      ))}
                                    </tbody>
                                  </table>
                                </div>
                              ) : null}
                            </details>
                          );
                        })}
                      </div>
                    </div>
                  ) : null}

                  {hasSwingDiagnostics ? (
                    <div className="mt-3 rounded-lg border border-cyan-300/20 bg-cyan-400/5 p-3">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <div className="text-xs font-semibold text-cyan-100">无交易诊断与调参建议</div>
                          <div className="mt-1 text-[11px] text-slate-500">
                            只解释本次 Lab 验证，不会自动写入配置。
                          </div>
                        </div>
                        <div className="text-[11px] text-slate-400">
                          {summary.primary_no_trade_reason ? `主因：${noTradeReasonLabel(summary.primary_no_trade_reason)}` : "含逐窗口诊断"}
                        </div>
                      </div>

                      {aggregateSuggestions.length ? (
                        <div className="mt-3 grid grid-cols-1 gap-2">
                          {aggregateSuggestions.slice(0, 4).map((item, idx) => {
                            const patchText = compactPatchText(item.suggested_patch);
                            return (
                              <div key={`${cid}-suggestion-${idx}`} className="rounded-md border border-slate-700/70 bg-slate-950/45 p-2">
                                <div className="text-xs font-semibold text-slate-100">{item.title || "建议调整"}</div>
                                <div className="mt-1 text-[11px] leading-5 text-slate-400">{item.reason || "-"}</div>
                                {patchText ? <div className="mt-1 font-mono text-[11px] leading-5 text-cyan-100">{patchText}</div> : null}
                                {item.caution ? <div className="mt-1 text-[11px] leading-5 text-amber-200">{item.caution}</div> : null}
                              </div>
                            );
                          })}
                        </div>
                      ) : null}

                      <div className="mt-3 space-y-2">
                        {(validation.rows || []).map((row) => {
                          const diag = row.metrics?.diagnostics && typeof row.metrics.diagnostics === "object" ? row.metrics.diagnostics : {};
                          const skipped = Array.isArray(diag.symbols_insufficient_bars)
                            ? diag.symbols_insufficient_bars
                            : Array.isArray(row.metrics?.symbols_skipped)
                              ? row.metrics?.symbols_skipped
                              : [];
                          const noTradeSymbols = Array.isArray(diag.symbols_no_trade)
                            ? diag.symbols_no_trade
                            : Array.isArray(row.metrics?.symbols_no_trade)
                              ? row.metrics?.symbols_no_trade
                              : [];
                          const closedDetails = Array.isArray(diag.closed_trades)
                            ? diag.closed_trades
                            : Array.isArray(row.metrics?.trade_details)
                              ? row.metrics?.trade_details
                              : [];
                          const rowSuggestions = suggestedAdjustments(row.metrics?.suggested_adjustments);
                          const closedTrades = Number(row.metrics?.closed_trades || 0);
                          if (!skipped.length && !noTradeSymbols.length && !closedDetails.length && !rowSuggestions.length && closedTrades > 0) return null;
                          return (
                            <details key={`${cid}-diag-${row.days}`} className="rounded-md border border-slate-800 bg-slate-950/40 p-2">
                              <summary className="cursor-pointer text-xs font-semibold text-slate-200">
                                {row.days} 天诊断：{closedTrades > 0 ? `闭合 ${fmt(closedTrades, 0)} 笔` : noTradeReasonLabel(row.metrics?.primary_no_trade_reason || row.metrics?.primary_signal_reason)}
                              </summary>
                              <div className="mt-2 grid grid-cols-1 gap-2 text-[11px] leading-5 text-slate-400">
                                <div>
                                  <div className="font-semibold text-slate-300">过滤统计</div>
                                  <div>无交易：{countSummary(row.metrics?.no_trade_reason_counts)}</div>
                                  <div>信号过滤：{countSummary(row.metrics?.signal_reason_counts)}</div>
                                  <div>
                                    股票 {fmt(row.metrics?.symbols_checked, 0)}/{fmt(row.metrics?.symbols_requested, 0)}
                                    {Number(row.metrics?.entry_signals || 0) > 0 ? ` · 信号 ${fmt(row.metrics?.entry_signals, 0)}` : ""}
                                    {Number(row.metrics?.budget_blocks || 0) > 0 ? ` · 预算过滤 ${fmt(row.metrics?.budget_blocks, 0)}` : ""}
                                  </div>
                                </div>
                                <div>
                                  <div className="font-semibold text-slate-300">股票明细</div>
                                  {skipped.slice(0, 4).map((item: any, idx: number) => (
                                    <div key={`${cid}-skip-${row.days}-${idx}`}>
                                      {item.symbol || "-"}：K线 {fmt(item.bars, 0)}/{fmt(item.required, 0)}
                                    </div>
                                  ))}
                                  {noTradeSymbols.slice(0, 5).map((item: any, idx: number) => (
                                    <div key={`${cid}-nt-${row.days}-${idx}`}>
                                      {item.symbol || "-"}：{symbolNoTradeText(item)}
                                    </div>
                                  ))}
                                  {!skipped.length && !noTradeSymbols.length ? <div>-</div> : null}
                                </div>
                                <div>
                                  <div className="font-semibold text-slate-300">本窗口建议</div>
                                  {rowSuggestions.slice(0, 3).map((item, idx) => {
                                    const patchText = compactPatchText(item.suggested_patch);
                                    return (
                                      <div key={`${cid}-row-suggestion-${row.days}-${idx}`} className="mb-1">
                                        <span className="text-slate-200">{item.title || "建议"}</span>
                                        {patchText ? <div className="font-mono text-cyan-100">{patchText}</div> : null}
                                      </div>
                                    );
                                  })}
                                  {!rowSuggestions.length ? <div>-</div> : null}
                                </div>
                              </div>
                              {closedDetails.length ? (
                                <div className="mt-3">
                                  <div className="mb-1 text-[11px] font-semibold text-slate-300">闭合交易明细（{closedDetails.length} 笔）</div>
                                  <ClosedTradeDetailsTable details={closedDetails} />
                                </div>
                              ) : null}
                            </details>
                          );
                        })}
                      </div>
                    </div>
                  ) : null}

                  <div className="mt-3 rounded-md border border-slate-700/70 bg-slate-950/40 p-3">
                    <div className="text-xs font-semibold text-slate-300">参数影响摘要</div>
                    <ul className="mt-2 space-y-1 text-xs leading-5 text-slate-400">
                      {riskSummary(candidate).slice(0, 5).map((line, idx) => (
                        <li key={`${cid}-risk-${idx}`}>{line}</li>
                      ))}
                    </ul>
                    </div>
                    {candidate.validation?.mode === "real_option_walk_forward" && !hasValidationTradeDetails ? (
                      <div className="mt-2 rounded-md border border-amber-300/25 bg-amber-300/10 p-2 text-[11px] leading-5 text-amber-100">
                        这条历史验证只保存了窗口汇总，没有保存逐笔期权成交字段。点击上方“用此候选重新验证”，或在窗口“明细”列展开后重新验证，新的回测结果会提供每笔闭合明细和 CSV 下载。
                      </div>
                    ) : null}

                  <div className="mt-4 grid grid-cols-1 gap-3">
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs font-semibold text-slate-300">研究解释</div>
                      {candidate.reasoning?.length ? (
                        <ul className="mt-2 space-y-1 text-xs leading-5 text-slate-400">
                          {candidate.reasoning.slice(0, 5).map((line, idx) => (
                            <li key={`${cid}-reason-${idx}`}>{line}</li>
                          ))}
                        </ul>
                      ) : (
                        <div className="mt-2 text-xs leading-5 text-slate-500">该历史候选未保存独立研究解释；请以验证窗口、失败原因和参数影响摘要为准。</div>
                      )}
                    </div>

                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs font-semibold text-slate-300">风控控制</div>
                      {hasResearchControls ? (
                        <pre className="mt-2 max-h-36 overflow-auto whitespace-pre-wrap text-xs leading-5 text-slate-400">
                          {shortJson(candidate.research_controls)}
                        </pre>
                      ) : (
                        <div className="mt-2 text-xs leading-5 text-slate-500">
                          该历史候选未保存独立风控控制。验证门槛：{shortJson(validation.gate || {})}
                        </div>
                      )}
                    </div>
                  </div>

                  <div className="mt-3 grid grid-cols-2 gap-2 lg:grid-cols-6">
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">平均单笔</div>
                      <div className="mt-1 text-sm font-semibold text-slate-100">{metricText(averageTradePnl)}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">平均盈利</div>
                      <div className="mt-1 text-sm font-semibold text-emerald-200">{metricText(averageWin)}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">平均亏损</div>
                      <div className="mt-1 text-sm font-semibold text-rose-200">{metricText(averageLoss)}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">盈亏比</div>
                      <div className="mt-1 text-sm font-semibold text-slate-100">{metricText(averagePayoff)}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">Profit Factor</div>
                      <div className="mt-1 text-sm font-semibold text-slate-100">{metricText(averageProfitFactor)}</div>
                    </div>
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="text-xs text-slate-500">交易频率/日</div>
                      <div className="mt-1 text-sm font-semibold text-slate-100">{metricText(averageTradesPerDay)}</div>
                    </div>
                  </div>

                  <div className="mt-4 grid grid-cols-1 gap-3">
                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="mb-2 text-xs font-semibold text-slate-300">回测窗口</div>
                      <div className="table-shell rounded-lg">
                        <table className="min-w-full text-left text-xs">
                          <thead className="table-head">
                            <tr>
                              <th className="px-2 py-1.5">Days</th>
                              <th className="px-2 py-1.5">PnL</th>
                              <th className="px-2 py-1.5">窗口资金效率</th>
                              <th className="px-2 py-1.5">窗口日均收益率</th>
                              <th className="px-2 py-1.5">窗口成本周转</th>
                              <th className="px-2 py-1.5">Win</th>
                              <th className="px-2 py-1.5">PF</th>
                              <th className="px-2 py-1.5">均笔</th>
                              <th className="px-2 py-1.5">盈亏比</th>
                              <th className="px-2 py-1.5">频率/日</th>
                              <th className="px-2 py-1.5">Closed</th>
                              <th className="px-2 py-1.5">K线</th>
                              <th className="px-2 py-1.5">明细</th>
                            </tr>
                          </thead>
                          <tbody>
                            {(validation.rows || []).map((row, rowIndex) => {
                              const closedTrades = Number(row.metrics?.closed_trades || 0);
                              const hasMetrics = Boolean(row.metrics);
                              const tradeDetails = Array.isArray(row.metrics?.trade_details) ? row.metrics.trade_details : [];
                              const rowKey = `${cid}-${rowIndex}`;
                              const isExpanded = expandedValidationWindowKey === rowKey;
                              const detailStatus = tradeDetails.length
                                ? `${fmt(tradeDetails.length, 0)} 笔`
                                : hasMetrics && closedTrades > 0
                                  ? "未保存"
                                  : hasMetrics
                                    ? "无交易"
                                    : "不可用";
                              const noTrade = hasMetrics && closedTrades <= 0;
                              const reason = noTrade
                                ? noTradeReasonLabel(
                                    row.metrics?.primary_no_trade_reason ||
                                      row.metrics?.primary_signal_reason ||
                                      Object.keys(row.metrics?.no_trade_reason_counts || {})[0] ||
                                      Object.keys(row.metrics?.signal_reason_counts || {})[0]
                                  )
                                : "";
                              return (
                                <Fragment key={rowKey}>
                                <tr className="border-t border-slate-800">
                                  <td className="px-2 py-1.5">{validationDaysText(row.days)}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "无交易" : fmt(row.metrics?.realized_pnl)) : row.error || "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? reason : `${fmt(row.metrics?.capital_return_pct ?? row.metrics?.return_pct)}%`) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : row.metrics?.avg_daily_return_pct === null || row.metrics?.avg_daily_return_pct === undefined ? "-" : `${fmt(row.metrics?.avg_daily_return_pct)}%`) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : row.metrics?.cost_turnover_return_pct === null || row.metrics?.cost_turnover_return_pct === undefined ? "-" : `${fmt(row.metrics?.cost_turnover_return_pct)}%`) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : `${fmt(row.metrics?.win_rate_pct)}%`) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : metricText(row.metrics?.profit_factor)) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : metricText(row.metrics?.avg_trade_pnl_usd)) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : metricText(row.metrics?.payoff_ratio)) : "-"}</td>
                                  <td className="px-2 py-1.5">{hasMetrics ? (noTrade ? "-" : metricText(row.metrics?.trades_per_day)) : "-"}</td>
                                  <td className="px-2 py-1.5">
                                    {hasMetrics ? fmt(row.metrics?.closed_trades, 0) : "-"}
                                    {hasMetrics && row.metrics?.symbols_requested ? (
                                      <div className="mt-1 text-[10px] text-slate-500">
                                        股票 {fmt(row.metrics?.symbols_checked, 0)}/{fmt(row.metrics?.symbols_requested, 0)}
                                        {Number(row.metrics?.entry_signals || 0) > 0 ? ` · 信号 ${fmt(row.metrics?.entry_signals, 0)}` : ""}
                                        {Number(row.metrics?.budget_blocks || 0) > 0 ? ` · 预算过滤 ${fmt(row.metrics?.budget_blocks, 0)}` : ""}
                                      </div>
                                    ) : null}
                                  </td>
                                  <td className="px-2 py-1.5">
                                    {hasMetrics ? fmt(row.metrics?.bar_count, 0) : "-"}
                                    {hasMetrics && row.metrics?.bar_count_total ? (
                                      <div className="mt-1 text-[10px] text-slate-500">
                                        总 {fmt(row.metrics?.bar_count_total, 0)} · RTH {fmt(row.metrics?.bar_count_rth, 0)}
                                      </div>
                                    ) : null}
                                  </td>
                                  <td className="px-2 py-1.5">
                                    <button
                                      type="button"
                                      className={`min-w-[76px] text-left underline decoration-dotted underline-offset-2 ${
                                        tradeDetails.length ? "text-cyan-200" : hasMetrics && closedTrades > 0 ? "text-amber-200" : "text-slate-400"
                                      }`}
                                      aria-expanded={isExpanded}
                                      title={isExpanded ? "收起本窗口明细" : "展开本窗口明细"}
                                      onClick={(event) => {
                                        event.stopPropagation();
                                        setExpandedValidationWindowKey((current) => (current === rowKey ? "" : rowKey));
                                      }}
                                    >
                                      {isExpanded ? "收起" : "展开"} · {detailStatus}
                                    </button>
                                  </td>
                                </tr>
                                {isExpanded ? (
                                  <tr>
                                    <td colSpan={13} className="p-0">
                                      <div className="border-t border-slate-800 bg-slate-950/35 px-3 py-3 text-[11px] leading-5 text-slate-400">
                                        {tradeDetails.length ? (
                                          <>
                                            <div className="font-semibold text-cyan-100">本窗口 {fmt(tradeDetails.length, 0)} 笔闭合交易</div>
                                            <div className="mt-2 max-h-[28rem] overflow-auto">
                                              <ClosedTradeDetailsTable details={tradeDetails} />
                                            </div>
                                            <div className="mt-2 flex justify-end">
                                              <button
                                                type="button"
                                                className="rounded-lg border border-slate-600 bg-slate-900/80 px-2 py-1 text-[11px] font-semibold text-slate-200 hover:border-cyan-300/50 hover:text-cyan-100"
                                                onClick={(event) => {
                                                  event.stopPropagation();
                                                  downloadTradeDetailsCsv(candidate, row);
                                                }}
                                              >
                                                下载交易明细 CSV
                                              </button>
                                            </div>
                                          </>
                                        ) : (
                                          <>
                                            <div className="font-semibold text-amber-100">
                                              {hasMetrics && closedTrades > 0 ? "历史记录未保存逐笔成交字段" : noTrade ? "本窗口没有闭合交易" : "本窗口没有可读取的回测结果"}
                                            </div>
                                            <div className="mt-1">
                                              {hasMetrics && closedTrades > 0
                                                ? `窗口已记录 ${fmt(closedTrades, 0)} 笔闭合交易，但旧版本只保存了汇总指标。`
                                                : noTrade
                                                  ? "没有成交时不会生成逐笔明细。"
                                                  : row.error || "该窗口回测失败，暂时没有可展开的数据。"}
                                            </div>
                                            <button
                                              type="button"
                                              className="mt-2 rounded-lg border border-cyan-300/35 bg-cyan-400/10 px-2 py-1 text-[11px] font-semibold text-cyan-100 hover:bg-cyan-400/20 disabled:cursor-not-allowed disabled:opacity-50"
                                              disabled={running || Boolean(revalidatingId)}
                                              onClick={(event) => {
                                                event.stopPropagation();
                                                void revalidateCandidate(cid);
                                              }}
                                            >
                                              {revalidatingId === cid ? "重新验证中..." : "重新验证生成明细"}
                                            </button>
                                          </>
                                        )}
                                      </div>
                                    </td>
                                  </tr>
                                ) : null}
                                </Fragment>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    </div>

                    <div className="rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                      <div className="mb-2 text-xs font-semibold text-slate-300">写入配置预览</div>
                      <pre className="max-h-64 overflow-auto whitespace-pre-wrap text-xs leading-5 text-slate-400">
                        {shortJson(candidate.strategy_config_patch)}
                      </pre>
                    </div>
                  </div>
                </div>
              );
            })
          ) : (
            <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-4 text-sm text-slate-400">
              还没有候选参数。点击“生成候选并验证”开始一次 Lab 运行。
            </div>
          )}
        </div>
      </section>
      {candidateEdit ? (
        <div className="fixed inset-0 z-50 flex items-center justify-center overflow-hidden bg-slate-950/80 p-3 sm:p-4">
          <div className="flex max-h-[92vh] w-full max-w-3xl flex-col overflow-hidden rounded-xl border border-slate-700 bg-slate-950 shadow-2xl">
            <div className="shrink-0 border-b border-slate-800 p-4 sm:p-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div>
                <h2 className="text-lg font-semibold text-slate-100">编辑候选字段</h2>
                <p className="mt-1 text-sm text-slate-400">
                  只编辑本候选的 strategy_config_patch。保存后不会写入实盘配置，重新验证时才会使用这些字段。
                </p>
              </div>
              <button type="button" className="btn-secondary text-xs" onClick={() => setCandidateEdit(null)}>
                关闭
              </button>
            </div>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto p-4 sm:p-5">
            <textarea
              className="hidden"
              value={candidateEdit.patchText}
              spellCheck={false}
              onChange={(event) => setCandidateEdit((prev) => (prev ? { ...prev, patchText: event.target.value, error: "" } : prev))}
            />
            {primitivePatchEntries(candidateEdit.patchText).length ? (
              <div className="mt-4 rounded-lg border border-slate-800 bg-slate-950/45 p-3">
                <div className="mb-3 text-xs font-semibold text-slate-300">常用字段</div>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {primitivePatchEntries(candidateEdit.patchText).map((item) => {
                    const hint = fieldHint(item.key);
                    return (
                      <label key={`${candidateEdit.candidateId}-${item.key}`} className="block rounded-lg border border-slate-800 bg-slate-950/35 p-3">
                        <span className="block text-sm font-semibold text-slate-200">{fieldLabel(item.key)}</span>
                        <span className="mt-0.5 block break-all font-mono text-[10px] text-slate-500">{item.key}</span>
                        {hint ? <span className="mt-1 block text-xs leading-5 text-slate-400">{hint}</span> : null}
                        {item.type === "boolean" ? (
                          <select
                            className="mt-2 w-full rounded-lg border border-slate-700 bg-slate-950/70 px-3 py-2 text-sm text-slate-100 outline-none focus:border-cyan-400"
                            value={String(item.value)}
                            onChange={(event) =>
                              setCandidateEdit((prev) =>
                                prev ? { ...prev, patchText: patchWithPrimitiveValue(prev.patchText, item.key, event.target.value, item.type), error: "" } : prev
                              )
                            }
                          >
                            <option value="true">开启</option>
                            <option value="false">关闭</option>
                          </select>
                        ) : (
                          <input
                            className="mt-2 w-full rounded-lg border border-slate-700 bg-slate-950/70 px-3 py-2 text-sm text-slate-100 outline-none focus:border-cyan-400"
                            type={item.type === "number" ? "number" : "text"}
                            step={item.type === "number" ? "any" : undefined}
                            value={String(item.value ?? "")}
                            onChange={(event) =>
                              setCandidateEdit((prev) =>
                                prev ? { ...prev, patchText: patchWithPrimitiveValue(prev.patchText, item.key, event.target.value, item.type), error: "" } : prev
                              )
                            }
                          />
                        )}
                      </label>
                    );
                  })}
                </div>
              </div>
            ) : null}
            <div className="mt-4 text-xs font-semibold text-slate-300">高级 JSON</div>
            <textarea
              className="mt-2 min-h-[260px] w-full rounded-lg border border-slate-700 bg-slate-950/70 p-3 font-mono text-xs leading-5 text-slate-100 outline-none focus:border-cyan-400"
              value={candidateEdit.patchText}
              spellCheck={false}
              onChange={(event) => setCandidateEdit((prev) => (prev ? { ...prev, patchText: event.target.value, error: "" } : prev))}
            />
            {candidateEdit.error ? (
              <div className="mt-3 rounded-lg border border-rose-400/40 bg-rose-400/10 p-3 text-sm text-rose-100">{candidateEdit.error}</div>
            ) : null}
            </div>
            <div className="shrink-0 border-t border-slate-800 bg-slate-950/95 p-4 sm:p-5">
            <div className="flex flex-wrap justify-end gap-2">
              <button
                type="button"
                className="btn-secondary text-sm"
                onClick={() => {
                  const candidate = candidates.find((item) => String(item.candidate_id || "") === candidateEdit.candidateId);
                  setCandidateEdit((prev) => (prev ? { ...prev, patchText: shortJson(normalizeEditablePatch(candidate)), error: "" } : prev));
                  setCandidateEdits((prev) => {
                    const next = { ...prev };
                    delete next[candidateEdit.candidateId];
                    return next;
                  });
                }}
              >
                恢复原候选
              </button>
              <button type="button" className="btn-primary text-sm" onClick={saveCandidateEdit}>
                保存编辑
              </button>
            </div>
            </div>
          </div>
        </div>
      ) : null}
        </main>
        <aside className="workspace-sidebar workspace-sidebar-right space-y-3">
          <div className="panel space-y-3"><div className="section-title">当前研究记录</div><div className={`rounded-lg border px-3 py-2 text-sm ${dataQuality?.ok ? "border-emerald-400/30 bg-emerald-950/15 text-emerald-200" : "border-amber-400/30 bg-amber-950/15 text-amber-100"}`}>{dataQuality?.ok ? "数据质量可用" : "数据质量待检查"}</div><div className="grid grid-cols-2 gap-2 text-xs"><div><div className="field-label">候选</div><div className="mt-1 text-slate-200">{candidates.length}</div></div><div><div className="field-label">通过</div><div className="mt-1 text-emerald-200">{passedCount}</div></div><div><div className="field-label">运行记录</div><div className="mt-1 text-slate-200">{runs.length}</div></div><div><div className="field-label">当前研究</div><div className="mt-1 text-slate-200">{latestRun?.run_id ? "已选择" : "未选择"}</div></div></div></div>
          <div className="panel space-y-2"><div className="section-title">发布边界</div><p className="text-xs leading-5 text-slate-400">人工批准记录发布版本，受控切换后仍需核对 Worker 确认；启动与账户执行请前往自动交易。</p><a href="/auto-trading/operations" className="text-xs text-cyan-300 hover:underline">查看运行运营中心</a></div>
          <div className="panel space-y-2">
            <div className="flex items-center justify-between gap-2">
              <div className="section-title">运行日志</div>
              <span className="tag-muted text-[10px]">自动滚动</span>
            </div>
            <div ref={labLogRef} className="workspace-log-stream" aria-live="polite">
              {labLogLines.length ? labLogLines.map((line, index) => <div className="workspace-log-line" key={`${line}-${index}`}>{line}</div>) : <div className="workspace-log-line">等待 Strategy Lab 任务...</div>}
            </div>
          </div>
        </aside>
        </div>
        {experimentWorkspace && <div className="mobile-action-bar" aria-label="实验与验证快捷操作">
          <button type="button" className="btn-primary h-10 px-2 text-xs" onClick={() => void createRun()} disabled={running}>{running ? "运行中" : "生成候选"}</button>
          <button type="button" className="btn-secondary h-10 px-2 text-xs" onClick={() => setParamsCollapsed((value) => !value)}>{paramsCollapsed ? "参数" : "收起参数"}</button>
          <button type="button" className="btn-secondary h-10 px-2 text-xs" onClick={() => setResultsFullscreen((value) => !value)}>{resultsFullscreen ? "退出全屏" : "全屏结果"}</button>
        </div>}
      </div>
    </PageShell>
  );
}
