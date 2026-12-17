"""Cached discovery and explicit provider-listing resolution.

Reference prices from CoinGecko are discovery metadata only and never candles.
"""
from __future__ import annotations
import asyncio
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote
from app.models.instruments import AssetClass, Availability, CoinMarket, Instrument
from .http import AsyncJSONClient

CG_MARKETS = "https://api.coingecko.com/api/v3/coins/markets"
CG_SEARCH = "https://api.coingecko.com/api/v3/search"
CG_TICKERS = "https://api.coingecko.com/api/v3/coins/{id}/tickers"
BINANCE_INFO = "https://data-api.binance.vision/api/v3/exchangeInfo"
TD_FOREX = "https://api.twelvedata.com/forex_pairs"
TD_COMMODITIES = "https://api.twelvedata.com/commodities"

class TTLCache:
    """Small process-local cache; failed refreshes never overwrite last good data."""
    def __init__(self): self.values: dict[str, tuple[datetime, Any]] = {}
    def get(self, key: str, ttl: timedelta, now: datetime) -> Any | None:
        item = self.values.get(key)
        return item[1] if item and now - item[0] < ttl else None
    def put(self, key: str, value: Any, now: datetime) -> None: self.values[key] = (now, value)
    def last(self, key: str) -> tuple[datetime, Any] | None: return self.values.get(key)

