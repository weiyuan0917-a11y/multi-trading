import { useEffect, useState } from "react";
import { getJsonApiErrorStatus } from "@/lib/http-client";
import { localAgentPost } from "@/lib/local-agent-api";

type Props = { market: "us" | "cn" | "hk"; long_symbol: string; short_symbol: string };
type Evidence = {filing?: {url: string; date: string; title: string}; symbol: string; weight_pct: number; score: number; previous: number | null; reason: string; source: string; period: string};
type Dimension = {key: string; title: string; weight: number; score: number | null; coverage: number; sample_coverage_pct?: number | null; gaps?: {reason: string; members: string[]}[]; basis: string; evidence: Evidence[]};
type Snapshot = {status: "ready"; index: string; source: string; as_of: string; weight_date: string; sample_weight: number; min_sample_coverage_pct?: number; score: number | null; direction: "unknown" | "neutral" | "bullish" | "bearish"; dimensions: Dimension[]} | {status: "unsupported"; message: string};
const direction = {unknown: "资料不足，暂不判断方向", neutral: "对两只 ETF 均无明确方向", bullish: "偏支持 SOXL · 偏不利 SOXS", bearish: "偏不利 SOXL · 偏支持 SOXS"};
export function sharedSemiconductorPair(p: Props) {
  const names = [p.long_symbol,p.short_symbol].map(s=>s.trim().toUpperCase().replace(/\.US$/, "")).sort();
  return p.market === "us" && names[0] === "SOXL" && names[1] === "SOXS";
}
export function PairFundamentals({market,long_symbol,short_symbol}: Props) {
  const [attempt,setAttempt] = useState(0), [data,setData] = useState<Snapshot>(), [error,setError] = useState("");
  useEffect(()=>{
    let active = true; setData(undefined); setError("");
    localAgentPost<Snapshot>("/auto-trader/pair-research/fundamentals", {market,long_symbol,short_symbol}, {timeoutMs: 80000,retries: 0})
      .then(v=>{if (active) setData(v);}).catch(e=>{
        if (!active) return;
        setError(getJsonApiErrorStatus(e) === 404 && e instanceof Error && /^not found$/i.test(e.message.trim())
          ? "当前连接的本地后端没有基本面接口（404）。请确认页面连接的是更新后的 API；此项不使用长桥 AI 额度。"
          : e instanceof Error ? e.message : "无法读取基本面资料");
      });
    return ()=>{active=false;};
  },[market,long_symbol,short_symbol,attempt]);
  const pending = data?.status === "ready" ? data.dimensions.filter(d => d.score == null) : [];
  return <section aria-label="半导体指数基本面" className="min-w-0 space-y-2 rounded-lg border border-slate-800 p-3 text-xs">
    <div className="flex flex-wrap items-baseline justify-between gap-2"><h3 className="text-sm font-semibold text-slate-100">半导体指数基本面</h3><span className="text-slate-400">SOXL / SOXS 共用 · 不消耗 AI 额度</span></div>
    {!data && !error && <p role="status" className="text-slate-400">正在核对成分权重与财务数据…</p>}
    {error && <p role="status" className="text-amber-200">{error} <button type="button" className="underline" onClick={()=>setAttempt(n=>n+1)}>重试</button></p>}
    {data?.status === "unsupported" && <p>{data.message}</p>}
    {data?.status === "ready" && <>
      <p className="text-slate-300">{data.index} · 前十大样本，占全指数 {data.sample_weight.toFixed(2)}% · <a className="text-cyan-300 underline" href={data.source} target="_blank" rel="noreferrer">权重披露 {data.weight_date}</a></p>
      <p className="text-sm"><strong>样本基本面：{data.score == null ? "资料不足" : `${data.score} / 100`}</strong><span className="ml-3 text-cyan-200">{direction[data.direction]}</span></p>
      <p className="text-slate-300">已评分 {data.dimensions.length - pending.length}/{data.dimensions.length} 项{pending.length > 0 && <>；待补：{pending.map(d => d.title).join("、")}。展开各项可查看缺哪些数据。</>}</p>
      <div className="divide-y divide-slate-800">{data.dimensions.map(d=><details key={d.key} className="py-2"><summary className="cursor-pointer text-slate-200">{d.title}（{d.weight}%） · <strong>{d.score ?? "资料不足"}</strong><span className="ml-2 text-slate-400">{d.evidence.length} 只 · 占全指数 {d.coverage.toFixed(2)}%</span></summary>
        <p className="my-2 text-slate-400">{d.basis}</p>
        {d.sample_coverage_pct != null && data.min_sample_coverage_pct != null && <p className={d.score == null ? "text-amber-200" : "text-slate-400"}>
          有效数据覆盖样本权重 {d.sample_coverage_pct.toFixed(2)}%（计分门槛 {data.min_sample_coverage_pct}%）。
        </p>}
        {d.gaps && d.gaps.length > 0 && <ul aria-label="未计入的成分股及原因" className="my-2 space-y-1 text-slate-300">{d.gaps.map(g => <li key={g.reason}><span className="font-medium">{g.members.join("、")}</span>：{g.reason}</li>)}</ul>}
        {!d.gaps && d.score == null && <p className="text-amber-200">可比数据未达到计分门槛。</p>}
        <ul className="space-y-2">{d.evidence.map(e=><li key={e.symbol} className="border-l border-slate-700 pl-3"><strong>{e.symbol}</strong> · 权重 {e.weight_pct.toFixed(2)}% · {e.previous!=null && e.previous!==e.score ? `${e.previous} → ` : ""}{e.score} 分<p>{e.reason}</p><p className="text-slate-400">{e.source} · {e.period}{e.filing && <> · <a className="text-cyan-300 underline" href={e.filing.url} target="_blank" rel="noreferrer" title={e.filing.title}>SEC 原文（披露 {e.filing.date}）</a></>}</p></li>)}</ul>
      </details>)}</div>
      <p className="text-slate-400">观测于 {data.as_of} UTC。单项至少覆盖样本权重的一半才计分，五项齐全才给总分。50 为中性，非胜率；不计 ETF 涨跌，不触发交易。</p>
    </>}
  </section>;
}
