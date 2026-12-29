import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { MarketCollectionResponse, ScannerResponse } from '../api/contracts';
import { ScannerPage } from '../pages/ScannerPage';

vi.mock('../api/client', () => ({ api: { scanner: vi.fn(), marketCollection: vi.fn() } }));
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

function collection(overrides: Partial<MarketCollectionResponse> = {}): MarketCollectionResponse {
  return {
    checked_at: '2026-01-01T00:10:00Z',
    status: 'available',
    is_stale: false,
    data_age_seconds: 120,
    last_error_type: null,
    coverage: {
      instruments: 5, as_of: '2026-01-01T00:10:00Z',
      classes: {
        crypto: { instruments: 3, collected: 2, partial: 0, unavailable: 1, stale: 0, failed: 0 },
        forex: { instruments: 1, collected: 0, partial: 0, unavailable: 1, stale: 0, failed: 0 },
        metals: { instruments: 1, collected: 1, partial: 0, unavailable: 0, stale: 0, failed: 0 },
      },
    },
    latest_cycle: {
      cycle_id: 'cycle-1', started_at: '2026-01-01T00:09:30Z',
      completed_at: '2026-01-01T00:09:58Z', attempted: 5, collected: 3,
      unavailable: 2, failed: 0, skipped: 0, crypto_collected: 2, forex_collected: 0,
      metals_collected: 1, universe_discovered: 100, universe_supported: 51, error_type: null,
    },
    items: [],
    note: 'Market collection stores derived metrics. It is not a signal.',
    ...overrides,
  };
}

