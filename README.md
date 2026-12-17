# BANKRUPT AI

**We analyze the market. You decide your fate.**

BANKRUPT AI is a market analysis and notification application for cryptocurrency and forex. It produces informational LONG, SHORT, or WAIT signals from completed market candles. It does not place trades, connect to exchange accounts, or access user funds. The GitHub repository keeps its existing name; BANKRUPT AI is the public-facing product brand.

## Public brand

The browser workspace is branded BANKRUPT AI with the tagline "We analyze the market. You decide your fate." The identity is a modern dark market-terminal look: near-black surfaces, mint accents, and a monospace data voice. The name is intentionally provocative, not a claim of insolvency; the product remains an analysis workspace with no trading access.

Brand assets live with the frontend: `frontend/index.html` (document title, description, social/application metadata), `frontend/public/manifest.webmanifest` (PWA name, short name, theme colours, installable icons), `frontend/public/favicon.svg` (text-free rising-bars mark), the raster icons `frontend/public/icon-192.png`, `icon-512.png`, `icon-maskable-512.png`, and `apple-touch-icon.png` (generated from the same bars mark for home-screen and maskable installs), and `frontend/src/components/Brand.tsx` (shared name, tagline, and lockup). The same lockup appears in the sidebar, mobile header, login card, dashboard welcome area, and footer. Changing the brand name or tagline should start in `Brand.tsx`. Changing the icon mark means updating `favicon.svg` and regenerating the raster icons from it.

The browser app is installable as a home-screen app on a supported mobile browser over HTTPS (manifest, standalone display, 192/512 px and maskable icons). It deliberately registers no service worker: every route is session-protected and API responses are `no-store`, so there is no offline cache or offline mode. Opening the app while the API is unreachable shows its normal unavailable states.

## Project status

- Stage 1 — repository foundation: complete.
- Stage 2 — crypto and forex market-data adapters: complete.
- Stage 3 — indicator and deterministic strategy engine: complete; offline tests pass.
- Dynamic instrument registry — backend discovery API implemented.
- Stage 4 — signal persistence, lifecycle, API and optional Telegram notifications: implemented.
- Stage 5 — historical backtesting and strategy performance evaluation: implemented; Android UI is not included.
- Stage 6 — GDELT-only news intelligence backend MVP: implemented.
- Stage 7A — responsive read-only web dashboard foundation: implemented.
- Stage 7B1 — paginated signal history and read-only lifecycle detail workspace: implemented.
- Stage 7B5 — authentication and deployment security hardening: implemented; use the deployment checklist below.
- Stage 7C/7C1 — read-only multi-exchange whale intelligence and live provider reliability: implemented with documented exchange coverage limits.
- Stage 7D — signal/news reliability and contextual evidence: implemented; no calibrated confidence or profitability claims.
- Stage 7E — end-to-end integration monitoring: implemented; use the authenticated health endpoint and final Android checklist for local verification.
- Stage 7F-P0 — Twelve Data quota governor (centralized request budget, forex market-hours gating, completed-candle caching): implemented.
- Stage 7F-P1 — interactive market charts: implemented.
- Stage 7F-P2 — unified crypto/forex quote engine: implemented; see [the Stage 7F guide](docs/stage7f-market-data-reliability.md). Position alerts remain a later Stage 7F phase.
- Stage 7G — deployment rehearsal: checklist, environment validation, rate-limiter and bundle analysis, and operator runbook in [the Stage 7G guide](docs/stage7g-deployment-rehearsal.md). Not deployed.

## Market-data providers

### Cryptocurrency: Binance Spot public market data

The adapter uses Binance's public market-data-only REST host (`data-api.binance.vision`) for OHLCV klines and the public Spot WebSocket kline stream (`stream.binance.com`). It does not use account endpoints, API keys, order endpoints, or trading permissions. WebSocket messages include updates to the still-forming candle; these are marked `is_closed=false`. REST requests default to completed candles only. Consumers must retain that distinction.

Binance provides centralized exchange Spot candles, not a consolidated crypto-market price. Availability and latency depend on Binance and network connectivity. Rate limits are IP-based; the adapter honors `Retry-After` for HTTP 418/429 responses and retries transient network failures a bounded number of times. The stream reconnects with exponential backoff. A disconnection can leave a data gap, which the batch normalizer reports; it never fabricates candles to fill it.

### Forex: Twelve Data

Set `TWELVEDATA_API_KEY` (or pass a key explicitly) to use the Twelve Data time-series adapter. The Basic plan currently advertises forex access with an 800-request-per-day quota; calls also consume per-minute credits. The provider's REST candle latency documentation currently describes typical post-close availability of roughly 0.3–2 minutes, varying by instrument; treat these as delayed provider candles and verify actual `received_at` freshness. Check your account plan and the provider's terms before deployment because quotas, freshness, entitlements, and licensing may change.

