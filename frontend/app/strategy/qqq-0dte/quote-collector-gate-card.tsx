"use client";

import Link from "next/link";
import { RefreshCw, Settings2 } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { localAgentGet } from "@/lib/local-agent-api";
import { StatusBadge } from "@/components/ui/status-badge";

type CollectorQuality = {
  status?: "ready" | "degraded" | "blocked" | string;
  research_status?: "ready" | "degraded" | "blocked" | "unknown" | string;
  release_status?: "ready" | "degraded" | "blocked" | "unknown" | string;
  latest_age_seconds?: number | null;
  executable_latest_age_seconds?: number | null;
  bid_ask_coverage_pct?: number;
  verified_depth_observed_contracts?: number;
  priority_depth_executable_contracts?: number;
  underlying?: string;
  expiry?: string;
  dte?: number;
  expiry_dte?: number;
  days_to_expiry?: number;
  breadth_status?: string;
  freshness_status?: string;
  quality_layers?: Record<string, { status?: string }>;
  entry_gate?: CollectorEntryGate;
  reasons?: string[];
};

type CollectorEntryGate = {
  status?: "ready" | "degraded" | "blocked" | string;
  blocked?: boolean;
  selected_contract_count?: number;
  selected_quote_age_ok_count?: number;
  selected_quote_gate_pass_count?: number;
  core_contract_count?: number;
  core_valid_depth_count?: number;
  candidate_contract_count?: number;
  valid_depth_contract_count?: number;
  executable_latest_age_seconds?: number | null;
  max_age_seconds?: number;
  blocks?: string[];
};

type CollectorRuntime = {
  worker_running?: boolean;
  state?: string;
  state_severity?: string;
  runtime_status?: string | null;
  runtime?: {
    minute_et?: string;
    last_loop_at?: string;
    last_error?: string | null;
    db_summary?: { latest_minute_et?: string | null; latest_ts_et?: string | null };
  };
};

type CollectorMetrics = {
  ok?: boolean;
  runtime?: CollectorRuntime;
  store?: { latest_minute_et?: string | null; latest_ts_et?: string | null };
  quality_by_expiry?: Record<string, CollectorQuality>;
  quality_by_underlying?: Record<string, CollectorQuality>;
  entry_gate?: CollectorEntryGate;
  research_quality?: { research_status?: string; release_status?: string; breadth_status?: string; freshness_status?: string };
  release_quality?: { status?: string; breadth_status?: string; freshness_status?: string };
  collector_alerts?: Array<{ level?: string; reasons?: string[]; last_error?: string | null }>;
  error?: string;
};

type CollectorProcessResponse = { runtime?: CollectorRuntime; error?: string };

const API_BASE = "/strategy/qqq-0dte/quote-collector";

function shortTimestamp(value: unknown): string {
  const text = String(value || "").trim();
  return text ? text.replace("T", " ").replace(/([+-]\d\d:\d\d|Z)$/, "") : "未记录";
}

function dteOf(row: CollectorQuality): number | null {
  const value = row.dte ?? row.expiry_dte ?? row.days_to_expiry;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? Math.max(0, Math.floor(parsed)) : null;
}

function formatAge(value: unknown): string {
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return "未记录";
  if (seconds < 60) return `${Math.max(0, Math.round(seconds))} 秒前`;
  return `${Math.round(seconds / 60)} 分钟前`;
}

function collectorLabel(runtime: CollectorRuntime | null): string {
  if (!runtime?.worker_running) return "采集器未运行";
  if (runtime.state === "running_error" || runtime.runtime_status === "error") return "采集器异常";
  if (runtime.state === "running_idle" || String(runtime.runtime_status || "").startsWith("idle")) return "等待采集窗口";
  return "采集器运行中";
}

function badgeTone(state: "ready" | "degraded" | "blocked"): "success" | "warning" | "danger" {
  return state === "ready" ? "success" : state === "degraded" ? "warning" : "danger";
}

