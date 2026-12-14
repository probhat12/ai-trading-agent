# Stage 7G — Deployment rehearsal (preparation only)

Last updated: 2026-12-13. This document is a **rehearsal**, not a deployment.
No AWS resource was created, no release was pushed, no exchange was contacted,
and no trading was enabled. The reference topology is unchanged: nginx (TLS,
static dashboard) in front of one uvicorn worker on `127.0.0.1:8000`, backed by
SQLite files on a persistent volume.

## Verdict

**NEEDS MANUAL CONFIGURATION.** The repository and its deployment artefacts are
internally consistent and the automated checks pass, but a production
installation still needs operator-supplied values that must not be committed:
domain/DNS/TLS, host paths, bootstrap administrator credentials, optional
provider keys, an off-instance backup destination, and monitoring. Nothing in
this stage is safe to run unattended against the live internet until those
items are set. The code side is READY; the deployment is not.

The staging rehearsal was executed on 2026-12-13 (section 10): all automated
checks pass. The verdict stays **NEEDS MANUAL CONFIGURATION** because a real
install still needs the operator values in section 8, and browser QA is not
possible in this environment. Section 11 is the operator checklist that closes
this gap: values to configure, values to obtain, start commands, and the mobile
and desktop browser QA list.

## 1. Repository and deployment inventory

| Artefact | Purpose | Rehearsal note |
|---|---|---|
| `deployment/env.production.example` | Production environment template | Every placeholder must be replaced; `chmod 600`, owner `bankrupt`. |
| `deployment/bankrupt-ai.service` | systemd unit, one uvicorn worker | `ProtectSystem=strict`, `ReadWritePaths=/var/lib/bankrupt-ai`. |
| `deployment/nginx.conf` | TLS, static `frontend/dist`, `/api` proxy | Exact hostname and cert paths are placeholders. |
| `deployment/backup.service` / `.timer` | Daily verified SQLite backup | 02:30 local, 14-day retention. |
| `deployment/backup.sh` | Snapshot + verify + prune | Wraps `scripts/db_admin.py`. |
| `deployment/healthcheck.sh` | Unauthenticated `/livez` probe | Exit 0 only on `{"status":"ok"}`. |
| `deployment/smoke.sh` | Post-deploy smoke test | Expects 401 from unauthenticated API. |
| `deployment/logrotate.conf` | Optional file logs | journald is the default sink. |
| `docs/DEPLOYMENT.md` | Full operator runbook | Keep in sync with this document. |
| `backend/scripts/db_admin.py` | Backup / verify / integrity / restore CLI | Guarded restore, pre-restore snapshot. |
| `backend/app/ops/backup.py` | SQLite online-backup implementation | WAL-safe, SHA-256 manifests. |

## 2. Production readiness checklist

Use this list before and after the first rehearsal install. “Automated” means a
test or startup check enforces it; “manual” means an operator must verify it.

### Configuration

- [ ] `APP_ENV=production` (automated: rejects unknown values).
- [ ] `APP_ALLOWED_ORIGINS` and `CORS_ALLOWED_ORIGINS` list exact HTTPS origins,
      no wildcards, no paths (automated).
- [ ] `APP_TRUSTED_HOSTS` lists exact hostnames, no wildcards (automated).
- [ ] `AUTH_COOKIE_SECURE=true` (automated in production).
- [ ] `API_RATE_LIMIT_PER_MINUTE` is a positive integer (automated).
- [ ] `AUTH_BOOTSTRAP_USERNAME` / `AUTH_BOOTSTRAP_PASSWORD` set for first start
      only, then removed and the service restarted (manual).
- [ ] All database paths are absolute and under `/var/lib/bankrupt-ai`
      (manual check; the code does not restrict the path).
- [ ] `AUTH_DB_PATH` differs from `SIGNAL_DB_PATH` (automated).
- [ ] `WHALE_DB_PATH` differs from auth and signal paths (automated).
- [ ] Secrets file is `chmod 600` and owned by `bankrupt:bankrupt` (manual).

### Runtime

