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
