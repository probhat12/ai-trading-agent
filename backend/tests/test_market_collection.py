import asyncio
from datetime import datetime, timedelta, timezone

from app.data.market_collection import (
    MarketCollectionRepository, MarketCollectionService, derive_metrics,
)
from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler

UTC = timezone.utc
NOW = datetime(2026, 1, 2, 12, 0, tzinfo=UTC)


def candle_batch(symbol, timeframe, count, step, end, *, market=MarketType.CRYPTO,
                 volume=2.0, source="binance_spot"):
    bars = []
    for index in range(count):
        opened = end - step * (count - index)
        close = 100.0 + index * 0.1
        bars.append(OHLCVCandle(
            symbol=symbol, market_type=market, timeframe=timeframe,
            open_time=opened, close_time=opened + step, received_at=opened + step,
            source=source, open=close - 0.2, high=close + 1.0, low=close - 1.0,
            close=close, volume=volume, is_closed=True))
    return CandleBatch(candles=tuple(bars))


def test_derive_metrics_uses_only_completed_candles_without_extra_requests():
    hourly = candle_batch("BTC/USDT", "1h", 48, timedelta(hours=1),
                          NOW.replace(minute=0, second=0, microsecond=0))
    fifteen = candle_batch("BTC/USDT", "15m", 4, timedelta(minutes=15),
                           NOW.replace(second=0, microsecond=0))
    metrics = derive_metrics("BTC/USDT", MarketType.CRYPTO, asset_class="crypto",
                             instrument_id="coingecko:bitcoin", hourly=hourly,
                             fifteen=fifteen, now=NOW)
    assert metrics.status == "collected" and metrics.provider == "binance_spot"
    assert metrics.price == float(fifteen.candles[-1].close)
    assert metrics.change_24h_percent is not None and metrics.change_24h_percent > 0
    assert metrics.volume_24h == 48.0
    assert metrics.liquidity_usd is not None and metrics.liquidity_usd > 0
    assert metrics.volatility_percent is not None and metrics.volatility_percent > 0
    assert metrics.candles_as_of == fifteen.candles[-1].close_time


def test_derive_metrics_leaves_missing_volume_and_liquidity_null():
    hourly = candle_batch("EUR/USD", "1h", 48, timedelta(hours=1),
                          NOW.replace(minute=0, second=0, microsecond=0),
                          market=MarketType.FOREX, volume=None, source="twelvedata_fx")
    fifteen = candle_batch("EUR/USD", "15m", 4, timedelta(minutes=15),
                           NOW.replace(second=0, microsecond=0),
                           market=MarketType.FOREX, volume=None, source="twelvedata_fx")
    metrics = derive_metrics("EUR/USD", MarketType.FOREX, asset_class="forex",
                             instrument_id=None, hourly=hourly, fifteen=fifteen, now=NOW)
    assert metrics.volume_24h is None and metrics.liquidity_usd is None
    assert metrics.volatility_percent is not None


def test_repository_roundtrip_coverage_health_and_interface(tmp_path):
    repo = MarketCollectionRepository(tmp_path / "signals.sqlite")
    # The repository exposes the shared database-status interface.
    with repo._db() as db:
        assert db.execute("SELECT 1").fetchone()[0] == 1
    service = MarketCollectionService(repo, stale_after_seconds=60)
    hourly = candle_batch("BTC/USDT", "1h", 48, timedelta(hours=1),
                          NOW.replace(minute=0, second=0, microsecond=0))
    fifteen = candle_batch("BTC/USDT", "15m", 4, timedelta(minutes=15),
                           NOW.replace(second=0, microsecond=0))
    metrics = derive_metrics("BTC/USDT", MarketType.CRYPTO, asset_class="crypto",
                             instrument_id="coingecko:bitcoin", hourly=hourly,
                             fifteen=fifteen, now=NOW)
    service.record_metrics(metrics)
    snapshot = service.snapshot(now=NOW)
    assert snapshot["coverage"]["instruments"] == 1
    assert snapshot["coverage"]["classes"]["crypto"]["collected"] == 1
    assert snapshot["items"][0]["volatility_percent"] is not None
    # A second upsert replaces the single current row.
    service.record_metrics(metrics)
    assert repo.count() == 1
    # Fresh metrics are usable even before a cycle summary is stored.
    assert service.status(now=NOW)["status"] == "available"
    service.record_cycle(started_at=NOW, completed_at=NOW, attempted=2, collected=1,
                         unavailable=1, failed=0, skipped=0, universe_discovered=100,
                         universe_supported=60)
    health = service.status(now=NOW)
    assert health["status"] == "available" and health["is_stale"] is False
    assert health["universe_discovered"] == 100 and health["universe_supported"] == 60
    assert service.status(now=NOW + timedelta(minutes=5))["is_stale"] is True


