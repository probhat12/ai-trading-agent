# Stage 7C — Multi-Exchange Whale Intelligence

Stage 7C is a separate, opt-in, read-only market intelligence service. It does not connect to trading accounts, request private credentials, sign transactions, place orders, or alter signal generation. It stores its events and wallet list in a separate SQLite database.

## Verified data coverage

| Exchange | Executed trades | Positions and changes | Liquidations | Coverage limits |
|---|---|---|---|---|
| Hyperliquid | Continuous public `trades` WebSocket subscriptions for the configured coin list; buyer/seller addresses are supplied in public trade messages. Tracked-user fills are also polled. | `clearinghouseState` snapshots for tracked addresses only. Increases, reductions, sign flips, and closes are derived only by comparing successful snapshots. | Explicit `liquidation` data from tracked-user fills. | Public trade feed is limited to configured coins. Position ranking is only among tracked wallets; no global account positions endpoint is used. The public stream reconnects with backoff and exposes its connection status. |
| Lighter | Public `trades` REST endpoint, paginated by cursor for configured market IDs. Each execution is stored once (bid side) rather than for both account sides. | Public account response positions for tracked account indexes only. Snapshot comparisons produce changes. | Not available in this credential-free adapter. A live request to `/api/v1/liquidations?account_index=…&limit=…` returned HTTP 400 with an error requiring a non-empty authorization query parameter or Authorization header. | Position ranking covers tracked accounts only. Liquidations are not collected. If the saved trade cursor is not reached within six pages, the cycle is marked incomplete and the cursor is not advanced. |

No additional perpetual DEX is included because this implementation has not verified another exchange’s public trade and position data as sufficiently reliable for the required wallet-level attribution.

Official interface references reviewed:

