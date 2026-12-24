# BANKRUPT AI — production deployment (AWS EC2)

This is a deployment **preparation** runbook. Nothing here was executed against
AWS, no credentials were created, and no production service is claimed to be
running. Complete every step and verify the smoke test before calling an
installation production-ready.

The reference topology is a single EC2 instance:

```
Internet ──> nginx :443 (TLS, static dashboard, /api proxy)
                └──> uvicorn 127.0.0.1:8000 (one worker, API + scheduler)
                        └──> /var/lib/bankrupt-ai/*.sqlite3 (persistent EBS volume)
```

A single backend worker is required by the current design: the scheduler lease
prevents duplicate cycles across processes, but the in-process API rate limiter
and SQLite write model assume one API worker. Scale by adding read-only
replicas only after moving rate limiting to a shared store.

## 1. Instance and network

- Ubuntu 24.04 LTS, 2 vCPU / 4 GB RAM minimum (the 15m scan evaluates the
  top-100 crypto universe plus forex every cycle).
- Security group: inbound 443 and 80 from the internet, SSH 22 from an
  administrative CIDR only. Do not open 8000.
- Attach a dedicated EBS volume mounted at `/var/lib/bankrupt-ai`.
- Use an IAM instance role for SSM Session Manager and CloudWatch; do not store
  AWS keys on the host.

## 2. System user and layout

```bash
sudo useradd --system --create-home --shell /usr/sbin/nologin bankrupt
sudo mkdir -p /opt/bankrupt-ai /etc/bankrupt-ai /var/lib/bankrupt-ai /var/backups/bankrupt-ai
sudo mount /dev/nvme1n1 /var/lib/bankrupt-ai       # add to /etc/fstab
sudo chown -R bankrupt:bankrupt /opt/bankrupt-ai /var/lib/bankrupt-ai /var/backups/bankrupt-ai
sudo chmod 700 /var/lib/bankrupt-ai /var/backups/bankrupt-ai
```

Copy the repository to `/opt/bankrupt-ai` (rsync or a release tarball). Do not
copy `.env`, database files, `backtest-artifacts/`, or `node_modules`.

## 3. Python and frontend build

```bash
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv nginx certbot python3-certbot-nginx sqlite3
cd /opt/bankrupt-ai
python3.12 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r backend/requirements.txt

cd frontend
npm ci
npm run typecheck
npm run test
npm run build          # outputs frontend/dist
```

Keep `frontend/dist` in place; nginx serves it directly.

## 4. Secrets and environment

Never commit secrets. Preferred: AWS Systems Manager Parameter Store (SecureString)
rendered to `/etc/bankrupt-ai/backend.env` at boot, or a secrets manager agent.
Minimum permissions on the rendered file:

```bash
sudo install -m 600 -o bankrupt -g bankrupt deployment/env.production.example /etc/bankrupt-ai/backend.env
sudoedit /etc/bankrupt-ai/backend.env     # replace every placeholder
```

Required values: `APP_ENV=production`, `APP_ALLOWED_ORIGINS`,
`CORS_ALLOWED_ORIGINS`, `APP_TRUSTED_HOSTS`, `AUTH_COOKIE_SECURE=true`,
`API_RATE_LIMIT_PER_MINUTE` > 0, and all six database paths under
`/var/lib/bankrupt-ai`. Startup fails closed if production origins, trusted
hosts, secure cookies, or the rate limit are missing.

Bootstrap: set `AUTH_BOOTSTRAP_USERNAME` / `AUTH_BOOTSTRAP_PASSWORD` for the
first start only, sign in, create a second administrator, then remove both
bootstrap lines and restart. Passwords are 12–72 UTF-8 bytes.

Provider keys are optional; without them the affected provider reports
`unavailable` rather than fabricating prices.

## 5. Services

```bash
sudo cp deployment/bankrupt-ai.service /etc/systemd/system/
sudo cp deployment/backup.service deployment/backup.timer /etc/systemd/system/
sudo cp deployment/backup.sh /opt/bankrupt-ai/deployment/backup.sh
sudo chmod 700 /opt/bankrupt-ai/deployment/backup.sh
sudo systemctl daemon-reload
sudo systemctl enable --now bankrupt-ai.service
sudo systemctl enable --now backup.timer
sudo systemctl status bankrupt-ai.service
```

