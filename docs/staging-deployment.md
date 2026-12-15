# BANKRUPT AI — temporary staging on Cloudflare Pages + Quick Tunnel

This document is a **preparation** record. Nothing here was deployed: no DNS
record was changed, no certificate was issued, no AWS resource was created and
no Cloudflare project was created. The waitlist project and `bankruptt.xyz` are
not touched by anything below.

This is a **temporary test setup**, not a launch deployment. Section 7 explains
the difference.

The host is Arogyam, running Ubuntu 26.04. The production backend listens on
`127.0.0.1:8000`. No Nginx is currently installed on Arogyam, so this
preparation does not install or configure Nginx.

## 1. Topology

```
browser ──HTTPS──> <project>.pages.dev        (Cloudflare Pages: static SPA)
                       └── /api/*  ──> Pages Function (same-origin proxy)
                                        └──HTTPS──> <random>.trycloudflare.com
                                                     (Cloudflare Quick Tunnel)
                                                     └── cloudflared on the host
                                                         └── 127.0.0.1:8001
                                                             uvicorn, 1 worker
```

- Production stays as documented in `docs/DEPLOYMENT.md`: `/opt/bankrupt-ai`,
  backend on `127.0.0.1:8000`. No Nginx is installed on Arogyam right now; the
  production backend and its data are not touched.
- Staging is a separate copy at `/opt/bankrupt-ai-staging`, port 8001, its own
  virtual environment at `/opt/bankrupt-ai-staging/venv`, its own environment
  file `/etc/bankrupt-ai/backend-staging.env` and its own data directory
  `/var/lib/bankrupt-ai-staging`.
- The Quick Tunnel is an **outbound** connection from cloudflared to
  Cloudflare. Nothing listens publicly on 8001.
- HTTPS is enforced in two places: the browser only sees `pages.dev`, and the
  Function answers 500 when `BACKEND_ORIGIN` is not `https:`, so a
  misconfiguration cannot downgrade the cookie hop to clear text.
- No nginx is required for this test. `deployment/staging/nginx-staging.conf`
  and `deployment/staging/fetch-cloudflare-ips.sh` remain in the repository for
  a later permanent deployment; they are not part of this path.

No production file, database, credential, environment file or data directory is
reused. No production file in the repository is edited.

## 2. Isolation rules

| Item | Production | Staging |
|---|---|---|
| Host OS | Ubuntu 26.04 (Arogyam) | same host, separate paths |
| Code | `/opt/bankrupt-ai` | `/opt/bankrupt-ai-staging` |
| Virtual environment | `/opt/bankrupt-ai/venv` | `/opt/bankrupt-ai-staging/venv` |
| Environment file | `/etc/bankrupt-ai/backend.env` | `/etc/bankrupt-ai/backend-staging.env` |
| Data directory | production data dir | `/var/lib/bankrupt-ai-staging` |
| Unix user/group | `bankrupt:bankrupt` | `bankrupt-staging:bankrupt-staging` |
| Port | 8000, loopback only (no nginx installed) | 8001, loopback only |
| systemd unit | `bankrupt-ai.service` | `bankrupt-ai-staging.service` |
| Public entry | production hostname | the Quick Tunnel hostname |

Rules that must stay true:

- The staging environment file has no line copied from the production file
  except variable names. No shared password, token or API key.
- Every database path in the staging file is under `/var/lib/bankrupt-ai-staging`.
- Staging runs as the dedicated system user and group `bankrupt-staging`.
  It never runs as the production user `bankrupt`.
- The staging environment file is owned by `root:root` with mode `600`.
  systemd reads it as root; the staging process has no direct read access.
- The staging unit sets `InaccessiblePaths=` for `/opt/bankrupt-ai`,
  `/var/lib/bankrupt-ai`, `/var/backups/bankrupt-ai` and `/etc/bankrupt-ai`,
  so production code, databases, backups and env files are hidden even if
  their OS permissions would allow reads. `ProtectHome=true` also hides home
  directories.
- `ReadWritePaths=/var/lib/bankrupt-ai-staging` in the unit is the only writable
  path; `ProtectSystem=strict` keeps the rest read-only.
- No `.env` file is copied. `app.main` would load one from the working directory
  or the repository root, so the unit sets `BANKRUPT_SKIP_LOCAL_ENV=1` and
  section 5 excludes `.env` from the copy.
- Port 8001 has no public inbound rule. Do not add one to the security group.

## 3. What the backend needs, and why

`APP_TRUSTED_HOSTS` and `APP_ALLOWED_ORIGINS` are both set explicitly. Neither
is weakened, and no wildcard is used.

