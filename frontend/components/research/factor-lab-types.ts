export type FactorMarket = "us" | "hk" | "cn";

export type FactorFeasibilityStatus = "computable" | "degraded" | "blocked" | string;

export type FactorFieldAvailability = {
  available?: boolean;
  status?: FactorFeasibilityStatus;
  coverage?: number;
  coverage_pct?: number;
  usable_symbol_count?: number;
  requested_symbol_count?: number;
  latest_complete_date?: string;
  last_date?: string;
  first_available_date?: string;
  last_available_date?: string;
  common_calendar_rows?: number;
  reason?: string;
};

export type FactorCandidateFeasibility = {
  id?: string;
  factor_id?: string;
  display_name?: string;
  family?: string;
  source?: string;
  params?: Record<string, number | string>;
  status?: FactorFeasibilityStatus;
  reason?: string;
  required_fields?: string[];
  required_history?: number;
  required_window?: number | string;
  coverage?: number;
  coverage_pct?: number;
  usable_symbol_count?: number;
  requested_symbol_count?: number;
  usable_symbols?: string[];
  common_calendar_rows?: number;
  longest_common_history?: number;
  evaluation_fields?: string[];
  minimum_evaluation_samples?: number;
  calendar_rows?: number;
  fallback?: string | string[];
  fallback_mode?: string;
  fallback_reason?: string;
  parameter_bounds?: Record<string, { min?: number; max?: number; allowed?: Array<number | string> }>;
  static_parameter_bounds?: Record<string, { min?: number; max?: number; allowed?: Array<number | string> }>;
  theoretical_parameter_combinations?: number;
  available_parameter_combinations?: number;
};

export type FactorUnsupportedResearchRequirement = {
  category?: string;
  matched_terms?: string[];
  reason?: string;
};

export type FactorLlmGenerationPlan = {
  requested?: number;
  allowed?: boolean;
  supported_families?: string[];
  generated?: number;
  status?: string;
  token_spend?: number;
  reason?: string;
};

export type FactorFeasibility = {
  summary?: {
    computable?: number;
    degraded?: number;
    blocked?: number;
    supported_family_count?: number;
    usable_symbol_count?: number;
    requested_symbol_count?: number;
    usable_symbols?: number;
    requested_symbols?: number;
    calendar_rows?: number;
    theoretical_parameter_combinations?: number;
    available_parameter_combinations?: number;
    unavailable_parameter_combinations?: number;
    total?: number;
  };
  candidate_summary?: {
    computable?: number;
    degraded?: number;
    blocked?: number;
    total?: number;
  };
  candidate_rows?: FactorCandidateFeasibility[];
  families?: Record<string, FactorCandidateFeasibility>;
  fields?: Record<string, FactorFieldAvailability | boolean | null | undefined>;
  fundamental?: {
    mode?: "off" | "pit_us_v1" | string;
    snapshot_id?: string | null;
    status?: FactorFeasibilityStatus;
    reason?: string;
    diagnostics?: {
      status?: FactorFeasibilityStatus;
      reason?: string;
      provider?: string;
      snapshot_id?: string;
      artifact_hash?: string;
      availability_policy?: string;
      observation_count?: number;
      accepted_observation_count?: number;
      rejected_observations?: Record<string, number>;
      sources?: Record<string, number>;
    };
    metrics?: string[];
    fields?: Record<string, FactorFieldAvailability>;
  };
  symbols?: {
    requested_symbol_count?: number;
    fetched_symbol_count?: number;
    usable_symbol_count?: number;
    requested?: string[];
    fetched?: string[];
    usable?: string[];
    history?: Record<string, number>;
    fetch_errors?: Record<string, string>;
  };
  calendar?: {
    status?: FactorFeasibilityStatus;
    session_rows?: number;
    common_close_rows?: number;
    latest_complete_date?: string;
    latest_completed_date?: string;
    first_date?: string;
    last_date?: string;
    calendar_rows?: number;
    rows?: number;
    reason?: string;
  };
  label_capacity?: {
    horizon_days?: number;
    forward_label_offset_sessions?: number;
    total_labelled_dates?: number;
    segments?: Record<string, number>;
  };
  status?: FactorFeasibilityStatus;
  formula_status?: FactorFeasibilityStatus;
  as_of?: string;
  latest_complete_date?: string;
  research_requirement_status?: FactorFeasibilityStatus;
  research_requirement_reason?: string;
  allow_price_volume_proxy?: boolean;
  unsupported_research_requirements?: Array<string | FactorUnsupportedResearchRequirement>;
  llm_generation_plan?: FactorLlmGenerationPlan;
};

export type FactorFeasibilityPreflight = {
  ok: boolean;
  market: FactorMarket;
  feasibility: FactorFeasibility;
  llm_generation?: FactorLlmGenerationPlan;
};

export type FactorProposal = {
  id: string;
  family: string;
  source: "template" | "llm" | "manual" | string;
  params: Record<string, number>;
  formula: string;
  display_name?: string;
  description?: string;
  direction: -1 | 1;
  hypothesis?: string;
  model?: string;
  run_id?: string;
  feasibility?: FactorCandidateFeasibility;
};

export type FactorSegmentStats = {
  rank_ic_mean: number;
  rank_ic_std: number;
  rank_ic_ir: number;
  rank_ic_positive_ratio: number;
  quantile_spread_mean: number;
  samples: number;
  coverage: number;
};

export type FactorEvaluation = {
  proposal: FactorProposal;
  segments: {
    train: FactorSegmentStats;
    validation: FactorSegmentStats;
    test: FactorSegmentStats;
  };
  eligible: boolean;
  feasibility?: FactorCandidateFeasibility;
};

