"use client";

import Link from "next/link";
import { Suspense, useState } from "react";
import { useSearchParams, useRouter } from "next/navigation";
import { RefreshCw, ArrowUpRight } from "lucide-react";
import { PageShell } from "@/components/ui/page-shell";
import { OptionStrategyWorkspace } from "@/components/option-strategy-workspace";
import { useOptionStrategySnapshot } from "@/lib/use-option-strategy-snapshot";
import { readStrategyContext, strategyWorkspaceHref, switchStrategyInstance, validationLabel } from "@/lib/option-strategy-workspace";
import { StatusBadge } from "@/components/ui/status-badge";
import { StrategyPlanEditor } from "@/components/strategy-plan-editor";
import { flowReasonLabel, planStateLabel, planVersionLabel, type PlanValidation, type PlanWorker } from "@/lib/strategy-plan";
import { qqq0dteStrategyVariantLabel } from "../strategy/qqq-0dte/multi-strategy-variants-control";
import { STRATEGY_CONFIG_FIELD_HINTS } from "../strategy/qqq-0dte/strategy-config-json-hints";
import { Qqq0dteQuoteCollectorPanel } from "../strategy/qqq-0dte/quote-collector-panel";

const fieldLabels: Record<string, string> = {
  symbol: "标的", strategy_variant: "策略", max_trades_per_day: "每日开仓上限",
  multi_strategy_variants: "候选策略顺序", max_contracts: "最大合约数",
  assume_bars_timezone: "K 线时区", rth_open_hour: "美股开盘小时", rth_open_minute: "美股开盘分钟",
  rth_close_hour: "美股收盘小时", rth_close_minute: "美股收盘分钟", no_trade_first_minutes: "开盘禁开分钟",
  restricted_opening_minutes: "开盘保护等待", max_hold_minutes: "通用最长持有（分钟）",
  no_new_trades_after_enabled: "启用新开仓截止", no_new_trades_after_hour_et: "新开仓截止小时（ET）",
  no_new_trades_after_minute_et: "新开仓截止分钟（ET）", psychological_step: "心理价位步长",
  psychological_levels_max: "心理价位最大数量", volume_lookback_bars: "成交量回看 K 数",
  volume_spike_multiplier: "成交量突增倍数", gap_threshold_pct: "跳空阈值（%）",
  take_profit_pct: "通用止盈（%）", stop_loss_pct: "通用止损（%）", strike_step: "行权价步长",
  call_strikes_otm: "Call OTM 档数", put_strikes_otm: "Put OTM 档数", initial_option_contracts: "初始期权张数",
  log_decisions: "记录决策日志", breakout_hold_bars: "突破保持 K 数", reversal_pullback_pct: "反转回踩阈值（%）",
  risk_free_rate: "无风险利率（%）", dividend_yield: "股息率（%）", vol_window_bars: "波动率回看 K 数",
  min_sigma: "最低波动率", option_expiry_hour_et: "期权到期小时（ET）", option_expiry_minute_et: "期权到期分钟（ET）",
  option_slippage_pct: "期权滑点（%）", contract_multiplier: "合约乘数",
  option_flow_db_path: "期权流数据库路径", option_flow_lookback_minutes: "期权流回看分钟",
  option_flow_max_age_seconds: "期权流最大延迟（秒）", option_flow_min_contracts: "期权流最小合约数",
  option_flow_score_max_adjustment: "期权流评分最大修正",
  orb_retest_entry_start_hhmm_et: "ORB 入场开始（美东）", orb_retest_entry_end_hhmm_et: "ORB 入场结束（美东）",
  orb_retest_force_close_hhmm_et: "ORB 强平时间（美东）", multi_strategy_strategy_configs: "各策略独立参数",
  option_flow_signal_filter_min_evidence: "过滤最少证据数",
  option_flow_shadow_enabled: "记录期权流", option_flow_priority_enabled: "参与候选排序",
  option_flow_signal_filter_shadow_enabled: "记录过滤判断",
  option_flow_signal_filter_enabled: "实际拦截入场", option_flow_signal_filter_greeks_enabled: "Greeks 参与证据判断",
  option_flow_signal_filter_greeks_min_contracts: "Greeks 最少有效合约",
  option_flow_signal_filter_delta_threshold: "Delta 方向阈值", option_flow_signal_filter_gamma_threshold: "Gamma 方向阈值",
  option_flow_signal_filter_direction_threshold: "方向阈值", option_flow_signal_filter_neutral_direction_threshold: "中性策略方向阈值",
  option_flow_signal_filter_velocity_ratio: "成交加速倍数", option_flow_signal_filter_top_strike_share: "集中行权价占比",
  option_flow_signal_filter_neutral_balance: "双边平衡阈值",
};

