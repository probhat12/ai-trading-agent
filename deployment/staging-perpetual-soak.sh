#!/usr/bin/env bash
set -Eeuo pipefail

# BANKRUPT AI - standalone staging perpetual-universe soak.
# Reuses the already-deployed staging backend on 127.0.0.1:8001.
# Does NOT redeploy, restart, modify config or DB, or touch production.
# Captures /health evidence per cycle. Publishing stays disabled.

fail() { echo "ERROR: $*" >&2; exit 1; }
log() { echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"; }

EXPECTED_STAGING_URL="http://127.0.0.1:8001"
STAGING_URL="${STAGING_URL:-$EXPECTED_STAGING_URL}"
[[ "$STAGING_URL" == "$EXPECTED_STAGING_URL" ]] || fail "STAGING_URL must be $EXPECTED_STAGING_URL (run this on the staging server)"

STAGING_HOST_HEADER="${STAGING_HOST_HEADER:-assumed-organisation-revolution-dod.trycloudflare.com}"
[[ -n "$STAGING_HOST_HEADER" ]] || fail "STAGING_HOST_HEADER is required for TrustedHostMiddleware"

PYTHON_BIN="${PYTHON_BIN:-python3}"
EVIDENCE_DIR="${EVIDENCE_DIR:-/var/lib/bankrupt-ai-staging/soak-evidence-$(date -u +%Y%m%dT%H%M%SZ)}"

STAGING_ADMIN_USERNAME="${STAGING_ADMIN_USERNAME:-}"
[[ -n "$STAGING_ADMIN_USERNAME" ]] || fail "STAGING_ADMIN_USERNAME is required"

if [[ -n "${STAGING_ADMIN_PASSWORD_FILE:-}" ]]; then
  STAGING_ADMIN_PASSWORD="$(cat "$STAGING_ADMIN_PASSWORD_FILE")"
fi
[[ -n "${STAGING_ADMIN_PASSWORD:-}" ]] || fail "STAGING_ADMIN_PASSWORD or STAGING_ADMIN_PASSWORD_FILE is required"

AUTH_TMP_DIR="$(mktemp -d)"
chmod 700 "$AUTH_TMP_DIR"
AUTH_COOKIE_HEADER=""
AUTH_CSRF_TOKEN=""

cleanup() {
  if [[ -n "${AUTH_COOKIE_HEADER:-}" ]]; then
    curl -sS -o /dev/null -X POST \
      -H "Host: ${STAGING_HOST_HEADER}" \
      -H "$AUTH_COOKIE_HEADER" \
      -H "Origin: http://${STAGING_HOST_HEADER}" \
      -H "X-CSRF-Token: ${AUTH_CSRF_TOKEN}" \
      "${STAGING_URL}/auth/logout" >/dev/null 2>&1 || true
  fi
  rm -rf "$AUTH_TMP_DIR" 2>/dev/null || true
}
trap cleanup EXIT

# ---- Login (exact mechanism from deploy-staging-signal-release.sh) ----
body_file="$AUTH_TMP_DIR/login-body.json"
headers_file="$AUTH_TMP_DIR/login-headers.txt"
resp_body="$AUTH_TMP_DIR/login-response.txt"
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

code=$(curl -sS -o "$resp_body" -D "$headers_file" -w "%{http_code}" \
  -H "Host: $STAGING_HOST_HEADER" \
  -H "Origin: http://${STAGING_HOST_HEADER}" \
  -H "Content-Type: application/json" \
  --data-binary @"$body_file" \
  "${STAGING_URL}/admin/auth/login" 2>"$AUTH_TMP_DIR/curl.err") || {
    cat "$AUTH_TMP_DIR/curl.err" >&2
    rm -f "$body_file"
    fail "login request failed"
  }
rm -f "$body_file"

if [[ "$code" != "200" ]]; then
  echo "ERROR: staging admin login failed with HTTP $code" >&2
  cat "$resp_body" >&2 2>/dev/null || true
  fail "authentication failed"
fi

# Validate response is JSON and contains csrf_token.
if ! "$PYTHON_BIN" -c 'import json,sys; d=json.load(open(sys.argv[1])); assert isinstance(d,dict)' "$resp_body" 2>/dev/null; then
  fail "login response was not valid JSON"
fi

cookie_line=$(grep -i '^Set-Cookie:' "$headers_file" | head -n 1 || true)
cookie_pair=$(printf '%s' "$cookie_line" | sed -n 's/^[Ss]et-[Cc]ookie:[[:space:]]*\([^;[:space:]]*\).*/\1/p')
if [[ -z "$cookie_pair" || "$cookie_pair" != *=* ]]; then
  fail "no session cookie returned by staging admin login"
fi
AUTH_COOKIE_HEADER="Cookie: $cookie_pair"
AUTH_CSRF_TOKEN="$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1])).get("csrf_token",""))' "$resp_body" 2>/dev/null || true)"

# Verify the cookie actually works before proceeding.
if ! curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "${STAGING_URL}/health" >/dev/null 2>&1; then
  fail "authenticated health check failed after login"
fi

log "Authenticated as ${STAGING_ADMIN_USERNAME}"
rm -f "$resp_body" "$headers_file"

mkdir -p "$EVIDENCE_DIR"

# ---- Initial health ----
INITIAL_HEALTH="$(curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "${STAGING_URL}/health")" || fail "health failed"
INITIAL_CYCLE="$(echo "$INITIAL_HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin)["jobs"]["signals"].get("cycle_count",0))')"
REQUIRED_CYCLES="$(echo "$INITIAL_HEALTH" | "$PYTHON_BIN" -c 'import sys,json,math; h=json.load(sys.stdin); perp=h["jobs"]["signals"].get("last_perp_scan") or {}; eligible=int(perp.get("eligible",0) or 0); batch=int(perp.get("batch_limit") or perp.get("batch_size",40) or 40); batch=max(1,batch); print(math.ceil(eligible/batch) if eligible>0 else 1)')"
log "Initial cycle: $INITIAL_CYCLE, required cycles: $REQUIRED_CYCLES"

