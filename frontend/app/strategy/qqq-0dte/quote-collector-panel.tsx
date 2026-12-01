"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { localAgentGet as apiGet, localAgentPost as apiPost, localAgentPut as apiPut } from "@/lib/local-agent-api";

type QuoteCollectorConfig = {
  enabled?: boolean;
  underlying?: string;
  underlyings?: QuoteCollectorUnderlying[];
  full_chain?: boolean;
  strike_window?: number;
  greeks_risk_free_rate?: number;
  greeks_dividend_yield?: number;
  poll_seconds?: number;
  chain_refresh_seconds?: number;
  collect_start_hhmm_et?: string;
  collect_end_hhmm_et?: string;
  include_calls?: boolean;
  include_puts?: boolean;
  standard_only?: boolean;
  fallback_depth?: boolean;
  depth_fallback_max_symbols_per_poll?: number;
  depth_fallback_selected_min_symbols_per_poll?: number;
  fresh_quote_depth_refresh_enabled?: boolean;
  fresh_quote_depth_refresh_max_age_seconds?: number;
  fresh_quote_depth_refresh_strike_window?: number;
  fresh_quote_depth_refresh_max_symbols_per_poll?: number;
  request_min_interval_seconds?: number;
  request_timeout_seconds?: number;
  request_max_retries?: number;
  request_backoff_seconds?: number;
  request_quota_enabled?: boolean;
  request_quota_daily_limit?: number;
  request_cost_per_request?: number;
  request_quota_warn_pct?: number;
  request_quota_degrade_pct?: number;
  request_quota_core_underlyings?: string[];
  dte_budget?: QuoteCollectorDteBudget;
  db_path?: string;
  account_id?: string | null;
  broker_provider?: string | null;
  provider_quote_timezone?: string | null;
  owner_id?: string | null;
};

type QuoteCollectorDteBudget = {
  enabled?: boolean;
  budgets?: Record<string, number>;
  ratios?: Record<string, number>;
};

type QuoteCollectorUnderlying = {
  underlying: string;
  enabled?: boolean;
  expiry_mode?: "zero_dte" | "nearest" | "selected_dtes" | "all_within_days";
  selected_dtes?: number[];
  expiry_days?: number;
};

type QuoteCollectorQuality = {
  status?: "ready" | "degraded" | "blocked";
  quality_score?: number;
  total_contracts?: number;
  two_sided_contracts?: number;
  with_size_contracts?: number;
  bid_ask_coverage_pct?: number;
  with_size_coverage_pct?: number;
  open_interest_coverage_pct?: number;
  iv_coverage_pct?: number;
  greeks_coverage_pct?: number;
  latest_age_seconds?: number | null;
  provider_latest_age_seconds?: number | null;
  executable_latest_age_seconds?: number | null;
  provider_stale_contracts?: number;
  provider_stale_executable_contracts?: number;
  provider_future_contracts?: number;
  provider_future_executable_contracts?: number;
  priority_depth_observed_contracts?: number;
  priority_depth_complete_contracts?: number;
  priority_depth_executable_contracts?: number;
  priority_depth_full_refresh_contracts?: number;
  direct_depth_observed_contracts?: number;
  verified_depth_observed_contracts?: number;
  provider_clock_skew_within_tolerance_contracts?: number;
  provider_clock_skew_exceeded_contracts?: number;
  provider_clock_offset_p50_seconds?: number | null;
  provider_clock_offset_p95_seconds?: number | null;
  provider_future_tolerance_seconds?: number | null;
  dte?: number;
  expiry_dte?: number;
  days_to_expiry?: number;
  expiry?: string;
  underlying?: string;
  quality_layers?: Record<string, { status?: string }>;
  reasons?: string[];
};

type QuoteCollectorChainMetrics = {
  status?: string;
  chain_contracts?: number;
  atm_iv?: number | null;
  put_call_iv_skew?: number | null;
  put_call_open_interest_ratio?: number | null;
};

type QuoteCollectorRuntimeInner = {
  status?: string;
  collector?: string;
  updated_at?: string;
  last_loop_at?: string;
  loop_duration_seconds?: number;
  provider_quote_timezone?: string | null;
  owner_id?: string | null;
  account_id?: string | null;
  broker_provider?: string | null;
  underlying?: string;
  underlying_price?: number;
  expiry?: string;
  selected_strikes?: number;
  symbols_targeted?: number;
  symbols_collected?: number;
  real_bid_ask_symbols?: number;
  priced_symbols?: number;
  missing_symbols?: number;
  fresh_quote_depth_refresh?: {
    enabled?: boolean;
    eligible_symbols?: number;
    attempted?: number;
    complete_depth_responses?: number;
    partial_depth_responses?: number;
    failed?: number;
    skipped_due_to_budget?: number;
    candidate_reason_counts?: Record<string, number>;
  };
  depth_schedule?: {
    dte?: number;
    dte_budget_enabled?: boolean;
    dte_budget_initial?: number;
    dte_budget_reserved?: number;
    dte_budget_remaining?: number;
    dte_budget_attempted?: number;
    dte_budgets?: Record<string, { dte?: number; initial?: number; remaining?: number; attempted?: number }>;
    worker_priority_symbols?: number;
    worker_priority_attempted?: number;
    worker_priority_complete?: number;
    worker_priority_executable?: number;
    worker_priority_deferred?: number;
    worker_priority_roles?: Record<string, number>;
    priority_pool_symbols?: number;
    priority_pool_with_size?: number;
    priority_pool_executable?: number;
  };
  quote_observation_health?: {
    priority_depth_observed_symbols?: number;
    direct_depth_observed_symbols?: number;
    complete_depth_symbols?: number;
    partial_depth_symbols?: number;
    provider_future_symbols?: number;
    provider_timestamp_missing_symbols?: number;
    provider_timestamp_unverified_symbols?: number;
  };
  request_stats?: { calls?: number; retries?: number; timeouts?: number; failures?: number; last_error?: string | null };
  request_usage?: { calls?: number; retries?: number; timeouts?: number; failures?: number; daily_limit?: number; usage_pct?: number | null; estimated_cost?: number; state?: string; remaining?: number | null };
  minute_et?: string;
  last_error?: string | null;
  error?: string;
  scheduler?: Record<string, unknown>;
  db_summary?: QuoteCollectorStoreSummary;
  configured_underlyings?: number;
  enabled_underlyings?: number;
  collected_underlyings?: number;
  idle_underlyings?: number;
  error_underlyings?: number;
  underlying_results?: Array<{
    underlying?: string;
    status?: string;
    underlying_price?: number;
    expiry?: string;
    expiry_mode?: string;
    expiry_dates?: string[];
    symbols_collected?: number;
    symbols_targeted?: number;
    error?: string;
  }>;
};

type QuoteCollectorRuntime = {
  runtime?: QuoteCollectorRuntimeInner;
  pid?: number | null;
  worker_running?: boolean;
  state?: string;
  state_severity?: string;
  runtime_status?: string | null;
};

type QuoteCollectorLatestRow = {
  minute_et?: string;
  option_symbol?: string;
  underlying?: string;
  right?: string;
  strike?: number;
  bid?: number | null;
  ask?: number | null;
  last?: number | null;
  mid?: number | null;
  samples?: number;
};

type QuoteCollectorStoreSummary = {
  ok?: boolean;
  db_path?: string;
  exists?: boolean;
  day_et?: string;
  snapshots?: number;
  minute_bars?: number;
  symbols?: number;
  latest_ts_utc?: string | null;
  latest_ts_et?: string | null;
  latest_minute_et?: string | null;
  latest_rows?: QuoteCollectorLatestRow[];
};

