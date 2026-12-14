# Stage 7F — Market Data Reliability, Interactive Charts & Position Alerts

Stage 7F is delivered in phases. This document covers **Stage 7F-P0: the Twelve Data
quota governor** and **Stage 7F-P1: the interactive market chart workspace**. Position
alerts are a later phase and are not described here. Neither phase changes strategy
rules, signal direction, or trading behaviour.

## Problem addressed

The default scheduler cycle analysed four crypto and six forex instruments every 300
seconds. Each forex instrument fetched a 1h and a 15m series, so a running process
requested roughly 3,456 Twelve Data credits per day against a Basic quota documented at
800 per day. Provider availability therefore degraded to `unavailable` after roughly five
hours, and nothing in the system reported the cause. Requests were also issued on weekends,
when forex candles cannot change.

## Design

Throttling lives in one governed wrapper rather than in every caller. Live forex paths
obtain the shared `QuotaGovernedForex` (`app/data/twelvedata_runtime.py`) instead of
constructing a raw adapter. The governor applies three gates before any HTTP request:

1. **Market hours** (`app/data/market_hours.py`). The weekly FX session is Sunday 17:00 to
   Friday 17:00 `America/New_York`, evaluated as New York wall-clock time and then converted.
   That boundary is 22:00 UTC under EST and 21:00 UTC under EDT, so US daylight saving is
   handled by the timezone database rather than a fixed UTC hour. While closed,
   `MarketClosed` is raised and no request is made.
2. **Completed-window cache.** A batch is reused while its newest candle is still the most
   recent completed interval for that timeframe. Repeated evaluation inside one 15-minute
   window — for example a 300-second lifecycle pass — makes no provider call. Entries are
   keyed by symbol, timeframe **and** requested `outputsize`, so a 200-candle analysis batch
   can never satisfy a 1000-candle lifecycle replay.

Cache lookup precedes budget reservation: a cache hit returns before a credit is reserved,
so hits cost nothing. Concurrent identical misses are coalesced by a single-flight task per
cache key, so parallel callers share one provider request and one credit; the extras are
counted as `coalesced`. The reservation itself happens inside the attempt coroutine, so only
an actual provider call consumes a credit, and a failed attempt still consumes one because
the request was issued (and is counted in `failures`).
3. **Centralized budget** (`app/data/provider_budget.py`). Daily and per-minute counters are
   reserved atomically in SQLite before each request. Exhaustion raises `BudgetExhausted`
   and the request is never issued.

Reservations are committed with `BEGIN IMMEDIATE`, so concurrent callers and multiple
processes sharing one database cannot overspend. Because the counter is persisted, a
restart cannot reset the daily allowance; only a new UTC day does.

The Binance adapter is never wrapped. Crypto analysis, crypto lifecycle evaluation and the
Binance snapshot cache keep their existing cadence regardless of forex closures or budget
state.

## Scheduler behaviour

- Crypto runs first and independently on `SIGNAL_SCHEDULER_INTERVAL_SECONDS`.
- Forex is skipped entirely when the session is closed (`forex_status = "market_closed"`)
  or when `FOREX_REFRESH_SECONDS` has not elapsed (`"deferred"`).
- A denied request marks the cycle `"budget_exhausted"` and is counted in
  `last_cycle.budget_denied`. It is not a failure: no market-status row is written, the
  cycle still completes, and `failed_instrument_count` is not incremented.

Default budget sizing assumes 12 credits per forex refresh (six pairs, two timeframes) with
a 1,800-second refresh: about 576 credits per day for signal analysis. The lifecycle
evaluator adds at most one credit per open forex instrument per completed 15-minute
interval (the cache absorbs repeats inside a window), so a fully populated forex book can
reach roughly 1,150 credits per day in the worst case. The daily cap is the boundary: once
it is reached, forex requests stop and are reported as `budget_exhausted` until the next UTC
day, while crypto continues normally. Raise `TWELVEDATA_DAILY_BUDGET` only to a value the
provider plan actually allows.

## Configuration

| Variable | Default | Purpose |
|---|---:|---|
| `TWELVEDATA_DAILY_BUDGET` | `700` | Credits per UTC day for live forex paths. |
| `TWELVEDATA_MINUTE_BUDGET` | `8` | Credits per UTC minute. |
| `PROVIDER_BUDGET_DB_PATH` | `<SIGNAL_DB_PATH>.provider-budget.sqlite3` | Budget database; must be on persistent storage. |
| `TWELVEDATA_BUDGET_ENABLED` | `true` | Set `false` to disable the cap on live paths. |
| `FOREX_REFRESH_SECONDS` | `1800` | Minimum seconds between scheduler forex refreshes. |
| `FOREX_MARKET_HOURS_ENABLED` | `true` | Set `false` to ignore the weekly FX session. |

