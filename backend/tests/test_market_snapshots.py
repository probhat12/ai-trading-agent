import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from app.data.binance_snapshots import BinanceSpotSnapshots, parse_ticker
from app.data.errors import ProviderError, RateLimitError
from app.data.instrument_registry import InstrumentRegistry
from app.data.market_snapshots import MarketSnapshot, MarketSnapshotRepository, MarketSnapshotService
from app.models.instruments import AssetClass, Availability, Instrument
from fastapi.testclient import TestClient
from app.main import app


def ticker(symbol="BTCUSDT", *, close_time=None):
    close_time = close_time or int(datetime.now(timezone.utc).timestamp() * 1000)
    return {"symbol": symbol, "lastPrice": "65000.25", "priceChange": "125.25",
            "priceChangePercent": "0.19", "highPrice": "66000", "lowPrice": "64000",
            "volume": "123.4", "quoteVolume": "8000000", "closeTime": close_time}


class StubHTTP:
    def __init__(self, payload): self.payload, self.calls = payload, []
    async def get_json(self, url, *, params, headers=None): self.calls.append((url, params)); return self.payload
    async def aclose(self): pass


def test_binance_ticker_parsing_and_bounded_batch():
    now = datetime.now(timezone.utc)
    parsed = parse_ticker(ticker(close_time=int(now.timestamp() * 1000)), expected_symbol="BTCUSDT", fetched_at=now)
    assert parsed.last_price == 65000.25
    assert parsed.price_change_percent_24h == 0.19
    assert parsed.base_volume_24h == 123.4 and parsed.quote_volume_24h == 8_000_000
    assert int(parsed.provider_timestamp.timestamp() * 1000) == int(now.timestamp() * 1000)
    with pytest.raises(ProviderError):
        parse_ticker({**ticker(), "lastPrice": "NaN"}, expected_symbol="BTCUSDT")
    client = StubHTTP([ticker(close_time=int(now.timestamp() * 1000))])
    provider = BinanceSpotSnapshots(http_client=client, url="https://fixture.invalid/ticker")
    result = asyncio.run(provider.fetch(["BTCUSDT"], now=now))
    assert list(result) == ["BTCUSDT"]
    assert client.calls[0][1]["symbols"] == '["BTCUSDT"]'
    with pytest.raises(ValueError):
        asyncio.run(provider.fetch([f"COIN{i}USDT" for i in range(21)]))


def resolved(pair="BTC/USDT", state=Availability.SUPPORTED):
    return Instrument(instrument_id="coingecko:bitcoin", asset_class=AssetClass.CRYPTO,
                      name="Bitcoin", symbol="BTC", provider="binance_spot",
                      provider_symbol=pair if state == Availability.SUPPORTED else None,
                      availability=state, market_data_available=state == Availability.SUPPORTED,
                      availability_reason="fixture resolution")


class StubRegistry:
    def __init__(self, instrument): self.instrument = instrument; self.calls = []
    async def resolve_crypto(self, coin_id, *, now=None): self.calls.append(coin_id); return self.instrument


class StubProvider:
    def __init__(self, *, delay=0, error=None): self.calls = []; self.delay = delay; self.error = error
    async def fetch(self, symbols, *, now=None):
        self.calls.append(list(symbols))
        if self.delay: await asyncio.sleep(self.delay)
        if self.error: raise self.error
        stamp = now or datetime.now(timezone.utc)
        return {symbol: parse_ticker(ticker(symbol, close_time=int(stamp.timestamp() * 1000)), expected_symbol=symbol, fetched_at=stamp) for symbol in symbols}
    async def aclose(self): pass


