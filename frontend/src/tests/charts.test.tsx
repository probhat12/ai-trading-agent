import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { navigation } from '../app/navigation';

const chartMock = vi.hoisted(() => {
  const instances: Array<Record<string, any>> = [];
  const markerPlugins: Array<Record<string, any>> = [];
  const createChart = vi.fn(() => {
    const series: Array<Record<string, any>> = [];
    const instance: Record<string, any> = {
      __series: series,
      addSeries: vi.fn((definition: Record<string, unknown>, options?: Record<string, unknown>) => {
        const handle: Record<string, any> = { definition, options, data: [] as unknown[], setData: vi.fn() };
        handle.setData.mockImplementation((data: unknown[]) => { handle.data = data; });
        series.push(handle);
        return handle;
      }),
      priceScale: vi.fn(() => ({ applyOptions: vi.fn() })),
      timeScale: vi.fn(() => ({ fitContent: vi.fn(), applyOptions: vi.fn() })),
      applyOptions: vi.fn(),
      remove: vi.fn(),
    };
    instances.push(instance);
    return instance;
  });
  const createSeriesMarkers = vi.fn((series: Record<string, any>) => {
    const plugin: Record<string, any> = {
      series,
      current: [] as unknown[],
      setMarkers: vi.fn((markers: unknown[]) => { plugin.current = markers; }),
      markers: vi.fn(() => plugin.current),
      detach: vi.fn(),
    };
    markerPlugins.push(plugin);
    return plugin;
  });
  return { instances, markerPlugins, createChart, createSeriesMarkers };
});

vi.mock('lightweight-charts', () => ({
  createChart: chartMock.createChart,
  createSeriesMarkers: chartMock.createSeriesMarkers,
  CandlestickSeries: { seriesType: 'Candlestick' },
  HistogramSeries: { seriesType: 'Histogram' },
  LineSeries: { seriesType: 'Line' },
  ColorType: { Solid: 'solid' },
  CrosshairMode: { Normal: 0 },
}));

vi.mock('../api/client', () => {
  class ApiError extends Error {
    constructor(message: string, readonly kind: string, readonly status?: number, readonly retryAfterSeconds?: number) {
      super(message);
      this.name = 'ApiError';
    }
  }
  return {
    ApiError,
    api: {
      marketTimeframes: vi.fn(),
      marketDataSources: vi.fn(),
      marketCandles: vi.fn(),
      marketQuotes: vi.fn(),
      instruments: vi.fn(),
    },
  };
});

import { ApiError, api } from '../api/client';
import { ChartsPage } from '../pages/ChartsPage';

const mocks = vi.mocked(api);

const resizeObservers: Array<{ observe: ReturnType<typeof vi.fn>; disconnect: ReturnType<typeof vi.fn> }> = [];
class FakeResizeObserver {
  observe = vi.fn();
  unobserve = vi.fn();
  disconnect = vi.fn();
  constructor() { resizeObservers.push(this); }
}

const timeframeCatalogue = {
  default: '1h',
  timeframes: [
    { id: '15m', label: '15m', seconds: 900 },
    { id: '1h', label: '1h', seconds: 3600 },
    { id: '4h', label: '4h', seconds: 14_400 },
  ],
  markets: { crypto: ['15m', '1h', '4h'], forex: ['15m', '1h', '4h'] },
  limits: { default: 500, max: 2000, max_range_candles: 5000 },
  note: 'Catalogue note.',
};

const providerStatus = {
  checked_at: '2025-12-01T00:00:00Z',
  providers: [{
    provider: 'binance_spot', market: 'crypto' as const, availability: 'available', requires_api_key: false,
    timeframes: ['15m', '1h', '4h'], metered: false, note: 'Public Binance Spot klines.',
  }, {
    provider: 'twelvedata', market: 'forex' as const, availability: 'available', requires_api_key: true,
    timeframes: ['15m', '1h', '4h'], metered: true, note: 'Quota-governed Twelve Data time series.',
    market_session: { open: true, session: 'open', next_open_at: null, timezone: 'America/New_York', note: 'Weekly FX session.' },
    budget: { enabled: true, daily_used: 12, daily_limit: 700, daily_remaining: 688, exhausted: false },
    request_metrics: { requests: 3, cache_hits: 1, coalesced: 0, budget_denied: 0, market_closed_skips: 0, failures: 0, last_request_at: null, last_error_type: null },
  }],
};

