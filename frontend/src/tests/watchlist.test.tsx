import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WATCHLIST_LIMIT, useInstrumentWatchlist } from '../hooks/useInstrumentWatchlist';

const values = new Map<string, string>();
const browserStorage = {
  get length() { return values.size; },
  clear: () => values.clear(),
  getItem: (key: string) => values.get(key) ?? null,
  key: (index: number) => [...values.keys()][index] ?? null,
  removeItem: (key: string) => { values.delete(key); },
  setItem: (key: string, value: string) => { values.set(key, String(value)); },
} as Storage;

beforeEach(() => {
  values.clear();
  Object.defineProperty(window, 'localStorage', { configurable: true, value: browserStorage });
});

afterEach(() => {
  cleanup();
  values.clear();
  vi.restoreAllMocks();
});

describe('browser-local instrument watchlist', () => {
  it('restores canonical IDs, adds once, removes entries, and persists IDs only', async () => {
    window.localStorage.setItem('signal-desk.instrument-watchlist.v1', JSON.stringify(['coingecko:bitcoin|BTC-USDT']));
    const { result } = renderHook(() => useInstrumentWatchlist());
    expect(result.current.ids).toEqual(['coingecko:bitcoin|BTC-USDT']);
    act(() => {
      expect(result.current.add('coingecko:ethereum|ETH-USDT')).toBe(true);
      expect(result.current.add('coingecko:ethereum|ETH-USDT')).toBe(false);
    });
    await waitFor(() => expect(window.localStorage.getItem('signal-desk.instrument-watchlist.v1'))
      .toBe(JSON.stringify(['coingecko:bitcoin|BTC-USDT', 'coingecko:ethereum|ETH-USDT'])));
    act(() => result.current.remove('coingecko:bitcoin|BTC-USDT'));
    expect(result.current.ids).toEqual(['coingecko:ethereum|ETH-USDT']);
    await waitFor(() => expect(window.localStorage.getItem('signal-desk.instrument-watchlist.v1'))
      .toBe(JSON.stringify(['coingecko:ethereum|ETH-USDT'])));
  });

  it('removes malformed and duplicate saved values and enforces the 20 instrument limit', async () => {
    window.localStorage.setItem('signal-desk.instrument-watchlist.v1', JSON.stringify([
      'coingecko:bitcoin|BTC-USDT', 'coingecko:bitcoin|BTC-USDT', 'forex:EUR-USD', null,
    ]));
    const { result } = renderHook(() => useInstrumentWatchlist());
    expect(result.current.ids).toEqual(['coingecko:bitcoin|BTC-USDT']);
    expect(result.current.notice).toMatch(/Invalid, duplicate, or non pair-specific saved entries/);
    act(() => {
      for (let index = 0; index < WATCHLIST_LIMIT - 1; index += 1) result.current.add(`coingecko:coin-${index}|COIN-USDT`);
    });
    expect(result.current.ids).toHaveLength(WATCHLIST_LIMIT);
    act(() => expect(result.current.add('coingecko:coin-over-limit|COIN-USDT')).toBe(false));
    expect(result.current.ids).toHaveLength(WATCHLIST_LIMIT);
    expect(result.current.notice).toContain('limited to 20');
  });

  it('resets invalid JSON and remains usable when browser storage is unavailable', () => {
    window.localStorage.setItem('signal-desk.instrument-watchlist.v1', '{broken');
    const malformed = renderHook(() => useInstrumentWatchlist());
    expect(malformed.result.current.ids).toEqual([]);
    expect(malformed.result.current.notice).toMatch(/malformed and has been reset/);
    malformed.unmount();

    Object.defineProperty(window, 'localStorage', { configurable: true, value: browserStorage });
    Object.defineProperty(window, 'localStorage', { configurable: true, get: () => { throw new DOMException('blocked', 'SecurityError'); } });
    const unavailable = renderHook(() => useInstrumentWatchlist());
    expect(unavailable.result.current.notice).toMatch(/storage is unavailable/);
    act(() => expect(unavailable.result.current.add('coingecko:bitcoin|BTC-USDT')).toBe(true));
    expect(unavailable.result.current.ids).toEqual(['coingecko:bitcoin|BTC-USDT']);
    expect(unavailable.result.current.notice).toMatch(/session only/);
  });
});
