import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { WhaleEvent, WhaleHealth, WhalePosition, WhaleWallet } from '../api/contracts';
import { WhalesPage } from '../pages/WhalesPage';

vi.mock('../api/client', () => ({ api: {
  whaleHealth: vi.fn(), whaleEvents: vi.fn(), whalePositions: vi.fn(), whaleWallets: vi.fn(),
  addWhaleWallet: vi.fn(), setWhaleWalletActive: vi.fn(),
} }));
vi.mock('../auth/AuthContext', () => ({ useAuth: () => ({ user: { role: 'admin' }, csrfToken: 'csrf-test' }) }));
const apiMock = vi.mocked(api);
const health: WhaleHealth[] = [
  { exchange: 'hyperliquid', enabled: true, availability: 'available', last_attempt_at: null,
    last_success_at: '2026-11-24T10:00:00Z', last_event_at: null, event_count: 1, tracked_wallet_count: 1,
    last_error_type: null, coverage_note: 'Tracked wallets only.', is_stale: false, stale_after_seconds: 540, public_trade_stream_status: 'available' },
  { exchange: 'lighter', enabled: true, availability: 'unavailable', last_attempt_at: null,
    last_success_at: null, last_event_at: null, event_count: 0, tracked_wallet_count: 0,
    last_error_type: 'HTTP503', coverage_note: 'Account-scoped data.', is_stale: true, stale_after_seconds: 540 },
];
const event: WhaleEvent = { event_id: 'hl:1', exchange: 'hyperliquid', event_kind: 'trade', wallet: '0xabc',
  instrument: 'BTC', direction: 'buy', executed_size: 2, position_size: null, position_change: null,
  price: 50000, notional_usd: 100000, occurred_at: '2026-11-24T10:00:00Z', observed_at: '2026-11-24T10:01:00Z',
  source: 'public trades websocket', source_reference: '0xhash', quality: 'exchange_reported', alert: false,
  alert_reason: null, repeat_count: 3, details: {} };
const position: WhalePosition = { exchange: 'hyperliquid', wallet: '0xabc', instrument: 'BTC', direction: 'long', size: 2,
  entry_price: 40000, mark_price: null, notional_usd: 100000, observed_at: '2026-11-24T10:01:00Z',
  source: 'clearinghouseState', verified: true };
const wallet: WhaleWallet = { wallet_id: 'w1', exchange: 'hyperliquid', address: '0xabc', label: null, active: true,
  first_seen_at: '2026-11-24T10:00:00Z', last_seen_at: '2026-11-24T10:00:00Z' };
function setup() {
  apiMock.whaleHealth.mockResolvedValue({ enabled: true, availability: 'available', last_error_type: null, items: health });
  apiMock.whaleEvents.mockResolvedValue({ items: [event], limit: 100, offset: 0, total: 1 });
  apiMock.whalePositions.mockResolvedValue({ items: [position], coverage: 'tracked accounts only' });
  apiMock.whaleWallets.mockResolvedValue([wallet]);
  return render(<WhalesPage />);
}
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('whale intelligence dashboard', () => {
  it('shows exchange health, event attribution, tracked positions and repeat activity', async () => {
    setup();
    expect((await screen.findAllByText('BTC')).length).toBeGreaterThan(0);
    expect(screen.getByText(/public trades websocket/)).toBeInTheDocument();
    expect(screen.getByText(/3 matching wallet events/)).toBeInTheDocument();
    expect(screen.getByText(/tracked accounts only/)).toBeInTheDocument();
    expect(screen.getByText('available')).toBeInTheDocument();
    expect(screen.getByText('unavailable')).toBeInTheDocument();
    expect(screen.getByText('Stale data')).toBeInTheDocument();
  });

  it('shows empty history and provider request errors clearly', async () => {
    apiMock.whaleHealth.mockResolvedValue({ enabled: false, availability: 'disabled', last_error_type: null, items: [] });
    apiMock.whaleEvents.mockResolvedValue({ items: [], limit: 100, offset: 0, total: 0 });
    apiMock.whalePositions.mockResolvedValue({ items: [], coverage: 'tracked accounts only' });
    apiMock.whaleWallets.mockResolvedValue([]);
    const first = render(<WhalesPage />);
    expect(await screen.findByText('No matching activity')).toBeInTheDocument();
    first.unmount();
    apiMock.whaleHealth.mockRejectedValue(new Error('Provider status unavailable'));
    render(<WhalesPage />);
    expect(await screen.findByText('Provider status unavailable')).toBeInTheDocument();
  });

  it('applies event and exchange filters and permits an admin to track a wallet', async () => {
    setup();
    await screen.findAllByText('BTC');
    fireEvent.change(screen.getByLabelText('Exchange'), { target: { value: 'lighter' } });
    fireEvent.change(screen.getByPlaceholderText('e.g. BTC'), { target: { value: 'ETH' } });
    await waitFor(() => expect(apiMock.whaleEvents).toHaveBeenLastCalledWith(expect.objectContaining({ exchange: 'lighter', instrument: 'ETH', offset: 0 })));
    fireEvent.change(screen.getByPlaceholderText('Wallet or account ID'), { target: { value: '0xabc' } });
    await waitFor(() => expect(apiMock.whaleEvents).toHaveBeenLastCalledWith(expect.objectContaining({ wallet: '0xabc' })));
    apiMock.addWhaleWallet.mockResolvedValue(wallet);
    fireEvent.change(screen.getByLabelText('Wallet address'), { target: { value: '0xabc' } });
    fireEvent.click(screen.getByRole('button', { name: 'Track account' }));
    await waitFor(() => expect(apiMock.addWhaleWallet).toHaveBeenCalledWith(expect.objectContaining({ exchange: 'hyperliquid', address: '0xabc' }), 'csrf-test'));
  });
});
