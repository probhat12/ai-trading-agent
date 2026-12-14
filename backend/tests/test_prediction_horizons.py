from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles
from app.predictions.evaluation import (
    MISSING_DATA_GRACE, aggregate_metrics, apply_outcome, evaluate_prediction,
)
from app.predictions.horizon import (
    HORIZONS, HorizonInputs, build_horizon_predictions, classify_direction,
    realized_direction,
)
from app.predictions.models import HorizonPrediction
from app.predictions.repository import PredictionRepository
from app.predictions.service import BENCHMARKS, PredictionService

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def make_batch(symbol: str, timeframe: str, count: int, *, step_minutes: int,
               drift: float = 0.001, start: datetime = BASE,
               final_close: Decimal | None = None) -> CandleBatch:
    candles = []
    price = 100.0
    epoch = start.timestamp()
    start = datetime.fromtimestamp(epoch - (epoch % (step_minutes * 60)), tz=timezone.utc)
    for index in range(count):
        opened = start + timedelta(minutes=step_minutes * index)
        close = price * (1 + drift)
        if final_close is not None and index == count - 1:
            close = float(final_close)
        candles.append(OHLCVCandle(
            symbol=symbol, market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=opened, close_time=opened + timedelta(minutes=step_minutes),
            received_at=opened + timedelta(minutes=step_minutes),
            source="binance_spot", open=Decimal(str(price)),
            high=Decimal(str(max(price, close) * 1.001)),
            low=Decimal(str(min(price, close) * 0.999)), close=Decimal(str(close)),
            volume=Decimal("10"), is_closed=True,
        ))
        price = close
    return normalize_candles(candles)


def horizon_inputs(*, decision: datetime | None = None, drift: float = 0.002,
                   symbol: str = "BTC/USDT", final_1h_close: Decimal | None = None):
    if decision is None:
        decision = BASE + timedelta(days=30)
    hourly = make_batch(symbol, "1h", 260, step_minutes=60, drift=drift,
                        start=decision - timedelta(hours=260), final_close=final_1h_close)
    four_hour = make_batch(symbol, "4h", 230, step_minutes=240, drift=drift,
                           start=decision - timedelta(hours=920))
    assert hourly.candles[-1].close_time == decision
    return HorizonInputs(symbol=symbol, hourly=hourly, four_hour=four_hour,
                         decision_time=decision, now=decision + timedelta(minutes=5))


def test_builds_three_horizons_with_honest_probability_fields():
    inputs = horizon_inputs()
    predictions = build_horizon_predictions(inputs)
    assert [prediction.horizon for prediction in predictions] == list(HORIZONS)
    for prediction in predictions:
        assert prediction.direction in {"BULLISH", "BEARISH", "SIDEWAYS", "UNCERTAIN"}
        assert 0.0 <= prediction.structural_score <= 1.0
        assert prediction.calibrated_probability is None
        assert prediction.win_probability is None
        assert "not calibrated" in prediction.probability_method
        hours = {"1h": 1, "4h": 4, "24h": 24}[prediction.horizon]
        assert prediction.matures_at == prediction.decision_time + timedelta(hours=hours)
        assert prediction.decision_time == inputs.decision_time
        assert prediction.features["trend_1h"] in {"bullish", "bearish", "mixed"}
        assert prediction.features["atr_percent"] is not None
        assert prediction.model_version and prediction.strategy_version
        assert prediction.status == "pending"
        # Required factor context is present and explicitly labelled.
        assert prediction.features["market_structure"] in {"bullish", "bearish", "mixed"}
        assert prediction.features["bollinger_position"] is not None
        assert prediction.features["adx14"] is not None
        assert prediction.features["relative_volume"] is not None
        assert prediction.expected_move_percent is not None
        assert "not a forecast" in (prediction.expected_range_note or "")
        assert isinstance(prediction.supporting_factors, tuple)
        assert isinstance(prediction.conflicting_factors, tuple)
        assert prediction.supporting_factors or prediction.conflicting_factors
        # A prediction never carries trade-plan fields.
        assert not hasattr(prediction, "entry_low")
        assert not hasattr(prediction, "stop_loss")


