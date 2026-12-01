"use client";
import { useEffect, useState } from "react";
import { localAgentPost, localAgentWebSocketUrl } from "@/lib/local-agent-api";
import { validQuote, type Quote } from "./pair-market-data";

type Feed = { mode: "connecting" | "push" | "fallback"; quotes: Record<string, Quote> };
const initial: Feed = { mode: "connecting", quotes: {} };

// Each mounted pair registers its distinct ETF and reference symbols. A one-use ticket keeps credentials out of the URL.
export function usePairQuotes(symbolsCsv: string, active: boolean) {
  const [feed, setFeed] = useState<Feed>(initial);
  useEffect(() => {
    if (!active || !symbolsCsv) return;
    const symbols = new Set(symbolsCsv.split(","));
    let disposed = false, socket: WebSocket | undefined, retry: number, deadline: number;
    const fallback = () => {
      if (disposed) return;
      window.clearTimeout(deadline);
      setFeed({ mode: "fallback", quotes: {} });
      retry = window.setTimeout(connect, 60000);
    };
    async function connect() {
      try {
        const { ticket } = await localAgentPost<{ ticket: string }>("/auto-trader/live-quote-stream/ticket", {}, { timeoutMs: 8000, retries: 0 });
        if (disposed) return;
        if (!ticket) throw Error("no ticket");
        const ws = socket = new WebSocket(localAgentWebSocketUrl(`/auto-trader/live-quote-stream?ticket=${encodeURIComponent(ticket)}`));
        deadline = window.setTimeout(() => ws.close(), 15000);
        ws.onopen = () => { if (!disposed) ws.send(JSON.stringify({ symbols: [...symbols] })); };
        ws.onmessage = ({ data }) => {
          if (disposed) return;
          try {
            const msg = JSON.parse(data);
            if (msg.type !== "ready" && msg.type !== "quote") return;
            if (msg.type === "ready" && !msg.available) { ws.close(); return; }
            window.clearTimeout(deadline);
            const rows: Quote[] = msg.type === "ready" ? msg.quotes ?? [] : [msg.quote];
            const additions = Object.fromEntries(rows.filter(q => validQuote(q) && symbols.has(q.symbol)).map(q => [q.symbol,q]));
            setFeed(old => ({ mode: "push", quotes: { ...old.quotes, ...additions } }));
          } catch { /* Ignore malformed frames, never fabricate a tick. */ }
        };
        ws.onerror = () => ws.close();
        ws.onclose = fallback;
      } catch { fallback(); }
    }
    setFeed(initial);
    void connect();
    return () => { disposed = true; window.clearTimeout(deadline); window.clearTimeout(retry); socket?.close(); };
  }, [symbolsCsv, active]);
  return feed;
}