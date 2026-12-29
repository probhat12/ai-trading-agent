import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { App } from '../app/App';
import { api } from '../api/client';
import type { Instrument } from '../api/contracts';

vi.mock('../api/client', () => ({
  api: {
    authSession: vi.fn(), authLogin: vi.fn(), authLogout: vi.fn(),
    instruments: vi.fn(), cryptoTop: vi.fn(), cryptoSearch: vi.fn(), cryptoResolution: vi.fn(), cryptoListings: vi.fn(),
    latestSignals: vi.fn(), signals: vi.fn(), signalDiagnostics: vi.fn(), signalDetail: vi.fn(), signalAnalytics: vi.fn(), marketStatus: vi.fn(), marketMovers: vi.fn(), marketCollection: vi.fn(), newsStatus: vi.fn(), newsEvents: vi.fn(), operationalHealth: vi.fn(), marketSnapshots: vi.fn(), marketQuotes: vi.fn(),
    predictions: vi.fn(), horizonPredictions: vi.fn(),
  },
  ApiError: class ApiError extends Error { constructor(message: string) { super(message); } },
}));

const mocks = vi.mocked(api);
const localValues = new Map<string, string>();
const localStore = {
  get length() { return localValues.size; },
  clear: () => localValues.clear(),
  getItem: (key: string) => localValues.get(key) ?? null,
  key: (index: number) => [...localValues.keys()][index] ?? null,
  removeItem: (key: string) => { localValues.delete(key); },
  setItem: (key: string, value: string) => { localValues.set(key, String(value)); },
} as Storage;
const bitcoin = { instrument_id: 'coingecko:bitcoin', asset_class: 'crypto' as const, name: 'Bitcoin', symbol: 'BTC',
  rank: 1, market_cap: null, current_price: 64000, volume_24h: null, change_24h_percent: null, image_url: null,
  base: null, quote: null, provider: 'coingecko', provider_symbol: null, availability: 'discoverable',
  availability_reason: null, market_data_available: false, data_status: 'indicative', last_reference_refresh: '2026-11-24T00:00:00Z', freshness_at: '2026-11-24T00:00:00Z' };
function renderAt(path = '/') {
  return render(<MemoryRouter initialEntries={[path]}><App /></MemoryRouter>);
}

const healthPayload = { checked_at: '2026-01-01T00:00:00Z', backend: { status: 'healthy' },
  databases: { authentication: 'available', signals: 'available', market_snapshots: 'available', news: 'available', whales: 'available' },
  jobs: { signals: { enabled: false, running: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, last_completed_at: null, last_signal_generation_at: null, last_error_type: null, cycle_count: 0, failed_instrument_count: 0, notification_failure_count: 0, last_cycle: null },
    news: { enabled: false, running: false, scheduler_status: 'disabled', availability: 'disabled', last_success_at: null, result_age_seconds: null, is_stale: false, last_error_type: null },
    whales: { enabled: false, running: false, availability: 'disabled', last_error_type: null, exchanges: [] },
    market_snapshots: { mode: 'on_demand', status: 'never_successful', last_success_at: null, last_attempt_at: null, result_age_seconds: null, cached_symbol_count: 0, symbols_with_last_error: 0 },
    predictions: { enabled: true, availability: 'running', mode: 'scheduler+on_demand', refresh_interval_seconds: 300, scheduler: null, stored: 57, horizon_stored: 171,
      last_refresh: { checked_at: '2026-01-01T00:00:00Z', updated: 57, skipped: 0, failed: 0, total: 57, last_error_type: null },
      last_horizon_refresh: { checked_at: '2026-01-01T00:00:00Z', updated: 57, skipped: 0, failed: 0, total: 57, last_error_type: null },
      last_horizon_evaluation: { pending: 0, evaluated: 0, unavailable: 0, still_pending: 0, fetch_failed: 0 },
      calibration_available: false, calibration_generated_at: null },
    market_collection: { mode: 'scheduler', status: 'degraded', last_success_at: '2026-01-01T00:00:00Z', last_attempt_at: '2026-01-01T00:00:00Z', result_age_seconds: 30,
      collected_count: 57, partial_count: 0, stale_count: 0, failed_count: 8, unavailable_count: 0,
      universe_discovered: 100, universe_supported: 57, stale_after_seconds: 900, is_stale: false,
      last_error_type: 'ValueError', enabled: true, running: true, availability: 'degraded', recorded_count: 57 } },
  market_data: { source_status_counts: { available: 0, stale: 0, unavailable: 0 } } };