export type SelectedFactor = FactorProposal & { weight: number };

export type FactorBacktestMetrics = {
  initial_capital?: number;
  final_equity?: number;
  total_return_pct?: number;
  annual_return_pct?: number;
  annual_volatility_pct?: number;
  sharpe_ratio?: number;
  max_drawdown_pct?: number;
  trading_days?: number;
  benchmark_total_return_pct?: number;
  excess_return_pct?: number;
  total_turnover?: number;
  average_rebalance_turnover?: number;
  estimated_cost?: number;
  rebalance_count?: number;
};

export type FactorEquityPoint = {
  date: string;
  equity: number;
  benchmark_equity: number;
  daily_return: number;
};

export type ShadowTarget = {
  signal_id?: string;
  idempotency_key?: string;
  status?: string;
  action?: string;
  symbol: string;
  rank: number;
  score: number;
  target_weight: number;
  reference_price: number;
  target_notional: number;
  target_quantity: number;
};

export type FactorLabSnapshot = {
  ok: boolean;
  version: string;
  snapshot_id: string;
  artifact_hash: string;
  generated_at: string;
  market: FactorMarket;
  mode: string;
  approval: { status: string; approved: boolean; execution_allowed: boolean };
  label_policy: string;
  split: Record<string, { start?: string | null; end?: string | null; rows: number }>;
  config: Record<string, number | string | boolean | null>;
  data_manifest: {
    symbols?: string[];
    symbol_count?: number;
    first_date?: string;
    last_date?: string;
    calendar_rows?: number;
    fetch_errors?: Record<string, string>;
    fundamental?: FactorFeasibility["fundamental"];
  };
  fundamental?: FactorFeasibility["fundamental"];
  feasibility?: FactorFeasibility;
  factor_feasibility?: FactorFeasibility;
  factor_evaluations: FactorEvaluation[];
  selected_factors: SelectedFactor[];
  rejected_correlated: Array<{ factor_id: string; conflicts: Array<{ factor_id: string; correlation: number }> }>;
  source_comparison: Record<
    string,
    {
      candidates: number;
      evaluated?: number;
      blocked?: number;
      eligible: number;
      selected: number;
      validation_rank_ic_mean: number;
    }
  >;
  llm_generation: {
    requested?: number;
    provider?: string;
    model?: string;
    status?: string;
    generated?: number;
    reason?: string;
    usage?: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number };
  };
  portfolio_backtest: {
    ok: boolean;
    error?: string;
    metrics?: FactorBacktestMetrics;
    equity_curve: FactorEquityPoint[];
    rebalances: Array<Record<string, unknown>>;
  };
  shadow_plan: {
    status: string;
    reason?: string;
    data_check?: {
      version: string; status: string; as_of: string; requested_top_k: number;
      universe_count: number; scanned_count?: number; candidate_limit?: number; candidate_count?: number;
      available_count: number; missing_symbols: string[]; invalid_factor_symbols: string[];
      liquidity_excluded_symbols?: string[];
    };
    execution_allowed: boolean;
    as_of?: string;
    execution_policy?: string;
    rebalance_id?: string;
    target_positions: ShadowTarget[];
    signals: ShadowTarget[];
  };
};

export type FactorCatalog = {
  version: string;
  execution_mode: string;
  default_template_count?: number;
  families: Record<string, { params: Record<string, [number, number] | Array<number | string>>; formula: string; label?: string; description?: string }>;
};

export type FactorExperiment = {
  status: "completed" | "failed" | string;
  generated_at?: string;
  market?: string;
  snapshot_id?: string;
  artifact_hash?: string;
  candidate_count?: number;
  selected_factor_ids?: string[];
  backtest_metrics?: FactorBacktestMetrics;
  source_comparison?: FactorLabSnapshot["source_comparison"];
  llm_generation?: FactorLabSnapshot["llm_generation"];
  error?: string;
};

export type FactorRegistry = {
  version?: string;
  updated_at?: string;
  markets?: Record<
    string,
    {
      updated_at?: string;
      factors?: Record<
        string,
        {
          factor_id: string;
          status: string;
          proposal: FactorProposal;
          last_evaluation: FactorEvaluation["segments"];
          last_snapshot_id?: string;
          updated_at?: string;
        }
      >;
    }
  >;
};

export type PaperLedgerPosition = {
  symbol: string;
  quantity: number;
  average_price: number;
  market_price: number;
  market_value: number;
  unrealized_pnl: number;
};

export type PaperLedger = {
  mode: "paper" | string;
  market?: FactorMarket;
  currency?: string;
  account_id?: string;
  cash: number;
  equity: number;
  initial_capital: number;
  paper_return_pct: number;
  gross_exposure: number;
  cash_ratio: number;
  realized_pnl?: number;
  unrealized_pnl?: number;
  fees?: number;
  day_pnl?: number;
  day_return_pct?: number;
  drawdown_pct?: number;
  max_drawdown_pct?: number;
  valuation?: { as_of: string; price_source: string; quote_timestamps?: Record<string, string> };
  equity_history?: Array<{ date: string; as_of: string; equity: number; nav: number; price_source: string }>;
  positions: Record<string, PaperLedgerPosition>;
  processed_handoffs?: Record<string, { status?: string; processed_at?: string }>;
  last_handoff_id?: string | null;
  updated_at?: string;
};

export type PaperHandoff = {
  handoff_id: string;
  market: FactorMarket;
  status: string;
  mode: "paper" | string;
  execution_allowed: boolean;
  live_execution_allowed: boolean;
  dry_run_required: boolean;
  source?: { snapshot_id?: string; artifact_hash?: string; rebalance_id?: string; as_of?: string };
};
