# Monetization checkpoint — 24 December 2026

## Completed

Backend:

- `backend/app/billing/__init__.py`, `access.py`, `repository.py`, `service.py`,
  `api.py`
- `billing_schema_migrations` version 1 (profiles, referrals, subscriptions,
  payments, commissions, withdrawals, webhook events)
- `POST /auth/register` with optional referral code and 30-day trial
- Premium entitlement checked in `AuthenticationMiddleware` (HTTP 402)
- Signed `POST /billing/webhooks/btcpay` (HMAC-SHA256, replay protection)
- Sandbox checkout and sandbox confirmation
- 10% commission ledger and manual withdrawal approval/payout
- Existing `auth_audit_log` reused for billing events
- Startup backfill keeps pre-existing workspace viewers as staff accounts
- `backend/app/main.py`, `auth_api.py`, `tests/conftest.py`,
  `deployment/env.production.example` updated

Frontend:

- Billing contracts and API client methods
- `PricingPage`, `RegisterPage`, `BillingPage`, `BillingAdminPanel`
- Routes and navigation for `/pricing`, `/register`, `/billing`
- `AuthContext.register`
- Admin page includes the billing panel

Docs:

- `docs/monetization.md`
- `docs/payments-provider-comparison.md`

## Last successful operations

- `backend`: `.venv/bin/python -m pytest -q` → 587 passed, 3 skipped
- `frontend`: `npm run typecheck` → passed
- `frontend`: `npm test` → 19 files, 126 tests passed
- `frontend`: `npm run build` → passed

One early full frontend run had an intermittent failure in the existing
dashboard loading assertion (`app.test.tsx`); a rerun passed fully.

The full backend run first exposed a stale assertion in
`tests/test_candles_api.py` that still required login for public chart data.
The test now checks the public-browsing rule and that admin and premium data
stay protected.

## Not done

- Not deployed. `/opt/bankrupt-ai-staging` was not modified and
  `bankrupt-ai-staging.service` was not restarted.
- No provider account, no provider terms accepted, no live keys, no real
  payments.
- No production changes: port 8000, production databases, DNS, Cloudflare,
  waitlist and B2 backups were not touched.

## To deploy staging (needs approval)

1. Copy the repository changes into `/opt/bankrupt-ai-staging`.
2. In the staging environment file add:
   `BILLING_DB_PATH=/var/lib/bankrupt-ai-staging/billing.sqlite3`,
   `BILLING_PROVIDER_MODE=sandbox`, and a long random
   `BILLING_WEBHOOK_SECRET`.
3. Restart `bankrupt-ai-staging.service` and check `/livez` on port 8001.
4. Register a test account, create a sandbox invoice, confirm it, check the
   referral ledger in a second account, then request and pay a withdrawal.
