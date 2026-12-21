import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { RiskProfile, SignalRecord } from '../api/contracts';
import { SignalDetailPage } from '../pages/SignalDetailPage';
import { SignalHistoryCard } from '../components/SignalHistoryCard';
import { calculatePositionSizing } from '../pages/riskSizing';

vi.mock('../api/client', () => ({
  api: { signals: vi.fn(), signalDiagnostics: vi.fn(), signalDetail: vi.fn(), marketQuotes: vi.fn() },
  ApiError: class ApiError extends Error { constructor(message: string, readonly kind: string, readonly status?: number) { super(message); } },
}));
const mockApi = vi.mocked(api);

const sizingInput = {
  entryLow: 99.9, entryHigh: 100.1, stopLoss: 97.6,
  targets: [106.65, 108.65, 111.15], accountEquity: 10_000, riskPercent: 1,
};
const profile: RiskProfile = {
  version: 'risk_management_v1',
  disclaimer: 'Estimates, not a profitability claim.',
  cost_model: { fee_bps_per_side: 10, slippage_bps_per_side: 5, spread_bps_round_trip: 2, round_trip_cost_percent: 0.32 },
  account_defaults: { account_equity: 10_000, risk_percent: 1, risk_amount: 100, leverage_options: [5, 10, 20] },
  stop: {
    price: 97.6, distance_percent: 2.4, atr_multiple: 2.4,
    source: 'structure_widened_to_noise_floor',
    explanation: 'A completed 15m candle trading at or below 97.6 invalidates the bullish setup because the protected structure has broken.',
    never_hidden: true,
  },
  targets: [
    { label: 'TP1', price: 106.65, reward_risk: 2.62, net_reward_risk: 2.21, source: 'structure' },
    { label: 'TP2', price: 108.65, reward_risk: 3.42, net_reward_risk: 2.97, source: 'structure' },
    { label: 'TP3', price: 111.15, reward_risk: 4.42, net_reward_risk: 3.86, source: 'measured_move' },
  ],
  net_reward_risk: 2.21,
  round_trip_cost_percent: 0.32,
  position_sizing: Object.fromEntries([5, 10, 20].map((leverage) => [
    `${leverage}x`, calculatePositionSizing({ ...sizingInput, direction: 'LONG', leverage }),
  ])),
  suitable_leverages: ['5x', '10x', '20x'],
  market_context: {
    regime: 'trending_up', volatility_regime: 'low', atr_percent: 0.003, efficiency_ratio: 0.5,
    low_volatility_quality: true, low_volatility_threshold: 0.004339,
    notes: ['Low-volatility quality consideration: this is a quality note, not a proven edge or a guarantee.'],
  },
  portfolio_limits: { max_open_positions: 5, max_same_direction_positions: 3, max_positions_per_symbol: 1, max_correlated_positions: 3, max_aggregate_risk_percent: 3 },
  warnings: ['20x: Stop is 2.50% from entry, which is more than half of the estimated liquidation distance.'],
  direction: 'LONG',
  entry_reference_price: 100.1,
};

const signal: SignalRecord = {
  signal_id: 'sig-risk', instrument_id: 'binance:BTCUSDT', symbol: 'BTC/USDT', market_type: 'crypto',
  direction: 'LONG', strategy_name: 'contextual_market_analysis_v2',
  generated_at: '2026-12-01T10:00:00Z', created_at: '2026-12-01T10:00:00Z',
  expires_at: '2026-12-08T10:00:00Z', status: 'active', status_updated_at: '2026-12-01T10:00:00Z',
  provider: 'binance_spot', data_sources: { '1h': 'binance_spot', '15m': 'binance_spot' }, timeframe: '1h,15m',
  data_as_of: {}, data_age_seconds: {}, indicators: {}, reasons: ['4h and 1h agree on a bullish direction.'],
  invalidation_conditions: [profile.stop.explanation], entry_low: 99.9, entry_high: 100.1,
  stop_loss: 97.6, target1: 106.65, target2: 108.65, risk_per_unit: 2.5, reward_risk: 2.62,
  target2_reward_risk: 3.42, target3: 111.15, target3_reward_risk: 4.42,
  stop_explanation: profile.stop.explanation, market_regime: 'trending_up', risk_profile: profile,
};

beforeEach(() => {
  mockApi.marketQuotes.mockResolvedValue({ checked_at: '2026-12-01T10:00:05Z', items: [] });
  mockApi.signalDetail.mockResolvedValue({ signal, publication: null, events: [] });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

function renderDetail() {
  return render(<MemoryRouter initialEntries={['/signals/sig-risk']}><Routes><Route path="/signals/:signalId" element={<SignalDetailPage />} /></Routes></MemoryRouter>);
}

describe('signal risk display', () => {
  it('shows stop explanation, targets, net reward/risk and market context', async () => {
    renderDetail();
    expect(await screen.findByText('WHY THIS STOP INVALIDATES THE SETUP')).toBeInTheDocument();
    expect(screen.getAllByText(/protected structure has broken/).length).toBeGreaterThan(0);
    expect(screen.getByText('Target 3')).toBeInTheDocument();
    expect(screen.getByText('Reward / risk (net of est. costs)')).toBeInTheDocument();
    expect(screen.getByText('2.210R')).toBeInTheDocument();
    expect(screen.getByText('trending_up')).toBeInTheDocument();
    expect(screen.getByText(/Low-volatility quality consideration/)).toBeInTheDocument();
    expect(screen.getByText(/more than half of the estimated liquidation distance/)).toBeInTheDocument();
  });

  it('updates required margin when the user changes leverage and allows equity/risk input', async () => {
    renderDetail();
    await screen.findByText('POSITION SIZING & LEVERAGE');
    const marginAt10 = screen.getByText('REQUIRED MARGIN @ 10x').closest('div');
    expect(marginAt10?.textContent).toContain('354.92');
    fireEvent.click(screen.getByRole('button', { name: '5x' }));
    const marginAt5 = await screen.findByText('REQUIRED MARGIN @ 5x');
    expect(marginAt5.closest('div')?.textContent).toContain('709.85');

    fireEvent.change(screen.getByLabelText('Account equity'), { target: { value: '20000' } });
    const marginAt5After = screen.getByText('REQUIRED MARGIN @ 5x');
    expect(marginAt5After.closest('div')?.textContent).toContain('1,419.70');
    fireEvent.change(screen.getByLabelText('Risk mode'), { target: { value: 'amount' } });
    expect(screen.getByLabelText('Risk amount')).toBeInTheDocument();
  });

  it('shows the stop and third target on the signal card', () => {
    render(<MemoryRouter><SignalHistoryCard signal={signal} /></MemoryRouter>);
    expect(screen.getByText('TARGET 3')).toBeInTheDocument();
    expect(screen.getByText('111.15')).toBeInTheDocument();
    expect(screen.getAllByText(/protected structure has broken/).length).toBeGreaterThan(0);
  });
});
