import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.data.errors import ProviderError
from app.data.provider_budget import BudgetExhausted, ProviderBudget
from app.data.twelvedata_runtime import (MarketClosed, QuotaGovernedForex,
    completed_window_end, forex_metrics_snapshot)
from app.models.market import CandleBatch, MarketType, OHLCVCandle, timeframe_delta

UTC = timezone.utc
OPEN_NOW = datetime(2026, 1, 5, 14, 32, tzinfo=UTC)   # Monday, session open
SATURDAY = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)    # session closed


def batch_for(symbol="EUR/USD", timeframe="15m", now=OPEN_NOW):
    step = timeframe_delta(timeframe)
    end = completed_window_end(timeframe, now)
    candles = []
    for offset in (2, 1):
        opened = end - step * offset
        candles.append(OHLCVCandle(
            symbol=symbol, market_type=MarketType.FOREX, timeframe=timeframe,
            open_time=opened, close_time=opened + step, received_at=now, source="twelvedata_fx",
            open=1.1, high=1.2, low=1.0, close=1.15, volume=None, is_closed=True))
    return CandleBatch(candles=tuple(candles))


class CountingProvider:
    """Stands in for TwelveDataForex and records every outbound request."""

    def __init__(self, *, error=None, delay=0.0):
        self.calls = []
        self.error = error
        self.delay = delay

    async def fetch_candles(self, symbol, timeframe="15m", **kwargs):
        self.calls.append((symbol, timeframe))
        if self.delay:
            await asyncio.sleep(self.delay)  # widen the window for overlapping callers
        if self.error is not None:
            raise self.error
        return batch_for(symbol, timeframe, kwargs.get("now") or OPEN_NOW)

    async def fetch_historical_candles(self, symbol, timeframe, start, end, **kwargs):
        self.calls.append(("history", symbol, timeframe))
        return batch_for(symbol, timeframe, kwargs.get("now") or OPEN_NOW)

    async def aclose(self):
        pass


def test_one_request_per_completed_window_then_cache_hits():
    provider = CountingProvider()
    governor = QuotaGovernedForex(provider_factory=provider, enforce_market_hours=True)
    first = asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    second = asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW + timedelta(minutes=5)))
    assert provider.calls == [("EUR/USD", "15m")]
    assert first is second
    assert governor.metrics.requests == 1 and governor.metrics.cache_hits == 1


def test_a_new_completed_window_triggers_exactly_one_more_request():
    provider = CountingProvider()
    governor = QuotaGovernedForex(provider_factory=provider, enforce_market_hours=True)
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW + timedelta(minutes=15)))
    assert len(provider.calls) == 2


def test_closed_session_never_calls_the_provider():
    provider = CountingProvider()
    governor = QuotaGovernedForex(provider_factory=provider, enforce_market_hours=True)
    with pytest.raises(MarketClosed) as failure:
        asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=SATURDAY))
    assert provider.calls == []
    assert failure.value.next_open_at == "2026-01-04T22:00:00+00:00"  # 17:00 EST
    assert governor.metrics.market_closed_skips == 1


def test_budget_exhaustion_blocks_the_request_before_any_http_call(tmp_path):
    provider = CountingProvider()
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=1, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    with pytest.raises(BudgetExhausted):
        asyncio.run(governor.fetch_candles("GBP/USD", "15m", now=OPEN_NOW))
    assert len(provider.calls) == 1
    assert governor.metrics.budget_denied == 1
    assert governor.metrics.requests == 1


def test_provider_failure_propagates_is_counted_and_still_costs_one_credit(tmp_path):
    provider = CountingProvider(error=ProviderError("provider down"))
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=5, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)
    with pytest.raises(ProviderError):
        asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    assert governor.metrics.failures == 1
    assert governor.metrics.last_error_type == "ProviderError"
    assert governor.metrics.requests == 0
    assert budget.status(now=OPEN_NOW)["daily_used"] == 1


def test_failed_batches_are_not_cached_so_the_next_cycle_retries():
    provider = CountingProvider(error=ProviderError("transient"))
    governor = QuotaGovernedForex(provider_factory=provider, enforce_market_hours=True)
    with pytest.raises(ProviderError):
        asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    provider.error = None
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    assert len(provider.calls) == 2


def test_snapshot_reports_market_budget_and_counters():
    budget = ProviderBudget(":memory:", daily_limit=10, minute_limit=4)
    governor = QuotaGovernedForex(provider_factory=CountingProvider(), budget=budget, enforce_market_hours=True)
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    snapshot = governor.snapshot(now=OPEN_NOW)
    assert snapshot["market"]["open"] is True
    assert snapshot["candles"]["requests"] == 1
    assert snapshot["budget"]["enabled"] is True
    assert snapshot["budget"]["daily_used"] == 1 and snapshot["budget"]["daily_remaining"] == 9


