import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { App } from '../app/App';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: { authSession: vi.fn(), billingPlans: vi.fn() },
  ApiError: class ApiError extends Error {},
}));

const apiMock = vi.mocked(api);

beforeEach(() => {
  apiMock.authSession.mockResolvedValue({ user: null, csrf_token: null });
  apiMock.billingPlans.mockResolvedValue({
    plan: { name: 'premium_monthly', price_usd_cents: 1000, currency: 'USD',
      trial_days: 30, subscription_days: 30, commission_rate_bps: 1000 },
    provider: { name: 'sandbox_btcpay', mode: 'sandbox', sandbox: true },
    note: 'Sandbox payment provider only.',
  });
});
afterEach(() => { cleanup(); vi.resetAllMocks(); });

describe('public referral route', () => {
  it('renders the referral program page for guests from the public navigation', async () => {
    render(<MemoryRouter initialEntries={['/referral']}><App /></MemoryRouter>);
    expect(await screen.findByRole('heading', { name: 'Referral program' })).toBeInTheDocument();
    expect(await screen.findByText('10% commission')).toBeInTheDocument();
    expect(screen.getByText('SIGN IN REQUIRED')).toBeInTheDocument();
    expect(screen.getAllByRole('link', { name: 'Referrals' }).length).toBeGreaterThan(0);
    expect(apiMock.authSession).toHaveBeenCalled();
  });
});
