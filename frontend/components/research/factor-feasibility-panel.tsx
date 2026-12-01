import { AlertTriangle, BrainCircuit, CheckCircle2, Database, ShieldAlert } from "lucide-react";
import { MetricCard } from "@/components/ui/metric-card";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import type {
  FactorCandidateFeasibility,
  FactorFeasibility,
  FactorFeasibilityStatus,
  FactorFieldAvailability,
  FactorLabSnapshot,
  FactorMarket,
} from "./factor-lab-types";

type DisplayStatus = "computable" | "degraded" | "blocked" | "unknown";
type DisplayCandidate = {
  id: string;
  family?: string;
  status: DisplayStatus;
  requiredFields: string[];
  requiredHistory?: number | string;
  coverage?: number;
  reason?: string;
  fallback?: string;
};
type DisplayField = {
  key: string;
  label: string;
  status: DisplayStatus;
  coverage?: number;
  reason?: string;
};
type DisplayFamily = {
  id: string;
  label: string;
  status: DisplayStatus;
  requiredFields: string[];
  bounds: string;
  availableCombinations?: number;
  theoreticalCombinations?: number;
  reason?: string;
};

const MARKET_LABELS: Record<FactorMarket, string> = { us: "美股", hk: "港股", cn: "A 股" };
const FIELD_LABELS: Record<string, string> = {
  open: "开盘价",
  high: "最高价",
  low: "最低价",
  close: "收盘价",
  volume: "成交量",
  turnover: "成交额",
};
const FUNDAMENTAL_METRIC_LABELS: Record<string, string> = {
  net_margin_ttm: "TTM 净利率",
  gross_margin_ttm: "TTM 毛利率",
  operating_margin_ttm: "TTM 营业利润率",
  revenue_growth_yoy: "TTM 营收同比",
  earnings_growth_yoy: "TTM 净利润同比",
  market_cap: "总市值",
  float_market_cap: "流通市值",
  pe_ttm: "TTM 市盈率",
  pb: "市净率",
  ps_ttm: "TTM 市销率",
};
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
const PARAMETER_LABELS: Record<string, string> = {
  window: "窗口",
  short_window: "短窗口",
  long_window: "长窗口",
  price_window: "价格窗口",
  volume_window: "成交量窗口",
};
const REASON_LABELS: Record<string, string> = {
  all_supported_parameter_bounds_available: "当前股票池、字段覆盖和历史长度支持该因子族的完整白名单参数范围。",
  parameter_upper_bounds_reduced_by_available_history_or_calendar: "历史长度或完整交易日不足，系统已自动收窄可用参数上限。",
  at_least_three_symbols_with_sufficient_bars_required: "横截面排序至少需要 3 个具有足够历史的标的。",
  insufficient_common_history: "可共同使用的完整交易日不足 60 个。",
  insufficient_history_for_minimum_parameter_window: "可用历史不足以满足该因子族的最小参数窗口。",
  insufficient_train_label_samples_for_minimum_ic_periods: "收益期占用未来标签后，训练集可用 IC 截面不足设定的最少 IC 期数。",
  insufficient_validation_label_samples_for_minimum_ic_periods: "收益期占用未来标签后，验证集可用 IC 截面不足设定的最少 IC 期数。请缩短收益期、增加历史天数或降低最少 IC 期数。",
  candidate_parameters_supported: "当前参数、所需字段和历史窗口均满足计算条件。",
  family_not_present_in_feasibility_report: "该因子族不在本次数据可行性范围内。",
  family_not_computable: "该因子族的前置数据条件尚未满足。",
  no_computable_factor_family: "当前没有可供 LLM 使用的可计算因子族。",
  explicit_price_volume_proxy_confirmation_required: "研究上下文包含当前数据不能满足的要求；如只接受日线价量代理，需要明确勾选代理方案。",
  price_volume_proxy_explicitly_allowed: "已明确允许日线价量代理；原研究需求仍未被完整满足。",
  research_requirement_not_supported_by_current_data: "研究上下文需要的数据尚未接入，已按严格模式阻止 LLM 生成。",
  fundamental_data_mode_off: "基本面数据模式处于关闭状态。",
  pit_snapshot_not_selected: "尚未选择冻结的 PIT 基本面快照。",
  pit_snapshot_market_mismatch: "快照市场与本次实验市场不一致。",
  pit_us_v1_market_unsupported: "PIT 美股 SEC 模式只适用于美股市场。",
  no_supported_pit_metric_with_cross_sectional_coverage: "当前快照没有至少覆盖 3 个标的的可用基本面指标。",
  pit_metric_unavailable_in_frozen_snapshot: "该指标在当前冻结快照中的横截面覆盖不足。",
  pit_panel_missing_for_candidate: "因子面板未生成，候选已阻断。",
  pit_observations_outside_requested_session_range: "快照有记录，但披露生效日不在本次历史区间内。",
};
const RESEARCH_REQUIREMENT_LABELS: Record<string, string> = {
  fundamental_financial_data: "财务报表 / 估值数据",
  news_or_sentiment: "新闻 / 舆情数据",
  intraday_or_order_book: "分时 / 订单簿数据",
  options_or_derivatives: "期权 / 衍生品数据",
  high_low_range_data: "最高价 / 最低价区间数据",
};
const OHLCV_FIELDS = ["open", "high", "low", "close", "volume", "turnover"];

