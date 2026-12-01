"use client";

import { useCallback, useEffect, useState } from "react";
import { RefreshCw, Save, ShieldCheck, X } from "lucide-react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";

type Combo = {
  id: string; state: string; short_symbol: string; protection_symbol: string;
  entry_filled: number; exit_filled: number; entry_terminal: boolean; exit_terminal: boolean;
  entry_order_id?: string; exit_order_id?: string; exit_request_id?: string;
  net_credit: number; max_risk_usd: number; net_pnl?: number; reconciliation?: string;
  release_id: string; config_hash: string;
};
type Readiness = {
  verified_by: string; expires_at: string; broker_evidence: string;
  margin_reservation_usd: number; verified_rights: string[];
};
const STATES: Record<string, string> = {
  submitting: "开仓提交待核实", submission_unknown: "开仓结果待核实", entry_pending: "开仓待成交",
  entry_partial: "部分开仓成交", open: "持有组合", exit_submitting: "平仓提交待核实",
  exit_submission_unknown: "平仓结果待核实", exit_pending: "平仓待成交", cancel_requested: "等待撤单确认",
  broker_leg_mapping_unconfirmed: "券商腿方向不一致", closed: "已整组平仓", cancelled: "已撤单", rejected: "被拒绝", dry_run: "模拟委托",
};

