"use client";

import Link from "next/link";
import { useEffect, useMemo, useState } from "react";
import useSWR from "swr";
import { Activity, BellRing, Check, CircleAlert, Play, RefreshCw, ShieldCheck, TimerReset, X } from "lucide-react";
import { PageShell } from "@/components/ui/page-shell";
import { StatusBadge } from "@/components/ui/status-badge";
import { localAgentGet as apiGet } from "@/lib/local-agent-api";
import { AutoTradingTabs } from "@/app/auto-trading/auto-trading-tabs";
import { QuoteCollectorOperationsCard } from "@/components/quote-collector-operations-card";

type Runtime = {
  worker_running?: boolean;
  state_label?: string;
  state_severity?: string;
  runtime_status?: string | null;
  runtime?: Record<string, unknown>;
};

type ServicesStatus = Record<string, unknown> & {
  qqq_0dte_live_running?: boolean;
  qqq_0dte_live_pid?: number | null;
  qqq_0dte_live_runtime?: Runtime;
  qqq_1dte_live_running?: boolean;
  qqq_1dte_live_pid?: number | null;
  qqq_1dte_live_runtime?: Runtime;
  stock_options_swing_running?: boolean;
  stock_options_swing_pid?: number | null;
  stock_options_swing_runtime?: Runtime;
  auto_trader_supervisor_running?: boolean;
  auto_trader_supervisor_pid?: number | null;
  auto_trader_runtime?: Runtime;
};

type ModuleStatus = { id?: string; label?: string; running?: boolean; pid?: number | null; runtime?: Runtime; last_error?: string | null };
type AutoTradingStatus = { modules?: ModuleStatus[]; running_count?: number; any_running?: boolean };
type CollectorStatus = {
  runtime?: { worker_running?: boolean; state?: string; runtime_status?: string | null; runtime?: Record<string, unknown> };
  store?: { latest_minute_et?: string | null; latest_ts_et?: string | null; symbols?: number; snapshots?: number };
  quality_by_underlying?: Record<string, { status?: string; greeks_coverage_pct?: number; total_contracts?: number; latest_age_seconds?: number | null }>;
  request_usage?: { usage_pct?: number | null; estimated_cost?: number; state?: string; remaining?: number | null };
};
type CollectorProcessStatus = { runtime?: CollectorStatus["runtime"] };

function collectorTimeout(error: unknown): boolean {
  return error instanceof Error && error.message.includes("请求超时");
}
type TradeRecord = { id?: string; at?: string; module?: string; action?: string; side?: string | null; symbol?: string; strategy_variant?: string | null; mode?: string; price?: number | null; entry_price?: number | null; exit_price?: number | null; net_pnl?: number | null; pnl_status?: string | null; order_status?: string | null; reason?: string | null };
type TradeRecordsResponse = { items?: TradeRecord[]; returned?: number; error?: string };
type WorkflowEvent = { event_id?: string; run_id?: string | null; occurred_at?: string; node_id?: string; event_type?: string; source?: string; strategy_variant?: string | null; symbol?: string | null; reason?: string | null; detail?: Record<string, unknown> };
type WorkflowEventsResponse = { items?: WorkflowEvent[]; events?: WorkflowEvent[]; generated_at?: string; error?: string };
type ManagedPositionEvent = { event?: string; at?: string; symbol?: string; profile?: string; quantity?: number; previous?: Record<string, unknown>; account_id?: string; broker_provider?: string; [key: string]: unknown };
type ManagedPositionEventsResponse = { events?: ManagedPositionEvent[]; account_context?: Record<string, unknown> | null; error?: string };

const moduleLinks: Record<string, string> = {
  stocks: "/auto-trading/stocks",
  "options-0dte": "/strategy/qqq-0dte",
  "options-1dte": "/strategy/qqq-1dte",
  "options-swing": "/auto-trading/options-swing",
};

function severityTone(value?: string, running?: boolean): "success" | "warning" | "danger" | "neutral" {
  if (value === "bad") return "danger";
  if (value === "warn") return "warning";
  if (running) return "success";
  return "neutral";
}

function runtimeLabel(runtime?: Runtime, running?: boolean): string {
  return runtime?.state_label || (running ? "运行中" : "已停止");
}

function runtimeDetail(runtime?: Runtime): string {
  const inner = runtime?.runtime || {};
  const loop = typeof inner.last_loop_at === "string" ? inner.last_loop_at : "";
  const error = typeof inner.error === "string" ? inner.error : typeof inner.last_error === "string" ? inner.last_error : "";
  return error ? `错误：${error}` : loop ? `最近循环 ${loop}` : "暂无运行摘要";
}

const workflowNodeLabels: Record<string, string> = {
  "signal-center": "信号中心",
  "order-execution": "订单执行",
  "position-management": "期权持仓管理",
  "stock-position-management": "股票持仓管理",
  "risk-management": "风险控制",
};

const workflowSourceLabels: Record<string, string> = {
  stock_signal_pending: "股票待执行信号",
  stock_signal_executed: "股票已执行信号",
  qqq_0dte_decision: "0DTE 决策日志",
  qqq_0dte_trade: "0DTE 交易记录",
  stock_options_swing_decision: "中长期期权决策日志",
  stock_options_swing_trade: "中长期期权交易记录",
  auto_trader_managed_position_ledger: "股票托管持仓台账",
  "options-0dte_execution_ledger": "0DTE 期权成交台账",
  "options-1dte_execution_ledger": "1DTE 期权成交台账",
  "options-swing_execution_ledger": "中长期期权成交台账",
};

