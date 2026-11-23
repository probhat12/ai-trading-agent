# Instrument registry and catalogue architecture

Status: design target for later backend/API and Android stages. This document does not add provider calls, catalogue UI, commodity candles, or alter the Stage 3 indicator rules. Stage 3 continues to analyze only the currently configured crypto and forex instruments.

## Separate asset identity, provider listing, and data series

The registry must not use a ticker string as an identity. A canonical Instrument record should contain:

- stable internal instrument_id;
- asset class: Crypto, Forex, Precious Metals, or other Commodity;
- display name, base/quote currency, and optional category/description;
- discovery provider and provider-native identifier;
- availability state, last reference refresh, and any explanatory limitation.

A separate ProviderListing maps that instrument to a concrete provider and source symbol. It should record exchange/venue where relevant, provider instrument identifier, source symbol, quote currency, supported data types/timeframes, last verification time, and entitlement/plan requirement. One canonical asset may have multiple listings, but each listing is an independent series.

Proposed availability states:

- discoverable: catalogue entry exists, no price series has been checked;
- supported: a specific provider listing and required candle timeframes have been verified;
- catalogue_only: metadata exists, but this plan/provider cannot provide eligible prices;
- unsupported: no verified data listing is available;
- delayed or stale: a listing exists but fails the required freshness policy;
- unavailable: provider request failed or is temporarily unavailable.

The API/dashboard should show provider, provider source symbol, market/asset class, base/quote currency, freshness timestamp, and availability reason for every selected instrument.

A data series identity must include at least (provider, provider instrument/source symbol, venue, quote currency, timeframe). Do not append candles from another provider to that series. Provider failover starts a distinct series; strategy analysis must return WAIT if its required timeframes would mix sources. CoinGecko discovery prices are never inserted into Binance OHLCV history.

## Crypto discovery and exchange-pair resolution

Use the CoinGecko API Demo plan for crypto catalogue discovery, not as a replacement for exchange candles:

1. Refresh the Top 100 catalogue from the /coins/markets endpoint with vs_currency=usd, order=market_cap_desc, and per_page=100. Key every result by CoinGecko id; symbol and name are display/search fields only.
2. Search through CoinGecko /search?query=... by name or symbol. Return all plausible matches (including duplicate symbols) with their CoinGecko ID, name, symbol, rank, and contract/platform context where available. The user selects a specific result; never silently select the first symbol match.
3. On selection, resolve that CoinGecko ID to eligible concrete venue listings. For the initial crypto feed, inspect the selected coin's CoinGecko exchange tickers for Binance Spot pairs, filter for supported quote currencies and suitable trading/liquidity metadata, then verify the pair against Binance public exchangeInfo. Preserve both the CoinGecko ID and the exact Binance source symbol (for example, a provider pair such as ASSETUSDT).
4. If there is no unambiguous verified pair, return unsupported or require explicit listing selection. Do not guess a symbol by concatenating the CoinGecko ticker with USDT. Do not use an unrelated Binance asset that shares a ticker.
5. A later provider can add another listing only after its coverage, real candle semantics, freshness, source identity, and free-tier limits are reviewed. Every provider listing remains a separate series.

CoinGecko market-cap lists and search are suitable for discovery. They do not establish that a coin trades on Binance, and aggregated prices are not Binance executable prices.

## Forex and commodity catalogues

Use provider reference data to populate catalogues, then verify each result against that provider's market-data entitlement and supported intervals.

