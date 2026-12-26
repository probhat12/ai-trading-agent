import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '../api/client';
import type { AuditEntry, AuthUser } from '../api/contracts';
import { AdminPage } from '../pages/AdminPage';

const authState = vi.hoisted(() => ({ role: 'admin' as 'admin' | 'viewer' | 'guest' }));
vi.mock('../api/client', () => ({ api: {
  authUsers: vi.fn(), authAudit: vi.fn(), authCreateUser: vi.fn(), authUpdateUser: vi.fn(),
  billingAdminPayments: vi.fn(), billingAdminCommissions: vi.fn(), billingAdminWithdrawals: vi.fn(),
  billingAdminReferrals: vi.fn(), billingAdminDecideWithdrawal: vi.fn(), billingAdminPayWithdrawal: vi.fn(),
  billingAdminDecideReferral: vi.fn(), billingAdminDecideCommission: vi.fn(),
  billingAdminReverseCommission: vi.fn(), billingAdminRefundPayment: vi.fn(),
} }));
vi.mock('../auth/AuthContext', () => ({ useAuth: () => ({
  user: authState.role === 'guest' ? null : { user_id: 'admin-1', username: 'root', role: authState.role, active: true, created_at: '2026-01-01T00:00:00Z' },
  csrfToken: 'csrf-test',
}) }));

const apiMock = vi.mocked(api);
const admin: AuthUser = { user_id: 'admin-1', username: 'root', role: 'admin', active: true, created_at: '2026-01-01T00:00:00Z' };
const viewer: AuthUser = { user_id: 'viewer-1', username: 'analyst', role: 'viewer', active: true, created_at: '2026-02-01T00:00:00Z' };
const audit: AuditEntry[] = [
  { audit_id: 'a1', occurred_at: '2026-03-01T10:00:00Z', event: 'login.success', actor: 'root', target: 'admin-1', address: '127.0.0.1', detail: null },
  { audit_id: 'a2', occurred_at: '2026-03-01T09:00:00Z', event: 'login.failure', actor: 'stranger', target: null, address: '127.0.0.1', detail: null },
];

beforeEach(() => {
  authState.role = 'admin';
  apiMock.authUsers.mockResolvedValue([admin, viewer]);
  apiMock.authAudit.mockResolvedValue(audit);
  apiMock.authCreateUser.mockResolvedValue({ ...viewer, user_id: 'viewer-2', username: 'new-analyst' });
  apiMock.authUpdateUser.mockResolvedValue({ ...viewer, active: false });
  apiMock.billingAdminPayments.mockResolvedValue([]);
  apiMock.billingAdminCommissions.mockResolvedValue([]);
  apiMock.billingAdminReferrals.mockResolvedValue([]);
  apiMock.billingAdminWithdrawals.mockResolvedValue([]);
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('admin workspace', () => {
  it('lists accounts and the audit log without offering self-disable', async () => {
    render(<AdminPage />);
    expect(await screen.findByText('analyst')).toBeInTheDocument();
    expect(screen.getByText('login.success')).toBeInTheDocument();
    expect(screen.getByText('login.failure')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /disable/i })).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: /disable/i })).toHaveLength(1);
    expect(screen.getByRole('combobox', { name: 'Role for root' })).toBeDisabled();
  });

  it('creates an account and reports the result', async () => {
    render(<AdminPage />);
    await screen.findByText('analyst');
    fireEvent.change(screen.getByLabelText('Username'), { target: { value: 'new-analyst' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'a sufficiently long password' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }));
    await waitFor(() => expect(apiMock.authCreateUser).toHaveBeenCalledWith(
      { username: 'new-analyst', password: 'a sufficiently long password', role: 'viewer' }, 'csrf-test'));
    expect(await screen.findByText('Account new-analyst created.')).toBeInTheDocument();
  });

  it('disables a viewer account', async () => {
    render(<AdminPage />);
    await screen.findByText('analyst');
    fireEvent.click(screen.getByRole('button', { name: 'Disable' }));
    await waitFor(() => expect(apiMock.authUpdateUser).toHaveBeenCalledWith('viewer-1', { active: false }, 'csrf-test'));
  });

  it('restricts viewers without calling the admin APIs', async () => {
    authState.role = 'viewer';
    render(<AdminPage />);
    expect(await screen.findByText('Administrator access required')).toBeInTheDocument();
    expect(apiMock.authUsers).not.toHaveBeenCalled();
    expect(apiMock.authAudit).not.toHaveBeenCalled();
  });

  it('shows a login and signup gate to guests without calling the admin APIs', async () => {
    authState.role = 'guest';
    render(<MemoryRouter initialEntries={['/admin']}><AdminPage /></MemoryRouter>);
    expect(await screen.findByText('Sign in or create an account for administrator access.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Create account' })).toHaveAttribute('href', '/register?next=%2Fadmin');
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/login?next=%2Fadmin');
    expect(apiMock.authUsers).not.toHaveBeenCalled();
    expect(apiMock.authAudit).not.toHaveBeenCalled();
  });
});
