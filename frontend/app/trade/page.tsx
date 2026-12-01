"use client";

import { useLayoutEffect, useMemo, useState } from "react";
import { localAgentGet as apiGet, localAgentPost as apiPost } from "@/lib/local-agent-api";
import { LAST_SYMBOL_FALLBACK, readLastSymbol, writeLastSymbol } from "@/lib/last-symbol";
import { positionContractMultiplier } from "@/lib/us-option-position";
import { PageShell } from "@/components/ui/page-shell";
import { buildSwrOptions, SWR_INTERVALS } from "@/lib/swr-config";
import useSWR from "swr";

type SetupAccountItem = {
  account_id: string;
  is_default?: boolean;
};

type SetupAccountsResponse = {
  default_account_id?: string | null;
  accounts?: SetupAccountItem[];
};

type FormState = {
  action: "buy" | "sell";
  symbol: string;
  quantity: number;
  price: string;
};

type StockPnlDay = {
  date: string;
  realized_pnl?: number | null;
  realized_pnl_by_currency?: Record<string, number>;
  realized_return_pct?: number | null;
  floating_pnl?: number | null;
  floating_pnl_by_currency?: Record<string, number>;
  total_pnl?: number | null;
  total_pnl_by_currency?: Record<string, number>;
  closed_shares?: number;
  trades?: number;
};

type StockPnlDetail = {
  symbol: string;
  currency?: string;
  close_side: "sell";
  shares: number;
  entry_price: number;
  exit_price: number;
  realized_pnl: number;
};