def test_scheduler_records_metrics_from_candles_it_already_fetched(monkeypatch, tmp_path):
    from app.data import binance
    from app.signals import scheduler as scheduler_module
    from app.strategies.engine import (
        AnalysisResult, DecisionDirection, _diagnostics,
    )
    live_now = datetime.now(timezone.utc)
    hour_end = live_now.replace(minute=0, second=0, microsecond=0)
    quarter_end = live_now.replace(minute=live_now.minute // 15 * 15, second=0, microsecond=0)
    hourly = candle_batch("BTC/USDT", "1h", 200, timedelta(hours=1), hour_end)
    fifteen = candle_batch("BTC/USDT", "15m", 200, timedelta(minutes=15), quarter_end)
    calls = []

    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            calls.append(timeframe)
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)

    def analysis(*, hourly, fifteen_minute, now):
        return AnalysisResult(
            symbol="BTC/USDT", market_type=MarketType.CRYPTO,
            direction=DecisionDirection.WAIT, strategy_name="fixture-rule",
            generated_at=now, trend_1h=None, indicators={},
            data_sources={"1h": "binance_spot", "15m": "binance_spot"},
            data_as_of={"1h": hourly.candles[-1].close_time,
                        "15m": fifteen_minute.candles[-1].close_time},
            data_age_seconds={"1h": 1, "15m": 1}, reasons=("fixture",),
            invalidation_conditions=("none",), diagnostics=_diagnostics())

    monkeypatch.setattr(scheduler_module, "analyze_contextual_market", analysis)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    collection_repo = MarketCollectionRepository(tmp_path / "signals.sqlite")
    collection = MarketCollectionService(collection_repo)
    scheduler = SignalScheduler(repo, object(), collection=collection)
    result = asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO))
    assert result in {"rejected", "unavailable"}
    # Exactly the existing candle requests: no extra provider call for metrics.
    assert sorted(calls) == ["15m", "1h"]
    assert len(calls) == 2
    rows = collection_repo.latest_metrics()
    assert len(rows) == 1 and rows[0]["symbol"] == "BTC/USDT"
    assert rows[0]["status"] == "collected"
    assert rows[0]["volatility_percent"] is not None


def test_collection_failure_never_breaks_the_scan(monkeypatch, tmp_path):
    from app.data import binance

    class BrokenCollection:
        def __init__(self):
            self.metrics_attempted = 0
            self.cycle_attempted = 0
        def record_metrics(self, metrics):
            self.metrics_attempted += 1
            raise RuntimeError("disk unavailable")
        def record_cycle(self, **kwargs):
            self.cycle_attempted += 1
            raise RuntimeError("disk unavailable")

    live_now = datetime.now(timezone.utc)
    hour_end = live_now.replace(minute=0, second=0, microsecond=0)
    quarter_end = live_now.replace(minute=live_now.minute // 15 * 15, second=0, microsecond=0)
    hourly = candle_batch("BTC/USDT", "1h", 200, timedelta(hours=1), hour_end)
    fifteen = candle_batch("BTC/USDT", "15m", 200, timedelta(minutes=15), quarter_end)

    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    broken = BrokenCollection()
    scheduler = SignalScheduler(
        SignalRepository(tmp_path / "signals.sqlite"), object(),
        collection=broken)
    # Metrics write fails but the instrument scan still returns a valid status.
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) in {
        "rejected", "unavailable"}
    assert broken.metrics_attempted == 1
    # Cycle summary failure is also contained and genuinely executed.
    asyncio.run(scheduler._record_collection_cycle(NOW, [("BTC/USDT", "rejected")], None))
    assert broken.cycle_attempted == 1
    assert scheduler.last_collection is None


def test_provider_failure_marks_failed_and_is_not_counted_as_collected(
        monkeypatch, tmp_path):
    from app.data import binance

    class FailingBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            raise RuntimeError("provider down")
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FailingBinance)
    collection_repo = MarketCollectionRepository(tmp_path / "signals.sqlite")
    collection = MarketCollectionService(collection_repo)
    scheduler = SignalScheduler(
        SignalRepository(tmp_path / "signals.sqlite"), object(), collection=collection)
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "failed"
    rows = collection_repo.latest_metrics()
    assert rows[0]["status"] == "failed" and rows[0]["error_type"] == "RuntimeError"
    asyncio.run(scheduler._record_collection_cycle(
        NOW, [("BTC/USDT", "failed")], None))
    cycle = collection_repo.latest_cycle()
    assert cycle["collected"] == 0 and cycle["failed"] == 1 and cycle["unavailable"] == 0
    assert cycle["error_type"] == "RuntimeError"
    assert collection.status(now=NOW)["status"] == "degraded"


