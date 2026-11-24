import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { App } from '../app/App';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    instruments: vi.fn(), cryptoTop: vi.fn(), latestSignals: vi.fn(), signals: vi.fn(), signalDetail: vi.fn(), marketStatus: vi.fn(), newsStatus: vi.fn(), marketSnapshots: vi.fn(),
  },
  ApiError: class ApiError extends Error { constructor(message: string) { super(message); } },
}));

const mocks = vi.mocked(api);
const bitcoin = { instrument_id: 'coingecko:bitcoin', asset_class: 'crypto' as const, name: 'Bitcoin', symbol: 'BTC',
  rank: 1, market_cap: null, current_price: 64000, volume_24h: null, change_24h_percent: null, image_url: null,
  base: null, quote: null, provider: 'coingecko', provider_symbol: null, availability: 'discoverable',
  availability_reason: null, market_data_available: false, data_status: 'indicative', last_reference_refresh: '2026-11-24T00:00:00Z', freshness_at: '2026-11-24T00:00:00Z' };
function renderAt(path = '/') {
  return render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
}

afterEach(() => { cleanup(); vi.clearAllMocks(); });

describe('dashboard foundation routes and states', () => {
  it('navigates to the dashboard and placeholder routes from primary navigation', async () => {
    mocks.instruments.mockResolvedValue([]);
    mocks.cryptoTop.mockResolvedValue([]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    renderAt();
    fireEvent.click(screen.getAllByRole('link', { name: 'Signals' })[0]!);
    expect(await screen.findByRole('heading', { name: 'Signals' })).toBeInTheDocument();
    expect(await screen.findByText('No signals match these filters')).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('link', { name: 'News' })[0]!);
    expect(await screen.findByRole('heading', { name: 'News intelligence' })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('link', { name: 'Analytics' })[0]!);
    expect(await screen.findByRole('heading', { name: 'Signal analytics' })).toBeInTheDocument();
  }, 15000);

  it('shows loading and then an empty signal state', async () => {
    mocks.instruments.mockResolvedValue([]);
    mocks.cryptoTop.mockResolvedValue([]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    renderAt();
    expect(screen.getByText('Connecting to market services')).toBeInTheDocument();
    expect(await screen.findByText('No signals recorded yet')).toBeInTheDocument();
  });

  it('renders service errors and offers a retry', async () => {
    mocks.instruments.mockRejectedValue(new Error('offline'));
    mocks.cryptoTop.mockRejectedValue(new Error('offline'));
    mocks.latestSignals.mockRejectedValue(new Error('offline'));
    mocks.marketStatus.mockRejectedValue(new Error('offline'));
    mocks.newsStatus.mockRejectedValue(new Error('offline'));
    renderAt();
    expect(await screen.findByText('Dashboard is offline')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });

  it('shows Binance live snapshot separately from indicative discovery and labels stale data', async () => {
    mocks.instruments.mockResolvedValue([bitcoin]);
    mocks.cryptoTop.mockResolvedValue([bitcoin]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    mocks.marketSnapshots.mockResolvedValue([{ instrument_id: bitcoin.instrument_id, exchange_symbol: 'BTCUSDT', last_price: 65000,
      price_change_24h: 200, price_change_percent_24h: 0.31, high_24h: 66000, low_24h: 64000,
      base_volume_24h: 10, quote_volume_24h: 650000, provider_timestamp: '2026-11-24T00:00:00Z',
      fetched_at: '2026-11-24T00:00:10Z', status: 'stale', freshness_seconds: 20, reason: 'cached' }]);
    renderAt();
    expect(await screen.findByText('BINANCE SPOT · BTCUSDT')).toBeInTheDocument();
    expect(screen.getByText('STALE CACHE')).toBeInTheDocument();
    expect(screen.getByText('COINGECKO · INDICATIVE')).toBeInTheDocument();
  });

  it('shows an unavailable snapshot state without substituting the discovery price', async () => {
    mocks.instruments.mockResolvedValue([bitcoin]);
    mocks.cryptoTop.mockResolvedValue([bitcoin]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    mocks.marketSnapshots.mockRejectedValue(new Error('snapshot service offline'));
    renderAt();
    expect(await screen.findByText('Live snapshot unavailable')).toBeInTheDocument();
    expect(screen.getByText(/Live Binance snapshots unavailable/)).toBeInTheDocument();
  });

  it('renders the dashboard while a slow snapshot request is still pending', async () => {
    mocks.instruments.mockResolvedValue([bitcoin]);
    mocks.cryptoTop.mockResolvedValue([bitcoin]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null });
    mocks.marketSnapshots.mockReturnValue(new Promise(() => {}));
    renderAt();
    expect(await screen.findByRole('heading', { name: 'Latest signals' })).toBeInTheDocument();
    expect(screen.getByText('Loading live snapshot…')).toBeInTheDocument();
  });
});
