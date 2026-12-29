export type Decision = 'LONG' | 'SHORT' | 'WAIT';
export type SignalStatus = 'active' | 'target_reached' | 'stopped_out' | 'invalidated' | 'expired';

export interface PositionSizingView {
  account_equity: number;
  risk_percent: number;
  risk_amount: number;
  leverage: number;
  entry_price: number;
  stop_loss: number;
  stop_distance: number;
  stop_distance_percent: number;
  cost_per_unit: number;
  position_size: number;
  notional_exposure: number;
  required_margin: number;
  available_margin: number;
  free_margin_after: number;
  gross_loss_at_stop: number;
  estimated_loss_at_stop: number;
  estimated_fees: number;
  estimated_slippage: number;
  estimated_spread: number;
  estimated_total_costs: number;
  estimated_gross_profit_tp1: number;
  estimated_gross_profit_tp2: number;
  estimated_gross_profit_tp3: number | null;
  estimated_profit_tp1: number;
  estimated_profit_tp2: number;
  estimated_profit_tp3: number | null;
  liquidation_price: number;
  liquidation_move_percent: number;
  stop_inside_safe_liquidation_buffer: boolean;
  liquidation_warning: string | null;
  suitable: boolean;
  suitability_reason: string | null;
}

export interface RiskTargetView {
  label: string;
  price: number;
  reward_risk: number | null;
  net_reward_risk: number | null;
  source: string;
}

export interface RiskProfile {
  version: string;
  disclaimer: string;
  cost_model: Record<string, unknown>;
  account_defaults: {
    account_equity: number;
    risk_percent: number;
    risk_amount: number;
    leverage_options: number[];
  };
  stop: {
    price: number;
    distance_percent: number;
    atr_multiple: number | null;
    source: string;
    explanation: string;
    never_hidden: boolean;
  };
  targets: RiskTargetView[];
  net_reward_risk: number | null;
  round_trip_cost_percent: number;
  position_sizing: Record<string, PositionSizingView>;
  suitable_leverages: string[];
  market_context: {
    regime?: string | null;
    volatility_regime?: string | null;
    atr_percent?: number | null;
    efficiency_ratio?: number | null;
    low_volatility_quality?: boolean;
    low_volatility_threshold?: number;
    notes?: string[];
    multi_timeframe_alignment?: string | null;
    multi_timeframe_summary?: string | null;
    volume_available?: boolean | null;
    relative_volume?: number | null;
  };
  portfolio_limits: {
    max_open_positions?: number;
    max_same_direction_positions?: number;
    max_positions_per_symbol?: number;
    max_correlated_positions?: number;
    max_aggregate_risk_percent?: number;
    [key: string]: unknown;
  };
  warnings: string[];
  direction: string;
  entry_reference_price: number;
}

// Mirrors app.signals.models.SignalRecord. Nullable plan values are valid for WAIT records.
export interface SignalRecord {
  signal_id: string;
  instrument_id: string;
  symbol: string;
  market_type: 'crypto' | 'forex';
  direction: Decision;
  strategy_name: string;
  strategy_version?: string | null;
  strategy_commit?: string | null;
  generated_at: string;
  created_at: string;
  expires_at: string;
  status: SignalStatus;
  status_updated_at: string;
  provider: string;
  data_sources: Record<string, string>;
  timeframe: string;
  data_as_of: Record<string, string>;
  data_age_seconds: Record<string, number>;
  indicators: Record<string, unknown>;
  reasons: string[];
  invalidation_conditions: string[];
  entry_low: number | null;
  entry_high: number | null;
  stop_loss: number | null;
  target1: number | null;
  target2: number | null;
  risk_per_unit: number | null;
  reward_risk: number | null;
  target2_reward_risk: number | null;
  target3?: number | null;
  target3_reward_risk?: number | null;
  stop_explanation?: string | null;
  market_regime?: string | null;
  risk_profile?: RiskProfile | null;
}

// Mirrors app.signals.models.LifecycleEvent. `occurred_at` is the market time;
// `detected_at` is when the backend observed it (null for pre-migration rows).
export interface LifecycleEvent {
  event_id: string;
  signal_id: string;
  event_type: string;
  occurred_at: string;
  detected_at: string | null;
  candle_key: string | null;
  details: Record<string, unknown>;
}

// Mirrors the live-quote check stored before an actionable signal is published.
export interface SignalPublication {
  provider: string;
  quote_price: number | null;
  quote_timestamp: string | null;
  quote_received_at: string | null;
  quote_age_seconds: number | null;
  entry_status: 'within_zone' | 'above_zone' | 'below_zone' | 'quote_unavailable' | 'quote_stale' | 'entry_invalidated';
  actionable: boolean;
  reason: string | null;
  checked_at: string;
}

export interface SignalDetail {
  signal: SignalRecord;
  events: LifecycleEvent[];
  publication: SignalPublication | null;
  excursion?: Record<string, unknown> | null;
  excursion_bars?: Array<Record<string, unknown>>;
  paper_observation?: Record<string, unknown> | null;
}

