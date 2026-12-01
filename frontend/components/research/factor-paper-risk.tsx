"use client";

import { useEffect, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import type { FactorMarket } from "./factor-lab-types";

type Policy = { enabled: boolean; max_drawdown_pct: number; max_daily_loss_pct: number };
type RiskEvent = { at: string; event: string; reason?: string; reasons?: string[]; drawdown_pct?: number; daily_loss_pct?: number; policy?: Policy };
type RiskState = { market: FactorMarket; policy: Policy; tripped: boolean; trigger?: RiskEvent; history: RiskEvent[] };
const API = "/auto-trader/research/factor-lab/paper-risk";
const reasons: Record<string, string> = { max_drawdown: "达到最大回撤阈值", max_daily_loss: "达到单日亏损阈值" };
const errors: Record<string, string> = {
  paper_risk_limits_still_breached: "当前仍超过风控阈值，请先检查持仓和阈值。",
  paper_risk_resume_requires_fresh_valuation: "解除暂停需要新鲜的券商估值，请在交易时段扫描一次后重试。",
  paper_risk_config_corrupt: "风控配置无法读取，已拒绝新消费，请检查账户风控配置文件。",
};
const message = (err: unknown) => {
  const raw = err instanceof Error ? err.message : String(err);
  return Object.entries(errors).find(([code]) => raw.includes(code))?.[1] || raw;
};
const formatTime = (value: string) => new Date(value).toLocaleString("zh-CN", { hour12: false });

export function FactorPaperRisk({ market, disabled, onBusyChange }: {
  market: FactorMarket; disabled: boolean; onBusyChange: (value: boolean) => void;
}) {
  const [state, setState] = useState<RiskState | null>(null);
  const [draft, setDraft] = useState<Policy>({ enabled: false, max_drawdown_pct: 15, max_daily_loss_pct: 5 });
  const [busy, setBusy] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [actionMessage, setActionMessage] = useState("");
  const [reason, setReason] = useState("");
  const dirty = useRef(false);
  const active = useRef(false);
  const saving = useRef(false);
  const request = useRef(0);

  useEffect(() => {
    active.current = true;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (!saving.current) {
        const id = ++request.current;
        try {
          const response = await localAgentGet<RiskState>(`${API}?market=${market}`, { retries: 0, cacheTtlMs: 0 });
          if (active.current && id === request.current) {
            setState(response);
            if (!dirty.current) setDraft(response.policy);
            setLoadError("");
          }
        } catch (err) {
          if (active.current && id === request.current) setLoadError(message(err));
        }
      }
      if (active.current) timer = setTimeout(() => void poll(), 10000);
    };
    void poll();
    return () => { active.current = false; ++request.current; clearTimeout(timer); };
  }, [market]);

  const act = async (action: "configure" | "resume") => {
    saving.current = true;
    ++request.current;
    setBusy(true);
    onBusyChange(true);
    setActionMessage("");
    try {
      const body = action === "configure" ? { market, ...draft } : { market, confirmation: "RESUME_PAPER_CONSUMPTION", reason };
      const response = await localAgentPost<RiskState>(`${API}/${action}`, body, { retries: 0 });
      if (!active.current) return;
      setState(response);
      setDraft(response.policy);
      dirty.current = false;
      setLoadError("");
      setActionMessage(action === "configure" ? "当前市场风控设置已保存" : "已解除暂停；下次消费仍会重新检查风控");
      if (action === "resume") setReason("");
    } catch (err) {
      if (active.current) setActionMessage(message(err));
    } finally {
      saving.current = false;
      if (active.current) { setBusy(false); onBusyChange(false); }
    }
  };
  const update = (change: Partial<Policy>) => { dirty.current = true; setDraft(current => ({ ...current, ...change })); };
  const valid = [draft.max_drawdown_pct, draft.max_daily_loss_pct].every(value => Number.isFinite(value) && value > 0 && value <= 100);
  const blocked = disabled || busy || !state || !!loadError;

  return (
    <section className="panel min-w-0" aria-label="Paper 运行风控">
      <SectionHeader title="Paper 运行风控" description="按当前市场设置。触发后暂停所有新批次，继续估值，不自动清仓。"
        actions={<StatusBadge tone={state?.tripped ? "warning" : state?.policy.enabled ? "success" : "neutral"}>
          {!state || loadError ? "状态未加载" : state.tripped ? "已触发 · 消费暂停" : state.policy.enabled ? "监控已启用" : "监控未启用"}
        </StatusBadge>} />
      {state?.tripped ? <div role="alert" className="mt-3 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-200">
        {(state.trigger?.reasons || []).map(code => reasons[code] || code).join("；")}。
        触发时回撤 {state.trigger?.drawdown_pct?.toFixed(2)}%，单日亏损 {state.trigger?.daily_loss_pct?.toFixed(2)}%。
        <div className="mt-1 text-xs">{state.trigger?.at ? formatTime(state.trigger.at) : ""} · 暂停会在重启后保留，修改设置不会自动解除。</div>
      </div> : null}
      <fieldset disabled={blocked} className="mt-4 grid items-end gap-3 sm:grid-cols-3">
        <label className="flex min-h-11 items-center gap-2 text-sm text-slate-300">
          <input type="checkbox" checked={draft.enabled} onChange={event => update({ enabled: event.target.checked })} />启用运行风控
        </label>
        <label className="block text-xs text-slate-400">最大回撤 / %
          <input className="input-base mt-1 min-h-11" type="number" min={0.01} max={100} step={0.1} value={draft.max_drawdown_pct} onChange={event => update({ max_drawdown_pct: Number(event.target.value) })} />
        </label>
        <label className="block text-xs text-slate-400">单日亏损 / %
          <input className="input-base mt-1 min-h-11" type="number" min={0.01} max={100} step={0.1} value={draft.max_daily_loss_pct} onChange={event => update({ max_daily_loss_pct: Number(event.target.value) })} />
        </label>
      </fieldset>
      <div className="mt-3 flex flex-wrap items-center gap-3">
        <button type="button" className="btn-secondary min-h-11" disabled={blocked || !valid} onClick={() => void act("configure")}>{busy ? "处理中…" : "保存风控设置"}</button>
        <span className="text-xs text-slate-400">启用后，新消费仅接受券商新鲜行情；不改变已有持仓和资金。</span>
      </div>
      <p className="mt-3 text-xs leading-relaxed text-slate-400">回撤以已观测净值高点计算；单日亏损以市场日期的上一记录日净值为基准，首日以初始资金为基准。达到阈值即暂停，费用也计入亏损。</p>
      {state?.tripped ? <div className="mt-4 flex flex-wrap items-end gap-3 border-t border-slate-700/60 pt-4">
        <label className="min-w-0 flex-1 text-xs text-slate-400">解除原因（至少 3 个字符）
          <input className="input-base mt-1 min-h-11" maxLength={300} value={reason} disabled={blocked} onChange={event => setReason(event.target.value)} placeholder="填写检查结果，记录到风控历史" />
        </label>
        <button type="button" className="btn-secondary min-h-11" disabled={blocked || reason.trim().length < 3} onClick={() => void act("resume")}>解除消费暂停</button>
      </div> : null}
      {loadError ? <p role="alert" className="mt-3 break-words text-xs text-amber-200">{loadError}</p> : null}
      {actionMessage ? <p role="status" className="mt-3 break-words text-xs text-teal-200">{actionMessage}</p> : null}
      {state?.history?.length ? <details className="mt-4 text-xs text-slate-400">
        <summary className="cursor-pointer py-2">最近风控记录</summary>
        <ul className="mt-2 space-y-2">{state.history.slice(0, 10).map((row, index) => <li key={`${row.at}-${index}`} className="break-words">
          {formatTime(row.at)} · {row.event === "tripped" ? "触发暂停" : row.event === "resumed" ? "手动解除" : "修改设置"}
          {row.reason ? ` · ${row.reason}` : ""}{row.reasons?.length ? ` · ${row.reasons.map(code => reasons[code] || code).join("；")}` : ""}
          {row.policy ? ` · ${row.policy.enabled ? "启用" : "关闭"}，回撤 ${row.policy.max_drawdown_pct}%，单日 ${row.policy.max_daily_loss_pct}%` : ""}
        </li>)}</ul>
      </details> : null}
    </section>
  );
}
