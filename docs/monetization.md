# Referral, trial, subscription and payout workflow

## Business rules implemented

- Public market data (quotes, movers, charts, snapshots, collection) needs no login.
- Public registration (`POST /auth/register`) needs no referral. A referral code is optional.
- A new self-registered account gets a 30-day premium trial from registration time.
- After the trial, premium APIs return HTTP 402 `subscription_required` unless the
  user has an active paid subscription.
- Premium plan: USD 10.00 (1000 cents) per 30 days.
- A 10% commission (1000 bps) is credited to the referrer only after a signed
  provider webhook verifies an eligible payment. One commission per payment.
- Referrers request a withdrawal; an administrator approves or rejects it and
  later records the payout reference. Only then are commissions marked paid.
- Administrator accounts and administrator-provisioned workspace accounts keep
  full access. These are staff accounts, not paid customers.
- Only the sandbox provider mode is accepted. Any other `BILLING_PROVIDER_MODE`
  stops startup, so live charging cannot be enabled by accident.

## Server-side access enforcement

`AuthenticationMiddleware` in `backend/app/auth_api.py` checks every request:

- Public reads stay open.
- `/auth/login`, `/auth/session`, `/auth/register`, `/livez` and
  `/billing/webhooks/*` are reachable without a session. Webhooks still need a
  valid HMAC signature.
- All other requests need a session. Unsafe methods need the origin and CSRF
  token. Non-admin users may write only to `/auth/logout`, `/auth/password` and
  `/billing/*`.
- For premium paths (`/signals*`, `/scanner`, `/predictions*`, `/news*`,
  `/whales*`, `/perpetuals*`, `/notifications*`) a non-admin user needs
  `BillingService.entitlement(...).premium == true` (trial or subscription).
  Otherwise the API returns 402. The frontend is not the only gate.

## Database (separate SQLite file)

Path: `BILLING_DB_PATH` (default `<SIGNAL_DB_PATH>.billing.sqlite3`). It must
not equal the auth or signal database path. Schema version 1 is applied by
`BillingRepository._migrate()` and recorded in `billing_schema_migrations`.

Tables:

- `billing_profiles` — user id, own referral code, referrer id, account kind
  (`self` or `provisioned`), trial start and end.
- `billing_referrals` — one row per referred user.
- `billing_subscriptions` — plan, status, price, current period.
- `billing_payments` — provider invoice id (unique per provider), amount, status.
- `billing_commissions` — one row per verified payment, amount, rate, status.
- `billing_withdrawals` — request, decision, payout reference and note.
- `billing_webhook_events` — delivery ids already handled (replay protection).

Money is stored in integer cents. All money-changing writes run in one
`BEGIN IMMEDIATE` transaction.

## API endpoints

| Method | Path | Who | Purpose |
| --- | --- | --- | --- |
| GET | `/billing/plans` | public | Plan facts and provider mode |
| GET | `/billing/status` | session | Entitlement, subscription, balance, provider state |
| GET | `/billing/referrals` | session | Own code, referrals, commission ledger, balance |
| POST | `/billing/checkout` | session | Create sandbox invoice for USD 10 |
| POST | `/billing/sandbox/confirm` | session (owner) | Sign and process a sandbox webhook |
| POST | `/billing/webhooks/btcpay` | signature | Provider callback; the only activation path |
| GET | `/billing/withdrawals` | session | Own withdrawals and balance |
| POST | `/billing/withdrawals` | session | Request a withdrawal |
| GET | `/billing/admin/payments` | admin | Payment list |
| GET | `/billing/admin/commissions` | admin | Commission ledger |
| GET | `/billing/admin/withdrawals` | admin | Withdrawal queue |
| POST | `/billing/admin/withdrawals/{id}/approve\|reject` | admin | Decision |
| POST | `/billing/admin/withdrawals/{id}/pay` | admin | Record payout reference |

All admin actions and billing events are written to the existing
`auth_audit_log` through `AuthenticationRepository.record_audit`.

## Environment

```
BILLING_DB_PATH=/var/lib/bankrupt-ai/billing.sqlite3
BILLING_WEBHOOK_SECRET=<long random secret>
BILLING_PROVIDER_MODE=sandbox
```

Without `BILLING_WEBHOOK_SECRET`, checkout and webhooks return 503. Generate the
secret with `python -c "import secrets;print(secrets.token_urlsafe(48))"` and
keep it out of commits.

## Frontend

- `/pricing` — public plan page.
- `/register` — public registration with optional referral code (`?ref=CODE`).
- `/billing` — plan state, referral code and link, commission ledger, sandbox
  checkout and confirmation, withdrawal request and history.
- Admin page — new "Billing, payments and payouts" panel with approve, reject
  and record payout actions.

## Tests

Backend (`backend/tests/test_billing.py`):

- registration, trial window, optional referral, unknown code rejection
- expired trial returns 402 for premium APIs while billing and public reads stay open
- linked checkout, signed webhook, subscription activation and 10% commission
- webhook signature rejection, unknown invoice, replay and duplicate handling
- withdrawal request, overdraw guard, admin-only approval, payout recording
- provisioned staff accounts keep access
- live provider mode is refused
- self-referral and empty-balance guards

Frontend (`frontend/src/tests/billing.test.tsx`,
`frontend/src/tests/billingAdmin.test.tsx`): billing page rendering, sandbox
checkout and confirmation, withdrawal request, admin approve and payout.

## Still pending

- Deployment of these changes to `/opt/bankrupt-ai-staging` with
  `BILLING_DB_PATH` and `BILLING_WEBHOOK_SECRET` set in the staging env file.
- A real provider account, live keys and live webhook registration need
  explicit approval. None were created.
- No payout or tax reporting automation. Payouts are manual by design.