type QuoteCollectorStatus = {
  ok?: boolean;
  config?: QuoteCollectorConfig;
  runtime?: QuoteCollectorRuntime;
  store?: QuoteCollectorStoreSummary;
  stores_by_underlying?: Record<string, QuoteCollectorStoreSummary>;
  quality_by_underlying?: Record<string, QuoteCollectorQuality>;
  quality_by_expiry?: Record<string, QuoteCollectorQuality>;
  chain_metrics_by_underlying?: Record<string, QuoteCollectorChainMetrics>;
  collector_alerts?: Array<{ level?: string; type?: string; underlying?: string; reasons?: string[]; last_error?: string | null; failures?: number; timeouts?: number }>;
  request_usage?: { calls?: number; retries?: number; timeouts?: number; failures?: number; daily_limit?: number; usage_pct?: number | null; estimated_cost?: number; state?: string; remaining?: number | null };
  error?: string;
};

const API_BASE = "/strategy/qqq-0dte/quote-collector";

function asInt(value: unknown, fallback: number, min: number, max: number): number {
  const n = Math.floor(Number(value));
  if (!Number.isFinite(n)) return fallback;
  return Math.max(min, Math.min(max, n));
}

function fmtNum(value: unknown, digits = 0): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return n.toLocaleString(undefined, {
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  });
}

function fmtPrice(value: unknown): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return "-";
  return n.toFixed(2);
}

function shortTs(value: unknown): string {
  const text = String(value || "").trim();
  if (!text) return "-";
  return text.replace("T", " ").replace(/([+-]\d\d:\d\d|Z)$/, "");
}

function statusPillClass(severity?: string): string {
  if (severity === "good") return "border-emerald-400/40 bg-emerald-400/10 text-emerald-100";
  if (severity === "bad") return "border-rose-400/40 bg-rose-400/10 text-rose-100";
  if (severity === "warn") return "border-amber-400/40 bg-amber-400/10 text-amber-100";
  return "border-slate-600 bg-slate-900 text-slate-300";
}

function statusLabel(runtime?: QuoteCollectorRuntime): string {
  const running = Boolean(runtime?.worker_running);
  const state = String(runtime?.state || "");
  const status = String(runtime?.runtime_status || runtime?.runtime?.status || "");
  if (!running) return "已停止";
  if (state === "running_error" || status === "error") return "运行异常";
  if (state === "running_idle" || status.startsWith("idle")) return "运行中 / 等待窗口";
  if (state === "running_ok" || status === "ok") return "运行中 / 正在采集";
  return "运行中";
}

function toggleClass(active: boolean): string {
  return active
    ? "border-cyan-400/50 bg-cyan-400/10 text-cyan-100"
    : "border-slate-700 bg-slate-950/60 text-slate-500";
}

function normalizeSymbol(value: unknown): string {
  const raw = String(value || "").trim().toUpperCase();
  if (!raw) return "";
  return raw.includes(".") ? raw : `${raw}.US`;
}

function normalizedDtes(value: unknown): number[] {
  const source = Array.isArray(value) ? value : String(value || "").split(",");
  const output: number[] = [];
  source.forEach((item) => {
    const dte = Math.floor(Number(item));
    if (Number.isFinite(dte) && dte >= 0 && dte <= 365 && !output.includes(dte)) output.push(dte);
  });
  return output.sort((a, b) => a - b).slice(0, 10);
}

function normalizedDteBudget(value: unknown): QuoteCollectorDteBudget {
  const source = value && typeof value === "object" ? value as QuoteCollectorDteBudget : {};
  const budgets: Record<string, number> = {};
  const ratios: Record<string, number> = {};
  Object.entries(source.budgets || {}).forEach(([key, raw]) => {
    const dte = Math.floor(Number(key.replace(/dte$/i, "")));
    const budget = Math.floor(Number(raw));
    if (Number.isFinite(dte) && dte >= 0 && dte <= 365 && Number.isFinite(budget) && budget >= 0) {
      budgets[String(dte)] = budget;
    }
  });
  Object.entries(source.ratios || {}).forEach(([key, raw]) => {
    const dte = Math.floor(Number(key.replace(/dte$/i, "")));
    const ratio = Number(raw);
    if (Number.isFinite(dte) && dte >= 0 && dte <= 365 && Number.isFinite(ratio) && ratio >= 0) {
      ratios[String(dte)] = ratio;
    }
  });
  return { enabled: Boolean(source.enabled), budgets, ratios };
}

function expiryMode(value: unknown): QuoteCollectorUnderlying["expiry_mode"] {
  const mode = String(value || "zero_dte").toLowerCase();
  return ["zero_dte", "nearest", "selected_dtes", "all_within_days"].includes(mode)
    ? (mode as QuoteCollectorUnderlying["expiry_mode"])
    : "zero_dte";
}

function expiryModeLabel(mode: unknown): string {
  const labels: Record<string, string> = {
    zero_dte: "当日 0DTE",
    nearest: "最近到期",
    selected_dtes: "指定 DTE",
    all_within_days: "N 日内全部",
  };
  return labels[String(mode || "zero_dte")] || "当日 0DTE";
}

function qualityClass(status?: string): string {
  if (status === "ready") return "text-emerald-300";
  if (status === "degraded") return "text-amber-300";
  if (status === "blocked") return "text-rose-300";
  return "text-slate-500";
}

type ExpiryQualityRow = {
  key: string;
  underlying: string;
  expiry: string;
  dte: number | null;
  quality: QuoteCollectorQuality;
};

function parsedExpiryKey(key: string): { underlying: string; expiry: string } {
  const separator = key.lastIndexOf(":");
  if (separator <= 0) return { underlying: key || "-", expiry: "" };
  return {
    underlying: key.slice(0, separator) || "-",
    expiry: key.slice(separator + 1),
  };
}

function dateOnlyDte(expiry: string, dayEt?: string): number | null {
  const expiryMatch = String(expiry || "").match(/^\d{4}-\d{2}-\d{2}$/);
  const dayMatch = String(dayEt || "").match(/^\d{4}-\d{2}-\d{2}$/);
  if (!expiryMatch || !dayMatch) return null;
  const expiryMs = Date.parse(`${expiry}T00:00:00Z`);
  const dayMs = Date.parse(`${dayEt}T00:00:00Z`);
  if (!Number.isFinite(expiryMs) || !Number.isFinite(dayMs)) return null;
  return Math.max(0, Math.round((expiryMs - dayMs) / 86_400_000));
}

function numericDte(quality: QuoteCollectorQuality): number | null {
  const value = quality.dte ?? quality.expiry_dte ?? quality.days_to_expiry;
  const dte = Math.floor(Number(value));
  return Number.isFinite(dte) && dte >= 0 ? dte : null;
}

function expiryDteLabel(dte: number | null): string {
  if (dte === 0) return "0DTE";
  if (dte === 1) return "1DTE";
  return dte == null ? "到期日" : `${dte}DTE`;
}

function firstFinite(...values: Array<number | null | undefined>): number | null {
  for (const value of values) {
    if (value == null) continue;
    const numberValue = Number(value);
    if (Number.isFinite(numberValue)) return numberValue;
  }
  return null;
}

function fmtSeconds(value: number | null | undefined): string {
  const seconds = Number(value);
  if (!Number.isFinite(seconds)) return "-";
  return `${fmtNum(seconds, 0)}s`;
}

function expiryQualityRows(
  qualityByExpiry: Record<string, QuoteCollectorQuality> | undefined,
  dayEt?: string,
): ExpiryQualityRow[] {
  const rows = Object.entries(qualityByExpiry || {}).map(([key, quality]) => {
    const parsed = parsedExpiryKey(key);
    const expiry = String(quality?.expiry || parsed.expiry || "");
    return {
      key,
      underlying: String(quality?.underlying || parsed.underlying || "-"),
      expiry,
      dte: numericDte(quality || {}) ?? dateOnlyDte(expiry, dayEt),
      quality: quality || {},
    };
  });
  return rows.sort((left, right) => {
    const leftDte = left.dte == null ? Number.MAX_SAFE_INTEGER : left.dte;
    const rightDte = right.dte == null ? Number.MAX_SAFE_INTEGER : right.dte;
    if (leftDte !== rightDte) return leftDte - rightDte;
    return `${left.underlying}:${left.expiry}`.localeCompare(`${right.underlying}:${right.expiry}`);
  });
}

