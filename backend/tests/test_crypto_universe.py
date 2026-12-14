import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.data.crypto_universe import CryptoUniverse
from app.models.instruments import AssetClass, Availability, Instrument
from app.models.market import MarketType
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from app.strategies.engine import FOREX_WATCHLIST, _market_for_symbol

UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)


def coin(index: int, *, change: float | None = None):
    return SimpleNamespace(
        instrument_id=f"coingecko:coin-{index}", name=f"Coin {index}",
        symbol=f"C{index}", rank=index + 1, current_price=1.0 + index,
        change_24h_percent=change if change is not None else float(index),
        market_cap=1_000_000 - index, image_url=None,
    )


def xaut():
    return Instrument(
        instrument_id="binance:XAUT-USDT", asset_class=AssetClass.METALS,
        name="Tether Gold (tokenized gold)", symbol="XAUT/USDT", base="XAUT",
        quote="USDT", provider="binance_spot", provider_symbol="XAUT/USDT",
        availability=Availability.SUPPORTED,
        availability_reason="Verified against Binance Spot exchangeInfo.",
        market_data_available=True, data_status="unavailable",
    )


class FakeRegistry:
    def __init__(self, *, count: int = 100, include_xaut: bool = True, fail: bool = False):
        self.count = count
        self.include_xaut = include_xaut
        self.fail = fail
        self.calls = 0

    async def crypto_top(self, *, now=None):
        self.calls += 1
        if self.fail:
            raise RuntimeError("ranking unavailable")
        return [coin(index, change=(-1) ** index * index) for index in range(self.count)]

    async def binance_spot_symbols(self, *, now=None):
        if self.fail:
            raise RuntimeError("exchange info unavailable")
        listed = {f"C{index}USDT" for index in range(self.count) if index % 2 == 0}
        if self.include_xaut:
            listed.add("XAUTUSDT")
        return listed

    async def tokenized_metals(self, *, now=None):
        if self.fail:
            raise RuntimeError("listing verification unavailable")
        return [xaut()] if self.include_xaut else []


def test_dynamic_top100_mapping_skips_unsupported_pairs_and_exposes_metals():
    universe = CryptoUniverse(FakeRegistry(count=100))
    snapshot = asyncio.run(universe.refresh(now=BASE))
    assert snapshot.top100_count == 100
    # Only even indices have a verified Binance Spot pair.
    assert len(snapshot.crypto) == 50
    assert snapshot.supported_count == 51  # plus tokenized XAUT
    assert all("/" in asset.symbol and asset.wire_symbol.endswith("USDT") for asset in snapshot.crypto)
    assert any(asset.symbol == "XAUT/USDT" and asset.asset_class == "metals" for asset in snapshot.metals)
    assert len(snapshot.skipped) == 50
    assert all("no verified Binance Spot pair" in item["reason"] for item in snapshot.skipped)
    assert "XAUT/USDT" in snapshot.symbols()
    assert [asset.rank for asset in snapshot.crypto[:5]] == [1, 3, 5, 7, 9]


def test_universe_returns_ranked_gainers_and_losers_from_supported_assets_only():
    universe = CryptoUniverse(FakeRegistry(count=20))
    asyncio.run(universe.refresh(now=BASE))
    movers = universe.movers(limit=5)
    assert len(movers["gainers"]) == 5 and len(movers["losers"]) == 5
    assert [item["change_24h_percent"] for item in movers["gainers"]] == sorted(
        [item["change_24h_percent"] for item in movers["gainers"]], reverse=True)
    assert [item["change_24h_percent"] for item in movers["losers"]] == sorted(
        [item["change_24h_percent"] for item in movers["losers"]])
    assert all(item["wire_symbol"].startswith("C") for item in movers["gainers"])
    assert "not trade signals" in movers["note"]


def test_failed_refresh_keeps_last_good_universe_but_marks_it_stale():
    registry = FakeRegistry(count=10)
    universe = CryptoUniverse(registry)
    good = asyncio.run(universe.refresh(now=BASE))
    assert good.stale is False
    registry.fail = True
    stale = asyncio.run(universe.refresh(now=BASE + timedelta(hours=7)))
    assert stale.stale is True and stale.error == "RuntimeError"
    assert stale.supported_count == good.supported_count
    assert universe.movers()["stale"] is True


def test_metals_are_removed_when_exchange_does_not_list_the_pair():
    universe = CryptoUniverse(FakeRegistry(count=5, include_xaut=False))
    snapshot = asyncio.run(universe.refresh(now=BASE, force=True))
    assert snapshot.metals == ()
    assert all("XAUT/USDT" != asset.symbol for asset in snapshot.scan_targets())


def test_non_ascii_ticker_is_skipped_with_an_explicit_reason():
    class NonAsciiRegistry:
        async def crypto_top(self, *, now=None):
            return [
                SimpleNamespace(instrument_id="coingecko:bitcoin", name="Bitcoin", symbol="btc",
                                rank=1, current_price=1.0, change_24h_percent=1.0, market_cap=1, image_url=None),
                SimpleNamespace(instrument_id="coingecko:weird", name="Weird token", symbol="\u5e01\u5b89\u4eba\u751f",
                                rank=2, current_price=1.0, change_24h_percent=1.0, market_cap=1, image_url=None),
            ]

        async def binance_spot_symbols(self, *, now=None):
            return {"BTCUSDT", "\u5e01\u5b89\u4eba\u751fUSDT"}

        async def tokenized_metals(self, *, now=None):
            return []

    universe = CryptoUniverse(NonAsciiRegistry())
    snapshot = asyncio.run(universe.refresh(now=BASE, force=True))
    assert [asset.symbol for asset in snapshot.crypto] == ["BTC/USDT"]
    assert snapshot.skipped[0]["symbol"] == "\u5e01\u5b89\u4eba\u751f"
    assert "non-ASCII" in snapshot.skipped[0]["reason"]


