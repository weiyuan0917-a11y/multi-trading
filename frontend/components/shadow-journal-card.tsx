"use client";

import { useCallback, useEffect, useState } from "react";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";

type AssetClass = "stock" | "options";

type ShadowJournalResult = {
  ok?: boolean;
  source?: string;
  asset_class?: string;
  filename?: string;
  row_count?: number;
  parsed_count?: number;
  warnings?: string[];
  summary?: Record<string, any>;
  behavior?: Array<{ severity?: string; title?: string; detail?: string }>;
  shadow_rules?: Array<{ title?: string; detail?: string }>;
  symbol_stats?: Array<Record<string, any>>;
  strategy_attribution?: Record<string, any>;
  strategy_stats?: Array<Record<string, any>>;
  attributed_trades?: Array<Record<string, any>>;
  broker_api?: Record<string, any>;
  saved_at?: string;
  start_date?: string;
  end_date?: string;
  duplicate_count?: number;
};

function fmt(value: any, digits = 2): string {
  const n = Number(value);
  if (!Number.isFinite(n)) return value === null || value === undefined || value === "" ? "-" : String(value);
  return n.toLocaleString(undefined, { maximumFractionDigits: digits });
}

function toneClass(tone?: string): string {
  const s = String(tone || "").toLowerCase();
  if (s === "ok") return "border-emerald-400/35 bg-emerald-400/10 text-emerald-100";
  if (s === "warn") return "border-amber-300/40 bg-amber-300/10 text-amber-100";
  if (s === "error") return "border-rose-400/40 bg-rose-400/10 text-rose-100";
  return "border-slate-600 bg-slate-800/70 text-slate-300";
}

function sourceLabel(source?: string): string {
  if (source === "broker_api") return "券商 API";
  if (source === "csv") return "CSV 导入";
  return source || "未分析";
}

