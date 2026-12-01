import { EventReview } from "./event-review";
import { MajorEventsCard, type MajorEvents } from "./major-events";
import { PairFundamentals, sharedSemiconductorPair } from "./pair-fundamentals";
import { PairConstituents } from "./pair-constituents";
import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";

const factors = { fundamentals: "基本面", sentiment: "市场情绪", liquidity: "流动性" } as const;
type FactorKey = keyof typeof factors;
type Factor = { score: number | null; reason: string; source: string | null };
type Leg = { symbol: string; overall: number | null } & Record<FactorKey, Factor>;
type Result = { provider?: string; model?: string; fallback_reason?: string; index_note?: {text: string; source: string}; review_save?: string; major_events?: MajorEvents; long: Leg; short: Leg; generated_at: string; cached: boolean };
type Pair = { market: "us" | "hk" | "cn"; long_symbol: string; short_symbol: string };

const jobsPath = "/auto-trader/pair-research/jobs";
type Job = { job_id: string; elapsed_seconds: number } & (
  { status: "running" } | { status: "failed"; error: string } | { status: "succeeded"; result: Result }
);

export function PairResearch({ market, long_symbol, short_symbol }: Pair) {
  const shared = sharedSemiconductorPair({market, long_symbol, short_symbol});
  const teslaPair = market === "us" && [long_symbol, short_symbol].map(s => s.trim().toUpperCase().replace(/\.US$/, "")).sort().join("/") === "TSLL/TSLQ";
  const [allowDeepSeek, setAllowDeepSeek] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [job, setJob] = useState<Job>();
  const [error, setError] = useState("");
  const alive = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const pendingId = job?.status === "running" ? job.job_id : undefined;
  const busy = submitting || !!pendingId;
  const result = job?.status === "succeeded" ? job.result : undefined;
  const message = error || (job?.status === "failed" ? job.error : "");

  useEffect(() => {
    if (!pendingId) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    async function poll() {
      try {
        const next = await localAgentGet<Job>(`${jobsPath}/${pendingId}`, { cacheTtlMs: 0, timeoutMs: 10000, retries: 1 });
        if (stopped) return;
        setJob(next);
        if (next.status === "running") timer = setTimeout(poll, 2500);
      } catch (e) {
        if (!stopped) {
          setJob(undefined);
          setError(`未能读取研究进度：${e instanceof Error ? e.message : "连接失败"}。再次点击评分可查询同一配对的任务。`);
        }
      }
    }
    timer = setTimeout(poll, 1500);
    return () => { stopped = true; clearTimeout(timer); };
  }, [pendingId]);

  async function score() {
    setSubmitting(true); setError(""); setJob(undefined);
    try {
      const next = await localAgentPost<Job>(jobsPath, { market, long_symbol, short_symbol, allow_deepseek: allowDeepSeek }, { retries: 0, timeoutMs: 10000 });
      if (alive.current) setJob(next);
    } catch (e) {
      if (alive.current) setError(e instanceof Error ? e.message : "无法发起配对 AI 评分");
    } finally { if (alive.current) setSubmitting(false); }
  }
  return <section className="space-y-3 border-t border-slate-800 pt-3 sm:col-span-full" aria-label="长桥 AI 配对研究">
    <div className="flex flex-wrap items-center gap-3">
      <button type="button" className="btn-secondary" disabled={busy || !long_symbol.trim() || !short_symbol.trim()} onClick={score}>{busy ? "AI 研究中…" : shared ? "AI 分析情绪、流动性与重大事件" : "AI 配对评分与重大事件"}</button>
      <span className="text-xs text-slate-400">未来 1–5 个交易日 · 仅供研究，不触发下单</span>
      <label className="text-xs text-slate-300"><input type="checkbox" checked={allowDeepSeek} disabled={busy} onChange={e=>setAllowDeepSeek(e.target.checked)} /> 长桥不可用时使用 DeepSeek（使用已保存的模型，可能产生 API 费用）</label>
      <Link className="text-xs text-cyan-300 underline" href="/setup#longbridge-ai">设置长桥 AI 授权</Link>
    </div>
    <div aria-live="polite">
      {!job && !submitting && !message && long_symbol.trim() && short_symbol.trim() && <p className="text-xs text-slate-400">当前事件范围：{long_symbol} / {short_symbol}。点击评分后按这组标的筛选，不会因输入 ETF 代码而调用 AI。</p>}
      {job?.status === "running" && <p className="text-sm text-slate-300">后台研究中，已用 {job.elapsed_seconds} 秒。可离开页面；返回后再次点击评分会查询同一任务。</p>}
      {message && <p className="text-sm text-amber-200">{message}</p>}
      {result && <>
        <p className="text-xs text-cyan-200">评分来源：{result.provider || "LongbridgeAI"}{result.model && ` · ${result.model}`}{result.fallback_reason && `（长桥${result.fallback_reason}，已使用备用）`}</p>
        {shared && result.index_note && <p className="text-sm text-slate-300">指数基本面解读：{result.index_note.text} <span className="text-xs text-slate-400">依据：{result.index_note.source}；不改变基本面分数。</span></p>}
        <div className="grid gap-3 md:grid-cols-2">{(["long", "short"] as const).map(side => {
          const leg = result[side];
          return <article key={side} className="space-y-2 rounded-lg bg-slate-900/70 p-3">
            <div className="flex flex-wrap justify-between gap-2 text-sm"><strong>{side === "long" ? "多头腿" : "反向腿"} · {leg.symbol}</strong>{!shared && <span className="text-cyan-200">综合：{leg.overall === null ? "资料不足" : `${leg.overall} / 100`}</span>}</div>
            {(Object.keys(factors) as FactorKey[]).filter(key => !shared || key !== "fundamentals").map(key => <div key={key} className="border-t border-slate-800 pt-2 text-xs">
              <div className="flex justify-between text-slate-200"><span>{factors[key]}</span><strong>{leg[key].score ?? "资料不足"}</strong></div>
              <p className="mt-1 break-words text-slate-300">{leg[key].reason}</p>
              {leg[key].source && <p className="break-words text-slate-400">AI 引用：{leg[key].source}</p>}
            </div>)}
          </article>;
        })}</div>
        {result.major_events && <MajorEventsCard data={result.major_events} />}
        <p className="mt-2 text-xs text-slate-400">生成于 {new Date(result.generated_at).toLocaleString()}（本地时间）{result.cached ? " · 15 分钟内缓存" : ""}。50 分为中性，高分表示更有利于持有该腿{shared ? "；不与指数基本面合并。" : "；三项齐全时取等权平均。"}</p>
      </>}
    </div>
    {shared && result?.review_save === "unavailable" && <p className="text-xs text-amber-200">本次评分已生成，但复盘记录保存失败。</p>}
    {shared && <EventReview revision={result?.generated_at} />}
    {shared && <PairFundamentals market={market} long_symbol={long_symbol} short_symbol={short_symbol} />}
    {teslaPair ? <p className="text-xs text-slate-400">共同标的：特斯拉（TSLA.US）。基本面与重大事件分析特斯拉，流动性分别看两只 ETF；不展示指数成分股表。</p>
      : <PairConstituents market={market} long_symbol={long_symbol} short_symbol={short_symbol} autoLoad={!!result} />}
  </section>;
}
