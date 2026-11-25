# Stage 7E — End-to-End Integration and Monitoring

## Architecture and data flow

The FastAPI application serves authenticated React views and uses SQLite repositories. `SIGNAL_DB_PATH` owns signal history, lifecycle state, and namespaced news tables. Authentication uses its separate `AUTH_DB_PATH` database. Market snapshots use a sidecar path (`MARKET_SNAPSHOT_DB_PATH`, defaulting beside the signal DB); whale wallets, events, cursors, health and leases use a separate `WHALE_DB_PATH` database.

Market data has two paths. The dashboard's market snapshot service resolves exact Binance Spot instruments, reads Binance ticker data, validates the provider timestamp, and writes its short-lived cache. This on-demand ticker snapshot is not an input to signal generation. The optional signal scheduler separately fetches completed Binance Spot crypto candles and Twelve Data forex candles, validates source, timestamps, freshness, gaps and OHLC consistency, then analyzes and persists a deduplicated signal. Signal explanations may include fresh, title-matched GDELT headlines and bounded active tracked-account whale context; those records do not change the technical decision or risk plan.

The news scheduler is opt-in and independent. It fetches free GDELT DOC results, validates/canonicalizes publisher URLs, preserves source and GDELT timestamps, classifies title text, deduplicates, and persists metadata without article bodies. The whale service is independently opt-in and polls public Hyperliquid/Lighter endpoints; Hyperliquid also has a public-trades WebSocket. Persisted cursors, events, positions, scheduler leases and provider status support restart recovery. No adapter writes to an exchange.

Frontend routes are `/`, `/signals`, `/signals/:signalId`, `/news`, `/analytics`, and `/whales`. APIs are protected by the shared Stage 7B5 session middleware, except login/session bootstrap and preflight. Admin-only mutations retain CSRF, origin, and role checks. The dashboard uses `/health` in addition to the provider-specific status endpoints.

## Monitoring

`GET /health` is authenticated and read-only. It checks local database connectivity and reports backend status separately from component state. It includes each database, signal scheduler task and in-process cycle timestamps/counters, last persisted signal generation, GDELT freshness/status, Hyperliquid and Lighter health, market candle status counts, and the last successful on-demand Binance snapshot cache update. It returns status/error types only; it does not expose paths, provider response bodies, credentials, or exception messages.

Signal scheduler cycle timestamps and counters are in-memory and restart at process start. The most recent stored signal timestamp is persistent. News and whale provider success timestamps and whale polling cursors are persisted. Snapshot health summarizes its on-demand cache; it is not a background polling job. Existing news/whale repositories retain the latest provider error type, not a lifetime error counter. `/health` is intentionally authenticated and is not an unauthenticated liveness probe; a local/manual check must first establish a session. Backend health does not mean every external provider is healthy.

## Jobs and recovery

- Signal generation is disabled unless `SIGNAL_SCHEDULER_ENABLED=true`. It starts with an immediate cycle, uses a SQLite lease, fetches current completed candles, and records skipped/failed instrument counts. Provider and notification errors are isolated and the loop retries on the next interval.
- News collection is disabled unless `NEWS_INTELLIGENCE_ENABLED=true`. It starts immediately, uses a fenced SQLite lease and bounded retries/backoff, and retains prior news on fetch failure.
- Whale polling is disabled unless `WHALE_INTELLIGENCE_ENABLED=true`. It starts immediately, uses a renewable fenced lease, persists exchange cursors only after complete provider results, and resumes on later cycles after recoverable errors. Hyperliquid stream status is reported separately from polling status.
- Market ticker snapshots are fetched on demand by dashboard requests; cache leases prevent duplicate concurrent refreshes and provider failures leave honest stale/unavailable results.
- The application lifespan stops services and awaits their tasks before closing shared clients. SQLite state survives restart when database paths point to persistent storage. Signal jobs re-check current market data after restart; duplicate triggering candles remain idempotent.

The lease prevents duplicate ownership for a shared database. Multiple backend instances still require correctly shared persistent files and compatible lease durations. For local Android testing, use one backend process and the Vite development proxy.

## Deployment configuration and operational limits

Keep `AUTH_DB_PATH`, `SIGNAL_DB_PATH`, `MARKET_SNAPSHOT_DB_PATH`, and `WHALE_DB_PATH` persistent and writable by the service account, with backups protected like credentials. Authentication and signal DB paths must be separate; the whale DB must be separate from both. `NEWS_DB` is not a separate path: news tables share the signal database. Protect the directory and backup files.

Production requires exact HTTPS `APP_ALLOWED_ORIGINS`, exact `APP_TRUSTED_HOSTS`, `APP_ENV=production`, secure cookies, and TLS at a trusted reverse proxy. Keep the backend private behind that proxy. Configure `AUTH_BOOTSTRAP_USERNAME` and `AUTH_BOOTSTRAP_PASSWORD` through a secret manager/environment injection; never put them in the frontend build or source control. Binance market data and GDELT need no credential. The existing Twelve Data forex adapter requires `TWELVEDATA_API_KEY`; its quota/free-tier availability is external and is not guaranteed. No paid source was added.

All providers are external dependencies with their own latency, coverage and rate limits. Automated tests use mocked provider responses. This stage does not prove continuous uptime or live connectivity. Monitor `/health` and provider-specific status while the service runs, and verify backups and restart behavior in the actual Android environment.

## Final Android local-server checklist

1. In Termux, install the documented Python and Node dependencies; use one backend process and the Vite dev server.
2. Set local-only development configuration before importing the app: `APP_ENV=development`, `AUTH_COOKIE_SECURE=false`, `SIGNAL_DB_PATH`, and `AUTH_DB_PATH` to writable persistent paths. Keep `AUTH_BOOTSTRAP_USERNAME` and `AUTH_BOOTSTRAP_PASSWORD` out of shell history where possible. Do not set a public host bind.
3. Start FastAPI on `127.0.0.1:8000` from `backend/`, then start Vite from `frontend/` on its configured loopback host. Open the local Vite URL in Android Chrome; `/api` should proxy to FastAPI.
4. Sign in, reload the page, confirm the session persists, sign out, and confirm protected pages return to login. Verify `/health` is protected before login and shows independent database/job/provider states after login.
5. Review Dashboard, Signals/detail, News, Analytics, and Whales pages at phone width. Check loading/empty/error states, stale tags, source links/timestamps, trade versus position labels, and that context remains distinct from technical reasons.
6. With schedulers disabled by default, confirm health reports them disabled. If opting in, use only public read-only integrations and a conservative interval; verify per-provider last-success/stale status and inspect server logs for exception types without credentials.
7. Stop FastAPI cleanly, restart it, sign in again, and verify stored signals/news/whale data and cursors remain available. A persistent auth DB should preserve users and sessions only while sessions remain valid.
8. Keep the service bound to loopback and do not expose it through port forwarding or a public tunnel during this local test.