function fieldLabel(key: string): string {
  const directLabel = fieldLabels[key];
  if (directLabel) return directLabel;
  const hint = STRATEGY_CONFIG_FIELD_HINTS[key];
  if (!hint) return "策略参数";
  const summarySource = hint.includes("：") ? hint.slice(hint.indexOf("：") + 1) : hint;
  const summary = summarySource.split(/[，。；]/, 1)[0].trim();
  return /[\u4e00-\u9fff]/.test(summary) ? summary : `策略参数：${summary || key}`;
}

function valueText(value: unknown): string {
  if (value === null || value === undefined || value === "") return "未记录";
  if (typeof value === "boolean") return value ? "开启" : "关闭";
  return typeof value === "object" ? JSON.stringify(value, null, 2) : String(value);
}

function dateText(value: unknown): string {
  if (value === null || value === undefined || value === "") return "未记录";
  const date = new Date(typeof value === "number" ? value * 1000 : String(value));
  return Number.isNaN(date.getTime()) ? "时间待确认" : date.toLocaleString("zh-CN", { hour12: false });
}

function Validation({ value }: { value: PlanValidation }) {
  const label = validationLabel(value, value.blockers?.some(item => item.includes("先运行候选验证")));
  const mode = value.mode === "synthetic_proxy" ? "理论价格验证" : value.mode === "real_option_walk_forward" ? "真实期权滚动验证" : value.mode || "数据口径未记录";
  return <div className="space-y-2"><StatusBadge tone={value.passed === true ? "info" : value.passed === false ? "warning" : "neutral"}>{label}</StatusBadge><p className="text-xs text-slate-400">{mode}</p>{value.holdout_passed !== undefined && <p className="text-xs text-slate-400">留出样本：{value.holdout_passed ? "通过" : "未通过"}</p>}{value.blockers?.length ? <p className="text-xs text-amber-200">{value.blockers.join("；")}</p> : null}</div>;
}

