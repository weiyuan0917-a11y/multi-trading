"use client";

import { useEffect, useMemo, useState } from "react";
import { Calculator, ChevronLeft, ChevronRight, RefreshCw, Search, Send, SlidersHorizontal } from "lucide-react";
import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  type ColumnDef,
  type SortingState,
  useReactTable,
} from "@tanstack/react-table";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";
import { positionContractMultiplier } from "@/lib/us-option-position";
import { PageShell } from "@/components/ui/page-shell";
import { buildSwrOptions, SWR_INTERVALS } from "@/lib/swr-config";
import useSWR from "swr";
import dynamic from "next/dynamic";

const ReactECharts = dynamic(() => import("echarts-for-react"), { ssr: false });

type SetupAccountItem = {
  account_id: string;
  is_default?: boolean;
};

type SetupAccountsResponse = {
  default_account_id?: string | null;
  accounts?: SetupAccountItem[];
};

type Leg = { symbol: string; side: "buy" | "sell"; contracts: number; price: string };
type OptionTemplate = "bull_call_spread" | "bear_put_spread" | "straddle" | "strangle";

type OptionLegQuote = {
  last_done?: number | null;
  prev_close?: number | null;
  volume?: number | null;
  timestamp?: string | null;
};

function formatOptionLast(q: OptionLegQuote | null | undefined): string {
  if (!q || q.last_done == null || Number.isNaN(Number(q.last_done))) return "—";
  return Number(q.last_done).toFixed(2);
}

const fmtUsd = (v: number) =>
  Number.isFinite(v) ? v.toLocaleString("zh-CN", { maximumFractionDigits: 2 }) : "—";
const PNL_CALENDAR_SWROPTS = buildSwrOptions(0, SWR_INTERVALS.slowMetadata.dedupingInterval, {
  errorRetryCount: 0,
});

function optionQuoteTitle(side: string, q: OptionLegQuote | null | undefined): string | undefined {
  if (!q?.timestamp && q?.prev_close == null && (q?.volume == null || q.volume === 0)) return undefined;
  const parts = [`${side} 行情`];
  if (q.last_done != null) parts.push(`最新 ${Number(q.last_done).toFixed(4)}`);
  if (q.prev_close != null) parts.push(`昨收 ${Number(q.prev_close).toFixed(4)}`);
  if (q.volume != null && q.volume > 0) parts.push(`量 ${q.volume}`);
  if (q.timestamp) parts.push(`时间 ${q.timestamp}`);
  return parts.join(" · ");
}

const BT_FORM_STORAGE_KEY = "options_backtest_form_v1";

type ChainPagination = { offset: number; limit: number; total: number; has_more: boolean };
type OptionPnlDay = {
  date: string;
  realized_pnl: number;
  realized_return_pct?: number | null;
  closed_contracts: number;
  trades: number;
};
type OptionPnlDetail = {
  symbol: string;
  close_side: "buy" | "sell";
  contracts: number;
  entry_price: number;
  exit_price: number;
  entry_fee_per_contract: number;
  exit_fee_per_contract: number;
  realized_pnl: number;
};

function ymd(d: Date): string {
  const y = d.getFullYear();
  const m = `${d.getMonth() + 1}`.padStart(2, "0");
  const dd = `${d.getDate()}`.padStart(2, "0");
  return `${y}-${m}-${dd}`;
}

function monthStart(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), 1);
}

function monthEnd(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth() + 1, 0);
}

function addMonth(d: Date, delta: number): Date {
  return new Date(d.getFullYear(), d.getMonth() + delta, 1);
}

