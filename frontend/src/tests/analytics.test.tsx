import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { api } from '../api/client';
import type { SignalAnalyticsResponse, SignalRecord } from '../api/contracts';
import { AnalyticsPage } from '../pages/AnalyticsPage';
import { summarizeSignals } from '../pages/analytics';

vi.mock('../api/client', () => ({
  api: { signals: vi.fn(), signalAnalytics: vi.fn() },
  ApiError: class ApiError extends Error { constructor(message: string, readonly kind: string, readonly status?: number) { super(message); } },
}));

const mockApi = vi.mocked(api);
const signal = (id: string, status: SignalRecord['status'], direction: SignalRecord['direction'] = 'LONG', updated = '2026-08-01T00:00:00Z'): SignalRecord => ({
  signal_id: id, instrument_id: `test:${id}`, symbol: 'BTC/USDT', market_type: 'crypto', direction,
  strategy_name: 'baseline', generated_at: '2026-01-01T00:00:00Z', created_at: '2026-01-01T00:00:00Z',
  expires_at: '2026-01-08T00:00:00Z', status, status_updated_at: updated, provider: 'fixture', data_sources: {},
  timeframe: '1h', data_as_of: {}, data_age_seconds: {}, indicators: {}, reasons: [], invalidation_conditions: [],
  entry_low: null, entry_high: null, stop_loss: null, target1: null, target2: null, risk_per_unit: null,
  reward_risk: null, target2_reward_risk: null,
});
const page = (items: SignalRecord[], total = items.length, offset = 0) => ({ items, total, limit: 100, offset });
function renderPage() { return render(<MemoryRouter><AnalyticsPage /></MemoryRouter>); }

const analyticsFixture = (): SignalAnalyticsResponse => {
  const forward: SignalAnalyticsResponse['forward'] = {
    source: 'forward_signal_observation',
    total_observed_signals: 3,
    active_unresolved: 1,
    target_reached: 1,
    stopped_out: 1,
    expired: 0,
    invalidated: 0,
    expired_or_invalidated: 0,
    lifecycle_status_counts: { active: 1, target_reached: 1, stopped_out: 1 },
    observation_period: { first_signal_at: '2026-08-01T00:00:00Z', last_observation_at: '2026-08-01T02:00:00Z' },
    strategy_versions: { 'contextual.market_analysis@2.0.0': 3 },
    strategy_commits: { 'abc123def456': 3 },
    excursion: {
      signals_with_observations: 2, signals_with_any_state: 3, closed_with_excursion_outcome: 2,
      average_mfe_r: 0.8, average_mae_r: 0.6, average_time_to_mfe_hours: 0.25,
      average_time_to_mae_hours: 0.25, stopped_with_excursion: 1,
      stopped_meaningful_favorable_count: 1, stopped_meaningful_favorable_pct: 1,
      stopped_approached_tp1_count: 0, stopped_approached_tp1_pct: 0,
      meaningful_favorable_threshold_r: 0.5, approach_fraction: 0.9,
      target1_touched: 1, target2_touched: 0, target3_touched: 0,
      target1_approached: 1, target2_approached: 0, target3_approached: 0,
      post_stop_target_touched: 0, ambiguous_signals: 0, signals_with_gaps: 0,
      gap_count: 0, gross_expectancy_r: 0, net_expectancy_r: -0.18,
      expectancy_sample_size: 2, cost_model_note: 'illustrative costs',
    },
    paper: {
      execution_mode: 'paper_simulated', execution_source: 'simulated_from_completed_market_candles',
      exchange_execution: false, entry_fill_model: 'conservative_touch_of_adverse_edge',
      total_observations: 3, observing_unfilled: 0, open: 1, unresolved: 1,
      closed_target: 1, closed_stop: 1, expired_unfilled: 0, closed_unfilled: 0,
      status_counts: { open: 1, closed_target: 1, closed_stop: 1 }, closed_observations: 2,
      gross_expectancy_r: 0, net_expectancy_r: -0.03, expectancy_sample_size: 2,
      average_cost_r: 0.032, average_fees_r: 0.02, average_slippage_r: 0.01,
      average_spread_r: 0.002, funding_r: null, funding_note: 'not available',
      cost_source: 'illustrative_bps_model_not_exchange_quotes', ambiguous_observations: 0,
    },
    sample_quality: { minimum_reliable_sample: 30, sample_size: 2, reliable: false, note: 'Small sample; do not treat as statistically reliable.' },
  };
  return {
    forward,
    legacy_unversioned: {
      ...forward,
      cohort: 'legacy_unversioned',
      label: 'Legacy / unversioned cohort',
      note: 'Legacy signals are excluded from primary forward expectancy.',
      strategy_versions: {},
      strategy_commits: { legacy_unversioned: 1 },
      signals: [
        { signal_id: 'legacy-1', symbol: 'BTC/USDT', direction: 'LONG', status: 'stopped_out', strategy_name: 'contextual_market_analysis_v2', mfe_r: 1.2, mae_r: 2, close_reason: 'stopped_out', tracking_started_at: '2026-12-24T10:50:00Z', tracking_start_price: 101, legacy_reason: 'unversioned legacy signal' },
      ],
    },
    historical_backtest: {
    source: 'research-artifacts/strategy-quality-phase2/stopout_results.json',
    label: 'historical_replay_reconstructed', note: 'Historical candle replay.',
    period: { first_signal: '2026-08-09', last_signal: '2026-12-19' }, symbols: 30,
    signals: 3024, closed_trades: 2992, target_reached: 1031, stopped_out: 1961,
    stop_out_rate: 0.6554, win_rate: 0.3446, gross_expectancy_r: 0.0692,
    net_expectancy_r: -0.1111, cost_r: 0.1802, mfe_mean_r: 1.299, mae_mean_r: 0.914,
    cost_model: '32 bps round trip', execution_model: 'historical replay',
    },
  };
};