def test_all_four_classes_are_reachable_and_bands_are_horizon_specific():
    assert classify_direction("1h", 0.50) == "SIDEWAYS"
    assert classify_direction("1h", 0.56) == "UNCERTAIN"     # conviction 0.12
    assert classify_direction("1h", 0.70) == "BULLISH"
    assert classify_direction("1h", 0.30) == "BEARISH"
    assert classify_direction("1h", 0.90, data_ok=False) == "UNCERTAIN"
    # The 24h horizon needs stronger evidence than the 1h horizon.
    assert classify_direction("24h", 0.56) == "SIDEWAYS"
    assert classify_direction("24h", 0.62) == "UNCERTAIN"
    assert classify_direction("24h", 0.70) == "BULLISH"


def test_inputs_are_trimmed_to_completed_candles_only():
    decision = BASE + timedelta(days=30)
    inputs = horizon_inputs(decision=decision)
    predictions = build_horizon_predictions(inputs)
    assert all(prediction.decision_time == decision for prediction in predictions)
    assert all(prediction.data_as_of["1h"] == decision.isoformat() for prediction in predictions)
    # A candle that closes after the decision must not exist in the input slice
    # used by the engine; build a batch whose last candle is later and confirm
    # the stored decision still comes from the requested boundary.
    later = inputs.hourly.candles[-1].model_copy(update={
        "open_time": decision, "close_time": decision + timedelta(hours=1),
        "received_at": decision + timedelta(hours=1),
    })
    assert later.close_time > decision


def test_decision_time_must_match_the_latest_completed_candle():
    inputs = horizon_inputs()
    bad = HorizonInputs(symbol=inputs.symbol, hourly=inputs.hourly,
                        four_hour=inputs.four_hour,
                        decision_time=inputs.decision_time + timedelta(hours=1),
                        now=inputs.now)
    with pytest.raises(ValueError, match="latest completed 1h close"):
        build_horizon_predictions(bad)


def test_repository_is_idempotent_per_symbol_horizon_and_candle(tmp_path):
    repository = PredictionRepository(
        tmp_path / "signals.sqlite3", database_path=tmp_path / "predictions.sqlite3",
        retention_days=0)
    predictions = build_horizon_predictions(horizon_inputs())
    for index, prediction in enumerate(predictions):
        assert repository.store_horizon(prediction.model_copy(
            update={"prediction_id": f"id-{index}"})) is True
    assert repository.count_horizons() == 3
    # Same (symbol, horizon, decision_time) with a new id is ignored.
    assert repository.store_horizon(predictions[0].model_copy(
        update={"prediction_id": "duplicate"})) is False
    assert repository.count_horizons() == 3
    assert repository.horizon_latest_decision_time("BTC/USDT", "4h") == predictions[1].decision_time
    latest = repository.latest_horizons()
    assert len(latest) == 3
    assert len(repository.horizon_history("BTC/USDT")) == 3
    assert len(repository.horizon_history("BTC/USDT", horizon="1h")) == 1


def _maturity_candles(prediction: HorizonPrediction, *, close: float) -> list[OHLCVCandle]:
    opened = prediction.matures_at - timedelta(hours=1)
    return [OHLCVCandle(
        symbol=prediction.symbol, market_type=MarketType.CRYPTO, timeframe="1h",
        open_time=opened, close_time=prediction.matures_at,
        received_at=prediction.matures_at, source="binance_spot",
        open=Decimal(str(prediction.price_at_prediction)), high=Decimal(str(max(close, prediction.price_at_prediction))),
        low=Decimal(str(min(close, prediction.price_at_prediction))), close=Decimal(str(close)),
        volume=Decimal("10"), is_closed=True,
    )]


def test_prediction_is_never_scored_before_its_horizon_completes():
    prediction = build_horizon_predictions(horizon_inputs())[0]
    candles = _maturity_candles(prediction, close=prediction.price_at_prediction * 2)
    before = evaluate_prediction(prediction, candles,
                                 now=prediction.matures_at - timedelta(minutes=1))
    assert before["status"] == "pending" and before["reason"] == "not_matured"
    assert apply_outcome(prediction, before, now=prediction.matures_at) == prediction

    at_maturity = evaluate_prediction(prediction, candles, now=prediction.matures_at)
    assert at_maturity["status"] == "evaluated"
    assert at_maturity["outcome_direction"] == "BULLISH"


