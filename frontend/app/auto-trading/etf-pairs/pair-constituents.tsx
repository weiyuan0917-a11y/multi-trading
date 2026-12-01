import { useEffect, useState } from "react";
import { localAgentPost } from "@/lib/local-agent-api";

type Pair = { market: "us" | "hk" | "cn"; long_symbol: string; short_symbol: string };
type Row = { symbol: string | null; name: string; weight_pct: number; return_1d: number | null; return_5d: number | null;
  contribution_pp: number | null; filing: { date: string; title: string; url: string | null } | null };
type Snapshot = { status: "unsupported"; message: string } | { status: "ready"; index: string; source: string; trade_date: string;
  previous_date: string; weight_date: string; weight_coverage: number; rows: Row[] };
const signed = (n: number | null, unit: string) => n == null ? "—" : `${n > 0 ? "+" : ""}${n.toFixed(2)}${unit}`;

export function PairConstituents({market, long_symbol, short_symbol, autoLoad}: Pair & {autoLoad: boolean}) {
  const [opened, setOpened] = useState(false);
  const [view, setView] = useState<"latest" | "matched">("latest");
  const [attempt, retry] = useState(0);
  const [data, setData] = useState<Snapshot>();
  const [error, setError] = useState("");
  useEffect(() => { if (autoLoad) setOpened(true); }, [autoLoad]);
  useEffect(() => {
    if (!opened) return;
    let active = true;
    setData(undefined); setError("");
    localAgentPost<Snapshot>(`/auto-trader/pair-research/constituents?view=${view}`, {market, long_symbol, short_symbol}, {timeoutMs: 45000, retries: 0})
      .then(next => { if (active) setData(next); })
      .catch(e => { if (active) setError(e instanceof Error ? e.message : "暂时无法读取成分股数据"); });
    return () => { active = false; };
  }, [opened, view, attempt, market, long_symbol, short_symbol]);
  return <section aria-label="成分股表现与贡献" className="min-w-0 space-y-2 rounded-lg border border-slate-800 p-3 text-xs">
    <div className="flex flex-wrap items-center justify-between gap-2"><h3 className="font-semibold text-sm text-slate-100">成分股表现与贡献</h3>
      {!opened ? <button type="button" disabled={!long_symbol.trim() || !short_symbol.trim()} className="text-cyan-300 underline" onClick={() => setOpened(true)}>查看成分股</button>
        : data?.status !== "unsupported" && <label className="text-slate-400">行情口径 <select className="rounded bg-slate-900 p-1 text-slate-200" value={view} onChange={e => setView(e.target.value as typeof view)}><option value="latest">最近收盘</option><option value="matched">权重披露后的首个交易日</option></select></label>}
    </div>
    {!opened && <p className="text-slate-400">两张卡片共用底层指数数据，可单独查看，无需等待 AI 评分。</p>}
    {opened && !data && !error && <p role="status" className="text-slate-400">正在读取指数披露与个股行情…</p>}
    {error && <p role="status" className="text-amber-200">{error} <button type="button" onClick={() => retry(n => n+1)} className="underline">重试</button></p>}
    {data?.status === "unsupported" && <p className="text-slate-400">{data.message}</p>}
    {data?.status === "ready" && <>
      <p className="text-slate-300">{data.index} · 前十大成分权重合计 {data.weight_coverage.toFixed(2)}%（非全指数）</p>
      <p className="text-slate-400">行情：{data.trade_date} 美东收盘 · <a className="text-cyan-300 underline" href={data.source} target="_blank" rel="noreferrer">Direxion 指数权重：{data.weight_date}</a> · 行情及公告：长桥</p>
      {data.previous_date !== data.weight_date && <p className="text-amber-200">没有前一交易日（{data.previous_date}）的权重，本日不估算贡献。切换行情口径可查看披露后的历史贡献。</p>}
      <div className="overflow-x-auto"><table className="w-full min-w-[580px] text-left tabular-nums"><caption className="sr-only">指数前十大成分股的涨跌和估算贡献</caption>
        <thead className="text-slate-400"><tr>{["成分股", "指数权重", "1 日涨跌", "5 日涨跌", "单日贡献（百分点）", ...(view === "latest" ? ["最近公告"] : [])].map((v,i) => <th key={v} scope="col" className={`px-2 py-2 ${i > 0 && i < 5 ? "text-right" : ""}`}>{v}</th>)}</tr></thead>
        <tbody>{data.rows.map(r => <tr key={r.name} className="border-t border-slate-800"><th scope="row" className="px-2 py-2"><span className="block">{r.symbol ?? "代码未核实"}</span><span className="font-normal text-slate-400">{r.name}</span></th>
          <td className="px-2 text-right">{r.weight_pct.toFixed(2)}%</td><td className="px-2 text-right">{signed(r.return_1d,"%")}</td><td className="px-2 text-right">{signed(r.return_5d,"%")}</td><td className="px-2 text-right">{signed(r.contribution_pp,"")}</td>
          {view === "latest" && <td className="max-w-52 px-2">{r.filing ? <>{r.filing.url ? <a className="text-cyan-300 underline" href={r.filing.url} target="_blank" rel="noreferrer">{r.filing.title}</a> : r.filing.title}<span className="block text-slate-400">{r.filing.date} UTC</span></> : "—"}</td>}</tr>)}</tbody></table></div>
      <p className="text-slate-400">贡献约等于前一交易日指数权重 × 个股当日涨跌，不是杠杆 ETF 的收益贡献。“—”表示缺少匹配数据，不是零。</p>
    </>}
  </section>;
}
