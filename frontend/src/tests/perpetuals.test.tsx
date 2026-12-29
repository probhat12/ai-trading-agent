import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { PerpCandidateAssessment, PerpCompareResponse, PerpFeatureRow, PerpMoversResponse, PerpProviderHealth } from '../api/contracts';
import { PerpetualsPage } from '../pages/PerpetualsPage';

vi.mock('../api/client', () => ({ api: {
  perpMovers: vi.fn(), perpExchanges: vi.fn(), perpCompare: vi.fn(), perpContractDetail: vi.fn(), perpCandidate: vi.fn(),
  operationalHealth: vi.fn(),
} }));
const apiMock = vi.mocked(api);

const health: PerpProviderHealth = {
  exchange: 'binance', availability: 'available', last_attempt_at: '2026-12-20T10:00:00Z',
  last_success_at: '2026-12-20T10:00:00Z', last_error_type: null, requests: 4, cache_hits: 1,
  coalesced: 0, rate_limited: 0, limitations: ['No public liquidation REST feed.'],
  capabilities: { order_book: 'supported' },
};

const row: PerpFeatureRow = {
  contract_id: 'binance:BTCUSDT', exchange: 'binance', native_symbol: 'BTCUSDT', underlying: 'BTC',
  quote_currency: 'USDT', margin_type: 'linear', last_price: 65000, mark_price: 65010,
  price_change_24h_percent: 8.5, quote_volume_24h: 900_000_000, funding_rate: 0.0001,
  funding_interval_hours: 8, funding_rate_8h: 0.0001, open_interest_base: 80_000,
  oi_change_ratio: 1.4, volume_expansion_ratio: 2.1, liquidation_notional_24h: null,
  taker_buy_sell_imbalance: 0.2, spread_bps: 1.5, depth_usd: 750_000, orderbook_imbalance: 0.1,
  rank_score: 0.82, eligible: true, reasons: [], warnings: [], enriched: true,
  source_timestamp: '2026-12-20T10:00:00Z', fetched_at: '2026-12-20T10:00:01Z',
};

const movers: PerpMoversResponse = {
  checked_at: '2026-12-20T10:00:01Z', limit: 20,
  rankings: { gainers: [row], losers: [], unusual: [row], volume_expansion: [row],
    oi_expansion: [row], funding_extremes: [], liquidations: [] },
  providers: [health],
  counts: { contracts_discovered: 1, enriched: 1, final_eligible: 1 },
  settings: { min_quote_volume_usd: 5_000_000 },
};

const compare: PerpCompareResponse = {
  checked_at: '2026-12-20T10:00:01Z',
  groups: [{
    underlying: 'BTC', comparable: true, reasons: [], median_price: 65000, max_divergence_pct: 0.4,
    timestamp_skew_seconds: 1.2, notes: [],
    prices: [{
      exchange: 'binance', contract_id: 'binance:BTCUSDT', native_symbol: 'BTCUSDT',
      quote_currency: 'USDT', settlement_currency: 'USDT', margin_type: 'linear', price: 65000,
      price_type: 'mark', source_timestamp: '2026-12-20T10:00:00Z',
      fetched_at: '2026-12-20T10:00:01Z', stale: false, funding_rate: 0.0001,
      funding_interval_hours: 8, funding_rate_8h: 0.0001, max_leverage: 50, tick_size: 0.1,
      min_notional: 5, price_divergence_pct: 0.4,
    }],
  }],
  note: 'Only comparable groups contribute.',
};