export interface ForwardExcursionAnalytics {
  signals_with_observations: number;
  signals_with_any_state: number;
  closed_with_excursion_outcome: number;
  average_mfe_r: number | null;
  average_mae_r: number | null;
  average_time_to_mfe_hours: number | null;
  average_time_to_mae_hours: number | null;
  stopped_with_excursion: number;
  stopped_meaningful_favorable_count: number;
  stopped_meaningful_favorable_pct: number | null;
  stopped_approached_tp1_count: number;
  stopped_approached_tp1_pct: number | null;
  meaningful_favorable_threshold_r: number;
  approach_fraction: number;
  target1_touched: number;
  target2_touched: number;
  target3_touched: number;
  target1_approached: number;
  target2_approached: number;
  target3_approached: number;
  post_stop_target_touched: number;
  ambiguous_signals: number;
  signals_with_gaps: number;
  gap_count: number;
  gross_expectancy_r: number | null;
  net_expectancy_r: number | null;
  expectancy_sample_size: number;
  cost_model_note: string;
}

export interface ForwardPaperAnalytics {
  execution_mode: 'paper_simulated';
  execution_source: string;
  exchange_execution: false;
  entry_fill_model: string;
  total_observations: number;
  observing_unfilled: number;
  open: number;
  unresolved: number;
  closed_target: number;
  closed_stop: number;
  expired_unfilled: number;
  closed_unfilled: number;
  status_counts: Record<string, number>;
  closed_observations: number;
  gross_expectancy_r: number | null;
  net_expectancy_r: number | null;
  expectancy_sample_size: number;
  average_cost_r: number | null;
  average_fees_r: number | null;
  average_slippage_r: number | null;
  average_spread_r: number | null;
  funding_r: null;
  funding_note: string;
  cost_source: string;
  ambiguous_observations: number;
}

export interface MarketGenerationBreakdown {
  total_signals: number;
  generated_long: number;
  generated_short: number;
  status_counts: Record<string, number>;
  active_unresolved: number;
  target_reached: number;
  stopped_out: number;
  expired: number;
  invalidated: number;
  excursion: {
    signals_with_observations: number;
    average_mfe_r: number | null;
    average_mae_r: number | null;
    target1_touched: number;
    target2_touched: number;
    target3_touched: number;
    gross_expectancy_r: number | null;
    net_expectancy_r: number | null;
    expectancy_sample_size: number;
  };
  sample_quality: { minimum_reliable_sample: number; sample_size: number; reliable: boolean };
}

export interface ForwardAnalytics {
  source: string;
  total_observed_signals: number;
  active_unresolved: number;
  target_reached: number;
  stopped_out: number;
  expired: number;
  invalidated: number;
  expired_or_invalidated: number;
  lifecycle_status_counts: Record<string, number>;
  observation_period: { first_signal_at: string | null; last_observation_at: string | null };
  strategy_versions: Record<string, number>;
  strategy_commits: Record<string, number>;
  excursion: ForwardExcursionAnalytics;
  paper: ForwardPaperAnalytics;
  by_market?: Record<'spot' | 'spot_crypto' | 'spot_forex' | 'perpetual', MarketGenerationBreakdown>;
  sample_quality: { minimum_reliable_sample: number; sample_size: number; reliable: boolean; note: string };
}

export interface LegacySignalAnalytics {
  signal_id: string;
  symbol: string;
  direction: Decision;
  status: SignalStatus;
  strategy_name: string;
  mfe_r: number | null;
  mae_r: number | null;
  close_reason: string | null;
  tracking_started_at: string | null;
  tracking_start_price: number | null;
  legacy_reason: string;
}

export interface LegacyAnalytics extends ForwardAnalytics {
  cohort: 'legacy_unversioned';
  label: string;
  note: string;
  signals: LegacySignalAnalytics[];
}

export interface HistoricalBacktestBaseline {
  source: string;
  label: string;
  note: string;
  period: { first_signal: string; last_signal: string };
  symbols: number;
  signals: number;
  closed_trades: number;
  target_reached: number;
  stopped_out: number;
  stop_out_rate: number;
  win_rate: number;
  gross_expectancy_r: number;
  net_expectancy_r: number;
  cost_r: number;
  mfe_mean_r: number;
  mae_mean_r: number;
  cost_model: string;
  execution_model: string;
}

export interface SignalAnalyticsResponse {
  forward: ForwardAnalytics;
  legacy_unversioned: LegacyAnalytics;
  historical_backtest: HistoricalBacktestBaseline;
}

export interface Page<T> {
  items: T[];
  limit: number;
  offset: number;
  total: number;
}

// Mirrors app.models.instruments.Instrument. `current_price` is discovery metadata;
// only `data_status` and its timestamps describe whether it is indicative or fresh.
export interface Instrument {
  instrument_id: string;
  asset_class: 'crypto' | 'forex' | 'metals' | 'commodities';
  name: string;
  symbol: string;
  rank: number | null;
  market_cap: number | null;
  current_price: number | null;
  volume_24h: number | null;
  change_24h_percent: number | null;
  image_url: string | null;
  base: string | null;
  quote: string | null;
  provider: string;
  provider_symbol: string | null;
  availability: string;
  availability_reason: string | null;
  market_data_available: boolean;
  data_status: string;
  last_reference_refresh: string | null;
  freshness_at: string | null;
}

export type MarketSnapshotStatus = 'fresh' | 'stale' | 'unavailable' | 'unsupported' | 'ambiguous';

