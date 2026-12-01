"use client";

import { useState } from "react";
import { StatusBadge } from "@/components/ui/status-badge";
import { localAgentGet, localAgentPost } from "@/lib/local-agent-api";
import { useOptionStrategySnapshot } from "@/lib/use-option-strategy-snapshot";
import { runtimeStateLabel, strategyWorkflowSummary } from "@/lib/option-strategy-workspace";
import type { RuntimeMonitorStatus } from "@/lib/strategy-plan";

function dateText(value: unknown): string {
  if (!value) return "未记录";
  const date = new Date(typeof value === "number" ? value * 1000 : String(value));
  return Number.isNaN(date.getTime()) ? "时间待确认" : date.toLocaleString("zh-CN", { hour12: false });
}

const monitorRiskLabels: Record<string, string> = {
  worker_heartbeat_timeout: "Worker 心跳超时", config_version_mismatch: "配置版本不一致",
  position_unreadable: "券商持仓无法读取", position_ownership_unconfirmable: "持仓归属无法确认",
  position_quantity_mismatch: "持仓数量不一致", position_contract_mismatch: "持仓合约不一致",
  runtime_monitor_unreadable: "运行监控记录损坏", runtime_monitor_unavailable: "尚未取得运行监控证据", runtime_monitor_stale: "运行监控数据过期",
  worker_runtime_error: "Worker 最近一次运行异常", rollback_pending_worker_confirmation: "回滚等待 Worker 确认",
  published_release_missing_from_config: "当前 Worker 配置缺少已审批发布版本",
  market_data_stale: "行情数据过期", option_flow_stale: "期权流数据过期",
  broker_connection_abnormal: "券商连接异常", manual_review_locked: "人工复核锁定",
  daily_trade_limit_reached: "达到每日交易次数限制", daily_loss_limit_reached: "达到每日亏损限制",
  manual_kill_switch: "人工紧急开关", manual_entry_lock: "手动暂停开仓",
  paper_account_not_declared: "未明确标记为模拟账号",
};