- Forex: Twelve Data /forex_pairs supplies supported currency pairs and base/quote metadata. Keep the current EUR/USD, GBP/USD, USD/JPY, AUD/USD, USD/CAD, and USD/CHF entries as initial defaults; search cached provider reference data by pair/base/quote and verify the selected provider series.
- Precious metals and commodities: Twelve Data /commodities is a daily-updated reference list. Search cached name, symbol, and category fields (or use /symbol_search to refine candidates), then verify against the catalogue and entitlement. Include XAU/USD and XAG/USD when returned; discover additional listings such as WTI, Brent, natural gas, and copper from the provider catalogue rather than hard-coding presumed source symbols. Display the provider's actual symbol and description (some contracts may use non-obvious symbols such as HG1).
- A catalogue result is not proof that a free plan provides its prices. Twelve Data currently lists commodity reference data on Basic, while commodity market data is Grow+; therefore free users can see such entries as catalogue_only, not live/signal-eligible, unless another eligible provider is integrated.
- Alpha Vantage is a possible no-cost source for lower-frequency commodity context: its documented WTI, Brent, natural-gas, copper, and precious-metal endpoints have daily/weekly/monthly history; gold/silver also have a spot endpoint. Its energy history is sourced from EIA/FRED. The free service currently advertises 25 requests/day for most datasets; some endpoints require premium access. This is not a verified 1h/15m candle source for the current strategy, so it must not be presented as intraday signal data. Verify the key's endpoint entitlement and current quota before use.

Adding commodity assets to the registry does not automatically make them strategy eligible. Stage 3 market type/strategy support must be extended in a separate, tested change after a provider can supply valid completed 1h and 15m candles with known source semantics.

## API shape for later stages

Keep discovery behind provider interfaces, for example CryptoCatalogueProvider, ReferenceCatalogueProvider, and ProviderListingResolver. Later REST endpoints can expose:

- GET /instruments?asset_class=...&query=...
- GET /instruments/crypto/top?limit=100
- GET /instruments/crypto/search?query=...
- GET /instruments/{instrument_id}/listings
- POST /watchlist using canonical instrument IDs and an explicit selected listing when needed.

The Android app consumes these normalized records; it does not query CoinGecko or hold provider credentials directly. UI search belongs to the Android stage.

## Caching, refresh, and quota policy

Starting cache policy (backend-owned, configurable, and never a freshness claim about the quote itself):

| Data | Initial refresh/cache | Provider quota notes |
| --- | --- | --- |
| CoinGecko Top 100 | Refresh every 6 hours; serve last good snapshot with its as_of; mark stale after 12 hours | Demo plan currently lists 10,000 calls/month, 100 calls/minute, and freshness from 60 seconds. One list request per refresh is about 120 calls/month. Demo attribution is required. |
| CoinGecko search | Debounce input in app; cache normalized query results for 15 minutes | Search requests count against the same API quota. Cache by normalized query; never cache a user selection as an identity by symbol. |
| CoinGecko coin-to-exchange tickers | Fetch only on selection/resolution; cache 24 hours and revalidate the actual exchange pair | Avoid making one request per coin on every Top 100 refresh. Per-coin tickers are discovery evidence, not a substitute for exchange validation. |
| Binance exchange metadata | Cache verified symbol/status metadata for 12 hours; refresh sooner on a rejected pair | Public endpoint, no API key; continue respecting exchange rate limits and network errors. |
| Twelve Data Forex/commodity reference lists | Refresh once daily and cache 24 hours, including provider refresh timestamp | /forex_pairs and /commodities each cost 1 API credit per request. Basic currently provides 8 credits/minute and an 800-credit/day cap. |
| Price/candle series | Follow each provider's documented update cadence; cache separately by provider listing and timeframe | Do not reuse a stale candle as current. Respect per-plan access, request weight, licensing, and display rights. |

CoinGecko's Demo plan requires a key and attribution; do not assume the keyless public endpoint has the same limits or freshness. Twelve Data Basic currently advertises forex access, but its plan/terms should be checked for permission to display data in an end-user Android app. Twelve Data Basic does not include commodity market prices. Paid market-data plans or dependencies require separate approval before implementation.

## Provider references

