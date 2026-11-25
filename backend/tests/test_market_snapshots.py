import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import httpx
from app.data.binance_snapshots import BinanceSpotSnapshots, parse_ticker
from app.data.errors import ProviderError, RateLimitError
from app.data.http import AsyncJSONClient
from app.data.instrument_registry import InstrumentRegistry
from app.data.market_snapshots import MarketSnapshot, MarketSnapshotRepository, MarketSnapshotService
from app.models.instruments import AssetClass, Availability, Instrument
from fastapi.testclient import TestClient
from app.main import app
from conftest import login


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
    with pytest.raises(ValueError):
        asyncio.run(provider.fetch(["BTC/USDT"]))
    malformed = BinanceSpotSnapshots(http_client=StubHTTP({"unexpected": "object"}), url="https://fixture.invalid/ticker")
    with pytest.raises(ProviderError):
        asyncio.run(malformed.fetch(["BTCUSDT"], now=now))
    mismatch = BinanceSpotSnapshots(http_client=StubHTTP([ticker("ETHUSDT")]), url="https://fixture.invalid/ticker")
    with pytest.raises(ProviderError):
        asyncio.run(mismatch.fetch(["BTCUSDT"], now=now))


def test_http_rate_limit_retry_after_server_error_timeout_and_connection_failure():
    async def request_status(status, headers=None):
        async def handler(request): return httpx.Response(status, headers=headers, json={"code": -1003})
        client = AsyncJSONClient(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), max_retries=0)
        try:
            await client.get_json("https://fixture.invalid", params={})
        finally:
            await client.client.aclose()

    async def request_failure(error_type):
        async def handler(request): raise error_type("offline", request=request)
        client = AsyncJSONClient(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)), max_retries=0)
        try:
            await client.get_json("https://fixture.invalid", params={})
        finally:
            await client.client.aclose()

    async def exercise():
        with pytest.raises(RateLimitError) as rate:
            await request_status(429, {"Retry-After": "17"})
        assert rate.value.retry_after == 17
        with pytest.raises(ProviderError, match="HTTP error 503"):
            await request_status(503)
        with pytest.raises(ProviderError, match="request failed"):
            await request_failure(httpx.ReadTimeout)
        with pytest.raises(ProviderError, match="request failed"):
            await request_failure(httpx.ConnectError)
    asyncio.run(exercise())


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
    duplicate = asyncio.run(invalid_service.get_snapshots(["coingecko:bitcoin", "coingecko:bitcoin"], now=now))
    assert len(duplicate) == 1 and duplicate[0].instrument_id == "coingecko:bitcoin"



def test_exact_selected_pair_is_rechecked_against_verified_listings(tmp_path):
    now = datetime.now(timezone.utc)
    class PairRegistry(StubRegistry):
        async def crypto_listings(self, coin_id, *, now=None):
            return [resolved("DOGE/USDT"), resolved("DOGE/USDC")]
    registry = PairRegistry(resolved(state=Availability.DISCOVERABLE))
    service = MarketSnapshotService(registry, MarketSnapshotRepository(tmp_path / "pair.sqlite"), StubProvider())
    selected = asyncio.run(service.get_snapshots(["coingecko:dogecoin|DOGE-USDC"], now=now))[0]
    assert selected.status == "fresh" and selected.exchange_symbol == "DOGEUSDC"
    malformed = asyncio.run(service.get_snapshots(["coingecko:dogecoin|"], now=now))[0]
    assert malformed.status == "unsupported" and malformed.last_price is None
    assert registry.calls == []

    removed = PairRegistry(resolved(state=Availability.DISCOVERABLE))
    removed.crypto_listings = lambda coin_id, *, now=None: asyncio.sleep(0, result=[resolved("DOGE/USDT")])
    unavailable = asyncio.run(MarketSnapshotService(removed, MarketSnapshotRepository(tmp_path / "removed.sqlite"), StubProvider())
                              .get_snapshots(["coingecko:dogecoin|DOGE-USDC"], now=now))[0]
    assert unavailable.status == "unsupported" and unavailable.last_price is None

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


def test_missing_provider_ticker_and_persisted_retry_cooldown_never_emit_a_price(tmp_path):
    now = datetime.now(timezone.utc)
    repository = MarketSnapshotRepository(tmp_path / "missing.sqlite")
    missing = BinanceSpotSnapshots(http_client=StubHTTP([]), url="https://fixture.invalid/ticker")
    service = MarketSnapshotService(StubRegistry(resolved()), repository, missing)
    absent = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now))[0]
    assert absent.status == "unavailable" and absent.last_price is None

    rate_limited_provider = StubProvider(error=RateLimitError("limited", retry_after=90))
    rate_limited = MarketSnapshotService(StubRegistry(resolved()), repository, rate_limited_provider)
    first = asyncio.run(rate_limited.get_snapshots(["coingecko:bitcoin"], now=now + timedelta(minutes=1)))[0]
    second_worker_provider = StubProvider()
    second_worker = MarketSnapshotService(StubRegistry(resolved()), MarketSnapshotRepository(tmp_path / "missing.sqlite"), second_worker_provider)
    cooled = asyncio.run(second_worker.get_snapshots(["coingecko:bitcoin"], now=now + timedelta(minutes=1, seconds=1)))[0]
    assert first.status == cooled.status == "unavailable"
    assert first.last_price is cooled.last_price is None
    assert len(second_worker_provider.calls) == 0


def test_corrupt_cached_timestamp_is_treated_as_unavailable_and_refreshed(tmp_path):
    now = datetime.now(timezone.utc)
    repository = MarketSnapshotRepository(tmp_path / "corrupt.sqlite")
    service = MarketSnapshotService(StubRegistry(resolved()), repository, StubProvider())
    snapshot = asyncio.run(service.get_snapshots(["coingecko:bitcoin"], now=now))[0]
    with repository._db() as db:
        db.execute("UPDATE market_snapshot_cache SET fetched_at='bad timestamp' WHERE exchange_symbol='BTCUSDT'")
    result = asyncio.run(service.get_snapshots(["coingecko:bitcoin"]))[0]
    assert result.status == "fresh" and result.last_price == snapshot.last_price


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

    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.market_snapshot_service = FixedService()
        response = client.get("/market/snapshots", params={"instrument_ids": "coingecko:bitcoin"})
        assert response.status_code == 200
        assert response.json()["items"][0]["exchange_symbol"] == "BTCUSDT"
        oversized = ",".join(f"coingecko:coin-{i}" for i in range(21))
        assert client.get("/market/snapshots", params={"instrument_ids": oversized}).status_code == 422
        assert client.post("/market/snapshots", json={}).status_code == 405


def test_snapshot_health_summary_distinguishes_never_successful_and_stale(tmp_path):
    from app.data.binance_snapshots import BinanceTickerSnapshot
    repo = MarketSnapshotRepository(tmp_path / "signals.sqlite")
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    assert repo.health_summary(now=now)["status"] == "never_successful"
    repo.fail("BTCUSDT", "ProviderError", now=now)
    failed = repo.health_summary(now=now)
    assert failed["last_attempt_at"] is not None
    assert failed["symbols_with_last_error"] == 1
    snapshot = BinanceTickerSnapshot("BTCUSDT", 50000, None, None, None, None, None, None,
                                     now, now)
    repo.save("BTCUSDT", snapshot)
    fresh = repo.health_summary(now=now + timedelta(seconds=10))
    assert fresh["status"] == "available"
    assert fresh["symbols_with_last_error"] == 0
    stale = repo.health_summary(now=now + timedelta(minutes=6))
    assert stale["status"] == "stale"
