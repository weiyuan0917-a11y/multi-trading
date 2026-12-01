"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import useSWR from "swr";
import { AlertTriangle, CheckCircle2, CircleHelp, Layers3, RefreshCw, Save, Settings2 } from "lucide-react";
import { localAgentGet, localAgentPost, localAgentPut } from "@/lib/local-agent-api";
import { STRATEGY_SECTIONS, filterWorkspaceOverviewRows, strategyInstanceLabels, strategyWorkspaceHref, strategyWorkflowSummary, workspaceOverviewActions, type StrategyContext, type StrategySection, type WorkspaceOverviewFilter } from "@/lib/option-strategy-workspace";
import { useOptionStrategySnapshot } from "@/lib/use-option-strategy-snapshot";
import type { PlanValidation, StrategyEvidencePolicyAudit, StrategyEvidencePolicyConfig, StrategyRecoveryStatus, StrategyWorkspaceOverview } from "@/lib/strategy-plan";

export function OptionStrategyWorkspace({ section, context, locked = false, candidate }: {
  section: StrategySection; context: StrategyContext; locked?: boolean;
  candidate?: { validation?: PlanValidation; pending?: boolean };
}) {
  const { owner, snapshot, plan, monitor, workspaceOverview, unavailable, runtimeUnavailable } = useOptionStrategySnapshot(context.instance);
  const supported = context.instance !== "stock_options_swing";
  const recovery = useSWR<StrategyRecoveryStatus>(supported ? ["strategy-workspace-recovery", owner, context.instance] : null,
    () => localAgentGet(`/agent-strategy-lab/workspace-recovery?instance=${context.instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }),
    { shouldRetryOnError: false, keepPreviousData: false, refreshInterval: 30000 });
  const evidencePolicy = useSWR<StrategyEvidencePolicyAudit>(supported ? ["strategy-workspace-evidence-policy", owner, context.instance] : null,
    () => localAgentGet(`/agent-strategy-lab/workspace-evidence-policy?instance=${context.instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }),
    { shouldRetryOnError: false, keepPreviousData: false, refreshInterval: 30000 });
  const policyConfig = useSWR<StrategyEvidencePolicyConfig>(supported ? ["strategy-workspace-evidence-policy-config", owner, context.instance] : null,
    () => localAgentGet(`/agent-strategy-lab/workspace-evidence-policy/config?instance=${context.instance}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 12000 }),
    { shouldRetryOnError: false, keepPreviousData: false, refreshInterval: 60000 });
  const [recoveryLoading, setRecoveryLoading] = useState(false);
  const [recoveryMessage, setRecoveryMessage] = useState("");
  const [overviewFilter, setOverviewFilter] = useState<WorkspaceOverviewFilter>("attention");
  const [policyMaxAge, setPolicyMaxAge] = useState("");
  const [policySaving, setPolicySaving] = useState(false);
  const [policyMessage, setPolicyMessage] = useState("");
  useEffect(() => {
    const value = policyConfig.data?.default?.max_age_days;
    if (typeof value === "number") setPolicyMaxAge(String(value));
  }, [policyConfig.data?.default?.max_age_days]);
  type LinkedRun = { run?: { run_id?: string; instance?: string; owner_id?: string; status?: string; candidates?: { candidate_id?: string; validation?: PlanValidation }[] } };
  const linked = useSWR<LinkedRun>(context.runId && context.candidateId && !candidate ? ["strategy-workspace-candidate", owner, context.instance, context.runId] : null,
    () => localAgentGet(`/agent-strategy-lab/runs/${encodeURIComponent(context.runId!)}`, { cacheTtlMs: 0, retries: 0, timeoutMs: 20000 }), { shouldRetryOnError: false, keepPreviousData: false });
  const scopedRun = linked.data?.run;
  const linkedCandidate = scopedRun?.run_id === context.runId && scopedRun?.instance === context.instance && (!scopedRun.owner_id || !owner || scopedRun.owner_id === owner) ? scopedRun.candidates?.find(item => item.candidate_id === context.candidateId) : undefined;
  const selected = candidate || (linkedCandidate ? { validation: linkedCandidate.validation, pending: scopedRun?.status === "pending_validation" && linkedCandidate.validation?.passed !== true } : undefined);
  const summary = strategyWorkflowSummary(plan, monitor, { candidate: linked.error ? undefined : selected, candidateSelected: !!context.candidateId, unavailable });
  const preventLocked = (event: React.MouseEvent) => { if (locked) event.preventDefault(); };
  const canonical = snapshot?.canonical;
  const canonicalRelease = canonical?.current_release;
  const canonicalVersion = canonical?.current_version;
  const canonicalRequest = canonical?.pending_deployment_request;
  const canonicalSession = canonical?.current_session;
  const latestMigration = snapshot?.migration_reports?.[snapshot.migration_reports.length - 1];
  const migrationUnresolved = Number(latestMigration?.summary?.unresolved ?? latestMigration?.unresolved?.length ?? 0);
  const migrationHealthy = latestMigration?.ok === true && migrationUnresolved === 0;
  const recoveryUnresolved = Number(recovery.data?.unresolved_count || 0);
  const recoveryNeedsAction = recoveryUnresolved > 0;
  const currentPolicyRelease = evidencePolicy.data?.releases?.find((row) => row.release_id === canonicalRelease?.release_id || row.legacy_release_id === canonicalRelease?.legacy_release_id);
  const policyStatus = currentPolicyRelease?.policy?.status || canonicalRelease?.evidence_policy?.status || (canonicalRelease ? "not_checked" : "none");
  const policyLabel = policyStatus === "passed" ? "已通过" : policyStatus === "failed" ? `未通过 · ${(currentPolicyRelease?.policy?.blockers || []).length} 个阻塞项` : policyStatus === "not_checked" ? "待审核" : "无发布版本";
  const workspaceRows = (workspaceOverview.data?.strategies || []) as NonNullable<StrategyWorkspaceOverview["strategies"]>;
  const visibleWorkspaceRows = filterWorkspaceOverviewRows(workspaceRows, overviewFilter);
  const overviewTodos = workspaceOverviewActions(visibleWorkspaceRows as unknown as Array<Record<string, unknown>>);
  async function runRecoveryCheck() {
    setRecoveryLoading(true);
    setRecoveryMessage("");
    try {
      await localAgentPost("/agent-strategy-lab/workspace-recovery/reconcile", { instance: context.instance }, { retries: 0, timeoutMs: 20000 });
      await recovery.mutate();
      setRecoveryMessage("恢复检查已完成");
    } catch (error) {
      setRecoveryMessage(error instanceof Error ? error.message : "恢复检查失败");
    } finally {
      setRecoveryLoading(false);
    }
  }
  async function savePolicyConfig() {
    const maxAge = Number(policyMaxAge);
    if (!Number.isInteger(maxAge) || maxAge < 1 || maxAge > 365 || !policyConfig.data) {
      setPolicyMessage("请输入 1-365 的整数");
      return;
    }
    setPolicySaving(true);
    setPolicyMessage("");
    try {
      const current = policyConfig.data;
      await localAgentPut(`/agent-strategy-lab/workspace-evidence-policy/config`, {
        instance: context.instance,
        expected_revision: current.revision ?? 0,
        policy: {
          policy_version: current.policy_version,
          default: { ...current.default, max_age_days: maxAge },
          environment_defaults: current.environment_defaults,
          overrides: current.overrides,
        },
      }, { retries: 0, timeoutMs: 20000 });
      await Promise.all([policyConfig.mutate(), evidencePolicy.mutate()]);
      setPolicyMessage("已保存，新的发布会采用该规则");
    } catch (error) {
      setPolicyMessage(error instanceof Error ? error.message : "保存失败");
    } finally {
      setPolicySaving(false);
    }
  }
  return <section className="panel strategy-center-shell space-y-5" aria-label="期权策略中心">
    <div className="strategy-center-header">
      <div className="min-w-0">
        <p className="strategy-center-kicker">策略工作台</p>
        <div className="flex flex-wrap items-end gap-x-3 gap-y-1">
          <h1 className="strategy-center-title">期权策略中心</h1>
          <span className="strategy-center-account">{strategyInstanceLabels[context.instance]}</span>
        </div>
        <p className="strategy-center-subtitle">账户：{plan?.configuration.account_id || canonicalRelease?.account_id || "待确认"}</p>
      </div>
      {supported && <Link href={strategyWorkspaceHref(summary.nextSection, context)} aria-disabled={locked} onClick={preventLocked} className="strategy-center-next">{summary.nextLabel} <span aria-hidden="true">→</span></Link>}
    </div>
    {supported && <div className="strategy-center-overview space-y-3" aria-label="跨实例策略总览">
      <div className="strategy-center-overview-head">
        <div className="strategy-center-label"><Layers3 className="h-4 w-4" aria-hidden="true" />策略总览</div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="sr-only" htmlFor="workspace-overview-filter">策略总览筛选</label>
          <select id="workspace-overview-filter" value={overviewFilter} onChange={event => setOverviewFilter(event.target.value as WorkspaceOverviewFilter)} className="rounded border border-slate-700 bg-slate-900 px-2 py-1 text-xs">
            <option value="all">全部实例</option>
            <option value="attention">需关注</option>
            <option value="running">运行中</option>
            <option value="unpublished">未发布</option>
          </select>
          <span className="strategy-center-filter-summary">{workspaceOverview.error ? "读取失败" : workspaceOverview.data ? `${workspaceOverview.data.summary?.running_current ?? 0} 个运行中 · ${workspaceOverview.data.summary?.attention ?? 0} 个需关注` : "读取中"}</span>
        </div>
      </div>
      <div className="grid gap-2 md:grid-cols-2">
        {visibleWorkspaceRows.map((row) => {
          const instance = row.instance === "1dte" ? "1dte" : "0dte";
          const status = ({ running_current: "运行中", published_pending_activation: "已发布待加载", running_previous_or_mismatch: "版本不一致", deployment_pending: "部署处理中", unpublished: "尚未发布", unavailable: "不可用" } as Record<string, string>)[row.deployment_status || ""] || "待确认";
          const needsAttention = (row.attention_reasons || []).length > 0;
          return <Link key={row.instance} href={strategyWorkspaceHref("overview", { instance })} aria-disabled={locked} onClick={preventLocked} title={locked ? "请先保存草稿再切换实例" : undefined} className="strategy-center-instance-card" aria-current={instance === context.instance ? "page" : undefined}>
            <span className="min-w-0"><span className="instance-title">{strategyInstanceLabels[instance]}</span><span className="instance-detail">{row.strategy_family || "策略族待确认"} · {row.symbol_or_universe || "标的待确认"}</span></span>
            <span className={`strategy-center-instance-status ${needsAttention ? "is-attention" : ""}`}>{needsAttention ? "需关注" : status}</span>
          </Link>;
        })}
        {!visibleWorkspaceRows.length && <span role="status" className="text-xs text-slate-500">{workspaceOverview.error ? "策略总览读取失败，请刷新后重试" : !workspaceOverview.data ? "正在读取策略总览…" : !workspaceRows.length ? "暂无可汇总的策略记录" : "没有符合当前筛选的策略"}</span>}
      </div>
      {overviewTodos.length > 0 && <div className="space-y-2" aria-label="跨实例待办">
        {overviewTodos.map((todo, index) => <Link key={`${todo.instance}-${todo.label}-${index}`} href={todo.section === "experiments" || todo.section === "release" ? `/agent-strategy-lab?${new URLSearchParams(todo.query)}` : strategyWorkspaceHref(todo.section, { instance: todo.instance })} aria-disabled={locked} onClick={preventLocked} title={locked ? "请先保存草稿再切换工作区" : undefined} className="strategy-center-todo">
          <span className="text-amber-100">{strategyInstanceLabels[todo.instance]} · {todo.label}</span>
          <span className="text-amber-200">前往处理 →</span>
        </Link>)}
      </div>}
    </div>}
    <nav className="strategy-center-tabs" aria-label="期权策略中心工作区">
      {STRATEGY_SECTIONS.map(item => {
        const disabled = locked || (!supported && (item.id === "overview" || item.id === "plan"));
        return disabled ? <span key={item.id} aria-disabled="true" className="strategy-center-tab text-slate-600" title={locked ? "请先保存草稿再切换工作区" : "该实例尚无计划视图"}>{item.label}</span> : <Link key={item.id} href={strategyWorkspaceHref(item.id, context)} aria-current={section === item.id ? "page" : undefined} className={`strategy-center-tab ${section === item.id ? "is-active" : ""}`}>{item.label}</Link>;
      })}
    </nav>
    <div className="strategy-center-meta">
      <span className="strategy-center-meta-item"><strong>研究记录</strong> · {context.runId || "未选择"}</span><span className="strategy-center-meta-item"><strong>候选</strong> · {context.candidateId || canonicalRelease?.candidate_id || "未选择"}</span><span className="strategy-center-meta-item"><strong>发布版本</strong> · {canonicalRelease?.legacy_release_id || canonicalRelease?.release_id || "尚无记录"}</span><span className="strategy-center-meta-item"><strong>StrategyVersion</strong> · {canonicalVersion?.version_id || "尚无版本"}</span><span className="strategy-center-meta-item"><strong>部署请求</strong> · {canonicalRequest?.status || "无"}</span><span className="strategy-center-meta-item"><strong>WorkerSession</strong> · {canonicalSession?.session_id || "无"}</span>
    </div>
    {supported && <div className="strategy-center-status-grid" aria-label="验证、发布与运行状态">
      <div className="strategy-center-status-card is-validation"><p className="status-label">{context.candidateId ? "当前候选验证" : "发布版本验证"}</p><p className="status-value">{summary.validation}</p></div>
      <div className="strategy-center-status-card is-deployment"><p className="status-label">发布与加载</p><p className="status-value">{summary.deployment}</p></div>
      <div className="strategy-center-status-card is-execution"><p className="status-label">实际运行</p><p className="status-value">{summary.execution}</p></div>
    </div>}
    {supported && <div className="strategy-center-health" aria-label="工作区数据健康">
      <div className="strategy-center-health-item">
        {migrationHealthy ? <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-300" aria-hidden="true" /> : <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" aria-hidden="true" />}
        <div><p className="health-label">历史数据迁移</p><p className="health-value">{latestMigration ? (migrationHealthy ? `已完成 · ${latestMigration.summary?.created ?? 0} 条新增` : `需要处理 · ${migrationUnresolved} 个未解决项`) : "尚未执行"}</p></div>
      </div>
      <div className="strategy-center-health-item">
        {recovery.error || !recovery.data ? <CircleHelp className="mt-0.5 h-4 w-4 shrink-0 text-slate-400" aria-hidden="true" /> : recoveryNeedsAction ? <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" aria-hidden="true" /> : <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-300" aria-hidden="true" />}
        <div><p className="health-label">跨文件恢复</p><p className="health-value">{recovery.error ? "检查不可用" : recovery.data ? (recoveryNeedsAction ? `${recoveryUnresolved} 个操作需要恢复` : "无待处理操作") : "检查中"}</p></div>
      </div>
      <div className="strategy-center-health-item">
        {evidencePolicy.error ? <CircleHelp className="mt-0.5 h-4 w-4 shrink-0 text-slate-400" aria-hidden="true" /> : policyStatus === "failed" ? <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" aria-hidden="true" /> : policyStatus === "passed" ? <CheckCircle2 className="mt-0.5 h-4 w-4 shrink-0 text-emerald-300" aria-hidden="true" /> : <CircleHelp className="mt-0.5 h-4 w-4 shrink-0 text-slate-400" aria-hidden="true" />}
        <div><p className="health-label">证据门禁</p><p className="health-value">{evidencePolicy.error ? "审核不可用" : policyLabel}</p></div>
      </div>
      <div className="flex flex-wrap items-center gap-2 md:justify-end">
        <button type="button" className="btn-secondary inline-flex items-center gap-1.5 text-xs" onClick={runRecoveryCheck} disabled={recoveryLoading} title="重新检查并恢复可安全补写的操作">
          <RefreshCw className={`h-3.5 w-3.5 ${recoveryLoading ? "animate-spin" : ""}`} aria-hidden="true" />
          {recoveryLoading ? "检查中" : "重新检查恢复"}
        </button>
        {recoveryMessage && <span role="status" className="text-xs text-slate-400">{recoveryMessage}</span>}
      </div>
    </div>}
    {supported && <details className="border-t border-slate-800 pt-3">
      <summary className="flex cursor-pointer list-none items-center gap-2 text-xs text-slate-300">
        <Settings2 className="h-3.5 w-3.5 text-cyan-300" aria-hidden="true" />
        证据门禁设置
        <span className="text-slate-500">{policyConfig.data?.source === "default" || !policyConfig.data?.source ? "使用系统默认" : "使用实例配置"}</span>
      </summary>
      <div className="mt-3 flex flex-wrap items-end gap-3 rounded-lg bg-slate-900/50 p-3">
        <label className="text-xs text-slate-400">默认证据最长有效期（天）
          <input className="input mt-1 block w-28" type="number" min={1} max={365} value={policyMaxAge || "30"} onChange={event => setPolicyMaxAge(event.target.value)} disabled={policyConfig.isLoading || policySaving} />
        </label>
        <button type="button" className="btn-secondary inline-flex items-center gap-1.5 text-xs" onClick={() => void savePolicyConfig()} disabled={policySaving || policyConfig.isLoading || !policyConfig.data} title="保存证据门禁默认规则">
          <Save className="h-3.5 w-3.5" aria-hidden="true" />
          {policySaving ? "保存中" : "保存门禁规则"}
        </button>
        <span role="status" className="text-xs text-slate-500">{policyMessage || (policyConfig.error ? "配置读取失败" : "发布时会把实际采用的规则写入版本记录")}</span>
      </div>
    </details>}
    {locked && <p role="status" className="text-xs text-amber-200">有未保存的参数，请先保存草稿再切换工作区。</p>}
    {unavailable && <p role="status" className="text-xs text-amber-200">统一工作区快照读取失败，历史记录不能作为当前发布或运行确认。</p>}
    {runtimeUnavailable && <p role="status" className="text-xs text-amber-200">实时运行监控暂不可用；版本关系仍来自统一快照，不能据此确认当前 Worker 健康。</p>}
    {linked.error && <p role="status" className="text-xs text-amber-200">当前候选证据读取失败，请到实验与验证重新核对。</p>}
  </section>;
}