export interface MarketSnapshot {
  instrument_id: string;
  exchange_symbol: string | null;
  last_price: number | null;
  price_change_24h: number | null;
  price_change_percent_24h: number | null;
  high_24h: number | null;
  low_24h: number | null;
  base_volume_24h: number | null;
  quote_volume_24h: number | null;
  provider_timestamp: string | null;
  fetched_at: string | null;
  status: MarketSnapshotStatus;
  freshness_seconds: number | null;
  reason: string | null;
}

// Mirrors SignalRepository.market_status() after computed freshness fields are added.
export interface MarketStatusItem {
  source: string;
  symbol: string;
  market_type: 'crypto' | 'forex';
  timeframe: string;
  availability: string;
  as_of: string | null;
  received_at: string | null;
  reason: string | null;
  updated_at: string;
  freshness_seconds: number | null;
  received_age_seconds: number | null;
}

// Mirrors NewsRepository.provider_status() and /news/status startup fallback.
export interface NewsAssetMatch { instrument_id: string; symbol: string; matched_phrase: string; evidence: string; rule_confidence: number; }
export interface NewsEvent {
  news_id: string; provider: string; attribution: string; title: string; original_url: string;
  publisher_domain: string; source_published_at: string | null; timestamp_provenance: string;
  gdelt_seen_at: string; collected_at: string; source_language: string | null; source_country: string | null;
  category: string; importance: string; market_risk: string; rationale: string; rule_confidence: number;
  freshness_status: 'fresh' | 'stale'; evidence_status: string; event_group_id: string | null; assets: NewsAssetMatch[];
}

export interface NewsStatus {
  provider: string;
  enabled: boolean;
  availability: 'available' | 'degraded' | 'unavailable' | 'disabled' | string;
  last_attempt_at: string | null;
  last_success_at: string | null;
  cached_item_count: number;
  result_age_seconds: number | null;
  last_error_type: string | null;
  next_request_at: string | null;
  is_stale: boolean;
  stale_after_seconds: number;
}

// Mirrors app.data.crypto_universe.UniverseSnapshot.movers().
export interface MarketMover {
  symbol: string;
  wire_symbol: string;
  name: string;
  rank: number | null;
  price: number | null;
  change_24h_percent: number | null;
  market_cap: number | null;
  asset_class: 'crypto' | 'metals';
  image_url: string | null;
}

export interface MarketMovers {
  as_of: string | null;
  universe_size: number;
  supported_count: number;
  stale: boolean;
  error: string | null;
  note: string;
  gainers: MarketMover[];
  losers: MarketMover[];
}

export interface SignalScanStatus {
  started_at: string;
  completed_at: string;
  universe_size: number;
  discovered?: number;
  crypto_targets: number;
  forex_targets: number;
  universe_supported: number;
  universe_stale: boolean;
  discovery_error: string | null;
  attempted: number;
  successfully_scanned: number;
  generated: number;
  skipped: number;
  failed: number;
  market_closed: number;
  budget_denied: number;
  quote_unavailable?: number;
  entry_invalidated?: number;
  cooldown: number;
  failed_symbols: string[];
  skipped_symbols: string[];
  rejected?: number;
  assets_scanned?: number;
  actionable?: number;
  rejected_candidates?: number;
  unavailable_assets?: number;
  discovery_skipped?: number;
  condition_stats?: Record<string, ScanConditionStat>;
}

export interface ScanConditionStat {
  label: string;
  passed: number;
  failed: number;
  not_evaluated: number;
}

// Mirrors GET /signals/diagnostics. WAIT evaluations stay aggregate-only.
export interface SignalScanDiagnostics {
  scan: SignalScanStatus | null;
  stored_wait_evaluations: number;
  rejected_rows?: number;
  rejection_reasons?: Array<{ reason: string; count: number }>;
}

export type ScannerAssetClass = 'crypto' | 'forex' | 'metals';

// One instrument from the most recent scan cycle. A row is an evaluation,
// never a published signal.
export interface ScannerItem {
  symbol: string;
  market_type: string;
  asset_class: string;
  status: string;
  direction: string | null;
  failed_condition: string | null;
  reason: string | null;
}

export interface ScannerCoverageBucket {
  instruments: number;
  actionable: number;
  rejected: number;
  not_published: number;
  unavailable: number;
}

// Mirrors GET /scanner.
// Mirrors GET /market/collection (derived scheduler candle metrics, not signals).
export interface MarketCollectionItem {
  market_type: string;
  symbol: string;
  asset_class: string;
  instrument_id: string | null;
  provider: string;
  price: number | null;
  change_24h_percent: number | null;
  volume_24h: number | null;
  volatility_percent: number | null;
  liquidity_usd: number | null;
  candles_as_of: string | null;
  data_age_seconds: number | null;
  status: string;
  reason: string | null;
  updated_at: string;
  freshness_seconds: number | null;
}

export interface MarketCollectionClassCoverage {
  instruments: number;
  collected: number;
  partial: number;
  unavailable: number;
  stale: number;
  failed: number;
}

export interface MarketCollectionCycle {
  cycle_id: string;
  started_at: string;
  completed_at: string;
  attempted: number;
  collected: number;
  unavailable: number;
  failed: number;
  skipped: number;
  crypto_collected: number;
  forex_collected: number;
  metals_collected: number;
  universe_discovered: number;
  universe_supported: number;
  error_type: string | null;
}

