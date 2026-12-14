import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';

const candle = {
  time: 1_764_547_200, open_time: '2025-12-01T00:00:00Z', close_time: '2025-12-01T00:59:59Z',
  open: 100, high: 105, low: 99, close: 104, volume: 12.5, is_closed: true,
};

const candlesResponse = {
  instrument_id: 'binance:BTC-USDT', symbol: 'BTC/USDT', market_type: 'crypto', provider: 'binance_spot',
  timeframe: '1h', timeframe_seconds: 3600,
  requested: { start: null, end: null, limit: 300 },
  start: '2025-12-01T00:00:00Z', end: '2025-12-01T00:59:59Z',
  returned: 1, limit: 300, has_more: false, next_end: null,
  candles: [candle], missing_intervals: [], missing_count: 0, complete: true,
  gap_detection: 'interval_gaps', cached: false, fetched_at: '2025-12-01T01:00:05Z',
  data_age_seconds: 6.0,
  signals: [{
    signal_id: 'signal-1', direction: 'LONG', status: 'active', time: 1_764_547_200,
    generated_at: '2025-12-01T00:30:00Z', entry_low: 100, entry_high: 101, stop_loss: 97,
    target1: 106, target2: 110, reason: 'EMA alignment',
  }],
  indicators: {
    ema20: [101.5], ema50: [null], ema200: [null], rsi14: [55.2],
    macd: { line: [1.2], signal: [0.8], histogram: [0.4] }, candle_count: 1, note: 'Descriptive only.',
  },
};

afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });

function stubJson(payload: unknown, status = 200) {
  const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify(payload), { status }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

describe('market chart API client', () => {
  it('requests candles with the documented query parameters and no mutation', async () => {
    const fetchMock = stubJson(candlesResponse);
    const result = await api.marketCandles('BTC/USDT', { timeframe: '1h', limit: 300, market: 'auto', indicators: true, signals: false });
    expect(result.candles).toHaveLength(1);
    expect(result.indicators?.ema20).toEqual([101.5]);
    expect(result.signals[0]?.direction).toBe('LONG');

    const options = fetchMock.mock.calls[0]?.[1] as RequestInit;
    const url = new URL(fetchMock.mock.calls[0]?.[0] as string);
    expect(url.pathname).toBe('/api/market/candles/BTC-USDT');
    expect(Object.fromEntries(url.searchParams)).toMatchObject({
      timeframe: '1h', limit: '300', market: 'auto', indicators: 'true', signals: 'false',
    });
    expect(options).toMatchObject({ method: 'GET', credentials: 'same-origin', headers: { Accept: 'application/json' } });
  });

  it('normalizes forex separators without encoding the path away', async () => {
    const fetchMock = stubJson({ ...candlesResponse, instrument_id: 'forex:EUR-USD', symbol: 'EUR/USD', market_type: 'forex', provider: 'twelvedata', gap_detection: 'disabled_for_fx_sessions' });
    await api.marketCandles('EUR/USD', { timeframe: '15m' });
    const url = new URL(fetchMock.mock.calls[0]?.[0] as string);
    expect(url.pathname).toBe('/api/market/candles/EUR-USD');
  });

  it('parses the timeframe catalogue and provider status contracts', async () => {
    const fetchMock = stubJson({});
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({
        default: '15m',
        timeframes: [{ id: '15m', label: '15m', seconds: 900 }, { id: '1h', label: '1h', seconds: 3600 }],
        markets: { crypto: ['15m', '1h'], forex: ['15m', '1h'] },
        limits: { default: 500, max: 2000, max_range_candles: 5000 },
        note: 'Catalogue note',
      }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({
        checked_at: '2025-12-01T00:00:00Z',
        providers: [{
          provider: 'binance_spot', market: 'crypto', availability: 'available', requires_api_key: false,
          timeframes: ['1h'], metered: false, note: 'Public klines.',
        }, {
          provider: 'twelvedata', market: 'forex', availability: 'available', requires_api_key: true,
          timeframes: ['1h'], metered: true, note: 'Metered FX time series.',
          market_session: { open: true, session: 'open', next_open_at: null, timezone: 'America/New_York', note: 'Weekly FX session.' },
          budget: { enabled: true, daily_used: 10, daily_limit: 700, daily_remaining: 690, exhausted: false },
          request_metrics: { requests: 2, cache_hits: 1, coalesced: 0, budget_denied: 0, market_closed_skips: 0, failures: 0, last_request_at: null, last_error_type: null },
        }],
      }), { status: 200 })));

    expect(fetchMock).not.toHaveBeenCalled();
    const catalogue = await api.marketTimeframes();
    expect(catalogue.default).toBe('15m');
    expect(catalogue.timeframes.map((entry) => entry.id)).toEqual(['15m', '1h']);

    const sources = await api.marketDataSources();
    expect(sources.providers.map((entry) => entry.provider)).toEqual(['binance_spot', 'twelvedata']);
    expect(sources.providers[1]?.budget?.daily_remaining).toBe(690);
    expect(sources.providers[1]?.market_session?.open).toBe(true);
  });

  it('parses normalized quotes and preserves explicit staleness', async () => {
    const fetchMock = stubJson({
      checked_at: '2025-12-01T03:00:05Z',
      items: [{
        symbol: 'BTC/USDT', market: 'crypto', price: 65_000.25, bid: 64_999.5, ask: 65_001,
        change_pct: 1.25, source: 'binance_spot', timestamp: '2025-12-01T03:00:00Z',
        received_at: '2025-12-01T03:00:05Z', is_stale: false, status: 'live', reason: null,
      }, {
        symbol: 'EUR/USD', market: 'forex', price: 1.08, bid: 1.0799, ask: 1.0801,
        change_pct: null, source: 'twelvedata_fx', timestamp: null,
        received_at: '2025-12-01T02:59:00Z', is_stale: true, status: 'stale',
        reason: 'Provider timeout. Showing the last quote received 60 seconds ago.',
      }],
    });
    const result = await api.marketQuotes(['BTC/USDT', 'EUR/USD'], 'auto');
    expect(result.items).toHaveLength(2);
    expect(result.items[1]).toMatchObject({ status: 'stale', is_stale: true, price: 1.08 });

    const url = new URL(fetchMock.mock.calls[0]?.[0] as string);
    expect(url.pathname).toBe('/api/market/quotes');
    expect(Object.fromEntries(url.searchParams)).toMatchObject({
      symbols: 'BTC/USDT,EUR/USD', market: 'auto',
    });
  });

  it('rejects a quote that labels stale data as live', async () => {
    stubJson({
      checked_at: '2025-12-01T03:00:05Z',
      items: [{
        symbol: 'BTC/USDT', market: 'crypto', price: 65_000, bid: null, ask: null,
        change_pct: null, source: 'binance_spot', timestamp: null,
        received_at: null, is_stale: true, status: 'live', reason: null,
      }],
    });
    await expect(api.marketQuotes(['BTC/USDT'])).rejects.toMatchObject({ kind: 'invalid_response' });
  });

  it('rejects candle payloads whose indicator series do not align with the candles', async () => {
    stubJson({ ...candlesResponse, indicators: { ...candlesResponse.indicators, candle_count: 2 } });
    await expect(api.marketCandles('BTC/USDT')).rejects.toMatchObject({ kind: 'invalid_response' });
  });

  it('rejects a candle count that disagrees with the returned series', async () => {
    stubJson({ ...candlesResponse, returned: 5 });
    await expect(api.marketCandles('BTC/USDT')).rejects.toMatchObject({ kind: 'invalid_response' });
  });

  it('surfaces 429 and 503 as HTTP errors with their status intact', async () => {
    vi.stubGlobal('fetch', vi.fn()
      .mockResolvedValueOnce(new Response('', { status: 429 }))
      .mockResolvedValueOnce(new Response('', { status: 503 })));
    await expect(api.marketCandles('EUR/USD')).rejects.toMatchObject({ kind: 'http', status: 429 });
    await expect(api.marketCandles('EUR/USD')).rejects.toMatchObject({ kind: 'http', status: 503 });
  });

  it('carries the Retry-After delay on a 429 so the UI can explain it', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', {
      status: 429, headers: { 'Retry-After': '45' },
    })));
    await expect(api.marketCandles('EUR/USD')).rejects.toMatchObject({
      kind: 'http', status: 429, retryAfterSeconds: 45,
    });
  });

  it('reports an expired session as an HTTP error', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 401 })));
    await expect(api.marketTimeframes()).rejects.toMatchObject({ kind: 'http', status: 401 });
  });
});