function ymd(d: Date): string {
  return `${d.getFullYear()}-${`${d.getMonth() + 1}`.padStart(2, "0")}-${`${d.getDate()}`.padStart(2, "0")}`;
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

const mapOrderStatus = (status?: string) => {
  const normalize = String(status || "").split(".").pop() || "";
  const m: Record<string, string> = {
    New: "\u5f85\u6210\u4ea4",
    PartialFilled: "\u90e8\u5206\u6210\u4ea4",
    Filled: "\u5df2\u6210\u4ea4",
    Canceled: "\u5df2\u64a4\u5355",
    Cancelled: "\u5df2\u64a4\u5355",
    Rejected: "\u5df2\u62d2\u5355",
    Expired: "\u5df2\u8fc7\u671f",
    PendingCancel: "\u64a4\u5355\u4e2d",
    PendingReplace: "\u4fee\u6539\u4e2d",
  };
  if (!status) return "-";
  return m[normalize] || status;
};

const mapSide = (side?: string) => {
  if (!side) return "-";
  const v = side.toLowerCase();
  if (v.includes("buy")) return "\u4e70\u5165";
  if (v.includes("sell")) return "\u5356\u51fa";
  return side;
};

const orderStatusTone = (status?: string) => {
  const s = String(status || "").split(".").pop() || "";
  if (["Filled"].includes(s)) return "text-emerald-300";
  if (["Rejected", "Expired", "Canceled", "Cancelled"].includes(s)) return "text-rose-300";
  return "text-slate-300";
};

const fmtMoney = (v?: number) =>
  v == null ? "-" : Number(v).toLocaleString("zh-CN", { maximumFractionDigits: 2 });
const fmtNum = (v?: number, digits = 2) => (v == null ? "-" : Number(v).toFixed(digits));

function nativeCurrency(value: Record<string, unknown>): string {
  const explicit = String(value.currency ?? "").trim().toUpperCase();
  if (explicit) return explicit;
  const symbol = String(value.symbol ?? value.code ?? "").trim().toUpperCase();
  const suffix = symbol.split(".").pop();
  return ({ US: "USD", HK: "HKD", SH: "CNY", SZ: "CNY", SG: "SGD" } as Record<string, string>)[suffix || ""] || "UNKNOWN";
}

function formatCurrencyAmount(value: number, currency: string): string {
  return `${currency} ${fmtMoney(value)}`;
}

function formatCurrencyAmounts(values?: Record<string, number> | null): string {
  const entries = Object.entries(values || {}).filter(([, amount]) => Number.isFinite(Number(amount)));
  if (!entries.length) return "-";
  return entries
    .sort(([left], [right]) => left.localeCompare(right))
    .map(([currency, amount]) => formatCurrencyAmount(Number(amount), currency))
    .join(" · ");
}

function sumPositionPnlByCurrency(positions: Record<string, unknown>[]): Record<string, number> {
  return positions.reduce<Record<string, number>>((totals, position) => {
    const currency = nativeCurrency(position);
    totals[currency] = (totals[currency] || 0) + positionRowPnl(position);
    return totals;
  }, {});
}

/** 与持仓表格一致：股票优先接口浮动盈亏；美股期权按张×权利金×100 计美元盈亏。 */
function positionRowPnl(p: Record<string, unknown>): number {
  const sym = String(p.symbol ?? p.code ?? "");
  const mult = positionContractMultiplier(sym);
  const qty = Number(p.quantity ?? 0);
  const cost = Number(p.cost_price ?? 0);
  const last = Number(p.current_price ?? p.last_done ?? 0);
  if (mult !== 1) {
    return (last - cost) * qty * mult;
  }
  if (p.unrealized_pl != null && Number.isFinite(Number(p.unrealized_pl))) {
    return Number(p.unrealized_pl);
  }
  if (p.pnl != null && Number.isFinite(Number(p.pnl))) {
    return Number(p.pnl);
  }
  return (last - cost) * qty;
}

function positionDisplayCells(p: Record<string, unknown>) {
  const sym = String(p.symbol ?? p.code ?? "");
  const mult = positionContractMultiplier(sym);
  const qty = Number(p.quantity ?? 0);
  const cost = Number(p.cost_price ?? 0);
  const last = Number(p.current_price ?? p.last_done ?? 0);
  const isOption = mult !== 1;
  const costCell = isOption ? qty * cost * mult : cost;
  const lastCell = isOption ? qty * last * mult : last;
  const pnl = positionRowPnl(p);
  const pnlPct = cost > 0 ? ((last - cost) / cost) * 100 : 0;
  return { qty, costCell, lastCell, pnl, pnlPct, isOption };
}

function extractErrorMessage(err: unknown): string {
  return String((err as { message?: unknown })?.message || err || "").trim();
}

export default function TradePage() {
  const [error, setError] = useState("");
  const [cancelling, setCancelling] = useState<Record<string, boolean>>({});
  const [selectedAccountId, setSelectedAccountId] = useState("");
  const [form, setForm] = useState<FormState>({
    action: "buy",
    symbol: LAST_SYMBOL_FALLBACK,
    quantity: 100,
    price: "",
  });
  const [confirmationToken, setConfirmationToken] = useState("");
  const [stockCalendarMonth, setStockCalendarMonth] = useState<Date>(() => monthStart(new Date()));
  const [stockSymbolFilter, setStockSymbolFilter] = useState("");
  const [selectedStockDay, setSelectedStockDay] = useState<string | null>(null);
  useLayoutEffect(() => {
    setForm((s) => ({ ...s, symbol: readLastSymbol() }));
  }, []);
  const { data: accountsResp } = useSWR(
    "/setup/accounts",
    (path: string) => apiGet<SetupAccountsResponse>(path),
    buildSwrOptions(SWR_INTERVALS.slowPage.refreshInterval, SWR_INTERVALS.slowPage.dedupingInterval)
  );
  const accountOptions = accountsResp?.accounts || [];
  const defaultAccountId = String(accountsResp?.default_account_id || "").trim();
  const effectiveAccountId = selectedAccountId || defaultAccountId;
  const accountQuery = effectiveAccountId ? `?account_id=${encodeURIComponent(effectiveAccountId)}` : "";
  const accountKey = effectiveAccountId || "default";

  useLayoutEffect(() => {
    if (selectedAccountId) return;
    if (defaultAccountId) setSelectedAccountId(defaultAccountId);
  }, [defaultAccountId, selectedAccountId]);

  const { data: account, error: accountError, mutate: mutateAccount } = useSWR(
    `/trade/account${accountQuery}`,
    (path: string) => apiGet<any>(path),
    buildSwrOptions(SWR_INTERVALS.slowPage.refreshInterval, SWR_INTERVALS.slowPage.dedupingInterval)
  );
  const { data: positionsResp, error: positionsError, mutate: mutatePositions } = useSWR(
    `/trade/positions${accountQuery}`,
    (path: string) => apiGet<any>(path),
    buildSwrOptions(SWR_INTERVALS.slowPage.refreshInterval, SWR_INTERVALS.slowPage.dedupingInterval)
  );
  const { data: ordersResp, error: ordersError, mutate: mutateOrders } = useSWR(
    `/trade/orders${accountQuery}${accountQuery ? "&" : "?"}purpose=display`,
    (path: string) => apiGet<any>(path, { retries: 0, cacheTtlMs: 0 }),
    buildSwrOptions(SWR_INTERVALS.fastPoll.refreshInterval, SWR_INTERVALS.fastPoll.dedupingInterval, { errorRetryInterval: 15000 })
  );
  const stockCalendarFrom = ymd(monthStart(stockCalendarMonth));
  const stockCalendarTo = ymd(monthEnd(stockCalendarMonth));
  const stockSymbolQuery = stockSymbolFilter.trim().toUpperCase();
  const stockCalendarPath = `/trade/pnl-calendar?from_date=${stockCalendarFrom}&to_date=${stockCalendarTo}&tz=America%2FNew_York${
    stockSymbolQuery ? `&symbol=${encodeURIComponent(stockSymbolQuery)}` : ""
  }${effectiveAccountId ? `&account_id=${encodeURIComponent(effectiveAccountId)}` : ""}`;
  const { data: stockCalendarResp, error: stockCalendarError, mutate: mutateStockCalendar, isValidating: stockCalendarLoading } = useSWR(
    stockCalendarPath,
    (path: string) => apiGet<any>(path, { timeoutMs: 45000, retries: 0 }),
    buildSwrOptions(SWR_INTERVALS.slowMetadata.refreshInterval, SWR_INTERVALS.slowMetadata.dedupingInterval, { errorRetryCount: 0 })
  );
  const { data: risk, error: riskError, mutate: mutateRisk } = useSWR(
    "/risk/config",
    (path: string) => apiGet<any>(path),
    buildSwrOptions(SWR_INTERVALS.slowPage.refreshInterval, SWR_INTERVALS.slowPage.dedupingInterval)
  );
  const positions: any[] = positionsResp?.positions || [];
  const orders: any[] = ordersResp?.orders || [];
  const stockPnlDays = (stockCalendarResp?.days || []) as StockPnlDay[];
  const stockPnlMap = useMemo(() => new Map(stockPnlDays.map((row) => [String(row.date), row])), [stockPnlDays]);
  const stockDetailsByDate = (stockCalendarResp?.details_by_date || {}) as Record<string, StockPnlDetail[]>;
  const selectedStockDetails = selectedStockDay ? stockDetailsByDate[selectedStockDay] || [] : [];
  const stockCalendarGrid = useMemo(() => {
    const first = monthStart(stockCalendarMonth);
    const last = monthEnd(stockCalendarMonth);
    const out: Array<Date | null> = [];
    for (let i = 0; i < (first.getDay() + 6) % 7; i += 1) out.push(null);
    for (let day = 1; day <= last.getDate(); day += 1) out.push(new Date(first.getFullYear(), first.getMonth(), day));
    while (out.length % 7 !== 0) out.push(null);
    return out;
  }, [stockCalendarMonth]);
  const positionPnlByCurrency = useMemo(
    () => sumPositionPnlByCurrency(positions),
    [positions]
  );
  const positionPnlCurrencies = Object.keys(positionPnlByCurrency);
  const totalPositionPnl = positionPnlCurrencies.length === 1 ? positionPnlByCurrency[positionPnlCurrencies[0]] : null;
  const dataErrorText = useMemo(() => {
    const errorMessages = [accountError, positionsError, ordersError, riskError].map(extractErrorMessage);
    const brokerReconnect = errorMessages.find((msg) => msg.includes("broker_connect_error") || msg.includes("券商连接失败"));
    if (brokerReconnect) {
      return "券商连接失败，系统正在自动重连，请稍候刷新数据。";
    }
    const errs: string[] = [];
    if (accountError) errs.push("资产信息");
    if (positionsError) errs.push("持仓数据");
    if (ordersError) errs.push("订单列表");
    if (riskError) errs.push("风控参数");
    return errs.length ? `部分数据加载失败：${errs.join("、")}，系统将继续自动重试` : "";
  }, [accountError, positionsError, ordersError, riskError]);

  const submitOrder = async () => {
    const msg = `\u8bf7\u786e\u8ba4${form.action === "buy" ? "\u4e70\u5165" : "\u5356\u51fa"} ${form.symbol} ${form.quantity}\u80a1`;
    if (!confirm(msg)) return;

    try {
      let token = confirmationToken.trim();
      if (!token) {
        token = String(window.prompt("请输入 L3 confirmation_token（与 Setup 中配置的一致）", "") || "").trim();
      }
      if (!token) {
        setError("confirmation_token 无效或缺失：请在下单区域填写 L3 confirmation_token 后再提交。");
        return;
      }
      const payload: any = {
        action: form.action,
        symbol: form.symbol,
        quantity: Number(form.quantity),
        confirmation_token: token,
      };
      if (effectiveAccountId) payload.account_id = effectiveAccountId;
      if (form.price) payload.price = Number(form.price);
      await apiPost("/trade/order", payload);
      setError("");
      writeLastSymbol(form.symbol);
      await Promise.all([mutateAccount(), mutatePositions(), mutateOrders(), mutateRisk()]);
    } catch (e: any) {
      setError(String(e.message || e));
    }
  };

  const cancelOrder = async (orderId?: string) => {
    if (!orderId) return;
    if (!confirm(`\u786e\u8ba4\u64a4\u9500\u8ba2\u5355 ${orderId}\uff1f`)) return;
    setCancelling((s) => ({ ...s, [orderId]: true }));
    try {
      const q = effectiveAccountId ? `?account_id=${encodeURIComponent(effectiveAccountId)}` : "";
      await apiPost(`/trade/order/${encodeURIComponent(orderId)}/cancel${q}`, {});
      await mutateOrders();
      setError("");
    } catch (e: any) {
      setError(String(e.message || e));
    } finally {
      setCancelling((s) => ({ ...s, [orderId]: false }));
    }
  };

  return (
    <PageShell>
      <div className="panel border-cyan-500/20 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-indigo-950/30">
        <div className="page-header">
          <div>
            <h1 className="page-title">{"\u4ea4\u6613\u9762\u677f"}</h1>
            <div className="mt-1 text-sm text-slate-300">下单执行 · 持仓追踪 · 订单状态监控</div>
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
            <span className="tag-muted">净资产 {formatCurrencyAmount(Number(account?.net_assets || 0), String(account?.currency || "USD"))}</span>
            <span className="tag-muted">可用购买力 {formatCurrencyAmount(Number(account?.buy_power || 0), String(account?.currency || "USD"))}</span>
            <span
              className={
                positions.length === 0
                  ? "tag-muted"
                  : totalPositionPnl != null && totalPositionPnl >= 0
                    ? "rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2 py-0.5 text-sm text-emerald-300"
                    : totalPositionPnl != null
                      ? "rounded-md border border-rose-500/40 bg-rose-500/10 px-2 py-0.5 text-sm text-rose-300"
                      : "tag-muted"
              }
            >
              持仓盈亏 {positions.length ? formatCurrencyAmounts(positionPnlByCurrency) : "—"}
            </span>
          </div>
        </div>
      </div>
      {error || dataErrorText ? (
        <div className="panel border-rose-200 bg-rose-50 text-rose-700">{error || dataErrorText}</div>
      ) : null}

      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <div className="panel space-y-1">
          <div className="field-label">{"\u8d44\u4ea7\u6982\u89c8"}</div>
          <div className="text-xs text-slate-400">当前账户：{accountKey}</div>
          <div>{"\u51c0\u8d44\u4ea7\uff1a"}{formatCurrencyAmount(Number(account?.net_assets || 0), String(account?.currency || "USD"))}</div>
          <div>{"\u53ef\u7528\u8d2d\u4e70\u529b\uff1a"}{formatCurrencyAmount(Number(account?.buy_power || 0), String(account?.currency || "USD"))}</div>
          <div>{"\u73b0\u91d1\uff1a"}{formatCurrencyAmount(Number(account?.cash || 0), String(account?.currency || "USD"))}</div>
          <div className={totalPositionPnl == null ? "text-slate-300" : totalPositionPnl >= 0 ? "text-emerald-300" : "text-rose-300"}>
            持仓浮动盈亏合计：{positions.length ? formatCurrencyAmounts(positionPnlByCurrency) : "—"}
          </div>
        </div>

        <div className="panel space-y-1">
          <div className="field-label">{"\u98ce\u63a7\u53c2\u6570"}</div>
          <div>{"\u5355\u7b14\u6700\u5927\u91d1\u989d\uff1a"}{fmtMoney(risk?.max_order_amount)}</div>
          <div>{"\u5355\u65e5\u6700\u5927\u56de\u64a4\uff1a"}{risk?.max_daily_loss_pct != null ? `${(risk.max_daily_loss_pct * 100).toFixed(1)}%` : "-"}</div>
          <div>{"\u6b62\u635f\u6bd4\u4f8b\uff1a"}{risk?.stop_loss_pct != null ? `${(risk.stop_loss_pct * 100).toFixed(1)}%` : "-"}</div>
          <div>{"\u5355\u6807\u7684\u6700\u5927\u4ed3\u4f4d\uff1a"}{risk?.max_position_pct != null ? `${(risk.max_position_pct * 100).toFixed(1)}%` : "-"}</div>
          <div>{"\u98ce\u63a7\u5f00\u5173\uff1a"}{risk?.enabled ? "\u5df2\u542f\u7528" : "\u5df2\u5173\u95ed"}</div>
        </div>
      </div>

      <div className="panel">
        <div className="field-label">{"\u4e0b\u5355\uff08\u63d0\u4ea4\u524d\u4e8c\u6b21\u786e\u8ba4\uff09"}</div>
        <div className="mt-3 grid grid-cols-1 gap-2 md:grid-cols-6">
          <select
            className="input-base"
            value={form.action}
            onChange={(e) => setForm((s) => ({ ...s, action: e.target.value as "buy" | "sell" }))}
          >
            <option value="buy">{"\u4e70\u5165"}</option>
            <option value="sell">{"\u5356\u51fa"}</option>
          </select>

          <input
            className="input-base"
            value={form.symbol}
            onChange={(e) => setForm((s) => ({ ...s, symbol: e.target.value }))}
            onBlur={() => writeLastSymbol(form.symbol)}
            placeholder="code, e.g. 01810.HK"
          />

          <input
            className="input-base"
            type="number"
            value={form.quantity}
            onChange={(e) => setForm((s) => ({ ...s, quantity: Number(e.target.value) }))}
          />

          <input
            className="input-base"
            value={form.price}
            onChange={(e) => setForm((s) => ({ ...s, price: e.target.value }))}
            placeholder={"\u7559\u7a7a = \u5e02\u4ef7"}
          />

          <input
            className="input-base"
            type="password"
            value={confirmationToken}
            onChange={(e) => setConfirmationToken(e.target.value)}
            placeholder="confirmation_token"
            autoComplete="one-time-code"
          />

          <button className="btn-primary" onClick={submitOrder}>
            {"\u63d0\u4ea4\u8ba2\u5355"}
          </button>
        </div>
      </div>

      <div className="panel">
        <div className="section-title mb-2">{"\u6301\u4ed3"}</div>
        {!positions.length ? (
          <div className="text-sm text-slate-400">{"\u6682\u65e0\u6301\u4ed3"}</div>
        ) : (
          <>
            <p className="mb-2 text-xs text-slate-500">
              美股期权（OCC 代码以 .US 结尾）持仓：成本价 / 现价 / 浮动盈亏按「张数 × 每股权利金 × 100」折算为美元；股票仍为每股口径。
            </p>
            <div className="grid grid-cols-1 gap-2 md:hidden">
              {positions.map((p, idx) => {
                const { qty, costCell, lastCell, pnl, pnlPct, isOption } = positionDisplayCells(p);
                const fmtCell = (v: number) => (isOption ? fmtMoney(v) : fmtNum(v));
                const currency = nativeCurrency(p);
                return (
                  <div key={`${p.symbol || p.code || "posm"}-${idx}`} className="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3 text-sm">
                    <div className="font-semibold text-slate-100">{p.symbol || p.code || "-"}</div>
                    <div className="mt-1 text-slate-300">数量: {qty}</div>
                    <div className="text-slate-300">成本/现价: {fmtCell(costCell)} / {fmtCell(lastCell)}</div>
                    <div className={pnl >= 0 ? "text-emerald-300" : "text-rose-300"}>浮动盈亏: {formatCurrencyAmount(pnl, currency)}</div>
                    <div className={pnlPct >= 0 ? "text-emerald-300" : "text-rose-300"}>盈亏百分比: {fmtNum(pnlPct)}%</div>
                  </div>
                );
              })}
            </div>
            <div className="table-shell hidden md:block">
            <table className="w-full min-w-[880px] text-sm">
              <thead className="table-head text-left">
                <tr>
                  <th className="px-3 py-2">{"\u6807\u7684"}</th>
                  <th className="px-3 py-2">{"\u6570\u91cf"}</th>
                  <th className="px-3 py-2">{"\u6210\u672c\u4ef7"}</th>
                  <th className="px-3 py-2">{"\u73b0\u4ef7"}</th>
                  <th className="px-3 py-2">{"\u6d6e\u52a8\u76c8\u4e8f"}</th>
                  <th className="px-3 py-2">{"\u76c8\u4e8f\u767e\u5206\u6bd4"}</th>
                </tr>
              </thead>
              <tbody>
                {positions.map((p, idx) => {
                const { qty, costCell, lastCell, pnl, pnlPct, isOption } = positionDisplayCells(p);
                const fmtCell = (v: number) => (isOption ? fmtMoney(v) : fmtNum(v));
                const currency = nativeCurrency(p);
                return (
                  <tr key={`${p.symbol || p.code || "pos"}-${idx}`} className="border-t border-slate-800/90 hover:bg-slate-900/40">
                    <td className="px-3 py-2">{p.symbol || p.code || "-"}</td>
                    <td className="px-3 py-2">{qty}</td>
                    <td className="px-3 py-2">{fmtCell(costCell)}</td>
                    <td className="px-3 py-2">{fmtCell(lastCell)}</td>
                    <td className={`px-3 py-2 ${pnl >= 0 ? "text-emerald-400" : "text-rose-400"}`}>{formatCurrencyAmount(pnl, currency)}</td>
                    <td className={`px-3 py-2 ${pnlPct >= 0 ? "text-emerald-400" : "text-rose-400"}`}>{fmtNum(pnlPct)}%</td>
                  </tr>
                );
                })}
              </tbody>
            </table>
            </div>
          </>
        )}
      </div>

      <div className="panel space-y-3">
        <div className="flex items-center justify-between gap-3">
          <div>
            <div className="section-title">股票收益日历</div>
            <div className="mt-1 text-xs text-slate-500">已实现收益 + 当日持仓浮动收益（美东时区）</div>
          </div>
          <button className="btn-secondary" onClick={() => mutateStockCalendar()} disabled={stockCalendarLoading}>
            {stockCalendarLoading ? "刷新中..." : "刷新最新"}
          </button>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <button className="btn-secondary text-xs" onClick={() => setStockCalendarMonth((d) => addMonth(d, -1))}>上月</button>
            <div className="rounded border border-slate-700/70 px-3 py-1 text-sm text-slate-200">
              {stockCalendarMonth.getFullYear()}-{`${stockCalendarMonth.getMonth() + 1}`.padStart(2, "0")}
            </div>
            <button className="btn-secondary text-xs" onClick={() => setStockCalendarMonth((d) => addMonth(d, 1))}>下月</button>
          </div>
          <input
            className="input-base h-8 w-44 text-xs"
            placeholder="筛选标的，如 AAPL"
            value={stockSymbolFilter}
            onChange={(e) => setStockSymbolFilter(e.target.value)}
          />
        </div>
        <div className="grid grid-cols-7 gap-2 text-center text-xs text-slate-400">
          {["周一", "周二", "周三", "周四", "周五", "周六", "周日"].map((day) => <div key={day}>{day}</div>)}
        </div>
        <div className="grid grid-cols-7 gap-2">
          {stockCalendarGrid.map((dateValue, index) => {
            if (!dateValue) return <div key={`empty-${index}`} className="min-h-[100px] rounded border border-transparent" />;
            const dateKey = ymd(dateValue);
            const row = stockPnlMap.get(dateKey);
            const total = row?.total_pnl;
            const totalByCurrency = row?.total_pnl_by_currency;
            const realizedByCurrency = row?.realized_pnl_by_currency;
            const floatingByCurrency = row?.floating_pnl_by_currency;
            return (
              <button
                key={dateKey}
                type="button"
                onClick={() => setSelectedStockDay(dateKey)}
                className={`min-h-[100px] rounded border bg-slate-900/40 p-2 text-left ${
                  selectedStockDay === dateKey ? "border-cyan-400/80 ring-1 ring-cyan-400/50" : "border-slate-700/70"
                }`}
              >
                <div className="text-xs text-slate-400">{dateValue.getDate()}</div>
                <div className={`mt-1 text-sm font-medium ${total == null ? "text-slate-200" : total >= 0 ? "text-emerald-300" : "text-rose-300"}`}>{formatCurrencyAmounts(totalByCurrency)}</div>
                <div className="mt-1 text-[11px] text-slate-400">已实现 {formatCurrencyAmounts(realizedByCurrency)}</div>
                <div className="text-[11px] text-slate-500">浮动 {formatCurrencyAmounts(floatingByCurrency)}</div>
                <div className="text-[11px] text-slate-500">{Number(row?.closed_shares ?? 0)} 股 / {Number(row?.trades ?? 0)} 笔</div>
              </button>
            );
          })}
        </div>
        <div className="rounded border border-slate-700/70 p-2 text-xs text-slate-400">
          本月已实现 {formatCurrencyAmounts(stockCalendarResp?.summary?.total_realized_pnl_by_currency)} · 当前持仓浮动 {formatCurrencyAmounts(stockCalendarResp?.summary?.total_floating_pnl_by_currency)}
          · 历史保护 {Number(stockCalendarResp?.debug?.calendar_cache_fallback_days ?? 0)} 天
        </div>
        {selectedStockDay ? (
          <div className="space-y-2 rounded border border-slate-700/70 p-3">
            <div className="flex items-center justify-between text-sm text-slate-200">
              <div>{selectedStockDay} 卖出配对明细（{selectedStockDetails.length} 条）</div>
              <button className="btn-secondary text-xs" onClick={() => setSelectedStockDay(null)}>关闭</button>
            </div>
            {selectedStockDetails.length === 0 ? <div className="text-xs text-slate-500">该日暂无已实现卖出记录。</div> : (
              <div className="table-shell overflow-x-auto">
                <table className="w-full min-w-[680px] text-xs">
                  <thead className="table-head text-left"><tr><th className="px-2 py-1">标的</th><th className="px-2 py-1">股数</th><th className="px-2 py-1">开仓价</th><th className="px-2 py-1">平仓价</th><th className="px-2 py-1">已实现收益</th></tr></thead>
                  <tbody>{selectedStockDetails.map((detail, index) => (
                    <tr key={`${detail.symbol}-${index}`} className="border-t border-slate-800/90"><td className="px-2 py-1 font-mono">{detail.symbol}</td><td className="px-2 py-1">{detail.shares}</td><td className="px-2 py-1">{fmtNum(detail.entry_price)}</td><td className="px-2 py-1">{fmtNum(detail.exit_price)}</td><td className={`px-2 py-1 ${detail.realized_pnl >= 0 ? "text-emerald-300" : "text-rose-300"}`}>{formatCurrencyAmount(detail.realized_pnl, detail.currency || nativeCurrency(detail as unknown as Record<string, unknown>))}</td></tr>
                  ))}</tbody>
                </table>
              </div>
            )}
          </div>
        ) : null}
      </div>

      <div className="panel">
        <div className="section-title mb-2">订单（自动刷新）</div>
        {ordersResp?.order_query ? <div className="mb-2 text-xs text-slate-400">查询账户：{ordersResp.order_query.account_id} · 更新于 {new Date(ordersResp.order_query.fetched_at).toLocaleTimeString()}</div> : null}
        {ordersError ? <div className="mb-2 text-sm text-amber-300">订单状态暂不可确认，正在等待重试。{orders.length ? "下方显示上次查询结果。" : ""}</div> : null}
        {!orders.length ? (
          <div className="text-sm text-slate-400">{ordersError ? "等待订单查询恢复" : "暂无订单"}</div>
        ) : (
          <>
            <div className="grid grid-cols-1 gap-2 md:hidden">
              {orders.map((o, idx) => {
                const orderId = String(o.order_id || "");
                const status = String(o.status || "").split(".").pop() || "";
                const canCancel = ["New", "PartialFilled", "PendingCancel"].includes(status);
                return (
                  <div key={`${o.order_id || "ordm"}-${idx}`} className="rounded-lg border border-slate-700/70 bg-slate-900/60 p-3 text-sm">
                    <div className="flex items-center justify-between">
                      <div className="font-semibold text-slate-100">{o.symbol || "-"}</div>
                      <div className={orderStatusTone(o.status)}>{mapOrderStatus(o.status)}</div>
                    </div>
                    <div className="mt-1 text-slate-300">订单ID: {o.order_id || "-"}</div>
                    <div className="text-slate-300">方向/数量: {mapSide(o.side)} / {o.quantity ?? "-"}</div>
                    <div className="text-slate-300">价格: {o.price != null ? fmtNum(Number(o.price)) : "\u5e02\u4ef7"}</div>
                    {canCancel ? (
                      <button
                        className="mt-2 rounded-lg bg-gradient-to-r from-rose-600 to-red-600 px-2 py-1 text-xs text-white hover:opacity-90 disabled:opacity-50"
                        onClick={() => cancelOrder(orderId)}
                        disabled={!!cancelling[orderId]}
                      >
                        {cancelling[orderId] ? "\u64a4\u5355\u4e2d..." : "\u4e00\u952e\u64a4\u5355"}
                      </button>
                    ) : null}
                  </div>
                );
              })}
            </div>
            <div className="table-shell hidden md:block">
            <table className="w-full min-w-[980px] text-sm">
              <thead className="table-head text-left">
                <tr>
                  <th className="px-3 py-2">{"\u8ba2\u5355 ID"}</th>
                  <th className="px-3 py-2">{"\u6807\u7684"}</th>
                  <th className="px-3 py-2">{"\u65b9\u5411"}</th>
                  <th className="px-3 py-2">{"\u6570\u91cf"}</th>
                  <th className="px-3 py-2">{"\u4ef7\u683c"}</th>
                  <th className="px-3 py-2">{"\u72b6\u6001"}</th>
                  <th className="px-3 py-2">{"\u64cd\u4f5c"}</th>
                </tr>
              </thead>
              <tbody>
                {orders.map((o, idx) => {
                const orderId = String(o.order_id || "");
                const status = String(o.status || "").split(".").pop() || "";
                const canCancel = ["New", "PartialFilled", "PendingCancel"].includes(status);
                return (
                  <tr key={`${o.order_id || "ord"}-${idx}`} className="border-t border-slate-800/90 hover:bg-slate-900/40">
                    <td className="px-3 py-2">{o.order_id || "-"}</td>
                    <td className="px-3 py-2">{o.symbol || "-"}</td>
                    <td className="px-3 py-2">{mapSide(o.side)}</td>
                    <td className="px-3 py-2">{o.quantity ?? "-"}</td>
                    <td className="px-3 py-2">{o.price != null ? fmtNum(Number(o.price)) : "\u5e02\u4ef7"}</td>
                    <td className={`px-3 py-2 ${orderStatusTone(o.status)}`}>{mapOrderStatus(o.status)}</td>
                    <td className="px-3 py-2">
                      {canCancel ? (
                        <button
                          className="rounded-lg bg-gradient-to-r from-rose-600 to-red-600 px-2 py-1 text-xs text-white hover:opacity-90 disabled:opacity-50"
                          onClick={() => cancelOrder(orderId)}
                          disabled={!!cancelling[orderId]}
                        >
                          {cancelling[orderId] ? "\u64a4\u5355\u4e2d..." : "\u4e00\u952e\u64a4\u5355"}
                        </button>
                      ) : (
                        <span className="text-xs text-slate-500">-</span>
                      )}
                    </td>
                  </tr>
                );
                })}
              </tbody>
            </table>
            </div>
          </>
        )}
      </div>
    </PageShell>
  );
}