function RuntimeMonitorPanel({
  value,
  onRefreshBroker,
  onAction,
  actionBusy,
}: {
  value?: RuntimeMonitorStatus;
  onRefreshBroker: () => void;
  onAction: (action: "lock_entries" | "unlock_entries" | "kill_switch" | "clear_kill_switch" | "declare_paper_account" | "undeclare_paper_account" | "enable_paper_test_entries" | "disable_paper_test_entries") => void;
  actionBusy: boolean;
}) {
  if (!value) return <section className="panel space-y-4" aria-labelledby="runtime-monitor">
    <h2 id="runtime-monitor" className="section-title">运行监控与风险闭环</h2>
    <p className="text-sm text-slate-400">尚未取得有效的运行监控记录，请点击“刷新运行监控”重试。</p>
    <div className="rounded-lg border border-cyan-400/20 bg-cyan-400/5 p-3">
      <p className="text-sm font-medium text-cyan-100">模拟账号测试开仓</p>
      <p className="mt-2 text-xs text-slate-400">开关状态待确认，运行监控恢复后才能操作。</p>
    </div>
  </section>;
  const reasons = value.risk?.reasons || [];
  const paperTest = value.risk?.override?.paper_test as { enabled?: boolean; paper_account_declared?: boolean; bypassed_reasons?: string[] } | undefined;
  const reconciliation = value.position_reconciliation || { status: "not_checked" };
  const stateTone = value.state === "running" ? "info" : value.state === "paused" || reasons.length ? "warning" : "neutral";
  const positionLabel: Record<string, string> = { confirmed: "已确认", quantity_mismatch: "数量不一致", contract_mismatch: "合约不一致", unreadable: "无法读取", ownership_unconfirmable: "归属待确认", not_checked: "尚未核对" };
  return <section className="panel space-y-4" aria-labelledby="runtime-monitor">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h2 id="runtime-monitor" className="section-title">运行监控与风险闭环</h2><p className="mt-1 text-xs text-slate-500">统一核对版本、心跳、行情、期权流和持仓归属；风险闸门只阻止新开仓，平仓管理保持可用。</p></div>
      <StatusBadge tone={stateTone}>{runtimeStateLabel(value)}</StatusBadge>
    </div>
    <p className="text-xs text-slate-400">{value.state_reason || "状态原因未记录"} · 监控刷新 {dateText(value.generated_at)}</p>
    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <div className="rounded-lg border border-slate-700/70 p-3"><p className="text-xs text-slate-500">Worker 心跳</p><p className="mt-2 text-sm">{value.health?.heartbeat?.fresh ? "正常" : "待确认"}</p><p className="mt-1 text-xs text-slate-500">{value.health?.heartbeat?.age_seconds == null ? "未记录" : `${value.health.heartbeat.age_seconds} 秒前`}</p></div>
      <div className="rounded-lg border border-slate-700/70 p-3"><p className="text-xs text-slate-500">行情 / 期权流</p><p className="mt-2 text-sm">{value.health?.market_data?.fresh === false || value.health?.option_flow?.fresh === false ? "有过期项" : value.health?.market_data?.fresh === true && value.health?.option_flow?.fresh === true ? "最近记录有效" : "可用性待确认"}</p><p className="mt-1 text-xs text-slate-500">Worker 记录：{value.health?.process_alive === true ? "进程存活" : value.health?.process_alive === false ? "进程已停止" : "未核实"}</p></div>
      <div className="rounded-lg border border-slate-700/70 p-3"><p className="text-xs text-slate-500">版本绑定</p><p className="mt-2 break-all font-mono text-xs">{value.deployment?.actual_release_id || "尚未确认"}</p><p className="mt-1 text-xs text-slate-500">Worker：{value.identity?.worker_id || "未记录"}</p></div>
      <div className="rounded-lg border border-slate-700/70 p-3"><p className="text-xs text-slate-500">开仓权限</p><p className={value.risk?.open_entries_allowed ? "mt-2 text-sm text-emerald-300" : "mt-2 text-sm text-rose-300"}>{value.risk?.open_entries_allowed === true ? "允许新开仓" : value.risk?.open_entries_allowed === false ? "已阻止新开仓" : "权限待确认"}</p><p className="mt-1 text-xs text-slate-500">平仓：{value.risk?.exit_management_allowed ? "保持可用" : "待确认"}</p></div>
    </div>
    <div className="rounded-lg border border-slate-700/70 p-3"><div className="flex flex-wrap items-center justify-between gap-2"><div><p className="text-sm font-medium">券商持仓只读核对</p><p className="mt-1 text-xs text-slate-500">{positionLabel[reconciliation.status] || reconciliation.status} · 本地 {reconciliation.local_count ?? "—"} · 券商 {reconciliation.broker_count ?? "—"}</p></div><button className="btn-secondary text-xs" onClick={onRefreshBroker} disabled={actionBusy}>刷新并核对</button></div>{reconciliation.scope_symbols?.length ? <p className="mt-2 text-xs text-slate-500">本 Worker 核对范围：{reconciliation.scope_symbols.join("、")}</p> : null}{reconciliation.excluded_broker_symbols?.length ? <p className="mt-2 text-xs text-sky-200">范围外持仓已排除（由其他标的或 Worker 管理）：{reconciliation.excluded_broker_symbols.join("、")}</p> : null}{reconciliation.reason && <p className="mt-2 text-xs text-amber-200">{reconciliation.reason}</p>}{reconciliation.items?.length ? <div className="mt-3 grid gap-2 sm:grid-cols-2">{reconciliation.items.slice(0, 8).map(item => <p key={item.symbol} className="text-xs text-slate-400">{item.symbol || "合约未记录"} · {positionLabel[item.status || ""] || item.status} · {item.local_quantity ?? "—"} / {item.broker_quantity ?? "—"}</p>)}</div> : null}</div>
    {reasons.length > 0 && <div className="rounded-lg border border-amber-400/30 bg-amber-400/10 p-3"><p className="text-sm font-medium text-amber-100">当前风险拦截</p><p className="mt-2 text-xs text-amber-200">{reasons.map(reason => monitorRiskLabels[reason] || reason).join("；")}</p></div>}
    <div className="rounded-lg border border-cyan-400/20 bg-cyan-400/5 p-3"><div className="flex flex-wrap items-center justify-between gap-2"><div><p className="text-sm font-medium text-cyan-100">模拟账号测试开仓</p><p className="mt-1 text-xs text-slate-400">仅旁路版本/验证证据门槛；心跳、持仓、券商连接和交易风控仍会拦截。</p></div>{paperTest?.enabled ? <StatusBadge tone="info">已启用</StatusBadge> : paperTest?.paper_account_declared ? <StatusBadge tone="info">模拟账号已标记</StatusBadge> : <StatusBadge tone="neutral">未标记</StatusBadge>}</div><p className="mt-2 text-xs text-slate-500">{paperTest?.paper_account_declared ? "当前 Worker 配置已标记为券商模拟账号。" : "尚未标记。请确认当前连接的是券商模拟账号后，点击下方按钮。"}</p><div className="mt-3 flex flex-wrap gap-2">{!paperTest?.paper_account_declared && <button className="btn-secondary text-xs" onClick={() => onAction("declare_paper_account")} disabled={actionBusy}>标记当前账号为模拟账号</button>}{paperTest?.paper_account_declared && !paperTest?.enabled && <button className="btn-secondary text-xs" onClick={() => onAction("enable_paper_test_entries")} disabled={actionBusy}>启用模拟测试开仓</button>}{paperTest?.enabled && <button className="btn-secondary text-xs" onClick={() => onAction("disable_paper_test_entries")} disabled={actionBusy}>关闭模拟测试开仓</button>}{paperTest?.paper_account_declared && !paperTest?.enabled && <button className="btn-secondary text-xs" onClick={() => onAction("undeclare_paper_account")} disabled={actionBusy}>取消模拟账号标记</button>}</div></div>
    <div className="flex flex-wrap gap-2"><button className="btn-secondary text-xs" onClick={() => onAction("lock_entries")} disabled={actionBusy}>暂停开仓</button><button className="btn-secondary text-xs" onClick={() => onAction("unlock_entries")} disabled={actionBusy}>解除手动暂停</button><button className="btn-secondary text-xs" onClick={() => onAction("kill_switch")} disabled={actionBusy}>紧急停止开仓</button><button className="btn-secondary text-xs" onClick={() => onAction("clear_kill_switch")} disabled={actionBusy}>解除紧急停止</button></div>
  </section>;
}

