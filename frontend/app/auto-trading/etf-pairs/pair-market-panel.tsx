"use client";
import { memo, useEffect, useMemo, useState } from "react";
import dynamic from "next/dynamic";
import useSWR from "swr";
import { localAgentGet } from "@/lib/local-agent-api";
import { usePairQuotes } from "./use-pair-quotes";
import { pairChartWindow, barsFor, candleTime, marketSymbol, marketTime, validQuote, type Candle, type Chart, type Market, type Period, type Quote } from "./pair-market-data";

const CandleChart = dynamic(() => import("echarts-for-react"), { ssr: false });
const periods: Record<Period,string> = { "1m":"1 分钟", "5m":"5 分钟", "15m":"15 分钟", "1d":"日线" };
const currencies = { us:"USD", hk:"HKD", cn:"CNY" };
const opts = { keepPreviousData:false, refreshWhenHidden:false, refreshWhenOffline:false, revalidateOnFocus:true, dedupingInterval:5000, errorRetryInterval:30000, errorRetryCount:2 };
const get = <T,>(url: string) => localAgentGet<T>(url, { timeoutMs:20000, retries:0, cacheTtlMs:0 });
const price = (n: number) => n.toLocaleString("en-US", { minimumFractionDigits:2, maximumFractionDigits:n < 1 ? 4 : 3 });

const LegChart = memo(function LegChart({symbol,market,period,extendedSession=false}:{symbol:string; market:Market; period:Period; extendedSession?:boolean}) {
  const key = `/auto-trader/market-chart?symbol=${encodeURIComponent(symbol)}&period=${period}`;
  const {data,error,isLoading,mutate} = useSWR(key, get<Chart>, { ...opts, refreshInterval:period === "1d" ? 60000 : 15000 });
  const bars = useMemo(() => barsFor(data,symbol,period), [data,symbol,period]);
  const sessionNote = !extendedSession ? null : period === "1d" ? "日线按交易日聚合，无法区分盘前、盘后和夜盘。" : data?.source === "market_data" ? "已请求券商全时段 K 线；实际可见时段取决于行情权限及上游返回。" : data?.source ? "当前为备用行情源，可能仅含常规时段数据，不保证覆盖盘前、盘后和夜盘。" : "正在读取全时段 K 线…";
  return <><ChartBody {...{symbol,market,period,bars,error,isLoading}} retry={()=>void mutate()}/>{sessionNote && <p className="text-xs text-slate-400">{sessionNote}</p>}</>;
});

type ChartBodyProps = {symbol:string; market:Market; period:Period; bars:Candle[]; error?:unknown; isLoading:boolean; retry:()=>void};
function ChartBody({symbol,market,period,bars:history,error,isLoading,retry}:ChartBodyProps) {
  const {bars,ma20,ma60} = useMemo(() => pairChartWindow(history), [history]);
  const option = useMemo(() => ({ animation:false, backgroundColor:"transparent", grid:{left:7,right:15,top:12,bottom:5,containLabel:true},
    tooltip:{trigger:"axis",renderMode:"richText",confine:true,axisPointer:{type:"cross"}},
    xAxis:{type:"category",data:bars.map(b => candleTime(b.date,market,period)),axisLabel:{color:"#94a3b8",hideOverlap:true,formatter:(s:string) => period === "1d" ? s.slice(5,10) : s.slice(11,16)},axisLine:{lineStyle:{color:"#475569"}}},
    yAxis:{type:"value",scale:true,axisLabel:{color:"#94a3b8"},splitLine:{lineStyle:{color:"#263143"}}},
    series:[{type:"candlestick",name:symbol,data:bars.map(b=>[b.open,b.close,b.low,b.high]),itemStyle:{color:"#f87171",borderColor:"#f87171",color0:"#34d399",borderColor0:"#34d399"}},
      ...[{name:"MA20",color:"#fbbf24",data:ma20,style:"solid"},{name:"MA60",color:"#a78bfa",data:ma60,style:"dashed"}].map(({name,color,data,style}) => ({
        name, type:"line", data, showSymbol:false, connectNulls:false, z:4, itemStyle:{color}, lineStyle:{color,width:2,type:style},
        tooltip:{valueFormatter:(v:unknown)=>typeof v === "number" && Number.isFinite(v) ? price(v) : "—"},
      }))]
  }), [bars,ma20,ma60,market,period,symbol]);
  const last = bars.at(-1);
  return <div className="min-w-0" aria-label={`${symbol} ${periods[period]} K 线`}>
    {last ? <><p className="text-xs text-slate-400">末根 {candleTime(last.date,market,period)} · 开 {price(last.open)}　高 {price(last.high)}　低 {price(last.low)}　收 {price(last.close)}</p>
      <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums" aria-label="收盘价简单移动平均线">
        <span className="text-amber-300"><span aria-hidden="true" className="mr-1 inline-block w-4 align-middle border-t-2 border-amber-400"/>MA20：{ma20.at(-1) != null ? price(ma20.at(-1)!) : "不足 20 根"}</span>
        <span className="text-violet-300"><span aria-hidden="true" className="mr-1 inline-block w-4 align-middle border-t-2 border-dashed border-violet-400"/>MA60：{ma60.at(-1) != null ? price(ma60.at(-1)!) : "不足 60 根"}</span>
      </div><CandleChart option={option} style={{height:205,width:"100%"}} notMerge /></> : null}
    {(!last || Boolean(error)) && <p className="py-2 text-xs text-slate-400">{isLoading ? "正在读取 K 线…" : error && last ? "K 线更新失败，保留上次数据。" : "暂无该周期的 K 线，请检查行情权限或切换周期。"} {!isLoading && <button className="text-cyan-300 underline" type="button" onClick={retry}>重试</button>}</p>}
  </div>;
}