export interface MarketCollectionCategoryHealth extends MarketCollectionClassCoverage {
  status: string;
  optional: boolean;
  affected: boolean;
  last_error: string | null;
}

export interface MarketCollectionResponse {
  checked_at: string;
  status: 'available' | 'stale' | 'degraded' | 'unavailable' | 'empty' | string;
  is_stale: boolean;
  data_age_seconds: number | null;
  last_error_type: string | null;
  last_error_message?: string | null;
  categories?: Record<string, MarketCollectionCategoryHealth>;
  affected_categories?: string[];
  status_detail?: string | null;
  coverage: {
    instruments: number;
    historical_instruments?: number;
    as_of: string;
    classes: Record<string, MarketCollectionClassCoverage>;
  };
  latest_cycle: MarketCollectionCycle | null;
  items: MarketCollectionItem[];
  note: string;
}

export interface ScannerResponse {
  checked_at: string;
  scan: SignalScanStatus | null;
  scan_completed_at: string | null;
  scheduler_configured: boolean;
  coverage: Record<string, ScannerCoverageBucket>;
  items: ScannerItem[];
  truncated: boolean;
  note: string;
}

export interface PredictionRefreshHealth {
  checked_at?: string | null;
  updated?: number;
  skipped?: number;
  failed?: number;
  total?: number;
  last_error_type?: string | null;
  error?: string | null;
  [key: string]: unknown;
}

export interface PredictionJobHealth {
  enabled: boolean;
  availability: string;
  mode: string;
  refresh_interval_seconds: number | null;
  scheduler: Record<string, unknown> | null;
  stored: number;
  horizon_stored: number;
  last_refresh: PredictionRefreshHealth | null;
  last_horizon_refresh: PredictionRefreshHealth | null;
  last_horizon_evaluation: Record<string, unknown> | null;
  calibration_available: boolean;
  calibration_generated_at: string | null;
}

export interface MarketCollectionJobHealth {
  mode: string;
  status: string;
  last_success_at: string | null;
  last_attempt_at: string | null;
  result_age_seconds: number | null;
  collected_count: number;
  partial_count: number;
  stale_count: number;
  failed_count: number;
  unavailable_count: number;
  historical_count?: number;
  universe_discovered: number;
  universe_supported: number;
  stale_after_seconds: number;
  is_stale: boolean;
  last_error_type: string | null;
  last_error_message?: string | null;
  categories?: Record<string, MarketCollectionCategoryHealth>;
  affected_categories?: string[];
  status_detail?: string | null;
  enabled: boolean;
  running: boolean;
  availability: string;
  recorded_count?: number;
}

export interface OperationalHealth {
  checked_at: string;
  backend: { status: string };
  databases: Record<string, string>;
  jobs: {
    signals: { enabled: boolean; running: boolean; availability: string; last_attempt_at: string | null; last_success_at: string | null; last_completed_at: string | null; last_signal_generation_at: string | null; last_error_type: string | null; cycle_count: number; failed_instrument_count: number; notification_failure_count: number; last_cycle: Record<string, string | number> | null; last_scan?: SignalScanStatus | null; last_perp_scan?: Record<string, unknown> | null; last_universe?: Record<string, unknown> | null };
    news: { enabled: boolean; running: boolean; scheduler_status: string; availability: string; last_success_at: string | null; result_age_seconds: number | null; is_stale: boolean; last_error_type: string | null };
    whales: { enabled: boolean; running: boolean; availability: string; last_error_type: string | null; exchanges: WhaleHealth[]; hyperliquid_stream_status?: string; hyperliquid_stream_last_connected_at?: string | null };
    market_snapshots: { mode: string; status: string; last_success_at: string | null; last_attempt_at: string | null; result_age_seconds: number | null; cached_symbol_count: number; symbols_with_last_error: number };
    predictions: PredictionJobHealth;
    market_collection: MarketCollectionJobHealth;
  };
  market_data: { source_status_counts: Record<string, number> };
}

export interface AuthUser {
  user_id: string;
  username: string;
  role: 'admin' | 'viewer';
  active: boolean;
  created_at: string;
}

export interface AuthSession {
  user: AuthUser | null;
  csrf_token: string | null;
  expires_at?: string | null;
}

export interface AuditEntry {
  audit_id: string;
  occurred_at: string;
  event: string;
  actor: string | null;
  target: string | null;
  address: string | null;
  detail: string | null;
}

export type WhaleExchange = 'hyperliquid' | 'lighter';
export type WhaleEventKind = 'trade' | 'position_increase' | 'position_reduction' | 'liquidation';
export interface WhaleEvent {
  event_id: string; exchange: WhaleExchange; event_kind: WhaleEventKind; wallet: string | null;
  instrument: string; direction: 'long' | 'short' | 'buy' | 'sell' | null; executed_size: number | null;
  position_size: number | null; position_change: number | null; price: number | null; notional_usd: number | null;
  occurred_at: string; observed_at: string; source: string; source_reference: string | null;
  quality: string; alert: boolean; alert_reason: string | null; repeat_count: number;
  details: Record<string, string | number | boolean | null>;
}
export interface WhalePosition {
  exchange: WhaleExchange; wallet: string; instrument: string; direction: 'long' | 'short'; size: number;
  entry_price: number | null; mark_price: number | null; notional_usd: number | null;
  leverage: number | null; estimated_margin_usd: number | null; observed_at: string;
  source: string; verified: true;
  size_tier?: string | null; tier?: string | null; significance_tier?: string | null;
}
export interface WhaleWallet {
  wallet_id: string; exchange: WhaleExchange; address: string; label: string | null; active: boolean;
  first_seen_at: string; last_seen_at: string;
}
export interface WhaleHealth {
  exchange: WhaleExchange; enabled: boolean; availability: string; last_attempt_at: string | null;
  last_success_at: string | null; last_event_at: string | null; event_count: number; tracked_wallet_count: number;
  public_trade_stream_status?: string; public_trade_stream_last_connected_at?: string | null; public_trade_stream_error_type?: string | null;
  last_error_type: string | null; coverage_note: string; is_stale: boolean; stale_after_seconds: number;
}