- [ ] Python 3.12 virtualenv with `backend/requirements.txt` installed.
- [ ] `frontend/dist` built with `npm run build` and served by nginx.
- [ ] systemd unit enabled; `Restart=always` observed after a manual kill.
- [ ] nginx `nginx -t` passes; certificate renews via `certbot.timer`.
- [ ] `/livez` returns 200 without credentials.
- [ ] `/health` returns authenticated component status.
- [ ] Unauthenticated `/api/signals/latest` returns 401.
- [ ] `deployment/smoke.sh` passes.
- [ ] `deployment/healthcheck.sh` passes.

### Data

- [ ] EBS volume mounted at `/var/lib/bankrupt-ai` and in `/etc/fstab`.
- [ ] `db_admin.py integrity` reports `ok` for every store.
- [ ] `backup.timer` enabled; one manual `backup.service` run succeeds.
- [ ] `last-verify.json` shows `"ok": true`.
- [ ] Off-instance copy of `/var/backups/bankrupt-ai` configured.
- [ ] Restore drilled on a non-production host.

### Security / operations

- [ ] Port 8000 not exposed; SSH limited to an administrative CIDR.
- [ ] IAM instance role used; no long-lived AWS keys on the host.
- [ ] Uptime monitor on `/livez`; alarms on 5xx, disk > 80 %, backup failure.
- [ ] Log retention policy set (`journalctl --vacuum-time=14d`).

## 3. Environment variable validation

Startup fails closed when a production requirement is missing. Verify with:

```bash
cd /opt/bankrupt-ai/backend
sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
  python -c "import app.main"'
```

| Variable | Required in production | Enforced by | Failure mode if wrong |
|---|---|---|---|
| `APP_ENV` | yes | `validate_origin_configuration` | Startup error for unknown values. |
| `APP_ALLOWED_ORIGINS` | yes | same | Startup error if missing or non-HTTPS. |
| `CORS_ALLOWED_ORIGINS` | recommended | same | Non-HTTPS or wildcard origin is rejected. |
| `APP_TRUSTED_HOSTS` | yes | `_trusted_hosts` | Startup error if missing or contains `*`. |
| `AUTH_COOKIE_SECURE` | yes (`true`) | `validate_origin_configuration` | Startup error in production. |
| `AUTH_BOOTSTRAP_USERNAME` / `_PASSWORD` | first start only | `ensure_bootstrap_admin` | Startup error when no administrator exists. |
| `API_RATE_LIMIT_PER_MINUTE` | yes (> 0) | `require_production_rate_limit` | Startup error when 0. |
| `SIGNAL_DB_PATH`, `AUTH_DB_PATH`, `WHALE_DB_PATH`, `PREDICTION_DB_PATH`, `MARKET_SNAPSHOT_DB_PATH`, `PROVIDER_BUDGET_DB_PATH` | yes (absolute paths) | repository constructors | Defaults place files under the working directory if unset. |
| `TWELVEDATA_DAILY_BUDGET`, `TWELVEDATA_MINUTE_BUDGET`, `TWELVEDATA_BUDGET_ENABLED` | optional (defaults 700 / 8 / true) | provider budget | Defaults apply; not in the template. |
| `NEWS_REFRESH_INTERVAL_SECONDS`, `NEWS_STALE_AFTER_HOURS` | optional | news settings | Defaults apply; not in the template. |

Note: the template does not list the optional forex/news tuning variables
because their defaults are production-suitable. Add them only to override.

The local `.env` loader in `app/main.py` never overrides variables already
present in the process environment, so a stray `.env` cannot override the
systemd `EnvironmentFile`. Do not copy `.env` to the host anyway.

## 4. Single-worker rate limiter: limitation and recommendation

**Observed behaviour.** `RateLimitMiddleware` keeps a `SlidingWindowLimiter`
whose counters live in process memory (`app/security.py`). Authentication
login throttling is separate and already persistent in SQLite. The systemd unit
runs `uvicorn --workers 1` for this reason. With more than one worker, each
worker enforces its own copy, so the effective limit becomes
`API_RATE_LIMIT_PER_MINUTE × workers`; a client can also be routed to different
workers and see inconsistent `Retry-After` values. nginx additionally applies
`limit_req` (10 r/s, burst 30) at the edge, but that state is also per-nginx
process and is not the application limit.