`Restart=always` restarts the process after a crash; the scheduler re-acquires
its lease and continues. Inspect failures with `journalctl -u bankrupt-ai -f`.

## 6. Reverse proxy and HTTPS

```bash
sudo cp deployment/nginx.conf /etc/nginx/conf.d/bankrupt-ai.conf
sudoedit /etc/nginx/conf.d/bankrupt-ai.conf     # domain name
sudo nginx -t
sudo systemctl reload nginx
sudo certbot --nginx -d app.example.com
```

Certificate renewal is handled by the `certbot.timer` package. Verify:

```bash
BASE_URL=https://app.example.com deployment/healthcheck.sh
BASE_URL=https://app.example.com deployment/smoke.sh
```

The smoke test checks `/livez`, the dashboard shell, the PWA manifest, and that
an unauthenticated API request is rejected with 401.

## 7. Backups and restore drills

`backup.timer` runs daily at 02:30 with a random delay. It uses SQLite's online
backup API (WAL-safe), writes SHA-256 manifests, verifies each snapshot, and
prunes files older than 14 days.

```bash
sudo systemctl start backup.service
sudo cat /var/backups/bankrupt-ai/last-verify.json
```

Copy backups off-instance. The prepared encrypted Backblaze B2 flow is in
[offsite-backup.md](offsite-backup.md). The older S3 option remains available:

```bash
aws s3 sync /var/backups/bankrupt-ai s3://YOUR-BUCKET/bankrupt-ai/ --sse AES256
```

Restore procedure (test quarterly on a non-production host):

```bash
sudo systemctl stop bankrupt-ai
cd /opt/bankrupt-ai/backend
sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
  python scripts/db_admin.py verify /var/backups/bankrupt-ai/manifest-<STAMP>.json'
sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
  python scripts/db_admin.py restore /var/backups/bankrupt-ai/manifest-<STAMP>.json \
  --name signals --target /var/lib/bankrupt-ai/signals.sqlite3 --force'
sudo systemctl start bankrupt-ai
```

`--force` keeps a `*.pre-restore-<timestamp>` snapshot next to the replaced
file. Restore `auth`, `signals`, `whales`, `predictions`, `market_snapshots`,
and `provider_budget` separately. `integrity` can be run live without stopping
the service. See
docs/stage7g-deployment-rehearsal.md for the full rehearsal checklist.

## 8. Monitoring and logs

- Load balancer / uptime monitor: `GET /livez` (no credentials, no detail).
- Deep component health: authenticated `GET /health` (databases, scheduler,
  news, whales, snapshots, predictions).
- Journald: `journalctl -u bankrupt-ai --since today`, vacuum with
  `journalctl --vacuum-time=14d`. Optional file logging uses
  `deployment/logrotate.conf`.
- CloudWatch agent: ship `/var/log/syslog`, nginx logs, and journald.
- Alarm on `/livez` failure, 5xx rate, disk > 80%, and backup timer failure.

## 9. Deployment and rollback

Deploy:

1. Build and test the release elsewhere; copy it to `/opt/bankrupt-ai.release`.
2. `sudo systemctl stop bankrupt-ai`
3. Apply additive database changes by starting the new version (all stores use
   `CREATE TABLE IF NOT EXISTS` / additive migrations; there is no destructive
   migration step).
4. Symlink or rsync the release over `/opt/bankrupt-ai` (keep `venv` or rebuild).
5. `sudo systemctl start bankrupt-ai`; run `smoke.sh`; confirm `/health`.
6. Keep the previous release and a fresh backup until verification passes.

Rollback:

1. `sudo systemctl stop bankrupt-ai`
2. Restore the previous release directory.
3. Restore the matching pre-deploy backup only if the new release changed data
   incompatibly (it does not today). Never restore over a live database.
4. `sudo systemctl start bankrupt-ai`; run `smoke.sh` again.

## 10. Requires external credentials or manual action

- Domain name, DNS record, and TLS certificate (certbot).
- AWS account, EC2 instance, EBS volume, security groups, IAM role, S3 bucket.
- `TWELVEDATA_API_KEY` (optional; forex data stays unavailable without it).
- `COINGECKO_DEMO_API_KEY` (optional), Telegram bot token/chat ID (optional).
- Bootstrap administrator credentials for first startup.
- Off-instance backup destination and retention policy.
- External uptime monitor and alert routing.