export interface WhaleTradeSummary {
  exchange: string; instrument: string; bucket_start: string; trade_count: number;
  notional_usd: number; max_notional_usd: number; updated_at: string;
}

export interface WhaleStorageStatus {
  database_bytes: number; wal_bytes: number; shared_memory_bytes: number; total_bytes: number;
  archive_bytes: number; archive_files: number; event_count: number; oldest_event_at: string | null;
  newest_event_at: string | null; summary_buckets: number; oldest_summary_at: string | null;
  retention_days: number; max_database_mb: number; over_cap: boolean; bytes_per_event: number | null;
}

export interface WhaleStorage {
  status: WhaleStorageStatus;
  cleanup_plan: { retention_days: number; cutoff: string; events_eligible: number; summaries_eligible: number;
    newest_event_at: string | null; archive_dir: string; delete_performed: boolean };
  retention: { days: number; auto_prune: boolean; min_trade_usd: number; archive_dir: string; note: string };
}

// Mirrors the Stage 7F-P2 unified quote engine (app/models/quote.py).
export type QuoteStatus = 'live' | 'stale' | 'unavailable';

export interface Quote {
  symbol: string;
  market: CandleMarket;
  price: number | null;
  bid: number | null;
  ask: number | null;
  change_pct: number | null;
  source: string;
  timestamp: string | null;
  received_at: string | null;
  is_stale: boolean;
  status: QuoteStatus;
  reason: string | null;
}

export interface QuoteResponse {
  checked_at: string;
  items: Quote[];
}

// Mirrors the Stage 7F-P1 candle service response (app/data/candles.py).
export type CandleMarket = 'crypto' | 'forex';

export interface MarketCandle {
  time: number;
  open_time: string;
  close_time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number | null;
  is_closed: boolean;
}

export interface CandleMacdSeries {
  line: (number | null)[];
  signal: (number | null)[];
  histogram: (number | null)[];
}

export interface CandleIndicators {
  ema20: (number | null)[];
  ema50: (number | null)[];
  ema200: (number | null)[];
  rsi14: (number | null)[];
  macd: CandleMacdSeries;
  candle_count: number;
  note: string;
}

export interface ChartSignalMarker {
  signal_id: string;
  direction: 'LONG' | 'SHORT';
  status: SignalStatus;
  time: number;
  generated_at: string;
  entry_low: number | null;
  entry_high: number | null;
  stop_loss: number | null;
  target1: number | null;
  target2: number | null;
  reason: string | null;
}

export interface ForexMarketSession {
  open: boolean;
  session: string;
  next_open_at: string | null;
  timezone: string;
  note: string;
}

export interface CandleResponse {
  instrument_id: string;
  symbol: string;
  market_type: CandleMarket;
  provider: string;
  timeframe: string;
  timeframe_seconds: number;
  requested: { start: string | null; end: string | null; limit: number };
  start: string | null;
  end: string | null;
  returned: number;
  limit: number;
  has_more: boolean;
  next_end: string | null;
  candles: MarketCandle[];
  missing_intervals: string[];
  missing_count: number;
  complete: boolean;
  gap_detection: string;
  cached: boolean;
  fetched_at: string;
  data_age_seconds: number | null;
  signals: ChartSignalMarker[];
  indicators: CandleIndicators | null;
  market_session?: ForexMarketSession;
}

export interface MarketTimeframe {
  id: string;
  label: string;
  seconds: number;
}

export interface MarketTimeframes {
  default: string;
  timeframes: MarketTimeframe[];
  markets: { crypto: string[]; forex: string[] };
  limits: { default: number; max: number; max_range_candles: number };
  note: string;
}

export interface ProviderBudgetStatus {
  enabled: boolean;
  status?: string;
  daily_used?: number;
  daily_limit?: number;
  daily_remaining?: number;
  minute_used?: number;
  minute_limit?: number;
  exhausted?: boolean;
}

export interface ProviderRequestMetrics {
  requests: number;
  cache_hits: number;
  coalesced: number;
  budget_denied: number;
  market_closed_skips: number;
  failures: number;
  last_request_at: string | null;
  last_error_type: string | null;
}

export interface MarketDataSource {
  provider: string;
  market: CandleMarket;
  availability: string;
  requires_api_key: boolean;
  timeframes: string[];
  metered: boolean;
  market_session?: ForexMarketSession;
  budget?: ProviderBudgetStatus;
  request_metrics?: ProviderRequestMetrics;
  note: string;
}