**Recommendation (production-safe, multi-worker).** Move the API counter to a
shared store and keep the algorithm:

1. **Preferred: Redis sliding window.** Store one sorted set per client key
   (`ZADD now`, `ZREMRANGEBYSCORE`, `ZCARD`, `EXPIRE`). Use a Lua script to keep
   it atomic. Add a `RATE_LIMIT_BACKEND=redis` switch that falls back to the
   in-process limiter only in development. Redis must not be required for
   `/livez` or startup; fail open to the local limiter with a warning if Redis
   is unreachable, or fail closed if the operator prefers.
2. **Acceptable alternative: make nginx authoritative.** Keep one nginx edge
   with `limit_req` and set the application limiter to a coarse safety net.
   This works because nginx is a single process; it does not survive multiple
   nginx instances without `limit_req_zone` backed by a shared store.
3. **Until then, keep one worker.** The scheduler lease, SQLite single-writer
   model, and in-memory limiter all assume it. Scale reads with caching, not
   with extra API workers.

Do not raise `--workers` without one of the options above; doing so silently
weakens the rate limit.

## 5. Frontend bundle warning: analysis and applied fix

Before: one `index-*.js` chunk of **624 kB** (about 183 kB gzip) triggered the
Vite “> 500 kB” warning. The largest dependency is `lightweight-charts`, used
only by `src/components/MarketChart.tsx`, imported only by `ChartsPage`.

Applied, low-risk changes:

- `src/app/App.tsx`: `ChartsPage` is now loaded with `React.lazy` behind a
  `Suspense` fallback. The chart library is no longer part of the initial load.
- `vite.config.ts`: `manualChunks` splits React/router and `lightweight-charts`
  into long-cached vendor chunks.

After (actual `npm run build` output):

```
dist/assets/index-*.css            61.37 kB │ gzip:  11.25 kB
dist/assets/ChartsPage-*.js        16.48 kB │ gzip:   5.82 kB
dist/assets/react-vendor-*.js      50.43 kB │ gzip:  17.78 kB
dist/assets/chart-vendor-*.js     180.84 kB │ gzip:  58.50 kB   (lazy, /charts only)
dist/assets/index-*.js            378.01 kB │ gzip: 107.27 kB
```

Initial JavaScript dropped from ~624 kB to ~428 kB (index + React vendor), and
the warning is gone. No route, prop, or API contract changed. Frontend
typecheck, production build, and 94 tests pass.

Further optional work (not done, to avoid unnecessary change): lazy-load other
heavy routes, tree-shake icon paths, and add Brotli at nginx. Measure before
and after; do not change caching or CSP without re-running `smoke.sh`.

## 6. Persistence, backups, migrations, health, logging, rollback

### Persistence
- Separate SQLite stores, WAL mode: auth, signals, predictions, whales, market
  snapshots, provider budget. Signal-path sub-stores default beside the signal
  database and are overridden by the explicit `*_DB_PATH` variables.
- systemd `ProtectSystem=strict` with `ReadWritePaths=/var/lib/bankrupt-ai`
  prevents accidental writes outside the volume.

### Backups
- `db_admin.py backup` uses the SQLite online backup API, then integrity-checks
  and hashes each snapshot. It now covers **six** stores: auth, signals, whales,
  predictions, market snapshots, and provider budget. (This stage added the last
  two, so the backup set matches `env.production.example`.)
- `restore` accepts the same six names and keeps a `*.pre-restore-<stamp>`
  snapshot beside the replaced file.
- Backups are local only; the operator must copy them off-instance.

### Migrations
- Additive only: `CREATE TABLE IF NOT EXISTS` plus guarded `ALTER TABLE ... ADD
  COLUMN` for news and signal diagnostics. No destructive migration exists, so
  starting a new release over existing data is safe.
- Rolling back the code does not require restoring data today.

### Health checks
- `/livez`: unauthenticated, detail-free, for load balancers and monitors.
- `/health`: authenticated; reports per-database availability, scheduler,
  news, whales, snapshots, predictions, and provider budget/metrics.
- `backend_status` is `healthy` only when auth and signal databases answer.