function WorkerCard({ worker }: { worker: PlanWorker }) {
  return <article className="rounded-xl border border-slate-700/70 p-4">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h3 className="font-medium text-slate-100">{worker.broker_provider || "券商未记录"} · {worker.account_id || "账户未记录"}</h3><p className="mt-1 break-all text-xs text-slate-500">{worker.instance_id}</p></div>
      <StatusBadge tone={worker.state === "recent" ? "info" : "warning"}>{planStateLabel[worker.state] || "待确认"}</StatusBadge>
    </div>
    <dl className="mt-4 grid gap-3 text-sm sm:grid-cols-2">
      <div><dt className="text-xs text-slate-500">Worker 记录的版本</dt><dd className="mt-1 break-all font-mono text-xs">{worker.release_id || "未记录"}</dd></div>
      <div><dt className="text-xs text-slate-500">与发布版本比较</dt><dd className={`mt-1 ${worker.version_comparison === "mismatch" ? "text-amber-200" : "text-slate-300"}`}>{planVersionLabel[worker.version_comparison]}</dd></div>
      <div><dt className="text-xs text-slate-500">执行模式</dt><dd className="mt-1">{worker.dry_run === true ? "Dry-run 订单预览" : worker.dry_run === false ? "提交订单模式（账户环境另行核对）" : "未记录"}</dd></div>
      <div><dt className="text-xs text-slate-500">最后心跳</dt><dd className="mt-1">{dateText(worker.observed_at)}</dd></div>
    </dl>
    <p className="mt-3 text-xs text-slate-500">进程：{worker.process_alive === true ? "存活" : worker.process_alive === false ? "已停止" : "尚未核实"} · Worker 状态：{worker.status || "未记录"}</p>
    {worker.safety.manual_review_locked && <p className="mt-3 rounded-lg border border-amber-400/30 bg-amber-400/10 p-3 text-sm text-amber-200">需要人工复核：{worker.safety.manual_review_reason || "请前往自动交易页面查看"}</p>}
    <div className="mt-4 border-t border-slate-700/60 pt-3">
      <h4 className="text-sm font-medium">策略持仓快照</h4>
      <p className="mt-1 text-xs text-slate-500">来自 Worker 保存的记录；未向券商查询，不能用于确认账户空仓。</p>
      {worker.positions.length ? worker.positions.map((position, index) => <div key={`${position.symbol}-${index}`} className="mt-3 rounded-lg bg-slate-900/60 p-3 text-xs">
        <p className="text-slate-200">{position.symbol} · {position.side} · {position.contracts ?? "?"} 张</p>
        <p className="mt-1 break-all text-slate-400">{position.required_symbols?.join(" / ") || "合约未记录"}</p>
        <p className="mt-1 text-slate-500">保存于 {dateText(position.saved_at)}</p>
      </div>) : <p className="mt-3 text-sm text-slate-400">未读到归属明确的持仓快照。</p>}
    </div>
  </article>;
}

export default function StrategyPlansPage() {
  return <Suspense fallback={<PageShell><p role="status">正在读取策略中心…</p></PageShell>}><StrategyPlansContent /></Suspense>;
}

