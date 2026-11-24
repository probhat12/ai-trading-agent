import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { api } from '../api/client';
import type { SignalRecord } from '../api/contracts';
import { AnalyticsPage } from '../pages/AnalyticsPage';
import { summarizeSignals } from '../pages/analytics';

vi.mock('../api/client', () => ({
  api: { signals: vi.fn() },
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
    expect(screen.queryByText(/\d+\.\d%/)).not.toBeInTheDocument();
    expect(screen.getByText('— · n=2')).toBeInTheDocument();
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
