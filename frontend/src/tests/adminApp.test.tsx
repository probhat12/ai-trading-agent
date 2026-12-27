import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AdminApp } from '../admin/AdminApp';
import { adminApi } from '../admin/client';
import type {
  AdminDashboard, AdminPermission, AdminSession, UserDetail, UserList,
} from '../admin/types';
import { navigation } from '../app/navigation';

vi.mock('../admin/client', () => ({
  adminApi: {
    session: vi.fn(), login: vi.fn(), logout: vi.fn(), dashboard: vi.fn(),
    users: vi.fn(), user: vi.fn(), restrict: vi.fn(), unban: vi.fn(),
    grantPremium: vi.fn(), revokePremium: vi.fn(), audit: vi.fn(),
    administrators: vi.fn(), createAdministrator: vi.fn(), updateAdministrator: vi.fn(),
    billingPayments: vi.fn(), billingCommissions: vi.fn(), billingReferrals: vi.fn(),
    billingWithdrawals: vi.fn(), revealWithdrawalAddress: vi.fn(),
    decideReferral: vi.fn(), decideCommission: vi.fn(),
    reverseCommission: vi.fn(), refundPayment: vi.fn(), decideWithdrawal: vi.fn(),
    payWithdrawal: vi.fn(),
  },
  AdminApiError: class AdminApiError extends Error {
    constructor(message: string, readonly status?: number) {
      super(message);
      this.name = 'AdminApiError';
    }
  },
}));

const api = vi.mocked(adminApi);
const allPermissions: AdminPermission[] = [
  'dashboard:read', 'users:read', 'users:restrict', 'premium:manage',
  'billing:manage', 'audit:read', 'admins:manage',
];

function session(permissions: AdminPermission[], username = 'root',
  adminRole: 'owner' | 'finance' | 'support' = 'owner'): AdminSession {
  return {
    user: {
      user_id: 'admin-1', username, role: 'admin', active: true,
      created_at: '2026-01-01T00:00:00Z', admin_role: adminRole, permissions,
    },
    csrf_token: 'admin-csrf', permissions,
  };
}

const maskedWithdrawal = {
  withdrawal_id: 'w-requested', user_id: 'u-referrer', amount_usd_cents: 100,
  currency: 'USDT', address: 'TXyz…cdef', status: 'requested' as const,
  requested_at: '2026-12-24T00:00:00Z', decided_at: null, decided_by: null,
  payout_reference: null, note: null,
};
const fullAddress = 'TXyz1234567890abcdef';

const dashboard: AdminDashboard = {
  generated_at: '2026-12-26T00:00:00Z',
  metrics: {
    total_registered_users: 12, active_users: 10, new_registrations_30d: 3,
    administrator_accounts: 1, verified_users: 4, trial_accounts: 2,
    premium_subscribers: 1, manual_premium_grants: 0, pending_withdrawals: 0,
    withdrawal_requested_count: 0, withdrawal_requested_usd_cents: 0,
    withdrawal_approved_count: 0, withdrawal_approved_usd_cents: 0,
    withdrawal_paid_count: 0, withdrawal_paid_usd_cents: 0,
    referral_commission_pending_usd_cents: 0,
    referral_commission_approved_unpaid_usd_cents: 0,
    payment_activity: {
      verified_payments: 1, verified_amount_usd_cents: 1900, last_30d_payments: 1,
      last_30d_amount_usd_cents: 1900, pending_payments: 0,
    },
  },
  visitor_statistics: { available: false, reason: 'No reliable visitor analytics source is configured.' },
  notifications: [{ kind: 'registration', severity: 'info', message: '3 new registration(s) in the last 30 days.' }],
};

