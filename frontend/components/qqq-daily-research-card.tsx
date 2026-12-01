"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";

type Row = Record<string, unknown>;
type DailyReport = {
  session_date: string;
  generated_at?: string;
  revision?: number;
  summary?: Row;
  market?: Row;
  feature_snapshots?: Row[];
  opportunities?: Row[];
  decisions?: Row;
  executions?: Row;
  safety_events?: Row;
  dte_execution_funnel?: DteExecutionFunnel;
  opportunity_links?: Row;
  market_slot_links?: Row;
  data_quality?: Row;
  collection_health?: Row;
  sources?: Row[];
  provenance?: { sources?: Row[]; config_versions?: unknown[] };
  methodology?: Row;
  observations?: string[];
  limitations?: string[];
};
type DteExecutionFunnel = {
  status?: string;
  coverage?: string;
  groups?: Row[];
  selected_contract_coverage?: Row;
};
type ArchiveItem = Row & { session_date: string; summary?: Row };
type Automation = {
  enabled?: boolean;
  running?: boolean;
  last_run_at?: string;
  last_checked_at?: string;
  last_archived_session?: string;
  last_error?: string | null;
  next_due_at?: string;
  finalization_schedule?: string;
  next_finalization_due_at?: string;
  last_finalized_session?: string;
  last_finalized_at?: string;
  latest_completed_session?: string;
};
type IndexResponse = { ok?: boolean; error?: string; items?: ArchiveItem[]; automation?: Automation };
type ReportResponse = { ok?: boolean; error?: string; report?: DailyReport; created?: boolean };
type WalkForwardResponse = Row & { ok?: boolean; error?: string; research_only?: boolean; history?: Row; coverage?: Row; source?: Row; windows?: Row[] };

const API = "/agent-strategy-lab/daily-research";
const READ_OPTIONS = { cacheTtlMs: 0, retries: 0, timeoutMs: 30000 };
const PAGE_SIZE = 20;
const LABELS: Record<string, string> = {
  complete: "完整", partial: "部分缺失", insufficient: "样本不足", missing: "缺失", ready: "可研究", degraded: "有缺口",
  observed: "已有观察记录", no_observed_decisions: "日志内未观察到决策", missing_history: "历史日志缺失", source_present_no_events: "来源存在但当日无事件", not_configured: "未配置工作器",
  post_close_safety_events_excluded_from_market_opportunities: "收盘安全事件，不计入市场机会",
  session_close_plus_180_minutes_once: "收盘后 3 小时最终核对一次",
  observed_fills: "已有确认成交", unconfirmed_orders: "订单尚未确认成交", no_observed_fills: "日志内未观察到成交",
  none_observed: "未观察到", worker_lifecycle: "工作器生命周期", worker_lifecycle_events_not_market_opportunities: "工作器生命周期事件，不计入市场机会",
  post_close_force_close_scan: "收盘后强制平仓核查", post_close_position_safety_unverified: "收盘后仓位安全未确认",
  safety_event: "安全事件", safety_event_key: "安全事件键", event_stage: "事件阶段",
  quote_estimate: "报价路径估算", estimated: "报价路径估算", rejected: "不满足条件", incomplete: "数据不完整", unavailable: "数据不完整",
  non_trading_session: "非交易日", unconfirmed_only: "订单尚未确认成交",
  CALL: "Call", PUT: "Put", call: "Call", put: "Put", C: "Call", P: "Put",
  gap_pct: "开盘缺口", vwap_deviation_pct: "相对 VWAP", opening_range_position: "开盘区间位置",
  same_time_volume_ratio: "同时间段量比", atm_iv: "ATM IV", minutes_remaining: "剩余分钟",
  underlying_price: "QQQ 价格", quote_minutes: "报价覆盖分钟", valid_quote_pct: "有效报价占比",
  market_minutes: "行情覆盖分钟", underlying_minutes: "标的行情分钟", quote_rows: "报价记录",
  previous_close: "前收盘", open: "开盘", high: "最高", low: "最低", close: "收盘", vwap: "VWAP",
  status: "状态", reason: "原因", symbol: "标的", source: "来源", timezone: "时区",
  source_type: "来源类型", row_count: "记录数", config_hash: "配置指纹", strategy: "策略",
  relative_volume: "同时间段量比", realized_volatility_pct: "已实现波动 %", spot: "QQQ 价格",
  day_high: "日内最高", day_low: "日内最低", session_open: "开盘时间", session_close: "收盘时间",
  expected_minutes: "应有分钟数", previous_session_date: "前一交易日", range_complete: "全天区间完整",
  decision_history_missing: "缺少当日决策历史", actual_net_pnl_unavailable: "确认净收益不可用",
  incomplete_event_sources: "部分事件来源不完整", unconfirmed_execution_records: "存在未确认成交记录",
  linked: "已关联", partially_linked: "部分关联", unlinked: "未关联", direct_opportunity_id: "按机会 ID 关联",
  market_sample: "日报机会样本", strategy_decision: "策略决策", shadow_entry: "影子入场", shadow_exit: "影子退出",
  missing_decision: "未记录决策", missing_shadow_event: "未记录影子事件", missing_execution_fill: "未关联确认成交",
  opportunity_id: "机会 ID", opportunity_slot_id: "机会槽位", market_slot_id: "市场槽位", related_opportunity_ids: "关联机会 ID", related_market_slot_ids: "关联市场槽位", entry_conditions: "入场条件", strategy_parameters: "策略参数",
  rejection_reasons: "拒绝原因", shadow_metrics: "影子指标", linkage: "关联信息", market_samples: "日报样本",
  underlying_session_incomplete: "标的分钟行情不完整", no_complete_quote_estimates: "没有满足报价完整性要求的机会",
  quote_age_exceeded: "报价超时", quote_stale_or_staleness_unknown: "报价过期或新鲜度未知",
  missing_positive_bid_ask: "缺少有效双边报价", crossed_market: "买卖报价交叉", spread_too_wide: "买卖价差过大",
  premium_below_minimum: "权利金低于最低值", insufficient_or_missing_quote_size: "报价数量缺失或不足",
  bid_ask_provenance_missing: "买卖报价来源缺失", standard_multiplier_unverified: "合约乘数未确认",
  insufficient_regular_session_horizon: "距离收盘不足观察窗口", underlying_spot_missing: "缺少当时标的价格",
  no_contract_known_at_snapshot: "当时没有已知合约报价", future_contract_quotes_missing: "缺少后续合约报价",
  selected_contract_path_gap: "所选合约报价路径有缺口", opening_bar_or_previous_session_close_missing: "缺少开盘或前收盘数据",
  incomplete_underlying_prefix_or_volume_or_spot_missing: "此前行情、成交量或现价不完整",
  zero_width_opening_range: "开盘区间宽度为零", opening_15m_range_not_complete_or_spot_missing: "开盘 15 分钟区间或现价不完整",
  current_or_previous_session_same_time_volume_incomplete: "本日或前一交易日同时段成交量不完整",
  incomplete_underlying_prefix: "此前标的分钟行情不完整", iv_unit_and_calculation_provenance_unverified: "IV 单位或计算来源未确认",
  fresh_atm_iv_missing: "缺少新鲜 ATM IV", completed_bar_and_fresh_quote_spot_missing: "缺少完整分钟线和新鲜标的报价",
  underlying_bar_count: "标的分钟记录", expected_session_minutes: "应有交易分钟", quote_row_count: "报价记录数",
  quote_minutes_any_contract: "任意合约报价覆盖分钟", contract_count: "合约数", quote_minute_warning: "覆盖口径",
  point_in_time_status: "时点可信度", iv_greeks_status: "IV / Greeks 来源状态",
  dte: "到期日", source_count: "来源记录", instance_count: "工作器实例",
  candidate_evaluation_count: "候选评估", candidate_intent_count: "入场意图",
  entry_allowed_candidate_count: "入场已放行", candidate_entry_allowed_count: "入场已放行",
  recording_only_candidate_count: "仅记录候选", entry_market_data_gate_blocked_count: "数据闸门拦截",
  entry_unconfirmed_count: "未确认订单", entry_order_submission_count: "订单提交",
  entry_order_id_count: "订单 ID", confirmed_fill_count: "确认成交",
  shadow_entry_count: "影子入场", shadow_exit_count: "影子退出", intent_without_outcome_count: "意图尚无结果",
  entry_allowed_intent_count: "入场已放行", recording_only_intent_count: "仅记录候选",
  entry_submission_event_count: "订单提交", submitted_order_id_count: "已提交订单 ID", intent_without_entry_outcome_count: "意图尚无结果",
  quote_data_quality_degraded: "报价质量下降", entry_market_data_unavailable: "入场行情数据不可用",
  stale_provider_quotes: "行情源报价过期", missing_quote_size: "报价数量缺失", thin_two_sided_quotes: "双边报价不足",
  skip_gamma_pro_no_entry_signal: "Gamma Pro 无入场信号", no_volume_spike: "未出现成交量突增", no_directional_signal: "缺少方向信号",
  skip_reaction_zone_pro_vwap_overextended_call: "Call 偏离 VWAP 过大", skip_gamma_pro_midday_pause: "午间暂停", skip_gamma_pro_entry_window: "Gamma Pro 不在入场窗口",
  skip_reaction_zone_entry_window: "反应区不在入场窗口", skip_gamma_pro_breakout_guard: "突破确认未通过", skip_not_rth: "不在常规交易时段",
  skip_reaction_zone_pro_market_regime: "反应区市场状态不匹配", skip_reaction_zone_pro_vwap_direction_put: "Put 的 VWAP 方向不匹配",
  skip_no_trade_opening: "开盘阶段不交易", skip_strangle_past_force_close: "跨式策略已过强制平仓时间",
  skip_strangle_entry_window: "跨式策略不在入场窗口", skip_strangle_pro_volume_ratio: "跨式策略成交量比例不足",
  skip_gamma_pro_market_regime: "Gamma Pro 市场状态不匹配", skip_strangle_pro_market_regime: "跨式策略市场状态不匹配", skip_strangle_pro_breakout_confirm: "跨式策略突破确认未通过",
};

