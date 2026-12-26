import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { api } from '../api/client';
import { RegisterPage } from '../pages/RegisterPage';
import { VerifyEmailPage } from '../pages/VerifyEmailPage';

const registerMock = vi.fn();
vi.mock('../auth/AuthContext', () => ({ useAuth: () => ({ register: registerMock }) }));
vi.mock('../api/client', () => ({ ApiError: class ApiError extends Error {}, api: {
  authVerifyEmail: vi.fn(),
} }));

const apiMock = vi.mocked(api);

beforeEach(() => {
  registerMock.mockResolvedValue({
    user: { user_id: 'u1', username: 'new-user', role: 'viewer', active: true,
      created_at: '2026-12-24T00:00:00Z' },
    csrf_token: 'csrf-1', trial_ends_at: '2027-01-23T00:00:00Z',
    referral_code: 'ABCD2345', email: 'new@example.test', email_verified: false,
  });
  apiMock.authVerifyEmail.mockResolvedValue({ verified: true, email: 'new@example.test',
    verified_at: '2026-12-24T00:05:00Z' });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('registration email verification', () => {
  it('requires an email address and sends it with the registration request', async () => {
    render(<MemoryRouter initialEntries={['/register?ref=ABCD2345']}><RegisterPage /></MemoryRouter>);
    fireEvent.change(screen.getByLabelText('Username'), { target: { value: 'new-user' } });
    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'new@example.test' } });
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'a sufficiently long password' } });
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }));
    await waitFor(() => expect(registerMock).toHaveBeenCalledWith(
      'new-user', 'a sufficiently long password', 'new@example.test', 'ABCD2345'));
  });

  it('marks the email verified when the verification page consumes a token', async () => {
    render(<MemoryRouter initialEntries={['/verify-email?token=abc123']}><VerifyEmailPage /></MemoryRouter>);
    expect(await screen.findByText(/Email verified: new@example.test/)).toBeInTheDocument();
    await waitFor(() => expect(apiMock.authVerifyEmail).toHaveBeenCalledWith('abc123'));
  });

  it('shows a clear error when the verification link has no token', async () => {
    render(<MemoryRouter initialEntries={['/verify-email']}><VerifyEmailPage /></MemoryRouter>);
    expect(await screen.findByText(/has no token/)).toBeInTheDocument();
    expect(apiMock.authVerifyEmail).not.toHaveBeenCalled();
  });
});
