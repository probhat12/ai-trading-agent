export type Decision = 'LONG' | 'SHORT' | 'WAIT';
export type SignalStatus = 'active' | 'target_reached' | 'stopped_out' | 'invalidated' | 'expired';

// Mirrors app.signals.models.SignalRecord. Nullable plan values are valid for WAIT records.
export interface SignalRecord {
  signal_id: string;
  instrument_id: string;
  symbol: string;
  market_type: 'crypto' | 'forex';
  direction: Decision;
  strategy_name: string;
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
}

// Mirrors app.signals.models.LifecycleEvent.
export interface LifecycleEvent {
  event_id: string;
  signal_id: string;
  event_type: string;
  occurred_at: string;
  candle_key: string | null;
  details: Record<string, unknown>;
}

export interface SignalDetail {
  signal: SignalRecord;
  events: LifecycleEvent[];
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

export interface OperationalHealth {
  checked_at: string;
  backend: { status: string };
  databases: Record<string, string>;
  jobs: {
    signals: { enabled: boolean; running: boolean; availability: string; last_attempt_at: string | null; last_success_at: string | null; last_completed_at: string | null; last_signal_generation_at: string | null; last_error_type: string | null; cycle_count: number; failed_instrument_count: number; notification_failure_count: number; last_cycle: Record<string, string | number> | null };
    news: { enabled: boolean; running: boolean; scheduler_status: string; availability: string; last_success_at: string | null; result_age_seconds: number | null; is_stale: boolean; last_error_type: string | null };
    whales: { enabled: boolean; running: boolean; availability: string; last_error_type: string | null; exchanges: WhaleHealth[]; hyperliquid_stream_status?: string; hyperliquid_stream_last_connected_at?: string | null };
    market_snapshots: { mode: string; status: string; last_success_at: string | null; last_attempt_at: string | null; result_age_seconds: number | null; cached_symbol_count: number; symbols_with_last_error: number };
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
  entry_price: number | null; mark_price: number | null; notional_usd: number | null; observed_at: string;
  source: string; verified: true;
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
