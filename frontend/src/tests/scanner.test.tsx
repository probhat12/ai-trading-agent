import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { ScannerResponse } from '../api/contracts';
import { ScannerPage } from '../pages/ScannerPage';

vi.mock('../api/client', () => ({ api: { scanner: vi.fn() } }));
const apiMock = vi.mocked(api);

function response(overrides: Partial<ScannerResponse> = {}): ScannerResponse {
  return {
    checked_at: '2026-01-01T00:10:00Z',
    scan_completed_at: '2026-01-01T00:09:58Z',
    scheduler_configured: true,
    scan: {
      started_at: '2026-01-01T00:09:30Z', completed_at: '2026-01-01T00:09:58Z',
      universe_size: 64, crypto_targets: 57, forex_targets: 7,
      universe_supported: 57, universe_stale: false, discovery_error: null,
      attempted: 57, successfully_scanned: 55, generated: 1, skipped: 2, failed: 0,
      market_closed: 7, budget_denied: 0, cooldown: 0,
      failed_symbols: [], skipped_symbols: [],
    },
    coverage: {
      crypto: { instruments: 3, actionable: 1, rejected: 1, not_published: 0, unavailable: 1 },
      forex: { instruments: 1, actionable: 0, rejected: 0, not_published: 0, unavailable: 1 },
      metals: { instruments: 1, actionable: 0, rejected: 1, not_published: 0, unavailable: 0 },
    },
    items: [
      { symbol: 'BTC/USDT', market_type: 'crypto', asset_class: 'crypto', status: 'generated',
        direction: 'LONG', failed_condition: null, reason: null },
      { symbol: 'ETH/USDT', market_type: 'crypto', asset_class: 'crypto', status: 'rejected',
        direction: 'WAIT', failed_condition: 'confirmation_15m',
        reason: '15m confirmation is incomplete.' },
      { symbol: 'XAUT/USDT', market_type: 'crypto', asset_class: 'metals', status: 'rejected',
        direction: 'WAIT', failed_condition: 'trend_1h', reason: '1h trend is mixed.' },
      { symbol: 'EUR/USD', market_type: 'forex', asset_class: 'forex', status: 'market_closed',
        direction: null, failed_condition: null, reason: null },
      { symbol: 'LEO', market_type: 'crypto', asset_class: 'crypto', status: 'unavailable',
        direction: null, failed_condition: null, reason: 'no verified Binance Spot pair' },
    ],
    truncated: false,
    note: 'Scanner rows are analysis results, not trading signals.',
    ...overrides,
  };
}

beforeEach(() => {
  apiMock.scanner.mockResolvedValue(response());
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('multi-market scanner', () => {
  it('shows per-market coverage and one labelled row per instrument', async () => {
    render(<ScannerPage />);
    expect(await screen.findByRole('heading', { name: 'Scanner' })).toBeInTheDocument();
    const cryptoCoverage = await screen.findByLabelText('CRYPTO scan coverage');
    expect(within(cryptoCoverage).getByText('ACTIONABLE').parentElement).toHaveTextContent('1');
    expect(within(cryptoCoverage).getByText('UNAVAILABLE').parentElement).toHaveTextContent('1');

    const table = screen.getByRole('table');
    expect(within(table).getByText('BTC/USDT')).toBeInTheDocument();
    expect(within(table).getByText('Actionable')).toBeInTheDocument();
    expect(within(table).getAllByText('Rejected')).toHaveLength(2);
    expect(within(table).getByText('Market closed')).toBeInTheDocument();
    expect(within(table).getByText('confirmation 15m')).toBeInTheDocument();
    expect(within(table).getByText('no verified Binance Spot pair')).toBeInTheDocument();
    // Precious metals are a distinct class, never plain crypto.
    expect(within(table).getByText('Precious metals')).toBeInTheDocument();
    expect(screen.getByText(/not trading signals/i)).toBeInTheDocument();
  });

  it('filters to one market through the API', async () => {
    render(<ScannerPage />);
    await screen.findByRole('table');
    fireEvent.change(screen.getByLabelText('MARKET'), { target: { value: 'metals' } });
    await screen.findByRole('table');
    expect(apiMock.scanner).toHaveBeenLastCalledWith('metals');
    const table = screen.getByRole('table');
    expect(within(table).getByText('XAUT/USDT')).toBeInTheDocument();
    expect(within(table).queryByText('BTC/USDT')).not.toBeInTheDocument();
  });

  it('explains an honest empty state before any scan is recorded', async () => {
    apiMock.scanner.mockResolvedValue(response({
      scan: null, scan_completed_at: null, items: [],
      coverage: {
        crypto: { instruments: 0, actionable: 0, rejected: 0, not_published: 0, unavailable: 0 },
        forex: { instruments: 0, actionable: 0, rejected: 0, not_published: 0, unavailable: 0 },
        metals: { instruments: 0, actionable: 0, rejected: 0, not_published: 0, unavailable: 0 },
      },
    }));
    render(<ScannerPage />);
    expect(await screen.findByText('No completed scan yet')).toBeInTheDocument();
    expect(screen.queryByRole('table')).not.toBeInTheDocument();
  });

  it('reports an unavailable scan without inventing rows and offers a retry', async () => {
    apiMock.scanner.mockRejectedValue(new Error('The API returned HTTP 503.'));
    render(<ScannerPage />);
    expect(await screen.findByText('Scanner results unavailable')).toBeInTheDocument();
    expect(screen.getByText('The API returned HTTP 503.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });
});
