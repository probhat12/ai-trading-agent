import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { Withdrawal } from '../api/contracts';
import { BillingAdminPanel } from '../pages/BillingAdminPanel';

vi.mock('../api/client', () => ({ api: {
  billingAdminPayments: vi.fn(), billingAdminCommissions: vi.fn(),
  billingAdminWithdrawals: vi.fn(), billingAdminDecideWithdrawal: vi.fn(),
  billingAdminPayWithdrawal: vi.fn(),
} }));
vi.mock('../auth/AuthContext', () => ({ useAuth: () => ({
  user: { user_id: 'admin-1', username: 'root', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' },
  csrfToken: 'csrf-admin',
}) }));

const apiMock = vi.mocked(api);

const requested: Withdrawal = {
  withdrawal_id: 'w-requested', user_id: 'u-viewer', amount_usd_cents: 100, currency: 'USDT',
  address: 'TXyz1234567890abcdef', status: 'requested', requested_at: '2026-12-23T00:00:00Z',
  decided_at: null, decided_by: null, payout_reference: null, note: null,
};
const approved: Withdrawal = { ...requested, status: 'approved', decided_at: '2026-12-23T01:00:00Z',
  decided_by: 'root' };

beforeEach(() => {
  apiMock.billingAdminPayments.mockResolvedValue([]);
  apiMock.billingAdminCommissions.mockResolvedValue([]);
  apiMock.billingAdminWithdrawals.mockResolvedValue([requested]);
  apiMock.billingAdminDecideWithdrawal.mockResolvedValue(approved);
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('billing administration', () => {
  it('approves a requested withdrawal and records its payout reference', async () => {
    const { rerender } = render(<BillingAdminPanel />);
    expect(await screen.findByText('requested')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(apiMock.billingAdminDecideWithdrawal).toHaveBeenCalledWith(
      'w-requested', 'approve', undefined, 'csrf-admin'));

    apiMock.billingAdminWithdrawals.mockResolvedValue([approved]);
    apiMock.billingAdminPayWithdrawal.mockResolvedValue({ ...approved, status: 'paid',
      payout_reference: 'tx-0xabc123' });
    rerender(<BillingAdminPanel />);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    fireEvent.change(await screen.findByLabelText('Payout reference'), { target: { value: 'tx-0xabc123' } });
    fireEvent.click(screen.getByRole('button', { name: 'Record payout' }));
    await waitFor(() => expect(apiMock.billingAdminPayWithdrawal).toHaveBeenCalledWith(
      'w-requested', 'tx-0xabc123', undefined, 'csrf-admin'));
  });

  it('blocks a payout without a reference', async () => {
    apiMock.billingAdminWithdrawals.mockResolvedValue([approved]);
    render(<BillingAdminPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Record payout' }));
    expect(await screen.findByText(/Enter the payout reference/)).toBeInTheDocument();
    expect(apiMock.billingAdminPayWithdrawal).not.toHaveBeenCalled();
  });
});
