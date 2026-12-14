#!/usr/bin/env bash
# Post-deploy smoke test against a running installation.
# Usage: BASE_URL=https://app.example.com ./smoke.sh
set -euo pipefail
BASE_URL="${BASE_URL:-https://app.example.com}"

echo "1/4 liveness"
curl -fsS --max-time 5 "$BASE_URL/livez" | grep -q '"status":"ok"'

echo "2/4 dashboard shell"
curl -fsS --max-time 10 "$BASE_URL/" | grep -qi 'BANKRUPT AI'

echo "3/4 PWA manifest"
curl -fsS --max-time 10 "$BASE_URL/manifest.webmanifest" | grep -q '"start_url"'

echo "4/4 unauthenticated API is denied"
code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$BASE_URL/api/signals/latest")"
test "$code" = "401"

echo "smoke test passed"
