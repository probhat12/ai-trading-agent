"""Integration coverage for the prediction automation lifecycle.

These tests use deterministic synthetic candles through a fake provider, so they
never touch a real exchange. Live-market behaviour is verified separately by
``scripts/verify_prediction_lifecycle.py``.

Covered here:

- scheduler -> prediction service generation and interval gating;
- persistence of 15m and 1h/4h/24h rows;
- duplicate prevention and restart recovery;
- exact-candle maturation without premature scoring;
- stale and missing provider data isolation;
- database isolation;
- accuracy statistics (correct/incorrect, conviction buckets, high confidence).
"""

from __future__ import annotations

import asyncio
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from fastapi.testclient import TestClient

from app.main import app
from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles
from app.predictions.evaluation import aggregate_metrics
from app.predictions.horizon import build_horizon_predictions
from app.predictions.repository import PredictionRepository
from app.predictions.scheduler import PredictionScheduler
from app.predictions.service import BENCHMARKS, PredictionAsset, PredictionService
from app.signals.scheduler import SignalScheduler
from conftest import login
from test_prediction_horizons import horizon_inputs

UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)
NOW = BASE + timedelta(days=40, hours=9)  # whole hour, so 1h candles align


def _price_at(close_time: datetime) -> float:
    """Absolute price for a timestamp, independent of the requested window.

    A real provider returns the same close for a given candle no matter how many
    candles were requested, or when the request was made. Anchoring the series
    to the timestamp keeps maturity outcomes reproducible across fetches.
    """
    minutes_index = int(close_time.timestamp() // 60)
    return 100.0 * (1.0 + 0.12 * math.sin(minutes_index / 400.0)
                    + 0.03 * math.cos(minutes_index / 97.0))


def _candles(symbol: str, timeframe: str, last_close: datetime, count: int) -> CandleBatch:
    minutes = {"15m": 15, "1h": 60, "4h": 240}[timeframe]
    step = timedelta(minutes=minutes)
    candles = []
    for index in range(count):
        close_time = last_close - step * (count - 1 - index)
        open_time = close_time - step
        open_price = _price_at(open_time)
        close = _price_at(close_time)
        candles.append(OHLCVCandle(
            symbol=symbol, market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=open_time, close_time=close_time,
            received_at=close_time, source="binance_spot",
            open=Decimal(str(open_price)),
            high=Decimal(str(max(open_price, close) * 1.001)),
            low=Decimal(str(min(open_price, close) * 0.999)),
            close=Decimal(str(close)),
            volume=Decimal("10"), is_closed=True,
        ))
    return normalize_candles(candles, detect_gaps=False)


class FakeCoingecko:
    """No cross-check prices during tests; the field is optional metadata."""

    async def get_json(self, *args, **kwargs):
        return {}

    async def aclose(self):
        pass


class FakeBinance:
    """Deterministic provider; candles exist for every closed interval up to now.

    Like the real exchange it only serves listed symbols: an unknown symbol
    returns no candles so the service reports a provider-level failure.
    """

    def __init__(self, *, lag: timedelta = timedelta(0), empty: bool = False):
        self.lag = lag
        self.empty = empty
        self.calls: list[tuple[str, str]] = []

    async def fetch_klines(self, symbol, timeframe="15m", *, limit=500,
                           completed_only=True, max_age=None, now=None):
        self.calls.append((symbol, timeframe))
        if self.empty or symbol not in {asset.symbol for asset in BENCHMARKS}:
            return CandleBatch(candles=())
        current = ((now or datetime.now(UTC)) - self.lag).astimezone(UTC)
        minutes = {"15m": 15, "1h": 60, "4h": 240}[timeframe]
        epoch = int(current.timestamp())
        last_close = datetime.fromtimestamp(epoch - epoch % (minutes * 60), tz=UTC)
        return _candles(symbol, timeframe, last_close, max(limit, 300))

    async def aclose(self):
        pass


def _service(tmp_path, **kwargs) -> tuple[PredictionRepository, PredictionService]:
    repository = PredictionRepository(
        tmp_path / "signals.sqlite3", database_path=tmp_path / "predictions.sqlite3",
        retention_days=0)
    return repository, PredictionService(
        repository, binance=FakeBinance(**kwargs), coingecko_client=FakeCoingecko())


def test_scheduler_drives_generation_and_respects_its_interval(tmp_path):
    repository, service = _service(tmp_path)
    scheduler = SignalScheduler(repository, None, prediction_service=service,
                                prediction_interval_seconds=300)

    asyncio.run(scheduler._refresh_predictions(None, NOW))
    assert repository.count() == 3
    assert repository.count_horizons() == 9
    assert scheduler.last_predictions["updated"] == 3
    assert scheduler.last_horizons["updated"] == 3

    # A cycle inside the interval does not call the provider again.
    calls = len(service.binance.calls)
    asyncio.run(scheduler._refresh_predictions(None, NOW + timedelta(seconds=60)))
    assert len(service.binance.calls) == calls

    # A new closed hour produces exactly one new set per symbol, never a duplicate.
    asyncio.run(scheduler._refresh_predictions(None, NOW + timedelta(minutes=61)))
    assert repository.count_horizons() == 18
    assert len({(row.symbol, row.horizon, row.decision_time)
                for row in repository.query_horizons(limit=100)}) == 18


def test_all_horizons_are_persisted_once_and_survive_restart(tmp_path):
    repository, service = _service(tmp_path)
    first = asyncio.run(service.refresh_horizons(BENCHMARKS, now=NOW))
    assert first["updated"] == 3 and first["failed"] == 0
    rows = repository.query_horizons(limit=100)
    assert len(rows) == 9
    assert {row.horizon for row in rows} == {"1h", "4h", "24h"}
    assert {(row.symbol, row.horizon) for row in rows} == {
        (asset.symbol, horizon) for asset in BENCHMARKS for horizon in ("1h", "4h", "24h")}
    assert all(row.status == "pending" and row.matures_at > row.decision_time for row in rows)

    repeat = asyncio.run(service.refresh_horizons(BENCHMARKS, now=NOW + timedelta(minutes=5)))
    assert repeat["updated"] == 0 and repeat["skipped"] == 3
    assert repository.count_horizons() == 9

    # A new process on the same database resumes without duplicating rows.
    restarted_repository = PredictionRepository(
        tmp_path / "signals.sqlite3", database_path=tmp_path / "predictions.sqlite3",
        retention_days=0)
    restarted = PredictionService(restarted_repository, binance=FakeBinance(),
                                  coingecko_client=FakeCoingecko())
    resumed = asyncio.run(restarted.refresh_horizons(BENCHMARKS, now=NOW + timedelta(minutes=10)))
    assert resumed["skipped"] == 3
    assert restarted_repository.count_horizons() == 9


def test_maturation_uses_the_exact_candle_and_is_idempotent(tmp_path):
    repository, service = _service(tmp_path)
    asyncio.run(service.refresh_horizons(BENCHMARKS, now=NOW))

    early = asyncio.run(service.evaluate_horizons(now=NOW + timedelta(minutes=30)))
    assert early["evaluated"] == 0 and early["still_pending"] == 9
    assert repository.evaluated_horizons() == []

    one_hour = asyncio.run(service.evaluate_horizons(now=NOW + timedelta(hours=2)))
    assert one_hour["evaluated"] == 3
    assert {row.horizon for row in repository.evaluated_horizons()} == {"1h"}
    pending = {row.horizon for row in repository.pending_horizons()}
    assert pending == {"4h", "24h"}

    complete = asyncio.run(service.evaluate_horizons(now=NOW + timedelta(hours=25)))
    assert complete["evaluated"] == 6 and complete["still_pending"] == 0
    evaluated = repository.evaluated_horizons()
    assert len(evaluated) == 9

    snapshot = {row.prediction_id: row.model_dump_json() for row in evaluated}
    # Outcomes match the close of the candle that ends exactly at maturity.
    batch = asyncio.run(service.binance.fetch_klines(
        "BTC/USDT", "1h", limit=1000, now=NOW + timedelta(hours=25)))
    closes = {candle.close_time: float(candle.close) for candle in batch.candles}
    for row in evaluated:
        if row.symbol == "BTC/USDT":
            assert row.outcome_price == closes[row.matures_at]
            expected = round((row.outcome_price / row.price_at_prediction - 1.0) * 100.0, 6)
            assert row.outcome_return_pct == expected

    # Re-running evaluation neither changes nor re-scores matured rows.
    again = asyncio.run(service.evaluate_horizons(now=NOW + timedelta(hours=26)))
    assert again["evaluated"] == 0
    assert {row.prediction_id: row.model_dump_json()
            for row in repository.evaluated_horizons()} == snapshot


def test_stale_missing_and_invalid_provider_data_leave_history_intact(tmp_path):
    repository, service = _service(tmp_path)
    asyncio.run(service.refresh_horizons(BENCHMARKS, now=NOW))
    snapshot = {row.prediction_id: row.model_dump_json()
                for row in repository.query_horizons(limit=100)}

    stale_repository = PredictionRepository(
        tmp_path / "stale.sqlite3", database_path=tmp_path / "stale.predictions.sqlite3",
        retention_days=0)
    stale = PredictionService(stale_repository,
                              binance=FakeBinance(lag=timedelta(hours=6)),
                              coingecko_client=FakeCoingecko())
    stale_summary = asyncio.run(stale.refresh_horizons(BENCHMARKS, now=NOW))
    assert stale_summary["failed"] == 3 and stale_repository.count_horizons() == 0

    missing_repository = PredictionRepository(
        tmp_path / "missing.sqlite3", database_path=tmp_path / "missing.predictions.sqlite3",
        retention_days=0)
    missing = PredictionService(missing_repository, binance=FakeBinance(empty=True),
                                coingecko_client=FakeCoingecko())
    missing_summary = asyncio.run(missing.refresh_horizons(BENCHMARKS, now=NOW))
    assert missing_summary["failed"] == 3 and missing_repository.count_horizons() == 0

    invalid = asyncio.run(service.refresh_horizons(
        [PredictionAsset("BAD/USDT")], now=NOW))
    assert invalid["failed"] == 1
    assert {row.prediction_id: row.model_dump_json()
            for row in repository.query_horizons(limit=100)} == snapshot
    assert all(row.status == "pending" for row in repository.query_horizons(limit=100))


def test_standalone_scheduler_generates_and_evaluates_without_a_signal_scheduler(tmp_path):
    repository, service = _service(tmp_path)
    scheduler = PredictionScheduler(service, interval_seconds=300)

    first = asyncio.run(scheduler.run_once(now=NOW))
    assert first["updated"] == 3 and first["failed"] == 0
    assert repository.count_horizons() == 9
    assert scheduler.cycle_count == 1 and scheduler.last_success_at is not None

    repeat = asyncio.run(scheduler.run_once(now=NOW + timedelta(minutes=5)))
    assert repeat["skipped"] == 3 and repository.count_horizons() == 9

    # The same loop evaluates matured rows; no signal scheduler is involved.
    asyncio.run(scheduler.run_once(now=NOW + timedelta(hours=25)))
    assert len(repository.evaluated_horizons()) == 9
    assert scheduler.last_cycle["evaluation"]["evaluated"] >= 3


def test_scratch_databases_are_isolated(tmp_path):
    first_repository, first = _service(tmp_path / "one")
    second_repository, _ = _service(tmp_path / "two")
    asyncio.run(first.refresh_horizons(BENCHMARKS, now=NOW))
    assert first_repository.count_horizons() == 9
    assert second_repository.count_horizons() == 0
    assert first_repository.path != second_repository.path


def _evaluated_predictions():
    predictions = build_horizon_predictions(horizon_inputs())
    prepared = []
    for index, prediction in enumerate(predictions):
        score = 0.90 if index == 0 else 0.52
        prepared.append(prediction.model_copy(update={
            "prediction_id": f"p{index}",
            "structural_score": score,
            "status": "evaluated",
            "evaluated_at": prediction.matures_at,
            "outcome_direction": "BULLISH",
            "outcome_price": prediction.price_at_prediction,
            "outcome_return_pct": 0.0,
            "correct": prediction.direction == "BULLISH",
        }))
    return prepared


def test_metrics_report_correct_counts_conviction_and_high_confidence():
    report = aggregate_metrics(_evaluated_predictions())
    assert report["correct"] + report["incorrect"] == report["directional_predictions"]
    assert report["high_confidence"]["threshold"] == 0.30
    assert report["high_confidence"]["directional_predictions"] >= 1
    assert report["high_confidence"]["samples_meaningful"] is False
    labels = [bucket["label"] for bucket in report["by_conviction"]]
    assert labels == ["weak", "moderate", "strong", "very_strong"]
    strong = next(bucket for bucket in report["by_conviction"] if bucket["label"] == "very_strong")
    assert strong["evaluated"] >= 1
    assert strong["correct"] + strong["incorrect"] == strong["directional_predictions"]
    # Every bucket reports its own sample size, never a bare percentage.
    assert all("evaluated" in bucket for bucket in report["by_conviction"])


def test_performance_endpoint_exposes_new_statistics(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite3"))
    repository = PredictionRepository(
        tmp_path / "api.sqlite3", database_path=tmp_path / "predictions.sqlite3",
        retention_days=0)
    for prediction in _evaluated_predictions():
        repository.store_horizon(prediction.model_copy(update={"status": "pending"}))
        repository.record_horizon_outcome(prediction)
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        app.state.prediction_repository = repository
        response = client.get("/predictions/performance")
        assert response.status_code == 200
        overall = response.json()["overall"]
        prepared = _evaluated_predictions()
        assert overall["correct"] == sum(1 for item in prepared if item.correct)
        assert overall["incorrect"] >= 0
        assert overall["high_confidence"]["threshold"] == 0.30
        assert [bucket["label"] for bucket in overall["by_conviction"]] == [
            "weak", "moderate", "strong", "very_strong"]