export interface MarketDataSources {
  checked_at: string;
  providers: MarketDataSource[];
}

export type PredictionDirection = 'UP' | 'DOWN' | 'SIDEWAYS';

export interface PredictionRange {
  low: number;
  high: number;
  basis: string;
}

export interface PredictionCrossCheck {
  provider: string;
  price: number;
  discrepancy_percent: number;
  consistent: boolean;
}

export interface MarketPrediction {
  prediction_id: string | null;
  symbol: string;
  market_type: string;
  asset_name: string | null;
  rank: number | null;
  direction: PredictionDirection;
  confidence: number;
  confidence_method: string;
  raw_confidence: number | null;
  prediction_15m: PredictionDirection;
  prediction_1h: PredictionDirection;
  trend_4h: PredictionDirection;
  momentum_strength: number;
  reversal_risk: number;
  expected_range: PredictionRange | null;
  support: number | null;
  resistance: number | null;
  bullish_scenario: string;
  bearish_scenario: string;
  generated_at: string;
  expires_at: string;
  candle_close: string | null;
  data_sources: Record<string, string>;
  data_as_of: Record<string, string>;
  price: number | null;
  change_24h_percent: number | null;
  cross_check: PredictionCrossCheck | null;
  reasons: string[];
}

export interface PredictionOverview {
  items: MarketPrediction[];
  count: number;
  benchmarks: string[];
  last_updated: string | null;
  calibration: { generated_at: string | null; symbols: string[]; available: boolean };
  note: string;
}

export interface PredictionHistory {
  symbol: string;
  items: MarketPrediction[];
  limit: number;
  count: number;
  checked_at: string;
}

export type HorizonKey = '1h' | '4h' | '24h';
export type HorizonDirection = 'BULLISH' | 'BEARISH' | 'SIDEWAYS' | 'UNCERTAIN';
export type HorizonStatus = 'pending' | 'evaluated' | 'unavailable';

export interface HorizonPrediction {
  prediction_id: string | null;
  symbol: string;
  market_type: string;
  horizon: HorizonKey;
  decision_time: string;
  generated_at: string;
  matures_at: string;
  direction: HorizonDirection;
  structural_score: number;
  score_method: string;
  calibrated_probability: number | null;
  win_probability: number | null;
  probability_method: string;
  regime: string;
  expected_move_percent?: number | null;
  expected_range_note?: string | null;
  supporting_factors?: string[];
  conflicting_factors?: string[];
  features: Record<string, number | string | null>;
  model_version: string;
  strategy_version: string;
  price_at_prediction: number;
  data_as_of: Record<string, string>;
  reasons: string[];
  status: HorizonStatus;
  evaluated_at: string | null;
  outcome_direction: HorizonDirection | null;
  outcome_return_pct: number | null;
  outcome_price: number | null;
  correct: boolean | null;
}

export interface HorizonHistory {
  items: HorizonPrediction[];
  count: number;
  limit: number;
  filters: { symbol: string | null; horizon: string | null; direction: string | null; status: string | null };
  checked_at: string;
}

export interface HorizonOverview {
  items: HorizonPrediction[];
  count: number;
  symbols: string[];
  benchmarks: string[];
  horizons: HorizonKey[];
  model_version: string;
  strategy_version: string;
  probability: { available: boolean; note: string };
  note: string;
}

export interface ClassMetrics {
  predicted: number;
  realized: number;
  hits: number;
  precision: number | null;
  recall: number | null;
  precision_meaningful?: boolean;
  recall_meaningful?: boolean;
  minimum_samples?: number;
  note?: string;
}

export interface HorizonMetrics {
  total_predictions: number;
  pending: number;
  unavailable: number;
  evaluated: number;
  coverage: number | null;
  directional_predictions: number;
  uncertain_predictions: number;
  uncertain_frequency: number | null;
  directional_accuracy: number | null;
  accuracy_including_uncertain: number | null;
  correct?: number;
  incorrect?: number;
  confusion_matrix: Record<string, Record<string, number>>;
  per_class: Record<string, ClassMetrics>;
  calibration: { available: boolean; reason?: string; samples?: number; brier_score?: number };
  minimum_class_samples: number;
  note: string;
  by_horizon?: Record<string, HorizonMetrics>;
  by_symbol?: Record<string, HorizonMetrics>;
  by_regime?: Record<string, HorizonMetrics>;
  by_conviction?: ConvictionMetrics[];
  high_confidence?: HighConfidenceMetrics;
}

export interface ConvictionMetrics {
  label: string;
  low: number;
  high: number;
  evaluated: number;
  directional_predictions: number;
  correct: number;
  incorrect: number;
  directional_accuracy: number | null;
  uncertain_frequency: number | null;
}

export interface HighConfidenceMetrics {
  threshold: number;
  evaluated: number;
  directional_predictions: number;
  correct: number;
  incorrect: number;
  directional_accuracy: number | null;
  uncertain_frequency: number | null;
  samples_meaningful: boolean;
  minimum_samples: number;
  note: string;
}

export interface PredictionPerformance {
  overall: HorizonMetrics;
  checked_at: string;
  filters: { symbol: string | null; horizon: string | null };
  model_version: string;
  strategy_version: string;
  note: string;
}