type Legs = { market:Market; longSymbol:string; shortSymbol:string };
type PublicQuotes = { items:Quote[]; refresh_interval_seconds?:number };
type Reference = {kind:"unmapped"} | {kind:"stock"; target:string; quote_symbol:string} |
  {kind:"index"; target:string; index_symbol:string; quote_symbol:string; index_feed:boolean};
function MarketView({market,longSymbol,shortSymbol}:Legs) {
  const refKey = longSymbol && shortSymbol ? `/auto-trader/pair-reference?${new URLSearchParams({market,long_symbol:longSymbol,short_symbol:shortSymbol})}` : null;
  const lookup = useSWR(refKey, get<Reference>, {...opts, dedupingInterval:60000});
  const ref = lookup.data && lookup.data.kind !== "unmapped" ? lookup.data : undefined;
  // A user's choice wins even if the metadata arrives after they click a leg.
  const [choice,setLeg] = useState<number|null>(null);
  const leg = choice ?? (ref ? 2 : longSymbol ? 0 : 1);
  const [referenceMode,setReferenceMode] = useState<"index"|"proxy">("index");
  const [period,setPeriod] = useState<Period>("1m");
  const legs = ref ? [longSymbol,shortSymbol,ref.quote_symbol] : [longSymbol,shortSymbol];
  const index = ref?.kind === "index" ? ref : undefined;
  const indexChartSelected = leg === 2 && !!index && referenceMode === "index" && index.index_feed;
  const indexKey = index?.index_feed ? `/auto-trader/pair-index-chart?${new URLSearchParams({symbol:index.index_symbol,period})}` : null;
  const indexData = useSWR(indexKey, get<Chart>, {...opts, refreshInterval:indexChartSelected ? period === "1d" ? 60000 : 30000 : 0});
  const indexBars = useMemo(()=> indexKey && index ? barsFor(indexData.data,index.index_symbol,period) : [], [indexKey,index,indexData.data,period]);
  const lastIndex = indexBars.at(-1);
  const waitingIndex = Boolean(indexKey && indexData.isLoading && !lastIndex);
  const unique = [...new Set(legs.filter(Boolean))];
  const feed = usePairQuotes(unique.join(","), true);
  // A successful subscription need not contain a last price (depth only / outside session).
  // Keep the public snapshot explicitly labelled until that particular leg has a push quote.
  const missing = unique.filter(s => !validQuote(feed.quotes[s]));
  const params = new URLSearchParams({source:"public"}); missing.forEach(s=>params.append("symbols",s));
  const {data,error,isLoading} = useSWR(missing.length && feed.mode !== "connecting" ? `/auto-trader/live-quotes?${params}` : null, get<PublicQuotes>, { ...opts, refreshInterval:(r?:PublicQuotes)=>Math.max(15000,Math.min(120000,(r?.refresh_interval_seconds ?? 30)*1000)) });
  const selected = leg === 2 && index ? indexChartSelected ? index.index_symbol : index.quote_symbol : legs[leg] || longSymbol || shortSymbol;
  const chartTitle = leg !== 2 || !ref ? selected : ref.kind === "stock" ? `跟踪标的 · ${ref.target}` :
    indexChartSelected ? `${ref.target} · ${ref.index_symbol} 指数（常规时段）` : `${ref.target} · ${ref.quote_symbol} 延长时段代理（ETF 价格）`;
  const referenceLiveQuote = index ? feed.quotes[index.quote_symbol] : undefined;
  const referenceQuote = validQuote(referenceLiveQuote) ? referenceLiveQuote : data?.items?.find(item=>item.symbol === index?.quote_symbol);
  const validReferenceQuote = validQuote(referenceQuote) ? referenceQuote : undefined;
  const indexAsOf = lastIndex ? period === "1d" ? lastIndex.date.slice(0,10) : marketTime(lastIndex.date,market) : "";
  return <>
    <div className={`grid grid-cols-1 gap-2 ${ref ? "@md:grid-cols-3" : "@xs:grid-cols-2"}`}>{legs.map((s,i)=>{
      const live = feed.quotes[s];
      const q = validQuote(live) ? live : data?.items?.find(item=>item.symbol === s);
      const available = validQuote(q);
      const pct = available && typeof q.change_pct === "number" && Number.isFinite(q.change_pct) ? q.change_pct : null;
      const label = i === 0 ? "做多 ETF" : i === 1 ? "做空 ETF" : "跟踪标的";
      if (i === 2 && index) return <div key="index" className="min-w-0 rounded-lg border border-slate-700/70 p-3">
        <span className="mb-1 block text-xs text-slate-400">跟踪标的 · {index.target}</span>
        <button type="button" disabled={!index.index_feed} aria-pressed={leg===2 && indexChartSelected} onClick={()=>{setLeg(2);setReferenceMode("index");}} className={`flex w-full min-w-0 items-center justify-between gap-2 border-b border-slate-700/70 py-2 text-left ${!index.index_feed ? "cursor-not-allowed opacity-60" : ""} ${leg===2 && indexChartSelected ? "text-cyan-200" : "text-slate-200"}`}>
          <span className="min-w-0"><span className="block text-xs">{index.index_symbol} 指数 · 常规时段</span><span className="block truncate text-[11px] text-slate-400">{lastIndex ? `末根 ${indexAsOf} · 指数点位` : waitingIndex ? "正在读取指数…" : index.index_feed ? "点击查看指数 K 线" : "未配置指数行情源"}</span></span>
          <strong className="shrink-0 text-sm tabular-nums">{lastIndex ? `${price(lastIndex.close)} 点` : "—"}</strong>
        </button>
        <button type="button" aria-pressed={leg===2 && !indexChartSelected} onClick={()=>{setLeg(2);setReferenceMode("proxy");}} className={`flex w-full min-w-0 items-center justify-between gap-2 pt-2 text-left ${leg===2 && !indexChartSelected ? "text-cyan-200" : "text-slate-200"}`}>
          <span className="min-w-0"><span className="block text-xs">{index.quote_symbol} 代理 · 延长时段（ETF 价格）</span><span className="block truncate text-[11px] text-slate-400">{validReferenceQuote ? `${validReferenceQuote.source_label || (referenceLiveQuote ? "Longbridge 推送" : "备用行情")} · ${marketTime(validReferenceQuote.updated_at || validReferenceQuote.as_of,market)}` : "等待 QQQ 行情"}</span></span>
          <strong className="shrink-0 text-sm tabular-nums">{validReferenceQuote ? `${price(validReferenceQuote.last)} ${currencies[market]}` : "—"}</strong>
        </button>
      </div>;
      return <button type="button" key={i} aria-pressed={i===leg} aria-label={`查看${label} ${s} K 线`} disabled={!s} onClick={()=>setLeg(i)} className={`min-w-0 rounded-lg border p-3 text-left ${i===leg ? "border-cyan-500/70 bg-cyan-950/25" : "border-slate-700/70"}`}>
        <span className="block text-xs text-slate-400">{label} · {s || "未选择"}</span>
        <span className="my-1 flex flex-wrap items-baseline gap-2"><strong className="text-lg tabular-nums">{available ? price(q.last) : "—"}</strong><small>{currencies[market]}</small><span className={`text-xs ${pct === null || pct === 0 ? "text-slate-400" : pct > 0 ? "text-red-400" : "text-emerald-400"}`}>{pct === null ? "涨跌幅 —" : `${pct>0?"+":""}${pct.toFixed(2)}%`}</span></span>
        <span className="block text-xs text-slate-400">{!s ? "请输入有效代码" : validQuote(live) ? `长桥推送 · 接收于 ${marketTime(live.updated_at,market)}` : available ? `${q.source_label || "公共行情"}（备用，可能延迟）· 数据时间 ${marketTime(q.as_of,market)}${error ? " · 更新失败" : ""}` : isLoading || feed.mode === "connecting" ? "正在获取报价…" : "暂无报价，等待行情更新"}</span>
      </button>;
    })}</div>
    <div className="flex flex-wrap items-center justify-between gap-2"><strong className="text-sm">{chartTitle} · K 线</strong><div className="flex gap-1" aria-label="K 线周期">{(Object.keys(periods) as Period[]).map(p=><button type="button" key={p} aria-pressed={period===p} onClick={()=>setPeriod(p)} className={`rounded px-2 py-1 text-xs ${period===p ? "bg-cyan-900 text-cyan-100" : "text-slate-400"}`}>{periods[p]}</button>)}</div></div>
    {indexChartSelected ? lastIndex ? <ChartBody symbol={selected} market={market} period={period} bars={indexBars} isLoading={false} error={indexData.error} retry={()=>void indexData.mutate()}/> : waitingIndex ? <p className="text-xs text-slate-400">正在读取指数 K 线…</p> : <p className="text-xs text-amber-300">暂无 {index?.index_symbol} 指数 K 线。可切换上方 QQQ 延长时段代理查看 ETF 价格。 <button type="button" className="text-cyan-300 underline" onClick={()=>void indexData.mutate()}>重试</button></p> : <LegChart symbol={selected} market={market} period={period} extendedSession={leg===2 && !!index}/>}
    {refKey && !ref && <p className="text-xs text-slate-400">{lookup.error ? <>跟踪标的读取失败。<button type="button" className="text-cyan-300 underline" onClick={()=>void lookup.mutate()}>重试</button></> : lookup.isLoading ? "正在识别共同跟踪标的…" : "未识别到这组 ETF 的共同跟踪标的，仅展示两只 ETF。"}</p>}
    <p className="text-xs text-slate-400">{market === "us" ? "美东时间" : market === "hk" ? "香港时间" : "北京时间"} · K 线每 {period==="1d" ? 60 : lastIndex || waitingIndex ? 30 : 15} 秒查询，休市或行情延迟时以末根时间为准。红涨绿跌。</p>
  </>;
}

