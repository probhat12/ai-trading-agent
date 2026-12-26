# Referral, trial, subscription and payout workflow

## Business rules implemented

- Public market data (quotes, movers, charts, snapshots, collection) needs no login.
- Public registration (`POST /auth/register`) needs a valid, unique email and needs no referral. A referral code is optional.
- A new self-registered account gets a 30-day premium trial from registration time.
  The trial entitlement starts only after the email address is verified. An
  unverified account keeps its recorded 30-day trial dates but gets reason
  `email_verification_required` and no premium access. Existing self-service
  accounts are grandfathered as verified.
- Verification tokens are random, stored only as a SHA-256 hash, expire after
  24 hours, and are single use. Resend has a 60-second cooldown; a new link
  invalidates the earlier unused link.
- After the trial, premium APIs return HTTP 402 `subscription_required` unless the
  user has an active paid subscription.
- Premium plan: USD 10.00 (1000 cents) per 30 days.
- A 10% commission (1000 bps) is credited to the referrer only after a signed
  provider webhook verifies an eligible payment. One commission per payment.
- Commission lifecycle: `pending` (referral needs review), `approved` (available
  to withdraw), `rejected`, `paid` (payout recorded) and `reversed` (refund).
- Referral attribution is immutable once the registration transaction commits.
  `billing_referrals.referred_user_id` is unique and no route can change the
  referrer. A second profile creation with another code returns the existing row.
- Referral risk flags: `same_signup_ip` marks the profile for review but keeps
  attribution confirmed, so users behind a shared proxy or office IP are not
  blocked. `high_referral_velocity` (10 or more referrals in 24 hours) starts
  the referral as `pending` and holds its commission as `pending` until an
  administrator confirms or rejects the referral.
- Referrers request a withdrawal; an administrator approves or rejects it and
  later records the payout reference. Only then are commissions marked paid.
  Withdrawals use approved commissions only. A payout allocates cents across
  approved commissions in `billing_commission_allocations`; a partial payout
  leaves the remaining commission balance available, and a commission becomes
  `paid` only when its full amount is paid out.
- A full refund cancels the active subscription immediately and reverses the
  unpaid commission. A partial refund shortens the subscription period in
  proportion to the refunded amount and reverses only the commission that no
  longer matches the retained payment value. Paid-out commission is not
  clawed back automatically. A payment can be refunded once only.
- Administrator accounts and administrator-provisioned workspace accounts keep
  full access. These are staff accounts, not paid customers.
- Only the sandbox provider mode is accepted. Any other `BILLING_PROVIDER_MODE`
  stops startup, so live charging cannot be enabled by accident.

## Server-side access enforcement

`AuthenticationMiddleware` in `backend/app/auth_api.py` checks every request:

- Public reads stay open.
- `/auth/login`, `/auth/session`, `/auth/register`, `/auth/verify-email`, `/livez` and
  `/billing/webhooks/*` are reachable without a session. Webhooks still need a
  valid HMAC signature; the verification endpoint needs a valid single-use token.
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
`BillingRepository._migrate()`, version 2 by `_migrate_v2()` and version 3 by
`_migrate_v3()`, recorded in `billing_schema_migrations`. The v2 migration
preserves trial dates, referrals and commissions, and grandfathers existing
self-service profiles. The v3 migration adds partial payout/reversal accounting
columns and allocation rows without rewriting original amounts.

Tables:

- `billing_profiles` — user id, own referral code, referrer id, account kind
  (`self` or `provisioned`), trial start and end, optional email, signup IP,
  risk status and reason.
- `billing_referrals` — one row per referred user (immutable attribution), with
  status (`pending`, `confirmed`, `rejected`), risk flags and review fields.
- `billing_subscriptions` — plan, status, price, current period.
- `billing_payments` — provider invoice id (unique per provider), amount, status,
  refund timestamp and refunded amount.
- `billing_commissions` — one row per verified payment, amount, rate, lifecycle
  status, timestamps, withdrawn amount and reversed amount.
- `billing_commission_allocations` — cents allocated from each commission to
  each paid withdrawal.
- `billing_withdrawals` — request, decision, payout reference and note.
- `billing_webhook_events` — delivery ids already handled (replay protection).
- `billing_email_verifications` — hashed single-use tokens with expiry and
  consumption time.
- `billing_email_outbox` — every queued verification email with its link.

Money is stored in integer cents. All money-changing writes run in one
`BEGIN IMMEDIATE` transaction.

## API endpoints