beforeEach(() => { mockApi.signalAnalytics.mockResolvedValue(analyticsFixture()); });
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('analytics calculations', () => {
  it('counts explicit outcomes separately and excludes unresolved, expired and invalidated records from target share', () => {
    const records = [
      ...Array.from({ length: 4 }, (_, index) => ({ status: 'target_reached', direction: 'LONG', symbol: 'BTC/USDT', market_type: 'crypto', status_updated_at: `2026-08-0${index + 1}T00:00:00Z` })),
      { status: 'stopped_out', direction: 'SHORT', symbol: 'EUR/USD', market_type: 'forex', status_updated_at: '2026-09-01T00:00:00Z' },
      { status: 'active', direction: 'WAIT', symbol: 'BTC/USDT', market_type: 'crypto' },
      { status: 'expired', direction: 'LONG', symbol: 'BTC/USDT', market_type: 'crypto' },
      { status: 'invalidated', direction: 'SHORT', symbol: 'EUR/USD', market_type: 'forex' },
    ];
    const result = summarizeSignals(records);
    expect(result).toMatchObject({ total: 8, active: 1, closed: 7, targetReached: 4, stoppedOut: 1, expired: 1, invalidated: 1, evaluatedOutcomes: 5, targetShare: 0.8 });
    expect(result.monthlyOutcomes).toEqual([
      { month: '2026-08', targetReached: 4, stoppedOut: 0 },
      { month: '2026-09', targetReached: 0, stoppedOut: 1 },
    ]);
    expect(result.breakdown).toHaveLength(2);
  });

  it('withholds a rate for an insufficient outcome sample and records missing fields as unclassified', () => {
    const result = summarizeSignals([
      { status: 'target_reached', direction: 'LONG', symbol: 'BTC', market_type: 'crypto', status_updated_at: '2026-01-01T00:00:00Z' },
      { status: 'active', direction: null, symbol: null, market_type: null },
      { direction: 'OTHER' },
    ]);
    expect(result.targetShare).toBeNull();
    expect(result.targetShareUnavailableReason).toContain('1 available');
    expect(result.active).toBe(1);
    expect(result.missingStatus).toBe(1);
    expect(result.directionCounts).toMatchObject({ LONG: 1, unknown: 2 });
    expect(result.monthlyOutcomes).toHaveLength(1);
    expect(result.breakdown.find((row) => row.symbol === 'Unknown symbol')?.total).toBe(2);
  });

  it('handles an empty dataset without manufacturing outcome values', () => {
    expect(summarizeSignals([])).toMatchObject({ total: 0, evaluatedOutcomes: 0, targetShare: null, breakdown: [], monthlyOutcomes: [] });
  });
});

