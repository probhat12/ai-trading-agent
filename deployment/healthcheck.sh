#!/usr/bin/env bash
# External uptime probe. Exit 0 only when the public liveness endpoint answers.
# Use with cron/CloudWatch/uptime monitor; it needs no credentials.
set -euo pipefail
BASE_URL="${BASE_URL:-https://app.example.com}"
BODY="$(curl -fsS --max-time 5 "$BASE_URL/livez")"
echo "$BODY"
python - "$BODY" <<'PY'
import json, sys
payload = json.loads(sys.argv[1])
if payload.get("status") != "ok":
    raise SystemExit("unexpected liveness payload")
PY
