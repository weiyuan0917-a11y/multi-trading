from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from api.schemas_backtest import BacktestKline


class AutoTraderConfigBody(BaseModel):
    enabled: Optional[bool] = None
    auto_execute: Optional[bool] = None
    pair_mode_allow_auto_execute: Optional[bool] = None
    dry_run_mode: Optional[bool] = None
    active_template: Optional[str] = None
    signal_relaxed_mode: Optional[bool] = None
    auto_prune_invalid_symbols: Optional[bool] = None
    observer_mode_enabled: Optional[bool] = None
    observer_no_signal_rounds: Optional[int] = Field(default=None, ge=1, le=50)
    auto_sell_enabled: Optional[bool] = None
    position_management: Optional[dict[str, Any]] = None
    position_management_live_confirm: Optional[str] = None
    sell_full_position: Optional[bool] = None
    sell_order_quantity: Optional[int] = Field(default=None, ge=1)
    sell_strategy_scope: Optional[Literal["original_or_risk_exit", "current_best_strategy"]] = None
    same_symbol_max_sells_per_day: Optional[int] = Field(default=None, ge=1, le=20)
    same_symbol_cooldown_minutes: Optional[int] = Field(default=None, ge=0, le=240)
    same_symbol_max_trades_per_day: Optional[int] = Field(default=None, ge=1, le=20)
    avoid_add_to_existing_position: Optional[bool] = None
    market: Optional[Literal["us", "hk", "cn"]] = None
    # Multi-market worker configuration. Keep these fields explicit so the
    # config endpoint does not silently drop them during Pydantic validation.
    enabled_markets: Optional[list[Literal["us", "hk", "cn"]]] = None
    market_configs: Optional[dict[Literal["us", "hk", "cn"], dict[str, Any]]] = None
    pair_mode: Optional[bool] = None
    pair_trading: Optional[dict[str, Any]] = None
    interval_seconds: Optional[int] = Field(default=None, ge=30, le=3600)
    top_n: Optional[int] = Field(default=None, ge=1, le=30)
    kline: Optional[BacktestKline] = None
    backtest_days: Optional[int] = Field(default=None, ge=30, le=365)
    signal_bars_days: Optional[int] = Field(default=None, ge=30, le=365)
    order_quantity: Optional[int] = Field(default=None, ge=1)
    entry_rule: Optional[Literal["strategy_cross", "breakout", "mean_reversion", "fundamental_auto"]] = None
    fundamental_auto_max_age_minutes: Optional[int] = Field(default=None, ge=0, le=10080)
    fundamental_auto_growth_threshold: Optional[float] = Field(default=None, ge=0, le=1)
    fundamental_auto_value_threshold: Optional[float] = Field(default=None, ge=0, le=1)
    fundamental_strategy_profiles: Optional[dict[str, dict[str, Any]]] = None
    breakout_lookback_bars: Optional[int] = Field(default=None, ge=5, le=240)
    breakout_volume_ratio: Optional[float] = Field(default=None, ge=0, le=10)
    mean_reversion_rsi_threshold: Optional[float] = Field(default=None, ge=1, le=80)
    mean_reversion_deviation_pct: Optional[float] = Field(default=None, ge=0, le=30)
    exit_rules: Optional[list[str]] = None
    rule_priority: Optional[list[str]] = None
    hard_stop_pct: Optional[float] = Field(default=None, ge=0.1, le=50)
    take_profit_pct: Optional[float] = Field(default=None, ge=0.1, le=200)
    time_stop_hours: Optional[int] = Field(default=None, ge=1, le=720)
    sizer: Optional[dict[str, Any]] = None
    cost_model: Optional[dict[str, Any]] = None
    max_daily_trades: Optional[int] = Field(default=None, ge=1, le=100)
    daily_loss_circuit_enabled: Optional[bool] = None
    daily_loss_limit_pct: Optional[float] = Field(default=None, ge=0, le=1)
    consecutive_loss_stop_enabled: Optional[bool] = None
    consecutive_loss_stop_count: Optional[int] = Field(default=None, ge=1, le=20)
    max_position_value: Optional[float] = Field(default=None, gt=0)
    max_total_exposure: Optional[float] = Field(default=None, ge=0, le=1)
    min_cash_ratio: Optional[float] = Field(default=None, ge=0, le=1)
    same_direction_max_new_orders_per_scan: Optional[int] = Field(default=None, ge=1, le=20)
    max_concurrent_long_positions: Optional[int] = Field(default=None, ge=1, le=200)
    ml_filter_enabled: Optional[bool] = None
    ml_model_type: Optional[Literal["logreg", "random_forest", "gbdt"]] = None
    ml_threshold: Optional[float] = Field(default=None, ge=0.5, le=0.95)
    ml_horizon_days: Optional[int] = Field(default=None, ge=1, le=30)
    ml_train_ratio: Optional[float] = Field(default=None, ge=0.5, le=0.9)
    ml_walk_forward_windows: Optional[int] = Field(default=None, ge=1, le=12)
    ml_filter_cache_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    research_allocation_enabled: Optional[bool] = None
    research_allocation_max_age_minutes: Optional[int] = Field(default=None, ge=0, le=10080)
    research_allocation_snapshot_id: Optional[str] = None
    research_allocation_notional_scale: Optional[float] = Field(default=None, ge=0.01, le=3.0)
    merge_strategy_matrix_top3: Optional[bool] = None
    merge_strategy_matrix_top3_snapshot_id: Optional[str] = None
    strategies: Optional[list[str]] = None
    strategy_params_map: Optional[dict[str, dict[str, Any]]] = None
    universe: Optional[dict[str, list[str]]] = None
    pair_pool: Optional[dict[str, dict[str, str]]] = None
    api_key: Optional[str] = None
    api_bearer_token: Optional[str] = None


