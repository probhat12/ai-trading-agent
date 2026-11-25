import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { Instrument } from '../api/contracts';
import { InstrumentSearch } from '../components/InstrumentSearch';

vi.mock('../api/client', () => ({
  api: { cryptoSearch: vi.fn(), cryptoResolution: vi.fn(), cryptoListings: vi.fn() },
  ApiError: class ApiError extends Error { constructor(message: string, readonly kind: string) { super(message); } },
}));

const mocked = vi.mocked(api);
const instrument = (id: string, name: string, availability: Instrument['availability'] = 'discoverable'): Instrument => ({
  instrument_id: `coingecko:${id}`, asset_class: 'crypto', name, symbol: id.slice(0, 3).toUpperCase(),
  rank: null, market_cap: null, current_price: 123, volume_24h: null, change_24h_percent: null,
  image_url: null, base: null, quote: null, provider: availability === 'supported' ? 'binance_spot' : 'coingecko',
  provider_symbol: availability === 'supported' ? 'BTC/USDT' : null, availability,
  availability_reason: null, market_data_available: availability === 'supported', data_status: 'indicative',
  last_reference_refresh: null, freshness_at: null,
});
const searchResult = instrument('bitcoin', 'Bitcoin');
const supported = instrument('bitcoin', 'Bitcoin', 'supported');
const listings = [supported, { ...supported, symbol: 'BTC', provider_symbol: 'BTC/USDC', quote: 'USDC' }];

afterEach(() => { cleanup(); vi.useRealTimers(); vi.resetAllMocks(); });

describe('instrument search and Binance verification', () => {
  it('debounces requests and does not let an older response replace newer results', async () => {
    vi.useFakeTimers();
    let resolveBitcoin!: (value: Instrument[]) => void;
    let resolveEthereum!: (value: Instrument[]) => void;
    mocked.cryptoSearch.mockImplementationOnce(() => new Promise((resolve) => { resolveBitcoin = resolve; }))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveEthereum = resolve; }));
    render(<InstrumentSearch watchedIds={[]} onAdd={() => true} />);
    const input = screen.getByRole('searchbox', { name: 'Search crypto instruments' });
    fireEvent.change(input, { target: { value: 'bit' } });
    await act(async () => { await vi.advanceTimersByTimeAsync(299); });
    expect(mocked.cryptoSearch).not.toHaveBeenCalled();
    await act(async () => { await vi.advanceTimersByTimeAsync(1); });
    expect(mocked.cryptoSearch).toHaveBeenCalledTimes(1);
    fireEvent.change(input, { target: { value: 'eth' } });
    await act(async () => { await vi.advanceTimersByTimeAsync(300); });
    expect(mocked.cryptoSearch).toHaveBeenCalledTimes(2);
    await act(async () => { resolveEthereum([instrument('ethereum', 'Ethereum')]); });
    expect(screen.getByText('Ethereum')).toBeInTheDocument();
    await act(async () => { resolveBitcoin([searchResult]); });
    expect(screen.getByText('Ethereum')).toBeInTheDocument();
    expect(screen.queryByText('Bitcoin')).not.toBeInTheDocument();
  });

  it('only adds a uniquely verified Binance Spot instrument', async () => {
    mocked.cryptoSearch.mockResolvedValue([searchResult]);
    mocked.cryptoResolution.mockResolvedValue(supported);
    const onAdd = vi.fn(() => true);
    render(<InstrumentSearch watchedIds={[]} onAdd={onAdd} />);
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'bitcoin' } });
    expect(await screen.findByText('Bitcoin')).toBeInTheDocument();
    expect(screen.getByText(/Discoverable · not yet verified/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Verify Binance Spot' }));
    expect(await screen.findByText('Binance Spot supported · BTC/USDT')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Add BTC/USDT to watchlist' }));
    expect(onAdd).toHaveBeenCalledWith('coingecko:bitcoin|BTC-USDT');
    expect(mocked.cryptoResolution).toHaveBeenCalledWith('bitcoin');
  });

  it('loads verified listings for ambiguous instruments and never offers them as live quotes', async () => {
    mocked.cryptoSearch.mockResolvedValue([searchResult]);
    mocked.cryptoResolution.mockResolvedValue({ ...searchResult, availability: 'discoverable', availability_reason: 'Multiple verified Binance pairs exist.' });
    mocked.cryptoListings.mockResolvedValue(listings);
    const onAdd = vi.fn(() => true);
    render(<InstrumentSearch watchedIds={[]} onAdd={onAdd} />);
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'bitcoin' } });
    await screen.findByText('Bitcoin');
    fireEvent.click(screen.getByRole('button', { name: 'Verify Binance Spot' }));
    expect(await screen.findByText('Ambiguous Binance Spot listings')).toBeInTheDocument();
    expect(screen.getByText('Choose an exact pair verified by Binance Spot:')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'BTC/USDC · Verify and add pair' }));
    expect(onAdd).toHaveBeenCalledWith('coingecko:bitcoin|BTC-USDC');
    expect(mocked.cryptoListings).toHaveBeenCalledWith('bitcoin');
  });

  it('shows unsupported and API error states without treating them as supported', async () => {
    mocked.cryptoSearch.mockResolvedValue([searchResult]);
    mocked.cryptoResolution.mockResolvedValue({ ...searchResult, availability: 'unsupported', availability_reason: 'No verified listing.' });
    const onAdd = vi.fn(() => true);
    const view = render(<InstrumentSearch watchedIds={[]} onAdd={onAdd} />);
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'bitcoin' } });
    await screen.findByText('Bitcoin');
    fireEvent.click(screen.getByRole('button', { name: 'Verify Binance Spot' }));
    expect(await screen.findByText('Binance Spot unsupported')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add to watchlist' })).not.toBeInTheDocument();
    view.unmount();

    mocked.cryptoSearch.mockRejectedValue(new Error('search service offline'));
    render(<InstrumentSearch watchedIds={[]} onAdd={onAdd} />);
    fireEvent.change(screen.getByRole('searchbox'), { target: { value: 'bitcoin' } });
    expect(await screen.findByRole('alert')).toHaveTextContent('search service offline');
    await waitFor(() => expect(mocked.cryptoSearch).toHaveBeenCalledTimes(2));
    expect(onAdd).not.toHaveBeenCalled();
  });
});
