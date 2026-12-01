"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { PageShell } from "@/components/ui/page-shell";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";

type StatusKey = "online" | "stale" | "degraded" | "offline" | "misconfigured" | "not_configured";

type CloudError = {
  scope?: string;
  message?: string;
};

type CacheFile = {
  file?: string;
  symbol?: string;
  kline?: string;
  days?: number;
  count?: number;
  symbol_count?: number;
  saved_at?: string;
  age_seconds?: number | null;
};

type CloudCollectorStatus = {
  ok?: boolean;
  configured?: boolean;
  status?: StatusKey | string;
  source_env?: string;
  base_url_masked?: string;
  checked_at?: string;
  read_only?: boolean;
  latency_ms?: number | null;
  health_ok?: boolean;
  health?: {
    app?: string;
    time?: string;
    time_age_seconds?: number | null;
    symbol?: string;
    kline?: string;
    days?: number;
    quote_context_ready?: boolean;
    quote_context_error?: string | null;
    background_history?: {
      enabled?: boolean;
      days?: number;
      kline?: string;
      poll_seconds?: number;
    };
  };
  credentials?: {
    longbridge?: {
      configured?: boolean;
      access_token_expiry?: string | null;
      access_token_expired?: boolean | null;
      expiry_available?: boolean;
    };
  };
  quote?: {
    symbol?: string;
    available?: boolean;
    last?: number;
    change_pct?: number;
    price_type?: string;
    prev_close?: number;
    updated_at?: string;
    quote_timestamp?: string;
    polled_at?: string;
    age_seconds?: number | null;
    last_underlying_poll_at?: string;
    last_underlying_poll_error?: string | null;
  };
  options?: {
    enabled?: boolean;
    poll_seconds?: number;
    strike_window?: number;
    pool_max_symbols?: number;
    push_enabled?: boolean;
    fallback_poll_seconds?: number;
    collect_window_et?: {
      start?: string;
      end?: string;
      inside_now?: boolean;
    };
    last_poll_at?: string;
    last_poll_age_seconds?: number | null;
    last_poll_count?: number;
    last_poll_expiry?: string;
    last_poll_selected_count?: number;
    last_option_error?: string | null;
    last_option_skip?: Record<string, unknown>;
    latest_available?: boolean;
    latest_count?: number;
    latest_expiry?: string;
    kline_saved_at?: string;
    kline_saved_age_seconds?: number | null;
    kline_symbol_count?: number;
    pool_count?: number;
    push_subscribed_count?: number;
    push_last_at?: string;
    push_last_error?: string | null;
    quality?: {
      coverage_pct?: number;
      bid_ask_coverage_pct?: number;
      incomplete_stream_count?: number;
      max_gap_minutes?: number;
      complete?: boolean;
    };
  };
  system?: {
    uptime_seconds?: number | null;
    load_average?: number[] | null;
    cpu_count?: number | null;
    memory?: {
      total_bytes?: number | null;
      available_bytes?: number | null;
      used_bytes?: number | null;
      used_percent?: number | null;
    };
    disk?: {
      path?: string;
      total_bytes?: number | null;
      used_bytes?: number | null;
      free_bytes?: number | null;
      used_percent?: number | null;
    };
  } | null;
  cache?: {
    ok?: boolean;
    files_count?: number;
    option_files_count?: number;
    recent_files?: CacheFile[];
    recent_option_files?: CacheFile[];
  };
  local_option_history?: {
    available?: boolean;
    path?: string;
    days?: number;
    start_date?: string | null;
    end_date?: string | null;
    option_symbol_count?: number;
    bar_count?: number;
    synced_at?: string | null;
  };
  errors?: CloudError[];
};

const STATUS_LABEL: Record<StatusKey, string> = {
  online: "在线",
  stale: "数据陈旧",
  degraded: "降级",
  offline: "离线",
  misconfigured: "配置错误",
  not_configured: "未配置",
};