def test_engine_routes_the_silver_reference_and_dynamic_symbols_to_the_right_market():
    assert "XAG/USD" in FOREX_WATCHLIST
    assert _market_for_symbol("XAG/USD") is MarketType.FOREX
    assert _market_for_symbol("DOGE/USDT") is None
    assert _market_for_symbol("DOGE/USDT", {"DOGE/USDT"}) is MarketType.CRYPTO
    assert _market_for_symbol("XAUT/USDT", {"XAUT/USDT"}) is MarketType.CRYPTO


class FakeNotifier:
    async def dispatch_pending(self, *args, **kwargs):
        return {"sent": 0, "failed": 0}


class TrackingScheduler(SignalScheduler):
    def __init__(self, *args, statuses=None, delay=0.0, **kwargs):
        super().__init__(*args, **kwargs)
        self.statuses = statuses or {}
        self.delay = delay
        self.calls: list[str] = []
        self.max_inflight = 0
        self.inflight = 0

    async def _analyze_instrument(self, symbol, market_type):
        self.calls.append(symbol)
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            return self.statuses.get(symbol, "skipped")
        finally:
            self.inflight -= 1


def test_run_once_scans_dynamic_universe_with_bounded_concurrency_and_coverage(tmp_path):
    universe = CryptoUniverse(FakeRegistry(count=12))
    scheduler = TrackingScheduler(
        SignalRepository(tmp_path / "signals.sqlite"), FakeNotifier(),
        universe=universe, max_concurrency=2, delay=0.01,
        forex_session=lambda now: {"open": False},
        statuses={"C2/USDT": "failed", "C4/USDT": "generated"},
    )
    result = asyncio.run(scheduler.run_once())
    assert result["status"] == "completed"
    # Only mapped even-ranked assets plus tokenized XAUT are scanned.
    assert len(scheduler.calls) == 7
    assert set(scheduler.calls) == {f"C{index}/USDT" for index in range(0, 12, 2)} | {"XAUT/USDT"}
    assert scheduler.max_inflight <= 2 and scheduler.max_inflight > 1
    scan = scheduler.monitoring_status()["last_scan"]
    assert scan["universe_size"] == 7 + len(FOREX_WATCHLIST)
    # Only evaluated assets are "scanned"; skipped assets are reported separately.
    assert scan["successfully_scanned"] == scan["generated"] + scan["rejected"]
    assert scan["successfully_scanned"] + scan["skipped"] + scan["failed"] == 7
    assert scan["failed_symbols"] == ["C2/USDT"]
    assert scan["completed_at"] is not None
    assert scan["attempted"] == 7
    assert scheduler.monitoring_status()["last_universe"]["supported_count"] == 7
    assert "XAUT/USDT" in scheduler._universe_symbols


def test_per_symbol_cooldown_skips_provider_work_and_is_counted(tmp_path):
    scheduler = SignalScheduler(
        SignalRepository(tmp_path / "signals.sqlite"), FakeNotifier(),
        signal_cooldown_seconds=900,
    )

    scheduler._last_signal_at["BTC/USDT"] = datetime.now(UTC)
    # The cooldown returns before any adapter is constructed or called.
    result = asyncio.run(scheduler._analyze_instrument("BTC/USDT", MarketType.CRYPTO))
    assert result == "cooldown"


def test_rate_limited_symbol_fails_alone_while_other_symbols_still_scan(tmp_path):
    from app.data.errors import RateLimitError

    class RateLimitedScheduler(SignalScheduler):
        async def _analyze_instrument(self, symbol, market_type):
            if symbol == "C2/USDT":
                raise RateLimitError("provider rate limited", retry_after=30)
            return "skipped"

    scheduler = RateLimitedScheduler(SignalRepository(tmp_path / "signals.sqlite"), FakeNotifier())
    results = asyncio.run(scheduler._scan_symbols(
        ["C0/USDT", "C2/USDT", "C4/USDT"], MarketType.CRYPTO, concurrency=2))
    assert results == [("C0/USDT", "skipped"), ("C2/USDT", "failed"), ("C4/USDT", "skipped")]


def test_scan_failure_is_isolated_and_reported_without_losing_other_symbols(tmp_path):
    universe = CryptoUniverse(FakeRegistry(count=6))
    scheduler = TrackingScheduler(
        SignalRepository(tmp_path / "signals.sqlite"), FakeNotifier(),
        universe=universe, max_concurrency=3, forex_session=lambda now: {"open": False},
        statuses={"C2/USDT": "failed", "C4/USDT": "generated"},
    )
    asyncio.run(scheduler.run_once())
    scan = scheduler.last_scan
    assert scan is not None
    assert scan["failed"] == 1 and scan["generated"] == 1
    assert scan["failed_symbols"] == ["C2/USDT"]
    assert scan["successfully_scanned"] == scan["generated"] + scan["rejected"]
    assert scan["failed_assets"] == 1 and scan["skipped_assets"] >= 1
