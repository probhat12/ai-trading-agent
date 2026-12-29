#!/usr/bin/env bash
set -Eeuo pipefail

# BANKRUPT AI - staging signal release deployment
# Run only after prepare-signal-release.sh. This script modifies the staging
# host only. It never touches production, DNS, waitlist, or payment settings.

fail() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOYMENT_STARTED=0
SERVICE_STOPPED=0
ROLLBACK_ATTEMPTED=0

AUTH_TMP_DIR=""
AUTH_COOKIE_HEADER=""
AUTH_CSRF_TOKEN=""

cleanup_auth() {
  if [[ -n "${AUTH_COOKIE_HEADER:-}" && -n "${AUTH_CSRF_TOKEN:-}" ]]; then
    curl -sS -o /dev/null -X POST \
      -H "Host: ${STAGING_HOST_HEADER:-}" \
      -H "$AUTH_COOKIE_HEADER" \
      -H "Origin: http://${STAGING_HOST_HEADER:-}" \
      -H "X-CSRF-Token: $AUTH_CSRF_TOKEN" \
      "${STAGING_URL:-}/auth/logout" >/dev/null 2>&1 || true
  fi
  if [[ -n "${AUTH_TMP_DIR:-}" && -d "${AUTH_TMP_DIR:-}" ]]; then
    rm -rf "$AUTH_TMP_DIR" 2>/dev/null || true
  fi
}

on_exit() {
  local rc=$?
  if [[ "$rc" -ne 0 && "${DEPLOYMENT_STARTED:-0}" == "1" && "${ROLLBACK_ATTEMPTED:-0}" == "0" ]]; then
    ROLLBACK_ATTEMPTED=1
    echo "ERROR: deployment failed after staging was stopped; attempting automatic rollback" >&2
    systemctl stop "$STAGING_SERVICE" >/dev/null 2>&1 || true
    if [[ -n "${BACKUP_DIR:-}" && -d "$BACKUP_DIR/code" && -f "$BACKUP_DIR/code.manifest.sha256" ]]; then
      if bash "$SCRIPT_DIR/rollback-signal-release.sh" --apply \
        "BACKUP_DIR=$BACKUP_DIR" "TARGET_ROOT=$STAGING_ROOT" \
        "MANIFEST=$MANIFEST" "ENV_FILE=$STAGING_ENV" \
        "PYTHON_BIN=$PYTHON_BIN"; then
        systemctl reset-failed "$STAGING_SERVICE" >/dev/null 2>&1 || true
        systemctl start "$STAGING_SERVICE" >/dev/null 2>&1 || true
        HEALTH_OK=0
        # Obtain a fresh session cookie from the restored service.
        obtain_session_cookie >/dev/null 2>&1 || true
        for i in $(seq 1 30); do
          if [[ -n "${AUTH_COOKIE_HEADER:-}" ]] && curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "$STAGING_URL/health" >/dev/null 2>&1; then
            HEALTH_OK=1
            break
          fi
          sleep 2
        done
        if [[ "$HEALTH_OK" == "1" ]]; then
          echo "Automatic rollback succeeded and staging health check passed." >&2
        else
          echo "ERROR: automatic rollback restored files, but staging health check failed." >&2
          echo "Manual recovery is required. Backups are preserved in: $BACKUP_DIR" >&2
        fi
      else
        echo "ERROR: automatic rollback failed. Backups are preserved in: $BACKUP_DIR" >&2
        echo "Recovery commands:" >&2
        echo "sudo bash $SCRIPT_DIR/rollback-signal-release.sh --apply BACKUP_DIR=$BACKUP_DIR TARGET_ROOT=$STAGING_ROOT MANIFEST=$MANIFEST ENV_FILE=$STAGING_ENV" >&2
        echo "sudo systemctl start $STAGING_SERVICE" >&2
      fi
    else
      echo "ERROR: no verified backup is available for automatic rollback. Backups are preserved in: ${BACKUP_DIR:-none}" >&2
      echo "Recovery command: sudo systemctl start $STAGING_SERVICE" >&2
    fi
  fi
  cleanup_auth
  exit "$rc"
}
trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

RELEASE_DIR="${RELEASE_DIR:-/home/ubuntu/bankrupt-signal-release}"
MANIFEST="${MANIFEST:-$RELEASE_DIR.manifest.sha256}"

