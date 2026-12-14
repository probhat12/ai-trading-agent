from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.data.binance_snapshots import BinanceTickerSnapshot
from app.data.errors import ProviderError, RateLimitError
from app.data.provider_budget import ProviderBudget
from app.data.quotes import QuoteService
from app.data.twelvedata import ForexQuote
from app.data.twelvedata_runtime import QuotaGovernedForex
from app.models.market import MarketType
from app.models.quote import Quote, QuoteStatus

UTC = timezone.utc
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)  # Friday, FX session open
SATURDAY = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)


def snapshot(symbol="BTCUSDT", *, at=NOW, bid=64_999.5, ask=65_000.5,
             change_pct=1.25):
    return BinanceTickerSnapshot(
        symbol, 65_000.0, None, change_pct, None, None, None, None,
        at, at, bid_price=bid, ask_price=ask,
    )


class FakeBinance:
    def __init__(self, snapshots=None, *, error=None, delay=0.0):
        self.snapshots = {"BTCUSDT": snapshot()} if snapshots is None else snapshots
        self.error = error
        self.delay = delay
        self.calls = []

    async def fetch(self, symbols, *, now=None):
        self.calls.append(list(symbols))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return {symbol: self.snapshots[symbol] for symbol in symbols
                if symbol in self.snapshots}

    async def aclose(self):
        pass


class FakeForexProvider:
    def __init__(self, *, price=1.08, bid=1.0799, ask=1.0801,
                 change_pct=0.12, error=None, delay=0.0):
        self.price = price
        self.bid = bid
        self.ask = ask
        self.change_pct = change_pct
        self.error = error
        self.delay = delay
        self.calls = []

    async def fetch_quote(self, symbol, *, now=None):
        self.calls.append(symbol)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return ForexQuote(symbol=symbol, price=self.price, bid=self.bid, ask=self.ask,
                          change_pct=self.change_pct, timestamp=now or NOW,
                          received_at=now or NOW)

    async def aclose(self):
        pass


def governed(provider, budget=None, *, market_hours=True):
    return QuotaGovernedForex(budget=budget, provider_factory=lambda: provider,
                              enforce_market_hours=market_hours, shared=False)


def test_crypto_quote_is_normalized_with_bid_ask_and_change():
    service = QuoteService(binance=FakeBinance(), clock=lambda: NOW)
    quote = asyncio.run(service.get_quote("btc/usdt", now=NOW))

    assert (quote.symbol, quote.market) == ("BTC/USDT", MarketType.CRYPTO)
    assert quote.price == 65_000.0
    assert (quote.bid, quote.ask) == (64_999.5, 65_000.5)
    assert quote.change_pct == 1.25
    assert quote.source == "binance_spot"
    assert quote.timestamp == NOW and quote.received_at == NOW
    assert quote.status is QuoteStatus.LIVE and quote.is_stale is False
    assert quote.reason is None


def test_invalid_identifiers_and_oversized_requests_reject_before_provider():
    binance = FakeBinance()
    service = QuoteService(binance=binance, clock=lambda: NOW)
    with pytest.raises(ValueError):
        asyncio.run(service.get_quotes(["BTC/USDT", "EURJPY"], now=NOW))
    with pytest.raises(ValueError):
        asyncio.run(service.get_quotes(["BTC/USDT"], market="stocks", now=NOW))
    with pytest.raises(ValueError):
        asyncio.run(service.get_quotes([], now=NOW))
    with pytest.raises(ValueError):
        asyncio.run(service.get_quotes([f"COIN{i}/USDT" for i in range(21)], now=NOW))
    assert binance.calls == []


def test_duplicate_identifiers_are_fetched_once():
    binance = FakeBinance()
    service = QuoteService(binance=binance, clock=lambda: NOW)
    quotes = asyncio.run(service.get_quotes(
        ["BTC/USDT", "BTC-USDT", "binance:BTCUSDT"], market="auto", now=NOW))
    assert len(quotes) == 1
    assert binance.calls == [["BTCUSDT"]]


def test_fresh_cache_avoids_repeat_request_and_refreshes_after_the_window():
    binance = FakeBinance()
    service = QuoteService(
        binance=binance, clock=lambda: NOW,
        fresh_for={MarketType.CRYPTO: timedelta(seconds=10)},
        stale_for={MarketType.CRYPTO: timedelta(minutes=60)},
    )
    asyncio.run(service.get_quote("BTC/USDT", now=NOW))
    asyncio.run(service.get_quote("BTC/USDT", now=NOW + timedelta(seconds=5)))
    assert len(binance.calls) == 1

    asyncio.run(service.get_quote("BTC/USDT", now=NOW + timedelta(seconds=11)))
    assert len(binance.calls) == 2