beforeEach(() => {
  apiMock.scanner.mockResolvedValue(response());
  apiMock.marketCollection.mockResolvedValue(collection());
});
afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('multi-market scanner', () => {
  it('shows per-market coverage and one labelled row per instrument', async () => {
    render(<ScannerPage />);
    expect(await screen.findByRole('heading', { name: 'Scanner' })).toBeInTheDocument();
    const cryptoCollection = await screen.findByLabelText('Crypto collection coverage');
    expect(within(cryptoCollection).getByText('COLLECTED').parentElement).toHaveTextContent('2');
    expect(await screen.findByText(/universe 51\/100 supported/)).toBeInTheDocument();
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

  it('shows the empty collection state before any data is collected', async () => {
    apiMock.marketCollection.mockResolvedValue(collection({
      status: 'empty', is_stale: false, latest_cycle: null,
      coverage: { instruments: 0, as_of: '2026-01-01T00:10:00Z', classes: {} },
    }));
    render(<ScannerPage />);
    expect(await screen.findByText('No market data collected yet')).toBeInTheDocument();
    expect(screen.getByText('No data yet')).toBeInTheDocument();
  });

  it('shows a stale warning and the last collection error', async () => {
    apiMock.marketCollection.mockResolvedValue(collection({
      status: 'stale', is_stale: true, last_error_type: 'StaleMarketData',
    }));
    render(<ScannerPage />);
    expect(await screen.findByText(/Market data is stale/)).toBeInTheDocument();
    expect(screen.getByText(/Last collection error: StaleMarketData/)).toBeInTheDocument();
  });

  it('explains degraded collection by affected optional market categories', async () => {
    apiMock.marketCollection.mockResolvedValue(collection({
      status: 'degraded',
      last_error_type: 'ValueError',
      last_error_message: 'Twelve Data requires TWELVEDATA_API_KEY',
      affected_categories: ['forex', 'metals'],
      status_detail: 'Affected market categories: forex, metals (optional providers).',
      categories: {
        crypto: { instruments: 3, collected: 2, partial: 0, unavailable: 1, stale: 0,
          failed: 0, status: 'available', optional: false, affected: false, last_error: null },
        forex: { instruments: 1, collected: 0, partial: 0, unavailable: 0, stale: 0,
          failed: 1, status: 'degraded', optional: true, affected: true,
          last_error: 'Twelve Data requires TWELVEDATA_API_KEY' },
        metals: { instruments: 1, collected: 1, partial: 0, unavailable: 0, stale: 0,
          failed: 0, status: 'available', optional: true, affected: false, last_error: null },
      },
      coverage: {
        instruments: 5, historical_instruments: 1, as_of: '2026-01-01T00:10:00Z',
        classes: {
          crypto: { instruments: 3, collected: 2, partial: 0, unavailable: 1, stale: 0, failed: 0 },
          forex: { instruments: 1, collected: 0, partial: 0, unavailable: 0, stale: 0, failed: 1 },
          metals: { instruments: 1, collected: 1, partial: 0, unavailable: 0, stale: 0, failed: 0 },
        },
      },
    }));
    render(<ScannerPage />);
    expect(await screen.findByText(/Affected market categories: forex, metals/)).toBeInTheDocument();
    expect(screen.getByText(/Historical inactive rows not counted: 1/)).toBeInTheDocument();
    expect(screen.getByText(/Latest collection message: Twelve Data requires TWELVEDATA_API_KEY/)).toBeInTheDocument();
    const crypto = screen.getByLabelText('Crypto collection coverage');
    expect(within(crypto).getByText('available')).toBeInTheDocument();
    const forex = screen.getByLabelText('Forex collection coverage');
    expect(within(forex).getByText('degraded')).toBeInTheDocument();
  });

  it('reports collection loading failure without hiding scanner results', async () => {
    apiMock.marketCollection.mockRejectedValue(new Error('HTTP 503'));
    render(<ScannerPage />);
    expect(await screen.findByText('Market collection unavailable')).toBeInTheDocument();
    expect(screen.getByText('HTTP 503')).toBeInTheDocument();
    expect(await screen.findByRole('table')).toBeInTheDocument();
  });

  it('renders collected metrics and keeps stale and missing values honest', async () => {
    apiMock.marketCollection.mockResolvedValue(collection({
      items: [
        { market_type: 'crypto', symbol: 'BTC/USDT', asset_class: 'crypto',
          instrument_id: null, provider: 'binance_spot', price: 61750,
          change_24h_percent: 1.8, volume_24h: 12000, volatility_percent: 1.25,
          liquidity_usd: 750000000, candles_as_of: '2026-01-01T00:00:00Z',
          data_age_seconds: 600, status: 'collected', reason: null,
          updated_at: '2026-01-01T00:09:58Z', freshness_seconds: 600 },
        { market_type: 'forex', symbol: 'EUR/USD', asset_class: 'forex',
          instrument_id: null, provider: 'twelvedata_fx', price: 1.0842,
          change_24h_percent: -0.25, volume_24h: null, volatility_percent: null,
          liquidity_usd: null, candles_as_of: '2026-01-01T00:00:00Z',
          data_age_seconds: 600, status: 'partial', reason: 'volume_unavailable',
          updated_at: '2026-01-01T00:09:58Z', freshness_seconds: 600 },
        { market_type: 'crypto', symbol: 'SOL/USDT', asset_class: 'crypto',
          instrument_id: null, provider: 'binance_spot', price: null,
          change_24h_percent: null, volume_24h: null, volatility_percent: null,
          liquidity_usd: null, candles_as_of: null, data_age_seconds: null,
          status: 'unavailable', reason: 'no completed candles',
          updated_at: '2026-01-01T00:09:58Z', freshness_seconds: null },
      ],
    }));
    render(<ScannerPage />);
    const table = await screen.findByRole('table', { name: 'Collected market metrics' });
    const btc = within(table).getByText('BTC/USDT').closest('tr')!;
    expect(within(btc).getByText('Collected')).toBeInTheDocument();
    expect(btc).toHaveTextContent('61,750');
    expect(btc).toHaveTextContent('+1.80%');
    const forex = within(table).getByText('EUR/USD').closest('tr')!;
    expect(within(forex).getByText('Partial')).toBeInTheDocument();
    // Missing provider volume and liquidity stay as a dash, never zero or estimated.
    expect(within(forex).getAllByText('—').length).toBeGreaterThanOrEqual(3);
    expect(within(forex).getByText('volume unavailable')).toBeInTheDocument();
    const sol = within(table).getByText('SOL/USDT').closest('tr')!;
    expect(within(sol).getByText('Unavailable')).toBeInTheDocument();
    expect(within(sol).getByText('no completed candles')).toBeInTheDocument();
    expect(screen.getByText(/A dash means the provider does not report that value/)).toBeInTheDocument();
  });
});
