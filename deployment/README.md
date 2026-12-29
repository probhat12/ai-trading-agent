# BANKRUPT AI - signal release deployment

This directory holds the isolated signal-release workflow. Nothing here runs
automatically. Run each script by hand in the order below.

## 0. Prepare the release (no deployment)

```bash
cd ~/ai-trading-agent
ALLOW_DIRTY=1 bash deployment/prepare-signal-release.sh
```

Output: `$HOME/bankrupt-signal-release`, `$HOME/bankrupt-signal-release.manifest.sha256`,
`$HOME/bankrupt-signal-release.manifest.sha256.hash`, and
`$HOME/bankrupt-signal-release.release-identity.json`.

The manifest records the exact base commit, release mode (pinned commit or
explicitly approved working-tree release), and the SHA-256 of every source file.
A working-tree release requires `ALLOW_DIRTY=1`; unrelated dirty or untracked
files are never copied, but they are listed in the identity sidecar.

## 1. Deploy to staging

```bash
# Store the existing staging Owner password in a root-only file.
printf '%s' 'replace-with-existing-staging-owner-password' > /root/staging-admin.password
chmod 600 /root/staging-admin.password
chown root:root /root/staging-admin.password

# Run as root. Use sudo env so the variables reach the script; plain sudo may
# drop them depending on the sudoers policy.
sudo env STAGING_ADMIN_USERNAME='replace-with-existing-staging-owner-username' \
  STAGING_ADMIN_PASSWORD_FILE='/root/staging-admin.password' \
  STAGING_HOST_HEADER='assumed-organisation-revolution-dod.trycloudflare.com' \
  bash /home/ubuntu/ai-trading-agent/deployment/deploy-staging-signal-release.sh

# Remove the temporary password file after the run.
rm -f /root/staging-admin.password
```

The script signs in through `POST /admin/auth/login`, captures the returned
session cookie, and sends it as a `Cookie` header to every `GET /health`
request. No bearer token is used. The backend has no bearer-token
authentication.

This backs up code and database, verifies backup hashes, deploys only the 12
approved files, enables `PERP_SIGNAL_TRACK_ENABLED=true` only in staging,
restarts staging, verifies table schema, columns, indexes, migration state and
data preservation, then runs an authenticated full-universe soak (cycles = ceil(eligible/batch)). The soak records
unique perpetual contract IDs per cycle and fails unless every eligible
contract is assessed at least once, with no incomplete cycles, skipped
contracts, duplicate assessments within a cycle, or provider failures. The
existing 57-pair scanner is checked on every cycle. Evidence is written to the
staging evidence directory. It stops on any failure.

## 2. Test rollback on a disposable copy

```bash
bash deployment/rollback-signal-release.sh --test \
  BACKUP_DIR=/var/backups/bankrupt-ai-staging/predeploy-<TS> \
  TARGET_ROOT=/opt/bankrupt-ai-staging \
  MANIFEST=$HOME/bankrupt-signal-release.manifest.sha256 \
  ENV_FILE=/etc/bankrupt-ai/backend-staging.env
```

## 3. Deploy to production (separate fresh approval)

Create the approval file within 5 minutes. It must contain the exact manifest
hash printed by the preparation step:

```bash
echo "PRODUCTION APPROVE signal-release $(cat "$HOME/bankrupt-signal-release.manifest.sha256.hash")" \
  > /var/lib/bankrupt-ai/.production-approval
```

Then:

```bash
export PRODUCTION_BEARER_TOKEN="<production admin bearer token>"  # optional
bash deployment/deploy-production-signal-release.sh
```

Perpetual tracking stays `PERP_SIGNAL_TRACK_ENABLED=false` and is verified at
runtime. Waitlist, DNS, payment settings and unrelated services are not touched.

## 4. Rollback production if needed

```bash
bash deployment/rollback-signal-release.sh --apply \
  BACKUP_DIR=/var/backups/bankrupt-ai/predeploy-<TS> \
  TARGET_ROOT=/opt/bankrupt-ai \
  MANIFEST=$HOME/bankrupt-signal-release.manifest.sha256 \
  ENV_FILE=/etc/bankrupt-ai/backend.env
sudo systemctl restart bankrupt-ai
```

## What rollback cannot restore

- Database contents and any data written after the backup was taken.
- Environment changes made after the backup was taken, except by restoring the
  backed-up env file.
- External services, DNS, waitlist, payment settings, or unrelated applications.
- Files not present in the pre-deployment code snapshot, including untracked
  files that were added after the backup.
- Process state: the service must be restarted manually after rollback.

## Changed files

- `deployment/prepare-signal-release.sh`
- `deployment/deploy-staging-signal-release.sh`
- `deployment/deploy-production-signal-release.sh`
- `deployment/rollback-signal-release.sh`
- `deployment/README.md`
- `backend/app/signals/scheduler.py` (perpetual observability and contract IDs)
- `backend/app/main.py` (health exposes `last_perp_scan`)
- `backend/tests/test_perpetual_signal_track.py` (observability tests)

## Remaining limitations

- Scripts are not executed here; syntax only checked with `bash -n`.
- Staging soak requires valid `STAGING_ADMIN_USERNAME` and
  `STAGING_ADMIN_PASSWORD` values for the existing staging Owner administrator,
  plus a running staging service. The script logs in through
  `POST /admin/auth/login`, uses the returned session cookie for every
  `GET /health` request, and removes the temporary cookie and login body on
  exit. Without valid credentials the script exits before deployment.
- Production approval freshness is enforced by file mtime and exact manifest
  hash, plus an interactive prompt; it cannot be inherited from an
  environment variable.
- Rollback restores code and configuration only; it does not restore database
  user data or external state.