### Logging
- Default sink is journald (`StandardOutput=journal`,
  `SyslogIdentifier=bankrupt-ai`). Rotate with `journalctl --vacuum-time=14d`.
- Optional file logging uses `deployment/logrotate.conf` (14 days, compress).
- Authentication audit events are stored in SQLite, not only in logs.

### Rollback
1. Stop the service.
2. Restore the previous release directory.
3. Keep the new data files; only restore a pre-deploy backup if a future
   migration changes data incompatibly (not the case today).
4. Start the service and re-run `smoke.sh`.
5. Restore a database only with `db_admin.py restore ... --force`, never by
   copying a file over a live database.

## 7. Deployment runbook (exact commands, not executed)

### Prerequisites
- Ubuntu 24.04 host, 2 vCPU / 4 GB RAM, dedicated EBS volume.
- Domain DNS record pointing to the host; ports 80/443 open.
- Release tarball or repository checkout without `.env`, databases,
  `node_modules`, or `backtest-artifacts/`.

### 1. System user and layout
```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin bankrupt
sudo mkdir -p /opt/bankrupt-ai /etc/bankrupt-ai /var/lib/bankrupt-ai /var/backups/bankrupt-ai
sudo mount /dev/nvme1n1 /var/lib/bankrupt-ai          # add to /etc/fstab
sudo chown -R bankrupt:bankrupt /opt/bankrupt-ai /var/lib/bankrupt-ai /var/backups/bankrupt-ai
sudo chmod 700 /var/lib/bankrupt-ai /var/backups/bankrupt-ai
```

### 2. Packages and build
```bash
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv nginx certbot python3-certbot-nginx sqlite3
cd /opt/bankrupt-ai
python3.12 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r backend/requirements.txt
cd frontend && npm ci && npm run typecheck && npm run test && npm run build
```

### 3. Environment file
```bash
sudo install -m 600 -o bankrupt -g bankrupt \
  deployment/env.production.example /etc/bankrupt-ai/backend.env
sudoedit /etc/bankrupt-ai/backend.env
```
Replace every placeholder, set absolute `/var/lib/bankrupt-ai` paths, then
validate:
```bash
cd /opt/bankrupt-ai/backend
sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
  python -c "import app.main"'
```

### 4. Services
```bash
sudo cp deployment/bankrupt-ai.service /etc/systemd/system/
sudo cp deployment/backup.service deployment/backup.timer /etc/systemd/system/
sudo chmod 700 /opt/bankrupt-ai/deployment/backup.sh
sudo systemctl daemon-reload
sudo systemctl enable --now bankrupt-ai.service
sudo systemctl enable --now backup.timer
sudo systemctl status bankrupt-ai.service
```

### 5. nginx and TLS
```bash
sudo cp deployment/nginx.conf /etc/nginx/conf.d/bankrupt-ai.conf
sudoedit /etc/nginx/conf.d/bankrupt-ai.conf      # hostname + cert paths
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d app.example.com
```

### 6. Verify
```bash
BASE_URL=https://app.example.com deployment/healthcheck.sh
BASE_URL=https://app.example.com deployment/smoke.sh
sudo systemctl start backup.service
sudo cat /var/backups/bankrupt-ai/last-verify.json
```

### 7. Bootstrap administrator
1. First start with `AUTH_BOOTSTRAP_*` set.
2. Sign in, create a second administrator.
3. Remove both bootstrap lines, restart, confirm sign-in still works.

### 8. Rollback drill (on the same host, before go-live)
```bash
sudo systemctl stop bankrupt-ai
sudo systemctl start bankrupt-ai        # confirms restart path
sudo journalctl -u bankrupt-ai -n 50 --no-pager
```

## 8. Manual configuration still required

- Domain name, DNS record, and TLS certificate.
- AWS account, EC2 instance, EBS volume, security groups, IAM role, S3 bucket
  for off-instance backups.
- Rendered `/etc/bankrupt-ai/backend.env` with real origins, trusted hosts,
  absolute paths, and rate limit.
- Bootstrap administrator credentials, then their removal.
- Optional `TWELVEDATA_API_KEY`, `COINGECKO_DEMO_API_KEY`, Telegram token/chat.
- Off-instance backup destination and retention policy.
- External uptime monitor and alert routing.
- Decision on horizontal scaling: keep one worker, or add shared rate limiting.

