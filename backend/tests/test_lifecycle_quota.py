import asyncio
from datetime import datetime, timedelta, timezone

from app.data.provider_budget import ProviderBudget
from app.data.twelvedata_runtime import QuotaGovernedForex, forex_metrics_snapshot
from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.signals.models import SignalCreate
from app.signals.repository import SignalRepository
from app.signals.service import evaluate_active_market_data, evaluate_latest_market_data

UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)  # Thursday 00:00 UTC, mid-week forex session
NOW = BASE + timedelta(minutes=16)

FOREX_CANDLE = OHLCVCandle(
    symbol="EUR/USD", market_type=MarketType.FOREX, timeframe="15m",
    open_time=BASE, close_time=BASE + timedelta(minutes=15), received_at=NOW,
    source="twelvedata_fx", open=1.1000, high=1.1050, low=1.0950, close=1.1010,
    volume=None, is_closed=True)


class CountingProvider:
    def __init__(self, *, error=None):
        self.calls = []
        self.error = error

    async def fetch_candles(self, symbol, timeframe="15m", **kwargs):
        self.calls.append((symbol, timeframe, kwargs.get("outputsize")))
        if self.error is not None:
            raise self.error
        return CandleBatch(candles=(FOREX_CANDLE,))

    async def aclose(self):
        pass


def forex_signal(repo):
    return repo.create_signal(SignalCreate(
        instrument_id="twelvedata_fx:eurusd", symbol="EUR/USD", market_type="forex",
        direction="LONG", strategy_name="strategy-v1", generated_at=BASE,
        data_sources={"1h": "twelvedata_fx", "15m": "twelvedata_fx"},
        data_as_of={"1h": BASE, "15m": BASE}, data_age_seconds={"1h": 1, "15m": 1},
        indicators={"15m": {"rsi14": 55}}, reasons=("test",),
        invalidation_conditions=("close below stop",),
        entry_low=1.0990, entry_high=1.1010, stop_loss=1.0900, target1=1.1200,
        target2=1.1300, risk_per_unit=0.01, reward_risk=2.0, target2_reward_risk=3.0),
        now=BASE)


def install_governor(monkeypatch, tmp_path, provider, *, daily=10):
    from app.data import twelvedata_runtime
    budget = ProviderBudget(tmp_path / "b.sqlite3", daily_limit=daily, minute_limit=10)
    governor = QuotaGovernedForex(provider_factory=provider, budget=budget,
                                 enforce_market_hours=True, shared=True)
    monkeypatch.setattr(twelvedata_runtime, "_RUNTIME", governor)
    return governor, budget


def test_lifecycle_replay_goes_through_the_governed_provider(monkeypatch, tmp_path):
    provider = CountingProvider()
    governor, budget = install_governor(monkeypatch, tmp_path, provider)
    repo = SignalRepository(tmp_path / "signals.sqlite3")
    signal = forex_signal(repo)

    updated = asyncio.run(evaluate_latest_market_data(signal.signal_id, repo, now=NOW))

    assert provider.calls == [("EUR/USD", "15m", 1000)]      # one metered attempt
    assert budget.status(now=NOW)["daily_used"] == 1
    assert updated.status.value == "active"
    # The lifecycle request is visible in the shared monitoring view.
    assert forex_metrics_snapshot(now=NOW)["candles"]["requests"] == 1


def test_lifecycle_replay_reuses_a_batch_the_scheduler_already_fetched(monkeypatch, tmp_path):
    provider = CountingProvider()
    governor, budget = install_governor(monkeypatch, tmp_path, provider)
    asyncio.run(governor.fetch_candles("EUR/USD", "15m", outputsize=1000, now=NOW))
    repo = SignalRepository(tmp_path / "signals.sqlite3")
    signal = forex_signal(repo)

    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo, now=NOW + timedelta(minutes=1)))

    assert len(provider.calls) == 1          # served from the shared completed-window cache
    assert budget.status(now=NOW)["daily_used"] == 1
    assert governor.metrics.cache_hits == 1


def test_closed_session_leaves_the_signal_and_status_log_untouched(monkeypatch, tmp_path):
    provider = CountingProvider()
    install_governor(monkeypatch, tmp_path, provider)
    repo = SignalRepository(tmp_path / "signals.sqlite3")
    signal = forex_signal(repo)
    saturday = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)

    result = asyncio.run(evaluate_latest_market_data(signal.signal_id, repo, now=saturday))

    assert provider.calls == []
    assert result.status.value == "active"
    assert repo.market_status(source="twelvedata_fx", symbol="EUR/USD", now=saturday) == []


def test_budget_denial_is_not_recorded_as_a_provider_failure(monkeypatch, tmp_path):
    provider = CountingProvider()
    _, budget = install_governor(monkeypatch, tmp_path, provider, daily=1)
    repo = SignalRepository(tmp_path / "signals.sqlite3")
    signal = forex_signal(repo)
    other = repo.create_signal(forex_signal(repo).model_copy(
        update={"symbol": "GBP/USD", "instrument_id": "twelvedata_fx:gbpusd"}), now=BASE)

    asyncio.run(evaluate_latest_market_data(signal.signal_id, repo, now=NOW))
    result = asyncio.run(evaluate_latest_market_data(other.signal_id, repo, now=NOW))

    assert len(provider.calls) == 1
    assert result.status.value == "active"
    assert repo.market_status(source="twelvedata_fx", symbol="GBP/USD", now=NOW) == []


def test_active_cycle_crypto_path_never_touches_the_forex_governor(monkeypatch, tmp_path):
    from app.data import binance, twelvedata_runtime

    def forbidden():
        raise AssertionError("crypto lifecycle evaluation must not use the forex governor")

    monkeypatch.setattr(twelvedata_runtime, "forex_runtime", forbidden)
    calls = []

    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            calls.append((symbol, timeframe))
            return CandleBatch(candles=())

        async def aclose(self):
            pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)
    repo = SignalRepository(tmp_path / "signals.sqlite3")
    repo.create_signal(SignalCreate(
        instrument_id="coingecko:bitcoin", symbol="BTC/USDT", market_type="crypto",
        direction="LONG", strategy_name="strategy-v1", generated_at=BASE,
        data_sources={"1h": "binance_spot", "15m": "binance_spot"},
        data_as_of={"1h": BASE, "15m": BASE}, data_age_seconds={"1h": 1, "15m": 1},
        indicators={"15m": {"rsi14": 60}}, reasons=("test",),
        invalidation_conditions=("close below stop",),
        entry_low=100, entry_high=101, stop_loss=90, target1=110, target2=120,
        risk_per_unit=11, reward_risk=1.8, target2_reward_risk=2.8), now=BASE)

    asyncio.run(evaluate_active_market_data(repo, now=NOW))
    assert calls == [("BTC/USDT", "15m")]


def test_scheduler_and_lifecycle_resolve_the_same_governor_factory():
    from app.data import twelvedata_runtime
    from app.signals import scheduler, service

    assert scheduler.forex_runtime is twelvedata_runtime.forex_runtime
    assert service.forex_runtime is twelvedata_runtime.forex_runtime
    # Neither live path may construct an unmetered adapter behind the governor's back.
    import inspect
    assert "TwelveDataForex" not in inspect.getsource(scheduler)
    assert "TwelveDataForex" not in inspect.getsource(service)