function numberValue(value: unknown): number | undefined {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : undefined;
}

function statusOf(value?: FactorFeasibilityStatus): DisplayStatus {
  const status = String(value || "").trim().toLowerCase();
  if (["computable", "ready", "supported", "available", "ok", "complete", "completed"].includes(status)) return "computable";
  if (["degraded", "partial", "limited", "fallback"].includes(status)) return "degraded";
  if (["blocked", "unsupported", "unavailable", "missing", "failed", "error"].includes(status)) return "blocked";
  return "unknown";
}

function statusLabel(status: DisplayStatus): string {
  return { computable: "可计算", degraded: "需降级", blocked: "已阻断", unknown: "未报告" }[status];
}

function statusTone(status: DisplayStatus): "success" | "warning" | "danger" | "neutral" {
  if (status === "computable") return "success";
  if (status === "degraded") return "warning";
  if (status === "blocked") return "danger";
  return "neutral";
}

function humanizeReason(value?: string): string | undefined {
  if (!value) return undefined;
  if (REASON_LABELS[value]) return REASON_LABELS[value];
  const parameterExceeds = /^parameter_exceeds_feasible_upper_bound:([^:]+):(\d+)>(\d+)$/.exec(value);
  if (parameterExceeds) {
    const [, parameter, actual, maximum] = parameterExceeds;
    return `${PARAMETER_LABELS[parameter] || parameter}设为 ${actual}，超过当前数据可支持的上限 ${maximum}。`;
  }
  const missingFields = /^required_fields_unavailable:(.+)$/.exec(value);
  if (missingFields) {
    return `缺少或覆盖不足的必要字段：${missingFields[1].split(",").map((field) => FIELD_LABELS[field] || field).join("、")}。`;
  }
  // Keep unexpected backend values inspectable rather than hiding them, while
  // ensuring the normal user path is fully Chinese.
  return value;
}

function humanizeResearchRequirement(item: string | { category?: string; matched_terms?: string[]; reason?: string }): string {
  if (typeof item === "string") return humanizeReason(item) || item;
  const label = RESEARCH_REQUIREMENT_LABELS[item.category || ""] || item.category || "未支持字段";
  const terms = item.matched_terms?.length ? `（命中：${item.matched_terms.join("、")}）` : "";
  return `${label}${terms}：当前实验只读取同市场股票的日频开盘价、收盘价和成交量，无法验证这类要求。`;
}

function coverageValue(row: FactorCandidateFeasibility): number | undefined {
  const direct = numberValue(row.coverage ?? row.coverage_pct);
  if (direct !== undefined) return direct;
  const usable = numberValue(row.usable_symbol_count);
  const requested = numberValue(row.requested_symbol_count);
  return usable !== undefined && requested && requested > 0 ? usable / requested : undefined;
}

function requiredHistoryValue(row: FactorCandidateFeasibility): number | string | undefined {
  return row.required_history ?? row.required_window;
}

function formatCoverage(value?: number): string {
  if (value === undefined) return "--";
  const percent = value <= 1 ? value * 100 : value;
  return `${percent.toFixed(percent >= 10 ? 0 : 1)}%`;
}