### 3.1 Trusted host — pin the tunnel hostname

`TrustedHostMiddleware` checks the request `Host` header against
`APP_TRUSTED_HOSTS` and accepts exact hostnames only; the backend refuses to
start if any entry contains `*` (`backend/app/main.py`, `_trusted_hosts`).

A Worker cannot set `Host`. `fetch` in the Pages Function always sends the
hostname of `BACKEND_ORIGIN`. With a Quick Tunnel that hostname is the
generated tunnel host. cloudflared forwards that same Host to
`127.0.0.1:8001`. So the backend sees:

```
Host: <random>.trycloudflare.com
```

and the pinned setting must be:

```
APP_TRUSTED_HOSTS=<random>.trycloudflare.com
```

Pinning means: one exact hostname, copied from the tunnel output, with no
`*.trycloudflare.com` and no `https://` prefix. A wildcard would accept any
tunnel that anyone creates, so it is not allowed.

Three layers enforce the exact value: the backend rejects any `*` in
`APP_TRUSTED_HOSTS` at startup, the Pages Function accepts only one exact
lower-case `<name>.trycloudflare.com` HTTPS origin with no path, port or
credentials, and `deployment/staging/pin-tunnel-host.sh` validates the new
hostname before it writes `APP_TRUSTED_HOSTS` atomically. A mismatch fails
closed with 400 "Invalid host header" or a Function 500; it never falls back
to a wildcard.

### 3.2 Backend origin — the same hostname again

`BACKEND_ORIGIN` in `frontend/wrangler.toml` (and in the Pages project
variables) must be `https://<random>.trycloudflare.com` — the **same** hostname
as `APP_TRUSTED_HOSTS`. Two places, one value. If they disagree, either the
Function calls a host that does not exist or the backend answers 400
"Invalid host header". Set the Pages project variable after each tunnel
restart; the repository placeholder in `wrangler.toml` is a reference value,
not a runtime secret.

### 3.3 Origin / CSRF — allow the Pages origin

The backend builds its expected origin from the request scheme and the `Host`
header (`_request_origin` in `backend/app/auth_api.py`). Behind the tunnel that
is `https://<random>.trycloudflare.com`, but the browser sends
`Origin: https://<project>.pages.dev`.

So `APP_ALLOWED_ORIGINS` must contain the Pages origin exactly, with HTTPS:

```
APP_ALLOWED_ORIGINS=https://bankrupt-ai-staging.pages.dev
```

This is the supported allow-list check, not a bypass: the value must still be
an exact HTTPS origin with no path, no query and no wildcard, and the
`X-CSRF-Token` check is unchanged. `CORS_ALLOWED_ORIGINS` stays empty because
all browser calls are same-origin.

### 3.4 Client address and rate limits

The Function deletes every client-supplied forwarding header before it sets
its own values: `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Host`,
`X-Forwarded-Proto`, `X-Forwarded-Port`, `X-Forwarded-Prefix`, `X-Real-IP`,
`CF-Connecting-IP`, `CF-Connecting-IPv6` and `True-Client-IP`. It then sets
`X-Forwarded-For` and `X-Real-IP` from `CF-Connecting-IP` of the Pages request
(only when it is a valid IP token), and forces `X-Forwarded-Proto: https` and
`X-Forwarded-Host` from the Pages request. A client cannot forge these values.
The client address does not survive the second hop unchanged. This path
crosses **two** Cloudflare hops:

1. browser → Pages Function, where `CF-Connecting-IP` is the visitor address;
2. Pages Function → `trycloudflare.com`, a Worker subrequest to another
   Cloudflare zone. Cloudflare documents that such a subrequest reaches the
destination with `CF-Connecting-IP` set to the fixed Worker address
   `2a06:98c0:3600::103`, and that the destination proxy sets
   `X-Forwarded-For` from the address it sees, which is the Worker.

The expected effective client address at the backend is therefore the Cloudflare
Worker address, **not** the browser address. Two consequences:

- The login throttle and the per-address limiter key on one shared address.
  All testers share the 300 requests/minute budget and one throttle window.
  This is stricter, not weaker: no visitor can bypass the limit, and uvicorn
  takes the right-most untrusted `X-Forwarded-For` entry, so a value forged on
  the left cannot win.
- The address must not be used as a per-visitor identity on this path.

uvicorn still runs with `--proxy-headers --forwarded-allow-ips=127.0.0.1`, which
keeps the forwarded scheme at `https` (needed by the origin check and HSTS) and
accepts only a loopback peer, which is what cloudflared is. This behaviour is
expected, not measured: the tunnel path is not exercised by any test in this
repository. Verify it with the 429 check in section 6, and confirm the stored
address in the sign-in audit row.

