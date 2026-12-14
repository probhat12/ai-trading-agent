from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.data.candles import CandleService, indicator_payload, resolve_instrument
from app.data.errors import ProviderError, RateLimitError
from app.data.provider_budget import BudgetExhausted, ProviderBudget
from app.data.twelvedata_runtime import MarketClosed, QuotaGovernedForex
from app.models.market import MarketType, OHLCVCandle, normalize_candles, timeframe_delta

UTC = timezone.utc
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)  # Friday


def make_batch(symbol: str, timeframe: str, count: int, *, end_open: datetime,
               market: MarketType = MarketType.CRYPTO, source: str = "binance_spot",
               skip: tuple[int, ...] = ()):
    delta = timeframe_delta(timeframe)
    first = end_open - delta * (count - 1)
    candles = []
    for index in range(count):
        if index in skip:
            continue
        opened = first + delta * index
        price = 100.0 + index
        candles.append(OHLCVCandle(
            symbol=symbol, market_type=market, timeframe=timeframe,
            open_time=opened, close_time=opened + delta, received_at=opened + delta,
            source=source, open=price, high=price + 1, low=price - 1, close=price + 0.5,
            volume=10 + index if market is MarketType.CRYPTO else None, is_closed=True,
        ))
    return normalize_candles(candles, detect_gaps=market is MarketType.CRYPTO)


class FakeBinance:
    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def fetch_klines(self, symbol, timeframe="15m", *, limit=500,
                           completed_only=True, max_age=None, now=None):
        self.calls.append(("latest", symbol, timeframe, limit))
        if self.error:
            raise self.error
        return self.result

    async def fetch_historical_klines(self, symbol, timeframe, start, end, *, now=None):
        self.calls.append(("range", symbol, timeframe, start, end))
        if self.error:
            raise self.error
        return self.result

    async def aclose(self):
        pass


class FakeForexProvider:
    def __init__(self, symbol="EUR/USD", count=10, error=None):
        self.symbol = symbol
        self.count = count
        self.error = error
        self.calls = []

    async def fetch_candles(self, symbol, timeframe="15m", *, outputsize=100,
                            completed_only=True, max_age=None, now=None,
                            start_at=None, end_at=None):
        self.calls.append(dict(symbol=symbol, timeframe=timeframe, outputsize=outputsize,
                               completed_only=completed_only, start_at=start_at, end_at=end_at))
        if self.error:
            raise self.error
        current = (now or NOW).astimezone(UTC)
        boundary = end_at or current
        count = self.count if start_at is not None else min(outputsize, self.count)
        return make_batch(symbol, timeframe, count, end_open=boundary - timeframe_delta(timeframe),
                          market=MarketType.FOREX, source="twelvedata_fx")

    async def aclose(self):
        pass


def governed(provider: FakeForexProvider, budget: ProviderBudget | None = None, *,
             market_hours: bool = False) -> QuotaGovernedForex:
    return QuotaGovernedForex(budget=budget, provider_factory=lambda: provider,
                              enforce_market_hours=market_hours, shared=False)


def test_instrument_identifiers_are_normalized_for_both_markets():
    crypto = resolve_instrument("btc/usdt")
    assert (crypto.instrument_id, crypto.symbol, crypto.wire_symbol) == (
        "binance:BTC-USDT", "BTC/USDT", "BTCUSDT")
    assert crypto.market_type is MarketType.CRYPTO and crypto.provider == "binance_spot"

    assert resolve_instrument("BTCUSDT").symbol == "BTC/USDT"
    assert resolve_instrument("binance:BTC-USDT").market_type is MarketType.CRYPTO
    assert resolve_instrument("coingecko:bitcoin|BTC-USDT").wire_symbol == "BTCUSDT"

    forex = resolve_instrument("eur/usd")
    assert (forex.instrument_id, forex.symbol, forex.wire_symbol) == (
        "forex:EUR-USD", "EUR/USD", "EUR/USD")
    assert forex.market_type is MarketType.FOREX and forex.provider == "twelvedata"
    assert resolve_instrument("forex:EUR-USD", market="forex").symbol == "EUR/USD"

    with pytest.raises(ValueError, match="verified exchange pair"):
        resolve_instrument("coingecko:bitcoin")
    with pytest.raises(ValueError, match="disagrees"):
        resolve_instrument("forex:EUR-USD", market="crypto")
    with pytest.raises(ValueError, match="quote asset"):
        resolve_instrument("BTCXYZ")
    with pytest.raises(ValueError, match="unsupported instrument"):
        resolve_instrument("kraken:BTC/USD")