const workflowEventLabels: Record<string, string> = {
  pending: "信号等待执行",
  executed: "信号已执行",
  open: "开仓成交",
  entry: "触发开仓",
  close: "平仓成交",
  exit: "触发平仓",
  exit_realtime: "实时退出成交",
  buy: "买入成交",
  sell: "卖出成交",
  hold: "继续持仓",
  watch: "继续观察",
  skip: "跳过本轮信号",
  worker_started: "Worker 已启动",
  noop_no_new_bars: "本轮没有新 K 线",
  order_reconciliation: "订单成交对账",
  execution_ledger: "成交台账记录",
  manual_close: "手动平仓",
  imported_existing_position: "导入已有持仓",
  managed_position_event: "托管持仓事件",
  managed_position_exit_signal: "托管持仓退出信号",
  managed_spread_exit_signal: "托管组合退出信号",
  managed_position_exit_filled: "托管持仓退出成交",
  unmanage_requested: "取消托管请求",
  skip_stale_trade_signal: "过期交易信号已拦截",
  stock_options_swing_worker_started: "中长期期权 Worker 已启动",
  closed: "托管记录已关闭",
  exit_dry_run: "模拟退出",
};

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function firstNonEmptyText(...values: unknown[]): string {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

function workflowEventReason(event: WorkflowEvent): string {
  const detail = asRecord(event.detail);
  const action = asRecord(detail.action);
  return firstNonEmptyText(
    event.reason,
    detail.reason,
    detail.close_reason,
    detail.exit_reason,
    action.reason,
    action.message,
    detail.message,
    detail.error,
  );
}

function isReplayNoise(event: WorkflowEvent): boolean {
  const type = String(event.event_type || "").trim().toLowerCase();
  const reason = workflowEventReason(event).toLowerCase();
  return type === "no_trade" || type.startsWith("no_trade_") || type === "noop_no_new_bars" || type === "no_new_bars"
    || reason === "no_trade" || reason === "noop_no_new_bars" || reason === "no_new_bars";
}

function normalizeWorkflowEventForDisplay(event: WorkflowEvent): WorkflowEvent {
  const detail = asRecord(event.detail);
  const action = asRecord(detail.action);
  const actionDetail = asRecord(action.detail);
  const rawType = String(event.event_type || "").trim();
  const eventType = rawType.startsWith("{") || rawType === "[object Object]"
    ? firstNonEmptyText(action.action, action.event, action.message, detail.event, detail.message, "event")
    : rawType || firstNonEmptyText(action.action, detail.event, detail.message, "event");
  const nestedSymbol = firstNonEmptyText(actionDetail.symbol, action.symbol, detail.option_symbol);

  return {
    ...event,
    event_type: eventType,
    reason: workflowEventReason(event) || null,
    strategy_variant: firstNonEmptyText(
      event.strategy_variant,
      detail.strategy_variant,
      detail.entry_strategy_variant,
      action.strategy_variant,
      action.entry_strategy_variant,
      actionDetail.strategy_variant,
      actionDetail.entry_strategy_variant,
    ) || null,
    symbol: nestedSymbol || event.symbol || firstNonEmptyText(detail.symbol, detail.underlying) || null,
  };
}

function percentage(value?: string): string {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? `${(parsed * 100).toFixed(2)}%` : "—";
}

function finiteNumber(...values: unknown[]): number | null {
  for (const value of values) {
    if (value === null || value === undefined || value === "") continue;
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

function formatNumber(value: number | null, digits = 2): string {
  if (value === null) return "—";
  return value.toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

function decimalPercentage(value: unknown): string {
  const parsed = finiteNumber(value);
  return parsed === null ? "—" : `${(parsed * 100).toFixed(2)}%`;
}

function workflowEventRecords(event?: WorkflowEvent) {
  const detail = asRecord(event?.detail);
  const action = asRecord(detail.action);
  const payload = Object.keys(asRecord(action.detail)).length ? asRecord(action.detail) : detail;
  const signal = Object.keys(asRecord(action.signal)).length ? asRecord(action.signal) : asRecord(payload.signal);
  const orderResult = Object.keys(asRecord(payload.exit_order_result)).length
    ? asRecord(payload.exit_order_result)
    : Object.keys(asRecord(action.order_result)).length
      ? asRecord(action.order_result)
      : asRecord(detail.execution_result);
  return { detail, action, payload, signal, orderResult };
}

const businessReasonLabels: Record<string, string> = {
  stop_loss: "止损",
  take_profit: "止盈",
  trend_break: "标的趋势跌破",
  spread_stop_loss: "价差组合止损",
  spread_take_profit: "价差组合止盈",
  spread_trend_break: "价差标的趋势跌破",
  hard_stop: "硬止损",
  time_stop: "持仓超时",
  dte_exit: "临近到期退出",
  event_blackout: "重大事件窗口限制",
  symbol_blacklisted: "标的处于黑名单",
};

function reasonListText(value: unknown): string {
  if (!Array.isArray(value)) return "";
  return value
    .map((item) => businessReasonLabels[String(item || "").toLowerCase()] || String(item || ""))
    .filter(Boolean)
    .join("、");
}

function executionOutcome(event?: WorkflowEvent): string {
  if (!event) return "";
  const { detail, payload } = workflowEventRecords(event);
  const action = firstNonEmptyText(detail.action, payload.action).toLowerCase();
  const side = firstNonEmptyText(detail.side, payload.side).toLowerCase();
  const status = firstNonEmptyText(detail.order_status, payload.order_status);
  const symbol = firstNonEmptyText(detail.symbol, payload.symbol, event.symbol);
  const contracts = finiteNumber(detail.contracts, payload.contracts, detail.quantity, payload.quantity);
  const price = finiteNumber(detail.price, payload.price, detail.exit_price, payload.exit_price);
  const netPnl = finiteNumber(detail.net_pnl, payload.net_pnl);
  const orderId = firstNonEmptyText(detail.order_id, payload.order_id);
  const dryRun = Boolean(detail.dry_run ?? payload.dry_run) || firstNonEmptyText(detail.mode, payload.mode).toLowerCase() === "simulated";
  const isOpen = action === "open" || action === "entry" || side === "buy";
  const isClose = action === "close" || action === "exit" || action === "manual_close" || side === "sell";
  if (!isOpen && !isClose && !status && !orderId) return "";

  const parts = [
    dryRun ? "这是模拟记录，没有向券商发送真实订单" : status.toLowerCase().includes("filled") ? "券商回报已成交" : orderId ? "订单已写入成交链路" : "系统已记录该交易动作",
    symbol ? `合约 ${symbol}` : "",
    contracts !== null ? `${formatNumber(contracts, 0)} 张` : "",
    price !== null ? `价格 ${formatNumber(price)}` : "",
    orderId && !String(orderId).startsWith("dry_run:") ? `订单号 ${orderId}` : "",
  ].filter(Boolean);
  const pnlText = isClose && netPnl !== null ? `，本笔已记录净盈亏 ${formatNumber(netPnl)}` : "";
  return `${parts.join("，")}${pnlText}。`;
}

function knownReasonExplanation(reason: string, event?: WorkflowEvent): string {
  const raw = reason.trim();
  const code = raw.split(":", 1)[0].toLowerCase();
  const { detail, action, signal } = workflowEventRecords(event);

  if (code === "stale_bar_entry_signal") {
    const barAge = finiteNumber(action.bar_age_seconds, detail.bar_age_seconds);
    const freshness = finiteNumber(action.freshness_seconds, detail.freshness_seconds);
    const rolledBack = Boolean(action.rolled_back_unsubmitted_entry ?? detail.rolled_back_unsubmitted_entry);
    const tradesBefore = finiteNumber(action.trades_today_before, detail.trades_today_before);
    const tradesAfter = finiteNumber(action.trades_today_after_rollback, detail.trades_today_after_rollback);
    const ageText = barAge !== null ? `${barAge.toFixed(1)} 秒` : "已超过有效期";
    const freshnessText = freshness !== null ? `${freshness.toFixed(0)} 秒` : "策略允许范围";
    const rollbackText = rolledBack
      ? `系统没有向券商提交订单，并已撤销本次临时开仓状态${tradesBefore !== null && tradesAfter !== null ? `，当日交易计数保持为 ${tradesAfter}` : ""}。`
      : "系统没有继续提交这笔开仓订单。";
    return `开仓信号因行情过期被取消：策略已经产生开仓信号，但信号 K 线距当前 ${ageText}，超过允许的 ${freshnessText}。${rollbackText}`;
  }

  if (code === "stale_bar_close_signal") {
    const barAge = finiteNumber(action.bar_age_seconds, detail.bar_age_seconds);
    const freshness = finiteNumber(action.freshness_seconds, detail.freshness_seconds);
    return `平仓信号因行情过期被暂缓：信号 K 线距当前 ${barAge !== null ? `${barAge.toFixed(1)} 秒` : "已超过有效期"}，超过允许的 ${freshness !== null ? `${freshness.toFixed(0)} 秒` : "策略范围"}。系统保留原持仓，等待新鲜行情重新确认。`;
  }

  if (["trailing_profit", "profit_drawdown", "profit_retracement"].includes(code)) {
    const current = /(?:[a-z_]+_)?current_R=([-+\d.]+)/i.exec(raw)?.[1];
    const peak = /peak_R=([-+\d.]+)/i.exec(raw)?.[1];
    const drawdown = /\*\(1-([-+\d.]+)\)/i.exec(raw)?.[1];
    const floor = /\)=([-+\d.]+)/i.exec(raw)?.[1];
    if (current && peak && floor) {
      return `追踪止盈已触发：当前收益 ${percentage(current)}，此前峰值收益 ${percentage(peak)}${drawdown ? `，允许回撤峰值利润的 ${percentage(drawdown)}` : ""}，动态保护线为 ${percentage(floor)}。当前收益已跌破保护线。`;
    }
    return "追踪止盈已触发：持仓盈利从峰值回落并跌破动态保护线。";
  }

  if (code === "take_profit") {
    const match = /(?:pnl_pct|[a-z_]+_R)=([-+\d.]+)>=([-+\d.]+)/i.exec(raw);
    return match
      ? `固定止盈已触发：当前收益 ${percentage(match[1])}，达到或超过止盈阈值 ${percentage(match[2])}。`
      : "固定止盈条件已经满足。";
  }

  if (code === "stop_loss") {
    const match = /(?:pnl_pct|[a-z_]+_R|[a-z_]+_sl)=([-+\d.]+)<=([-+\d.]+)/i.exec(raw);
    return match
      ? `止损已触发：当前收益 ${percentage(match[1])}，达到或跌破止损线 ${percentage(match[2])}。`
      : "持仓已达到止损条件。";
  }

  if (code === "time_exit") {
    const held = /held_min=([-+\d.]+)>=([-+\d.]+)/i.exec(raw);
    if (held) return `持仓超时退出：已经持有 ${held[1]} 分钟，达到最大持仓时长 ${held[2]} 分钟。`;
    if (raw.includes("force_close_unrecovered_positions")) return "强制收盘退出：系统在收盘清理阶段发现尚未恢复到策略状态的券商持仓，因此执行平仓。";
    if (raw.includes("force_close")) return "强制收盘退出：已到策略规定的收盘清仓时间。";
    return "时间退出已触发：持仓达到策略规定的最晚退出时间。";
  }

  if (code === "strategy_invalidated") {
    const direction = /direction=(bullish|bearish)/i.exec(raw)?.[1];
    const bars = /confirm_bars=(\d+)/i.exec(raw)?.[1];
    const entry = /entry_underlying=([-+\d.]+)/i.exec(raw)?.[1];
    const vwap = /vwap=([-+\d.]+)/i.exec(raw)?.[1];
    const last = /last=([-+\d.]+)/i.exec(raw)?.[1];
    const directionText = direction === "bullish" ? "原看多逻辑已经失效" : direction === "bearish" ? "原看空逻辑已经失效" : "原入场逻辑已经失效";
    return `策略失效退出：${directionText}${bars ? `，并连续确认 ${bars} 根 K 线` : ""}${entry && last ? `；标的价格从入场时 ${entry} 变为 ${last}` : ""}${vwap ? `，当时 VWAP 为 ${vwap}` : ""}。`;
  }

  if (code === "position_best_strategy_sell_signal") {
    const trace = asRecord(detail.trace);
    const exitReason = firstNonEmptyText(trace.exit_reason);
    const status = firstNonEmptyText(detail.status);
    const error = firstNonEmptyText(detail.error, asRecord(detail.execution_result).error);
    return `股票持仓的当前最优策略发出卖出信号${exitReason ? `，命中的退出规则为 ${exitReason}` : ""}。${status === "failed" || error ? `执行失败：${error || "订单未能提交"}。` : "系统已进入订单执行链路。"}`;
  }

  if (code === "below_slow_ma_threshold") {
    const last = finiteNumber(signal.last);
    const ma = finiteNumber(signal.ma_slow);
    const gap = finiteNumber(signal.slow_gap);
    return `趋势开仓条件未满足：当前价格${last !== null ? ` ${formatNumber(last)}` : ""}低于慢速均线${ma !== null ? ` ${formatNumber(ma)}` : ""}${gap !== null ? `，偏离 ${decimalPercentage(gap)}` : ""}，本轮不建立新仓位。`;
  }

  if (code === "extended_above_fast_ma") {
    const last = finiteNumber(signal.last);
    const ma = finiteNumber(signal.ma_fast);
    const gap = finiteNumber(signal.fast_gap);
    return `价格偏离快速均线过远：当前价格${last !== null ? ` ${formatNumber(last)}` : ""}，快速均线${ma !== null ? ` ${formatNumber(ma)}` : ""}${gap !== null ? `，高出 ${decimalPercentage(gap)}` : ""}。为避免追高，系统继续观察，没有下单。`;
  }

  if (code === "no_expiry_in_dte_window" || code === "no_expiry_in_dte_range") {
    return "策略方向筛选已经完成，但目标剩余期限范围内没有可用的期权到期日，因此无法选择合约，本轮没有下单。";
  }

  const premiumBlock = /^risk_block:max_premium_per_order:([-+\d.]+)>([-+\d.]+)/i.exec(raw);
  if (premiumBlock) {
    return `单笔权利金风控阻止开仓：预计投入 ${formatNumber(Number(premiumBlock[1]))}，超过单笔上限 ${formatNumber(Number(premiumBlock[2]))}，因此没有提交订单。`;
  }
  if (code.startsWith("risk_block")) return `风险规则阻止了本次交易：${raw.slice("risk_block:".length) || "命中风险上限"}。系统没有提交订单。`;
  if (code.startsWith("account_risk")) return "账户级风险预算不足，本次交易未提交。具体命中的风险项保留在原始条件中。";
  if (code.startsWith("positions_unavailable")) return "券商持仓状态暂时不可确认。为避免重复开仓，系统本轮不提交新订单。";
  if (code === "option_chain_empty") return "目标到期日的期权链为空，无法选择合约，本轮没有下单。";
  if (code === "no_call_rows") return "目标到期日没有符合条件的看涨期权合约，本轮没有下单。";
  if (code === "no_short_call_row_for_debit_spread") return "已选出价差组合的买入腿，但没有找到符合条件的卖出腿，因此没有建立价差仓位。";
  if (code === "invalid_spread_net_debit") return "价差组合的净支出无效，系统没有提交订单。";
  if (code === "symbol_blacklisted") return "该标的当前处于策略黑名单，本轮跳过，不提交订单。";
  if (code === "event_blackout") return "当前处于财报或重大事件限制窗口，策略暂停新开仓。";
  if (code === "broker_already_has_option_position_for_underlying") return "券商账户中已经存在同一标的的期权持仓。为避免重复暴露，系统没有新开仓。";
  if (code.startsWith("option_flow") && (code.includes("block") || raw.includes("would_block"))) return "期权流证据与候选方向冲突并达到过滤阈值，本次入场被阻止，没有提交订单。";
  if (code === "manual_close") return "该持仓由人工发起关闭，不是策略自动止盈或止损。";
  if (code === "filled") return "订单已全部成交，成交结果已经写入台账。";
  if (code === "submitted") return "订单已经提交至券商，正在等待成交或后续状态更新。";
  if (code === "broker_position_missing_after_positions_reconcile") return "系统对账时发现券商已不存在该持仓，因此将本地持仓标记为关闭；这不是新提交的卖出订单。";
  return "";
}

function workflowReasonExplanation(reason: string, event?: WorkflowEvent): string {
  const raw = reason.trim();
  const type = String(event?.event_type || "event").trim().toLowerCase();
  const { detail, action, payload, signal, orderResult } = workflowEventRecords(event);
  const knownReason = knownReasonExplanation(raw, event);
  const outcome = executionOutcome(event);

  if (type === "managed_position_exit_signal" || type === "managed_spread_exit_signal") {
    const reasons = reasonListText(payload.reasons) || "退出规则";
    const returnPct = decimalPercentage(payload.return_pct);
    const dryRun = Boolean(orderResult.dry_run);
    const order = asRecord(asRecord(orderResult.response).order);
    const orderId = firstNonEmptyText(order.order_id);
    const structure = type === "managed_spread_exit_signal" ? "期权价差组合" : "期权持仓";
    const valueText = type === "managed_spread_exit_signal"
      ? `入场净支出 ${formatNumber(finiteNumber(payload.entry_net_debit))}，当前组合价值 ${formatNumber(finiteNumber(payload.current_net_value))}`
      : `成本价 ${formatNumber(finiteNumber(payload.cost_price))}，当前价 ${formatNumber(finiteNumber(payload.current_price))}`;
    return `${structure}触发${reasons}：${valueText}，收益率 ${returnPct}。${dryRun ? "当前为模拟模式，只生成平仓预览，没有发送真实订单。" : orderId ? `平仓订单已提交，订单号 ${orderId}。` : "系统已进入平仓执行流程。"}`;
  }

  if (type === "imported_existing_position") {
    const qty = finiteNumber(detail.contracts, detail.quantity, payload.quantity);
    const price = finiteNumber(detail.price, detail.cost_price, payload.cost_price);
    const profile = firstNonEmptyText(detail.profile, payload.profile);
    return `已有持仓已导入自动管理：${event?.symbol || firstNonEmptyText(detail.symbol)}${qty !== null ? `，数量 ${formatNumber(qty, 0)}` : ""}${price !== null ? `，导入成本 ${formatNumber(price)}` : ""}${profile ? `，采用管理方案 ${profile}` : ""}。这一步只建立托管记录，不会重复买入。`;
  }

  if (type === "unmanage_requested") {
    const previous = asRecord(detail.previous);
    const qty = finiteNumber(previous.quantity, detail.quantity);
    return `用户取消了 ${event?.symbol || firstNonEmptyText(previous.symbol) || "该持仓"} 的自动托管${qty !== null ? `，原托管数量 ${formatNumber(qty, 0)}` : ""}。系统只停止后续自动管理，不会因此向券商提交平仓订单。`;
  }

  if (type === "managed_position_exit_filled") {
    const requested = finiteNumber(detail.requested_quantity);
    const before = finiteNumber(detail.quantity_before);
    const after = finiteNumber(detail.quantity_after);
    return `托管股票退出订单已经成交${requested !== null ? `，成交数量 ${formatNumber(requested, 0)}` : ""}${before !== null && after !== null ? `，持仓由 ${formatNumber(before, 0)} 降至 ${formatNumber(after, 0)}` : ""}${detail.order_id ? `，订单号 ${String(detail.order_id)}` : ""}。`;
  }

  if (type === "closed") {
    return `该持仓的本地托管记录已关闭，来源为${firstNonEmptyText(detail.source) === "manual_ui_unmanage" ? "人工取消托管" : firstNonEmptyText(detail.source) || "持仓同步"}。此记录本身不代表新提交了一笔券商平仓订单。`;
  }

  if (type === "exit_dry_run") {
    const reasons = reasonListText(detail.reasons) || "退出条件";
    return `模拟退出触发${reasons}。${outcome || "系统只记录退出预览，没有向券商发送真实订单。"}`;
  }

  if (type === "worker_started" || type === "stock_options_swing_worker_started") {
    const dryRun = Boolean(action.dry_run);
    const pollSeconds = finiteNumber(action.poll_seconds);
    const authConfigured = action.options_auth_configured;
    return `${type === "worker_started" ? "0DTE/1DTE Worker" : "中长期期权 Worker"}已启动，当前为${dryRun ? "模拟" : "实盘"}模式${pollSeconds !== null ? `，每 ${formatNumber(pollSeconds, 0)} 秒检查一次` : ""}${typeof authConfigured === "boolean" ? `，期权交易鉴权${authConfigured ? "已配置" : "未配置"}` : ""}。这是运行状态事件，不代表已经产生交易信号。`;
  }

  if (type === "pending") {
    return `交易信号正在等待执行：${event?.symbol || "当前标的"}${detail.action ? `，方向 ${String(detail.action).toUpperCase()}` : ""}${detail.quantity ? `，数量 ${String(detail.quantity)}` : ""}。尚未确认券商成交。`;
  }

  if (type === "executed" && !knownReason) {
    const success = asRecord(detail.execution_result).success;
    const error = firstNonEmptyText(detail.error, asRecord(detail.execution_result).error);
    return `股票${firstNonEmptyText(detail.action).toLowerCase() === "sell" ? "卖出" : "买入"}信号已完成执行尝试，结果为${success === false || error ? `失败：${error || "券商未确认执行"}` : "成功"}。`;
  }

  if (knownReason && outcome) return `${knownReason} ${outcome}`;
  if (knownReason) return knownReason;
  if (outcome) return outcome;

  if (type === "watch" || type === "skip") {
    const score = finiteNumber(signal.score);
    return `策略完成了本轮筛选，但没有形成可执行订单${score !== null ? `，当前评分 ${formatNumber(score)}` : ""}${raw ? `；原因码为 ${raw}` : ""}。`;
  }

  const error = firstNonEmptyText(detail.error, action.error, orderResult.error);
  if (error) return `该事件执行失败：${error}。系统没有把它标记为已成交。`;
  return `系统记录了“${workflowEventLabels[type] || type}”事件${event?.symbol ? `，标的为 ${event.symbol}` : ""}${raw ? `，触发原因为 ${raw}` : ""}；当前记录中没有可确认的订单成交结果。`;
}

function workflowEventTitle(event: WorkflowEvent): string {
  const code = String(event.event_type || "event").trim().toLowerCase();
  const reason = workflowEventReason(event).toLowerCase();
  const { detail, payload } = workflowEventRecords(event);
  const action = firstNonEmptyText(detail.action, payload.action).toLowerCase();
  const side = firstNonEmptyText(detail.side, payload.side).toLowerCase();
  const status = firstNonEmptyText(detail.status, detail.order_status, payload.order_status).toLowerCase();
  const dryRun = Boolean(detail.dry_run ?? payload.dry_run) || firstNonEmptyText(detail.mode, payload.mode).toLowerCase() === "simulated";
  if (code === "skip_stale_trade_signal") {
    if (reason === "stale_bar_entry_signal") return "开仓信号因行情过期被取消";
    if (reason === "stale_bar_close_signal") return "平仓信号因行情过期被暂缓";
  }
  if (["order_reconciliation", "execution_ledger", "open", "close", "buy", "sell"].includes(code)) {
    const isClose = action === "close" || action === "exit" || side === "sell" || code === "close" || code === "sell";
    const phase = isClose ? "平仓" : "开仓";
    if (dryRun) return `${phase}模拟记录`;
    if (code === "order_reconciliation") return `${phase}${status.includes("filled") ? "成交" : "订单"}对账`;
    return `${phase}${status.includes("filled") || code === "open" || code === "close" ? "成交" : "交易"}记录`;
  }
  if (code === "executed") {
    const direction = firstNonEmptyText(detail.action).toLowerCase() === "sell" ? "卖出" : "买入";
    return status === "failed" || detail.error ? `股票${direction}信号执行失败` : `股票${direction}信号已执行`;
  }
  if (code === "managed_position_exit_signal" || code === "managed_spread_exit_signal") {
    const reasons = reasonListText(payload.reasons);
    return reasons ? `${code === "managed_spread_exit_signal" ? "期权价差组合" : "期权持仓"}触发${reasons}` : workflowEventLabels[code];
  }
  if (code === "watch" || code === "skip") {
    if (reason === "no_expiry_in_dte_window" || reason === "no_expiry_in_dte_range") return "未找到合适的期权到期日";
    if (reason === "below_slow_ma_threshold") return "趋势条件未满足";
    if (reason === "extended_above_fast_ma") return "价格偏离均线，暂不追高";
    if (reason.startsWith("risk_block")) return "风险限额阻止开仓";
    if (reason === "event_blackout") return "重大事件窗口暂停开仓";
    if (reason === "symbol_blacklisted") return "黑名单标的已跳过";
  }
  return workflowEventLabels[code] || "交易链路事件";
}

function workflowEventContextLabel(event: WorkflowEvent): string {
  const { detail, action, payload } = workflowEventRecords(event);
  const strategy = firstNonEmptyText(
    event.strategy_variant,
    detail.strategy_label,
    detail.strategy,
    detail.profile,
    action.strategy_variant,
    payload.strategy_variant,
    payload.structure,
  );
  if (strategy) return strategy;
  const source = String(event.source || "");
  const type = String(event.event_type || "").toLowerCase();
  if (source === "stock_options_swing_decision") return "中长期期权筛选";
  if (source === "stock_options_swing_trade") return type === "imported_existing_position" || type === "closed" ? "人工持仓管理" : "中长期期权交易";
  if (source === "auto_trader_managed_position_ledger") return "股票自动托管";
  if (source === "stock_signal_pending" || source === "stock_signal_executed") return "股票自动交易";
  if (type.includes("worker_started")) return "系统运行状态";
  if (source.includes("execution_ledger") || source === "qqq_0dte_trade") return "期权成交记录";
  return "系统事件";
}

function OperationsPage() {
  const [tradeScope, setTradeScope] = useState<"all" | "0dte" | "1dte" | "swing">("all");
  const [density, setDensity] = useState<"standard" | "compact">("standard");
  const [dismissedAlerts, setDismissedAlerts] = useState<string[]>([]);
  const [replayRunning, setReplayRunning] = useState(false);
  const [replayIndex, setReplayIndex] = useState(0);
  const [selectedEventId, setSelectedEventId] = useState<string | null>(null);
  useEffect(() => {
    try {
      const stored = JSON.parse(localStorage.getItem("mt_operations_dismissed_alerts") || "[]");
      if (Array.isArray(stored)) setDismissedAlerts(stored.filter((item): item is string => typeof item === "string"));
    } catch { /* localStorage is optional */ }
  }, []);
  useEffect(() => {
    localStorage.setItem("mt_operations_dismissed_alerts", JSON.stringify(dismissedAlerts.slice(-100)));
  }, [dismissedAlerts]);
  const { data: services, error: servicesError, mutate: refreshServices, isValidating: servicesRefreshing } = useSWR<ServicesStatus>(
    "/setup/services/status",
    () => apiGet<ServicesStatus>("/setup/services/status", { cacheTtlMs: 0, timeoutMs: 8000, retries: 0 }),
    { refreshInterval: 15000, revalidateOnFocus: true }
  );
  const { data: autoTrading, error: autoError, mutate: refreshAuto, isValidating: autoRefreshing } = useSWR<AutoTradingStatus>(
    "/auto-trading/status",
    () => apiGet<AutoTradingStatus>("/auto-trading/status", { cacheTtlMs: 0, timeoutMs: 8000, retries: 0 }),
    { refreshInterval: 15000, revalidateOnFocus: true }
  );
  const { data: collectorProcess, error: collectorProcessError, mutate: refreshCollectorProcess } = useSWR<CollectorProcessStatus>(
    "/strategy/qqq-0dte/quote-collector/process-status",
    () => apiGet<CollectorProcessStatus>("/strategy/qqq-0dte/quote-collector/process-status", { cacheTtlMs: 0, timeoutMs: 5000, retries: 0 }),
    { refreshInterval: 15000, revalidateOnFocus: true }
  );
  const { data: collector, error: collectorMetricsError, mutate: refreshCollectorMetrics } = useSWR<CollectorStatus>(
    "/strategy/qqq-0dte/quote-collector/flow-metrics",
    () => apiGet<CollectorStatus>("/strategy/qqq-0dte/quote-collector/flow-metrics", { cacheTtlMs: 0, timeoutMs: 120000, retries: 0 }),
    { refreshInterval: 60000, revalidateOnFocus: false }
  );
  const { data: trades0dte, mutate: refreshTrades0dte } = useSWR<TradeRecordsResponse>(
    "/strategy/qqq-0dte/live-worker-trade-records?limit=200",
    () => apiGet<TradeRecordsResponse>("/strategy/qqq-0dte/live-worker-trade-records?limit=200", { cacheTtlMs: 0, timeoutMs: 10000, retries: 0 }),
    { refreshInterval: 30000 }
  );
  const { data: trades1dte, mutate: refreshTrades1dte } = useSWR<TradeRecordsResponse>(
    "/strategy/qqq-1dte/live-worker-trade-records?limit=200",
    () => apiGet<TradeRecordsResponse>("/strategy/qqq-1dte/live-worker-trade-records?limit=200", { cacheTtlMs: 0, timeoutMs: 10000, retries: 0 }),
    { refreshInterval: 30000 }
  );
  const { data: tradesSwing, mutate: refreshTradesSwing } = useSWR<TradeRecordsResponse>(
    "/auto-trading/options-swing/trade-records?limit=200",
    () => apiGet<TradeRecordsResponse>("/auto-trading/options-swing/trade-records?limit=200", { cacheTtlMs: 0, timeoutMs: 10000, retries: 0 }),
    { refreshInterval: 30000 }
  );
  const { data: workflowEvents, mutate: refreshWorkflowEvents } = useSWR<WorkflowEventsResponse>(
    "/workflow/events?limit=120",
    () => apiGet<WorkflowEventsResponse>("/workflow/events?limit=120", { cacheTtlMs: 0, timeoutMs: 15000, retries: 0 }),
    { refreshInterval: 30000 }
  );
  const { data: managedPositionEvents, mutate: refreshManagedPositionEvents } = useSWR<ManagedPositionEventsResponse>(
    "/auto-trader/positions/events?limit=120",
    () => apiGet<ManagedPositionEventsResponse>("/auto-trader/positions/events?limit=120", { cacheTtlMs: 0, timeoutMs: 10000, retries: 0 }),
    { refreshInterval: 30000 }
  );

  const modules = useMemo(() => {
    const byId = new Map((autoTrading?.modules || []).map((item) => [String(item.id || ""), item]));
    const fallback: Array<{ id: string; label: string; running?: boolean; pid?: number | null; runtime?: Runtime; href: string }> = [
      { id: "options-0dte", label: "QQQ 0DTE", running: services?.qqq_0dte_live_running, pid: services?.qqq_0dte_live_pid, runtime: services?.qqq_0dte_live_runtime, href: moduleLinks["options-0dte"] },
      { id: "options-1dte", label: "QQQ 1DTE", running: services?.qqq_1dte_live_running, pid: services?.qqq_1dte_live_pid, runtime: services?.qqq_1dte_live_runtime, href: moduleLinks["options-1dte"] },
      { id: "options-swing", label: "股票期权中长线", running: services?.stock_options_swing_running, pid: services?.stock_options_swing_pid, runtime: services?.stock_options_swing_runtime, href: moduleLinks["options-swing"] },
      { id: "stocks", label: "股票自动交易", running: undefined, pid: undefined, runtime: services?.auto_trader_runtime, href: moduleLinks.stocks },
    ];
    return fallback.map((item) => ({ ...item, ...(byId.get(item.id) || {}) }));
  }, [autoTrading?.modules, services]);

  const alerts = useMemo(() => {
    const rows: Array<{ id: string; level: "danger" | "warning" | "info"; title: string; detail: string; href?: string }> = [];
    if (servicesError || autoError) rows.push({ id: "runtime-read", level: "danger", title: "运行状态读取失败", detail: "部分 Worker 状态暂时不可确认，请刷新或检查本地 Agent。", href: "/setup" });
    modules.forEach((module) => {
      const runtime = module.runtime;
      if (runtime?.state_severity === "bad") rows.push({ id: `runtime-${module.id}`, level: "danger", title: `${module.label} 运行异常`, detail: runtimeDetail(runtime), href: module.href });
    });
    if (collectorProcessError) rows.push({ id: "collector-read", level: "warning", title: collectorTimeout(collectorProcessError) ? "状态查询超时" : "期权流采集器状态不可用", detail: "暂时无法确认采集器进程状态。", href: "/operations" });
    if (collectorMetricsError) rows.push({ id: "collector-metrics", level: "warning", title: collectorTimeout(collectorMetricsError) ? "数据计算中" : "指标查询失败", detail: "期权流指标暂时未返回，稍后自动重试。", href: "/strategy-plans?section=data&instance=0dte" });
    const usage = Number(collector?.request_usage?.usage_pct);
    if (Number.isFinite(usage) && usage >= 80) rows.push({ id: "collector-quota", level: usage >= 95 ? "danger" : "warning", title: "期权流 API 配额偏高", detail: `当前使用率 ${usage.toFixed(1)}%。`, href: "/strategy-plans?section=data&instance=0dte" });
    if (!collectorProcessError && collectorProcess?.runtime?.worker_running === false) rows.push({ id: "collector-stopped", level: "info", title: "期权流采集器未运行", detail: "如果启用了 0DTE 或 1DTE 期权流过滤，请先启动采集器。", href: "/operations" });
    return rows;
  }, [autoError, collector, collectorMetricsError, collectorProcess, collectorProcessError, modules, servicesError]);
  const visibleAlerts = alerts.filter((alert) => !dismissedAlerts.includes(alert.id));

  const allTrades = useMemo(() => [
    ...(trades0dte?.items || []).map((row) => ({ ...row, module: row.module || "0dte" })),
    ...(trades1dte?.items || []).map((row) => ({ ...row, module: row.module || "1dte" })),
    ...(tradesSwing?.items || []).map((row) => ({ ...row, module: row.module || "swing" })),
  ].sort((a, b) => String(b.at || "").localeCompare(String(a.at || ""))), [trades0dte, trades1dte, tradesSwing]);
  const visibleTrades = tradeScope === "all" ? allTrades : allTrades.filter((row) => String(row.module || "").includes(tradeScope));
  const performance = useMemo(() => {
    const pnl = visibleTrades.reduce((sum, row) => sum + (Number.isFinite(Number(row.net_pnl)) ? Number(row.net_pnl) : 0), 0);
    return { total: visibleTrades.length, opens: visibleTrades.filter((row) => String(row.action || "").toLowerCase().includes("open") || String(row.action || "").includes("开仓")).length, closes: visibleTrades.filter((row) => String(row.action || "").toLowerCase().includes("close") || String(row.action || "").includes("平仓")).length, pnl };
  }, [visibleTrades]);
  const dailyPerformance = useMemo(() => {
    const byDay = new Map<string, number>();
    visibleTrades.forEach((row) => {
      const pnl = Number(row.net_pnl);
      if (!Number.isFinite(pnl)) return;
      const day = String(row.at || "").slice(0, 10) || "未知日期";
      byDay.set(day, (byDay.get(day) || 0) + pnl);
    });
    let cumulative = 0;
    return [...byDay.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([date, pnl]) => ({ date, pnl, cumulative: (cumulative += pnl) }));
  }, [visibleTrades]);
  const replayEvents = useMemo(() => {
    const base = (workflowEvents?.items || workflowEvents?.events || []).map(normalizeWorkflowEventForDisplay).filter((event) => !isReplayNoise(event));
    const known = new Set(base.map((event) => String(event.event_id || "")));
    const ledgerEvents: WorkflowEvent[] = allTrades.map((row, index) => ({
      event_id: `ledger:${row.id || `${row.at}-${index}`}`,
      run_id: row.id || null,
      occurred_at: row.at,
      node_id: String(row.action || "").toLowerCase().includes("close") || String(row.action || "").includes("平仓") ? "position-management" : "order-execution",
      event_type: row.action || "trade",
      source: `${row.module || "trade"}_execution_ledger`,
      strategy_variant: row.strategy_variant,
      symbol: row.symbol,
      reason: row.reason || row.order_status,
      detail: row as unknown as Record<string, unknown>,
    })).filter((event) => !known.has(String(event.event_id || "")) && !isReplayNoise(event));
    const managedEvents: WorkflowEvent[] = (managedPositionEvents?.events || []).map((row, index) => ({
      event_id: `managed-position:${row.at || index}:${row.event || "event"}:${row.symbol || ""}`,
      run_id: null,
      occurred_at: row.at,
      node_id: "stock-position-management",
      event_type: row.event || "managed_position_event",
      source: "auto_trader_managed_position_ledger",
      strategy_variant: row.profile || null,
      symbol: row.symbol || null,
      reason: row.event || "托管台账事件",
      detail: row as Record<string, unknown>,
    })).filter((event) => !known.has(String(event.event_id || "")) && !isReplayNoise(event));
    // 展示列表按最新事件在前；回放从当前列表首项开始，保持与列表一致。
    return [...base, ...ledgerEvents, ...managedEvents].sort((a, b) => String(b.occurred_at || "").localeCompare(String(a.occurred_at || "")));
  }, [allTrades, managedPositionEvents?.events, workflowEvents?.events, workflowEvents?.items]);
  const activeEvent = replayEvents[replayIndex] || null;
  const activeEventReason = activeEvent ? workflowEventReason(activeEvent) : "";
  const activeEventExplanation = activeEvent ? workflowReasonExplanation(activeEventReason, activeEvent) : "";
  useEffect(() => {
    if (!replayRunning || replayEvents.length < 2) return;
    const timer = window.setInterval(() => setReplayIndex((current) => current >= replayEvents.length - 1 ? 0 : current + 1), 900);
    return () => window.clearInterval(timer);
  }, [replayEvents.length, replayRunning]);
  const refreshAll = () => { void refreshServices(); void refreshAuto(); void refreshCollectorProcess(); void refreshCollectorMetrics(); void refreshTrades0dte(); void refreshTrades1dte(); void refreshTradesSwing(); void refreshWorkflowEvents(); void refreshManagedPositionEvents(); };
  const runningCount = modules.filter((item) => item.running).length;
  const greeks = Object.values(collector?.quality_by_underlying || {})[0];

  return (
    <PageShell>
      <AutoTradingTabs />
      <div className="panel border-cyan-500/25 bg-gradient-to-br from-slate-900/95 via-slate-900/95 to-cyan-950/20">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div>
            <h1 className="page-title">交易运营中心</h1>
            <p className="mt-1 max-w-3xl text-sm leading-relaxed text-slate-400">统一查看 Worker、采集器、配置生效状态和需要人工处理的风险事件。</p>
            <div className="mt-2 flex flex-wrap items-center gap-2"><StatusBadge tone="info">本地运行</StatusBadge><span className="text-[11px] text-slate-500">自动交易模块可直接使用</span></div>
          </div>
          <button type="button" className="btn-secondary inline-flex items-center gap-1.5" onClick={refreshAll} disabled={servicesRefreshing || autoRefreshing}>
            <RefreshCw size={15} className={servicesRefreshing || autoRefreshing ? "animate-spin" : ""} /> 刷新全部
          </button>
        </div>
        <div className="mt-4 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div className="metric-card border-emerald-400/25"><div className="field-label">运行模块</div><div className="mt-1 text-xl font-semibold text-emerald-200">{runningCount} / {modules.length}</div><div className="mt-1 text-[11px] text-slate-500">自动交易 Worker</div></div>
          <div className="metric-card border-amber-400/25"><div className="field-label">待处理告警</div><div className="mt-1 text-xl font-semibold text-amber-200">{visibleAlerts.length}</div><div className="mt-1 text-[11px] text-slate-500">已确认 {alerts.length - visibleAlerts.length} 条</div></div>
          <div className="metric-card border-violet-400/25"><div className="field-label">Greeks 覆盖率</div><div className="mt-1 text-xl font-semibold text-violet-200">{greeks?.greeks_coverage_pct == null ? "—" : `${Number(greeks.greeks_coverage_pct).toFixed(1)}%`}</div><div className="mt-1 text-[11px] text-slate-500">0DTE 采集质量</div></div>
          <div className="metric-card border-cyan-400/25"><div className="field-label">期权流状态</div><div className="mt-1 text-xl font-semibold text-cyan-200">{collectorProcessError ? (collectorTimeout(collectorProcessError) ? "状态查询超时" : "状态未知") : collectorProcess?.runtime?.worker_running === true ? "运行中" : collectorProcess?.runtime?.worker_running === false ? "未运行" : "状态查询中"}</div><div className="mt-1 text-[11px] text-slate-500">0DTE / 1DTE 共用采集器</div></div>
        </div>
      </div>

      <QuoteCollectorOperationsCard />

      <div className="grid grid-cols-1 gap-4 xl:grid-cols-[1.35fr_.65fr]">
        <section className="panel space-y-3">
          <div className="flex items-center justify-between gap-2"><div><h2 className="section-title">运行模块</h2><p className="mt-1 text-xs text-slate-500">状态每 15 秒刷新；进入模块查看配置、日志和交易记录。</p></div><Activity size={18} className="text-cyan-300" /></div>
          <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
            {modules.map((module) => {
              const tone = severityTone(module.runtime?.state_severity, module.running);
              return <Link key={module.id} href={module.href} className="rounded-lg border border-slate-700/80 bg-slate-950/45 p-3 transition hover:border-cyan-400/40 hover:bg-cyan-950/10"><div className="flex items-start justify-between gap-3"><div><div className="font-medium text-slate-100">{module.label}</div><div className="mt-1 text-[11px] text-slate-500">{module.pid ? `PID ${module.pid}` : "未获取 PID"}</div></div><StatusBadge tone={tone}>{runtimeLabel(module.runtime, module.running)}</StatusBadge></div><div className="mt-3 text-xs text-slate-400">{runtimeDetail(module.runtime)}</div><div className="mt-2 text-[11px] text-cyan-300">打开工作台</div></Link>;
            })}
          </div>
        </section>

        <section className="panel space-y-3">
          <div className="flex items-center justify-between"><div><h2 className="section-title">待处理事件</h2><p className="mt-1 text-xs text-slate-500">先处理红色事件，再处理黄色事件。</p></div><BellRing size={18} className="text-amber-300" /></div>
          {visibleAlerts.length ? <div className="space-y-2">{visibleAlerts.map((alert) => <div key={alert.id} className="rounded-lg border border-slate-700/80 bg-slate-950/45 p-3"><div className="flex items-start gap-2"><CircleAlert size={16} className={alert.level === "danger" ? "text-rose-300" : alert.level === "warning" ? "text-amber-300" : "text-cyan-300"} /><div className="min-w-0 flex-1"><div className="text-sm font-medium text-slate-100">{alert.title}</div><div className="mt-1 text-xs text-slate-400">{alert.detail}</div><div className="mt-2 flex items-center gap-3">{alert.href ? <Link href={alert.href} className="text-[11px] text-cyan-300 hover:underline">查看详情</Link> : null}<button type="button" className="inline-flex items-center gap-1 text-[11px] text-slate-400 hover:text-emerald-200" onClick={() => setDismissedAlerts((current) => [...current.filter((item) => item !== alert.id), alert.id])}><Check size={12} />确认并关闭</button></div></div></div></div>)}</div> : <div className="rounded-lg border border-emerald-400/25 bg-emerald-950/15 p-4 text-sm text-emerald-200"><ShieldCheck className="mr-2 inline" size={17} />当前没有待处理事件。{alerts.length ? <button type="button" className="ml-3 text-[11px] text-cyan-300 hover:underline" onClick={() => setDismissedAlerts([])}>恢复已确认告警</button> : null}</div>}
        </section>
      </div>

      <section className="panel">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <h2 className="section-title">信号回放链路</h2>
            <p className="mt-1 text-xs text-slate-500">按时间重放行情、信号、风控与订单事件，定位“为什么没有成交”。</p>
          </div>
          <div className="flex items-center gap-2">
            <StatusBadge tone={replayEvents.length ? "info" : "neutral"}>{replayEvents.length ? `${replayEvents.length} 个事件` : "暂无事件"}</StatusBadge>
            <button type="button" className="btn-secondary inline-flex items-center gap-1.5 px-3 py-1.5 text-xs" disabled={!replayEvents.length} onClick={() => { setReplayRunning((current) => !current); if (!replayRunning) setReplayIndex(0); }}>
              <Play size={13} />{replayRunning ? "暂停回放" : "开始回放"}
            </button>
            <button type="button" className="btn-secondary px-2 py-1.5" title="刷新事件" onClick={() => void refreshWorkflowEvents()}><RefreshCw size={14} /></button>
          </div>
        </div>
        {activeEvent ? (
          <div className="mt-3 grid grid-cols-1 gap-3 lg:grid-cols-[1.4fr_.6fr]">
            <div className="max-h-96 space-y-1 overflow-y-auto pr-1">
              {replayEvents.map((event, index) => (
                <button
                  type="button"
                  key={event.event_id || index}
                  onClick={() => { setReplayIndex(index); setSelectedEventId(event.event_id || null); }}
                  className={`w-full rounded-md border px-3 py-2 text-left text-xs transition ${index === replayIndex || selectedEventId === event.event_id ? "border-cyan-400/50 bg-cyan-950/25" : "border-slate-800 bg-slate-950/30 hover:border-slate-600"}`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono text-slate-400">{String(event.occurred_at || "—").replace("T", " ").slice(0, 19)}</span>
                    <span className="text-cyan-300">{workflowNodeLabels[event.node_id || ""] || event.node_id || "事件节点"}</span>
                  </div>
                  <div className="mt-1 flex min-w-0 items-center gap-2 text-slate-200">
                    <span className="shrink-0 font-medium">{workflowEventTitle(event)}</span>
                    <span className="truncate text-slate-400">{workflowEventContextLabel(event)} · {event.symbol || "—"}</span>
                  </div>
                </button>
              ))}
            </div>
            <div className="rounded-lg border border-cyan-400/20 bg-cyan-950/10 p-4">
              <div className="text-xs text-cyan-300">当前事件</div>
              <div className="mt-2 text-base font-medium text-slate-100">{workflowEventTitle(activeEvent)}</div>
              <div className="mt-1 text-xs leading-relaxed text-slate-400">
                节点：{workflowNodeLabels[activeEvent.node_id || ""] || activeEvent.node_id || "—"}
                <span className="mx-1.5 text-slate-600">·</span>
                来源：{workflowSourceLabels[activeEvent.source || ""] || activeEvent.source || "—"}
              </div>
              <div className="mt-4 border-l-2 border-cyan-400/60 pl-3">
                <div className="text-[11px] font-medium text-cyan-200">中文解读</div>
                <p className="mt-1 text-sm leading-6 text-slate-200">{activeEventExplanation}</p>
              </div>
              <div className="mt-4">
                <div className="text-[11px] text-slate-500">原始事件 / 条件</div>
                <div className="mt-1 break-words font-mono text-[11px] leading-5 text-slate-400">
                  {activeEvent.event_type || "event"}{activeEventReason ? ` · ${activeEventReason}` : ""}
                </div>
              </div>
              <details className="mt-4 border-t border-slate-800 pt-3">
                <summary className="cursor-pointer text-xs text-slate-400 hover:text-cyan-200">查看原始事件数据</summary>
                <pre className="mt-2 max-h-44 overflow-auto bg-slate-950/60 p-2 text-[10px] text-slate-500">{JSON.stringify(activeEvent.detail || {}, null, 2)}</pre>
              </details>
            </div>
          </div>
        ) : (
          <div className="mt-3 rounded-lg border border-slate-800 bg-slate-950/30 p-5 text-sm text-slate-500">后端尚未上报 workflow events；托管台账和交易记录仍可在下方查看。</div>
        )}
      </section>

      <section className="panel">
        <div className="flex flex-wrap items-center justify-between gap-2"><div><h2 className="section-title">数据与安全摘要</h2><p className="mt-1 text-xs text-slate-500">摘要来自已有运行时和采集器接口，未上报字段保持为空。</p></div><TimerReset size={18} className="text-violet-300" /></div>
        <div className="mt-3 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div className="rounded-lg border border-slate-700/80 bg-slate-950/40 p-3"><div className="text-[11px] text-slate-500">期权流最新分钟</div><div className="mt-1 font-mono text-sm text-slate-200">{collector?.store?.latest_minute_et || "—"}</div></div>
          <div className="rounded-lg border border-slate-700/80 bg-slate-950/40 p-3"><div className="text-[11px] text-slate-500">有效合约</div><div className="mt-1 font-mono text-sm text-slate-200">{greeks?.total_contracts ?? "—"}</div></div>
          <div className="rounded-lg border border-slate-700/80 bg-slate-950/40 p-3"><div className="text-[11px] text-slate-500">API 配额使用</div><div className="mt-1 font-mono text-sm text-slate-200">{collector?.request_usage?.usage_pct == null ? "—" : `${Number(collector.request_usage.usage_pct).toFixed(1)}%`}</div></div>
          <div className="rounded-lg border border-slate-700/80 bg-slate-950/40 p-3"><div className="text-[11px] text-slate-500">估算成本</div><div className="mt-1 font-mono text-sm text-slate-200">{collector?.request_usage?.estimated_cost == null ? "—" : `$${Number(collector.request_usage.estimated_cost).toFixed(2)}`}</div></div>
        </div>
      </section>

      <section className={`panel ${density === "compact" ? "text-sm" : ""}`}>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div><h2 className="section-title">交易链路与绩效</h2><p className="mt-1 text-xs text-slate-500">从 execution ledger 汇总最近记录；信号、风控和订单详情可进入对应 Worker 工作台查看。</p></div>
          <div className="flex items-center gap-2">
            <select className="input-base w-auto min-w-32 text-xs" value={tradeScope} onChange={(event) => setTradeScope(event.target.value as typeof tradeScope)}><option value="all">全部模块</option><option value="0dte">QQQ 0DTE</option><option value="1dte">QQQ 1DTE</option><option value="swing">中长线</option></select>
            <select className="input-base w-auto text-xs" value={density} onChange={(event) => setDensity(event.target.value as typeof density)}><option value="standard">标准</option><option value="compact">紧凑</option></select>
          </div>
        </div>
        <div className="mt-3 grid grid-cols-2 gap-2 md:grid-cols-4">
          <div className="metric-card border-cyan-400/25"><div className="field-label">记录数</div><div className="mt-1 text-lg font-semibold text-cyan-100">{performance.total}</div></div>
          <div className="metric-card border-emerald-400/25"><div className="field-label">开仓 / 平仓</div><div className="mt-1 text-lg font-semibold text-emerald-100">{performance.opens} / {performance.closes}</div></div>
          <div className="metric-card border-amber-400/25"><div className="field-label">已记录净盈亏</div><div className={`mt-1 text-lg font-semibold ${performance.pnl >= 0 ? "text-emerald-200" : "text-rose-200"}`}>{performance.pnl.toFixed(2)}</div></div>
          <div className="metric-card border-violet-400/25"><div className="field-label">链路状态</div><div className="mt-1 text-lg font-semibold text-violet-100">行情 → 信号 → 订单</div><div className="mt-1 text-[11px] text-slate-500">详情进入模块工作台</div></div>
        </div>
        <div className="mt-4 rounded-lg border border-slate-700/80 bg-slate-950/35 p-3"><div className="mb-2 flex items-center justify-between"><div className="text-xs font-medium text-slate-300">历史累计盈亏</div><div className="text-[11px] text-slate-500">按已记录的平仓净盈亏汇总</div></div>{dailyPerformance.length ? <div className="flex h-28 items-end gap-1 overflow-x-auto">{dailyPerformance.map((point) => { const maxAbs = Math.max(...dailyPerformance.map((item) => Math.abs(item.pnl)), 1); const height = Math.max(4, Math.round((Math.abs(point.pnl) / maxAbs) * 88)); return <div key={point.date} className="flex min-w-10 flex-col items-center justify-end gap-1"><div className={`w-7 rounded-t ${point.pnl >= 0 ? "bg-emerald-400/70" : "bg-rose-400/70"}`} style={{ height }} title={`${point.date}: ${point.pnl.toFixed(2)} · 累计 ${point.cumulative.toFixed(2)}`} /><span className="text-[9px] text-slate-500">{point.date.slice(5)}</span></div>; })}</div> : <div className="py-6 text-center text-xs text-slate-500">暂无足够的已实现盈亏数据生成曲线。</div>}</div>
        <div className="mt-3 overflow-x-auto rounded-lg border border-slate-700/80"><table className="min-w-full text-left text-xs"><thead className="bg-slate-900/80 text-slate-500"><tr><th className="px-3 py-2">时间</th><th className="px-3 py-2">模块</th><th className="px-3 py-2">动作</th><th className="px-3 py-2">策略</th><th className="px-3 py-2">合约</th><th className="px-3 py-2">成交价</th><th className="px-3 py-2">已实现盈亏</th><th className="px-3 py-2">状态 / 原因</th></tr></thead><tbody>{visibleTrades.slice(0, density === "compact" ? 8 : 12).map((row, index) => <tr key={row.id || `${row.at}-${index}`} className="border-t border-slate-800"><td className="whitespace-nowrap px-3 py-2 font-mono text-slate-400">{row.at || "—"}</td><td className="px-3 py-2 text-slate-300">{row.module}</td><td className="px-3 py-2 text-slate-200">{row.action || "—"}</td><td className="px-3 py-2 text-cyan-200">{row.strategy_variant || "—"}</td><td className="max-w-64 truncate px-3 py-2 font-mono text-slate-300" title={row.symbol}>{row.symbol || "—"}</td><td className="whitespace-nowrap px-3 py-2 font-mono text-slate-300">{row.entry_price != null || row.exit_price != null ? `${row.entry_price ?? "—"} → ${row.exit_price ?? "—"}` : row.price ?? "—"}</td><td className={`whitespace-nowrap px-3 py-2 font-mono ${Number(row.net_pnl) >= 0 ? "text-emerald-200" : "text-rose-200"}`}>{row.net_pnl == null ? "—" : Number(row.net_pnl).toFixed(2)}</td><td className="max-w-72 truncate px-3 py-2 text-slate-500">{row.pnl_status === "missing_entry" ? "缺少开仓匹配" : row.order_status || row.reason || "已记录"}</td></tr>)}{!visibleTrades.length ? <tr><td colSpan={8} className="px-3 py-5 text-slate-500">当前筛选没有交易记录，或后端尚未上报 execution ledger。</td></tr> : null}</tbody></table></div>
      </section>
    </PageShell>
  );
}

export default OperationsPage;