def test_forex_failure_does_not_block_crypto_and_health_stays_degraded(monkeypatch, tmp_path):
    from app.data import binance
    from app.signals import scheduler as scheduler_module
    live_now = datetime.now(timezone.utc)
    hour_end = live_now.replace(minute=0, second=0, microsecond=0)
    quarter_end = live_now.replace(minute=live_now.minute // 15 * 15, second=0, microsecond=0)
    hourly = candle_batch("BTC/USDT", "1h", 200, timedelta(hours=1), hour_end)
    fifteen = candle_batch("BTC/USDT", "15m", 200, timedelta(minutes=15), quarter_end)
    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass
    class FailingForex:
        async def fetch_candles(self, symbol, timeframe="15m", **kwargs):
            raise RuntimeError("provider down")
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    monkeypatch.setattr(scheduler_module, "forex_runtime", lambda: FailingForex())
    from app.strategies.engine import AnalysisResult, DecisionDirection, _diagnostics
    def analysis(*, hourly, fifteen_minute, now):
        return AnalysisResult(symbol="BTC/USDT", market_type=MarketType.CRYPTO,
            direction=DecisionDirection.WAIT, strategy_name="fixture-rule", generated_at=now,
            trend_1h=None, indicators={}, data_sources={"1h": "binance_spot", "15m": "binance_spot"},
            data_as_of={"1h": hourly.candles[-1].close_time, "15m": fifteen_minute.candles[-1].close_time},
            data_age_seconds={"1h": 1, "15m": 1}, reasons=("fixture",),
            invalidation_conditions=("none",), diagnostics=_diagnostics())
    monkeypatch.setattr(scheduler_module, "analyze_contextual_market", analysis)
    collection_repo = MarketCollectionRepository(tmp_path / "signals.sqlite")
    collection = MarketCollectionService(collection_repo)
    scheduler = SignalScheduler(SignalRepository(tmp_path / "signals.sqlite"), object(), collection=collection, forex_session=lambda now: {"open": True})
    scheduler._forex_refresh_due = lambda now: True
    result = asyncio.run(scheduler.run_once())
    assert result["status"] == "completed"
    rows = collection_repo.latest_metrics(limit=20)
    assert any(r["symbol"] == "BTC/USDT" and r["status"] == "collected" for r in rows)
    assert any(r["symbol"] == "EUR/USD" and r["status"] == "failed" for r in rows)
    assert collection.status()["status"] == "degraded"


def test_memory_repository_and_bounded_cycle_retention():
    repo = MarketCollectionRepository(":memory:", max_cycles=3)
    try:
        with repo._db() as db:
            assert db.execute("SELECT 1").fetchone()[0] == 1
        for index in range(5):
            stamp = NOW + timedelta(minutes=index)
            repo.record_cycle(started_at=stamp, completed_at=stamp, attempted=1,
                              collected=1, unavailable=0, failed=0, skipped=0)
        assert repo.cycle_count() == 3
        assert repo.latest_cycle()["completed_at"] == (
            NOW + timedelta(minutes=4)).isoformat()
    finally:
        repo.close()


def test_failed_status_keeps_last_observation_without_counting_it_as_fresh(tmp_path):
    repo = MarketCollectionRepository(tmp_path / "signals.sqlite")
    service = MarketCollectionService(repo)
    hourly = candle_batch("BTC/USDT", "1h", 48, timedelta(hours=1),
                          NOW.replace(minute=0, second=0, microsecond=0))
    fifteen = candle_batch("BTC/USDT", "15m", 4, timedelta(minutes=15),
                           NOW.replace(second=0, microsecond=0))
    metrics = derive_metrics("BTC/USDT", MarketType.CRYPTO, asset_class="crypto",
                             instrument_id=None, hourly=hourly, fifteen=fifteen, now=NOW)
    service.record_metrics(metrics)
    service.record_status(market_type="crypto", symbol="BTC/USDT", asset_class="crypto",
                          provider="binance_spot", status="failed", reason="Timeout",
                          error_type="Timeout", now=NOW)
    row = repo.latest_metrics()[0]
    assert row["status"] == "failed" and row["price"] == metrics.price
    health = service.status(now=NOW)
    assert health["status"] == "degraded" and health["collected_count"] == 0
    assert health["failed_count"] == 1 and health["last_success_at"] is None


def test_collection_endpoint_and_health_report_interface(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app.main import app
    from conftest import login

    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        body = client.get("/market/collection").json()
        assert body["coverage"]["instruments"] == 0
        assert body["latest_cycle"] is None
        assert "not a signal" in body["note"]
        # Every repository used in health exposes the shared _db interface.
        health = client.get("/health").json()
        assert health["databases"]["market_collection"] == "available"
        assert health["jobs"]["market_collection"]["availability"] == "disabled"
        assert health["jobs"]["market_collection"]["status"] == "empty"
