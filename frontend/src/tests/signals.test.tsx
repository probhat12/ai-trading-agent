import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../api/client';
import type { LifecycleEvent, SignalRecord } from '../api/contracts';
import { SignalsPage } from '../pages/SignalsPage';
import { SignalDetailPage } from '../pages/SignalDetailPage';

vi.mock('../api/client', () => ({
  api: { signals: vi.fn(), signalDiagnostics: vi.fn(), signalDetail: vi.fn(), marketQuotes: vi.fn(), signalAnalytics: vi.fn() },
  ApiError: class ApiError extends Error { constructor(message: string, readonly kind: string, readonly status?: number) { super(message); } },
}));
const mockApi = vi.mocked(api);
const signal: SignalRecord = {
  signal_id: 'sig-1', instrument_id: 'binance:BTCUSDT', symbol: 'BTC/USDT', market_type: 'crypto', direction: 'WAIT',
  strategy_name: 'baseline', generated_at: '2026-11-24T10:00:00Z', created_at: '2026-11-24T10:00:00Z',
  expires_at: '2026-12-01T10:00:00Z', status: 'active', status_updated_at: '2026-11-24T10:00:00Z',
  provider: 'binance_spot', data_sources: { '1h': 'binance_spot' }, timeframe: '1h,15m',
  data_as_of: { '1h': '2026-11-24T09:00:00Z' }, data_age_seconds: { '1h': 3600 }, indicators: { rsi14: 48 },
  reasons: ['Momentum confirmation unavailable'], invalidation_conditions: ['Freshness expires'], entry_low: null,
  entry_high: null, stop_loss: null, target1: null, target2: null, risk_per_unit: null, reward_risk: null, target2_reward_risk: null,
};
const event = (id: string, occurred_at: string, event_type: string): LifecycleEvent => ({
  event_id: id, signal_id: 'sig-1', event_type, occurred_at, detected_at: occurred_at, candle_key: null, details: {},
});
const page = (items: SignalRecord[] = [signal], total = items.length) => ({ items, limit: 25, offset: 0, total });
function history() { return render(<MemoryRouter initialEntries={['/signals']}><SignalsPage /></MemoryRouter>); }
function detail() { return render(<MemoryRouter initialEntries={['/signals/sig-1']}><Routes><Route path="/signals/:signalId" element={<SignalDetailPage />} /></Routes></MemoryRouter>); }

