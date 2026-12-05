"use client";

import { useEffect, useId, useState } from "react";
import useSWR from "swr";
import { localAgentGet } from "@/lib/local-agent-api";
import { markets, normalizeSymbol, useCalendarHoldings, useCalendarSound, type Market } from "@/lib/finance-calendar-preferences";
import styles from "./finance-calendar.module.css";

type Entry = { market?: Exclude<Market, "ALL">; featured?: boolean; symbol?: string | null; id: string; title: string; start: string; end: string; day: string; precision: "exact" | "day" | "before" | "after"; source: string; url: string; stale: boolean };
type Feed = { market_status?: Partial<Record<Market, "ok" | "loading" | "delayed">>; as_of: string; window_end: string; status: "ok" | "loading" | "delayed"; events: Entry[]; sources: Record<string, { state: string; last_success: string | null }> };
const minute = 60000;
const ranges = {
  "48h": { hours: 48, label: "未来 48 小时" },
  "7d": { hours: 168, label: "未来一周" },
} as const;
type CalendarRange = keyof typeof ranges;
const preferenceKey = "finance-calendar-window";
const fmt = (zone: string) => new Intl.DateTimeFormat("zh-CN", { timeZone: zone, month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
const bj = fmt("Asia/Shanghai");
const zones = { US: "America/New_York", CN: "Asia/Shanghai", HK: "Asia/Hong_Kong", JP: "Asia/Tokyo", SG: "Asia/Singapore", UK: "Europe/London", DE: "Europe/Berlin", AU: "Australia/Sydney" };
const localFormats = Object.fromEntries(Object.entries(zones).map(([market, zone]) => [market, fmt(zone)]));
const marketTime = (e: Entry) => !e.market || e.market === "US" ? "美东" : markets[e.market];
function schedule(e: Entry) {
  if (e.precision === "exact") return `${bj.format(Date.parse(e.start))} 北京`;
  return `${e.source === "AMD 投资者关系" ? "公司排期" : "预计"} · ${marketTime(e)} ${e.day.slice(5)} ${{ before: "盘前", after: "盘后", day: "时间待定" }[e.precision]}`;
}
function relative(e: Entry, now: number, offline: boolean) {
  if (e.stale || offline) return "排期待复核";
  if (e.precision !== "exact") return e.source === "AMD 投资者关系" ? "公司排期" : "预计排期";
  const mins = Math.ceil((Date.parse(e.start) - now) / minute);
  if (mins <= 0) return "已到预定时间，待确认";
  return mins < 60 ? `${mins} 分钟后` : `${Math.floor(mins / 60)} 小时${mins % 60 ? ` ${mins % 60} 分` : ""}后`;
}
const fetchFeed = (path: string) => localAgentGet<Feed>(path, { cacheTtlMs: 0, retries: 0, timeoutMs: 5000 });

export function FinanceCalendar() {
  const [now, setNow] = useState(0), [paused, setPaused] = useState(false), [expanded, setExpanded] = useState(false);
  const [range, setRange] = useState<CalendarRange | null>(null);
  const [market, setMarket] = useState<Market>("ALL");
  const [personal, setPersonal] = useState(false);
  const holdings = useCalendarHoldings(personal);
  const selected = range ?? "48h";
  const { hours, label: rangeLabel } = ranges[selected];
  useEffect(() => {
    let initial: CalendarRange = "48h";
    try {
      const savedMarket = window.localStorage.getItem("finance-calendar-market");
      if (savedMarket && Object.hasOwn(markets, savedMarket)) setMarket(savedMarket as Market);
      setPersonal(window.localStorage.getItem("finance-calendar-personal") === "on");
      if (window.localStorage.getItem(preferenceKey) === "7d") initial = "7d";
    } catch { /* Storage may be unavailable. */ }
    setRange(initial);
  }, []);
  function savePreference(key: string, value: string) {
    try { window.localStorage.setItem(key, value); } catch { /* Session choice still works. */ }
  }
  function chooseRange(value: CalendarRange) {
    setRange(value);
    savePreference(preferenceKey, value);
  }
  const { data, error } = useSWR<Feed>(range && `/market/finance-calendar?scope=global&window=${range}`, fetchFeed, {
    refreshInterval: (last) => !last || last.status === "loading" || Object.values(last.market_status ?? {}).includes("loading") ? 3000 : 60000,
    dedupingInterval: 2000, errorRetryInterval: 15000, revalidateOnFocus: true,
  });
  const panelId = useId();
  useEffect(() => { setNow(Date.now()); const id = setInterval(() => setNow(Date.now()), 5000); return () => clearInterval(id); }, []);
  const offline = Boolean(error) || Boolean(data && now - Date.parse(data.as_of) > 3 * minute);
  const states = market === "ALL" ? Object.values(data?.market_status ?? {}) : [data?.market_status?.[market]];
  const delayed = offline || states.includes("delayed") || (!data?.market_status && data?.status === "delayed");
  const loading = !data || states.includes("loading") || (!data.market_status && data.status === "loading");
  const incompleteWindow = data && Date.parse(data.window_end) - Date.parse(data.as_of) < hours * 60 * minute;
  const isHeld = (e: Entry) => Boolean(personal && e.symbol && holdings.symbols?.has(normalizeSymbol(e.symbol)));
  const heldMarkets = new Set(Array.from(holdings.symbols ?? [], symbol => {
    const suffix = symbol.split(".").at(-1);
    return suffix === "SH" || suffix === "SZ" || suffix === "BJ" ? "CN" : suffix;
  }));
  const isHeldMarketEvent = (e: Entry) => personal && !e.symbol && heldMarkets.has(e.market ?? "US");
  const events = (incompleteWindow ? [] : data?.events ?? []).filter(e =>
    (market === "ALL" || market === (e.market ?? "US")) &&
    (personal ? isHeld(e) || isHeldMarketEvent(e) : e.featured !== false) && Date.parse(e.start) < now + hours * 60 * minute &&
    (e.precision === "exact" ? Date.parse(e.start) >= now - 30 * minute : Date.parse(e.end) > now));
  const sound = useCalendarSound(events, now, offline);
  const lead = events.find(e => e.precision === "exact" && !offline && !e.stale && Date.parse(e.start) > now) ?? events[0];
  const rest = events.filter(e => e !== lead);
  const urgent = lead && !offline && !lead.stale && lead.precision === "exact" && Date.parse(lead.start) > now && Date.parse(lead.start) - now <= 30 * minute;
  const empty = personal && holdings.notice ? holdings.notice : data && !data.market_status && market !== "US" ? "请更新本地日历服务以查看全球排期" : incompleteWindow ? "当前日历服务仅支持较短的时间范围，请更新本地服务" : delayed ? "日历更新延迟，暂不能确认有无事件" : loading ? `正在核对${rangeLabel}排期…` : `${rangeLabel}暂无${personal ? "持仓相关事件" : "已排期重大事件"}`;
  const title = (e: Entry) => `${isHeld(e) ? "持仓 · " : isHeldMarketEvent(e) ? "持仓市场 · " : ""}${e.market && e.market !== "US" ? markets[e.market] + " · " : ""}${e.title}`;
  const label = (e: Entry) => `${title(e)} · ${schedule(e)}${e.stale || offline ? ' · 待复核' : ''}`;
  return <section className={styles.shell} aria-label={`${rangeLabel}财经预告`} data-urgent={urgent || undefined}>
    <div className={styles.bar}>
      <div className={styles.brand}><span>财经预告</span><select aria-label="播报时间范围" value={selected} onChange={e => chooseRange(e.target.value === "7d" ? "7d" : "48h")}>
        <option value="48h">{ranges["48h"].label}</option>
        <option value="7d">{ranges["7d"].label}</option>
      </select><select aria-label="播报市场" value={market} onChange={e => {
        setMarket(e.target.value as Market); savePreference("finance-calendar-market", e.target.value);
      }}>{Object.entries(markets).map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></div>
      <div className={styles.lead} title={lead ? label(lead) : empty}>
        {lead ? <><strong>{relative(lead, now, offline)}</strong> <span>{title(lead)}</span><small>{schedule(lead)}</small></> : <span>{empty}</span>}
      </div>
      {rest.length > 0 && <div className={styles.viewport} aria-hidden="true"><div className={styles.track} style={{ animationDuration: `${Math.max(16, rest.length * 12)}s`, animationPlayState: paused || expanded ? "paused" : undefined }}>{[0,1].map(copy => <div className={styles.sequence} key={copy}>{rest.map(e => <span key={e.id}>◆　{label(e)}</span>)}</div>)}</div></div>}
      <div className={styles.controls}><button type="button" aria-pressed={personal} onClick={() => {
        setPersonal(!personal); savePreference("finance-calendar-personal", personal ? "off" : "on");
      }}>{personal ? "持仓相关 ✓" : "持仓相关"}</button><button type="button" aria-pressed={sound.on} title="有精确排期的事件将在开始前 5 分钟内提示一次" onClick={sound.toggle}>{sound.on ? "声音已开" : "开启声音"}</button>{delayed && lead && <span className={styles.warn}>更新延迟</span>}{rest.length > 0 && <button type="button" aria-pressed={paused} onClick={() => setPaused(!paused)}>{paused ? "继续" : "暂停"}</button>}<button type="button" aria-controls={panelId} aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? "收起" : "查看全部"}</button></div>
    </div>
    {sound.error && <p role="status" className={styles.caption}>{sound.error}</p>}
    {expanded && <div className={styles.details} id={panelId}>
      <div className={styles.caption}>{rangeLabel} · {markets[market]} · {personal ? "默认账户持仓财报与所在市场的重要经济数据" : "重要经济数据与重点公司财报"}</div>
      {events.length ? <ol>{events.map(e => <li key={e.id}><div><b>{title(e)}</b><small>{schedule(e)}{e.precision === "exact" ? `　/　${marketTime(e)} ${localFormats[e.market ?? "US"].format(Date.parse(e.start))}` : " · 未公布精确时刻"}</small></div><span>{relative(e,now,offline)}</span><a href={e.url} target="_blank" rel="noreferrer">{e.source} ↗</a></li>)}</ol> : <p>{empty}</p>}
      <div className={styles.caption}>来源状态 · 最后成功同步（北京时间）</div><div className={styles.health}>{Object.entries(data?.sources ?? {}).map(([name,h]) => <span key={name}>{name} · {offline ? "连接待恢复" : h.state === "ok" ? "正常" : h.state === "loading" ? "获取中" : "更新延迟"} · {h.last_success ? bj.format(Date.parse(h.last_success)) : "尚无成功记录"}</span>)}</div>
    </div>}
  </section>;
}