Twelve Data is an independent data provider, not a broker. Its FX prices are provider-supplied quotes and are not represented as executable prices from a particular broker. The adapter stamps each candle with the provider, UTC interval timestamps, and local receipt time. It marks unfinished intervals and excludes them by default. Forex has no centralized traded volume, so volume is `null` unless the provider actually supplies a value. Missing time buckets are not labeled as missing because weekends, holidays, and provider cadence can create expected gaps; no candles are synthesized. A freshness threshold can be supplied to reject stale results.

### Unified quote engine

`GET /market/quotes?symbols=BTC/USDT,EUR/USD&market=auto` returns one normalized quote contract for both markets: `symbol`, `market`, `price`, `bid`, `ask`, `change_pct`, `source`, provider `timestamp`, `received_at`, `is_stale`, `status`, and an optional `reason`. Crypto quotes reuse the existing public Binance 24-hour ticker (including best bid/ask when the provider supplies them). Forex quotes reuse the Twelve Data adapter through the shared quota governor, so the weekly FX session, persistent credit budget, and provider metrics apply. Missing bid/ask or percentage values are `null`, never inferred.

Successful quotes are cached briefly (15 seconds crypto, 5 minutes forex, measured against both provider and receipt time) and concurrent identical requests share one provider call. When a refresh fails, an earlier quote is returned only inside a wider stale window (5 minutes crypto, 15 minutes forex) and is explicitly marked `status: "stale"`, `is_stale: true` with a reason. Older values become `status: "unavailable"` with no price, so stale prices are never presented as live. Provider and quota failures are reported per symbol so a forex budget problem cannot hide live crypto quotes in the same response.

The charts workspace, the dashboard quote panel, and the signal detail route all consume this read-only contract. Quotes are display-only and never feed strategy rules, signal direction, or lifecycle outcomes.

OANDA v20 is a documented alternative with bid, ask, and midpoint candle components and explicit completed-candle flags. It requires an OANDA account identifier and bearer token, so it is not the default free, low-friction provider. No OANDA connector is included in this stage.

### Twelve Data request budget and forex market hours

Live forex paths (the signal scheduler and the signal lifecycle evaluator) share one governed provider instead of calling Twelve Data directly. Three gates run before any request: the weekly FX session, a completed-candle cache, and a centralized credit budget. The session runs Sunday 17:00 to Friday 17:00 America/New_York (22:00 UTC in EST, 21:00 UTC in EDT), so US daylight saving is handled by the timezone database; while closed no forex request is made. A batch is reused while its newest candle is still the most recent completed interval and is keyed by symbol, timeframe and requested size, so repeated evaluation inside one 15-minute window costs nothing and concurrent identical requests share a single provider call. Cache hits are served before a credit is reserved. Budget counters are reserved atomically in SQLite and persisted, so a restart cannot reset the daily allowance.

| Variable | Default | Purpose |
|---|---:|---|
| `TWELVEDATA_DAILY_BUDGET` | `700` | Credits per UTC day for live forex paths. |
| `TWELVEDATA_MINUTE_BUDGET` | `8` | Credits per UTC minute. |
| `PROVIDER_BUDGET_DB_PATH` | `<SIGNAL_DB_PATH>.provider-budget.sqlite3` | Budget database; keep it on persistent storage. |
| `TWELVEDATA_BUDGET_ENABLED` | `true` | Set `false` to disable the cap on live paths. |
| `FOREX_REFRESH_SECONDS` | `1800` | Minimum seconds between scheduler forex refreshes. |
| `FOREX_MARKET_HOURS_ENABLED` | `true` | Set `false` to ignore the weekly FX session. |

Budget exhaustion and market closure are expected outcomes: they never create a signal, are never counted as provider failures, and are reported through `/health` under `providers.twelvedata` (`market`, `budget`, `candles`) and the scheduler's `forex_status`. Binance crypto feeds are independent of this budget and of the forex session. Explicit CLI backtests use the raw adapter and are not metered. Defaults assume 12 credits per forex refresh, about 576 credits per day for analysis; lifecycle evaluation of open forex signals can add up to one credit per instrument per 15-minute interval. The daily cap is the hard boundary, so a busy forex book degrades to `budget_exhausted` until the next UTC day rather than overspending the provider quota.

Provider documentation:

- [Binance Spot REST market data](https://developers.binance.com/en/docs/products/spot/rest-api)
- [Binance Spot WebSocket streams](https://developers.binance.com/en/docs/products/spot/web-socket-streams)
- [Binance public market-data-only host](https://developers.binance.com/en/docs/products/spot/rest-api)
- [Twelve Data forex API](https://twelvedata.com/forex)
- [Twelve Data individual pricing and quotas](https://twelvedata.com/pricing)
- [OANDA v20 development guide](https://developer.oanda.com/rest-live-v20/development-guide/)
- [OANDA candle endpoint](https://developer.oanda.com/rest-live-v20/instrument-ep/)

## Backend setup

Python 3.11 or newer is required. The backend targets Python 3.11+ and has been exercised in Termux with Python 3.14.

```sh
cd backend
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m pytest -q
```

Use the adapters from Python by adding `backend/` to `PYTHONPATH` (or by running code from that directory):

```python
import asyncio
from app.data.binance import BinanceMarketData
from app.data.twelvedata import TwelveDataForex

async def main():
    crypto = BinanceMarketData()
    try:
        btc = await crypto.fetch_klines("BTC/USDT", "15m", limit=100)
    finally:
        await crypto.aclose()

    forex = TwelveDataForex()  # reads TWELVEDATA_API_KEY
    try:
        eurusd = await forex.fetch_candles("EUR/USD", "15m", outputsize=100)
    finally:
        await forex.aclose()

asyncio.run(main())
```

No credential is needed for Binance. Twelve Data REST requires an API key. Never commit keys. Optional public-provider tests are skipped by default; run them with `RUN_MARKET_DATA_INTEGRATION=1`. The Twelve Data integration test also needs `TWELVEDATA_API_KEY` set in the environment. Integration calls consume provider quota.

## Normalized market data and validation

`OHLCVCandle` stores symbol, market type, timeframe, UTC start and exclusive end timestamps, local receipt time, source, OHLC, optional volume, and whether the interval is closed. It validates timezone awareness, timeframe duration, finite positive prices, OHLC consistency, and nonnegative volume. `normalize_candles` sorts and removes duplicate open times (last value wins), reports duplicate count, and can report missing intervals. It never fills gaps. For closed markets, disable gap detection.

Adapters can accept a `max_age` threshold and raise `StaleDataError` when the latest returned completed interval is too old. If the provider returns no completed data, callers should show unavailable rather than reuse an old quote as live.

## Indicators and strategy (Stage 3)

Indicators are independently implemented against the existing normalized OHLCVCandle model. The engine uses completed bars; indicator snapshots ignore an unfinished trailing bar, while the strategy rejects a batch containing any unfinished bar.

Definitions:

- **EMA 20/50/200:** SMA-seeded exponential moving averages, recursively smoothed with 2 / (period + 1).
- **RSI 14:** Wilder-smoothed average gains and losses; a flat series returns 50.
- **MACD:** EMA 12 minus EMA 26, with an EMA 9 signal line and histogram. Signal-line warmup starts after the slow EMA warmup.
- **ATR 14:** true range followed by Wilder smoothing. The first true range is high minus low.
- **Bollinger Bands:** 20-bar simple mean with bands at two population standard deviations.
- **Volume:** latest closed candle relative to the previous 20-candle mean, only when all samples contain volume from Binance Spot. It is unavailable for Twelve Data forex and never substitutes tick counts or estimated turnover.
- **Support/resistance:** confirmed local swing lows/highs with two bars on each side. The engine reports nearest levels around the latest close; it does not cluster nearby pivots into zones.

Strategy rules:

1. Only the configured instruments are analyzed: BTC/USDT, ETH/USDT, SOL/USDT, BNB/USDT; EUR/USD, GBP/USD, USD/JPY, AUD/USD, USD/CAD, USD/CHF.
2. The 1h frame must show a strict bullish or bearish order of EMA20/50/200 with price on the corresponding side of EMA200.
3. The 15m frame must confirm with price vs EMA20, EMA20 vs EMA50, RSI14 (LONG 50–70, SHORT 30–50), and MACD line/signal/histogram agreement.
4. ATR14 relative to price must stay below the configured volatility ceiling (default 4% per 15m candle for crypto and 1% for forex). Reliable crypto volume below the configured relative-volume floor results in WAIT; unavailable volume is disclosed but not treated as a confirmation.
5. Optional 5m refinement requires fresh completed 5m candles and price on the directionally confirming side of EMA20.
6. Entry is a zone around the latest confirmation close (default ±0.1 ATR, or refined 5m close). The default stop distance is 1.5 ATR and may widen to clear the nearest opposing swing level. Reward/risk uses the adverse edge of the entry zone. Targets use 2R/3R defaults from that conservative edge, capped by confirmed nearby structure. If target 1 falls below the configured minimum reward/risk (default 1.5:1), the result is WAIT.
7. Missing, duplicate, stale, future, misaligned, unfinished, insufficient, mixed-source, or inconsistent timeframe data results in WAIT. Crypto gaps are rejected. Freshness defaults are 3h for 1h data, 45m for 15m, and 15m for optional 5m. A bounded forex weekend gap is permitted; other gaps are rejected. No candles are filled.

The result records decision reasons, invalidation conditions, strategy name, per-timeframe provider, latest candle end time, receipt age, and indicator readings. Stage 4 persists these outputs without changing the strategy logic. WAIT is an expected result. Thresholds are configurable but are not optimized or statistically calibrated. The engine does not calculate win probability, include spread/fees/slippage, or make performance claims. Entry levels and targets are hypothetical analysis references, not orders or guaranteed fills. Historical validation and performance tracking are later stages.

Run all offline tests from backend/:

    python -m pytest -q
    python -m compileall -q app tests

## Dynamic instrument registry API

The backend provides read-only discovery routes at `app.main:app`: `/instruments/crypto/top?limit=100`, `/instruments/crypto/search?query=...`, `/instruments/crypto/{coin_id}/resolution`, `/instruments?asset_class=...&query=...` (including category-wide browse/search), and `/instruments/{instrument_id}`. It supports crypto, forex, metals, and commodities categories for a future Android client. CoinGecko IDs are canonical crypto discovery IDs; a selected coin resolves only to a CoinGecko-identified Binance Spot listing verified against Binance exchange metadata. Unsupported coins remain unavailable. Forex reference listings do not imply candle access; commodity entries from Twelve Data Basic are catalogue-only. No candle or price is generated for an unsupported instrument, and Stage 3 strategy formulas/rules and configured watchlist remain unchanged.

Optional environment variables: `COINGECKO_DEMO_API_KEY` for the CoinGecko Demo key and `TWELVEDATA_API_KEY` for Twelve Data reference data and existing forex candles. Keys are kept server-side. CoinGecko attribution is required in clients showing its discovery data. The process-local registry caches Top 100 for 6h, search for 15m, ticker evidence for 24h, Binance exchange metadata for 12h, and Twelve Data reference catalogues for 24h. See [docs/instrument-registry-architecture.md](docs/instrument-registry-architecture.md) for provider limits, availability semantics, and free-tier restrictions.

Start the API from `backend/` with `uvicorn app.main:app`.

## Planned components

- `backend/`: FastAPI service, market data adapters, deterministic indicators and strategy, signal history, and optional explanations.
- `android/`: Flutter Material 3 application (Flutter SDK required to build).
- `backtesting/`: historical evaluation with no look-ahead bias.
- `deployment/`: container and service configuration.
- `.github/workflows/`: automated backend checks and Android builds.

## Safety and data principles

- Analysis and notifications only; no order execution or exchange trading credentials.
- Confirmed signals must use completed candles. Missing or stale data must be marked or rejected.
- Performance is hypothetical until supported by documented, independently reviewed testing.
- Secrets belong in environment variables or a secrets manager, never in source control or the APK.

## Planned stages

1. Repository foundation — complete.
2. Crypto and forex data adapters and parsing tests — complete.
3. Indicators, multi-timeframe strategy, and signal calculation tests — complete.
4. Signal persistence, Telegram notifications, and API — complete.
5. Historical backtesting and performance evaluation — complete.
6. Flutter dashboard and backend integration.
7. CI workflows and APK build.
8. Independent backend deployment and forward testing.

## Stage 4: signals, lifecycle and Telegram

Stage 4 persists each generated `LONG`, `SHORT`, or `WAIT` signal. SQLite is included with Python and requires no separate paid service. The default database is `backend/data/signals.sqlite3` when starting Uvicorn from `backend/`; set `SIGNAL_DB_PATH` to an absolute persistent volume path for deployments. SQLite WAL supports concurrent API readers/writers. Immutable signal fields and append-only lifecycle events have database triggers that reject update/delete; lifecycle status is kept separately.

To connect Telegram, configure these server-side environment variables:

- `TELEGRAM_BOT_TOKEN`: bot token from BotFather.
- `TELEGRAM_CHAT_ID`: destination chat ID.
- `TELEGRAM_NOTIFICATIONS_ENABLED`: optional first-run default (`true`/`false`, default false).
- `SIGNAL_DB_PATH`: optional persistent SQLite file path.

Enable/disable notifications through `PATCH /notifications/settings`; WAIT notifications remain off unless `wait_enabled` is explicitly enabled. The database stores no Telegram token or chat ID. Notifications use a durable outbox and unique event keys. If credentials are absent, messages remain pending. A send interrupted after Telegram may have accepted it is marked `unknown` at restart and is not resent automatically, avoiding duplicate messages. Disabling notifications suppresses unsent pending messages. Signals and lifecycle history remain stored if Telegram fails.

Signals are created with `POST /signals`, normally by converting Stage 3 output with `signal_create_from_analysis(result, instrument_id=...)`. The server can evaluate a signal using its original provider via `POST /signals/{signal_id}/evaluate`; it replays recent completed 15m history since signal creation, rejects stale or incomplete/gapped series, and never fails over to another provider. For LONG/SHORT, touching stop and target 1 in the same candle resolves conservatively to `stopped_out`. Target 1 is the terminal target outcome; target 2 remains part of the original plan. Expiry is seven days after generation by default and can be supplied explicitly.

### Stage 4 API

| Method and route | Purpose |
|---|---|
| `POST /signals` | Persist a LONG, SHORT or WAIT result and return its unique ID. |
| `GET /signals/latest?limit=50&offset=0` | Latest paginated signals. |
| `GET /signals?direction=&status=&symbol=&market_type=&from=&until=&limit=&offset=` | Filtered historical signals. |
| `GET /signals/{signal_id}` | Original signal plus append-only lifecycle events. |
| `POST /signals/{signal_id}/evaluate` | Fetch and evaluate the original provider's latest completed candles. |
| `POST /signals/{signal_id}/invalidate` | Record an explicit invalidation reason as a separate event. |
| `GET /market/status?source=&symbol=` | Latest recorded provider availability, timestamps and computed freshness. |
| `GET /notifications/settings` | Enabled state and credential-configured booleans; no secrets are returned. |
| `PATCH /notifications/settings` | Update `enabled` and/or `wait_enabled`. |
| `POST /notifications/daily-summary` | Queue one deduplicated UTC-day summary. |
| `POST /notifications/dispatch?limit=20` | Dispatch pending outbox messages. |
| `GET /notifications/outbox?status=&limit=&offset=` | Inspect delivery state without exposing credentials. |

Instrument discovery routes from the prior stage remain available. Stage 7B5 adds local account authentication and role-based operation controls; it does not provide tenant isolation. Keep this service private and do not expose it directly to the public internet. The Android UI is not included. No exchange orders are placed and no profitability is claimed.

Lifecycle evaluation can be triggered explicitly through the evaluation route. An optional built-in asyncio scheduler now supports automatic analysis and lifecycle processing without an additional scheduler dependency. It is disabled by default. Set `SIGNAL_SCHEDULER_ENABLED=true` to start it with the API process; it analyzes the existing four crypto and six forex watchlist instruments from completed, fresh 1h and 15m data, persists the unchanged Stage 3 result, evaluates active LONG/SHORT signals, and dispatches the existing Telegram outbox. WAIT notifications retain their existing preference behavior. Missing, stale, incomplete, gapped, or provider-failed inputs do not create a signal.

Scheduler cycles default to every 300 seconds (`SIGNAL_SCHEDULER_INTERVAL_SECONDS`). A SQLite lease (`SIGNAL_SCHEDULER_LEASE_SECONDS`, default 180 seconds) elects one process when multiple API workers share the same database; the active process renews it between instruments and releases it on shutdown. Use one persistent SQLite database shared by those workers. `SIGTERM`/application shutdown stops the loop cleanly. Repeated processing of the same completed 1h/15m candle window is idempotent across cycles and restarts. Keep the interval and lease compatible with provider quotas and expected request latency. The scheduler does not evaluate historical strategy performance or run backtests.

## Stage 6: News Intelligence

The optional news module collects article metadata from the original [GDELT DOC 2.0 API](https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/) only. It stores headlines, canonical source links, publisher domains, GDELT observation timestamps, local collection timestamps, language/country metadata, deterministic classifications, and conservative asset-match evidence. The DOC 2.0 article-list response reports `seendate` (when GDELT observed the article); publisher publication time is recorded as unavailable because this endpoint does not provide a separate publisher timestamp. Article bodies and excerpts are never stored.

News items cover the initial BTC, ETH, SOL and BNB registry identities. SOL ticker matches require crypto context. Event category, importance, and market-risk level are separate, title-based rule outputs with a rationale; they do not verify an event, estimate price direction, or modify or suppress signals. Exact duplicate IDs/URLs are deduplicated. Likely syndicated coverage is grouped but retained by publisher. Only narrow, explicit title contradictions are marked disputed/conflicting; the module does not decide which report is correct. Stale items remain visible for up to 90 days, and provider failures retain cached items while status reports degraded/unavailable.

The GDELT Project permits free use of its datasets with attribution. The API response and README link to GDELT, and each event links to its original publisher. The product shows headlines and source metadata only, not article text. [GDELT Project terms](https://www.gdeltproject.org/about.html).

News runs independently from signal generation and Telegram notifications. It is disabled by default. Configure these server-side environment variables before starting Uvicorn:

| Variable | Default | Valid range / purpose |
|---|---:|---|
| `NEWS_INTELLIGENCE_ENABLED` | `false` | Must be `true` or `false`; only `true` starts polling. |
| `NEWS_REFRESH_INTERVAL_SECONDS` | `300` | 60–86400 seconds. |
| `NEWS_LOOKBACK_HOURS` | `24` | 1–72 hours; each query overlaps prior windows and relies on deduplication. |
| `NEWS_STALE_AFTER_HOURS` | `24` | 1–720 hours; dashboard freshness classification. |

No news provider key or additional dependency is required. The collector makes a bounded DOC 2.0 `ArtList` JSON request (75 results maximum), applies a five-second minimum request spacing, and uses bounded retries/backoff. HTTP 429 responses do not retry immediately: the persisted retry deadline backs off exponentially from five minutes up to six hours, so a provider that is rate-limiting this client is not polled every cycle, and a successful collection resets the counter. Its independent SQLite lease is fenced by a monotonically increasing token; a worker whose lease expires cannot write collection results after another worker takes ownership. News tables use additive, transactional migrations in the existing `SIGNAL_DB_PATH` database, under a `news_` namespace. Invalid news configuration fails closed and is reported through `/news/status` without disabling the rest of the API.

Read-only endpoints:

- `GET /news/events?instrument_id=coingecko%3Abitcoin&risk_level=high&limit=50&offset=0` — filter by instrument, category, importance, risk level, freshness, evidence status, or time window. Responses include headline, attribution, source URL/domain, timestamp provenance, classification rationale, freshness/evidence status, and matched asset evidence; no article body.
- `GET /news/status` — enabled/availability state, last attempt/success, cached item count, result age, safe error type, and any provider retry time. A failed fetch leaves stored news intact and marks the provider degraded when cached data exists.

Run locally from `backend/` with `uvicorn app.main:app`. The authenticated dashboard displays retained news events, while signal explanations can include only fresh title-matched news and tracked-account context. This context does not alter technical signal direction or the risk plan. The GDELT feed is an imperfect discovery source; headlines and deterministic rules can be stale, incomplete, ambiguous, or wrong, so analysts should open the cited publisher report before acting.

## Stage 7: Web dashboard

The BANKRUPT AI browser dashboard lives in `frontend/` and uses React, TypeScript, and Vite. It provides responsive routes at `/`, `/signals`, `/news`, `/analytics`, `/charts`, `/predictions`, `/whales`, and an administrator-only `/admin` workspace for account management and the security audit log. The dashboard reads instrument discovery, latest stored signals, market availability, and news provider status. Discovery prices are labeled indicative and are not presented as live market quotes.

The `/charts` workspace plots completed provider candles from `GET /market/candles/{symbol}` with `lightweight-charts`. It offers symbol entry, the provider's timeframe catalogue, and crypto or forex selection, and draws the returned candles, volume histogram, and EMA 20/50/200 overlays. Indicator series that the provider batch cannot support stay gaps and are labelled `n/a` rather than estimated. Validated LONG/SHORT signal markers are drawn on the bar whose timestamp they share, so a marker is never placed at an arbitrary position, and volume is omitted when the market supplies none. Provider availability, FX session state, and remaining Twelve Data budget come from `GET /market/data-sources`.

When the API returns HTTP 429 for a chart request, the workspace explains that the metered forex budget is exhausted, notes that Binance crypto charts remain available, and — when the response carries `Retry-After` — tells the user how many seconds to wait. HTTP 401, 403, 422, and 503 responses have distinct explanations. Chart data is read-only and nothing is filled in or simulated.

The `/signals` workspace now reads paginated records from `GET /signals` (25 records per request) with direction, lifecycle status, exact symbol, market type, and creation date filters. `GET /signals/{signal_id}` powers a read-only detail route at `/signals/:signalId` with recorded analysis reasons, invalidation conditions, provider/source timestamps, indicators, and chronologically ordered lifecycle events. Filters reset pagination, the client validates response shapes, and superseded requests are aborted. WAIT records display that they have no entry/risk plan when their plan fields are null.

The frontend only uses GET requests for these views. No signal creation, evaluation, invalidation, Telegram dispatch, exchange access, or order execution is exposed. The authenticated news route displays retained GDELT headline events, source links, title-based risk rationale, event freshness, and collection health. Analytics remains a read-only view. The browser requires a server-managed authenticated session; keep the service and browser UI on a private network.

The `/predictions` workspace shows directional market analysis separately from the signal feed. BTC/USDT and ETH/USDT are featured first, followed by the other supported assets, with price, 24h change, 15m/1h/4h directions, confidence, momentum, reversal risk, support/resistance, an ATR-based descriptive range, last-update and candle-freshness timestamps, and the CoinGecko price cross-check. Data comes from `GET /predictions`, which returns the latest stored prediction per symbol and computes the BTC/ETH benchmarks on demand when nothing is stored yet. Confidence is the measured out-of-sample accuracy of that exact direction and score bucket when the calibration table has at least 30 samples; otherwise the card states that the raw bounded agreement score is not yet calibrated. A prediction carries no entry, stop, or target and can never become a trading signal implicitly, so an empty signal feed never makes this page look broken.

The same workspace shows 1h / 4h / 24h directional predictions and a performance panel (directional accuracy, coverage, `UNCERTAIN` frequency, pending count, per-horizon accuracy, per-class precision) backed by `GET /predictions/horizons` and `GET /predictions/performance`. Those horizons classify `BULLISH`, `BEARISH`, `SIDEWAYS` or `UNCERTAIN` from completed candles only; `UNCERTAIN` is excluded from directional accuracy, and the structural score is explicitly not a probability. Outcomes are evaluated only after the horizon matures, using the exact maturity candle. See [docs/multi-horizon-predictions.md](docs/multi-horizon-predictions.md) for architecture, methodology, endpoints, and limitations.

Run the backend and frontend locally in separate terminals:

```sh
cd backend
uvicorn app.main:app --host 127.0.0.1
```

```sh
cd frontend
npm ci
npm run dev
```

Vite binds to loopback and proxies `/api` to the local FastAPI service on port 8000. To change the API base, set `VITE_API_BASE_URL` to a public API origin/path; it is a build-time public URL and must never contain provider keys or secrets. Production hosting must use a same-origin reverse proxy or an explicitly configured API origin. The backend requires authentication and should remain on a private network. Do not expose it directly to the public internet. The dashboard does not manage signals, lifecycle, notifications, or trading.

Frontend verification from `frontend/`: `npm test`, `npm run typecheck`, and `npm run build`.

## Stage 7B5: authentication and deployment security

Application requests require a signed-in user except `POST /auth/login` and `GET /auth/session`; CORS preflight `OPTIONS` requests are handled by the configured origin allowlist. Sessions use opaque random tokens in an HttpOnly, SameSite=Strict cookie; only a SHA-256 verifier is stored in SQLite. Passwords use bcrypt hashes. Authenticated state-changing requests require the session CSRF token and an accepted request origin. Admins can create users, change roles, deactivate accounts, and use operational mutation endpoints; viewers can read shared analysis data and change their own password. This is a single shared workspace, not tenant isolation.

On first startup, configure `AUTH_BOOTSTRAP_USERNAME` and `AUTH_BOOTSTRAP_PASSWORD`. The username must be 3–64 permitted characters, and the password must be 12–72 UTF-8 bytes. Once an active administrator exists, bootstrap values do not replace it. If the database contains users but no active administrator, startup fails so an operator can restore administrator access deliberately. Provision additional accounts through the authenticated `POST /auth/users` endpoint; never put passwords in source control or deployment logs.

Use persistent, private storage for both SQLite databases. `AUTH_DB_PATH` selects the authentication database; by default it is `SIGNAL_DB_PATH` plus `.auth.sqlite3`. The auth database must not share the signal database path. The process creates the auth database with restrictive file permissions, but deployment operators must also restrict the containing volume and protect backups. Losing this database revokes all sessions and removes account records.

Production startup requires `APP_ENV=production`, `APP_ALLOWED_ORIGINS`, and `APP_TRUSTED_HOSTS`. Set the origin list to exact HTTPS origins (comma-separated) and the trusted host list to exact hostnames (comma-separated, no wildcards). `AUTH_COOKIE_SECURE` defaults to `true` and must remain true in production. Set `CORS_ALLOWED_ORIGINS` only when a separate browser origin is required; it accepts exact origins and production entries must use HTTPS. A same-origin reverse proxy can leave CORS disabled. Terminate TLS at a trusted reverse proxy, forward only expected host/protocol values, and restrict network access to that proxy. Development may set `AUTH_COOKIE_SECURE=false` for local HTTP only.

Authentication attempts are rate-limited per normalized username and client address; five failures within the active window trigger a 15-minute lock. Do not configure untrusted proxy forwarding that would let clients choose their recorded address. Session lifetime is eight hours; logout, password changes, account deactivation, and expiry revoke server-side sessions. Protect logs and avoid recording request bodies, credentials, cookies, or CSRF tokens. Security headers are set by the API.

Sign-ins, failed and throttled sign-ins, logouts, password changes, and account creation/updates are appended to an audit log in the authentication database (identifiers only, never passwords or tokens). Administrators read it at `GET /auth/audit` and in the `/admin` workspace. `API_RATE_LIMIT_PER_MINUTE` applies a per-client sliding-window limit to the whole API; it defaults to disabled in development and production refuses to start with a value of `0`. `GET /livez` is the only unauthenticated status route and returns just `{"status":"ok"}` for load balancers; the detailed `GET /health` remains authenticated.

Operator database tooling lives in `backend/scripts/db_admin.py` (`backup`, `verify`, `integrity`, `restore`); it uses SQLite's online backup API so WAL pages are included, writes SHA-256 manifests, and requires `--force` plus a pre-restore snapshot before replacing a live database. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the AWS EC2 topology, systemd/nginx configuration, backup timer, restore drill, monitoring, and rollback procedure, and [docs/production-readiness.md](docs/production-readiness.md) for the feature-by-feature status.

The API disables interactive documentation and OpenAPI routes in this deployment profile. Verify auth behavior with `cd backend && python -m pytest -q tests/test_auth_security.py`; run the relevant regression suite and frontend checks with the commands above before deploying. This release is not a substitute for external TLS, host firewalling, secure secret injection, backup protection, monitoring, or a security review. Keep the service private; no automatic trading or order execution is implemented.

## Stage 5: historical backtesting

The standalone backtester runs the unchanged Stage 3 strategy chronologically using historical Binance Spot or Twelve Data forex candles. It never fills missing bars, reuses future candles, combines providers, or places orders. It reports full signal and trade records, configured fees/spread/slippage, hypothetical metrics, data gaps and closures, in-sample/out-of-sample results, and walk-forward folds. The output includes an input data hash; the CLI saves an exact candle snapshot next to its JSON report.

From `backend/`:

```sh
python -m app.backtesting.cli --market crypto --symbol BTC/USDT \
  --start 2025-01-01T00:00:00Z --end 2025-02-01T00:00:00Z \
  --output reports/btc-2025-01.json
```

Use `--market forex --symbol EUR/USD` with server-side `TWELVEDATA_API_KEY`; choose costs explicitly when account-specific values are available. Default costs are documented illustrative assumptions, not observed spreads or actual account fees. Twelve Data range requests may be limited to 5,000 rows and current Basic quota is 8 credits/minute and 800/day; historical intraday availability is provider/account-dependent. Binance paging uses public IP rate limits and returns only Binance Spot history. See [docs/backtesting.md](docs/backtesting.md) for assumptions, dataset/closure limits, metrics, split design, CLI cost flags, and provider references.

## Stage 7C whale intelligence

The opt-in [Stage 7C whale intelligence service](docs/stage7c-whale-intelligence.md) monitors public Hyperliquid trades and cursor-paginated Lighter trades, plus verified tracked-account positions. Hyperliquid tracked-user fills can identify liquidations; Lighter liquidation history is unavailable without provider authorization and is not collected. It is separate from signal generation and strictly read-only. Collection is disabled unless `WHALE_INTELLIGENCE_ENABLED=true`; source coverage, configuration, limitations, and protected storage requirements are documented in the Stage 7C guide. Position lists are limited to tracked accounts and are not exchange-wide leaderboards.

## Stage 7D Signal & News Reliability

See [the Stage 7D guide](docs/stage7d-signal-news-reliability.md) for signal evidence boundaries, contextual news and tracked-account data, stale-feed meaning, and GDELT limitations. News status reports stale collection separately from provider availability; the news page preserves original source URLs and separates publisher timestamps from GDELT observation timestamps.


## Stage 7E End-to-End Integration & Monitoring

The authenticated `GET /health` response summarizes backend/database liveness separately from signal, GDELT, whale-exchange, and on-demand Binance snapshot status. See [the Stage 7E integration and Android local-server guide](docs/stage7e-integration-monitoring.md) for the data-flow map, scheduler recovery boundaries, persistent storage requirements, monitoring semantics, and final Android checklist. The health endpoint is session-protected; it is not an unauthenticated container probe.

## Market universe and continuous collection

The scheduler dynamically discovers the top 100 eligible cryptocurrencies from CoinGecko, maps each coin to a verified Binance Spot pair, and skips coins with no usable pair or duplicate claim. Major forex pairs and gold/silver references use the existing providers. Market metrics (price, 24h change, volume, volatility and estimated liquidity) are derived from the same completed candles the scheduler already fetches and stored in additive tables in the signal database, without a second scheduler or extra provider calls. `GET /market/collection` and `GET /health` expose collection coverage, freshness and cycle status; the Scanner page shows a collection card. See [docs/market-universe-collection.md](docs/market-universe-collection.md).