beforeEach(() => {
  mockApi.signalDiagnostics.mockResolvedValue({ scan: null, stored_wait_evaluations: 0 });
  mockApi.signalAnalytics.mockResolvedValue({ forward: { total_observed_signals: 0, active_unresolved: 0, target_reached: 0, stopped_out: 0, expired: 0, invalidated: 0, excursion: { target1_touched: 0, target2_touched: 0, target3_touched: 0, average_mfe_r: null, average_mae_r: null }, sample_quality: { reliable: false, note: '' } }, legacy_unversioned: { total_observed_signals: 0, signals: [] }, historical_backtest: { closed_trades: 0, target_reached: 0, stopped_out: 0, gross_expectancy_r: 0, net_expectancy_r: 0, mfe_mean_r: 0, mae_mean_r: 0, label: '', note: '', period: { first_signal: '', last_signal: '' }, symbols: 0, signals: 0, stop_out_rate: 0, win_rate: 0, cost_r: 0, cost_model: '', execution_model: '' } } as any);
  mockApi.marketQuotes.mockResolvedValue({ checked_at: '2026-11-24T10:00:05Z', items: [
    { symbol: 'BTC/USDT', market: 'crypto', price: 65000, bid: 64999, ask: 65001, change_pct: 0.8, source: 'binance_spot', timestamp: '2026-11-24T10:00:00Z', received_at: '2026-11-24T10:00:05Z', is_stale: false, status: 'live', reason: null },
  ] });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('signal history workspace', () => {
  it('requests bounded pages and advances pagination', async () => {
    mockApi.signals.mockResolvedValueOnce({ ...page([signal], 26), limit: 25, offset: 0 })
      .mockResolvedValueOnce({ items: [], limit: 25, offset: 25, total: 26 });
    history();
    expect(await screen.findByText('BTC/USDT')).toBeInTheDocument();
    expect(mockApi.signals.mock.calls[0]?.[0]).toMatchObject({ limit: 25, offset: 0 });
    fireEvent.click(screen.getByRole('button', { name: 'Next →' }));
    await waitFor(() => expect(mockApi.signals).toHaveBeenCalledTimes(2));
    expect(mockApi.signals.mock.calls[1]?.[0]).toMatchObject({ limit: 25, offset: 25 });
  });

  it('applies direction, lifecycle, symbol, market and date filters and resets pagination', async () => {
    mockApi.signals.mockResolvedValue(page());
    history();
    await screen.findByText('BTC/USDT');
    fireEvent.change(screen.getByLabelText('Direction filter'), { target: { value: 'SHORT' } });
    fireEvent.change(screen.getByLabelText('Lifecycle status filter'), { target: { value: 'expired' } });
    fireEvent.change(screen.getByLabelText('Symbol filter'), { target: { value: 'ETH/USD' } });
    fireEvent.change(screen.getByLabelText('Market type filter'), { target: { value: 'forex' } });
    fireEvent.change(screen.getByLabelText('Created from'), { target: { value: '2026-01-02' } });
    fireEvent.change(screen.getByLabelText('Created through'), { target: { value: '2026-01-04' } });
    await waitFor(() => expect(mockApi.signals).toHaveBeenLastCalledWith(expect.objectContaining({
      direction: 'SHORT', status: 'expired', symbol: 'ETH/USD', market_type: 'forex',
      from: '2026-01-02T00:00:00Z', until: '2026-01-05T00:00:00.000Z', offset: 0, limit: 25,
    }), expect.objectContaining({ signal: expect.any(AbortSignal) })));
  });

  it('switches between Live Signals and Historical Signals views', async () => {
    mockApi.signals.mockResolvedValue(page());
    history();
    await screen.findByText('BTC/USDT');
    expect(mockApi.signals.mock.calls[0]?.[0]).toMatchObject({ view: 'live', offset: 0, limit: 25 });
    fireEvent.click(screen.getByRole('tab', { name: 'Historical Signals' }));
    await waitFor(() => expect(mockApi.signals).toHaveBeenLastCalledWith(
      expect.objectContaining({ view: 'history', offset: 0, limit: 25 }),
      expect.objectContaining({ signal: expect.any(AbortSignal) })));
    expect(screen.getByRole('tab', { name: 'Historical Signals' })).toHaveAttribute('aria-selected', 'true');
  });

  it('renders empty, unavailable and malformed response states', async () => {
    mockApi.signals.mockResolvedValueOnce(page([], 0));
    history();
    expect(await screen.findByText('No actionable signals right now. Market conditions do not meet entry criteria.')).toBeInTheDocument();
    mockApi.signals.mockRejectedValueOnce(new Error('unavailable'));
    const next = render(<MemoryRouter initialEntries={['/signals']}><SignalsPage /></MemoryRouter>);
    expect(await next.findByText('Could not load signal history')).toBeInTheDocument();
    next.unmount();
    mockApi.signals.mockRejectedValueOnce(new Error('The API response did not match the expected schema.'));
    const malformed = render(<MemoryRouter initialEntries={['/signals']}><SignalsPage /></MemoryRouter>);
    expect(await malformed.findByText('The API response did not match the expected schema.')).toBeInTheDocument();
  });

  it('renders aggregate scan coverage and per-condition pass/fail counts', async () => {
    mockApi.signalDiagnostics.mockResolvedValue({ stored_wait_evaluations: 54, scan: {
      started_at: '2026-11-24T10:00:00Z', completed_at: '2026-11-24T10:05:00Z',
      universe_size: 4, crypto_targets: 4, forex_targets: 0, universe_supported: 4, universe_stale: false,
      discovery_error: null, attempted: 4, successfully_scanned: 4, generated: 1, rejected: 3,
      skipped: 0, failed: 0, market_closed: 0, budget_denied: 0, cooldown: 0,
      failed_symbols: [], skipped_symbols: [],
      assets_scanned: 4, actionable: 1, rejected_candidates: 3, unavailable_assets: 0,
      condition_stats: {
        trend_1h: { label: '1H trend', passed: 2, failed: 2, not_evaluated: 0 },
        confirmation_15m: { label: '15M confirmation', passed: 1, failed: 1, not_evaluated: 2 },
      },
    } });
    mockApi.signals.mockResolvedValue(page([], 0));
    history();
    expect(await screen.findByText('TOTAL SCANNED')).toBeInTheDocument();
    expect(screen.getByText('1H trend')).toBeInTheDocument();
    expect(screen.getByText('54 legacy WAIT evaluations')).toBeInTheDocument();
  });

  it('requests WAIT decisions only when the user asks for them', async () => {
    mockApi.signals.mockResolvedValue(page());
    history();
    await screen.findByText('BTC/USDT');
    expect(mockApi.signals.mock.calls[0]?.[0]?.include_wait).toBeUndefined();
    fireEvent.change(screen.getByLabelText('Direction filter'), { target: { value: 'WAIT' } });
    await waitFor(() => expect(mockApi.signals).toHaveBeenLastCalledWith(
      expect.objectContaining({ direction: 'WAIT', offset: 0 }),
      expect.objectContaining({ signal: expect.any(AbortSignal) })));
  });

  it('ignores late results from an obsolete filter request', async () => {
    let resolveOld!: (value: ReturnType<typeof page>) => void;
    mockApi.signals.mockImplementationOnce(() => new Promise((resolve) => { resolveOld = resolve; }))
      .mockResolvedValueOnce(page([{ ...signal, signal_id: 'sig-new', symbol: 'ETH/USDT' }], 1));
    history();
    await waitFor(() => expect(mockApi.signals).toHaveBeenCalledTimes(1));
    fireEvent.change(screen.getByLabelText('Direction filter'), { target: { value: 'LONG' } });
    expect(await screen.findByText('ETH/USDT')).toBeInTheDocument();
    resolveOld(page([{ ...signal, symbol: 'OLD/USDT' }], 1));
    await waitFor(() => expect(screen.queryByText('OLD/USDT')).not.toBeInTheDocument());
  });
});

describe('signal detail workspace', () => {
  it('shows signal detail and chronological lifecycle events with nullable WAIT plan', async () => {
    mockApi.signalDetail.mockResolvedValue({ signal, publication: null, events: [event('later', '2026-11-24T12:00:00Z', 'expired'), event('first', '2026-11-24T10:00:00Z', 'created')] });
    detail();
    expect(await screen.findByText('BTC/USDT')).toBeInTheDocument();
    expect(screen.getByText('No entry or risk plan is recorded for this WAIT signal.')).toBeInTheDocument();
    expect(screen.getByText(/Event times are market times/)).toBeInTheDocument();
    const titles = screen.getAllByText(/created|expired/).map((node) => node.textContent);
    expect(titles[0]).toContain('created');
    expect(titles[1]).toContain('expired');
    expect(screen.getByText('Momentum confirmation unavailable')).toBeInTheDocument();
    expect(screen.getAllByText('binance_spot').length).toBeGreaterThan(0);
    expect(await screen.findByRole('heading', { name: 'Latest provider value' }, { timeout: 5000 })).toBeInTheDocument();
    expect(await screen.findByText('65,000', {}, { timeout: 5000 })).toBeInTheDocument();
    expect(mockApi.marketQuotes).toHaveBeenCalledWith(['BTC/USDT'], 'crypto', expect.anything());
  });

  it('shows the contextual engine reasoning for contextual signals', async () => {
    const contextualSignal: SignalRecord = {
      ...signal, strategy_name: 'contextual_market_analysis_v1',
      reasons: ['4h and 1h agree on a bullish direction.',
        'The evidence balance is a count of recorded readings, not a probability.'],
    };
    mockApi.signalDetail.mockResolvedValue({ signal: contextualSignal, publication: null, events: [] });
    detail();
    expect(await screen.findByRole('heading', { name: 'Contextual reasoning' })).toBeInTheDocument();
    expect(screen.getByText('4h and 1h agree on a bullish direction.')).toBeInTheDocument();
  });

  it('separates the market event time from delayed backend detection', async () => {
    const stopped: LifecycleEvent = {
      event_id: 'stop', signal_id: 'sig-1', event_type: 'stopped_out',
      occurred_at: '2026-11-24T23:30:00Z', detected_at: '2026-11-25T07:09:00Z',
      candle_key: 'binance_spot|BTC/USDT|15m|2026-11-24T23:15:00Z',
      details: { trigger_rule: 'completed_15m_low_at_or_below_stop' },
    };
    mockApi.signalDetail.mockResolvedValue({ signal, publication: null, events: [stopped] });
    detail();
    expect(await screen.findByText(/the backend detected it/)).toHaveTextContent(/459 min later/);
  });

  it('shows API not-found detail state', async () => {
    mockApi.signalDetail.mockRejectedValue(new ApiError('Not found', 'http', 404));
    detail();
    expect(await screen.findByText('Signal not found')).toBeInTheDocument();
  });
});