function statusKey(value?: string): StatusKey {
  const key = String(value || "not_configured") as StatusKey;
  if (key in STATUS_LABEL) return key;
  return "degraded";
}

function statusClass(value?: string): string {
  const key = statusKey(value);
  if (key === "online") return "border-emerald-400/40 bg-emerald-400/10 text-emerald-100";
  if (key === "stale") return "border-amber-400/45 bg-amber-400/10 text-amber-100";
  if (key === "degraded") return "border-sky-400/40 bg-sky-400/10 text-sky-100";
  if (key === "not_configured") return "border-slate-600 bg-slate-900 text-slate-300";
  return "border-rose-400/45 bg-rose-400/10 text-rose-100";
}

function boolText(value?: boolean): string {
  if (value === true) return "是";
  if (value === false) return "否";
  return "-";
}

function numberText(value: unknown, digits = 0): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return "-";
  return num.toLocaleString("zh-CN", {
    maximumFractionDigits: digits,
    minimumFractionDigits: digits,
  });
}

function priceText(value: unknown): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return "-";
  return num.toFixed(2);
}

function pctText(value: unknown): string {
  const num = Number(value);
  if (!Number.isFinite(num)) return "-";
  return `${num >= 0 ? "+" : ""}${num.toFixed(2)}%`;
}