export function StrategyRuntimeMonitor({ instance }: { instance: "0dte" | "1dte" }) {
  const { plan, monitor, runtime, overview, unavailable, runtimeUnavailable } = useOptionStrategySnapshot(instance);
  const mutateMonitor = runtime.mutate;
  const monitorEndpoint = `/agent-strategy-lab/runtime-monitor?instance=${instance}`;
  const [monitorActionBusy, setMonitorActionBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const fresh = strategyWorkflowSummary(plan, monitor, { unavailable: unavailable || runtimeUnavailable }).monitorFresh;
  async function refreshMonitor() {
    setMonitorActionBusy(true);
    setActionError("");
    try {
      await Promise.all([
        mutateMonitor(localAgentGet<RuntimeMonitorStatus>(monitorEndpoint, { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }), { revalidate: false }),
        overview.mutate(),
      ]);
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : "运行监控读取失败，请重试。");
    } finally { setMonitorActionBusy(false); }
  }
  async function refreshBrokerReconciliation() {
    setMonitorActionBusy(true);
    setActionError("");
    try {
      await mutateMonitor(localAgentGet<RuntimeMonitorStatus>(`${monitorEndpoint}&reconcile=true`, { cacheTtlMs: 0, retries: 0, timeoutMs: 20000 }));
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : "持仓核对失败，请重试。");
    } finally { setMonitorActionBusy(false); }
  }

  async function changeMonitorAction(action: "lock_entries" | "unlock_entries" | "kill_switch" | "clear_kill_switch" | "declare_paper_account" | "undeclare_paper_account" | "enable_paper_test_entries" | "disable_paper_test_entries") {
    if (action === "declare_paper_account" && !window.confirm("请确认当前 Worker 连接的是券商模拟账号。确认后会在当前 Worker 配置中记录 paper_account=true。继续？")) return;
    if (action === "undeclare_paper_account" && !window.confirm("确认取消当前账号的模拟标记？正在使用的模拟测试开仓开关会一并关闭。")) return;
    if (action === "enable_paper_test_entries" && !window.confirm("请确认当前 Worker 连接的是券商模拟账号。此开关不会关闭心跳、持仓和账户风控，但会允许在缺少验证版本时测试开仓。继续？")) return;
    setMonitorActionBusy(true);
    setActionError("");
    try {
      const confirmation = action === "declare_paper_account" ? "PAPER_ACCOUNT" : action === "undeclare_paper_account" ? "REMOVE_PAPER_ACCOUNT" : undefined;
      await localAgentPost("/agent-strategy-lab/runtime-monitor/action", { instance, action, confirmation, reason: action === "enable_paper_test_entries" ? "operator_confirmed_paper_account_test" : undefined });
      await mutateMonitor();
      await overview.mutate();
    } catch (exc) {
      setActionError(exc instanceof Error ? exc.message : "运行操作失败，请重试。");
    } finally {
      setMonitorActionBusy(false);
    }
  }

  return <div className="space-y-3">
    <div className="flex justify-end"><button type="button" className="btn-secondary text-xs" onClick={() => void refreshMonitor()} disabled={monitorActionBusy || runtime.isValidating}>{monitorActionBusy || runtime.isValidating ? "正在刷新监控…" : "刷新运行监控"}</button></div>
    {(actionError || runtime.error) && <p role="alert" className="rounded-lg border border-amber-400/30 p-3 text-sm text-amber-200">{actionError || "运行监控读取失败，请点击“刷新运行监控”重试。"}</p>}
    {!fresh && monitor && <p role="status" className="text-xs text-amber-200">监控证据已过期或读取失败，刷新后才能操作。</p>}
    <RuntimeMonitorPanel value={fresh ? monitor : undefined} onRefreshBroker={() => void refreshBrokerReconciliation()} onAction={action => void changeMonitorAction(action)} actionBusy={monitorActionBusy || !fresh} />
  </div>;
}