function quoteResponse(overrides: Record<string, unknown> = {}) {
  return {
    checked_at: '2025-12-01T03:00:05Z',
    items: [{
      symbol: 'BTC/USDT', market: 'crypto', price: 65_000.25, bid: 64_999.5, ask: 65_001,
      change_pct: 1.25, source: 'binance_spot', timestamp: '2025-12-01T03:00:00Z',
      received_at: '2025-12-01T03:00:05Z', is_stale: false, status: 'live', reason: null,
      ...overrides,
    }],
  };
}

function candleResponse(overrides: Record<string, unknown> = {}) {
  const candles = [
    { time: 1_764_547_200, open_time: '2025-12-01T00:00:00Z', close_time: '2025-12-01T00:59:59Z', open: 100, high: 105, low: 99, close: 104, volume: 12.5, is_closed: true },
    { time: 1_764_550_800, open_time: '2025-12-01T01:00:00Z', close_time: '2025-12-01T01:59:59Z', open: 104, high: 108, low: 103, close: 107, volume: null, is_closed: true },
    { time: 1_764_554_400, open_time: '2025-12-01T02:00:00Z', close_time: '2025-12-01T02:59:59Z', open: 107, high: 109, low: 105, close: 106, volume: 8, is_closed: true },
  ];
  return {
    instrument_id: 'binance:BTC-USDT', symbol: 'BTC/USDT', market_type: 'crypto', provider: 'binance_spot',
    timeframe: '1h', timeframe_seconds: 3600,
    requested: { start: null, end: null, limit: 500 },
    start: '2025-12-01T00:00:00Z', end: '2025-12-01T02:59:59Z',
    returned: 3, limit: 500, has_more: false, next_end: null,
    candles, missing_intervals: [], missing_count: 0, complete: true,
    gap_detection: 'interval_gaps', cached: false, fetched_at: '2025-12-01T03:00:04Z',
    data_age_seconds: 5, signals: [],
    indicators: {
      ema20: [null, 102.5, 104.2], ema50: [null, null, null], ema200: [null, null, null],
      rsi14: [null, 58.1, 56.4],
      macd: { line: [null, 1.1, 1.4], signal: [null, 0.8, 1.0], histogram: [null, 0.3, 0.4] },
      candle_count: 3, note: 'Descriptive measurements over completed candles only.',
    },
    ...overrides,
  };
}

