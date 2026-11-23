# AI Trading Signal Agent

A market analysis and notification application for cryptocurrency and forex. It produces informational LONG, SHORT, or WAIT signals from completed market candles. It does not place trades, connect to exchange accounts, or access user funds.

## Project status

- Stage 1 — repository foundation: complete.
- Stage 2 — crypto and forex market-data adapters: implemented; offline tests pass. No technical indicators, strategy, or signal generation is implemented yet.
- Stage 3 onward: not started.

## Market-data providers

### Cryptocurrency: Binance Spot public market data

The adapter uses Binance's public market-data-only REST host (`data-api.binance.vision`) for OHLCV klines and the public Spot WebSocket kline stream (`stream.binance.com`). It does not use account endpoints, API keys, order endpoints, or trading permissions. WebSocket messages include updates to the still-forming candle; these are marked `is_closed=false`. REST requests default to completed candles only. Consumers must retain that distinction.

Binance provides centralized exchange Spot candles, not a consolidated crypto-market price. Availability and latency depend on Binance and network connectivity. Rate limits are IP-based; the adapter honors `Retry-After` for HTTP 418/429 responses and retries transient network failures a bounded number of times. The stream reconnects with exponential backoff. A disconnection can leave a data gap, which the batch normalizer reports; it never fabricates candles to fill it.

### Forex: Twelve Data

Set `TWELVEDATA_API_KEY` (or pass a key explicitly) to use the Twelve Data time-series adapter. The Basic plan currently advertises forex access with an 800-request-per-day quota; calls also consume per-minute credits. The provider's REST candle latency documentation currently describes typical post-close availability of roughly 0.3–2 minutes, varying by instrument; treat these as delayed provider candles and verify actual `received_at` freshness. Check your account plan and the provider's terms before deployment because quotas, freshness, entitlements, and licensing may change.

Twelve Data is an independent data provider, not a broker. Its FX prices are provider-supplied quotes and are not represented as executable prices from a particular broker. The adapter stamps each candle with the provider, UTC interval timestamps, and local receipt time. It marks unfinished intervals and excludes them by default. Forex has no centralized traded volume, so volume is `null` unless the provider actually supplies a value. Missing time buckets are not labeled as missing because weekends, holidays, and provider cadence can create expected gaps; no candles are synthesized. A freshness threshold can be supplied to reject stale results.

OANDA v20 is a documented alternative with bid, ask, and midpoint candle components and explicit completed-candle flags. It requires an OANDA account identifier and bearer token, so it is not the default free, low-friction provider. No OANDA connector is included in this stage.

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
2. Crypto and forex data adapters and parsing tests — current.
3. Indicators, multi-timeframe strategy, and signal calculation tests.
4. Signal persistence, Telegram notifications, and API.
5. Flutter dashboard and backend integration.
6. CI workflows and APK build.
7. Independent backend deployment and forward testing.
