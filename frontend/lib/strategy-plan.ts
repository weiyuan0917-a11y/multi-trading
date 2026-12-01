export type PlanValidation = {
  passed?: boolean;
  selection_passed?: boolean;
  holdout_passed?: boolean;
  mode?: string;
  blockers?: string[];
};

export type PlanFlow = {
  symbol?: string;
  observed_at?: string;
  mode?: string;
  available?: boolean;
  source_reason?: string;
  verdict?: string;
  applied?: boolean;
  fail_open?: boolean;
  support_evidence?: string[];
  conflict_evidence?: string[];
  observed?: Record<string, unknown>;
};

export type PlanWorker = {
  instance_id: string;
  account_id?: string;
  broker_provider?: string;
  state: string;
  status?: string;
  process_alive?: boolean | null;
  observed_at?: string | number;
  age_seconds?: number | null;
  dry_run?: boolean;
  release_id?: string;
  config_hash?: string;
  version_comparison: string;
  version_current: boolean;
  safety: { manual_review_locked?: boolean; manual_review_reason?: string };
  positions: { symbol?: string; saved_at?: string; side?: string; contracts?: number; entry_strategy_variant?: string; required_symbols?: string[] }[];
  flow: PlanFlow[];
};

export type StrategyPlanOverview = {
  ok: boolean;
  owner_id: string;
  instance: "0dte" | "1dte";
  generated_at: string;
  configuration: {
    present: boolean;
    account_id?: string;
    dry_run?: boolean;
    config_hash?: string;
    parameters: Record<string, unknown>;
    release: { release_id?: string; approval_id?: string; candidate_id?: string; config_hash?: string; strategy_version_id?: string };
    modified_since_release: boolean;
  };
  approval: {
    approval_id?: string;
    approved_at?: string;
    validation: PlanValidation;
    shadow_trial?: { created_at?: string; status?: string } | null;
  };
  research: {
    run_id?: string;
    created_at?: string;
    candidates: { candidate_id: string; title?: string; validation: PlanValidation }[];
  };
  workers: PlanWorker[];
  collector: {
    state: string;
    status?: string;
    updated_at?: string;
    process_alive?: boolean | null;
    symbols_targeted?: number;
    symbols_collected?: number;
    real_bid_ask_symbols?: number;
    missing_symbols?: number;
    quote_observation_health?: Record<string, number>;
    depth_schedule?: Record<string, unknown>;
    evidence_count?: number;
    latest_evidence?: { evidence_id?: string; version_id?: string; created_at?: string; source_ref?: string };
    latest_evidence_result?: { passed?: boolean; quality_rows?: number; ready_rows?: number; degraded_rows?: number; blocked_rows?: number; latest_age_seconds?: number | null; latest_minute_et?: string | null; collection_cycle_id?: string };
    underlyings: { underlying?: string; status?: string; symbols_collected?: number; expiries?: string[] }[];
  };
  flow_settings: Record<string, unknown>;
  notes: string[];
};

export type StrategyVersionRecord = {
  version_id: string;
  plan_id?: string;
  parent_version_id?: string | null;
  config_hash?: string;
  origin?: string;
  operation?: string;
  candidate_id?: string | null;
  experiment_id?: string | null;
  created_at?: string;
  immutable?: boolean;
};

export type StrategyReleaseRecord = {
  release_id: string;
  legacy_release_id?: string | null;
  version_id?: string | null;
  plan_id?: string;
  approval_id?: string | null;
  candidate_id?: string | null;
  account_id?: string | null;
  execution_environment?: string | null;
  config_hash?: string | null;
  version_config_hash?: string | null;
  evidence_ids?: string[];
  evidence_policy?: {
    policy_version?: string;
    status?: "passed" | "failed" | "not_checked" | string;
    blockers?: string[];
    selected_evidence_count?: number;
    passed_evidence_count?: number;
    kind_counts?: Record<string, number>;
  };
  created_at?: string;
  immutable?: boolean;
};

export type StrategyDeploymentRequestRecord = {
  request_id: string;
  release_id?: string | null;
  version_id?: string | null;
  operation?: string;
  requested_at?: string;
  status?: string;
  state?: string;
  previous_release_id?: string | null;
  status_changed_at?: string;
  status_reason?: string | null;
  status_history_count?: number;
};

export type StrategyRuntimeActivationRecord = {
  activation_id: string;
  session_id?: string;
  release_id?: string;
  legacy_release_id?: string | null;
  request_id?: string | null;
  version_id?: string;
  actual_config_hash?: string | null;
  loaded_at?: string | null;
  heartbeat_at?: string | null;
  state?: string;
};

