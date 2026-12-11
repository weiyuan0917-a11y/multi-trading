"use client";

import { useEffect, useState } from "react";
import useSWR from "swr";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";
import { PageShell } from "@/components/ui/page-shell";
import { FeatureLockedPanel } from "@/components/entitlement-guard";
import { useEntitlements } from "@/lib/use-entitlements";
import { buildSwrOptions, SWR_INTERVALS } from "@/lib/swr-config";
import { PairOrderReview } from "./pair-order-review";
import { ActiveScan, type PairScanProgress, ScanSummary, modeLabel, marketLabel, PairPositions, reasonLabel } from "./scan-summary";
import { PairMarketPanel } from "./pair-market-panel";
import { PairResearch } from "./pair-research";
import { AutoTradingTabs } from "../auto-trading-tabs";

type Market = "us" | "hk" | "cn";
type PairRow = { id: string; market: Market; long_symbol: string; short_symbol: string; enabled: boolean };
const strategyPeriods = { inherit: "跟随市场设置", "1m": "1 分钟", "5m": "5 分钟", "15m": "15 分钟", "30m": "30 分钟", "1h": "1 小时", "1d": "日线" } as const;
type PairConfig = {
  strategy_kline: keyof typeof strategyPeriods;
  enabled: boolean; one_leg_only: boolean; resume_after_restart: boolean; broker_stop_enabled: boolean; no_overnight: boolean; session_start: string; stop_new_entries: string; force_flat: string;
  min_score: number; min_score_gap: number; neutral_band: number; confirmation_bars: number; cooldown_minutes: number; max_trades_per_day: number;
  max_spread_bps: number; max_quote_age_seconds: number; hard_stop_pct: number; take_profit_pct: number; time_stop_minutes: number;
  entry_strategy: "score_lead" | "trend_confirmed" | "strong_lead" | "soxx_15m_etf_5m_v1"; exit_strategy: "risk_only" | "risk_or_reversal" | "signal_reversal";
  execution_mode: "shadow" | "paper" | "manual" | "small_auto"; max_position_value: number; max_daily_loss: number; paper_slippage_bps: number;
  pairs: Record<string, Record<string, unknown>>;
};
type PairWorkerStatus = { scan_progress?: PairScanProgress | null; running?: boolean; last_scan_at?: string; last_scan_summary?: any; last_error?: string | null; markets?: string[]; scan_interval_seconds?: number };
type Status = {
  running?: boolean; auto_execute?: boolean; config?: Record<string, any>; pair_mode?: boolean;
  pair_trading?: { enabled?: boolean; config?: Partial<PairConfig>; states?: Record<string, any>; runtime?: Record<string, any> };
  last_scan_at?: string; last_scan_summary?: any; last_scan_summary_by_market?: Record<string, any>;
};
const DEFAULT: PairConfig = {
  strategy_kline: "inherit", enabled: false, one_leg_only: true, resume_after_restart: false, broker_stop_enabled: false, no_overnight: true, session_start: "09:35", stop_new_entries: "15:30", force_flat: "15:55",
  min_score: 0.65, min_score_gap: 0.1, neutral_band: 0.05, confirmation_bars: 1, cooldown_minutes: 10, max_trades_per_day: 4,
  max_spread_bps: 20, max_quote_age_seconds: 3, hard_stop_pct: 1.2, take_profit_pct: 1.8, time_stop_minutes: 90,
  entry_strategy: "score_lead", exit_strategy: "risk_or_reversal", execution_mode: "shadow", max_position_value: 1000, max_daily_loss: 100, paper_slippage_bps: 5, pairs: {},
};
// Let SWR skip hidden requests without cancelling its next poll.
const PAIR_STATUS_POLL = buildSwrOptions(SWR_INTERVALS.mediumPoll.refreshInterval, SWR_INTERVALS.mediumPoll.dedupingInterval, {
  refreshInterval: SWR_INTERVALS.mediumPoll.refreshInterval, revalidateOnFocus: true,
});
const inputClass = "input-base w-full";
function Field({ label, value, onChange, type = "number", step = "any", min }: {
  label: string; value: number | string; onChange: (v: number | string) => void; type?: "number" | "time" | "text"; step?: string; min?: number;
}) {
  return <label className="space-y-1"><span className="field-label">{label}</span><input className={inputClass} type={type} step={type === "number" ? step : undefined} min={min} value={value} onChange={(e) => onChange(type === "number" ? Number(e.target.value) : e.target.value)} /></label>;
}
function Toggle({ label, checked, onChange }: { label: string; checked: boolean; onChange: (v: boolean) => void }) {
  return <label className="flex cursor-pointer items-center gap-2 text-sm text-slate-300"><input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} /><span>{label}</span></label>;
}
function asRows(pairs: PairConfig["pairs"]): PairRow[] {
  return Object.entries(pairs || {}).map(([id, p]) => ({ id, market: (p.market === "hk" || p.market === "cn" ? p.market : "us") as Market, long_symbol: String(p.long_symbol ?? p.long ?? ""), short_symbol: String(p.short_symbol ?? p.short ?? ""), enabled: p.enabled !== false }));
}