def test_crypto_latest_candles_are_utc_normalized_with_aligned_indicators():
    batch = make_batch("BTC/USDT", "15m", 220, end_open=NOW - timedelta(minutes=15))
    binance = FakeBinance(result=batch)
    service = CandleService(binance=binance, clock=lambda: NOW)

    payload = asyncio.run(service.get_candles(
        "BTC-USDT", timeframe="15m", limit=220, market="crypto",
        include_indicators=True, include_signals=False, now=NOW))

    assert payload["instrument_id"] == "binance:BTC-USDT"
    assert payload["market_type"] == "crypto" and payload["provider"] == "binance_spot"
    assert payload["returned"] == 220 and payload["complete"] is True
    assert payload["has_more"] is True and payload["next_end"] == payload["candles"][0]["open_time"]
    assert payload["cached"] is False
    first, last = payload["candles"][0], payload["candles"][-1]
    assert datetime.fromisoformat(first["open_time"]).tzinfo is not None
    assert first["open_time"].endswith("+00:00") and first["close_time"].endswith("+00:00")
    assert datetime.fromisoformat(last["close_time"]) == NOW
    assert first["time"] == int(datetime.fromisoformat(first["open_time"]).timestamp())
    assert last["volume"] == pytest.approx(229.0)
    assert payload["data_age_seconds"] == 0
    indicators = payload["indicators"]
    assert len(indicators["ema20"]) == len(indicators["ema50"]) == len(indicators["ema200"]) == 220
    assert len(indicators["rsi14"]) == 220
    assert len(indicators["macd"]["histogram"]) == 220
    assert indicators["ema20"][18] is None and indicators["ema20"][19] is not None
    assert indicators["ema200"][198] is None and indicators["ema200"][199] is not None
    assert binance.calls == [("latest", "BTC/USDT", "15m", 220)]


def test_missing_intervals_are_reported_and_never_filled():
    batch = make_batch("BTC/USDT", "1h", 6, end_open=NOW, skip=(2, 3))
    service = CandleService(binance=FakeBinance(result=batch), clock=lambda: NOW)
    payload = asyncio.run(service.get_candles("BTC/USDT", timeframe="1h", limit=6,
                                              include_signals=False, now=NOW))
    assert payload["returned"] == 4
    assert payload["missing_count"] == 2 and payload["complete"] is False
    assert len(payload["missing_intervals"]) == 2
    assert payload["gap_detection"] == "interval_gaps"


def test_explicit_range_returns_newest_page_and_offers_older_end():
    batch = make_batch("BTC/USDT", "15m", 10, end_open=NOW - timedelta(minutes=15))
    binance = FakeBinance(result=batch)
    service = CandleService(binance=binance, clock=lambda: NOW)
    start = NOW - timedelta(minutes=150)
    payload = asyncio.run(service.get_candles(
        "BTC/USDT", timeframe="15m", start=start, end=NOW, limit=4,
        include_indicators=False, include_signals=False, now=NOW))
    assert payload["returned"] == 4 and payload["has_more"] is True
    assert payload["start"] == payload["candles"][0]["open_time"]
    assert payload["next_end"] == payload["candles"][0]["open_time"]
    assert binance.calls[0][0] == "range" and binance.calls[0][3] == start

    with pytest.raises(ValueError, match="spans more than"):
        asyncio.run(service.get_candles(
            "BTC/USDT", timeframe="1m", start=NOW - timedelta(days=10), end=NOW,
            limit=10, now=NOW))


def test_invalid_requests_are_rejected_before_the_provider():
    binance = FakeBinance(result=make_batch("BTC/USDT", "15m", 2, end_open=NOW))
    service = CandleService(binance=binance, clock=lambda: NOW)
    with pytest.raises(ValueError, match="unsupported timeframe"):
        asyncio.run(service.get_candles("BTC/USDT", timeframe="2h", now=NOW))
    with pytest.raises(ValueError, match="limit"):
        asyncio.run(service.get_candles("BTC/USDT", limit=0, now=NOW))
    with pytest.raises(ValueError, match="timezone"):
        asyncio.run(service.get_candles("BTC/USDT", start=datetime(2026, 1, 1), now=NOW))
    with pytest.raises(ValueError, match="start must be before end"):
        asyncio.run(service.get_candles("BTC/USDT", start=NOW, end=NOW, now=NOW))
    assert binance.calls == []