class AutoTraderTemplateApplyBody(BaseModel):
    name: Literal["trend", "mean_reversion", "defensive"]


class AutoTraderImportBody(BaseModel):
    config: dict[str, Any]


class AutoTraderRollbackBody(BaseModel):
    backup_id: str


class AutoTraderConfirmBody(BaseModel):
    price: Optional[float] = Field(default=None, gt=0)
    confirmation_token: Optional[str] = None


class AutoTraderResearchRunBody(BaseModel):
    market: Optional[Literal["us", "hk", "cn"]] = None
    enabled_markets: Optional[list[Literal["us", "hk", "cn"]]] = None
    market_configs: Optional[dict[Literal["us", "hk", "cn"], dict[str, Any]]] = None
    kline: Optional[BacktestKline] = None
    top_n: Optional[int] = Field(default=None, ge=1, le=30)
    backtest_days: Optional[int] = Field(default=None, ge=90, le=365)
    symbols: Optional[list[str]] = None
    run_openbb: Optional[bool] = None
    openbb_modules: Optional[dict[str, bool]] = None
    run_tradingagents: Optional[bool] = None
    run_pair_backtest: Optional[bool] = None
    run_ml_diagnostics: Optional[bool] = None
    async_run: Optional[bool] = False


class FactorProposalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")
    family: Literal[
        "momentum", "reversal", "volatility", "volume_ratio", "price_volume_confirm",
        "volume_growth", "volume_slope", "volume_acceleration", "volume_surprise",
        "return_slope", "momentum_acceleration", "trend_efficiency", "downside_volatility",
        "volume_volatility", "volume_persistence", "price_volume_correlation",
        "price_volume_divergence", "dollar_volume_growth", "amihud_illiquidity",
        "atr", "intraday_range", "upper_shadow", "lower_shadow", "gap", "fundamental_metric",
    ]
    source: Literal["template", "llm", "manual"] = "manual"
    params: dict[str, Any] = Field(default_factory=dict)
    direction: Literal[-1, 1] = 1
    hypothesis: str = Field(default="", max_length=1000)
    model: str = Field(default="", max_length=120)
    run_id: str = Field(default="", max_length=120)


class FactorLabRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["us", "hk", "cn"] = "us"
    # Fundamental data is opt-in.  ``pit_us_v1`` refers to an immutable,
    # filing-date-aware snapshot selected by id (or the owner-local latest).
    fundamental_data_mode: Literal["off", "pit_us_v1"] = "off"
    fundamental_snapshot_id: Optional[str] = Field(default=None, max_length=120, pattern=r"^[A-Za-z0-9_.-]+$")
    symbols: list[str] = Field(default_factory=list, max_length=200)
    # Scan the configured universe before applying the research candidate cap.
    scan_symbols: int = Field(default=100, ge=3, le=200)
    max_symbols: int = Field(default=30, ge=3, le=60)
    lookback_days: int = Field(default=730, ge=120, le=3650)
    horizon_days: int = Field(default=5, ge=1, le=20)
    rebalance_days: int = Field(default=5, ge=1, le=21)
    top_k: int = Field(default=10, ge=1, le=50)
    initial_capital: float = Field(default=100000.0, gt=0)
    cost_bps: float = Field(default=8.0, ge=0, le=500)
    include_default_factors: bool = True
    proposals: list[FactorProposalBody] = Field(default_factory=list, max_length=100)
    llm_generate_count: int = Field(default=0, ge=0, le=20)
    llm_context: str = Field(default="", max_length=4000)
    # A request mentioning fundamentals/news/intraday data is blocked by
    # default.  This explicit opt-in only permits an honestly labelled
    # daily-price-volume proxy; it does not make the missing data available.
    allow_price_volume_proxy: bool = False
    max_factors: int = Field(default=4, ge=1, le=12)
    min_ic_periods: int = Field(default=10, ge=3, le=252)
    min_mean_ic: float = Field(default=0.0, ge=-1.0, le=1.0)
    correlation_limit: float = Field(default=0.85, ge=0.1, le=1.0)
    train_ratio: float = Field(default=0.6, ge=0.4, le=0.8)
    validation_ratio: float = Field(default=0.2, ge=0.1, le=0.3)


class FactorLabFundamentalRefreshBody(BaseModel):
    """Explicit, owner-scoped refresh request for the PIT Factor Lab store.

    Refresh is deliberately a separate action from preflight/run so a normal
    experiment never performs a network fetch or silently changes its data
    snapshot.
    """

    model_config = ConfigDict(extra="forbid")

    market: Literal["us", "hk", "cn"] = "us"
    symbols: list[str] = Field(default_factory=list, max_length=200)
    scan_symbols: int = Field(default=100, ge=3, le=200)


class FactorLabIndexRefreshBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["us", "hk", "cn"] = "us"
    symbols: list[str] = Field(default_factory=list, max_length=10)
    lookback_days: int = Field(default=730, ge=120, le=3650)


class FactorLabPaperHandoffBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["us", "hk", "cn"]
    snapshot_id: str = Field(min_length=1, max_length=120)
    artifact_hash: str = Field(min_length=64, max_length=64, pattern=r"^[a-fA-F0-9]{64}$")
    confirmation: Literal["PUBLISH_PAPER_ONLY"]
    max_snapshot_age_days: int = Field(default=7, ge=1, le=30)
    min_test_days: int = Field(default=40, ge=20, le=1000)
    min_sharpe_ratio: float = Field(default=0.0, ge=-10.0, le=10.0)
    max_drawdown_pct: float = Field(default=30.0, ge=0.0, le=100.0)


class FactorLabPaperConsumeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["us", "hk", "cn"]
    prices: dict[str, float] = Field(default_factory=dict)
    lot_sizes: dict[str, int] = Field(default_factory=dict)
    price_source: Literal["provided_open", "handoff_reference"] = "handoff_reference"
    initial_capital: float = Field(default=100000.0, gt=0)
    commission_bps: float = Field(default=5.0, ge=0, le=500)
    slippage_bps: float = Field(default=5.0, ge=0, le=500)
    max_total_exposure: float = Field(default=1.0, ge=0, le=1)
    min_cash_ratio: float = Field(default=0.0, ge=0, le=1)


class FactorLabPaperWorkerRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    market: Literal["us", "hk", "cn"] = "us"
    force: bool = False
    price_source: Literal["provided_open", "handoff_reference", "broker_quote"] = "broker_quote"
    prices: dict[str, float] = Field(default_factory=dict)
    lot_sizes: dict[str, int] = Field(default_factory=dict)
    max_quote_age_seconds: int = Field(default=120, ge=1, le=600)
    max_handoff_age_days: int = Field(default=7, ge=1, le=30)
    interval_seconds: int = Field(default=60, ge=10, le=3600)
    initial_capital: float = Field(default=100000.0, gt=0)
    commission_bps: float = Field(default=5.0, ge=0, le=500)
    slippage_bps: float = Field(default=5.0, ge=0, le=500)
    max_total_exposure: float = Field(default=1.0, ge=0, le=1)
    min_cash_ratio: float = Field(default=0.0, ge=0, le=1)


class AutoTraderFundamentalScoresRefreshBody(BaseModel):
    market: Optional[Literal["us", "hk", "cn"]] = None
    symbols: Optional[list[str]] = None
    force_refresh: Optional[bool] = False
    max_symbols: Optional[int] = Field(default=None, ge=1, le=10)


class AutoTraderStrategyMatrixRunBody(BaseModel):
    market: Optional[Literal["us", "hk", "cn"]] = None
    kline: Optional[BacktestKline] = None
    backtest_days: Optional[int] = Field(default=None, ge=60, le=365)
    top_n: Optional[int] = Field(default=None, ge=1, le=30)
    max_strategies: Optional[int] = Field(default=None, ge=1, le=20)
    max_drawdown_limit_pct: Optional[float] = Field(default=None, ge=1, le=80)
    min_symbols_used: Optional[int] = Field(default=None, ge=1, le=30)
    matrix_overrides: Optional[dict[str, Any]] = None
    async_run: Optional[bool] = True


class AutoTraderMlMatrixRunBody(BaseModel):
    market: Optional[Literal["us", "hk", "cn"]] = None
    kline: Optional[BacktestKline] = None
    top_n: Optional[int] = Field(default=None, ge=1, le=30)
    signal_bars_days: Optional[int] = Field(default=None, ge=120, le=365)
    matrix_overrides: Optional[dict[str, Any]] = None
    constraints: Optional[dict[str, Any]] = None
    ranking_weights: Optional[dict[str, Any]] = None
    async_run: Optional[bool] = True


class AutoTraderMlMatrixApplyBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    variant: Literal["auto", "balanced", "high_precision", "high_coverage", "best_score"] = "auto"
    enable_ml_filter: bool = True
    snapshot_id: Optional[str] = None


class SizerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["fixed", "risk_percent", "volatility"]
    quantity: Optional[int] = Field(default=None, ge=1)
    risk_pct: Optional[float] = Field(default=None, ge=0, le=1)
    target_vol_pct: Optional[float] = Field(default=None, ge=0, le=1)


class CostModelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commission_bps: Optional[float] = Field(default=None, ge=0, le=500)
    slippage_bps: Optional[float] = Field(default=None, ge=0, le=500)


class AutoTraderImportConfigBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: Optional[bool] = None
    auto_execute: Optional[bool] = None
    pair_mode_allow_auto_execute: Optional[bool] = None
    dry_run_mode: Optional[bool] = None
    signal_relaxed_mode: Optional[bool] = None
    auto_prune_invalid_symbols: Optional[bool] = None
    observer_mode_enabled: Optional[bool] = None
    observer_no_signal_rounds: Optional[int] = Field(default=None, ge=1, le=50)
    auto_sell_enabled: Optional[bool] = None
    position_management: Optional[dict[str, Any]] = None
    position_management_live_confirm: Optional[str] = None
    sell_full_position: Optional[bool] = None
    sell_order_quantity: Optional[int] = Field(default=None, ge=1)
    sell_strategy_scope: Optional[Literal["original_or_risk_exit", "current_best_strategy"]] = None
    same_symbol_max_sells_per_day: Optional[int] = Field(default=None, ge=1, le=20)
    same_symbol_cooldown_minutes: Optional[int] = Field(default=None, ge=0, le=240)
    same_symbol_max_trades_per_day: Optional[int] = Field(default=None, ge=1, le=20)
    avoid_add_to_existing_position: Optional[bool] = None
    market: Optional[Literal["us", "hk", "cn"]] = None
    active_template: Optional[str] = None
    pair_mode: Optional[bool] = None
    pair_trading: Optional[dict[str, Any]] = None
    interval_seconds: Optional[int] = Field(default=None, ge=30, le=3600)
    top_n: Optional[int] = Field(default=None, ge=1, le=30)
    kline: Optional[BacktestKline] = None
    backtest_days: Optional[int] = Field(default=None, ge=30, le=365)
    signal_bars_days: Optional[int] = Field(default=None, ge=30, le=365)
    order_quantity: Optional[int] = Field(default=None, ge=1)
    entry_rule: Optional[Literal["strategy_cross", "breakout", "mean_reversion", "fundamental_auto"]] = None
    fundamental_auto_max_age_minutes: Optional[int] = Field(default=None, ge=0, le=10080)
    fundamental_auto_growth_threshold: Optional[float] = Field(default=None, ge=0, le=1)
    fundamental_auto_value_threshold: Optional[float] = Field(default=None, ge=0, le=1)
    fundamental_strategy_profiles: Optional[dict[str, dict[str, Any]]] = None
    breakout_lookback_bars: Optional[int] = Field(default=None, ge=5, le=240)
    breakout_volume_ratio: Optional[float] = Field(default=None, ge=0, le=10)
    mean_reversion_rsi_threshold: Optional[float] = Field(default=None, ge=1, le=80)
    mean_reversion_deviation_pct: Optional[float] = Field(default=None, ge=0, le=30)
    exit_rules: Optional[list[str]] = None
    rule_priority: Optional[list[str]] = None
    hard_stop_pct: Optional[float] = Field(default=None, ge=0.1, le=50)
    take_profit_pct: Optional[float] = Field(default=None, ge=0.1, le=200)
    time_stop_hours: Optional[int] = Field(default=None, ge=1, le=720)
    sizer: Optional[SizerBody] = None
    cost_model: Optional[CostModelBody] = None
    max_daily_trades: Optional[int] = Field(default=None, ge=1, le=100)
    daily_loss_circuit_enabled: Optional[bool] = None
    daily_loss_limit_pct: Optional[float] = Field(default=None, ge=0, le=1)
    consecutive_loss_stop_enabled: Optional[bool] = None
    consecutive_loss_stop_count: Optional[int] = Field(default=None, ge=1, le=20)
    max_position_value: Optional[float] = Field(default=None, gt=0)
    max_total_exposure: Optional[float] = Field(default=None, ge=0, le=1)
    min_cash_ratio: Optional[float] = Field(default=None, ge=0, le=1)
    same_direction_max_new_orders_per_scan: Optional[int] = Field(default=None, ge=1, le=20)
    max_concurrent_long_positions: Optional[int] = Field(default=None, ge=1, le=200)
    ml_filter_enabled: Optional[bool] = None
    ml_model_type: Optional[Literal["logreg", "random_forest", "gbdt"]] = None
    ml_threshold: Optional[float] = Field(default=None, ge=0.5, le=0.95)
    ml_horizon_days: Optional[int] = Field(default=None, ge=1, le=30)
    ml_train_ratio: Optional[float] = Field(default=None, ge=0.5, le=0.9)
    ml_walk_forward_windows: Optional[int] = Field(default=None, ge=1, le=12)
    ml_filter_cache_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    research_allocation_enabled: Optional[bool] = None
    research_allocation_max_age_minutes: Optional[int] = Field(default=None, ge=0, le=10080)
    research_allocation_snapshot_id: Optional[str] = None
    research_allocation_notional_scale: Optional[float] = Field(default=None, ge=0.01, le=3.0)
    merge_strategy_matrix_top3: Optional[bool] = None
    merge_strategy_matrix_top3_snapshot_id: Optional[str] = None
    strategies: Optional[list[str]] = None
    strategy_params_map: Optional[dict[str, dict[str, Any]]] = None
    universe: Optional[dict[str, list[str]]] = None
    pair_pool: Optional[dict[str, dict[str, str]]] = None
    api_key: Optional[str] = None
    api_bearer_token: Optional[str] = None

