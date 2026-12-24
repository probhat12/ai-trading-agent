# BANKRUPT AI — off-site encrypted backup (Backblaze B2)

This document covers the off-site copy of the local BANKRUPT AI database
backups. The production host is a single EC2 instance; losing it or its EBS
volume would lose every stored signal, prediction, whale row and account.
Off-site copies go to a private Backblaze B2 bucket through an rclone `crypt`
remote, so the bucket only holds encrypted objects.

Status: on-host preparation is installed, but the remote is not configured
until B2 credentials are staged by the operator. The timer stays disabled
until the first upload and remote verification pass.

## What is backed up

The daily local job (`backup.timer`, 02:30 UTC) writes consistent SQLite
snapshots with a SHA-256 manifest to `/var/backups/bankrupt-ai`. It verifies
them and keeps 14 days locally. The six production databases are:

| Name | Live path (default under `/var/lib/bankrupt-ai`) |
|---|---|
| `auth` | `auth.sqlite3` |
| `signals` | `signals.sqlite3` |
| `whales` | `whales.sqlite3` |
| `predictions` | `predictions.sqlite3` |
| `market_snapshots` | `market-snapshots.sqlite3` |
| `provider_budget` | `provider-budget.sqlite3` |

The off-site job (`offsite-backup.timer`, 03:15 UTC) uploads only the newest
verified manifest and the six snapshot files listed in it. It never uploads
other files in the backup directory, such as the pre-launch credential file or
the whale archive.

Retention:

- Local snapshots: 14 days (`RETENTION_DAYS` in `backup.service`).
- Off-site objects: 14 days (`REMOTE_RETENTION_DAYS` in
  `/etc/bankrupt-ai/offsite.env`). Each daily run uploads one full encrypted
  backup. The remote prune runs only after a successful upload and
  verification, and deletes only remote `manifest-*.json` and `*.sqlite3`
  objects older than 14 days. If upload or verification fails, all existing
  remote backups stay.

Storage guard:

- The job warns when remote usage reaches 8 GB
  (`REMOTE_STORAGE_WARN_BYTES`) and refuses a new upload that would pass
  99% of the 10 GB free allowance (`REMOTE_STORAGE_LIMIT_BYTES`), so it does
  not create paid usage.

## One-time setup (requires B2 credentials)

The operator creates a private B2 bucket and a restricted application key for
that bucket. Credentials never go in chat, source control, or logs.

1. On the production host, create a root-only credentials file:

   ```bash
   sudo install -m 600 -o root -g root /dev/null /etc/bankrupt-ai/b2.env
   sudoedit /etc/bankrupt-ai/b2.env
   ```

   Put these four lines in it:

   ```
   B2_ACCOUNT_ID=...
   B2_APPLICATION_KEY=...
   B2_BUCKET=...
   CRYPT_PASSWORD=<long random passphrase>
   ```

   Keep `CRYPT_PASSWORD` in a password manager as well. Without it and
   `rclone.conf`, the remote data cannot be decrypted.

2. Run the setup helper. It writes `/etc/bankrupt-ai/rclone.conf` (owner
   `root:root`, mode 600) and checks connectivity as root. It prints no
   secrets:

   ```bash
   sudo /opt/bankrupt-ai/deployment/setup-offsite-remote.sh
   ```

3. Remove the credentials file now that the config is written:

   ```bash
   sudo rm /etc/bankrupt-ai/b2.env
   ```

   The recurring `offsite-backup.service` runs as root so it can read the
   root-owned, mode 600 `rclone.conf`. Keep a copy of the config in a
   password manager. Without it and `CRYPT_PASSWORD`, the data cannot be
   decrypted.

4. Run one manual upload and check the result:

   ```bash
   sudo systemctl start offsite-backup.service
   sudo journalctl -u offsite-backup.service -n 30 --no-pager
   ```

   A passing run ends with `offsite backup complete: .../manifest-<STAMP>.json`.

5. Enable the daily timer after the manual run passes:

   ```bash
   sudo systemctl enable --now offsite-backup.timer
   systemctl list-timers | grep -E 'backup'
   ```

## How the job verifies integrity

`offsite_backup.sh`:

1. Refuses to upload unless `/var/backups/bankrupt-ai/last-verify.json` is
   `ok` with 6 of 6 databases verified. It also checks that the newest
   manifest lists six `ok` databases and that local files match.