### 3.5 Cookies

`AUTH_COOKIE_SECURE=true`, so the cookie is `__Host-signal_session` with
`Secure; HttpOnly; Path=/; SameSite=Strict`. `__Host-` needs Secure, `Path=/`
and no `Domain`, and all three hold. The browser sees only the Pages origin,
and the Function copies `Set-Cookie` back untouched.

## 4. Compatibility findings

| Concern | Result |
|---|---|
| Session cookie `__Host-signal_session` | **Works.** Same-origin Pages proxy; the cookie is stored on the Pages hostname. |
| CSRF `X-CSRF-Token` | **Works.** Token comes from `/auth/login` or `/auth/session`; header passes through the Function unchanged. |
| `Origin` check on POST/PATCH | **Needs config.** Pages origin in `APP_ALLOWED_ORIGINS` (section 3.3). |
| `TrustedHostMiddleware` | **Needs config.** Tunnel hostname in `APP_TRUSTED_HOSTS` (section 3.1). |
| CORS | **Not needed.** Leave `CORS_ALLOWED_ORIGINS` empty. |
| Forwarded client IP | **Shared address, by design of the two-hop path.** The browser address does not reach the backend; the rate limit keys on the Worker address (section 3.4). |
| Rate limiting | Unchanged: 300/min default, one worker, in-process counter. Keep it above zero. |
| Redirects | The Function uses `redirect: 'manual'` and copies status plus headers back, so an upstream redirect is never followed inside the proxy. |
| Request bodies | Forwarded as the original stream for every method except GET and HEAD. |
| Path handling | Only a leading `/api` is removed; `/api/users` reaches `/users` and `/apifoo` is untouched. |
| SPA deep links | `frontend/public/_redirects` adds the Pages fallback. Functions run before `_redirects`, so `/api/*` is never rewritten to `index.html`. |
| Stale framing headers | The Function drops hop-by-hop headers plus `content-encoding` and `content-length` from the response, because `fetch` already decoded the body. |

## 5. Steps on the instance (not run by this task)

These commands are for Arogyam later. They were not run by this task. Do not
create users, copy files or install the unit on AWS now.

1. Create the dedicated staging system user and group (run once on Arogyam):

   ```
   sudo groupadd --system bankrupt-staging
   sudo useradd --system --gid bankrupt-staging --no-create-home \
     --home-dir /nonexistent --shell /usr/sbin/nologin bankrupt-staging
   id bankrupt-staging
   ```

2. Copy the code to the staging path and build its own environment. The
   staging tree is owned by root and readable by the staging group; the data
   directory belongs to `bankrupt-staging` only:

   ```
   sudo install -d -o root -g root -m 755 /opt/bankrupt-ai-staging
   sudo rsync -a --exclude venv --exclude '.venv' --exclude data \
     --exclude '.env' --exclude '.env.*' --exclude '*.sqlite3' \
     --exclude '*.sqlite3-*' --exclude '*.sqlite3.*' --exclude '*.log' \
     --exclude '__pycache__' --exclude '.pytest_cache' --exclude 'node_modules' \
     --exclude 'backtest-artifacts' --exclude 'research-artifacts' \
     /opt/bankrupt-ai/ /opt/bankrupt-ai-staging/
   sudo python3 -m venv /opt/bankrupt-ai-staging/venv
   sudo /opt/bankrupt-ai-staging/venv/bin/pip install -r /opt/bankrupt-ai-staging/backend/requirements.txt
   sudo install -d -o bankrupt-staging -g bankrupt-staging -m 700 /var/lib/bankrupt-ai-staging
   sudo chown -R root:bankrupt-staging /opt/bankrupt-ai-staging
   sudo chmod -R g+rX,o-rwx /opt/bankrupt-ai-staging
   ```

   The copy must not include `backend/data`, any `*.sqlite3` file or any
   production `.env`. `app.main` reads `.env` from the working directory or the
   repository root and applies every key the process environment does not
   already define, so a copied `.env` would import production keys (provider
   keys, `WHALE_*` limits) into staging. The unit also sets
   `BANKRUPT_SKIP_LOCAL_ENV=1` as a second guard. Check that all of these are
   absent before the first start:

   ```
   sudo ls /opt/bankrupt-ai-staging/.env /opt/bankrupt-ai-staging/backend/.env
   sudo ls /opt/bankrupt-ai-staging/backend/data
   sudo find /opt/bankrupt-ai-staging -name '*.sqlite3'
   ```

   The copy must also include `docs/staging-deployment.md`, which the unit
   names in `Documentation=`.