export function ShadowJournalCard({
  assetClass,
  title,
  description,
}: {
  assetClass: AssetClass;
  title: string;
  description: string;
}) {
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<ShadowJournalResult | null>(null);
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const resp = await apiGet<ShadowJournalResult>(
          `/agent-strategy-lab/shadow-journal/latest?asset_class=${assetClass}`,
          { cacheTtlMs: 0, retries: 0, timeoutMs: 10000 }
        );
        if (!cancelled && resp?.ok) {
          setResult(resp);
          setStartDate(String(resp.start_date || ""));
          setEndDate(String(resp.end_date || ""));
        }
      } catch {
        // ponytail: last-result restore is optional; explicit analyze still works.
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [assetClass]);

  const analyzeCsv = useCallback(
    async (file: File | null) => {
      if (!file) return;
      setLoading(true);
      setError("");
      setMessage("");
      try {
        const content = await file.text();
        const resp = await apiPost<ShadowJournalResult>(
          "/agent-strategy-lab/shadow-journal/analyze",
          { filename: file.name, content, asset_class: assetClass, start_date: startDate, end_date: endDate },
          { timeoutMs: 30000, retries: 0 }
        );
        setResult(resp);
        setMessage(resp?.ok ? "交易日志分析完成。" : "交易日志已读取，但没有识别到有效交易记录。");
      } catch (e: any) {
        setError(e?.message || "交易日志分析失败");
      } finally {
        setLoading(false);
      }
    },
    [assetClass, endDate, startDate]
  );

  const analyzeBrokerOrders = useCallback(async () => {
    setLoading(true);
    setError("");
    setMessage("");
    try {
      const resp = await apiGet<ShadowJournalResult>(
        `/agent-strategy-lab/shadow-journal/broker-orders?status=all&asset_class=${assetClass}&start_date=${encodeURIComponent(startDate)}&end_date=${encodeURIComponent(endDate)}`,
        { cacheTtlMs: 0, retries: 0, timeoutMs: 30000 }
      );
      setResult(resp);
      setMessage(resp?.ok ? "已读取券商订单并生成影子账户画像。" : "券商订单已读取，但没有可分析的成交记录。");
    } catch (e: any) {
      setError(e?.message || "读取券商订单失败");
    } finally {
      setLoading(false);
    }
  }, [assetClass, endDate, startDate]);

  return (
    <section className="panel">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="section-title">{title}</div>
          <p className="mt-1 max-w-3xl text-xs leading-5 text-slate-500">{description}</p>
        </div>
        <span className="tag-muted">{sourceLabel(result?.source)}</span>
      </div>

      <div className="mt-4 flex flex-wrap items-center gap-2">
        <input
          type="date"
          className="input-base w-auto"
          value={startDate}
          onChange={(event) => setStartDate(event.target.value)}
          disabled={loading}
          aria-label="开始日期"
        />
        <input
          type="date"
          className="input-base w-auto"
          value={endDate}
          onChange={(event) => setEndDate(event.target.value)}
          disabled={loading}
          aria-label="结束日期"
        />
        <label className="btn-secondary cursor-pointer">
          导入 CSV
          <input
            type="file"
            accept=".csv,.txt,text/csv,text/plain"
            className="hidden"
            disabled={loading}
            onChange={(event) => {
              const file = event.currentTarget.files?.[0] || null;
              event.currentTarget.value = "";
              void analyzeCsv(file);
            }}
          />
        </label>
        <button type="button" className="btn-secondary" onClick={() => void analyzeBrokerOrders()} disabled={loading}>
          {loading ? "读取中..." : "读取券商订单"}
        </button>
        {result?.broker_api ? (
          <span className="text-xs text-slate-500">
            券商订单 股票 {fmt(result.broker_api.stock_orders, 0)} / 期权 {fmt(result.broker_api.option_orders, 0)}
            {" · "}
            可分析成交 股票 {fmt(result.broker_api.stock_records, 0)} / 期权 {fmt(result.broker_api.option_records, 0)}
          </span>
        ) : null}
        {result?.saved_at ? <span className="text-xs text-slate-500">上次保存 {String(result.saved_at).replace("T", " ").slice(0, 19)}</span> : null}
      </div>

      {error ? <div className="mt-3 rounded-lg border border-rose-400/35 bg-rose-500/10 px-3 py-2 text-sm text-rose-100">{error}</div> : null}
      {message ? <div className="mt-3 rounded-lg border border-emerald-400/35 bg-emerald-500/10 px-3 py-2 text-sm text-emerald-100">{message}</div> : null}

      {result ? (
        <div className="mt-4 space-y-3">
          {result.warnings?.length ? (
            <div className="rounded-lg border border-amber-300/30 bg-amber-300/10 px-3 py-2 text-xs leading-5 text-amber-100">
              {result.warnings.join(" ")}
            </div>
          ) : null}

          <div className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-6">
            {[
              { label: "识别交易", value: fmt(result.summary?.total_trades ?? result.parsed_count, 0) },
              { label: "标的数", value: fmt(result.summary?.symbols, 0) },
              { label: "交易日", value: fmt(result.summary?.days, 0) },
              { label: "成交额", value: fmt(result.summary?.total_turnover, 0) },
              { label: "费用", value: fmt(result.summary?.total_fee, 2) },
              { label: "胜率", value: result.summary?.win_rate_pct == null ? "-" : `${fmt(result.summary.win_rate_pct)}%` },
              { label: "去重", value: fmt(result.duplicate_count, 0) },
            ].map((item) => (
              <div key={item.label} className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-xs text-slate-500">{item.label}</div>
                <div className="mt-1 text-lg font-semibold text-slate-100">{item.value}</div>
              </div>
            ))}
          </div>

          {result.ok ? (
            <>
            <div className="grid grid-cols-1 gap-3 xl:grid-cols-[1fr_1fr_1.1fr]">
              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-sm font-semibold text-slate-100">行为提示</div>
                <div className="mt-3 space-y-2">
                  {(result.behavior || []).slice(0, 4).map((item, idx) => (
                    <div key={`${item.title || "behavior"}-${idx}`} className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-semibold text-slate-200">{item.title || "-"}</span>
                        <span className={`rounded-full border px-2 py-0.5 text-[11px] ${toneClass(item.severity)}`}>{item.severity || "info"}</span>
                      </div>
                      <div className="mt-1 text-xs leading-5 text-slate-400">{item.detail || "-"}</div>
                    </div>
                  ))}
                </div>
              </div>

              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="text-sm font-semibold text-slate-100">影子规则雏形</div>
                <div className="mt-3 space-y-2">
                  {(result.shadow_rules || []).slice(0, 5).map((item, idx) => (
                    <div key={`${item.title || "rule"}-${idx}`} className="rounded-md border border-slate-800 bg-slate-950/45 p-2">
                      <div className="text-xs font-semibold text-cyan-100">{item.title || "-"}</div>
                      <div className="mt-1 text-xs leading-5 text-slate-400">{item.detail || "-"}</div>
                    </div>
                  ))}
                </div>
              </div>

              <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
                <div className="mb-3 flex items-center justify-between gap-2">
                  <div className="text-sm font-semibold text-slate-100">Top 标的</div>
                  <span className="text-[11px] text-slate-500">按成交额排序</span>
                </div>
                <div className="overflow-auto rounded-md border border-slate-800">
                  <table className="min-w-full text-left text-xs">
                    <thead className="table-head">
                      <tr>
                        <th className="px-2 py-1.5">标的</th>
                        <th className="px-2 py-1.5">笔数</th>
                        <th className="px-2 py-1.5">成交额</th>
                        <th className="px-2 py-1.5">盈亏</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(result.symbol_stats || []).slice(0, 6).map((row) => (
                        <tr key={String(row.symbol || "-")} className="border-t border-slate-800">
                          <td className="px-2 py-1.5 font-mono text-cyan-100">{String(row.symbol || "-")}</td>
                          <td className="px-2 py-1.5 text-slate-300">{fmt(row.trades, 0)}</td>
                          <td className="px-2 py-1.5 text-slate-300">{fmt(row.turnover, 0)}</td>
                          <td className="px-2 py-1.5 text-slate-300">{fmt(row.pnl)}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>

            <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3">
              <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
                <div>
                  <div className="text-sm font-semibold text-slate-100">策略归因</div>
                  <div className="mt-1 text-[11px] text-slate-500">按标的、方向和时间窗口近似匹配现有策略信号</div>
                </div>
                <span className="text-[11px] text-slate-500">
                  已载入信号 {fmt(result.strategy_attribution?.signals_loaded, 0)}
                </span>
              </div>
              <div className="mb-3 grid grid-cols-2 gap-2 md:grid-cols-4">
                {[
                  { label: "已匹配", value: fmt(result.strategy_attribution?.matched_trades, 0) },
                  { label: "未匹配", value: fmt(result.strategy_attribution?.unmatched_trades, 0) },
                  { label: "订单号精确", value: fmt(result.strategy_attribution?.exact_order_matches, 0) },
                  { label: "时间近似", value: fmt(result.strategy_attribution?.symbol_time_matches, 0) },
                ].map((item) => (
                  <div key={item.label} className="rounded-md border border-slate-800 bg-slate-950/45 px-3 py-2">
                    <div className="text-[11px] text-slate-500">{item.label}</div>
                    <div className="mt-1 text-base font-semibold text-slate-100">{item.value}</div>
                  </div>
                ))}
              </div>
              <div className="overflow-auto rounded-md border border-slate-800">
                <table className="min-w-full text-left text-xs">
                  <thead className="table-head">
                    <tr>
                      <th className="px-2 py-1.5">策略</th>
                      <th className="px-2 py-1.5">笔数</th>
                      <th className="px-2 py-1.5">匹配</th>
                      <th className="px-2 py-1.5">成交额</th>
                      <th className="px-2 py-1.5">盈亏</th>
                      <th className="px-2 py-1.5">胜率</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(result.strategy_stats || []).slice(0, 8).map((row) => (
                      <tr key={String(row.strategy || "-")} className="border-t border-slate-800">
                        <td className="max-w-[260px] truncate px-2 py-1.5 text-cyan-100" title={String(row.strategy || "-")}>
                          {String(row.strategy || "-")}
                        </td>
                        <td className="px-2 py-1.5 text-slate-300">{fmt(row.trades, 0)}</td>
                        <td className="px-2 py-1.5 text-slate-300">{fmt(row.matched_trades, 0)}</td>
                        <td className="px-2 py-1.5 text-slate-300">{fmt(row.turnover, 0)}</td>
                        <td className="px-2 py-1.5 text-slate-300">{fmt(row.pnl)}</td>
                        <td className="px-2 py-1.5 text-slate-300">{row.win_rate_pct == null ? "-" : `${fmt(row.win_rate_pct)}%`}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {result.attributed_trades?.length ? (
                <div className="mt-3 overflow-auto rounded-md border border-slate-800">
                  <table className="min-w-full text-left text-xs">
                    <thead className="table-head">
                      <tr>
                        <th className="px-2 py-1.5">最近成交</th>
                        <th className="px-2 py-1.5">方向</th>
                        <th className="px-2 py-1.5">策略</th>
                        <th className="px-2 py-1.5">匹配方式</th>
                        <th className="px-2 py-1.5">时间差</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(result.attributed_trades || []).slice(0, 6).map((row, idx) => (
                        <tr key={`${row.symbol || "-"}-${row.date || "-"}-${idx}`} className="border-t border-slate-800">
                          <td className="px-2 py-1.5">
                            <div className="font-mono text-cyan-100">{String(row.symbol || "-")}</div>
                            <div className="text-[11px] text-slate-500">{String(row.date || "-")}</div>
                          </td>
                          <td className="px-2 py-1.5 text-slate-300">{String(row.side || "-")}</td>
                          <td className="max-w-[220px] truncate px-2 py-1.5 text-slate-300" title={String(row.strategy || "-")}>
                            {String(row.strategy || "-")}
                          </td>
                          <td className="px-2 py-1.5 text-slate-300">{String(row.match_kind || "-")}</td>
                          <td className="px-2 py-1.5 text-slate-300">
                            {row.match_seconds == null ? "-" : `${fmt(Number(row.match_seconds) / 60, 1)} 分钟`}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null}
            </div>
            </>
          ) : (
            <div className="rounded-lg border border-slate-700/70 bg-slate-950/35 p-3 text-sm text-slate-400">
              没有识别到有效成交记录。若“券商订单”大于 0 但“可分析成交”为 0，通常是这些订单未成交、缺少成交数量/成交价/成交时间，或被日期范围过滤；完整历史建议用交割单 CSV 复核。
            </div>
          )}
        </div>
      ) : (
        <div className="mt-4 rounded-lg border border-slate-700/70 bg-slate-950/35 p-3 text-xs leading-5 text-slate-400">
          券商 API 适合快速读取当前可见订单/成交记录；完整历史、费用和已实现盈亏通常仍以券商交割单 CSV 为准。
        </div>
      )}
    </section>
  );
}
