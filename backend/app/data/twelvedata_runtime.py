"""Quota-governed, duplicate-suppressing Twelve Data access for live signal paths.

Every live caller gets the shared :class:`QuotaGovernedForex` instead of building
a raw ``TwelveDataForex``. The governor:
* refuses to request while the weekly FX session is closed;
* serves a still-current completed candle batch from cache instead of re-requesting;
* reserves one credit from the centralized budget before each outbound call;
* records counters that ``/health`` exposes.

The Binance adapter is never wrapped, so crypto analysis is unaffected by forex
quotas, closures or budget exhaustion.
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone

from app.data.errors import ProviderError
from app.data.market_hours import forex_market_state, is_forex_open
from app.data.provider_budget import BudgetExhausted, ProviderBudget, budget_enabled, default_budget
from app.models.market import timeframe_delta

UTC = timezone.utc
CACHE_LIMIT = 64


class MarketClosed(ProviderError):
    """The forex session is closed; no provider request was issued."""

    def __init__(self, *, next_open_at: str | None = None,
                 message: str = "The forex market is closed; no provider request was made."):
        super().__init__(message)
        self.next_open_at = next_open_at


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().casefold()
    if value in {"true", "1", "yes"}:
        return True
    if value in {"false", "0", "no"}:
        return False
    raise ValueError(f"{name} must be true or false")


def market_hours_enabled() -> bool:
    return _env_flag("FOREX_MARKET_HOURS_ENABLED", True)


def completed_window_end(timeframe: str, now: datetime) -> datetime:
    """End timestamp of the most recent completed ``timeframe`` interval."""
    step = int(timeframe_delta(timeframe).total_seconds())
    exact = int(now.astimezone(UTC).timestamp())
    return datetime.fromtimestamp(exact - exact % step, tz=UTC)


class ForexMetrics:
    """In-process counters describing governor behaviour, not provider health."""

    def __init__(self) -> None:
        self.requests = 0
        self.cache_hits = 0
        self.coalesced = 0
        self.budget_denied = 0
        self.market_closed_skips = 0
        self.failures = 0
        self.last_request_at: str | None = None
        self.last_error_type: str | None = None

    def as_dict(self) -> dict:
        return {
            "requests": self.requests,
            "cache_hits": self.cache_hits,
            "coalesced": self.coalesced,
            "budget_denied": self.budget_denied,
            "market_closed_skips": self.market_closed_skips,
            "failures": self.failures,
            "last_request_at": self.last_request_at,
            "last_error_type": self.last_error_type,
        }


class QuotaGovernedForex:
    """Adapter-shaped wrapper that meters, caches and gates forex requests."""

    def __init__(
        self,
        *,
        budget: ProviderBudget | None = None,
        provider_factory=None,
        metrics: ForexMetrics | None = None,
        enforce_market_hours: bool | None = None,
        cache: dict | None = None,
        shared: bool = False,
        clock=None,
    ):
        self._budget = budget
        self._provider_factory = provider_factory
        self._provider_instance = None
        self.metrics = metrics or ForexMetrics()
        self._enforce_market_hours = (market_hours_enabled() if enforce_market_hours is None
                                      else enforce_market_hours)
        self._cache = cache if cache is not None else {}
        self._shared = shared
        self._clock = clock or (lambda: datetime.now(UTC))
        # Single-flight state. Tests call the same governor from several short-lived
        # event loops, so the lock is rebuilt whenever the running loop changes.
        self._flight_loop: asyncio.AbstractEventLoop | None = None
        self._flight_lock: asyncio.Lock | None = None
        self._inflight: dict[tuple, asyncio.Task] = {}

    @staticmethod
    def _default_provider_factory():
        from app.data.twelvedata import TwelveDataForex
        return TwelveDataForex()

    def _provider(self):
        if self._provider_instance is None:
            factory = self._provider_factory or self._default_provider_factory
            self._provider_instance = factory() if callable(factory) else factory
        return self._provider_instance

    @staticmethod
    def _cache_key(symbol: str, timeframe: str, outputsize: int) -> tuple[str, str, int]:
        # ``outputsize`` is part of the key: a 200-candle analysis batch must never
        # be served to a lifecycle replay that asked for 1000 candles.
        return (str(symbol).upper(), str(timeframe), int(outputsize))

    def _flight_lock_for_running_loop(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._flight_loop is not loop:
            self._flight_loop = loop
            self._flight_lock = asyncio.Lock()
            self._inflight = {}
        return self._flight_lock

    def _release_flight(self, key: tuple, task: asyncio.Task) -> None:
        self._inflight.pop(key, None)
        if not task.cancelled():
            task.exception()  # mark retrieved; followers may already be gone

    def _cached_batch(self, symbol: str, timeframe: str, outputsize: int, now: datetime):
        entry = self._cache.get(self._cache_key(symbol, timeframe, outputsize))
        if entry is None:
            return None
        batch, stored_at, window_end = entry
        if not getattr(batch, "candles", ()):
            return None
        window = completed_window_end(timeframe, now)
        if window_end < window:
            return None
        if (now - stored_at) >= timeframe_delta(timeframe):
            return None
        if batch.candles[-1].close_time < window:
            return None
        return batch

    def _store(self, symbol: str, timeframe: str, outputsize: int, batch, now: datetime) -> None:
        key = self._cache_key(symbol, timeframe, outputsize)
        if key not in self._cache and len(self._cache) >= CACHE_LIMIT:
            self._cache.pop(next(iter(self._cache)))
        self._cache[key] = (batch, now, completed_window_end(timeframe, now))

    async def fetch_candles(
        self,
        symbol: str,
        timeframe: str = "15m",
        *,
        outputsize: int = 100,
        completed_only: bool = True,
        max_age=None,
        now: datetime | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
    ):
        current = (now or self._clock()).astimezone(UTC)
        if self._enforce_market_hours and not is_forex_open(current):
            self.metrics.market_closed_skips += 1
            raise MarketClosed(next_open_at=forex_market_state(current)["next_open_at"])
        ranged = start_at is not None or end_at is not None
        cacheable = completed_only and not ranged
        key = self._cache_key(symbol, timeframe, outputsize)
        request = dict(outputsize=outputsize, completed_only=completed_only, max_age=max_age,
                       now=now, start_at=start_at, end_at=end_at, current=current,
                       cacheable=cacheable)
        if not cacheable:
            # Ranged batches are unique per call, so they are neither cached nor
            # coalesced; they still reserve a credit because they hit the provider.
            return await self._request(symbol, timeframe, **request)
        cached = self._cached_batch(symbol, timeframe, outputsize, current)
        if cached is not None:
            self.metrics.cache_hits += 1
            return cached
        async with self._flight_lock_for_running_loop():
            # Re-check under the lock: a leader may have filled the cache between the
            # unlocked lookup above and this point.
            cached = self._cached_batch(symbol, timeframe, outputsize, current)
            if cached is not None:
                self.metrics.cache_hits += 1
                return cached
            task = self._inflight.get(key)
            if task is None:
                task = asyncio.ensure_future(self._request(symbol, timeframe, **request))
                self._inflight[key] = task
                task.add_done_callback(lambda done, flight=key: self._release_flight(flight, done))
            else:
                # Identical request already in flight: join it, spend no extra credit.
                self.metrics.coalesced += 1
        # Shielding keeps the shared task alive if the caller that created it is
        # cancelled, so the remaining joiners still receive the batch.
        return await asyncio.shield(task)

    async def _request(self, symbol: str, timeframe: str, *, outputsize: int, completed_only: bool,
                       max_age, now, start_at, end_at, current: datetime,
                       cacheable: bool):
        """The only place that spends a credit: one reservation per provider attempt."""
        if self._budget is not None:
            try:
                self._budget.reserve(1, now=current)
            except BudgetExhausted:
                self.metrics.budget_denied += 1
                raise
        try:
            batch = await asyncio.wait_for(
                self._provider().fetch_candles(
                    symbol, timeframe, outputsize=outputsize, completed_only=completed_only,
                    max_age=max_age, now=now, start_at=start_at, end_at=end_at),
                timeout=25.0)
        except Exception as exc:
            # The credit was already spent on this attempt; record it as a failure.
            self.metrics.failures += 1
            self.metrics.last_error_type = type(exc).__name__
            raise
        self.metrics.requests += 1
        self.metrics.last_request_at = current.isoformat()
        self.metrics.last_error_type = None
        if cacheable:
            self._store(symbol, timeframe, outputsize, batch, current)
        return batch

    async def fetch_quote(self, symbol: str, *, now: datetime | None = None):
        """Fetch one forex quote through the same gates as candles.

        Market hours are checked and one budget credit is reserved before the
        provider call. Quote caching and single-flight deduplication live in the
        unified :class:`~app.data.quotes.QuoteService`, so this wrapper itself
        does not cache a quote.
        """
        current = (now or self._clock()).astimezone(UTC)
        if self._enforce_market_hours and not is_forex_open(current):
            self.metrics.market_closed_skips += 1
            raise MarketClosed(next_open_at=forex_market_state(current)["next_open_at"])
        if self._budget is not None:
            try:
                self._budget.reserve(1, now=current)
            except BudgetExhausted:
                self.metrics.budget_denied += 1
                raise
        try:
            quote = await asyncio.wait_for(self._provider().fetch_quote(symbol, now=now), timeout=25.0)
        except Exception as exc:
            self.metrics.failures += 1
            self.metrics.last_error_type = type(exc).__name__
            raise
        self.metrics.requests += 1
        self.metrics.last_request_at = current.isoformat()
        self.metrics.last_error_type = None
        return quote

    async def fetch_historical_candles(self, symbol: str, timeframe: str, start: datetime,
                                      end: datetime, *, now: datetime | None = None):
        """Explicit historical ranges bypass market-hours gating and the cache.

        They still reserve a credit: an explicit range is a real provider request.
        """
        current = (now or self._clock()).astimezone(UTC)
        if self._budget is not None:
            try:
                self._budget.reserve(1, now=current)
            except BudgetExhausted:
                self.metrics.budget_denied += 1
                raise
        try:
            batch = await asyncio.wait_for(
                self._provider().fetch_historical_candles(
                    symbol, timeframe, start, end, now=now), timeout=25.0)
        except Exception as exc:
            self.metrics.failures += 1
            self.metrics.last_error_type = type(exc).__name__
            raise
        self.metrics.requests += 1
        self.metrics.last_request_at = current.isoformat()
        self.metrics.last_error_type = None
        return batch

    def snapshot(self, *, now: datetime | None = None) -> dict:
        current = (now or self._clock()).astimezone(UTC)
        if self._budget is None:
            budget_state: dict = {"enabled": False}
        else:
            try:
                budget_state = {"enabled": True, **self._budget.status(now=current)}
            except Exception as exc:  # never let monitoring break the health route
                budget_state = {"enabled": True, "status": "unavailable",
                                "last_error_type": type(exc).__name__}
        return {
            "provider": "twelvedata",
            "candles": self.metrics.as_dict(),
            "market": forex_market_state(current),
            "budget": budget_state,
        }

    async def aclose(self) -> None:
        if self._shared:
            return
        if self._provider_instance is not None:
            await self._provider_instance.aclose()
            self._provider_instance = None


_RUNTIME: QuotaGovernedForex | None = None


def forex_runtime() -> QuotaGovernedForex:
    """Process-wide governor shared by the scheduler and lifecycle evaluation."""
    global _RUNTIME
    if _RUNTIME is None:
        _RUNTIME = QuotaGovernedForex(
            budget=default_budget() if budget_enabled() else None,
            shared=True,
        )
    return _RUNTIME


def forex_metrics_snapshot(*, now: datetime | None = None) -> dict:
    """Read-only monitoring view that never creates storage as a side effect."""
    current = (now or datetime.now(UTC)).astimezone(UTC)
    if _RUNTIME is not None:
        return _RUNTIME.snapshot(now=current)
    return {
        "provider": "twelvedata",
        "candles": ForexMetrics().as_dict(),
        "market": forex_market_state(current),
        "budget": {"enabled": budget_enabled(), "status": "idle"},
    }


def reset_forex_runtime() -> None:
    global _RUNTIME
    _RUNTIME = None