def test_forex_ranges_reserve_credit_once_then_serve_cached_batches(tmp_path):
    budget = ProviderBudget(tmp_path / "budget.sqlite", daily_limit=2, minute_limit=10)
    provider = FakeForexProvider()
    service = CandleService(forex=governed(provider, budget), clock=lambda: NOW)
    start, end = NOW - timedelta(hours=2), NOW

    first = asyncio.run(service.get_candles("EUR/USD", timeframe="15m", start=start,
                                            end=end, limit=10, include_signals=False, now=NOW))
    assert first["market_type"] == "forex" and first["provider"] == "twelvedata"
    assert first["cached"] is False and first["market_session"]["timezone"] == "America/New_York"
    assert budget.status(now=NOW)["daily_used"] == 1
    assert provider.calls[0]["start_at"] == start and provider.calls[0]["end_at"] == end
    assert provider.calls[0]["completed_only"] is True

    second = asyncio.run(service.get_candles("EUR/USD", timeframe="15m", start=start,
                                             end=end, limit=10, include_signals=False, now=NOW))
    assert second["cached"] is True
    assert budget.status(now=NOW)["daily_used"] == 1
    assert len(provider.calls) == 1

    asyncio.run(service.get_candles("EUR/USD", timeframe="15m",
                                    start=start - timedelta(hours=2), end=start,
                                    limit=10, include_signals=False, now=NOW))
    assert budget.status(now=NOW)["daily_used"] == 2
    with pytest.raises(BudgetExhausted):
        asyncio.run(service.get_candles("EUR/USD", timeframe="15m",
                                        start=start - timedelta(hours=4), end=start - timedelta(hours=2),
                                        limit=10, include_signals=False, now=NOW))
    assert len(provider.calls) == 2


def test_forex_market_hours_block_requests_without_spending_credit(tmp_path):
    budget = ProviderBudget(tmp_path / "closed.sqlite", daily_limit=10, minute_limit=10)
    provider = FakeForexProvider()
    service = CandleService(forex=governed(provider, budget, market_hours=True),
                            clock=lambda: NOW)
    saturday = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
    with pytest.raises(MarketClosed) as closed:
        asyncio.run(service.get_candles("EUR/USD", timeframe="15m",
                                        start=saturday - timedelta(hours=2), end=saturday,
                                        limit=10, now=saturday))
    assert closed.value.next_open_at is not None
    assert provider.calls == []
    assert budget.status(now=saturday)["daily_used"] == 0


def test_forex_latest_uses_governed_completed_only_path():
    provider = FakeForexProvider(count=5)
    service = CandleService(forex=governed(provider), clock=lambda: NOW)
    payload = asyncio.run(service.get_candles("EUR/USD", timeframe="1h", limit=5,
                                              include_signals=False, now=NOW))
    assert payload["returned"] == 5
    assert provider.calls[0]["outputsize"] == 5
    assert provider.calls[0]["completed_only"] is True
    assert provider.calls[0]["start_at"] is None
    assert all(candle["volume"] is None for candle in payload["candles"])
    assert payload["gap_detection"] == "disabled_for_fx_sessions"


def test_provider_failures_propagate_and_are_not_cached():
    provider = FakeForexProvider(error=RateLimitError("quota", retry_after=30))
    service = CandleService(forex=governed(provider), clock=lambda: NOW)
    range_args = dict(timeframe="15m", start=NOW - timedelta(hours=1), end=NOW, limit=5, now=NOW)
    with pytest.raises(RateLimitError):
        asyncio.run(service.get_candles("EUR/USD", **range_args))
    with pytest.raises(RateLimitError):
        asyncio.run(service.get_candles("EUR/USD", **range_args))
    assert len(provider.calls) == 2

    binance = FakeBinance(error=ProviderError("provider down"))
    crypto = CandleService(binance=binance, clock=lambda: NOW)
    with pytest.raises(ProviderError):
        asyncio.run(crypto.get_candles("BTC/USDT", timeframe="15m", limit=5, now=NOW))


def test_signal_markers_are_limited_to_actionable_signals_inside_the_window():
    batch = make_batch("BTC/USDT", "15m", 10, end_open=NOW - timedelta(minutes=15))
    first_open = batch.candles[0].open_time

    def record(direction, offset, status="active"):
        return SimpleNamespace(signal_id=f"{direction}-{offset}", direction=SimpleNamespace(value=direction),
                               status=SimpleNamespace(value=status),
                               generated_at=first_open + timedelta(minutes=offset),
                               entry_low=100.0, entry_high=101.0, stop_loss=90.0,
                               target1=110.0, target2=120.0, reasons=("fixture",))

    class Signals:
        def list_signals(self, **kwargs):
            assert kwargs["symbol"] == "BTC/USDT" and kwargs["market_type"] == "crypto"
            return [record("LONG", 30), record("WAIT", 45), record("SHORT", 60),
                    record("LONG", 5000)], 4

    service = CandleService(binance=FakeBinance(result=batch), signal_repository=Signals(),
                            clock=lambda: NOW)
    payload = asyncio.run(service.get_candles("BTC/USDT", timeframe="15m", limit=10, now=NOW))
    assert [item["direction"] for item in payload["signals"]] == ["LONG", "SHORT"]
    assert payload["signals"][0]["time"] > 0


def test_indicator_payload_aligns_with_candle_count():
    batch = make_batch("BTC/USDT", "1d", 205, end_open=NOW)
    indicators = indicator_payload(batch.candles)
    assert all(len(indicators[key]) == 205 for key in ("ema20", "ema50", "ema200", "rsi14"))
    assert len(indicators["macd"]["line"]) == 205
    assert indicators["ema200"][199] is not None