function formatRequiredHistory(value?: number | string): string {
  if (value === undefined) return "--";
  return typeof value === "number" ? `${value} 日` : value;
}

function formatFallback(value?: string | string[]): string | undefined {
  if (Array.isArray(value)) return value.filter(Boolean).join("；") || undefined;
  return value || undefined;
}

function fieldStatus(value: FactorFieldAvailability | boolean | null | undefined): DisplayStatus {
  if (typeof value === "boolean") return value ? "computable" : "blocked";
  if (!value) return "unknown";
  if (value.status) return statusOf(value.status);
  if (value.available === true) return "computable";
  if (value.available === false) return "blocked";
  return "unknown";
}

function summaryCount(feasibility: FactorFeasibility, status: DisplayStatus, fallback: number): number {
  const candidateValue = feasibility.candidate_summary?.[status as "computable" | "degraded" | "blocked"];
  const value = candidateValue ?? feasibility.summary?.[status as "computable" | "degraded" | "blocked"];
  return numberValue(value) ?? fallback;
}

function candidateRows(snapshot: FactorLabSnapshot | null | undefined, feasibility: FactorFeasibility): DisplayCandidate[] {
  const requestedSymbols = numberValue(feasibility.summary?.requested_symbol_count ?? feasibility.summary?.requested_symbols);
  const toDisplay = (row: FactorCandidateFeasibility, fallback: FactorCandidateFeasibility | undefined, id: string): DisplayCandidate => ({
    id: row.display_name || row.factor_id || row.id || id,
    family: row.family || fallback?.family,
    status: statusOf(row.status || fallback?.status),
    requiredFields: row.required_fields || fallback?.required_fields || [],
    requiredHistory: requiredHistoryValue(row) ?? (fallback ? requiredHistoryValue(fallback) : undefined),
    coverage: coverageValue(row) ?? (fallback ? coverageValue(fallback) : undefined) ?? (fallback && requestedSymbols && requestedSymbols > 0 && fallback.usable_symbol_count !== undefined ? fallback.usable_symbol_count / requestedSymbols : undefined),
    reason: row.reason || fallback?.reason,
    fallback: formatFallback(row.fallback) || row.fallback_mode || row.fallback_reason || formatFallback(fallback?.fallback) || fallback?.fallback_mode || fallback?.fallback_reason
      || (statusOf(row.status || fallback?.status) === "degraded" ? "收窄参数范围" : statusOf(row.status || fallback?.status) === "blocked" ? "无可用回退" : undefined),
  });

  if (feasibility.candidate_rows?.length) {
    return feasibility.candidate_rows.map((row, index) => toDisplay(row, feasibility.families?.[row.family || ""], `候选 ${index + 1}`));
  }

  const fromEvaluations = (snapshot?.factor_evaluations || [])
    .map((evaluation) => {
      const candidate = evaluation.feasibility || evaluation.proposal.feasibility;
      const family = evaluation.proposal.family;
      const familyFallback = feasibility.families?.[candidate?.family || family];
      if (!candidate && !familyFallback) return null;
      return toDisplay(candidate || { family }, familyFallback, evaluation.proposal.display_name || evaluation.proposal.id);
    })
    .filter((row): row is DisplayCandidate => row !== null);
  if (fromEvaluations.length) return fromEvaluations;

  return Object.entries(feasibility.families || {}).map(([family, row]) => toDisplay(row, undefined, FAMILY_LABELS[family] || family));
}

function fieldsFor(feasibility: FactorFeasibility): DisplayField[] {
  return OHLCV_FIELDS.map((key) => {
    const field = feasibility.fields?.[key];
    const detail = typeof field === "object" && field !== null ? field : undefined;
    return {
      key,
      label: FIELD_LABELS[key],
      status: fieldStatus(field),
      coverage: numberValue(detail?.coverage ?? detail?.coverage_pct),
      reason: detail?.reason,
    };
  });
}

function fundamentalFieldsFor(feasibility: FactorFeasibility): DisplayField[] {
  const rows = feasibility.fundamental?.fields || {};
  const metricKeys = feasibility.fundamental?.metrics?.length
    ? feasibility.fundamental.metrics
    : Object.keys(rows);
  return metricKeys.map((key) => {
    const detail = rows[key];
    return {
      key,
      label: FUNDAMENTAL_METRIC_LABELS[key] || key,
      status: fieldStatus(detail),
      coverage: numberValue(detail?.coverage ?? detail?.coverage_pct),
      reason: detail?.reason,
    };
  });
}