## 9. Remaining risks

1. **Single process.** One uvicorn worker limits API throughput and makes the
   in-memory rate limit correct only for one process. Multi-worker requires a
   shared store first.
2. **SQLite single writer.** Fine for this single-instance workload; not for
   multi-region or multi-instance writes.
3. **Local backups only by default.** A lost volume loses data until the
   operator configures off-instance copies.
4. **No visual browser QA.** Responsive CSS and component tests exist, but the
   deployed layout has not been seen in a real browser here.
5. **Provider dependency.** Forex data needs a valid Twelve Data key and is
   subject to quota and market hours; without it forex reports `unavailable`.
6. **News/whale coverage limits.** Documented in their stage guides; neither is
   a market-wide feed.
7. **TLS and secrets are operator-supplied.** The rehearsal cannot validate the
   real certificate or secret values.
8. **No demonstrated prediction edge.** Predictions remain informational; do not
   present them as profitable.

## 10. Staging rehearsal record (2026-12-13)

Executed on this host with temporary paths under `/tmp`, staging hostnames, and
no provider keys or production databases. No git push, no deployment.

| Check | Result |
|---|---|
| Backend suite (`python -m pytest -q`) | 395 passed, 3 skipped |
| Frontend `tsc --noEmit` | pass |
| Frontend `vitest run` | 94 passed (13 files) |
| Frontend `vite build` | pass; index 378.01 kB, React vendor 50.43 kB; chart chunk lazy; no > 500 kB warning |
| Startup config, valid staging env | import succeeded |
| Config rejects missing `APP_ALLOWED_ORIGINS` | fail-closed (exit 1) |
| Config rejects wildcard `APP_TRUSTED_HOSTS` | fail-closed (exit 1) |
| Config rejects insecure cookie in production | fail-closed (exit 1) |
| Config rejects `API_RATE_LIMIT_PER_MINUTE=0` | fail-closed (exit 1) |
| Config rejects non-HTTPS origin | fail-closed (exit 1) |
| `/livez` unauthenticated | 200 `{"status":"ok"}` |
| `/health` without session | 401 |
| `/api/signals/latest` without session | 401 |
| Login wrong password | 401 |
| Login from foreign origin | 403 |
| Login valid origin | 200, session cookie `Secure`, `HttpOnly`, `SameSite=strict` |
| `/health` authenticated | 200; authentication, signals, snapshots, news, whales, predictions all `available` |
| Unknown `Host` header | 400 |
| CORS preflight allowed origin | echoed; foreign origin denied |
| `db_admin.py backup` | six stores: auth, signals, whales, predictions, market_snapshots, provider_budget |
| `market_snapshots` / `provider_budget` backup integrity | `ok`; files mode 600 |
| `db_admin.py verify` | `ok`, zero problems |
| `db_admin.py integrity` | `ok` for all six live stores |
| Restore `market_snapshots` | round-trip, table counts equal |
| Restore `provider_budget` | round-trip, table counts equal |
| Restore `--force` | pre-restore copy kept |
| Real one-worker uvicorn start | `/livez` 200; startup + access logs present, no traceback |
| SIGTERM stop | graceful shutdown logged, process exited |
| Restart | `/livez` 200 again |
| Static `dist` | index contains `BANKRUPT AI`, manifest has `start_url` |
| Browser visual QA | **not possible**: no browser/Playwright in this environment |

Total scripted rehearsal checks: **31/31 passed** (config, health, auth, cookies,
hosts, origins, backup, restore). The stop/start drill added 7 more passing
checks. Browser QA remains unverified on this host.

## 11. Manual staging verification checklist

Every automated check passed on 2026-12-13 (section 10). What remains is
operator work on a real staging host. Nothing below is executed by the
rehearsal.

### 11.1 Values you must configure

Render one file: `/etc/bankrupt-ai/backend.env`. Mode `600`, owner
`bankrupt:bankrupt`, never committed.

