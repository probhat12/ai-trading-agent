import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api, ApiError } from '../api/client';
import type { LifecycleEvent, SignalRecord } from '../api/contracts';
import { SignalsPage } from '../pages/SignalsPage';
import { SignalDetailPage } from '../pages/SignalDetailPage';

vi.mock('../api/client', () => ({
  api: { signals: vi.fn(), signalDetail: vi.fn() },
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
  event_id: id, signal_id: 'sig-1', event_type, occurred_at, candle_key: null, details: {},
});
const page = (items: SignalRecord[] = [signal], total = items.length) => ({ items, limit: 25, offset: 0, total });
function history() { return render(<MemoryRouter initialEntries={['/signals']}><SignalsPage /></MemoryRouter>); }
function detail() { return render(<MemoryRouter initialEntries={['/signals/sig-1']}><Routes><Route path="/signals/:signalId" element={<SignalDetailPage />} /></Routes></MemoryRouter>); }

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

  it('renders empty, unavailable and malformed response states', async () => {
    mockApi.signals.mockResolvedValueOnce(page([], 0));
    history();
    expect(await screen.findByText('No signals match these filters')).toBeInTheDocument();
    mockApi.signals.mockRejectedValueOnce(new Error('unavailable'));
    const next = render(<MemoryRouter initialEntries={['/signals']}><SignalsPage /></MemoryRouter>);
    expect(await next.findByText('Could not load signal history')).toBeInTheDocument();
    next.unmount();
    mockApi.signals.mockRejectedValueOnce(new Error('The API response did not match the expected schema.'));
    const malformed = render(<MemoryRouter initialEntries={['/signals']}><SignalsPage /></MemoryRouter>);
    expect(await malformed.findByText('The API response did not match the expected schema.')).toBeInTheDocument();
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
    mockApi.signalDetail.mockResolvedValue({ signal, events: [event('later', '2026-11-24T12:00:00Z', 'expired'), event('first', '2026-11-24T10:00:00Z', 'created')] });
    detail();
    expect(await screen.findByText('BTC/USDT')).toBeInTheDocument();
    expect(screen.getByText('No entry or risk plan is recorded for this WAIT signal.')).toBeInTheDocument();
    expect(screen.getByText(/Only events returned by the API appear here/)).toBeInTheDocument();
    const titles = screen.getAllByText(/created|expired/).map((node) => node.textContent);
    expect(titles[0]).toContain('created');
    expect(titles[1]).toContain('expired');
    expect(screen.getByText('Momentum confirmation unavailable')).toBeInTheDocument();
    expect(screen.getAllByText('binance_spot').length).toBeGreaterThan(0);
  });

  it('shows API not-found detail state', async () => {
    mockApi.signalDetail.mockRejectedValue(new ApiError('Not found', 'http', 404));
    detail();
    expect(await screen.findByText('Signal not found')).toBeInTheDocument();
  });
});