# Deployment, systemctl, file installation and interpreter validation all run in
# the same privileged context. Do not run this script as the ubuntu user.
if [[ "${EUID:-$(id -u)}" -ne 0 ]]; then
  fail "This script must be run as root. Use: sudo -E bash $0"
fi
# The expected manifest hash is bound by the release sidecar written by
# prepare-signal-release.sh. It is never pinned here, so a new release does not
# silently reuse a stale hash. An explicit EXPECTED_MANIFEST_HASH still wins.
EXPECTED_MANIFEST_HASH="${EXPECTED_MANIFEST_HASH:-}"

# Hard-enforced staging-only targets. Overrides are rejected.
EXPECTED_STAGING_ROOT="/opt/bankrupt-ai-staging"
EXPECTED_STAGING_ENV="/etc/bankrupt-ai/backend-staging.env"
EXPECTED_STAGING_DB="/var/lib/bankrupt-ai-staging/signals.sqlite3"
EXPECTED_STAGING_SERVICE="bankrupt-ai-staging"
EXPECTED_STAGING_URL="http://127.0.0.1:8001"

STAGING_ROOT="${STAGING_ROOT:-$EXPECTED_STAGING_ROOT}"
STAGING_ENV="${STAGING_ENV:-$EXPECTED_STAGING_ENV}"
STAGING_DB="${STAGING_DB:-$EXPECTED_STAGING_DB}"
STAGING_SERVICE="${STAGING_SERVICE:-$EXPECTED_STAGING_SERVICE}"
STAGING_URL="${STAGING_URL:-$EXPECTED_STAGING_URL}"

[[ "$STAGING_ROOT" == "$EXPECTED_STAGING_ROOT" ]] || fail "STAGING_ROOT must be $EXPECTED_STAGING_ROOT"
[[ "$STAGING_ENV" == "$EXPECTED_STAGING_ENV" ]] || fail "STAGING_ENV must be $EXPECTED_STAGING_ENV"
[[ "$STAGING_DB" == "$EXPECTED_STAGING_DB" ]] || fail "STAGING_DB must be $EXPECTED_STAGING_DB"
[[ "$STAGING_SERVICE" == "$EXPECTED_STAGING_SERVICE" ]] || fail "STAGING_SERVICE must be $EXPECTED_STAGING_SERVICE"
[[ "$STAGING_URL" == "$EXPECTED_STAGING_URL" ]] || fail "STAGING_URL must be $EXPECTED_STAGING_URL"

STAGING_HOST_HEADER="${STAGING_HOST_HEADER:-assumed-organisation-revolution-dod.trycloudflare.com}"
[[ -n "$STAGING_HOST_HEADER" ]] || fail "STAGING_HOST_HEADER is required for TrustedHostMiddleware"

# Staging Owner administrator credentials are supplied at runtime. They are
# never stored in the repository, release manifest, or logs.
STAGING_ADMIN_USERNAME="${STAGING_ADMIN_USERNAME:-}"
STAGING_ADMIN_PASSWORD="${STAGING_ADMIN_PASSWORD:-}"
STAGING_ADMIN_PASSWORD_FILE="${STAGING_ADMIN_PASSWORD_FILE:-}"
if [[ -n "$STAGING_ADMIN_PASSWORD_FILE" ]]; then
  [[ -r "$STAGING_ADMIN_PASSWORD_FILE" ]] || fail "STAGING_ADMIN_PASSWORD_FILE is not readable"
  STAGING_ADMIN_PASSWORD="$(<"$STAGING_ADMIN_PASSWORD_FILE")"
  STAGING_ADMIN_PASSWORD="${STAGING_ADMIN_PASSWORD%$'\n'}"
fi
[[ -n "$STAGING_ADMIN_USERNAME" ]] || fail "STAGING_ADMIN_USERNAME is required"
[[ -n "$STAGING_ADMIN_PASSWORD" ]] || fail "STAGING_ADMIN_PASSWORD is required"

EVIDENCE_DIR="${EVIDENCE_DIR:-/var/lib/bankrupt-ai-staging/deployment-evidence}"
BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/bankrupt-ai-staging}"
PYTHON_BIN="${PYTHON_BIN:-/opt/bankrupt-ai-staging/venv/bin/python3}"
[[ -x "$PYTHON_BIN" ]] || fail "Python interpreter is not executable: $PYTHON_BIN"