export type PerpExchangeName = 'binance' | 'bybit' | 'okx' | 'hyperliquid';

export interface PerpProviderHealth {
  exchange: PerpExchangeName;
  availability: string;
  last_attempt_at: string | null;
  last_success_at: string | null;
  last_error_type: string | null;
  requests: number;
  cache_hits: number;
  coalesced: number;
  rate_limited: number;
  limitations: string[];
  capabilities: Record<string, string>;
}

export interface PerpFeatureRow {
  contract_id: string;
  exchange: PerpExchangeName;
  native_symbol: string;
  underlying: string;
  quote_currency: string;
  margin_type: string;
  last_price: number | null;
  mark_price: number | null;
  price_change_24h_percent: number | null;
  quote_volume_24h: number | null;
  funding_rate: number | null;
  funding_interval_hours: number | null;
  funding_rate_8h: number | null;
  open_interest_base: number | null;
  oi_change_ratio: number | null;
  volume_expansion_ratio: number | null;
  liquidation_notional_24h: number | null;
  taker_buy_sell_imbalance: number | null;
  spread_bps: number | null;
  depth_usd: number | null;
  orderbook_imbalance: number | null;
  rank_score: number | null;
  eligible: boolean;
  reasons: string[];
  warnings: string[];
  enriched: boolean;
  source_timestamp: string | null;
  fetched_at: string;
}

export interface PerpMoversResponse {
  checked_at: string;
  limit: number;
  rankings: Record<string, PerpFeatureRow[]>;
  providers: PerpProviderHealth[];
  counts: Record<string, number>;
  settings: Record<string, string | number>;
}

export interface PerpCrossExchangePrice {
  exchange: PerpExchangeName;
  contract_id: string;
  native_symbol: string;
  quote_currency: string;
  settlement_currency: string;
  margin_type: string;
  price: number | null;
  price_type: string | null;
  source_timestamp: string | null;
  fetched_at: string;
  stale: boolean;
  funding_rate: number | null;
  funding_interval_hours: number | null;
  funding_rate_8h: number | null;
  max_leverage: number | null;
  tick_size: number | null;
  min_notional: number | null;
  price_divergence_pct: number | null;
}

export interface PerpComparisonGroup {
  underlying: string;
  comparable: boolean;
  reasons: string[];
  median_price: number | null;
  max_divergence_pct: number | null;
  timestamp_skew_seconds: number | null;
  prices: PerpCrossExchangePrice[];
  notes: string[];
}

export interface PerpCompareResponse {
  checked_at: string;
  groups: PerpComparisonGroup[];
  note: string;
}

export interface PerpContractDetail {
  checked_at: string;
  contract: Record<string, unknown>;
  ticker: Record<string, unknown>;
  orderbook: Record<string, unknown> | null;
  eligibility: { eligible: boolean; reasons: string[]; warnings: string[] };
  features: PerpFeatureRow;
  derivatives: Record<string, unknown>;
  explanation: {
    measured_evidence: string[];
    interpretation: string[];
    catalyst_text: string;
    data_warnings: string[];
  } | null;
  capabilities: Record<string, string>;
  limitations: string[];
}

export type PerpDirection = 'LONG' | 'SHORT' | 'WAIT';

export interface PerpCandidateExplanation {
  contract_id: string;
  exchange: PerpExchangeName;
  underlying: string;
  observed: Record<string, unknown>;
  measured_evidence: string[];
  interpretation: string[];
  catalyst_status: string;
  catalyst_text: string;
  catalyst_references: Array<Record<string, string>>;
  data_warnings: string[];
  generated_at: string;
}

export interface PerpCandidateTarget {
  label: string;
  price: number | null;
  source: string | null;
  gross_reward_risk: number | null;
  net_reward_risk: number | null;
  underlying_move_percent: number | null;
  gross_leveraged_return_on_margin_percent?: number | null;
  net_return_on_margin_percent?: number | null;
  estimated_net_profit?: number | null;
}

export interface PerpCandidateAssessment {
  research_only: boolean;
  disclaimer: string;
  contract_id: string;
  exchange: PerpExchangeName;
  native_symbol: string;
  underlying: string;
  direction: PerpDirection;
  reason: string;
  explanation: PerpCandidateExplanation | null;
  entry_low: number | null;
  entry_high: number | null;
  stop_loss: number | null;
  stop_anchor: number | null;
  structural_invalidation: string | null;
  liquidity_zones: Record<string, unknown>;
  targets: PerpCandidateTarget[];
  reward_risk: Record<string, number | null>;
  leverage: {
    recommended?: number | null;
    calculation?: string | null;
    max_safe_leverage_for_stop?: number | null;
    contract_max_leverage?: number | null;
    max_recommended_leverage?: number | null;
    position_size?: number | null;
    notional_exposure?: number | null;
  };
  margin_requirement: number | null;
  loss_at_stop: {
    estimated_amount?: number | null;
    percent_of_account_equity?: number | null;
    percent_of_margin?: number | null;
    gross_loss_at_stop?: number | null;
    note?: string | null;
  };
  costs: {
    fee_bps_per_side?: number | null;
    slippage_bps_per_side?: number | null;
    spread_bps?: number | null;
    round_trip_fee_and_slippage_spread_rate?: number | null;
    funding_rate_per_interval?: number | null;
    funding_interval_hours?: number | null;
    funding_intervals_assumed?: number | null;
    funding_cost_rate?: number | null;
    total_round_trip_cost_rate?: number | null;
    cost_per_unit?: number | null;
    note?: string | null;
  };
  liquidation: {
    mark_price_liquidation_estimate?: number | null;
    liquidation_move_percent?: number | null;
    stop_distance_percent?: number | null;
    buffer_beyond_stop_percent_of_price?: number | null;
    stop_inside_safe_liquidation_buffer?: boolean | null;
    formula?: string | null;
    note?: string | null;
  };
  confidence: string;
  missing_data_warnings: string[];
  generated_at: string;
}