function gateOf(row: CollectorQuality): CollectorEntryGate {
  if (row.entry_gate) return row.entry_gate;
  const age = Number(row.executable_latest_age_seconds ?? row.latest_age_seconds);
  const validDepth = Number(row.verified_depth_observed_contracts ?? row.priority_depth_executable_contracts ?? 0);
  const blocks: string[] = [];
  if (!Number.isFinite(age)) blocks.push("selected_core_freshness_missing");
  else if (age > 180) blocks.push("selected_core_quotes_stale");
  if (validDepth <= 0) blocks.push("selected_core_valid_depth_missing");
  return {
    status: blocks.length ? "blocked" : "ready",
    blocked: blocks.length > 0,
    candidate_contract_count: validDepth,
    valid_depth_contract_count: validDepth,
    executable_latest_age_seconds: Number.isFinite(age) ? age : null,
    blocks,
  };
}

function statusLabel(value: unknown): string {
  const state = String(value || "unknown");
  return state === "ready" ? "可用" : state === "degraded" ? "降级" : state === "blocked" ? "阻断" : "未知";
}

function statusState(value: unknown): "ready" | "degraded" | "blocked" {
  return value === "ready" || value === "degraded" ? value : "blocked";
}

export function Qqq0dteQuoteCollectorGateCard({ instance = "0dte" }: { instance?: "0dte" | "1dte" }) {
  const [process, setProcess] = useState<CollectorRuntime | null>(null);
  const [metrics, setMetrics] = useState<CollectorMetrics | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  const inFlight = useRef(false);

  const refresh = useCallback(async () => {
    if (inFlight.current) return;
    inFlight.current = true;
    setLoading(true);
    setError("");
    try {
      const [processResponse, metricsResponse] = await Promise.all([
        localAgentGet<CollectorProcessResponse>(`${API_BASE}/process-status`, { cacheTtlMs: 0, retries: 0, timeoutMs: 8000 }),
        localAgentGet<CollectorMetrics>(`${API_BASE}/flow-metrics?instance=${instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 30000 }),
      ]);
      setProcess(processResponse?.runtime || null);
      setMetrics(metricsResponse || null);
      if (metricsResponse?.ok === false) setError(metricsResponse.error || "数据质量读取失败");
    } catch (reason: unknown) {
      setError(reason instanceof Error ? reason.message : "数据门禁读取失败");
    } finally {
      setLoading(false);
      inFlight.current = false;
    }
  }, [instance]);

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void refresh();
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  const rows = useMemo(() => {
    const expiryRows = Object.values(metrics?.quality_by_expiry || {});
    const matching = expiryRows.filter((row) => dteOf(row) === (instance === "0dte" ? 0 : 1));
    return (matching.length ? matching : expiryRows.length ? expiryRows : Object.values(metrics?.quality_by_underlying || {})).slice(0, 4);
  }, [instance, metrics?.quality_by_expiry, metrics?.quality_by_underlying]);
  const gateRows = rows.map((row) => ({ quality: row, gate: gateOf(row) }));
  const readyRows = gateRows.filter(({ gate }) => gate.status === "ready");
  const staleRows = gateRows.filter(({ gate }) => (gate.blocks || []).includes("selected_core_quotes_stale"));
  const running = process?.worker_running === true;
  const hasMetrics = Boolean(metrics);
  const apiGateState = statusState(metrics?.entry_gate?.status);
  const blocked = !running || !hasMetrics || rows.length === 0 || readyRows.length === 0 || gateRows.some(({ gate }) => gate.status === "blocked") || apiGateState === "blocked";
  const degraded = !blocked && (gateRows.some(({ gate }) => gate.status === "degraded") || readyRows.length < rows.length || apiGateState === "degraded");
  const gateState = blocked ? "blocked" : degraded ? "degraded" : "ready";
  const gateLabel = blocked ? "禁止新开仓" : degraded ? "需谨慎开仓" : "允许进入开仓判断";
  const latestAge = gateRows.length ? Math.min(...gateRows.map(({ gate }) => Number(gate.executable_latest_age_seconds)).filter(Number.isFinite)) : NaN;
  const researchStatus = metrics?.research_quality?.research_status || rows.find((row) => row.research_status)?.research_status || "unknown";
  const releaseStatus = metrics?.release_quality?.status || metrics?.research_quality?.release_status || rows.find((row) => row.release_status)?.release_status || "unknown";
  const breadthStatus = metrics?.release_quality?.breadth_status || metrics?.research_quality?.breadth_status || rows.find((row) => row.breadth_status)?.breadth_status || "unknown";
  const reason = !running
    ? "采集器未运行"
    : !hasMetrics || rows.length === 0
      ? "尚未取得当前到期日质量结果"
      : staleRows.length
        ? "可执行报价超过 3 分钟未刷新"
        : gateRows.some(({ gate }) => gate.status === "blocked")
          ? gateRows.find(({ gate }) => gate.status === "blocked")?.gate.blocks?.[0] || "选中核心合约深度或新鲜度不足"
          : degraded
            ? "部分到期日或合约质量降级"
            : "数据质量满足开仓门禁";

  return (
    <section className="panel space-y-4 border-amber-400/25 bg-amber-400/[0.04]" aria-labelledby="quote-collector-gate">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <h2 id="quote-collector-gate" className="section-title">开仓数据门禁</h2>
            <StatusBadge tone={badgeTone(gateState)}>{loading ? "读取中" : gateLabel}</StatusBadge>
          </div>
          <p className="mt-1 text-xs leading-relaxed text-slate-400">自动交易只读取采集质量，不在此页修改标的池或启动采集器。</p>
        </div>
        <button type="button" className="btn-secondary inline-flex items-center gap-2 text-xs" onClick={() => void refresh()} disabled={loading}>
          <RefreshCw size={14} className={loading ? "animate-spin" : ""} />刷新门禁
        </button>
      </div>

      {error ? <div role="alert" className="rounded-lg border border-rose-400/30 bg-rose-950/25 px-3 py-2 text-sm text-rose-200">{error}</div> : null}
      <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-5">
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 p-3"><div className="text-xs text-slate-500">采集器</div><div className="mt-1 text-sm text-slate-100">{collectorLabel(process)}</div><div className="mt-1 text-xs text-slate-500">实例：{instance === "0dte" ? "0DTE" : "1DTE"}</div></div>
        <div className={`rounded-lg border p-3 ${statusState(metrics?.entry_gate?.status) === "ready" ? "border-emerald-400/30" : "border-rose-400/30"}`}><div className="text-xs text-slate-500">运行期开仓门禁</div><div className={`mt-1 text-sm ${statusState(metrics?.entry_gate?.status) === "ready" ? "text-emerald-200" : "text-rose-200"}`}>{statusLabel(metrics?.entry_gate?.status || gateState)}</div><div className="mt-1 text-xs text-slate-500">选中/核心合约有效深度 {metrics?.entry_gate?.valid_depth_contract_count ?? "—"} / {metrics?.entry_gate?.candidate_contract_count ?? "—"}</div></div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 p-3"><div className="text-xs text-slate-500">研究质量</div><div className="mt-1 text-sm text-slate-100">{statusLabel(researchStatus)}</div><div className="mt-1 text-xs text-slate-500">全链 breadth：{statusLabel(breadthStatus)}</div></div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 p-3"><div className="text-xs text-slate-500">发布质量</div><div className="mt-1 text-sm text-slate-100">{statusLabel(releaseStatus)}</div><div className="mt-1 text-xs text-slate-500">研究/发布与开仓门禁分开</div></div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 p-3"><div className="text-xs text-slate-500">最新可执行报价</div><div className="mt-1 text-sm text-slate-100">{formatAge(latestAge)}</div><div className="mt-1 text-xs text-slate-500">{shortTimestamp(metrics?.store?.latest_minute_et || process?.runtime?.db_summary?.latest_minute_et)}</div></div>
      </div>
      <div className={`rounded-lg border px-3 py-2 text-sm ${blocked ? "border-rose-400/30 bg-rose-950/20 text-rose-100" : degraded ? "border-amber-400/30 bg-amber-950/20 text-amber-100" : "border-emerald-400/30 bg-emerald-950/20 text-emerald-100"}`}>
        <span className="font-medium">当前判断：</span>{reason}
      </div>
      <div className="flex flex-wrap items-center gap-3 text-xs">
        <Link className="inline-flex items-center gap-1 text-cyan-300 hover:text-cyan-200" href={`/strategy-plans?section=data&instance=${instance}`}><Settings2 size={14} />前往策略中心管理数据</Link>
        <span className="text-slate-500">配置、采集控制和质量明细统一在策略中心维护。</span>
      </div>
    </section>
  );
}