export type StrategyWorkerSessionRecord = {
  session_id: string;
  account_id?: string | null;
  broker_provider?: string | null;
  worker_target_id?: string | null;
  started_at?: string | null;
  stopped_at?: string | null;
  state?: string;
};

export type StrategyMigrationReportRecord = {
  report_id: string;
  owner_id?: string;
  instance?: string;
  mode?: "dry_run" | "commit" | string;
  summary?: Record<string, number>;
  unresolved?: unknown[];
  ok?: boolean;
  legacy_source_untouched?: boolean;
  source_snapshot?: string;
  created_at?: string;
};

export type StrategyExecutionFeedbackRecord = {
  feedback_id: string;
  event_id: string;
  event_type?: string;
  evidence_kind?: "synthetic_proxy" | "real_option_replay" | "shadow_signal" | "paper_fill" | "live_fill" | "market_data_quality" | null;
  account_id?: string | null;
  broker_provider?: string | null;
  position_id?: string | null;
  order_id?: string | null;
  fill_id?: string | null;
  version_id: string;
  release_id?: string | null;
  activation_id?: string | null;
  entry_release_id?: string | null;
  entry_activation_id?: string | null;
  management_release_id?: string | null;
  management_activation_id?: string | null;
  occurred_at?: string | null;
  metrics?: Record<string, unknown>;
};

export type StrategyOperationJournalRecord = {
  operation_id: string;
  operation?: string;
  status?: "applying" | "stage_completed" | "committed" | "recovery_required" | "recovered" | string;
  stage?: string;
  event_count?: number;
  error?: string | null;
};

export type StrategyRecoveryStatus = {
  ok?: boolean;
  owner_id?: string;
  instance?: string;
  recovered_count?: number;
  unresolved_count?: number;
  operations?: Array<{
    operation_id?: string;
    operation?: string;
    status?: string;
    missing?: string[];
  }>;
};

export type StrategyEvidencePolicyAudit = {
  ok?: boolean;
  owner_id?: string;
  instance?: string;
  max_age_days?: number;
  config_source?: string;
  config_revision?: number;
  summary?: { releases?: number; passed?: number; failed?: number; not_checked?: number };
  releases?: Array<{
    release_id?: string;
    legacy_release_id?: string | null;
    version_id?: string | null;
    frozen_status?: string;
    policy?: { status?: string; blockers?: string[]; policy_key?: string; config_source?: string; config_revision?: number };
  }>;
};

export type StrategyEvidencePolicyConfig = {
  schema?: string;
  policy_version?: string;
  source?: string;
  revision?: number;
  updated_at?: string | null;
  updated_by?: string | null;
  default?: {
    max_age_days?: number;
    minimum_evidence_count?: number;
    require_passed?: boolean;
    accepted_kinds?: string[];
    required_execution_models?: string[];
  };
  environment_defaults?: Record<string, { accepted_kinds?: string[] }>;
  overrides?: Array<{
    strategy_family?: string;
    execution_environment?: string;
    max_age_days?: number;
    minimum_evidence_count?: number;
    require_passed?: boolean;
    accepted_kinds?: string[];
    required_execution_models?: string[];
  }>;
};

export type StrategyWorkspaceOverview = {
  ok?: boolean;
  schema?: string;
  read_only?: true;
  owner_id?: string;
  generated_at?: string;
  summary?: {
    instances?: number;
    published?: number;
    running_current?: number;
    attention?: number;
    unresolved?: number;
  };
  strategies?: Array<{
    instance: "0dte" | "1dte" | string;
    plan_id?: string | null;
    strategy_family?: string | null;
    symbol_or_universe?: string | null;
    account_id?: string | null;
    execution_environment?: string | null;
    version_id?: string | null;
    release_id?: string | null;
    actual_release_id?: string | null;
    activation_id?: string | null;
    validation_status?: string;
    deployment_status?: string;
    evidence_policy_status?: string;
    unresolved_count?: number;
    attention_reasons?: string[];
    generated_at?: string;
  }>;
  errors?: Array<{ instance?: string; code?: string; detail?: string }>;
};

export type StrategyCanonicalReadModel = {
  plan_id: string;
  current_version?: StrategyVersionRecord | null;
  current_release?: StrategyReleaseRecord | null;
  current_activation?: StrategyRuntimeActivationRecord | null;
  current_session?: StrategyWorkerSessionRecord | null;
  pending_deployment_request?: StrategyDeploymentRequestRecord | null;
  evidence?: Array<Record<string, unknown>>;
  validation_status?: "unknown" | "recorded" | "passed" | "failed";
  deployment_status?: string;
  expected_release_id?: string | null;
  actual_release_id?: string | null;
  expected_config_hash?: string | null;
  actual_config_hash?: string | null;
  unresolved_count?: number;
};

