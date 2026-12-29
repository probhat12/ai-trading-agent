"""Regression tests for publication validation and lifecycle integrity.

Covers the three defects found in the ALGO/USDT investigation: publishing a
setup without confirming the live price, wick-triggered stops being described
as close-triggered, and the creation bar being skipped entirely.
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.data import binance
from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.models.quote import Quote, QuoteStatus
from app.signals import scheduler as scheduler_module
from app.signals.publication import assess_publication
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from app.signals.service import aggregate_post_publication_minutes, creation_bar_bounds, evaluate_creation_bar
from app.strategies.engine import AnalysisResult, DecisionDirection, SignalPlan
from test_signals import BASE, candle, request

UTC = timezone.utc


def quote(price, *, status=QuoteStatus.LIVE, stale=False, age=timedelta(seconds=2), reason=None):
    now = datetime.now(UTC)
    return Quote(symbol="BTC/USDT", market=MarketType.CRYPTO, price=price, bid=price, ask=price,
                 change_pct=0.5, source="binance_spot", timestamp=now - age, received_at=now - age,
                 is_stale=stale, status=status, reason=reason)


def assess(live, *, direction="LONG", now=None):
    return assess_publication(direction=direction, entry_low=100, entry_high=101, stop_loss=90,
                              target1=110, quote=live, now=now or datetime.now(UTC))


# --- 1. publication live-price validation ---------------------------------

def test_stale_quote_is_never_published_as_actionable():
    stale = assess(quote(100.5, status=QuoteStatus.STALE, stale=True, reason="provider timed out"))
    assert stale.actionable is False
    assert stale.entry_status == "quote_stale"
    assert "timed out" in stale.reason


def test_live_but_old_quote_is_rejected_by_freshness_limit():
    old = assess(quote(100.5, age=timedelta(minutes=5)))
    assert old.actionable is False
    assert old.entry_status == "quote_stale"
    assert old.quote_age_seconds >= 300


def test_unavailable_quote_without_price_is_rejected():
    missing = assess(Quote(symbol="BTC/USDT", market=MarketType.CRYPTO, price=None,
                           source="binance_spot", status=QuoteStatus.UNAVAILABLE,
                           is_stale=True, reason="provider unreachable"))
    assert missing.actionable is False
    assert missing.entry_status == "quote_unavailable"


def test_invalidated_entry_is_rejected_for_both_directions():
    at_stop = assess(quote(90.0))
    assert at_stop.actionable is False and at_stop.entry_status == "entry_invalidated"
    past_target = assess(quote(110.0))
    assert past_target.actionable is False and past_target.entry_status == "entry_invalidated"
    short_stop = assess(quote(110.0), direction="SHORT")
    assert short_stop.actionable is False and short_stop.entry_status == "entry_invalidated"


def test_future_dated_quote_is_never_published_as_actionable():
    # Both timestamps ahead of local time: the value cannot prove it is current.
    future = assess(quote(100.5, age=-timedelta(minutes=10)))
    assert future.actionable is False
    assert future.entry_status == "quote_stale"
    assert "future" in future.reason


def test_small_clock_skew_within_tolerance_is_accepted():
    # Provider clocks a couple of seconds ahead are normal and must not block.
    skewed = assess(quote(100.5, age=-timedelta(seconds=2)))
    assert skewed.actionable is True
    assert skewed.entry_status == "within_zone"


def test_price_inside_or_near_zone_is_actionable_but_reports_position():
    inside = assess(quote(100.5))
    assert inside.actionable is True and inside.entry_status == "within_zone"
    above = assess(quote(102.0))
    assert above.actionable is True and above.entry_status == "above_zone"
    below = assess(quote(99.0))
    assert below.actionable is True and below.entry_status == "below_zone"


# --- 2. stop-loss trigger consistency -------------------------------------

def test_wick_touch_stops_out_even_when_the_bar_closes_back_inside(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    bar = candle(low=89.5, high=105, close=104)
    result = repo.evaluate_candle(signal.signal_id, bar, now=bar.close_time + timedelta(minutes=1))
    events = repo.events(signal.signal_id)
    assert result.status.value == "stopped_out"
    assert events[-1].event_type == "stopped_out"
    assert events[-1].details["trigger_rule"] == "completed_15m_low_at_or_below_stop"
    assert events[-1].details["candle_low"] == 89.5
    assert events[-1].details["candle_close"] == 104


def test_delayed_detection_records_market_time_and_detection_time_separately(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    detected = BASE + timedelta(hours=8)
    # A replay fetches the old bar now, so only its close time is old.
    bar = candle(low=89.5, high=105, close=92, received=detected)
    repo.evaluate_candle(signal.signal_id, bar, now=detected, replay_verified=True)
    event = repo.events(signal.signal_id)[-1]
    assert event.event_type == "stopped_out"
    assert event.occurred_at == bar.close_time
    assert event.detected_at == detected
    # A replay must never rewrite the market time to the detection time.
    assert repo.get_signal(signal.signal_id).status_updated_at == bar.close_time


def test_existing_rows_survive_the_detection_time_migration(tmp_path):
    path = tmp_path / "signals.sqlite"
    repo = SignalRepository(path)
    signal = repo.create_signal(request(), now=BASE)
    # Simulate a database written before the column existed.
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE signal_events DROP COLUMN detected_at")
    reopened = SignalRepository(path)
    events = reopened.events(signal.signal_id)
    assert [event.event_type for event in events] == ["created"]
    assert events[0].occurred_at == BASE
    assert events[0].detected_at is None
    restored = reopened.get_signal(signal.signal_id)
    assert restored.entry_low == 100 and restored.stop_loss == 90
    assert restored.status.value == "active"


# --- 3. creation-bar partial evaluation -----------------------------------

def _minute(opened, *, low, high=101, close=100):
    return OHLCVCandle(symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe="1m",
                       open_time=opened, close_time=opened + timedelta(minutes=1),
                       received_at=opened + timedelta(minutes=2), source="binance_spot",
                       open=100, high=high, low=low, close=close, volume=1, is_closed=True)


def test_partial_creation_bar_contains_only_post_publication_prices():
    created = BASE + timedelta(minutes=7)
    start, close_time = creation_bar_bounds(created)
    assert start == BASE and close_time == BASE + timedelta(minutes=15)
    signal = SimpleNamespace(symbol="BTC/USDT", market_type=MarketType.CRYPTO,
                             data_sources={"15m": "binance_spot"})
    minutes = [
        _minute(BASE + timedelta(minutes=5), low=80),   # before publication: must be ignored
        _minute(BASE + timedelta(minutes=6), low=81),   # before publication: must be ignored
        _minute(BASE + timedelta(minutes=8), low=95, high=103, close=102),
        _minute(BASE + timedelta(minutes=9), low=98, high=104, close=103),
    ]
    partial = aggregate_post_publication_minutes(minutes=minutes, start=BASE + timedelta(minutes=8),
                                                 close_time=close_time)
    assert partial is not None
    assert partial.low == 95 and partial.high == 104
    assert partial.close == 103 and partial.minute_count == 2
    assert partial.observed_from == BASE + timedelta(minutes=8)


def test_partial_bar_that_predates_publication_is_rejected(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    created = BASE + timedelta(minutes=7)
    signal = repo.create_signal(request(), now=created)
    # A synthetic bar whose window starts before publication could hide a
    # look-ahead; the repository must refuse it.
    result = repo.evaluate_partial_window(signal.signal_id, low=80, high=101, close=100,
                                         observed_from=BASE + timedelta(minutes=5),
                                         close_time=BASE + timedelta(minutes=15),
                                         source="binance_spot", now=created + timedelta(minutes=20))
    assert result.status.value == "active"
    assert len(repo.events(signal.signal_id)) == 1


def test_partial_window_applies_the_same_wick_rule_after_publication(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    created = BASE + timedelta(minutes=7)
    signal = repo.create_signal(request(), now=created)
    result = repo.evaluate_partial_window(signal.signal_id, low=89.5, high=101, close=100,
                                         observed_from=BASE + timedelta(minutes=8),
                                         close_time=BASE + timedelta(minutes=15),
                                         source="binance_spot", now=created + timedelta(minutes=20))
    event = repo.events(signal.signal_id)[-1]
    assert result.status.value == "stopped_out"
    assert event.occurred_at == BASE + timedelta(minutes=15)
    assert event.details["partial_creation_bar"] is True
    assert event.details["observed_from"] == (BASE + timedelta(minutes=8)).isoformat()


def test_lifecycle_uses_post_publication_minutes_once_and_ignores_earlier_ones(monkeypatch, tmp_path):
    created = BASE + timedelta(minutes=7)
    now = BASE + timedelta(minutes=30)
    minutes = [
        _minute(BASE + timedelta(minutes=5), low=80),   # pre-publication crash: ignored
        _minute(BASE + timedelta(minutes=6), low=81),
        _minute(BASE + timedelta(minutes=8), low=95, high=103, close=102),
    ]

    class FakeBinance:
        async def fetch_historical_klines(self, symbol, timeframe, start, end, **kwargs):
            assert timeframe == "1m"
            return CandleBatch(candles=tuple(minutes))
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=created)
    asyncio.run(evaluate_creation_bar(signal, repo, now=now))
    assert repo.get_signal(signal.signal_id).status.value == "active"
    assert repo.creation_candle_checked(signal.signal_id)
    event = repo.events(signal.signal_id)[-1]
    assert event.event_type == "created"


def test_creation_bar_passes_minute_timestamps_to_paper_observation(monkeypatch, tmp_path):
    created = BASE + timedelta(minutes=7)
    now = BASE + timedelta(minutes=30)
    minutes = [
        _minute(BASE + timedelta(minutes=5), low=80),   # before publication: ignored
        _minute(BASE + timedelta(minutes=8), low=99, high=102, close=101),
        _minute(BASE + timedelta(minutes=9), low=98, high=101, close=99),
        _minute(BASE + timedelta(minutes=10), low=89.5, high=101, close=90),
    ]

    class FakeBinance:
        async def fetch_historical_klines(self, symbol, timeframe, start, end, **kwargs):
            return CandleBatch(candles=tuple(minutes))
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=created)
    asyncio.run(evaluate_creation_bar(signal, repo, now=now))
    paper_state = repo.paper_observation(signal.signal_id)
    assert paper_state["entry_filled"] is True
    assert paper_state["fill_at"] == (BASE + timedelta(minutes=8)).isoformat()
    assert paper_state["fill_at_precision"] == "minute"
    assert paper_state["fill_candle_close_at"] == (BASE + timedelta(minutes=15)).isoformat()
    assert paper_state["status"] == "closed_stop"
    assert paper_state["exit_at"] == (BASE + timedelta(minutes=10)).isoformat()
    assert paper_state["exit_at_precision"] == "minute"
    assert paper_state["exit_candle_close_at"] == (BASE + timedelta(minutes=15)).isoformat()
    assert paper_state["gross_r"] == -1.0
    assert repo.events(signal.signal_id)[-1].occurred_at == BASE + timedelta(minutes=15)


def test_post_publication_breach_inside_creation_bar_is_detected(monkeypatch, tmp_path):
    created = BASE + timedelta(minutes=7)
    now = BASE + timedelta(minutes=30)
    minutes = [
        _minute(BASE + timedelta(minutes=5), low=80),   # pre-publication: must not count
        _minute(BASE + timedelta(minutes=9), low=89.5, high=101, close=100),
    ]

    class FakeBinance:
        async def fetch_historical_klines(self, symbol, timeframe, start, end, **kwargs):
            return CandleBatch(candles=tuple(minutes))
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=created)
    asyncio.run(evaluate_creation_bar(signal, repo, now=now))
    event = repo.events(signal.signal_id)[-1]
    assert event.event_type == "stopped_out"
    assert event.details["partial_creation_bar"] is True
    assert event.occurred_at == BASE + timedelta(minutes=15)


def test_old_active_signal_still_evaluates_its_creation_bar(monkeypatch, tmp_path):
    created = BASE + timedelta(minutes=7)
    now = BASE + timedelta(hours=9)
    calls = []
    minutes = [_minute(BASE + timedelta(minutes=9), low=89.5, high=101, close=100)]

    class FakeBinance:
        async def fetch_klines(self, *args, **kwargs):
            raise AssertionError("the recent-bar endpoint cannot reach an old creation bar")
        async def fetch_historical_klines(self, symbol, timeframe, start, end, **kwargs):
            calls.append((timeframe, start, end))
            return CandleBatch(candles=tuple(minutes))
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=created)
    asyncio.run(evaluate_creation_bar(signal, repo, now=now))
    assert calls == [("1m", BASE + timedelta(minutes=7), BASE + timedelta(minutes=15))]
    assert repo.events(signal.signal_id)[-1].event_type == "stopped_out"


def test_creation_bar_with_a_minute_history_gap_records_no_outcome(monkeypatch, tmp_path):
    created = BASE + timedelta(minutes=7)
    now = BASE + timedelta(minutes=30)
    minutes = [_minute(BASE + timedelta(minutes=8), low=89.5, high=101, close=100)]

    class FakeBinance:
        async def fetch_historical_klines(self, symbol, timeframe, start, end, **kwargs):
            return CandleBatch(candles=tuple(minutes), missing_intervals=(BASE + timedelta(minutes=9),))
        async def aclose(self): pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=created)
    asyncio.run(evaluate_creation_bar(signal, repo, now=now))
    assert repo.get_signal(signal.signal_id).status.value == "active"
    assert [event.event_type for event in repo.events(signal.signal_id)] == ["created"]


# --- scheduler gating -----------------------------------------------------

def _install_long_analysis(monkeypatch):
    now = datetime.now(UTC)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    quarter_end = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)

    def batch(timeframe, end, count, step):
        first = end - step * count
        bars = [OHLCVCandle(symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe=timeframe,
                open_time=first + step * index, close_time=first + step * (index + 1), received_at=now,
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
            direction=DecisionDirection.LONG, strategy_name="fixture-rule", generated_at=now,
            trend_1h="BULLISH", indicators={}, data_sources={"1h": "binance_spot", "15m": "binance_spot"},
            data_as_of={"1h": hourly.candles[-1].close_time, "15m": fifteen_minute.candles[-1].close_time},
            data_age_seconds={"1h": 1, "15m": 1}, reasons=("fixture analysis evidence",),
            invalidation_conditions=("touch of stop",),
            plan=SignalPlan(100, 101, 90, 110, 120, 11, 1.8, 2.8))

    monkeypatch.setattr(scheduler_module, "analyze_precision_market", analysis)


def test_scheduler_refuses_to_publish_when_the_live_quote_is_unavailable(monkeypatch, tmp_path):
    _install_long_analysis(monkeypatch)

    class BrokenQuotes:
        async def get_quote(self, *args, **kwargs):
            raise TimeoutError("provider timeout")

    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object(), quote_service=BrokenQuotes())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "quote_unavailable"
    assert repo.list_signals(limit=10)[1] == 0


def test_scheduler_refuses_to_publish_an_invalidated_entry(monkeypatch, tmp_path):
    _install_long_analysis(monkeypatch)

    class CrashedQuotes:
        async def get_quote(self, *args, **kwargs):
            return quote(85.0)

    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object(), quote_service=CrashedQuotes())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "entry_invalidated"
    assert repo.list_signals(limit=10)[1] == 0


def test_scheduler_records_the_authorising_quote(monkeypatch, tmp_path):
    _install_long_analysis(monkeypatch)

    class LiveQuotes:
        async def get_quote(self, *args, **kwargs):
            return quote(100.5)

    repo = SignalRepository(tmp_path / "signals.sqlite")
    scheduler = SignalScheduler(repo, object(), quote_service=LiveQuotes())
    assert asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO)) == "generated"
    record = repo.list_signals(limit=10)[0][0]
    publication = repo.publication(record.signal_id)
    assert publication["actionable"] is True
    assert publication["entry_status"] == "within_zone"
    assert publication["quote_price"] == 100.5
