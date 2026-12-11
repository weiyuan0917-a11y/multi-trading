"use client";

import { useEffect, useRef, useState } from "react";
import { localAgentGet } from "@/lib/local-agent-api";
import { useEntitlements } from "@/lib/use-entitlements";

export const markets = { ALL: "全球", US: "美国", CN: "中国内地", HK: "中国香港", JP: "日本", SG: "新加坡", UK: "英国", DE: "德国", AU: "澳大利亚" };
export type Market = keyof typeof markets;
export function normalizeSymbol(raw: string) {
  return raw.trim().toUpperCase().replace(/^0+(\d+\.HK)$/, "$1").replace(/^(.*?)\s*\d{6}[CP]\d+\.US$/, "$1.US");
}

type Position = {symbol?: string; code?: string; quantity?: number | string};
export function useCalendarHoldings(enabled: boolean) {
  const { username, canUse } = useEntitlements();
  const allowed = canUse("stock_auto_trading");
  const [snapshot, setSnapshot] = useState<{owner: string; symbols?: Set<string>} | null>(null);
  useEffect(() => {
    if (!enabled || !allowed || !username) { setSnapshot(null); return; }
    let closed = false;
    let timer: ReturnType<typeof setTimeout>;
    const options = {cacheTtlMs: 0, retries: 0, timeoutMs: 15000};
    async function refresh() {
      try {
        const setup = await localAgentGet<{default_account_id?: string}>("/setup/accounts", options);
        if (closed) return;
        const account = setup.default_account_id;
        const result = await localAgentGet<{positions?: Position[]; stale?: boolean; error?: unknown}>(
          `/trade/positions${account ? `?account_id=${encodeURIComponent(account)}` : ""}`, options);
        if (!Array.isArray(result.positions) || result.stale || result.error) throw new Error("unavailable");
        const symbols = new Set(result.positions.filter(p => Number.isFinite(Number(p.quantity)) && Number(p.quantity) !== 0)
          .map(p => normalizeSymbol(p.symbol || p.code || "")).filter(Boolean));
        if (!closed) setSnapshot({owner: username, symbols});
      } catch { if (!closed) setSnapshot({owner: username}); }
      if (!closed) timer = setTimeout(refresh, 60000);
    }
    void refresh();
    return () => { closed = true; clearTimeout(timer); };
  }, [allowed, enabled, username]);
  if (!enabled) return {};
  if (!allowed || !username) return {notice: "当前账户无法读取持仓"};
  if (!snapshot || snapshot.owner !== username) return {notice: "正在读取默认账户持仓…"};
  if (!snapshot.symbols) return {notice: "持仓更新失败，暂不能核对相关事件"};
  return {symbols: snapshot.symbols, notice: snapshot.symbols.size ? undefined : "默认账户暂无持仓"};
}

type AlertEvent = {id: string; start: string; precision: string; stale: boolean};
export function alertKeys(events: AlertEvent[], now: number) {
  return events.filter(e => {
    const ms = Date.parse(e.start) - now;
    return e.precision === "exact" && !e.stale && ms > 0 && ms <= 5 * 60000;
  }).map(e => `${e.id}/${e.start}`);
}

function chime(ctx: AudioContext) {
  const osc = ctx.createOscillator(), gain = ctx.createGain();
  const t = ctx.currentTime;
  osc.frequency.setValueAtTime(660, t);
  osc.frequency.setValueAtTime(880, t + 0.12);
  gain.gain.setValueAtTime(0.001, t);
  gain.gain.exponentialRampToValueAtTime(0.08, t + 0.02);
  gain.gain.exponentialRampToValueAtTime(0.001, t + 0.36);
  osc.connect(gain); gain.connect(ctx.destination);
  osc.onended = () => { osc.disconnect(); gain.disconnect(); };
  osc.start(t); osc.stop(t + 0.38);
}
export function useCalendarSound(events: AlertEvent[], now: number, offline: boolean) {
  const ctx = useRef<AudioContext | null>(null);
  const heard = useRef(new Map<string, number>());
  const [on, setOn] = useState(false), [error, setError] = useState("");
  useEffect(() => () => { const audio = ctx.current; ctx.current = null; if (audio) void audio.close().catch(() => {}); }, []);
  async function toggle() {
    if (on) { setOn(false); return; }
    try {
      const audio = ctx.current ??= new AudioContext();
      await audio.resume();
      if (ctx.current !== audio) return;
      chime(audio); setOn(true); setError("");
    } catch { setOn(false); setError("声音未开启，请检查设备后重试"); }
  }
  useEffect(() => {
    if (!on || offline || ctx.current?.state !== "running") return;
    const seen = heard.current;
    for (const [key, expiry] of seen) if (expiry <= now) seen.delete(key);
    const due = alertKeys(events, now).filter(key => !seen.has(key));
    if (due.length) {
      chime(ctx.current);
      for (const key of due) seen.set(key, now + 5 * 60000);
    }
  }, [on, now, events, offline]);
  return {on, error, toggle};
}