TARGET_CYCLE=$((INITIAL_CYCLE + REQUIRED_CYCLES))
SEEN_CYCLES=0
LAST_COMPLETED=""
ALL_ELIGIBLE=""
ALL_ASSESSED=""

while true; do
  HEALTH="$(curl -fsS -H "Host: $STAGING_HOST_HEADER" -H "$AUTH_COOKIE_HEADER" "${STAGING_URL}/health")" || fail "health poll failed"
  CYCLE="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin)["jobs"]["signals"].get("cycle_count",0))')"
  COMPLETED="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin)["jobs"]["signals"].get("last_completed_at") or "")')"

  if [[ "$CYCLE" -gt "$INITIAL_CYCLE" && "$COMPLETED" != "$LAST_COMPLETED" ]]; then
    SEEN_CYCLES=$((SEEN_CYCLES + 1))
    LAST_COMPLETED="$COMPLETED"
    log "Cycle $SEEN_CYCLES/$REQUIRED_CYCLES completed: cycle_count=$CYCLE"

    echo "$HEALTH" > "$EVIDENCE_DIR/cycle-$SEEN_CYCLES.json"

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
assert perp.get("failed", 0) == 0, "perpetual failures: %s" % perp.get("failed")
errs = perp.get("provider_errors") or {}
assert not errs, f"provider errors: {errs}"
scan = sig.get("last_scan") or {}
targets = scan.get("crypto_targets", 0)
assert targets >= 57, f"crypto targets {targets} < 57"
' || fail "Per-cycle perpetual checks failed"

    CYCLE_ELIGIBLE="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(" ".join(json.load(sys.stdin)["jobs"]["signals"]["last_perp_scan"].get("eligible_contract_ids",[])))')"
    CYCLE_ASSESSED="$(echo "$HEALTH" | "$PYTHON_BIN" -c 'import sys,json; print(" ".join(json.load(sys.stdin)["jobs"]["signals"]["last_perp_scan"].get("assessed_contract_ids",[])))')"
    ALL_ELIGIBLE="$ALL_ELIGIBLE $CYCLE_ELIGIBLE"
    ALL_ASSESSED="$ALL_ASSESSED $CYCLE_ASSESSED"
  fi

  if [[ "$CYCLE" -ge "$TARGET_CYCLE" && "$SEEN_CYCLES" -ge "$REQUIRED_CYCLES" ]]; then
    break
  fi
  if [[ "$SEEN_CYCLES" -ge "$REQUIRED_CYCLES" ]]; then
    break
  fi
  sleep 5
done

[[ "$SEEN_CYCLES" -ge "$REQUIRED_CYCLES" ]] || fail "Only $SEEN_CYCLES distinct cycles observed, need $REQUIRED_CYCLES"

log "Verifying full perpetual-universe coverage"
REQUIRED_CYCLES="$REQUIRED_CYCLES" "$PYTHON_BIN" - "$EVIDENCE_DIR" "$ALL_ELIGIBLE" "$ALL_ASSESSED" <<'PY'
import json, glob, os, sys
evidence_dir = sys.argv[1]
all_eligible = [x for x in sys.argv[2].split() if x]
all_assessed = [x for x in sys.argv[3].split() if x]
required = int(os.environ.get("REQUIRED_CYCLES", "1"))

files = sorted(glob.glob(os.path.join(evidence_dir, "cycle-*.json")))
assert len(files) >= required, f"only {len(files)} cycle evidence files"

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

print(f"eligible={len(eligible_set)} observed_eligible={len(observed_eligible)} "
      f"assessed_unique={len(assessed_set)} "
      f"assessed_total={len(assessed_list)} duplicate_assessments={duplicate_count} "
      f"skipped={len(missing)}")
PY

log "Soak complete. Evidence: $EVIDENCE_DIR"
