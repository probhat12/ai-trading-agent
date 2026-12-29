import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { api } from '../api/client';
import type { BillingStatus, ReferralSummary, WithdrawalList } from '../api/contracts';
import { BillingPage } from '../pages/BillingPage';

vi.mock('../api/client', () => ({ api: {
  billingStatus: vi.fn(), billingReferrals: vi.fn(), billingWithdrawals: vi.fn(), billingPayments: vi.fn(),
  billingCheckout: vi.fn(), billingSandboxConfirm: vi.fn(), billingRequestWithdrawal: vi.fn(),
  billingPlans: vi.fn(), billingResendVerification: vi.fn(),
} }));
const registerMock = vi.fn();
vi.mock('../auth/AuthContext', () => ({ useAuth: () => ({
  user: { user_id: 'u-viewer', username: 'analyst', role: 'viewer', active: true, created_at: '2026-01-01T00:00:00Z' },
  csrfToken: 'csrf-billing', register: registerMock,
}) }));

const apiMock = vi.mocked(api);

const status: BillingStatus = {
  entitlement: { premium: true, reason: 'trial', account_kind: 'self', trial_ends_at: '2027-01-20T00:00:00Z',
    subscription_status: null, subscription_ends_at: null, referral_code: 'ABCD2345',
    referred_by_user_id: null },
  plan: { name: 'premium_monthly', price_usd_cents: 1000, currency: 'USD', trial_days: 30,
    subscription_days: 30, commission_rate_bps: 1000 },
  subscription: null,
  commission_balance: { earned_usd_cents: 100, paid_usd_cents: 0, reserved_usd_cents: 0, available_usd_cents: 100 },
  provider: { name: 'sandbox_btcpay', mode: 'sandbox', sandbox: true, configured: true },
  email: { email: 'analyst@example.test', verified: true, verified_at: '2026-12-24T00:00:00Z',
    pending_until: null },
};

const referrals: ReferralSummary = {
  referral_code: 'ABCD2345',
  referrals: [{ referral_id: 'r1', referrer_user_id: 'u-viewer', referred_user_id: 'u-buyer',
    referral_code: 'ABCD2345', created_at: '2026-12-20T00:00:00Z', earned_usd_cents: 100,
    referred_username: 'buyer-one' }],
  commissions: [{ commission_id: 'c1', payment_id: 'p1', referral_id: 'r1', referrer_user_id: 'u-viewer',
    referred_user_id: 'u-buyer', amount_usd_cents: 100, rate_bps: 1000, status: 'approved',
    earned_at: '2026-12-21T00:00:00Z', paid_at: null, withdrawal_id: null }],
  commission_balance: status.commission_balance,
};

const withdrawals: WithdrawalList = { items: [], commission_balance: status.commission_balance };

beforeEach(() => {
  apiMock.billingStatus.mockResolvedValue(status);
  apiMock.billingReferrals.mockResolvedValue(referrals);
  apiMock.billingWithdrawals.mockResolvedValue(withdrawals);
  apiMock.billingPayments.mockResolvedValue([]);
  apiMock.billingCheckout.mockResolvedValue({
    payment: { payment_id: 'pay-12345678', user_id: 'u-viewer', provider: 'sandbox_btcpay',
      provider_payment_id: 'sbx_inv', amount_usd_cents: 1000, currency: 'USD', status: 'pending',
      created_at: '2026-12-24T00:00:00Z', verified_at: null },
    invoice_id: 'sbx_inv', provider: 'sandbox_btcpay', sandbox: true, amount_usd_cents: 1000,
    currency: 'USD', note: 'Sandbox invoice only.',
  });
  apiMock.billingSandboxConfirm.mockResolvedValue({ ok: true, outcome: 'verified' });
  apiMock.billingRequestWithdrawal.mockResolvedValue({
    withdrawal_id: 'w1', user_id: 'u-viewer', amount_usd_cents: 1000, currency: 'USDT',
    address: 'TXyz1234567890abcdef', status: 'requested', requested_at: '2026-12-24T00:00:00Z',
    decided_at: null, decided_by: null, payout_reference: null, note: null,
  });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

const renderPage = () => render(<MemoryRouter><BillingPage /></MemoryRouter>);

describe('billing page', () => {
  it('shows trial state, referral code, ledger and payout balance', async () => {
    renderPage();
    expect(await screen.findByText(/Trial active until/)).toBeInTheDocument();
    expect(screen.getByText('ABCD2345')).toBeInTheDocument();
    expect(screen.getAllByText('$1.00').length).toBeGreaterThan(0);
    expect(screen.getByText('buyer-one')).toBeInTheDocument();
    expect(screen.getByText('approved')).toBeInTheDocument();
  });

  it('creates a sandbox invoice and confirms it through the signed webhook path', async () => {
    renderPage();
    await screen.findByText(/Trial active until/);
    fireEvent.click(screen.getByRole('button', { name: /Upgrade to Premium/ }));
    expect(await screen.findByText(/sbx_inv/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm sandbox payment' }));
    await waitFor(() => expect(apiMock.billingSandboxConfirm).toHaveBeenCalledWith('pay-12345678', 'csrf-billing'));
    expect(await screen.findByText(/webhook outcome: verified/)).toBeInTheDocument();
  });

  it('shows an unverified email status and resends the verification link', async () => {
    apiMock.billingStatus.mockResolvedValue({
      ...status,
      entitlement: { ...status.entitlement, premium: false, reason: 'email_verification_required' },
      email: { email: 'analyst@example.test', verified: false, verified_at: null,
        pending_until: '2026-12-25T00:00:00Z' },
    });
    apiMock.billingResendVerification.mockResolvedValue({
      verified: false, delivery: 'outbox', email: 'analyst@example.test',
    });
    renderPage();
    expect(await screen.findByText(/Verify your email address/)).toBeInTheDocument();
    expect(screen.getByText('NOT VERIFIED')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Resend verification email' }));
    await waitFor(() => expect(apiMock.billingResendVerification).toHaveBeenCalledWith('csrf-billing'));
    expect(await screen.findByText(/Verification email queued/)).toBeInTheDocument();
  });

  it('requests a withdrawal in cents and clears the form', async () => {
    renderPage();
    await screen.findByText(/Trial active until/);
    fireEvent.change(screen.getByLabelText('Amount (USD)'), { target: { value: '1.00' } });
    fireEvent.change(screen.getByLabelText('Payout address'), { target: { value: 'TXyz1234567890abcdef' } });
    fireEvent.click(screen.getByRole('button', { name: 'Request withdrawal' }));
    await waitFor(() => expect(apiMock.billingRequestWithdrawal).toHaveBeenCalledWith(
      { amount_usd_cents: 100, currency: 'USDT', address: 'TXyz1234567890abcdef' }, 'csrf-billing'));
    expect(await screen.findByText(/Withdrawal requested/)).toBeInTheDocument();
  });
});