const candidate: PerpCandidateAssessment = {
  research_only: true,
  disclaimer: 'Research assessment only. Not a production signal or trading instruction.',
  contract_id: 'binance:BTCUSDT', exchange: 'binance', native_symbol: 'BTCUSDT', underlying: 'BTC',
  direction: 'LONG', reason: 'LONG setup from measured bullish structure. Research assessment only.',
  explanation: {
    contract_id: 'binance:BTCUSDT', exchange: 'binance', underlying: 'BTC', observed: {},
    measured_evidence: ['24h price change is 8.50%.'],
    interpretation: ['The move is accompanied by above-average volume.'],
    catalyst_status: 'no_confirmed_catalyst', catalyst_text: 'No confirmed catalyst',
    catalyst_references: [], data_warnings: ['no_verified_news_source_supplied'],
    generated_at: '2026-12-20T10:00:01Z',
  },
  entry_low: 64950, entry_high: 65050, stop_loss: 63800, stop_anchor: 64100,
  structural_invalidation: 'Completed candle close below 64100 invalidates bullish structure.',
  liquidity_zones: {
    historical: { equal_highs: [66000], equal_lows: [64000], nearest_liquidity_above: 66000,
      nearest_liquidity_below: 64000, recent_events: [{ kind: 'sweep', level: 64000, bars_ago: 3 }],
      note: 'Built from completed candles.' },
    current_observable: { order_book: { spread_bps: 1.5, bid_depth_usd: 750000, ask_depth_usd: 700000, imbalance: 0.1 },
      liquidation_clusters: null, note: 'Only supplied current data is observable.' },
  },
  targets: [
    { label: 'TP1', price: 66000, source: 'equal_highs_liquidity', gross_reward_risk: 2.0, net_reward_risk: 1.8,
      underlying_move_percent: 1.5, gross_leveraged_return_on_margin_percent: 37.5,
      net_return_on_margin_percent: 30.0, estimated_net_profit: 300 },
    { label: 'TP2', price: 68000, source: 'swing_high_structure', gross_reward_risk: 3.0, net_reward_risk: 2.5,
      underlying_move_percent: 4.5, gross_leveraged_return_on_margin_percent: 112.5,
      net_return_on_margin_percent: 90.0, estimated_net_profit: 900 },
  ],
  reward_risk: { tp1_gross: 2.0, tp1_net: 1.8, tp2_gross: 3.0, tp2_net: 2.5,
    tp3_gross: 4.0, tp3_net: 3.3, minimum_initial_gate_net: 2.0 },
  leverage: { recommended: 25, calculation: 'Highest standard leverage <= contract cap.', max_safe_leverage_for_stop: 40,
    contract_max_leverage: 50, max_recommended_leverage: 20, position_size: 0.15, notional_exposure: 9750 },
  margin_requirement: 390,
  loss_at_stop: { estimated_amount: 100, percent_of_account_equity: 1.0, percent_of_margin: 25.6, note: 'Includes estimated costs.' },
  costs: { fee_bps_per_side: 5, slippage_bps_per_side: 2, spread_bps: 1.5, total_round_trip_cost_rate: 0.00235, note: 'Funding varies.' },
  liquidation: { mark_price_liquidation_estimate: 62500, liquidation_move_percent: 3.8, stop_distance_percent: 2.0,
    buffer_beyond_stop_percent_of_price: 1.8, stop_inside_safe_liquidation_buffer: true,
    formula: 'linear isolated estimate', note: 'Exchange tiers can change it.' },
  confidence: 'medium', missing_data_warnings: ['liquidation_data_unavailable_or_not_measured'],
  generated_at: '2026-12-20T10:00:01Z',
};

const waitCandidate: PerpCandidateAssessment = {
  ...candidate,
  direction: 'WAIT', reason: 'market_structure_bias_is_range_no_directional_setup',
  entry_low: null, entry_high: null, stop_loss: null, stop_anchor: null, structural_invalidation: null,
  liquidity_zones: {}, targets: [], reward_risk: {}, leverage: {}, margin_requirement: null,
  loss_at_stop: {}, costs: {}, liquidation: {}, confidence: 'low',
  missing_data_warnings: ['market_structure_unavailable_insufficient_candles'],
};

function setup() {
  apiMock.perpMovers.mockResolvedValue(movers);
  apiMock.perpExchanges.mockResolvedValue({ checked_at: '2026-12-20T10:00:01Z', items: [health],
    note: 'Public market-data endpoints only. No exchange credentials.' });
  apiMock.perpCompare.mockResolvedValue(compare);
  apiMock.operationalHealth.mockResolvedValue({
    checked_at: '2026-12-20T10:00:01Z', backend: { status: 'healthy' },
    databases: {},
    jobs: {
      signals: {
        enabled: true, running: true, availability: 'running', last_attempt_at: '2026-12-20T10:00:00Z',
        last_success_at: '2026-12-20T10:00:00Z', last_completed_at: '2026-12-20T10:00:00Z',
        last_signal_generation_at: null, last_error_type: null, cycle_count: 7,
        failed_instrument_count: 0, notification_failure_count: 0, last_cycle: null,
        last_scan: null, last_perp_scan: {
          enabled: true, cycle_id: 7, eligible: 10, eligible_contract_ids: [],
          batch_size: 4, assessed: 4, assessed_contract_ids: ['binance:BTCUSDT'],
          failed: 0, completed: true, status: 'completed', cursor_before: 0, cursor: 4,
          provider_errors: {},
        }, last_universe: null,
      },
      news: { enabled: true, running: true, scheduler_status: 'running', availability: 'available', last_success_at: null, result_age_seconds: null, is_stale: false, last_error_type: null },
      whales: { enabled: true, running: true, availability: 'available', last_error_type: null, exchanges: [] },
      market_snapshots: { mode: 'on_demand', status: 'available', last_success_at: null, last_attempt_at: null, result_age_seconds: null, cached_symbol_count: 0, symbols_with_last_error: 0 },
      predictions: { enabled: false, availability: 'disabled', mode: 'on_demand', refresh_interval_seconds: null, scheduler: null, stored: 0, horizon_stored: 0, last_refresh: null, last_horizon_refresh: null, last_horizon_evaluation: null, calibration_available: false, calibration_generated_at: null },
      market_collection: { mode: 'scheduler', status: 'available', last_success_at: null, last_attempt_at: null, result_age_seconds: null, collected_count: 0, partial_count: 0, stale_count: 0, failed_count: 0, unavailable_count: 0, universe_discovered: 0, universe_supported: 0, stale_after_seconds: 900, is_stale: false, last_error_type: null, enabled: true, running: true, availability: 'available' },
    },
    market_data: { source_status_counts: {} },
  } as any);
  return render(<PerpetualsPage />);
}

afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('perpetual discovery page', () => {
  it('shows provider health, dynamic rankings and cross-exchange comparison', async () => {
    setup();
    expect((await screen.findAllByText('BTC')).length).toBeGreaterThan(0);
    expect(screen.getByText('available')).toBeInTheDocument();
    expect(screen.getAllByText(/BTCUSDT/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/No public liquidation REST feed/).length).toBeGreaterThan(0);
    expect(screen.getByText('Cross-exchange comparison')).toBeInTheDocument();
    expect(screen.getByText(/1 comparable groups/)).toBeInTheDocument();
  });

  it('switches ranking buckets and requests contract detail on selection', async () => {
    setup();
    const detail = {
      checked_at: '2026-12-20T10:00:01Z', contract: { contract_id: 'binance:BTCUSDT' },
      ticker: {}, orderbook: {}, eligibility: { eligible: true, reasons: [], warnings: [] },
      features: row, derivatives: {},
      explanation: { measured_evidence: ['24h price change is 8.50%'], interpretation: ['Measured move.'],
        catalyst_text: 'No confirmed catalyst', data_warnings: ['no_verified_news_source_supplied'] },
      capabilities: {}, limitations: ['No public liquidation REST feed.'],
    };
    apiMock.perpContractDetail.mockResolvedValue(detail);
    apiMock.perpCandidate.mockResolvedValue(candidate);
    await screen.findAllByText('BTC');
    fireEvent.click(screen.getByRole('tab', { name: 'Losers' }));
    expect(await screen.findByText('No qualifying contracts in this category')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('tab', { name: 'Gainers' }));
    fireEvent.click((await screen.findAllByText(/BTCUSDT/))[0]);
    expect(await screen.findByText('No confirmed catalyst')).toBeInTheDocument();
    expect(apiMock.perpContractDetail).toHaveBeenCalledWith('binance:BTCUSDT');
  });

  it('shows a LONG candidate assessment with evidence, liquidity, levels, leverage and liquidation', async () => {
    setup();
    apiMock.perpContractDetail.mockResolvedValue({
      checked_at: '2026-12-20T10:00:01Z', contract: {}, ticker: {}, orderbook: null,
      eligibility: { eligible: true, reasons: [], warnings: [] }, features: row, derivatives: {},
      explanation: null, capabilities: {}, limitations: [],
    });
    apiMock.perpCandidate.mockResolvedValue(candidate);
    await screen.findAllByText('BTC');
    fireEvent.click((await screen.findAllByText(/BTCUSDT/))[0]);
    expect((await screen.findAllByText('LONG')).length).toBeGreaterThan(0);
    expect(await screen.findByText('24h price change is 8.50%.')).toBeInTheDocument();
    expect(screen.getByText('No confirmed catalyst (no_confirmed_catalyst)')).toBeInTheDocument();
    expect(screen.getByText('Completed candle close below 64100 invalidates bullish structure.')).toBeInTheDocument();
    expect(screen.getByText(/Equal highs/)).toBeInTheDocument();
    expect(screen.getByText('No current observable liquidation clusters were supplied.')).toBeInTheDocument();
    expect(screen.getByText('25x')).toBeInTheDocument();
    expect(screen.getByText('+30.00%')).toBeInTheDocument();
    expect(screen.getByText(/Estimated mark-price liquidation/)).toBeInTheDocument();
    expect(apiMock.perpCandidate).toHaveBeenCalledWith('binance:BTCUSDT');
  });

  it('shows a WAIT assessment without inventing trade levels or metrics', async () => {
    setup();
    apiMock.perpContractDetail.mockResolvedValue({
      checked_at: '2026-12-20T10:00:01Z', contract: {}, ticker: {}, orderbook: null,
      eligibility: { eligible: true, reasons: [], warnings: [] }, features: row, derivatives: {},
      explanation: null, capabilities: {}, limitations: [],
    });
    apiMock.perpCandidate.mockResolvedValue(waitCandidate);
    await screen.findAllByText('BTC');
    fireEvent.click((await screen.findAllByText(/BTCUSDT/))[0]);
    expect((await screen.findAllByText('WAIT')).length).toBeGreaterThan(0);
    expect(await screen.findByText('No entry, stop-loss or targets were produced for this WAIT assessment.')).toBeInTheDocument();
    expect(screen.getByText('Leverage and margin sizing were not calculated for this assessment.')).toBeInTheDocument();
    expect(screen.getByText('Liquidation metrics are not available for this assessment.')).toBeInTheDocument();
    expect(screen.getByText('No liquidity analysis was supplied for this assessment.')).toBeInTheDocument();
  });

  it('shows the perpetual scanner cycle, eligible universe and assessed count separately', async () => {
    setup();
    expect(await screen.findByText('Perpetual market scanner')).toBeInTheDocument();
    const summary = await screen.findByLabelText('Perpetual scan coverage');
    expect(summary).toHaveTextContent('ELIGIBLE CONTRACTS10');
    expect(summary).toHaveTextContent('ASSESSED THIS CYCLE4');
    expect(screen.getByText('4 of 10 eligible contracts assessed this cycle')).toBeInTheDocument();
    expect(screen.getByText('No provider errors reported in the latest cycle.')).toBeInTheDocument();
    expect(screen.getByText(/Coverage is tracked by contract ID within each pass/)).toBeInTheDocument();
  });

  it('shows an explicit error state when discovery fails', async () => {
    apiMock.perpMovers.mockRejectedValue(new Error('Perpetual discovery unavailable'));
    apiMock.perpExchanges.mockResolvedValue({ checked_at: '2026-12-20T10:00:01Z', items: [], note: '' });
    apiMock.perpCompare.mockResolvedValue({ checked_at: '2026-12-20T10:00:01Z', groups: [], note: '' });
    apiMock.operationalHealth.mockResolvedValue({ checked_at: '2026-12-20T10:00:01Z', backend: { status: 'healthy' }, databases: {}, jobs: { signals: { enabled: true, running: true, availability: 'running', last_attempt_at: null, last_success_at: null, last_completed_at: null, last_signal_generation_at: null, last_error_type: null, cycle_count: 0, failed_instrument_count: 0, notification_failure_count: 0, last_cycle: null, last_scan: null, last_perp_scan: null, last_universe: null }, news: { enabled: false, running: false, scheduler_status: 'disabled', availability: 'disabled', last_success_at: null, result_age_seconds: null, is_stale: false, last_error_type: null }, whales: { enabled: false, running: false, availability: 'disabled', last_error_type: null, exchanges: [] }, market_snapshots: { mode: 'on_demand', status: 'available', last_success_at: null, last_attempt_at: null, result_age_seconds: null, cached_symbol_count: 0, symbols_with_last_error: 0 }, predictions: { enabled: false, availability: 'disabled', mode: 'on_demand', refresh_interval_seconds: null, scheduler: null, stored: 0, horizon_stored: 0, last_refresh: null, last_horizon_refresh: null, last_horizon_evaluation: null, calibration_available: false, calibration_generated_at: null }, market_collection: { mode: 'scheduler', status: 'available', last_success_at: null, last_attempt_at: null, result_age_seconds: null, collected_count: 0, partial_count: 0, stale_count: 0, failed_count: 0, unavailable_count: 0, universe_discovered: 0, universe_supported: 0, stale_after_seconds: 900, is_stale: false, last_error_type: null, enabled: true, running: true, availability: 'available' } }, market_data: { source_status_counts: {} } } as any);
    render(<PerpetualsPage />);
    expect((await screen.findAllByText('Perpetual discovery unavailable')).length).toBeGreaterThan(0);
    expect(screen.getByRole('alert')).toBeInTheDocument();
  });
});
