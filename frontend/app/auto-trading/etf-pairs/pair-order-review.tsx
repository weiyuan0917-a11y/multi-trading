"use client";

import { useState } from "react";
import { localAgentPost } from "@/lib/local-agent-api";

type Intent = { key: string; pair_id: string; symbol: string; oid?: string | null };
type Decision = { reason?: string; recovery?: { issues?: Intent[]; open_intents?: Intent[] } };

function ReviewForm({ intent, onResolved }: { intent: Intent; onResolved: () => void }) {
  const [open, setOpen] = useState(false);
  const [orderId, setOrderId] = useState(intent.oid ?? "");
  const [busy, setBusy] = useState(false);
  const [done, setDone] = useState(false);
  const [error, setError] = useState("");

  async function review() {
    setBusy(true);
    setError("");
    try {
      await localAgentPost("/auto-trader/pair-worker/review", {
        pair_id: intent.pair_id, key: intent.key, order_id: orderId.trim() || null,
      }, { timeoutMs: 30000, retries: 0 });
      setDone(true);
      onResolved();
    } catch (e) {
      setError(e instanceof Error ? e.message : "核实失败，请稍后重试。");
    } finally {
      setBusy(false);
    }
  }

  return <div className="space-y-2 border-t border-slate-800 pt-3 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <span>{intent.symbol} <span className="text-slate-400">· {intent.key}</span></span>
      {!done && <button className="btn-secondary" disabled={busy} aria-expanded={open} onClick={() => setOpen(!open)}>{open ? "收起" : "人工核实"}</button>}
    </div>
    {done ? <p role="status" className="text-emerald-300">该笔委托已核实。配对 Worker 将在下一轮重新判断。</p> : open &&
      <form className="space-y-3" onSubmit={e => { e.preventDefault(); if (!busy) void review(); }}>
        <label className="block">券商订单号<input className="mt-1 block w-full rounded border border-slate-700 bg-slate-950 px-3 py-2" value={orderId} maxLength={200} onChange={e => setOrderId(e.target.value)} /></label>
        <p className="text-xs text-slate-400">请与券商订单核对。若因价格被拒且没有订单号，可留空核验拒单回报。核实后，下一轮扫描可能按当前策略提交新委托。</p>
        {error && <p role="alert" className="text-amber-300">{error}</p>}
        <button className="btn-primary" disabled={busy}>{busy ? "正在核实…" : "确认核实并恢复判断"}</button>
      </form>}
  </div>;
}

export function PairOrderReview({ decisions, onResolved }: { decisions?: Decision[]; onResolved: () => void }) {
  const intents = new Map<string, Intent>();
  for (const d of decisions ?? []) {
    if (d.reason !== "pair_order_unconfirmed") continue;
    for (const intent of d.recovery?.open_intents ?? d.recovery?.issues ?? []) {
      if (intent.key && intent.pair_id) intents.set(intent.key, intent);
    }
  }
  if (!intents.size) return null;
  return <section className="panel space-y-3 p-5"><h2 className="text-lg font-semibold">待核对委托</h2>
    {Array.from(intents.values(), intent => <ReviewForm key={intent.key} intent={intent} onResolved={onResolved} />)}
  </section>;
}