describe('analytics page', () => {
  it('loads all API pages and renders only recorded outcomes', async () => {
    mockApi.signals.mockResolvedValueOnce(page([signal('a', 'target_reached'), signal('b', 'stopped_out')], 2, 0));
    renderPage();
    expect(await screen.findByText('Target reached share')).toBeInTheDocument();
    expect(screen.getByText(/At least 5 recorded target or stop outcomes/)).toBeInTheDocument();
    expect(screen.getByText('2 recorded signals')).toBeInTheDocument();
    expect(screen.getByText('TARGET REACHED').closest('article')).toHaveTextContent('1');
    expect(screen.getByText('STOPPED OUT').closest('article')).toHaveTextContent('1');
    expect(screen.getAllByText('— · n=2').length).toBeGreaterThan(0);
    expect(mockApi.signals.mock.calls[0]?.[0]).toMatchObject({ limit: 100, offset: 0 });
  });

  it('follows pagination to include every stored signal in totals', async () => {
    const first = Array.from({ length: 100 }, (_, index) => signal(`signal-${index}`, 'active'));
    mockApi.signals.mockResolvedValueOnce(page(first, 101, 0)).mockResolvedValueOnce(page([signal('signal-100', 'target_reached')], 101, 100));
    renderPage();
    expect(await screen.findByText('101 recorded signals')).toBeInTheDocument();
    expect(mockApi.signals).toHaveBeenCalledTimes(2);
    expect(mockApi.signals.mock.calls[1]?.[0]).toMatchObject({ limit: 100, offset: 100 });
  });

  it('renders forward paper metrics, sample quality warning and separate historical baseline', async () => {
    mockApi.signals.mockResolvedValueOnce(page([signal('a', 'target_reached'), signal('b', 'stopped_out'), signal('c', 'active')], 3, 0));
    renderPage();
    expect(await screen.findByText('Forward paper observations')).toBeInTheDocument();
    expect(screen.getByText('AVG MFE').closest('article')).toHaveTextContent('+0.800R');
    expect(screen.getByText('AVG MAE').closest('article')).toHaveTextContent('+0.600R');
    expect(screen.getByText('STOPPED WITH ≥0.5R FAVOURABLE').closest('article')).toHaveTextContent('100.0%');
    expect(screen.getByText('APPROACHED TP1 BEFORE STOP').closest('article')).toHaveTextContent('0.0%');
    expect(screen.getByText('GROSS / NET EXPECTANCY').closest('article')).toHaveTextContent('+0.000R / -0.180R');
    expect(screen.getByText('Small sample')).toBeInTheDocument();
    expect(screen.getByText(/do not treat as statistically reliable/i)).toBeInTheDocument();
    expect(screen.getByText('Reconstructed historical backtest')).toBeInTheDocument();
    expect(screen.getByText('historical_replay_reconstructed')).toBeInTheDocument();
    expect(screen.getByText(/Simulated execution from market candles/)).toBeInTheDocument();
    expect(screen.getByText(/Funding: not available/)).toBeInTheDocument();
    expect(screen.getByText('Legacy cohort')).toBeInTheDocument();
    expect(screen.getByText(/excluded from primary forward expectancy/i)).toBeInTheDocument();
    expect(screen.getByText(/Commits: abc123def456 \(3\)/)).toBeInTheDocument();
    expect(screen.getByText(/separate legacy observation and do not move the original entry/i)).toBeInTheDocument();
  });

  it('shows empty and API error states', async () => {
    mockApi.signals.mockResolvedValueOnce(page([], 0));
    const empty = renderPage();
    expect(await screen.findByText('No signal records yet')).toBeInTheDocument();
    empty.unmount();
    mockApi.signals.mockRejectedValueOnce(new Error('offline'));
    renderPage();
    expect(await screen.findByText('Could not load analytics')).toBeInTheDocument();
  });
});
