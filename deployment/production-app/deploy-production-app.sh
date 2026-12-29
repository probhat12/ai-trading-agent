#!/usr/bin/env bash
# Deploy the verified frontend build to the independent production Pages project.
# Does not touch bankruptt.xyz, the waitlist project, production env or databases.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
APP_DIR="$ROOT/frontend"
PROD_DIR="$ROOT/deployment/production-app"
PROJECT="bankrupt-ai-app-prod"

[[ -f "$APP_DIR/dist/index.html" ]] || { echo "Missing frontend/dist build" >&2; exit 1; }
[[ -f "$APP_DIR/dist/admin.html" ]] || { echo "Missing admin.html in build" >&2; exit 1; }
[[ -f "$PROD_DIR/functions/api/[[path]].ts" ]] || { echo "Missing production proxy" >&2; exit 1; }

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
cp -R "$APP_DIR/dist/." "$STAGE/"
cp -R "$PROD_DIR/functions" "$STAGE/functions"
cp "$PROD_DIR/wrangler.toml" "$STAGE/wrangler.toml"
chmod -R u+rwX "$STAGE"

cd "$STAGE"
npx --yes wrangler pages deploy . \
  --project-name "$PROJECT" \
  --branch main \
  --commit-dirty true
