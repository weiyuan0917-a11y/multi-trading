export type Market = "us" | "hk" | "cn";
export type Period = "1m" | "5m" | "15m" | "1d";
export type Quote = { symbol: string; available?: boolean; last?: number | null; change_pct?: number | null; as_of?: string; updated_at?: string; source_label?: string };
export type Candle = { date: string; open: number; high: number; low: number; close: number };
export type Chart = { symbol: string; period: string; source?: string; items?: Candle[] };

export function marketSymbol(raw: string, market: Market) {
  const s = raw.trim().toUpperCase();
  if (market === "us" && /^[A-Z][A-Z0-9-]{0,9}(?:\.[A-Z])?(?:\.US)?$/.test(s)) return s.endsWith(".US") ? s : s + ".US";
  if (market === "hk" && /^\d{1,5}(\.HK)?$/.test(s)) return String(Number(s.split(".")[0])) + ".HK";
  if (market === "cn" && /^\d{6}\.(SH|SZ)$/.test(s)) return s;
  return "";
}

export function goodPrice(n: unknown): n is number { return typeof n === "number" && Number.isFinite(n) && n > 0; }
export function validQuote(q?: Quote): q is Quote & { last: number } { return !!q?.available && goodPrice(q.last); }
export function barsFor(data: Chart | undefined, symbol: string, period: Period) {
  if (data?.symbol !== symbol || data.period !== period || !Array.isArray(data.items)) return [];
  const bars = new Map<string, Candle>();
  for (const b of data.items) {
    if (b && typeof b.date === "string" && /^\d{4}-\d{2}-\d{2}/.test(b.date) && [b.open,b.high,b.low,b.close].every(goodPrice) && b.low <= Math.min(b.open,b.close) && b.high >= Math.max(b.open,b.close)) bars.set(b.date, b);
  }
  return [...bars.values()].sort((a,b) => a.date.localeCompare(b.date));
}
// Keep up to 59 off-screen closes so the left edge has the same MA as the full chart.
export function pairChartWindow(history: Candle[]) {
  const visibleCount = 80;
  const recent = history.slice(-(visibleCount + 59));
  const start = Math.max(0, recent.length - visibleCount);
  function average(length: 20 | 60) {
    let sum = 0;
    return recent.map((bar, i) => {
      sum += bar.close;
      if (i >= length) sum -= recent[i - length].close;
      return i + 1 < length ? null : sum / length;
    }).slice(start);
  }
  return { bars: recent.slice(start), ma20: average(20), ma60: average(60) };
}
const zones = { us: "America/New_York", hk: "Asia/Hong_Kong", cn: "Asia/Shanghai" };
const clocks = new Map<Market, Intl.DateTimeFormat>();
export function marketTime(raw: string | undefined, market: Market) {
  if (!raw) return "—";
  if (!/(?:Z|[+-]\d\d:\d\d)$/i.test(raw)) return raw.replace("T", " ").split(".")[0]; // Preserve source wall time when no offset was supplied.
  const date = new Date(raw);
  if (!Number.isFinite(date.getTime())) return "—";
  if (!clocks.has(market)) clocks.set(market,new Intl.DateTimeFormat("sv-SE", {timeZone:zones[market], year:"numeric",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit",second:"2-digit",hourCycle:"h23"}));
  return clocks.get(market)!.format(date);
}
// Intraday history uses UTC-naive ISO timestamps; daily bars carry the trading date.
export function candleTime(raw:string, market:Market, period:Period) {
  if (period === "1d") return raw.slice(0,10);
  return marketTime(/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/.test(raw) ? raw.replace(" ","T") + "Z" : raw, market);
}
