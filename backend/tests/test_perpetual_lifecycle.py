import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from pathlib import Path

import pytest

from app.models.market import MarketType, OHLCVCandle
from app.perpetuals.models import PerpExchange
from app.perpetuals.publishing import signal_create_from_assessment
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from app.signals.service import evaluate_latest_market_data
from tests.test_perpetuals import NOW, make_bullish_candles, make_orderbook, make_ticker
from tests.test_perpetual_signal_track import _contract, _feature, _service_mock


def _make_signal(repo):
    c = _contract(PerpExchange.BINANCE)
    f = _feature(c)
    service = _service_mock([f])
    prov = SimpleNamespace()
    prov.fetch_candles = AsyncMock(return_value=[])
    prov.fetch_order_book = AsyncMock(return_value=make_orderbook(c))
    service.provider_for = lambda ex: prov
    service.ticker_for = lambda cid: make_ticker(c, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    sched = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                           perpetual_service=service, perp_track_enabled=True,
                           perp_batch_size=10, quote_service=None)
    prov.fetch_candles = AsyncMock(return_value=make_bullish_candles())
    asyncio.run(sched._scan_perpetuals(NOW))
    records, _ = repo.list_signals(limit=10)
    return repo, records[0], prov, service


def test_perp_lifecycle_replay_hits_stop(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    open_time = signal.created_at + timedelta(minutes=15)
    epoch = int(open_time.timestamp())
    open_time = datetime.fromtimestamp(epoch - epoch % 900, tz=timezone.utc)
    if open_time <= signal.created_at:
        open_time += timedelta(minutes=15)
    base_open = signal.created_at - timedelta(hours=2)
    epoch0 = int(base_open.timestamp())
    base_open = datetime.fromtimestamp(epoch0 - epoch0 % 900, tz=timezone.utc)
    candles = [
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=base_open, close_time=base_open + timedelta(minutes=15),
                    received_at=base_open + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.entry_high)),
                    low=Decimal(str(signal.entry_low)), close=Decimal(str(signal.entry_high)),
                    volume=Decimal("1000"), is_closed=True),
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=open_time, close_time=open_time + timedelta(minutes=15),
                    received_at=open_time + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.entry_high)),
                    low=Decimal(str(signal.stop_loss - 1)), close=Decimal(str(signal.stop_loss)),
                    volume=Decimal("1000"), is_closed=True),
    ]
    prov.fetch_candles = AsyncMock(return_value=candles)
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=open_time + timedelta(minutes=15)))
    updated = repo.get_signal(signal.signal_id)
    assert updated.status.value == "stopped_out"
    events = [e.event_type for e in repo.events(signal.signal_id)]
    assert "stopped_out" in events
    assert "stop_loss_hit" in events


def test_perp_lifecycle_replay_hits_tp1(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    open_time = signal.created_at + timedelta(minutes=15)
    epoch = int(open_time.timestamp())
    open_time = datetime.fromtimestamp(epoch - epoch % 900, tz=timezone.utc)
    if open_time <= signal.created_at:
        open_time += timedelta(minutes=15)
    base_open = signal.created_at - timedelta(hours=2)
    epoch0 = int(base_open.timestamp())
    base_open = datetime.fromtimestamp(epoch0 - epoch0 % 900, tz=timezone.utc)
    candles = [
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=base_open, close_time=base_open + timedelta(minutes=15),
                    received_at=base_open + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.entry_high)),
                    low=Decimal(str(signal.entry_low)), close=Decimal(str(signal.entry_high)),
                    volume=Decimal("1000"), is_closed=True),
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=open_time, close_time=open_time + timedelta(minutes=15),
                    received_at=open_time + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.target1 + 1)),
                    low=Decimal(str(signal.entry_low)), close=Decimal(str(signal.target1)),
                    volume=Decimal("1000"), is_closed=True),
    ]
    prov.fetch_candles = AsyncMock(return_value=candles)
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=open_time + timedelta(minutes=15)))
    updated = repo.get_signal(signal.signal_id)
    assert updated.status.value == "target_reached"
    events = [e.event_type for e in repo.events(signal.signal_id)]
    assert "target_reached" in events
    assert "tp1_hit" in events


