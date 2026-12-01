import type { PlanValidation, RuntimeMonitorStatus, StrategyPlanOverview } from "./strategy-plan";

export type StrategyInstance = "0dte" | "1dte" | "stock_options_swing";
export type ExperimentView = "validation" | "matrix" | "replay" | "diagnostics";
export type StrategyLabView = ExperimentView | "approvals" | "journal";
export type StrategySection = "overview" | "plan" | "data" | "experiments" | "release" | "review";
export type StrategyContext = { instance: StrategyInstance; runId?: string; candidateId?: string; experimentView?: ExperimentView };
export type WorkspaceOverviewFilter = "all" | "attention" | "running" | "unpublished";

export const STRATEGY_SECTIONS: { id: StrategySection; label: string }[] = [
  { id: "overview", label: "总览" }, { id: "plan", label: "计划与参数" },
  { id: "data", label: "数据与证据" },
  { id: "experiments", label: "实验与验证" }, { id: "release", label: "发布与运行" },
  { id: "review", label: "复盘与迭代" },
];
export const strategyInstanceLabels: Record<StrategyInstance, string> = {
  "0dte": "QQQ 0DTE", "1dte": "股票期权日内（1DTE）", stock_options_swing: "股票期权中长线",
};
const experimentViews = ["validation", "matrix", "replay", "diagnostics"] as const;
export function readStrategyContext(params: { get: (key: string) => string | null }): StrategyContext {
  const instance = params.get("instance");
  const view = params.get("experiment_view") || params.get("view");
  const runId = params.get("run_id") || undefined;
  return {
    instance: instance === "1dte" || instance === "stock_options_swing" ? instance : "0dte",
    runId, candidateId: runId ? params.get("candidate_id") || undefined : undefined,
    experimentView: experimentViews.includes(view as ExperimentView) ? view as ExperimentView : "validation",
  };
}
export function sectionForLabView(view: StrategyLabView): StrategySection {
  return view === "approvals" ? "release" : view === "journal" ? "review" : "experiments";
}
export function readLabView(params: { get: (key: string) => string | null }): StrategyLabView {
  const view = params.get("view");
  return view === "approvals" || view === "journal" || experimentViews.includes(view as ExperimentView) ? view as StrategyLabView : "validation";
}
export function strategyWorkspaceHref(section: StrategySection, context: StrategyContext): string {
  const params = new URLSearchParams({ instance: context.instance });
  if (context.runId) {
    params.set("run_id", context.runId);
    if (context.candidateId) params.set("candidate_id", context.candidateId);
  }
  const view = context.experimentView || "validation";
  if (section === "overview" || section === "plan" || section === "data") {
    params.set("section", section);
    params.set("experiment_view", view);
    return `/strategy-plans?${params}`;
  }
  params.set("view", section === "release" ? "approvals" : section === "review" ? "journal" : view);
  params.set("experiment_view", view);
  return `/agent-strategy-lab?${params}`;
}
export function switchStrategyInstance(context: StrategyContext, instance: StrategyInstance): StrategyContext {
  return instance === context.instance ? context : { instance, experimentView: context.experimentView };
}

export function selectionForCompletedRun(run: { run_id?: string; candidates?: { candidate_id?: string }[] }, previous: { runId?: string; candidateId?: string }) {
  const runId = run.run_id || "";
  const candidates = run.candidates || [];
  const candidateId = previous.runId === runId && candidates.some(item => item.candidate_id === previous.candidateId)
    ? previous.candidateId || "" : candidates[0]?.candidate_id || "";
  return { runId, candidateId };
}

export function validationLabel(value?: PlanValidation, pending = false): string {
  if (pending) return "待验证";
  if (value?.passed === true) return "验证通过";
  if (value?.passed === false) return "验证未通过";
  return "尚无验证记录";
}
export function runtimeStateLabel(value?: RuntimeMonitorStatus): string {
  if (!value) return "运行待确认";
  if (value.risk?.all_reasons?.includes("rollback_pending_worker_confirmation") || value.risk?.reasons?.includes("rollback_pending_worker_confirmation")) return "回滚待 Worker 确认";
  if (value.state === "rolled_back" && value.state_reason?.includes("已请求")) return "回滚状态待确认";
  return ({ draft: "尚未发布", validated: "尚未发布", approved: "待加载", pending_load: "待加载", loaded: "已加载，运行待确认", running: "运行中", paused: "已暂停", rolled_back: "已回滚" } as Record<string, string>)[value.state] || "运行待确认";
}