Explicit historical CLI backtests keep using the raw adapter, so they are not metered by
this budget. Provider errors and HTTP retry behaviour are unchanged.

## Monitoring

`GET /health` (authenticated) now includes `providers.twelvedata`:

- `market`: `open`, `session`, `next_open_at`, and a note that market holidays are not
  modelled.
- `budget`: `daily_used`/`daily_limit`/`daily_remaining`, `minute_used`/`minute_limit`,
  reset timestamps, and `exhausted`. It reports `status: "idle"` until a live caller first
  initialises the governor, so reading health never creates storage.
- `candles`: `requests`, `cache_hits`, `coalesced`, `budget_denied`, `market_closed_skips`,
  `failures`, `last_request_at`, `last_error_type`.

`jobs.signals` additionally carries `forex_refresh_interval_seconds`,
`last_forex_refresh_at` and `forex_status`, plus `market_closed` and `budget_denied` in
`last_cycle`.

## Limitations

- Only the fixed weekly session is modelled; public holidays are not. A holiday produces the
  ordinary "no new completed candle" outcome.
- The session follows New York 17:00, so its UTC equivalent moves with US daylight saving.
  There is no single UTC opening hour by design; anything that needs the boundary must ask
  this module rather than hardcode an hour.
- The cache is per process. Several scheduler processes sharing one database still share the
  budget, so the daily cap holds, but they each keep their own cache.
- Refreshing forex every 1,800 seconds trades latency for quota: a new forex signal can lag
  its confirming 15m candle by up to one refresh interval. Lower the interval only after
  recalculating the daily credit budget.
- A provider failure still consumes one credit, because the request was issued.

## Verification

Backend: `cd backend && python -m pytest -q` — 231 passed, 3 skipped. New coverage:
`tests/test_provider_budget.py` (exhaustion, minute window, UTC rollover, persistence across
instances and across a real process restart, concurrency), `tests/test_market_hours.py`
(winter and summer boundaries, weekend closure, Sunday open, Friday close, both DST
transition weeks), `tests/test_forex_quota.py` (cache-before-reserve ordering, concurrent
coalescing, concurrent cache hits, concurrent failures, outputsize-scoped keys, closure,
denial, provider failure, metrics), `tests/test_lifecycle_quota.py` (lifecycle replay uses
the same governor and cache, crypto path never touches it, scheduler and service resolve the
same factory) and `tests/test_scheduler_forex_quota.py` (crypto independence, cadence, denial
accounting, health exposure).

## Stage 7F-P1 — interactive market charts

The browser workspace at `/charts` renders completed provider candles with
`lightweight-charts` (v5). It is a read-only consumer of the P0 candle service:
`GET /market/candles/{symbol}` supplies candles, aligned indicators, and signal markers;
`GET /market/timeframes` supplies the timeframe catalogue; `GET /market/data-sources`
supplies provider availability, FX session state, and remaining Twelve Data budget.

- **Series.** Candles are drawn exactly as returned, with a volume histogram only when the
  market provides volume (forex normally does not) and EMA 20/50/200 overlays. An indicator
  array that is still `null` for the whole batch is labelled `n/a`; the chart never estimates
  or backfills a missing overlay. Missing crypto intervals are reported as gaps, not filled.
- **Signal markers.** The response's `signals` array is validated client-side and drawn as
  LONG/SHORT arrow markers. A marker is only drawn when its timestamp matches a returned
  candle, so signals are never placed at an arbitrary chart position.
- **Errors.** HTTP 401, 403, 422, 429, and 503 each have a distinct explanation, and 429
  messages surface the `Retry-After` delay that the backend sets on `BudgetExhausted` and
  `RateLimitError`, so the user is told how long to wait. The workspace notes that Binance
  crypto charts remain available when the metered forex budget is exhausted.
- **Lifecycle.** The chart instance, resize observer, and marker plugin are created once and
  disposed on unmount or symbol/timeframe change; only data is replaced on refetch.

### P1 verification

Frontend from `frontend/`: `npm test` (chart and client suites cover series data, markers,
429 `Retry-After`, 503, empty state, refetch, and unmount cleanup), `npm run typecheck`, and
`npm run build`. Chart canvas output is exercised through a mocked `lightweight-charts` in
jsdom; treat a real-browser visual check as a manual step.

## Stage 7F-P2 — unified quote engine