function configuredUniverse(config: QuoteCollectorConfig | null): QuoteCollectorUnderlying[] {
  if (Array.isArray(config?.underlyings) && config.underlyings.length) {
    return config.underlyings.map((row) => ({
      underlying: String(row?.underlying || "").toUpperCase(),
      enabled: row?.enabled !== false,
      expiry_mode: expiryMode(row?.expiry_mode),
      selected_dtes: normalizedDtes(row?.selected_dtes),
      expiry_days: asInt(row?.expiry_days, 7, 0, 90),
    }));
  }
  return [{ underlying: String(config?.underlying || "QQQ.US").toUpperCase(), enabled: true, expiry_mode: "zero_dte", selected_dtes: [], expiry_days: 7 }];
}

function normalizedUniverse(config: QuoteCollectorConfig | null): QuoteCollectorUnderlying[] {
  const rows = configuredUniverse(config);
  const seen = new Set<string>();
  return rows.flatMap((row) => {
    const symbol = normalizeSymbol(row?.underlying);
    if (!symbol || seen.has(symbol)) return [];
    seen.add(symbol);
    return [{
      underlying: symbol,
      enabled: row?.enabled !== false,
      expiry_mode: expiryMode(row?.expiry_mode),
      selected_dtes: normalizedDtes(row?.selected_dtes),
      expiry_days: asInt(row?.expiry_days, 7, 0, 90),
    }];
  });
}