| Variable | Staging value to use | Where it comes from | Type |
|---|---|---|---|
| `APP_ENV` | `production` | fixed | fixed |
| `APP_ALLOWED_ORIGINS` | `https://staging.<your-domain>` | your staging DNS name | manual |
| `CORS_ALLOWED_ORIGINS` | same as above | same | manual |
| `APP_TRUSTED_HOSTS` | `staging.<your-domain>` (host only, no scheme) | same | manual |
| `AUTH_COOKIE_SECURE` | `true` | fixed | fixed |
| `AUTH_BOOTSTRAP_USERNAME` | your admin name, e.g. `owner` | you choose | manual |
| `AUTH_BOOTSTRAP_PASSWORD` | 16+ chars, unique, 12–72 bytes | you choose | secret |
| `API_RATE_LIMIT_PER_MINUTE` | `300` | tuning choice, must be > 0 | manual |
| `SIGNAL_DB_PATH` | `/var/lib/bankrupt-ai/signals.sqlite3` | fixed layout | fixed |
| `AUTH_DB_PATH` | `/var/lib/bankrupt-ai/auth.sqlite3` | fixed layout | fixed |
| `WHALE_DB_PATH` | `/var/lib/bankrupt-ai/whales.sqlite3` | fixed layout | fixed |
| `PREDICTION_DB_PATH` | `/var/lib/bankrupt-ai/predictions.sqlite3` | fixed layout | fixed |
| `MARKET_SNAPSHOT_DB_PATH` | `/var/lib/bankrupt-ai/market-snapshots.sqlite3` | fixed layout | fixed |
| `PROVIDER_BUDGET_DB_PATH` | `/var/lib/bankrupt-ai/provider-budget.sqlite3` | fixed layout | fixed |
| `WHALE_ARCHIVE_DIR` | `/var/lib/bankrupt-ai/whale-archive` | fixed layout | fixed |
| `TWELVEDATA_API_KEY` | real key, or empty | twelvedata.com account | secret, optional |
| `COINGECKO_DEMO_API_KEY` | real key, or empty | coingecko.com demo account | secret, optional |
| `TELEGRAM_BOT_TOKEN` | real token, or empty | Telegram `@BotFather` | secret, optional |
| `TELEGRAM_CHAT_ID` | real chat id, or empty | your Telegram chat | manual, optional |
| `TELEGRAM_NOTIFICATIONS_ENABLED` | `false` until both values are set | fixed | fixed |
| nginx `server_name` (2 places) | `staging.<your-domain>` | DNS | manual |
| nginx `ssl_certificate*` paths | `/etc/letsencrypt/live/staging.<your-domain>/...` | certbot | manual |

Scheduler blocks (`SIGNAL_SCHEDULER_*`, `PREDICTION_*`, `NEWS_*`, `WHALE_*`,
`FOREX_REFRESH_SECONDS`) can stay at the template defaults.

### 11.2 Values you must obtain yourself

These do not exist in the repository and cannot be generated here:

1. A staging domain name and a DNS `A`/`AAAA` record to the staging host.
2. A TLS certificate for that name. `certbot --nginx -d staging.<your-domain>`
   gets it free; ports 80 and 443 must be open.
3. Admin bootstrap username and password. You choose both. Password must be
   16 or more characters and unique to staging.
4. A Twelve Data API key, if you want forex data. Without it forex shows
   `unavailable`. This is not an error.
5. A CoinGecko demo key, optional, for higher crypto rate limits.
6. A Telegram bot token and chat id, optional, only if you want alerts. Keep
   notifications off until then.
7. An off-instance backup destination: S3 bucket name, region, and IAM
   credentials with write access, or an equivalent target.
8. An external uptime monitor URL and an alert address (email, chat, or
   pager).

### 11.3 Secret exposure check (2026-12-13)

Checked, only file names and patterns; no secret values were read or printed:

- Tracked env file: only `frontend/.env.example`, which holds `/api` and no
  secret.
- `/etc`-style production env: never tracked. Root `.env` exists locally and is
  ignored by `.gitignore` line 19.
- No tracked file matches AWS key IDs, `sk-` keys, PEM private keys, or a
  literal Telegram token.
- The rehearsal password is recorded only as the placeholder
  `<staging-rehearsal-password>`. No real credential value appears in the
  repository or in this document.
