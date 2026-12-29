# BANKRUPT AI — production app on independent Cloudflare Pages

Player: browser → `https://bankrupt-ai-app-prod.pages.dev` (Pages static app)
→ Pages Function `/api/*` same-origin proxy → pinned HTTPS tunnel → private
backend `127.0.0.1:8000` on the production host.

No DNS change, no waitlist change, no production env change and no production
restart have been made yet.

## 1. Build verification
- `frontend/dist` has no Firebase references or `/auth/firebase/*` calls.
- `_redirects` maps `/admin` and `/admin/*` to `/admin.html`.
- Admin bundle hash matches the verified staging admin bundle.
- Frontend: 159 tests passed, typecheck passed, build passed.
- Backend admin tests: 13 passed.

## 2. Pages project
- Project: `bankrupt-ai-app-prod` (created, independent).
- Hostname: `https://bankrupt-ai-app-prod.pages.dev`.
- Existing `bankruptai-waitlist` and `bankruptt.xyz` are untouched.

## 3. Tunnel choice
Prefer a **stable named Cloudflare Tunnel**:
- Hostname `api.bankruptt.xyz` is already in production `APP_TRUSTED_HOSTS`.
- Needs one DNS record `api.bankruptt.xyz → <tunnel-id>.cfargotunnel.com`
  and a tunnel token/credentials file. This is a DNS change and needs approval.
- Restarting cloudflared does not change the hostname, so no backend env
  change or restart is needed on tunnel restart.
- No host port is opened; cloudflared connects outbound.

Quick Tunnel fallback (only if DNS cannot wait):
- No DNS change, but hostname changes on every cloudflared restart.
- Every change needs `APP_TRUSTED_HOSTS`, `BACKEND_ORIGIN` and a backend
  restart. This is not recommended for production.
- Do not use a wildcard hostname.

## 4. Exact production environment changes (approval required)
Backup before edit:
`sudo cp -a /etc/bankrupt-ai/backend.env /root/backend.env.pre-app-<TS>`

Required for Pages origin and sandbox checkout:
- `APP_ALLOWED_ORIGINS=https://bankruptt.xyz,https://www.bankruptt.xyz,https://bankrupt-ai-app-prod.pages.dev`
- `BILLING_DB_PATH=/var/lib/bankrupt-ai/signals.sqlite3.billing.sqlite3`
  (preserve the existing billing database; do not point at a new empty path)
- `BILLING_PROVIDER_MODE=sandbox`
- `BILLING_EMAIL_MODE=outbox` (or `smtp` with the SMTP names below)
- `BILLING_PUBLIC_URL=https://bankrupt-ai-app-prod.pages.dev`
- `BILLING_WEBHOOK_SECRET=<new long random secret; set directly in env file>`
- If `BILLING_EMAIL_MODE=smtp`: `BILLING_EMAIL_FROM`, `BILLING_SMTP_HOST`,
  `BILLING_SMTP_PORT`, and optional `BILLING_SMTP_USERNAME`,
  `BILLING_SMTP_PASSWORD`.

No change needed for named tunnel:
- `APP_TRUSTED_HOSTS` already contains `api.bankruptt.xyz`.
- `AUTH_COOKIE_SECURE=true` already set.
- Keep `SIGNAL_SCHEDULER_ENABLED=false`; do not add `PERP_SIGNAL_*` flags.
- Keep `CORS_ALLOWED_ORIGINS` as-is; same-origin proxy needs no browser CORS.

Only if Quick Tunnel is approved instead:
- Append the exact `<name>.trycloudflare.com` hostname to `APP_TRUSTED_HOSTS`.

Restart after env edit:
`sudo systemctl restart bankrupt-ai`
Then verify: `curl -H 'Host: bankruptt.xyz' http://127.0.0.1:8000/livez`.

Rollback:
1. `sudo cp -a /root/backend.env.pre-app-<TS> /etc/bankrupt-ai/backend.env`
2. `sudo systemctl restart bankrupt-ai`
3. Verify livez and `sudo journalctl -u bankrupt-ai --since '5 min ago' -p err`.
4. Pages project rollback: redeploy previous deployment from Cloudflare Pages
   dashboard, or leave the independent project unused. Waitlist is unaffected.
5. Tunnel rollback: stop/disable the cloudflared unit and remove the tunnel DNS
   record if it was added.

## 5. Security behavior to verify
- `TrustedHostMiddleware` accepts only exact `APP_TRUSTED_HOSTS` entries.
- `Origin` checks use `CORS_ALLOWED_ORIGINS ∪ APP_ALLOWED_ORIGINS`; the Pages
  origin must be in `APP_ALLOWED_ORIGINS`.
- Session cookie is `__Host-signal_session`: `Secure`, `HttpOnly`, `Path=/`,
  `SameSite=Strict`, no `Domain`. The Pages proxy preserves `Set-Cookie`.
- Writes need valid `Origin` and `X-CSRF-Token`.
- Proxy strips client-supplied forwarding headers and sets only validated
  client IP headers.
- No backend secrets, tunnel tokens or billing secrets go into Pages variables
  or the browser bundle.

## 6. Deployment commands (after approval for backend origin)
`bash deployment/production-app/deploy-production-app.sh`
Then smoke test:
`bash deployment/production-app/smoke-production-app.sh https://bankrupt-ai-app-prod.pages.dev`
Optional approved Owner login check:
`PROD_ADMIN_USERNAME=<name> PROD_ADMIN_PASSWORD_FILE=<root-only-file> bash deployment/production-app/smoke-production-app.sh`
Do not create duplicate admin accounts. Production currently has 2 active
Owner accounts; smoke tests do not change them.

## 7. Final bankruptt.xyz cutover (separate approval)
1. Confirm app works on `bankrupt-ai-app-prod.pages.dev`.
2. Add `bankruptt.xyz` / `www.bankruptt.xyz` custom domain to the new Pages
   project, or proxy through Cloudflare, only after waitlist export/redirect
   plan is approved.
3. Do not delete waitlist project or registrations.
4. Add `https://bankruptt.xyz` is already in allowed origins; keep pages.dev
   allowed during transition.
5. Verify registration, login, admin, signals read-only, and waitlist redirect.
