from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles
from app.predictions import engine
from app.predictions.backtest import (
    build_calibration, build_series, evaluate_timeframe, summarize,
)
from app.predictions.engine import build_prediction, combine_direction, raw_confidence
from app.predictions.repository import PredictionRepository
from app.predictions.service import BENCHMARKS, PredictionService

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_batch(symbol: str, timeframe: str, count: int, *, step_minutes: int,
               drift: float = 0.001, start: datetime = BASE) -> CandleBatch:
    candles = []
    price = 100.0
    # Align to the UTC interval boundary: the strategy rejects misaligned candles.
    epoch = start.timestamp()
    start = datetime.fromtimestamp(epoch - (epoch % (step_minutes * 60)), tz=timezone.utc)
    for index in range(count):
        opened = start + timedelta(minutes=step_minutes * index)
        close = price * (1 + drift)
        candles.append(OHLCVCandle(
            symbol=symbol, market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=opened, close_time=opened + timedelta(minutes=step_minutes),
            received_at=opened + timedelta(minutes=step_minutes),
            source="binance_spot", open=Decimal(str(price)), high=Decimal(str(max(price, close) * 1.001)),
            low=Decimal(str(min(price, close) * 0.999)), close=Decimal(str(close)),
            volume=Decimal("10"), is_closed=True,
        ))
        price = close
    return normalize_candles(candles)


def prediction_inputs(drift: float = 0.002):
    return {
        "symbol": "BTC/USDT",
        "fifteen_minute": make_batch("BTC/USDT", "15m", 250, step_minutes=15, drift=drift),
        "hourly": make_batch("BTC/USDT", "1h", 250, step_minutes=60, drift=drift),
        "four_hour": make_batch("BTC/USDT", "4h", 250, step_minutes=240, drift=drift),
    }


def test_prediction_is_analysis_and_preserves_honest_confidence_fields():
    prediction = build_prediction(
        **prediction_inputs(), now=BASE + timedelta(days=30), price=123.4,
        change_24h_percent=1.5, coingecko_price=123.0, asset_name="Bitcoin", rank=1)
    assert prediction.direction in {"UP", "DOWN", "SIDEWAYS"}
    assert prediction.trend_4h == "UP"
    assert 0 <= prediction.confidence <= 1
    assert prediction.raw_confidence is not None
    assert prediction.candle_close == prediction_inputs()["fifteen_minute"].candles[-1].close_time
    assert prediction.expires_at == prediction.candle_close + timedelta(minutes=15)
    assert prediction.cross_check["consistent"] is True
    assert prediction.asset_name == "Bitcoin"
    # No trade plan fields exist on a prediction at all.
    assert not hasattr(prediction, "entry_low")
    assert not hasattr(prediction, "stop_loss")


def test_prediction_with_insufficient_history_is_explicitly_sideways():
    prediction = build_prediction(
        symbol="BTC/USDT",
        fifteen_minute=make_batch("BTC/USDT", "15m", 20, step_minutes=15),
        hourly=make_batch("BTC/USDT", "1h", 20, step_minutes=60),
        four_hour=make_batch("BTC/USDT", "4h", 20, step_minutes=240),
        now=BASE + timedelta(days=2),
    )
    assert prediction.direction == "SIDEWAYS"
    assert "Insufficient" in prediction.bullish_scenario
    assert "insufficient" in prediction.confidence_method


def test_direction_and_raw_confidence_are_symmetric():
    assert combine_direction("UP", "UP", "UP", "UP")[0] == "UP"
    assert combine_direction("DOWN", "DOWN", "DOWN", "DOWN")[0] == "DOWN"
    assert combine_direction("UP", "DOWN", "SIDEWAYS", "UP")[0] == "SIDEWAYS"
    assert raw_confidence("UP", 3, 0, 1) == pytest.approx(0.74)
    assert raw_confidence("SIDEWAYS", 1, 1, 2) == pytest.approx(0.5)


def test_calibration_requires_enough_out_of_sample_samples(monkeypatch):
    monkeypatch.setattr(engine, "CALIBRATION", {"overall": {"samples": 40, "buckets": [
        {"direction": "UP", "raw_min": 0.7, "raw_max": 0.75, "n": 10, "accuracy": 0.9},
    ]}})
    confidence, method, samples = engine.calibrate("overall", "UP", 0.72)
    assert confidence == pytest.approx(0.72)
    assert samples is None and "not yet calibrated" in method

    monkeypatch.setattr(engine, "CALIBRATION", {
        "generated_at": "2026-12-06",
        "overall": {"samples": 400, "buckets": [
            {"direction": "UP", "raw_min": 0.7, "raw_max": 0.75, "n": 120, "accuracy": 0.41},
        ]},
    })
    confidence, method, samples = engine.calibrate("overall", "UP", 0.72)
    assert confidence == pytest.approx(0.41)
    assert samples == 120 and "calibrated" in method