export function CreditSpreadPanel({ accountId, confirmationToken }: { accountId: string; confirmationToken: string | null }) {
  const [rows, setRows] = useState<Combo[]>([]);
  const [evidence, setEvidence] = useState<Readiness | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [editing, setEditing] = useState(false);
  const [proof, setProof] = useState("");
  const [reserve, setReserve] = useState(300);
  const [rights, setRights] = useState<string[]>([]);
  const [confirmed, setConfirmed] = useState(false);
  const [recover, setRecover] = useState<Record<string, string>>({});
  const refresh = useCallback(async (brokerRead = false) => {
    setBusy(true); setError("");
    try {
      const query = `account_id=${encodeURIComponent(accountId)}`;
      const [positions, readiness] = await Promise.all([
        localAgentGet<{ combos: Combo[] }>(`/options/credit-spreads?${query}&refresh=${brokerRead}`, { cacheTtlMs: 0, retries: 0 }),
        localAgentGet<{ readiness: Readiness | null }>(`/options/credit-spread-readiness?${query}`, { cacheTtlMs: 0, retries: 0 }),
      ]);
      setRows(positions.combos); setEvidence(readiness.readiness);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  }, [accountId]);
  useEffect(() => { void refresh(); }, [refresh]);
  async function command(row: Combo, action: "close" | "cancel" | "recover") {
    if (!confirmationToken) { setError("请先填写执行配置中的 L3 确认令牌。"); return; }
    if (action === "close" && !window.confirm(`确认整组平仓 ${row.short_symbol} / ${row.protection_symbol}？`)) return;
    setBusy(true); setError("");
    try {
      await localAgentPost("/options/credit-spread", {
        action, account_id: accountId, combo_id: row.id, confirmation_token: confirmationToken,
        ...(action === "recover" ? { broker_order_id: recover[row.id], closing: Boolean(row.exit_request_id && !row.exit_order_id && row.exit_terminal === false) } : {}),
      }, { retries: 0 });
      await refresh(true);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  }
  async function saveEvidence() {
    if (!confirmationToken) { setError("请先填写执行配置中的 L3 确认令牌。"); return; }
    setBusy(true); setError("");
    try {
      await localAgentPost("/options/credit-spread-readiness", {
        account_id: accountId, confirmation_token: confirmationToken, broker_evidence: proof,
        permission_confirmed: confirmed, native_leg_directions_confirmed: confirmed,
        verified_rights: rights, margin_reservation_usd: reserve,
        expires_at: new Date(Date.now() + 24 * 3600 * 1000).toISOString(),
      }, { retries: 0 });
      setEditing(false); await refresh();
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setBusy(false); }
  }
  return <section className="space-y-3 border-t border-slate-700 py-4">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h3 className="text-base font-semibold">原生信用价差组合</h3>
      <div className="flex gap-2">
        <button type="button" className="btn-secondary text-xs" disabled={busy} onClick={() => void refresh(true)}><RefreshCw size={14} />券商核对</button>
        <button type="button" className="btn-secondary text-xs" onClick={() => setEditing(!editing)}><ShieldCheck size={14} />账户资格</button>
      </div>
    </div>
    <div className="text-xs text-slate-400">账户：{accountId} · {evidence && Date.parse(evidence.expires_at) > Date.now() ? `已记录券商证据，有效至 ${new Date(evidence.expires_at).toLocaleString()}` : "账户资格待核实"}</div>
    {error && <p role="alert" className="break-words text-sm text-rose-300">{error}</p>}
    {editing && <div className="grid gap-3 border-y border-slate-700 py-3 sm:grid-cols-2">
      <label className="space-y-1 text-sm">券商权限、腿方向和保证金证据<textarea className="input-base w-full" value={proof} onChange={e => setProof(e.target.value)} placeholder="券商工单号、确认内容及凭据位置" /></label>
      <label className="space-y-1 text-sm">券商确认的资金预留（USD）<input type="number" min={1} className="input-base w-full" value={reserve} onChange={e => setReserve(Number(e.target.value))} /></label>
      <div className="flex flex-wrap gap-4 text-sm">{["call", "put"].map(right => <label key={right} className="flex items-center gap-2"><input type="checkbox" checked={rights.includes(right)} onChange={e => setRights(current => e.target.checked ? [...current, right] : current.filter(item => item !== right))} />{right === "call" ? "Call 价差已核实" : "Put 价差已核实"}</label>)}</div>
      <label className="flex items-center gap-2 text-sm"><input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} />已向券商核实组合权限、腿方向及保证金占用</label>
      <button type="button" className="btn-primary w-fit text-xs" disabled={busy || !confirmed || !rights.length || proof.trim().length < 10 || !Number.isFinite(reserve) || reserve <= 0} onClick={() => void saveEvidence()}><Save size={14} />记录资格（有效 24 小时）</button>
      {evidence && <p className="break-words text-xs text-slate-400">已有证据：{evidence.broker_evidence}</p>}
    </div>}
    {!rows.length && <p className="text-sm text-slate-400">尚无组合委托或持仓记录。</p>}
    {rows.map(row => {
      const pending = !row.entry_terminal || !row.exit_terminal;
      const unknown = ["submitting", "submission_unknown", "exit_submitting", "exit_submission_unknown"].includes(row.state);
      const remaining = row.entry_filled - row.exit_filled;
      return <div key={row.id} className="space-y-2 border-b border-slate-700 pb-3 text-sm">
        <div className="flex flex-wrap items-center justify-between gap-2"><strong>{STATES[row.state] || row.state} · 剩余 {remaining} 组</strong><span className={row.reconciliation === "confirmed" ? "text-emerald-300" : "text-amber-300"}>{row.reconciliation === "confirmed" ? "两腿持仓已确认" : "持仓待核实"}</span></div>
        <div className="break-all">卖出腿：{row.short_symbol} · 保护腿：{row.protection_symbol}</div>
        <div className="flex flex-wrap gap-4 text-xs text-slate-400"><span>开仓净收入：{row.net_credit}</span><span>最大风险：{row.max_risk_usd} USD</span>{row.net_pnl != null && <span>净盈亏（估算手续费）：{row.net_pnl.toFixed(2)} USD</span>}</div>
        <details className="text-xs text-slate-400"><summary className="cursor-pointer">版本与委托</summary><div className="break-all">组合：{row.id}<br />版本：{row.release_id}<br />参数：{row.config_hash}<br />开仓订单：{row.entry_order_id || "未确认"}<br />平仓订单：{row.exit_order_id || "未记录"}</div></details>
        <div className="flex flex-wrap items-center gap-2">
          {remaining > 0 && !pending && <button type="button" className="btn-secondary text-xs" disabled={busy || row.reconciliation !== "confirmed"} onClick={() => void command(row, "close")}><X size={14} />整组平仓</button>}
          {pending && (row.exit_terminal === false ? row.exit_order_id : row.entry_order_id) && <button type="button" className="btn-secondary text-xs" disabled={busy} onClick={() => void command(row, "cancel")}><X size={14} />撤销未成交委托</button>}
          {unknown && <><input className="input-base min-w-0 text-xs" aria-label="券商组合订单号" placeholder="券商组合订单号" value={recover[row.id] || ""} onChange={e => setRecover(current => ({ ...current, [row.id]: e.target.value }))} /><button type="button" className="btn-secondary text-xs" disabled={busy || !/^\d+$/.test(recover[row.id] || "")} onClick={() => void command(row, "recover")}>匹配订单并恢复</button></>}
        </div>
      </div>;
    })}
  </section>;
}
