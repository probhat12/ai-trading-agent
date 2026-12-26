import asyncio
from datetime import datetime, timedelta, timezone

from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.models.quote import Quote, QuoteStatus
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from test_signals import BASE, candle, request


def live_quote(symbol, price, now, *, status=QuoteStatus.LIVE, stale=False, age=timedelta(seconds=2)):
    """Minimal live-quote stub for scheduler/publication tests."""
    market = MarketType.FOREX if "fx" in symbol else MarketType.CRYPTO
    return Quote(symbol=symbol, market=market, price=price, bid=price, ask=price, change_pct=0.5,
        source="twelvedata_fx" if market is MarketType.FOREX else "binance_spot",
        timestamp=now - age, received_at=now - age, is_stale=stale, status=status, reason=None)


def test_scheduler_fetches_both_timeframes_concurrently_and_reuses_client(monkeypatch, tmp_path):
    from app.data import binance
    events = []
    instances = 0
    class SlowBinance:
        def __init__(self, **kwargs):
            nonlocal instances
            instances += 1
            events.append("init")
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            events.append(f"start:{timeframe}")
            await asyncio.sleep(0.05)
            events.append(f"end:{timeframe}")
            return CandleBatch(candles=())
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", SlowBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    first_start = scheduler._last_signal_at.get("BTC/USDT")
    asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO))
    # First fetch and second fetch overlap: both start before either ends.
    assert "start:1h" in events and "start:15m" in events
    assert events.index("start:15m") < events.index("end:1h")
    client = scheduler._binance_http
    assert client is not None
    asyncio.run(scheduler._analyze_instrument("ETH/USDT", MarketType.CRYPTO))
    assert scheduler._binance_http is client


def test_forex_symbol_interval_sequences_requests(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object(), forex_symbol_interval_seconds=0.01)
    seen = []

    async def analyze(symbol, market_type):
        seen.append(symbol)
        return "rejected"

    scheduler._analyze_instrument = analyze
    results = asyncio.run(scheduler._scan_symbols(
        ["EUR/USD", "GBP/USD", "XAU/USD"], MarketType.FOREX,
        concurrency=2, interval_seconds=scheduler.forex_symbol_interval_seconds))
    assert seen == ["EUR/USD", "GBP/USD", "XAU/USD"]
    assert results == [("EUR/USD", "rejected"), ("GBP/USD", "rejected"), ("XAU/USD", "rejected")]
    assert scheduler.forex_symbol_interval_seconds == 0.01