def test_repository_stores_one_prediction_per_completed_candle(tmp_path):
    prediction = build_prediction(**prediction_inputs(), now=BASE + timedelta(days=30))
    repository = PredictionRepository(tmp_path / "signals.sqlite3",
                                      database_path=tmp_path / "predictions.sqlite3",
                                      retention_days=0)
    first = prediction.model_copy(update={"prediction_id": "one"})
    duplicate = prediction.model_copy(update={"prediction_id": "two"})
    assert repository.store(first) is True
    assert repository.store(duplicate) is False
    assert repository.count() == 1
    assert repository.candle_close_for_symbol("BTC/USDT") == prediction.candle_close

    later = build_prediction(**prediction_inputs(), now=BASE + timedelta(days=31))
    new_batch = make_batch("BTC/USDT", "15m", 250, step_minutes=15,
                           drift=0.004, start=BASE + timedelta(minutes=15))
    later = later.model_copy(update={
        "prediction_id": "three",
        "candle_close": new_batch.candles[-1].close_time,
        "generated_at": BASE + timedelta(days=31),
    })
    assert repository.store(later) is True
    latest = repository.latest_per_symbol()
    assert len(latest) == 1 and latest[0].prediction_id == "three"
    assert len(repository.history("BTC/USDT")) == 2


def test_backtest_uses_next_candle_as_outcome_only():
    batch = make_batch("BTC/USDT", "15m", 260, step_minutes=15, drift=0.003)
    series = build_series(batch)
    records = evaluate_timeframe(series, "15m")
    assert records
    assert all(item["direction"] in {"UP", "DOWN", "SIDEWAYS"} for item in records)
    summary = summarize(records, timeframe="15m")
    assert summary["samples"] == len(records)
    assert 0 <= summary["accuracy"] <= 1
    calibration = build_calibration({"15m": records}, symbols=["BTC/USDT"],
                                     generated_at="2026-12-06")
    assert calibration["15m"]["samples"] == len(records)
    assert calibration["15m"]["buckets"]


class FakeBinance:
    def __init__(self):
        self.calls = []

    async def fetch_klines(self, symbol, timeframe, **kwargs):
        self.calls.append((symbol, timeframe))
        minutes = {"15m": 15, "1h": 60, "4h": 240}[timeframe]
        return make_batch(symbol, timeframe, 220, step_minutes=minutes,
                          start=datetime.now(timezone.utc) - timedelta(minutes=minutes * 220))

    async def aclose(self):
        pass


class FakeQuotes:
    async def get_quote(self, symbol, **kwargs):
        quote = type("Q", (), {})()
        quote.price = 123.0
        quote.change_pct = 2.5
        return quote


class FakeCoinGecko:
    async def get_json(self, *args, **kwargs):
        return {"bitcoin": {"usd": 123.1}, "ethereum": {"usd": 45.0}}


def test_service_dedupes_by_completed_15m_candle(tmp_path):
    repository = PredictionRepository(tmp_path / "signals.sqlite3",
                                      database_path=tmp_path / "predictions.sqlite3")
    binance = FakeBinance()
    service = PredictionService(repository, binance=binance,
                                quote_service=FakeQuotes(),
                                coingecko_client=FakeCoinGecko())
    first = asyncio.run(service.refresh(BENCHMARKS))
    assert first["updated"] == 3 and first["failed"] == 0
    assert repository.count() == 3
    second = asyncio.run(service.refresh(BENCHMARKS))
    assert second["updated"] == 0 and second["skipped"] == 3
    assert repository.count() == 3
    stored = repository.latest_for_symbol("BTC/USDT")
    assert stored.cross_check["provider"] == "coingecko"
    assert stored.change_24h_percent == 2.5


def test_service_isolates_one_asset_failure(tmp_path):
    repository = PredictionRepository(tmp_path / "signals.sqlite3",
                                      database_path=tmp_path / "predictions.sqlite3")

    class SometimesBrokenBinance(FakeBinance):
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            if symbol == "ETH/USDT" and timeframe == "4h":
                raise RuntimeError("provider down")
            return await super().fetch_klines(symbol, timeframe, **kwargs)

    service = PredictionService(repository, binance=SometimesBrokenBinance(),
                                quote_service=None, coingecko_client=FakeCoinGecko())
    summary = asyncio.run(service.refresh(BENCHMARKS))
    assert summary["updated"] == 2
    assert summary["failed"] == 1
    assert summary["failed_symbols"] == ["ETH/USDT"]
    assert repository.latest_for_symbol("BTC/USDT") is not None
    assert repository.latest_for_symbol("ETH/USDT") is None
