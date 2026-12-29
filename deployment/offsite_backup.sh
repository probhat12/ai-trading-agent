#!/usr/bin/env bash
# BANKRUPT AI encrypted off-site DB backup (rclone crypt over Backblaze B2).
# Runs as root from offsite-backup.timer after the local backup, so it can read
# the root-owned rclone config (/etc/bankrupt-ai/rclone.conf, mode 600).
# Environment: /etc/bankrupt-ai/offsite.env (RCLONE_CONFIG, RCLONE_OFFSITE_REMOTE,
# REMOTE_RETENTION_DAYS, REMOTE_STORAGE_WARN_BYTES, REMOTE_STORAGE_LIMIT_BYTES).
# Never logs credentials.
# Uploads one full encrypted backup daily: newest verified manifest + six DB snapshots.
# Verifies the upload and all six databases before deleting any remote backup.
# If upload or verification fails, it stops before the prune step, so all
# existing remote backups stay.
# Never uploads the whale archive or any other file in BACKUP_DIR.
# Never deletes local backups.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/bankrupt-ai}"
REMOTE="${RCLONE_OFFSITE_REMOTE:-}"
REMOTE_RETENTION_DAYS="${REMOTE_RETENTION_DAYS:-14}"
REMOTE_STORAGE_WARN_BYTES="${REMOTE_STORAGE_WARN_BYTES:-8000000000}"
REMOTE_STORAGE_LIMIT_BYTES="${REMOTE_STORAGE_LIMIT_BYTES:-10000000000}"
REMOTE_STORAGE_GUARD_BYTES="${REMOTE_STORAGE_GUARD_BYTES:-$(( REMOTE_STORAGE_LIMIT_BYTES * 99 / 100 ))}"
RCLONE="${RCLONE:-/usr/bin/rclone}"
RCLONE_CONFIG="${RCLONE_CONFIG:-/etc/bankrupt-ai/rclone.conf}"
export RCLONE_CONFIG

[ "$(id -u)" -eq 0 ] || { echo "offsite backup must run as root to read $RCLONE_CONFIG" >&2; exit 2; }
[ -n "$REMOTE" ] || { echo "RCLONE_OFFSITE_REMOTE is not set" >&2; exit 2; }
[ -x "$RCLONE" ] || { echo "rclone not installed" >&2; exit 2; }
[ -r "$RCLONE_CONFIG" ] || { echo "rclone config not readable" >&2; exit 2; }
[ -d "$BACKUP_DIR" ] || { echo "missing $BACKUP_DIR" >&2; exit 2; }

LOCK_FILE="$BACKUP_DIR/.offsite.lock"
exec 9>"$LOCK_FILE"
flock -n 9 || { echo "offsite backup already running" >&2; exit 0; }

# 1. Require a passing local verification before any upload.
python3 - "$BACKUP_DIR/last-verify.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
if d.get("ok") is not True or d.get("problems"):
    raise SystemExit("local backup verification is not ok")
if d.get("total") != 6 or d.get("verified") != 6:
    raise SystemExit("local backup does not contain all six databases")
PY

LATEST="$(ls -1t "$BACKUP_DIR"/manifest-*.json | head -n 1)"
[ -n "$LATEST" ] || { echo "no backup manifest found" >&2; exit 2; }

# 2. Build the file list from the manifest: manifest plus the six DB snapshots.
#    Also confirm all six entries are marked ok and the local files match.
LIST="$(mktemp)"
BYTES="$(mktemp)"
trap 'rm -f "$LIST" "$BYTES"' EXIT
python3 - "$LATEST" "$BACKUP_DIR" "$LIST" "$BYTES" <<'PY'
import json, os, sys
manifest, bdir, list_path, bytes_path = sys.argv[1:5]
d = json.load(open(manifest))
dbs = d.get("databases", [])
if len(dbs) != 6:
    raise SystemExit("manifest does not list six databases")
names = [os.path.basename(manifest)]
total = os.path.getsize(manifest)
for db in dbs:
    f = db.get("file")
    if not f or db.get("integrity") != "ok":
        raise SystemExit("database is not ok in manifest: %s" % db.get("name"))
    path = os.path.join(bdir, f)
    if not os.path.isfile(path):
        raise SystemExit("missing snapshot: %s" % f)
    size = os.path.getsize(path)
    if db.get("bytes") != size:
        raise SystemExit("size mismatch for %s" % f)
    names.append(f)
    total += size
open(list_path, "w").write("\n".join(names) + "\n")
open(bytes_path, "w").write(str(total))
PY
NEW_BYTES="$(cat "$BYTES")"

remote_size() {
  local json
  json="$("$RCLONE" size "$REMOTE" --json 2>/dev/null || true)"
  python3 - "$json" <<'PY'
import json, sys
try:
    print(int(json.loads(sys.argv[1]).get("bytes", 0)))
except Exception:
    print(0)
PY
}

warn_if_high() {
  local used="$1" label="$2"
  python3 - "$used" "$REMOTE_STORAGE_WARN_BYTES" "$REMOTE_STORAGE_LIMIT_BYTES" "$label" <<'PY'
import sys
used, warn, limit = int(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
label = sys.argv[4]
if used >= limit:
    print("WARNING: remote storage %s is %.2f GB, at or above the %.2f GB free limit"
          % (label, used / 1e9, limit / 1e9), file=sys.stderr)
elif used >= warn:
    print("WARNING: remote storage %s is %.2f GB (warning level %.2f GB, limit %.2f GB)"
          % (label, used / 1e9, warn / 1e9, limit / 1e9), file=sys.stderr)
PY
}

# 3. Storage check before upload: warn near the free limit, stop before overage.
BEFORE_BYTES="$(remote_size)"
warn_if_high "$BEFORE_BYTES" "before upload"
PROJECTED_BYTES="$(( BEFORE_BYTES + NEW_BYTES ))"
if [ "$PROJECTED_BYTES" -gt "$REMOTE_STORAGE_GUARD_BYTES" ]; then
  echo "ERROR: upload would reach $PROJECTED_BYTES bytes, above the storage guard $REMOTE_STORAGE_GUARD_BYTES bytes; refusing to upload" >&2
  exit 3
fi

# 4. Upload the full backup set (manifest + six snapshots) to the encrypted remote.
"$RCLONE" copy "$BACKUP_DIR" "$REMOTE" --files-from-raw "$LIST" \
  --checksum --local-no-check-updated --transfers 2 --retries 3

# 5. Verify before any delete: decrypt every uploaded object and compare it
#    byte for byte with the local file, then confirm the manifest is remote.
"$RCLONE" check "$BACKUP_DIR" "$REMOTE" --files-from-raw "$LIST" \
  --download --one-way --retries 3
"$RCLONE" lsjson "$REMOTE/$(basename "$LATEST")" >/dev/null

# 6. Delete only remote backup objects older than the retention window.
#    Never touches local files. Skipped automatically if any step above fails.
"$RCLONE" delete "$REMOTE" --min-age "${REMOTE_RETENTION_DAYS}d" \
  --include 'manifest-*.json' --include '*.sqlite3' --rmdirs

# 7. Report remote usage after pruning and warn near the free allowance.
AFTER_BYTES="$(remote_size)"
warn_if_high "$AFTER_BYTES" "after upload"
echo "offsite backup complete: $LATEST (remote ${AFTER_BYTES} bytes, retention ${REMOTE_RETENTION_DAYS} days)"