const viewerSummary = {
  user_id: 'viewer-1', username: 'analyst', role: 'viewer' as const, admin_role: null,
  active: true, created_at: '2026-02-01T00:00:00Z', account_status: 'active', restriction: null,
  email: 'analyst@example.test', email_verified: true, email_verified_at: '2026-02-02T00:00:00Z',
  account_kind: 'self', trial_ends_at: null, referral_code: 'CODE1234',
  referred_by_user_id: null, risk_status: null, risk_reason: null, financial_access: true,
  subscription: null, manual_grant: null,
  entitlement: {
    premium: false, reason: 'free', account_kind: 'self', trial_ends_at: null,
    email_verified: true, admin_grant_until: null,
  },
};
const userList: UserList = { items: [viewerSummary], total: 1, page: 1, page_size: 25 };
const userDetail: UserDetail = {
  ...viewerSummary,
  restrictions: [],
  audit: [{
    audit_id: 'a1', occurred_at: '2026-03-01T10:00:00Z', event: 'login.success',
    actor: 'analyst', target: 'viewer-1', address: '127.0.0.1', detail: null,
  }],
  referral: null, referrals: [], commissions: [], commission_balance: {},
};
const restriction = {
  restriction_id: 'r1', user_id: 'viewer-1', action: 'ban' as const, reason: 'abuse',
  admin_id: 'admin-1', admin_username: 'root', created_at: '2026-03-02T10:00:00Z',
  expires_at: null, lifted_at: null, lifted_by: null, lift_reason: null,
};

beforeEach(() => {
  vi.clearAllMocks();
  api.session.mockResolvedValue({ user: null, csrf_token: null, permissions: [] });
  api.dashboard.mockResolvedValue(dashboard);
  api.users.mockResolvedValue(userList);
  api.user.mockResolvedValue(userDetail);
  api.restrict.mockResolvedValue(restriction);
  api.audit.mockResolvedValue([]);
  api.administrators.mockResolvedValue([]);
  api.billingPayments.mockResolvedValue([]);
  api.billingCommissions.mockResolvedValue([]);
  api.billingReferrals.mockResolvedValue([]);
  api.billingWithdrawals.mockResolvedValue([]);
});
afterEach(() => { cleanup(); });

