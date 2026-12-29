#!/usr/bin/env bash
# Smoke tests for the independent production app on Cloudflare Pages.
# Usage:
#   bash smoke-production-app.sh [https://bankrupt-ai-app-prod.pages.dev]
# Optional approved admin login test (never print credentials):
#   PROD_ADMIN_USERNAME=... PROD_ADMIN_PASSWORD_FILE=/root/prod-admin.password \
#     bash smoke-production-app.sh [url]
# This script does not create accounts, change data or print secrets.
set -euo pipefail

BASE="${1:-https://bankrupt-ai-app-prod.pages.dev}"
BASE="${BASE%/}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
FAIL=0

check() {
  local name="$1"; shift
  if "$@"; then echo "PASS $name"; else echo "FAIL $name"; FAIL=1; fi
}

code_is() {
  local url="$1" expected="$2" extra="${3:-}"
  local code
  code="$(curl -sS -m 20 -o "$TMP/body" -w '%{http_code}' $extra "$url")"
  [[ "$code" == "$expected" ]]
}

app_html() { curl -fsS -m 20 "$BASE/" | grep -q 'BANKRUPT AI'; }
app_asset() {
  local src
  src="$(curl -fsS -m 20 "$BASE/" | grep -oE '/assets/main-[A-Za-z0-9_.-]+\.js' | head -n1)"
  [[ -n "$src" ]] && [[ "$(curl -sS -m 20 -o /dev/null -w '%{http_code}' "$BASE$src")" == "200" ]]
}
admin_html() {
  curl -fsSL -m 20 "$BASE/admin" | grep -q 'BANKRUPT AI · Administration'
}
admin_asset() {
  local src
  src="$(curl -fsSL -m 20 "$BASE/admin" | grep -oE '/assets/admin-[A-Za-z0-9_.-]+\.js' | head -n1)"
  [[ -n "$src" ]] && [[ "$(curl -sS -m 20 -o /dev/null -w '%{http_code}' "$BASE$src")" == "200" ]]
}
livez_ok() {
  curl -fsS -m 20 "$BASE/api/livez" | grep -q '"status":"ok"'
}
plans_ok() {
  curl -fsS -m 20 "$BASE/api/billing/plans" | grep -q '"sandbox":true'
}
admin_session_anon() {
  curl -fsS -m 20 "$BASE/api/admin/auth/session" | grep -q '"user":null'
}
unauth_guarded() {
  [[ "$(curl -sS -m 20 -o /dev/null -w '%{http_code}' "$BASE/api/health")" == "401" ]] &&
  [[ "$(curl -sS -m 20 -o /dev/null -w '%{http_code}' "$BASE/api/admin/dashboard")" == "401" ]]
}
check "app root HTML" app_html
check "app main asset" app_asset
check "admin /admin route" admin_html
check "admin JS asset" admin_asset
check "API livez" livez_ok
check "API billing plans sandbox" plans_ok
check "admin session anonymous" admin_session_anon
check "protected endpoints require auth" unauth_guarded

# Optional authenticated Owner smoke test. Never creates or changes accounts.
if [[ -n "${PROD_ADMIN_USERNAME:-}" ]]; then
  [[ -n "${PROD_ADMIN_PASSWORD_FILE:-}" && -f "${PROD_ADMIN_PASSWORD_FILE}" ]] || {
    echo "FAIL admin login inputs"; exit 1;
  }
  python3 - "$TMP/login.json" <<'PY'
import json, os, sys
with open(sys.argv[1], "w", encoding="utf-8") as f:
    json.dump({"username": os.environ["PROD_ADMIN_USERNAME"],
               "password": open(os.environ["PROD_ADMIN_PASSWORD_FILE"], encoding="utf-8").read()}, f)
PY
  chmod 600 "$TMP/login.json"
  code="$(curl -sS -m 20 -D "$TMP/headers" -o "$TMP/login.out" -w '%{http_code}' \
    -X POST -H "Origin: $BASE" -H 'Content-Type: application/json' \
    --data-binary @"$TMP/login.json" "$BASE/api/admin/auth/login")"
  rm -f "$TMP/login.json"
  cookie_ok=0
  grep -i '^set-cookie:' "$TMP/headers" | grep -qi 'Secure' &&
    grep -i '^set-cookie:' "$TMP/headers" | grep -qi 'HttpOnly' &&
    grep -i '^set-cookie:' "$TMP/headers" | grep -qi 'SameSite=Strict' &&
    cookie_ok=1
  if [[ "$code" == "200" && "$cookie_ok" == "1" ]]; then
    echo "PASS admin login and cookie flags"
  else
    echo "FAIL admin login and cookie flags (http $code)"; FAIL=1
  fi
  if [[ "$code" == "200" ]]; then
    cookie="$(grep -i '^set-cookie:' "$TMP/headers" | head -n1 | sed -n 's/^[Ss]et-[Cc]ookie:[[:space:]]*\([^;]*\).*/\1/p')"
    csrf="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("csrf_token",""))' "$TMP/login.out")"
    [[ -n "$cookie" && -n "$csrf" ]] && CMSG="PASS" || CMSG="FAIL"
    session_ok=0; dash_ok=0; users_ok=0
    curl -fsS -m 20 -H "Cookie: $cookie" "$BASE/api/admin/auth/session" | grep -q '"role":"admin"' && session_ok=1
    curl -fsS -m 20 -H "Cookie: $cookie" "$BASE/api/admin/dashboard" >/dev/null && dash_ok=1
    curl -fsS -m 20 -H "Cookie: $cookie" "$BASE/api/admin/users" >/dev/null && users_ok=1
    [[ "$session_ok" == 1 ]] && echo "PASS admin session" || { echo "FAIL admin session"; FAIL=1; }
    [[ "$dash_ok" == 1 ]] && echo "PASS admin dashboard" || { echo "FAIL admin dashboard"; FAIL=1; }
    [[ "$users_ok" == 1 ]] && echo "PASS admin users" || { echo "FAIL admin users"; FAIL=1; }
    out_code="$(curl -sS -m 20 -o /dev/null -w '%{http_code}' -X POST \
      -H "Cookie: $cookie" -H "Origin: $BASE" -H "X-CSRF-Token: $csrf" \
      "$BASE/api/auth/logout")"
    [[ "$out_code" == "200" ]] && echo "PASS admin logout" || { echo "FAIL admin logout"; FAIL=1; }
    unset cookie csrf
  fi
fi

exit "$FAIL"