beforeEach(() => {
  chartMock.instances.length = 0;
  chartMock.markerPlugins.length = 0;
  chartMock.createChart.mockClear();
  chartMock.createSeriesMarkers.mockClear();
  resizeObservers.length = 0;
  vi.stubGlobal('ResizeObserver', FakeResizeObserver);
  mocks.marketTimeframes.mockResolvedValue(timeframeCatalogue as never);
  mocks.marketDataSources.mockResolvedValue(providerStatus as never);
  mocks.marketCandles.mockResolvedValue(candleResponse() as never);
  mocks.marketQuotes.mockResolvedValue(quoteResponse() as never);
  mocks.instruments.mockResolvedValue([] as never);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

function findSeries(type: string) {
  const chart = chartMock.instances[0];
  return chart?.__series.filter((series: Record<string, any>) => series.definition.seriesType === type) ?? [];
}

describe('market charts workspace', () => {
  it('is reachable from the primary navigation', () => {
    expect(navigation.some((item) => item.to === '/charts' && item.label === 'Charts')).toBe(true);
  });

  it('shows a loading indicator while candles are requested', async () => {
    mocks.marketCandles.mockReturnValue(new Promise(() => {}) as never);
    render(<ChartsPage />);
    expect(await screen.findByText('Loading completed candles')).toBeInTheDocument();
  });

  it('renders real candle, volume and available EMA series without inventing missing overlays', async () => {
    render(<ChartsPage />);
    expect(await screen.findByTestId('market-chart')).toBeInTheDocument();

    await waitFor(() => expect(chartMock.createChart).toHaveBeenCalledTimes(1));
    expect(findSeries('Candlestick')[0]?.data).toHaveLength(3);
    expect(findSeries('Histogram')[0]?.data).toHaveLength(2);
    const emaSeries = findSeries('Line');
    expect(emaSeries).toHaveLength(3);
    expect(emaSeries[0]?.data).toEqual([
      { time: 1_764_550_800, value: 102.5 },
      { time: 1_764_554_400, value: 104.2 },
    ]);
    expect(emaSeries[1]?.data).toEqual([]);
    expect(emaSeries[2]?.data).toEqual([]);

    expect(screen.getByText('EMA 20')).toBeInTheDocument();
    expect(screen.getByText('EMA 50 n/a')).toBeInTheDocument();
    expect(screen.getByText('EMA 200 n/a')).toBeInTheDocument();
    expect(screen.getByText(/Overlays marked n\/a need more completed candles/)).toBeInTheDocument();
    expect(screen.getByText('106')).toBeInTheDocument();
    expect(screen.getByText('twelvedata')).toBeInTheDocument();
  });

  it('shows a live quote with its source and bid/ask next to the chart', async () => {
    render(<ChartsPage />);
    expect(await screen.findByText(/LIVE QUOTE · BINANCE SPOT/)).toBeInTheDocument();
    expect(screen.getByText(/65,000\.25/)).toBeInTheDocument();
    expect(screen.getByText(/64,999\.5 \/ 65,001/)).toBeInTheDocument();
    expect(screen.getByText('+1.25%')).toBeInTheDocument();
    expect(mocks.marketQuotes).toHaveBeenCalledWith(['BTC/USDT'], 'auto', expect.anything());
  });

  it('labels a stale quote as stale and shows the provider failure reason', async () => {
    mocks.marketQuotes.mockResolvedValue(quoteResponse({
      status: 'stale', is_stale: true, reason: 'Provider timeout. Showing the last quote received 20 seconds ago.',
    }) as never);
    render(<ChartsPage />);
    expect(await screen.findByText(/STALE QUOTE/)).toBeInTheDocument();
    expect(screen.getByText('STALE')).toBeInTheDocument();
    expect(screen.getByText(/Showing the last quote received 20 seconds ago/)).toBeInTheDocument();
    expect(screen.queryByText(/LIVE QUOTE/)).not.toBeInTheDocument();
  });

  it('shows no price when the quote is unavailable', async () => {
    mocks.marketQuotes.mockResolvedValue(quoteResponse({
      price: null, bid: null, ask: null, change_pct: null, is_stale: true, status: 'unavailable',
      reason: 'The forex market is closed; no provider request was made.',
    }) as never);
    render(<ChartsPage />);
    expect(await screen.findByText(/QUOTE UNAVAILABLE/)).toBeInTheDocument();
    expect(screen.getByText(/forex market is closed/)).toBeInTheDocument();
    expect(screen.queryByText(/LIVE QUOTE/)).not.toBeInTheDocument();
  });

  it('keeps the chart usable when the quote request fails', async () => {
    mocks.marketQuotes.mockRejectedValue(new ApiError('The API returned HTTP 429.', 'http', 429));
    render(<ChartsPage />);
    expect(await screen.findByText(/Quote unavailable: The API returned HTTP 429\./)).toBeInTheDocument();
    expect(await screen.findByTestId('market-chart')).toBeInTheDocument();
  });

  it('shows an honest empty state instead of an empty chart', async () => {
    mocks.marketCandles.mockResolvedValue(candleResponse({ candles: [], returned: 0, complete: false }) as never);
    render(<ChartsPage />);
    expect(await screen.findByText('No completed candles for this request')).toBeInTheDocument();
    expect(screen.queryByTestId('market-chart')).not.toBeInTheDocument();
    expect(chartMock.createChart).not.toHaveBeenCalled();
  });

  it('explains a 429 rate-limit response and keeps the retry action', async () => {
    mocks.marketCandles.mockRejectedValue(new ApiError('The API returned HTTP 429.', 'http', 429));
    render(<ChartsPage />);
    expect(await screen.findByText('Rate limit reached')).toBeInTheDocument();
    expect(screen.getByText(/Crypto charts use Binance and remain available/)).toBeInTheDocument();
    expect(screen.queryByText(/The provider asked to retry/)).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('tells the user how long to wait when a 429 carries Retry-After', async () => {
    mocks.marketCandles.mockRejectedValue(new ApiError('The API returned HTTP 429.', 'http', 429, 45));
    render(<ChartsPage />);
    expect(await screen.findByText('Rate limit reached')).toBeInTheDocument();
    expect(screen.getByText(/The provider asked to retry in 45 seconds\./)).toBeInTheDocument();
  });

  it('draws validated signal markers only where a returned candle exists', async () => {
    mocks.marketCandles.mockResolvedValue(candleResponse({
      signals: [
        { signal_id: 'signal-long', direction: 'LONG', status: 'active', time: 1_764_550_800, generated_at: '2025-12-01T01:00:00Z', entry_low: 104, entry_high: 105, stop_loss: 101, target1: 110, target2: 115, reason: 'EMA alignment' },
        { signal_id: 'signal-short', direction: 'SHORT', status: 'stopped_out', time: 1_764_554_400, generated_at: '2025-12-01T02:00:00Z', entry_low: 107, entry_high: 108, stop_loss: 111, target1: 101, target2: 98, reason: 'Rejection' },
        { signal_id: 'signal-unaligned', direction: 'LONG', status: 'active', time: 1_764_000_000, generated_at: '2025-11-30T00:00:00Z', entry_low: null, entry_high: null, stop_loss: null, target1: null, target2: null, reason: null },
      ],
    }) as never);
    render(<ChartsPage />);
    await screen.findByTestId('market-chart');
    await waitFor(() => expect(chartMock.createSeriesMarkers).toHaveBeenCalledTimes(1));

    const plugin = chartMock.markerPlugins[0];
    expect(plugin).toBeDefined();
    expect(plugin.setMarkers).toHaveBeenCalled();
    expect(plugin.current).toEqual([
      { time: 1_764_550_800, position: 'belowBar', shape: 'arrowUp', color: '#4cd6a2', text: 'LONG active' },
      { time: 1_764_554_400, position: 'aboveBar', shape: 'arrowDown', color: '#f08083', text: 'SHORT stopped out' },
    ]);
    expect(screen.getByText('Signal markers (2)')).toBeInTheDocument();
  });

  it('explains a 503 provider outage', async () => {
    mocks.marketCandles.mockRejectedValue(new ApiError('The API returned HTTP 503.', 'http', 503));
    render(<ChartsPage />);
    expect(await screen.findByText('Market data provider unavailable')).toBeInTheDocument();
    expect(screen.getByText(/Forex requests stop while the weekly FX session is closed/)).toBeInTheDocument();
  });

  it('reloads with the selected timeframe and symbol', async () => {
    render(<ChartsPage />);
    await screen.findByTestId('market-chart');
    expect(mocks.marketCandles).toHaveBeenCalledWith('BTC/USDT', expect.objectContaining({ timeframe: '1h', limit: 500, market: 'auto' }), expect.anything());

    fireEvent.click(screen.getByRole('button', { name: '4h' }));
    await waitFor(() => expect(mocks.marketCandles).toHaveBeenCalledWith('BTC/USDT', expect.objectContaining({ timeframe: '4h' }), expect.anything()));
    expect(mocks.marketCandles).toHaveBeenLastCalledWith('BTC/USDT', expect.objectContaining({ timeframe: '4h' }), expect.anything());

    fireEvent.change(screen.getByLabelText('Symbol'), { target: { value: 'EUR/USD' } });
    fireEvent.click(screen.getByRole('button', { name: 'Load chart' }));
    await waitFor(() => expect(mocks.marketCandles).toHaveBeenCalledWith('EUR/USD', expect.objectContaining({ timeframe: '4h' }), expect.anything()));
  });

  it('removes the chart instance and disconnects the resize observer on unmount', async () => {
    const view = render(<ChartsPage />);
    await screen.findByTestId('market-chart');
    await waitFor(() => expect(chartMock.createChart).toHaveBeenCalledTimes(1));
    const chart = chartMock.instances[0];
    expect(chart).toBeDefined();
    expect(resizeObservers[0]?.observe).toHaveBeenCalledTimes(1);

    view.unmount();

    expect(chart?.remove).toHaveBeenCalledTimes(1);
    expect(chartMock.markerPlugins[0]?.detach).toHaveBeenCalledTimes(1);
    expect(resizeObservers[0]?.disconnect).toHaveBeenCalledTimes(1);
  });
});
