"use client";

import dynamic from "next/dynamic";
import { useMemo } from "react";
import { SectionHeader } from "@/components/ui/section-header";
import { StatusBadge } from "@/components/ui/status-badge";
import type { PaperLedger } from "./factor-lab-types";

const Chart = dynamic(() => import("echarts-for-react"), { ssr: false });
const number = (value: number | undefined, digits = 2) => value == null ? "--" : value.toLocaleString("zh-CN", { maximumFractionDigits: digits, minimumFractionDigits: digits });
const sources: Record<string, string> = { broker_quote: "券商行情", broker_daily_close: "日线收盘回补", handoff_reference: "参考价模拟", provided_open: "手动价格" };

export function FactorPaperPerformance({ ledger }: { ledger: PaperLedger }) {
  const history = ledger.equity_history || [];
  const option = useMemo(() => ({
    animation: false,
    tooltip: { trigger: "axis", confine: true },
    grid: { left: 10, right: 18, top: 18, bottom: 16, containLabel: true },
    xAxis: { type: "category", data: history.map((row) => row.date), axisLabel: { color: "#94a3b8", hideOverlap: true } },
    yAxis: { type: "value", scale: true, axisLabel: { color: "#94a3b8" }, splitLine: { lineStyle: { color: "#28343d" } } },
    series: [{ name: "Paper 单位净值", type: "line", data: history.map((row) => row.nav), showSymbol: history.length < 15, symbolSize: 7, lineStyle: { color: "#5eead4", width: 2 }, itemStyle: { color: "#5eead4" } }],
  }), [ledger.equity_history]);
  const points = Object.values(ledger.positions || {});
  const asOf = ledger.valuation?.as_of;
  const market = ledger.market || "us";
  const tz = { us: "America/New_York", hk: "Asia/Hong_Kong", cn: "Asia/Shanghai" }[market];
  const oldestQuote = Object.values(ledger.valuation?.quote_timestamps || {}).sort((a, b) => Date.parse(a) - Date.parse(b))[0];
  const stale = oldestQuote ? Date.now() - Date.parse(oldestQuote) > 120000 : false;
  const dailyCloseBackfill = ledger.valuation?.price_source === "broker_daily_close";
  return (
    <div className="mt-5 min-w-0 border-t border-slate-700/60 pt-4">
      <SectionHeader title="Paper 持仓跟踪" actions={<StatusBadge tone={stale && !dailyCloseBackfill ? "warning" : "neutral"}>{stale && !dailyCloseBackfill ? "行情待更新" : sources[ledger.valuation?.price_source || ""] || "尚未估值"}</StatusBadge>} />
      <div className="mt-2 break-words text-xs text-slate-400">
        估值时间 {asOf ? new Date(asOf).toLocaleString("zh-CN", { timeZone: tz, hour12: false }) : "--"} · {market.toUpperCase()} · {{ us: "USD", hk: "HKD", cn: "CNY" }[market]}
      </div>
      <dl className="mt-4 grid grid-cols-2 gap-x-3 gap-y-4 text-xs sm:grid-cols-4">
        {[
          ["账户净值", number(ledger.equity)], ["累计收益", `${number(ledger.paper_return_pct)}%`],
          ["浮动盈亏", number(ledger.unrealized_pnl)], ["最大观测回撤", `${number(ledger.max_drawdown_pct)}%`],
          ["现金", number(ledger.cash)], ["较前记录日变动", number(ledger.day_pnl)],
          ["已实现盈亏", number(ledger.realized_pnl)], ["累计手续费", number(ledger.fees)],
        ].map(([label, value]) => <div className="min-w-0" key={label}><dt className="text-slate-400">{label}</dt><dd className="mt-1 break-words text-base tabular-nums text-slate-100">{value}</dd></div>)}
      </dl>
      <div className="mt-5 text-xs text-slate-400">每日最新单位净值</div>
      <div className="h-[220px] min-w-0" aria-label="Paper 每日最新单位净值">
        {history.length ? <Chart option={option} style={{ height: 220, width: "100%" }} notMerge /> : <div className="flex h-full items-center justify-center text-xs text-slate-500">尚无净值记录</div>}
      </div>
      <div className="table-shell mt-3">
        <table className="w-full min-w-[640px] text-left text-xs">
          <thead className="table-head"><tr>{["持仓", "数量", "成本价", "估值价", "市值", "浮动盈亏"].map((label) => <th className="px-3 py-2" key={label}>{label}</th>)}</tr></thead>
          <tbody>{points.map((row) => <tr key={row.symbol}>
            <td className="px-3 py-2 font-medium">{row.symbol}</td><td className="px-3 py-2 tabular-nums">{number(row.quantity, 0)}</td>
            <td className="px-3 py-2 tabular-nums">{number(row.average_price)}</td><td className="px-3 py-2 tabular-nums">{number(row.market_price)}</td>
            <td className="px-3 py-2 tabular-nums">{number(row.market_value)}</td><td className={`px-3 py-2 tabular-nums ${row.unrealized_pnl >= 0 ? "text-emerald-300" : "text-rose-300"}`}>{number(row.unrealized_pnl)}</td>
          </tr>)}{!points.length ? <tr><td colSpan={6} className="px-3 py-5 text-center text-slate-500">暂无持仓</td></tr> : null}</tbody>
        </table>
      </div>
    </div>
  );
}