export default function OptionsPage() {
  const [selectedAccountId, setSelectedAccountId] = useState("");
  const [symbol, setSymbol] = useState("AAPL.US");
  const [expiry, setExpiry] = useState("");
  const [expiries, setExpiries] = useState<string[]>([]);
  const [chain, setChain] = useState<any[]>([]);
  const [chainOffset, setChainOffset] = useState(0);
  const [chainLimit, setChainLimit] = useState(80);
  const [chainPagination, setChainPagination] = useState<ChainPagination | null>(null);
  const [chainLoading, setChainLoading] = useState(false);
  const [chainSearch, setChainSearch] = useState("");
  const [chainSorting, setChainSorting] = useState<SortingState>([]);
  const [pnlDetailSorting, setPnlDetailSorting] = useState<SortingState>([]);
  const [orderSearch, setOrderSearch] = useState("");
  const [orderStatus, setOrderStatus] = useState("all");
  const [token, setToken] = useState("");
  const [legs, setLegs] = useState<Leg[]>([
    { symbol: "", side: "buy", contracts: 1, price: "" },
    { symbol: "", side: "sell", contracts: 1, price: "" },
  ]);
  const [feeEstimate, setFeeEstimate] = useState<any>(null);
  const [btTemplate, setBtTemplate] = useState<OptionTemplate>("straddle");
  const [btDays, setBtDays] = useState(180);
  const [btPeriods, setBtPeriods] = useState(180);
  const [btKline, setBtKline] = useState("1d");
  const [btUseServerKline, setBtUseServerKline] = useState(false);
  const [btHoldingDays, setBtHoldingDays] = useState(20);
  const [btContracts, setBtContracts] = useState(1);
  const [btWidthPct, setBtWidthPct] = useState("0.05");
  const [btResult, setBtResult] = useState<any>(null);
  const [btLoading, setBtLoading] = useState(false);
  const [calendarMonth, setCalendarMonth] = useState<Date>(() => monthStart(new Date()));
  const [pnlSymbolFilter, setPnlSymbolFilter] = useState("");
  const [selectedDay, setSelectedDay] = useState<string | null>(null);
  const [pnlRefreshNonce, setPnlRefreshNonce] = useState(0);
  const [message, setMessage] = useState("");
  const { data: accountsResp } = useSWR(
    "/setup/accounts",
    (path: string) => apiGet<SetupAccountsResponse>(path),
    buildSwrOptions(SWR_INTERVALS.slowPage.refreshInterval, SWR_INTERVALS.slowPage.dedupingInterval)
  );
  const accountOptions = accountsResp?.accounts || [];
  const defaultAccountId = String(accountsResp?.default_account_id || "").trim();
  const effectiveAccountId = selectedAccountId || defaultAccountId;
  const accountQuery = effectiveAccountId ? `account_id=${encodeURIComponent(effectiveAccountId)}` : "";
  const canLoadBrokerData = Boolean(effectiveAccountId);

  useEffect(() => {
    if (selectedAccountId) return;
    if (defaultAccountId) setSelectedAccountId(defaultAccountId);
  }, [defaultAccountId, selectedAccountId]);

  const { data: ordersResp, error: ordersError, mutate: mutateOrders } = useSWR(
    canLoadBrokerData ? `/options/orders?${accountQuery}&purpose=display` : null,
    (path: string) => apiGet<any>(path, { retries: 0, cacheTtlMs: 0 }),
    buildSwrOptions(SWR_INTERVALS.normalPoll.refreshInterval, SWR_INTERVALS.normalPoll.dedupingInterval, { errorRetryInterval: 15000 })
  );
  const { data: positionsResp, mutate: mutatePositions } = useSWR(
    canLoadBrokerData ? `/options/positions?${accountQuery}` : null,
    (path: string) => apiGet<any>(path),
    buildSwrOptions(SWR_INTERVALS.normalPoll.refreshInterval, SWR_INTERVALS.normalPoll.dedupingInterval)
  );
  const today = useMemo(() => new Date(), []);
  const fromDate = ymd(monthStart(calendarMonth));
  const toDate = ymd(monthEnd(calendarMonth));
  const currentMonth = useMemo(() => monthStart(today), [today]);
  const currentMonthFromDate = ymd(currentMonth);
  const currentMonthToDate = ymd(monthEnd(currentMonth));
  const currentYearFromDate = ymd(new Date(today.getFullYear(), 0, 1));
  const currentYearToDate = ymd(today);
  const pnlSymbolQuery = pnlSymbolFilter.trim().toUpperCase();
  const pnlIncrementalQuery = "&refresh_recent_days=3";
  const pnlApiPath = `/options/pnl-calendar?from_date=${fromDate}&to_date=${toDate}&tz=${encodeURIComponent(
    "America/New_York"
  )}${pnlSymbolQuery ? `&symbol=${encodeURIComponent(pnlSymbolQuery)}` : ""}${
    accountQuery ? `&${accountQuery}` : ""
  }${pnlIncrementalQuery}${
    pnlRefreshNonce ? `&_t=${pnlRefreshNonce}` : ""
  }`;
  const { data: pnlResp, mutate: mutatePnl, isValidating: pnlLoading } = useSWR(
    canLoadBrokerData ? pnlApiPath : null,
    (path: string) => apiGet<any>(path, { timeoutMs: 45000, retries: 0, cacheTtlMs: 0 }),
    PNL_CALENDAR_SWROPTS
  );
  const currentYearPnlApiPath = `/options/pnl-calendar?from_date=${currentYearFromDate}&to_date=${currentYearToDate}&tz=${encodeURIComponent(
    "America/New_York"
  )}${pnlSymbolQuery ? `&symbol=${encodeURIComponent(pnlSymbolQuery)}` : ""}${
    accountQuery ? `&${accountQuery}` : ""
  }&summary_only=1${pnlIncrementalQuery}${
    pnlRefreshNonce ? `&_t=${pnlRefreshNonce}` : ""
  }`;
  const currentYearSummaryMatchesMainRange = currentYearFromDate === fromDate && currentYearToDate === toDate;
  const { data: currentYearPnlResp } = useSWR(
    canLoadBrokerData && !currentYearSummaryMatchesMainRange ? currentYearPnlApiPath : null,
    (path: string) => apiGet<any>(path, { timeoutMs: 45000, retries: 0, cacheTtlMs: 0 }),
    PNL_CALENDAR_SWROPTS
  );
  const effectiveCurrentYearPnlResp = currentYearSummaryMatchesMainRange ? pnlResp : currentYearPnlResp;
  const currentMonthPnlApiPath = `/options/pnl-calendar?from_date=${currentMonthFromDate}&to_date=${currentMonthToDate}&tz=${encodeURIComponent(
    "America/New_York"
  )}${pnlSymbolQuery ? `&symbol=${encodeURIComponent(pnlSymbolQuery)}` : ""}${
    accountQuery ? `&${accountQuery}` : ""
  }&summary_only=1${pnlIncrementalQuery}${
    pnlRefreshNonce ? `&_t=${pnlRefreshNonce}` : ""
  }`;
  const currentMonthSummaryMatchesMainRange = currentMonthFromDate === fromDate && currentMonthToDate === toDate;
  const { data: currentMonthPnlResp } = useSWR(
    canLoadBrokerData && !currentMonthSummaryMatchesMainRange ? currentMonthPnlApiPath : null,
    (path: string) => apiGet<any>(path, { timeoutMs: 45000, retries: 0, cacheTtlMs: 0 }),
    PNL_CALENDAR_SWROPTS
  );
  const effectiveCurrentMonthPnlResp = currentMonthSummaryMatchesMainRange ? pnlResp : currentMonthPnlResp;
  const orders: any[] = ordersResp?.orders || [];
  const positions: any[] = positionsResp?.positions || [];
  const filteredOrders = useMemo(() => {
    const query = orderSearch.trim().toLowerCase();
    return orders.filter((order) => {
      const status = String(order.status ?? "").toLowerCase();
      const haystack = [order.symbol, order.order_id, order.side, order.status].map((value) => String(value ?? "").toLowerCase()).join(" ");
      return (orderStatus === "all" || status === orderStatus.toLowerCase()) && (!query || haystack.includes(query));
    });
  }, [orders, orderSearch, orderStatus]);
  const filteredChain = useMemo(() => {
    const query = chainSearch.trim().toLowerCase();
    if (!query) return chain;
    return chain.filter((row) =>
      [row.strike_price, row.call_symbol, row.put_symbol].some((value) => String(value ?? "").toLowerCase().includes(query))
    );
  }, [chain, chainSearch]);
  const chainColumns = useMemo<ColumnDef<any>[]>(
    () => [
      {
        accessorKey: "strike_price",
        header: "执行价",
        cell: (info) => <span className="font-mono">{String(info.getValue() ?? "-")}</span>,
      },
      {
        accessorKey: "call_symbol",
        header: "Call 代码",
        cell: (info) => {
          const value = String(info.getValue() ?? "");
          return <span className="block max-w-[200px] truncate font-mono text-xs" title={value || undefined}>{value || "—"}</span>;
        },
      },
      {
        id: "call_last",
        accessorFn: (row) => Number(row.call_quote?.last_done ?? Number.NaN),
        header: "Call 最新",
        cell: (info) => <span className="font-mono text-cyan-200">{formatOptionLast(info.row.original.call_quote as OptionLegQuote | undefined)}</span>,
      },
      {
        accessorKey: "put_symbol",
        header: "Put 代码",
        cell: (info) => {
          const value = String(info.getValue() ?? "");
          return <span className="block max-w-[200px] truncate font-mono text-xs" title={value || undefined}>{value || "—"}</span>;
        },
      },
      {
        id: "put_last",
        accessorFn: (row) => Number(row.put_quote?.last_done ?? Number.NaN),
        header: "Put 最新",
        cell: (info) => <span className="font-mono text-cyan-200">{formatOptionLast(info.row.original.put_quote as OptionLegQuote | undefined)}</span>,
      },
    ],
    []
  );
  const chainTable = useReactTable({
    data: filteredChain,
    columns: chainColumns,
    state: { sorting: chainSorting },
    onSortingChange: setChainSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });
  const pnlDays: OptionPnlDay[] = pnlResp?.days || [];
  const pnlMap = useMemo(() => {
    const m = new Map<string, OptionPnlDay>();
    for (const d of pnlDays) m.set(String(d.date), d);
    return m;
  }, [pnlDays]);
  const pnlDetailsByDate = (pnlResp?.details_by_date || {}) as Record<string, OptionPnlDetail[]>;
  const selectedDayDetails = selectedDay ? pnlDetailsByDate[selectedDay] || [] : [];
  const pnlDetailColumns = useMemo<ColumnDef<OptionPnlDetail>[]>(
    () => [
      { accessorKey: "symbol", header: "标的", cell: (info) => <span className="font-mono">{String(info.getValue() ?? "-")}</span> },
      { id: "close_side", accessorFn: (row) => row.close_side, header: "平仓方向", cell: (info) => info.getValue() === "sell" ? "卖出平多" : "买入平空" },
      { accessorKey: "contracts", header: "张数" },
      { accessorKey: "entry_price", header: "开仓价" },
      { accessorKey: "exit_price", header: "平仓价" },
      { accessorKey: "entry_fee_per_contract", header: "开仓费/张" },
      { accessorKey: "exit_fee_per_contract", header: "平仓费/张" },
      { accessorKey: "realized_pnl", header: "已实现收益", cell: (info) => {
        const value = Number(info.getValue());
        return <span className={value >= 0 ? "text-emerald-300" : "text-rose-300"}>{fmtUsd(value)}</span>;
      } },
    ],
    []
  );
  const pnlDetailTable = useReactTable({ data: selectedDayDetails, columns: pnlDetailColumns, state: { sorting: pnlDetailSorting }, onSortingChange: setPnlDetailSorting, getCoreRowModel: getCoreRowModel(), getSortedRowModel: getSortedRowModel() });
  const monthGrid = useMemo(() => {
    const first = monthStart(calendarMonth);
    const last = monthEnd(calendarMonth);
    const leading = (first.getDay() + 6) % 7;
    const total = last.getDate();
    const out: Array<Date | null> = [];
    for (let i = 0; i < leading; i += 1) out.push(null);
    for (let d = 1; d <= total; d += 1) out.push(new Date(first.getFullYear(), first.getMonth(), d));
    while (out.length % 7 !== 0) out.push(null);
    return out;
  }, [calendarMonth]);

  useEffect(() => {
    try {
      const raw = window.localStorage.getItem(BT_FORM_STORAGE_KEY);
      if (!raw) return;
      const parsed = JSON.parse(raw);
      const templates: OptionTemplate[] = ["bull_call_spread", "bear_put_spread", "straddle", "strangle"];
      if (templates.includes(parsed?.btTemplate)) setBtTemplate(parsed.btTemplate);
      if (Number.isFinite(Number(parsed?.btDays))) setBtDays(Number(parsed.btDays));
      if (Number.isFinite(Number(parsed?.btPeriods))) setBtPeriods(Number(parsed.btPeriods));
      if (typeof parsed?.btKline === "string") setBtKline(parsed.btKline);
      if (typeof parsed?.btUseServerKline === "boolean") setBtUseServerKline(parsed.btUseServerKline);
      if (Number.isFinite(Number(parsed?.btHoldingDays))) setBtHoldingDays(Number(parsed.btHoldingDays));
      if (Number.isFinite(Number(parsed?.btContracts))) setBtContracts(Number(parsed.btContracts));
      if (typeof parsed?.btWidthPct === "string") setBtWidthPct(parsed.btWidthPct);
    } catch {
      // Ignore invalid local cache.
    }
  }, []);

  useEffect(() => {
    try {
      window.localStorage.setItem(
        BT_FORM_STORAGE_KEY,
        JSON.stringify({
          btTemplate,
          btDays,
          btPeriods,
          btKline,
          btUseServerKline,
          btHoldingDays,
          btContracts,
          btWidthPct,
        })
      );
    } catch {
      // Ignore storage failures (private mode / quota).
    }
  }, [btTemplate, btDays, btPeriods, btKline, btUseServerKline, btHoldingDays, btContracts, btWidthPct]);

  const canSubmit = useMemo(
    () => legs.filter((x) => x.symbol.trim()).length > 0 && token.trim().length > 0,
    [legs, token]
  );

  const loadExpiries = async () => {
    try {
      const r = await apiGet<any>(
        `/options/expiries?symbol=${encodeURIComponent(symbol)}${accountQuery ? `&${accountQuery}` : ""}`
      );
      setExpiries(r.expiries || []);
      if (!expiry && r.expiries?.length) setExpiry(String(r.expiries[0]));
      setMessage("");
    } catch (e: any) {
      setMessage(String(e.message || e));
    }
  };

  const loadChain = async (offsetArg: number = chainOffset) => {
    try {
      setChainLoading(true);
      const params = new URLSearchParams({
        symbol,
        limit: String(chainLimit),
        offset: String(Math.max(0, Math.floor(offsetArg))),
      });
      if (effectiveAccountId) params.set("account_id", effectiveAccountId);
      if (expiry) params.set("expiry_date", expiry);
      const r = await apiGet<any>(`/options/chain?${params.toString()}`);
      setChain(r.options || []);
      const p = r.pagination as ChainPagination | undefined;
      setChainPagination(p ?? null);
      if (p) setChainOffset(p.offset);
      setMessage("");
    } catch (e: any) {
      setMessage(String(e.message || e));
    } finally {
      setChainLoading(false);
    }
  };

  const estimateFee = async () => {
    try {
      const payload = {
        legs: legs
          .filter((x) => x.symbol.trim())
          .map((x) => ({
            symbol: x.symbol.trim(),
            side: x.side,
            contracts: Number(x.contracts),
            price: Number(x.price || 0),
          })),
      };
      if (effectiveAccountId) (payload as any).account_id = effectiveAccountId;
      const r = await apiPost<any>("/options/fee-estimate", payload);
      setFeeEstimate(r.estimate);
      setMessage("");
    } catch (e: any) {
      setMessage(String(e.message || e));
    }
  };

  const submitOrder = async () => {
    if (!confirm("确认提交期权订单？")) return;
    try {
      const payload = {
        legs: legs
          .filter((x) => x.symbol.trim())
          .map((x) => ({
            symbol: x.symbol.trim(),
            side: x.side,
            contracts: Number(x.contracts),
            price: Number(x.price || 0),
          })),
        confirmation_token: token.trim(),
      };
      if (effectiveAccountId) (payload as any).account_id = effectiveAccountId;
      const r = await apiPost<any>("/options/order", payload);
      setMessage(`下单成功: ${JSON.stringify(r)}`);
      await loadOrders();
      await loadPositions();
      await loadPnl();
    } catch (e: any) {
      setMessage(String(e.message || e));
    }
  };

  const loadOrders = async () => {
    try {
      await mutateOrders();
    } catch (e: any) {
      setMessage(String(e.message || e));
    }
  };

  const loadPositions = async () => {
    try {
      await mutatePositions();
    } catch (e: any) {
      setMessage(String(e.message || e));
    }
  };

  const loadPnl = async () => {
    try {
      const nonce = Date.now();
      setPnlRefreshNonce(nonce);
      await mutatePnl(undefined, { revalidate: true });
    } catch (e: any) {
      setMessage(String(e.message || e));
    }
  };

  useEffect(() => {
    if (!selectedDay) return;
    if (selectedDay < fromDate || selectedDay > toDate) setSelectedDay(null);
  }, [selectedDay, fromDate, toDate]);

  const runOptionBacktest = async () => {
    try {
      setBtLoading(true);
      const payload = {
        symbol: symbol.trim(),
        template: btTemplate,
        days: Number(btDays),
        periods: Math.max(0, Math.floor(Number(btPeriods) || 0)),
        kline: btKline,
        use_server_kline_cache: btUseServerKline,
        holding_days: Number(btHoldingDays),
        contracts: Number(btContracts),
        width_pct: Number(btWidthPct || "0.05"),
      };
      const r = await apiPost<any>(
        "/backtests",
        { kind: "options_combo", request: payload },
        { timeoutMs: 60000, retries: 0 }
      );
      setBtResult(r?.result?.raw || r);
      setMessage("");
    } catch (e: any) {
      setMessage(String(e.message || e));
    } finally {
      setBtLoading(false);
    }
  };

  return (
    <PageShell>
      <div className="panel border-cyan-500/20 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-indigo-950/30">
        <div className="page-header">
          <div>
            <h1 className="page-title">期权交易中心</h1>
            <div className="mt-1 text-sm text-slate-300">期权链路 · 多腿建仓 · 成本试算 · 通用期权组合回测</div>
          </div>
          <div className="flex flex-wrap gap-2">
            <span className="tag-muted">
              账户
              <select
                className="ml-2 rounded border border-slate-700/70 bg-slate-900/80 px-2 py-0.5 text-xs text-slate-200"
                value={effectiveAccountId}
                onChange={(e) => setSelectedAccountId(e.target.value)}
              >
                {accountOptions.map((ac) => (
                  <option key={ac.account_id} value={ac.account_id}>
                    {ac.account_id}
                    {ac.is_default ? " (default)" : ""}
                  </option>
                ))}
                {!accountOptions.length ? <option value={effectiveAccountId || ""}>default</option> : null}
              </select>
            </span>
            <span className="tag-muted">标的 {symbol || "-"}</span>
            <span className="tag-muted">到期日 {expiry || "未选择"}</span>
          </div>
        </div>
      </div>
      {message ? <div className="panel border-amber-200 bg-amber-50 text-amber-700">{message}</div> : null}

      <div className="panel space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="section-title">期权链路查询</div>
            <p className="mt-1 text-xs text-slate-500">后端分页拉取，当前页支持本地搜索与排序。</p>
          </div>
          <span className="tag-muted"><SlidersHorizontal size={14} /> {chainPagination ? `共 ${chainPagination.total} 个执行价` : "等待查询"}</span>
        </div>
        <div className="grid grid-cols-1 gap-2 md:grid-cols-5">
          <input className="input-base" value={symbol} onChange={(e) => setSymbol(e.target.value)} />
          <button className="btn-secondary inline-flex items-center justify-center gap-2" onClick={loadExpiries}>
            <RefreshCw size={15} />
            加载到期日
          </button>
          <select className="input-base" value={expiry} onChange={(e) => setExpiry(e.target.value)}>
            <option value="">选择到期日</option>
            {expiries.map((x) => (
              <option key={x} value={x}>
                {x}
              </option>
            ))}
          </select>
          <select
            className="input-base"
            value={String(chainLimit)}
            onChange={(e) => {
              const n = Number(e.target.value);
              if (!Number.isFinite(n)) return;
              setChainLimit(n);
              setChainPagination(null);
              setChain([]);
            }}
            title="每页行权价条数"
          >
            {[40, 80, 120, 200].map((n) => (
              <option key={n} value={n}>
                每页 {n}
              </option>
            ))}
          </select>
          <button className="btn-primary inline-flex items-center justify-center gap-2" disabled={chainLoading} onClick={() => void loadChain(0)}>
            <Search size={15} />
            查询期权链
          </button>
        </div>
        <p className="text-xs text-slate-500">
          最新价来自 LongPort 实时行情（<span className="font-mono">last_done</span>）；需账户具备美股期权（OPRA）行情权限，无权限或无成交时可能显示「—」。
        </p>
        <label className="relative block max-w-md">
          <Search className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-slate-500" size={15} />
          <input className="input-base pl-9" value={chainSearch} onChange={(e) => setChainSearch(e.target.value)} placeholder="筛选执行价或期权代码" />
        </label>
        <div className="table-shell overflow-x-auto">
          <table className="w-full min-w-[640px] text-sm">
            <thead className="table-head text-left">
              {chainTable.getHeaderGroups().map((headerGroup) => (
                <tr key={headerGroup.id}>
                  {headerGroup.headers.map((header) => (
                    <th key={header.id} className={`px-3 py-2 ${header.column.id.endsWith("_last") ? "text-right" : ""}`}>
                      {header.isPlaceholder ? null : (
                        <button
                          type="button"
                          className="inline-flex items-center gap-1 text-left hover:text-cyan-200"
                          onClick={header.column.getToggleSortingHandler()}
                          title="点击排序"
                        >
                          {flexRender(header.column.columnDef.header, header.getContext())}
                          <span className="text-[10px] text-slate-500">{header.column.getIsSorted() === "asc" ? "↑" : header.column.getIsSorted() === "desc" ? "↓" : "↕"}</span>
                        </button>
                      )}
                    </th>
                  ))}
                </tr>
              ))}
            </thead>
            <tbody>
              {chainTable.getRowModel().rows.map((row) => (
                <tr key={row.id} className="border-t border-slate-800/90">
                  {row.getVisibleCells().map((cell) => (
                    <td key={cell.id} className={`px-3 py-2 ${cell.column.id.endsWith("_last") ? "text-right" : ""}`} title={cell.column.id === "call_last" ? optionQuoteTitle("Call", cell.row.original.call_quote as OptionLegQuote | undefined) : cell.column.id === "put_last" ? optionQuoteTitle("Put", cell.row.original.put_quote as OptionLegQuote | undefined) : undefined}>
                      {flexRender(cell.column.columnDef.cell, cell.getContext())}
                    </td>
                  ))}
                </tr>
              ))}
              {!chainTable.getRowModel().rows.length ? (
                <tr><td colSpan={chainColumns.length} className="px-3 py-10 text-center text-sm text-slate-500">{chainLoading ? "正在加载期权链..." : chain.length ? "没有匹配的期权" : "尚未查询期权链"}</td></tr>
              ) : null}
            </tbody>
          </table>
        </div>
        {chainPagination ? (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-800/80 pt-3 text-xs text-slate-400">
            <span>
              行权价{" "}
              {chain.length
                ? `${chainPagination.offset + 1}–${chainPagination.offset + chain.length}`
                : "0"}{" "}
              / 共 {chainPagination.total}
              {chainLoading ? <span className="ml-2 text-cyan-300/90">加载中…</span> : null}
            </span>
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                className="btn-secondary inline-flex items-center gap-1.5 text-xs"
                disabled={chainLoading || chainPagination.offset <= 0}
                onClick={() => {
                  const prev = Math.max(0, chainPagination.offset - chainPagination.limit);
                  void loadChain(prev);
                }}
              >
                <ChevronLeft size={14} />
                上一页
              </button>
              <button
                type="button"
                className="btn-secondary inline-flex items-center gap-1.5 text-xs"
                disabled={chainLoading || !chainPagination.has_more}
                onClick={() => void loadChain(chainPagination.offset + chainPagination.limit)}
              >
                下一页
                <ChevronRight size={14} />
              </button>
            </div>
          </div>
        ) : null}
      </div>

      <div className="panel space-y-3">
        <div className="section-title">策略建仓器 + 下单确认</div>
        {legs.map((leg, idx) => (
          <div key={idx} className="grid grid-cols-1 gap-2 md:grid-cols-4">
            <input
              className="input-base"
              placeholder="期权代码"
              value={leg.symbol}
              onChange={(e) => setLegs((s) => s.map((x, i) => (i === idx ? { ...x, symbol: e.target.value } : x)))}
            />
            <select
              className="input-base"
              value={leg.side}
              onChange={(e) => setLegs((s) => s.map((x, i) => (i === idx ? { ...x, side: e.target.value as "buy" | "sell" } : x)))}
            >
              <option value="buy">买入</option>
              <option value="sell">卖出</option>
            </select>
            <input
              className="input-base"
              type="number"
              value={leg.contracts}
              onChange={(e) => setLegs((s) => s.map((x, i) => (i === idx ? { ...x, contracts: Number(e.target.value) } : x)))}
            />
            <input
              className="input-base"
              placeholder="限价(可空)"
              value={leg.price}
              onChange={(e) => setLegs((s) => s.map((x, i) => (i === idx ? { ...x, price: e.target.value } : x)))}
            />
          </div>
        ))}
        <input
          className="input-base"
          placeholder="confirmation_token (L3 必填)"
          value={token}
          onChange={(e) => setToken(e.target.value)}
        />
        <div className="flex gap-2">
          <button className="btn-secondary inline-flex items-center gap-2" onClick={estimateFee}>
            <Calculator size={15} />
            试算费用
          </button>
          <button className="btn-primary inline-flex items-center gap-2" disabled={!canSubmit} onClick={submitOrder}>
            <Send size={15} />
            确认下单
          </button>
        </div>
        {feeEstimate ? (
          <div className="rounded-lg border border-slate-700/70 p-3 text-sm text-slate-300">
            总费用: {feeEstimate.total_fee} | 最大亏损估算: {feeEstimate.max_loss_estimate}
          </div>
        ) : null}
      </div>

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="panel">
          <div className="mb-2 flex items-center justify-between">
            <div className="field-label">期权订单</div>
            <button className="btn-secondary inline-flex items-center gap-2" onClick={loadOrders}>
              <RefreshCw size={14} />
              刷新
            </button>
          </div>
          {ordersResp?.order_query ? <div className="mb-2 text-xs text-slate-400">查询账户：{ordersResp.order_query.account_id} · 更新于 {new Date(ordersResp.order_query.fetched_at).toLocaleTimeString()}</div> : null}
          {ordersError ? <div className="mb-2 text-sm text-amber-300">订单状态暂不可确认，正在等待重试。{orders.length ? "下方显示上次查询结果。" : ""}</div> : null}
          <div className="mb-3 grid grid-cols-1 gap-2 sm:grid-cols-[minmax(0,1fr)_9rem]">
            <input className="input-base text-xs" placeholder="筛选代码、订单号或方向" value={orderSearch} onChange={(e) => setOrderSearch(e.target.value)} />
            <select className="input-base text-xs" value={orderStatus} onChange={(e) => setOrderStatus(e.target.value)}>
              <option value="all">全部状态</option>
              <option value="filled">已成交</option>
              <option value="submitted">已提交</option>
              <option value="canceled">已撤销</option>
              <option value="rejected">已拒绝</option>
            </select>
          </div>
          <div className="space-y-2 text-sm">
            {!filteredOrders.length && !ordersError ? <div className="rounded border border-dashed border-slate-700/70 px-3 py-6 text-center text-xs text-slate-500">{orders.length ? "没有匹配订单" : "暂无订单记录"}</div> : null}
            {filteredOrders.map((o, idx) => (
              <div key={`${o.order_id}-${idx}`} className="rounded border border-slate-700/60 p-2">
                {o.symbol} | {o.side} | {o.quantity} | {o.status}
              </div>
            ))}
          </div>
        </div>
        <div className="panel">
          <div className="mb-2 flex items-center justify-between">
            <div className="field-label">期权持仓</div>
            <button className="btn-secondary inline-flex items-center gap-2" onClick={loadPositions}>
              <RefreshCw size={14} />
              刷新
            </button>
          </div>
          <div className="space-y-2 text-sm">
            <p className="text-xs text-slate-500">
              成本/市值按「张数 × 每股权利金 × 100」显示为美元（OCC 代码 .US）；盈亏同口径。
            </p>
            {!positions.length ? <div className="rounded border border-dashed border-slate-700/70 px-3 py-6 text-center text-xs text-slate-500">暂无持仓</div> : null}
            {positions.map((p, idx) => {
              const sym = String(p.symbol ?? "");
              const mult = positionContractMultiplier(sym);
              const qty = Number(p.quantity ?? 0);
              const cost = Number(p.cost_price ?? 0);
              const last = Number(p.current_price ?? p.last_done ?? 0);
              const costUsd = mult !== 1 ? qty * cost * mult : null;
              const lastUsd = mult !== 1 ? qty * last * mult : null;
              const pnlUsd = mult !== 1 ? (last - cost) * qty * mult : Number(p.pnl ?? 0);
              return (
                <div key={`${p.symbol}-${idx}`} className="rounded border border-slate-700/60 p-2">
                  {sym} | 张数 {qty}
                  {mult !== 1 ? (
                    <>
                      {" "}
                      | 成本(美元) {fmtUsd(costUsd ?? 0)} | 市值(美元) {fmtUsd(lastUsd ?? 0)} | 浮动盈亏 {fmtUsd(pnlUsd)}
                    </>
                  ) : (
                    <> | PnL {p.pnl}</>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      </div>

      <div className="panel space-y-3">
        <div className="mb-2 flex items-center justify-between">
          <div className="section-title">期权交易收益日历（已实现）</div>
          <button className="btn-secondary" onClick={loadPnl} disabled={pnlLoading}>
            {pnlLoading ? "刷新中..." : "刷新"}
          </button>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <button className="btn-secondary text-xs" onClick={() => setCalendarMonth((d) => addMonth(d, -1))}>
              上月
            </button>
            <div className="rounded border border-slate-700/70 px-3 py-1 text-sm text-slate-200">
              {calendarMonth.getFullYear()}-{`${calendarMonth.getMonth() + 1}`.padStart(2, "0")}
            </div>
            <button className="btn-secondary text-xs" onClick={() => setCalendarMonth((d) => addMonth(d, 1))}>
              下月
            </button>
          </div>
          <div className="flex items-center gap-2">
            <input
              className="input-base h-8 w-44 text-xs"
              placeholder="筛选标的，如 QQQ"
              value={pnlSymbolFilter}
              onChange={(e) => setPnlSymbolFilter(e.target.value)}
            />
          </div>
          <div className="text-xs text-slate-400">
            区间 {fromDate} ~ {toDate}（时区：美东）
          </div>
        </div>
        <div className="grid grid-cols-7 gap-2 text-xs text-slate-400">
          {["一", "二", "三", "四", "五", "六", "日"].map((w) => (
            <div key={w} className="px-2 text-center">
              周{w}
            </div>
          ))}
        </div>
        <div className="grid grid-cols-7 gap-2">
          {monthGrid.map((d, idx) => {
            if (!d) return <div key={`empty-${idx}`} className="min-h-[88px] rounded border border-transparent" />;
            const key = ymd(d);
            const row = pnlMap.get(key);
            const pnl = Number(row?.realized_pnl ?? 0);
            const ret = row?.realized_return_pct;
            const pnlClass = pnl > 0 ? "text-emerald-300" : pnl < 0 ? "text-rose-300" : "text-slate-300";
            const selected = selectedDay === key;
            return (
              <button
                key={key}
                type="button"
                onClick={() => setSelectedDay(key)}
                className={`min-h-[88px] rounded border bg-slate-900/40 p-2 text-left ${
                  selected ? "border-cyan-400/80 ring-1 ring-cyan-400/50" : "border-slate-700/70"
                }`}
              >
                <div className="text-xs text-slate-400">{d.getDate()}</div>
                <div className={`mt-1 text-sm font-medium ${pnlClass}`}>{fmtUsd(pnl)}</div>
                <div className="mt-1 text-[11px] text-slate-400">{ret == null ? "收益率 —" : `收益率 ${ret.toFixed(2)}%`}</div>
                <div className="text-[11px] text-slate-500">
                  {Number(row?.closed_contracts ?? 0)} 张 / {Number(row?.trades ?? 0)} 笔
                </div>
              </button>
            );
          })}
        </div>
        <div className="rounded border border-slate-700/70 p-2 text-xs text-slate-400">
          本年累计：已实现收益{" "}
          <span
            className={`${
              Number(effectiveCurrentYearPnlResp?.summary?.total_realized_pnl ?? 0) >= 0 ? "text-emerald-300" : "text-rose-300"
            }`}
          >
            {fmtUsd(Number(effectiveCurrentYearPnlResp?.summary?.total_realized_pnl ?? 0))}
          </span>
          {" · "}
          收益率{" "}
          {effectiveCurrentYearPnlResp?.summary?.total_realized_return_pct == null
            ? "—"
            : `${Number(effectiveCurrentYearPnlResp.summary.total_realized_return_pct).toFixed(2)}%`}
          {" · "}
          已平仓 {Number(effectiveCurrentYearPnlResp?.summary?.total_closed_contracts ?? 0)} 张
          {" · "}
          本月累计：已实现收益{" "}
          <span
            className={`${
              Number(effectiveCurrentMonthPnlResp?.summary?.total_realized_pnl ?? 0) >= 0 ? "text-emerald-300" : "text-rose-300"
            }`}
          >
            {fmtUsd(Number(effectiveCurrentMonthPnlResp?.summary?.total_realized_pnl ?? 0))}
          </span>
          {" · "}
          收益率{" "}
          {effectiveCurrentMonthPnlResp?.summary?.total_realized_return_pct == null
            ? "—"
            : `${Number(effectiveCurrentMonthPnlResp.summary.total_realized_return_pct).toFixed(2)}%`}
          {" · "}
          已平仓 {Number(effectiveCurrentMonthPnlResp?.summary?.total_closed_contracts ?? 0)} 张
        </div>
        {pnlDays.length > 0 ? (
          <div className="chart-card">
            <div className="mb-1 flex items-center justify-between gap-2">
              <div className="field-label">已实现收益趋势</div>
              <span className="text-[11px] text-slate-500">点击日历查看成交明细</span>
            </div>
            <ReactECharts
              style={{ height: 180, width: "100%" }}
              option={{
                animation: false,
                grid: { left: 12, right: 12, top: 16, bottom: 20, containLabel: true },
                tooltip: { trigger: "axis", valueFormatter: (value: number) => fmtUsd(Number(value)) },
                xAxis: { type: "category", data: pnlDays.map((row) => row.date), axisLabel: { color: "#99aab6", fontSize: 10 }, axisLine: { lineStyle: { color: "#334155" } } },
                yAxis: { type: "value", axisLabel: { color: "#99aab6", fontSize: 10 }, splitLine: { lineStyle: { color: "rgba(148,163,184,.12)" } } },
                series: [{ type: "line", smooth: true, symbol: "circle", symbolSize: 5, data: pnlDays.map((row) => Number(row.realized_pnl ?? 0)), lineStyle: { color: "#2dd4bf", width: 2 }, itemStyle: { color: "#5eead4" }, areaStyle: { color: "rgba(45,212,191,.12)" } }],
              }}
            />
          </div>
        ) : null}
        <div className="text-[11px] text-slate-500">
          数据诊断：订单 {Number(pnlResp?.debug?.orders_scanned ?? 0)}，详情 {Number(pnlResp?.debug?.order_details_loaded ?? 0)}，
          成交 {Number(pnlResp?.debug?.executions_parsed ?? 0)}（回退 {Number(pnlResp?.debug?.fallback_executions ?? 0)}）{" "}
          · 来源 {String(pnlResp?.debug?.execution_source ?? "-")} · 日志成交 {Number(pnlResp?.debug?.log_executions ?? 0)} · 详情失败 {Number(pnlResp?.debug?.order_detail_failed ?? 0)} · 历史保护 {Number(pnlResp?.debug?.calendar_cache_fallback_days ?? 0)} 天
        </div>
        {selectedDay ? (
          <div className="space-y-2 rounded border border-slate-700/70 p-3">
            <div className="flex items-center justify-between text-sm">
              <div className="text-slate-200">
                {selectedDay} 成交配对明细（{selectedDayDetails.length} 条）
              </div>
              <button className="btn-secondary text-xs" onClick={() => setSelectedDay(null)}>
                关闭
              </button>
            </div>
            {selectedDayDetails.length === 0 ? (
              <div className="text-xs text-slate-500">该日无已实现平仓记录。</div>
            ) : (
              <div className="table-shell overflow-x-auto">
                <table className="w-full min-w-[760px] text-xs">
                  <thead className="table-head text-left">
                    {pnlDetailTable.getHeaderGroups().map((headerGroup) => <tr key={headerGroup.id}>
                      {headerGroup.headers.map((header) => <th key={header.id} className="px-2 py-1">
                        <button type="button" className="inline-flex items-center gap-1 hover:text-cyan-200" onClick={header.column.getToggleSortingHandler()} title="点击排序">
                          {flexRender(header.column.columnDef.header, header.getContext())}
                          <span className="text-[10px] text-slate-500">{header.column.getIsSorted() === "asc" ? "↑" : header.column.getIsSorted() === "desc" ? "↓" : "↕"}</span>
                        </button>
                      </th>)}
                    </tr>
                    )}
                  </thead>
                  <tbody>
                    {pnlDetailTable.getRowModel().rows.map((row) => (
                      <tr key={row.id} className="border-t border-slate-800/90">
                        {row.getVisibleCells().map((cell) => <td key={cell.id} className="px-2 py-1">{flexRender(cell.column.columnDef.cell, cell.getContext())}</td>)}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        ) : null}
      </div>

      <div className="panel space-y-3">
        <div className="section-title">通用期权组合回测</div>
        <p className="text-xs text-slate-500">
          这里用于验证自定义期权结构本身，例如价差、跨式、宽跨式等组合的理论收益路径；自动交易策略参数请到「自动交易 / 期权 0DTE」里的「策略验证」区域处理。
        </p>
        <p className="text-xs text-slate-500">
          K 线参数与「回测中心」一致：<span className="font-mono">周期数 &gt; 0</span> 时按根数拉取；为{" "}
          <span className="font-mono">0</span> 时按「日历天数」拉取。持有时间为{" "}
          <span className="font-mono">K</span> 线根数（例如 1 分 K 下 60 根约 1 小时）。
        </p>
        <div className="grid grid-cols-1 gap-2 md:grid-cols-3 lg:grid-cols-6">
          <label className="space-y-1">
            <div className="field-label" title="选择期权策略模板：牛市价差/熊市价差/跨式/宽跨式。">
              策略模板
            </div>
            <select
              className="input-base"
              value={btTemplate}
              onChange={(e) => setBtTemplate(e.target.value as OptionTemplate)}
            >
              <option value="bull_call_spread">Bull Call Spread</option>
              <option value="bear_put_spread">Bear Put Spread</option>
              <option value="straddle">Straddle</option>
              <option value="strangle">Strangle</option>
            </select>
          </label>
          <label className="space-y-1">
            <div className="field-label" title="与回测中心相同：周期数为 0 时，按最近多少日历天拉 K 线。">
              日历天数
            </div>
            <input
              className="input-base"
              type="number"
              min={1}
              max={3650}
              value={btDays}
              onChange={(e) => setBtDays(Number(e.target.value))}
              placeholder="例如 180"
            />
          </label>
          <label className="space-y-1">
            <div className="field-label" title="与回测中心相同：大于 0 时优先按根数取最近 N 根 K 线。">
              周期数
            </div>
            <input
              className="input-base"
              type="number"
              min={0}
              value={btPeriods}
              onChange={(e) => setBtPeriods(Math.max(0, Math.floor(Number(e.target.value) || 0)))}
              placeholder="0 表示仅用日历天"
            />
          </label>
          <label className="space-y-1">
            <div className="field-label" title="与回测中心相同的 K 线周期。">
              K 线周期
            </div>
            <select className="input-base" value={btKline} onChange={(e) => setBtKline(e.target.value)}>
              <option value="1m">1分K</option>
              <option value="5m">5分K</option>
              <option value="10m">10分K</option>
              <option value="30m">30分K</option>
              <option value="1h">1小时K</option>
              <option value="2h">2小时K</option>
              <option value="4h">4小时K</option>
              <option value="1d">日K</option>
            </select>
          </label>
          <label className="flex cursor-pointer items-end gap-2 pb-2 md:col-span-2 lg:col-span-1">
            <input
              type="checkbox"
              className="h-4 w-4 shrink-0 rounded border-slate-600"
              checked={btUseServerKline}
              onChange={(e) => setBtUseServerKline(e.target.checked)}
            />
            <span className="text-sm text-slate-300" title="使用服务器 data/klines 已下载缓存，与回测中心「服务器 K 线」一致。">
              使用服务器 K 线缓存
            </span>
          </label>
          <label className="space-y-1">
            <div className="field-label" title="开仓到平仓之间相隔的 K 线根数（与日 K / 分钟 K 一致）。">
              持有K线根数
            </div>
            <input
              className="input-base"
              type="number"
              min={2}
              max={20000}
              value={btHoldingDays}
              onChange={(e) => setBtHoldingDays(Number(e.target.value))}
              placeholder="例如 20"
            />
          </label>
          <label className="space-y-1">
            <div className="field-label" title="每笔交易使用的期权合约张数，通常 1 张=100 股名义规模。">
              合约手数
            </div>
            <input
              className="input-base"
              type="number"
              min={1}
              max={50}
              value={btContracts}
              onChange={(e) => setBtContracts(Number(e.target.value))}
              placeholder="例如 1"
            />
          </label>
          <label className="space-y-1">
            <div className="field-label" title="执行价间距比例（如 0.05 表示 5%），用于价差/宽跨式模板。">
              价差宽度%
            </div>
            <input className="input-base" value={btWidthPct} onChange={(e) => setBtWidthPct(e.target.value)} placeholder="例如 0.05" />
          </label>
          <div className="space-y-1 lg:col-span-2">
            <div className="field-label opacity-0">运行</div>
            <button className="btn-primary w-full" onClick={runOptionBacktest} disabled={btLoading || !symbol.trim()}>
              {btLoading ? "组合回测中..." : "运行组合回测"}
            </button>
          </div>
        </div>

        {btResult?.stats ? (
          <div className="space-y-3">
            {btResult.kline != null ? (
              <div className="text-xs text-slate-400">
                本次 K 线：<span className="font-mono text-slate-300">{String(btResult.kline)}</span>
                {btResult.periods != null ? (
                  <>
                    {" "}
                    · 周期数 <span className="font-mono text-slate-300">{Number(btResult.periods)}</span>
                  </>
                ) : null}
                {btResult.holding_bars != null || btResult.holding_days != null ? (
                  <>
                    {" "}
                    · 持有{" "}
                    <span className="font-mono text-slate-300">{Number(btResult.holding_bars ?? btResult.holding_days)}</span> 根
                  </>
                ) : null}
              </div>
            ) : null}
            <div className="grid grid-cols-1 gap-2 md:grid-cols-4 text-sm">
              <div className="rounded border border-slate-700/70 p-2">总交易: {btResult.stats.total_trades}</div>
              <div className="rounded border border-slate-700/70 p-2">胜率: {btResult.stats.win_rate_pct}%</div>
              <div className="rounded border border-slate-700/70 p-2">净收益: {btResult.stats.total_net_pnl}</div>
              <div className="rounded border border-slate-700/70 p-2">收益率: {btResult.stats.total_return_pct}%</div>
            </div>
            <div className="rounded border border-slate-700/70 p-2 text-sm">
              总费用: {btResult.stats.total_fee} | 费用拆分:{" "}
              {Object.entries(btResult.stats.fee_breakdown || {})
                .map(([k, v]) => `${k}:${v}`)
                .join(" | ") || "-"}
            </div>
            <div className="table-shell">
              <table className="w-full text-sm">
                <thead className="table-head text-left">
                  <tr>
                    <th className="px-3 py-2">开仓</th>
                    <th className="px-3 py-2">平仓</th>
                    <th className="px-3 py-2">入场价</th>
                    <th className="px-3 py-2">出场价</th>
                    <th className="px-3 py-2">毛收益</th>
                    <th className="px-3 py-2">费用</th>
                    <th className="px-3 py-2">净收益</th>
                  </tr>
                </thead>
                <tbody>
                  {(btResult.trades || []).slice(0, 30).map((t: any, idx: number) => (
                    <tr key={`${t.entry_date}-${idx}`} className="border-t border-slate-800/90">
                      <td className="px-3 py-2">{t.entry_date}</td>
                      <td className="px-3 py-2">{t.exit_date}</td>
                      <td className="px-3 py-2">{t.entry_spot}</td>
                      <td className="px-3 py-2">{t.exit_spot}</td>
                      <td className="px-3 py-2">{t.gross_pnl}</td>
                      <td className="px-3 py-2">{t.fee}</td>
                      <td className={`px-3 py-2 ${Number(t.net_pnl) >= 0 ? "text-emerald-300" : "text-rose-300"}`}>
                        {t.net_pnl}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        ) : null}
      </div>
    </PageShell>
  );
}
