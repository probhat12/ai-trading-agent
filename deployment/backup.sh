#!/usr/bin/env bash
# Consistent SQLite backup + verification + retention pruning.
# Run as the `bankrupt` user from cron/systemd (see backup.timer).
# Environment comes from the systemd unit; for a manual run:
#   sudo -u bankrupt bash -c 'set -a; . /etc/bankrupt-ai/backend.env; set +a; /opt/bankrupt-ai/deployment/backup.sh'
set -euo pipefail

BACKEND_DIR="${BACKEND_DIR:-/opt/bankrupt-ai/backend}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/bankrupt-ai}"
RETENTION_DAYS="${RETENTION_DAYS:-14}"
PYTHON="${PYTHON:-/opt/bankrupt-ai/venv/bin/python}"

umask 0077
mkdir -p "$BACKUP_DIR"
LOCK_FILE="${LOCK_FILE:-$BACKUP_DIR/.backup.lock}"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "backup already running" >&2
  exit 0
fi

cd "$BACKEND_DIR"
"$PYTHON" scripts/db_admin.py backup --destination "$BACKUP_DIR" > "$BACKUP_DIR/last-run.json"

LATEST="$(ls -1t "$BACKUP_DIR"/manifest-*.json | head -n 1)"
"$PYTHON" scripts/db_admin.py verify "$LATEST" | tee "$BACKUP_DIR/last-verify.json"

# Remove old snapshots and manifests. Keep the newest manifest for auditing.
find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.sqlite3' -mtime "+$RETENTION_DAYS" -delete
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'manifest-*.json' -mtime "+$RETENTION_DAYS" \
  ! -name "$(basename "$LATEST")" -delete

echo "backup complete: $LATEST"
