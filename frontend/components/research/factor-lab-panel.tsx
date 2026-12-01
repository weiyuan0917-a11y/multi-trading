"use client";

import dynamic from "next/dynamic";
import {
  AlertTriangle,
  BarChart3,
  BrainCircuit,
  CheckCircle2,
  Clock3,
  Database,
  FlaskConical,
  History,
  Layers3,
  Play,
  RefreshCw,
  Send,
  Square,
  ShieldAlert,
  SlidersHorizontal,
  Target,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";
import { MetricCard } from "@/components/ui/metric-card";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import { FactorPaperPerformance } from "@/components/research/factor-paper-performance";
import { FactorPaperRisk } from "@/components/research/factor-paper-risk";
import { FactorStrategyPanel } from "@/components/research/factor-strategy-panel";
import { FactorLotPreview } from "@/components/research/factor-lot-preview";
import { FactorFeasibilityPanel } from "@/components/research/factor-feasibility-panel";
import { FactorSignalQuality, signalPlanIssue } from "@/components/research/factor-signal-quality";
import { FactorPaperReconciliation, paperStatus, type PaperReconciliationRow } from "@/components/research/factor-paper-reconciliation";
import type {
  FactorCatalog,
  FactorExperiment,
  FactorFeasibility,
  FactorFeasibilityPreflight,
  FactorLabSnapshot,
  FactorMarket,
  FactorRegistry,
  PaperHandoff,
  PaperLedger,
} from "@/components/research/factor-lab-types";

const ReactECharts = dynamic(() => import("echarts-for-react"), { ssr: false });
const API_ROOT = "/auto-trader/research/factor-lab";
const STORAGE_KEY = "multitrading.factor-lab.config.v1";

type LabTab = "overview" | "factors" | "feasibility" | "shadow" | "history";
type PaperAccount = {
  market: FactorMarket; currency: string; initialized: boolean;
  equity: number; cash: number; position_count: number; worker_running: boolean;
};
type PaperWorkerState = {
  running: boolean;
  config?: { enabled?: boolean; market?: FactorMarket; interval_seconds?: number };
  report?: { status?: string; updated_at?: string; consumed?: number; skipped?: number; error?: string;
    valuation?: { status?: string; error?: string }; backfill?: { status?: string; updated?: boolean; dates?: string[]; error?: string };
    results?: Array<{ error?: string }> };
};
type PaperReport = {
  handoff_id: string; market: FactorMarket; status: string; fees: number;
  reconciliation?: PaperReconciliationRow[];
};
type LabConfig = {
  market: FactorMarket;
  fundamental_data_mode: "off" | "pit_us_v1";
  fundamental_snapshot_id: string;
  symbolsText: string;
  scan_symbols: number;
  max_symbols: number;
  lookback_days: number;
  horizon_days: number;
  rebalance_days: number;
  top_k: number;
  initial_capital: number;
  cost_bps: number;
  include_default_factors: boolean;
  llm_generate_count: number;
  llm_context: string;
  allow_price_volume_proxy: boolean;
  max_factors: number;
  min_ic_periods: number;
  min_mean_ic: number;
  correlation_limit: number;
  paper_min_test_days: number;
  paper_min_sharpe: number;
  paper_max_drawdown: number;
};

const DEFAULT_CONFIG: LabConfig = {
  market: "us",
  fundamental_data_mode: "off",
  fundamental_snapshot_id: "",
  symbolsText: "",
  scan_symbols: 100,
  max_symbols: 60,
  lookback_days: 730,
  horizon_days: 5,
  rebalance_days: 5,
  top_k: 10,
  initial_capital: 100000,
  cost_bps: 8,
  include_default_factors: true,
  llm_generate_count: 0,
  llm_context: "",
  allow_price_volume_proxy: false,
  max_factors: 4,
  min_ic_periods: 10,
  min_mean_ic: 0,
  correlation_limit: 0.85,
  paper_min_test_days: 40,
  paper_min_sharpe: 0,
  paper_max_drawdown: 30,
};

const MARKET_LABELS: Record<FactorMarket, string> = { us: "美股", hk: "港股", cn: "A 股" };
const MARKET_CURRENCIES: Record<FactorMarket, string> = { us: "USD", hk: "HKD", cn: "CNY" };
const FAMILY_LABELS: Record<string, string> = {
  momentum: "动量",
  reversal: "反转",
  volatility: "低波动",
  volume_ratio: "量能比",
  price_volume_confirm: "量价确认",
  volume_growth: "量能增长",
  volume_slope: "量能斜率",
  volume_acceleration: "量能加速度",
  volume_surprise: "异常量能",
  return_slope: "收益趋势斜率",
  momentum_acceleration: "动量加速度",
  trend_efficiency: "趋势效率",
  downside_volatility: "下行波动",
  volume_volatility: "量能稳定性",
  volume_persistence: "量能持续性",
  price_volume_correlation: "量价相关",
  price_volume_divergence: "量价背离",
  dollar_volume_growth: "成交额增长",
  amihud_illiquidity: "Amihud 流动性",
  atr: "ATR 波动",
  intraday_range: "日内振幅",
  upper_shadow: "上影线",
  lower_shadow: "下影线",
  gap: "跳空",
  fundamental_metric: "点时基本面",
};
const SOURCE_LABELS: Record<string, string> = { template: "模板", llm: "LLM", manual: "手工" };

function factorExplanation(proposal: { family: string; params?: Record<string, number | string> }): string {
  const params = proposal.params || {};
  if (proposal.family === "momentum") {
    return `过去 ${params.window || "N"} 个交易日涨幅越高，预期下一持有期相对收益越高（趋势延续）。`;
  }
  if (proposal.family === "reversal") {
    return `过去 ${params.window || "N"} 个交易日跌幅越大，预期下一持有期反弹越强（短期反转）。`;
  }
  if (proposal.family === "volatility") {
    return `过去 ${params.window || "N"} 个交易日波动越低，作为防御性暴露可能更稳健。`;
  }
  if (proposal.family === "volume_ratio") {
    return `近 ${params.short_window || "短期"} 日成交量相对 ${params.long_window || "长期"} 日基线越高，代表参与度可能增加。`;
  }
  if (proposal.family === "volume_growth") {
    return `过去 ${params.window || "N"} 日对数成交量的日均增长越高，量能扩张越快。`;
  }
  if (proposal.family === "volume_slope") {
    return `过去 ${params.window || "N"} 日对数成交量的回归斜率越高，量能上升趋势越明确。`;
  }
  if (proposal.family === "volume_acceleration") {
    return `${params.short_window || "短期"} 日量能斜率相对 ${params.long_window || "长期"} 日斜率越高，量能加速越明显。`;
  }
  if (proposal.family === "volume_surprise") {
    return `当前成交量相对此前 ${params.window || "N"} 日分布的标准分越高，异常放量越明显。`;
  }
  if (proposal.family === "return_slope") {
    return `过去 ${params.window || "N"} 日对数价格的回归斜率越高，价格趋势越强。`;
  }
  if (proposal.family === "momentum_acceleration") {
    return `${params.short_window || "短期"} 日均动量相对 ${params.long_window || "长期"} 日均动量越高，趋势加速越明显。`;
  }
  if (proposal.family === "trend_efficiency") {
    return `过去 ${params.window || "N"} 日净价格位移占总波动路径的比例越高，趋势越直接。`;
  }
  if (proposal.family === "downside_volatility") {
    return `过去 ${params.window || "N"} 日负收益波动越低，防御性得分越高。`;
  }
  if (proposal.family === "volume_volatility") {
    return `过去 ${params.window || "N"} 日成交量变化越稳定，因子得分越高。`;
  }
  if (proposal.family === "volume_persistence") {
    return `过去 ${params.window || "N"} 日量能变化的一阶自相关越高，量能延续性越强。`;
  }
  if (proposal.family === "price_volume_correlation") {
    return `过去 ${params.window || "N"} 日价格收益与量能变化的相关性越高，量价同步性越强。`;
  }
  if (proposal.family === "price_volume_divergence") {
    return `过去 ${params.window || "N"} 日价格与量能标准化趋势的偏离越大，背离越明显。`;
  }
  if (proposal.family === "dollar_volume_growth") {
    return `近 ${params.short_window || "短期"} 日成交金额相对 ${params.long_window || "长期"} 日基线越高，资金参与度可能增加。`;
  }
  if (proposal.family === "amihud_illiquidity") {
    return `过去 ${params.window || "N"} 日单位成交金额造成的价格冲击越低，流动性得分越高。`;
  }
  if (proposal.family === "atr") {
    return `过去 ${params.window || "N"} 日 ATR 相对收盘价越低，历史真实波动越低。`;
  }
  if (proposal.family === "intraday_range") {
    return `过去 ${params.window || "N"} 日高低价振幅越低，日内波动越小。`;
  }
  if (proposal.family === "upper_shadow") {
    return `过去 ${params.window || "N"} 日上影线占比越高，上方抛压越明显。`;
  }
  if (proposal.family === "lower_shadow") {
    return `过去 ${params.window || "N"} 日下影线占比越高，下方承接越明显。`;
  }
  if (proposal.family === "gap") {
    return `过去 ${params.window || "N"} 日开盘相对前收的平均跳空幅度越高，信息冲击越强。`;
  }
  if (proposal.family === "fundamental_metric") {
    return `使用披露日期之后才可见的 ${params.metric || "基本面指标"}，不把未来财报回填到历史。`;
  }
  return `过去 ${params.price_window || "N"} 日价格动量同时获得 ${params.volume_window || "N"} 日成交量支持，趋势可信度可能更高。`;
}

function boundedConfigNumber(
  value: unknown,
  fallback: number,
  minimum: number,
  maximum: number,
  integer = false,
): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return fallback;
  const bounded = Math.min(maximum, Math.max(minimum, parsed));
  return integer ? Math.round(bounded) : bounded;
}