def test_scheduler_prediction_refresh_timeout_does_not_fail_cycle(monkeypatch, tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    class SlowPredictions:
        async def refresh(self, assets, now=None):
            await asyncio.sleep(5)
            return {"updated": 0}
        async def refresh_horizons(self, assets, now=None):
            return {"updated": 0}
    scheduler = SignalScheduler(repo, object(), prediction_service=SlowPredictions())
    scheduler._prediction_timeout_seconds = 0.05
    async def run():
        scheduler._last_prediction_refresh_at = None
        await scheduler._refresh_predictions(None, datetime.now(timezone.utc))
    asyncio.run(run())
    assert scheduler.last_predictions["error"] == "Timeout"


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


def test_scheduler_requests_one_extra_bar_for_the_forming_candle(monkeypatch, tmp_path):
    from app.data import binance
    seen = []
    class RecordingBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            seen.append((timeframe, kwargs.get("limit")))
            return CandleBatch(candles=())
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", RecordingBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "skipped"
    # Providers return the still-forming interval inside the requested size, so a
    # 200-row request yields only 199 completed candles and always skips analysis.
    assert sorted(seen) == [("15m", 201), ("1h", 201)]
    assert len(seen) == 2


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
    status = scheduler.monitoring_status()
    assert status["cycle_count"] == 1
    assert status["last_completed_at"] is not None and status["last_success_at"] is not None
    assert status["last_cycle"]["status"] == "completed"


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
    monkeypatch.setattr(scheduler_module, "analyze_precision_market", lambda **kwargs: (_ for _ in ()).throw(AssertionError("strategy ran on unfinished candles")))
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "skipped"
    assert repo.list_signals()[1] == 0
    assert repo.market_status(source="binance_spot", symbol="BTC/USDT", now=now)[0]["availability"] == "unavailable"


def test_external_context_limits_whales_to_fresh_tracked_unique_executions(tmp_path):
    from types import SimpleNamespace
    from app.whales.models import WhaleExchange
    now = datetime.now(timezone.utc)
    wallet = "0x" + "a" * 40
    class WhaleRepo:
        def list_wallets(self, *, active_only=False):
            return [SimpleNamespace(exchange=WhaleExchange.HYPERLIQUID, address=wallet)]
        def list_events(self, **kwargs):
            def fill(trade_id):
                return SimpleNamespace(exchange=WhaleExchange.HYPERLIQUID, wallet=wallet,
                    observed_at=now-timedelta(seconds=20), quality=SimpleNamespace(value="exchange_reported"),
                    event_kind=SimpleNamespace(value="trade"), source_reference="same-block-reference", details={"trade_id":trade_id},
                    direction="buy", notional_usd=500000)
            return [fill("fill-1"), fill("fill-1"), fill("fill-2")], 3
        def list_positions(self): return []
    scheduler = SignalScheduler(SignalRepository(tmp_path / "signals.sqlite"), object(),
        whale_repository=WhaleRepo(), whale_settings=SimpleNamespace(enabled=True, refresh_interval_seconds=180))
    reasons = scheduler._external_context("BTC/USDT", MarketType.CRYPTO, now)
    whale = [reason for reason in reasons if reason.startswith("WHALE CONTEXT")]
    assert len(whale) == 1
    assert "executed trade" in whale[0] and "trade direction is separate from position state" in whale[0]
    assert "2 tracked" in whale[0] and "$1,000,000" in whale[0]


def test_external_news_context_is_instrument_matched_fresh_and_labeled_not_sentiment(tmp_path):
    from types import SimpleNamespace
    now = datetime.now(timezone.utc)
    class NewsRepo:
        def list_events(self, **kwargs):
            assert kwargs["instrument_id"] == "coingecko:bitcoin"
            assert kwargs["freshness"] == "fresh"
            assert kwargs["since"] == now-timedelta(hours=6)
            item = SimpleNamespace(source_published_at=None, gdelt_seen_at=now,
                timestamp_provenance="GDELT observation time; publisher date unavailable",
                market_risk="high", title="Bitcoin exchange incident", publisher_domain="source.example")
            return [item], 1
    scheduler = SignalScheduler(SignalRepository(tmp_path / "signals.sqlite"), object(),
        news_repository=NewsRepo(), news_settings=SimpleNamespace(enabled=True, stale_after_hours=24))
    reasons = scheduler._external_context("BTC/USDT", MarketType.CRYPTO, now)
    assert len(reasons) == 1
    assert reasons[0].startswith("NEWS CONTEXT")
    assert "not sentiment" in reasons[0] and "does not affect signal direction" in reasons[0]
    assert "publisher date unavailable" in reasons[0]


def test_valid_fresh_candles_flow_through_scheduler_to_deduplicated_storage(monkeypatch, tmp_path):
    from app.data import binance
    from app.signals import scheduler as scheduler_module
    from app.strategies.engine import AnalysisResult, DecisionDirection, SignalPlan
    now = datetime.now(timezone.utc)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    minute = now.minute // 15 * 15
    quarter_end = now.replace(minute=minute, second=0, microsecond=0)

    def batch(timeframe, end, count, step):
        bars = []
        first = end - step * count
        for index in range(count):
            opened = first + step * index
            bars.append(OHLCVCandle(symbol="BTC/USDT", market_type=MarketType.CRYPTO,
                timeframe=timeframe, open_time=opened, close_time=opened+step, received_at=now,
                source="binance_spot", open=100, high=101, low=99, close=100, volume=1, is_closed=True))
        return CandleBatch(candles=tuple(bars))

    hourly = batch("1h", hour_end, 200, timedelta(hours=1))
    fifteen = batch("15m", quarter_end, 200, timedelta(minutes=15))
    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    def analysis(*, hourly, fifteen_minute, now):
        return AnalysisResult(symbol="BTC/USDT", market_type=MarketType.CRYPTO,
            direction=DecisionDirection.LONG, strategy_name="fixture-rule", generated_at=now,
            trend_1h="BULLISH", indicators={}, data_sources={"1h":"binance_spot","15m":"binance_spot"},
            data_as_of={"1h":hourly.candles[-1].close_time,"15m":fifteen_minute.candles[-1].close_time},
            data_age_seconds={"1h":1,"15m":1}, reasons=("fixture analysis evidence",),
            invalidation_conditions=("close below stop",),
            plan=SignalPlan(100, 101, 90, 110, 120, 11, 1.8, 2.8))
    monkeypatch.setattr(scheduler_module, "analyze_precision_market", analysis)

    class LiveQuotes:
        async def get_quote(self, symbol, *, market=None, now=None):
            return live_quote(symbol, 100.5, now)

    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object(), quote_service=LiveQuotes())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "generated"
    first = repo.list_signals(limit=10)[0][0]
    assert first.direction.value == "LONG"
    assert first.entry_low == 100 and first.reward_risk == 1.8
    assert "fixture analysis evidence" in first.reasons
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "generated"
    records, total = repo.list_signals(limit=10)
    assert total == 1 and records[0].signal_id == first.signal_id