- `deployment/env.production.example` contains placeholders only.

Operator rules: keep `backend.env` at mode `600`, never put provider keys in
`frontend/.env` or in the build (the browser only needs `VITE_API_BASE_URL`),
and delete `AUTH_BOOTSTRAP_*` after the first sign-in.

### 11.4 Exact commands: start staging with one worker

On the staging host, as root, from `/opt/bankrupt-ai`:

```bash
# 1. Env file (placeholders replaced earlier with the values in 12.1)
sudo chown bankrupt:bankrupt /etc/bankrupt-ai/backend.env
sudo chmod 600 /etc/bankrupt-ai/backend.env

# 2. Validate config without starting anything
cd /opt/bankrupt-ai/backend
sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
  python -c "import app.main; print(\"config ok\")"'

# 3. Start with one worker through systemd (uses --workers 1)
sudo systemctl daemon-reload
sudo systemctl enable --now bankrupt-ai.service
sudo systemctl status bankrupt-ai.service --no-pager
sudo journalctl -u bankrupt-ai -n 30 --no-pager

# 4. Confirm one worker process exists
pgrep -af 'uvicorn app.main:app' | wc -l      # expect 1
```

Manual foreground run, for debugging only (stop the service first):

```bash
sudo systemctl stop bankrupt-ai.service
cd /opt/bankrupt-ai/backend
sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
  /opt/bankrupt-ai/venv/bin/uvicorn app.main:app \
  --host 127.0.0.1 --port 8000 --workers 1 \
  --proxy-headers --forwarded-allow-ips=127.0.0.1'
# Ctrl-C to stop, then: sudo systemctl start bankrupt-ai.service
```

Probes after start:

```bash
BASE_URL=https://staging.<your-domain> deployment/healthcheck.sh
BASE_URL=https://staging.<your-domain> deployment/smoke.sh
```

### 11.5 Browser visual QA checklist

Do this on the real staging URL with a real browser. Use no production data.

Viewports:

- Mobile: 390 x 844 (portrait) and 844 x 390 (landscape).
- Tablet: 768 x 1024.
- Desktop: 1440 x 900 and 1920 x 1080.
- Zoom: 100% and 200%.

Pages to open: `/`, `/charts`, `/predictions`, `/scanner`, `/signals`,
`/signals/<id>`, `/news`, `/analytics`, `/whales`, `/admin`, and one unknown
path such as `/does-not-exist`.

Check on every page, at every viewport:

| Check | Pass condition |
|---|---|
| Layout | No horizontal scrollbar, no overlapping text, no clipped buttons |
| Navigation | Menu opens and closes, current page is marked, links reach every page |
| Text | Body text readable at 100%; no cut-off labels in cards or tables |
| Tables and charts | Horizontal scroll inside the container only; charts resize, no blank canvas |
| Loading and empty states | Spinner then content, or a clear empty message; never a blank screen |
| Errors | No red error banner on healthy data; a failed provider says `unavailable` |
| Console | No JavaScript errors in the browser console on any page |
| Network | No 4xx/5xx except the expected 401 before sign-in |
| Auth | Unknown path redirects to `/`; a signed-out visit to an API page sends you to sign-in |
| Session | Cookie is `__Host-signal_session`, `Secure`, `HttpOnly`; reload keeps you signed in; sign-out clears it |
| HTTPS | Padlock shows, no mixed-content warning |
| PWA | Manifest loads; install prompt or app icon appears where the browser supports it |
| Mobile gestures | Tap targets are at least 44 px; no accidental zoom on input focus |
| Keyboard | Tab reaches the sign-in fields and buttons; focus ring is visible |

Record the result as: page, viewport, pass or fail, screenshot name. Put
screenshots outside the repository or in an ignored folder.

### 11.6 Exact steps before production deployment

1. Create the staging host and DNS record. Open ports 80 and 443.
2. Run runbook sections 7.1–7.4 (user, layout, build, env file, services).
3. Fill section 11.1 values, then run the config validation in 11.4 step 2.
4. Start the service and confirm exactly one uvicorn worker.
5. Run `healthcheck.sh` and `smoke.sh` against the staging URL.
6. Sign in with the bootstrap admin. Create a second admin. Remove
   `AUTH_BOOTSTRAP_*`, restart, and confirm sign-in still works.