function StrategyPlansContent() {
  const searchParams = useSearchParams();
  const router = useRouter();
  const context = readStrategyContext(searchParams);
  const instance = context.instance === "1dte" ? "1dte" : "0dte";
  const sectionParam = searchParams.get("section");
  const section = sectionParam === "plan" ? "plan" : sectionParam === "data" ? "data" : "overview";
  const [query, setQuery] = useState("");
  const [editorDirty, setEditorDirty] = useState(false);
  const { owner, plan, overview, runtime } = useOptionStrategySnapshot(instance);
  const { error, isLoading, isValidating, mutate } = overview;
  const configuration = plan?.configuration;
  const parameters = Object.entries(configuration?.parameters || {}).filter(([key]) => `${key} ${fieldLabel(key)}`.toLowerCase().includes(query.toLowerCase()));
  const activeFlow = plan?.flow_settings.option_flow_signal_filter_enabled === true;
  const flowObserved = plan?.flow_settings.option_flow_shadow_enabled === true;
  const filterObserved = plan?.flow_settings.option_flow_signal_filter_shadow_enabled === true;
  const flowMode = !configuration?.present ? "尚无配置" : !flowObserved ? "未启用观察" : activeFlow && filterObserved ? "启用入场过滤" : "仅观察";
  const strategy = String(configuration?.parameters.strategy_variant || "");
  const activeWorkers = plan?.workers.filter(worker => worker.state !== "stopped") || [];
  const historicalWorkers = plan?.workers.filter(worker => worker.state === "stopped") || [];
  const flowRecords = plan?.workers.flatMap(worker => worker.flow.map(flow => ({ worker, flow }))) || [];

  return <PageShell className="strategy-plans-page">
    <OptionStrategyWorkspace section={section} context={{ ...context, instance }} locked={editorDirty} />
    <header className="strategy-page-header">
      <div><p className="strategy-page-kicker">{section === "plan" ? "计划与参数" : section === "data" ? "数据与证据" : "策略总览"}</p><h1 className="strategy-page-title">{section === "plan" ? "编辑参数并提交候选" : section === "data" ? "统一管理行情采集与证据" : "从研究证据到运行状态"}</h1><p className="strategy-page-subtitle">{section === "data" ? "配置采集范围、核对数据质量，并为验证与开仓门禁提供同一份数据状态。" : "集中核对策略参数、验证证据、发布版本和数据状态。"}</p></div>
      <div className="flex flex-wrap items-center gap-2">
        <label className="sr-only" htmlFor="plan-instance">策略实例</label>
        <select id="plan-instance" value={instance} disabled={editorDirty} title={editorDirty ? "请先保存配置草稿再切换实例" : undefined} onChange={event => router.push(strategyWorkspaceHref(section, switchStrategyInstance(context, event.target.value as "0dte" | "1dte")))} className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm"><option value="0dte">QQQ 0DTE</option><option value="1dte">股票期权日内（1DTE）</option></select>
        <button className="btn-secondary inline-flex items-center gap-2 text-sm" disabled={isValidating} onClick={() => { void mutate(); void runtime.mutate(); }}><RefreshCw size={15} className={isValidating ? "animate-spin" : ""} />刷新记录</button>
      </div>
    </header>

    {section === "plan" && <StrategyPlanEditor key={`${owner}:${instance}`} owner={owner} instance={instance} onDirtyChange={setEditorDirty} />}
    {section === "data" && <section className="space-y-4" aria-labelledby="strategy-data-heading">
      <div className="rounded-xl border border-cyan-400/25 bg-cyan-400/[0.04] px-4 py-3">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div><h2 id="strategy-data-heading" className="text-lg font-semibold text-cyan-100">数据与证据工作区</h2><p className="mt-1 text-xs leading-relaxed text-slate-400">采集配置、运行状态、质量指标和验证数据在这里统一维护；自动交易页只消费开仓门禁结果。</p></div>
          <StatusBadge tone="info">{instance === "0dte" ? "QQQ 0DTE" : "股票期权日内（1DTE）"}</StatusBadge>
        </div>
      </div>
      <Qqq0dteQuoteCollectorPanel instance={instance} />
    </section>}

    {error && <div role="alert" className="rounded-xl border border-amber-400/40 bg-amber-400/10 p-4 text-sm text-amber-100">总览读取失败，请检查本地服务和当前实例后重试。{plan ? " 下方为上次成功读取的记录，不能视为当前状态。" : ""}<p className="mt-1 text-xs">{String(error.message || error)}</p></div>}
    {isLoading && !plan && <div role="status" className="panel py-10 text-center text-slate-400">正在读取策略计划…</div>}
    {plan && <>
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-slate-500"><span>记录刷新时间：{dateText(plan.generated_at)} · 时间按本机时区显示</span><span>每 30 秒刷新，页面隐藏时暂停</span></div>
      {plan.notes.length > 0 && <div role="status" className="rounded-xl border border-amber-400/30 p-3 text-sm text-amber-200">{plan.notes.join(" ")}</div>}
      {section === "overview" && <>
      <section className="grid gap-4 md:grid-cols-2 xl:grid-cols-4" aria-label="计划摘要">
        <div className="strategy-summary-card"><p className="strategy-summary-label">当前保存配置</p><h2 className="strategy-summary-value text-cyan-100">{strategy ? qqq0dteStrategyVariantLabel(strategy) : "尚未配置"}</h2><p className="mt-2 text-xs text-slate-400">账户：{configuration?.account_id || "未显式指定"}</p><p className="mt-2 break-all font-mono text-xs text-slate-500">{configuration?.config_hash || "没有配置指纹"}</p></div>
        <div className="strategy-summary-card"><p className="strategy-summary-label">发布配置关联的验证</p><div className="mt-3"><Validation value={plan.approval.validation} /></div></div>
        <div className="strategy-summary-card"><p className="strategy-summary-label">批准与发布版本</p><p className="strategy-summary-value break-all font-mono text-cyan-100">{configuration?.release.release_id || configuration?.release.approval_id || "尚无发布记录"}</p><p className="mt-2 text-xs text-slate-400">批准时间：{dateText(plan.approval.approved_at)}</p>{configuration?.modified_since_release && <p className="mt-2 text-xs text-amber-200">保存参数已偏离发布版本。</p>}{configuration?.release.release_id && !plan.approval.approval_id && <p className="mt-2 text-xs text-amber-200">尚未找到对应审批记录。</p>}</div>
        <div className="strategy-summary-card"><p className="strategy-summary-label">期权流 · 保存的共享配置</p><h2 className="strategy-summary-value text-emerald-200">{flowMode}</h2><p className="mt-2 text-xs text-slate-400">参与候选排序：{valueText(plan.flow_settings.option_flow_priority_enabled)}</p><p className="mt-2 text-xs text-slate-500">实际应用结果见下方 Worker 记录。</p></div>
      </section>

      <section className="panel space-y-4" aria-labelledby="plan-workers"><div className="flex flex-wrap justify-between gap-3"><div><h2 id="plan-workers" className="section-title">运行版本与持仓</h2><p className="mt-1 text-xs text-slate-500">版本一致仅说明记录相符；请同时核对心跳、进程和异常状态。</p></div><Link className="inline-flex items-center gap-1 text-sm text-cyan-300" href="/auto-trading">查看自动交易 <ArrowUpRight size={14} /></Link></div>
        {activeWorkers.length ? <div className={`grid gap-4 ${activeWorkers.length > 1 ? "lg:grid-cols-2" : ""}`}>{activeWorkers.map(worker => <WorkerCard key={worker.instance_id} worker={worker} />)}</div> : <p className="py-4 text-sm text-slate-400">当前没有可核实的运行中 Worker 记录。</p>}
        {historicalWorkers.length > 0 && <details className="rounded-xl border border-slate-700/70 p-4"><summary className="cursor-pointer text-sm font-medium text-cyan-300">历史实例（已停止 {historicalWorkers.length} 个）</summary><p className="mt-2 text-xs text-slate-500">已停止实例仅作为审计和持仓核对记录保留，不代表当前仍在运行。</p><div className={`mt-4 grid gap-4 ${historicalWorkers.length > 1 ? "lg:grid-cols-2" : ""}`}>{historicalWorkers.map(worker => <WorkerCard key={worker.instance_id} worker={worker} />)}</div></details>}
      </section>

      <div className="grid items-start gap-4 xl:grid-cols-2">
        <section className="panel space-y-4" aria-labelledby="plan-collector"><div className="flex items-center justify-between gap-2"><h2 id="plan-collector" className="section-title">数据采集器</h2><StatusBadge tone={plan.collector.state === "recent" ? "info" : "warning"}>{planStateLabel[plan.collector.state]}</StatusBadge></div>
          <p className="text-xs text-slate-400">最后记录：{dateText(plan.collector.updated_at)} · {plan.collector.status || "状态未记录"}</p>
          <dl className="grid grid-cols-3 gap-3"><div><dt className="text-xs text-slate-500">已采合约</dt><dd className="mt-1 text-xl">{plan.collector.symbols_collected ?? "—"}</dd></div><div><dt className="text-xs text-slate-500">双边报价</dt><dd className="mt-1 text-xl">{plan.collector.real_bid_ask_symbols ?? "—"}</dd></div><div><dt className="text-xs text-slate-500">缺失合约</dt><dd className="mt-1 text-xl">{plan.collector.missing_symbols ?? "—"}</dd></div></dl>
          <p className="text-xs text-slate-500">以上为最近一轮采集记录，覆盖所有已采到期日；不能据此确认当前合约报价可执行。</p>
          {plan.collector.underlyings.map((row, index) => <p key={`${row.underlying}-${index}`} className="text-xs text-slate-400">{row.underlying} · {row.symbols_collected ?? "—"} 个合约 · {row.expiries?.join(" / ") || "到期日未记录"}</p>)}
          <details><summary className="cursor-pointer text-sm text-cyan-300">报价质量与采集预算</summary><dl className="mt-3 grid grid-cols-2 gap-3 text-xs">{([
            ["完整双边盘口", plan.collector.quote_observation_health?.complete_depth_symbols],
            ["盘口部分返回", plan.collector.quote_observation_health?.partial_depth_symbols],
            ["报价时间缺失", plan.collector.quote_observation_health?.provider_timestamp_missing_symbols],
            ["报价时间在未来", plan.collector.quote_observation_health?.provider_future_symbols],
            ["重点采集合约", plan.collector.depth_schedule?.hot_symbols],
            ["等待后续补采", plan.collector.depth_schedule?.deferred_symbols],
          ] as [string, unknown][]).map(([label, value]) => <div key={label}><dt className="text-slate-500">{label}</dt><dd className="mt-1 text-slate-300">{valueText(value)}</dd></div>)}</dl></details>
          <div className="rounded-lg border border-cyan-400/20 bg-cyan-950/10 p-3"><div className="flex flex-wrap items-center justify-between gap-2"><span className="text-xs text-slate-400">质量证据</span><StatusBadge tone={plan.collector.latest_evidence_result?.passed === true ? "success" : plan.collector.evidence_count ? "warning" : "neutral"}>{plan.collector.evidence_count ? `${plan.collector.evidence_count} 条` : "尚未追加"}</StatusBadge></div><p className="mt-2 text-xs text-slate-400">{plan.collector.latest_evidence_result?.passed === true ? "最近一批采集质量满足记录条件" : plan.collector.latest_evidence_result?.passed === false ? "最近一批采集质量未满足记录条件" : "刷新数据后可追加独立质量证据"}</p>{plan.collector.latest_evidence?.evidence_id ? <p className="mt-1 break-all font-mono text-[11px] text-slate-500">{plan.collector.latest_evidence.evidence_id} · {dateText(plan.collector.latest_evidence.created_at)}</p> : null}</div>
          <Link className="inline-flex items-center gap-1 text-sm text-cyan-300" href={`/strategy-plans?section=data&instance=${instance}`}>管理数据与证据 <ArrowUpRight size={14} /></Link>
        </section>

        <section className="panel space-y-4" aria-labelledby="plan-flow"><h2 id="plan-flow" className="section-title">期权流过滤记录</h2><p className="text-xs leading-5 text-slate-500">由成交量变化、价格及 Greeks 估算活跃度，不区分逐笔主动买卖。记录显示当时是否拦截入场，不影响退出管理。</p>
          {flowRecords.length ? flowRecords.map(({ worker, flow }, index) => <div key={`${worker.instance_id}-${index}`} className="rounded-lg border border-slate-700 p-3 text-sm">
            <div className="flex flex-wrap justify-between gap-2"><span>{flow.symbol || "标的未记录"} · {worker.account_id || "账户未记录"}</span><StatusBadge tone={flow.applied ? "warning" : "neutral"}>{flow.applied ? "当时已拦截入场" : flow.verdict === "conflict" ? "发现冲突 · 未拦截" : flow.verdict === "support" ? "支持信号" : flow.available ? "中性" : "数据不可用"}</StatusBadge></div>
            <p className="mt-2 text-xs text-slate-500">信号记录：{dateText(flow.observed_at)} · Worker：{planStateLabel[worker.state]}</p>
            <p className="mt-2 text-xs text-slate-400">{flowReasonLabel[flow.source_reason || ""] || flow.source_reason || "来源未记录"} · 当时模式：{flow.mode === "active" ? "入场过滤" : flow.mode === "shadow" ? "影子观察" : "未记录"}</p>
            {flow.conflict_evidence?.length ? <p className="mt-2 text-xs text-amber-200">冲突：{flow.conflict_evidence.map(key => flowReasonLabel[key] || key).join("、")}</p> : null}
            {flow.support_evidence?.length ? <p className="mt-2 text-xs text-slate-300">支持：{flow.support_evidence.map(key => flowReasonLabel[key] || key).join("、")}</p> : null}
          </div>) : <p className="py-4 text-sm text-slate-400">尚无可展示的入场过滤记录。未记录不代表已经通过过滤。</p>}
          <details><summary className="cursor-pointer text-sm text-cyan-300">查看保存的过滤参数</summary><p className="mt-2 text-xs text-slate-500">此处展示共享参数及其默认值；各策略独立覆盖见下方参数表，是否已应用见 Worker 记录。</p><dl className="mt-3 grid grid-cols-2 gap-3 text-xs">{Object.entries(plan.flow_settings).map(([key, value]) => <div key={key}><dt className="text-slate-500">{fieldLabels[key] || key}</dt><dd className="mt-1 text-slate-300">{valueText(value)}</dd></div>)}</dl></details>
        </section>
      </div>

      <section className="panel space-y-4" aria-labelledby="plan-research"><div className="flex flex-wrap justify-between gap-2"><div><h2 id="plan-research" className="section-title">最近研究候选</h2><p className="mt-1 text-xs text-slate-500">{dateText(plan.research.created_at)} · 最近研究与当前发布版本分别展示。</p></div><Link href={strategyWorkspaceHref("experiments", { ...context, instance, runId: plan.research.run_id, candidateId: undefined })} className="text-sm text-cyan-300">查看实验与验证 →</Link></div>
        {plan.research.candidates.length ? <div className="overflow-x-auto"><table className="w-full text-left text-sm"><thead className="text-xs text-slate-500"><tr><th className="pb-3 pr-4 font-normal">候选策略</th><th className="pb-3 pr-4 font-normal">验证证据</th></tr></thead><tbody>{plan.research.candidates.map(candidate => <tr key={candidate.candidate_id} className="border-t border-slate-800"><td className="py-3 pr-4 align-top"><Link href={strategyWorkspaceHref("experiments", { ...context, instance, runId: plan.research.run_id, candidateId: candidate.candidate_id })} className="text-cyan-200 hover:underline">{candidate.title || candidate.candidate_id}</Link><p className="mt-1 break-all font-mono text-xs text-slate-500">{candidate.candidate_id}</p></td><td className="py-3 align-top"><Validation value={candidate.validation} /></td></tr>)}</tbody></table></div> : <p className="py-4 text-sm text-slate-400">尚无当前实例的研究候选。</p>}
        <p className="text-xs text-slate-500">关联发布版本的影子回放：{plan.approval.shadow_trial ? dateText(plan.approval.shadow_trial.created_at) : "暂无记录"}。回放与验证结果不等同于实际成交。</p>
      </section>

      </>}
      {section === "plan" && <section className="panel space-y-4" aria-labelledby="plan-parameters"><div className="flex flex-wrap justify-between gap-3"><div><h2 id="plan-parameters" className="section-title">保存的策略参数</h2><p className="mt-1 text-xs text-slate-500">显示原有配置中的参数；是否已加载请核对运行版本。</p></div><input aria-label="搜索策略参数" type="search" value={query} onChange={event => setQuery(event.target.value)} placeholder="搜索名称或参数字段" className="w-full rounded-lg border border-slate-700 bg-slate-900 px-3 py-2 text-sm sm:w-64" /></div>
        <div className="max-h-96 overflow-auto"><table className="w-full text-left text-xs"><thead className="sticky top-0 bg-slate-900 text-slate-500"><tr><th className="p-2 font-normal">参数（中文名 / 字段）</th><th className="p-2 font-normal">保存值</th></tr></thead><tbody>{parameters.map(([key, value]) => <tr key={key} className="border-t border-slate-800"><td className="p-2 align-top"><p className="font-medium text-slate-100">{fieldLabel(key)}</p><p className="mt-1 font-mono text-slate-500">{key}</p></td><td className="max-w-md whitespace-pre-wrap break-all p-2 align-top text-slate-300">{valueText(value)}</td></tr>)}</tbody></table>{!parameters.length && <p className="p-4 text-sm text-slate-400">{query ? "没有匹配的参数。" : "尚无保存的策略参数。"}</p>}</div>
      </section>}
    </>}
  </PageShell>;
}
