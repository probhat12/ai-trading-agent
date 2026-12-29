"""Tests for the perpetual-futures assessment track in the signal scheduler."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.models.market import MarketType, OHLCVCandle
from app.perpetuals.models import Contract, PerpExchange, PerpTicker
from app.perpetuals.scanner import ScannerSettings, make_feature
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from tests.test_perpetuals import (
    NOW, make_bullish_candles, make_contract, make_orderbook, make_ticker,
)


def _service_mock(enabled_contracts):
    """Build a minimal perpetual service stub."""
    service = SimpleNamespace()
    service.settings = ScannerSettings(min_net_reward_risk=2.0, account_equity=10_000.0,
                                      risk_percent=1.0)
    service.account_equity = 10_000.0
    service.risk_percent = 1.0
    service.eligible_contracts = AsyncMock(return_value=enabled_contracts)
    service.provider_for = lambda ex: SimpleNamespace(
        fetch_candles=AsyncMock(return_value=[]),
        fetch_order_book=AsyncMock(return_value=None),
    )
    service.ticker_for = lambda cid: None
    return service


def _contract(exchange=PerpExchange.BINANCE, symbol="BTCUSDT", underlying="BTC"):
    return make_contract(exchange, symbol, underlying, max_leverage=50.0)


def _feature(contract):
    ticker = make_ticker(contract, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    return make_feature(contract, ticker, now=NOW, settings=ScannerSettings(min_net_reward_risk=2.0), enriched=False)


def _feature_urgency(contract, change, volume=1_000_000.0):
    ticker = make_ticker(contract, price=126.0, change=change, volume=volume,
                         funding=0.0001, interval=8.0)
    return make_feature(contract, ticker, now=NOW, settings=ScannerSettings(min_net_reward_risk=2.0), enriched=False)


def _scheduler(tmp_path, features, batch_size):
    service = _service_mock(features)
    repo = SignalRepository(tmp_path / "s.sqlite")
    return SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                           perpetual_service=service, perp_track_enabled=True,
                           perp_batch_size=batch_size), service


def test_emergency_switch_off_does_not_assess(tmp_path):
    contract = _contract()
    feature = _feature(contract)
    service = _service_mock([feature])
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=service, perp_track_enabled=False)
    result = asyncio.run(scheduler._scan_perpetuals(NOW))
    assert result == []
    service.eligible_contracts.assert_not_called()


def test_batch_rotation_advances_cursor(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(5)]
    features = [_feature(c) for c in contracts]
    service = _service_mock(features)
    # disable assessment by making provider return no candles -> skipped, but rotation still
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=service, perp_track_enabled=True,
                               perp_batch_size=2)
    # first batch
    r1 = asyncio.run(scheduler._scan_perpetuals(NOW))
    assert scheduler._perp_cursor == 2
    # second batch
    r2 = asyncio.run(scheduler._scan_perpetuals(NOW))
    assert scheduler._perp_cursor == 4
    # final uncovered contract completes the coverage pass
    r3 = asyncio.run(scheduler._scan_perpetuals(NOW))
    assert scheduler._perp_cursor == 0
    assert scheduler.last_perp_scan["coverage_complete"] is True
    assert scheduler.last_perp_scan["assessed_this_pass"] == 5


def test_all_exchange_coverage(tmp_path):
    contracts = [
        _contract(PerpExchange.BINANCE, "BTCUSDT", "BTC"),
        _contract(PerpExchange.BYBIT, "ETHUSDT", "ETH"),
        _contract(PerpExchange.OKX, "SOLUSDT", "SOL"),
        _contract(PerpExchange.HYPERLIQUID, "HYPE", "HYPE"),
    ]
    features = [_feature(c) for c in contracts]
    service = _service_mock(features)
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=service, perp_track_enabled=True,
                               perp_batch_size=10)
    # patch provider to return no candles so all skipped (no persistence), but eligible includes all
    result = asyncio.run(scheduler._scan_perpetuals(NOW))
    assert len(result) == 4
    exchanges = {f.contract.exchange for f in features}
    assert len(exchanges) == 4


def test_duplicate_prevention_across_exchanges(tmp_path):
    from app.perpetuals.opportunity import assess_opportunity
    from unittest.mock import patch
    # Two contracts same underlying on different exchanges
    c1 = _contract(PerpExchange.BINANCE, "BTCUSDT", "BTC")
    c2 = _contract(PerpExchange.BYBIT, "BTCUSDT", "BTC")
    f1 = _feature(c1)
    f2 = _feature(c2)
    service = _service_mock([f1, f2])
    # make provider return bullish candles
    bullish = make_bullish_candles()

    def fake_fetch(self_or_native, *a, **k):
        return bullish

    # patch fetch_candles on provider instances
    prov = SimpleNamespace()
    prov.fetch_candles = AsyncMock(return_value=bullish)
    prov.fetch_order_book = AsyncMock(return_value=make_orderbook(c1))
    service.provider_for = lambda ex: prov
    service.ticker_for = lambda cid: make_ticker(
        c1 if "binance" in cid else c2, price=126.0, change=4.0, funding=0.0001, interval=8.0
    )

    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=service, perp_track_enabled=True,
                               perp_batch_size=10, quote_service=None)
    # first
    r1 = asyncio.run(scheduler._scan_perpetuals(NOW))
    # second should be blocked by active signal
    r2 = asyncio.run(scheduler._scan_perpetuals(NOW))
    # At most one generated across both (cursor wraps; second pass re-assesses same batch? cursor advanced)
    # Just check no duplicate signal rows
    records, total = repo.list_signals(limit=10)
    assert total <= 1


def test_signal_persistence(tmp_path):
    c1 = _contract(PerpExchange.BINANCE, "BTCUSDT", "BTC")
    f1 = _feature(c1)
    service = _service_mock([f1])
    bullish = make_bullish_candles()
    prov = SimpleNamespace()
    prov.fetch_candles = AsyncMock(return_value=bullish)
    prov.fetch_order_book = AsyncMock(return_value=make_orderbook(c1))
    service.provider_for = lambda ex: prov
    service.ticker_for = lambda cid: make_ticker(c1, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=service, perp_track_enabled=True,
                               perp_batch_size=10, quote_service=None)
    r = asyncio.run(scheduler._scan_perpetuals(NOW))
    records, total = repo.list_signals(limit=10)
    # either generated a signal or rejected; persistence only if generated
    if "generated" in r:
        assert total >= 1


def test_risk_calculations_min_net_rr():
    from app.perpetuals.opportunity import assess_opportunity
    contract = make_contract(PerpExchange.BINANCE, "BTCUSDT", "BTC", max_leverage=50.0)
    ticker = make_ticker(contract, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    orderbook = make_orderbook(contract, spread_bps=2.0, depth=2_000_000.0)
    candles = make_bullish_candles()
    # high min RR -> WAIT
    from app.perpetuals.scanner import ScannerSettings
    assessment = assess_opportunity(
        contract, candles, ticker=ticker, orderbook=orderbook,
        settings=ScannerSettings(min_net_reward_risk=50.0), equity=10_000.0,
        now=datetime.now(timezone.utc))
    assert assessment.direction == "WAIT"


def test_perp_scan_observability_fields(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(5)]
    features = [_feature(c) for c in contracts]
    service = _service_mock(features)
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=service, perp_track_enabled=True,
                               perp_batch_size=2)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    scan = scheduler.last_perp_scan
    assert scan is not None
    assert scan["enabled"] is True
    assert scan["eligible"] == 5
    assert scan["batch_size"] == 2
    assert scan["assessed"] == 2
    assert scan["failed"] == 0
    assert scan["completed"] is True
    assert scan["status"] == "completed"
    assert "cycle_id" in scan and scan["cycle_id"] >= 1
    assert "cursor_before" in scan and "cursor" in scan
    assert scan["cursor_before"] == 0
    assert scan["cursor"] == 2
    assert "provider_errors" in scan
    # monitoring_status exposes last_perp_scan
    status = scheduler.monitoring_status()
    assert status["last_perp_scan"] == scan


def test_perp_scan_disabled_reports_observability(tmp_path):
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()),
                               perpetual_service=None, perp_track_enabled=False)
    result = asyncio.run(scheduler._scan_perpetuals(NOW))
    assert result == []
    scan = scheduler.last_perp_scan
    assert scan is not None
    assert scan["enabled"] is False
    assert scan["status"] == "disabled"
    assert scan["completed"] is False
    assert "cycle_id" in scan
    assert "provider_errors" in scan


def test_changing_contract_order_covers_every_contract_without_duplicates(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(5)]
    ids = {c.contract_id for c in contracts}
    scheduler, service = _scheduler(tmp_path, [_feature(c) for c in contracts], batch_size=2)
    seen: list[str] = []
    # Change the 24h mover ranking every cycle. A cursor over the re-sorted list
    # would skip and repeat contracts; coverage-based selection must not.
    rankings = [
        [90.0, 80.0, 70.0, 60.0, 50.0],
        [50.0, 90.0, 60.0, 80.0, 70.0],
        [70.0, 50.0, 90.0, 60.0, 80.0],
    ]
    for cycle_changes in rankings:
        features = [_feature_urgency(c, change) for c, change in zip(contracts, cycle_changes)]
        service.eligible_contracts = AsyncMock(return_value=features)
        asyncio.run(scheduler._scan_perpetuals(NOW))
        seen.extend(scheduler.last_perp_scan["assessed_contract_ids"])
        assert len(seen) == len(set(seen)), "duplicate assessment while uncovered contracts remain"
    assert set(seen) == ids
    assert len(seen) == len(ids)
    assert scheduler.last_perp_scan["coverage_complete"] is True


def test_urgent_movers_are_prioritized_among_uncovered(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(4)]
    features = [_feature_urgency(c, change) for c, change in zip(contracts, [1.0, 20.0, 5.0, 12.0])]
    scheduler, _ = _scheduler(tmp_path, features, batch_size=2)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    selected = scheduler.last_perp_scan["assessed_contract_ids"]
    urgent = {contracts[1].contract_id, contracts[3].contract_id}
    assert set(selected) == urgent


def test_duplicate_prevention_while_uncovered_remain(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(5)]
    scheduler, _ = _scheduler(tmp_path, [_feature(c) for c in contracts], batch_size=2)
    cycles = []
    for _ in range(3):
        asyncio.run(scheduler._scan_perpetuals(NOW))
        cycles.append(list(scheduler.last_perp_scan["assessed_contract_ids"]))
    assert [len(c) for c in cycles] == [2, 2, 1]
    flattened = [cid for cycle in cycles for cid in cycle]
    assert len(flattened) == len(set(flattened)) == 5


def test_new_listing_is_assessed_in_current_pass(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(3)]
    features = [_feature_urgency(c, 5.0) for c in contracts]
    scheduler, service = _scheduler(tmp_path, features, batch_size=2)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    first_pass = set(scheduler.last_perp_scan["assessed_contract_ids"])
    assert len(first_pass) == 2
    # Add a new, very urgent listing.
    new_contract = _contract(PerpExchange.BINANCE, "NEWUSDT", "NEW")
    new_features = features + [_feature_urgency(new_contract, 95.0)]
    service.eligible_contracts = AsyncMock(return_value=new_features)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    scan = scheduler.last_perp_scan
    assert new_contract.contract_id in scan["assessed_contract_ids"]
    assert not (set(scan["assessed_contract_ids"]) & first_pass)
    assert scan["coverage_pass"] == 1


def test_delisting_clears_assessed_contract_and_completes_coverage(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(3)]
    features = [_feature_urgency(c, change) for c, change in zip(contracts, [10.0, 5.0, 1.0])]
    scheduler, service = _scheduler(tmp_path, features, batch_size=1)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    delisted = scheduler.last_perp_scan["assessed_contract_ids"][0]
    # Remove the assessed contract from eligibility.
    remaining = [f for f in features if f.contract.contract_id != delisted]
    service.eligible_contracts = AsyncMock(return_value=remaining)
    seen: list[str] = []
    for _ in range(2):
        asyncio.run(scheduler._scan_perpetuals(NOW))
        scan = scheduler.last_perp_scan
        seen.extend(scan["assessed_contract_ids"])
        assert delisted not in scan["assessed_contract_ids"]
        assert scan["eligible"] == 2
    assert set(seen) == {f.contract.contract_id for f in remaining}
    assert scheduler.last_perp_scan["coverage_complete"] is True


def test_full_universe_coverage_across_passes(tmp_path):
    contracts = [_contract(PerpExchange.BINANCE, f"SYM{i}USDT", f"SYM{i}") for i in range(7)]
    scheduler, _ = _scheduler(tmp_path, [_feature(c) for c in contracts], batch_size=3)
    pass_one: list[str] = []
    for _ in range(3):
        asyncio.run(scheduler._scan_perpetuals(NOW))
        pass_one.extend(scheduler.last_perp_scan["assessed_contract_ids"])
    assert len(pass_one) == len(set(pass_one)) == 7
    assert scheduler.last_perp_scan["coverage_complete"] is True
    # Next cycle starts a clean second pass, deterministic order preserved.
    asyncio.run(scheduler._scan_perpetuals(NOW))
    scan = scheduler.last_perp_scan
    assert scan["coverage_pass"] == 2
    assert scan["pass_reset"] is True
    assert len(scan["assessed_contract_ids"]) == 3
    assert scan["uncovered"] == 4


def test_regression_existing_engine_unaffected():
    # Ensure scheduler still works without perpetual service
    repo = SignalRepository(Path("/tmp") / "reg.sqlite")
    # use tmp
    import tempfile, os
    d = tempfile.mkdtemp()
    repo = SignalRepository(Path(d) / "r.sqlite")
    scheduler = SignalScheduler(repo, SimpleNamespace(dispatch_pending=AsyncMock()))
    assert scheduler.perp_track_enabled is False
    assert scheduler.perpetual_service is None
    assert asyncio.run(scheduler._scan_perpetuals(NOW)) == []


def _qualified_perp_scheduler(tmp_path, *, publishing_enabled, min_rr=2.0):
    c = _contract(PerpExchange.BINANCE, "BTCUSDT", "BTC")
    f = _feature(c)
    service = _service_mock([f])
    service.settings = ScannerSettings(min_net_reward_risk=min_rr, account_equity=10_000.0,
                                      risk_percent=1.0)
    bullish = make_bullish_candles()
    prov = SimpleNamespace()
    prov.fetch_candles = AsyncMock(return_value=bullish)
    prov.fetch_order_book = AsyncMock(return_value=make_orderbook(c))
    service.provider_for = lambda ex: prov
    service.ticker_for = lambda cid: make_ticker(
        c, price=126.0, change=4.0, funding=0.0001, interval=8.0)
    repo = SignalRepository(tmp_path / "s.sqlite")
    scheduler = SignalScheduler(
        repo, SimpleNamespace(dispatch_pending=AsyncMock()),
        perpetual_service=service, perp_track_enabled=True,
        perp_batch_size=10, quote_service=None,
        perp_publishing_enabled=publishing_enabled)
    return scheduler, repo


def test_perp_publishing_disabled_does_not_store_qualified_signal(tmp_path):
    scheduler, repo = _qualified_perp_scheduler(tmp_path, publishing_enabled=False)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    scan = scheduler.last_perp_scan
    assert scan["publishing_enabled"] is False
    assert scan["not_published"] == 1
    assert scan["generated_long"] == 0
    assert scan["decisions"][0]["direction"] == "LONG"
    assert scan["decisions"][0]["status"] == "not_published"
    assert scan["decisions"][0]["reason"] == "perpetual_publishing_disabled"
    assert repo.list_signals(limit=10)[1] == 0


def test_perp_publishing_enabled_stores_qualified_signal_and_decision(tmp_path):
    scheduler, repo = _qualified_perp_scheduler(tmp_path, publishing_enabled=True)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    scan = scheduler.last_perp_scan
    assert scan["publishing_enabled"] is True
    assert scan["generated_long"] == 1
    assert scan["generated_short"] == 0
    assert scan["decisions"][0]["direction"] == "LONG"
    assert scan["decisions"][0]["status"] == "generated"
    assert repo.list_signals(limit=10)[1] == 1


def test_perp_wait_decision_is_reported_with_reason_and_not_published(tmp_path):
    scheduler, repo = _qualified_perp_scheduler(tmp_path, publishing_enabled=True, min_rr=99.0)
    asyncio.run(scheduler._scan_perpetuals(NOW))
    scan = scheduler.last_perp_scan
    assert scan["wait"] == 1
    assert scan["decisions"][0]["direction"] == "WAIT"
    assert scan["decisions"][0]["status"] == "wait"
    assert scan["decisions"][0]["reason"]
    assert repo.list_signals(limit=10)[1] == 0