| Method | Path | Who | Purpose |
| --- | --- | --- | --- |
| POST | `/auth/verify-email` | token | Consume a single-use verification link |
| POST | `/billing/email/resend` | session | Resend the verification link with a cooldown |
| GET | `/billing/plans` | public | Plan facts and provider mode |
| GET | `/billing/status` | session | Entitlement, subscription, balance, provider state |
| GET | `/billing/referrals` | session | Own code, referrals, commission ledger, balance |
| POST | `/billing/checkout` | session | Create sandbox invoice for USD 10 |
| POST | `/billing/sandbox/confirm` | session (owner) | Sign and process a sandbox webhook |
| POST | `/billing/webhooks/btcpay` | signature | Provider callback; the only activation path |
| GET | `/billing/withdrawals` | session | Own withdrawals and balance |
| POST | `/billing/withdrawals` | session | Request a withdrawal |
| GET | `/billing/admin/payments` | admin | Payment list |
| POST | `/billing/admin/payments/{id}/refund` | admin | Record full or partial refund; cancel or recalc subscription and commission |
| GET | `/billing/admin/referrals` | admin | Referral list with risk flags and status |
| POST | `/billing/admin/referrals/{id}/confirm\|reject` | admin | Review a pending referral |
| GET | `/billing/admin/commissions` | admin | Commission ledger (optional `status` filter) |
| POST | `/billing/admin/commissions/{id}/approve\|reject` | admin | Resolve a pending commission |
| POST | `/billing/admin/commissions/{id}/reverse` | admin | Reverse an approved commission |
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
BILLING_EMAIL_MODE=outbox
BILLING_PUBLIC_URL=https://example.invalid
BILLING_EMAIL_FROM=<verified sender address>
```

Without `BILLING_WEBHOOK_SECRET`, checkout and webhooks return 503. Generate the
secret with `python -c "import secrets;print(secrets.token_urlsafe(48))"` and
keep it out of commits.

`BILLING_EMAIL_MODE=outbox` (the default) stores verification messages in
`billing_email_outbox` and makes no network call. `BILLING_EMAIL_MODE=smtp` uses
`BILLING_SMTP_HOST` (required), `BILLING_SMTP_PORT` (default 587),
`BILLING_SMTP_USERNAME`, `BILLING_SMTP_PASSWORD` and `BILLING_EMAIL_FROM`
(required). With SMTP selected and a required value missing, startup fails
closed. No credentials are stored in the repository.

## Frontend

- `/pricing` — public plan page.
- `/referral` — single referral program page for guests and signed-in users. Guests see the program explanation, 10% commission, eligibility and payout rules, and sign-up/sign-in prompts. Personal referral data (code, link, referred users, commissions, balances and withdrawal options) is loaded only after sign in and only for that account. Admin management links stay out of this page.
- `/register` — public registration with required email and optional referral code (`?ref=CODE`). Existing valid referral codes are still accepted and attribution stays immutable.
- `/verify-email?token=...` — consumes the verification link.
- `/billing` — plan state, email verification status with resend, referral code and link, commission ledger, sandbox checkout and confirmation, withdrawal request and history.
- Admin page — "Billing, payments and payouts" panel with approve, reject
  and record payout actions. Payment refunds accept an optional partial-refund
  amount in USD, sent to the backend as positive integer cents
  (`amount_usd_cents`); a blank amount records a full refund.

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
- registration without a referral code still starts the trial
- shared signup IP flags review without blocking attribution
- high referral velocity starts pending and admin review confirms it
- attribution stays immutable after confirmation
- pending commission waits for review, refund reverses an approved commission
- admin referral review, commission reverse and payment refund endpoints
- guest, authenticated and admin access: public plan facts stay open, personal referral and withdrawal endpoints reject guests with 401, users see only their own referral code, and admin referral review stays admin-only
- email required and unique, invalid email rejected, duplicate email rejected
- unverified account has trial dates but no premium access; verified account starts the trial
- verification token is stored hashed, expires, is single use, and resend has a cooldown
- partial, repeated, full and rejected withdrawals keep the ledger and allocations exact
- full refund cancels the subscription; partial refund shortens the period and reverses only the matching commission portion
- duplicate refund is refused, paid-out commission is not clawed back, refund audit event

Frontend (`frontend/src/tests/billing.test.tsx`,
`frontend/src/tests/billingAdmin.test.tsx`, `frontend/src/tests/registration.test.tsx`,
`frontend/src/tests/referral.test.tsx`, `frontend/src/tests/referralRoute.test.tsx`):
registration email collection, verification status and resend, verify-email page,
billing page rendering, sandbox checkout and confirmation, withdrawal request,
admin approve and payout, partial-refund amount submission, and referral page
access for guests, signed-in users and administrators plus the public route.

## Still pending

- Deployment of these changes to `/opt/bankrupt-ai-staging` with
  `BILLING_DB_PATH` and `BILLING_WEBHOOK_SECRET` set in the staging env file.
- A real provider account, live keys and live webhook registration need
  explicit approval. None were created.
- No payout or tax reporting automation. Payouts are manual by design.