export default function EtfPairsPage() {
  const entitlements = useEntitlements();
  const [draft, setDraft] = useState<PairConfig>(DEFAULT);
  const [rows, setRows] = useState<PairRow[]>([]);
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [workerBusy, setWorkerBusy] = useState(false);
  const [message, setMessage] = useState("");
  const { data, error, mutate } = useSWR<Status>("/auto-trader/status", () => apiGet<Status>("/auto-trader/status", { timeoutMs: 10000, retries: 0, cacheTtlMs: 0 }), PAIR_STATUS_POLL);
  const { data: worker, error: workerError, isValidating: checkingWorker, mutate: mutateWorker } = useSWR<PairWorkerStatus>("/auto-trader/pair-worker/status", () => apiGet<PairWorkerStatus>("/auto-trader/pair-worker/status", { timeoutMs: 10000, retries: 0, cacheTtlMs: 0 }), PAIR_STATUS_POLL);
  useEffect(() => {
    if (!data || dirty) return;
    const raw = data.pair_trading?.config || data.config?.pair_trading || {};
    const next = { ...DEFAULT, ...raw, pairs: raw.pairs || {} } as PairConfig;
    setDraft(next); setRows(asRows(next.pairs));
  }, [data, dirty]);
  function update<K extends keyof PairConfig>(key: K, value: PairConfig[K]) { setDraft((old) => ({ ...old, [key]: value })); setDirty(true); }
  function updateRow(index: number, patch: Partial<PairRow>) { setRows((old) => old.map((r, i) => i === index ? { ...r, ...patch } : r)); setDirty(true); }
  function addRow(sample = false) { setRows((old) => [...old, { id: `pair-${Date.now()}`, market: "us", long_symbol: sample ? "SOXL.US" : "", short_symbol: sample ? "SOXS.US" : "", enabled: true }]); setDirty(true); }
  async function controlWorker(action: "start" | "stop") {
    setWorkerBusy(true); setMessage("");
    try {
      await apiPost(`/auto-trader/pair-worker/${action}`, {}, { timeoutMs: 15000, retries: 0 });
      await mutateWorker();
      setMessage(action === "start" ? "ETF 配对后台任务已启动" : "ETF 配对后台任务已停止");
    } catch (e: any) { setMessage(e?.message || (action === "start" ? "启动失败" : "停止失败")); }
    finally { setWorkerBusy(false); }
  }
  async function save() {
    setSaving(true); setMessage("");
    const pairs = Object.fromEntries(rows.filter((r) => r.long_symbol.trim() && r.short_symbol.trim()).map((r, i) => [r.id || `pair-${i + 1}`, { market: r.market, long_symbol: r.long_symbol.trim().toUpperCase(), short_symbol: r.short_symbol.trim().toUpperCase(), enabled: r.enabled }]));
    try {
      await apiPost("/auto-trader/config", { pair_mode: draft.enabled, pair_trading: { ...draft, pairs } }, { timeoutMs: 20000, retries: 0 });
      setDirty(false); setMessage("配置已保存"); await mutate();
    } catch (e: any) { setMessage(e?.message || "保存失败"); }
    finally { setSaving(false); }
  }
  if (!entitlements.canUse("stock_auto_trading")) return <><AutoTradingTabs /><PageShell><FeatureLockedPanel feature="stock_auto_trading" plan={entitlements.plan} title="ETF 配对自动交易需要 Premium" /></PageShell></>;
  const workerRunning = Boolean(worker?.running);
  const pairEnabled = Boolean(data?.pair_trading?.enabled ?? data?.pair_trading?.config?.enabled);
  const savedPairs = data?.pair_trading?.config?.pairs ?? data?.config?.pair_trading?.pairs ?? {};
  const scan = worker?.last_scan_summary;
  return <><AutoTradingTabs /><PageShell className="space-y-4">
    <header className="panel flex flex-wrap items-start justify-between gap-4 p-5"><div><div className="mb-2 flex flex-wrap items-center gap-2"><h1 className="text-2xl font-semibold text-slate-100">ETF 配对交易</h1><span className={`rounded-full px-2.5 py-1 text-xs ${pairEnabled ? "bg-emerald-500/15 text-emerald-200" : "bg-slate-700 text-slate-300"}`}>{pairEnabled ? "已启用" : "未启用"}</span><span className="rounded-full bg-slate-800 px-2.5 py-1 text-xs text-slate-300">配对 Worker {workerRunning ? "运行中" : "已停止"}</span></div><p className="max-w-3xl text-sm text-slate-400">配置同一主题的多空 ETF，按盘中信号择一条腿开仓，支持评分开仓、独立止盈止损和收盘前强制平仓。</p></div><div className="flex flex-wrap gap-2"><a className="btn-secondary" href="#etf-pair-pool">查看配对池</a><button className="btn-secondary" onClick={() => { void mutate(); void mutateWorker(); }}>刷新状态</button><button className="btn-primary" disabled={saving} onClick={save}>{saving ? "保存中…" : "保存配置"}</button></div></header>
    <section className="panel grid gap-5 p-5 lg:grid-cols-2">
      <div className="space-y-3"><h2 className="text-lg font-semibold">分阶段执行与信号</h2><p className="text-xs leading-5 text-slate-400">默认影子模式只记录决策、不生成订单。按影子 → 模拟 → 人工确认 → 小额自动逐级验证；小额自动仍需账户自动执行及配对安全开关同时放行。</p>
        <label className="space-y-1"><span className="field-label">运行阶段</span><select className={inputClass} value={draft.execution_mode} onChange={(e) => update("execution_mode", e.target.value as PairConfig["execution_mode"])}><option value="shadow">影子（仅观察）</option><option value="paper">模拟（含滑点）</option><option value="manual">人工确认（待审批信号）</option><option value="small_auto">小额自动（受安全开关限制）</option></select></label>
        <label className="space-y-1"><span className="field-label">开仓策略</span><select className={inputClass} value={draft.entry_strategy} onChange={(e) => update("entry_strategy", e.target.value as PairConfig["entry_strategy"])}><option value="score_lead">分数领先</option><option value="trend_confirmed">趋势确认（至少连续两次）</option><option value="strong_lead">强领先（更高分差）</option><option value="soxx_15m_etf_5m_v1">双周期顺势突破（15 分钟 / 5 分钟）</option></select></label>
        <fieldset className="space-y-2">
          <legend className="field-label">策略 K 线周期</legend>
          <div className="flex flex-wrap gap-2">{(Object.keys(strategyPeriods) as (keyof typeof strategyPeriods)[]).map(period => (
            <button key={period} type="button" aria-pressed={draft.strategy_kline === period}
              className={draft.strategy_kline === period ? "btn-primary" : "btn-secondary"}
              onClick={() => update("strategy_kline", period)}>{strategyPeriods[period]}</button>
          ))}</div>
          <p className="text-xs text-slate-400">{draft.entry_strategy === "soxx_15m_etf_5m_v1" ? "双周期顺势突破支持 SOXL / SOXS（SOXX 定方向）与 TQQQ / SQQQ（QQQ 定方向），其他配对不会按此策略开仓。入场固定使用指数 15 分钟定方向、所选 ETF 的 5 分钟收盘突破，不使用回测最低分、分差或此处所选周期。平仓仍按原设置。" : "保存配置后，下一轮配对扫描将用所选周期回测两条腿并判断入场信号。"}</p>
        </fieldset>
        <label className="space-y-1"><span className="field-label">出场策略</span><select className={inputClass} value={draft.exit_strategy} onChange={(e) => update("exit_strategy", e.target.value as PairConfig["exit_strategy"])}><option value="risk_or_reversal">风险规则或反向信号</option><option value="risk_only">仅止损/止盈/时间/收盘规则</option><option value="signal_reversal">信号反转出场</option></select></label>
      </div><div className="grid content-start gap-3 sm:grid-cols-2"><Field label="单笔最大名义金额（美元）" value={draft.max_position_value} min={0} step="100" onChange={(v) => update("max_position_value", Number(v))} /><Field label="单日最大已实现亏损（美元）" value={draft.max_daily_loss} min={0} step="10" onChange={(v) => update("max_daily_loss", Number(v))} /><Field label="模拟不利滑点（基点）" value={draft.paper_slippage_bps} min={0} step="1" onChange={(v) => update("paper_slippage_bps", Number(v))} /><div className="rounded-lg border border-slate-700 p-3 text-xs leading-5 text-slate-400">成交模拟以买入 ask / 卖出 bid 加不利滑点估算。当前模型不代替真实盘口深度、部分成交与券商回报验证。</div></div>
    </section>
    {message && <div className="panel px-4 py-3 text-sm text-cyan-200">{message}</div>}{error && <div className="panel px-4 py-3 text-sm text-amber-200">无法读取自动交易状态，请确认本地服务已启动。</div>}
    <div className="grid gap-4 xl:grid-cols-[minmax(0,1.35fr)_minmax(300px,0.65fr)]"><div className="space-y-4">
      <section className="panel space-y-4 p-5"><h2 className="text-lg font-semibold">运行与时段</h2><p className="text-sm text-slate-400">以下三个时间均按配对所在市场计算：美股用美东时间（自动切换夏令时），港股用香港时间，A 股用北京时间。</p><div className="flex flex-wrap gap-x-6 gap-y-3"><Toggle label="启用 ETF 配对策略" checked={draft.enabled} onChange={(v) => update("enabled", v)} /><Toggle label="单腿持仓（不同时持有多空腿）" checked={draft.one_leg_only} onChange={(v) => update("one_leg_only", v)} /><Toggle label="后端重启后恢复上次运行的配对 Worker" checked={draft.resume_after_restart} onChange={(v) => update("resume_after_restart", v)} /><Toggle label="券商托管硬止损（长桥美股，仅常规时段）" checked={draft.broker_stop_enabled === true} onChange={(v) => update("broker_stop_enabled", v)} /><Toggle label="禁止隔夜持仓" checked={draft.no_overnight} onChange={(v) => update("no_overnight", v)} /></div><p className="text-sm text-slate-400">托管止损默认关闭。启用并保存后，小额实盘 Worker 可为已核实的自有持仓挂触价市价卖单。仅在券商确认后生效；盘前、盘后及夜盘不触发，不保证成交价。关闭开关不会撤销已有止损单。</p><div className="grid gap-3 sm:grid-cols-3"><Field label="允许开仓" type="time" value={draft.session_start} onChange={(v) => update("session_start", String(v))} /><Field label="停止新开仓" type="time" value={draft.stop_new_entries} onChange={(v) => update("stop_new_entries", String(v))} /><Field label="强制平仓时间" type="time" value={draft.force_flat} onChange={(v) => update("force_flat", String(v))} /></div></section>
      <section className="panel space-y-4 p-5"><h2 className="text-lg font-semibold">信号与执行参数</h2><div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3"><Field label="最低入场评分（0–1）" value={draft.min_score} min={0} step="0.01" onChange={(v) => update("min_score", Number(v))} /><Field label="多空评分差" value={draft.min_score_gap} min={0} step="0.01" onChange={(v) => update("min_score_gap", Number(v))} /><Field label="中性区间" value={draft.neutral_band} min={0} step="0.01" onChange={(v) => update("neutral_band", Number(v))} /><Field label="确认 K 线数" value={draft.confirmation_bars} min={1} step="1" onChange={(v) => update("confirmation_bars", Number(v))} /><Field label="冷却时间（分钟）" value={draft.cooldown_minutes} min={0} step="1" onChange={(v) => update("cooldown_minutes", Number(v))} /><Field label="每日最多交易次数" value={draft.max_trades_per_day} min={1} step="1" onChange={(v) => update("max_trades_per_day", Number(v))} /><Field label="最大点差（bps）" value={draft.max_spread_bps} min={0} step="1" onChange={(v) => update("max_spread_bps", Number(v))} /><Field label="最大报价延迟（秒）" value={draft.max_quote_age_seconds} min={0} step="0.1" onChange={(v) => update("max_quote_age_seconds", Number(v))} /></div></section>
      <section className="panel space-y-4 p-5"><h2 className="text-lg font-semibold">平仓与风险规则</h2><p className="text-xs text-slate-400">硬止损、止盈、最长持仓时间和收盘强平用于保护仓位。</p><div className="grid gap-3 sm:grid-cols-3"><Field label="硬止损（%）" value={draft.hard_stop_pct} min={0} step="0.1" onChange={(v) => update("hard_stop_pct", Number(v))} /><Field label="止盈（%）" value={draft.take_profit_pct} min={0} step="0.1" onChange={(v) => update("take_profit_pct", Number(v))} /><Field label="最长持仓（分钟）" value={draft.time_stop_minutes} min={1} step="1" onChange={(v) => update("time_stop_minutes", Number(v))} /></div></section>
    </div><aside className="space-y-4">
      <section className="panel space-y-3 p-5"><h2 className="text-lg font-semibold">实时状态</h2><div className="grid grid-cols-2 gap-2 text-sm"><div className="rounded-lg bg-slate-800/70 p-3"><div className="text-slate-400">策略引擎</div><div className="mt-1">{pairEnabled ? "已启用" : "未启用"}</div></div><div className="rounded-lg bg-slate-800/70 p-3"><div className="text-slate-400">独立后台任务</div><div className="mt-1">{workerRunning ? "运行中" : "已停止"}</div></div><div className="rounded-lg bg-slate-800/70 p-3"><div className="text-slate-400">执行阶段</div><div className="mt-1">{modeLabel(data?.pair_trading?.config?.execution_mode ?? data?.config?.pair_trading?.execution_mode)}</div></div><div className="rounded-lg bg-slate-800/70 p-3"><div className="text-slate-400">活动配对</div><div className="mt-1">{Object.values(savedPairs as PairConfig["pairs"]).filter(pair => pair.enabled !== false).length}</div></div></div><div className="flex gap-2"><button className="btn-primary" disabled={workerBusy || workerRunning || !pairEnabled} onClick={() => void controlWorker("start")}>{workerBusy && !workerRunning ? "启动中…" : "启动配对 Worker"}</button><button className="btn-secondary" disabled={workerBusy || !workerRunning} onClick={() => void controlWorker("stop")}>{workerBusy && workerRunning ? "停止中…" : "停止 Worker"}</button></div>{worker?.last_error ? <p className="text-sm text-rose-300">Worker 错误：{reasonLabel(worker.last_error)}</p> : null}<p className="text-xs text-slate-500">扫描间隔：{worker?.scan_interval_seconds ?? 15} 秒；市场：{(worker?.markets || []).map(marketLabel).join(", ") || "—"}</p><div className="rounded-lg border border-amber-400/20 bg-amber-500/5 p-3 text-xs leading-5 text-amber-100">小额自动必须同时满足 auto_execute 与“配对实盘安全开关”。影子/模拟/人工模式不会自行提交实盘订单。</div></section>
      <PairPositions pairs={savedPairs} scan={workerError || error ? undefined : scan} />
      <PairOrderReview decisions={workerError || error ? undefined : scan?.decision_log} onResolved={() => void mutateWorker().catch(() => {})} />
      <section className="panel space-y-3 p-5">
        <div className="flex items-center justify-between gap-2"><h2 className="text-lg font-semibold">最近配对扫描</h2><button className="btn-secondary" disabled={checkingWorker} onClick={() => void mutateWorker().catch(() => {})}>{checkingWorker ? "读取中…" : "刷新状态"}</button></div>
        {workerError && <p role="alert" className="text-sm text-amber-300">无法读取配对 Worker 状态。{scan ? "下方为上次读取的结果。" : "请检查本地后端连接或登录状态，然后刷新状态。"}</p>}
        {worker?.last_error && <p className="break-words text-sm text-amber-300">最近任务提示：{reasonLabel(worker.last_error)}</p>}
        {!workerError && worker?.scan_progress && <ActiveScan progress={worker.scan_progress} />}
        {scan && worker?.scan_progress && <p className="text-xs text-slate-400">上次完成的扫描</p>}
        {scan ? <ScanSummary scan={scan} returnedAt={worker?.last_scan_at} pairs={savedPairs} /> : !workerError && !worker?.scan_progress && !worker?.last_error && <p className="text-sm text-slate-400">{!worker ? "正在读取配对 Worker 状态…" : workerRunning ? "Worker 已启动，等待本次启动后的首轮结果。" : "Worker 已停止，本次没有配对扫描记录。"}</p>}
        <p className="text-xs text-slate-500">仅显示配对 Worker 的记录。每轮结束后等待 {worker?.scan_interval_seconds ?? 15} 秒再开始下一轮；刷新状态不会触发扫描或下单。</p>
      </section>
      <section className="panel space-y-2 p-5"><h2 className="text-lg font-semibold">运行逻辑</h2><ul className="list-disc space-y-1 pl-5 text-sm leading-6 text-slate-400"><li>每个配对最多持有一条腿，反向前先平仓。</li><li>评分、确认 K 线、点差和报价时效过滤开仓。</li><li>止损、止盈、最长持仓或强平时间触发退出。</li><li>由独立 ETF 配对后台任务按配置市场周期扫描；启动前请先保存已启用的配对池。</li></ul></section>
    </aside></div>
    <section id="etf-pair-pool" aria-labelledby="pair-pool-heading" className="panel min-w-0 scroll-mt-40 space-y-4 p-4 sm:p-5">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <h2 id="pair-pool-heading" className="text-lg font-semibold">ETF 配对池 <span className="text-sm font-normal text-slate-400">{rows.length} 组</span></h2>
        <div className="flex flex-wrap gap-2">
          <button type="button" className="btn-secondary" onClick={() => addRow(true)}>添加 SOXL / SOXS 示例</button>
          <button type="button" className="btn-secondary" onClick={() => addRow()}>添加配对</button>
        </div>
      </header>
      {rows.length === 0 ? (
        <div className="rounded-lg border border-dashed border-slate-700 p-5 text-sm text-slate-400">配对池为空，添加一组多空 ETF 后再启用策略。</div>
      ) : (
        <div className="grid grid-cols-[repeat(auto-fit,minmax(min(100%,25rem),1fr))] items-start gap-4">
          {rows.map((row, index) => (
            <article key={row.id} className="@container min-w-0 space-y-4 rounded-xl border border-slate-700/70 bg-slate-950/40 p-4">
              <header className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-700/70 pb-3">
                <h3 className="min-w-0 break-words text-base font-semibold text-slate-100">
                  {row.long_symbol || row.short_symbol ? `${row.long_symbol || '—'} / ${row.short_symbol || '—'}` : '新配对'}
                </h3>
                <Toggle label="启用" checked={row.enabled} onChange={(enabled) => updateRow(index, { enabled })} />
              </header>
              <div className="flex flex-wrap items-end justify-between gap-2">
                <label className="space-y-1"><span className="field-label">市场</span>
                  <select className={inputClass} value={row.market} onChange={(e) => updateRow(index, { market: e.target.value as Market })}>
                    <option value="us">美国</option><option value="hk">香港</option><option value="cn">中国</option>
                  </select>
                </label>
                <button type="button" className="btn-secondary text-rose-200" onClick={() => {
                  setRows((old) => old.filter((pair) => pair.id !== row.id));
                  setDirty(true);
                }}>删除配对</button>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <Field label="做多 ETF" type="text" value={row.long_symbol} onChange={(v) => updateRow(index, { long_symbol: String(v) })} />
                <Field label="做空 ETF" type="text" value={row.short_symbol} onChange={(v) => updateRow(index, { short_symbol: String(v) })} />
              </div>
              <PairMarketPanel market={row.market} longSymbol={row.long_symbol} shortSymbol={row.short_symbol} />
              <PairResearch key={JSON.stringify([row.market, row.long_symbol, row.short_symbol])} market={row.market} long_symbol={row.long_symbol} short_symbol={row.short_symbol} />
            </article>
          ))}
        </div>
      )}
    </section>
  </PageShell></>;
}
