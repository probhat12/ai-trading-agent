# Stage 4 signal management

## Storage model

`SIGNAL_DB_PATH` points to a SQLite database (default `data/signals.sqlite3` relative to the backend working directory). Python's standard `sqlite3` module is used; there is no added database service or paid dependency. WAL mode and a busy timeout support concurrent local API operations.

- `signals`: one UUID-keyed immutable row per decision, with canonical/provider instrument identity, symbol, market type, provider map, timeframes, candle times/ages, indicator JSON, reasons, original plan, generation/creation/expiry times. SQL triggers reject updates and deletes.
- `signal_lifecycle`: current state only, separate from the immutable original.
- `signal_events`: append-only creation, target, stop, invalidation and expiry events. Unique `(signal_id, dedupe_key)` prevents duplicate transitions.
- `notification_outbox`: one notification per unique event key, delivery attempts/status, no secret credentials.
- `notification_settings`: persisted enable flags. Telegram credentials remain environment-only.
- `market_status`: most recent provider/source/symbol/timeframe availability and source timestamps.

Lifecycle status values are `active`, `target_reached`, `stopped_out`, `invalidated`, and `expired`. Completed 15m candles must match the signal's symbol, market type and exact 15m provider, be closed, correctly aligned, recently received, and part of a complete history window. The service requests up to 1,000 recent candles, verifies latest freshness and gaps, and replays only candles opened after signal creation. Crypto gaps block evaluation. Forex permits a bounded weekend closure consistent with Stage 3. If the provider history no longer covers the signal lifetime, outcome updates stop and market status is unavailable. Expiration is recorded even if market data is unavailable.

For a LONG candle, stop is touched when `low <= stop_loss` and target 1 when `high >= target1`; for SHORT the comparisons reverse. If both occur in one completed interval, stop wins. First target or stop is terminal for lifecycle status; target 2 stays in the original immutable plan. Invalidation is an explicit reason recorded through the API and an append-only event. Expiration is committed only after a complete, fresh provider-history evaluation rules out an earlier target or stop; stale/incomplete data cannot force an expired outcome.

## Telegram

Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` only in the backend environment/secrets store. `TELEGRAM_NOTIFICATIONS_ENABLED=true` sets the initial setting when the database is first created; the API controls the persisted setting afterward. WAIT is excluded unless `wait_enabled=true`. Signal creation and lifecycle events commit before any Telegram request. Outbox rows survive failures/restarts. Pending messages wait when credentials are missing. Disabling notifications marks unsent messages suppressed so they do not unexpectedly send if notifications are later re-enabled. Rows left in `sending` after a process restart become `unknown` and are not automatically retried because Telegram Bot API sends do not provide a caller-controlled idempotency key; this avoids duplicate sends when delivery succeeded but its response was lost. Failed and unknown delivery never rolls back or deletes signal records.

The daily summary endpoint creates a single UTC-date-keyed notification. Scheduling is deployment-controlled; no polling or notification scheduler is started implicitly.

## API and security

See the Stage 4 API table in the root README. `POST /signals` accepts the normalized signal model; `signal_create_from_analysis()` converts the existing Stage 3 result without changing indicators or strategy rules. `/signals/{id}/evaluate` fetches candles from the exact source recorded in the signal. It has no provider failover. API authentication/tenancy is not yet present, so keep the server local or put it behind an authenticated gateway before network exposure. There is no delete route for signals or events.

## Tests

Offline tests cover SQLite restart persistence, immutable rows, WAIT storage, filters, lifecycle transitions, same-candle stop precedence, duplicate event handling, expiry/invalidation, provider/source checks, stale/gapped candle rejection, market status freshness, Telegram formatting/outbox dedupe/failure recovery, and API responses. No Telegram network request is required by the test suite.
