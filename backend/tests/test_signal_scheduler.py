import asyncio
from datetime import datetime, timedelta, timezone

from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from test_signals import BASE, candle, request


def test_generation_key_is_idempotent_across_repository_restarts(tmp_path):
    path = tmp_path / "signals.sqlite"
    key = "baseline:BTC/USDT:1h:2026-01-01T00:00:00+00:00:15m:2026-01-01T00:15:00+00:00"
    first = SignalRepository(path).create_signal(request(), now=BASE, dedupe_key=key)
    second = SignalRepository(path).create_signal(request(), now=BASE + timedelta(minutes=15), dedupe_key=key)
    assert first.signal_id == second.signal_id
    assert len(SignalRepository(path).list_signals()[0]) == 1


def test_scheduler_lease_allows_one_owner_and_expires(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    assert repo.acquire_scheduler_lease("one", now=BASE, lease_seconds=30)
    assert not repo.acquire_scheduler_lease("two", now=BASE + timedelta(seconds=10), lease_seconds=30)
    assert repo.acquire_scheduler_lease("two", now=BASE + timedelta(seconds=31), lease_seconds=30)
    repo.release_scheduler_lease("one")
    assert not repo.acquire_scheduler_lease("three", now=BASE + timedelta(seconds=32), lease_seconds=30)


def test_scheduler_skips_missing_unfinished_and_stale_batches(monkeypatch, tmp_path):
    from app.data import binance
    now = datetime.now(timezone.utc)
    stale = candle(opened=now - timedelta(hours=5), received=now - timedelta(hours=4, minutes=59))

    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            if timeframe == "1h":
                return CandleBatch(candles=(stale,))
            return CandleBatch(candles=())
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "skipped"
    assert repo.list_signals()[1] == 0
    status = repo.market_status(source="binance_spot", symbol="BTC/USDT")
    assert status[0]["availability"] in {"stale", "unavailable"}


def test_scheduler_provider_failure_is_recorded_without_signal(monkeypatch, tmp_path):
    from app.data import binance
    class BrokenBinance:
        async def fetch_klines(self, *args, **kwargs): raise RuntimeError("provider down")
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", BrokenBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "failed"
    assert repo.list_signals()[1] == 0
    statuses = repo.market_status(source="binance_spot", symbol="BTC/USDT")
    assert len(statuses) == 2 and all(row["availability"] == "unavailable" for row in statuses)


def test_scheduler_skips_overlapping_cycles():
    class FakeRepo:
        def acquire_scheduler_lease(self, *args, **kwargs): return True
        def release_scheduler_lease(self, *args, **kwargs): pass
        def active_signals(self): return []
        def expire_due(self): pass
    class FakeNotifier:
        async def dispatch_pending(self): pass
    scheduler = SignalScheduler(FakeRepo(), FakeNotifier())
    started = asyncio.Event()
    release = asyncio.Event()
    async def instrument(*args):
        started.set()
        await release.wait()
        return "skipped"
    scheduler._analyze_instrument = instrument
    async def scenario():
        first = asyncio.create_task(scheduler.run_once())
        await started.wait()
        second = await scheduler.run_once()
        release.set()
        await first
        return second
    assert asyncio.run(scenario()) == {"status": "overlap_skipped"}


def test_scheduler_requires_completed_candles_before_analysis(monkeypatch, tmp_path):
    from app.data import binance
    from app.signals import scheduler as scheduler_module
    now = datetime.now(timezone.utc)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    quarter = now.minute // 15 * 15
    fifteen_end = now.replace(minute=quarter, second=0, microsecond=0)

    def batch(timeframe, end, count, *, unfinished=False):
        step = timedelta(hours=1) if timeframe == "1h" else timedelta(minutes=15)
        bars = []
        first = end - step * count
        for index in range(count):
            opened = first + step * index
            bars.append(OHLCVCandle(symbol="BTC/USDT", market_type=MarketType.CRYPTO,
                timeframe=timeframe, open_time=opened, close_time=opened + step,
                received_at=now, source="binance_spot", open=100, high=101, low=99,
                close=100, volume=1, is_closed=not (unfinished and index == count - 1)))
        return CandleBatch(candles=tuple(bars))

    hourly = batch("1h", hour_end, 200)
    fifteen = batch("15m", fifteen_end, 200, unfinished=True)
    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    monkeypatch.setattr(scheduler_module, "analyze_market", lambda **kwargs: (_ for _ in ()).throw(AssertionError("strategy ran on unfinished candles")))
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "skipped"
    assert repo.list_signals()[1] == 0
    assert repo.market_status(source="binance_spot", symbol="BTC/USDT", now=now)[0]["availability"] == "unavailable"
