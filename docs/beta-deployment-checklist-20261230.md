# BANKRUPT AI beta deployment checklist — 30 December 2026

Status: prepared, **not deployed**. A local commit of the beta changes exists
on 26 December 2026. No push, staging restart or production change was made.
Stop here and wait for owner approval.

## 1. Code to deploy

- Repository: `/home/ubuntu/ai-trading-agent`
- Branch: `main`
- Base HEAD before the beta checkpoint: `87732bd8913e4b78c06cba45f3f0c937daeaf369`
  (`Pin staging Pages backend origin`)
- The beta changes (37 modified tracked files, 7 new files under
  `frontend/src`, `docs/beta-deployment-checklist-20261230.md`, and the
  `.gitignore` entry for `.wrangler/`) are in one **local commit** on `main`.
  Nothing was pushed. The deploy commit hash is the current `git rev-parse HEAD`.
- The local `.wrangler/` cache is not part of the application and is ignored.
- Backend and frontend are in the same repository and commit. Use that commit
  hash for both backend and frontend in this section and in `STRATEGY_COMMIT`.

### Deploy only after approval

1. Confirm `git status` is clean and note `git rev-parse HEAD`.
2. Set `STRATEGY_COMMIT` to that commit hash in the staging env file.
3. Copy the committed tree to `/opt/bankrupt-ai-staging` with the existing
   rsync exclusions from `docs/staging-deployment.md` (no `venv`, no databases,
   no `.env`, no `backend/data`, no `node_modules`).

## 2. Database migrations

Migrations are additive and run automatically on startup. No manual SQL is
required. Back up every database before restart.

- Billing database (`BILLING_DB_PATH`): automatic schema migrations v1, v2 and
  v3. v2 adds email verification, referral review fields, risk flags and
  grandfathers existing self-service profiles as verified. v3 adds partial
  payout/refund/reversal accounting columns and allocation rows.
  - Staging currently has billing schema **version 1 only**. It will move to
    version 3 on first start of the new code.
  - Staging `billing.sqlite3` is currently at
    `/var/lib/bankrupt-ai-staging/signals.sqlite3.billing.sqlite3` because
    `BILLING_DB_PATH` is not set in the staging env. Either keep this path or
    set `BILLING_DB_PATH=/var/lib/bankrupt-ai-staging/billing.sqlite3` and
    migrate/copy the data intentionally. Do not silently start with an empty
    billing database.
- Signals database: additive columns/tables for strategy identity, forward
  cohorts and paper observations (already present on staging; 6 legacy
  signals and 0 paper observation rows).
- Auth, predictions, whales, market snapshots and provider budget databases:
  no new migration.
- Keep the existing backup routine and take manual copies of
  `signals.sqlite3`, `signals.sqlite3.billing.sqlite3`, `auth.sqlite3`,
  `predictions.sqlite3`, `whales.sqlite3`, `market-snapshots.sqlite3` and
  `provider-budget.sqlite3` before the first start.

## 3. Environment variables (staging file `/etc/bankrupt-ai/backend-staging.env`)

Keep existing staging values. Add or confirm:

- `APP_ENV=staging`
- `APP_TRUSTED_HOSTS=<exact current Cloudflare tunnel host>` (matches the
  running tunnel; never a wildcard)
- `APP_ALLOWED_ORIGINS=https://bankrupt-ai-staging.pages.dev`
- `AUTH_COOKIE_SECURE=true`
- `SIGNAL_DB_PATH=/var/lib/bankrupt-ai-staging/signals.sqlite3`
- `AUTH_DB_PATH=/var/lib/bankrupt-ai-staging/auth.sqlite3`
- `BILLING_DB_PATH` — see migration note above; use the existing
  `signals.sqlite3.billing.sqlite3` path or deliberately relocate it
- `BILLING_PROVIDER_MODE=sandbox`
- `BILLING_WEBHOOK_SECRET=<long random value>` (currently missing; sandbox
  checkout and webhooks return 503 without it)
- `BILLING_EMAIL_MODE=outbox` or `smtp`
- `BILLING_PUBLIC_URL=https://bankrupt-ai-staging.pages.dev`
- If `BILLING_EMAIL_MODE=smtp`: `BILLING_EMAIL_FROM`, `BILLING_SMTP_HOST`,
  `BILLING_SMTP_PORT`, and optional `BILLING_SMTP_USERNAME`,
  `BILLING_SMTP_PASSWORD`