def test_perp_lifecycle_tp2_tp3_observed(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    open_time = signal.created_at + timedelta(minutes=15)
    epoch = int(open_time.timestamp())
    open_time = datetime.fromtimestamp(epoch - epoch % 900, tz=timezone.utc)
    if open_time <= signal.created_at:
        open_time += timedelta(minutes=15)
    base_open = signal.created_at - timedelta(hours=2)
    epoch0 = int(base_open.timestamp())
    base_open = datetime.fromtimestamp(epoch0 - epoch0 % 900, tz=timezone.utc)
    candles = [
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=base_open, close_time=base_open + timedelta(minutes=15),
                    received_at=base_open + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.entry_high)),
                    low=Decimal(str(signal.entry_low)), close=Decimal(str(signal.entry_high)),
                    volume=Decimal("1000"), is_closed=True),
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=open_time, close_time=open_time + timedelta(minutes=15),
                    received_at=open_time + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.target3 + 1)),
                    low=Decimal(str(signal.entry_low)), close=Decimal(str(signal.target3)),
                    volume=Decimal("1000"), is_closed=True),
    ]
    prov.fetch_candles = AsyncMock(return_value=candles)
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=open_time + timedelta(minutes=15)))
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=open_time + timedelta(minutes=30)))
    events = [e.event_type for e in repo.events(signal.signal_id)]
    assert "tp2_hit" in events
    state = repo.excursion(signal.signal_id)
    assert state["target2_touched"] is True


def test_perp_lifecycle_replay_is_idempotent(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    open_time = signal.created_at + timedelta(minutes=15)
    epoch = int(open_time.timestamp())
    open_time = datetime.fromtimestamp(epoch - epoch % 900, tz=timezone.utc)
    if open_time <= signal.created_at:
        open_time += timedelta(minutes=15)
    base_open = signal.created_at - timedelta(hours=2)
    epoch0 = int(base_open.timestamp())
    base_open = datetime.fromtimestamp(epoch0 - epoch0 % 900, tz=timezone.utc)
    candles = [
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=base_open, close_time=base_open + timedelta(minutes=15),
                    received_at=base_open + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.entry_high)),
                    low=Decimal(str(signal.entry_low)), close=Decimal(str(signal.entry_high)),
                    volume=Decimal("1000"), is_closed=True),
        OHLCVCandle(symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
                    open_time=open_time, close_time=open_time + timedelta(minutes=15),
                    received_at=open_time + timedelta(minutes=15), source=signal.data_sources["15m"],
                    open=Decimal(str(signal.entry_high)), high=Decimal(str(signal.entry_high)),
                    low=Decimal(str(signal.stop_loss - 1)), close=Decimal(str(signal.stop_loss)),
                    volume=Decimal("1000"), is_closed=True),
    ]
    prov.fetch_candles = AsyncMock(return_value=candles)
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=open_time + timedelta(minutes=15)))
    count1 = len(repo.events(signal.signal_id))
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=open_time + timedelta(minutes=15)))
    count2 = len(repo.events(signal.signal_id))
    assert count2 == count1


def test_perp_lifecycle_missing_data_does_not_transition(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    prov.fetch_candles = AsyncMock(return_value=[])
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=signal.created_at + timedelta(hours=1)))
    assert repo.get_signal(signal.signal_id).status.value == "active"


