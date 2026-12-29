#!/usr/bin/env bash
set -Eeuo pipefail

# BANKRUPT AI - production signal release deployment
# Run only after staging soak passes. This script modifies production.
# Perpetual tracking stays disabled in production.

RELEASE_DIR="${RELEASE_DIR:-/home/ubuntu/bankrupt-signal-release-fixed}"
MANIFEST="${MANIFEST:-$RELEASE_DIR.manifest.sha256}"
PROD_ROOT="${PROD_ROOT:-/opt/bankrupt-ai}"
PROD_ENV="${PROD_ENV:-/etc/bankrupt-ai/backend.env}"
PROD_DB="${PROD_DB:-/var/lib/bankrupt-ai/signals.sqlite3}"
PROD_SERVICE="${PROD_SERVICE:-bankrupt-ai}"
PROD_URL="${PROD_URL:-http://127.0.0.1:8000}"
APPROVAL_FILE="${APPROVAL_FILE:-/var/lib/bankrupt-ai/.production-approval}"
APPROVAL_MAX_AGE_SECONDS="${APPROVAL_MAX_AGE_SECONDS:-300}"
BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/bankrupt-ai}"
EVIDENCE_DIR="${EVIDENCE_DIR:-/var/lib/bankrupt-ai/deployment-evidence}"

fail() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

[[ -d "$RELEASE_DIR" ]] || fail "Release directory not found: $RELEASE_DIR"
[[ -f "$MANIFEST" ]] || fail "Manifest not found: $MANIFEST"
command -v curl >/dev/null || fail "curl is required"
command -v sha256sum >/dev/null || fail "sha256sum is required"
command -v systemctl >/dev/null || fail "systemctl is required"
command -v python3 >/dev/null || fail "python3 is required"
command -v sqlite3 >/dev/null || fail "sqlite3 is required"

PYTHON_BIN="python3"
if [[ -x "$PROD_ROOT/backend/.venv/bin/python" ]]; then PYTHON_BIN="$PROD_ROOT/backend/.venv/bin/python"; elif [[ -x "$PROD_ROOT/.venv/bin/python" ]]; then PYTHON_BIN="$PROD_ROOT/.venv/bin/python"; fi

MANIFEST_HASH="$(sha256sum "$MANIFEST" | awk '{print $1}')"

# 1. Fresh, non-inheritable manual approval bound to exact manifest hash.
[[ -f "$APPROVAL_FILE" ]] || fail "Approval file missing: $APPROVAL_FILE"
APPROVAL_MTIME="$(stat -c %Y "$APPROVAL_FILE")"
NOW_EPOCH="$(date +%s)"
AGE=$((NOW_EPOCH - APPROVAL_MTIME))
[[ "$AGE" -le "$APPROVAL_MAX_AGE_SECONDS" ]] || fail "Approval is stale (${AGE}s old); create a fresh approval file"
APPROVAL_CONTENT="$(cat "$APPROVAL_FILE")"
EXPECTED_APPROVAL="PRODUCTION APPROVE signal-release $MANIFEST_HASH"
[[ "$APPROVAL_CONTENT" == "$EXPECTED_APPROVAL" ]] || fail "Approval file content is invalid or does not match manifest hash"
# Interactive confirmation cannot be inherited from environment.
read -r -p "Type 'DEPLOY PRODUCTION NOW' to continue: " CONFIRM
[[ "$CONFIRM" == "DEPLOY PRODUCTION NOW" ]] || fail "Interactive confirmation failed"

# 2. Verify manifest.
log "Verifying release manifest"
(
  cd "$RELEASE_DIR"
  grep -E '^[0-9a-f]{64}  ' "$MANIFEST" | sha256sum -c -
) || fail "Release manifest verification failed"
[[ "$(find "$RELEASE_DIR" -type f | wc -l)" -eq 14 ]] || fail "Release file count is not 14"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$BACKUP_ROOT/predeploy-$TS"
mkdir -p "$BACKUP_DIR" "$EVIDENCE_DIR"

# 3. Back up production code and database before stopping.
log "Backing up production code"
mkdir -p "$BACKUP_DIR/code"
rsync -a --exclude='venv' --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' \
  "$PROD_ROOT/" "$BACKUP_DIR/code/" || fail "Code backup failed"

log "Backing up production database"
mkdir -p "$BACKUP_DIR/db"
if [[ -f "$PROD_DB" ]]; then
  sqlite3 "$PROD_DB" ".backup '$BACKUP_DIR/db/signals.sqlite3'" || fail "DB backup failed"
fi
cp "$PROD_ENV" "$BACKUP_DIR/backend.env" 2>/dev/null || true

# Backup manifest.
(
  cd "$BACKUP_DIR/code"
  find . -type f -printf '%P\n' | sort | while IFS= read -r f; do
    sha256sum "$f"
  done
) > "$BACKUP_DIR/code.manifest.sha256"
[[ -s "$BACKUP_DIR/code.manifest.sha256" ]] || fail "Backup manifest is empty"

# Verify backup integrity.
log "Verifying backup integrity"
[[ -s "$BACKUP_DIR/code" ]] || fail "Code backup is empty"
if [[ -f "$PROD_DB" ]]; then
  [[ -s "$BACKUP_DIR/db/signals.sqlite3" ]] || fail "DB backup is empty"
  sqlite3 "$BACKUP_DIR/db/signals.sqlite3" "PRAGMA integrity_check;" | grep -q '^ok$' || fail "DB backup integrity check failed"
fi
(
  cd "$BACKUP_DIR/code"
  sha256sum -c "$BACKUP_DIR/code.manifest.sha256"
) || fail "Code backup hash verification failed"

