"use client";

import { useEffect, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";
import type { FactorMarket } from "./factor-lab-types";

type Policy = { enabled: boolean; strategy_id: string; capital: number; max_order_notional: number; max_batch_notional: number; max_position_weight: number; fee_reserve_bps: number; broker_identity?: string };
type Batch = { batch_id: string; preview_hash: string; status: string; account_id: string; strategy_id: string; expires_at: string;
  plan: { blocks: string[]; currency: string; gross_notional: number; available_cash: number; required_cash: number;
    rows: Array<{symbol: string; requested_target_quantity: number; target_quantity: number; owned_quantity: number; broker_quantity: number; delta: number; limit_price: number; notional: number}> } };
type LiveOrder = { order_key: string; order_id?: string; symbol: string; side: string; quantity: number; price: number; status: string; accounted_fill: number; reconcile_error?: string };
type State = { policy: Partial<Policy>; paused: boolean; owned: Record<string, number>; batches: Batch[]; orders: LiveOrder[] };
type Account = { account_id: string; broker_provider: string; status: string };
type RebindVerification = { checked_at: string; open_order_count: number; strategy_positions: Record<string, number>; unmanaged_positions: Record<string, number>; identity_before_prefixes: string[]; identity_after_prefix: string; affected_markets: string[]; proof_note: string; position_comparison: Array<{symbol: string; strategy_quantity: number; broker_quantity: number; matches: boolean}> };
const API = "/auto-trader/research/factor-lab/live";
const defaults: Policy = { enabled: false, strategy_id: "", capital: 10000, max_order_notional: 5000, max_batch_notional: 10000, max_position_weight: .6, fee_reserve_bps: 100 };
const labels: Record<string, string> = {
  live_disabled: "实盘提交未启用", live_paused: "已紧急暂停新提交", outside_market_session: "当前不在正常交易时段",
  account_has_open_orders: "账户存在未完成委托，请先处理并刷新", unresolved_strategy_orders: "策略存在未结委托或结果不明，请先刷新委托状态",
  unmanaged_or_changed_position: "同名持仓不属于本策略，或券商持仓与归属记录不一致", below_one_lot: "分配金额不足一手",
  sell_quantity_unavailable: "可卖数量不足", position_weight_limit: "超过单标的权重上限", order_notional_limit: "超过单笔金额上限",
  batch_notional_limit: "超过整批买卖总额上限", insufficient_cash_with_fee_reserve: "同币种现金不足（含费用预留，不计未成交卖款）",
  live_preview_expired: "预览已超过 60 秒，请重新预览", live_account_changed_refresh_preview: "账户持仓或委托发生变化，请重新预览",
  live_price_or_lot_changed_refresh_preview: "行情变化超过 0.5% 或每手变化，请重新预览", live_policy_changed_or_paused: "额度设置已变化或提交已暂停，请重新预览",
  live_strategy_not_bound: "请先保存当前策略与账户的绑定设置", live_account_credentials_changed: "账户凭据已变化，需核查原账户归属后处理",
  live_rebind_requires_existing_binding: "没有可重新绑定的既有实盘账户记录", live_rebind_unresolved_strategy_orders: "策略账本存在未结或结果不明的委托，必须先查单",
  live_rebind_open_orders: "券商账户存在未完成委托，不能重新绑定", live_rebind_position_mismatch: "策略归属持仓与券商实际持仓不一致，不能重新绑定",
  live_rebind_credentials_changed_during_audit: "核验期间账户凭据再次变化，请重新登录后再试", live_rebind_binding_inconsistent: "不同市场保存的旧账户绑定不一致，需要人工核查",
  live_rebind_recovery_required: "上次重新绑定未完整写入，需使用 L3 重新核验后恢复",
  strategy_binding_has_positions_or_orders: "原策略还有持仓或未结委托，不能切换绑定", live_gateway_route_unsupported: "本期只支持长桥直连，网关路径未开放",
  live_market_or_broker_unsupported: "本期实盘仅支持长桥美股、港股", global_kill_switch: "全局实盘停止开关已开启",
  global_dry_run_enabled: "全局模拟开关开启，不能当作实盘提交", existing_trade_risk_blocked: "已有交易风控拦截",
  order_not_found_outcome_unknown: "尚未查到订单，结果不明，禁止重发", cancel_outcome_unknown_refresh_status: "撤单回执不明，请刷新确认",
};
function explain(value: string) { const key = Object.keys(labels).find(item => value.includes(item)); return key ? `${labels[key]}（${value}）` : value; }
const stateLabel = (value: string) => ({preview: "待逐批确认", blocked: "已拦截", submitting: "提交中／需查单", submitted: "已委托，等待成交", unknown: "提交结果不明，禁止重发", filled: "全部成交", closed_with_shortfall: "委托已结束，目标未完全落实", no_change: "无需交易", stopped: "已中止剩余提交", new: "已报", partialfilled: "部分成交", canceled: "已撤销", rejected: "已拒绝", expired: "已过期", cancel_pending: "撤单待确认" } as Record<string, string>)[value] || value;

export function FactorLivePanel({ market, strategyId, signal, disabled, onBusyChange }: {
  market: FactorMarket; strategyId: string; signal?: {snapshot_id: string; artifact_hash: string} | null;
  disabled: boolean; onBusyChange: (busy: boolean) => void;
}) {
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [accountId, setAccountId] = useState("");
  const [state, setState] = useState<State | null>(null);
  const [policy, setPolicy] = useState(defaults);
  const [batch, setBatch] = useState<Batch | null>(null);
  const [token, setToken] = useState("");
  const [typedBatch, setTypedBatch] = useState("");
  const [reviewed, setReviewed] = useState(false);
  const [rebindVerification, setRebindVerification] = useState<RebindVerification | null>(null);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const active = useRef(true);
  useEffect(() => {
    active.current = true;
    localAgentGet<{accounts: Account[]}>(`${API}/accounts`, {retries: 0, cacheTtlMs: 0})
      .then(result => { if (active.current) setAccounts(result.accounts || []); })
      .catch(err => { if (active.current) setError(String(err)); });
    return () => { active.current = false; };
  }, []);
  useEffect(() => {
    let cancelled = false;
    setState(null); setBatch(null); setToken(""); setReviewed(false); setTypedBatch(""); setRebindVerification(null); setError("");
    setPolicy({...defaults, strategy_id: strategyId});
    if (!accountId) return;
    setLoading(true);
    localAgentPost<State>(`${API}/status`, {account_id: accountId, market}, {retries: 0})
      .then(result => { if (!cancelled) { setState(result); setPolicy({...defaults, ...result.policy}); } })
      .catch(err => { if (!cancelled) setError(String(err)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [accountId, market, strategyId]);
  const blocked = disabled || busy || loading;
  const editPolicy = (patch: Partial<Policy>) => {
    setPolicy(current => ({...current, ...patch})); setBatch(null); setReviewed(false); setTypedBatch("");
  };
  const supported = market !== "cn" && accounts.find(row => row.account_id === accountId)?.broker_provider === "longbridge";
  const act = async (action: "configure" | "preview" | "confirm" | "refresh" | "cancel" | "rebind", orderKey?: string) => {
    if (!accountId || blocked) return;
    if (action === "confirm" && (!batch || !reviewed || typedBatch !== batch.batch_id || !token)) return;
    setBusy(true); onBusyChange(true); setError(""); setMessage("");
    const source = {account_id: accountId, market};
    const payload = action === "configure" ? {...source, ...policy, strategy_id: strategyId, confirmation_token: token}
      : action === "preview" ? {...source, strategy_id: strategyId, ...signal}
      : action === "confirm" ? {...source, batch_id: batch!.batch_id, preview_hash: batch!.preview_hash, confirmation: "SUBMIT_LIVE_FACTOR_BATCH", confirmation_token: token}
      : action === "cancel" ? {...source, order_key: orderKey, confirmation: "CANCEL_LIVE_FACTOR_ORDER", confirmation_token: token}
      : action === "rebind" ? {...source, confirmation: "REBIND_LIVE_FACTOR_CREDENTIALS", confirmation_token: token} : source;
    try {
      const result = await localAgentPost<{batch?: Batch; duplicate?: boolean; verification?: RebindVerification}>(`${API}/${action}`, payload, {retries: 0, timeoutMs: 120000});
      if (!active.current) return;
      if (result.batch) setBatch(result.batch);
      else if (action === "configure") setBatch(null);
      if (action === "rebind") { setBatch(null); setRebindVerification(result.verification || null); }
      setReviewed(false); setTypedBatch("");
      if (action === "confirm" || action === "cancel" || action === "rebind") setToken("");
      const next = await localAgentPost<State>(`${API}/status`, source, {retries: 0});
      if (!active.current) return;
      setState(next);
      if (action === "rebind") setPolicy({...defaults, ...next.policy});
      setMessage(action === "configure" ? "账户绑定与额度已保存；每次提交仍需逐批确认。" : action === "preview" ? "预览已生成，尚未提交真实订单。" : action === "refresh" ? "已按券商回报更新；结果不明的订单不会自动重发。" : action === "cancel" ? "已请求撤单，请刷新委托状态确认。" : action === "rebind" ? result.duplicate ? "当前凭据已是已绑定凭据；未修改提交设置。" : "凭据核验通过，已更新本地绑定；实盘提交已关闭，请重新核对额度后再用 L3 开启。" : `批次状态：${stateLabel(result.batch?.status || "unknown")}。请刷新委托状态确认成交。`);
    } catch (err) {
      if (active.current) setError(explain(err instanceof Error ? err.message : String(err)) + (action === "confirm" ? " 提交请求失败不代表未下单，请先刷新委托状态，勿重复创建批次。" : ""));
    } finally { if (active.current) { setBusy(false); onBusyChange(false); } }
  };
  const pause = async () => {
    try {
      await localAgentPost(`${API}/pause`, {account_id: accountId, market}, {retries: 0});
      if (active.current) { setBatch(null); setState(current => current ? {...current, paused: true} : current); setMessage("已暂停新提交；已报委托不会自动撤销，请逐笔撤单并刷新状态。"); }
    } catch (err) { if (active.current) setError(String(err)); }
  };
  return <section className="mt-5 min-w-0 border-t border-slate-700 pt-4" aria-label="因子实盘人工确认">
    <div className="flex flex-wrap items-center justify-between gap-3"><h3 className="text-base font-semibold">实盘订单 · 人工确认</h3>
      <button type="button" className="btn-secondary min-h-11 text-amber-200" disabled={!accountId} onClick={() => void pause()}>紧急暂停新提交</button></div>
    <p className="mt-2 text-xs leading-relaxed text-slate-400">仅管理本链路成交形成的仓位，不接管同名手动持仓。使用同币种现金、当日限价单；未成交卖款不用于新买单。预览有效 60 秒，确认时重新检查账户和行情。Paper 的发布与消费不会提交这里的订单。</p>
    {market === "cn" ? <p className="mt-2 text-xs text-amber-200">本期实盘通道仅开放长桥美股、港股；A 股继续使用研究和 Paper。</p> : null}
    <div className="mt-3 grid gap-3 sm:grid-cols-2">
      <label className="text-xs text-slate-400">实盘账户<select aria-label="实盘账户" className="input-base mt-1 min-h-11 w-full" value={accountId} disabled={blocked} onChange={e => setAccountId(e.target.value)}><option value="">请选择账户（不会使用默认账户）</option>{accounts.map(row => <option key={row.account_id} value={row.account_id}>{row.account_id} · {row.broker_provider}</option>)}</select></label>
      <label className="text-xs text-slate-400">L3 确认口令<input type="password" autoComplete="off" className="input-base mt-1 min-h-11 w-full" value={token} disabled={blocked} onChange={e => setToken(e.target.value)} placeholder="仅本次页面内存保存" /></label>
      {([['capital','策略资金额度'],['max_order_notional','单笔金额上限'],['max_batch_notional','整批买卖总额上限'],['max_position_weight','单标的权重上限（0–1）'],['fee_reserve_bps','买入费用预留 / bps']] as const).map(([key,label]) => <label className="text-xs text-slate-400" key={key}>{label}<input type="number" step={key === "max_position_weight" ? .05 : 1} className="input-base mt-1 min-h-11 w-full" disabled={blocked} value={policy[key]} onChange={e => editPolicy({[key]: Number(e.target.value)})} /></label>)}
      <label className="flex min-h-11 items-center gap-2 text-xs"><input type="checkbox" checked={policy.enabled} disabled={blocked || !supported} onChange={e => editPolicy({enabled: e.target.checked})} />允许当前账户逐批人工提交实盘</label>
    </div>
    <p className="mt-2 text-xs text-slate-500">金额单位：{market === "hk" ? "HKD" : market === "us" ? "USD" : "CNY"}；额度修改保存后生效。预览和提交均使用已保存的设置。</p>
    <p className="mt-2 break-words text-xs text-slate-400">当前版本：{strategyId || "未选择"} · 已绑定版本：{state?.policy.strategy_id || "尚未绑定"} · 运行状态：{state?.paused ? "已紧急暂停" : state?.policy.enabled ? "允许人工确认" : "提交关闭"}</p>
    <div className="mt-3 flex flex-wrap gap-2">
      <button type="button" className="btn-secondary min-h-11" disabled={blocked || !supported || !strategyId || policy.enabled && !token} onClick={() => void act("configure")}>保存实盘绑定与额度</button>
      <button type="button" className="btn-secondary min-h-11" disabled={blocked || !supported || !signal || !strategyId} onClick={() => void act("preview")}>生成实盘订单预览</button>
      <button type="button" className="btn-secondary min-h-11" disabled={blocked || !supported} onClick={() => void act("refresh")}>刷新实盘委托状态</button>
    </div>
    {state?.policy.broker_identity ? <div className="mt-3 rounded-md border border-amber-400/30 p-3 text-xs leading-relaxed text-slate-300">
      <p>若重新登录、刷新授权后出现“账户凭据已变化”，可在核对长桥实际账户归属后重新绑定。操作会读取全账户未结委托，并逐标的核对本策略归属仓位；不会提交、撤销或接管手动持仓。</p>
      <p className="mt-2 text-amber-100">若本策略目前没有存量仓位，系统只能核对当前本地账户和券商状态，无法仅凭公开接口证明新旧授权一定属于同一券商子账户，请人工确认。</p>
      <button type="button" className="btn-secondary mt-3 min-h-11" disabled={blocked || !supported || !token} onClick={() => void act("rebind")}>核验凭据并重新绑定</button>
    </div> : null}
    {rebindVerification ? <div className="mt-3 rounded-md border border-teal-400/30 p-3 text-xs leading-relaxed text-slate-300">
      <p>凭据核验：{new Date(rebindVerification.checked_at).toLocaleString("zh-CN")} · 账户未结委托 {rebindVerification.open_order_count} · 已更新市场 {rebindVerification.affected_markets.join("、").toUpperCase() || "--"}</p>
      <p className="mt-1">原绑定指纹前缀：{rebindVerification.identity_before_prefixes.join("、") || "--"} · 当前：{rebindVerification.identity_after_prefix}</p>
      <p className="mt-1">已核对策略仓位 {rebindVerification.position_comparison.length} 个；未管理手动持仓 {Object.keys(rebindVerification.unmanaged_positions).length} 个，不会写入策略账本。</p>
      {rebindVerification.position_comparison.length ? <div className="table-shell mt-2"><table className="w-full min-w-[460px] text-left"><thead className="table-head"><tr><th className="px-3 py-2">策略标的</th><th className="px-3 py-2">策略数量</th><th className="px-3 py-2">券商数量</th><th className="px-3 py-2">结果</th></tr></thead><tbody>{rebindVerification.position_comparison.map(row => <tr key={row.symbol}><td className="px-3 py-2">{row.symbol}</td><td className="px-3 py-2">{row.strategy_quantity}</td><td className="px-3 py-2">{row.broker_quantity}</td><td className="px-3 py-2">{row.matches ? "一致" : "不一致"}</td></tr>)}</tbody></table></div> : null}
    </div> : null}
    {batch ? <div className="mt-4 space-y-2 text-xs">
      <p className="break-words">批次 {batch.batch_id} · 账户 {batch.account_id} · {stateLabel(batch.status)} · 截止 {new Date(batch.expires_at).toLocaleTimeString("zh-CN")}</p>
      <p>可用现金 {batch.plan.available_cash.toLocaleString()} {batch.plan.currency} · 买入及费用预留 {batch.plan.required_cash.toLocaleString()} · 买卖总额 {batch.plan.gross_notional.toLocaleString()}</p>
      {batch.plan.blocks.map(reason => <p role="alert" key={reason} className="text-amber-200 break-words">{explain(reason)}</p>)}
      <div className="table-shell"><table className="w-full min-w-[780px] text-left"><thead className="table-head"><tr>{["标的","原始目标","整手目标","策略持仓","券商持仓","买卖差额","限价","金额"].map(label => <th key={label} className="px-3 py-2">{label}</th>)}</tr></thead><tbody>{batch.plan.rows.map(row => <tr key={row.symbol}><td className="px-3 py-2">{row.symbol}</td>{[row.requested_target_quantity,row.target_quantity,row.owned_quantity,row.broker_quantity,row.delta,row.limit_price,row.notional].map((value,index) => <td key={index} className="px-3 py-2">{value}</td>)}</tr>)}</tbody></table></div>
      <p className="text-slate-400">买卖差额为正表示买入，为负表示卖出；未列出的手动持仓不受管理。</p>
      {batch.status === "preview" && !batch.plan.blocks.length ? <div className="rounded-md border border-amber-400/30 p-3 space-y-3">
        <label className="flex items-start gap-2"><input type="checkbox" checked={reviewed} disabled={blocked} onChange={e => setReviewed(e.target.checked)} />我已核对账户、标的、买卖方向、数量和限价；下一步将提交真实订单。</label>
        <label className="block">输入上方批次 ID 确认<input className="input-base mt-1 min-h-11 w-full" value={typedBatch} disabled={blocked} onChange={e => setTypedBatch(e.target.value)} /></label>
        <button type="button" className="btn-primary min-h-11" disabled={blocked || !reviewed || typedBatch !== batch.batch_id || !token || state?.paused} onClick={() => void act("confirm")}>确认提交本批实盘限价单</button>
      </div> : null}
    </div> : null}
    {!!state?.orders.length && <div className="table-shell mt-4"><table className="w-full min-w-[800px] text-left text-xs"><thead className="table-head"><tr>{["标的","方向 / 数量","已成交","状态","券商订单号","操作"].map(label => <th className="px-3 py-2" key={label}>{label}</th>)}</tr></thead><tbody>{state.orders.slice(-50).reverse().map(row => <tr key={row.order_key}><td className="px-3 py-2">{row.symbol}</td><td className="px-3 py-2">{row.side === "buy" ? "买入" : "卖出"} / {row.quantity}</td><td className="px-3 py-2">{row.accounted_fill}</td><td className="px-3 py-2">{stateLabel(row.status)}{row.reconcile_error ? ` · ${explain(row.reconcile_error)}` : ""}</td><td className="px-3 py-2">{row.order_id || "待查单"}</td><td className="px-3 py-2">{row.order_id && !["filled","canceled","expired","rejected","partialwithdrawal","cancel_pending"].includes(row.status) ? <button type="button" className="btn-secondary min-h-11" disabled={blocked || !token} onClick={() => void act("cancel", row.order_key)}>撤销此实盘委托</button> : "--"}</td></tr>)}</tbody></table></div>}
    {state?.batches.length ? <details className="mt-3 text-xs text-slate-400"><summary>最近实盘批次（重启后保留）</summary>{state.batches.map(row => <p className="mt-2 break-words" key={row.batch_id}>{row.batch_id} · {stateLabel(row.status)}</p>)}</details> : null}
    {error ? <p role="alert" className="mt-3 break-words text-xs text-amber-200">{error}</p> : null}
    {message ? <p role="status" className="mt-3 break-words text-xs text-teal-200">{message}</p> : null}
  </section>;
}