function row(value: unknown): Row {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Row : {};
}
function rows(value: unknown): Row[] {
  return Array.isArray(value) ? value.filter((item) => item !== null && typeof item === "object").map(row) : [];
}
function label(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (typeof value === "object") return describe(value);
  const text = String(value);
  return LABELS[text] || text;
}
function number(value: unknown, digits = 2): string {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return "—";
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed.toLocaleString("zh-CN", { maximumFractionDigits: digits }) : "—";
}
function money(value: unknown): string {
  const text = number(value);
  return text === "—" ? text : `$${text}`;
}
function describe(value: unknown): string {
  if (value === null || value === undefined || value === "") return "—";
  if (Array.isArray(value)) return value.map(describe).join("；") || "—";
  if (typeof value === "object") return Object.entries(row(value)).map(([key, item]) => `${label(key)}：${describe(item)}`).join("；") || "—";
  if (typeof value === "boolean") return value ? "是" : "否";
  return label(value);
}
function time(value: unknown): string {
  if (!value) return "—";
  const date = new Date(String(value));
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat("zh-CN", { timeZone: "America/New_York", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(date);
}
function nyDate(): string {
  const parts = new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date());
  return ["year", "month", "day"].map((type) => parts.find((part) => part.type === type)?.value || "").join("-");
}
function errorText(error: unknown): string {
  return error instanceof Error ? error.message : "读取每日研究档案失败";
}
function opportunityStatus(value: unknown): string {
  return value === "estimated" ? "quote_estimate" : value === "unavailable" ? "incomplete" : String(value || "incomplete");
}
function requireOk(response: { ok?: boolean; error?: string }): void {
  if (response.ok === false) throw new Error(response.error || "操作未完成，请检查本地服务状态。");
}

function FieldList({ values }: { values: Row }) {
  const fields = Object.entries(values).filter(([, value]) => value === null || typeof value !== "object");
  return <dl className="grid min-w-0 grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-2">{fields.map(([key, value]) => <div key={key} className="contents text-xs"><dt className="min-w-0 text-slate-500">{label(key)}</dt><dd className="min-w-0 break-words text-left text-slate-300 [overflow-wrap:anywhere]" title={describe(value)}>{describe(value)}</dd></div>)}</dl>;
}

function CountList({ values, empty }: { values: unknown; empty: string }) {
  const counts = Object.entries(row(values)).sort((a, b) => Number(b[1]) - Number(a[1]));
  return counts.length ? <div className="space-y-2">{counts.map(([key, value]) => <div key={key} className="flex justify-between gap-4 text-xs"><span className="break-words text-slate-300">{label(key)}</span><span className="tabular-nums text-slate-100">{number(value, 0)}</span></div>)}</div> : <p className="text-xs text-slate-500">{empty}</p>;
}

function compactText(value: unknown, maxLength = 84): string {
  const text = describe(value);
  return text.length > maxLength ? `${text.slice(0, maxLength - 1)}…` : text;
}

function OpportunityRecordCard({ value, index, detail }: { value: Row; index: number; detail?: (value: Row) => string }) {
  const scalarFields = Object.entries(value).filter(([, field]) => field === null || typeof field !== "object");
  const structuredFields = Object.entries(value).filter(([, field]) => field !== null && typeof field === "object");
  const priorityKeys = ["at", "timestamp", "known_at", "action", "action_name", "event_type", "status", "reason", "rejection_reasons", "option_symbol", "symbol", "side", "order_id", "decision_id", "event_id", "fill_id"];
  const compactFields = [...scalarFields.filter(([key]) => priorityKeys.includes(key)), ...scalarFields.filter(([key]) => !priorityKeys.includes(key))].filter((field, fieldIndex, all) => all.findIndex(([key]) => key === field[0]) === fieldIndex).slice(0, 4);
  const hasMoreFields = scalarFields.length > compactFields.length || structuredFields.length > 0;
  const title = detail?.(value) || time(value.at ?? value.timestamp ?? value.created_at ?? value.known_at);
  const recordKey = String(value.decision_id ?? value.event_id ?? value.fill_id ?? value.order_id ?? index);

  return <article key={recordKey} className="w-[250px] max-w-[250px] shrink-0 rounded-md border border-slate-800 bg-slate-950/45 p-2.5 text-xs">
    <div className="min-w-0 truncate font-medium text-slate-200" title={title}>{compactText(title, 92)}</div>
    <dl className="mt-2 grid min-w-0 grid-cols-[max-content_minmax(0,1fr)] gap-x-2 gap-y-1.5">
      {compactFields.map(([key, field]) => <div key={key} className="contents"><dt className="min-w-0 text-slate-500">{label(key)}</dt><dd className="min-w-0 truncate text-slate-300" title={describe(field)}>{compactText(field, 58)}</dd></div>)}
    </dl>
    {hasMoreFields ? <details className="mt-2 border-t border-slate-800 pt-2">
      <summary className="cursor-pointer text-[11px] text-cyan-200">查看完整字段</summary>
      <div className="mt-2 max-h-56 overflow-auto pr-1">
        <FieldList values={value} />
        {structuredFields.length ? <dl className="mt-2 grid min-w-0 grid-cols-[max-content_minmax(0,1fr)] gap-x-2 gap-y-1.5 border-t border-slate-800 pt-2">{structuredFields.map(([key, field]) => <div key={key} className="contents"><dt className="min-w-0 text-slate-500">{label(key)}</dt><dd className="min-w-0 break-words text-slate-300 [overflow-wrap:anywhere]" title={describe(field)}>{describe(field)}</dd></div>)}</dl> : null}
      </div>
    </details> : null}
  </article>;
}

function OpportunityStage({ title, values, empty, detail }: { title: string; values: Row[]; empty: string; detail?: (value: Row) => string }) {
  return <section className="min-w-0 rounded-md border border-slate-800/90 bg-slate-950/25 p-2.5">
    <div className="flex min-w-0 flex-wrap items-center justify-between gap-2 text-xs"><span className="font-semibold text-slate-200">{title}</span><span className={values.length ? "tag-muted" : "text-slate-500"}>{values.length ? `${values.length} 条` : empty}</span></div>
    {values.length ? <details className="mt-2" open={values.length <= 1}><summary className="cursor-pointer text-[11px] text-cyan-200">查看记录 · 横向排列</summary><div className="mt-2 flex min-w-0 gap-2 overflow-x-auto pb-1 pr-1">{values.slice(0, 20).map((value, index) => <OpportunityRecordCard key={String(value.decision_id ?? value.event_id ?? value.fill_id ?? value.order_id ?? index)} value={value} index={index} detail={detail} />)}</div>{values.length > 20 ? <p className="mt-2 text-[11px] text-slate-500">已显示前 20 条；完整内容可导出 JSON 查看。</p> : null}</details> : null}
  </section>;
}

function OpportunityLinkItem({ item, index }: { item: Row; index: number }) {
  const marketSamples = rows(item.market_samples);
  const decisions = rows(item.decisions);
  const shadowEvents = rows(item.shadow_events);
  const executionFills = rows(item.execution_fills);
  const roundTrips = rows(item.round_trips);
  const relatedOpportunityIds = Array.isArray(item.related_opportunity_ids) ? item.related_opportunity_ids.filter((value): value is string => typeof value === "string" && value.trim().length > 0) : [];
  const relatedMarketSlotIds = Array.isArray(item.related_market_slot_ids) ? item.related_market_slot_ids.filter((value): value is string => typeof value === "string" && value.trim().length > 0) : [];
  const linkage = row(item.linkage);
  const marketSlotId = describe(item.market_slot_id ?? item.opportunity_slot_id);
  const opportunityId = describe(item.opportunity_id ?? item.market_slot_id);
  const executionRows = [...executionFills, ...roundTrips];

  return <details className="min-w-0 rounded-md border border-slate-800 bg-slate-950/30 px-3 py-2">
    <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-3 [&::-webkit-details-marker]:hidden">
      <div className="min-w-0 max-w-full"><div className="max-w-full truncate font-mono text-xs text-slate-200" title={opportunityId}>{opportunityId === "—" ? `机会 ${index + 1}` : opportunityId}</div><div className="mt-1 max-w-full truncate text-[11px] text-slate-500" title={marketSlotId}>市场槽位 {marketSlotId}</div></div>
      <div className="flex flex-wrap items-center gap-2 text-[11px]"><span className="tag-muted">{label(linkage.status)}</span><span className="text-slate-400">样本 {marketSamples.length} · 决策 {decisions.length} · 影子 {shadowEvents.length} · 成交 {executionRows.length}</span></div>
    </summary>
    {relatedOpportunityIds.length || relatedMarketSlotIds.length ? <div className="mt-2 space-y-1 break-words border-t border-slate-800 pt-2 text-[11px] text-slate-500 [overflow-wrap:anywhere]">{relatedOpportunityIds.length ? <div title={relatedOpportunityIds.join(" · ")}>关联机会 ID：{compactText(relatedOpportunityIds.join(" · "), 180)}</div> : null}{relatedMarketSlotIds.length > 1 ? <div title={relatedMarketSlotIds.join(" · ")}>关联市场槽位：{compactText(relatedMarketSlotIds.join(" · "), 180)}</div> : null}</div> : null}
    <div className="mt-3 overflow-x-auto rounded-lg border border-slate-800/90 bg-slate-950/20 p-2">
      <div className="grid min-w-[1080px] grid-cols-[repeat(4,minmax(240px,1fr))] gap-3">
        <OpportunityStage title="机会" values={marketSamples} empty="未关联日报样本" detail={(value) => `${time(value.known_at ?? value.entry_quote_at ?? value.as_of)} · ${describe(value.right)} · ${describe(value.option_symbol ?? value.contract_symbol)}`} />
        <OpportunityStage title="决策" values={decisions} empty="未记录决策" detail={(value) => `${time(value.at ?? value.timestamp)} · ${describe(value.action ?? value.action_name ?? value.event_type)} · ${describe(value.rejection_reasons ?? value.reason)}`} />
        <OpportunityStage title="影子" values={shadowEvents} empty="未记录影子事件" detail={(value) => `${time(value.at ?? value.timestamp)} · ${describe(value.event_type ?? value.event)} · ${describe(value.close_reason ?? value.reason)}`} />
        <OpportunityStage title="成交" values={executionRows} empty="未关联确认成交" detail={(value) => `${time(value.at ?? value.timestamp ?? value.entry_at ?? value.exit_at)} · ${describe(value.option_symbol ?? value.symbol ?? value.contract_symbol)} · ${describe(value.status ?? value.side)}`} />
      </div>
    </div>
    <p className="mt-2 text-[11px] text-slate-500">四个阶段保持横向排列；窗口较窄时请在此模块内左右滚动。每个阶段的多条记录也横向排列，完整字段可在单条记录中展开。</p>
    <div className="mt-3 border-t border-slate-800 pt-2 text-xs text-slate-500">关联方式：{label(linkage.method)} · 决策 {number(linkage.decision_count ?? decisions.length, 0)} · 影子 {number(linkage.shadow_event_count ?? shadowEvents.length, 0)} · 成交 {number(linkage.execution_fill_count ?? executionRows.length, 0)}</div>
  </details>;
}

function isMissingFunnelHistory(value: unknown): boolean {
  const status = String(value ?? "").trim().toLowerCase();
  return ["missing", "missing_history", "history_missing", "not_recorded", "unavailable", "not_available", "no_history", "not_configured"].includes(status);
}

function hasFunnelEvidence(group: Row): boolean {
  if (isMissingFunnelHistory(group.status) || isMissingFunnelHistory(group.coverage)) return false;
  const funnel = row(group.funnel);
  const reasons = row(group.reasons);
  const source = row(group.source_summary);
  return Object.keys(funnel).length > 0 || Object.keys(reasons).length > 0 || Object.keys(source).length > 0 || group.source_count !== undefined || group.instance_count !== undefined || group.status !== undefined || group.coverage !== undefined;
}

function DteFunnelStage({ title, value, tone = "border-slate-800 bg-slate-950/50" }: { title: string; value: unknown; tone?: string }) {
  return <div className={`w-36 shrink-0 rounded-md border p-2.5 ${tone}`}>
    <div className="text-[11px] leading-4 text-slate-400">{title}</div>
    <div className="mt-1 text-xl font-semibold tabular-nums text-slate-100">{number(value, 0)}</div>
  </div>;
}

function DteFunnelReasonGroup({ title, values, empty }: { title: string; values: unknown; empty: string }) {
  const entries = Object.entries(row(values)).sort((a, b) => Number(b[1]) - Number(a[1])).slice(0, 4);
  return <div className="rounded-md border border-slate-800/90 bg-slate-950/25 p-2">
    <div className="text-[11px] font-medium text-slate-400">{title}</div>
    {entries.length ? <div className="mt-2 flex flex-wrap gap-1.5">{entries.map(([key, value]) => <span key={key} className="max-w-full rounded border border-slate-700/80 bg-slate-900/70 px-1.5 py-1 text-[11px] text-slate-300" title={`${label(key)}：${number(value, 0)}`}><span className="break-words [overflow-wrap:anywhere]">{compactText(label(key), 34)}</span><span className="ml-1 tabular-nums text-slate-100">{number(value, 0)}</span></span>)}</div> : <p className="mt-1 text-[11px] text-slate-600">{empty}</p>}
  </div>;
}

function DteExecutionFunnelCard({ dte, group, fallbackStatus, selectedCoverage }: { dte: 0 | 1; group?: Row; fallbackStatus?: unknown; selectedCoverage?: Row }) {
  const data = group || {};
  const funnel = row(data.funnel);
  const reasons = row(data.reasons);
  const source = row(data.source_summary);
  const recorded = !!group && hasFunnelEvidence(data);
  const sourceCount = data.source_count ?? source.source_count;
  const instanceCount = data.instance_count ?? source.instance_count;
  const groupLabel = typeof data.label === "string" && data.label.trim() ? data.label : `${dte}DTE`;
  const status = data.status ?? fallbackStatus;
  const stages = [
    { title: "候选评估", value: funnel.candidate_evaluation_count },
    { title: "入场意图", value: funnel.candidate_intent_count, tone: "border-cyan-400/20 bg-cyan-950/10" },
    { title: "数据闸门拦截", value: funnel.entry_market_data_gate_blocked_count, tone: "border-amber-300/25 bg-amber-300/5" },
    { title: "订单提交", value: funnel.entry_submission_event_count, tone: "border-violet-400/20 bg-violet-950/10" },
    { title: "确认成交", value: funnel.confirmed_fill_count, tone: "border-emerald-400/25 bg-emerald-950/10" },
  ];
  const noTradeReasons = row(reasons.no_trade_reason_counts);
  const selectedCoverageStatus = selectedCoverage?.status;

  return <section className="min-w-0 rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
    <div className="flex flex-wrap items-start justify-between gap-2">
      <div><h4 className="text-sm font-semibold text-slate-100">{groupLabel}</h4><p className="mt-1 text-[11px] text-slate-500">工作器：{describe(data.worker_type)}</p></div>
      <span className={recorded ? "tag-muted" : "text-xs text-amber-200"}>{recorded ? label(status ?? "observed") : "记录缺失"}</span>
    </div>
    {!recorded ? <div className="mt-3 rounded-md border border-dashed border-slate-700 bg-slate-950/35 p-3 text-xs leading-5 text-slate-500"><div className="font-medium text-amber-100">记录缺失</div><p className="mt-1">该档案没有写入可核验的 {dte}DTE 执行事件，因此不能把它显示为零候选或零成交。</p></div> : <>
      <div className="mt-3 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-slate-500"><span>覆盖：{label(data.coverage)}</span><span>来源记录：{number(sourceCount, 0)}</span><span>工作器实例：{number(instanceCount, 0)}</span></div>
      <div className="mt-2 rounded border border-cyan-400/15 bg-cyan-950/10 px-2 py-1.5 text-[11px] text-slate-400">
        选中合约连续覆盖：<span className="text-slate-200">{number(selectedCoverage?.min_continuous_coverage_pct, 1)}%</span>
        <span className="mx-1 text-slate-600">/</span>平均 <span className="text-slate-200">{number(selectedCoverage?.avg_continuous_coverage_pct, 1)}%</span>
        <span className="mx-1 text-slate-600">·</span>{number(selectedCoverage?.selected_contract_count, 0)} 个合约
        <span className="ml-1 text-slate-500">({label(selectedCoverageStatus || "unknown")})</span>
      </div>
      <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-slate-500">
        <span>质量范围：{selectedCoverage?.quality_scope === "regular_session_excluding_opening_warmup" ? "常规时段（已排除开盘暖机 5 分钟）" : "未标记"}</span>
        <span>暖机：{label(selectedCoverage?.warmup_status || "unknown")}</span>
        <span>Manifest：{describe(selectedCoverage?.manifest_scope || "—")}/{describe(selectedCoverage?.manifest_status || "—")}</span>
        {selectedCoverage?.frozen_at ? <span>冻结于 {String(selectedCoverage.frozen_at).slice(0, 16).replace("T", " ")}</span> : null}
      </div>
      <div className="mt-3 overflow-x-auto pb-1">
        <div className="flex min-w-max items-stretch gap-2">
          {stages.map((stage, index) => <div key={stage.title} className="flex items-center gap-2"><DteFunnelStage title={stage.title} value={stage.value} tone={stage.tone} />{index < stages.length - 1 ? <span aria-hidden="true" className="text-slate-600">→</span> : null}</div>)}
        </div>
      </div>
      <div className="mt-3 grid gap-2 text-[11px] sm:grid-cols-2 xl:grid-cols-3">
        <div className="rounded border border-slate-800 px-2 py-1.5 text-slate-400">入场已放行 <span className="ml-1 tabular-nums text-slate-200">{number(funnel.entry_allowed_intent_count, 0)}</span></div>
        <div className="rounded border border-slate-800 px-2 py-1.5 text-slate-400">仅记录候选 <span className="ml-1 tabular-nums text-slate-200">{number(funnel.recording_only_intent_count, 0)}</span></div>
        <div className="rounded border border-slate-800 px-2 py-1.5 text-slate-400">未确认订单 <span className="ml-1 tabular-nums text-slate-200">{number(funnel.entry_unconfirmed_count, 0)}</span></div>
        <div className="rounded border border-slate-800 px-2 py-1.5 text-slate-400">订单 ID <span className="ml-1 tabular-nums text-slate-200">{number(funnel.submitted_order_id_count, 0)}</span></div>
        <div className="rounded border border-slate-800 px-2 py-1.5 text-slate-400">影子入 / 退出<span className="ml-1 tabular-nums text-slate-200">{number(funnel.shadow_entry_count, 0)} / {number(funnel.shadow_exit_count, 0)}</span>{source.duplicate_shadow_event_count != null ? <span className="ml-1 text-slate-500">（已去重）</span> : null}</div>
        <div className="rounded border border-slate-800 px-2 py-1.5 text-slate-400">意图尚无结果 <span className="ml-1 tabular-nums text-slate-200">{number(funnel.intent_without_entry_outcome_count ?? funnel.intent_without_outcome_count, 0)}</span></div>
      </div>
      <div className="mt-3 grid gap-2">
        <DteFunnelReasonGroup title="数据闸门拦截原因" values={reasons.entry_gate_block_counts} empty="没有可归类的数据闸门拦截。" />
        <DteFunnelReasonGroup title="数据闸门错误" values={reasons.entry_gate_error_counts} empty="没有记录数据闸门错误。" />
        <DteFunnelReasonGroup title="数据质量原因" values={reasons.entry_gate_quality_reason_counts} empty="没有可归类的数据质量原因。" />
        <DteFunnelReasonGroup title="策略拒绝原因" values={reasons.strategy_rejection_reason_counts} empty="没有可归类的策略拒绝。" />
        {Object.keys(noTradeReasons).length ? <DteFunnelReasonGroup title="未交易原因" values={noTradeReasons} empty="没有可归类的未交易原因。" /> : null}
      </div>
    </>}
  </section>;
}

function DteExecutionFunnelPanel({ value }: { value?: DteExecutionFunnel }) {
  const groups = rows(value?.groups);
  const groupsByDte = new Map<number, Row>();
  groups.forEach((group) => {
    const dte = Number(group.dte);
    if ((dte === 0 || dte === 1) && !groupsByDte.has(dte)) groupsByDte.set(dte, group);
  });
  const recordedGroups = [...groupsByDte.values()].filter(hasFunnelEvidence);
  const panelMissing = !value || !recordedGroups.length;
  const selectedCoverageByDte = row(value?.selected_contract_coverage?.by_dte);

  return <section className="rounded-lg border border-cyan-400/20 bg-cyan-950/5 p-3" aria-label="0DTE 与 1DTE 执行漏斗">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><div className="text-sm font-semibold text-slate-200">0DTE / 1DTE 执行漏斗</div><p className="mt-1 text-xs leading-5 text-slate-500">将同一交易日的候选、入场检查、订单与确认成交按到期日拆开，便于定位没有成交发生在哪一层。</p></div>
      <span className={panelMissing ? "text-xs text-amber-200" : "tag-muted"}>{panelMissing ? "记录缺失" : label(value?.status ?? "observed")}</span>
    </div>
    {!panelMissing ? <div className="mt-2 text-[11px] text-slate-500">覆盖说明：{label(value?.coverage)}</div> : null}
    <div className="mt-3 grid min-w-0 gap-3 2xl:grid-cols-2">
      <DteExecutionFunnelCard dte={0} group={groupsByDte.get(0)} fallbackStatus={value?.status} selectedCoverage={row(selectedCoverageByDte["0"])} />
      <DteExecutionFunnelCard dte={1} group={groupsByDte.get(1)} fallbackStatus={value?.status} selectedCoverage={row(selectedCoverageByDte["1"])} />
    </div>
    <p className="mt-3 rounded-md border border-amber-300/20 bg-amber-300/5 px-2.5 py-2 text-xs leading-5 text-amber-100/80">候选、仅记录候选和入场意图都不等于订单；订单提交或订单 ID 也不等于确认成交。只有确认成交才代表已成交，缺失记录不会按零笔交易解释。</p>
  </section>;
}

function WalkForwardPanel({ result, busy, onRun }: { result: WalkForwardResponse | null; busy: boolean; onRun: () => void }) {
  const history = row(result?.history);
  const coverage = row(result?.coverage);
  const source = row(result?.source);
  const windows = rows(result?.windows);

  return <details className="rounded-lg border border-emerald-400/20 bg-emerald-950/5 p-3">
    <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-3 text-sm font-semibold text-slate-200 [&::-webkit-details-marker]:hidden">
      <span>Walk-forward 参数研究</span>
      <span className="tag-muted">{result ? label(history.status) : "尚未运行"}</span>
    </summary>
    <p className="mt-2 text-xs leading-5 text-slate-500">只读取已归档日报。候选只从训练窗口筛选，测试窗口只做样本外统计；没有精确归属、确认 FIFO 平仓、完整费用与已知净收益的记录不会成为收益标签。</p>
    <div className="mt-3 flex flex-wrap items-center gap-3">
      <button type="button" className="btn-secondary" disabled={busy} onClick={onRun}>{busy ? "研究读取中…" : "运行只读研究"}</button>
      {result ? <span className="text-xs text-slate-500">已归档交易日 {number(source.archive_session_count, 0)} · 已标注机会 {number(coverage.labelled_opportunity_count, 0)} · 未标注 {number(coverage.unlabelled_opportunity_count, 0)}</span> : null}
    </div>
    {result ? <div className="mt-3 space-y-3">
      <div className="grid gap-2 text-xs sm:grid-cols-3"><div className="rounded border border-slate-800 px-2 py-2 text-slate-400">完整窗口 <span className="ml-1 tabular-nums text-slate-200">{number(history.complete_test_window_count, 0)}</span></div><div className="rounded border border-slate-800 px-2 py-2 text-slate-400">训练/测试所需 <span className="ml-1 tabular-nums text-slate-200">{number(history.required_archived_sessions_for_first_window, 0)} 日</span></div><div className="rounded border border-slate-800 px-2 py-2 text-slate-400">拒绝记录 <span className="ml-1 tabular-nums text-slate-200">{number(coverage.rejected_opportunity_count, 0)}</span></div></div>
      {Object.keys(row(coverage.unlabelled_counts_by_reason)).length ? <div className="text-xs text-amber-100/80">未标注原因：{describe(coverage.unlabelled_counts_by_reason)}</div> : null}
      <div className="space-y-2">{windows.slice(0, 12).map((window, index) => { const training = row(window.training); const test = row(window.test); const trainStats = row(training.label_statistics); const testStats = row(test.label_statistics); const candidates = rows(window.candidates); return <details key={String(window.window_id ?? index)} className="border-t border-slate-800 pt-2"><summary className="cursor-pointer text-xs text-slate-300">截止 {describe(window.data_cutoff_session_date)} · 训练 {number(trainStats.sample_count, 0)} 样本 / {money(trainStats.net_pnl_usd)} · 样本外 {number(testStats.sample_count, 0)} 样本 / {money(testStats.net_pnl_usd)} · 候选 {candidates.length}</summary>{candidates.length ? <div className="mt-2 overflow-auto"><table className="min-w-full text-left text-xs"><thead className="table-head"><tr>{["分组", "训练样本", "训练净收益", "测试样本", "测试净收益"].map((heading) => <th key={heading} className="px-2 py-2 font-medium">{heading}</th>)}</tr></thead><tbody>{candidates.slice(0, 30).map((candidate, candidateIndex) => { const candidateTraining = row(candidate.training); const candidateTest = row(candidate.test); return <tr key={String(candidate.candidate_id ?? candidateIndex)} className="border-b border-slate-800 text-slate-300"><td className="break-words px-2 py-2">{describe(candidate.group)}</td><td className="px-2 py-2 tabular-nums">{number(candidateTraining.sample_count, 0)}</td><td className="px-2 py-2 tabular-nums">{money(candidateTraining.net_pnl_usd)}</td><td className="px-2 py-2 tabular-nums">{number(candidateTest.sample_count, 0)}</td><td className="px-2 py-2 tabular-nums">{money(candidateTest.net_pnl_usd)}</td></tr>; })}</tbody></table></div> : <p className="mt-2 text-xs text-slate-500">该训练窗口没有达到最小样本量的描述性候选。</p>}</details>; })}</div>
      {windows.length > 12 ? <p className="text-xs text-slate-500">已显示前 12 个完整窗口；完整结果可通过 API 获取。</p> : null}
    </div> : null}
  </details>;
}

export function QqqDailyResearchCard() {
  const [items, setItems] = useState<ArchiveItem[]>([]);
  const [automation, setAutomation] = useState<Automation | null>(null);
  const [report, setReport] = useState<DailyReport | null>(null);
  const [walkForward, setWalkForward] = useState<WalkForwardResponse | null>(null);
  const [date, setDate] = useState("");
  const [busy, setBusy] = useState<string | null>("load");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [filter, setFilter] = useState("all");
  const [page, setPage] = useState(0);
  const [showAllFeatures, setShowAllFeatures] = useState(false);
  const requestVersion = useRef(0);

  const loadIndex = useCallback(async () => {
    const response = await apiGet<IndexResponse>(`${API}?limit=30`, READ_OPTIONS);
    requireOk(response);
    return response;
  }, []);

  useEffect(() => {
    const version = ++requestVersion.current;
    setDate(nyDate());
    void (async () => {
      try {
        const response = await loadIndex();
        if (version !== requestVersion.current) return;
        setItems(response.items || []);
        setAutomation(response.automation || null);
        if (response.automation?.latest_completed_session) setDate(response.automation.latest_completed_session);
        const latestDate = response.items?.[0]?.session_date;
        if (latestDate) {
          const detail = await apiGet<ReportResponse>(`${API}/${encodeURIComponent(latestDate)}`, READ_OPTIONS);
          requireOk(detail);
          if (version !== requestVersion.current) return;
          setReport(detail.report || null);
          setDate(latestDate);
        }
      } catch (caught) {
        if (version === requestVersion.current) setError(errorText(caught));
      } finally {
        if (version === requestVersion.current) setBusy(null);
      }
    })();
    return () => { requestVersion.current += 1; };
  }, [loadIndex]);

  async function run(action: string, operation: () => Promise<void>) {
    if (busy) return;
    setBusy(action);
    setError("");
    setMessage("");
    try { await operation(); } catch (caught) { setError(errorText(caught)); } finally { setBusy(null); }
  }

  function showReport(nextReport: DailyReport) {
    setReport(nextReport);
    setDate(nextReport.session_date);
    setPage(0);
    setFilter("all");
    setShowAllFeatures(false);
  }

  async function archive(refresh: boolean) {
    await run("archive", async () => {
      const response = await apiPost<ReportResponse>(`${API}/archive`, { session_date: date, refresh }, { timeoutMs: 120000, retries: 0 });
      requireOk(response);
      if (!response.report) throw new Error("服务没有返回档案，请刷新列表检查。");
      showReport(response.report);
      setMessage(response.created ? "每日研究档案已保存。" : "已读取现有档案；源数据未变化时保留原版本。");
      const index = await loadIndex();
      setItems(index.items || []);
      setAutomation(index.automation || null);
    });
  }

  function exportReport() {
    if (!report) return;
    const url = URL.createObjectURL(new Blob([JSON.stringify(report, null, 2)], { type: "application/json;charset=utf-8" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `qqq-0dte-research-${report.session_date}-v${report.revision ?? 1}.json`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function runWalkForward() {
    void run("walk-forward", async () => {
      const query = new URLSearchParams({ train_sessions: "20", test_sessions: "5", min_samples: "5" });
      if (date) query.set("end_date", date);
      const response = await apiGet<WalkForwardResponse>(`${API}/walk-forward?${query.toString()}`, READ_OPTIONS);
      requireOk(response);
      setWalkForward(response);
      setMessage("Walk-forward 只读研究已刷新，结果未写入策略配置。");
    });
  }

  const summary = report?.summary || {};
  const decisions = report?.decisions || {};
  const executions = report?.executions || {};
  const opportunities = report?.opportunities || [];
  const filteredOpportunities = opportunities.filter((item) => filter === "all" || opportunityStatus(item.status) === filter);
  const shownOpportunities = filteredOpportunities.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
  const features = report?.feature_snapshots || [];
  const roundTrips = rows(executions.round_trips);
  const fills = rows(executions.fills);
  const events = rows(decisions.events);
  const hasSafetyEvents = report ? Object.prototype.hasOwnProperty.call(report, "safety_events") : false;
  const safetyEvents = row(report?.safety_events);
  const safetyEventRows = rows(safetyEvents.events);
  const hasMarketSlotLinks = report ? Object.prototype.hasOwnProperty.call(report, "market_slot_links") : false;
  const hasOpportunityLinks = report ? Object.prototype.hasOwnProperty.call(report, "opportunity_links") : false;
  const opportunityLinks = row(report?.opportunity_links);
  const marketSlotLinks = row(report?.market_slot_links);
  const displayedLinks = hasMarketSlotLinks ? marketSlotLinks : opportunityLinks;
  const opportunityLinkItems = rows(displayedLinks.items);
  const linkageCoverage = row(displayedLinks.coverage);
  const sources = [...(report?.provenance?.sources || []), ...(report?.sources || [])].filter((source, index, all) => all.findIndex((candidate) => JSON.stringify(candidate) === JSON.stringify(source)) === index);
  const quality = report?.data_quality || {};
  const collectionHealth = row(report?.collection_health);
  const optionHealth = row(collectionHealth.option_quotes);
  const rowValidPct = optionHealth.valid_quote_pct ?? summary.valid_quote_pct ?? quality.valid_quote_pct;
  const selectedCoveragePct = optionHealth.selected_contract_min_coverage_pct;
  const selectedExecutablePct = optionHealth.selected_executable_quote_pct ?? quality.selected_executable_quote_pct;
  const chainExecutablePct = optionHealth.executable_quote_pct;
  const qualityReasons = [quality.reasons, quality.issues, quality.warnings, quality.checks].filter((value) => value !== undefined && value !== null && (!Array.isArray(value) || value.length));

  return <section className="panel space-y-4" aria-label="QQQ 0DTE 每日研究档案">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><div className="section-title">QQQ 0DTE · 每日研究档案</div><p className="mt-1 max-w-4xl text-xs leading-5 text-slate-500">按美东交易日保存行情特征、报价机会、策略决策与确认成交。包含失败和缺失样本，供后续分组研究与策略验证。</p></div>
      {report ? <span className="tag-muted">{report.session_date} · v{report.revision ?? "—"}</span> : null}
    </div>

    <div className="flex flex-wrap items-center gap-2">
      <input type="date" aria-label="研究交易日（美东）" className="input-base w-auto" value={date} onChange={(event) => setDate(event.target.value)} disabled={!!busy} />
      <button type="button" className="btn-secondary" disabled={!!busy || !date} onClick={() => void archive(false)}>{busy === "archive" ? "归档中…" : "生成 / 读取档案"}</button>
      <button type="button" className="btn-secondary" disabled={!!busy || !date} onClick={() => void archive(true)}>重新归档</button>
      <button type="button" className="btn-secondary" disabled={!!busy} onClick={() => void run("load", async () => { const response = await loadIndex(); setItems(response.items || []); setAutomation(response.automation || null); setMessage("档案列表与自动归档状态已刷新。"); })}>刷新列表</button>
      <button type="button" className="btn-secondary" disabled={!report} onClick={exportReport}>导出 JSON</button>
      <span className="text-xs text-slate-500">日期与表内时间均为美东时间</span>
    </div>

    <div className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-700/70 bg-slate-950/35 px-3 py-3">
      <div className="text-xs leading-5"><div className="text-slate-200">收盘后自动归档 · {automation === null ? "状态未读取" : automation.enabled ? (automation.running ? "运行中" : "已开启，调度器未运行") : "已关闭"}</div><div className="text-slate-500">需本地后端持续运行；美东收盘 20 分钟后生成初版，并在结算窗口后执行一次最终核对。离线期间不执行，恢复运行后逐批补齐。{automation?.finalization_schedule ? ` ${label(automation.finalization_schedule)}` : ""}{automation?.last_checked_at ? ` · 最近检查 ${time(automation.last_checked_at)}` : ""}{automation?.last_archived_session ? ` · 已归档至 ${automation.last_archived_session}` : ""}{automation?.last_finalized_session ? ` · 最终核对至 ${automation.last_finalized_session}${automation.last_finalized_at ? ` (${time(automation.last_finalized_at)})` : ""}` : ""}{automation?.enabled && automation?.next_due_at ? ` · 初版计划 ${time(automation.next_due_at)}` : ""}{automation?.enabled && automation?.next_finalization_due_at ? ` · 最终核对计划 ${time(automation.next_finalization_due_at)}` : ""}</div>{automation?.last_error ? <div className="mt-1 break-words text-amber-200">最近错误：{automation.last_error}</div> : null}</div>
      <button type="button" className="btn-secondary" role="switch" aria-checked={!!automation?.enabled} aria-label="收盘后自动归档" disabled={!!busy || automation === null} onClick={() => void run("automation", async () => { const response = await apiPost<{ ok?: boolean; error?: string; automation?: Automation }>(`${API}/automation`, { enabled: !automation?.enabled }, { retries: 0, timeoutMs: 15000 }); requireOk(response); if (!response.automation) throw new Error("自动归档状态未返回，请刷新列表。"); setAutomation(response.automation); setMessage(response.automation.enabled ? "已开启本地收盘后自动归档。" : "已关闭自动归档。"); })}>{automation?.enabled ? "关闭自动归档" : "开启自动归档"}</button>
    </div>

    {error ? <div role="alert" className="rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-sm text-rose-100">{error}</div> : null}
    {message ? <div role="status" className="text-xs text-cyan-200">{message}</div> : null}
    {busy ? <div role="status" className="text-xs text-slate-400">{busy === "archive" ? "正在读取本地历史并归档，请稍候。" : "正在读取…"}</div> : null}

    <div className="grid gap-4 xl:grid-cols-[190px_minmax(0,1fr)]">
      <aside className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><div className="mb-3 text-xs font-semibold text-slate-300">最近 30 份档案</div><div className="flex gap-2 overflow-auto xl:max-h-[640px] xl:flex-col">{items.map((item) => <button type="button" key={item.session_date} disabled={!!busy} aria-pressed={report?.session_date === item.session_date} className={`shrink-0 rounded-md border p-2 text-left text-xs ${report?.session_date === item.session_date ? "border-cyan-400/40 bg-cyan-500/10 text-cyan-100" : "border-slate-800 text-slate-400 hover:bg-slate-800/50"}`} onClick={() => void run("detail", async () => { const response = await apiGet<ReportResponse>(`${API}/${encodeURIComponent(item.session_date)}`, READ_OPTIONS); requireOk(response); if (!response.report) throw new Error("该日期没有可读取的档案。"); showReport(response.report); })}><div className="font-mono">{item.session_date}</div><div className="mt-1">{label(item.summary?.quality_status ?? item.quality_status)}</div></button>)}</div>{!items.length && !busy ? <p className="text-xs leading-5 text-slate-500">暂无已归档交易日。选择日期生成第一份研究档案。</p> : null}</aside>

      {!report ? <div className="rounded-lg border border-dashed border-slate-700 p-6 text-sm leading-6 text-slate-500">选择一个已归档交易日，或生成本地历史档案。缺少报价、日志或费用的项目会明确标记，收益不会填成 0。</div> : <div className="min-w-0 space-y-4">
        <div className="flex flex-wrap justify-between gap-2 text-xs"><span className="text-slate-300">0DTE 主档案数据质量：{label(summary.quality_status ?? quality.status)}</span><span className="text-slate-500">归档时间 {time(report.generated_at)}</span></div>
        <p className="rounded-lg border border-cyan-400/20 bg-cyan-950/10 p-3 text-xs leading-5 text-cyan-100/80">以下收益、报价质量与机会关联仅统计 0DTE。1DTE 的成交和影子记录单独展示在「0DTE / 1DTE 执行漏斗」，不计入这里的收益；0DTE 零成交不代表账户全天没有交易。</p>
        <div className="grid grid-cols-2 gap-2 lg:grid-cols-3">{[
          ["0DTE 成交配对", number(summary.closed_trade_count, 0)], ["0DTE 配对净收益", money(summary.net_pnl_usd)], ["0DTE 配对毛收益", money(summary.gross_pnl_usd)],
          ["决策记录", number(summary.decision_count, 0)], ["报价机会样本", number(summary.opportunity_count, 0)], ["行级有效率", rowValidPct == null ? "—" : `${number(rowValidPct)}%`],
          ["选中合约最低覆盖", selectedCoveragePct == null ? "—" : `${number(selectedCoveragePct)}%`], ["选中机会可执行率", selectedExecutablePct == null ? "—" : `${number(selectedExecutablePct)}%`], ["全链双边深度", chainExecutablePct == null ? "—" : `${number(chainExecutablePct)}%`],
        ].map(([title, value]) => <div key={title} className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><div className="text-xs text-slate-500">{title}</div><div className="mt-1 text-lg font-semibold tabular-nums text-slate-100">{value}</div></div>)}</div>
        <div className="rounded-lg border border-amber-300/25 bg-amber-300/5 p-3 text-xs leading-5 text-slate-300"><p>决策：{label(decisions.status)}；成交：{label(executions.status)}。未观察到交易或历史日志缺失，均不代表已经确认全天无交易。收益仅覆盖同日、同账户、同合约的 FIFO 配对，不代表完整账户日收益。缺少确认平仓或明确费用时，净收益保留为「—」。</p>{qualityReasons.length ? <p className="mt-2 break-words">质量说明：{describe(qualityReasons)}</p> : null}{report.observations?.length ? <ul className="mt-2 list-disc space-y-1 pl-4">{report.observations.map((item, index) => <li key={index}>{item}</li>)}</ul> : null}</div>

        <DteExecutionFunnelPanel value={report.dte_execution_funnel} />

        <details className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><summary className="cursor-pointer text-sm font-semibold text-slate-200">市场环境与特征快照 · {features.length} 条</summary><div className="mt-3"><FieldList values={report.market || {}} /></div><p className="mt-3 text-xs text-slate-500">known_at 依据已记录时间重建当时特征，尚未验证真实接收时刻。开盘区间位置以 0 / 1 表示下沿 / 上沿；未来路径只用于事后结果。</p><div className="mt-3 overflow-auto"><table className="min-w-full text-left text-xs"><thead className="table-head"><tr>{["可用时间", "QQQ", "缺口 %", "距 VWAP %", "开盘区间位置", "同时间量比", "ATM IV", "剩余分钟", "缺失原因"].map((heading) => <th key={heading} className="whitespace-nowrap px-2 py-2 font-medium">{heading}</th>)}</tr></thead><tbody>{(showAllFeatures ? features : features.slice(0, 12)).map((feature, index) => <tr key={index} className="border-b border-slate-800 text-slate-300"><td className="whitespace-nowrap px-2 py-2">{time(feature.known_at)}</td><td className="px-2 py-2">{number(feature.spot ?? feature.underlying_price)}</td><td className="px-2 py-2">{number(feature.gap_pct)}</td><td className="px-2 py-2">{number(feature.vwap_deviation_pct)}</td><td className="px-2 py-2">{describe(feature.opening_range_position)}</td><td className="px-2 py-2">{number(feature.relative_volume ?? feature.same_time_volume_ratio)}</td><td className="px-2 py-2">{number(feature.atm_iv)}</td><td className="px-2 py-2">{number(feature.minutes_remaining, 0)}</td><td className="min-w-64 px-2 py-2">{describe(feature.missing_reasons)}</td></tr>)}</tbody></table></div>{features.length > 12 ? <button type="button" className="mt-2 text-xs text-cyan-200" onClick={() => setShowAllFeatures(!showAllFeatures)}>{showAllFeatures ? "收起快照" : `展开全部 ${features.length} 条快照`}</button> : null}</details>

        <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><div className="flex flex-wrap items-center justify-between gap-2"><div className="text-sm font-semibold text-slate-200">机会与失败样本</div><select className="input-base w-auto text-xs" aria-label="机会样本状态" value={filter} onChange={(event) => { setFilter(event.target.value); setPage(0); }}>{[["all", "全部样本"], ["quote_estimate", "报价路径估算"], ["rejected", "不满足条件"], ["incomplete", "数据不完整"]].map(([value, title]) => <option key={value} value={value}>{title}</option>)}</select></div><p className="mt-2 text-xs leading-5 text-slate-500">以下为单张合约（100 倍乘数）的事后报价路径估算，收益、最大浮盈 / 浮亏均为美元。各观察窗口可能重叠，不能相加作为策略收益。它们不是实际成交，也不是可保证实现的收益；确认成交的配对收益单独列示在上方。</p>
          <div className="mt-3 overflow-auto"><table className="min-w-full text-left text-xs"><thead className="table-head"><tr>{["观察时间", "方向 / 合约", "状态与原因", "估算净收益", "最大浮盈", "最大浮亏"].map((heading) => <th key={heading} className="whitespace-nowrap px-2 py-2 font-medium">{heading}</th>)}</tr></thead><tbody>{shownOpportunities.map((opportunity, index) => <tr key={String(opportunity.sample_id ?? opportunity.opportunity_id ?? index)} className="border-b border-slate-800 align-top text-slate-300"><td className="whitespace-nowrap px-2 py-2">{time(opportunity.known_at ?? opportunity.entry_quote_at ?? opportunity.as_of)}</td><td className="px-2 py-2"><span>{label(opportunity.right)}</span><div className="mt-1 whitespace-nowrap font-mono text-[11px] text-slate-500">{describe(opportunity.contract_symbol ?? opportunity.option_symbol)}</div></td><td className="min-w-56 px-2 py-2"><div className={opportunityStatus(opportunity.status) === "quote_estimate" ? "text-cyan-200" : "text-amber-200"}>{label(opportunity.status)}</div><div className="mt-1 max-w-96 break-words text-slate-500">{describe(opportunity.reason ?? opportunity.reasons)}</div></td><td className="px-2 py-2 tabular-nums">{money(opportunity.quote_estimated_net_pnl_usd ?? opportunity.estimated_net_pnl)}</td><td className="px-2 py-2 tabular-nums">{money(opportunity.quote_estimated_mfe_usd ?? opportunity.mfe_net)}</td><td className="px-2 py-2 tabular-nums">{money(opportunity.quote_estimated_mae_usd ?? opportunity.mae_net)}</td></tr>)}</tbody></table></div>{!shownOpportunities.length ? <p className="mt-3 text-xs text-slate-500">当前筛选下没有机会样本；请结合数据质量判断覆盖情况。</p> : null}<div className="mt-3 flex items-center justify-between gap-2 text-xs text-slate-500"><span>共 {filteredOpportunities.length} 条{filteredOpportunities.length ? ` · 第 ${page + 1} / ${Math.ceil(filteredOpportunities.length / PAGE_SIZE)} 页` : ""}</span><div className="flex gap-2"><button type="button" className="btn-secondary" disabled={page === 0} onClick={() => setPage(page - 1)}>上一页</button><button type="button" className="btn-secondary" disabled={(page + 1) * PAGE_SIZE >= filteredOpportunities.length} onClick={() => setPage(page + 1)}>下一页</button></div></div>
        </div>

        <details className="rounded-lg border border-cyan-400/20 bg-cyan-950/5 p-3">
          <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-3 text-sm font-semibold text-slate-200 [&::-webkit-details-marker]:hidden">
            <span>机会 → 决策 → 影子 → 成交</span>
            <span className="tag-muted">{opportunityLinkItems.length} 个已关联市场槽位</span>
          </summary>
          <p className="mt-2 text-xs leading-5 text-slate-500">优先按已落盘的市场槽位 ID 汇总同一根 K 线上的实际与影子候选；退出只可通过持久化父机会 ID 回到入场槽位。日报样本只在市场快照 ID 完全一致时显示，未落在五分钟快照边界的槽位会为空。旧档案会回退为机会生命周期关联。</p>
          {hasMarketSlotLinks || hasOpportunityLinks ? <>
            <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
              <span>覆盖状态：{label(linkageCoverage.status ?? displayedLinks.status)}</span>
              <span>未关联决策：{number(displayedLinks.unlinked_decision_count, 0)}</span>
              <span>未关联影子：{number(displayedLinks.unlinked_shadow_event_count, 0)}</span>
              <span>未关联成交：{number(displayedLinks.unlinked_execution_fill_count, 0)}</span>
            </div>
            <div className="mt-3 space-y-2">
              {opportunityLinkItems.slice(0, 100).map((item, index) => <OpportunityLinkItem key={String(item.market_slot_id ?? item.opportunity_id ?? item.opportunity_slot_id ?? index)} item={item} index={index} />)}
              {!opportunityLinkItems.length ? <p className="text-xs text-slate-500">当前档案没有带关联 ID 的事件。</p> : null}
              {opportunityLinkItems.length > 100 ? <p className="text-xs text-slate-500">已显示前 100 个机会；完整内容可导出 JSON 查看。</p> : null}
            </div>
          </> : <p className="mt-3 text-xs text-slate-500">这是升级前生成的档案，尚未包含机会关联证据。重新归档后会在此处显示链路。</p>}
        </details>

        <details className="rounded-lg border border-amber-300/25 bg-amber-300/5 p-3">
          <summary className="flex cursor-pointer list-none flex-wrap items-center justify-between gap-3 text-sm font-semibold text-slate-200 [&::-webkit-details-marker]:hidden">
            <span>收盘安全检查</span>
            <span className="tag-muted">{hasSafetyEvents ? `${safetyEventRows.length} 条` : "旧档案未记录"}</span>
          </summary>
          <p className="mt-2 text-xs leading-5 text-slate-500">这里记录收盘后仓位核查与强制平仓处理的工作器生命周期事件。它们不是盘中市场机会，不会计入机会、决策、影子或成交关联统计。</p>
          {hasSafetyEvents ? <>
            <div className="mt-3 text-xs text-slate-400">状态：{label(safetyEvents.status)} · 覆盖说明：{label(safetyEvents.coverage)}</div>
            {safetyEventRows.length ? <div className="mt-3 space-y-3">{safetyEventRows.slice(0, 20).map((event, index) => { const structuredFields = Object.entries(event).filter(([, value]) => value !== null && typeof value === "object"); return <div key={String(event.event_id ?? event.safety_event_key ?? index)} className="border-t border-amber-300/15 pt-3"><FieldList values={event} />{structuredFields.map(([key, value]) => <div key={key} className="mt-2 grid gap-1 text-xs sm:grid-cols-[9rem_minmax(0,1fr)]"><div className="text-slate-500">{label(key)}</div><div className="break-words text-slate-300">{describe(value)}</div></div>)}</div>; })}{safetyEventRows.length > 20 ? <p className="text-xs text-slate-500">已显示前 20 条；完整内容可导出 JSON 查看。</p> : null}</div> : <p className="mt-3 text-xs text-slate-500">{label(safetyEvents.status)}</p>}
          </> : <p className="mt-3 text-xs text-slate-500">这是升级前生成的档案，尚未包含收盘安全检查记录。重新归档后会在此处显示。</p>}
        </details>

        <WalkForwardPanel result={walkForward} busy={!!busy} onRun={runWalkForward} />

        <div className="grid gap-3 lg:grid-cols-2"><div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><div className="mb-3 text-sm font-semibold text-slate-200">决策原因归类</div><CountList values={decisions.counts_by_reason} empty="没有可归类的决策日志。" /></div><div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><div className="mb-3 text-sm font-semibold text-slate-200">动作分布</div><CountList values={decisions.counts_by_action} empty="没有可统计的动作。" /><div className="mt-3 text-xs text-slate-500">去重记录 {number(decisions.duplicate_count ?? row(quality.event_ingestion).duplicate_rows, 0)} · 未配对成交 {number(executions.unmatched_fill_count ?? (Array.isArray(executions.unmatched) ? executions.unmatched.length : undefined), 0)}</div></div></div>

        <details className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><summary className="cursor-pointer text-sm font-semibold text-slate-200">确认成交与平仓 · {roundTrips.length} 笔平仓 / {fills.length} 笔成交</summary><p className="mt-2 text-xs text-slate-500">依据归档的成交状态和费用配对。未确认订单不会作为已成交收益。</p><div className="mt-3 overflow-auto"><table className="min-w-full text-left text-xs"><thead className="table-head"><tr>{["合约", "开仓时间", "平仓时间", "数量", "毛收益", "净收益", "策略 / 版本"].map((heading) => <th key={heading} className="whitespace-nowrap px-2 py-2 font-medium">{heading}</th>)}</tr></thead><tbody>{roundTrips.map((trade, index) => <tr key={index} className="border-b border-slate-800 text-slate-300"><td className="whitespace-nowrap px-2 py-2 font-mono">{describe(trade.option_symbol ?? trade.symbol ?? trade.contract_symbol)}</td><td className="whitespace-nowrap px-2 py-2">{time(trade.entry_at ?? trade.opened_at)}</td><td className="whitespace-nowrap px-2 py-2">{time(trade.exit_at ?? trade.closed_at)}</td><td className="px-2 py-2">{number(trade.quantity ?? trade.contracts)}</td><td className="px-2 py-2">{money(trade.gross_pnl_usd ?? trade.gross_pnl)}</td><td className="px-2 py-2">{money(trade.net_pnl_usd ?? trade.net_pnl)}</td><td className="px-2 py-2">{describe(trade.strategy_variant ?? trade.strategy ?? trade.strategy_version ?? trade.config_hash)}</td></tr>)}</tbody></table></div>{!roundTrips.length ? <p className="mt-3 text-xs text-slate-500">没有可配对的确认平仓记录。{label(executions.status)}。</p> : null}{fills.length ? <details className="mt-3"><summary className="cursor-pointer text-xs text-slate-400">成交原始字段（前 50 条；完整内容可导出）</summary><div className="mt-2 space-y-3">{fills.slice(0, 50).map((fill, index) => <div key={index} className="border-t border-slate-800 pt-2"><FieldList values={fill} /></div>)}</div></details> : null}</details>

        <details className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><summary className="cursor-pointer text-sm font-semibold text-slate-200">决策证据 · {events.length} 条</summary><div className="mt-3 space-y-3">{events.slice(0, 50).map((event, index) => <div key={index} className="border-t border-slate-800 pt-2"><FieldList values={event} /></div>)}{!events.length ? <p className="text-xs text-slate-500">{label(decisions.status)}</p> : null}{events.length > 50 ? <p className="text-xs text-slate-500">已显示前 50 条；导出 JSON 可查看完整证据。</p> : null}</div></details>

        <details className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3"><summary className="cursor-pointer text-sm font-semibold text-slate-200">来源、方法与研究限制</summary><div className="mt-3 space-y-4"><FieldList values={report.methodology || {}} />{report.limitations?.length ? <ul className="list-disc space-y-1 pl-4 text-xs leading-5 text-amber-100/80">{report.limitations.map((limitation, index) => <li key={index}>{limitation}</li>)}</ul> : null}{sources.map((source, index) => <div key={index} className="border-t border-slate-800 pt-3"><FieldList values={source} /></div>)}{!sources.length ? <p className="text-xs text-slate-500">未提供来源记录。</p> : null}{report.provenance?.config_versions?.length ? <div className="break-words text-xs leading-5 text-slate-400">历史配置版本：{describe(report.provenance.config_versions)}</div> : null}</div></details>
      </div>}
    </div>
  </section>;
}