export function PairMarketPanel({market,longSymbol,shortSymbol}:Legs) {
  const long = marketSymbol(longSymbol,market), short = marketSymbol(shortSymbol,market);
  const selection = JSON.stringify([market,long,short]);
  const [settled,setSettled] = useState("");
  const [visible,setVisible] = useState(false);
  useEffect(()=>{ const timer=window.setTimeout(()=>setSettled(selection),650); return ()=>window.clearTimeout(timer); },[selection]);
  useEffect(()=>{const update=()=>setVisible(!document.hidden && navigator.onLine); update(); document.addEventListener("visibilitychange",update); window.addEventListener("online",update); window.addEventListener("offline",update);return ()=>{document.removeEventListener("visibilitychange",update);window.removeEventListener("online",update);window.removeEventListener("offline",update);};},[]);
  return <section className="col-span-full min-w-0 space-y-3 rounded-lg border border-slate-700/70 bg-slate-950/40 p-3"><div className="flex flex-wrap items-baseline justify-between gap-1"><h3 className="text-sm font-semibold">配对行情</h3><span className="text-xs text-slate-400">点击报价卡切换 K 线</span></div>
    {visible && selection===settled && (long || short) ? <MarketView key={selection} market={market} longSymbol={long} shortSymbol={short}/> : <p className="text-xs text-slate-400">{!long && !short ? "请输入与所选市场匹配的 ETF 代码。" : !visible ? "行情已暂停，页面可见且联网后恢复。" : "正在切换标的…"}</p>}
  </section>;
}