export function Qqq0dteQuoteCollectorPanel({ instance = "0dte", showOperations = false }: { instance?: "0dte" | "1dte"; showOperations?: boolean } = {}) {
  const [status, setStatus] = useState<QuoteCollectorStatus | null>(null);
  const [processStatus, setProcessStatus] = useState<QuoteCollectorRuntime | null>(null);
  const [processError, setProcessError] = useState("");
  const [metricsPending, setMetricsPending] = useState(true);
  const [metricsError, setMetricsError] = useState("");
  const [draft, setDraft] = useState<QuoteCollectorConfig | null>(null);
  const [busy, setBusy] = useState<"" | "refresh" | "save" | "start" | "stop">("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [evidenceBusy, setEvidenceBusy] = useState(false);
  const [evidenceMessage, setEvidenceMessage] = useState("");
  const [newUnderlying, setNewUnderlying] = useState("");
  const statusInFlightRef = useRef(false);
  const processInFlightRef = useRef(false);

  const loadProcessStatus = useCallback(async () => {
    if (processInFlightRef.current) return;
    processInFlightRef.current = true;
    try {
      const response = await apiGet<{ runtime?: QuoteCollectorRuntime }>(`${API_BASE}/process-status`, {
        cacheTtlMs: 0, retries: 0, timeoutMs: 5000,
      });
      setProcessStatus(response.runtime || null);
      setProcessError("");
    } catch (error: unknown) {
      setProcessStatus(null);
      setProcessError(error instanceof Error && error.message.includes("请求超时") ? "状态查询超时" : "状态查询失败");
    } finally {
      processInFlightRef.current = false;
    }
  }, []);

  const loadConfig = useCallback(async () => {
    try {
      const response = await apiGet<{ config?: QuoteCollectorConfig }>(`${API_BASE}/config`, {
        cacheTtlMs: 0, retries: 0, timeoutMs: 10000,
      });
      setDraft((previous) => previous ?? response.config ?? null);
    } catch (error: unknown) {
      setError(error instanceof Error ? error.message : String(error));
    }
  }, []);

  const loadStatus = useCallback(async (mode: "refresh" | "" = "") => {
    if (statusInFlightRef.current) return;
    statusInFlightRef.current = true;
    if (mode) setBusy(mode);
    setMetricsPending(true);
    try {
      const res = await apiGet<QuoteCollectorStatus>(`${API_BASE}/flow-metrics?instance=${instance}`, {
        cacheTtlMs: 0,
        retries: 0,
        timeoutMs: 120000,
      });
      setStatus(res);
      setDraft((previous) => previous ?? res?.config ?? null);
      setMetricsPending(false);
      setMetricsError("");
    } catch (e: unknown) {
      if (e instanceof Error && e.message.includes("请求超时")) {
        setMetricsPending(true);
        setMetricsError("");
      } else {
        setMetricsPending(false);
        setMetricsError(e instanceof Error ? e.message : String(e));
      }
    } finally {
      if (mode) setBusy("");
      statusInFlightRef.current = false;
    }
  }, [instance]);

  useEffect(() => {
    void loadConfig();
    void loadProcessStatus();
    void loadStatus();
    const processTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") void loadProcessStatus();
    }, 15_000);
    const metricsTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") void loadStatus();
    }, 60_000);
    return () => {
      window.clearInterval(processTimer);
      window.clearInterval(metricsTimer);
    };
  }, [loadConfig, loadProcessStatus, loadStatus]);

  const running = processStatus?.worker_running === true;
  const runtime = processStatus?.runtime;
  const store = status?.store || runtime?.db_summary;
  const stateClass = statusPillClass(processStatus?.state_severity);
  const latestRows = useMemo(() => (store?.latest_rows || []).slice(0, 6), [store?.latest_rows]);
  const qualityRows = useMemo(() => Object.entries(status?.quality_by_underlying || {}), [status?.quality_by_underlying]);
  const readyQualityCount = useMemo(() => qualityRows.filter(([, quality]) => quality?.status === "ready").length, [qualityRows]);
  const expiryQualityCards = useMemo(
    () => expiryQualityRows(status?.quality_by_expiry, store?.day_et),
    [status?.quality_by_expiry, store?.day_et],
  );
  const primaryExpiryQualityCards = useMemo(() => {
    const zeroAndOneDte = expiryQualityCards.filter((row) => row.dte === 0 || row.dte === 1);
    return zeroAndOneDte.length ? zeroAndOneDte : expiryQualityCards.slice(0, 2);
  }, [expiryQualityCards]);
  const collectorAlerts = status?.collector_alerts || [];

  const patchDraft = useCallback((patch: Partial<QuoteCollectorConfig>) => {
    setDraft((prev) => ({ ...(prev || {}), ...patch }));
  }, []);

  const patchDteBudget = useCallback((patch: Partial<QuoteCollectorDteBudget>) => {
    setDraft((prev) => ({
      ...(prev || {}),
      dte_budget: { ...normalizedDteBudget(prev?.dte_budget), ...patch },
    }));
  }, []);

  const patchDteBudgetValue = useCallback((dte: number, value: unknown) => {
    setDraft((prev) => {
      const budget = normalizedDteBudget(prev?.dte_budget);
      return {
        ...(prev || {}),
        dte_budget: {
          ...budget,
          budgets: { ...(budget.budgets || {}), [String(dte)]: asInt(value, 0, 0, 10000) },
        },
      };
    });
  }, []);

  const patchUnderlying = useCallback((index: number, patch: Partial<QuoteCollectorUnderlying>) => {
    setDraft((prev) => {
      const rows = configuredUniverse(prev);
      rows[index] = { ...rows[index], ...patch };
      return { ...(prev || {}), underlyings: rows };
    });
  }, []);

  const removeUnderlying = useCallback((index: number) => {
    setDraft((prev) => {
      const rows = configuredUniverse(prev).filter((_, rowIndex) => rowIndex !== index);
      return { ...(prev || {}), underlyings: rows };
    });
  }, []);

  const addUnderlying = useCallback(() => {
    const symbol = normalizeSymbol(newUnderlying);
    if (!symbol) return;
    setDraft((prev) => {
      const rows = normalizedUniverse(prev);
      if (!rows.some((row) => normalizeSymbol(row.underlying) === symbol)) {
        rows.push({ underlying: symbol, enabled: true, expiry_mode: "zero_dte", selected_dtes: [], expiry_days: 7 });
      }
      return { ...(prev || {}), underlyings: rows };
    });
    setNewUnderlying("");
  }, [newUnderlying]);

  const buildPayload = useCallback((config: QuoteCollectorConfig): QuoteCollectorConfig => {
    const underlyings = normalizedUniverse(config);
    const safeUniverse: QuoteCollectorUnderlying[] = underlyings.length
      ? underlyings
      : [{ underlying: "QQQ.US", enabled: true, expiry_mode: "zero_dte", selected_dtes: [], expiry_days: 7 }];
    return {
      ...config,
      underlying: safeUniverse[0].underlying,
      underlyings: safeUniverse,
      full_chain: Boolean(config.full_chain ?? false),
      strike_window: asInt(config.strike_window, 15, 1, 100),
      greeks_risk_free_rate: Number(config.greeks_risk_free_rate ?? 0.04),
      greeks_dividend_yield: Number(config.greeks_dividend_yield ?? 0.005),
      poll_seconds: asInt(config.poll_seconds, 60, 5, 3600),
      chain_refresh_seconds: asInt(config.chain_refresh_seconds, 300, 30, 3600),
      depth_fallback_max_symbols_per_poll: asInt(config.depth_fallback_max_symbols_per_poll, 80, 0, 500),
      request_min_interval_seconds: Math.max(0, Math.min(5, Number(config.request_min_interval_seconds ?? 0.15))),
      request_timeout_seconds: asInt(config.request_timeout_seconds, 12, 1, 60),
      request_max_retries: asInt(config.request_max_retries, 2, 0, 5),
      request_backoff_seconds: Math.max(0, Math.min(30, Number(config.request_backoff_seconds ?? 0.5))),
      request_quota_enabled: Boolean(config.request_quota_enabled ?? true),
      request_quota_daily_limit: asInt(config.request_quota_daily_limit, 0, 0, 10000000),
      request_cost_per_request: Math.max(0, Number(config.request_cost_per_request ?? 0)),
      request_quota_warn_pct: Math.max(0, Math.min(1, Number(config.request_quota_warn_pct ?? 0.7))),
      request_quota_degrade_pct: Math.max(0, Math.min(1, Number(config.request_quota_degrade_pct ?? 0.85))),
      request_quota_core_underlyings: (config.request_quota_core_underlyings || ["QQQ.US", "SPY.US"]).map(normalizeSymbol).filter(Boolean),
      dte_budget: normalizedDteBudget(config.dte_budget),
      account_id: String(config.account_id || "").trim() || null,
      provider_quote_timezone: String(config.provider_quote_timezone || "Asia/Shanghai").trim() || "Asia/Shanghai",
    };
  }, []);

  const saveConfig = async () => {
    if (!draft) return;
    setBusy("save");
    setError("");
    setMessage("");
    try {
      const payload = buildPayload(draft);
      await apiPut(`${API_BASE}/config`, payload, { retries: 0, timeoutMs: 15000 });
      setMessage("配置已保存");
      void loadStatus();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const startCollector = async () => {
    setBusy("start");
    setError("");
    setMessage("");
    try {
      if (draft) {
        await apiPut(`${API_BASE}/config`, buildPayload(draft), { retries: 0, timeoutMs: 15000 });
      }
      await apiPost(`${API_BASE}/start`, {}, { retries: 0, timeoutMs: 30000 });
      setMessage("采集器已启动");
      await loadProcessStatus();
      void loadStatus();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const stopCollector = async () => {
    setBusy("stop");
    setError("");
    setMessage("");
    try {
      await apiPost(`${API_BASE}/stop`, {}, { retries: 0, timeoutMs: 30000 });
      setMessage("采集器已停止");
      await loadProcessStatus();
      void loadStatus();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const appendCollectorEvidence = async () => {
    setEvidenceBusy(true);
    setEvidenceMessage("");
    try {
      const response = await apiPost<{ evidence?: { evidence_id?: string }; version_id?: string }>(`${API_BASE}/evidence`, { instance }, { retries: 0, timeoutMs: 30000 });
      setEvidenceMessage(`已追加数据质量证据 ${response?.evidence?.evidence_id || ""} · StrategyVersion ${response?.version_id || "未返回"}`);
    } catch (reason: unknown) {
      setEvidenceMessage(reason instanceof Error ? reason.message : "追加数据质量证据失败");
    } finally {
      setEvidenceBusy(false);
    }
  };

  return (
    <div className="panel space-y-4 border-cyan-500/25 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-cyan-950/20">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="section-title text-cyan-100">多标的期权链真实报价采集</div>
          <div className="mt-1 text-xs leading-relaxed text-slate-400">
            每个标的独立选择到期日，按现价上下档采集 1 分钟 bid / ask / last 与 Greeks 本地落库。
          </div>
        </div>
        <div className="flex flex-col items-start gap-1 text-xs md:items-end">
          <div className="flex flex-wrap items-center gap-2">
            <span className={`rounded-full border px-2 py-0.5 ${stateClass}`}>{processError || (processStatus ? statusLabel(processStatus) : "状态查询中")}</span>
            {processStatus?.pid ? (
              <span className="rounded border border-slate-600 bg-slate-950/60 px-2 py-0.5 font-mono text-slate-300">
                pid {processStatus.pid}
              </span>
            ) : null}
          </div>
          <button
            type="button"
            className="text-cyan-300/90 underline-offset-2 hover:underline disabled:opacity-50"
            disabled={busy !== ""}
            onClick={() => { void loadProcessStatus(); void loadStatus("refresh"); }}
          >
            刷新状态
          </button>
        </div>
      </div>

      {error ? <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-sm text-rose-200">{error}</div> : null}
      {metricsError ? <div className="rounded-lg border border-rose-500/40 bg-rose-950/30 px-3 py-2 text-sm text-rose-200">指标查询失败：{metricsError}</div> : null}
      {metricsPending ? <div className="rounded-lg border border-amber-500/30 bg-amber-950/20 px-3 py-2 text-sm text-amber-200">数据计算中</div> : null}
      {message ? <div className="rounded-lg border border-emerald-500/35 bg-emerald-950/25 px-3 py-2 text-sm text-emerald-100">{message}</div> : null}
      {evidenceMessage ? <div role="status" className="rounded-lg border border-cyan-500/35 bg-cyan-950/25 px-3 py-2 text-sm text-cyan-100">{evidenceMessage}</div> : null}

      <div className="flex flex-wrap gap-2">
        {showOperations ? <>
          <button type="button" className="btn-primary disabled:opacity-40" disabled={busy !== "" || running} onClick={() => void startCollector()}>
            {busy === "start" ? "启动中..." : "启动采集器"}
          </button>
          <button
            type="button"
            className="btn-secondary border-rose-500/40 text-rose-200 hover:bg-rose-950/40 disabled:opacity-40"
            disabled={busy !== "" || !running}
            onClick={() => void stopCollector()}
          >
            {busy === "stop" ? "停止中..." : "停止采集器"}
          </button>
        </> : <Link className="btn-secondary" href="/operations">前往运营中心控制采集器</Link>}
        <button type="button" className="btn-secondary disabled:opacity-40" disabled={busy !== "" || !draft} onClick={() => void saveConfig()}>
          {busy === "save" ? "保存中..." : "保存配置"}
        </button>
        <button type="button" className="btn-secondary border-cyan-400/30 text-cyan-100 disabled:opacity-40" disabled={evidenceBusy || metricsPending || !status} onClick={() => void appendCollectorEvidence()}>
          {evidenceBusy ? "追加证据中..." : "追加质量证据"}
        </button>
      </div>

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2">
          <div className="text-[11px] text-slate-500">今日快照</div>
          <div className="mt-1 text-lg font-semibold text-slate-100">{fmtNum(store?.snapshots)}</div>
          <div className="mt-1 text-[10px] text-slate-500">symbols {fmtNum(store?.symbols)} / bars {fmtNum(store?.minute_bars)}</div>
        </div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2">
          <div className="text-[11px] text-slate-500">最近分钟</div>
          <div className="mt-1 text-sm text-slate-100">{shortTs(store?.latest_minute_et || runtime?.minute_et)}</div>
          <div className="mt-1 text-[10px] text-slate-500">latest {shortTs(store?.latest_ts_et)}</div>
        </div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2">
          <div className="text-[11px] text-slate-500">标的池</div>
          <div className="mt-1 text-sm text-slate-100">
            {fmtNum(runtime?.collected_underlyings)} / {fmtNum(runtime?.enabled_underlyings || configuredUniverse(draft).filter((row) => row.enabled !== false).length)} 已采集
          </div>
          <div className="mt-1 text-[10px] text-slate-500">idle {fmtNum(runtime?.idle_underlyings)} / error {fmtNum(runtime?.error_underlyings)}</div>
        </div>
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2">
          <div className="text-[11px] text-slate-500">数据质量</div>
          <div className="mt-1 text-sm text-slate-100">
            {fmtNum(readyQualityCount)} / {fmtNum(qualityRows.length)} 可用
          </div>
          <div className="mt-1 text-[10px] text-slate-500">双边报价、OI、IV、Greeks、新鲜度</div>
          <div className="mt-1 text-[10px] text-slate-500">请求 {fmtNum(runtime?.request_stats?.calls)} · 重试 {fmtNum(runtime?.request_stats?.retries)} · 超时 {fmtNum(runtime?.request_stats?.timeouts)}</div>
        </div>
      </div>

      <div className="space-y-2">
        <div className="field-label">采集标的池与到期日策略</div>
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2 xl:grid-cols-3">
          {configuredUniverse(draft).map((row, index) => (
            <div key={`${row.underlying}-${index}`} className="space-y-2 rounded border border-slate-700 bg-slate-950/40 p-2">
              <div className="flex items-center gap-2">
                <input
                  type="checkbox"
                  className="h-4 w-4 shrink-0"
                  checked={row.enabled !== false}
                  onChange={(event) => patchUnderlying(index, { enabled: event.target.checked })}
                  aria-label={`启用 ${row.underlying}`}
                />
                <input
                  className="min-w-0 flex-1 bg-transparent font-mono text-sm text-slate-200 outline-none"
                  value={row.underlying}
                  onChange={(event) => patchUnderlying(index, { underlying: event.target.value.toUpperCase() })}
                  aria-label="标的代码"
                />
                <button
                  type="button"
                  className="h-8 w-8 shrink-0 text-xl text-slate-500 hover:text-rose-300 disabled:opacity-30"
                  onClick={() => removeUnderlying(index)}
                  disabled={configuredUniverse(draft).length <= 1}
                  title="删除标的"
                  aria-label={`删除 ${row.underlying}`}
                >
                  ×
                </button>
              </div>
              <div className="flex min-w-0 items-center gap-2">
                <select
                  className="input-base min-w-0 flex-1 py-1 text-xs"
                  value={expiryMode(row.expiry_mode)}
                  onChange={(event) => patchUnderlying(index, { expiry_mode: expiryMode(event.target.value) })}
                  aria-label={`${row.underlying} 到期日策略`}
                >
                  <option value="zero_dte">当日 0DTE</option>
                  <option value="nearest">最近到期</option>
                  <option value="selected_dtes">指定 DTE</option>
                  <option value="all_within_days">N 日内全部</option>
                </select>
                {row.expiry_mode === "selected_dtes" ? (
                  <input
                    className="input-base w-28 py-1 font-mono text-xs"
                    value={(row.selected_dtes || []).join(",")}
                    placeholder="0,2,7"
                    onChange={(event) => patchUnderlying(index, { selected_dtes: normalizedDtes(event.target.value) })}
                    aria-label={`${row.underlying} 指定 DTE`}
                  />
                ) : row.expiry_mode === "all_within_days" ? (
                  <input
                    className="input-base w-24 py-1 font-mono text-xs"
                    type="number"
                    min={0}
                    max={90}
                    value={row.expiry_days ?? 7}
                    onChange={(event) => patchUnderlying(index, { expiry_days: asInt(event.target.value, 7, 0, 90) })}
                    aria-label={`${row.underlying} 到期日范围`}
                  />
                ) : null}
              </div>
            </div>
          ))}
        </div>
        <div className="flex max-w-md gap-2">
          <input
            className="input-base min-w-0 flex-1 font-mono"
            value={newUnderlying}
            placeholder="例如 AAPL.US"
            onChange={(event) => setNewUnderlying(event.target.value.toUpperCase())}
            onKeyDown={(event) => {
              if (event.key === "Enter") {
                event.preventDefault();
                addUnderlying();
              }
            }}
          />
          <button type="button" className="btn-secondary w-11 px-0 text-xl" onClick={addUnderlying} title="添加标的" aria-label="添加标的">
            +
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
        <label>
          <div className="field-label">现价上下档数</div>
          <input
            className="input-base"
            type="number"
            min={1}
            max={100}
            step={1}
            value={draft?.strike_window ?? 15}
            onChange={(e) => patchDraft({ strike_window: asInt(e.target.value, 15, 1, 100) })}
          />
        </label>
        <label>
          <div className="field-label">无风险利率</div>
          <input className="input-base" type="number" min={-0.1} max={0.3} step={0.001} value={draft?.greeks_risk_free_rate ?? 0.04} onChange={(e) => patchDraft({ greeks_risk_free_rate: Number(e.target.value) })} />
        </label>
        <label>
          <div className="field-label">股息率</div>
          <input className="input-base" type="number" min={0} max={0.3} step={0.001} value={draft?.greeks_dividend_yield ?? 0.005} onChange={(e) => patchDraft({ greeks_dividend_yield: Number(e.target.value) })} />
        </label>
        <label>
          <div className="field-label">轮询秒数</div>
          <input
            className="input-base"
            type="number"
            min={5}
            max={3600}
            step={5}
            value={draft?.poll_seconds ?? 60}
            onChange={(e) => patchDraft({ poll_seconds: asInt(e.target.value, 60, 5, 3600) })}
          />
        </label>
        <label>
          <div className="field-label">链刷新秒数</div>
          <input
            className="input-base"
            type="number"
            min={30}
            max={3600}
            step={30}
            value={draft?.chain_refresh_seconds ?? 300}
            onChange={(e) => patchDraft({ chain_refresh_seconds: asInt(e.target.value, 300, 30, 3600) })}
          />
        </label>
        <label>
          <div className="field-label">开始 ET</div>
          <input className="input-base font-mono" value={draft?.collect_start_hhmm_et || "09:25"} onChange={(e) => patchDraft({ collect_start_hhmm_et: e.target.value })} />
        </label>
        <label>
          <div className="field-label">结束 ET</div>
          <input className="input-base font-mono" value={draft?.collect_end_hhmm_et || "16:05"} onChange={(e) => patchDraft({ collect_end_hhmm_et: e.target.value })} />
        </label>
        <label>
          <div className="field-label">账户 ID（可空）</div>
          <input className="input-base font-mono" value={draft?.account_id || ""} onChange={(e) => patchDraft({ account_id: e.target.value })} />
        </label>
        <label>
          <div className="field-label">期权报价无时区来源</div>
          <select
            className="input-base"
            value={draft?.provider_quote_timezone || "Asia/Shanghai"}
            onChange={(e) => patchDraft({ provider_quote_timezone: e.target.value })}
          >
            <option value="Asia/Shanghai">Asia/Shanghai（Longbridge 境内网关）</option>
            <option value="UTC">UTC（provider 字段本身是 UTC）</option>
            <option value="America/New_York">America/New_York（provider 使用美东）</option>
            <option value="unknown">未知（继续阻断，等待确认）</option>
          </select>
        </label>
        <label>
          <div className="field-label">Depth fallback 上限</div>
          <input
            className="input-base"
            type="number"
            min={0}
            max={500}
            step={10}
            value={draft?.depth_fallback_max_symbols_per_poll ?? 80}
            onChange={(e) => patchDraft({ depth_fallback_max_symbols_per_poll: asInt(e.target.value, 80, 0, 500) })}
          />
        </label>
        <label>
          <div className="field-label">选中 0DTE/1DTE 最低配额</div>
          <input
            className="input-base"
            type="number"
            min={0}
            max={100}
            step={1}
            value={draft?.depth_fallback_selected_min_symbols_per_poll ?? 16}
            onChange={(e) => patchDraft({ depth_fallback_selected_min_symbols_per_poll: asInt(e.target.value, 16, 0, 100) })}
          />
        </label>
        <label>
          <div className="field-label">优先 Depth 最大报价年龄（秒）</div>
          <input
            className="input-base"
            type="number"
            min={1}
            max={90}
            step={1}
            value={draft?.fresh_quote_depth_refresh_max_age_seconds ?? 60}
            onChange={(e) => patchDraft({ fresh_quote_depth_refresh_max_age_seconds: asInt(e.target.value, 60, 1, 90) })}
          />
        </label>
        <label>
          <div className="field-label">优先 Depth ATM 上下档</div>
          <input
            className="input-base"
            type="number"
            min={0}
            max={20}
            step={1}
            value={draft?.fresh_quote_depth_refresh_strike_window ?? 2}
            onChange={(e) => patchDraft({ fresh_quote_depth_refresh_strike_window: asInt(e.target.value, 2, 0, 20) })}
          />
        </label>
        <label>
          <div className="field-label">优先 Depth 每轮上限</div>
          <input
            className="input-base"
            type="number"
            min={0}
            max={100}
            step={1}
            value={draft?.fresh_quote_depth_refresh_max_symbols_per_poll ?? 16}
            onChange={(e) => patchDraft({ fresh_quote_depth_refresh_max_symbols_per_poll: asInt(e.target.value, 16, 0, 100) })}
          />
        </label>
        <label>
          <div className="field-label">请求间隔（秒）</div>
          <input className="input-base" type="number" min={0} max={5} step={0.05} value={draft?.request_min_interval_seconds ?? 0.15} onChange={(e) => patchDraft({ request_min_interval_seconds: Number(e.target.value) })} />
        </label>
        <label>
          <div className="field-label">失败重试次数</div>
          <input className="input-base" type="number" min={0} max={5} step={1} value={draft?.request_max_retries ?? 2} onChange={(e) => patchDraft({ request_max_retries: asInt(e.target.value, 2, 0, 5) })} />
        </label>
        <label>
          <div className="field-label">请求超时（秒）</div>
          <input className="input-base" type="number" min={1} max={60} step={1} value={draft?.request_timeout_seconds ?? 12} onChange={(e) => patchDraft({ request_timeout_seconds: asInt(e.target.value, 12, 1, 60) })} />
        </label>
        <label>
          <div className="field-label">每日 API 配额（0=不限）</div>
          <input className="input-base" type="number" min={0} max={10000000} step={100} value={draft?.request_quota_daily_limit ?? 0} onChange={(e) => patchDraft({ request_quota_daily_limit: asInt(e.target.value, 0, 0, 10000000) })} />
        </label>
        <label>
          <div className="field-label">单次请求成本</div>
          <input className="input-base" type="number" min={0} step={0.0001} value={draft?.request_cost_per_request ?? 0} onChange={(e) => patchDraft({ request_cost_per_request: Math.max(0, Number(e.target.value) || 0) })} />
        </label>
        <label>
          <div className="field-label">核心标的（逗号分隔）</div>
          <input className="input-base font-mono" value={(draft?.request_quota_core_underlyings || ["QQQ.US", "SPY.US"]).join(", ")} onChange={(e) => patchDraft({ request_quota_core_underlyings: e.target.value.split(",").map(normalizeSymbol).filter(Boolean) })} />
        </label>
      </div>

      <div className="flex flex-wrap gap-2 text-xs">
        <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.full_chain ?? false))}`}>
          <input type="checkbox" className="h-4 w-4" checked={Boolean(draft?.full_chain ?? false)} onChange={(e) => patchDraft({ full_chain: e.target.checked })} />
          完整期权链
        </label>
        <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.include_calls ?? true))}`}>
          <input type="checkbox" className="h-4 w-4" checked={Boolean(draft?.include_calls ?? true)} onChange={(e) => patchDraft({ include_calls: e.target.checked })} />
          Call
        </label>
        <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.include_puts ?? true))}`}>
          <input type="checkbox" className="h-4 w-4" checked={Boolean(draft?.include_puts ?? true)} onChange={(e) => patchDraft({ include_puts: e.target.checked })} />
          Put
        </label>
        <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.fallback_depth ?? true))}`}>
          <input type="checkbox" className="h-4 w-4" checked={Boolean(draft?.fallback_depth ?? true)} onChange={(e) => patchDraft({ fallback_depth: e.target.checked })} />
          Depth fallback
        </label>
        <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.fresh_quote_depth_refresh_enabled ?? true))}`}>
          <input type="checkbox" className="h-4 w-4" checked={Boolean(draft?.fresh_quote_depth_refresh_enabled ?? true)} onChange={(e) => patchDraft({ fresh_quote_depth_refresh_enabled: e.target.checked })} />
          优先 Depth 修复
        </label>
        <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.standard_only ?? false))}`}>
          <input type="checkbox" className="h-4 w-4" checked={Boolean(draft?.standard_only ?? false)} onChange={(e) => patchDraft({ standard_only: e.target.checked })} />
          Standard only
        </label>
      </div>

      <section className="space-y-2 rounded-lg border border-cyan-500/20 bg-cyan-950/10 p-3" aria-label="DTE 独立采集预算">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <div>
            <div className="field-label text-cyan-100">DTE 独立采集预算</div>
            <div className="mt-1 text-[11px] text-slate-500">0DTE 与 1DTE 各自保留 Depth 预算，避免同一轮互相挤占。</div>
          </div>
          <label className={`flex cursor-pointer items-center gap-2 rounded-lg border px-3 py-2 ${toggleClass(Boolean(draft?.dte_budget?.enabled))}`}>
            <input
              type="checkbox"
              className="h-4 w-4"
              checked={Boolean(draft?.dte_budget?.enabled)}
              onChange={(event) => patchDteBudget({ enabled: event.target.checked })}
            />
            启用分离预算
          </label>
        </div>
        <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
          {[0, 1].map((dte) => (
            <label key={dte}>
              <div className="field-label">{dte}DTE Depth 预算（每轮请求数）</div>
              <input
                className="input-base"
                type="number"
                min={0}
                max={10000}
                step={1}
                value={draft?.dte_budget?.budgets?.[String(dte)] ?? 0}
                onChange={(event) => patchDteBudgetValue(dte, event.target.value)}
              />
            </label>
          ))}
        </div>
      </section>

      <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2">
        <div className="field-label">SQLite 路径</div>
        <div className="mt-1 break-all font-mono text-xs text-slate-300">{draft?.db_path || store?.db_path || "-"}</div>
      </div>

      {runtime?.last_error || runtime?.error ? (
        <div className="rounded-lg border border-amber-500/35 bg-amber-950/20 px-3 py-2 text-xs text-amber-100">
          {runtime.last_error || runtime.error}
        </div>
      ) : null}

      {runtime?.request_usage ? (
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2 text-xs text-slate-300">
          API 用量：{fmtNum(runtime.request_usage.calls)} 次
          {runtime.request_usage.daily_limit ? ` / ${fmtNum(runtime.request_usage.daily_limit)}（${fmtNum(runtime.request_usage.usage_pct, 1)}%）` : "（不限额）"}
          {runtime.request_usage.estimated_cost ? ` · 估算成本 ${runtime.request_usage.estimated_cost}` : ""}
          {runtime.request_usage.state && runtime.request_usage.state !== "unlimited" ? ` · ${runtime.request_usage.state}` : ""}
        </div>
      ) : null}

      {runtime?.fresh_quote_depth_refresh ? (
        <div className="rounded-lg border border-slate-700 bg-slate-950/40 px-3 py-2 text-xs text-slate-300">
          <div className="font-medium text-slate-100">本轮优先 Depth 修复</div>
          <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-slate-400">
            <span>候选 {fmtNum(runtime.fresh_quote_depth_refresh.eligible_symbols)}</span>
            <span>尝试 {fmtNum(runtime.fresh_quote_depth_refresh.attempted)}</span>
            <span>完整 {fmtNum(runtime.fresh_quote_depth_refresh.complete_depth_responses)}</span>
            <span>部分 {fmtNum(runtime.fresh_quote_depth_refresh.partial_depth_responses)}</span>
            <span>失败 {fmtNum(runtime.fresh_quote_depth_refresh.failed)}</span>
            <span>预算跳过 {fmtNum(runtime.fresh_quote_depth_refresh.skipped_due_to_budget)}</span>
            {runtime.depth_schedule ? (
              <>
                <span>重点合约双边量 {fmtNum(runtime.depth_schedule.priority_pool_with_size)} / {fmtNum(runtime.depth_schedule.priority_pool_symbols)}</span>
                <span>可执行 {fmtNum(runtime.depth_schedule.priority_pool_executable)} / {fmtNum(runtime.depth_schedule.priority_pool_symbols)}</span>
                <span>策略优先 {fmtNum(runtime.depth_schedule.worker_priority_symbols)} 标的 · 深度 {fmtNum(runtime.depth_schedule.worker_priority_complete)} / {fmtNum(runtime.depth_schedule.worker_priority_attempted)} 完整</span>
                {runtime.depth_schedule.worker_priority_roles ? <span>持仓 {fmtNum(runtime.depth_schedule.worker_priority_roles.position)} · 近期选中 {fmtNum(runtime.depth_schedule.worker_priority_roles.candidate)} · 当日已交易 {fmtNum(runtime.depth_schedule.worker_priority_roles.traded)} · 可执行 {fmtNum(runtime.depth_schedule.worker_priority_executable)} / {fmtNum(runtime.depth_schedule.worker_priority_symbols)} · 预算待刷新 {fmtNum(runtime.depth_schedule.worker_priority_deferred)}</span> : null}
                {runtime.depth_schedule.dte_budgets && Object.keys(runtime.depth_schedule.dte_budgets).length ? (
                  <span className="basis-full border-t border-slate-800 pt-1 text-slate-300">
                    DTE 预算：{Object.entries(runtime.depth_schedule.dte_budgets)
                      .sort(([left], [right]) => Number(left) - Number(right))
                      .map(([key, budget]) => `${budget.dte ?? key}DTE ${fmtNum(budget.attempted)} / ${fmtNum(budget.initial)} 已用，剩余 ${fmtNum(budget.remaining)}`)
                      .join(" · ")}
                  </span>
                ) : null}
              </>
            ) : null}
          </div>
          {Object.keys(runtime.fresh_quote_depth_refresh.candidate_reason_counts || {}).length ? (
            <div className="mt-1 flex flex-wrap gap-1">
              {Object.entries(runtime.fresh_quote_depth_refresh.candidate_reason_counts || {}).map(([reason, count]) => (
                <span key={reason} className="rounded bg-slate-800/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
                  {reason} {fmtNum(count)}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      {collectorAlerts.length ? (
        <div className="rounded-lg border border-amber-500/35 bg-amber-950/20 px-3 py-2 text-xs text-amber-100">
          <div className="font-medium">采集告警 {collectorAlerts.length}</div>
          <div className="mt-1 space-y-1">
            {collectorAlerts.slice(0, 6).map((alert, index) => (
              <div key={`${alert.underlying || "alert"}-${index}`}>
                {alert.underlying || "采集器"} · {alert.type || "health"} · {alert.reasons?.join(", ") || alert.last_error || `failures ${alert.failures || 0}, timeouts ${alert.timeouts || 0}`}
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {primaryExpiryQualityCards.length ? (
        <section className="space-y-2" aria-label="按到期日的数据质量">
          <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
            <div className="field-label">按到期日的数据质量</div>
            <div className="text-[11px] text-slate-500">0DTE / 1DTE 分开核对报价、时间与深度补采</div>
          </div>
          <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
            {primaryExpiryQualityCards.map((row) => {
              const quality = row.quality;
              const verifiedDepth = firstFinite(
                quality.verified_depth_observed_contracts,
                quality.priority_depth_complete_contracts,
                quality.priority_depth_full_refresh_contracts,
                quality.priority_depth_executable_contracts,
              );
              const directDepth = firstFinite(
                quality.direct_depth_observed_contracts,
                quality.priority_depth_observed_contracts,
              );
              const staleExecutable = firstFinite(
                quality.provider_stale_executable_contracts,
                quality.provider_stale_contracts,
              );
              const futureContracts = firstFinite(
                quality.provider_future_executable_contracts,
                quality.provider_future_contracts,
              );
              return (
                <article key={row.key} className="min-w-0 rounded-lg border border-slate-700 bg-slate-950/40 p-3">
                  <div className="flex min-w-0 flex-wrap items-start justify-between gap-2">
                    <div className="min-w-0">
                      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <span className={`font-semibold ${qualityClass(quality.status)}`}>{expiryDteLabel(row.dte)}</span>
                        <span className="font-mono text-xs text-slate-300">{row.underlying}</span>
                      </div>
                      <div className="mt-1 font-mono text-[11px] text-slate-500">到期 {row.expiry || "-"}</div>
                    </div>
                    <div className={`shrink-0 rounded-full border border-current/30 px-2 py-0.5 text-xs ${qualityClass(quality.status)}`}>
                      {quality.status || "-"} · {fmtNum(quality.quality_score, 1)}
                    </div>
                  </div>

                  {quality.quality_layers ? (
                    <div className="mt-2 flex flex-wrap gap-x-3 gap-y-1 border-t border-slate-800 pt-2 text-[11px]">
                      {(["transport", "intraday_coverage", "point_in_time", "executable_quotes"] as const).map((layer) => (
                        <span key={layer} className={qualityClass(quality.quality_layers?.[layer]?.status)}>
                          {layer === "transport" ? "传输" : layer === "intraday_coverage" ? "覆盖" : layer === "point_in_time" ? "PIT" : "可执行"} {quality.quality_layers?.[layer]?.status || "unknown"}
                        </span>
                      ))}
                    </div>
                  ) : null}

                  <div className="mt-3 grid grid-cols-2 gap-x-4 gap-y-3 text-xs">
                    <div className="min-w-0">
                      <div className="text-slate-500">双边 + size 覆盖</div>
                      <div className="mt-1 font-medium text-slate-100">{fmtNum(quality.with_size_coverage_pct, 1)}%</div>
                      <div className="mt-0.5 text-[11px] text-slate-500">
                        {fmtNum(quality.with_size_contracts)} / {fmtNum(quality.total_contracts)} 份完整报价
                      </div>
                    </div>
                    <div className="min-w-0">
                      <div className="text-slate-500">Provider / 可执行年龄</div>
                      <div className="mt-1 font-medium text-slate-100">
                        {fmtSeconds(quality.provider_latest_age_seconds)} / {fmtSeconds(quality.executable_latest_age_seconds)}
                      </div>
                      <div className="mt-0.5 text-[11px] text-slate-500">原始时间 / 可用于决策的时间</div>
                    </div>
                    <div className="min-w-0">
                      <div className="text-slate-500">过期 / future</div>
                      <div className="mt-1 font-medium text-slate-100">{fmtNum(staleExecutable)} / {fmtNum(futureContracts)}</div>
                      <div className="mt-0.5 text-[11px] text-slate-500">可执行过期 / Provider 时间在未来</div>
                    </div>
                    <div className="min-w-0">
                      <div className="text-slate-500">完整 Depth 刷新</div>
                      <div className="mt-1 font-medium text-slate-100">{fmtNum(verifiedDepth)}</div>
                      <div className="mt-0.5 text-[11px] text-slate-500">直接观察 {fmtNum(directDepth)} 份</div>
                    </div>
                  </div>

                  <div className="mt-3 flex flex-wrap gap-x-3 gap-y-1 border-t border-slate-800 pt-2 text-[11px] text-slate-500">
                    <span>
                      时钟偏移 P50 / P95：{fmtSeconds(quality.provider_clock_offset_p50_seconds)} / {fmtSeconds(quality.provider_clock_offset_p95_seconds)}
                    </span>
                    <span>
                      容忍内 / 超出：{fmtNum(quality.provider_clock_skew_within_tolerance_contracts)} / {fmtNum(quality.provider_clock_skew_exceeded_contracts)}
                    </span>
                    {quality.provider_future_tolerance_seconds != null ? <span>future 容忍 {fmtSeconds(quality.provider_future_tolerance_seconds)}</span> : null}
                  </div>

                  {quality.reasons?.length ? (
                    <div className="mt-2 flex flex-wrap gap-1">
                      {quality.reasons.slice(0, 5).map((reason) => (
                        <span key={reason} className="max-w-full break-words rounded bg-slate-800/80 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
                          {reason}
                        </span>
                      ))}
                    </div>
                  ) : null}
                </article>
              );
            })}
          </div>
        </section>
      ) : null}

      {runtime?.underlying_results?.length ? (
        <div className="table-shell">
          <table className="min-w-full text-left text-xs">
            <thead className="table-head">
              <tr>
                <th className="px-3 py-2 font-medium">标的</th>
                <th className="px-3 py-2 font-medium">状态</th>
                <th className="px-3 py-2 text-right font-medium">现价</th>
                <th className="px-3 py-2 font-medium">到期日策略</th>
                <th className="px-3 py-2 text-right font-medium">本轮合约</th>
                <th className="px-3 py-2 text-right font-medium">质量</th>
                <th className="px-3 py-2 text-right font-medium">今日快照</th>
              </tr>
            </thead>
            <tbody>
              {runtime.underlying_results.map((row, index) => {
                const symbol = String(row.underlying || "-");
                const symbolStore = status?.stores_by_underlying?.[symbol];
                const quality = status?.quality_by_underlying?.[symbol];
                const metrics = status?.chain_metrics_by_underlying?.[symbol];
                const expiryText = row.expiry_dates?.length ? row.expiry_dates.join(", ") : row.expiry || "-";
                return (
                  <tr key={`${symbol}-${index}`} className="border-t border-slate-800">
                    <td className="px-3 py-2 font-mono text-slate-200">{symbol}</td>
                    <td className={`px-3 py-2 ${row.status === "error" ? "text-rose-300" : row.status?.startsWith("idle") ? "text-amber-300" : "text-emerald-300"}`}>
                      {row.status || "-"}
                    </td>
                    <td className="px-3 py-2 text-right text-slate-200">{fmtPrice(row.underlying_price)}</td>
                    <td className="px-3 py-2 text-slate-400">
                      <div>{expiryModeLabel(row.expiry_mode)}</div>
                      <div className="font-mono text-[10px] text-slate-500">{expiryText}</div>
                    </td>
                    <td className="px-3 py-2 text-right text-slate-300">{fmtNum(row.symbols_collected)} / {fmtNum(row.symbols_targeted)}</td>
                    <td className={`px-3 py-2 text-right ${qualityClass(quality?.status)}`}>
                      <div>{quality ? `${quality.status || "-"} ${fmtNum(quality.quality_score, 1)}` : "-"}</div>
                      {metrics?.atm_iv != null ? <div className="text-[10px] text-slate-500">ATM IV {fmtNum(metrics.atm_iv * 100, 1)}%</div> : null}
                    </td>
                    <td className="px-3 py-2 text-right text-slate-300">{fmtNum(symbolStore?.snapshots)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : null}

      {qualityRows.length ? (
        <div className="table-shell">
          <table className="min-w-full text-left text-xs">
            <thead className="table-head">
              <tr>
                <th className="px-3 py-2 font-medium">质量标的</th>
                <th className="px-3 py-2 text-right font-medium">评分</th>
                <th className="px-3 py-2 text-right font-medium">双边报价</th>
                <th className="px-3 py-2 text-right font-medium">OI / IV / Greeks</th>
                <th className="px-3 py-2 text-right font-medium">最新年龄</th>
                <th className="px-3 py-2 text-right font-medium">IV 偏斜 / OI 比</th>
              </tr>
            </thead>
            <tbody>
              {qualityRows.map(([symbol, quality]) => (
                <tr key={symbol} className="border-t border-slate-800">
                  <td className={`px-3 py-2 font-mono ${qualityClass(quality?.status)}`}>{symbol} {quality?.status || "-"}</td>
                  <td className="px-3 py-2 text-right text-slate-200">{fmtNum(quality?.quality_score, 1)}</td>
                  <td className="px-3 py-2 text-right text-slate-300">{fmtNum(quality?.bid_ask_coverage_pct, 1)}%</td>
                  <td className="px-3 py-2 text-right text-slate-300">
                    {fmtNum(quality?.open_interest_coverage_pct, 0)}% / {fmtNum(quality?.iv_coverage_pct, 0)}% / {fmtNum(quality?.greeks_coverage_pct, 0)}%
                  </td>
                  <td className="px-3 py-2 text-right text-slate-400">{fmtNum(quality?.latest_age_seconds, 0)}s</td>
                  <td className="px-3 py-2 text-right text-slate-400">
                    {(() => {
                      const metrics = status?.chain_metrics_by_underlying?.[symbol];
                      return metrics ? `${fmtNum(metrics.put_call_iv_skew, 4)} / ${fmtNum(metrics.put_call_open_interest_ratio, 2)}` : "-";
                    })()}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}

      {latestRows.length ? (
        <div className="table-shell">
          <table className="min-w-full text-left text-xs">
            <thead className="table-head">
              <tr>
                <th className="px-3 py-2 font-medium">分钟</th>
                <th className="px-3 py-2 font-medium">标的</th>
                <th className="px-3 py-2 font-medium">合约</th>
                <th className="px-3 py-2 text-right font-medium">Bid</th>
                <th className="px-3 py-2 text-right font-medium">Ask</th>
                <th className="px-3 py-2 text-right font-medium">Last</th>
                <th className="px-3 py-2 text-right font-medium">Samples</th>
              </tr>
            </thead>
            <tbody>
              {latestRows.map((row, idx) => (
                <tr key={`${row.option_symbol || idx}-${row.minute_et || ""}`} className="border-t border-slate-800">
                  <td className="px-3 py-2 text-slate-400">{shortTs(row.minute_et)}</td>
                  <td className="px-3 py-2 font-mono text-slate-400">{row.underlying || "-"}</td>
                  <td className="px-3 py-2 font-mono text-slate-300">{row.option_symbol || "-"}</td>
                  <td className="px-3 py-2 text-right text-slate-200">{fmtPrice(row.bid)}</td>
                  <td className="px-3 py-2 text-right text-slate-200">{fmtPrice(row.ask)}</td>
                  <td className="px-3 py-2 text-right text-slate-200">{fmtPrice(row.last)}</td>
                  <td className="px-3 py-2 text-right text-slate-400">{fmtNum(row.samples)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </div>
  );
}