export function strategyWorkflowSummary(plan?: StrategyPlanOverview, monitor?: RuntimeMonitorStatus, options: { candidate?: { validation?: PlanValidation; pending?: boolean }; candidateSelected?: boolean; unavailable?: boolean; now?: number } = {}) {
  const now = options.now ?? Date.now();
  const generated = monitor ? Date.parse(monitor.generated_at) : NaN;
  const monitorFresh = !options.unavailable && monitor?.ok === true && Number.isFinite(generated) && now - generated <= 90000 && now - generated >= -5000;
  const runtime = monitorFresh ? monitor : undefined;
  const release = plan?.configuration.release;
  const published = !!release?.release_id;
  // identity identifies the expected release; only deployment reports the actual Worker version.
  const matching = published && runtime?.deployment?.version_loaded === true && runtime.deployment.actual_release_id === release.release_id && !!release.config_hash && runtime.deployment.actual_config_hash === release.config_hash;
  const rollbackPending = runtimeStateLabel(runtime).includes("回滚") && runtimeStateLabel(runtime) !== "已回滚";
  const validation = options.candidateSelected ? validationLabel(options.candidate?.validation, options.candidate?.pending) : validationLabel(plan?.approval.validation);
  const deployment = options.unavailable || !plan ? "发布待确认" : rollbackPending ? "回滚待确认" : !published ? "尚未发布" : plan.configuration.modified_since_release ? "配置偏离发布版本" : matching ? "Worker 已加载发布版本" : "已发布，加载待确认";
  const running = runtime?.health.process_alive === true && runtime?.health.heartbeat?.fresh === true;
  const actualDiffers = !!runtime?.deployment?.actual_release_id && (runtime.deployment.actual_release_id !== release?.release_id || (!!runtime.deployment.actual_config_hash && runtime.deployment.actual_config_hash !== release?.config_hash));
  const execution = !runtime ? "运行待确认" : rollbackPending ? runtimeStateLabel(runtime) : runtime.health.heartbeat?.fresh === false ? "心跳已过期" : running && published && !matching ? actualDiffers ? "旧版本运行中" : "运行版本待确认" : runtime.state === "running" && !running ? "运行待确认" : runtimeStateLabel(runtime);
  const nextSection: StrategySection = options.unavailable || !plan ? "overview" : options.candidateSelected && options.candidate?.validation?.passed !== true ? "experiments" : !plan.configuration.present ? "plan" : !published || !matching || execution !== "运行中" ? "release" : "review";
  const nextLabel = nextSection === "overview" ? "刷新并核对记录" : nextSection === "plan" ? "完善计划参数" : nextSection === "experiments" ? "查看候选验证" : nextSection === "release" ? "核对发布与运行" : "查看复盘证据";
  return { validation, deployment, execution, nextSection, nextLabel, monitorFresh };
}

export type WorkspaceOverviewTodoReason = "unresolved" | "deployment" | "validation" | "evidence_policy" | "unavailable";
export type WorkspaceOverviewTodo = {
  instance: "0dte" | "1dte";
  section: "overview" | "plan" | "experiments" | "release" | "review";
  label: string;
  reasons: WorkspaceOverviewTodoReason[];
  query: Record<string, string>;
};

export function workspaceOverviewActions(rows: Array<Record<string, unknown>>): WorkspaceOverviewTodo[] {
  const todos: WorkspaceOverviewTodo[] = [];
  for (const row of rows) {
    if (!row || typeof row !== "object") continue;
    const instance = row.instance === "1dte" ? "1dte" : "0dte";
    const attention = Array.isArray(row.attention_reasons) ? row.attention_reasons.map(item => String(item)) : [];
    const unresolved = Number(row.unresolved_count || 0);
    if (attention.includes("workspace_snapshot_unavailable")) {
      todos.push({ instance, section: "overview", label: "检查读取失败原因", reasons: ["unavailable"], query: { instance } });
      continue;
    }
    if (unresolved > 0 || attention.some(item => item.startsWith("unresolved:"))) {
      todos.push({ instance, section: "overview", label: `处理 ${unresolved || 1} 个未解决记录`, reasons: ["unresolved"], query: { instance } });
    }
    if (attention.includes("validation_failed")) {
      todos.push({ instance, section: "experiments", label: "重新核对验证", reasons: ["validation"], query: { instance, view: "validation" } });
    }
    if (attention.includes("evidence_policy_failed")) {
      todos.push({ instance, section: "release", label: "核对证据门禁", reasons: ["evidence_policy"], query: { instance, view: "approvals" } });
    }
    if (attention.includes("running_previous_or_mismatch") || attention.includes("deployment_pending")) {
      todos.push({ instance, section: "release", label: "核对受控加载", reasons: ["deployment"], query: { instance, view: "approvals" } });
    }
  }
  return todos;
}

export function filterWorkspaceOverviewRows<T extends { release_id?: string | null; deployment_status?: string; attention_reasons?: string[] }>(rows: T[], filter: WorkspaceOverviewFilter): T[] {
  return rows.filter(row => filter === "all"
    || (filter === "attention" && (row.attention_reasons || []).length > 0)
    || (filter === "running" && row.deployment_status === "running_current")
    || (filter === "unpublished" && !row.release_id));
}