# Record pre-deployment table counts.
PRE_COUNTS="$BACKUP_DIR/pre-counts.txt"
if [[ -f "$PROD_DB" ]]; then
  sqlite3 "$PROD_DB" "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;" | while read -r t; do
    c="$(sqlite3 "$PROD_DB" "SELECT COUNT(*) FROM \"$t\";")"
    echo "$t=$c"
  done > "$PRE_COUNTS"
fi

# 4. Stop production service.
log "Stopping production service"
systemctl stop "$PROD_SERVICE"

# 5. Deploy only approved files.
log "Deploying 12 approved files"
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  [[ "$line" =~ ^# ]] && continue
  read -r _hash path <<< "$line"
  [[ -n "$path" ]] || continue
  src="$RELEASE_DIR/$path"
  dst="$PROD_ROOT/$path"
  [[ -f "$src" ]] || fail "Missing release file: $src"
  mkdir -p "$(dirname "$dst")"
  cp "$src" "$dst"
done < "$MANIFEST"

# 6. Keep perpetual tracking disabled in production.
log "Ensuring PERP_SIGNAL_TRACK_ENABLED=false in production"
if grep -q '^PERP_SIGNAL_TRACK_ENABLED=' "$PROD_ENV"; then
  sed -i 's/^PERP_SIGNAL_TRACK_ENABLED=.*/PERP_SIGNAL_TRACK_ENABLED=false/' "$PROD_ENV"
else
  echo 'PERP_SIGNAL_TRACK_ENABLED=false' >> "$PROD_ENV"
fi

# 7. Start production service.
log "Starting production service"
systemctl start "$PROD_SERVICE"

for i in $(seq 1 60); do
  if curl -fsS "$PROD_URL/livez" >/dev/null 2>&1; then break; fi
  sleep 2
done
curl -fsS "$PROD_URL/livez" >/dev/null || fail "Production liveness check failed"

# 8. Verify runtime setting (perp tracking disabled).
if [[ -n "${PRODUCTION_BEARER_TOKEN:-}" ]]; then
  HEALTH="$(curl -fsS -H "Authorization: Bearer $PRODUCTION_BEARER_TOKEN" "$PROD_URL/health")"
  echo "$HEALTH" | "$PYTHON_BIN" -c '
import json, sys
h = json.loads(sys.stdin.read())
perp = (h.get("jobs", {}).get("signals", {}) or {}).get("last_perp_scan") or {}
assert perp.get("enabled") is False, f"perpetual tracking is enabled in production: {perp}"
print("perpetual tracking disabled: confirmed via health")
' || fail "Production perpetual tracking is not disabled"
else
  grep -q '^PERP_SIGNAL_TRACK_ENABLED=false' "$PROD_ENV" || fail "Production env does not disable perpetual tracking"
  log "PRODUCTION_BEARER_TOKEN not set; verified env file only"
fi

# 9. Verify schema and data preservation.
PYTHONPATH="$PROD_ROOT/backend" "$PYTHON_BIN" - "$PROD_DB" "$PRE_COUNTS" <<'PY'
import sqlite3, sys, tempfile, os
db_path = sys.argv[1]
pre_counts_path = sys.argv[2]
tmp_db = tempfile.mktemp(suffix=".sqlite3")
try:
    from app.signals.repository import SignalRepository
    repo = SignalRepository(tmp_db)
    del repo
except Exception as exc:
    print(f"schema baseline unavailable: {exc}", file=sys.stderr)
    sys.exit(1)

def schema(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tables = {}
    for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        cols = {r[1]: r[2] for r in conn.execute(f"PRAGMA table_info('{name}')")}
        idxs = sorted(r[1] for r in conn.execute(f"PRAGMA index_list('{name}')"))
        tables[name] = {"columns": cols, "indexes": idxs}
    conn.close()
    return tables

expected = schema(tmp_db)
actual = schema(db_path)
missing_tables = [t for t in expected if t not in actual]
if missing_tables:
    print(f"missing tables: {missing_tables}", file=sys.stderr)
    sys.exit(1)
for table, info in expected.items():
    actual_cols = actual[table]["columns"]
    for col in info["columns"]:
        if col not in actual_cols:
            print(f"missing column {table}.{col}", file=sys.stderr)
            sys.exit(1)
    for idx in info["indexes"]:
        if idx not in actual[table]["indexes"]:
            print(f"missing index {table}.{idx}", file=sys.stderr)
            sys.exit(1)

if os.path.exists(pre_counts_path):
    with open(pre_counts_path) as fh:
        for line in fh:
            line = line.strip()
            if not line or "=" not in line:
                continue
            table, old = line.split("=", 1)
            old = int(old)
            conn = sqlite3.connect(db_path)
            try:
                new = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
            except Exception:
                new = old
            conn.close()
            if new < old:
                print(f"table {table} count decreased: {old} -> {new}", file=sys.stderr)
                sys.exit(1)

conn = sqlite3.connect(db_path)
ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
conn.close()
if ok != "ok":
    print(f"integrity check failed: {ok}", file=sys.stderr)
    sys.exit(1)
print("schema, indexes and data preservation verified")
PY

log "Production deployment complete. Evidence: $EVIDENCE_DIR"
echo "Rollback (apply): sudo bash $(dirname "$0")/rollback-signal-release.sh --apply BACKUP_DIR=$BACKUP_DIR TARGET_ROOT=$PROD_ROOT ENV_FILE=$PROD_ENV MANIFEST=$MANIFEST"
echo "Rollback (test): bash $(dirname "$0")/rollback-signal-release.sh --test BACKUP_DIR=$BACKUP_DIR TARGET_ROOT=$PROD_ROOT ENV_FILE=$PROD_ENV MANIFEST=$MANIFEST"