def test_governor_without_a_budget_makes_no_reservation():
    governor = QuotaGovernedForex(provider_factory=CountingProvider(), budget=None, enforce_market_hours=True)
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))
    assert governor.snapshot()["budget"] == {"enabled": False}


def test_idle_metrics_snapshot_creates_no_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("PROVIDER_BUDGET_DB_PATH", str(tmp_path / "never-created.sqlite3"))
    snapshot = forex_metrics_snapshot(now=OPEN_NOW)
    assert snapshot["budget"]["status"] == "idle"
    assert snapshot["market"]["open"] is True
    assert not (tmp_path / "never-created.sqlite3").exists()


def test_concurrent_identical_misses_collapse_into_one_provider_request(tmp_path):
    provider = CountingProvider(delay=0.02)
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=10, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)

    async def scenario():
        return await asyncio.gather(*[
            governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW) for _ in range(8)])

    batches = asyncio.run(scenario())
    assert len(provider.calls) == 1                       # exactly one outbound attempt
    assert budget.status(now=OPEN_NOW)["daily_used"] == 1  # exactly one credit
    assert governor.metrics.requests == 1
    assert governor.metrics.coalesced == 7
    assert governor.metrics.cache_hits == 0
    assert all(batch is batches[0] for batch in batches)


def test_concurrent_cache_hits_consume_no_credits(tmp_path):
    provider = CountingProvider(delay=0.01)
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=10, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW))  # warm the cache

    async def scenario():
        return await asyncio.gather(*[
            governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW) for _ in range(5)])

    batches = asyncio.run(scenario())
    assert len(provider.calls) == 1
    assert budget.status(now=OPEN_NOW)["daily_used"] == 1
    assert governor.metrics.cache_hits == 5 and governor.metrics.coalesced == 0
    assert all(batch.candles for batch in batches)


def test_concurrent_failures_share_one_attempt_and_are_counted_once(tmp_path):
    provider = CountingProvider(error=ProviderError("provider down"), delay=0.01)
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=10, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)

    async def scenario():
        return await asyncio.gather(*[
            governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW) for _ in range(4)],
            return_exceptions=True)

    results = asyncio.run(scenario())
    assert len(provider.calls) == 1
    assert all(isinstance(result, ProviderError) for result in results)
    assert governor.metrics.failures == 1 and governor.metrics.requests == 0
    assert budget.status(now=OPEN_NOW)["daily_used"] == 1  # the attempt still cost a credit


def test_concurrent_distinct_symbols_are_not_coalesced(tmp_path):
    provider = CountingProvider(delay=0.01)
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=10, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)

    async def scenario():
        return await asyncio.gather(
            governor.fetch_candles("EUR/USD", "15m", now=OPEN_NOW),
            governor.fetch_candles("GBP/USD", "15m", now=OPEN_NOW),
            governor.fetch_candles("EUR/USD", "1h", now=OPEN_NOW))

    asyncio.run(scenario())
    assert len(provider.calls) == 3
    assert budget.status(now=OPEN_NOW)["daily_used"] == 3
    assert governor.metrics.coalesced == 0


def test_cache_entries_are_scoped_to_the_requested_outputsize(tmp_path):
    provider = CountingProvider()
    governor = QuotaGovernedForex(provider_factory=provider, enforce_market_hours=True,
                                  budget=ProviderBudget(tmp_path / "b.sqlite3", daily_limit=10, minute_limit=10))
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", outputsize=200, now=OPEN_NOW))
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", outputsize=1000, now=OPEN_NOW))
    assert len(provider.calls) == 2            # a short batch never satisfies a longer request
    assert governor.metrics.cache_hits == 0
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", outputsize=1000, now=OPEN_NOW))
    assert len(provider.calls) == 2 and governor.metrics.cache_hits == 1


def test_historical_ranges_bypass_market_hours_cache_but_still_reserve(tmp_path):
    provider = CountingProvider()
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=10, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget, enforce_market_hours=True)
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 2, tzinfo=UTC)
    asyncio.run(governor.fetch_historical_candles("EUR/USD", "15m", start, end, now=SATURDAY))
    asyncio.run(governor.fetch_historical_candles("EUR/USD", "15m", start, end, now=SATURDAY))
    assert len(provider.calls) == 2            # explicit ranges are never cached
    assert budget.status(now=SATURDAY)["daily_used"] == 2
    assert governor.metrics.requests == 2