class InstrumentRegistry:
    def __init__(self, *, http_client=None, coingecko_api_key: str | None = None, twelvedata_api_key: str | None = None):
        # Discovery lists can be large; one retry and a short deadline keep a
        # cold start bounded while cached refreshes stay fast.
        self.http = http_client or AsyncJSONClient(timeout=10.0, max_retries=1, backoff_cap=2.0, deadline_seconds=25.0)
        self.owns_http = http_client is None
        self.cg_key = coingecko_api_key or os.getenv("COINGECKO_DEMO_API_KEY")
        self.td_key = twelvedata_api_key or os.getenv("TWELVEDATA_API_KEY")
        self.cache = TTLCache()
        # Concurrent cold reads of the same cache key share one provider call.
        self._inflight: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Task]] = {}

    def _cg_headers(self):
        return {"x-cg-demo-api-key": self.cg_key} if self.cg_key else None

    async def _fetch(self, key: str, url: str, *, params: dict, ttl: timedelta, headers, current: datetime):
        value = await self.http.get_json(url, params=params, headers=headers)
        self.cache.put(key, value, current)
        return value

    async def _get(self, key: str, url: str, *, params: dict, ttl: timedelta, headers=None, now=None):
        current = now or datetime.now(timezone.utc)
        cached = self.cache.get(key, ttl, current)
        if cached is not None: return cached
        loop = asyncio.get_running_loop()
        entry = self._inflight.get(key)
        if entry is not None and entry[0] is loop and not entry[1].done():
            # A concurrent caller is already fetching this key; reuse its result.
            return await asyncio.shield(entry[1])
        task = asyncio.create_task(self._fetch(
            key, url, params=params, ttl=ttl, headers=headers, current=current))
        self._inflight[key] = (loop, task)
        def _cleanup(done, flight_key=key, flight_loop=loop):
            try:
                done.exception()
            except BaseException:
                pass
            active = self._inflight.get(flight_key)
            if active is not None and active[0] is flight_loop and active[1] is done:
                self._inflight.pop(flight_key, None)
        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def crypto_top(self, *, now=None) -> list[Instrument]:
        current = now or datetime.now(timezone.utc)
        try:
            data = await self._get("cg:top100", CG_MARKETS, params={"vs_currency":"usd", "order":"market_cap_desc", "per_page":100, "page":1, "sparkline":"false"}, ttl=timedelta(hours=6), headers=self._cg_headers(), now=current)
            rows = [CoinMarket.model_validate(row) for row in data]
            rows.sort(key=lambda c: (c.market_cap_rank is None, c.market_cap_rank or 10**9))
            return [self._coin(c, current) for c in rows]
        except Exception:
            previous = self.cache.last("cg:top100")
            if not previous: raise
            asof, data = previous
            age = current-asof
            return [self._coin(CoinMarket.model_validate(row), asof, stale=age > timedelta(hours=12)) for row in data]

    def _coin(self, c: CoinMarket, refreshed: datetime, stale=False) -> Instrument:
        return Instrument(instrument_id=f"coingecko:{c.id}", asset_class=AssetClass.CRYPTO, name=c.name, symbol=c.symbol.upper(), rank=c.market_cap_rank, market_cap=c.market_cap, current_price=c.current_price, volume_24h=c.total_volume, change_24h_percent=c.price_change_percentage_24h, image_url=c.image, provider="coingecko", availability=Availability.STALE if stale else Availability.DISCOVERABLE, availability_reason="CoinGecko discovery only; resolve a verified Binance Spot pair for candles." if not stale else "Last good CoinGecko snapshot is older than 12 hours.", data_status="indicative" if c.current_price is not None else "unavailable", last_reference_refresh=refreshed, freshness_at=refreshed)

    async def crypto_search(self, query: str, *, now=None) -> list[Instrument]:
        q = query.strip()
        if not q: return []
        key = "cg:search:" + q.casefold()
        data = await self._get(key, CG_SEARCH, params={"query":q}, ttl=timedelta(minutes=15), headers=self._cg_headers(), now=now)
        coins = data.get("coins", []) if isinstance(data, dict) else []
        # Search results retain duplicate symbols and are keyed by CoinGecko id.
        # Search is discovery only. Avoid a second optional markets request here:
        # enrichment could add multiple provider timeouts to a successful search.
        refreshed = now or datetime.now(timezone.utc)
        results=[]
        for c in coins:
            if not c.get("id"): continue
            results.append(Instrument(instrument_id=f"coingecko:{c['id']}", asset_class=AssetClass.CRYPTO, name=c.get("name", ""), symbol=c.get("symbol", "").upper(), rank=c.get("market_cap_rank"), image_url=c.get("large"), provider="coingecko", availability=Availability.DISCOVERABLE, availability_reason="CoinGecko search result; exchange support has not yet been verified.", data_status="unavailable", last_reference_refresh=refreshed))
        return results

    async def resolve_crypto(self, coin_id: str, *, now=None) -> Instrument:
        if not coin_id or "/" in coin_id or coin_id.startswith("coingecko:"): coin_id = coin_id.removeprefix("coingecko:")
        current = now or datetime.now(timezone.utc)
        key = f"cg:ticker:{coin_id}"
        tickers = await self._get(key, CG_TICKERS.format(id=quote(coin_id, safe="")), params={"order":"volume_desc", "page":1}, ttl=timedelta(hours=24), headers=self._cg_headers(), now=current)
        entries = tickers.get("tickers", []) if isinstance(tickers, dict) else []
        candidates = []
        for t in entries:
            market = t.get("market", {}) or {}
            base, quote_asset = (t.get("base", "").upper(), t.get("target", "").upper())
            symbol = (t.get("coin_id") or "")
            if market.get("identifier", "").casefold() == "binance" and t.get("coin_id", coin_id) == coin_id and base and quote_asset in {"USDT", "USDC", "BTC", "ETH"}:
                candidates.append((base + quote_asset, f"{base}/{quote_asset}"))
        if not candidates:
            return Instrument(instrument_id=f"coingecko:{coin_id}", asset_class=AssetClass.CRYPTO, name=coin_id, symbol=coin_id.upper(), provider="coingecko", availability=Availability.UNSUPPORTED, availability_reason="No eligible Binance Spot listing was found in CoinGecko exchange tickers.")
        symbols = await self._get("binance:exchangeInfo", BINANCE_INFO, params={}, ttl=timedelta(hours=12), now=current)
        valid = {item.get("symbol") for item in symbols.get("symbols", []) if item.get("status") == "TRADING" and item.get("isSpotTradingAllowed", True)}
        matches = [(wire, display) for wire, display in candidates if wire in valid]
        if not matches:
            return Instrument(instrument_id=f"coingecko:{coin_id}", asset_class=AssetClass.CRYPTO, name=coin_id, symbol=coin_id.upper(), provider="binance_spot", availability=Availability.UNSUPPORTED, availability_reason="CoinGecko showed no candidate that Binance exchangeInfo verifies as a trading Spot pair.")
        # Multiple verified markets require explicit selection; do not silently choose.
        if len({m[0] for m in matches}) != 1:
            return Instrument(instrument_id=f"coingecko:{coin_id}", asset_class=AssetClass.CRYPTO, name=coin_id, symbol=coin_id.upper(), provider="binance_spot", availability=Availability.DISCOVERABLE, availability_reason="Multiple verified Binance pairs exist; explicit listing selection is required.")
        wire, display = matches[0]
        return Instrument(instrument_id=f"coingecko:{coin_id}", asset_class=AssetClass.CRYPTO, name=coin_id, symbol=coin_id.upper(), base=display.split("/")[0], quote=display.split("/")[1], provider="binance_spot", provider_symbol=display, availability=Availability.SUPPORTED, availability_reason="Verified against Binance Spot exchangeInfo.", market_data_available=True, data_status="unavailable", last_reference_refresh=current, freshness_at=None)

    async def crypto_listings(self, coin_id: str, *, now=None) -> list[Instrument]:
        """Return all exact coin-ID Binance Spot listings that pass exchangeInfo."""
        coin_id = coin_id.removeprefix("coingecko:")
        current = now or datetime.now(timezone.utc)
        key = f"cg:ticker:{coin_id}"
        tickers = await self._get(key, CG_TICKERS.format(id=quote(coin_id, safe="")), params={"order":"volume_desc", "page":1}, ttl=timedelta(hours=24), headers=self._cg_headers(), now=current)
        candidates = set()
        for ticker in tickers.get("tickers", []) if isinstance(tickers, dict) else []:
            base, quote_asset = str(ticker.get("base", "")).upper(), str(ticker.get("target", "")).upper()
            if ticker.get("coin_id", coin_id) == coin_id and (ticker.get("market") or {}).get("identifier", "").casefold() == "binance" and base and quote_asset in {"USDT", "USDC", "BTC", "ETH"}:
                candidates.add((base + quote_asset, f"{base}/{quote_asset}"))
        if not candidates: return []
        info = await self._get("binance:exchangeInfo", BINANCE_INFO, params={}, ttl=timedelta(hours=12), now=current)
        listed = {row.get("symbol") for row in info.get("symbols", []) if row.get("status") == "TRADING" and row.get("isSpotTradingAllowed", True)}
        return [Instrument(instrument_id=f"coingecko:{coin_id}", asset_class=AssetClass.CRYPTO, name=coin_id, symbol=coin_id.upper(), base=display.split("/")[0], quote=display.split("/")[1], provider="binance_spot", provider_symbol=display, availability=Availability.SUPPORTED, availability_reason="Verified against Binance Spot exchangeInfo; quote freshness requires an actual candle/market-data request.", market_data_available=True, data_status="unavailable", last_reference_refresh=current) for wire, display in sorted(candidates) if wire in listed]

    async def binance_spot_symbols(self, *, now=None) -> set[str]:
        """Verified currently-trading Binance Spot wire symbols."""
        current = now or datetime.now(timezone.utc)
        info = await self._get("binance:exchangeInfo", BINANCE_INFO, params={}, ttl=timedelta(hours=12), now=current)
        return {str(row.get("symbol")) for row in info.get("symbols", [])
                if row.get("status") == "TRADING" and row.get("isSpotTradingAllowed", True) and row.get("symbol")}

    async def tokenized_metals(self, *, now=None) -> list[Instrument]:
        """Tokenized precious metals that resolve to a verified Binance Spot pair.

        XAUT/USDT is intentionally separate from the Twelve Data XAU/USD reference:
        one is an exchange-traded token, the other a spot metal reference series.
        """
        current = now or datetime.now(timezone.utc)
        try:
            listed = await self.binance_spot_symbols(now=current)
            supported = "XAUTUSDT" in listed
            return [Instrument(
                instrument_id="binance:XAUT-USDT", asset_class=AssetClass.METALS,
                name="Tether Gold (tokenized gold)", symbol="XAUT/USDT",
                base="XAUT", quote="USDT", provider="binance_spot",
                provider_symbol="XAUT/USDT" if supported else None,
                availability=Availability.SUPPORTED if supported else Availability.UNSUPPORTED,
                availability_reason=("Verified against Binance Spot exchangeInfo. Tokenized gold is distinct from Twelve Data XAU/USD."
                                     if supported else
                                     "XAUT/USDT is not a currently trading Binance Spot pair; it is excluded from scans."),
                market_data_available=supported, data_status="unavailable",
                last_reference_refresh=current)]
        except Exception:
            return [Instrument(
                instrument_id="binance:XAUT-USDT", asset_class=AssetClass.METALS,
                name="Tether Gold (tokenized gold)", symbol="XAUT/USDT",
                base="XAUT", quote="USDT", provider="binance_spot",
                availability=Availability.UNAVAILABLE,
                availability_reason="Binance Spot listing verification is unavailable; XAUT is not assumed supported.",
                market_data_available=False, data_status="unavailable",
                last_reference_refresh=current)]

    async def forex_catalogue(self, *, now=None) -> list[Instrument]:
        current = now or datetime.now(timezone.utc)
        defaults = [("EUR/USD","Euro / US Dollar"),("GBP/USD","British Pound / US Dollar"),("USD/JPY","US Dollar / Japanese Yen"),("AUD/USD","Australian Dollar / US Dollar"),("USD/CAD","US Dollar / Canadian Dollar"),("USD/CHF","US Dollar / Swiss Franc")]
        if not self.td_key:
            return [self._fx(pair,name,current,Availability.UNAVAILABLE,"Twelve Data reference catalogue requires TWELVEDATA_API_KEY.") for pair,name in defaults]
        data = await self._get("td:forex", TD_FOREX, params={"apikey":self.td_key}, ttl=timedelta(hours=24), now=current)
        rows = data.get("data", []) if isinstance(data,dict) else []
        indexed = {str(x.get("symbol","")).replace("_","/").upper():x for x in rows}
        out=[]
        for pair,name in defaults:
            row=indexed.get(pair)
            out.append(self._fx(pair, f"{row.get('currency_base', pair.split('/')[0])} / {row.get('currency_quote', pair.split('/')[1])}" if row else name,current, Availability.DISCOVERABLE if row else Availability.UNAVAILABLE, "Twelve Data reference-listed; candle access must be confirmed by an actual time-series response." if row else "Pair not present in the current Twelve Data reference response."))
        for pair,row in indexed.items():
            if pair not in {p for p,_ in defaults}:
                out.append(self._fx(pair,f"{row.get('currency_base', pair.split('/')[0])} / {row.get('currency_quote', pair.split('/')[1])}",current,Availability.DISCOVERABLE,"Reference-listed; actual candle entitlement has not been verified."))
        return out

    def _fx(self,pair,name,current,state,reason):
        base,quote=pair.split("/") if "/" in pair else (pair,None)
        return Instrument(instrument_id=f"forex:{pair.replace('/','-')}",asset_class=AssetClass.FOREX,name=str(name),symbol=pair,base=base,quote=quote,provider="twelvedata",provider_symbol=pair,availability=state,availability_reason=reason,market_data_available=False,data_status="unavailable",last_reference_refresh=current)

    async def commodities_catalogue(self, *, now=None) -> list[Instrument]:
        current=now or datetime.now(timezone.utc)
        focus=("gold","xau","silver","xag","platinum","xpt","palladium","xpd","wti","brent","crude","natural gas","copper")
        if not self.td_key:
            return [Instrument(instrument_id=f"twelvedata:{symbol}", asset_class=AssetClass.METALS, name=name, symbol=symbol, provider="twelvedata", availability=Availability.UNAVAILABLE, availability_reason="Required metal; TWELVEDATA_API_KEY is not configured, so catalogue and market-data availability cannot be checked.", market_data_available=False, data_status="unavailable", last_reference_refresh=current) for symbol, name in (("XAU/USD", "Gold"), ("XAG/USD", "Silver"))]
        data=await self._get("td:commodities",TD_COMMODITIES,params={"apikey":self.td_key},ttl=timedelta(hours=24),now=current)
        rows=data.get("data",[]) if isinstance(data,dict) else []
        results=[]
        for row in rows:
            name=str(row.get("name") or row.get("symbol") or "")
            sym=str(row.get("symbol") or "")
            if not any(term in (name+" "+sym).casefold() for term in focus): continue
            metal=any(term in (name+" "+sym).casefold() for term in ("gold","xau","silver","xag","platinum","xpt","palladium","xpd"))
            results.append(Instrument(instrument_id=f"twelvedata:{sym}",asset_class=AssetClass.METALS if metal else AssetClass.COMMODITIES,name=name,symbol=sym,provider="twelvedata",provider_symbol=sym,availability=Availability.CATALOGUE_ONLY,availability_reason="Twelve Data Basic commodity reference catalogue only; market-data access requires a higher plan and is not enabled.",data_status="unavailable",market_data_available=False,last_reference_refresh=current))
        # Required spot metal references remain visible even when Twelve Data's
        # current reference response omits them; that absence is explicit.
        listed = {item.symbol.casefold() for item in results}
        for symbol, name in (("XAU/USD", "Gold"), ("XAG/USD", "Silver")):
            if symbol.casefold() not in listed and not any(name.casefold() in item.name.casefold() for item in results):
                results.append(Instrument(instrument_id=f"twelvedata:{symbol}", asset_class=AssetClass.METALS, name=name, symbol=symbol, provider="twelvedata", provider_symbol=None, availability=Availability.UNAVAILABLE, availability_reason="Required metal instrument; no matching entry was returned by the current Twelve Data reference catalogue.", data_status="unavailable", market_data_available=False, last_reference_refresh=current))
        return results

    async def aclose(self):
        if self.owns_http: await self.http.aclose()