def test_perp_publishing_sources_include_15m():
    from app.perpetuals.opportunity import assess_opportunity
    from app.perpetuals.scanner import ScannerSettings
    c = _contract(PerpExchange.BINANCE)
    ticker = make_ticker(c, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    orderbook = make_orderbook(c, spread_bps=2.0, depth=2_000_000.0)
    assessment = assess_opportunity(
        c, make_bullish_candles(), ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=2.0), equity=10_000.0, risk_percent=1.0,
        now=NOW)
    create = signal_create_from_assessment(assessment, c)
    assert set(create.data_sources.keys()) == {"1h", "15m"}
    assert create.data_sources["15m"] == "binance_perp"
    assert create.data_sources["1h"] == "binance_perp"


# --- audit scenarios ---


def test_perp_cross_exchange_lifecycle_isolation(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    assert signal.data_sources["15m"] == "binance_perp"
    wrong = OHLCVCandle(
        symbol=signal.symbol, market_type=MarketType.CRYPTO, timeframe="15m",
        open_time=signal.created_at + timedelta(minutes=15),
        close_time=signal.created_at + timedelta(minutes=30),
        received_at=signal.created_at + timedelta(minutes=30),
        source="bybit_perp", open=Decimal(str(signal.stop_loss)), high=Decimal(str(signal.stop_loss + 1)),
        low=Decimal(str(signal.stop_loss - 1)), close=Decimal(str(signal.stop_loss)),
        volume=Decimal("1000"), is_closed=True,
    )
    before = repo.get_signal(signal.signal_id).status.value
    repo.evaluate_candle(signal.signal_id, wrong, now=signal.created_at + timedelta(minutes=30),
                        replay_verified=True)
    after = repo.get_signal(signal.signal_id).status.value
    assert before == after == "active"


def test_perp_missing_candle_data_is_safe(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    prov.fetch_candles = AsyncMock(return_value=[])
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=signal.created_at + timedelta(hours=1)))
    assert repo.get_signal(signal.signal_id).status.value == "active"


def test_perp_provider_outage_is_safe(tmp_path):
    repo, signal, prov, service = _make_signal(SignalRepository(tmp_path / "s.sqlite"))
    prov.fetch_candles = AsyncMock(side_effect=RuntimeError("boom"))
    import app.perpetuals.service as ps
    ps.perp_provider_for_source = lambda source: prov
    ps.perp_sources = lambda: {signal.data_sources["15m"]}
    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo,
                                           now=signal.created_at + timedelta(hours=1)))
    assert repo.get_signal(signal.signal_id).status.value == "active"


def test_perp_scheduler_restart_does_not_duplicate_signal(tmp_path):
    repo = SignalRepository(tmp_path / "s.sqlite")
    c = _contract(PerpExchange.BINANCE)
    f = _feature(c)
    service = _service_mock([f])
    bullish = make_bullish_candles()
    prov = SimpleNamespace()
    prov.fetch_candles = AsyncMock(return_value=bullish)
    prov.fetch_order_book = AsyncMock(return_value=make_orderbook(c))
    service.provider_for = lambda ex: prov
    service.ticker_for = lambda cid: make_ticker(c, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    sched1 = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                            perpetual_service=service, perp_track_enabled=True,
                            perp_batch_size=10, quote_service=None)
    asyncio.run(sched1._scan_perpetuals(NOW))
    _, total1 = repo.list_signals(limit=10)
    sched2 = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                            perpetual_service=service, perp_track_enabled=True,
                            perp_batch_size=10, quote_service=None)
    asyncio.run(sched2._scan_perpetuals(NOW))
    _, total2 = repo.list_signals(limit=10)
    assert total2 == total1
    assert sched2._perp_cursor == 0


def test_perp_switch_off_behavior(tmp_path):
    repo = SignalRepository(tmp_path / "s.sqlite")
    c = _contract(PerpExchange.BINANCE)
    f = _feature(c)
    service = _service_mock([f])
    sched = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                           perpetual_service=service, perp_track_enabled=False,
                           perp_batch_size=10, quote_service=None)
    result = asyncio.run(sched._scan_perpetuals(NOW))
    assert result == []
    service.eligible_contracts.assert_not_called()