- [Hyperliquid Info endpoint](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/info-endpoint) describes `userFillsByTime` and `clearinghouseState`.
- [Hyperliquid WebSocket subscriptions](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/websocket/subscriptions) documents public `trades` subscriptions and user fill channels.
- [Lighter Order API](https://github.com/elliottech/lighter-python/blob/main/docs/OrderApi.md) documents public `recentTrades`, paginated `trades`, `orderBookDetails`, and the relevant account-scoped endpoints.
- [Lighter Trade schema](https://github.com/elliottech/lighter-python/blob/main/docs/Trade.md) includes executed size, price, account IDs, trade ID, timestamp, and position-before fields.
- [Lighter Account API](https://github.com/elliottech/lighter-python/blob/main/docs/AccountApi.md) and [AccountPosition schema](https://github.com/elliottech/lighter-python/blob/main/docs/AccountPosition.md) document public account positions. The same API's liquidation method documents an `authorization` parameter; direct credential-free probing of the live mainnet endpoint returned HTTP 400 requiring authorization. Although the generated docs list no authorization scheme, this runtime behavior means Stage 7C does not query or claim Lighter liquidation data. See the [Liquidation schema](https://github.com/elliottech/lighter-python/blob/main/docs/Liquidation.md) for documented response fields.

## Stage 7C1 live read-only verification

On 2026-11-25 UTC, direct live probes succeeded for Hyperliquid `POST /info` (`meta`, HTTP 200), the public WebSocket BTC `trades` subscription (subscription acknowledgement and 194 normalized counterparty events received in a 20-second sample), `userFillsByTime` (one fill for a wallet observed in the public stream), and `clearinghouseState` (two non-zero positions for that tracked wallet). The returned sample mapped BTC, buy side, executed size, price, notional, exchange timestamp, fill hash/trade ID, and a verified long position.

Lighter `orderBookDetails` (market 0), cursor-paginated `trades`, and `account?by=index` all returned HTTP 200. A live adapter poll normalized 100 executions into 200 account-side trade events and parsed one verified short ETH position from a public account response. A direct Lighter liquidation request returned HTTP 400 because the endpoint required a non-empty authorization query parameter or Authorization header; no credential was configured or supplied, so no Lighter liquidation event was fabricated or collected. These were read-only live smoke checks, not a continuing availability guarantee. The repository tests remain mocked and are reported separately from these live observations.

## Data interpretation

Normalized events keep `trade`, `liquidation`, `position_increase`, and `position_reduction` distinct. Trade size is execution size; it is never used as a proxy for current position size. Lighter trade sides and Hyperliquid buyer/seller roles describe the executed trade, not the position direction. Position sizes come from exchange-reported account snapshots. A long-to-short sign flip is recorded as a close and a new opposite-side position increase. A disappeared position is called closed only when a complete snapshot was received for that wallet.

Wallet tracking history begins when the collector first observes an account; this is not a complete historical backfill. Hyperliquid fills initially query a short recent overlap, and Lighter’s initial global trade seed is bounded to the latest public page per configured market; that page establishes the cursor and older trades are omitted. If a later cursor is not reached within the bounded catch-up window, the market is reported incomplete and the saved cursor is not advanced. Hyperliquid liquidation markers are taken from tracked-user fill responses. Lighter liquidation records are unavailable without endpoint authorization and are not collected. Wallet labels are user-provided annotations. They do not verify identity, intent, or insider status. Event records include source and exchange identifiers where available. Repeated activity counts are calculated from stored wallet, exchange, instrument, and event-kind history. API errors expose only error type, not provider response bodies.

## Configuration

Collection is disabled by default. Set these environment variables to opt in:

- `WHALE_INTELLIGENCE_ENABLED=true`
- `WHALE_DB_PATH=data/whales.sqlite3` (must be a persistent path separate from `AUTH_DB_PATH` and `SIGNAL_DB_PATH`)
- `WHALE_REFRESH_INTERVAL_SECONDS=180` (60–3600)
- `WHALE_MIN_TRADE_USD=25000` (storage floor: public trades below this are folded into hourly summaries instead of stored as rows; must not exceed `WHALE_LARGE_TRADE_USD`)
- `WHALE_LARGE_TRADE_USD=250000` (alert threshold)
- `WHALE_LARGE_POSITION_USD=1000000`
- `WHALE_MAX_DB_MB=2048` (monitoring cap; crossing it logs a warning, it never deletes)
- `WHALE_AUTO_PRUNE=false` (when true, the hourly maintenance pass may archive-and-delete rows past retention; default is never delete automatically)
- `WHALE_HYPERLIQUID_COINS=BTC,ETH,SOL,HYPE,XRP,DOGE`
- `WHALE_LIGHTER_MARKET_IDS=0,1`
- `WHALE_LIGHTER_ENABLED=true` (set `false` to pause Lighter polling while keeping its saved cursor and history)
- `WHALE_RETENTION_DAYS=180`
- `WHALE_ARCHIVE_DIR=<WHALE_DB_PATH directory>/whale-archive`
- `WHALE_MAX_TRACKED_WALLETS=100`

These use public exchange endpoints only; no exchange secrets are supported. The SQLite directory and database should be writable only by the service account and included in protected, tested backups. Rows past `WHALE_RETENTION_DAYS` are candidate cleanup only; nothing is deleted unless an operator runs the maintenance CLI with `--confirm` or sets `WHALE_AUTO_PRUNE=true`. Every delete path first takes a verified snapshot and a verified gzip archive. Tracked wallet rows remain until manually paused; pausing does not delete historical events.

## Selective storage and retention

Ingestion is selective instead of exhaustive:

- Public trades below `WHALE_MIN_TRADE_USD` are not stored as events. They are aggregated into `whale_trade_summaries` as hourly per-exchange, per-instrument buckets holding trade count, total notional, and the largest notional in that hour. No wallet address is kept for those trades.
- Each stored public trade is one observation of the aggressor side (Hyperliquid taker) or the bid side (Lighter); the passive counterparty address is discarded. Tracked-wallet fills and verified position changes are unaffected.
- Liquidation and verified position-change events are never dropped by the trade floor.
- Event rows are indexed on time, exchange/kind and wallet, so retained history stays queryable.

Operator commands run from `backend/`:

```
python -m app.whales.maintenance status      # footprint, row counts, dry-run cleanup plan
python -m app.whales.maintenance summaries   # preserved hourly aggregates
python -m app.whales.maintenance backup      # verified snapshot plus SHA-256 manifest
python -m app.whales.maintenance prune       # prints the plan only
python -m app.whales.maintenance prune --confirm  # backup, verified archive, then delete
```

`backup` writes a consistent copy through the SQLite backup API, checks `PRAGMA integrity_check`, records the page count and SHA-256, and reports `verified: false` on any failure. `prune` refuses to delete when that snapshot is not verified or when the read-back archive does not match the row count exactly. The archive directory is the same disk as the database unless `WHALE_ARCHIVE_DIR` points elsewhere, so keep it in the protected backup set.

## API and access

All routes are behind the Stage 7B5 authenticated session middleware:

- `GET /whales/health` — now also reports `min_trade_usd`, `auto_prune` and a `storage` block; existing fields are unchanged
- `GET /whales/events` — supports exchange, event kind, wallet, instrument, alert, time and pagination filters
- `GET /whales/positions` — verified current snapshots for tracked wallets only
- `GET /whales/storage` — read-only footprint, retention settings and dry-run cleanup plan; never deletes
- `GET /whales/summaries` — hourly aggregates of trades below the storage floor; no addresses
- `GET /whales/wallets`
- `POST /whales/wallets` — admin only, with existing origin and CSRF validation
- `PATCH /whales/wallets/{wallet_id}` — admin only, with existing origin and CSRF validation

The dashboard lives at `/whales`. Collection health includes last successful update times and the Hyperliquid public WebSocket’s status. Read endpoints require a valid user session; mutation paths remain subject to the shared role, CSRF, and origin controls.

## Operational limitations

## Local storage retention and archival

Public Hyperliquid trades are stored once per counterparty (two rows per execution), so a busy day is several gigabytes. Retention is configurable with `WHALE_RETENTION_DAYS` (default 180). The collector checks once per hour; rows older than the retention window are written to a gzip JSONL archive in `WHALE_ARCHIVE_DIR` and only then deleted. Deletion never happens unless the archive was re-read line-for-line with valid JSON and the row count matches the rows selected. Recent events, positions, tracked wallets and cursors are untouched, so the dashboard keeps its current window. `PRAGMA wal_checkpoint(TRUNCATE)` is issued after a successful prune; the SQLite file does not shrink immediately to the retained size, but stops growing once steady state is reached. Archive files are not rotated automatically; move or remove them only after confirming your own backup policy.

## Pausing Lighter and resuming catch-up

`WHALE_LIGHTER_ENABLED=false` stops Lighter polling without touching `whale_cursors`, so no data is lost or rewritten. The health payload reports Lighter as `disabled`. Lighter's public trades endpoint is cursor-paginated at 100 records per request with a six-page bounded window per cycle. If the saved cursor is far behind (for example after a long pause), the saved cursor is never reached, every cycle reports `LighterTradeCursorGap` and the cursor is not advanced; this is deliberate incompleteness reporting, not recovery. Safe options to resume:

- Run a one-off, read-only catch-up process against the public endpoint and persist its final cursor deliberately, accepting a documented gap or backfilling it into an archive first.
- Deliberately reset that market's cursor to the newest trade ID and record in the changelog that older public trades were not collected.
- Increase the page budget for a bounded backfill window; only advance the cursor after a complete pass.
- Keep Lighter paused if its liquidation and position coverage is not required; Hyperliquid continues independently.

No automatic cursor reset exists, and this stage deletes no Lighter history.

This feature is monitoring only. It cannot provide exchange-wide position rankings because neither integrated adapter uses a global account-position feed. Hyperliquid live trade coverage follows the configured coin list and depends on a connected public WebSocket. Lighter public trades are cursor-paginated; if a saved trade cursor is not reached within the bounded catch-up window, the poll reports unavailable/incomplete rather than silently advancing the cursor. Lighter account positions are public and tracked-account scoped, but its live liquidation endpoint requires authorization in the observed response; liquidation monitoring is unavailable without credentials and is therefore disabled. Rate limits and transient failures use bounded retries and backoff. Exchange timestamps and public APIs may be delayed or revised; last observed and last successful timestamps should be considered with source attribution.

Keep the service private behind the existing authenticated application, TLS termination, trusted-host configuration, protected database storage, and secure secret injection for unrelated application credentials. Stage 7C adds no trading controls.