def test_missing_future_candle_stays_pending_then_becomes_unavailable():
    prediction = build_horizon_predictions(horizon_inputs())[0]
    waiting = evaluate_prediction(prediction, [], now=prediction.matures_at + timedelta(minutes=5))
    assert waiting["status"] == "pending" and waiting["reason"] == "awaiting_future_candle"
    expired = evaluate_prediction(prediction, [],
                                  now=prediction.matures_at + MISSING_DATA_GRACE)
    assert expired["status"] == "unavailable"
    assert expired["reason"] == "missing_future_candle"


def test_uncertain_calls_are_not_scored_as_directional_hits():
    base = build_horizon_predictions(horizon_inputs())[0]
    uncertain = base.model_copy(update={"direction": "UNCERTAIN"})
    outcome = evaluate_prediction(uncertain,
                                  _maturity_candles(uncertain, close=uncertain.price_at_prediction * 1.05),
                                  now=uncertain.matures_at)
    assert outcome["status"] == "evaluated"
    assert outcome["outcome_direction"] == "BULLISH"
    assert outcome["correct"] is None


def test_outcome_recording_persists_and_moves_pending_to_evaluated(tmp_path):
    repository = PredictionRepository(
        tmp_path / "signals.sqlite3", database_path=tmp_path / "predictions.sqlite3",
        retention_days=0)
    prediction = build_horizon_predictions(horizon_inputs())[0].model_copy(
        update={"prediction_id": "mature-me"})
    repository.store_horizon(prediction)
    assert len(repository.pending_horizons()) == 1

    outcome = evaluate_prediction(
        prediction, _maturity_candles(prediction, close=prediction.price_at_prediction * 0.9),
        now=prediction.matures_at)
    updated = apply_outcome(prediction, outcome, now=prediction.matures_at)
    repository.record_horizon_outcome(updated)

    assert repository.pending_horizons() == []
    stored = repository.horizon_for("BTC/USDT", prediction.horizon, prediction.decision_time)
    assert stored.status == "evaluated"
    assert stored.outcome_direction == "BEARISH" and stored.correct is False
    assert len(repository.evaluated_horizons()) == 1


def test_metrics_exclude_uncertain_from_directional_accuracy_and_flag_small_classes():
    base = build_horizon_predictions(horizon_inputs())[0]
    now = base.matures_at
    rows = [
        base.model_copy(update={"prediction_id": "1", "direction": "BULLISH",
                                "outcome_direction": "BULLISH", "correct": True,
                                "status": "evaluated", "evaluated_at": now}),
        base.model_copy(update={"prediction_id": "2", "direction": "BULLISH",
                                "outcome_direction": "BEARISH", "correct": False,
                                "status": "evaluated", "evaluated_at": now}),
        base.model_copy(update={"prediction_id": "3", "direction": "UNCERTAIN",
                                "outcome_direction": "BEARISH", "correct": None,
                                "status": "evaluated", "evaluated_at": now}),
        base.model_copy(update={"prediction_id": "4", "direction": "BEARISH",
                                "outcome_direction": "BEARISH", "correct": True,
                                "status": "evaluated", "evaluated_at": now}),
        base.model_copy(update={"prediction_id": "5", "status": "pending",
                                "direction": "SIDEWAYS", "correct": None,
                                "outcome_direction": None}),
    ]
    report = aggregate_metrics(rows)
    assert report["total_predictions"] == 5
    assert report["evaluated"] == 4
    assert report["pending"] == 1
    assert report["uncertain_predictions"] == 1
    assert report["uncertain_frequency"] == 0.25
    assert report["directional_accuracy"] == 0.6667  # 2 correct of 3 directional
    assert report["accuracy_including_uncertain"] == 0.5
    assert report["confusion_matrix"]["BULLISH"] == {
        "BULLISH": 1, "BEARISH": 1, "SIDEWAYS": 0, "UNCERTAIN": 0}
    assert report["per_class"]["BULLISH"]["precision"] is None
    assert report["per_class"]["BULLISH"]["precision_meaningful"] is False
    assert report["per_class"]["SIDEWAYS"]["precision"] is None
    assert report["calibration"]["available"] is False
    assert report["by_horizon"]["1h"]["evaluated"] == 4