export type StrategyWorkspaceSnapshot = {
  ok: boolean;
  schema: string;
  read_only: true;
  owner_id: string;
  instance: "0dte" | "1dte" | "stock_options_swing";
  generated_at: string;
  plan: { plan_id: string; current_version_id?: string | null; strategy_family?: string | null; symbol_or_universe?: string | null };
  canonical: StrategyCanonicalReadModel;
  versions: StrategyVersionRecord[];
  releases: StrategyReleaseRecord[];
  deployment_requests: StrategyDeploymentRequestRecord[];
  runtime_activations: StrategyRuntimeActivationRecord[];
  worker_sessions: StrategyWorkerSessionRecord[];
  execution_feedback: StrategyExecutionFeedbackRecord[];
  migration_reports?: StrategyMigrationReportRecord[];
  operation_journals?: StrategyOperationJournalRecord[];
  migration?: { unresolved?: unknown[]; unresolved_count?: number; read_only?: boolean };
  legacy_projection?: {
    plan_overview?: StrategyPlanOverview;
    configuration?: StrategyPlanOverview["configuration"];
    notes?: string[];
  };
};

export type RuntimeMonitorStatus = {
  ok: boolean;
  schema: string;
  generated_at: string;
  owner_id: string;
  instance: "0dte" | "1dte";
  state: string;
  state_reason?: string;
  deployment?: {
    state?: string;
    version_loaded?: boolean;
    expected_release_id?: string;
    expected_config_hash?: string;
    actual_release_id?: string;
    actual_config_hash?: string;
    request?: { status?: string };
  };
  identity: {
    release_id?: string;
    config_hash?: string;
    worker_id?: string;
    account_id?: string;
    broker_provider?: string;
    last_heartbeat?: string;
    loaded_at?: string;
    operator?: string;
  };
  health: {
    process_alive?: boolean | null;
    worker_status?: string | null;
    heartbeat?: { observed_at?: string; age_seconds?: number | null; fresh?: boolean; timeout_seconds?: number };
    market_data?: { observed_at?: string; age_seconds?: number | null; fresh?: boolean; status?: string | null };
    option_flow?: { observed_at?: string; age_seconds?: number | null; fresh?: boolean; status?: string | null };
    broker?: { healthy?: boolean; status?: string | null; error?: string | null };
    manual_lock?: boolean;
    latest_order_at?: string;
    latest_position_sync_at?: string;
  };
  position_reconciliation: {
    status: string;
    reason?: string;
    local_count?: number;
    broker_count?: number | null;
    scope_symbols?: string[];
    excluded_broker_count?: number;
    excluded_broker_symbols?: string[];
    items?: { symbol?: string; status?: string; local_quantity?: number; broker_quantity?: number }[];
  };
  risk: {
    open_entries_allowed?: boolean;
    exit_management_allowed?: boolean;
    reasons?: string[];
    all_reasons?: string[];
    override?: Record<string, unknown> | null;
  };
};

export const planStateLabel: Record<string, string> = {
  recent: "最近心跳", stale: "记录已过期", stopped: "进程已停止", unknown: "待确认",
};
export const planVersionLabel: Record<string, string> = {
  match: "记录版本一致", mismatch: "版本不一致", unknown: "缺少版本证据",
  unpublished: "尚无发布版本", other_account: "其他账户 · 不作版本比较",
};
export const flowReasonLabel: Record<string, string> = {
  unavailable: "数据不可用", not_collected: "尚未采集", db_missing: "没有数据文件", db_error: "数据读取失败",
  no_window_rows: "观察窗口没有数据", stale: "数据已过期", insufficient_contracts: "有效合约不足",
  calculation_error: "指标计算失败", disabled: "未启用", ok: "数据可用",
  premium_flow_direction: "权利金活跃方向", candidate_side_velocity: "同向成交加速",
  opposite_side_velocity: "反向成交加速", top_strike_direction: "集中行权价方向",
  greeks_delta_flow: "Delta 加权方向", greeks_gamma_flow: "Gamma 加权方向",
  one_sided_premium_flow: "活跃度偏向单侧", low_two_sided_balance: "双边失衡",
  two_sided_balance: "双边均衡", total_volume_velocity: "整体成交加速",
};