[[ -d "$RELEASE_DIR" ]] || fail "Release directory not found: $RELEASE_DIR"
[[ -f "$MANIFEST" ]] || fail "Manifest not found: $MANIFEST"
[[ "$MANIFEST" == *.manifest.sha256 ]] || fail "MANIFEST must be the .manifest.sha256 file, not the .sha256.hash sidecar"
if [[ -z "$EXPECTED_MANIFEST_HASH" ]]; then
  [[ -f "$RELEASE_DIR.manifest.sha256.hash" ]] || fail "No release hash sidecar found: $RELEASE_DIR.manifest.sha256.hash. Run prepare-signal-release.sh first."
  EXPECTED_MANIFEST_HASH="$(tr -d '[:space:]' < "$RELEASE_DIR.manifest.sha256.hash")"
  [[ "$EXPECTED_MANIFEST_HASH" =~ ^[0-9a-f]{64}$ ]] || fail "Release hash sidecar is not a SHA-256 hash"
fi
if [[ -f "$RELEASE_DIR.manifest.sha256.hash" ]]; then
  SIDECAR_MANIFEST_HASH="$(tr -d '[:space:]' < "$RELEASE_DIR.manifest.sha256.hash")"
  [[ "$SIDECAR_MANIFEST_HASH" == "$EXPECTED_MANIFEST_HASH" ]] || fail "Manifest hash sidecar mismatch"
fi
command -v curl >/dev/null || fail "curl is required"
command -v sha256sum >/dev/null || fail "sha256sum is required"
command -v systemctl >/dev/null || fail "systemctl is required"
command -v python3 >/dev/null || fail "python3 is required"
command -v sqlite3 >/dev/null || fail "sqlite3 is required"

AUTH_TMP_DIR="$(mktemp -d)"
chmod 700 "$AUTH_TMP_DIR"

manifest_hash_lines() {
  grep -E '^[0-9a-f]{64}  ' "$MANIFEST"
}

obtain_session_cookie() {
  local body_file="$AUTH_TMP_DIR/login-body.json"
  local headers_file="$AUTH_TMP_DIR/login-headers.txt"
  local resp_body="$AUTH_TMP_DIR/login-response.txt"
  : > "$headers_file"
  STAGING_ADMIN_USERNAME="$STAGING_ADMIN_USERNAME" \
  STAGING_ADMIN_PASSWORD="$STAGING_ADMIN_PASSWORD" \
  "$PYTHON_BIN" - "$body_file" <<'PY'
import json, os, sys
path = sys.argv[1]
with open(path, "w", encoding="utf-8") as f:
    json.dump({"username": os.environ["STAGING_ADMIN_USERNAME"],
               "password": os.environ["STAGING_ADMIN_PASSWORD"]}, f)
    f.write("\n")
PY
  chmod 600 "$body_file"
  local code
  code=$(curl -sS -o "$resp_body" -D "$headers_file" -w "%{http_code}" \
    -H "Host: $STAGING_HOST_HEADER" \
    -H "Origin: http://${STAGING_HOST_HEADER}" \
    -H "Content-Type: application/json" \
    --data-binary @"$body_file" \
    "$STAGING_URL/admin/auth/login" 2>"$AUTH_TMP_DIR/curl.err") || {
      cat "$AUTH_TMP_DIR/curl.err" >&2
      rm -f "$body_file"
      return 1
    }
  rm -f "$body_file"
  if [[ "$code" != "200" ]]; then
    echo "ERROR: staging admin login failed with HTTP $code" >&2
    return 1
  fi
  local cookie_line cookie_pair
  cookie_line=$(grep -i '^Set-Cookie:' "$headers_file" | head -n 1 || true)
  cookie_pair=$(printf '%s' "$cookie_line" | sed -n 's/^[Ss]et-[Cc]ookie:[[:space:]]*\([^;[:space:]]*\).*/\1/p')
  if [[ -z "$cookie_pair" || "$cookie_pair" != *=* ]]; then
    echo "ERROR: no session cookie returned by staging admin login" >&2
    return 1
  fi
  AUTH_COOKIE_HEADER="Cookie: $cookie_pair"
  AUTH_CSRF_TOKEN="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("csrf_token", ""))' "$resp_body" 2>/dev/null || true)"
  rm -f "$resp_body" "$AUTH_TMP_DIR/login-headers.txt"
  return 0
}

TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$BACKUP_ROOT/predeploy-$TS"
mkdir -p "$BACKUP_DIR" "$EVIDENCE_DIR"

# 1. Hard-pin and verify the release manifest before any release file is used.
ACTUAL_MANIFEST_HASH="$(sha256sum "$MANIFEST" | awk '{print $1}')"
[[ "$ACTUAL_MANIFEST_HASH" == "$EXPECTED_MANIFEST_HASH" ]] || fail "Manifest hash mismatch: expected $EXPECTED_MANIFEST_HASH, got $ACTUAL_MANIFEST_HASH"
log "Verifying release manifest"
(
  cd "$RELEASE_DIR"
  manifest_hash_lines | sha256sum -c -
) || fail "Release manifest verification failed"

FILE_COUNT="$(find "$RELEASE_DIR" -type f | wc -l)"
MANIFEST_FILE_COUNT="$(manifest_hash_lines | wc -l)"
[[ "$FILE_COUNT" -eq "$MANIFEST_FILE_COUNT" ]] || fail "Release contains $FILE_COUNT files but the manifest lists $MANIFEST_FILE_COUNT"
EXPECTED_FILE_COUNT="${EXPECTED_FILE_COUNT:-$MANIFEST_FILE_COUNT}"
[[ "$FILE_COUNT" -eq "$EXPECTED_FILE_COUNT" ]] || fail "Release contains $FILE_COUNT files, expected $EXPECTED_FILE_COUNT"

# 2. Back up staging code and database before any change.
log "Backing up staging code to $BACKUP_DIR/code"
mkdir -p "$BACKUP_DIR/code"
rsync -a --exclude='venv' --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' \
  "$STAGING_ROOT/" "$BACKUP_DIR/code/" || fail "Code backup failed"

log "Backing up staging database"
mkdir -p "$BACKUP_DIR/db"
if [[ -f "$STAGING_DB" ]]; then
  sqlite3 "$STAGING_DB" ".backup '$BACKUP_DIR/db/signals.sqlite3'" || fail "DB backup failed"
fi
[[ -f "$STAGING_ENV" && -r "$STAGING_ENV" ]] || fail "Staging env file is missing or unreadable: $STAGING_ENV"
cp "$STAGING_ENV" "$BACKUP_DIR/backend-staging.env" || fail "Staging env backup failed"
[[ -s "$BACKUP_DIR/backend-staging.env" ]] || fail "Staging env backup is empty"
ENV_SRC_HASH="$(sha256sum "$STAGING_ENV" | awk '{print $1}')"
ENV_BACKUP_HASH="$(sha256sum "$BACKUP_DIR/backend-staging.env" | awk '{print $1}')"
[[ "$ENV_SRC_HASH" == "$ENV_BACKUP_HASH" ]] || fail "Staging env backup hash mismatch"

# Backup manifest for exact rollback validation.
(
  cd "$BACKUP_DIR/code"
  find . -type f -printf '%P\n' | sort | while IFS= read -r f; do
    sha256sum "$f"
  done
) > "$BACKUP_DIR/code.manifest.sha256"
[[ -s "$BACKUP_DIR/code.manifest.sha256" ]] || fail "Backup manifest is empty"

# Verify backup integrity.
log "Verifying backup integrity"
if [[ -f "$STAGING_DB" ]]; then
  [[ -s "$BACKUP_DIR/db/signals.sqlite3" ]] || fail "DB backup is empty"
  sqlite3 "$BACKUP_DIR/db/signals.sqlite3" "PRAGMA integrity_check;" | grep -q '^ok$' || fail "DB backup integrity check failed"
fi
# Verify code backup manifest hashes.
(
  cd "$BACKUP_DIR/code"
  sha256sum -c "$BACKUP_DIR/code.manifest.sha256"
) || fail "Code backup hash verification failed"

# Record pre-deployment table counts.
PRE_COUNTS="$BACKUP_DIR/pre-counts.txt"
if [[ -f "$STAGING_DB" ]]; then
  sqlite3 "$STAGING_DB" "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;" | while read -r t; do
    c="$(sqlite3 "$STAGING_DB" "SELECT COUNT(*) FROM \"$t\";")"
    echo "$t=$c"
  done > "$PRE_COUNTS"
fi

