import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { WhaleEvent, WhaleHealth, WhalePosition, WhaleWallet } from '../api/contracts';
import { WhalesPage } from '../pages/WhalesPage';

vi.mock('../api/client', () => ({ api: {
  whaleHealth: vi.fn(), whaleEvents: vi.fn(), whalePositions: vi.fn(), whaleWallets: vi.fn(),
  whaleStorage: vi.fn(), whaleSummaries: vi.fn(),
  addWhaleWallet: vi.fn(), setWhaleWalletActive: vi.fn(),
} }));
vi.mock('../auth/AuthContext', () => ({ useAuth: () => ({ user: { role: 'admin' }, csrfToken: 'csrf-test' }), useOptionalAuth: () => ({ user: { role: 'admin' }, csrfToken: 'csrf-test' }) }));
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
  entry_price: 40000, mark_price: null, notional_usd: 100000,
      leverage: 5,
      estimated_margin_usd: 20000,
      observed_at: '2026-11-24T10:01:00Z',
  source: 'clearinghouseState', verified: true };
const wallet: WhaleWallet = { wallet_id: 'w1', exchange: 'hyperliquid', address: '0xabc', label: null, active: true,
  first_seen_at: '2026-11-24T10:00:00Z', last_seen_at: '2026-11-24T10:00:00Z' };
function setup() {
  apiMock.whaleHealth.mockResolvedValue({ enabled: true, availability: 'available', last_error_type: null, items: health });
  apiMock.whaleEvents.mockResolvedValue({ items: [event], limit: 100, offset: 0, total: 1 });
  apiMock.whalePositions.mockResolvedValue({ items: [position], coverage: 'tracked accounts only' });
  apiMock.whaleWallets.mockResolvedValue([wallet]);
  apiMock.whaleStorage.mockResolvedValue({ status: { database_bytes: 1000000, wal_bytes: 0, shared_memory_bytes: 0, total_bytes: 1000000, archive_bytes: 0, archive_files: 0, event_count: 1, oldest_event_at: null, newest_event_at: null, summary_buckets: 1, oldest_summary_at: null, retention_days: 2, max_database_mb: 2048, over_cap: false, bytes_per_event: 1000 }, cleanup_plan: { retention_days: 2, cutoff: '2026-01-01T00:00:00Z', events_eligible: 0, summaries_eligible: 0, newest_event_at: null, archive_dir: 'data/whale-archive', delete_performed: false }, retention: { days: 2, auto_prune: false, min_trade_usd: 100000, archive_dir: 'data/whale-archive', note: 'manual' } });
  apiMock.whaleSummaries.mockResolvedValue([]);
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
    apiMock.whaleStorage.mockResolvedValue({ status: { database_bytes: 0, wal_bytes: 0, shared_memory_bytes: 0, total_bytes: 0, archive_bytes: 0, archive_files: 0, event_count: 0, oldest_event_at: null, newest_event_at: null, summary_buckets: 0, oldest_summary_at: null, retention_days: 2, max_database_mb: 2048, over_cap: false, bytes_per_event: null }, cleanup_plan: { retention_days: 2, cutoff: '2026-01-01T00:00:00Z', events_eligible: 0, summaries_eligible: 0, newest_event_at: null, archive_dir: 'data/whale-archive', delete_performed: false }, retention: { days: 2, auto_prune: false, min_trade_usd: 100000, archive_dir: 'data/whale-archive', note: 'manual' } });
    apiMock.whaleSummaries.mockResolvedValue([]);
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