2. Warns near 8 GB and refuses an upload that would pass the 10 GB guard.
3. Copies the manifest and each listed snapshot with `rclone copy --checksum`
   (one full encrypted backup per run).
4. Runs `rclone check --download --one-way` to decrypt every uploaded object
   and compare it byte for byte with the local file, then confirms the new
   manifest exists remotely.
5. Only after those checks pass, deletes remote backup objects older than
   14 days. On any upload or verification failure, the script stops and no
   remote backup is deleted.
6. Warns when remote usage reaches 8 GB and reports remote bytes.

The local backup still runs as before; local files are never deleted by the
off-site job.

## Restore from off-site

Do a restore drill on a non-production host. Never restore over a live
database.

1. Prepare a staging user and copy the rclone config from a secure backup of
   `/etc/bankrupt-ai/rclone.conf` (or recreate the remote with the same
   `CRYPT_PASSWORD` and salt from the password manager).
2. List remote backups and pick a manifest timestamp:

   ```bash
   sudo rclone lsf cryptbankrupt:bankrupt-ai/backups --config /etc/bankrupt-ai/rclone.conf
   ```

3. Download the manifest and the six snapshots to a staging directory:

   ```bash
   STAMP=20261223T023532Z
   DEST=/var/backups/bankrupt-ai-restore
   sudo install -d -m 700 -o bankrupt -g bankrupt "$DEST"
   sudo rclone copy cryptbankrupt:bankrupt-ai/backups "$DEST" \
     --include "manifest-${STAMP}.json" \
     --include "auth-${STAMP}.sqlite3" \
     --include "signals-${STAMP}.sqlite3" \
     --include "whales-${STAMP}.sqlite3" \
     --include "predictions-${STAMP}.sqlite3" \
     --include "market_snapshots-${STAMP}.sqlite3" \
     --include "provider_budget-${STAMP}.sqlite3" \
     --config /etc/bankrupt-ai/rclone.conf
   sudo chown -R bankrupt:bankrupt "$DEST"
   ```

4. Verify the downloaded manifest (SHA-256 and SQLite integrity of all six
   files):

   ```bash
   cd /opt/bankrupt-ai/backend
   sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
     ./../venv/bin/python scripts/db_admin.py verify \
     /var/backups/bankrupt-ai-restore/manifest-'"$STAMP"'.json'
   ```

   Require `"ok": true`, `"problems": []`, `"total": 6`, `"verified": 6`.

5. Stop the API before replacing any database:

   ```bash
   sudo systemctl stop bankrupt-ai
   ```

6. Restore each database separately. `--force` keeps a
   `*.pre-restore-<timestamp>` copy next to the replaced file. Use the live
   paths from `/etc/bankrupt-ai/backend.env` (`SIGNAL_DB_PATH`,
   `AUTH_DB_PATH`, `WHALE_DB_PATH`, `PREDICTION_DB_PATH`,
   `MARKET_SNAPSHOT_DB_PATH`, `PROVIDER_BUDGET_DB_PATH`):

   ```bash
   cd /opt/bankrupt-ai/backend
   MANIFEST=/var/backups/bankrupt-ai-restore/manifest-${STAMP}.json
   sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; \
     ./../venv/bin/python scripts/db_admin.py restore "'"$MANIFEST"'" \
     --name auth --target "$AUTH_DB_PATH" --force'
   ```

   Repeat with `--name signals`, `whales`, `predictions`,
   `market_snapshots`, and `provider_budget`, each with its own target path.

7. Start the API and check health:

   ```bash
   sudo systemctl start bankrupt-ai
   sudo journalctl -u bankrupt-ai -n 30 --no-pager
   ```

   Then sign in to the dashboard and confirm signals, predictions, whales and
   accounts are present. If the restore is bad, stop the service and restore
   the `*.pre-restore-<timestamp>` files.

The `auth` database holds user accounts and session hashes; restoring it
restores the accounts that existed at backup time. It contains no plaintext
passwords.

## Security notes

- `/etc/bankrupt-ai/rclone.conf` contains the B2 application key and the
  obscured crypt passphrase. It is owned by `root:root` with mode 600 and is
  read by the root-run off-site service. Treat it as a secret. Back it up to
  a password manager, not to the repository. The local backup job and the
  production service still run as `bankrupt`.
- The B2 bucket must stay private. The application key must be restricted to
  that bucket and that bucket only.
- Do not enable the `offsite-backup.timer` before the first manual run passes.
- The local backup and the production service are unchanged by this setup.
