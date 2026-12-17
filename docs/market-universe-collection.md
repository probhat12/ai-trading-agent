# Market universe, discovery and continuous collection

BANKRUPT AI analyses three markets: cryptocurrency, selected major forex pairs
and precious metals (gold and silver). All analysis is read-only; the platform
never places a live order.

## Dynamic crypto universe (top 100)

`app/data/crypto_universe.py` builds a cached universe from two public sources:

- CoinGecko `coins/markets` supplies the market-cap ranking (top 100).
- Binance Spot `exchangeInfo` is the only authority on whether a trading pair
  can actually be scanned.

Each CoinGecko coin is mapped to a verified Binance Spot pair using the quote
priority `USDT, USDC, FDUSD, BTC, ETH`. Mapping is safe by construction:

- A coin with no verified trading pair is skipped with an explicit reason.
- Duplicate pair claims are rejected; the higher-ranked coin keeps the pair.
- Non-ASCII or malformed symbols are skipped, never sent to the adapter.
- A failed refresh keeps the last good ranking and marks it `stale`.

Tokenized gold (`XAUT/USDT`) is kept separate from the Twelve Data `XAU/USD`
and `XAG/USD` spot-metal references. The universe refresh interval is 6 hours
and the registry caches both provider responses, so discovery does not add
repeated provider calls.

## Continuous collection in the existing scheduler

There is one scheduler (`SignalScheduler`) with one lease and one cycle lock.
It already downloads completed 1h and 15m candles for every supported asset.
`app/data/market_collection.py` derives market metrics from those same
candles and stores them in additive tables inside the signal database:

- price (latest completed 15m close)
- 24h change percent (completed hourly closes)
- 24h base volume (sum of completed hourly volumes)
- volatility percent (ATR(14) as a percentage of price)
- estimated liquidity in USD (sum of close × volume over the last 24 hours)
- candles timestamp, data age, provider and asset class

No extra provider request is made for collection. Forex pairs whose provider
does not report volume keep `volume_24h` and `liquidity_usd` as `null`; values
are never invented. A failure in one asset or provider is isolated: other
assets still complete the cycle, and collection errors never fail the signal
scan. Provider budgets, caching, rate limits, market-hours checks and data
freshness checks from the existing paths still apply unchanged.

## API and health

- `GET /market/collection?market=crypto|forex|metals&limit=300` returns the
  current collected metrics, per-class coverage and the last collection cycle.
- `GET /health` adds `databases.market_collection` and
  `jobs.market_collection` (`status`, `availability`, counts, freshness).
  Database status continues to use the shared `repository._db()` interface;
  no repository `.path` attribute is assumed.
- `GET /scanner` continues to show per-instrument analysis results. The Scanner
  page also displays a Market Collection card with coverage, collection counts
  and universe support.

## Limits

- Collection reuses scheduler candles, so it updates on the scheduler cycle,
  not on every tick.
- Liquidity is an estimate from reported candle volume, not order-book depth.
- Collection rows are analysis inputs only. They do not create signals and do
  not guarantee any trade outcome.