function familyRows(feasibility: FactorFeasibility): DisplayFamily[] {
  return Object.entries(feasibility.families || {}).map(([id, row]) => {
    const bounds = Object.entries(row.parameter_bounds || {}).map(([name, value]) => {
      if (value.allowed?.length) {
        const rendered = value.allowed.map((item) => FUNDAMENTAL_METRIC_LABELS[String(item)] || String(item)).join("、");
        return `${PARAMETER_LABELS[name] || name}：${rendered}`;
      }
      const minimum = value.min === undefined ? "--" : value.min;
      const maximum = value.max === undefined ? "--" : value.max;
      return `${PARAMETER_LABELS[name] || name} ${minimum}–${maximum}`;
    }).join("；");
    return {
      id,
      label: FAMILY_LABELS[id] || id,
      status: statusOf(row.status),
      requiredFields: row.required_fields || [],
      bounds: bounds || "--",
      availableCombinations: numberValue(row.available_parameter_combinations),
      theoreticalCombinations: numberValue(row.theoretical_parameter_combinations),
      reason: humanizeReason(row.reason),
    };
  });
}

function dailyStatus(fields: DisplayField[]): DisplayStatus {
  if (fields.every((field) => field.status === "computable")) return "computable";
  if (fields.some((field) => field.status === "blocked")) return "blocked";
  if (fields.some((field) => field.status === "computable" || field.status === "degraded")) return "degraded";
  return "unknown";
}