def test_canonical_resolution_distinguishes_unique_unsupported_and_ambiguous(tmp_path):
    now = datetime.now(timezone.utc)
    unsupported_service = MarketSnapshotService(StubRegistry(resolved(state=Availability.UNSUPPORTED)), MarketSnapshotRepository(tmp_path / "u.sqlite"), StubProvider())
    ambiguous_service = MarketSnapshotService(StubRegistry(resolved(state=Availability.DISCOVERABLE)), MarketSnapshotRepository(tmp_path / "a.sqlite"), StubProvider())
    invalid_service = MarketSnapshotService(StubRegistry(resolved()), MarketSnapshotRepository(tmp_path / "i.sqlite"), StubProvider())
    unsupported, ambiguous, invalid = [asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now))[0]
                                       for service in (unsupported_service, ambiguous_service, invalid_service)]
    assert unsupported.status == "unsupported" and unsupported.last_price is None
    assert ambiguous.status == "ambiguous" and ambiguous.last_price is None
    assert invalid.status == "fresh" and invalid.exchange_symbol == "BTCUSDT"
    bad_id = asyncio.run(invalid_service.get_snapshots(["forex:EUR-USD"], now=now))[0]
    assert bad_id.status == "unsupported" and bad_id.last_price is None


def test_cache_freshness_expiration_and_stale_fallback(tmp_path):
    now = datetime.now(timezone.utc)
    repository = MarketSnapshotRepository(tmp_path / "cache.sqlite")
    provider = StubProvider()
    service = MarketSnapshotService(StubRegistry(resolved()), repository, provider)
    first = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now))[0]
    assert first.status == "fresh" and len(provider.calls) == 1
    cached = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now + timedelta(seconds=10)))[0]
    assert cached.status == "fresh" and len(provider.calls) == 1
    provider.error = RateLimitError("rate limited")
    stale = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now + timedelta(seconds=20)))[0]
    assert stale.status == "stale" and stale.last_price == first.last_price and "RateLimitError" in stale.reason
    throttled = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now + timedelta(seconds=25)))[0]
    assert throttled.status == "stale" and len(provider.calls) == 2
    unavailable = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now + timedelta(minutes=6)))[0]
    assert unavailable.status == "unavailable" and unavailable.last_price is None


def test_two_worker_instances_coalesce_same_upstream_batch(tmp_path):
    async def exercise():
        now = datetime.now(timezone.utc)
        path = tmp_path / "workers.sqlite"
        first_provider, second_provider = StubProvider(delay=0.2), StubProvider(delay=0.2)
        first = MarketSnapshotService(StubRegistry(resolved()), MarketSnapshotRepository(path), first_provider)
        second = MarketSnapshotService(StubRegistry(resolved()), MarketSnapshotRepository(path), second_provider)
        results = await asyncio.gather(first.get_snapshots(["coingecko:bitcoin"], now=now),
                                       second.get_snapshots(["coingecko:bitcoin"], now=now))
        assert sum(len(provider.calls) for provider in (first_provider, second_provider)) == 1
        assert all(batch[0].status == "fresh" for batch in results)
    asyncio.run(exercise())


def test_service_rejects_oversized_batch_before_resolution(tmp_path):
    registry = StubRegistry(resolved())
    service = MarketSnapshotService(registry, MarketSnapshotRepository(tmp_path / "limit.sqlite"), StubProvider())
    ids = [f"coingecko:coin-{i}" for i in range(21)]
    with pytest.raises(ValueError):
        asyncio.run(service.get_snapshots(ids))
    assert registry.calls == []


def test_read_only_api_batch_contract_and_limit(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))

    class FixedService:
        async def get_snapshots(self, ids):
            return [MarketSnapshot(instrument_id=item, exchange_symbol="BTCUSDT", last_price=10,
                                   status="fresh", provider_timestamp=datetime.now(timezone.utc),
                                   fetched_at=datetime.now(timezone.utc), freshness_seconds=0) for item in ids]
        async def aclose(self): pass

    with TestClient(app) as client:
        app.state.market_snapshot_service = FixedService()
        response = client.get("/market/snapshots", params={"instrument_ids": "coingecko:bitcoin"})
        assert response.status_code == 200
        assert response.json()["items"][0]["exchange_symbol"] == "BTCUSDT"
        oversized = ",".join(f"coingecko:coin-{i}" for i in range(21))
        assert client.get("/market/snapshots", params={"instrument_ids": oversized}).status_code == 422
        assert client.post("/market/snapshots", json={}).status_code == 405