function normalizeLabConfig(value: Partial<LabConfig>): LabConfig {
  const merged = { ...DEFAULT_CONFIG, ...value };
  const market = ["us", "hk", "cn"].includes(String(merged.market))
    ? (merged.market as FactorMarket)
    : DEFAULT_CONFIG.market;
  const fundamentalDataMode = merged.fundamental_data_mode === "pit_us_v1" && market === "us"
    ? "pit_us_v1"
    : "off";
  return {
    ...merged,
    market,
    fundamental_data_mode: fundamentalDataMode,
    fundamental_snapshot_id: typeof merged.fundamental_snapshot_id === "string" ? merged.fundamental_snapshot_id : "",
    symbolsText: typeof merged.symbolsText === "string" ? merged.symbolsText : "",
    scan_symbols: boundedConfigNumber(merged.scan_symbols, DEFAULT_CONFIG.scan_symbols, 3, 200, true),
    max_symbols: boundedConfigNumber(merged.max_symbols, DEFAULT_CONFIG.max_symbols, 3, 60, true),
    lookback_days: boundedConfigNumber(merged.lookback_days, DEFAULT_CONFIG.lookback_days, 120, 3650, true),
    horizon_days: boundedConfigNumber(merged.horizon_days, DEFAULT_CONFIG.horizon_days, 1, 20, true),
    rebalance_days: boundedConfigNumber(merged.rebalance_days, DEFAULT_CONFIG.rebalance_days, 1, 21, true),
    top_k: boundedConfigNumber(merged.top_k, DEFAULT_CONFIG.top_k, 1, 50, true),
    initial_capital: boundedConfigNumber(merged.initial_capital, DEFAULT_CONFIG.initial_capital, 1, Number.MAX_SAFE_INTEGER),
    cost_bps: boundedConfigNumber(merged.cost_bps, DEFAULT_CONFIG.cost_bps, 0, 500),
    include_default_factors: typeof merged.include_default_factors === "boolean" ? merged.include_default_factors : DEFAULT_CONFIG.include_default_factors,
    llm_generate_count: boundedConfigNumber(merged.llm_generate_count, DEFAULT_CONFIG.llm_generate_count, 0, 20, true),
    llm_context: typeof merged.llm_context === "string" ? merged.llm_context.slice(0, 4000) : "",
    allow_price_volume_proxy: typeof merged.allow_price_volume_proxy === "boolean" ? merged.allow_price_volume_proxy : DEFAULT_CONFIG.allow_price_volume_proxy,
    max_factors: boundedConfigNumber(merged.max_factors, DEFAULT_CONFIG.max_factors, 1, 12, true),
    min_ic_periods: boundedConfigNumber(merged.min_ic_periods, DEFAULT_CONFIG.min_ic_periods, 3, 252, true),
    min_mean_ic: boundedConfigNumber(merged.min_mean_ic, DEFAULT_CONFIG.min_mean_ic, -1, 1),
    correlation_limit: boundedConfigNumber(merged.correlation_limit, DEFAULT_CONFIG.correlation_limit, 0.1, 1),
    paper_min_test_days: boundedConfigNumber(merged.paper_min_test_days, DEFAULT_CONFIG.paper_min_test_days, 20, 1000, true),
    paper_min_sharpe: boundedConfigNumber(merged.paper_min_sharpe, DEFAULT_CONFIG.paper_min_sharpe, -10, 10),
    paper_max_drawdown: boundedConfigNumber(merged.paper_max_drawdown, DEFAULT_CONFIG.paper_max_drawdown, 0, 100),
    ...(fundamentalDataMode === "off" ? { fundamental_snapshot_id: "" } : {}),
  };
}

function loadSavedConfig(): LabConfig {
  if (typeof window === "undefined") return DEFAULT_CONFIG;
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    const parsed = raw ? (JSON.parse(raw) as Partial<LabConfig>) : {};
    return normalizeLabConfig(parsed);
  } catch {
    return DEFAULT_CONFIG;
  }
}

function errorMessage(error: unknown): string {
  const raw = error instanceof Error ? error.message : String(error || "请求失败");
  const [code] = raw.split(/\s|\[/, 1);
  const messages: Record<string, string> = {
    test_period_too_short: "样本外测试期不足：请降低 Paper 最少测试日，或增加历史天数后重新运行实验。",
    sharpe_below_paper_gate: "测试 Sharpe 未达到 Paper 门槛：请检查策略质量，或在筛选阈值中明确调低 Paper 最低 Sharpe。",
    drawdown_above_paper_gate: "测试最大回撤超过 Paper 门槛：请提高允许回撤，或先优化因子组合。",
    snapshot_stale: "当前快照已过期：请重新运行因子实验后再发布 Paper。",
    shadow_data_check_required: "旧快照未经过完整日线检查，请重新运行实验后再发布。",
    shadow_cross_section_incomplete: "股票池缺少同日完整数据，已暂停发布。请补齐数据或明确调整股票池。",
    shadow_top_k_not_met: "有效候选不足本次实验的 Top K，已暂停发布。",
    shadow_session_not_closed: "信号使用了未收盘日线，请重新运行实验。",
    shadow_plan_not_ready: "当前目标计划未通过数据完整性检查，无法发布。",
    paper_risk_requires_broker_quotes: "已启用运行风控，请使用“扫描一次”或“启动定时消费”获取券商新鲜行情，参考价模拟暂不可用。",
    sec_edgar_user_agent_missing: "尚未配置 SEC 联系信息：请先在账户环境中设置 SEC_EDGAR_USER_AGENT。",
    pit_provider_not_available_for_market: "当前市场尚未接入带披露日期的 PIT 基本面数据源。",
    pit_symbols_insufficient: "基本面横截面至少需要 3 个标的。",
  };
  if (code === "validation_error") {
    return `请求参数不合法，请按页面提示修正后重试（${raw}）`;
  }
  return messages[code] ? `${messages[code]}（${raw}）` : raw;
}

function parseSymbols(value: string): string[] {
  return Array.from(
    new Set(
      value
        .split(/[\s,;，；]+/)
        .map((item) => item.trim().toUpperCase())
        .filter(Boolean)
    )
  );
}

function formatDateTime(value?: string): string {
  if (!value) return "--";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  }).format(date);
}

function formatNumber(value: unknown, digits = 2): string {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed.toFixed(digits) : "--";
}

function formatPercent(value: unknown, digits = 2): string {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${parsed.toFixed(digits)}%` : "--";
}

function formatRatioPercent(value: unknown, digits = 1): string {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${(parsed * 100).toFixed(digits)}%` : "--";
}

function formatMoney(value: unknown): string {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return "--";
  return new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 }).format(parsed);
}

function shortHash(value?: string): string {
  return value ? value.slice(0, 12) : "--";
}

function Field({
  label,
  value,
  onChange,
  min,
  max,
  step,
}: {
  label: string;
  value: number;
  onChange: (value: number) => void;
  min?: number;
  max?: number;
  step?: number;
}) {
  return (
    <label className="block min-w-0">
      <span className="field-label mb-1.5 block">{label}</span>
      <input
        className="input-base min-h-11"
        type="number"
        inputMode="decimal"
        min={min}
        max={max}
        step={step}
        value={value}
        onChange={(event) => {
          const parsed = Number(event.target.value);
          if (!Number.isFinite(parsed)) return;
          const lowerBound = min ?? Number.MIN_SAFE_INTEGER;
          const upperBound = max ?? Number.MAX_SAFE_INTEGER;
          onChange(Math.min(upperBound, Math.max(lowerBound, parsed)));
        }}
      />
    </label>
  );
}

function EmptyState({ title, detail }: { title: string; detail: string }) {
  return (
    <div className="flex min-h-72 flex-col items-center justify-center px-6 text-center">
      <FlaskConical className="mb-4 text-slate-600" size={34} aria-hidden />
      <div className="text-sm font-semibold text-slate-300">{title}</div>
      <div className="mt-1 max-w-md text-xs leading-relaxed text-slate-500">{detail}</div>
    </div>
  );
}