function ageText(value?: number | null): string {
  if (value == null || !Number.isFinite(Number(value))) return "-";
  const seconds = Math.max(0, Math.floor(Number(value)));
  if (seconds < 60) return `${seconds} 秒`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)} 小时`;
  return `${(seconds / 86400).toFixed(1)} 天`;
}

function timeText(value?: string | null): string {
  const text = String(value || "").trim();
  if (!text) return "-";
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return text.replace("T", " ").replace(/([+-]\d\d:\d\d|Z)$/, "");
  return date.toLocaleString("zh-CN", { hour12: false });
}

function bytesText(value?: number | null): string {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return "-";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let cur = num;
  let index = 0;
  while (cur >= 1024 && index < units.length - 1) {
    cur /= 1024;
    index += 1;
  }
  return `${cur.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

function metricTone(ok: boolean | undefined, warn = false): string {
  if (ok) return "text-emerald-300";
  if (warn) return "text-amber-300";
  return "text-rose-300";
}

function InfoRow({ label, value }: { label: string; value: string }) {
  return (
    <div className="flex items-center justify-between gap-3 border-b border-slate-800/70 py-2 text-sm last:border-b-0">
      <span className="text-slate-400">{label}</span>
      <span className="min-w-0 truncate text-right font-medium text-slate-100" title={value}>
        {value}
      </span>
    </div>
  );
}

function CacheTable({ title, rows }: { title: string; rows?: CacheFile[] }) {
  const items = rows || [];
  return (
    <div className="panel">
      <div className="mb-3 flex items-center justify-between gap-3">
        <h2 className="section-title">{title}</h2>
        <span className="tag-muted">{items.length} 条</span>
      </div>
      <div className="table-shell">
        <table className="min-w-full text-left text-sm">
          <thead className="table-head">
            <tr>
              <th className="px-3 py-2">文件</th>
              <th className="px-3 py-2">标的</th>
              <th className="px-3 py-2">数量</th>
              <th className="px-3 py-2">更新时间</th>
              <th className="px-3 py-2">年龄</th>
            </tr>
          </thead>
          <tbody>
            {items.length ? (
              items.map((row) => (
                <tr key={`${row.file}-${row.saved_at}`} className="border-t border-slate-800/70">
                  <td className="max-w-[18rem] truncate px-3 py-2 text-slate-200" title={row.file || ""}>
                    {row.file || "-"}
                  </td>
                  <td className="px-3 py-2 text-slate-300">
                    {row.symbol || "-"}
                    {row.kline ? <span className="ml-1 text-slate-500">{row.kline}</span> : null}
                    {row.days ? <span className="ml-1 text-slate-500">d{row.days}</span> : null}
                  </td>
                  <td className="px-3 py-2 text-slate-300">
                    {numberText(row.count ?? row.symbol_count)}
                  </td>
                  <td className="px-3 py-2 text-slate-300">{timeText(row.saved_at)}</td>
                  <td className="px-3 py-2 text-slate-300">{ageText(row.age_seconds)}</td>
                </tr>
              ))
            ) : (
              <tr>
                <td colSpan={5} className="px-3 py-6 text-center text-slate-500">
                  暂无缓存记录
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function CloudMonitorPage() {
  const [data, setData] = useState<CloudCollectorStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [syncing, setSyncing] = useState<"download" | "update" | "">("");
  const [syncMessage, setSyncMessage] = useState("");
  const [error, setError] = useState("");

  const loadStatus = useCallback(async (mode: "initial" | "refresh" = "refresh") => {
    if (mode === "initial") setLoading(true);
    else setRefreshing(true);
    setError("");
    try {
      const next = await localAgentGet<CloudCollectorStatus>("/admin/cloud-collector/status", {
        cacheTtlMs: 0,
        retries: 0,
        timeoutMs: 12000,
      });
      setData(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadStatus("initial");
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") void loadStatus();
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [loadStatus]);

  const syncOptionHistory = useCallback(
    async (action: "download" | "update") => {
      setSyncing(action);
      setError("");
      setSyncMessage("");
      try {
        const result = await localAgentPost<{
          downloaded_days?: number;
          already_present_days?: number;
          failed_days?: number;
          snapshot_error?: string | null;
          underlying_sync?: { date_range?: string[]; bar_count?: number } | null;
          underlying_error?: string | null;
        }>(
          "/admin/cloud-collector/options-history/download",
          { symbol: "QQQ.US", max_days: 60, refresh_today: action === "update" },
          { timeoutMs: 180000, retries: 0 }
        );
        const snapshotNote = result?.snapshot_error ? `；今日快照更新失败：${result.snapshot_error}` : "";
        const underlyingNote = result?.underlying_error
          ? `；标的 QQQ 1 分钟 K 线同步失败：${result.underlying_error}`
          : result?.underlying_sync?.date_range?.length === 2
            ? `；标的 QQQ 1 分钟 K 线已同步至 ${result.underlying_sync.date_range[1]}（${numberText(result.underlying_sync.bar_count)} 根）`
            : "";
        setSyncMessage(`已更新 ${numberText(result?.downloaded_days)} 个交易日，已跳过 ${numberText(result?.already_present_days)} 个已有交易日，失败 ${numberText(result?.failed_days)} 个${snapshotNote}${underlyingNote}`);
        await loadStatus();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        setSyncing("");
      }
    },
    [loadStatus]
  );

  const key = statusKey(data?.status);
  const statusLabel = STATUS_LABEL[key];
  const errors = useMemo(() => data?.errors || [], [data?.errors]);
  const optionWindow = data?.options?.collect_window_et;
  const system = data?.system;
  const memory = system?.memory;
  const disk = system?.disk;
  const loadAverage = system?.load_average?.length ? system.load_average.join(" / ") : "-";

  return (
    <PageShell>
      <div className="panel border-cyan-500/20 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-teal-950/20">
        <div className="page-header">
          <div>
            <h1 className="page-title">云采集器状态</h1>
            <div className="mt-1 text-sm text-slate-300">
              只读监控 AWS 云服务器与 QQQ 0DTE 行情采集链路，不包含交易控制。
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className={`inline-flex rounded-md border px-3 py-1.5 text-sm font-semibold ${statusClass(data?.status)}`}>
              {loading ? "加载中" : statusLabel}
            </span>
            <button type="button" className="btn-secondary" disabled={refreshing} onClick={() => void loadStatus()}>
              {refreshing ? "刷新中..." : "刷新"}
            </button>
            <button type="button" className="btn-secondary" disabled={Boolean(syncing) || !data?.configured} onClick={() => void syncOptionHistory("download")}>
              {syncing === "download" ? "更新中..." : "更新历史数据"}
            </button>
            <button type="button" className="btn-primary" disabled={Boolean(syncing) || !data?.configured} onClick={() => void syncOptionHistory("update")}>
              {syncing === "update" ? "更新中..." : "更新今日并同步"}
            </button>
          </div>
        </div>

        <div className="mt-4 grid grid-cols-1 gap-3 md:grid-cols-4">
          <div className="metric-card">
            <div className="field-label">云端连通</div>
            <div className={`mt-1 text-xl font-semibold ${metricTone(key === "online" || key === "stale" || key === "degraded", key === "stale")}`}>
              {loading ? "-" : statusLabel}
            </div>
            <div className="mt-1 text-xs text-slate-500">{data?.latency_ms != null ? `${data.latency_ms} ms` : "等待健康检查"}</div>
          </div>
          <div className="metric-card">
            <div className="field-label">QQQ 最新报价</div>
            <div className="mt-1 text-xl font-semibold text-slate-50">{priceText(data?.quote?.last)}</div>
            <div className="mt-1 text-xs text-slate-500">年龄 {ageText(data?.quote?.age_seconds)}</div>
          </div>
          <div className="metric-card">
            <div className="field-label">0DTE 期权快照</div>
            <div className="mt-1 text-xl font-semibold text-slate-50">{numberText(data?.options?.latest_count)}</div>
            <div className="mt-1 text-xs text-slate-500">年龄 {ageText(data?.options?.last_poll_age_seconds ?? data?.options?.kline_saved_age_seconds)}</div>
          </div>
          <div className="metric-card">
            <div className="field-label">磁盘使用</div>
            <div className="mt-1 text-xl font-semibold text-slate-50">
              {disk?.used_percent == null ? "-" : `${numberText(disk.used_percent, 1)}%`}
            </div>
            <div className="mt-1 text-xs text-slate-500">{bytesText(disk?.free_bytes)} 可用</div>
          </div>
        </div>
      </div>

      {error ? (
        <div className="panel border-rose-400/35 bg-rose-950/20 text-sm text-rose-100">
          本地后端读取云采集器状态失败：{error}
        </div>
      ) : null}
      {syncMessage ? <div className="panel border-emerald-400/35 bg-emerald-950/20 text-sm text-emerald-100">{syncMessage}</div> : null}

      {!data?.configured ? (
        <div className="panel border-amber-400/35 bg-amber-950/20 text-sm text-amber-100">
          还没有配置云采集器地址。请在开发端环境里设置 <code>QQQ_CLOUD_COLLECTOR_BASE_URL</code> 为云端 HTTPS 地址，例如 <code>https://collector.example.com</code>，并设置同一份 <code>QQQ_CLOUD_COLLECTOR_READ_TOKEN</code>；SSH 隧道仅用于紧急维护。
        </div>
      ) : null}

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-3">
        <div className="panel">
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="section-title">连接信息</h2>
            <span className="tag-muted">{data?.read_only ? "只读" : "未知"}</span>
          </div>
          <InfoRow label="地址来源" value={data?.source_env || "-"} />
          <InfoRow label="云端地址" value={data?.base_url_masked || "-"} />
          <InfoRow label="检查时间" value={timeText(data?.checked_at)} />
          <InfoRow label="健康检查" value={boolText(data?.health_ok)} />
          <InfoRow label="QuoteContext" value={boolText(data?.health?.quote_context_ready)} />
          <InfoRow label="Longbridge 行情凭证" value={data?.credentials?.longbridge?.configured ? "已配置" : "未配置"} />
          <InfoRow label="令牌到期时间" value={data?.credentials?.longbridge?.expiry_available ? timeText(data?.credentials?.longbridge?.access_token_expiry) : "凭证未提供到期时间"} />
          <InfoRow label="令牌状态" value={data?.credentials?.longbridge?.access_token_expired === true ? "已到期" : data?.credentials?.longbridge?.expiry_available ? "有效" : "以实时连通性为准"} />
          <InfoRow label="健康时间年龄" value={ageText(data?.health?.time_age_seconds)} />
          <InfoRow label="错误" value={data?.health?.quote_context_error || "-"} />
        </div>

        <div className="panel">
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="section-title">QQQ 行情</h2>
            <span className="tag-muted">{data?.quote?.price_type || "-"}</span>
          </div>
          <InfoRow label="标的" value={data?.quote?.symbol || data?.health?.symbol || "-"} />
          <InfoRow label="最新价" value={priceText(data?.quote?.last)} />
          <InfoRow label="涨跌幅" value={pctText(data?.quote?.change_pct)} />
          <InfoRow label="前收价" value={priceText(data?.quote?.prev_close)} />
          <InfoRow label="行情时间" value={timeText(data?.quote?.quote_timestamp || data?.quote?.updated_at)} />
          <InfoRow label="行情年龄" value={ageText(data?.quote?.age_seconds)} />
          <InfoRow label="采集轮询时间" value={timeText(data?.quote?.polled_at || data?.quote?.last_underlying_poll_at)} />
          <InfoRow label="轮询错误" value={data?.quote?.last_underlying_poll_error || "-"} />
        </div>

        <div className="panel">
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="section-title">0DTE 期权</h2>
            <span className={`inline-flex rounded-md border px-2.5 py-1 text-xs font-semibold ${data?.options?.enabled ? "border-emerald-400/40 bg-emerald-400/10 text-emerald-100" : "border-slate-600 bg-slate-900 text-slate-300"}`}>
              {data?.options?.enabled ? "已启用" : "未启用"}
            </span>
          </div>
          <InfoRow label="采集窗口" value={`${optionWindow?.start || "-"} - ${optionWindow?.end || "-"}`} />
          <InfoRow label="窗口内" value={boolText(optionWindow?.inside_now)} />
          <InfoRow label="轮询间隔" value={data?.options?.poll_seconds ? `${data.options.poll_seconds} 秒` : "-"} />
          <InfoRow label="行权价窗口" value={numberText(data?.options?.strike_window)} />
          <InfoRow label="最新快照" value={timeText(data?.options?.last_poll_at)} />
          <InfoRow label="快照数量" value={numberText(data?.options?.last_poll_count ?? data?.options?.latest_count)} />
          <InfoRow label="K线合约数" value={numberText(data?.options?.kline_symbol_count)} />
          <InfoRow label="固定合约池" value={`${numberText(data?.options?.pool_count)} / ${numberText(data?.options?.pool_max_symbols)}`} />
          <InfoRow label="实时推送" value={data?.options?.push_enabled ? `已启用 · ${numberText(data?.options?.push_subscribed_count)} 合约` : "未启用"} />
          <InfoRow label="数据覆盖率" value={data?.options?.quality?.coverage_pct == null ? "-" : `${numberText(data.options.quality.coverage_pct, 1)}%`} />
          <InfoRow label="最大分钟缺口" value={data?.options?.quality?.max_gap_minutes == null ? "-" : `${numberText(data.options.quality.max_gap_minutes)} 分钟`} />
          <InfoRow label="日终完整性" value={data?.options?.quality?.complete == null ? "待校验" : data.options.quality.complete ? "通过" : "待回补"} />
          <InfoRow label="期权错误" value={data?.options?.last_option_error || "-"} />
          <InfoRow label="推送错误" value={data?.options?.push_last_error || "-"} />
        </div>
      </div>

      <div className="panel">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="section-title">本地真实期权历史</h2>
            <p className="mt-1 text-xs text-slate-500">下载到开发端后会出现在期权 Agent Strategy Lab 的数据质量检查中。</p>
          </div>
          <span className="tag-muted">{data?.local_option_history?.available ? "已下载" : "未下载"}</span>
        </div>
        <div className="mt-3 grid grid-cols-2 gap-3 md:grid-cols-4">
          <InfoRow label="交易日" value={numberText(data?.local_option_history?.days)} />
          <InfoRow label="期权合约" value={numberText(data?.local_option_history?.option_symbol_count)} />
          <InfoRow label="1m K线" value={numberText(data?.local_option_history?.bar_count)} />
          <InfoRow label="覆盖范围" value={data?.local_option_history?.start_date && data?.local_option_history?.end_date ? `${data.local_option_history.start_date} 至 ${data.local_option_history.end_date}` : "-"} />
        </div>
        <p className="mt-3 text-xs leading-5 text-amber-100/80">当前 LAB 会识别这批真实数据的覆盖范围；策略信号与止盈止损的完整真实期权价格回放将在后续专用回测链路中启用。</p>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <div className="panel">
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="section-title">服务器资源</h2>
            <span className="tag-muted">{system ? "已返回" : "未返回"}</span>
          </div>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <div className="rounded-md border border-slate-800 bg-slate-950/50 p-3">
              <div className="field-label">Load Average</div>
              <div className="mt-1 text-lg font-semibold text-slate-50">{loadAverage}</div>
              <div className="mt-1 text-xs text-slate-500">CPU {system?.cpu_count ?? "-"}</div>
            </div>
            <div className="rounded-md border border-slate-800 bg-slate-950/50 p-3">
              <div className="field-label">运行时间</div>
              <div className="mt-1 text-lg font-semibold text-slate-50">{ageText(system?.uptime_seconds)}</div>
              <div className="mt-1 text-xs text-slate-500">云端进程只读状态</div>
            </div>
            <div className="rounded-md border border-slate-800 bg-slate-950/50 p-3">
              <div className="field-label">内存</div>
              <div className="mt-1 text-lg font-semibold text-slate-50">
                {memory?.used_percent == null ? "-" : `${numberText(memory.used_percent, 1)}%`}
              </div>
              <div className="mt-1 text-xs text-slate-500">
                {bytesText(memory?.used_bytes)} / {bytesText(memory?.total_bytes)}
              </div>
            </div>
            <div className="rounded-md border border-slate-800 bg-slate-950/50 p-3">
              <div className="field-label">磁盘</div>
              <div className="mt-1 text-lg font-semibold text-slate-50">
                {disk?.used_percent == null ? "-" : `${numberText(disk.used_percent, 1)}%`}
              </div>
              <div className="mt-1 truncate text-xs text-slate-500" title={disk?.path || ""}>
                {bytesText(disk?.used_bytes)} / {bytesText(disk?.total_bytes)}
              </div>
            </div>
          </div>
        </div>

        <div className="panel">
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="section-title">最近错误</h2>
            <span className="tag-muted">{errors.length} 条</span>
          </div>
          <div className="space-y-2">
            {errors.length ? (
              errors.map((item, index) => (
                <div key={`${item.scope}-${index}`} className="rounded-md border border-rose-400/25 bg-rose-950/20 px-3 py-2 text-sm">
                  <div className="font-semibold text-rose-100">{item.scope || "error"}</div>
                  <div className="mt-1 break-words text-rose-200/90">{item.message || "-"}</div>
                </div>
              ))
            ) : (
              <div className="rounded-md border border-emerald-400/25 bg-emerald-950/20 px-3 py-5 text-center text-sm text-emerald-100">
                暂无聚合错误
              </div>
            )}
            {data?.options?.last_option_skip ? (
              <div className="rounded-md border border-slate-700 bg-slate-950/50 px-3 py-2 text-sm text-slate-300">
                <div className="font-semibold text-slate-100">最近跳过</div>
                <pre className="mt-1 max-h-28 overflow-auto whitespace-pre-wrap text-xs text-slate-400">
                  {JSON.stringify(data.options.last_option_skip, null, 2)}
                </pre>
              </div>
            ) : null}
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <CacheTable title="QQQ 历史缓存" rows={data?.cache?.recent_files} />
        <CacheTable title="0DTE 期权缓存" rows={data?.cache?.recent_option_files} />
      </div>
    </PageShell>
  );
}
