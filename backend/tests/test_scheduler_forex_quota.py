import asyncio
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.data.provider_budget import BudgetExhausted
from app.main import app
from app.models.market import CandleBatch, MarketType
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler
from conftest import login

UTC = timezone.utc
OPEN_STATE = {"open": True, "session": "open", "next_open_at": None, "note": "test"}
CLOSED_STATE = {"open": False, "session": "weekend_close",
                "next_open_at": "2026-01-04T21:00:00+00:00", "note": "test"}


class FakeNotifier:
    async def dispatch_pending(self, *args, **kwargs):
        return {"sent": 0, "failed": 0}


def patch_binance(monkeypatch, calls):
    from app.data import binance

    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            calls.append((symbol, timeframe))
            return CandleBatch(candles=())

        async def aclose(self):
            pass

    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)


def patch_forex(monkeypatch, calls, *, error=None):
    from app.signals import scheduler as scheduler_module

    class FakeForex:
        async def fetch_candles(self, symbol, timeframe="15m", **kwargs):
            calls.append((symbol, timeframe))
            if error is not None:
                raise error
            return CandleBatch(candles=())

        async def aclose(self):
            pass

    monkeypatch.setattr(scheduler_module, "forex_runtime", lambda: FakeForex())


def test_closed_forex_session_makes_no_forex_request_while_crypto_still_runs(monkeypatch, tmp_path):
    binance_calls, forex_calls = [], []
    patch_binance(monkeypatch, binance_calls)
    patch_forex(monkeypatch, forex_calls)
    scheduler = SignalScheduler(SignalRepository(tmp_path / "s.sqlite3"), FakeNotifier(),
                                forex_session=lambda now: CLOSED_STATE)
    result = asyncio.run(scheduler.run_once())
    assert forex_calls == []
    assert len(binance_calls) == 8  # four crypto instruments, two timeframes each
    assert result["status"] == "completed"
    status = scheduler.monitoring_status()
    assert status["forex_status"] == "market_closed"
    assert status["last_cycle"]["market_closed"] == 1
    assert status["last_error_type"] is None


def test_open_session_respects_refresh_cadence_between_cycles(monkeypatch, tmp_path):
    binance_calls, forex_calls = [], []
    patch_binance(monkeypatch, binance_calls)
    patch_forex(monkeypatch, forex_calls)
    scheduler = SignalScheduler(SignalRepository(tmp_path / "s.sqlite3"), FakeNotifier(),
                                forex_refresh_seconds=1800, forex_session=lambda now: OPEN_STATE)
    asyncio.run(scheduler.run_once())
    first_forex = len(forex_calls)
    asyncio.run(scheduler.run_once())
    assert first_forex == 16  # six FX pairs plus XAU/USD and XAG/USD metals, two timeframes
    assert len(forex_calls) == first_forex  # deferred: no extra credits spent
    assert len(binance_calls) == 16  # crypto is unaffected by the forex cadence
    assert scheduler.monitoring_status()["forex_status"] == "deferred"


def test_budget_denial_is_an_expected_outcome_not_a_failed_cycle(monkeypatch, tmp_path):
    forex_calls = []
    patch_binance(monkeypatch, [])
    denied = BudgetExhausted("twelvedata", "daily", datetime(2026, 1, 6, tzinfo=UTC))
    patch_forex(monkeypatch, forex_calls, error=denied)
    repo = SignalRepository(tmp_path / "s.sqlite3")
    scheduler = SignalScheduler(repo, FakeNotifier(), forex_session=lambda now: OPEN_STATE)
    result = asyncio.run(scheduler.run_once())
    assert result["status"] == "completed"
    status = scheduler.monitoring_status()
    assert status["forex_status"] == "budget_exhausted"
    assert status["last_cycle"]["budget_denied"] == 8
    assert status["last_cycle"]["failed"] == 0
    assert status["failed_instrument_count"] == 0
    assert repo.market_status(source="twelvedata_fx", symbol="EUR/USD",
                              now=datetime.now(UTC)) == []
    assert repo.list_signals()[1] == 0


def test_health_exposes_twelvedata_governor_metrics(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.delenv("SIGNAL_SCHEDULER_ENABLED", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        response = client.get("/health")
    assert response.status_code == 200
    governor = response.json()["providers"]["twelvedata"]
    assert governor["provider"] == "twelvedata"
    assert governor["market"]["open"] in {True, False}
    assert governor["market"]["note"]
    assert governor["budget"]["enabled"] is True
    assert governor["budget"]["status"] == "idle"
    assert governor["candles"]["requests"] == 0