export function FactorLabPanel() {
  const [config, setConfig] = useState<LabConfig>(loadSavedConfig);
  const [snapshot, setSnapshot] = useState<FactorLabSnapshot | null>(null);
  const [preflightReport, setPreflightReport] = useState<FactorFeasibility | null>(null);
  const [catalog, setCatalog] = useState<FactorCatalog | null>(null);
  const [registry, setRegistry] = useState<FactorRegistry | null>(null);
  const [experiments, setExperiments] = useState<FactorExperiment[]>([]);
  const [paperLedger, setPaperLedger] = useState<PaperLedger | null>(null);
  const [paperHandoff, setPaperHandoff] = useState<PaperHandoff | null>(null);
  const [paperBusy, setPaperBusy] = useState<"publish" | "consume" | "">("");
  const [paperMessage, setPaperMessage] = useState("");
  const [workerState, setWorkerState] = useState<PaperWorkerState | null>(null);
  const [workerBusy, setWorkerBusy] = useState(false);
  const [workerError, setWorkerError] = useState("");
  const [paperReport, setPaperReport] = useState<PaperReport | null>(null);
  const [tab, setTab] = useState<LabTab>("overview");
  const [loading, setLoading] = useState(true);
  const [running, setRunning] = useState(false);
  const [preflightBusy, setPreflightBusy] = useState(false);
  const [pitRefreshBusy, setPitRefreshBusy] = useState(false);
  const [pitRefreshMessage, setPitRefreshMessage] = useState("");
  const [indexRefreshBusy, setIndexRefreshBusy] = useState(false);
  const [indexRefreshMessage, setIndexRefreshMessage] = useState("");
  const [error, setError] = useState("");
  const [accounts, setAccounts] = useState<PaperAccount[]>([]);
  const [accountError, setAccountError] = useState("");
  const [riskBusy, setRiskBusy] = useState(false);
  const [strategyBusy, setStrategyBusy] = useState(false);
  const marketSelection = useRef({ market: config.market, epoch: 0 });
  const workspaceRequest = useRef(0);
  const paperRequest = useRef(0);
  const workerRequest = useRef(0);

  useEffect(() => {
    setConfig((current) => {
      const normalized = normalizeLabConfig(current);
      return JSON.stringify(normalized) === JSON.stringify(current) ? current : normalized;
    });
  }, []);

  const updateConfig = <K extends keyof LabConfig>(key: K, value: LabConfig[K]) => {
    if (value !== config[key]) setPreflightReport(null);
    if (key === "market" && value !== config.market) {
      if (running || paperBusy || workerBusy || riskBusy || strategyBusy) return;
      marketSelection.current = { market: value as FactorMarket, epoch: marketSelection.current.epoch + 1 };
      setSnapshot(null);
      setPaperLedger(null);
      setPaperHandoff(null);
      setWorkerState(null);
      setPaperReport(null);
      setPaperMessage("");
      setWorkerError("");
      setAccountError("");
      setPitRefreshMessage("");
    }
    setConfig((current) => ({
      ...current,
      [key]: value,
      ...(key === "market" && value !== "us"
        ? { fundamental_data_mode: "off", fundamental_snapshot_id: "" }
        : {}),
    }));
  };

  useEffect(() => {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(config));
    } catch {
      // Local persistence is optional; the run itself remains available.
    }
  }, [config]);

  const loadWorkspace = useCallback(async (market: FactorMarket) => {
    if (market !== marketSelection.current.market) return;
    const epoch = marketSelection.current.epoch;
    const request = ++workspaceRequest.current;
    const current = () => epoch === marketSelection.current.epoch && request === workspaceRequest.current;
    setLoading(true);
    setError("");
    try {
      const [catalogResponse, latestResponse, registryResponse, experimentsResponse] = await Promise.all([
        localAgentGet<{ ok: boolean; catalog: FactorCatalog }>(`${API_ROOT}/catalog`, { cacheTtlMs: 60000, retries: 0 }),
        localAgentGet<{ ok: boolean; has_snapshot: boolean; snapshot?: FactorLabSnapshot }>(
          `${API_ROOT}/latest?market=${market}`,
          { cacheTtlMs: 0, retries: 0 }
        ),
        localAgentGet<{ ok: boolean; registry: FactorRegistry }>(`${API_ROOT}/registry`, {
          cacheTtlMs: 0,
          retries: 0,
        }),
        localAgentGet<{ ok: boolean; experiments: FactorExperiment[] }>(`${API_ROOT}/experiments?limit=50`, {
          cacheTtlMs: 0,
          retries: 0,
        }),
      ]);
      if (!current()) return;
      setCatalog(catalogResponse.catalog || null);
      setSnapshot(latestResponse.has_snapshot ? latestResponse.snapshot || null : null);
      setRegistry(registryResponse.registry || null);
      setExperiments(experimentsResponse.experiments || []);
    } catch (loadError) {
      if (!current()) return;
      setError(errorMessage(loadError));
      setSnapshot(null);
    } finally {
      if (current()) setLoading(false);
    }
  }, []);

  const loadPaperState = useCallback(async () => {
    if (config.market !== marketSelection.current.market) return;
    const epoch = marketSelection.current.epoch;
    const request = ++paperRequest.current;
    const current = () => epoch === marketSelection.current.epoch && request === paperRequest.current;
    try {
      const [ledgerResponse, handoffResponse, accountsResponse] = await Promise.all([
        localAgentGet<{ ledger: PaperLedger }>(`${API_ROOT}/paper-ledger?market=${config.market}`, { cacheTtlMs: 0, retries: 0 }),
        localAgentGet<{ handoffs: PaperHandoff[] }>(`${API_ROOT}/paper-handoffs?market=${config.market}&limit=20`, { cacheTtlMs: 0, retries: 0 }),
        localAgentGet<{ accounts: PaperAccount[] }>(`${API_ROOT}/paper-accounts`, { cacheTtlMs: 0, retries: 0 }),
      ]);
      if (!current()) return;
      const ledger = ledgerResponse.ledger || null;
      setPaperLedger(ledger);
      setAccounts(accountsResponse.accounts || []);
      setAccountError("");
      const latest = (handoffResponse.handoffs || []).find((item) => item.market === config.market);
      const processed = latest && ledger?.processed_handoffs?.[latest.handoff_id];
      setPaperHandoff(latest ? { ...latest, status: processed?.status || latest.status } : null);
    } catch (err) {
      if (!current()) return;
      setPaperLedger(null);
      setPaperHandoff(null);
      setAccounts([]);
      setAccountError(errorMessage(err));
    }
  }, [config.market]);

  useEffect(() => {
    void loadWorkspace(config.market);
  }, [config.market, loadWorkspace]);

  useEffect(() => {
    void loadPaperState();
  }, [loadPaperState]);

  const loadWorker = useCallback(async () => {
    if (config.market !== marketSelection.current.market) return;
    const epoch = marketSelection.current.epoch;
    const request = ++workerRequest.current;
    const current = () => epoch === marketSelection.current.epoch && request === workerRequest.current;
    try {
      const [state, events] = await Promise.all([
        localAgentGet<PaperWorkerState>(`${API_ROOT}/paper-worker/status?market=${config.market}`, { cacheTtlMs: 0, retries: 0 }),
        localAgentGet<{ events: PaperReport[] }>(`${API_ROOT}/paper-events?market=${config.market}&limit=50`, { cacheTtlMs: 0, retries: 0 }),
      ]);
      if (!current()) return;
      setWorkerState(state);
      setPaperReport(events.events.find((row) => row.market === config.market) || null);
      setWorkerError("");
    } catch (err) {
      if (!current()) return;
      setWorkerState(null);
      setWorkerError(errorMessage(err));
    }
  }, [config.market]);

  useEffect(() => {
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      await Promise.all([loadWorker(), loadPaperState()]);
      if (!cancelled) timer = setTimeout(() => void poll(), 10000);
    };
    void poll();
    return () => { cancelled = true; clearTimeout(timer); };
  }, [loadWorker, loadPaperState]);

  const controlWorker = async (action: "start" | "stop" | "run-once") => {
    setWorkerBusy(true);
    setWorkerError("");
    try {
      await localAgentPost(`${API_ROOT}/paper-worker/${action}`, {
        market: config.market, price_source: "broker_quote", interval_seconds: 60,
        initial_capital: config.initial_capital,
      }, { retries: 0, timeoutMs: 60000 });
      await loadWorker();
      await loadPaperState();
    } catch (err) {
      setWorkerError(errorMessage(err));
    } finally { setWorkerBusy(false); }
  };

  const experimentRequest = () => {
    const safe = normalizeLabConfig(config);
    return {
    market: safe.market,
    fundamental_data_mode: safe.fundamental_data_mode,
    fundamental_snapshot_id: safe.fundamental_snapshot_id || undefined,
    symbols: parseSymbols(safe.symbolsText),
    scan_symbols: safe.scan_symbols,
    max_symbols: safe.max_symbols,
    lookback_days: safe.lookback_days,
    horizon_days: safe.horizon_days,
    rebalance_days: safe.rebalance_days,
    top_k: safe.top_k,
    initial_capital: safe.initial_capital,
    cost_bps: safe.cost_bps,
    include_default_factors: safe.include_default_factors,
    proposals: [],
    llm_generate_count: safe.llm_generate_count,
    llm_context: safe.llm_context,
    allow_price_volume_proxy: safe.allow_price_volume_proxy,
    max_factors: safe.max_factors,
    min_ic_periods: safe.min_ic_periods,
    min_mean_ic: safe.min_mean_ic,
    correlation_limit: safe.correlation_limit,
    train_ratio: 0.6,
    validation_ratio: 0.2,
    };
  };

  const refreshPitFundamentals = async () => {
    setPitRefreshBusy(true);
    setPitRefreshMessage("");
    try {
      const safe = normalizeLabConfig(config);
      const response = await localAgentPost<{
        ok: boolean;
        status?: string;
        reason?: string;
        message?: string;
        snapshot?: { snapshot_id?: string };
        diagnostics?: { observation_count?: number; accepted_observation_count?: number };
      }>(`${API_ROOT}/fundamentals/refresh`, {
        market: safe.market,
        symbols: parseSymbols(safe.symbolsText),
        scan_symbols: safe.scan_symbols,
        max_symbols: safe.max_symbols,
      }, { timeoutMs: 180000, retries: 0 });
      const snapshotId = String(response.snapshot?.snapshot_id || "");
      if (!response.ok || !snapshotId) {
        setPitRefreshMessage(response.message || response.reason || "没有生成新的点时基本面快照；原有快照未被覆盖。" );
        return;
      }
      setConfig((current) => ({
        ...current,
        fundamental_data_mode: "pit_us_v1",
        fundamental_snapshot_id: snapshotId,
      }));
      setPreflightReport(null);
      setPitRefreshMessage(`已生成 PIT 快照 ${snapshotId}，接下来预检会固定使用这批数据。`);
    } catch (refreshError) {
      setPitRefreshMessage(errorMessage(refreshError));
    } finally {
      setPitRefreshBusy(false);
    }
  };

  const refreshIndexSnapshot = async () => {
    setIndexRefreshBusy(true);
    setIndexRefreshMessage("");
    try {
      const safe = normalizeLabConfig(config);
      const response = await localAgentPost<{
        ok: boolean;
        reason?: string;
        snapshot?: { snapshot_id?: string; symbols?: string[] };
      }>(`${API_ROOT}/index/refresh`, {
        market: safe.market,
        lookback_days: safe.lookback_days,
      }, { timeoutMs: 120000, retries: 0 });
      if (!response.ok) {
        setIndexRefreshMessage(response.reason || "未能生成指数日线快照。" );
        return;
      }
      setIndexRefreshMessage(`已冻结指数快照 ${response.snapshot?.snapshot_id || "--"}（${response.snapshot?.symbols?.join("、") || "市场基准"}）。`);
    } catch (refreshError) {
      setIndexRefreshMessage(errorMessage(refreshError));
    } finally {
      setIndexRefreshBusy(false);
    }
  };

  const runPreflight = async () => {
    setPreflightBusy(true);
    setError("");
    try {
      const response = await localAgentPost<FactorFeasibilityPreflight>(
        `${API_ROOT}/preflight`,
        experimentRequest(),
        { timeoutMs: 180000, retries: 0 }
      );
      setPreflightReport(response.feasibility || null);
      const frozenSnapshotId = response.feasibility?.fundamental?.snapshot_id;
      if (config.fundamental_data_mode === "pit_us_v1" && frozenSnapshotId) {
        setConfig((current) => ({ ...current, fundamental_snapshot_id: frozenSnapshotId }));
      }
      setTab("feasibility");
    } catch (preflightError) {
      setPreflightReport(null);
      setError(errorMessage(preflightError));
    } finally {
      setPreflightBusy(false);
    }
  };

  const runExperiment = async () => {
    setRunning(true);
    setError("");
    try {
      const result = await localAgentPost<FactorLabSnapshot>(
        `${API_ROOT}/run`,
        experimentRequest(),
        { timeoutMs: 600000, retries: 0 }
      );
      setSnapshot(result);
      setPreflightReport(result.factor_feasibility || result.feasibility || null);
      setTab("overview");
      const [registryResponse, experimentsResponse] = await Promise.all([
        localAgentGet<{ ok: boolean; registry: FactorRegistry }>(`${API_ROOT}/registry`, {
          cacheTtlMs: 0,
          retries: 0,
        }),
        localAgentGet<{ ok: boolean; experiments: FactorExperiment[] }>(`${API_ROOT}/experiments?limit=50`, {
          cacheTtlMs: 0,
          retries: 0,
        }),
      ]);
      setRegistry(registryResponse.registry || null);
      setExperiments(experimentsResponse.experiments || []);
      await loadPaperState();
    } catch (runError) {
      setError(errorMessage(runError));
    } finally {
      setRunning(false);
    }
  };

  const publishPaperHandoff = async () => {
    if (!snapshot) return;
    setPaperBusy("publish");
    setPaperMessage("");
    try {
      const response = await localAgentPost<{ ok: boolean; duplicate?: boolean; handoff: PaperHandoff }>(
        `${API_ROOT}/paper-handoffs`,
        {
          market: snapshot.market,
          snapshot_id: snapshot.snapshot_id,
          artifact_hash: snapshot.artifact_hash,
          confirmation: "PUBLISH_PAPER_ONLY",
          max_snapshot_age_days: 7,
          min_test_days: config.paper_min_test_days,
          min_sharpe_ratio: config.paper_min_sharpe,
          max_drawdown_pct: config.paper_max_drawdown,
        },
        { timeoutMs: 30000, retries: 0 }
      );
      setPaperHandoff(response.handoff || null);
      setPaperMessage(response.duplicate ? "相同批次已发布，未重复入账" : "Paper 批次已发布，等待消费");
    } catch (publishError) {
      setPaperMessage(errorMessage(publishError));
    } finally {
      setPaperBusy("");
    }
  };

  const consumePaperHandoff = async () => {
    if (!paperHandoff) return;
    setPaperBusy("consume");
    setPaperMessage("");
    try {
      const response = await localAgentPost<{ ok: boolean; status?: string; duplicate?: boolean; result?: Record<string, unknown>; ledger?: PaperLedger }>(
        `${API_ROOT}/paper-handoffs/${encodeURIComponent(paperHandoff.handoff_id)}/consume`,
        {
          market: paperHandoff.market,
          price_source: "handoff_reference",
          initial_capital: Number(snapshot?.config?.initial_capital || 100000),
          commission_bps: 5,
          slippage_bps: 5,
          max_total_exposure: 1,
          min_cash_ratio: 0,
        },
        { timeoutMs: 30000, retries: 0 }
      );
      if (response.ledger) setPaperLedger(response.ledger);
      setPaperHandoff((current) => current ? { ...current, status: String(response.result?.status || current.status) } : current);
      setPaperMessage(response.status === "risk_blocked" ? "运行风控已暂停新消费，本批次未执行。请查看上方风控原因。" : response.duplicate ? "该批次已消费，返回幂等结果；请查看下方原始目标差额。" : `Paper：${paperStatus(String(response.result?.status || "completed"))}；请查看下方原始目标差额与权重偏差。`);
      await Promise.all([loadPaperState(), loadWorker()]);
    } catch (consumeError) {
      setPaperMessage(errorMessage(consumeError));
    } finally {
      setPaperBusy("");
    }
  };

  const evaluations = useMemo(() => {
    const selected = new Set((snapshot?.selected_factors || []).map((item) => item.id));
    return [...(snapshot?.factor_evaluations || [])].sort((left, right) => {
      const selectedDelta = Number(selected.has(right.proposal.id)) - Number(selected.has(left.proposal.id));
      if (selectedDelta) return selectedDelta;
      const eligibleDelta = Number(right.eligible) - Number(left.eligible);
      if (eligibleDelta) return eligibleDelta;
      return right.segments.validation.rank_ic_mean - left.segments.validation.rank_ic_mean;
    });
  }, [snapshot]);

  const selectedWeights = useMemo(
    () => new Map((snapshot?.selected_factors || []).map((item) => [item.id, item.weight])),
    [snapshot]
  );
  const registryFactors = registry?.markets?.[config.market]?.factors || {};
  const metrics = snapshot?.portfolio_backtest?.metrics;
  const sourceRows = Object.entries(snapshot?.source_comparison || {});
  const familyCount = Object.keys(catalog?.families || {}).length;
  const equityCurve = snapshot?.portfolio_backtest?.equity_curve || [];
  const chartOption = useMemo(
    () => ({
      animation: false,
      backgroundColor: "transparent",
      color: ["#2dd4bf", "#94a3b8"],
      grid: { left: 18, right: 16, top: 38, bottom: 24, containLabel: true },
      legend: { top: 4, right: 8, textStyle: { color: "#94a3b8", fontSize: 11 } },
      tooltip: { trigger: "axis", backgroundColor: "#111922", borderColor: "#334155", textStyle: { color: "#e2e8f0" } },
      xAxis: {
        type: "category",
        boundaryGap: false,
        data: equityCurve.map((item) => item.date),
        axisLine: { lineStyle: { color: "#334155" } },
        axisLabel: { color: "#64748b", fontSize: 10, hideOverlap: true },
      },
      yAxis: {
        type: "value",
        scale: true,
        axisLabel: { color: "#64748b", fontSize: 10 },
        splitLine: { lineStyle: { color: "rgba(71, 85, 105, 0.28)" } },
      },
      series: [
        {
          name: "因子组合",
          type: "line",
          data: equityCurve.map((item) => item.equity),
          showSymbol: false,
          lineStyle: { width: 2 },
          areaStyle: { color: "rgba(45, 212, 191, 0.08)" },
        },
        {
          name: "等权基准",
          type: "line",
          data: equityCurve.map((item) => item.benchmark_equity),
          showSymbol: false,
          lineStyle: { width: 1.5, type: "dashed" },
        },
      ],
    }),
    [equityCurve]
  );

  const feasibilityCandidateCount = preflightReport?.candidate_rows?.length
    ?? snapshot?.factor_feasibility?.candidate_rows?.length
    ?? snapshot?.feasibility?.candidate_rows?.length
    ?? (snapshot?.factor_feasibility || snapshot?.feasibility ? snapshot.factor_evaluations.length : undefined);

  const tabs: Array<{ id: LabTab; label: string; icon: typeof BarChart3; count?: number }> = [
    { id: "overview", label: "组合回测", icon: BarChart3 },
    { id: "factors", label: "因子评价", icon: Layers3, count: evaluations.length },
    { id: "feasibility", label: "数据可行性", icon: Database, count: feasibilityCandidateCount },
    { id: "shadow", label: "Shadow 计划", icon: Target, count: snapshot?.shadow_plan?.signals?.length || 0 },
    { id: "history", label: "实验账本", icon: History, count: experiments.length },
  ];

  return (
    <div className="grid min-w-0 gap-4 xl:grid-cols-[21rem_minmax(0,1fr)]">
      <aside className="panel h-fit min-w-0 xl:sticky xl:top-5">
        <SectionHeader
          title="实验配置"
          description={`${familyCount || 20} 个白名单因子族，默认模板覆盖 ${catalog?.default_template_count || 46} 个参数组合`}
          actions={
            <button
              type="button"
              title="刷新当前市场快照"
              aria-label="刷新当前市场快照"
              className="btn-secondary flex h-11 w-11 items-center justify-center p-0"
              disabled={loading || running}
              onClick={() => void loadWorkspace(config.market)}
            >
              <RefreshCw className={loading ? "animate-spin" : ""} size={16} aria-hidden />
            </button>
          }
        />

        <div className="mt-5 space-y-5">
          <fieldset>
            <legend className="field-label mb-2">研究市场</legend>
            <div className="grid grid-cols-3 gap-1 rounded-md border border-slate-700/70 bg-slate-950/55 p-1">
              {(Object.keys(MARKET_LABELS) as FactorMarket[]).map((market) => (
                <button
                  key={market}
                  type="button"
                  className={`min-h-11 rounded-md px-2 text-sm font-medium transition ${
                    config.market === market
                      ? "bg-teal-500/20 text-teal-100 shadow-[inset_0_0_0_1px_rgba(45,212,191,0.28)]"
                      : "text-slate-400 hover:bg-slate-800 hover:text-slate-200"
                  }`}
                  onClick={() => updateConfig("market", market)}
                  disabled={running || !!paperBusy || workerBusy || riskBusy || strategyBusy}
                >
                  {MARKET_LABELS[market]}
                </button>
              ))}
            </div>
          </fieldset>

          <fieldset className="border-t border-slate-700/60 pt-4">
            <legend className="field-label mb-2">基本面数据模式</legend>
            <select
              className="input-base min-h-11"
              value={config.fundamental_data_mode}
              onChange={(event) => {
                const mode = event.target.value as LabConfig["fundamental_data_mode"];
                updateConfig("fundamental_data_mode", mode);
                if (mode === "off") updateConfig("fundamental_snapshot_id", "");
              }}
              disabled={running || preflightBusy || pitRefreshBusy}
            >
              <option value="off">关闭（仅价格/成交量）</option>
              <option value="pit_us_v1" disabled={config.market !== "us"}>启用 PIT 快照（美股 SEC）</option>
            </select>
            <div className="mt-2 flex items-start gap-2 text-[11px] leading-relaxed text-slate-500">
              <Database className="mt-0.5 shrink-0 text-cyan-300" size={14} aria-hidden />
              <span>只有披露日之后的交易日才能看到财务值；预检和回测不会自动联网刷新。</span>
            </div>
            <button
              type="button"
              className="btn-secondary mt-3 flex min-h-10 w-full items-center justify-center gap-2 disabled:cursor-not-allowed disabled:opacity-50"
              disabled={running || preflightBusy || pitRefreshBusy || config.market !== "us"}
              onClick={() => void refreshPitFundamentals()}
              title={config.market === "us" ? "明确刷新 SEC 点时基本面快照" : "首期仅支持美股 SEC"}
            >
              {pitRefreshBusy ? <RefreshCw className="animate-spin" size={15} aria-hidden /> : <RefreshCw size={15} aria-hidden />}
              {pitRefreshBusy ? "正在刷新 SEC 快照" : "刷新点时基本面快照"}
            </button>
            {config.fundamental_snapshot_id ? (
              <div className="mt-2 break-all font-mono text-[10px] text-slate-500">当前快照：{config.fundamental_snapshot_id}</div>
            ) : null}
            {pitRefreshMessage ? <div className="mt-2 text-[11px] leading-relaxed text-amber-200">{pitRefreshMessage}</div> : null}
            <button
              type="button"
              className="btn-secondary mt-3 flex min-h-10 w-full items-center justify-center gap-2 disabled:cursor-not-allowed disabled:opacity-50"
              disabled={running || preflightBusy || indexRefreshBusy}
              onClick={() => void refreshIndexSnapshot()}
              title="冻结市场基准日线；不参与股票池，也不会生成订单"
            >
              {indexRefreshBusy ? <RefreshCw className="animate-spin" size={15} aria-hidden /> : <RefreshCw size={15} aria-hidden />}
              {indexRefreshBusy ? "正在刷新指数日线" : "刷新市场指数日线"}
            </button>
            <div className="mt-2 text-[11px] leading-relaxed text-slate-500">指数快照独立保存，供后续 Beta 与行业相对强弱因子使用，不计入持仓候选。</div>
            {indexRefreshMessage ? <div className="mt-2 text-[11px] leading-relaxed text-cyan-200">{indexRefreshMessage}</div> : null}
          </fieldset>

          <label className="block">
            <span className="field-label mb-1.5 block">股票池</span>
            <textarea
              className="input-base min-h-20 resize-y"
              value={config.symbolsText}
              placeholder="留空使用 Auto Trader 当前市场股票池"
              onChange={(event) => updateConfig("symbolsText", event.target.value)}
            />
          </label>

          <div className="grid grid-cols-2 gap-3">
            <Field label="扫描范围" value={config.scan_symbols} min={3} max={200} onChange={(value) => updateConfig("scan_symbols", value)} />
            <Field label="研究候选上限" value={config.max_symbols} min={3} max={60} onChange={(value) => updateConfig("max_symbols", value)} />
            <Field label="历史天数" value={config.lookback_days} min={120} max={3650} onChange={(value) => updateConfig("lookback_days", value)} />
            <Field label="收益期 / 日" value={config.horizon_days} min={1} max={20} onChange={(value) => updateConfig("horizon_days", value)} />
            <Field label="调仓间隔 / 日" value={config.rebalance_days} min={1} max={21} onChange={(value) => updateConfig("rebalance_days", value)} />
            <Field label="持仓 Top K" value={config.top_k} min={1} max={50} onChange={(value) => updateConfig("top_k", value)} />
            <Field label="最多入选因子" value={config.max_factors} min={1} max={12} onChange={(value) => updateConfig("max_factors", value)} />
            <Field label={`初始资金 / ${MARKET_CURRENCIES[config.market]}`} value={config.initial_capital} min={1} step={10000} onChange={(value) => updateConfig("initial_capital", value)} />
            <Field label="交易成本 / bps" value={config.cost_bps} min={0} max={500} step={1} onChange={(value) => updateConfig("cost_bps", value)} />
          </div>
          <p className="text-[11px] leading-relaxed text-slate-500">
            先扫描整个股票池，再按信号日前 20 日平均成交额筛选研究候选；缺失行情会被排除并由其他标的回补，最后从候选池中选持仓 Top K。
          </p>

          <div className="border-t border-slate-700/60 pt-4">
            <div className="flex items-center justify-between gap-3">
              <div>
                <div className="text-sm font-medium text-slate-200">模板候选池</div>
                <div className="mt-0.5 text-xs text-slate-500">价量趋势、量能衍生、流动性；基本面需单独启用 PIT</div>
              </div>
              <label className="relative inline-flex min-h-11 cursor-pointer items-center">
                <input
                  type="checkbox"
                  className="peer sr-only"
                  checked={config.include_default_factors}
                  onChange={(event) => updateConfig("include_default_factors", event.target.checked)}
                />
                <span className="h-6 w-11 rounded-full border border-slate-600 bg-slate-800 transition peer-checked:border-teal-400/50 peer-checked:bg-teal-500/30 after:absolute after:left-1 after:h-4 after:w-4 after:rounded-full after:bg-slate-400 after:transition after:content-[''] peer-checked:after:translate-x-5 peer-checked:after:bg-teal-200" />
                <span className="sr-only">启用模板候选池</span>
              </label>
            </div>
          </div>

          <div className="border-t border-slate-700/60 pt-4">
            <div className="mb-3 flex items-center gap-2 text-sm font-medium text-slate-200">
              <BrainCircuit size={16} className="text-cyan-300" aria-hidden />
              LLM 候选生成
            </div>
            <Field
              label="生成候选数"
              value={config.llm_generate_count}
              min={0}
              max={20}
              onChange={(value) => updateConfig("llm_generate_count", value)}
            />
            {config.llm_generate_count > 0 ? (
              <>
                <label className="mt-3 block">
                  <span className="field-label mb-1.5 block">研究上下文</span>
                  <textarea
                    className="input-base min-h-20 resize-y"
                    maxLength={4000}
                    value={config.llm_context}
                    placeholder="例如：偏好低换手、跨行业稳定的价格量能假设"
                    onChange={(event) => updateConfig("llm_context", event.target.value)}
                  />
                </label>
                <label className="mt-3 flex min-h-11 cursor-pointer items-start gap-3 rounded-lg border border-slate-700/70 bg-slate-900/40 px-3 py-2.5 transition hover:border-slate-600">
                  <input
                    type="checkbox"
                    className="mt-0.5 h-4 w-4 rounded border-slate-600 bg-slate-900 text-teal-400 focus:ring-teal-400/50"
                    checked={config.allow_price_volume_proxy}
                    onChange={(event) => updateConfig("allow_price_volume_proxy", event.target.checked)}
                  />
                  <span className="min-w-0">
                    <span className="block text-sm font-medium text-slate-200">允许以日线价量因子作为不支持需求的代理方案</span>
                    <span className="mt-1 block text-[11px] leading-relaxed text-slate-500">
                      默认严格不生成代理；勾选后仍会清楚标注原研究需求未完整满足，只生成日线价量范围内的代理候选。
                    </span>
                  </span>
                </label>
              </>
            ) : null}
          </div>

          <details className="border-t border-slate-700/60 pt-4">
            <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 text-sm font-medium text-slate-300">
              <SlidersHorizontal size={15} aria-hidden />
              筛选阈值
            </summary>
            <div className="mt-3 grid grid-cols-2 gap-3">
              <Field label="最少 IC 期数" value={config.min_ic_periods} min={3} max={252} onChange={(value) => updateConfig("min_ic_periods", value)} />
              <Field label="最低平均 IC" value={config.min_mean_ic} min={-1} max={1} step={0.005} onChange={(value) => updateConfig("min_mean_ic", value)} />
              <div className="col-span-2">
                <Field label="相关性上限" value={config.correlation_limit} min={0.1} max={1} step={0.05} onChange={(value) => updateConfig("correlation_limit", value)} />
              </div>
              <div className="col-span-2">
                <Field label="Paper 最少测试日" value={config.paper_min_test_days} min={20} max={1000} onChange={(value) => updateConfig("paper_min_test_days", value)} />
              </div>
              <Field label="Paper 最低 Sharpe" value={config.paper_min_sharpe} min={-10} max={10} step={0.1} onChange={(value) => updateConfig("paper_min_sharpe", value)} />
              <Field label="Paper 最大回撤 / %" value={config.paper_max_drawdown} min={0} max={100} step={1} onChange={(value) => updateConfig("paper_max_drawdown", value)} />
              <div className="col-span-2 text-[11px] leading-relaxed text-slate-500">以上仅影响 Paper 模拟发布门槛；不会开启实盘下单。</div>
            </div>
          </details>

          <div className="grid gap-2">
            <button
              type="button"
              className="btn-secondary flex min-h-11 w-full items-center justify-center gap-2 disabled:cursor-not-allowed disabled:opacity-50"
              disabled={running || preflightBusy || loading}
              onClick={() => void runPreflight()}
            >
              {preflightBusy ? <RefreshCw className="animate-spin" size={17} aria-hidden /> : <Database size={17} aria-hidden />}
              {preflightBusy ? "正在检查数据" : "检查数据可行性"}
            </button>
            <button
              type="button"
              className="btn-primary flex min-h-11 w-full items-center justify-center gap-2 disabled:cursor-not-allowed disabled:opacity-50"
              disabled={running || preflightBusy || loading || (!config.include_default_factors && config.llm_generate_count === 0)}
              onClick={() => void runExperiment()}
            >
              {running ? <RefreshCw className="animate-spin" size={17} aria-hidden /> : <Play size={17} aria-hidden />}
              {running ? "实验运行中" : "运行因子实验"}
            </button>
          </div>
          <p className="text-[11px] leading-relaxed text-slate-500">先检查不会调用 LLM 或消耗 Token；运行实验时也会再次按同一数据边界校验 LLM 候选。</p>
        </div>
      </aside>

      <main className="min-w-0 space-y-4">
        <section className="panel" aria-label="Paper 市场账户">
          <SectionHeader title="Paper 市场账户" description="各市场独立记账，资金不互通；初始资金仅在首次消费建账时生效。" />
          <div className="mt-4 grid gap-3 sm:grid-cols-3">
            {(Object.keys(MARKET_LABELS) as FactorMarket[]).map((market) => {
              const account = accounts.find((row) => row.market === market);
              return (
                <button key={market} type="button" aria-pressed={config.market === market}
                  aria-label={`切换至${MARKET_LABELS[market]} Paper 账户`}
                  disabled={running || !!paperBusy || workerBusy || riskBusy || strategyBusy}
                  onClick={() => updateConfig("market", market)}
                  className={`min-w-0 rounded-lg border p-4 text-left ${config.market === market ? "border-teal-500/60 bg-teal-500/10" : "border-slate-700/60 bg-slate-950/30"}`}>
                  <div className="flex flex-wrap items-center justify-between gap-2 text-sm text-slate-200">
                    <span>{MARKET_LABELS[market]} · {MARKET_CURRENCIES[market]}</span>
                    <StatusBadge tone={account?.worker_running ? "success" : "neutral"}>{!account ? "未加载" : account.worker_running ? "运行中" : "已停止"}</StatusBadge>
                  </div>
                  <div className="mt-3 text-lg font-semibold text-slate-100">{!account ? "--" : account.initialized ? formatMoney(account.equity) : "尚未建账"}</div>
                  <div className="mt-1 text-xs text-slate-400">{account?.initialized ? `净值 · 现金 ${formatMoney(account.cash)} · 持仓 ${account.position_count}` : "首次消费后记录资金与持仓"}</div>
                </button>
              );
            })}
          </div>
          <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
            <span className="text-sm text-slate-300">当前：{MARKET_LABELS[config.market]} Paper · {MARKET_CURRENCIES[config.market]}</span>
            <div className="flex flex-wrap gap-2">
              <button type="button" className="btn-secondary inline-flex min-h-11 items-center gap-2" disabled={workerBusy || !!paperBusy || !workerState} onClick={() => void controlWorker(workerState?.running ? "stop" : "start")}>
                {workerState?.running ? <Square size={15} aria-hidden /> : <Play size={15} aria-hidden />}{workerState?.running ? "停止" : "启动定时消费"}
              </button>
              <button type="button" className="btn-secondary inline-flex min-h-11 items-center gap-2" disabled={workerBusy || !!paperBusy || !workerState || workerState.running} onClick={() => void controlWorker("run-once")}>
                <RefreshCw size={15} className={workerBusy ? "animate-spin" : ""} aria-hidden />扫描并补估值
              </button>
            </div>
          </div>
          <p className="mt-2 text-xs text-slate-400">启停仅作用于当前市场；关闭页面后继续运行。后端重启后会恢复此前已启用的 Worker，并补齐无调仓变更期间的完整交易日估值。</p>
          {accountError || workerError ? <p role="alert" className="mt-2 break-words text-xs text-amber-200">{accountError || workerError}</p> : null}
        </section>
        <FactorPaperRisk key={config.market} market={config.market} disabled={running || !!paperBusy || workerBusy} onBusyChange={setRiskBusy} />
        <FactorStrategyPanel key={`strategy-${config.market}`} market={config.market} snapshot={snapshot}
          gates={{ min_test_days: config.paper_min_test_days, min_sharpe_ratio: config.paper_min_sharpe, max_drawdown_pct: config.paper_max_drawdown }}
          disabled={running || !!paperBusy || workerBusy || riskBusy} onBusyChange={setStrategyBusy}
          onPublished={async () => { await Promise.all([loadPaperState(), loadWorker()]); }} />
        {error ? (
          <div className="status-banner flex items-start gap-3 p-3 text-sm" role="alert">
            <AlertTriangle className="mt-0.5 shrink-0" size={17} aria-hidden />
            <span className="whitespace-pre-line break-words">{error}</span>
          </div>
        ) : null}

        <section className="panel">
          <div className="flex flex-wrap items-start justify-between gap-4">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="text-base font-semibold text-white">{MARKET_LABELS[config.market]}最新快照</h2>
                {snapshot ? <StatusBadge tone="success">已完成</StatusBadge> : <StatusBadge>无快照</StatusBadge>}
                <StatusBadge tone="warning">禁止执行</StatusBadge>
              </div>
              <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-500">
                <span>生成 {formatDateTime(snapshot?.generated_at)}</span>
                <span>快照 {snapshot?.snapshot_id || "--"}</span>
                <span>制品 {shortHash(snapshot?.artifact_hash)}</span>
              </div>
            </div>
            <div className="flex items-center gap-2 text-xs text-slate-400">
              <Database size={15} aria-hidden />
              {snapshot?.data_manifest?.symbol_count || 0} 个标的
              <span className="text-slate-700">/</span>
              {snapshot?.data_manifest?.calendar_rows || 0} 个交易日
            </div>
          </div>
        </section>

        {snapshot ? (
          <>
            <section className="grid grid-cols-2 gap-3 lg:grid-cols-3 2xl:grid-cols-6">
              <MetricCard label="入选因子" value={snapshot.selected_factors.length} detail={`${snapshot.factor_evaluations.length} 个候选`} tone="cyan" />
              <MetricCard label="样本外收益" value={formatPercent(metrics?.total_return_pct)} detail={`基准 ${formatPercent(metrics?.benchmark_total_return_pct)}`} tone={(metrics?.total_return_pct || 0) >= 0 ? "emerald" : "rose"} />
              <MetricCard label="超额收益" value={formatPercent(metrics?.excess_return_pct)} detail="相对股票池等权" tone={(metrics?.excess_return_pct || 0) >= 0 ? "emerald" : "rose"} />
              <MetricCard label="Sharpe" value={formatNumber(metrics?.sharpe_ratio)} detail={`${metrics?.trading_days || 0} 个测试交易日`} />
              <MetricCard label="最大回撤" value={formatPercent(metrics?.max_drawdown_pct)} detail={`年化波动 ${formatPercent(metrics?.annual_volatility_pct)}`} tone="amber" />
              <MetricCard label="估算成本" value={formatMoney(metrics?.estimated_cost)} detail={`${metrics?.rebalance_count || 0} 次调仓`} />
            </section>

            <nav className="flex min-w-0 gap-1 overflow-x-auto rounded-md border border-slate-700/70 bg-slate-900/80 p-1" aria-label="因子实验视图">
              {tabs.map((item) => {
                const TabIcon = item.icon;
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`flex min-h-11 min-w-max items-center gap-2 rounded-md px-3 text-sm font-medium transition ${
                      tab === item.id ? "bg-slate-700/70 text-white" : "text-slate-400 hover:bg-slate-800 hover:text-slate-200"
                    }`}
                    aria-current={tab === item.id ? "page" : undefined}
                    onClick={() => setTab(item.id)}
                  >
                    <TabIcon size={15} aria-hidden />
                    {item.label}
                    {item.count !== undefined ? <span className="text-xs text-slate-500">{item.count}</span> : null}
                  </button>
                );
              })}
            </nav>

            {tab === "overview" ? (
              <div className="space-y-4">
                <section className="panel">
                  <SectionHeader
                    title="样本外净值"
                    description={`${snapshot.split?.test?.start || "--"} 至 ${snapshot.split?.test?.end || "--"}，信号收盘生成、下一交易日开盘执行`}
                    actions={<StatusBadge tone={snapshot.portfolio_backtest.ok ? "success" : "danger"}>{snapshot.portfolio_backtest.ok ? "回测有效" : snapshot.portfolio_backtest.error || "回测失败"}</StatusBadge>}
                  />
                  {equityCurve.length ? (
                    <ReactECharts option={chartOption} style={{ height: 360, width: "100%" }} notMerge lazyUpdate />
                  ) : (
                    <EmptyState title="暂无净值曲线" detail="当前实验没有通过训练集与验证集门槛的因子。" />
                  )}
                </section>

                <section className="panel">
                  <SectionHeader title="候选来源对比" description="选因只使用训练集与验证集；测试集不参与因子筛选" />
                  <div className="table-shell mt-4">
                    <table className="min-w-[680px] w-full text-left text-sm">
                      <thead className="table-head text-xs">
                        <tr>
                          <th className="px-3 py-2.5">来源</th>
                          <th className="px-3 py-2.5 text-right">候选</th>
                          <th className="px-3 py-2.5 text-right">已评估</th>
                          <th className="px-3 py-2.5 text-right">数据阻断</th>
                          <th className="px-3 py-2.5 text-right">达标</th>
                          <th className="px-3 py-2.5 text-right">入选</th>
                          <th className="px-3 py-2.5 text-right">验证 IC</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-800 text-slate-300">
                        {sourceRows.map(([source, row]) => (
                          <tr key={source}>
                            <td className="px-3 py-3 font-medium text-slate-200">{SOURCE_LABELS[source] || source}</td>
                            <td className="px-3 py-3 text-right tabular-nums">{row.candidates}</td>
                            <td className="px-3 py-3 text-right tabular-nums">{row.evaluated ?? row.candidates}</td>
                            <td className="px-3 py-3 text-right tabular-nums text-amber-200">{row.blocked ?? 0}</td>
                            <td className="px-3 py-3 text-right tabular-nums">{row.eligible}</td>
                            <td className="px-3 py-3 text-right tabular-nums text-teal-200">{row.selected}</td>
                            <td className="px-3 py-3 text-right font-mono text-xs">{formatNumber(row.validation_rank_ic_mean, 4)}</td>
                          </tr>
                        ))}
                        {!sourceRows.length ? <tr><td className="px-3 py-8 text-center text-sm text-slate-500" colSpan={7}>暂无来源统计</td></tr> : null}
                      </tbody>
                    </table>
                  </div>
                  {snapshot.llm_generation?.requested ? (
                    <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-slate-500">
                      <BrainCircuit size={14} aria-hidden />
                      <span>{snapshot.llm_generation.provider || "LLM"} / {snapshot.llm_generation.model || "--"}</span>
                      <StatusBadge tone={snapshot.llm_generation.status === "completed" ? "success" : "warning"}>{snapshot.llm_generation.status || "unknown"}</StatusBadge>
                      <span>生成 {snapshot.llm_generation.generated || 0} / 请求 {snapshot.llm_generation.requested}</span>
                      <span>Token {snapshot.llm_generation.usage?.total_tokens || 0}</span>
                      {snapshot.llm_generation.reason ? <span className="text-amber-300">{snapshot.llm_generation.reason}</span> : null}
                    </div>
                  ) : null}
                </section>
              </div>
            ) : null}

            {tab === "factors" ? (
              <section className="panel">
                <SectionHeader
                  title="横截面因子评价"
                  description={`训练 ${snapshot.split?.train?.rows || 0} / 验证 ${snapshot.split?.validation?.rows || 0} / 测试 ${snapshot.split?.test?.rows || 0} 个截面`}
                  actions={<StatusBadge tone="info">相关性上限 {formatNumber(snapshot.config?.correlation_limit, 2)}</StatusBadge>}
                />
                <div className="table-shell mt-4">
                  <table className="min-w-[940px] w-full text-left text-sm">
                    <thead className="table-head text-xs">
                      <tr>
                        <th className="px-3 py-2.5">因子</th>
                        <th className="px-3 py-2.5">状态</th>
                        <th className="px-3 py-2.5 text-right">权重</th>
                        <th className="px-3 py-2.5 text-right">训练 IC</th>
                        <th className="px-3 py-2.5 text-right">验证 IC</th>
                        <th className="px-3 py-2.5 text-right">测试 IC</th>
                        <th className="px-3 py-2.5 text-right">验证 ICIR</th>
                        <th className="px-3 py-2.5 text-right">覆盖率</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800 text-slate-300">
                      {evaluations.map((evaluation) => {
                        const selected = selectedWeights.has(evaluation.proposal.id);
                        const status = registryFactors[evaluation.proposal.id]?.status;
                        return (
                          <tr key={evaluation.proposal.id}>
                            <td className="max-w-72 px-3 py-3">
                              <div className="flex items-center gap-2">
                                <span className="truncate font-medium text-slate-100" title={evaluation.proposal.id}>{evaluation.proposal.id}</span>
                                <span className="shrink-0 text-[11px] text-slate-500">{SOURCE_LABELS[evaluation.proposal.source] || evaluation.proposal.source}</span>
                              </div>
                              <div className="mt-1 text-xs leading-relaxed text-slate-400" title={evaluation.proposal.description || factorExplanation(evaluation.proposal)}>{evaluation.proposal.description || factorExplanation(evaluation.proposal)}</div>
                              <div className="mt-1 truncate font-mono text-[11px] text-slate-600" title={evaluation.proposal.formula}>{FAMILY_LABELS[evaluation.proposal.family] || evaluation.proposal.family} · {evaluation.proposal.formula}</div>
                              {evaluation.proposal.hypothesis ? <div className="mt-1 truncate text-[11px] text-slate-600" title={evaluation.proposal.hypothesis}>研究假设：{evaluation.proposal.hypothesis}</div> : null}
                            </td>
                            <td className="px-3 py-3">
                              <StatusBadge tone={selected ? "success" : evaluation.eligible ? "info" : "neutral"}>{selected ? "入选" : evaluation.eligible ? "达标" : status === "candidate" ? "候选" : "未达标"}</StatusBadge>
                            </td>
                            <td className="px-3 py-3 text-right tabular-nums">{selected ? formatRatioPercent(selectedWeights.get(evaluation.proposal.id), 1) : "--"}</td>
                            <td className="px-3 py-3 text-right font-mono text-xs">{formatNumber(evaluation.segments.train.rank_ic_mean, 4)}</td>
                            <td className="px-3 py-3 text-right font-mono text-xs">{formatNumber(evaluation.segments.validation.rank_ic_mean, 4)}</td>
                            <td className="px-3 py-3 text-right font-mono text-xs">{formatNumber(evaluation.segments.test.rank_ic_mean, 4)}</td>
                            <td className="px-3 py-3 text-right font-mono text-xs">{formatNumber(evaluation.segments.validation.rank_ic_ir, 3)}</td>
                            <td className="px-3 py-3 text-right tabular-nums">{formatRatioPercent(evaluation.segments.validation.coverage)}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
                {snapshot.rejected_correlated?.length ? (
                  <div className="mt-3 text-xs text-slate-500">相关性去重 {snapshot.rejected_correlated.length} 个候选</div>
                ) : null}
              </section>
            ) : null}

            {tab === "feasibility" ? <FactorFeasibilityPanel snapshot={snapshot} report={preflightReport} market={config.market} /> : null}

            {tab === "shadow" ? (
              <section className="panel">
                <SectionHeader
                  title="目标仓位计划"
                  description={`基准日 ${snapshot.shadow_plan.as_of || "--"} · 测试 ${snapshot.portfolio_backtest?.metrics?.trading_days || 0} 天 / Paper 门槛 ${config.paper_min_test_days} 天 · ${snapshot.shadow_plan.execution_policy === "next_market_open" ? "下一开盘执行口径" : snapshot.shadow_plan.execution_policy || "--"}`}
                  actions={
                    <div className="flex flex-wrap items-center justify-end gap-2">
                      <StatusBadge tone="warning">实盘关闭</StatusBadge>
                      <button
                        type="button"
                        className="btn-secondary inline-flex min-h-11 items-center gap-2"
                        disabled={paperBusy !== "" || !!signalPlanIssue(snapshot)}
                        onClick={() => void publishPaperHandoff()}
                      >
                        {paperBusy === "publish" ? <RefreshCw className="animate-spin" size={15} aria-hidden /> : <Send size={15} aria-hidden />}
                        发布到 Paper
                      </button>
                    </div>
                  }
                />
                <FactorSignalQuality snapshot={snapshot} configuredTopK={config.top_k} />
                <div className="mt-4 flex items-start gap-3 rounded-md border border-amber-400/25 bg-amber-400/8 p-3 text-sm text-amber-100">
                  <ShieldAlert className="mt-0.5 shrink-0" size={17} aria-hidden />
                  <span>Paper 账本独立运行，实盘下单关闭。手动模拟使用参考价，定时消费使用券商最新行情。</span>
                </div>
                <div className="table-shell mt-4">
                  <table className="min-w-[900px] w-full text-left text-sm">
                    <thead className="table-head text-xs">
                      <tr>
                        <th className="px-3 py-2.5">排名</th>
                        <th className="px-3 py-2.5">标的</th>
                        <th className="px-3 py-2.5 text-right">综合分</th>
                        <th className="px-3 py-2.5 text-right">目标权重</th>
                        <th className="px-3 py-2.5 text-right">参考价</th>
                        <th className="px-3 py-2.5 text-right">原始目标 / 股</th>
                        <th className="px-3 py-2.5 text-right">目标名义金额</th>
                        <th className="px-3 py-2.5">信号 ID</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800 text-slate-300">
                      {(snapshot.shadow_plan.signals || []).map((signal) => (
                        <tr key={signal.signal_id || signal.symbol}>
                          <td className="px-3 py-3 tabular-nums text-slate-500">#{signal.rank}</td>
                          <td className="px-3 py-3 font-semibold text-slate-100">{signal.symbol}</td>
                          <td className="px-3 py-3 text-right font-mono text-xs">{formatNumber(signal.score, 4)}</td>
                          <td className="px-3 py-3 text-right tabular-nums text-teal-200">{formatRatioPercent(signal.target_weight)}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatNumber(signal.reference_price, 2)}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{signal.target_quantity}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatMoney(signal.target_notional)}</td>
                          <td className="px-3 py-3 font-mono text-[11px] text-slate-500">{signal.signal_id || "--"}</td>
                        </tr>
                      ))}
                      {!snapshot.shadow_plan.signals?.length ? <tr><td className="px-3 py-8 text-center text-sm text-slate-500" colSpan={8}>当前没有目标仓位</td></tr> : null}
                    </tbody>
                  </table>
                </div>
                <FactorLotPreview key={`${snapshot.market}:${snapshot.snapshot_id}`} market={snapshot.market}
                  targets={snapshot.shadow_plan.target_positions} capital={Number(snapshot.config.initial_capital || 100000)} />
                <div className="mt-4 grid gap-3 lg:grid-cols-[minmax(0,1fr)_auto]">
                  <div className="rounded-md border border-slate-700/70 bg-slate-950/35 p-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium text-slate-200">Paper Worker</span>
                      {paperHandoff ? <StatusBadge tone="info">{paperStatus(paperHandoff.status)}</StatusBadge> : <StatusBadge>未发布</StatusBadge>}
                      {paperLedger ? <StatusBadge tone="success">已加载账本</StatusBadge> : null}
                    </div>
                    <div className="mt-1 text-xs leading-relaxed text-slate-500">
                      {paperHandoff ? `批次 ${paperHandoff.handoff_id} · 只允许模拟消费` : "发布当前快照后，可在独立 Paper 账本中模拟目标仓位对账。"}
                    </div>
                    {paperMessage ? <div className="mt-2 whitespace-pre-line break-words text-xs text-teal-200">{paperMessage}</div> : null}
                  </div>
                  <div className="flex flex-wrap items-center justify-end gap-2 rounded-md border border-slate-700/70 bg-slate-950/35 p-3">
                    {paperHandoff ? (
                      <button
                        type="button"
                        className="btn-primary inline-flex min-h-11 items-center gap-2"
                        disabled={paperBusy !== ""}
                        onClick={() => void consumePaperHandoff()}
                      >
                        {paperBusy === "consume" ? <RefreshCw className="animate-spin" size={15} aria-hidden /> : <Play size={15} aria-hidden />}
                        模拟消费
                      </button>
                    ) : null}
                    {paperLedger ? (
                      <div className="text-right text-xs text-slate-400">
                        <div>Paper 净值 <span className="font-semibold text-slate-200">{formatMoney(paperLedger.equity)}</span></div>
                        <div className="mt-1">现金占比 {formatRatioPercent(paperLedger.cash_ratio)} · 持仓 {Object.keys(paperLedger.positions || {}).length}</div>
                      </div>
                    ) : null}
                  </div>
                </div>
                <div className="mt-4 border-t border-slate-700/60 pt-4">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex flex-wrap items-center gap-2 text-sm">
                      <span>定时消费</span>
                      <StatusBadge tone={workerState?.running ? "success" : "neutral"}>{workerState?.running ? "运行中" : "已停止"}</StatusBadge>
                      <span className="text-xs text-slate-400">{MARKET_LABELS[workerState?.config?.market || config.market]} · {workerState?.config?.interval_seconds || 60} 秒</span>
                    </div>
                  </div>
                  <div className="mt-2 break-words text-xs text-slate-400">
                    最近扫描：{({ outside_market_session: "等待交易时段", completed: "扫描完成", risk_blocked: "风控暂停新消费", backfill_pending: "等待历史回补", error: "扫描失败" } as Record<string, string>)[workerState?.report?.status || ""] || "尚未扫描"}
                    {workerState?.report?.updated_at ? ` · ${formatDateTime(workerState.report.updated_at)} · 新消费 ${workerState.report.consumed || 0} · 跳过 ${workerState.report.skipped || 0}` : ""}
                  </div>
                  {workerState?.report?.valuation?.status ? <div className="mt-1 text-xs text-slate-400">估值：{({ marked: "已更新", unchanged_quotes: "行情未变", ledger_changed: "账本已变更，等待下轮估值", no_positions: "暂无持仓", no_ledger: "尚未建账", error: "失败，保留上次估值" } as Record<string, string>)[workerState.report.valuation.status] || workerState.report.valuation.status}</div> : null}
                  {workerState?.report?.backfill?.status ? <div className="mt-1 text-xs text-slate-400">历史回补：{({ backfilled: "已补齐", up_to_date: "已是最近完整交易日", no_complete_price_days: "缺少完整日线，未写入", no_history_anchor: "尚无估值锚点", no_positions: "暂无持仓", position_timeline_required: "期间发生调仓，未自动补写", error: "失败，保留原账本" } as Record<string, string>)[workerState.report.backfill.status] || workerState.report.backfill.status}{workerState.report.backfill.dates?.length ? ` · ${workerState.report.backfill.dates.join("、")}` : ""}</div> : null}
                  {workerError || workerState?.report?.error || workerState?.report?.valuation?.error || workerState?.report?.results?.some((row) => row.error) ? <div role="alert" className="mt-2 break-words text-xs text-amber-200">{workerError || workerState?.report?.error || workerState?.report?.valuation?.error || workerState?.report?.results?.map((row) => row.error).filter(Boolean).join("; ")}</div> : null}
                  {paperReport ? (
                    <div className="mt-4">
                      <div className="break-words text-xs text-slate-400">最近对账 {paperReport.handoff_id} · {paperStatus(paperReport.status)} · 手续费 {formatMoney(paperReport.fees)}</div>
                      <FactorPaperReconciliation rows={paperReport.reconciliation || []} />
                    </div>
                  ) : null}
                  {paperLedger && (!paperLedger.market || paperLedger.market === config.market) ? <FactorPaperPerformance ledger={paperLedger} /> : null}
                </div>
              </section>
            ) : null}

            {tab === "history" ? (
              <section className="panel">
                <SectionHeader title="实验账本" description="按 owner 隔离保存成功与失败记录" actions={<StatusBadge tone="info">最近 {experiments.length} 条</StatusBadge>} />
                <div className="table-shell mt-4">
                  <table className="min-w-[880px] w-full text-left text-sm">
                    <thead className="table-head text-xs">
                      <tr>
                        <th className="px-3 py-2.5">时间</th>
                        <th className="px-3 py-2.5">市场</th>
                        <th className="px-3 py-2.5">状态</th>
                        <th className="px-3 py-2.5">快照</th>
                        <th className="px-3 py-2.5 text-right">候选 / 入选</th>
                        <th className="px-3 py-2.5 text-right">收益</th>
                        <th className="px-3 py-2.5 text-right">Sharpe</th>
                        <th className="px-3 py-2.5">备注</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-slate-800 text-slate-300">
                      {experiments.map((experiment, index) => (
                        <tr key={`${experiment.snapshot_id || experiment.generated_at || "row"}-${index}`}>
                          <td className="px-3 py-3 whitespace-nowrap text-xs text-slate-500">{formatDateTime(experiment.generated_at)}</td>
                          <td className="px-3 py-3">{MARKET_LABELS[(experiment.market || "us") as FactorMarket] || experiment.market}</td>
                          <td className="px-3 py-3"><StatusBadge tone={experiment.status === "completed" ? "success" : "danger"}>{experiment.status === "completed" ? "完成" : "失败"}</StatusBadge></td>
                          <td className="px-3 py-3 font-mono text-[11px] text-slate-500">{experiment.snapshot_id || "--"}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{experiment.candidate_count ?? "--"} / {experiment.selected_factor_ids?.length ?? "--"}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatPercent(experiment.backtest_metrics?.total_return_pct)}</td>
                          <td className="px-3 py-3 text-right tabular-nums">{formatNumber(experiment.backtest_metrics?.sharpe_ratio)}</td>
                          <td className="max-w-60 truncate px-3 py-3 text-xs text-slate-500" title={experiment.error}>{experiment.error || (experiment.llm_generation?.requested ? `LLM ${experiment.llm_generation.status || "--"}` : "--")}</td>
                        </tr>
                      ))}
                      {!experiments.length ? <tr><td className="px-3 py-8 text-center text-sm text-slate-500" colSpan={8}>暂无实验记录</td></tr> : null}
                    </tbody>
                  </table>
                </div>
              </section>
            ) : null}
          </>
        ) : preflightReport ? (
          <FactorFeasibilityPanel report={preflightReport} market={config.market} />
        ) : (
          <section className="panel">
            {loading ? (
              <div className="flex min-h-72 items-center justify-center gap-3 text-sm text-slate-400">
                <RefreshCw className="animate-spin" size={18} aria-hidden />
                正在读取实验快照
              </div>
            ) : (
              <EmptyState title="当前市场还没有实验快照" detail="可先检查数据可行性，确认需求边界后再运行首个因子实验。" />
            )}
          </section>
        )}

        <footer className="flex flex-wrap items-center justify-between gap-2 px-1 text-[11px] text-slate-600">
          <span className="flex items-center gap-1.5"><Clock3 size={12} aria-hidden />前视标签：下一开盘至持有期末开盘</span>
          <span className="flex items-center gap-1.5"><CheckCircle2 size={12} aria-hidden />所有信号具备确定性幂等键</span>
        </footer>
      </main>
    </div>
  );
}
