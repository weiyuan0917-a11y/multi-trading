"use client";

import { useEffect, useState } from "react";
import { localAgentPost } from "@/lib/local-agent-api";
import type { FactorMarket, ShadowTarget } from "./factor-lab-types";

export type LotRow = {
  symbol: string; requested_target_quantity?: number; target_quantity: number | null;
  lot_size: number | null; rounding_reason?: string; target_weight?: number | null;
  weight_deviation_pp?: number | null;
};

export function lotReason(row: LotRow): string {
  if (!row.lot_size || row.target_quantity == null) return "每手股数未知，无法预估";
  const requested = row.requested_target_quantity;
  if (requested == null) return "历史记录未保存原始目标";
  if (requested === 0) return "原始目标为 0";
  if (row.target_quantity === 0) return "不足一手，目标取整为 0";
  if (requested > row.target_quantity) return `按整手取整，减少 ${requested - row.target_quantity} 股`;
  return "无需整手调整";
}

export const percent = (value?: number | null) => value == null ? "--" : `${(value * 100).toFixed(2)}%`;
export const deviation = (value?: number | null) => value == null ? "--" : `${value > 0 ? "+" : ""}${value.toFixed(2)} 个百分点`;

type Preview = {
  status: string; below_one_lot_count: number; adjusted_count: number;
  estimated_cash: number | null; estimated_cash_ratio: number | null;
  rows: Array<LotRow & { executable_weight: number | null }>;
};

export function FactorLotPreview({ market, targets, capital }: {
  market: FactorMarket; targets: ShadowTarget[]; capital: number;
}) {
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const body = JSON.stringify({ market, capital, targets: targets.map(row => ({
    symbol: row.symbol, target_quantity: row.target_quantity, reference_price: row.reference_price, target_weight: row.target_weight,
  })) });
  const hasTargets = targets.length > 0;
  useEffect(() => {
    let cancelled = false;
    setPreview(null); setError("");
    if (!hasTargets) return;
    setLoading(true);
    localAgentPost<Preview>("/auto-trader/research/factor-lab/lot-preview", JSON.parse(body), { retries: 0, timeoutMs: 30000 })
      .then(result => { if (!cancelled) setPreview(result); })
      .catch(() => { if (!cancelled) setError("整手预览暂不可用，请确认后端已更新且券商静态资料可用，再重试。未获得预览不代表可按原始股数执行。"); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [body, hasTargets, refresh]);
  if (!hasTargets) return null;
  return <section className="mt-4 min-w-0 rounded-md border border-slate-700/70 p-3" aria-label="整手执行预览">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="text-sm font-semibold text-slate-200">整手执行预览</h3>
      <button type="button" className="btn-secondary min-h-11 text-xs" disabled={loading} onClick={() => setRefresh(value => value + 1)}>{loading ? "读取每手股数…" : "刷新整手预览"}</button>
    </div>
    <p className="mt-2 text-xs leading-relaxed text-slate-400">按该信号参考价和策略资金 {capital.toLocaleString("zh-CN")} {({ us: "USD", hk: "HKD", cn: "CNY" })[market]} 估算；仅检查整手约束，未计费用、现有持仓及账户风控。余款保留现金，不自动增配其他标的。消费时会重新核验。</p>
    {error ? <p role="alert" className="mt-2 text-xs text-amber-200">{error}</p> : null}
    {preview ? <>
      <p role="status" className={`mt-3 text-xs ${preview.adjusted_count || preview.status !== "ready" ? "text-amber-200" : "text-slate-300"}`}>
        {preview.status !== "ready" ? "部分每手资料缺失，组合仓位和现金预估暂不可用。" : `${preview.adjusted_count} 只发生整手调整，其中 ${preview.below_one_lot_count} 只不足一手；预计现金 ${preview.estimated_cash?.toLocaleString("zh-CN", { maximumFractionDigits: 2 })}（${percent(preview.estimated_cash_ratio)}）。`}
      </p>
      <div className="table-shell mt-3"><table className="w-full min-w-[920px] text-left text-xs">
        <thead className="table-head"><tr>{["标的", "原始目标 / 股", "每手股数", "整手目标 / 股", "计划权重", "预计权重", "权重偏差", "调整原因"].map(label => <th key={label} className="px-3 py-2">{label}</th>)}</tr></thead>
        <tbody>{preview.rows.map(row => <tr key={row.symbol} className="border-t border-slate-800">
          <td className="px-3 py-2">{row.symbol}</td><td className="px-3 py-2">{row.requested_target_quantity}</td><td className="px-3 py-2">{row.lot_size ?? "--"}</td><td className="px-3 py-2">{row.target_quantity ?? "待核验"}</td>
          <td className="px-3 py-2">{percent(row.target_weight)}</td><td className="px-3 py-2">{percent(row.executable_weight)}</td><td className="px-3 py-2">{deviation(row.weight_deviation_pp)}</td><td className="px-3 py-2">{lotReason(row)}</td>
        </tr>)}</tbody>
      </table></div>
    </> : null}
  </section>;
}
