"""Unified quote engine for crypto and forex.

One normalized :class:`~app.models.quote.Quote` contract is served for both
markets while each provider keeps its existing constraints:

* Binance Spot is public and unmetered; its 24-hour ticker already supplies the
  last price, best bid/ask, and 24-hour percentage change.
* Forex quotes come from Twelve Data through the shared
  :class:`~app.data.twelvedata_runtime.QuotaGovernedForex`, so the weekly FX
  session, the persistent credit budget, and the provider metrics apply before
  any request is issued.

The service owns a short freshness cache and a per-instrument single-flight
task. A provider failure only re-surfaces an earlier quote while it is inside
the stale window, and that quote is explicitly marked ``stale`` with
``is_stale=True``. Older values are replaced by an ``unavailable`` item with no
price, so cached prices are never shown as live.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from app.data.binance_snapshots import BinanceSpotSnapshots
from app.data.candles import ResolvedInstrument, resolve_instrument
from app.data.errors import MarketDataError, ProviderError, RateLimitError
from app.data.provider_budget import BudgetExhausted
from app.data.twelvedata_runtime import MarketClosed, QuotaGovernedForex, forex_runtime
from app.models.market import MarketType
from app.models.quote import Quote, QuoteStatus

UTC = timezone.utc
MAX_QUOTES = 20
CACHE_LIMIT = 128

# A Binance ticker is near-real-time; a Twelve Data free-plan FX quote can be
# delayed by roughly 0.3-2 minutes, so its freshness window is wider.
FRESH_FOR: dict[MarketType, timedelta] = {
    MarketType.CRYPTO: timedelta(seconds=15),
    MarketType.FOREX: timedelta(minutes=5),
}
STALE_FOR: dict[MarketType, timedelta] = {
    MarketType.CRYPTO: timedelta(minutes=5),
    MarketType.FOREX: timedelta(minutes=15),
}

SOURCE_BY_MARKET = {
    MarketType.CRYPTO: "binance_spot",
    MarketType.FOREX: "twelvedata_fx",
}


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _reason(error: Exception) -> str:
    """A stable, non-sensitive explanation for an item-level failure."""
    if isinstance(error, MarketClosed):
        suffix = f" Next open: {error.next_open_at}." if error.next_open_at else ""
        return f"The forex market is closed; no provider request was made.{suffix}"
    if isinstance(error, BudgetExhausted):
        return "The Twelve Data request budget is exhausted; no quote request was made."
    if isinstance(error, RateLimitError):
        return "The provider rate limited the quote request."
    if isinstance(error, ProviderError):
        return f"The provider returned an error ({type(error).__name__})."
    if isinstance(error, ValueError):
        return "The quote provider is unavailable or not configured."
    if isinstance(error, (OSError, TimeoutError, asyncio.TimeoutError)):
        return "The quote provider could not be reached."
    return f"The quote provider failed ({type(error).__name__})."


class QuoteService:
    """Provider-neutral quote access with freshness caching and coalescing."""

    def __init__(
        self,
        *,
        binance=None,
        forex: QuotaGovernedForex | None = None,
        clock=None,
        fresh_for: dict[MarketType, timedelta] | None = None,
        stale_for: dict[MarketType, timedelta] | None = None,
        cache_limit: int = CACHE_LIMIT,
    ) -> None:
        self._binance = binance
        self._forex = forex
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fresh_for = dict(fresh_for or FRESH_FOR)
        self._stale_for = dict(stale_for or STALE_FOR)
        self._cache: OrderedDict[tuple[str, MarketType], Quote] = OrderedDict()
        self._cache_limit = cache_limit
        # Single-flight state. Tests may call the same service from several
        # short-lived event loops, so the lock is rebuilt when the loop changes.
        self._flight_loop: asyncio.AbstractEventLoop | None = None
        self._flight_lock: asyncio.Lock | None = None
        self._inflight: dict[tuple[str, MarketType], asyncio.Task] = {}

    @property
    def binance(self) -> BinanceSpotSnapshots:
        if self._binance is None:
            self._binance = BinanceSpotSnapshots()
        return self._binance

    @property
    def forex(self) -> QuotaGovernedForex:
        # Shared with the scheduler and candle service: the same persistent
        # budget and session gate meter every forex request.
        if self._forex is None:
            self._forex = forex_runtime()
        return self._forex

    async def get_quotes(
        self,
        raw_symbols: list[str] | tuple[str, ...],
        *,
        market: str | None = None,
        now: datetime | None = None,
    ) -> list[Quote]:
        """Resolve, validate, and fetch up to ``MAX_QUOTES`` unique symbols.

        An invalid identifier rejects the whole request before any provider is
        called. Provider failures are reported per item so one market cannot
        hide the other's quotes.
        """
        if not raw_symbols:
            raise ValueError("provide at least one symbol")
        if len(raw_symbols) > MAX_QUOTES:
            raise ValueError(f"request at most {MAX_QUOTES} symbols")
        instruments: list[ResolvedInstrument] = []
        seen: set[tuple[str, MarketType]] = set()
        for raw_symbol in raw_symbols:
            instrument = resolve_instrument(raw_symbol, market)
            key = (instrument.instrument_id, instrument.market_type)
            if key in seen:
                continue
            seen.add(key)
            instruments.append(instrument)
        current = (now or self._clock()).astimezone(UTC)
        return list(await asyncio.gather(*(self._one(instrument, current) for instrument in instruments)))

    async def get_quote(
        self,
        raw_symbol: str,
        *,
        market: str | None = None,
        now: datetime | None = None,
    ) -> Quote:
        quotes = await self.get_quotes([raw_symbol], market=market, now=now)
        return quotes[0]

    def _flight_lock_for_running_loop(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._flight_loop is not loop:
            self._flight_loop = loop
            self._flight_lock = asyncio.Lock()
            self._inflight = {}
        return self._flight_lock

    def _release_flight(self, key: tuple[str, MarketType], task: asyncio.Task) -> None:
        self._inflight.pop(key, None)
        if not task.cancelled():
            task.exception()  # mark retrieved; followers may already be gone

    async def _one(self, instrument: ResolvedInstrument, now: datetime) -> Quote:
        key = (instrument.instrument_id, instrument.market_type)
        cached = self._fresh_cached(key, instrument, now)
        if cached is not None:
            return cached
        async with self._flight_lock_for_running_loop():
            # Re-check under the lock: a leader may have filled the cache while
            # this caller was waiting.
            cached = self._fresh_cached(key, instrument, now)
            if cached is not None:
                return cached
            task = self._inflight.get(key)
            if task is None:
                task = asyncio.ensure_future(self._fetch_quote(instrument, now))
                self._inflight[key] = task
                task.add_done_callback(
                    lambda done, flight=key: self._release_flight(flight, done))
        # Shield keeps the shared task alive if the leading caller is cancelled.
        return await asyncio.shield(task)

    def _quote_age(self, quote: Quote, now: datetime) -> float | None:
        if quote.received_at is None:
            return None
        age = (now - quote.received_at).total_seconds()
        if quote.timestamp is not None:
            age = max(age, (now - quote.timestamp).total_seconds())
        return max(0.0, age)

    def _fresh_cached(self, key: tuple[str, MarketType],
                      instrument: ResolvedInstrument, now: datetime) -> Quote | None:
        quote = self._cache.get(key)
        if quote is None:
            return None
        age = self._quote_age(quote, now)
        if age is None or age > self._fresh_for[instrument.market_type].total_seconds():
            return None
        self._cache.move_to_end(key)
        return quote

    def _stale_cached(self, key: tuple[str, MarketType],
                      instrument: ResolvedInstrument, now: datetime) -> Quote | None:
        quote = self._cache.get(key)
        if quote is None:
            return None
        age = self._quote_age(quote, now)
        if age is None or age > self._stale_for[instrument.market_type].total_seconds():
            self._cache.pop(key, None)
            return None
        return quote

    def _store(self, key: tuple[str, MarketType], quote: Quote) -> None:
        if key not in self._cache and len(self._cache) >= self._cache_limit:
            self._cache.popitem(last=False)
        self._cache[key] = quote
        self._cache.move_to_end(key)

    async def _fetch_quote(self, instrument: ResolvedInstrument, now: datetime) -> Quote:
        key = (instrument.instrument_id, instrument.market_type)
        try:
            quote = await self._load(instrument, now)
        except Exception as error:
            cached = self._stale_cached(key, instrument, now)
            if cached is not None:
                age = self._quote_age(cached, now) or 0.0
                return cached.model_copy(update={
                    "status": QuoteStatus.STALE,
                    "is_stale": True,
                    "reason": f"{_reason(error)} Showing the last quote received "
                              f"{int(age)} seconds ago.",
                })
            return Quote(
                symbol=instrument.symbol,
                market=instrument.market_type,
                source=SOURCE_BY_MARKET[instrument.market_type],
                is_stale=True,
                status=QuoteStatus.UNAVAILABLE,
                reason=_reason(error),
            )
        quote = quote.model_copy(update={
            "status": QuoteStatus.LIVE, "is_stale": False, "reason": None,
        })
        self._store(key, quote)
        return quote

    async def _load(self, instrument: ResolvedInstrument, now: datetime) -> Quote:
        source = SOURCE_BY_MARKET[instrument.market_type]
        if instrument.market_type is MarketType.CRYPTO:
            snapshots = await self.binance.fetch([instrument.wire_symbol], now=now)
            snapshot = snapshots.get(instrument.wire_symbol)
            if snapshot is None:
                raise ProviderError("Binance did not return the requested ticker")
            return Quote(
                symbol=instrument.symbol,
                market=MarketType.CRYPTO,
                price=snapshot.last_price,
                bid=snapshot.bid_price,
                ask=snapshot.ask_price,
                change_pct=snapshot.price_change_percent_24h,
                source=source,
                timestamp=snapshot.provider_timestamp,
                received_at=snapshot.fetched_at,
                is_stale=False,
                status=QuoteStatus.LIVE,
            )
        provider_quote = await self.forex.fetch_quote(instrument.symbol, now=now)
        return Quote(
            symbol=instrument.symbol,
            market=MarketType.FOREX,
            price=provider_quote.price,
            bid=provider_quote.bid,
            ask=provider_quote.ask,
            change_pct=provider_quote.change_pct,
            source=source,
            timestamp=provider_quote.timestamp,
            received_at=provider_quote.received_at,
            is_stale=False,
            status=QuoteStatus.LIVE,
        )

    async def aclose(self) -> None:
        if self._binance is not None:
            await self._binance.aclose()
        # The shared forex governor belongs to the application; do not close it.


__all__ = ["MAX_QUOTES", "QuoteService", "FRESH_FOR", "STALE_FOR"]
