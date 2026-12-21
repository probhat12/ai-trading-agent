"""Deterministic tests for perpetual discovery, adapters, filters, API and risk gates."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.models.market import MarketType, OHLCVCandle
from app.perpetuals.explanation import build_movement_explanation
from app.perpetuals.gateway import ProviderGateway, RateLimit
from app.perpetuals.models import (
    Contract, ContractStatus, ContractType, MarginType, OrderBookSummary, PerpExchange,
    PerpTicker, ProviderHealth, contract_id_for,
)
from app.perpetuals.opportunity import assess_opportunity
from app.perpetuals.providers import binance as binance_provider
from app.perpetuals.providers import bybit as bybit_provider
from app.perpetuals.providers import hyperliquid as hyperliquid_provider
from app.perpetuals.providers import okx as okx_provider
from app.perpetuals.scanner import (
    ScannerSettings, cross_exchange_comparisons, dynamic_rankings, evaluate_eligibility,
    make_feature, score_features,
)
from app.perpetuals.service import PerpetualIntelligenceService
from conftest import login

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def test_binance_normalization_preserves_identity_and_missing_fields():
    info = {"symbols": [
        {"symbol": "BTCUSDT", "pair": "BTCUSDT", "contractType": "PERPETUAL", "status": "TRADING",
         "baseAsset": "BTC", "quoteAsset": "USDT", "marginAsset": "USDT", "onboardDate": 1569398400000,
         "pricePrecision": 2, "quantityPrecision": 3,
         "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.10"},
                     {"filterType": "LOT_SIZE", "stepSize": "0.001"},
                     {"filterType": "MIN_NOTIONAL", "notional": "5"}]},
        {"symbol": "OLDUSDT", "contractType": "PERPETUAL", "status": "SETTLING",
         "baseAsset": "OLD", "quoteAsset": "USDT", "marginAsset": "USDT", "filters": []},
        {"symbol": "BTCUSDT_260925", "contractType": "CURRENT_QUARTER", "status": "TRADING",
         "baseAsset": "BTC", "quoteAsset": "USDT", "filters": []},
    ]}
    contracts = binance_provider.parse_contracts(info, {"BTCUSDT": 4.0})
    assert len(contracts) == 2
    btc = contracts[0]
    assert btc.contract_id == "binance:BTCUSDT" and btc.native_symbol == "BTCUSDT"
    assert btc.margin_type == MarginType.LINEAR and btc.funding_interval_hours == 4.0
    assert btc.tick_size == 0.1 and btc.min_quantity == 0.001 and btc.min_notional == 5.0
    assert btc.specs["funding_interval_source"] == "fundingInfo"
    assert contracts[1].status == ContractStatus.DELISTED
    assert "tick_size" in contracts[1].missing_fields
    by_symbol = {item.native_symbol: item for item in contracts}
    tickers = binance_provider.parse_tickers(
        [{"symbol": "BTCUSDT", "lastPrice": "100", "priceChangePercent": "5.5",
          "quoteVolume": "100000000", "volume": "1000000", "highPrice": "105", "lowPrice": "95",
          "closeTime": 1780315200000}],
        [{"symbol": "BTCUSDT", "markPrice": "100.1", "indexPrice": "99.9",
          "lastFundingRate": "0.0001", "nextFundingTime": 1780329600000, "time": 1780315200000}],
        by_symbol, NOW, {"BTCUSDT": 4.0})
    assert tickers[0].price_change_24h_percent == 5.5
    assert tickers[0].mark_price == 100.1 and tickers[0].funding_interval_hours == 4.0
    assert "open_interest_base" in tickers[0].missing_fields


def test_bybit_okx_hyperliquid_normalization_keeps_native_symbols_and_limitations():
    bybit_contracts = bybit_provider.parse_contracts([
        {"symbol": "BTCUSDT", "contractType": "LinearPerpetual", "status": "Trading",
         "baseCoin": "BTC", "quoteCoin": "USDT", "settleCoin": "USDT", "launchTime": 1585526400000,
         "priceFilter": {"tickSize": "0.1"}, "lotSizeFilter": {"qtyStep": "0.001", "minNotionalValue": "5"},
         "leverageFilter": {"maxLeverage": "100"}},
        {"symbol": "BTCUSD", "contractType": "InversePerpetual", "status": "Trading",
         "baseCoin": "BTC", "quoteCoin": "USD", "settleCoin": "BTC"},
    ])
    assert len(bybit_contracts) == 1
    assert bybit_contracts[0].contract_id == "bybit:BTCUSDT"
    assert bybit_contracts[0].max_leverage == 100.0
    bybit_tickers = bybit_provider.parse_tickers([
        {"symbol": "BTCUSDT", "lastPrice": "100", "markPrice": "100.2", "indexPrice": "99.8",
         "price24hPcnt": "0.05", "turnover24h": "50000000", "volume24h": "500000",
         "highPrice24h": "105", "lowPrice24h": "95", "fundingRate": "0.0001",
         "openInterest": "1000", "openInterestValue": "100000", "time": 1780315200000}],
        {item.native_symbol: item for item in bybit_contracts}, NOW)
    assert bybit_tickers[0].price_change_24h_percent == pytest.approx(5.0)
    assert "funding_interval_hours" in bybit_tickers[0].missing_fields

    okx_contracts = okx_provider.parse_contracts([
        {"instId": "BTC-USDT-SWAP", "instType": "SWAP", "settleCcy": "USDT", "ctType": "linear",
         "ctVal": "0.01", "ctValCcy": "BTC", "ctMult": "1", "tickSz": "0.1", "minSz": "0.01",
         "lever": "100", "state": "live", "listTime": 1600000000000},
        {"instId": "BTC-USD-SWAP", "instType": "SWAP", "settleCcy": "BTC", "ctType": "inverse"},
    ])
    assert len(okx_contracts) == 1 and okx_contracts[0].native_symbol == "BTC-USDT-SWAP"
    assert okx_contracts[0].underlying == "BTC" and okx_contracts[0].quote_currency == "USDT"
    okx_tickers = okx_provider.parse_tickers([
        {"instId": "BTC-USDT-SWAP", "last": "100", "open24h": "90", "volCcy24h": "100000",
         "high24h": "105", "low24h": "89", "ts": 1780315200000}],
        {item.native_symbol: item for item in okx_contracts}, NOW)
    assert okx_tickers[0].quote_volume_24h == pytest.approx(10_000_000.0)
    assert okx_tickers[0].funding_rate is None
    assert "tick_size" not in okx_contracts[0].missing_fields

    payload = [
        {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 50, "isDelisted": False},
                      {"name": "OLD", "szDecimals": 0, "maxLeverage": 10, "isDelisted": True}]},
        [{"markPx": "100", "midPx": "99.9", "oraclePx": "99.8", "prevDayPx": "90",
          "dayNtlVlm": "50000000", "funding": "0.0000125", "openInterest": "1000"},
         {}],
    ]
    hl_contracts, hl_ctxs = hyperliquid_provider.parse_universe(payload)
    assert hl_contracts[0].contract_id == "hyperliquid:BTC"
    assert hl_contracts[0].quote_currency == "USDC" and hl_contracts[0].settlement_currency == "USDC"
    assert hl_contracts[0].funding_interval_hours == 1.0
    assert hl_contracts[1].status == ContractStatus.DELISTED
    hl_tickers = hyperliquid_provider.parse_tickers(hl_contracts, hl_ctxs, NOW)
    assert hl_tickers[0].funding_rate == pytest.approx(0.0000125)
    assert hl_tickers[0].price_change_24h_percent == pytest.approx(11.1111, rel=1e-3)
    assert hl_tickers[0].source_timestamp is None and "exchange_source_timestamp" in hl_tickers[0].missing_fields


def test_contract_identity_never_merges_same_ticker_on_different_exchanges():
    binance_btc = Contract(contract_id=contract_id_for(PerpExchange.BINANCE, "BTCUSDT"),
                           exchange=PerpExchange.BINANCE, native_symbol="BTCUSDT", underlying="BTC",
                           quote_currency="USDT", settlement_currency="USDT", margin_type=MarginType.LINEAR,
                           status=ContractStatus.ACTIVE)
    bybit_btc = Contract(contract_id=contract_id_for(PerpExchange.BYBIT, "BTCUSDT"),
                         exchange=PerpExchange.BYBIT, native_symbol="BTCUSDT", underlying="BTC",
                         quote_currency="USDT", settlement_currency="USDT", margin_type=MarginType.LINEAR,
                         status=ContractStatus.ACTIVE)
    assert binance_btc.contract_id == "binance:BTCUSDT"
    assert bybit_btc.contract_id == "bybit:BTCUSDT"
    assert binance_btc.contract_id != bybit_btc.contract_id
    assert binance_btc.native_symbol == bybit_btc.native_symbol == "BTCUSDT"


def make_contract(exchange: PerpExchange, symbol: str = "BTCUSDT", underlying: str = "BTC",
                  quote: str = "USDT", margin: MarginType = MarginType.LINEAR,
                  max_leverage: float | None = 50.0) -> Contract:
    return Contract(contract_id=contract_id_for(exchange, symbol), exchange=exchange,
                    native_symbol=symbol, underlying=underlying, quote_currency=quote,
                    settlement_currency=quote, contract_type=ContractType.PERPETUAL,
                    margin_type=margin, status=ContractStatus.ACTIVE, max_leverage=max_leverage,
                    funding_interval_hours=8.0)


def make_ticker(contract: Contract, *, price: float = 100.0, change: float = 5.0,
                volume: float = 100_000_000.0, fetched_at: datetime = NOW,
                source_timestamp: datetime | None = NOW, funding: float | None = 0.0001,
                interval: float | None = 8.0, oi: float | None = 1000.0,
                missing: list[str] | None = None) -> PerpTicker:
    return PerpTicker(
        exchange=contract.exchange, contract_id=contract.contract_id,
        native_symbol=contract.native_symbol, underlying=contract.underlying,
        last_price=price, mark_price=price, index_price=price,
        price_change_24h_percent=change, quote_volume_24h=volume, base_volume_24h=volume / price,
        high_24h=price * 1.05, low_24h=price * 0.95, funding_rate=funding,
        funding_interval_hours=interval, next_funding_time=None, open_interest_base=oi,
        open_interest_quote=oi * price if oi else None, source_timestamp=source_timestamp,
        fetched_at=fetched_at, missing_fields=missing or [],
    )


def make_orderbook(contract: Contract, *, spread_bps: float = 2.0, depth: float = 500_000.0,
                   fetched_at: datetime = NOW) -> OrderBookSummary:
    price = 100.0
    return OrderBookSummary(
        exchange=contract.exchange, contract_id=contract.contract_id,
        native_symbol=contract.native_symbol, best_bid=price * (1 - spread_bps / 20_000),
        best_ask=price * (1 + spread_bps / 20_000), mid_price=price, spread_bps=spread_bps,
        bid_depth_usd=depth, ask_depth_usd=depth, depth_band_bps=50.0, imbalance=0.1,
        source_timestamp=fetched_at, fetched_at=fetched_at,
    )


def make_candles(count: int = 120, start_price: float = 100.0, step: float = 0.5,
                 start: datetime | None = None, *, closed: bool = True,
                 path: list[float] | None = None) -> list[OHLCVCandle]:
    base = start or (NOW - timedelta(hours=count + 1))
    candles: list[OHLCVCandle] = []
    previous = start_price
    for index in range(count):
        if path is not None:
            target = path[min(index, len(path) - 1)]
        else:
            target = start_price + index * step
        opened = base + timedelta(hours=index)
        high = max(previous, target) + 0.5
        low = min(previous, target) - 0.5
        candles.append(OHLCVCandle(
            symbol="BTCUSDT", market_type=MarketType.CRYPTO, timeframe="1h",
            open_time=opened, close_time=opened + timedelta(hours=1),
            received_at=NOW, source="binance_perp", open=Decimal(str(previous)), high=Decimal(str(high)),
            low=Decimal(str(low)), close=Decimal(str(target)), volume=Decimal("1000"),
            is_closed=closed,
        ))
        previous = target
    return candles


def test_missing_stale_and_liquidity_filters_are_explicit_and_do_not_use_top100():
    settings = ScannerSettings(min_quote_volume_usd=1_000_000, max_spread_bps=10,
                               min_depth_usd=100_000, min_candle_history_bars=24,
                               max_data_age_seconds=300)
    contract = make_contract(PerpExchange.BINANCE, "OBSCUREUSDT", "OBSCURE")
    ticker = make_ticker(contract, volume=50_000_000, fetched_at=NOW - timedelta(seconds=1000))
    stale = evaluate_eligibility(contract, ticker, now=NOW, settings=settings, final=False)
    assert not stale.eligible and "stale_ticker" in stale.reasons
    fresh = make_ticker(contract, volume=50_000_000, fetched_at=NOW - timedelta(seconds=10))
    basic = evaluate_eligibility(contract, fresh, now=NOW, settings=settings, final=False)
    assert basic.eligible and "exchange_source_timestamp_missing" not in basic.warnings
    # A contract outside any top-100 list is not rejected by rank; only measured filters apply.
    unverified = evaluate_eligibility(contract, fresh, now=NOW, settings=settings, final=True)
    assert not unverified.eligible and "orderbook_unverified" in unverified.reasons
    wide_spread = make_orderbook(contract, spread_bps=25.0)
    rejected_spread = evaluate_eligibility(contract, fresh, now=NOW, settings=settings,
                                           orderbook=wide_spread, candle_history_bars=100,
                                           latest_candle_at=NOW - timedelta(minutes=5))
    assert not rejected_spread.eligible and "spread_above_limit" in rejected_spread.reasons
    thin = make_orderbook(contract, spread_bps=3.0, depth=10_000.0)
    rejected_depth = evaluate_eligibility(contract, fresh, now=NOW, settings=settings,
                                          orderbook=thin, candle_history_bars=100,
                                          latest_candle_at=NOW - timedelta(minutes=5))
    assert not rejected_depth.eligible and "below_min_depth" in rejected_depth.reasons
    passing = evaluate_eligibility(contract, fresh, now=NOW, settings=settings,
                                   orderbook=make_orderbook(contract), candle_history_bars=100,
                                   latest_candle_at=NOW - timedelta(minutes=5))
    assert passing.eligible and passing.reasons == []
    assert "tick_size" not in contract.missing_fields  # no arbitrary requirement on metadata


def test_dynamic_rankings_use_multiple_features_not_only_24h_change():
    settings = ScannerSettings(min_quote_volume_usd=1_000, max_spread_bps=20, min_depth_usd=1000)
    a = make_contract(PerpExchange.BINANCE, "AAAUSDT", "AAA")
    b = make_contract(PerpExchange.BYBIT, "BBBUSDT", "BBB")
    c = make_contract(PerpExchange.OKX, "CCC-USDT-SWAP", "CCC")
    ta = make_ticker(a, change=20.0, volume=100_000_000)
    tb = make_ticker(b, change=10.0, volume=100_000_000)
    tc = make_ticker(c, change=-15.0, volume=100_000_000)
    features = [
        make_feature(a, ta, now=NOW, settings=settings, orderbook=make_orderbook(a),
                     candle_history_bars=100, latest_candle_at=NOW - timedelta(minutes=5),
                     volume_baseline=10_000_000, oi_baseline=1000, enriched=True),
        make_feature(b, tb, now=NOW, settings=settings, orderbook=make_orderbook(b),
                     candle_history_bars=100, latest_candle_at=NOW - timedelta(minutes=5),
                     volume_baseline=20_000_000, oi_baseline=100, enriched=True),  # 10x OI
        make_feature(c, tc, now=NOW, settings=settings, orderbook=make_orderbook(c),
                     candle_history_bars=100, latest_candle_at=NOW - timedelta(minutes=5),
                     volume_baseline=100_000_000, oi_baseline=1000, enriched=True),
    ]
    scored = score_features(features)
    rankings = dynamic_rankings(scored, limit=3)
    assert rankings["gainers"][0]["contract_id"] == "binance:AAAUSDT"
    assert rankings["losers"][0]["contract_id"] == "okx:CCC-USDT-SWAP"
    assert [row["contract_id"] for row in rankings["oi_expansion"]][:2] == [
        "bybit:BBBUSDT", "binance:AAAUSDT"]
    scores = {item.contract.contract_id: item.rank_score for item in scored}
    assert all(score is not None for score in scores.values())
    assert scores["binance:AAAUSDT"] != 1.0  # composite score, not change-only
    assert rankings["unusual"] and len(rankings["unusual"]) == 3


def test_cross_exchange_comparison_checks_quotes_funding_intervals_and_timestamps():
    settings = ScannerSettings(max_data_age_seconds=300, max_cross_exchange_lag_seconds=60)
    binance = make_contract(PerpExchange.BINANCE, "BTCUSDT")
    bybit = make_contract(PerpExchange.BYBIT, "BTCUSDT")
    okx = make_contract(PerpExchange.OKX, "BTC-USDT-SWAP", "BTC", quote="USDT", margin=MarginType.LINEAR)
    inverse = make_contract(PerpExchange.OKX, "BTC-USD-SWAP", "BTC", quote="USD", margin=MarginType.INVERSE)
    hyper = make_contract(PerpExchange.HYPERLIQUID, "BTC", quote="USDC")
    contracts = {item.contract_id: item for item in (binance, bybit, okx, inverse, hyper)}
    tickers = {
        binance.contract_id: make_ticker(binance, price=100.0, fetched_at=NOW, source_timestamp=NOW,
                                         funding=0.0001, interval=8.0),
        bybit.contract_id: make_ticker(bybit, price=101.0, fetched_at=NOW, source_timestamp=NOW,
                                       funding=0.0002, interval=None),
        okx.contract_id: make_ticker(okx, price=100.5, fetched_at=NOW, source_timestamp=NOW,
                                     funding=0.0001, interval=4.0),
        inverse.contract_id: make_ticker(inverse, price=99.0, fetched_at=NOW, source_timestamp=NOW),
        hyper.contract_id: make_ticker(hyper, price=100.0, fetched_at=NOW, source_timestamp=None,
                                       funding=0.00001, interval=1.0),
    }
    groups = cross_exchange_comparisons(contracts, tickers, now=NOW, settings=settings)
    assert len(groups) == 1
    group = groups[0]
    assert group["underlying"] == "BTC"
    # source timestamp missing on Hyperliquid is explicitly non-comparable.
    assert group["comparable"] is False and "source_timestamp_missing_hyperliquid" in group["reasons"]
    assert all(row["contract_id"] != "okx:BTC-USD-SWAP" for row in group["prices"])  # inverse excluded
    by_exchange = {row["exchange"]: row for row in group["prices"]}
    assert by_exchange["okx"]["funding_rate_8h"] == pytest.approx(0.0002)
    assert by_exchange["hyperliquid"]["funding_rate_8h"] == pytest.approx(0.00008)
    assert by_exchange["bybit"]["funding_rate_8h"] is None
    assert by_exchange["hyperliquid"]["quote_currency"] == "USDC"
    # Fresh comparable group with timestamps.
    tickers[hyper.contract_id] = make_ticker(hyper, price=100.0, fetched_at=NOW,
                                             source_timestamp=NOW, funding=0.00001, interval=1.0)
    group = cross_exchange_comparisons(contracts, tickers, now=NOW, settings=settings)[0]
    assert group["comparable"] is True and group["max_divergence_pct"] is not None
    stale_contract = make_ticker(binance, price=100.0, fetched_at=NOW - timedelta(seconds=900))
    tickers[binance.contract_id] = stale_contract
    group = cross_exchange_comparisons(contracts, tickers, now=NOW, settings=settings)[0]
    assert group["comparable"] is False and "stale_binance" in group["reasons"]
    # Timestamp skew between venues is rejected.
    tickers[binance.contract_id] = make_ticker(binance, price=100.0, fetched_at=NOW,
                                               source_timestamp=NOW - timedelta(seconds=120))
    group = cross_exchange_comparisons(contracts, tickers, now=NOW, settings=settings)[0]
    assert "timestamp_skew_above_limit" in group["reasons"]


class FakeGateway:
    def __init__(self, *, success: bool = True):
        now = datetime.now(timezone.utc)
        self._stats = {"requests": 3, "cache_hits": 1, "coalesced": 0, "rate_limited": 0,
                       "last_attempt_at": now, "last_success_at": now if success else None,
                       "last_error_type": None if success else "ProviderError"}
    def stats(self):
        return dict(self._stats)


class FakeProvider:
    capabilities = {"liquidations": "supported_recent_public", "order_books": "supported"}
    limitations = ["Test provider limitation."]
    def __init__(self, exchange: PerpExchange, *, fail: bool = False,
                 price: float = 100.0, change: float = 5.0, volume: float = 100_000_000.0,
                 volume_baseline: float = 50_000_000.0, oi_baseline: float = 1000.0,
                 candles: list[OHLCVCandle] | None = None, funding: float | None = 0.0001,
                 interval: float | None = 8.0, contract: Contract | None = None):
        self.exchange = exchange
        self.fail = fail
        self.contract = contract or make_contract(exchange, "BTCUSDT", "BTC")
        self.price = price
        self.change = change
        self.volume = volume
        self.volume_baseline = volume_baseline
        self.oi_baseline = oi_baseline
        self.candles = candles or make_candles(120)
        self.funding = funding
        self.interval = interval
        self.gateway = FakeGateway(success=not fail)
        self.calls = 0

    async def discover_contracts(self):
        self.calls += 1
        if self.fail:
            raise RuntimeError("simulated provider outage")
        return [self.contract]

    async def fetch_tickers(self):
        if self.fail:
            raise RuntimeError("simulated provider outage")
        now = datetime.now(timezone.utc)
        ticker = make_ticker(self.contract, price=self.price, change=self.change,
                             volume=self.volume, fetched_at=now, source_timestamp=now,
                             funding=self.funding, interval=self.interval)
        return [ticker]

    async def fetch_candles(self, native_symbol, timeframe="1h", limit=100):
        return list(self.candles)[-int(limit):]

    async def fetch_volume_baseline(self, native_symbol, days=7, now=None):
        return self.volume_baseline

    async def fetch_taker_buy_sell_imbalance(self, native_symbol, bars=24):
        return 0.2

    async def fetch_open_interest_history(self, native_symbol, days=8):
        return [self.oi_baseline] * 3

    async def fetch_liquidations(self, native_symbol, limit=100):
        return {"notional_usd": 2_500_000.0, "count": 4, "window": "test"}

    async def fetch_funding_history(self, native_symbol, limit=100):
        return [{"timestamp": datetime.now(timezone.utc), "rate": self.funding, "mark_price": self.price}]

    async def fetch_funding_rate(self, native_symbol):
        return {"rate": self.funding, "funding_interval_hours": self.interval,
                "next_funding_time": None, "timestamp": datetime.now(timezone.utc)}

    async def fetch_open_interest(self, native_symbol):
        return {"open_interest_base": 1000.0, "open_interest_quote": None,
                "timestamp": datetime.now(timezone.utc)}

    async def fetch_order_book(self, native_symbol, limit=20, band_bps=50.0):
        now = datetime.now(timezone.utc)
        return make_orderbook(self.contract, fetched_at=now)

    async def aclose(self):
        pass


def test_provider_outage_isolated_and_partial_failure_health():
    settings = ScannerSettings(min_quote_volume_usd=1000, min_depth_usd=1000, min_candle_history_bars=24,
                               enrichment_limit=5)
    good = FakeProvider(PerpExchange.BINANCE)
    bad = FakeProvider(PerpExchange.BYBIT, fail=True)
    service = PerpetualIntelligenceService(settings=settings,
                                           providers={PerpExchange.BINANCE: good, PerpExchange.BYBIT: bad})
    scan = asyncio.run(service.refresh(force=True, now=datetime.now(timezone.utc)))
    assert scan["counts"]["providers_failed"] == 1
    assert scan["provider_errors"] == {"bybit": "RuntimeError"}
    assert scan["counts"]["contracts_discovered"] == 1
    health = {item.exchange.value: item for item in service.provider_health()}
    assert health["binance"].availability == "available"
    assert health["bybit"].availability == "unavailable"
    assert health["bybit"].last_error_type == "RuntimeError"
    assert health["binance"].limitations == ["Test provider limitation."]


def test_okx_mark_price_is_fetched_per_symbol_when_bulk_ticker_omits_it():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v5/public/mark-price"
        assert request.url.params.get("instId") == "BTC-USDT-SWAP"
        return httpx.Response(200, json={"data": [{"instId": "BTC-USDT-SWAP", "markPx": "101.5",
                                                 "ts": "1780315200000"}]})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = okx_provider.OkxPerpProvider(
            okx_provider.OkxPerpProvider.build_gateway(client=client))
        result = await provider.fetch_mark_price("BTC-USDT-SWAP")
        assert result is not None and result["mark_price"] == 101.5
        assert result["timestamp"] is not None
        await client.aclose()

    asyncio.run(run())


def test_gateway_rate_limit_retry_cache_and_deduplication():
    fake_now = {"t": 0.0}
    sleeps: list[float] = []

    async def fake_sleep(seconds: float):
        sleeps.append(seconds)
        fake_now["t"] += seconds

    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate"})
        return httpx.Response(200, json={"ok": calls["n"]})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        gateway = ProviderGateway("binance", rate_limit=RateLimit(requests_per_minute=1,
                                  min_interval_seconds=0.5, max_retries=2),
                                  client=client, clock=lambda: fake_now["t"], sleep=fake_sleep)
        first = await gateway.get_json("https://example.test/a", ttl_seconds=60)
        second = await gateway.get_json("https://example.test/a", ttl_seconds=60)  # cache hit
        assert first == {"ok": 2} and second == {"ok": 2}
        assert calls["n"] == 2 and 1.0 in sleeps
        assert gateway.stats()["cache_hits"] == 1
        assert gateway.stats()["rate_limited"] == 1
        # Different cache key is rate limited by the per-minute window.
        third = await gateway.get_json("https://example.test/b", ttl_seconds=60)
        assert third["ok"] == 3 and any(amount > 0 for amount in sleeps)
        # Concurrent duplicate reads share one request.
        calls["n"] = 10
        results = await asyncio.gather(*[gateway.get_json("https://example.test/c", ttl_seconds=60)
                                         for _ in range(3)])
        assert results[0] == results[1] == results[2]
        assert calls["n"] == 11 and gateway.stats()["coalesced"] == 2
        await client.aclose()

    asyncio.run(run())


def test_movement_explanation_separates_measured_evidence_and_no_confirmed_catalyst():
    contract = make_contract(PerpExchange.BINANCE)
    ticker = make_ticker(contract, change=8.0)
    orderbook = make_orderbook(contract)
    candles = make_candles(60, start_price=90, step=0.4)
    feature = make_feature(contract, ticker, now=NOW, settings=ScannerSettings(),
                           orderbook=orderbook, candle_history_bars=60,
                           latest_candle_at=NOW, volume_baseline=50_000_000,
                           oi_baseline=800, liquidation_notional=1_000_000, enriched=True)
    explanation = build_movement_explanation(
        contract, ticker, feature=feature, orderbook=orderbook, candles=candles,
        btc_candles=candles, verified_events=None, now=NOW)
    assert explanation.catalyst_status == "no_confirmed_catalyst"
    assert explanation.catalyst_text == "No confirmed catalyst"
    assert explanation.catalyst_references == []
    assert any("24h price change" in item for item in explanation.measured_evidence)
    assert any("volume is" in item for item in explanation.measured_evidence)
    assert explanation.interpretation
    assert "no_verified_news_source_supplied" in explanation.data_warnings
    assert "oi_expansion_unavailable" not in explanation.data_warnings
    verified = build_movement_explanation(
        contract, ticker, feature=feature, orderbook=orderbook, candles=candles,
        verified_events=[{"source": "exchange announcement", "title": "Listing update",
                          "url": "https://example.test/notice", "published_at": "2026-06-01T10:00:00Z"}],
        now=NOW)
    assert verified.catalyst_status == "confirmed"
    assert verified.catalyst_references[0]["source"] == "exchange announcement"


def make_bullish_candles() -> list[OHLCVCandle]:
    # Piecewise trend: swing highs 110, 128, 138, 150; swing lows 104, 117, 124; final close 126.
    anchors = [100, 110, 104, 128, 117, 138, 124, 150, 126]
    path: list[float] = []
    for left, right in zip(anchors, anchors[1:]):
        steps = 10
        for index in range(steps):
            path.append(left + (right - left) * index / steps)
    path.append(anchors[-1])
    # Keep the final two bars near the close so no new swing forms after the pullback.
    return make_candles(len(path), path=path)


def test_opportunity_uses_liquidity_first_stop_rr_gate_and_leverage_justification():
    contract = make_contract(PerpExchange.BINANCE, "BTCUSDT", max_leverage=50.0)
    ticker = make_ticker(contract, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    orderbook = make_orderbook(contract, spread_bps=2.0, depth=2_000_000.0)
    candles = make_bullish_candles()
    settings = ScannerSettings(min_net_reward_risk=2.0)
    assessment = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook, settings=settings,
        equity=10_000.0, risk_percent=1.0, fee_bps_per_side=5.0, slippage_bps_per_side=2.0,
        now=datetime.now(timezone.utc))
    assert assessment.direction == "LONG"
    assert assessment.entry_low < assessment.entry_high
    assert assessment.stop_loss < assessment.stop_anchor < assessment.entry_low
    assert len(assessment.targets) == 3
    assert assessment.targets[0]["price"] < assessment.targets[1]["price"] < assessment.targets[2]["price"]
    assert assessment.reward_risk["tp2_net"] >= 2.0
    assert assessment.leverage["recommended"] <= assessment.leverage["max_safe_leverage_for_stop"]
    assert assessment.leverage["recommended"] <= 50.0
    assert assessment.liquidation["mark_price_liquidation_estimate"] < assessment.stop_loss
    assert assessment.liquidation["stop_inside_safe_liquidation_buffer"] is True
    assert assessment.loss_at_stop["estimated_amount"] > 0
    assert assessment.loss_at_stop["percent_of_account_equity"] == pytest.approx(1.0, abs=0.1)
    assert assessment.costs["fee_bps_per_side"] == 5.0
    assert assessment.costs["spread_bps"] == 2.0
    assert all("net_return_on_margin_percent" in target for target in assessment.targets)
    assert assessment.confidence in {"low", "medium", "high"}
    assert assessment.explanation is not None
    assert assessment.explanation.catalyst_text == "No confirmed catalyst"
    # A strict net reward/risk gate rejects instead of manufacturing a setup.
    rejected = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=50.0), equity=10_000.0,
        now=datetime.now(timezone.utc))
    assert rejected.direction == "WAIT"
    assert "initial research gate" in rejected.reason
    # A very wide stop produces WAIT or lower leverage, never a fixed-percentage stop.
    wide = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook, settings=settings,
        equity=10_000.0, max_stop_fraction=0.005, now=datetime.now(timezone.utc))
    assert wide.direction == "WAIT" and "too_wide" in wide.reason


def test_api_contracts_are_read_only_and_require_authentication(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite"))
    monkeypatch.setenv("WHALE_DB_PATH", str(tmp_path / "whales.sqlite"))
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)
    monkeypatch.delenv("WHALE_INTELLIGENCE_ENABLED", raising=False)
    candles = make_bullish_candles()
    providers = {
        PerpExchange.BINANCE: FakeProvider(PerpExchange.BINANCE, price=126.0, candles=candles),
        PerpExchange.BYBIT: FakeProvider(PerpExchange.BYBIT, price=126.2, candles=candles),
    }
    service = PerpetualIntelligenceService(
        settings=ScannerSettings(min_quote_volume_usd=1000, min_depth_usd=1000,
                                 min_candle_history_bars=24, enrichment_limit=5),
        providers=providers)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/perpetuals/exchanges").status_code == 401
        login(client)
        client.app.state.perpetuals = service
        exchanges = client.get("/perpetuals/exchanges")
        assert exchanges.status_code == 200
        body = exchanges.json()
        assert {item["exchange"] for item in body["items"]} == {"binance", "bybit"}
        assert "credentials" in body["note"]
        movers = client.get("/perpetuals/movers", params={"limit": 5})
        assert movers.status_code == 200
        movers_body = movers.json()
        assert {"gainers", "losers", "unusual", "volume_expansion", "oi_expansion",
                "liquidations", "funding_extremes"} <= set(movers_body["rankings"])
        assert movers_body["counts"]["contracts_discovered"] == 2
        contracts = client.get("/perpetuals/contracts", params={"exchange": "binance"})
        assert contracts.status_code == 200
        assert contracts.json()["total"] == 1
        detail = client.get("/perpetuals/contracts/binance:BTCUSDT")
        assert detail.status_code == 200
        detail_body = detail.json()
        assert detail_body["contract"]["contract_id"] == "binance:BTCUSDT"
        assert detail_body["explanation"]["catalyst_text"] == "No confirmed catalyst"
        assert detail_body["orderbook"] is not None
        compare = client.get("/perpetuals/compare", params={"underlying": "BTC"})
        assert compare.status_code == 200 and compare.json()["groups"]
        candidate = client.get("/perpetuals/candidates/binance:BTCUSDT",
                               params={"equity": 10000, "risk_percent": 1})
        assert candidate.status_code == 200
        candidate_body = candidate.json()
        assert candidate_body["research_only"] is True
        assert candidate_body["direction"] in {"LONG", "SHORT", "WAIT"}
        assert "disclaimer" in candidate_body
        assert client.get("/perpetuals/contracts/binance:NOPE").status_code == 404
        # Read-only surface: no mutating routes exist.
        assert client.post("/perpetuals/movers").status_code == 405


def test_okx_liquidations_use_underlying_and_parse_notional():
    contract = okx_provider.parse_contracts([{
        "instId": "BTC-USDT-SWAP", "instType": "SWAP", "settleCcy": "USDT", "ctType": "linear",
        "ctVal": "0.01", "ctValCcy": "BTC", "ctMult": "1", "tickSz": "0.1", "minSz": "0.01",
        "lever": "100", "state": "live", "listTime": 1600000000000,
    }])[0]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v5/public/liquidation-orders"
        assert request.url.params.get("uly") == "BTC-USDT"
        assert request.url.params.get("instId") is None
        return httpx.Response(200, json={"code": "0", "data": [{
            "instId": "BTC-USDT-SWAP", "instType": "SWAP", "instFamily": "BTC-USDT",
            "uly": "BTC-USDT", "details": [{"sz": "2", "bkPx": "100", "ts": "1780315200000"}],
        }]})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = okx_provider.OkxPerpProvider(okx_provider.OkxPerpProvider.build_gateway(client=client))
        provider._contracts = {contract.native_symbol: contract}
        result = await provider.fetch_liquidations(contract.native_symbol, limit=5)
        assert result is not None
        assert result["count"] == 1
        assert result["notional_usd"] == pytest.approx(2.0)
        await client.aclose()

    asyncio.run(run())


def test_okx_funding_rate_derives_interval_from_timestamps():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v5/public/funding-rate"
        return httpx.Response(200, json={"code": "0", "data": [{
            "instId": "BTC-USDT-SWAP", "fundingRate": "0.0001",
            "fundingTime": "1780329600000", "prevFundingTime": "1780300800000",
            "nextFundingTime": "1780358400000", "ts": "1780315200000",
        }]})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = okx_provider.OkxPerpProvider(okx_provider.OkxPerpProvider.build_gateway(client=client))
        result = await provider.fetch_funding_rate("BTC-USDT-SWAP")
        assert result is not None
        assert result["rate"] == pytest.approx(0.0001)
        assert result["funding_interval_hours"] == pytest.approx(8.0)
        await client.aclose()

    asyncio.run(run())


def test_bybit_open_interest_history_is_normalized_to_ascending():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v5/market/open-interest"
        return httpx.Response(200, json={"retCode": 0, "result": {"list": [
            {"openInterest": "300", "timestamp": "3000"},
            {"openInterest": "200", "timestamp": "2000"},
            {"openInterest": "100", "timestamp": "1000"},
        ]}})

    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        provider = bybit_provider.BybitPerpProvider(bybit_provider.BybitPerpProvider.build_gateway(client=client))
        result = await provider.fetch_open_interest_history("BTCUSDT", days=3)
        assert result == [100.0, 200.0, 300.0]
        await client.aclose()

    asyncio.run(run())


def test_hyperliquid_contract_does_not_mark_known_funding_interval_missing():
    payload = [
        {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 50, "isDelisted": False}]},
        [{"markPx": "100", "midPx": "99.9", "oraclePx": "99.8", "prevDayPx": "90",
          "dayNtlVlm": "50000000", "funding": "0.0000125", "openInterest": "1000"}],
    ]
    contracts, _ = hyperliquid_provider.parse_universe(payload)
    assert "funding_interval_hours" not in contracts[0].missing_fields
    assert contracts[0].funding_interval_hours == 1.0


def test_qualified_perpetual_assessment_converts_to_signal_payload():
    from app.perpetuals.publishing import STRATEGY_NAME, signal_create_from_assessment
    from app.signals.repository import ActiveSignalConflict, SignalRepository
    contract = make_contract(PerpExchange.BINANCE, "BTCUSDT", max_leverage=50.0)
    ticker = make_ticker(contract, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    orderbook = make_orderbook(contract, spread_bps=2.0, depth=2_000_000.0)
    assessment = assess_opportunity(
        contract, make_bullish_candles(), ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=2.0), equity=10_000.0, risk_percent=1.0,
        now=datetime.now(timezone.utc))
    assert assessment.direction == "LONG"
    request = signal_create_from_assessment(assessment, contract, account_equity=10_000.0, risk_percent=1.0)
    assert request.strategy_name == STRATEGY_NAME
    assert request.instrument_id == "binance:BTCUSDT" and request.symbol == "BTC/USDT"
    assert request.direction.value == "LONG"
    assert request.target3 == assessment.targets[2]["price"]
    assert request.risk_profile["cost_model"]["fee_bps_per_side"] == assessment.costs["fee_bps_per_side"]
    assert request.risk_profile["liquidation"]["stop_inside_safe_liquidation_buffer"] is True
    assert request.risk_profile["leverage"]["recommended"] == assessment.leverage["recommended"]
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as directory:
        repo = SignalRepository(Path(directory) / "signals.sqlite")
        first = repo.create_signal(request, dedupe_key="perp-1", require_no_active=True)
        assert repo.list_signals(limit=10)[1] == 1
        with pytest.raises(ActiveSignalConflict):
            repo.create_signal(request, dedupe_key="perp-2", require_no_active=True)
        assert first.signal_id
    # WAIT assessments are never published.
    rejected = assess_opportunity(
        contract, make_bullish_candles(), ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=50.0), equity=10_000.0,
        now=datetime.now(timezone.utc))
    assert rejected.direction == "WAIT"
    with pytest.raises(ValueError, match="LONG/SHORT"):
        signal_create_from_assessment(rejected, contract)


def test_service_publish_candidate_stores_qualified_setup_and_blocks_duplicate(tmp_path):
    from app.perpetuals.publishing import STRATEGY_NAME
    from app.signals.repository import SignalRepository
    contract = make_contract(PerpExchange.BINANCE, "BTCUSDT", "BTC", max_leverage=50.0)
    provider = FakeProvider(PerpExchange.BINANCE, price=126.0, candles=make_bullish_candles(), contract=contract)
    settings = ScannerSettings(min_quote_volume_usd=1000, min_depth_usd=1000,
                               min_candle_history_bars=24, enrichment_limit=5,
                               min_net_reward_risk=2.0, account_equity=10_000.0, risk_percent=1.0)
    service = PerpetualIntelligenceService(settings=settings, providers={PerpExchange.BINANCE: provider})
    repo = SignalRepository(tmp_path / "perp-signals.sqlite")
    first = asyncio.run(service.publish_candidate("binance:BTCUSDT", repo))
    assert first["published"] is True
    assert first["signal"].strategy_name == STRATEGY_NAME
    assert repo.list_signals(limit=10)[1] == 1
    second = asyncio.run(service.publish_candidate("binance:BTCUSDT", repo))
    assert second["published"] is False and second["existing_signal_id"] == first["signal"].signal_id
    assert repo.list_signals(limit=10)[1] == 1


def test_publish_endpoint_is_disabled_without_staging_opt_in(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("PERP_SIGNAL_PUBLISHING_ENABLED", raising=False)
    from app.main import app
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        response = client.post("/perpetuals/candidates/binance:BTCUSDT/publish")
        assert response.status_code == 403


def _mirror_candles(candles: list[OHLCVCandle]) -> list[OHLCVCandle]:
    def flip(value: Decimal) -> Decimal:
        return Decimal("260") - value
    return [candle.model_copy(update={
        "open": flip(candle.open), "high": flip(candle.low),
        "low": flip(candle.high), "close": flip(candle.close),
    }) for candle in candles]


def _piecewise_candles(anchors: list[float]) -> list[OHLCVCandle]:
    path: list[float] = []
    for left, right in zip(anchors, anchors[1:]):
        for index in range(10):
            path.append(left + (right - left) * index / 10)
    path.append(anchors[-1])
    return make_candles(len(path), path=path)


def test_large_move_alone_never_creates_reversal_setup():
    from app.analysis.structure import detect_structure
    from app.indicators.technical import atr as compute_atr
    from app.perpetuals.reversal import classify_exhaustion, compute_intraday_change_percent
    contract = make_contract(PerpExchange.BINANCE, "ETHUSDT", "ETH", max_leverage=50.0)
    orderbook = make_orderbook(contract, spread_bps=2.0, depth=2_000_000.0)
    settings = ScannerSettings()
    pump_candles = _piecewise_candles(
        [160, 145, 150, 135, 140, 125, 130, 110, 104, 106, 108, 110])
    pump_structure = detect_structure(pump_candles, atr_value=float(compute_atr(pump_candles, 14)[-1]))
    assert pump_structure.bias == "bearish"
    pump = classify_exhaustion(
        pump_candles, pump_structure, price_change_24h_percent=25.0,
        intraday_change_percent=compute_intraday_change_percent(pump_candles))
    assert pump["pump"] is True and pump["reversal_confirmed"] is False
    assert pump["state"] == "pump_without_structural_reversal"
    pump_ticker = make_ticker(contract, price=float(pump_candles[-1].close), change=25.0,
                              funding=0.0001, interval=8.0)
    pump_assessment = assess_opportunity(
        contract, pump_candles, ticker=pump_ticker, orderbook=orderbook, settings=settings,
        equity=10_000.0, now=datetime.now(timezone.utc))
    assert pump_assessment.direction == "WAIT"
    assert pump_assessment.reason == "large_pump_without_structural_reversal_evidence"

    dump_candles = _mirror_candles(pump_candles)
    dump_structure = detect_structure(dump_candles, atr_value=float(compute_atr(dump_candles, 14)[-1]))
    assert dump_structure.bias == "bullish"
    dump = classify_exhaustion(
        dump_candles, dump_structure, price_change_24h_percent=-25.0,
        intraday_change_percent=compute_intraday_change_percent(dump_candles))
    assert dump["dump"] is True and dump["reversal_confirmed"] is False
    assert dump["state"] == "dump_without_structural_reversal"
    dump_ticker = make_ticker(contract, price=float(dump_candles[-1].close), change=-25.0,
                              funding=0.0001, interval=8.0)
    dump_assessment = assess_opportunity(
        contract, dump_candles, ticker=dump_ticker, orderbook=orderbook, settings=settings,
        equity=10_000.0, now=datetime.now(timezone.utc))
    assert dump_assessment.direction == "WAIT"
    assert dump_assessment.reason == "large_dump_without_structural_reversal_evidence"


def test_confirmed_pump_reversal_generates_valid_short_setup():
    contract = make_contract(PerpExchange.BINANCE, "ETHUSDT", "ETH", max_leverage=50.0)
    candles = _mirror_candles(make_bullish_candles())
    ticker = make_ticker(contract, price=float(candles[-1].close), change=-4.0,
                         funding=0.0001, interval=8.0)
    orderbook = make_orderbook(contract, spread_bps=2.0, depth=2_000_000.0)
    assessment = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=2.0), equity=10_000.0,
        risk_percent=1.0, fee_bps_per_side=5.0, slippage_bps_per_side=2.0,
        now=datetime.now(timezone.utc))
    assert assessment.direction == "SHORT"
    assert assessment.setup_type == "pump_exhaustion_reversal"
    assert assessment.exhaustion_state == "pump_exhaustion_reversal_candidate"
    assert "bearish_structure_break" in assessment.reversal_evidence
    assert assessment.entry_low < assessment.entry_high
    assert assessment.stop_loss > assessment.stop_anchor > assessment.entry_high
    assert len(assessment.targets) == 3
    prices = [target["price"] for target in assessment.targets]
    assert prices[0] > prices[1] > prices[2]
    assert assessment.reward_risk["tp2_net"] >= 2.0
    assert assessment.leverage["recommended"] <= assessment.leverage["max_safe_leverage_for_stop"]
    assert assessment.leverage["recommended"] <= 50.0
    assert assessment.liquidation["mark_price_liquidation_estimate"] > assessment.stop_loss
    assert assessment.liquidation["stop_inside_safe_liquidation_buffer"] is True
    assert assessment.loss_at_stop["percent_of_account_equity"] == pytest.approx(1.0, abs=0.1)
    assert "Setup type: pump_exhaustion_reversal" in assessment.reason


def test_dynamic_rankings_surface_pumps_dumps_crowding_and_confirmed_reversals():
    settings = ScannerSettings(min_quote_volume_usd=1000, max_spread_bps=20, min_depth_usd=1000)
    a = make_contract(PerpExchange.BINANCE, "AAAUSDT", "AAA")
    b = make_contract(PerpExchange.BYBIT, "BBBUSDT", "BBB")
    c = make_contract(PerpExchange.OKX, "CCC-USDT-SWAP", "CCC")
    d = make_contract(PerpExchange.HYPERLIQUID, "DDD", "DDD")
    e = make_contract(PerpExchange.BINANCE, "EEEUSDT", "EEE")
    fresh = NOW - timedelta(minutes=5)
    entries = [
        make_feature(a, make_ticker(a, change=18.0, volume=100_000_000, funding=0.0001, interval=8.0),
                     now=NOW, settings=settings, orderbook=make_orderbook(a),
                     candle_history_bars=100, latest_candle_at=fresh, volume_baseline=50_000_000,
                     oi_baseline=1000, enriched=True, intraday_change_percent=9.0,
                     exhaustion_state="pump_without_structural_reversal",
                     reversal_evidence=["lower_high"]),
        make_feature(b, make_ticker(b, change=-16.0, volume=100_000_000, funding=0.0001, interval=8.0),
                     now=NOW, settings=settings, orderbook=make_orderbook(b),
                     candle_history_bars=100, latest_candle_at=fresh, volume_baseline=50_000_000,
                     oi_baseline=1000, enriched=True, intraday_change_percent=-8.0,
                     exhaustion_state="dump_without_structural_reversal",
                     reversal_evidence=["higher_low"]),
        make_feature(c, make_ticker(c, change=6.0, volume=100_000_000, funding=0.001, interval=8.0, oi=2000),
                     now=NOW, settings=settings, orderbook=make_orderbook(c),
                     candle_history_bars=100, latest_candle_at=fresh, volume_baseline=50_000_000,
                     oi_baseline=1000, enriched=True),
        make_feature(d, make_ticker(d, change=-6.0, volume=100_000_000, funding=-0.001, interval=8.0, oi=2000),
                     now=NOW, settings=settings, orderbook=make_orderbook(d),
                     candle_history_bars=100, latest_candle_at=fresh, volume_baseline=50_000_000,
                     oi_baseline=1000, enriched=True),
        make_feature(e, make_ticker(e, change=12.0, volume=100_000_000, funding=0.0001, interval=8.0),
                     now=NOW, settings=settings, orderbook=make_orderbook(e),
                     candle_history_bars=100, latest_candle_at=fresh, volume_baseline=50_000_000,
                     oi_baseline=1000, enriched=True, intraday_change_percent=7.0,
                     exhaustion_state="pump_exhaustion_reversal_candidate",
                     reversal_evidence=["bearish_structure_break", "lower_high"]),
    ]
    assert entries[2].crowding == "crowded_long" and entries[2].funding_extreme is True
    assert entries[3].crowding == "crowded_short" and entries[3].funding_extreme is True
    rankings = dynamic_rankings(entries, limit=5, settings=settings)
    assert rankings["gainers"][0]["contract_id"] == "binance:AAAUSDT"
    assert rankings["losers"][0]["contract_id"] == "bybit:BBBUSDT"
    assert {row["contract_id"] for row in rankings["intraday_pumps"]} == {
        "binance:AAAUSDT", "binance:EEEUSDT"}
    assert [row["contract_id"] for row in rankings["intraday_dumps"]] == ["bybit:BBBUSDT"]
    crowded = {row["contract_id"]: row["crowding"] for row in rankings["crowded_positioning"]}
    assert crowded == {"okx:CCC-USDT-SWAP": "crowded_long", "hyperliquid:DDD": "crowded_short"}
    assert {row["contract_id"] for row in rankings["funding_extremes"]} >= {
        "okx:CCC-USDT-SWAP", "hyperliquid:DDD"}
    assert [row["contract_id"] for row in rankings["exhaustion_reversal"]] == ["binance:EEEUSDT"]
    assert rankings["volume_expansion"] and rankings["oi_expansion"]


def test_perpetual_assessment_records_decision_evidence_and_btc_context_gates():
    # High exhaustion thresholds keep this a continuation setup, not a reversal.
    settings = ScannerSettings(min_net_reward_risk=2.0, pump_exhaustion_threshold_percent=100.0,
                               intraday_move_threshold_percent=100.0)
    bullish = make_bullish_candles()
    eth = make_contract(PerpExchange.BINANCE, "ETHUSDT", "ETH", max_leverage=50.0)
    eth_ticker = make_ticker(eth, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    eth_book = make_orderbook(eth, spread_bps=2.0, depth=2_000_000.0)
    # Opposing market-wide BTC 1h trend rejects a non-BTC continuation setup.
    opposing_btc = _mirror_candles(bullish)
    rejected = assess_opportunity(
        eth, bullish, ticker=eth_ticker, orderbook=eth_book, settings=settings,
        btc_candles=opposing_btc, equity=10_000.0, now=datetime.now(timezone.utc))
    assert rejected.direction == "WAIT"
    assert rejected.reason == "market_wide_btc_trend_opposes_setup"
    assert "market-wide BTC 1h bias: bearish" in rejected.decision_evidence
    # Missing BTC data is a warning, never a rejection by itself.
    missing_btc = assess_opportunity(
        eth, bullish, ticker=eth_ticker, orderbook=eth_book, settings=settings,
        btc_candles=None, equity=10_000.0, now=datetime.now(timezone.utc))
    assert missing_btc.direction == "LONG"
    assert "btc_market_context_unavailable" in missing_btc.missing_data_warnings
    assert any("market regime" in item for item in missing_btc.decision_evidence)
    assert any("multi-timeframe" in item for item in missing_btc.decision_evidence)
    # A BTC contract is never rejected by its own market-wide BTC context check.
    btc = make_contract(PerpExchange.BINANCE, "BTCUSDT", "BTC", max_leverage=50.0)
    btc_ticker = make_ticker(btc, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    btc_book = make_orderbook(btc, spread_bps=2.0, depth=2_000_000.0)
    btc_assessment = assess_opportunity(
        btc, bullish, ticker=btc_ticker, orderbook=btc_book, settings=settings,
        btc_candles=opposing_btc, equity=10_000.0, now=datetime.now(timezone.utc))
    assert btc_assessment.direction == "LONG"
    assert "market-wide BTC context check skipped for BTC contract itself" in btc_assessment.decision_evidence


def test_reversal_evidence_is_recorded_and_net_reward_risk_gate_still_rejects():
    contract = make_contract(PerpExchange.BINANCE, "ETHUSDT", "ETH", max_leverage=50.0)
    candles = _mirror_candles(make_bullish_candles())
    ticker = make_ticker(contract, price=float(candles[-1].close), change=-4.0,
                         funding=0.0001, interval=8.0)
    orderbook = make_orderbook(contract, spread_bps=2.0, depth=2_000_000.0)
    strict = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=50.0), equity=10_000.0,
        now=datetime.now(timezone.utc))
    assert strict.direction == "WAIT"
    assert "initial research gate" in strict.reason
    assert strict.exhaustion_state == "pump_exhaustion_reversal_candidate"
    assert "bearish_structure_break" in strict.reversal_evidence
    assert any("exhaustion:" in item for item in strict.decision_evidence)
    accepted = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=2.0), equity=10_000.0,
        now=datetime.now(timezone.utc))
    assert accepted.direction == "SHORT"
    assert accepted.reward_risk["tp2_net"] >= 2.0
    assert any("exhaustion:" in item for item in accepted.decision_evidence)