beforeEach(() => {
  localValues.clear();
  Object.defineProperty(window, 'localStorage', { configurable: true, value: localStore });
  mocks.authSession.mockResolvedValue({ user: { user_id: 'admin-1', username: 'test-admin', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' }, csrf_token: 'test-csrf' });
  mocks.authLogout.mockResolvedValue(true);
  mocks.operationalHealth.mockResolvedValue(healthPayload);
  mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
  mocks.newsEvents.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
  mocks.signalDiagnostics.mockResolvedValue({ scan: null, stored_wait_evaluations: 0 });
  mocks.signalAnalytics.mockRejectedValue(new Error('analytics unavailable in app test'));
  mocks.marketMovers.mockResolvedValue({ as_of: '2026-01-01T00:00:00Z', universe_size: 100, supported_count: 100, stale: false, error: null, note: 'Market movers are ranking context, not trade signals.', gainers: [], losers: [] });
  mocks.marketQuotes.mockResolvedValue({ checked_at: '2026-01-01T00:00:02Z', items: [
    { symbol: 'BTC/USDT', market: 'crypto', price: 65000, bid: 64999.5, ask: 65000.5, change_pct: 1.2, source: 'binance_spot', timestamp: '2026-01-01T00:00:00Z', received_at: '2026-01-01T00:00:02Z', is_stale: false, status: 'live', reason: null },
    { symbol: 'EUR/USD', market: 'forex', price: 1.0842, bid: null, ask: null, change_pct: null, source: 'twelvedata_fx', timestamp: null, received_at: null, is_stale: true, status: 'unavailable', reason: 'The forex market is closed; no provider request was made.' },
  ] });
  mocks.marketCollection.mockResolvedValue({ checked_at: '2026-01-01T00:00:00Z', status: 'available', is_stale: false, data_age_seconds: 30, last_error_type: null,
    coverage: { instruments: 1, as_of: '2026-01-01T00:00:00Z', classes: { crypto: { instruments: 1, collected: 1, partial: 0, unavailable: 0, stale: 0, failed: 0 } } },
    latest_cycle: null, note: 'Collected from scheduler candles.',
    items: [{ market_type: 'crypto', symbol: 'BTC/USDT', asset_class: 'crypto', instrument_id: 'binance:BTC-USDT', provider: 'binance_spot', price: 65000, change_24h_percent: 1.2, volume_24h: 1000000, volatility_percent: 2.5, liquidity_usd: 5000000, candles_as_of: '2026-01-01T00:00:00Z', data_age_seconds: 30, status: 'collected', reason: null, updated_at: '2026-01-01T00:00:00Z', freshness_seconds: 30 }] });
  mocks.cryptoTop.mockResolvedValue([]);
  mocks.predictions.mockResolvedValue({ items: [], count: 0, benchmarks: ['BTC/USDT', 'ETH/USDT'], last_updated: null, calibration: { generated_at: null, symbols: [], available: false }, note: 'Not trading signals.' });
  mocks.horizonPredictions.mockResolvedValue({ items: [], count: 0, symbols: [], benchmarks: ['BTC/USDT', 'ETH/USDT'], horizons: ['1h', '4h', '24h'], model_version: 'v1', strategy_version: 'frozen', probability: { available: false, note: 'Not calibrated.' }, note: 'Not trading signals.' });
});
afterEach(() => { cleanup(); localValues.clear(); vi.clearAllMocks(); });

function setDashboardDefaults() {
  Object.defineProperty(window, 'localStorage', { configurable: true, value: localStore });
  mocks.instruments.mockResolvedValue([]);
  mocks.cryptoTop.mockResolvedValue([]);
  mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
  mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
  mocks.marketStatus.mockResolvedValue({ items: [] });
  mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
  mocks.marketMovers.mockResolvedValue({ as_of: '2026-01-01T00:00:00Z', universe_size: 100, supported_count: 100, stale: false, error: null, note: 'Market movers are ranking context, not trade signals.', gainers: [], losers: [] });
  mocks.signalDiagnostics.mockResolvedValue({ scan: null, stored_wait_evaluations: 0 });
  mocks.signalAnalytics.mockRejectedValue(new Error('analytics unavailable in app test'));
}

describe('dashboard foundation routes and states', () => {
  it('navigates to the dashboard and news routes from primary navigation', async () => {
    mocks.instruments.mockResolvedValue([]);
    mocks.cryptoTop.mockResolvedValue([]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
    renderAt();
    await screen.findAllByRole('link', { name: 'Signals' });
    fireEvent.click(screen.getAllByRole('link', { name: 'Signals' })[0]!);
    expect(await screen.findByRole('heading', { name: 'Latest signals' })).toBeInTheDocument();
    expect(await screen.findByText('No actionable signals right now. Market conditions do not meet entry criteria.')).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('link', { name: 'News' })[0]!);
    expect(await screen.findByRole('heading', { name: 'News intelligence' })).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole('link', { name: 'Analytics' })[0]!);
    expect(await screen.findByRole('heading', { name: 'Signal analytics' })).toBeInTheDocument();
  }, 15000);

  it('shows backend health separately from disabled data jobs', async () => {
    setDashboardDefaults();
    renderAt();
    expect(await screen.findByRole('heading', { name: 'Application and provider health' }, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByText('never successful')).toBeInTheDocument();
    expect(screen.getByText('signals: available')).toBeInTheDocument();
    expect(screen.getByText('57 15m rows · 171 horizon rows')).toBeInTheDocument();
    expect(screen.getByText('57 collected · 8 failed · 0 stale · 0 unavailable')).toBeInTheDocument();
    expect(screen.getByText('Latest collection error: ValueError')).toBeInTheDocument();
  });

  it('marks stale market collection and prediction errors as degraded', async () => {
    setDashboardDefaults();
    mocks.operationalHealth.mockResolvedValue({
      ...healthPayload,
      jobs: {
        ...healthPayload.jobs,
        predictions: {
          ...healthPayload.jobs.predictions,
          availability: 'unavailable',
          last_refresh: { checked_at: '2026-01-01T00:00:00Z', updated: 0, skipped: 0, failed: 57, total: 57, error: 'Timeout' },
        },
        market_collection: {
          ...healthPayload.jobs.market_collection,
          status: 'stale', availability: 'stale', is_stale: true, stale_count: 57, collected_count: 0,
        },
      },
    });
    renderAt();
    expect(await screen.findByText('Collected market data is stale.')).toBeInTheDocument();
    expect(screen.getByText('Latest prediction error: Timeout')).toBeInTheDocument();
    expect(screen.getAllByText('unavailable').length).toBeGreaterThan(0);
  });

  it('shows a recoverable news API error', async () => {
    mocks.newsEvents.mockRejectedValue(new Error('News service unavailable'));
    renderAt('/news');
    expect(await screen.findByText('News events unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('renders news attribution, timestamps, rule labels, and the original source link', async () => {
    mocks.newsEvents.mockResolvedValue({ items: [{ news_id: 'news-1', provider: 'gdelt_doc2', attribution: 'GDELT Project',
      title: 'Bitcoin exchange reports incident', original_url: 'https://publisher.example/report', publisher_domain: 'publisher.example',
      source_published_at: null, timestamp_provenance: 'GDELT observation time; publisher date unavailable',
      gdelt_seen_at: '2026-01-01T00:00:00Z', collected_at: '2026-01-01T00:01:00Z', source_language: 'English', source_country: null,
      category: 'exchange_disruption', importance: 'notable', market_risk: 'elevated', rationale: 'Title includes exchange incident language.',
      rule_confidence: 0.8, freshness_status: 'fresh', evidence_status: 'single_source', event_group_id: null,
      assets: [{ instrument_id: 'coingecko:bitcoin', symbol: 'BTC', matched_phrase: 'Bitcoin', evidence: 'exact_asset_name', rule_confidence: 0.98 }] }], limit: 25, offset: 0, total: 1 });
    renderAt('/news');
    const source = await screen.findByRole('link', { name: /Bitcoin exchange reports incident/ }, { timeout: 5000 });
    expect(source).toHaveAttribute('href', 'https://publisher.example/report');
    expect(await screen.findByText(/GDELT observation time; publisher date unavailable/)).toBeInTheDocument();
    expect(screen.getByText(/BTC \(exact asset name\)/)).toBeInTheDocument();
    expect(screen.getByText(/measured sentiment/i)).toBeInTheDocument();
  });

  it('shows an honest empty state when no news events are stored', async () => {
    mocks.newsEvents.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.authSession.mockResolvedValue({ user: { user_id: 'u1', username: 'viewer-a', role: 'viewer', active: true, created_at: '2026-01-01T00:00:00Z' }, csrf_token: 'csrf-value' });
    renderAt('/news');
    expect(await screen.findByRole('heading', { name: 'News intelligence' })).toBeInTheDocument();
    expect(await screen.findByText('No news events match')).toBeInTheDocument();
  });

  it('shows loading and then an empty signal state', async () => {
    mocks.instruments.mockResolvedValue([]);
    mocks.cryptoTop.mockResolvedValue([]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
    let resolveQuotes: (value: { checked_at: string; items: [] }) => void = () => {};
    mocks.marketQuotes.mockReturnValue(new Promise((resolve) => { resolveQuotes = resolve; }));
    renderAt();
    expect(await screen.findByText('Connecting to market services')).toBeInTheDocument();
    resolveQuotes({ checked_at: '2026-01-01T00:00:02Z', items: [] });
    expect(await screen.findByText('No actionable signals right now. Market conditions do not meet entry criteria.')).toBeInTheDocument();
  });

  it('renders service errors and offers a retry', async () => {
    mocks.instruments.mockRejectedValue(new Error('offline'));
    mocks.cryptoTop.mockRejectedValue(new Error('offline'));
    mocks.latestSignals.mockRejectedValue(new Error('offline'));
    mocks.marketStatus.mockRejectedValue(new Error('offline'));
    mocks.newsStatus.mockRejectedValue(new Error('offline'));
    mocks.operationalHealth.mockRejectedValue(new Error('offline'));
    mocks.marketQuotes.mockRejectedValue(new Error('offline'));
    mocks.marketMovers.mockRejectedValue(new Error('offline'));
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
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
    mocks.marketSnapshots.mockResolvedValue([{ instrument_id: bitcoin.instrument_id, exchange_symbol: 'BTCUSDT', last_price: 65000,
      price_change_24h: 200, price_change_percent_24h: 0.31, high_24h: 66000, low_24h: 64000,
      base_volume_24h: 10, quote_volume_24h: 650000, provider_timestamp: '2026-11-24T00:00:00Z',
      fetched_at: '2026-11-24T00:00:10Z', status: 'stale', freshness_seconds: 20, reason: 'cached' }]);
    renderAt();
    expect(await screen.findByText('BINANCE SPOT · BTCUSDT')).toBeInTheDocument();
    expect(screen.getByText('STALE CACHE')).toBeInTheDocument();
    expect(screen.getByText('COINGECKO · INDICATIVE')).toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: 'Live market quotes' })).toBeInTheDocument();
    expect(screen.getByText('+1.20%')).toBeInTheDocument();
    expect(screen.getByText(/forex market is closed/)).toBeInTheDocument();
  });

  it('shows an unavailable snapshot state without substituting the discovery price', async () => {
    mocks.instruments.mockResolvedValue([bitcoin]);
    mocks.cryptoTop.mockResolvedValue([bitcoin]);
    mocks.latestSignals.mockResolvedValue({ items: [], limit: 5, offset: 0, total: 0 });
    mocks.signals.mockResolvedValue({ items: [], limit: 25, offset: 0, total: 0 });
    mocks.marketStatus.mockResolvedValue({ items: [] });
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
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
    mocks.newsStatus.mockResolvedValue({ provider: 'gdelt_doc2', enabled: false, availability: 'disabled', last_attempt_at: null, last_success_at: null, cached_item_count: 0, result_age_seconds: null, last_error_type: null, next_request_at: null, is_stale: false, stale_after_seconds: 86400 });
    mocks.marketSnapshots.mockReturnValue(new Promise(() => {}));
    renderAt();
    expect(await screen.findByRole('heading', { name: 'Latest signals' })).toBeInTheDocument();
    expect(screen.getByText('Loading live snapshot…')).toBeInTheDocument();
  });

  it('restores canonical IDs, re-resolves status, and batches snapshots only for unique verified instruments', async () => {
    setDashboardDefaults();
    const ethereum = { ...bitcoin, instrument_id: 'coingecko:ethereum', name: 'Ethereum', symbol: 'ETH' } as Instrument;
    const dogecoin = { ...bitcoin, instrument_id: 'coingecko:dogecoin', name: 'Dogecoin', symbol: 'DOGE' } as Instrument;
    const supported = { ...bitcoin, provider: 'binance_spot', provider_symbol: 'BTC/USDT', base: 'BTC', quote: 'USDT', availability: 'supported', market_data_available: true } as Instrument;
    const ambiguous = { ...ethereum, availability: 'discoverable', availability_reason: 'Multiple verified Binance pairs exist.' } as Instrument;
    const unsupported = { ...dogecoin, availability: 'unsupported', availability_reason: 'No verified listing.' } as Instrument;
    const alternateListing = { ...supported, symbol: 'BTC', provider_symbol: 'BTC/USDC', quote: 'USDC' } as Instrument;
    localStore.setItem('signal-desk.instrument-watchlist.v1', JSON.stringify([
      'coingecko:bitcoin|BTC-USDT', 'coingecko:ethereum|ETH-USDT', 'coingecko:dogecoin|DOGE-USDT',
    ]));
    mocks.cryptoResolution.mockImplementation(async (coinId) => coinId === 'bitcoin' ? supported : coinId === 'ethereum' ? ambiguous : unsupported);
    mocks.cryptoListings.mockResolvedValue([supported, alternateListing, { ...supported, instrument_id: 'coingecko:ethereum', provider_symbol: 'ETH/USDT' }, { ...supported, instrument_id: 'coingecko:ethereum', provider_symbol: 'ETH/USDC' }]);
    mocks.marketSnapshots.mockResolvedValue([{ instrument_id: 'coingecko:bitcoin|BTC-USDT', exchange_symbol: 'BTCUSDT', last_price: 65000,
      price_change_24h: 100, price_change_percent_24h: 0.15, high_24h: 66000, low_24h: 64000, base_volume_24h: 1,
      quote_volume_24h: 65000, provider_timestamp: '2026-11-24T00:00:00Z', fetched_at: '2026-11-24T00:00:01Z',
      status: 'fresh', freshness_seconds: 2, reason: null }]);
    renderAt();
    expect(await screen.findByText('FRESH · 2s old')).toBeInTheDocument();
    expect(screen.getByText(/BINANCE SPOT VERIFIED · BTC\/USDT/)).toBeInTheDocument();
    expect(screen.getByText(/BINANCE SPOT VERIFIED · ETH\/USDT/)).toBeInTheDocument();
    expect(screen.getAllByText('UNSUPPORTED').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText(/saved pair DOGE\/USDT is no longer verified/)).toBeInTheDocument();
    expect(mocks.cryptoResolution).not.toHaveBeenCalled();
    expect(mocks.cryptoListings).toHaveBeenCalledWith('ethereum', expect.anything());
    expect(mocks.cryptoListings).toHaveBeenCalledTimes(3);
    expect(mocks.marketSnapshots).toHaveBeenCalledTimes(1);
    expect(mocks.marketSnapshots).toHaveBeenCalledWith(['coingecko:bitcoin|BTC-USDT', 'coingecko:ethereum|ETH-USDT'], expect.objectContaining({ signal: expect.any(AbortSignal) }));
    expect(JSON.parse(localStore.getItem('signal-desk.instrument-watchlist.v1') ?? 'null')).toEqual([
      'coingecko:bitcoin|BTC-USDT', 'coingecko:ethereum|ETH-USDT', 'coingecko:dogecoin|DOGE-USDT',
    ]);
  });

  it('shows watchlist snapshot failures without breaking other dashboard panels', async () => {
    setDashboardDefaults();
    localStore.setItem('signal-desk.instrument-watchlist.v1', JSON.stringify(['coingecko:bitcoin|BTC-USDT']));
    const verified = { ...bitcoin, provider: 'binance_spot', provider_symbol: 'BTC/USDT', availability: 'supported', market_data_available: true } as Instrument;
    mocks.cryptoResolution.mockResolvedValue(verified);
    mocks.marketSnapshots.mockRejectedValue(new Error('snapshot service offline'));
    renderAt();
    expect(await screen.findByRole('heading', { name: 'Latest signals' })).toBeInTheDocument();
    expect(await screen.findByText(/Binance snapshots could not be loaded: snapshot service offline/)).toBeInTheDocument();
    expect(screen.getByText('No live quote')).toBeInTheDocument();
  });

  it('renders market movers with winners/losers toggling and labels them as not trade signals', async () => {
    setDashboardDefaults();
    const mover = { symbol: 'DOGE/USDT', wire_symbol: 'DOGEUSDT', name: 'Dogecoin', rank: 8,
      price: 0.42, change_24h_percent: 12.5, market_cap: 1000, asset_class: 'crypto' as const, image_url: null };
    mocks.marketMovers.mockResolvedValue({ as_of: '2026-01-01T00:00:00Z', universe_size: 100, supported_count: 94,
      stale: false, error: null, note: 'Market movers are ranking context, not trade signals.',
      gainers: [mover], losers: [{ ...mover, symbol: 'ABC/USDT', wire_symbol: 'ABCUSDT', name: 'ABC', change_24h_percent: -9.1 }] });
    renderAt();
    expect(await screen.findByRole('heading', { name: 'Top 5 gainers' })).toBeInTheDocument();
    expect(screen.getByText('DOGE/USDT')).toBeInTheDocument();
    expect(screen.getByText(/not trade signals/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Losers' }));
    expect(await screen.findByText('ABC/USDT')).toBeInTheDocument();
  });

  it('shows the full guest shell, public market data and locked signals without calling protected APIs', async () => {
    setDashboardDefaults();
    mocks.authSession.mockResolvedValue({ user: null, csrf_token: null, expires_at: null });
    const { unmount } = renderAt('/');
    expect(await screen.findByRole('heading', { name: 'Dashboard' }, { timeout: 5000 })).toBeInTheDocument();
    expect(await screen.findByRole('heading', { name: 'Sign in or create an account to access live signals.' })).toBeInTheDocument();
    expect(screen.getByRole('navigation', { name: 'Primary navigation' })).toBeInTheDocument();
    expect(screen.getAllByRole('link', { name: 'Sign in' }).length).toBeGreaterThan(0);
    expect(screen.getAllByRole('link', { name: 'Create account' }).length).toBeGreaterThan(0);
    expect(mocks.latestSignals).not.toHaveBeenCalled();
    expect(mocks.signals).not.toHaveBeenCalled();
    expect(mocks.signalDiagnostics).not.toHaveBeenCalled();
    expect(mocks.marketQuotes).toHaveBeenCalled();
    unmount();
    renderAt('/market');
    expect(await screen.findByRole('heading', { name: 'Market overview' }, { timeout: 5000 })).toBeInTheDocument();
    unmount();
    renderAt('/signals');
    expect(await screen.findByRole('heading', { name: 'Sign in or create an account to access live signals.' }, { timeout: 5000 })).toBeInTheDocument();
    expect(mocks.signals).not.toHaveBeenCalled();
    unmount();
    renderAt('/predictions');
    expect(await screen.findByRole('heading', { name: 'Sign in or create an account to unlock market predictions.' }, { timeout: 5000 })).toBeInTheDocument();
    expect(mocks.predictions).not.toHaveBeenCalled();
  });

  it('keeps the same shell and dashboard after sign out', async () => {
    setDashboardDefaults();
    renderAt('/');
    expect(await screen.findByRole('heading', { name: 'Dashboard' }, { timeout: 5000 })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Sign out' }));
    expect((await screen.findAllByRole('link', { name: 'Sign in' }, { timeout: 5000 })).length).toBeGreaterThan(0);
    expect(screen.getByRole('heading', { name: 'Dashboard' })).toBeInTheDocument();
    expect(screen.getByRole('navigation', { name: 'Primary navigation' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Sign in or create an account to access live signals.' })).toBeInTheDocument();
  });

  it('shows the sign-in form when no session exists and opens the workspace after login', async () => {
    setDashboardDefaults();
    mocks.authSession.mockResolvedValue({ user: null, csrf_token: null, expires_at: null });
    mocks.authLogin.mockResolvedValue({ user: { user_id: 'admin-1', username: 'test-admin', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' }, csrf_token: 'csrf-after-login' });
    renderAt('/login');
    expect(await screen.findByRole('heading', { name: /Sign in to/ }, { timeout: 5000 })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Username'), { target: { value: 'test-admin' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'a-long-enough-password' } });
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('heading', { name: 'Dashboard' }, { timeout: 5000 })).toBeInTheDocument();
    expect(mocks.authLogin).toHaveBeenCalledWith('test-admin', 'a-long-enough-password');
    expect(screen.getByRole('button', { name: 'Sign out' })).toBeInTheDocument();
  });

  it('keeps navigation, search, and empty-watchlist controls reachable at a narrow viewport', async () => {
    setDashboardDefaults();
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 320 });
    renderAt();
    expect(await screen.findByRole('searchbox', { name: 'Search crypto instruments' })).toBeInTheDocument();
    expect(screen.getAllByRole('navigation', { name: 'Primary navigation' }).length).toBeGreaterThan(0);
    expect(screen.getByText('Your watchlist is empty')).toBeInTheDocument();
  });
});
