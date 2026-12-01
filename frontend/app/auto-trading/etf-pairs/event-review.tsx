import { useEffect, useState } from "react";
import { localAgentGet } from "@/lib/local-agent-api";
import { MajorEventsCard, type MajorEvents } from "./major-events";

const labels = {single: "单类信号", aligned: "多类同向", mixed: "利多利空并存", none: "无方向依据"} as const;
const periods = [1,3,5] as const;
type State = keyof typeof labels;
type Period = typeof periods[number];
type Group = {mature:number; directional:number; hits:number; always_up_hits:number; mean_return_pct:number|null};
type Row = {generated_at:string; entry_at:string; ends:Record<Period,string>; panel:MajorEvents; returns:Record<Period,{status:"pending"|"missing"|"ready"; pct:number|null}>};
type Report = {benchmark:string; source:string; as_of:string; warning:string|null; rows:Row[]; groups:Record<State, Record<Period,Group>>; limit:number};
const percent = (n:number|null) => n == null ? "—" : `${n.toFixed(2)}%`;
const rate = (hits:number,n:number) => n ? `${(100*hits/n).toFixed(0)}%（${hits}/${n}）` : "—";
const date = (s:string) => new Date(s).toLocaleString("zh-CN", {timeZone:"America/New_York",hour12:false});

export function ReviewBody({data,period}:{data:Report;period:Period}) {
  if (!data.rows.length) return <p className="text-slate-400">还没有评分快照。下次完成重大事件评分后开始记录，不倒填历史。</p>;
  return <><p>标的：NYSE Semiconductor Index（{data.benchmark}） · 行情：{data.source} · 最近 {data.rows.length} 份快照（最多 {data.limit} 份）</p>
    {data.warning && <p className="text-amber-200">{data.warning}</p>}
    <div className="overflow-x-auto"><table className="w-full whitespace-nowrap text-left"><caption className="sr-only">第 {period} 个交易日的分组表现</caption><thead className="text-slate-400"><tr>{["证据类型","有行情样本","平均指数涨跌","方向命中率","同期始终看涨"].map(h=><th className="py-2 pr-3" key={h}>{h}</th>)}</tr></thead><tbody>
      {(Object.keys(labels) as State[]).map(k=>{const g=data.groups[k][period]; return <tr key={k} className="border-t border-slate-800"><th className="py-2 pr-3">{labels[k]}</th><td>{g.mature}</td><td>{percent(g.mean_return_pct)}</td><td>{rate(g.hits,g.directional)}</td><td>{rate(g.always_up_hits,g.directional)}</td></tr>;})}
    </tbody></table></div>
    <p className="text-slate-400">命中率与「始终看涨」使用同一批有方向、已到期且有行情的样本；平盘两者均不命中。50 分和无评分不预测方向。不同新闻的观察期可能重叠，不能视为独立验证。</p>
    <details><summary className="cursor-pointer text-cyan-300">逐条核对评分、证据和涨跌</summary><ul className="divide-y divide-slate-800">{data.rows.map((r,i)=>{const out=r.returns[period]; return <li className="py-2" key={`${r.generated_at}:${i}`}><details><summary className="cursor-pointer">{date(r.generated_at)} 美东 · {r.panel.score == null ? "未评分" : `${r.panel.score} 分`} · {out.status === "ready" ? percent(out.pct) : out.status === "pending" ? "未到期" : "缺指数行情"}</summary><p className="mt-2">观察起点 {date(r.entry_at)} → 第 {period} 个交易日收盘 {date(r.ends[period])}（美东）</p><MajorEventsCard data={r.panel}/></details></li>;})}</ul></details></>;
}

export function EventReview({revision}:{revision?:string}) {
  const [visible,setVisible]=useState(false), [version,setVersion]=useState(0), [period,setPeriod]=useState<Period>(1);
  const [data,setData]=useState<Report>(), [error,setError]=useState(""), [busy,setBusy]=useState(false);
  useEffect(()=>{ if(!visible) return; let active=true; setBusy(true); setError(""); setData(undefined);
    localAgentGet<Report>("/auto-trader/pair-research/event-review",{cacheTtlMs:0, timeoutMs:30000, retries:0})
      .then(v=>{if(active)setData(v);}).catch(e=>{if(active)setError(e instanceof Error?e.message:"无法读取评分复盘");}).finally(()=>{if(active)setBusy(false);});
    return ()=>{active=false;};
  },[visible,version,revision]);
  return <section className="space-y-2 rounded-lg border border-slate-800 p-3 text-xs" aria-label="重大事件评分复盘"><button type="button" aria-expanded={visible} className="text-sm font-semibold" onClick={()=>setVisible(v=>!v)}>{visible?"▾":"▸"} 重大事件评分复盘</button>
    {visible && <><p className="text-slate-400">从评分完成后的下一完整常规交易分钟起算，休市顺延至开盘；入场当日为第 1 个交易日。只看指数，不重跑 AI。</p><div className="flex flex-wrap items-center gap-3"><label>观察期 <select className="rounded bg-slate-900 p-1" value={period} onChange={e=>setPeriod(Number(e.target.value) as Period)}>{periods.map(n=><option key={n} value={n}>{n} 个交易日</option>)}</select></label><button type="button" className="text-cyan-300 underline" disabled={busy} onClick={()=>setVersion(v=>v+1)}>刷新复盘</button></div>
    <div aria-live="polite" className="space-y-2">{busy && <p>正在读取记录与指数行情…</p>}{error && <p className="text-amber-200">{error}</p>}{data && <ReviewBody data={data} period={period}/>}</div></>}
  </section>;
}
