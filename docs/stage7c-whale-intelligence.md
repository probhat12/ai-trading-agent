# Stage 7C — Multi-Exchange Whale Intelligence

Stage 7C is a separate, opt-in, read-only market intelligence service. It does not connect to trading accounts, request private credentials, sign transactions, place orders, or alter signal generation. It stores its events and wallet list in a separate SQLite database.

## Verified data coverage

| Exchange | Executed trades | Positions and changes | Liquidations | Coverage limits |
|---|---|---|---|---|
| Hyperliquid | Continuous public `trades` WebSocket subscriptions for the configured coin list; buyer/seller addresses are supplied in public trade messages. Tracked-user fills are also polled. | `clearinghouseState` snapshots for tracked addresses only. Increases, reductions, sign flips, and closes are derived only by comparing successful snapshots. | Explicit `liquidation` data from tracked-user fills. | Public trade feed is limited to configured coins. Position ranking is only among tracked wallets; no global account positions endpoint is used. The public stream reconnects with backoff and exposes its connection status. |
| Lighter | Public `trades` REST endpoint, paginated by cursor for configured market IDs. Each execution is represented for both account sides. | Public account response positions for tracked account indexes only. Snapshot comparisons produce changes. | The documented liquidation endpoint is account-index scoped; only tracked accounts are queried. | Position ranking and liquidation visibility are limited to tracked accounts. If the saved trade cursor is not reached within six pages, the cycle is marked incomplete and the cursor is not advanced. |

No additional perpetual DEX is included because this implementation has not verified another exchange’s public trade and position data as sufficiently reliable for the required wallet-level attribution.

Official interface references reviewed:

- [Hyperliquid Info endpoint](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/info-endpoint) describes `userFillsByTime` and `clearinghouseState`.
- [Hyperliquid WebSocket subscriptions](https://hyperliquid.gitbook.io/Hyperliquid-docs/for-developers/api/websocket/subscriptions) documents public `trades` subscriptions and user fill channels.
- [Lighter Order API](https://github.com/elliottech/lighter-python/blob/main/docs/OrderApi.md) documents public `recentTrades`, paginated `trades`, `orderBookDetails`, and the relevant account-scoped endpoints.
- [Lighter Trade schema](https://github.com/elliottech/lighter-python/blob/main/docs/Trade.md) includes executed size, price, account IDs, trade ID, timestamp, and position-before fields.
- [Lighter Account API](https://github.com/elliottech/lighter-python/blob/main/docs/AccountApi.md), [AccountPosition schema](https://github.com/elliottech/lighter-python/blob/main/docs/AccountPosition.md), and [Liquidation schema](https://github.com/elliottech/lighter-python/blob/main/docs/Liquidation.md) document public account positions and account-scoped liquidation queries. Liquidation trade details are nested in the documented liquidation response.

## Data interpretation

Normalized events keep `trade`, `liquidation`, `position_increase`, and `position_reduction` distinct. Trade size is execution size; it is never used as a proxy for current position size. Lighter trade sides and Hyperliquid buyer/seller roles describe the executed trade, not the position direction. Position sizes come from exchange-reported account snapshots. A long-to-short sign flip is recorded as a close and a new opposite-side position increase. A disappeared position is called closed only when a complete snapshot was received for that wallet.

Wallet tracking history begins when the collector first observes an account; this is not a complete historical backfill. Hyperliquid fills initially query a short recent overlap, and Lighter’s initial global trade seed is bounded to the latest public page per configured market; that page establishes the cursor and older trades are omitted. If a later cursor is not reached within the bounded catch-up window, the market is reported incomplete and the saved cursor is not advanced. Liquidation polling is cursor-paginated for tracked wallets once a cursor exists. Wallet labels are user-provided annotations. They do not verify identity, intent, or insider status. Event records include source and exchange identifiers where available. Repeated activity counts are calculated from stored wallet, exchange, instrument, and event-kind history. API errors expose only error type, not provider response bodies.

## Configuration

Collection is disabled by default. Set these environment variables to opt in:

- `WHALE_INTELLIGENCE_ENABLED=true`
- `WHALE_DB_PATH=data/whales.sqlite3` (must be a persistent path separate from `AUTH_DB_PATH` and `SIGNAL_DB_PATH`)
- `WHALE_REFRESH_INTERVAL_SECONDS=180` (60–3600)
- `WHALE_LARGE_TRADE_USD=250000`
- `WHALE_LARGE_POSITION_USD=1000000`
- `WHALE_HYPERLIQUID_COINS=BTC,ETH,SOL,HYPE,XRP,DOGE`
- `WHALE_LIGHTER_MARKET_IDS=0,1`
- `WHALE_MAX_TRACKED_WALLETS=100`

These use public exchange endpoints only; no exchange secrets are supported. The SQLite directory and database should be writable only by the service account and included in protected, tested backups. Event history is retained for 180 days. Tracked wallet rows remain until manually paused; pausing does not delete historical events.

## API and access

All routes are behind the Stage 7B5 authenticated session middleware:

- `GET /whales/health`
- `GET /whales/events` — supports exchange, event kind, wallet, instrument, alert, time and pagination filters
- `GET /whales/positions` — verified current snapshots for tracked wallets only
- `GET /whales/wallets`
- `POST /whales/wallets` — admin only, with existing origin and CSRF validation
- `PATCH /whales/wallets/{wallet_id}` — admin only, with existing origin and CSRF validation

The dashboard lives at `/whales`. Collection health includes last successful update times and the Hyperliquid public WebSocket’s status. Read endpoints require a valid user session; mutation paths remain subject to the shared role, CSRF, and origin controls.

## Operational limitations

This feature is monitoring only. It cannot provide exchange-wide position rankings because neither integrated adapter uses a global account-position feed. Hyperliquid live trade coverage follows the configured coin list and depends on a connected public WebSocket. Lighter trade and tracked-account liquidation results are cursor-paginated; if a saved event cursor is not reached within the bounded catch-up window, or a provider schema/API failure occurs, the poll reports unavailable/incomplete rather than silently advancing the cursor. Rate limits and transient failures use bounded retries and backoff. Exchange timestamps and public APIs may be delayed or revised; last observed and last successful timestamps should be considered with source attribution.

Keep the service private behind the existing authenticated application, TLS termination, trusted-host configuration, protected database storage, and secure secret injection for unrelated application credentials. Stage 7C adds no trading controls.