// ---------------------------------------------------------------- billing
export type BillingReason = 'admin' | 'staff_account' | 'subscription' | 'trial' |
  'email_verification_required' | 'free';

export interface BillingEntitlement {
  premium: boolean;
  reason: BillingReason;
  account_kind: 'self' | 'provisioned' | null;
  trial_ends_at: string | null;
  subscription_status: string | null;
  subscription_ends_at: string | null;
  referral_code: string | null;
  referred_by_user_id: string | null;
  email?: string | null;
  email_verified?: boolean;
}

export interface EmailVerificationStatus {
  email: string | null;
  verified: boolean;
  verified_at: string | null;
  pending_until: string | null;
}

export interface VerificationDelivery {
  verified: boolean;
  delivery: string;
  email: string | null;
  expires_at?: string | null;
}

export interface BillingPlan {
  name: string;
  price_usd_cents: number;
  currency: string;
  trial_days: number;
  subscription_days: number;
  commission_rate_bps: number;
}

export interface BillingSubscription {
  user_id: string;
  plan: string;
  status: string;
  price_usd_cents: number;
  current_period_start: string;
  current_period_end: string;
  created_at: string;
  updated_at: string;
}

export interface CommissionBalance {
  earned_usd_cents: number;
  pending_usd_cents?: number;
  paid_usd_cents: number;
  reserved_usd_cents: number;
  available_usd_cents: number;
}

export interface BillingPayment {
  payment_id: string;
  user_id: string;
  provider: string;
  provider_payment_id: string;
  amount_usd_cents: number;
  currency: string;
  status: 'pending' | 'verified' | 'confirmed' | 'expired' | 'failed' | 'rejected';
  created_at: string;
  verified_at: string | null;
  refunded_at?: string | null;
  refunded_usd_cents?: number;
}

export interface BillingStatus {
  entitlement: BillingEntitlement;
  plan: BillingPlan;
  subscription: BillingSubscription | null;
  commission_balance: CommissionBalance;
  provider: { name: string; mode: string; sandbox: boolean; configured: boolean };
  email?: EmailVerificationStatus | null;
}

export interface BillingPlans {
  plan: BillingPlan;
  provider: { name: string; mode: string; sandbox: boolean };
  note: string;
}

export interface BillingCheckout {
  payment: BillingPayment;
  invoice_id: string;
  provider: string;
  sandbox: boolean;
  amount_usd_cents: number;
  currency: string;
  note: string;
}

export type ReferralStatus = 'pending' | 'confirmed' | 'rejected';
export type CommissionStatus = 'pending' | 'approved' | 'rejected' | 'paid' | 'reversed';

export interface ReferralRecord {
  referral_id: string;
  referrer_user_id: string;
  referred_user_id: string;
  referral_code: string;
  created_at: string;
  earned_usd_cents: number;
  referred_username?: string | null;
  status?: ReferralStatus;
  risk_flags?: string;
  reviewed_at?: string | null;
  reviewed_by?: string | null;
  note?: string | null;
}

export interface AdminReferral {
  referral_id: string;
  referrer_user_id: string;
  referred_user_id: string;
  referral_code: string;
  created_at: string;
  status: ReferralStatus;
  risk_flags: string;
  reviewed_at: string | null;
  reviewed_by: string | null;
  note: string | null;
}

export interface BillingCommission {
  commission_id: string;
  payment_id: string;
  referral_id: string;
  referrer_user_id: string;
  referred_user_id: string;
  amount_usd_cents: number;
  rate_bps: number;
  status: CommissionStatus;
  earned_at: string;
  approved_at?: string | null;
  rejected_at?: string | null;
  paid_at: string | null;
  reversed_at?: string | null;
  reversal_reason?: string | null;
  withdrawal_id: string | null;
}

export interface ReferralSummary {
  referral_code: string | null;
  referrals: ReferralRecord[];
  commissions: BillingCommission[];
  commission_balance: CommissionBalance;
}

export interface Withdrawal {
  withdrawal_id: string;
  user_id: string;
  amount_usd_cents: number;
  currency: string;
  address: string;
  status: 'requested' | 'approved' | 'paid' | 'rejected';
  requested_at: string;
  decided_at: string | null;
  decided_by: string | null;
  payout_reference: string | null;
  note: string | null;
}

export interface WithdrawalList {
  items: Withdrawal[];
  commission_balance: CommissionBalance;
}

export interface BillingWebhookResult {
  ok: boolean;
  outcome: string;
}

export interface RegistrationSession extends AuthSession {
  trial_ends_at: string | null;
  referral_code: string;
  email?: string | null;
  email_verified?: boolean;
  email_verification?: VerificationDelivery | null;
}
