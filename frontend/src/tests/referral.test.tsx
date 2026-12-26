import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { api } from '../api/client';
import type { BillingPlans, ReferralSummary, WithdrawalList } from '../api/contracts';
import { ReferralPage } from '../pages/ReferralPage';

type TestUser = { user_id: string; username: string; role: 'admin' | 'viewer'; active: boolean; created_at: string };
const auth = vi.hoisted(() => ({
  current: { user: null as TestUser | null, csrfToken: null as string | null },
}));

vi.mock('../auth/AuthContext', () => ({ useAuth: () => auth.current }));
vi.mock('../api/client', () => ({ api: {
  billingPlans: vi.fn(), billingReferrals: vi.fn(), billingWithdrawals: vi.fn(),
  billingRequestWithdrawal: vi.fn(),
} }));

const apiMock = vi.mocked(api);
const plans: BillingPlans = {
  plan: { name: 'premium_monthly', price_usd_cents: 1000, currency: 'USD', trial_days: 30,
    subscription_days: 30, commission_rate_bps: 1000 },
  provider: { name: 'sandbox_btcpay', mode: 'sandbox', sandbox: true },
  note: 'Sandbox payment provider only.',
};
const viewer: TestUser = { user_id: 'u-viewer', username: 'analyst', role: 'viewer', active: true,
  created_at: '2026-01-01T00:00:00Z' };
const admin: TestUser = { user_id: 'u-admin', username: 'root', role: 'admin', active: true,
  created_at: '2026-01-01T00:00:00Z' };
const referrals: ReferralSummary = {
  referral_code: 'ABCD2345',
  referrals: [{ referral_id: 'r1', referrer_user_id: 'u-viewer', referred_user_id: 'u-buyer',
    referral_code: 'ABCD2345', created_at: '2026-12-20T00:00:00Z', earned_usd_cents: 100,
    referred_username: 'buyer-one', status: 'confirmed' }],
  commissions: [{ commission_id: 'c1', payment_id: 'p1', referral_id: 'r1',
    referrer_user_id: 'u-viewer', referred_user_id: 'u-buyer', amount_usd_cents: 100,
    rate_bps: 1000, status: 'approved', earned_at: '2026-12-21T00:00:00Z',
    paid_at: null, withdrawal_id: null }],
  commission_balance: { earned_usd_cents: 100, pending_usd_cents: 0, paid_usd_cents: 0,
    reserved_usd_cents: 0, available_usd_cents: 100 },
};
const withdrawals: WithdrawalList = {
  items: [{ withdrawal_id: 'w1', user_id: 'u-viewer', amount_usd_cents: 50, currency: 'USDT',
    address: 'TXyz1234567890abcdef', status: 'requested', requested_at: '2026-12-24T00:00:00Z',
    decided_at: null, decided_by: null, payout_reference: null, note: null }],
  commission_balance: referrals.commission_balance,
};

beforeEach(() => {
  auth.current = { user: null, csrfToken: null };
  apiMock.billingPlans.mockResolvedValue(plans);
  apiMock.billingReferrals.mockResolvedValue(referrals);
  apiMock.billingWithdrawals.mockResolvedValue(withdrawals);
  apiMock.billingRequestWithdrawal.mockResolvedValue({ ...withdrawals.items[0] });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

const renderPage = () => render(<MemoryRouter><ReferralPage /></MemoryRouter>);

describe('referral program page', () => {
  it('shows program rules and sign-in prompts to guests without loading personal data', async () => {
    renderPage();
    expect(await screen.findByText('10% commission')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Referral program' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'How referrals work' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Eligibility and payout rules' })).toBeInTheDocument();
    expect(screen.getByText(/Self-referral is blocked/)).toBeInTheDocument();
    expect(screen.getByText(/Unpaid commission that matches a refunded payment is reversed/)).toBeInTheDocument();
    expect(screen.getByText('SIGN IN REQUIRED')).toBeInTheDocument();
    expect(screen.getAllByRole('link', { name: 'Create account' }).length).toBeGreaterThan(0);
    expect(screen.getAllByRole('link', { name: 'Sign in' }).length).toBeGreaterThan(0);
    expect(screen.queryByText('ABCD2345')).not.toBeInTheDocument();
    expect(apiMock.billingReferrals).not.toHaveBeenCalled();
    expect(apiMock.billingWithdrawals).not.toHaveBeenCalled();
  });

  it('shows the signed-in user code, referred users, commissions and withdrawal options', async () => {
    auth.current = { user: viewer, csrfToken: 'csrf-referral' };
    renderPage();
    expect(await screen.findByText('ABCD2345')).toBeInTheDocument();
    expect(screen.getByText(/\/register\?ref=ABCD2345/)).toBeInTheDocument();
    expect(screen.getByText('buyer-one')).toBeInTheDocument();
    expect(screen.getByText('approved')).toBeInTheDocument();
    expect(screen.getAllByText('$1.00').length).toBeGreaterThan(0);
    expect(screen.getByRole('heading', { name: 'Withdrawals' })).toBeInTheDocument();
    expect(screen.queryByText('SIGN IN REQUIRED')).not.toBeInTheDocument();
    expect(apiMock.billingReferrals).toHaveBeenCalledTimes(1);
    expect(apiMock.billingWithdrawals).toHaveBeenCalledTimes(1);

    fireEvent.change(screen.getByLabelText('Amount (USD)'), { target: { value: '0.50' } });
    fireEvent.change(screen.getByLabelText('Payout address'), { target: { value: 'TXyz1234567890abcdef' } });
    fireEvent.click(screen.getByRole('button', { name: 'Request withdrawal' }));
    await waitFor(() => expect(apiMock.billingRequestWithdrawal).toHaveBeenCalledWith(
      { amount_usd_cents: 50, currency: 'USDT', address: 'TXyz1234567890abcdef' }, 'csrf-referral'));
  });

  it('lets an administrator use the same personal referral page', async () => {
    auth.current = { user: admin, csrfToken: 'csrf-admin' };
    renderPage();
    expect(await screen.findByText('ABCD2345')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Your referral code' })).toBeInTheDocument();
    expect(screen.queryByText('SIGN IN REQUIRED')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Referral review' })).not.toBeInTheDocument();
  });
});