3. Render `/etc/bankrupt-ai/backend-staging.env` from
   `deployment/staging/env.backend.staging.example`. Set
   `APP_ALLOWED_ORIGINS` to the Pages origin and `APP_TRUSTED_HOSTS` to the
   tunnel hostname. Then lock the file to root, so the staging process cannot
   read the environment file directly:

   ```
   sudo chown root:root /etc/bankrupt-ai/backend-staging.env
   sudo chmod 600 /etc/bankrupt-ai/backend-staging.env
   ```

4. Install the unit:

   ```
   sudo install -m 644 deployment/staging/bankrupt-ai-staging.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now bankrupt-ai-staging
   journalctl -u bankrupt-ai-staging -f
   ```

5. Start the tunnel as an unprivileged user on the host:

   ```
   cloudflared tunnel --url http://127.0.0.1:8001 --no-autoupdate
   ```

   cloudflared prints one `https://<random>.trycloudflare.com` hostname. Do not
   pass `--http-host-header`: the default already sends the tunnel hostname as
   `Host`, which is what section 3.1 pins.

6. Pin that hostname in both places from sections 3.1 and 3.2:

   ```
   sudo deployment/staging/pin-tunnel-host.sh https://<random>.trycloudflare.com
   ```

   The helper rejects a wildcard, scheme mistake, port or path. It also rejects
   the production env file, every path outside `/etc/bankrupt-ai`, relative or
   traversal paths and symlinks. It updates `APP_TRUSTED_HOSTS` in the exact
   staging env file `/etc/bankrupt-ai/backend-staging.env` atomically. Then set
   `BACKEND_ORIGIN=https://<random>.trycloudflare.com` in the Pages project and
   run `sudo systemctl restart bankrupt-ai-staging`.

7. Check from the instance: `curl -fsS http://127.0.0.1:8001/livez` (local) and
   `curl -fsS https://<random>.trycloudflare.com/livez` (through the tunnel).
   A host rejection here is the 400 "Invalid host header" from section 3.1.

8. Remove `AUTH_BOOTSTRAP_*` from the env file after the first sign-in and
   restart.

9. A restarted tunnel gets a **new** hostname. Repeat step 6 every time, and
   never add a wildcard to make restarts easier. If the tunnel stays up, the
   pinned hostname stays valid.

## 6. Checks in the browser

1. Open `https://<project>.pages.dev` and sign in with the bootstrap admin.
2. In the Network tab, `/api/auth/login` returns 200 with
   `Set-Cookie: __Host-signal_session=...; Secure; HttpOnly; Path=/; SameSite=Strict`.
3. A later `POST` or `PATCH` returns 200, not 403. That proves the origin
   allow-list and the CSRF token both work.
4. `GET /api/auth/session` returns the signed-in user.
5. Sign in with a wrong password until the 429 throttle fires. That proves the
   limiter is active. It does **not** prove that the browser address reached
   the backend: on this two-hop path the key is the Worker address (section
   3.4). Confirm the stored address in the sign-in audit row before drawing a
   conclusion about per-visitor limits.

## 7. This is not a launch deployment

| Temporary test | Permanent launch |
|---|---|
| Pages project on `<project>.pages.dev` | Application hostname on `bankruptt.xyz` |
| Quick Tunnel with a hostname that changes on restart | Fixed hostname with a valid certificate, or a named tunnel |
| cloudflared on the instance, outbound only | nginx on `:443` as in `deployment/nginx.conf` (not installed on Arogyam yet) |
| Repinning `APP_TRUSTED_HOSTS` and `BACKEND_ORIGIN` with the helper | Values are fixed once and covered by monitoring |
| Optional: `deployment/staging/nginx-staging.conf` | Required production nginx configuration at launch |

The Quick Tunnel needs no DNS record and no certificate, which is why it is
acceptable for a short test. It has no uptime guarantee and no stable name, so
it is not acceptable for launch. Production DNS, the waitlist and
`bankruptt.xyz` stay unchanged for now.

## 8. Files in this preparation