describe('independent administrator frontend', () => {
  it('is not linked from the main-site navigation', () => {
    expect((navigation as ReadonlyArray<{ to: string }>).some((item) => item.to === '/admin')).toBe(false);
  });

  it('requires an administrator session and signs in through /admin/auth/login', async () => {
    api.login.mockResolvedValue(session(allPermissions));
    render(<AdminApp />);
    expect(await screen.findByRole('heading', { name: 'Administrator sign in' })).toBeInTheDocument();
    expect(api.dashboard).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('Username'), { target: { value: 'root' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'a strong admin password 91' } });
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    await waitFor(() => expect(api.login).toHaveBeenCalledWith('root', 'a strong admin password 91'));
    expect(await screen.findByRole('heading', { name: 'Administration overview' })).toBeInTheDocument();
    expect(await screen.findByText('Total registered users')).toBeInTheDocument();
    expect(screen.getByText('Total registered users').nextElementSibling).toHaveTextContent('12');
    expect(screen.getByText(/Unavailable: No reliable visitor analytics/)).toBeInTheDocument();
  });

  it('shows the server rejection for an ordinary account', async () => {
    const { AdminApiError } = await import('../admin/client');
    api.login.mockRejectedValue(new AdminApiError('Administrator access is required.', 403));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administrator sign in' });
    fireEvent.change(screen.getByLabelText('Username'), { target: { value: 'ordinary' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'a strong password 91' } });
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Administrator access is required.');
  });

  it('searches users, opens account details and bans an account', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    expect(await screen.findByText('analyst')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Search users'), { target: { value: 'ana' } });
    fireEvent.click(screen.getByRole('button', { name: 'Search' }));
    await waitFor(() => expect(api.users).toHaveBeenCalledWith({
      query: 'ana', status: '', role: '', verified: '', page: 1, page_size: 25,
    }));
    fireEvent.click(screen.getByRole('button', { name: 'Details for analyst' }));
    expect(await screen.findByRole('heading', { name: 'Account details · analyst' })).toBeInTheDocument();
    expect(api.user).toHaveBeenCalledWith('viewer-1');
    fireEvent.change(screen.getByLabelText('Ban reason'), { target: { value: 'abuse' } });
    fireEvent.click(screen.getByRole('button', { name: 'Ban user' }));
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByText('Ban this account?')).toBeInTheDocument();
    expect(screen.getByText('analyst (viewer-1)')).toBeInTheDocument();
    expect(screen.getByText('Ban with no end date')).toBeInTheDocument();
    expect(screen.getByText('abuse')).toBeInTheDocument();
    expect(api.restrict).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm ban' }));
    await waitFor(() => expect(api.restrict).toHaveBeenCalledWith(
      'viewer-1', { action: 'ban', reason: 'abuse' }, 'admin-csrf'));
    expect(await screen.findByRole('status')).toHaveTextContent('Account banned.');
  });

  it('cancels a confirmed action without calling the API', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    await screen.findByText('analyst');
    fireEvent.click(screen.getByRole('button', { name: 'Details for analyst' }));
    await screen.findByRole('heading', { name: 'Account details · analyst' });
    fireEvent.change(screen.getByLabelText('Ban reason'), { target: { value: 'abuse' } });
    fireEvent.click(screen.getByRole('button', { name: 'Ban user' }));
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(api.restrict).not.toHaveBeenCalled();
  });

  it('prevents duplicate submissions while a confirmed action is in flight', async () => {
    let resolveBan!: (value: typeof restriction) => void;
    const pendingBan = new Promise<typeof restriction>((resolve) => { resolveBan = resolve; });
    api.restrict.mockReturnValue(pendingBan);
    api.session.mockResolvedValue(session(allPermissions));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    await screen.findByText('analyst');
    fireEvent.click(screen.getByRole('button', { name: 'Details for analyst' }));
    await screen.findByRole('heading', { name: 'Account details · analyst' });
    fireEvent.change(screen.getByLabelText('Ban reason'), { target: { value: 'abuse' } });
    fireEvent.click(screen.getByRole('button', { name: 'Ban user' }));
    fireEvent.click(screen.getByRole('button', { name: 'Confirm ban' }));
    const confirm = screen.getByRole('button', { name: 'Working…' });
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(api.restrict).toHaveBeenCalledTimes(1);
    await act(async () => { resolveBan(restriction); await pendingBan; });
    expect(await screen.findByRole('status')).toHaveTextContent('Account banned.');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('confirms financial actions with their details before calling the API', async () => {
    const payment = {
      payment_id: 'pay-12345678', user_id: 'buyer-user', provider: 'sandbox_btcpay',
      provider_payment_id: 'sbx_1', amount_usd_cents: 1000, currency: 'USD',
      status: 'verified' as const, created_at: '2026-12-24T00:00:00Z',
      verified_at: '2026-12-24T00:01:00Z',
    };
    api.session.mockResolvedValue(session(allPermissions));
    api.billingPayments.mockResolvedValue([payment]);
    api.refundPayment.mockResolvedValue({ ...payment, refunded_at: '2026-12-25T00:00:00Z', refunded_usd_cents: 1000 });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await screen.findByText('$10.00');
    fireEvent.change(screen.getByLabelText('Refund reason'), { target: { value: 'chargeback' } });
    fireEvent.click(screen.getByRole('button', { name: 'Refund' }));
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByText('Refund this payment?')).toBeInTheDocument();
    expect(screen.getByText('pay-12345678')).toBeInTheDocument();
    expect(screen.getByText('Full refund ($10.00)')).toBeInTheDocument();
    expect(screen.getByText('chargeback')).toBeInTheDocument();
    expect(api.refundPayment).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm refund' }));
    await waitFor(() => expect(api.refundPayment).toHaveBeenCalledWith(
      'pay-12345678', 'chargeback', 'admin-csrf', undefined));
  });

  it('hides financial details from support administrators in the user view', async () => {
    const support: AdminPermission[] = ['dashboard:read', 'users:read', 'users:restrict', 'audit:read'];
    api.session.mockResolvedValue(session(support, 'support-admin', 'support'));
    api.user.mockResolvedValue({
      ...userDetail, financial_access: false, entitlement: null, subscription: null,
      manual_grant: null, referral: null, referrals: [], commissions: [], commission_balance: null,
    });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    await screen.findByText('analyst');
    fireEvent.click(screen.getByRole('button', { name: 'Details for analyst' }));
    await screen.findByRole('heading', { name: 'Account details · analyst' });
    expect(screen.getByText('Financial details are hidden for your administrator role.'))
      .toBeInTheDocument();
    expect(screen.queryByText('Premium')).not.toBeInTheDocument();
    expect(screen.queryByText('Subscription')).not.toBeInTheDocument();
    expect(screen.queryByText('Admin grant')).not.toBeInTheDocument();
  });

  it('confirms administrator role changes before calling the API', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    api.administrators.mockResolvedValue([{
      user_id: 'admin-2', username: 'other-admin', role: 'admin', active: true,
      created_at: '2026-02-01T00:00:00Z', admin_role: 'support', permissions: [],
    }]);
    api.updateAdministrator.mockResolvedValue({
      user_id: 'admin-2', username: 'other-admin', role: 'admin', active: true,
      created_at: '2026-02-01T00:00:00Z', admin_role: 'finance', permissions: [],
    });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Administrators' }));
    await screen.findByText('other-admin');
    fireEvent.change(screen.getByLabelText('Administrator role for other-admin'),
      { target: { value: 'finance' } });
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByText('Role changes from support to finance')).toBeInTheDocument();
    expect(api.updateAdministrator).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: 'Confirm role change' }));
    await waitFor(() => expect(api.updateAdministrator).toHaveBeenCalledWith(
      'admin-2', { admin_role: 'finance' }, 'admin-csrf'));
  });

  it('shows support administrators only their permitted actions', async () => {
    const support: AdminPermission[] = ['dashboard:read', 'users:read', 'users:restrict', 'audit:read'];
    api.session.mockResolvedValue(session(support, 'support-admin'));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    expect(screen.getByRole('button', { name: 'Users' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Audit log' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Billing' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Administrators' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    await screen.findByText('analyst');
    fireEvent.click(screen.getByRole('button', { name: 'Details for analyst' }));
    await screen.findByRole('heading', { name: 'Account details · analyst' });
    expect(screen.getByRole('button', { name: 'Ban user' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Suspend user' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Grant premium' })).not.toBeInTheDocument();
  });

  it('filters withdrawals by status in the billing panel', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    const requested = {
      withdrawal_id: 'w-requested', user_id: 'u-referrer', amount_usd_cents: 100,
      currency: 'USDT', address: 'TXyz1234567890abcdef', status: 'requested' as const,
      requested_at: '2026-12-24T00:00:00Z', decided_at: null, decided_by: null,
      payout_reference: null, note: null, username: 'referrer',
      email: 'referrer@example.test', available_usd_cents: 0, earned_usd_cents: 100,
      pending_usd_cents: 0, paid_usd_cents: 0, reserved_usd_cents: 100,
    };
    const approved = { ...requested, withdrawal_id: 'w-approved', amount_usd_cents: 200,
      status: 'approved' as const };
    api.billingWithdrawals.mockResolvedValueOnce([requested, approved])
      .mockResolvedValueOnce([approved]);
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await waitFor(() => expect(api.billingWithdrawals).toHaveBeenCalledWith(undefined));
    expect(await screen.findByText('requested')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('Status filter'), { target: { value: 'approved' } });
    await waitFor(() => expect(api.billingWithdrawals).toHaveBeenCalledWith('approved'));
    await waitFor(() => expect(screen.queryByText('requested')).not.toBeInTheDocument());
    expect(screen.getAllByText('approved').length).toBeGreaterThan(0);
  });

  it('keeps payout addresses masked until an authorized reveal succeeds', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    const requested = {
      withdrawal_id: 'w-requested', user_id: 'u-referrer', amount_usd_cents: 100,
      currency: 'USDT', address: 'TXyz…cdef', status: 'requested' as const,
      requested_at: '2026-12-24T00:00:00Z', decided_at: null, decided_by: null,
      payout_reference: null, note: null,
    };
    api.billingWithdrawals.mockResolvedValue([requested]);
    api.revealWithdrawalAddress.mockResolvedValue({
      withdrawal_id: 'w-requested', address: 'TXyz1234567890abcdef',
    });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    const masked = await screen.findByText('TXyz…cdef');
    expect(masked).not.toHaveAttribute('title');
    expect(screen.queryByText('TXyz1234567890abcdef')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Copy payout address' })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
    await waitFor(() => expect(api.revealWithdrawalAddress).toHaveBeenCalledWith('w-requested'));
    expect(await screen.findByText('TXyz1234567890abcdef')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy payout address' })).toBeInTheDocument();
  });

  it('does not reveal a payout address when the reveal request fails', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    const requested = {
      withdrawal_id: 'w-requested', user_id: 'u-referrer', amount_usd_cents: 100,
      currency: 'USDT', address: 'TXyz…cdef', status: 'requested' as const,
      requested_at: '2026-12-24T00:00:00Z', decided_at: null, decided_by: null,
      payout_reference: null, note: null,
    };
    api.billingWithdrawals.mockResolvedValue([requested]);
    api.revealWithdrawalAddress.mockRejectedValue(new Error('Your administrator role does not allow this action.'));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await screen.findByText('TXyz…cdef');
    fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Your administrator role does not allow this action.');
    expect(screen.queryByText('TXyz1234567890abcdef')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Copy payout address' })).not.toBeInTheDocument();
  });

  it('lets a finance administrator reveal the payout address', async () => {
    const finance: AdminPermission[] = ['dashboard:read', 'users:read', 'billing:manage', 'audit:read'];
    api.session.mockResolvedValue(session(finance, 'finance-admin', 'finance'));
    api.billingWithdrawals.mockResolvedValue([maskedWithdrawal]);
    api.revealWithdrawalAddress.mockResolvedValue({
      withdrawal_id: 'w-requested', address: fullAddress,
    });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await screen.findByText('TXyz…cdef');
    expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
    await waitFor(() => expect(api.revealWithdrawalAddress).toHaveBeenCalledWith('w-requested'));
    expect(await screen.findByText(fullAddress)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy payout address' })).toBeInTheDocument();
  });

  it('copies a revealed payout address to the clipboard', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText }, configurable: true,
    });
    api.session.mockResolvedValue(session(allPermissions));
    api.billingWithdrawals.mockResolvedValue([maskedWithdrawal]);
    api.revealWithdrawalAddress.mockResolvedValue({
      withdrawal_id: 'w-requested', address: fullAddress,
    });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await screen.findByText('TXyz…cdef');
    fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
    await screen.findByText(fullAddress);
    fireEvent.click(screen.getByRole('button', { name: 'Copy payout address' }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(fullAddress));
    expect(await screen.findByRole('status')).toHaveTextContent('Payout address copied');
  });

  it('hides the revealed payout address after the panel unmounts', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    api.billingWithdrawals.mockResolvedValue([maskedWithdrawal]);
    api.revealWithdrawalAddress.mockResolvedValue({
      withdrawal_id: 'w-requested', address: fullAddress,
    });
    const { unmount, container } = render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await screen.findByText('TXyz…cdef');
    fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
    await screen.findByText(fullAddress);
    unmount();
    expect(container.textContent).not.toContain(fullAddress);
    expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
  });

  it('ignores a reveal response that arrives after the panel unmounts', async () => {
    let resolveReveal!: (value: { withdrawal_id: string; address: string }) => void;
    const pendingReveal = new Promise<{ withdrawal_id: string; address: string }>((resolve) => {
      resolveReveal = resolve;
    });
    const setTimeoutSpy = vi.spyOn(window, 'setTimeout');
    try {
      api.session.mockResolvedValue(session(allPermissions));
      api.billingWithdrawals.mockResolvedValue([maskedWithdrawal]);
      api.revealWithdrawalAddress.mockReturnValue(pendingReveal);
      const { unmount, container } = render(<AdminApp />);
      await screen.findByRole('heading', { name: 'Administration overview' });
      fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
      await screen.findByText('TXyz…cdef');
      fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
      await waitFor(() => expect(api.revealWithdrawalAddress).toHaveBeenCalledWith('w-requested'));
      unmount();
      await act(async () => {
        resolveReveal({ withdrawal_id: 'w-requested', address: fullAddress });
        await pendingReveal;
      });
      const revealTimers = setTimeoutSpy.mock.calls.filter(([, delay]) => delay === 60_000);
      expect(revealTimers).toHaveLength(0);
      expect(container.textContent).not.toContain(fullAddress);
      expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
      expect(screen.queryByText('TXyz…cdef')).not.toBeInTheDocument();
    } finally {
      setTimeoutSpy.mockRestore();
    }
  });

  it('hides the revealed payout address when navigating to another section', async () => {
    api.session.mockResolvedValue(session(allPermissions));
    api.billingWithdrawals.mockResolvedValue([maskedWithdrawal]);
    api.revealWithdrawalAddress.mockResolvedValue({
      withdrawal_id: 'w-requested', address: fullAddress,
    });
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    await screen.findByText('TXyz…cdef');
    fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
    await screen.findByText(fullAddress);
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    await screen.findByText('analyst');
    expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain(fullAddress);
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    expect(await screen.findByText('TXyz…cdef')).toBeInTheDocument();
    expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
  });

  it('hides the revealed address manually and after 60 seconds', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      api.session.mockResolvedValue(session(allPermissions));
      api.billingWithdrawals.mockResolvedValue([maskedWithdrawal]);
      api.revealWithdrawalAddress.mockResolvedValue({
        withdrawal_id: 'w-requested', address: fullAddress,
      });
      render(<AdminApp />);
      await screen.findByRole('heading', { name: 'Administration overview' });
      fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
      await screen.findByText('TXyz…cdef');
      fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
      expect(await screen.findByText(fullAddress)).toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Hide payout address' }));
      expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
      fireEvent.click(screen.getByRole('button', { name: 'Reveal payout address' }));
      expect(await screen.findByText(fullAddress)).toBeInTheDocument();
      act(() => { vi.advanceTimersByTime(30_000); });
      expect(screen.getByText(fullAddress)).toBeInTheDocument();
      act(() => { vi.advanceTimersByTime(30_001); });
      expect(screen.queryByText(fullAddress)).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows finance administrators billing without account restrictions', async () => {
    const finance: AdminPermission[] = ['dashboard:read', 'users:read', 'billing:manage', 'audit:read'];
    api.session.mockResolvedValue(session(finance, 'finance-admin'));
    render(<AdminApp />);
    await screen.findByRole('heading', { name: 'Administration overview' });
    expect(screen.getByRole('button', { name: 'Billing' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Administrators' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Users' }));
    await screen.findByText('analyst');
    fireEvent.click(screen.getByRole('button', { name: 'Details for analyst' }));
    await screen.findByRole('heading', { name: 'Account details · analyst' });
    expect(screen.queryByRole('button', { name: 'Ban user' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Grant premium' })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Billing' }));
    expect(await screen.findByRole('heading', { name: 'Billing, payments and payouts' })).toBeInTheDocument();
  });
});
