import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, api, buildApiUrl } from '../api/client';

const signal = {
  signal_id: 'signal-1', instrument_id: 'coingecko:bitcoin', symbol: 'BTC/USDT', market_type: 'crypto',
  direction: 'WAIT', strategy_name: 'baseline', generated_at: '2026-11-24T00:00:00Z',
  created_at: '2026-11-24T00:00:00Z', expires_at: '2026-12-01T00:00:00Z', status: 'active',
  status_updated_at: '2026-11-24T00:00:00Z', provider: 'binance_spot', data_sources: {}, data_as_of: {},
  data_age_seconds: {}, indicators: {}, reasons: ['insufficient data'], invalidation_conditions: [],
  timeframe: '1h,15m', entry_low: null, entry_high: null, stop_loss: null, target1: null, target2: null,
  risk_per_unit: null, reward_risk: null, target2_reward_risk: null,
};

afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

describe('read-only API client', () => {
  it('constructs same-origin URLs and encodes query parameters', () => {
    const url = new URL(buildApiUrl('/signals/latest', { limit: 5, optional: undefined }));
    expect(url.pathname).toBe('/api/signals/latest');
    expect(url.searchParams.get('limit')).toBe('5');
    expect(url.searchParams.has('optional')).toBe(false);
  });

  it('uses GET and parses a valid paginated signal response', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [signal], limit: 5, offset: 0, total: 1 }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const result = await api.latestSignals(5);
    expect(result.items[0]?.direction).toBe('WAIT');
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: 'GET' });
  });

  it('constructs filtered signal history requests from the actual query contract', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [signal], limit: 25, offset: 50, total: 51 }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    await api.signals({ limit: 25, offset: 50, direction: 'SHORT', status: 'active', symbol: 'BTC/USDT', market_type: 'crypto', from: '2026-01-01T00:00:00Z', until: '2026-01-02T00:00:00Z' });
    const url = new URL(fetchMock.mock.calls[0]?.[0] as string);
    expect(url.pathname).toBe('/api/signals');
    expect(Object.fromEntries(url.searchParams)).toMatchObject({ limit: '25', offset: '50', direction: 'SHORT', status: 'active', symbol: 'BTC/USDT', market_type: 'crypto', from: '2026-01-01T00:00:00Z', until: '2026-01-02T00:00:00Z' });
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: 'GET' });
  });

  it('requests bounded read-only Binance snapshots and validates freshness fields', async () => {
    const snapshot = { instrument_id: 'coingecko:bitcoin', exchange_symbol: 'BTCUSDT', last_price: 65000,
      price_change_24h: 100, price_change_percent_24h: 0.15, high_24h: 66000, low_24h: 64000,
      base_volume_24h: 10, quote_volume_24h: 650000, provider_timestamp: '2026-11-24T00:00:00Z',
      fetched_at: '2026-11-24T00:00:01Z', status: 'fresh', freshness_seconds: 0, reason: null };
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ items: [snapshot] }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    const values = await api.marketSnapshots(['coingecko:bitcoin']);
    expect(values[0]?.last_price).toBe(65000);
    const url = new URL(fetchMock.mock.calls[0]?.[0] as string);
    expect(url.pathname).toBe('/api/market/snapshots');
    expect(url.searchParams.get('instrument_ids')).toBe('coingecko:bitcoin');
    expect(fetchMock.mock.calls[0]?.[1]).toMatchObject({ method: 'GET' });
  });

  it('uses the existing crypto search, resolution and verified listings GET APIs', async () => {
    const discoverable = { instrument_id: 'coingecko:bitcoin', asset_class: 'crypto', name: 'Bitcoin', symbol: 'BTC',
      rank: 1, market_cap: null, current_price: 65000, volume_24h: null, change_24h_percent: null, image_url: null,
      base: null, quote: null, provider: 'coingecko', provider_symbol: null, availability: 'discoverable',
      availability_reason: 'Search discovery only.', market_data_available: false, data_status: 'indicative',
      last_reference_refresh: null, freshness_at: null };
    const supported = { ...discoverable, provider: 'binance_spot', provider_symbol: 'BTC/USDT',
      base: 'BTC', quote: 'USDT', availability: 'supported', market_data_available: true, data_status: 'unavailable' };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify([discoverable]), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify(supported), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify([supported]), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    expect((await api.cryptoSearch('bitcoin')).map((item) => item.instrument_id)).toEqual(['coingecko:bitcoin']);
    expect((await api.cryptoResolution('bitcoin')).provider_symbol).toBe('BTC/USDT');
    expect((await api.cryptoListings('bitcoin'))[0]?.availability).toBe('supported');
    const urls = fetchMock.mock.calls.map(([url]) => new URL(url as string));
    expect(urls.map((url) => url.pathname)).toEqual([
      '/api/instruments/crypto/search', '/api/instruments/crypto/bitcoin/resolution', '/api/instruments/crypto/bitcoin/listings',
    ]);
    expect(urls[0]?.searchParams.get('query')).toBe('bitcoin');
    expect(fetchMock.mock.calls.every(([, options]) => (options as RequestInit).method === 'GET')).toBe(true);
  });

  it('rejects malformed crypto search and listing payloads', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValueOnce(new Response(JSON.stringify({ items: [] }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ not: 'a list' }), { status: 200 })));
    await expect(api.cryptoSearch('bitcoin')).rejects.toMatchObject({ kind: 'invalid_response' });
    await expect(api.cryptoListings('bitcoin')).rejects.toMatchObject({ kind: 'invalid_response' });
  });

  it('rejects malformed signal details at runtime', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(JSON.stringify({ signal: {}, events: [] }), { status: 200 })));
    await expect(api.signalDetail('broken')).rejects.toMatchObject({ kind: 'invalid_response' });
  });

  it('reports malformed responses consistently', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('{broken', { status: 200 })));
    await expect(api.instruments()).rejects.toMatchObject({ kind: 'invalid_response' });
  });

  it('explains the email verification requirement for a 402 response', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: 'Premium features need an active trial.', code: 'subscription_required',
        entitlement: { premium: false, reason: 'email_verification_required' } }), { status: 402 })));
    await expect(api.signals({ limit: 5 })).rejects.toMatchObject({
      status: 402,
      message: 'Verify your email address to activate your 30-day trial. Open Billing to resend the verification link.',
    });
    vi.unstubAllGlobals();
  });

  it('explains the premium requirement for a 402 response without a verification reason', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(
      JSON.stringify({ detail: 'Premium features need an active trial.', code: 'subscription_required',
        entitlement: { premium: false, reason: 'free' } }), { status: 402 })));
    await expect(api.signals({ limit: 5 })).rejects.toMatchObject({
      status: 402,
      message: 'Premium access required. Start your 30-day trial or subscribe in Billing.',
    });
    vi.unstubAllGlobals();
  });

  it('uses the standard timeout for status calls and a retry-aware timeout for instrument search', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn((_url: string, options: RequestInit) => new Promise((_resolve, reject) => {
      options.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
    })));
    const statusPending = api.newsStatus();
    const statusAssertion = expect(statusPending).rejects.toMatchObject({ kind: 'timeout' });
    await vi.advanceTimersByTimeAsync(8_001);
    await statusAssertion;
    const searchPending = api.cryptoSearch('bitcoin');
    const searchAssertion = expect(searchPending).rejects.toMatchObject({ kind: 'timeout' });
    await vi.advanceTimersByTimeAsync(35_001);
    await searchAssertion;
    vi.useRealTimers();
  });

  it('uses cookie sessions, carries CSRF tokens, and reports protected-session expiry', async () => {
    const authUser = { user_id: 'u1', username: 'viewer-a', role: 'viewer', active: true, created_at: '2026-11-24T00:00:00Z' };
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify({ user: authUser, csrf_token: 'csrf-value' }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ user: authUser, csrf_token: 'csrf-value', expires_at: '2026-11-24T08:00:00Z' }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ detail: 'expired' }), { status: 401 }));
    vi.stubGlobal('fetch', fetchMock);
    expect((await api.authSession()).user?.username).toBe('viewer-a');
    expect((await api.authLogin('viewer-a', 'strong password')).csrf_token).toBe('csrf-value');
    await api.authLogout('csrf-value');
    await expect(api.latestSignals()).rejects.toMatchObject({ status: 401 });
    expect(fetchMock.mock.calls.every(([, options]) => (options as RequestInit).credentials === 'include')).toBe(true);
    expect(fetchMock.mock.calls[2]?.[1]).toMatchObject({ method: 'POST', headers: expect.objectContaining({ 'X-CSRF-Token': 'csrf-value' }) });
  });

  it('reports HTTP and network failures with safe error kinds', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 503 })));
    await expect(api.newsStatus()).rejects.toMatchObject({ kind: 'http', status: 503 });
    vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('network details')));
    await expect(api.marketStatus()).rejects.toMatchObject({ kind: 'offline' });
  });

  it('keeps a stable public error shape', () => {
    const error = new ApiError('unavailable', 'offline');
    expect(error).toMatchObject({ name: 'ApiError', kind: 'offline', message: 'unavailable' });
  });
});
