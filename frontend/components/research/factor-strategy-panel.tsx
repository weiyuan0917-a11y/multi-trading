"use client";

import { useEffect, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import { FactorLotPreview } from "./factor-lot-preview";
import { signalPlanIssue } from "./factor-signal-quality";
import { FactorLivePanel } from "./factor-live-panel";
import type { FactorLabSnapshot, FactorMarket, SelectedFactor, ShadowTarget } from "./factor-lab-types";

type Strategy = {
  strategy_id: string; market: FactorMarket; source_snapshot_id: string; research_generated_at: string;
  symbols: string[]; factors: SelectedFactor[]; top_k: number; capital: number; rebalance_days: number; anchor_date: string;
  backtest_metrics: { trading_days?: number; sharpe_ratio?: number; max_drawdown_pct?: number };
};
type Preview = { status: string; as_of: string; next_signal_date?: string; latest_completed_date: string; duplicate?: boolean;
  snapshot?: { snapshot_id: string; artifact_hash: string; shadow_plan: { target_positions: ShadowTarget[] } } | null };
type Gates = { min_test_days: number; min_sharpe_ratio: number; max_drawdown_pct: number };
const API = "/auto-trader/research/factor-lab/strategies";
const date = (value?: string) => value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "--";
const explain = (error: unknown) => {
  const raw = error instanceof Error ? error.message : String(error);
  const hints: Record<string, string> = {
    strategy_source_changed: "最新研究快照已变化，请刷新实验结果后再冻结。",
    shadow_data_check_required: "旧快照未经过完整日线检查，请重新运行实验并冻结新的组合。",
    shadow_cross_section_incomplete: "股票池同日数据不完整，无法生成或发布目标计划。",
    shadow_top_k_not_met: "有效候选不足 Top K，无法发布。",
    strategy_data_incomplete: "固定股票池缺少有效日线，本次未生成信号。",
    strategy_factor_unavailable: "部分因子无法在完整股票池上计算，本次未生成信号。",
    strategy_signal_changed: "已进入新的调仓周期，请刷新信号后重新检查。",
    strategy_research_stale: "原研究结果已超过允许年龄，请重新研究，或明确调整允许年龄。",
    strategy_signal_stale: "该调仓日已超过发布时效，请等待下一调仓周期。",
    snapshot_stale: "该信号快照已过期，请等待下一调仓周期。",
    test_period_too_short: "原研究样本外测试期未达到当前 Paper 门槛。",
    sharpe_below_paper_gate: "原研究 Sharpe 未达到当前 Paper 门槛。",
    drawdown_above_paper_gate: "原研究回撤超过当前 Paper 门槛。",
  };
  const hint = Object.entries(hints).find(([key]) => raw.includes(key))?.[1];
  return hint ? `${hint}（${raw}）` : raw;
};

export function FactorStrategyPanel({ market, snapshot, gates, disabled, onBusyChange, onPublished }: {
  market: FactorMarket; snapshot: FactorLabSnapshot | null; gates: Gates; disabled: boolean;
  onBusyChange: (value: boolean) => void; onPublished: () => Promise<void>;
}) {
  const [versions, setVersions] = useState<Strategy[]>([]);
  const [selected, setSelected] = useState("");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [liveBusy, setLiveBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [researchAge, setResearchAge] = useState(90);
  const active = useRef(true);
  useEffect(() => {
    let cancelled = false;
    active.current = true;
    localAgentGet<{ strategies: Strategy[] }>(`${API}?market=${market}`, { cacheTtlMs: 0, retries: 0 })
      .then(result => { if (!cancelled) { setVersions(result.strategies); setSelected(result.strategies[0]?.strategy_id || ""); } })
      .catch(err => { if (!cancelled) setError(explain(err)); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; active.current = false; };
  }, [market]);
  const version = versions.find(row => row.strategy_id === selected);
  const blocked = disabled || busy || loading || liveBusy;
  const act = async (action: "freeze" | "refresh" | "publish") => {
    if (action === "freeze" && (!snapshot || signalPlanIssue(snapshot)) || action !== "freeze" && !version || action === "publish" && !preview?.snapshot) return;
    setBusy(true); onBusyChange(true); setError(""); setMessage("");
    try {
      if (action === "freeze") {
        const result = await localAgentPost<{ strategy: Strategy; duplicate: boolean }>(`${API}/freeze`, {
          market, snapshot_id: snapshot!.snapshot_id, artifact_hash: snapshot!.artifact_hash,
        }, { retries: 0 });
        if (!active.current) return;
        setVersions(current => [result.strategy, ...current.filter(row => row.strategy_id !== result.strategy.strategy_id)]);
        setSelected(result.strategy.strategy_id); setPreview(null);
        setMessage(result.duplicate ? "该组合版本已保存，未重复创建" : "组合已冻结为策略版本，可按原调仓周期刷新后续信号");
      } else if (action === "refresh") {
        setPreview(null);
        const result = await localAgentPost<Preview>(`${API}/refresh`, { market, strategy_id: selected }, { retries: 0, timeoutMs: 180000 });
        if (!active.current) return;
        setPreview(result);
        setMessage(result.status === "waiting" ? "尚未到首个后续调仓日，等待该日收盘并完成数据更新" : result.duplicate ? "已加载本调仓日的固定信号，未重复生成" : "信号已生成，请核对目标仓位后发布到 Paper");
      } else {
        const result = await localAgentPost<{ duplicate?: boolean; handoff: { handoff_id: string } }>(`${API}/publish`, {
          market, strategy_id: selected, snapshot_id: preview!.snapshot!.snapshot_id, artifact_hash: preview!.snapshot!.artifact_hash,
          confirmation: "PUBLISH_PAPER_ONLY", max_snapshot_age_days: 7, max_research_age_days: researchAge, ...gates,
        }, { retries: 0, timeoutMs: 30000 });
        if (!active.current) return;
        setMessage(`${result.duplicate ? "该信号已发布，未重复创建批次" : "已发布到当前市场 Paper 队列"} · ${result.handoff.handoff_id}`);
        await onPublished();
      }
    } catch (err) {
      if (active.current) setError(explain(err));
    } finally {
      if (active.current) { setBusy(false); onBusyChange(false); }
    }
  };
  return (
    <section className="panel min-w-0" aria-label="策略版本与后续信号">
      <SectionHeader title="策略版本与后续信号" description="固定因子、权重、股票池与调仓周期；刷新不会重新挖掘或重跑回测。"
        actions={<StatusBadge tone="neutral">手动发布 · Paper</StatusBadge>} />
      <div className="mt-4 flex flex-wrap items-end gap-3">
        <label className="min-w-0 flex-1 text-xs text-slate-400">已保存策略版本
          <select className="input-base mt-1 min-h-11 w-full" disabled={blocked || !versions.length} value={selected}
            onChange={event => { setSelected(event.target.value); setPreview(null); setMessage(""); setError(""); }}>
            {!versions.length ? <option value="">{loading ? "正在加载…" : "尚无版本，请先冻结研究组合"}</option> : versions.map(row => <option key={row.strategy_id} value={row.strategy_id}>
              {row.strategy_id.slice(0, 17)} · {row.factors.length} 因子 · {row.rebalance_days} 交易日
            </option>)}
          </select>
        </label>
        <button className="btn-secondary min-h-11" type="button" disabled={blocked || !snapshot?.selected_factors.length || !snapshot?.portfolio_backtest.ok || !!(snapshot && signalPlanIssue(snapshot))} onClick={() => void act("freeze")}>冻结当前组合</button>
        <button className="btn-secondary min-h-11" type="button" disabled={blocked || !version} onClick={() => void act("refresh")}>{busy ? "处理中…" : "刷新后续信号"}</button>
      </div>
      {snapshot && signalPlanIssue(snapshot) ? <p className="mt-2 text-xs text-amber-200">暂不可冻结：{signalPlanIssue(snapshot)}</p> : null}
      {version ? <div className="mt-4 space-y-2 text-xs text-slate-400">
        <p className="break-words">版本 {version.strategy_id} · 固定 {version.symbols.length} 个标的 / Top {version.top_k} · 每 {version.rebalance_days} 个交易日调仓 · 固定名义资金 {version.capital.toLocaleString("zh-CN")}</p>
        <p>原研究生成于 {date(version.research_generated_at)}；沿用原样本外结果：{version.backtest_metrics.trading_days ?? "--"} 日，Sharpe {version.backtest_metrics.sharpe_ratio?.toFixed(2) ?? "--"}，回撤 {version.backtest_metrics.max_drawdown_pct?.toFixed(2) ?? "--"}%。</p>
        <details><summary className="cursor-pointer py-1">查看固定因子和股票池</summary>
          <ul className="mt-2 space-y-1">{version.factors.map(factor => <li className="break-words" key={factor.id}>{factor.display_name || factor.id} · 权重 {(factor.weight * 100).toFixed(1)}% · {factor.formula}</li>)}</ul>
          <p className="mt-2 break-words">{version.symbols.join("、")}</p>
        </details>
      </div> : null}
      {preview ? <div className="mt-4 text-xs text-slate-300">
        <p>最新完整交易日 {preview.latest_completed_date} · {preview.status === "ready" ? `本轮信号日 ${preview.as_of}` : "等待调仓"} · 下一信号日 {preview.next_signal_date || "待日历更新"}</p>
        {preview.snapshot ? <>
          <div className="table-shell mt-3"><table className="w-full min-w-[540px] text-left text-xs">
            <thead className="table-head"><tr>{["标的", "排名分数", "目标权重", "参考价", "原始目标 / 股"].map(label => <th className="px-3 py-2" key={label}>{label}</th>)}</tr></thead>
            <tbody>{preview.snapshot.shadow_plan.target_positions.map(row => <tr key={row.symbol}>
              <td className="px-3 py-2">{row.symbol}</td><td className="px-3 py-2">{row.score.toFixed(4)}</td><td className="px-3 py-2">{(row.target_weight * 100).toFixed(1)}%</td><td className="px-3 py-2">{row.reference_price.toFixed(2)}</td><td className="px-3 py-2">{row.target_quantity}</td>
            </tr>)}</tbody>
          </table></div>
          {version ? <FactorLotPreview key={`${market}:${preview.snapshot.snapshot_id}`} market={market}
            targets={preview.snapshot.shadow_plan.target_positions} capital={version.capital} /> : null}
          <div className="mt-3 flex flex-wrap items-end gap-3">
            <label className="text-xs text-slate-400">原研究允许年龄 / 天
              <input type="number" className="input-base mt-1 min-h-11" min={1} max={365} disabled={blocked} value={researchAge} onChange={event => setResearchAge(Number(event.target.value))} />
            </label>
            <button className="btn-primary min-h-11" type="button" disabled={blocked || !Number.isInteger(researchAge) || researchAge < 1 || researchAge > 365} onClick={() => void act("publish")}>发布版本信号到 Paper</button>
          </div>
        </> : null}
      </div> : null}
      <p className="mt-3 text-xs leading-relaxed text-slate-500">按交易所日历，收盘 15 分钟后才使用该日日线；股票池缺数时停止生成。本调仓日的快照保存后不再变化。发布沿用左侧 Paper 门槛，进入现有队列后仍受消费时段和运行风控约束。</p>
      {error ? <p role="alert" className="mt-3 break-words text-xs text-amber-200">{error}</p> : null}
      {message ? <p role="status" className="mt-3 break-words text-xs text-teal-200">{message}</p> : null}
      <FactorLivePanel key={`${market}:${selected}`} market={market} strategyId={selected} signal={preview?.snapshot}
        disabled={disabled || busy || loading} onBusyChange={value => { setLiveBusy(value); onBusyChange(value); }} />
    </section>
  );
}