- `STRATEGY_COMMIT=<new commit hash>`
- `SIGNAL_SCHEDULER_ENABLED=true` (already true on staging)
- `PERP_SIGNAL_PUBLISHING_ENABLED=false`
- `TELEGRAM_NOTIFICATIONS_ENABLED=false` (keep off; no Telegram work added)
- `TWELVEDATA_API_KEY=<free key>` — currently **empty** on staging; without
  it all forex and FX-metal symbols stay unavailable
- `COINGECKO_DEMO_API_KEY` — optional; empty is handled honestly
- `AUTH_DEV_BYPASS` must remain unset

Frontend build: only `VITE_API_BASE_URL=/api` is used. No secrets belong in
the frontend environment or bundle.

## 4. Staging configuration

- Unit: `bankrupt-ai-staging.service`, port `8001` on loopback, code
  `/opt/bankrupt-ai-staging`, data `/var/lib/bankrupt-ai-staging`, dedicated
  user `bankrupt-staging`.
- Frontend: static build in `/home/ubuntu/ai-trading-agent/frontend/dist`
  served through the existing Cloudflare Pages project/tunnel setup. No
  frontend deploy was done in this task.
- Do not touch production (`/opt/bankrupt-ai`, port 8000, nginx, DNS,
  waitlist, backups/B2) during staging deployment.

## 5. Health checks after staging restart

1. `curl -H "Host: <tunnel host>" http://127.0.0.1:8001/livez` returns
   `{"status":"ok"}`.
2. Authenticated `GET /health` returns available databases and job state.
3. `GET /signals/diagnostics` returns a populated scan, and
   `GET /scanner` shows `scheduler_configured: true`.
4. Wait one scheduler cycle (300 s): scans continue with no unexpected
   failures; `market_status` shows crypto available.
5. Confirm billing migration: `SELECT version FROM billing_schema_migrations`
   returns 1, 2, 3.
6. Register a test account, verify the email (SMTP inbox or outbox row), check
   402 before verification and premium access after verification.
7. Create and confirm a sandbox invoice; check a referral commission and a
   withdrawal request/approval/payout.
8. Check guest pages, logout, and protected gates in a browser; check widths
   360, 390 and 412 px for horizontal overflow.

## 6. Rollback procedure

1. Keep the current `/opt/bankrupt-ai-staging` copy before syncing (for
   example rename/copy it to a timestamped backup directory).
2. If the new release fails: stop `bankrupt-ai-staging.service`, restore the
   previous code copy to `/opt/bankrupt-ai-staging`, restore the previous
   staging env file, and start the service again.
3. The new migrations are additive. Old code can run against the migrated
   billing/signals databases; do not delete databases for a code rollback.
4. If data repair is needed, stop the service and restore the pre-deploy
   database copies taken in section 2, then start the previous code.
5. Frontend rollback: redeploy the previously known-good Pages build.
6. Verify `/livez`, `/health` and one login after rollback.

## 7. Known limitations and open items

- **Forex and FX metals are unavailable on staging** because
  `TWELVEDATA_API_KEY` is empty. Crypto market data works. Tokenized metals
  such as `XAUT/USDT` are scanned through Binance spot.
- **No new signals since 24 Dec 13:33 UTC (staging):** 200 scan cycles
  completed, 57 crypto assets evaluated per cycle, 0 passed all entry
  conditions. This is the strategy rejecting setups, not a data or scheduler
  defect. Do not lower thresholds to create signals.
- The 6 existing staging signals are legacy/unversioned and are excluded from
  the forward cohort. Paper observations are created only for new versioned
  signals, so the forward paper cohort is 0 until a new qualified setup
  appears.
- Email verification with `BILLING_EMAIL_MODE=outbox` writes links to the
  database and sends no email. Testers cannot self-verify without SMTP
  delivery or an administrator reading the outbox and sharing the link.
- Payments are sandbox only. No real provider, live keys, live webhook or
  payout automation exists.
- No automated trading exists: no exchange credentials, order endpoints or
  order execution.
- Environment example files should be updated with the new `BILLING_EMAIL_*`
  variables for production alongside staging.