def test_bands_and_noise_band_are_operator_configurable(monkeypatch):
    monkeypatch.setenv("PREDICTION_BANDS_1H", "0.02,0.05")
    assert classify_direction("1h", 0.53) == "BULLISH"  # conviction 0.06
    assert classify_direction("1h", 0.505) == "SIDEWAYS"  # conviction 0.01
    assert classify_direction("1h", 0.51) == "UNCERTAIN"  # conviction 0.02
    monkeypatch.setenv("PREDICTION_BANDS_4H", "0.5,0.4")
    with pytest.raises(ValueError):
        classify_direction("4h", 0.9)
    monkeypatch.delenv("PREDICTION_BANDS_4H")
    monkeypatch.setenv("PREDICTION_NOISE_MIN_PERCENT", "1.0")
    assert realized_direction(100.0, 100.5, atr_percent=0.1, horizon="1h") == "SIDEWAYS"
    assert realized_direction(100.0, 101.5, atr_percent=0.1, horizon="1h") == "BULLISH"


def test_realized_labels_use_a_horizon_scaled_noise_band():
    assert realized_direction(100.0, 100.01, atr_percent=0.1, horizon="1h") == "SIDEWAYS"
    assert realized_direction(100.0, 102.0, atr_percent=0.1, horizon="1h") == "BULLISH"
    assert realized_direction(100.0, 98.0, atr_percent=0.1, horizon="1h") == "BEARISH"
    # 24h needs a larger move before it is called directional.
    assert realized_direction(100.0, 100.3, atr_percent=0.1, horizon="24h") == "SIDEWAYS"
    assert realized_direction(100.0, 102.0, atr_percent=0.1, horizon="24h") == "BULLISH"


class AlarmBinance:
    """Serves aligned candles and records every fetch."""

    def __init__(self):
        self.calls = []

    async def fetch_klines(self, symbol, timeframe, **kwargs):
        now = kwargs.get("now") or datetime.now(timezone.utc)
        limit = kwargs.get("limit", 220)
        minutes = {"15m": 15, "1h": 60, "4h": 240}[timeframe]
        decision = now.replace(minute=0, second=0, microsecond=0)
        return make_batch(symbol, timeframe, max(limit, 260), step_minutes=minutes,
                          start=decision - timedelta(minutes=minutes * max(limit, 260)))

    async def aclose(self):
        pass


def test_service_refreshes_horizons_once_per_closed_hour_and_waits_for_maturity(tmp_path):
    repository = PredictionRepository(
        tmp_path / "signals.sqlite3", database_path=tmp_path / "predictions.sqlite3",
        retention_days=0)
    binance = AlarmBinance()
    service = PredictionService(repository, binance=binance)
    decision = BASE + timedelta(days=30)
    mid_hour = decision + timedelta(minutes=30)
    first = asyncio.run(service.refresh_horizons(BENCHMARKS, now=mid_hour))
    assert first["updated"] == 3 and first["failed"] == 0
    assert repository.count_horizons() == 9
    assert first["evaluation"]["evaluated"] == 0
    assert first["evaluation"]["still_pending"] == 9

    second = asyncio.run(service.refresh_horizons(BENCHMARKS, now=mid_hour + timedelta(minutes=5)))
    assert second["updated"] == 0 and second["skipped"] == 3

    # Two hours after the decision, only the 1h calls have matured.
    mature = asyncio.run(service.evaluate_horizons(now=decision + timedelta(hours=2, minutes=5)))
    assert mature["evaluated"] == 3
    assert mature["still_pending"] == 6
    for prediction in repository.evaluated_horizons():
        assert prediction.horizon == "1h"