Before this phase, live prices reached the application through separate paths: the
Binance-only snapshot service (`GET /market/snapshots`), CoinGecko discovery
`current_price` (indicative only), and completed-candle reads. There was no normalized
forex quote path and no shared freshness contract. P2 adds one read-only quote service
without replacing those existing APIs.

`GET /market/quotes?symbols=BTC/USDT,EUR/USD&market=auto` returns
`{checked_at, items}` where each item is the normalized `Quote` model
(`app/models/quote.py`): `symbol`, `market`, `price`, `bid`, `ask`, `change_pct`,
`source`, provider `timestamp`, `received_at`, `is_stale`, `status`, and `reason`.
Symbols use the same resolver as the P1 candle service, so `BTC/USDT`, `BTC-USDT`,
`binance:BTC-USDT`, `EUR/USD`, and verified watchlist identifiers are accepted.

### Provider behaviour

- **Crypto** uses the existing validated `BinanceSpotSnapshots` 24-hour ticker. Its
  `bidPrice`/`askPrice` fields are now parsed as optional `bid`/`ask`; missing values
  stay `null`. The public Binance path remains unmetered.
- **Forex** adds `TwelveDataForex.fetch_quote()` (`/quote`) and
  `QuotaGovernedForex.fetch_quote()`. The governor applies the same weekly FX session
  gate and persistent one-credit reservation as candles before the request, and records
  the same request/failure metrics. No raw Twelve Data quote path exists.
- No bid, ask, or change percentage is derived when the provider omits it, and no price
  is synthesized.

### Caching, single-flight and staleness

The service keeps a bounded per-instrument cache and a per-instrument single-flight task
(rebuilt when the running event loop changes, matching the P0 governor pattern).
Concurrent identical requests share one provider call.

| Market | Live window | Stale fallback window |
|---|---:|---:|
| Crypto | 15 seconds | 5 minutes |
| Forex | 5 minutes | 15 minutes |

Age is the larger of provider-timestamp age and receipt age. A cache hit inside the live
window is served as `live`. Outside it the service refreshes; only if that refresh fails
is an earlier value served, and it is forced to `status: "stale"`, `is_stale: true` with
a reason that includes its age. Once the stale window is exceeded the item becomes
`status: "unavailable"` with `price`, `bid`, and `ask` all `null`. The model itself
rejects a `live` quote that has no price or carries the stale flag, and rejects an
`unavailable` item marked fresh, so stale data cannot be labelled live.

Provider, rate-limit, budget, and closed-session failures are reported per symbol. One
forex failure therefore cannot hide live crypto quotes in the same response. A malformed
symbol rejects the whole request with HTTP 422 before any provider is called.

### Integration

The `/charts` workspace requests a quote for the charted symbol alongside its candles and
renders it as a separate strip. Live values show price, bid/ask, change, and receipt time.
Stale values carry a `STALE` tag, the failure reason, and the last received time;
unavailable values show no price. A quote failure never blocks the candle chart.

The dashboard (`/`) requests quotes for a small core set (BTC/USDT, ETH/USDT, EUR/USD,
GBP/USD) in the same load as its other panels and renders a read-only unified-quote panel
with source, status, change and receipt time; a quote failure is scoped to that panel and
does not blank the dashboard. The signal detail route requests the current quote for the
signal's symbol and displays it separately from the recorded signal price, explicitly
noting that the quote is not the price at generation time. Quotes are display-only: they
never feed back into strategy rules, signal direction, or lifecycle outcomes.

### P2 verification

Backend: `pytest tests/test_quotes.py tests/test_quotes_api.py` covers normalization,
bid/ask parsing, fresh cache reuse, stale-then-unavailable transitions, single-flight
coalescing, governor credit reservation, closed-session and budget denial without a
request, rate-limit failure, missing Binance symbols, model invariants, authentication,
parameter forwarding, and 422 validation. The full backend regression suite is run as
well: `python -m pytest -q` from `backend/` — 260 passed, 3 skipped (integration tests
gated on provider credentials). Frontend: `npm test` covers quote parsing, rejection of
stale-as-live payloads, and live/stale/unavailable chart rendering — 73 tests passed;
`npm run typecheck` and `npm run build` also pass for the release check. The production
build reports the existing single-chunk size warning (about 560 kB) but no errors.

## Public brand

The frontend is presented as **BANKRUPT AI** with the tagline "We analyze the market. You
decide your fate." The name is a product identity, not a claim about insolvency, and no
functional, API, authentication, or quota behaviour changes with it. Shared constants and
the brand lockup live in `frontend/src/components/Brand.tsx`; document metadata is in
`frontend/index.html` and `frontend/public/manifest.webmanifest`. The GitHub repository
name is unchanged.
