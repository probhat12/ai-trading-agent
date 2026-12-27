import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { Withdrawal } from '../api/contracts';
import { BillingAdminPanel } from '../pages/BillingAdminPanel';

vi.mock('../api/client', () => ({ api: {
  billingAdminPayments: vi.fn(), billingAdminCommissions: vi.fn(),
  billingAdminReferrals: vi.fn(), billingAdminWithdrawals: vi.fn(),
  billingAdminRevealWithdrawalAddress: vi.fn(),
  billingAdminDecideWithdrawal: vi.fn(), billingAdminPayWithdrawal: vi.fn(),
  billingAdminDecideReferral: vi.fn(), billingAdminDecideCommission: vi.fn(),
  billingAdminReverseCommission: vi.fn(), billingAdminRefundPayment: vi.fn(),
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
  apiMock.billingAdminReferrals.mockResolvedValue([]);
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

  it('confirms a pending referral and reverses an approved commission', async () => {
    apiMock.billingAdminReferrals.mockResolvedValue([{
      referral_id: 'r-pending', referrer_user_id: 'u-referrer', referred_user_id: 'u-buyer',
      referral_code: 'ABCD2345', created_at: '2026-12-24T00:00:00Z', status: 'pending',
      risk_flags: '["high_referral_velocity"]', reviewed_at: null, reviewed_by: null, note: null,
    }]);
    apiMock.billingAdminCommissions.mockResolvedValue([{
      commission_id: 'c-approved', payment_id: 'p-1', referral_id: 'r-pending',
      referrer_user_id: 'u-referrer', referred_user_id: 'u-buyer', amount_usd_cents: 100,
      rate_bps: 1000, status: 'approved', earned_at: '2026-12-24T00:00:00Z',
      paid_at: null, withdrawal_id: null,
    }]);
    apiMock.billingAdminDecideReferral.mockResolvedValue({
      referral_id: 'r-pending', referrer_user_id: 'u-referrer', referred_user_id: 'u-buyer',
      referral_code: 'ABCD2345', created_at: '2026-12-24T00:00:00Z', status: 'confirmed',
      risk_flags: '["high_referral_velocity"]', reviewed_at: '2026-12-24T01:00:00Z',
      reviewed_by: 'root', note: null,
    });
    apiMock.billingAdminReverseCommission.mockResolvedValue({
      commission_id: 'c-approved', payment_id: 'p-1', referral_id: 'r-pending',
      referrer_user_id: 'u-referrer', referred_user_id: 'u-buyer', amount_usd_cents: 100,
      rate_bps: 1000, status: 'reversed', earned_at: '2026-12-24T00:00:00Z',
      paid_at: null, withdrawal_id: null, reversal_reason: 'chargeback',
    });
    render(<BillingAdminPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Confirm referral' }));
    await waitFor(() => expect(apiMock.billingAdminDecideReferral).toHaveBeenCalledWith(
      'r-pending', 'confirm', undefined, 'csrf-admin'));
    fireEvent.change(await screen.findByLabelText('Commission reason'), { target: { value: 'chargeback' } });
    fireEvent.click(await screen.findByRole('button', { name: 'Reverse commission' }));
    await waitFor(() => expect(apiMock.billingAdminReverseCommission).toHaveBeenCalledWith(
      'c-approved', 'chargeback', 'csrf-admin'));
  });

  it('blocks a payout without a reference', async () => {
    apiMock.billingAdminWithdrawals.mockResolvedValue([approved]);
    render(<BillingAdminPanel />);
    fireEvent.click(await screen.findByRole('button', { name: 'Record payout' }));
    expect(await screen.findByText(/Enter the payout reference/)).toBeInTheDocument();
    expect(apiMock.billingAdminPayWithdrawal).not.toHaveBeenCalled();
  });

  it('sends a partial refund amount in cents from the admin UI', async () => {
    const payment = { payment_id: 'pay-partial-1', user_id: 'u-viewer',
      provider: 'sandbox_btcpay', provider_payment_id: 'sbx_inv', amount_usd_cents: 1000,
      currency: 'USD', status: 'verified' as const, created_at: '2026-12-24T00:00:00Z',
      verified_at: '2026-12-24T00:01:00Z' };
    apiMock.billingAdminPayments.mockResolvedValue([payment]);
    apiMock.billingAdminRefundPayment.mockResolvedValue({ ...payment,
      refunded_at: '2026-12-24T01:00:00Z', refunded_usd_cents: 400 });
    render(<BillingAdminPanel />);
    fireEvent.change(await screen.findByLabelText('Refund reason'),
      { target: { value: 'partial goodwill' } });
    fireEvent.change(screen.getByLabelText('Partial refund amount (USD)'),
      { target: { value: '4.00' } });
    fireEvent.click(screen.getByRole('button', { name: 'Refund' }));
    await waitFor(() => expect(apiMock.billingAdminRefundPayment).toHaveBeenCalledWith(
      'pay-partial-1', 'partial goodwill', 'csrf-admin', 400));
    expect(await screen.findByText(/Payment pay-part was refunded/)).toBeInTheDocument();
  });
});