def test_wait_scan_is_not_persisted_as_a_signal(monkeypatch, tmp_path):
    from app.data import binance
    from app.signals import scheduler as scheduler_module
    from app.strategies.engine import AnalysisResult, DecisionDirection, _diagnostics
    now = datetime.now(timezone.utc)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    minute = now.minute // 15 * 15
    quarter_end = now.replace(minute=minute, second=0, microsecond=0)

    def batch(timeframe, end, count, step):
        first = end - step * count
        bars = [OHLCVCandle(symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=first+step*index, close_time=first+step*(index+1), received_at=now,
            source="binance_spot", open=100, high=101, low=99, close=100, volume=1, is_closed=True)
            for index in range(count)]
        return CandleBatch(candles=tuple(bars))

    hourly = batch("1h", hour_end, 200, timedelta(hours=1))
    fifteen = batch("15m", quarter_end, 200, timedelta(minutes=15))
    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    def analysis(*, hourly, fifteen_minute, now):
        return AnalysisResult(symbol="BTC/USDT", market_type=MarketType.CRYPTO,
            direction=DecisionDirection.WAIT, strategy_name="fixture-rule", generated_at=now,
            trend_1h="BULLISH", indicators={}, data_sources={"1h":"binance_spot","15m":"binance_spot"},
            data_as_of={"1h":hourly.candles[-1].close_time,"15m":fifteen_minute.candles[-1].close_time},
            data_age_seconds={"1h":1,"15m":1}, reasons=("15m confirmation is incomplete",),
            invalidation_conditions=("No trade plan exists while the decision is WAIT.",),
            diagnostics=_diagnostics(trend_1h=("passed", "bullish"),
                confirmation_15m=("failed", "macd"), macd_direction=("failed", "bearish momentum")))
    monkeypatch.setattr(scheduler_module, "analyze_precision_market", analysis)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object())
    scheduler._cycle_diagnostics = []
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "rejected"
    assert repo.list_signals(limit=10, actionable_only=False)[1] == 0
    assert scheduler._cycle_diagnostics[0]["failed_condition"] == "confirmation_15m"