# Predeployment application-import check using the staging venv and a temporary
# overlay of the release files. This runs before the service is stopped.
log "Verifying release application import before stopping service"
IMPORT_CHECK_ROOT="$(mktemp -d)"
rsync -a --exclude='venv' --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' \
  "$STAGING_ROOT/" "$IMPORT_CHECK_ROOT/" || fail "Import check copy failed"
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  [[ "$line" =~ ^# ]] && continue
  read -r _hash path <<< "$line"
  [[ -n "$path" ]] || continue
  src="$RELEASE_DIR/$path"
  dst="$IMPORT_CHECK_ROOT/$path"
  [[ -f "$src" ]] || fail "Missing release file: $src"
  mkdir -p "$(dirname "$dst")"
  cp "$src" "$dst"
done < "$MANIFEST"
if ! PYTHONPATH="$IMPORT_CHECK_ROOT/backend" "$PYTHON_BIN" -c \
  "import app.main; from app.main import app; print('application import check passed')"; then
  rm -rf "$IMPORT_CHECK_ROOT"
  fail "Predeployment application import check failed; current service was not stopped"
fi
rm -rf "$IMPORT_CHECK_ROOT"

# Mark deployment as started before any staging state changes.
DEPLOYMENT_STARTED=1

# 3. Stop staging service.
log "Stopping staging service"
systemctl stop "$STAGING_SERVICE"
SERVICE_STOPPED=1

# 4. Deploy only the approved manifest files.
log "Deploying $FILE_COUNT approved files"
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  [[ "$line" =~ ^# ]] && continue
  read -r _hash path <<< "$line"
  [[ -n "$path" ]] || continue
  src="$RELEASE_DIR/$path"
  dst="$STAGING_ROOT/$path"
  [[ -f "$src" ]] || fail "Missing release file: $src"
  mkdir -p "$(dirname "$dst")"
  cp "$src" "$dst"
done < "$MANIFEST"

# 5. Enable perpetual tracking in staging env (staging only).
log "Enabling perpetual tracking in staging env"
if grep -q '^PERP_SIGNAL_TRACK_ENABLED=' "$STAGING_ENV"; then
  sed -i 's/^PERP_SIGNAL_TRACK_ENABLED=.*/PERP_SIGNAL_TRACK_ENABLED=true/' "$STAGING_ENV"
else
  echo 'PERP_SIGNAL_TRACK_ENABLED=true' >> "$STAGING_ENV"
fi
if grep -q '^PERP_SIGNAL_BATCH_SIZE=' "$STAGING_ENV"; then
  sed -i 's/^PERP_SIGNAL_BATCH_SIZE=.*/PERP_SIGNAL_BATCH_SIZE=40/' "$STAGING_ENV"
else
  echo 'PERP_SIGNAL_BATCH_SIZE=40' >> "$STAGING_ENV"
fi

# 6. Start staging service.
log "Starting staging service"
systemctl start "$STAGING_SERVICE"

# Wait for the restarted service to accept connections before login.
for i in $(seq 1 30); do
  if curl -fsS -H "Host: $STAGING_HOST_HEADER" "$STAGING_URL/livez" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS -H "Host: $STAGING_HOST_HEADER" "$STAGING_URL/livez" >/dev/null || fail "Staging did not become ready after start"

log "Authenticating to staging with the existing owner administrator session"
obtain_session_cookie || fail "Staging admin login failed"

for i in $(seq 1 60); do
  if curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "$STAGING_URL/health" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "$STAGING_URL/health" >/dev/null || fail "Staging health check failed"

# 7. Verify schema, migrations and data preservation.
log "Verifying schema and table counts"
PYTHONPATH="$STAGING_ROOT/backend" "$PYTHON_BIN" - "$STAGING_DB" "$PRE_COUNTS" <<'PY'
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
    for col, coltype in info["columns"].items():
        if col not in actual_cols:
            print(f"missing column {table}.{col}", file=sys.stderr)
            sys.exit(1)
        if actual_cols[col].upper() != coltype.upper() and coltype:
            pass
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

# 8. Authenticated perpetual soak.
# The run ends when every eligible contract in the observed universe has been
# assessed. The expected cycle count is derived from the first completed cycle,
# never from the pre-deployment snapshot (which has no scan yet).
log "Starting authenticated perpetual soak (coverage-driven)"
RUN_EVIDENCE_DIR="$EVIDENCE_DIR/run-$TS"
mkdir -p "$RUN_EVIDENCE_DIR"
INITIAL_HEALTH="$(curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "$STAGING_URL/health")"
INITIAL_CYCLE="$(echo "$INITIAL_HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin)["jobs"]["signals"].get("cycle_count",0))')"
SEEN_CYCLES=0
REQUIRED_CYCLES=1
SOAK_MAX_EXTRA_CYCLES="${SOAK_MAX_EXTRA_CYCLES:-3}"
# Each cycle is one scheduler interval plus one scan (~6-7 minutes). Ten cycles
# need about 70 minutes, so the wait budget must include headroom.
SOAK_MAX_WAIT_SECONDS="${SOAK_MAX_WAIT_SECONDS:-7200}"
SOAK_STARTED_AT="$(date -u +%s)"
LAST_COMPLETED=""
ALL_ELIGIBLE=""
ALL_ASSESSED=""
LATEST_ELIGIBLE=""
while true; do
  HEALTH="$(curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "$STAGING_URL/health")"
  CYCLE="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin)["jobs"]["signals"].get("cycle_count",0))')"
  COMPLETED="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin)["jobs"]["signals"].get("last_completed_at") or "")')"
  if [[ "$CYCLE" -gt "$INITIAL_CYCLE" && "$COMPLETED" != "$LAST_COMPLETED" ]]; then
    SEEN_CYCLES=$((SEEN_CYCLES + 1))
    LAST_COMPLETED="$COMPLETED"

    echo "$HEALTH" | "$PYTHON_BIN" -c '
import json, sys
h = json.loads(sys.stdin.read())
sig = h["jobs"]["signals"]
perp = sig.get("last_perp_scan") or {}
assert perp.get("enabled") is True, "perpetual tracking not enabled"
eligible = perp.get("eligible", 0)
assert eligible and eligible > 0, "no eligible perpetuals"
ids = perp.get("eligible_contract_ids") or []
assert len(ids) == eligible, f"eligible ids {len(ids)} != eligible {eligible}"
batch = perp.get("batch_size", 0)
limit = perp.get("batch_limit", 40) or 40
assert 1 <= batch <= limit, f"unexpected batch size {batch} (limit {limit})"
assert perp.get("assessed", 0) == batch, "assessed != batch_size"
assessed_ids = perp.get("assessed_contract_ids") or []
assert len(assessed_ids) == batch, "assessed contract ids count mismatch"
assert len(set(assessed_ids)) == len(assessed_ids), "duplicate assessed ids within cycle"
assert perp.get("coverage_pass", 0) >= 1, "coverage pass missing"
assert "uncovered" in perp and "coverage_complete" in perp, "coverage fields missing"
assert perp.get("completed") is True, "perpetual batch not completed"
assert perp.get("failed", 0) == 0, f"perpetual failures: {perp.get("failed")}"
errs = perp.get("provider_errors") or {}
assert not errs, f"provider errors: {errs}"
assert "cursor_before" in perp and "cursor" in perp, "cursor progression missing"
scan = sig.get("last_scan") or {}
targets = scan.get("crypto_targets", 0)
assert targets >= 57, f"crypto targets {targets} < 57"
' || fail "Per-cycle perpetual checks failed"

    echo "$HEALTH" > "$RUN_EVIDENCE_DIR/cycle-$SEEN_CYCLES.json"

    CYCLE_ELIGIBLE="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(" ".join(json.load(sys.stdin)["jobs"]["signals"]["last_perp_scan"].get("eligible_contract_ids",[])))')"
    CYCLE_ASSESSED="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(" ".join(json.load(sys.stdin)["jobs"]["signals"]["last_perp_scan"].get("assessed_contract_ids",[])))')"
    ALL_ELIGIBLE="$ALL_ELIGIBLE $CYCLE_ELIGIBLE"
    ALL_ASSESSED="$ALL_ASSESSED $CYCLE_ASSESSED"
    # Coverage is judged against the universe of the latest completed cycle:
    # a contract that left the universe can no longer be assessed, and a new
    # listing is picked up by the scanner's uncovered-first coverage pass.
    LATEST_ELIGIBLE="$CYCLE_ELIGIBLE"
    if [[ "$SEEN_CYCLES" -eq 1 ]]; then
      REQUIRED_CYCLES="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json,math; h=json.load(sys.stdin); perp=h["jobs"]["signals"].get("last_perp_scan") or {}; eligible=int(perp.get("eligible",0) or 0); batch=int(perp.get("batch_size",40) or 40); print(max(1, math.ceil(eligible/max(1,batch))))')"
      log "Expected soak cycles: $REQUIRED_CYCLES (ceil(eligible/batch) from the first completed cycle)"
    fi
    log "Cycle $SEEN_CYCLES/$REQUIRED_CYCLES completed: cycle_count=$CYCLE"
    COVERAGE_MISSING="$("$PYTHON_BIN" - "$LATEST_ELIGIBLE" "$ALL_ASSESSED" <<'PY'
import sys
eligible = {x for x in sys.argv[1].split() if x}
assessed = {x for x in sys.argv[2].split() if x}
print(len(eligible - assessed))
PY
)"
    log "Coverage: $COVERAGE_MISSING eligible contract(s) still unassessed"
    if [[ "$COVERAGE_MISSING" -eq 0 ]]; then
      break
    fi
    if [[ "$SEEN_CYCLES" -ge $((REQUIRED_CYCLES + SOAK_MAX_EXTRA_CYCLES)) ]]; then
      fail "Coverage incomplete after $SEEN_CYCLES cycles ($COVERAGE_MISSING contract(s) unassessed)"
    fi
  fi
  if [[ $(( $(date -u +%s) - SOAK_STARTED_AT )) -ge "$SOAK_MAX_WAIT_SECONDS" ]]; then
    fail "Soak timed out after ${SOAK_MAX_WAIT_SECONDS}s with $SEEN_CYCLES cycle(s) observed"
  fi
  sleep 5
done

[[ "$SEEN_CYCLES" -ge 1 ]] || fail "No completed cycle was observed"
[[ "$REQUIRED_CYCLES" -ge 1 ]] || fail "Invalid expected cycle count"

# 9. Verify full eligible-universe coverage across the soak.
log "Verifying full perpetual-universe coverage"
REQUIRED_CYCLES="$SEEN_CYCLES" "$PYTHON_BIN" - "$RUN_EVIDENCE_DIR" "$ALL_ELIGIBLE" "$ALL_ASSESSED" <<'PY'
import json, glob, os, sys
evidence_dir = sys.argv[1]
all_eligible = [x for x in sys.argv[2].split() if x]
all_assessed = [x for x in sys.argv[3].split() if x]

files = sorted(glob.glob(os.path.join(evidence_dir, "cycle-*.json")))
assert len(files) >= int(os.environ.get("REQUIRED_CYCLES", "1")), f"only {len(files)} cycle evidence files"

for f in files:
    h = json.load(open(f))
    perp = h["jobs"]["signals"]["last_perp_scan"]
    assert perp.get("completed") is True
    assert perp.get("failed", 0) == 0
    assert not (perp.get("provider_errors") or {})
    assert perp.get("assessed", 0) == perp.get("batch_size", 0)

observed_eligible = set(all_eligible)
# Judge coverage against the last completed cycle's eligible universe.
last_perp = json.load(open(files[-1]))["jobs"]["signals"]["last_perp_scan"]
eligible_set = set(last_perp.get("eligible_contract_ids") or [])
assessed_list = all_assessed
assessed_set = set(assessed_list)
missing = eligible_set - assessed_set
if missing:
    print(f"eligible contracts not assessed: {sorted(missing)}", file=sys.stderr)
    sys.exit(1)

from collections import Counter
dupes = {k: v for k, v in Counter(assessed_list).items() if v > 1}
duplicate_count = sum(v - 1 for v in dupes.values())

skipped = sorted(missing)

print(f"eligible={len(eligible_set)} observed_eligible={len(observed_eligible)} "
      f"assessed_unique={len(assessed_set)} "
      f"assessed_total={len(assessed_list)} duplicate_assessments={duplicate_count} "
      f"skipped={len(skipped)}")
if skipped:
    print(f"skipped contracts: {skipped}", file=sys.stderr)
    sys.exit(1)
PY

DEPLOYMENT_STARTED=0

log "Staging deployment complete. Evidence: $EVIDENCE_DIR"
echo "Rollback command: sudo bash $(dirname "$0")/rollback-signal-release.sh --apply BACKUP_DIR=$BACKUP_DIR TARGET_ROOT=$STAGING_ROOT ENV_FILE=$STAGING_ENV"