- [CoinGecko API pricing and limits](https://www.coingecko.com/en/api/pricing)
- [CoinGecko markets endpoint](https://docs.coingecko.com/reference/coins-markets)
- [CoinGecko search endpoint](https://docs.coingecko.com/reference/search-data)
- [CoinGecko exchange tickers](https://docs.coingecko.com/reference/coins-id-tickers)
- [CoinGecko guidance on ID-based selection and duplicate symbols](https://www.coingecko.com/learn/coingecko-api-troubleshooting-guide-and-solutions)
- [Twelve Data individual pricing and plan access](https://twelvedata.com/pricing)
- [Twelve Data reference catalogues and refresh cadence](https://support.twelvedata.com/en/articles/5620513-how-to-find-all-available-symbols-at-twelve-data)
- [Twelve Data commodity plan and coverage](https://twelvedata.com/commodities)
- [Alpha Vantage commodity endpoint documentation](https://www.alphavantage.co/documentation/)
- [Alpha Vantage API quota guidance](https://www.alphavantage.co/support/)

## Stage 4 backend implementation

The read-only FastAPI service is implemented at `app.main:app` (run with `uvicorn app.main:app`). It exposes `/instruments`, `/instruments/crypto/top`, `/instruments/crypto/search`, `/instruments/crypto/{coin_id}/resolution`, `/instruments/crypto/{coin_id}/listings`, and `/instruments/{instrument_id}`. IDs are provider-qualified; clients should preserve the full CoinGecko ID and use the explicit `provider_symbol` only after resolution. Registry records include provider, market type/category, provider symbol, reference refresh/freshness timestamps, availability reason, and a separate `market_data_available`/`data_status` declaration. The category endpoint supports browse and search across crypto, forex, metals, and commodities; crypto search is enriched with CoinGecko market fields when available. The API does not create candle data or change the Stage 3 strategy/watchlist.

The registry cache is currently process-local: Top 100 six hours (old last-good data is served and marked stale after 12 hours), CoinGecko search 15 minutes per normalized query, CoinGecko tickers 24 hours, Binance exchange metadata 12 hours, and Twelve Data reference lists 24 hours. Restarting the backend drops this cache. CoinGecko calls include `COINGECKO_DEMO_API_KEY` as the `x-cg-demo-api-key` header when configured; without it, public access can be more limited. Search is cached but clients should still debounce. CoinGecko attribution is required wherever its market data is displayed; the API response preserves CoinGecko source identity and the Android client must display attribution. CoinGecko market prices are indicative discovery context only and are never used as candle or strategy prices.

Binance resolution checks CoinGecko's coin-specific Binance ticker listings against Binance `exchangeInfo`, requires the listing's CoinGecko coin ID to match the selected ID, and requires a currently trading Spot symbol. It does not construct pairs from symbols. A separate listings route returns all eligible exact pairs if multiple markets exist, so the client can require an explicit choice. A verified listing means the venue supports the market endpoint; it does not mean a fresh quote is in hand, so the initial `data_status` remains unavailable until a real market-data request establishes freshness. No eligible listing or no verified exchange symbol returns `unsupported`. Binance candles must still be requested from the existing Binance adapter using the resolved exact source pair. Binance prices represent Binance Spot only. This registry does not guarantee that every verified symbol has history at every interval; actual candle requests can still fail or be stale.

Forex results from `/forex_pairs` are marked `discoverable` when in the Twelve Data reference list, while `market_data_available` remains false until a real time-series request succeeds in an entitled account. The six existing majors are retained even if the reference endpoint omits a pair, in which case they are marked unavailable. `TWELVEDATA_API_KEY` is read from the environment and is passed as a request parameter for reference data; do not log request URLs or commit the key. Existing candle requests use the authorization header. Current Basic quotas and endpoint entitlements can change; the registry does not treat catalogue membership as data access.

Metals and commodities from Twelve Data's reference catalogue are `catalogue_only`. Gold and silver remain visible with an explicit unavailable state when the provider reference list does not contain them. Platinum, palladium, WTI, Brent, natural gas, and copper are surfaced when returned by provider data, but not presumed supported from their familiar names. Twelve Data Basic commodity reference data is not commodity price access; no paid plan is configured. Alpha Vantage documentation lists commodity endpoints at daily/weekly/monthly cadence, including WTI, Brent, natural gas, copper, and precious metals. The free tier is limited and endpoint-specific access/quotas must be checked on the key/account; these endpoints do not supply the completed 1h/15m candles required by the current strategy and would create a distinct provider series. They are not integrated. Thus there is no free alternative in this implementation that qualifies for current strategy data; no substitute prices or candles are generated.

The cache is in-memory and not shared between worker processes. External API checks are optional; tests use deterministic fixtures and make no network calls. Never place either provider key in Android code, logs, source control, or public issue reports. CoinGecko attribution must be retained in any client view of its discovery information.