def test_scan_coverage_and_condition_stats_are_aggregated_and_persisted(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")

    class Notifier:
        async def dispatch_pending(self): pass

    scheduler = SignalScheduler(repo, Notifier())
    scheduler.forex_session = lambda now: {"open": True}
    scheduler._forex_refresh_due = lambda now: True

    async def refresh(now): return None
    scheduler._refresh_universe = refresh

    async def scan(symbols, market_type, *, concurrency):
        if market_type == MarketType.CRYPTO:
            scheduler._cycle_diagnostics.append({"symbol": "BTC/USDT", "direction": "LONG",
                "conditions": {"trend_1h": "passed", "confirmation_15m": "passed", "risk_reward": "passed"}})
            scheduler._cycle_diagnostics.append({"symbol": "ETH/USDT", "direction": "WAIT",
                "failed_condition": "confirmation_15m",
                "conditions": {"trend_1h": "passed", "confirmation_15m": "failed", "risk_reward": "not_evaluated"}})
            return [("BTC/USDT", "generated"), ("ETH/USDT", "rejected"), ("SOL/USDT", "skipped")]
        return [("EUR/USD", "failed")]
    scheduler._scan_symbols = scan

    result = asyncio.run(scheduler.run_once())
    assert result["status"] == "completed"
    scan_status = scheduler.last_scan
    assert scan_status["attempted"] == 4
    assert scan_status["assets_scanned"] == 2
    assert scan_status["actionable"] == 1
    assert scan_status["rejected_candidates"] == 1
    assert scan_status["unavailable_assets"] == 2
    stats = scan_status["condition_stats"]
    assert stats["trend_1h"]["passed"] == 2 and stats["trend_1h"]["failed"] == 0
    assert stats["confirmation_15m"]["passed"] == 1 and stats["confirmation_15m"]["failed"] == 1
    stored = repo.latest_scan_diagnostics()
    assert stored["assets_scanned"] == 2 and stored["actionable"] == 1
    assert stored["rejected_candidates"] == 1 and stored["unavailable_assets"] == 2
    assert stored["condition_stats"]["confirmation_15m"]["failed"] == 1
    assert stored["discovered"] == 4 and stored["supported"] == 4
    assert stored["skipped_assets"] == 1 and stored["failed_assets"] == 1
    assert any(item["stage"] == "scan" for item in stored["skipped_details"])


def test_scan_cycle_persists_one_row_per_asset_with_market_class_and_condition(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")

    class Notifier:
        async def dispatch_pending(self): pass

    scheduler = SignalScheduler(repo, Notifier())
    scheduler.forex_session = lambda now: {"open": True}
    scheduler._forex_refresh_due = lambda now: True

    class MetalsAsset:
        symbol = "XAUT/USDT"
        asset_class = "metals"

    class CryptoAsset:
        def __init__(self, symbol): self.symbol, self.asset_class = symbol, "crypto"

    class Snapshot:
        top100_count = 100
        supported_count = 3
        stale = False
        error = None
        skipped = ({"rank": 90, "symbol": "LEO", "reason": "no verified Binance Spot pair"},)

        def symbols(self): return ("BTC/USDT", "ETH/USDT", "XAUT/USDT")

        def scan_targets(self): return (CryptoAsset("BTC/USDT"), CryptoAsset("ETH/USDT"), MetalsAsset())

    async def refresh(now): return Snapshot()
    scheduler._refresh_universe = refresh

    async def scan(symbols, market_type, *, concurrency):
        if market_type == MarketType.CRYPTO:
            scheduler._cycle_diagnostics.append({"symbol": "BTC/USDT", "direction": "LONG",
                "reason": "1h trend is bullish", "conditions": {"trend_1h": "passed"}})
            scheduler._cycle_diagnostics.append({"symbol": "ETH/USDT", "direction": "WAIT",
                "reason": "15m confirmation is incomplete.",
                "failed_condition": "confirmation_15m",
                "conditions": {"trend_1h": "passed", "confirmation_15m": "failed"}})
            return [("BTC/USDT", "generated"), ("ETH/USDT", "rejected"), ("XAUT/USDT", "entry_invalidated")]
        return [("EUR/USD", "market_closed")]
    scheduler._scan_symbols = scan

    assert asyncio.run(scheduler.run_once())["status"] == "completed"
    retained = repo.latest_scan_results()
    rows = {item["symbol"]: item for item in retained["items"]}
    assert set(rows) == {"BTC/USDT", "ETH/USDT", "XAUT/USDT", "EUR/USD", "LEO"}
    assert rows["BTC/USDT"]["status"] == "generated" and rows["BTC/USDT"]["direction"] == "LONG"
    assert rows["XAUT/USDT"]["asset_class"] == "metals"
    assert rows["ETH/USDT"]["failed_condition"] == "confirmation_15m"
    assert rows["ETH/USDT"]["reason"] == "15m confirmation is incomplete."
    assert rows["EUR/USD"]["market_type"] == "forex" and rows["EUR/USD"]["asset_class"] == "forex"
    assert rows["LEO"]["status"] == "unavailable"
    assert rows["LEO"]["reason"] == "no verified Binance Spot pair"
    # The aggregate row and the per-asset rows describe the same cycle.
    stored = repo.latest_scan_diagnostics()
    assert stored["discovered"] == 100 and stored["supported"] == 3
    # Discovery skips are part of the cycle summary and of unavailable_assets.
    assert scheduler.last_scan["discovery_skipped"] == 1
    assert stored["discovery_skipped"] == 1
    assert stored["unavailable_assets"] == 3  # entry_invalidated + market_closed + discovery
    discovery = [item for item in stored["skipped_details"]
                 if item["stage"] == "discovery"]
    assert discovery == [{"symbol": "LEO", "reason": "no verified Binance Spot pair",
                          "stage": "discovery"}]