| File | Purpose |
|---|---|
| `frontend/functions/api/[[path]].ts` | Pages Function: strict HTTPS tunnel host validation, strips `/api`, forwards method, query, body, `Origin`, CSRF header, status and every `Set-Cookie`, drops all client forwarding headers, sets them from a valid `CF-Connecting-IP`. |
| `frontend/wrangler.toml` | Pages project `bankrupt-ai-staging`, `dist` output, pinned `BACKEND_ORIGIN`. |
| `frontend/public/_redirects` | SPA fallback for deep links on Pages. |
| `deployment/staging/env.backend.staging.example` | Staging environment template. Placeholders only, staging DB paths, scheduler and providers off. |
| `deployment/staging/bankrupt-ai-staging.service` | Second uvicorn on `127.0.0.1:8001`, one worker, own copy and env file, dedicated user `bankrupt-staging`, production paths hidden with `InaccessiblePaths=`. |
| `deployment/staging/nginx-staging.conf` | Not used by the tunnel path; kept for a later permanent deployment. |
| `deployment/staging/fetch-cloudflare-ips.sh` | Not used by the tunnel path; kept for a later permanent deployment. |
| `deployment/staging/pin-tunnel-host.sh` | Validates one exact Quick Tunnel hostname, accepts only the exact staging env file, rejects production and outside paths, and atomically updates `APP_TRUSTED_HOSTS`. |
| `backend/tests/test_staging_deployment_config.py` | Static checks for the unit, the env template, the Function and the tunnel pinning. |

No existing production file was edited.

## 9. What must be done in Cloudflare

1. Create a Pages project named `bankrupt-ai-staging` (Git or direct upload).
   Build command `npm run build`, output directory `dist`.
2. Confirm the Function is bundled (it lives in `frontend/functions/`).
3. Set the `BACKEND_ORIGIN` variable to `https://<random>.trycloudflare.com`.
   It is a public hostname, not a secret.
4. Add no other variables. Provider keys and passwords stay on the instance.
5. Note the exact Pages hostname and put it in `APP_ALLOWED_ORIGINS`.
6. Preview deployments get their own hostname, so a session cookie from one
   preview host is not sent to another. Use only the production Pages hostname
   for testing, or add the preview origin to the allow-list on purpose.

## 10. Local checks and remaining blockers

Backend tests (`tests/test_staging_deployment_config.py` plus the auth, rate
limit and scanner tests), `npm run typecheck`, `npm run build` and the proxy
checks were run on the development host on 2026-12-15:

| Check | Result |
|---|---|
| `pytest tests/test_staging_deployment_config.py` | 69 passed |
| `pytest tests/test_auth_security.py tests/test_audit_rate_limit.py` | 17 passed |
| `pytest tests/test_api_scanner.py` | 4 passed |
| `npm run typecheck` | pass (no output) |
| `npm run build` | pass; index 378.01 kB, React vendor 50.43 kB, chart chunk lazy; no > 500 kB warning |
| `npm run test` | 94 passed (13 files) |
| Function bundle parse (`esbuild`) | pass |
| Function proxy behaviour (9 local check groups) | pass: strict HTTPS/exact-host guard and placeholder rejection, `/api` strip, query, `Origin`, CSRF header, cookie, all client forwarding headers removed, valid `CF-Connecting-IP` only, method, body, status, every `Set-Cookie`, hop-by-hop and framing removal, 302 preserved, 502 on upstream failure |

The Function file is outside `frontend/tsconfig.json` (`include: ["src", "vite.config.ts"]`), so
`npm run typecheck` does **not** cover it, and the project has no Wrangler
package installed, so the Function is not type-checked or bundled locally. The
proxy checks above ran the compiled Function in Node with a mocked `fetch`;
they are not part of the repository test suite. The staging test file includes
checks for the dedicated `bankrupt-staging` user, `InaccessiblePaths=`, the
exact hostname helper (including production-path, outside-path and symlink
rejection), systemd and environment formatting, and staging path isolation.

Nothing was deployed or executed on AWS or Cloudflare, so these stay unverified:

- The Pages Function against a real tunnel (paths, bodies, cookies, redirects).
- The effective client address through the two Cloudflare hops (section 3.4).
  The shared-address behaviour is expected and documented, not measured.
- That the current tunnel hostname reaches uvicorn as `Host`. This is the
  documented cloudflared default, but nothing in this repository tests it.
- That the limiter keeps per-visitor granularity. It is not available on this
  path; the 300/minute budget and the login throttle are shared by all testers,
  which is acceptable for a short test with few people and is not acceptable
  for launch.

The Quick Tunnel hostname is still an operational step, not an automatic
lookup: it changes on every restart. Run `pin-tunnel-host.sh` to validate and
update `APP_TRUSTED_HOSTS`, set the same exact value as `BACKEND_ORIGIN` in the
Pages project, and restart the staging unit before the next test. Never add a
wildcard to avoid this step. The staging paths, helper and proxy were not run
against a real tunnel, and no staging service or Cloudflare project was
created on Arogyam.
