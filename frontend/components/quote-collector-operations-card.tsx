"use client";

import Link from "next/link";
import { Play, RefreshCw, Square } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";
import { StatusBadge } from "@/components/ui/status-badge";

type CollectorRuntime = {
  worker_running?: boolean;
  pid?: number | null;
  state?: string;
  state_severity?: string;
  runtime_status?: string | null;
  runtime?: { updated_at?: string; last_error?: string | null };
};

type ProcessResponse = { runtime?: CollectorRuntime; error?: string };

const API_BASE = "/strategy/qqq-0dte/quote-collector";

function runtimeLabel(runtime: CollectorRuntime | null): string {
  if (!runtime?.worker_running) return "已停止";
  if (runtime.state === "running_error" || runtime.runtime_status === "error") return "运行异常";
  if (runtime.state === "running_idle" || String(runtime.runtime_status || "").startsWith("idle")) return "等待采集窗口";
  return "运行中";
}

function runtimeTone(runtime: CollectorRuntime | null): "success" | "warning" | "danger" | "neutral" {
  if (!runtime?.worker_running) return "neutral";
  if (runtime.state === "running_error" || runtime.runtime_status === "error") return "danger";
  if (runtime.state === "running_idle" || String(runtime.runtime_status || "").startsWith("idle")) return "warning";
  return "success";
}

export function QuoteCollectorOperationsCard() {
  const [runtime, setRuntime] = useState<CollectorRuntime | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState<"" | "refresh" | "start" | "stop">("");
  const inFlight = useRef(false);

  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy("refresh");
    setError("");
    try {
      const response = await localAgentGet<ProcessResponse>(`${API_BASE}/process-status`, { cacheTtlMs: 0, retries: 0, timeoutMs: 8000 });
      setRuntime(response?.runtime || null);
    } catch (reason: unknown) {
      setRuntime(null);
      setError(reason instanceof Error ? reason.message : "采集器状态读取失败");
    } finally {
      inFlight.current = false;
      setBusy("");
    }
  }, []);

  const action = useCallback(async (kind: "start" | "stop") => {
    setBusy(kind);
    setError("");
    setMessage("");
    try {
      await localAgentPost(`${API_BASE}/${kind}`, {}, { retries: 0, timeoutMs: 30000 });
      setMessage(kind === "start" ? "采集器启动请求已提交" : "采集器停止请求已提交");
      await refresh();
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "采集器操作失败");
    } finally {
      setBusy("");
    }
  }, [refresh]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, 15_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const running = runtime?.worker_running === true;
  return (
    <section className="panel space-y-4 border-violet-400/25 bg-violet-400/[0.035]" aria-labelledby="collector-operations">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div><div className="flex items-center gap-2"><h2 id="collector-operations" className="section-title">采集器运行控制</h2><StatusBadge tone={runtimeTone(runtime)}>{busy === "refresh" ? "读取中" : runtimeLabel(runtime)}</StatusBadge></div><p className="mt-1 text-xs leading-relaxed text-slate-400">只负责进程启停和运行状态；标的池、DTE 范围与质量配置请前往策略中心。</p></div>
        <button type="button" className="btn-secondary inline-flex items-center gap-1.5 text-xs" onClick={() => void refresh()} disabled={busy !== ""}><RefreshCw size={14} className={busy === "refresh" ? "animate-spin" : ""} />刷新状态</button>
      </div>
      {error ? <div role="alert" className="rounded-lg border border-rose-400/30 bg-rose-950/25 px-3 py-2 text-sm text-rose-200">{error}</div> : null}
      {message ? <div role="status" className="rounded-lg border border-emerald-400/30 bg-emerald-950/20 px-3 py-2 text-sm text-emerald-100">{message}</div> : null}
      <div className="grid gap-3 md:grid-cols-3">
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 p-3"><div className="text-xs text-slate-500">进程</div><div className="mt-1 text-sm text-slate-100">{runtime?.pid ? `PID ${runtime.pid}` : "未运行"}</div></div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 p-3"><div className="text-xs text-slate-500">最近运行记录</div><div className="mt-1 text-sm text-slate-100">{runtime?.runtime?.updated_at || "未记录"}</div></div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" className="btn-primary inline-flex items-center gap-1.5" disabled={busy !== "" || running} onClick={() => void action("start")}><Play size={14} />{busy === "start" ? "启动中" : "启动采集器"}</button>
        <button type="button" className="btn-secondary inline-flex items-center gap-1.5 border-rose-500/40 text-rose-200 hover:bg-rose-950/40" disabled={busy !== "" || !running} onClick={() => void action("stop")}><Square size={14} />{busy === "stop" ? "停止中" : "停止采集器"}</button>
        <Link className="text-sm text-cyan-300 hover:text-cyan-200" href="/strategy-plans?section=data&instance=0dte">管理采集配置 →</Link>
      </div>
    </section>
  );
}
