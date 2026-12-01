"use client";

import { deviation, lotReason, percent, type LotRow } from "./factor-lot-preview";

export type PaperReconciliationRow = LotRow & {
  actual_quantity: number; remaining_quantity: number; actual_weight?: number | null;
};

export const paperStatus = (status: string) => ({ reconciled: "整手目标对账完成", partial: "整手目标尚有差额", queued: "待消费" })[status] || status;

export function FactorPaperReconciliation({ rows }: { rows: PaperReconciliationRow[] }) {
  const adjusted = rows.filter(row => row.requested_target_quantity != null && row.requested_target_quantity !== row.target_quantity).length;
  const unknown = rows.some(row => row.requested_target_quantity == null);
  const unmet = rows.some(row => row.requested_target_quantity != null && row.requested_target_quantity !== row.actual_quantity);
  return <>
    <p className={`mt-2 text-xs leading-relaxed ${unmet || unknown ? "text-amber-200" : "text-slate-400"}`}>
      {unmet ? `原始股数目标未完全落实；${adjusted} 只发生整手调整。` : unknown ? "历史记录不完整，无法判断原始目标是否落实。" : "原始股数目标已落实。"}
      对账完成仅表示符合整手目标，不代表计划权重已达成。权重按消费后的净值和估值价格计算；历史缺失字段显示 --。
    </p>
    <div className="table-shell mt-2"><table className="w-full min-w-[1260px] text-left text-xs">
      <thead className="table-head"><tr>{["标的", "原始目标 / 股", "整手目标 / 股", "实际数量", "整手目标差额", "原始目标差额", "每手股数", "计划权重", "实际权重", "权重偏差", "原因"].map(label => <th className="px-3 py-2" key={label}>{label}</th>)}</tr></thead>
      <tbody>{rows.map(row => <tr key={row.symbol} className="border-t border-slate-800">
        <td className="px-3 py-2">{row.symbol}</td><td className="px-3 py-2">{row.requested_target_quantity ?? "--"}</td><td className="px-3 py-2">{row.target_quantity ?? "--"}</td><td className="px-3 py-2">{row.actual_quantity}</td><td className="px-3 py-2">{row.remaining_quantity}</td><td className="px-3 py-2">{row.requested_target_quantity == null ? "--" : row.requested_target_quantity - row.actual_quantity}</td><td className="px-3 py-2">{row.lot_size ?? "--"}</td>
        <td className="px-3 py-2">{percent(row.target_weight)}</td><td className="px-3 py-2">{percent(row.actual_weight)}</td><td className="px-3 py-2">{deviation(row.weight_deviation_pp)}</td><td className="px-3 py-2">{lotReason(row)}{row.remaining_quantity !== 0 ? "；消费后仍有执行差额" : ""}</td>
      </tr>)}</tbody>
    </table></div>
  </>;
}