7. Complete the browser checklist in 11.5 on mobile and desktop. Fix every
   failure, then repeat.
8. Run one backup and one restore drill on staging. Confirm
   `last-verify.json` says `ok`.
9. Do the stop/start rollback drill (runbook 7.8) and confirm `/livez`.
10. Point the uptime monitor at `/livez`, confirm one alert fires and clears,
    and copy backups off-instance once.
11. Only then repeat the same steps on production with production values, and
    keep one worker.

Production is blocked until steps 6, 7, 8, and 10 pass on staging.

## 12. Next recommended step

Run the full manual rehearsal on a **staging** host with a staging domain:
complete sections 7.1–7.7, run `smoke.sh`, run one backup and one restore drill,
then confirm the `/health` payload. Keep `--workers 1`. After that, decide
whether to implement the Redis-backed rate limiter before any multi-worker or
multi-instance step.

## 13. Staging readiness check (2026-12-13)

Inspection only. No service was started, no file under `/etc` was created, and
no value was invented. Secret values were not read or printed; only variable
names were listed.

### 13.1 What is present

| Item | State |
|---|---|
| `deployment/env.production.example` | present, placeholders only |
| `deployment/bankrupt-ai.service` | present, `--workers 1`, `ProtectSystem=strict` |
| `deployment/nginx.conf` | present, `app.example.com` placeholder |
| `deployment/backup.sh`, `backup.service`, `backup.timer` | present |
| `deployment/healthcheck.sh`, `smoke.sh` | present |
| `frontend/.env.example` | present, `VITE_API_BASE_URL=/api` |

### 13.2 What is absent on this host

- `/etc/bankrupt-ai/backend.env` — not present.
- `/etc/systemd/system/bankrupt-ai.service` — not installed.
- `/opt/bankrupt-ai`, `/var/lib/bankrupt-ai`, `/var/backups/bankrupt-ai` — not
  present.
- `systemctl` — not installed.

This host is the development machine (Android/Termux paths, no init system). It
cannot serve as the staging host. Staging needs an Ubuntu 24.04 host with
systemd, as in section 7.1.

### 13.3 Local `.env` variable names (names only)

`NEWS_INTELLIGENCE_ENABLED`, `NEWS_LOOKBACK_HOURS`,
`NEWS_REFRESH_INTERVAL_SECONDS`, `NEWS_STALE_AFTER_HOURS`,
`SIGNAL_SCHEDULER_ENABLED`, `SIGNAL_SCHEDULER_INTERVAL_SECONDS`,
`SIGNAL_SCHEDULER_LEASE_SECONDS`, `PREDICTION_SCHEDULER_ENABLED`,
`PREDICTION_REFRESH_INTERVAL_SECONDS`, `SIGNAL_DB_PATH`, `AUTH_DB_PATH`,
`PREDICTION_DB_PATH`, `WHALE_INTELLIGENCE_ENABLED`,
`AUTH_BOOTSTRAP_USERNAME`, `AUTH_BOOTSTRAP_PASSWORD`, `AUTH_COOKIE_SECURE`,
`APP_ENV`, `AUTH_DEV_BYPASS`.

This is a development file. It is ignored by Git and must not be copied to
staging. `AUTH_DEV_BYPASS` must stay unset or `false` outside development.

Keys that staging requires but this file does not have: `APP_ALLOWED_ORIGINS`,
`CORS_ALLOWED_ORIGINS`, `APP_TRUSTED_HOSTS`, `API_RATE_LIMIT_PER_MINUTE`,
`MARKET_SNAPSHOT_DB_PATH`, `PROVIDER_BUDGET_DB_PATH`, `WHALE_ARCHIVE_DIR`,
`TWELVEDATA_API_KEY`, `COINGECKO_DEMO_API_KEY`, `TELEGRAM_*`.

### 13.4 Status

**WAITING FOR OPERATOR INPUT.** Staging cannot be prepared until the values in
section 11.1 and 11.2 are supplied. No start, validation, or browser step was
run.