def test_provider_failure_yields_explicit_stale_then_unavailable():
    binance = FakeBinance()
    service = QuoteService(
        binance=binance, clock=lambda: NOW,
        fresh_for={MarketType.CRYPTO: timedelta(seconds=10)},
        stale_for={MarketType.CRYPTO: timedelta(seconds=60)},
    )
    asyncio.run(service.get_quote("BTC/USDT", now=NOW))
    binance.error = ProviderError("upstream down")

    stale = asyncio.run(service.get_quote("BTC/USDT", now=NOW + timedelta(seconds=20)))
    assert stale.status is QuoteStatus.STALE and stale.is_stale is True
    assert stale.price == 65_000.0 and stale.bid == 64_999.5
    assert stale.reason and "Showing the last quote" in stale.reason

    unavailable = asyncio.run(service.get_quote("BTC/USDT", now=NOW + timedelta(seconds=120)))
    assert unavailable.status is QuoteStatus.UNAVAILABLE and unavailable.is_stale is True
    assert unavailable.price is None and unavailable.bid is None and unavailable.ask is None
    assert unavailable.reason == "The provider returned an error (ProviderError)."
    assert len(binance.calls) == 3


def test_single_flight_coalesces_concurrent_requests():
    binance = FakeBinance(delay=0.05)
    service = QuoteService(binance=binance, clock=lambda: NOW)

    async def run():
        return await asyncio.gather(*(service.get_quote("BTC/USDT", now=NOW)
                                      for _ in range(4)))

    quotes = asyncio.run(run())
    assert len(binance.calls) == 1
    assert all(quote.price == 65_000.0 for quote in quotes)


def test_forex_quote_uses_governor_budget_and_market_hours(tmp_path):
    budget = ProviderBudget(tmp_path / "budget.sqlite", daily_limit=10, minute_limit=10)
    provider = FakeForexProvider()
    service = QuoteService(forex=governed(provider, budget), clock=lambda: NOW)

    quote = asyncio.run(service.get_quote("eur/usd", now=NOW))
    assert quote.market is MarketType.FOREX and quote.source == "twelvedata_fx"
    assert (quote.bid, quote.ask) == (1.0799, 1.0801)
    assert quote.change_pct == 0.12
    assert provider.calls == ["EUR/USD"]
    assert budget.status(now=NOW)["daily_used"] == 1

    weekend = QuoteService(forex=governed(provider, budget), clock=lambda: SATURDAY)
    closed = asyncio.run(weekend.get_quote("EUR/USD", now=SATURDAY))
    assert closed.status is QuoteStatus.UNAVAILABLE and closed.price is None
    assert "market is closed" in (closed.reason or "")
    assert provider.calls == ["EUR/USD"]
    assert budget.status(now=NOW)["daily_used"] == 1


def test_exhausted_budget_reports_unavailable_without_a_request(tmp_path):
    budget = ProviderBudget(tmp_path / "budget.sqlite", daily_limit=1, minute_limit=10)
    provider = FakeForexProvider()
    service = QuoteService(forex=governed(provider, budget), clock=lambda: NOW)

    asyncio.run(service.get_quote("EUR/USD", now=NOW))
    later = NOW + timedelta(minutes=20)  # outside the forex fresh and stale windows
    denied = asyncio.run(service.get_quote("EUR/USD", now=later))
    assert denied.status is QuoteStatus.UNAVAILABLE
    assert "budget is exhausted" in (denied.reason or "")
    assert provider.calls == ["EUR/USD"]


def test_rate_limited_forex_quote_is_unavailable_not_live(tmp_path):
    budget = ProviderBudget(tmp_path / "budget.sqlite", daily_limit=10, minute_limit=10)
    provider = FakeForexProvider(error=RateLimitError("limited", retry_after=30))
    service = QuoteService(forex=governed(provider, budget), clock=lambda: NOW)

    quote = asyncio.run(service.get_quote("EUR/USD", now=NOW))
    assert quote.status is QuoteStatus.UNAVAILABLE and quote.is_stale is True
    assert quote.price is None
    assert quote.reason == "The provider rate limited the quote request."


def test_missing_binance_symbol_is_unavailable_without_fabrication():
    service = QuoteService(binance=FakeBinance(snapshots={}), clock=lambda: NOW)
    quote = asyncio.run(service.get_quote("BTC/USDT", now=NOW))
    assert quote.status is QuoteStatus.UNAVAILABLE and quote.price is None
    assert quote.source == "binance_spot"


def test_quote_model_refuses_to_label_stale_or_priced_out_quotes_as_live():
    with pytest.raises(ValueError):
        Quote(symbol="BTC/USDT", market=MarketType.CRYPTO, price=1.0,
              source="binance_spot", is_stale=True, status=QuoteStatus.LIVE)
    with pytest.raises(ValueError):
        Quote(symbol="BTC/USDT", market=MarketType.CRYPTO, price=None,
              source="binance_spot", is_stale=False, status=QuoteStatus.LIVE)
    with pytest.raises(ValueError):
        Quote(symbol="EUR/USD", market=MarketType.FOREX, price=1.0, bid=1.2, ask=1.1,
              source="twelvedata_fx", is_stale=False, status=QuoteStatus.LIVE)
    with pytest.raises(ValueError):
        Quote(symbol="EUR/USD", market=MarketType.FOREX, price=-1.0,
              source="twelvedata_fx", is_stale=False, status=QuoteStatus.LIVE)