export function FactorFeasibilityPanel({
  snapshot,
  report,
  market,
}: {
  snapshot?: FactorLabSnapshot | null;
  report?: FactorFeasibility | null;
  market?: FactorMarket;
}) {
  const feasibility = report || snapshot?.factor_feasibility || snapshot?.feasibility;
  const selectedMarket = market || snapshot?.market || "us";

  if (!feasibility) {
    return (
      <section className="panel">
        <SectionHeader title="数据可行性" description="该快照生成时尚未记录日线字段、历史窗口和候选计算前置条件。" />
        <div className="mt-4 flex min-h-48 flex-col items-center justify-center px-6 text-center">
          <Database className="mb-4 text-slate-600" size={34} aria-hidden />
          <div className="text-sm font-semibold text-slate-300">暂无可行性审计</div>
          <p className="mt-1 max-w-md text-xs leading-relaxed text-slate-500">重新运行实验后会保存本次股票池、完整交易日与候选因子的计算可行性。</p>
        </div>
      </section>
    );
  }

  const rows = candidateRows(snapshot, feasibility);
  const fields = fieldsFor(feasibility);
  const fundamental = feasibility.fundamental;
  const fundamentalFields = fundamentalFieldsFor(feasibility);
  const fundamentalStatus = statusOf(fundamental?.status || fundamental?.diagnostics?.status);
  const families = familyRows(feasibility);
  const counts = rows.reduce<Record<DisplayStatus, number>>(
    (result, row) => ({ ...result, [row.status]: result[row.status] + 1 }),
    { computable: 0, degraded: 0, blocked: 0, unknown: 0 }
  );
  const computable = summaryCount(feasibility, "computable", counts.computable);
  const degraded = summaryCount(feasibility, "degraded", counts.degraded);
  const blocked = summaryCount(feasibility, "blocked", counts.blocked);
  const overallStatus = statusOf(feasibility.status) !== "unknown"
    ? statusOf(feasibility.status)
    : blocked > 0 && computable === 0 && degraded === 0
      ? "blocked"
      : degraded > 0 || blocked > 0
        ? "degraded"
        : computable > 0
          ? "computable"
          : "unknown";
  const usableSymbols = numberValue(feasibility.summary?.usable_symbol_count ?? feasibility.summary?.usable_symbols) ?? numberValue(feasibility.symbols?.usable_symbol_count) ?? snapshot?.data_manifest?.symbol_count;
  const requestedSymbols = numberValue(feasibility.summary?.requested_symbol_count ?? feasibility.summary?.requested_symbols) ?? numberValue(feasibility.symbols?.requested_symbol_count) ?? snapshot?.data_manifest?.symbols?.length;
  const calendarRows = numberValue(feasibility.summary?.calendar_rows) ?? numberValue(feasibility.calendar?.calendar_rows ?? feasibility.calendar?.common_close_rows ?? feasibility.calendar?.rows) ?? snapshot?.data_manifest?.calendar_rows;
  const availableCombinations = numberValue(feasibility.summary?.available_parameter_combinations);
  const theoreticalCombinations = numberValue(feasibility.summary?.theoretical_parameter_combinations);
  const unavailableCombinations = numberValue(feasibility.summary?.unavailable_parameter_combinations);
  const latestCompleteDate = feasibility.as_of || feasibility.calendar?.latest_complete_date || feasibility.calendar?.latest_completed_date || feasibility.latest_complete_date || feasibility.calendar?.last_date || snapshot?.data_manifest?.last_date;
  const fieldStatusValue = dailyStatus(fields);
  const unsupported = feasibility.unsupported_research_requirements || [];
  const llmPlan = feasibility.llm_generation_plan;
  const supportedFamilies = (llmPlan?.supported_families || []).map((family) => FAMILY_LABELS[family] || family);
  const llmPlanText = llmPlan?.requested
    ? llmPlan.allowed
      ? `${llmPlan.generated === undefined ? "当前数据允许" : "本次实际通过校验"} ${llmPlan.generated === undefined ? "最多生成" : "生成"} ${llmPlan.generated === undefined ? llmPlan.requested : llmPlan.generated} / 请求 ${llmPlan.requested} 个 LLM 候选；可用因子族：${supportedFamilies.join("、") || "--"}。`
      : `本次请求 ${llmPlan.requested} 个 LLM 候选，但${humanizeReason(llmPlan.reason) || "当前数据没有可用的因子族"}。`
    : "本次未请求 LLM 生成候选；仍可检查模板与手工候选的计算条件。";
  const researchStatus = statusOf(feasibility.research_requirement_status);
  const labelCapacity = feasibility.label_capacity;
  const labelSegments = labelCapacity?.segments || {};

  return (
    <div className="space-y-4">
      <section className="panel">
        <SectionHeader
          title="数据可行性"
          description="按本次实验的完整日线、股票池和候选参数审计计算前置条件。"
          actions={<StatusBadge tone={statusTone(overallStatus)}>{statusLabel(overallStatus)}</StatusBadge>}
        />
        <div className="mt-4 grid grid-cols-2 gap-3 lg:grid-cols-5">
          <MetricCard label="可计算候选" value={computable} detail="满足当前计算条件" tone="emerald" />
          <MetricCard label="需降级候选" value={degraded} detail="可用受限路径计算" tone="amber" />
          <MetricCard label="已阻断候选" value={blocked} detail="缺少必要数据或历史" tone="rose" />
          <MetricCard
            label="可用标的"
            value={usableSymbols === undefined ? "--" : `${usableSymbols}${requestedSymbols !== undefined ? ` / ${requestedSymbols}` : ""}`}
            detail={calendarRows === undefined ? "交易日日历未报告" : `${calendarRows} 个交易日`}
            tone="cyan"
          />
          <MetricCard
            label="可搜索组合"
            value={availableCombinations === undefined ? "--" : `${availableCombinations}${theoreticalCombinations !== undefined ? ` / ${theoreticalCombinations}` : ""}`}
            detail={unavailableCombinations === undefined ? "白名单参数组合，不等于 IC 达标数" : `不可生成 ${unavailableCombinations} 种；不等于 IC 达标数`}
            tone="default"
          />
        </div>
        {llmPlan ? (
          <div className="mt-4 flex items-start gap-3 border-t border-slate-700/60 pt-4 text-xs leading-relaxed text-slate-400">
            <BrainCircuit className="mt-0.5 shrink-0 text-violet-300" size={16} aria-hidden />
            <span><span className="font-medium text-slate-200">LLM 生成边界：</span>{llmPlanText} 本次记录的 Token 消耗 {llmPlan.token_spend ?? 0}。</span>
          </div>
        ) : null}
        {labelCapacity ? (
          <div className="mt-3 flex items-start gap-3 border-t border-slate-700/60 pt-3 text-xs leading-relaxed text-slate-500">
            <Database className="mt-0.5 shrink-0 text-cyan-300" size={16} aria-hidden />
            <span>IC 标签容量：收益期 {labelCapacity.horizon_days ?? "--"} 日（未来开盘标签偏移 {labelCapacity.forward_label_offset_sessions ?? "--"} 个交易日）；训练 {labelSegments.train ?? 0}、验证 {labelSegments.validation ?? 0}、测试 {labelSegments.test ?? 0} 个可标注截面。</span>
          </div>
        ) : null}
        {researchStatus !== "computable" ? (
          <div className={`mt-3 flex items-start gap-3 border-t border-slate-700/60 pt-3 text-xs leading-relaxed ${researchStatus === "blocked" ? "text-rose-200" : "text-amber-100"}`}>
            <ShieldAlert className="mt-0.5 shrink-0" size={16} aria-hidden />
            <span><span className="font-medium">研究需求状态：</span>{humanizeReason(feasibility.research_requirement_reason) || "研究上下文包含当前数据范围之外的要求。"} {researchStatus === "blocked" ? "LLM 已被阻止生成，不会把缺失的数据需求伪装成可回测因子。" : "当前仅会以明确同意的日线价量代理继续，原需求不会被标记为已完整满足。"}</span>
          </div>
        ) : null}
      </section>

      <section className="panel">
        <SectionHeader
          title="点时基本面数据能力"
          description="财报值按披露日后的首个完整交易日生效；没有披露日期的记录不会进入面板。"
          actions={<StatusBadge tone={statusTone(fundamentalStatus)}>{statusLabel(fundamentalStatus)}</StatusBadge>}
        />
        <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-500">
          <span>模式：<span className="text-slate-300">{fundamental?.mode === "pit_us_v1" ? "PIT 美股 SEC" : "关闭"}</span></span>
          <span>快照：<span className="font-mono text-slate-300">{fundamental?.snapshot_id || "--"}</span></span>
          <span>来源：<span className="text-slate-300">{Object.keys(fundamental?.diagnostics?.sources || {}).join("、") || "--"}</span></span>
        </div>
        {fundamental?.reason ? <p className="mt-2 text-xs leading-relaxed text-amber-200">{humanizeReason(fundamental.reason)}</p> : null}
        {fundamentalFields.length ? (
          <div className="table-shell mt-4">
            <div className="grid sm:grid-cols-2 xl:grid-cols-3">
              {fundamentalFields.map((field) => (
                <div key={field.key} className="min-w-0 border-b border-slate-700/60 p-3 last:border-b-0 sm:even:border-l xl:border-b-0 xl:border-l xl:first:border-l-0">
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-sm font-medium text-slate-200">{field.label}</span>
                    <StatusBadge tone={statusTone(field.status)}>{statusLabel(field.status)}</StatusBadge>
                  </div>
                  <div className="mt-2 text-xs text-slate-500">覆盖率 <span className="tabular-nums text-slate-300">{formatCoverage(field.coverage)}</span></div>
                  {field.reason ? <p className="mt-1 break-words text-[11px] leading-relaxed text-amber-200">{humanizeReason(field.reason)}</p> : null}
                </div>
              ))}
            </div>
          </div>
        ) : (
          <div className="mt-4 border-t border-slate-700/60 pt-4 text-xs leading-relaxed text-slate-500">
            尚未选择 PIT 快照；刷新并选择快照后，这里会显示每个基本面指标的可用标的数和覆盖率。
          </div>
        )}
        {fundamental?.diagnostics?.availability_policy ? (
          <div className="mt-3 text-[11px] leading-relaxed text-slate-500">生效规则：{fundamental.diagnostics.availability_policy}。这不是实时评分缓存，不能用来替代历史可得性审计。</div>
        ) : null}
      </section>

      <section className="panel">
        <SectionHeader
          title="因子族可用边界"
          description="这是当前数据实际允许 LLM 使用的因子族与参数上限；已收窄的范围不会被伪装为完整支持。"
          actions={<StatusBadge tone={families.length ? "info" : "neutral"}>{families.length} 个因子族</StatusBadge>}
        />
        <div className="table-shell mt-4">
          <table className="min-w-[860px] w-full text-left text-sm">
            <thead className="table-head text-xs">
              <tr>
                <th className="px-3 py-2.5">因子族</th>
                <th className="px-3 py-2.5">状态</th>
                <th className="px-3 py-2.5">所需字段</th>
                <th className="px-3 py-2.5">当前参数边界</th>
                <th className="px-3 py-2.5 text-right">可搜索组合</th>
                <th className="px-3 py-2.5">说明</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800 text-slate-300">
              {families.map((family) => (
                <tr key={family.id}>
                  <td className="px-3 py-3 font-medium text-slate-100">{family.label}</td>
                  <td className="px-3 py-3"><StatusBadge tone={statusTone(family.status)}>{statusLabel(family.status)}</StatusBadge></td>
                  <td className="px-3 py-3 text-xs text-slate-400">{family.requiredFields.map((field) => FIELD_LABELS[field] || field).join("、") || "--"}</td>
                  <td className="px-3 py-3 font-mono text-xs text-slate-300">{family.bounds}</td>
                  <td className="px-3 py-3 text-right font-mono text-xs text-slate-300">{family.availableCombinations === undefined ? "--" : `${family.availableCombinations}${family.theoreticalCombinations !== undefined ? ` / ${family.theoreticalCombinations}` : ""}`}</td>
                  <td className="max-w-72 px-3 py-3 text-xs leading-relaxed text-slate-400">{family.reason || "--"}</td>
                </tr>
              ))}
              {!families.length ? <tr><td className="px-3 py-8 text-center text-sm text-slate-500" colSpan={6}>暂无因子族能力信息</td></tr> : null}
            </tbody>
          </table>
        </div>
      </section>

      <section className="panel">
        <SectionHeader
          title="日线数据能力"
          description={`${MARKET_LABELS[selectedMarket]} · 最近完整交易日 ${latestCompleteDate || "--"}`}
          actions={<StatusBadge tone={statusTone(fieldStatusValue)}>日线价量 {statusLabel(fieldStatusValue)}</StatusBadge>}
        />
        <div className="table-shell mt-4">
          <div className="grid sm:grid-cols-2 xl:grid-cols-5">
            {fields.map((field) => (
              <div key={field.key} className="min-w-0 border-b border-slate-700/60 p-3 last:border-b-0 sm:even:border-l xl:border-b-0 xl:border-l xl:first:border-l-0">
                <div className="flex items-center justify-between gap-2">
                  <span className="text-sm font-medium text-slate-200">{field.label}</span>
                  <StatusBadge tone={statusTone(field.status)}>{statusLabel(field.status)}</StatusBadge>
                </div>
                <div className="mt-2 text-xs text-slate-500">覆盖率 <span className="tabular-nums text-slate-300">{formatCoverage(field.coverage)}</span></div>
                {field.reason ? <p className="mt-1 break-words text-[11px] leading-relaxed text-amber-200">{humanizeReason(field.reason)}</p> : null}
              </div>
            ))}
          </div>
        </div>
        {unsupported.length ? (
          <div className="mt-4 flex items-start gap-3 border-t border-slate-700/60 pt-4 text-sm text-amber-100">
            <ShieldAlert className="mt-0.5 shrink-0" size={17} aria-hidden />
            <div className="min-w-0"><span className="font-medium">未支持的研究要求</span><p className="mt-1 break-words text-xs leading-relaxed text-slate-400">{unsupported.map((item) => {
              return humanizeResearchRequirement(item);
            }).join("；")}</p></div>
          </div>
        ) : null}
      </section>

      <section className="panel">
        <SectionHeader
          title="候选计算前置条件"
          description="检查每个候选所需字段、最短历史窗口和可用覆盖率。"
          actions={<StatusBadge tone={rows.length ? "info" : "neutral"}>{rows.length} 个候选</StatusBadge>}
        />
        {rows.length ? (
          <>
            <div className="table-shell mt-4 hidden md:block">
              <table className="min-w-[1040px] w-full text-left text-sm">
                <thead className="table-head text-xs">
                  <tr>
                    <th className="px-3 py-2.5">候选</th>
                    <th className="px-3 py-2.5">状态</th>
                    <th className="px-3 py-2.5">所需字段</th>
                    <th className="px-3 py-2.5 text-right">最短历史</th>
                    <th className="px-3 py-2.5 text-right">覆盖率</th>
                    <th className="px-3 py-2.5">原因</th>
                    <th className="px-3 py-2.5">回退</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800 text-slate-300">
                  {rows.map((row) => (
                    <tr key={`${row.id}-${row.family || ""}`}>
                      <td className="max-w-64 px-3 py-3">
                        <div className="truncate font-medium text-slate-100" title={row.id}>{row.id}</div>
                        {row.family ? <div className="mt-1 text-[11px] text-slate-500">{FAMILY_LABELS[row.family] || row.family}</div> : null}
                      </td>
                      <td className="px-3 py-3"><StatusBadge tone={statusTone(row.status)}>{statusLabel(row.status)}</StatusBadge></td>
                      <td className="max-w-56 px-3 py-3 text-xs leading-relaxed text-slate-400">{row.requiredFields.length ? row.requiredFields.map((field) => FIELD_LABELS[field] || field).join("、") : "--"}</td>
                      <td className="px-3 py-3 text-right tabular-nums">{formatRequiredHistory(row.requiredHistory)}</td>
                      <td className="px-3 py-3 text-right tabular-nums">{formatCoverage(row.coverage)}</td>
                      <td className="max-w-64 px-3 py-3 text-xs leading-relaxed text-slate-400">{humanizeReason(row.reason) || "--"}</td>
                      <td className="max-w-56 px-3 py-3 text-xs leading-relaxed text-slate-400">{row.fallback || "--"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="mt-4 divide-y divide-slate-700/60 border-y border-slate-700/60 md:hidden">
              {rows.map((row) => (
                <article key={`${row.id}-${row.family || ""}`} className="py-4 first:pt-3 last:pb-3">
                  <div className="flex items-start justify-between gap-3">
                    <div className="min-w-0">
                      <div className="truncate text-sm font-medium text-slate-100" title={row.id}>{row.id}</div>
                      {row.family ? <div className="mt-1 text-[11px] text-slate-500">{FAMILY_LABELS[row.family] || row.family}</div> : null}
                    </div>
                    <StatusBadge tone={statusTone(row.status)}>{statusLabel(row.status)}</StatusBadge>
                  </div>
                  <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 text-xs">
                    <div><dt className="text-slate-500">所需字段</dt><dd className="mt-1 break-words text-slate-300">{row.requiredFields.length ? row.requiredFields.map((field) => FIELD_LABELS[field] || field).join("、") : "--"}</dd></div>
                    <div><dt className="text-slate-500">历史 / 覆盖率</dt><dd className="mt-1 tabular-nums text-slate-300">{formatRequiredHistory(row.requiredHistory)} · {formatCoverage(row.coverage)}</dd></div>
                    <div className="col-span-2"><dt className="text-slate-500">原因</dt><dd className="mt-1 break-words leading-relaxed text-slate-300">{humanizeReason(row.reason) || "--"}</dd></div>
                    <div className="col-span-2"><dt className="text-slate-500">回退</dt><dd className="mt-1 break-words leading-relaxed text-slate-300">{row.fallback || "--"}</dd></div>
                  </dl>
                </article>
              ))}
            </div>
          </>
        ) : (
          <div className="mt-4 flex min-h-40 flex-col items-center justify-center px-6 text-center">
            <CheckCircle2 className="mb-3 text-slate-600" size={28} aria-hidden />
            <div className="text-sm font-semibold text-slate-300">暂无候选审计行</div>
            <p className="mt-1 max-w-md text-xs leading-relaxed text-slate-500">本次快照未返回候选级可行性信息，可重新运行实验以生成逐候选审计。</p>
          </div>
        )}
        {rows.some((row) => row.status === "blocked") ? (
          <div className="mt-4 flex items-start gap-3 border-t border-slate-700/60 pt-4 text-xs leading-relaxed text-amber-100">
            <AlertTriangle className="mt-0.5 shrink-0" size={16} aria-hidden />
            <span>已阻断的候选不会作为可计算因子进入本次实验；请根据原因补齐数据、缩短参数窗口或采用后端提供的回退路径。</span>
          </div>
        ) : null}
      </section>
    </div>
  );
}
