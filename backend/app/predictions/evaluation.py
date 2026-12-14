"""Persistent evaluation of recorded multi-horizon predictions.

Rules that protect the evaluation from lookahead and premature scoring:

- A prediction is **never** evaluated before ``matures_at``.
- The outcome uses the close of the completed candle whose ``close_time`` is
  exactly ``matures_at``. A missing candle keeps the prediction pending; after a
  grace period it is marked ``unavailable`` rather than scored on a substitute
  candle.
- ``UNCERTAIN`` calls are counted and their frequency is reported, but they are
  excluded from directional accuracy and per-class precision/recall because they
  are an explicit refusal, not a directional class.
- Calibration is only reported when a prediction carries a real probability
  estimate. ``structural_score`` is never treated as one.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models.market import OHLCVCandle
from app.predictions.horizon import realized_direction
from app.predictions.models import HorizonPrediction

UTC = timezone.utc
LABELS = ("BULLISH", "BEARISH", "SIDEWAYS", "UNCERTAIN")
MIN_CLASS_SAMPLES = 20
MISSING_DATA_GRACE = timedelta(hours=24)
# Conviction is 2 * abs(structural_score - 0.5). These buckets report how a call
# performed by distance from a neutral score; they are not probability tiers.
CONVICTION_BUCKETS = ((0.00, 0.15), (0.15, 0.30), (0.30, 0.50), (0.50, 1.0))
CONVICTION_LABELS = {(0.00, 0.15): "weak", (0.15, 0.30): "moderate",
                     (0.30, 0.50): "strong", (0.50, 1.0): "very_strong"}
HIGH_CONVICTION_THRESHOLD = 0.30


def evaluate_prediction(prediction: HorizonPrediction, candles: list[OHLCVCandle], *,
                        now: datetime) -> dict:
    """Return an outcome decision without mutating the prediction.

    Result keys: ``status`` (``pending``/``evaluated``/``unavailable``),
    ``reason`` and, when evaluated, the outcome fields.
    """
    current = now.astimezone(UTC)
    maturity = prediction.matures_at.astimezone(UTC)
    if current < maturity:
        return {"status": "pending", "reason": "not_matured"}
    if maturity <= prediction.decision_time:
        return {"status": "unavailable", "reason": "invalid_horizon"}

    matching = next(
        (candle for candle in candles
         if candle.is_closed and candle.close_time.astimezone(UTC) == maturity),
        None,
    )
    if matching is None:
        if current >= maturity + MISSING_DATA_GRACE:
            return {"status": "unavailable", "reason": "missing_future_candle"}
        return {"status": "pending", "reason": "awaiting_future_candle"}

    exit_price = float(matching.close)
    if prediction.price_at_prediction <= 0 or exit_price <= 0:
        return {"status": "unavailable", "reason": "invalid_price"}
    outcome = realized_direction(
        prediction.price_at_prediction, exit_price,
        atr_percent=prediction.features.get("atr_percent"),
        horizon=prediction.horizon,
    )
    correct = (None if prediction.direction == "UNCERTAIN"
               else prediction.direction == outcome)
    return {
        "status": "evaluated",
        "reason": "matured",
        "outcome_direction": outcome,
        "outcome_price": exit_price,
        "outcome_return_pct": round((exit_price / prediction.price_at_prediction - 1.0) * 100.0, 6),
        "correct": correct,
    }


def apply_outcome(prediction: HorizonPrediction, outcome: dict,
                  *, now: datetime) -> HorizonPrediction:
    if outcome["status"] == "pending":
        return prediction
    return prediction.model_copy(update={
        "status": outcome["status"],
        "evaluated_at": now.astimezone(UTC),
        "outcome_direction": outcome.get("outcome_direction"),
        "outcome_return_pct": outcome.get("outcome_return_pct"),
        "outcome_price": outcome.get("outcome_price"),
        "correct": outcome.get("correct"),
    })


def _confusion(evaluated: list[HorizonPrediction]) -> dict:
    matrix = {predicted: {realized: 0 for realized in LABELS} for predicted in LABELS}
    for item in evaluated:
        if item.outcome_direction in LABELS:
            matrix[item.direction][item.outcome_direction] += 1
    return matrix


def _per_class(evaluated: list[HorizonPrediction]) -> dict:
    result: dict[str, dict] = {}
    for label in LABELS:
        predicted = [item for item in evaluated if item.direction == label]
        realized = [item for item in evaluated if item.outcome_direction == label]
        hits = sum(1 for item in predicted if item.outcome_direction == label)
        if label == "UNCERTAIN":
            result[label] = {
                "predicted": len(predicted), "realized": len(realized), "hits": hits,
                "precision": None, "recall": None,
                "note": "UNCERTAIN is a refusal, so it has no directional truth to score.",
            }
            continue
        result[label] = {
            "predicted": len(predicted),
            "realized": len(realized),
            "hits": hits,
            "precision": (round(hits / len(predicted), 4)
                          if len(predicted) >= MIN_CLASS_SAMPLES else None),
            "recall": (round(hits / len(realized), 4)
                       if len(realized) >= MIN_CLASS_SAMPLES else None),
            "precision_meaningful": len(predicted) >= MIN_CLASS_SAMPLES,
            "recall_meaningful": len(realized) >= MIN_CLASS_SAMPLES,
            "minimum_samples": MIN_CLASS_SAMPLES,
        }
    return result


def _calibration(evaluated: list[HorizonPrediction]) -> dict:
    pairs = [(float(item.calibrated_probability), item.correct)
             for item in evaluated
             if item.calibrated_probability is not None and item.correct is not None]
    if not pairs:
        return {
            "available": False,
            "reason": ("No calibrated probability estimates exist. Structural scores "
                       "are not probabilities and are not evaluated as such."),
        }
    brier = sum((probability - (1.0 if correct else 0.0)) ** 2
                for probability, correct in pairs) / len(pairs)
    buckets: dict[float, dict] = {}
    for probability, correct in pairs:
        start = round(int(probability * 10) / 10, 1)
        entry = buckets.setdefault(start, {"low": start, "high": round(start + 0.1, 1),
                                           "n": 0, "correct": 0,
                                           "mean_probability": 0.0})
        entry["n"] += 1
        entry["correct"] += 1 if correct else 0
        entry["mean_probability"] += probability
    for entry in buckets.values():
        entry["mean_probability"] = round(entry["mean_probability"] / entry["n"], 4)
        entry["accuracy"] = round(entry["correct"] / entry["n"], 4)
    return {
        "available": True,
        "brier_score": round(brier, 6),
        "samples": len(pairs),
        "buckets": sorted(buckets.values(), key=lambda item: item["low"]),
    }


def _core(evaluated: list[HorizonPrediction]) -> dict:
    directional = [item for item in evaluated if item.direction != "UNCERTAIN"]
    correct = sum(1 for item in directional if item.correct is True)
    return {
        "evaluated": len(evaluated),
        "directional_predictions": len(directional),
        "correct": correct,
        "incorrect": len(directional) - correct,
        "uncertain_predictions": len(evaluated) - len(directional),
        "uncertain_frequency": (round((len(evaluated) - len(directional)) / len(evaluated), 4)
                                if evaluated else None),
        "directional_accuracy": (round(correct / len(directional), 4)
                                 if directional else None),
        "accuracy_including_uncertain": (round(correct / len(evaluated), 4)
                                         if evaluated else None),
        "confusion_matrix": _confusion(evaluated),
        "per_class": _per_class(evaluated),
    }


def conviction_of(prediction: HorizonPrediction) -> float:
    """Distance of the structural score from 0.5, in [0, 1].

    This is a conviction bucket, never a probability. It only says how far the
    bounded score sits from a neutral call.
    """
    return 2.0 * abs(float(prediction.structural_score) - 0.5)


def _conviction_bucket(evaluated: list[HorizonPrediction], low: float,
                       high: float) -> dict:
    items = [item for item in evaluated if low <= conviction_of(item) < high]
    core = _core(items)
    return {
        "label": CONVICTION_LABELS[(low, high)],
        "low": low,
        "high": high,
        "evaluated": core["evaluated"],
        "directional_predictions": core["directional_predictions"],
        "correct": core["correct"],
        "incorrect": core["incorrect"],
        "directional_accuracy": core["directional_accuracy"],
        "uncertain_frequency": core["uncertain_frequency"],
    }


def _high_confidence(evaluated: list[HorizonPrediction]) -> dict:
    items = [item for item in evaluated if conviction_of(item) >= HIGH_CONVICTION_THRESHOLD]
    core = _core(items)
    return {
        "threshold": HIGH_CONVICTION_THRESHOLD,
        "evaluated": core["evaluated"],
        "directional_predictions": core["directional_predictions"],
        "correct": core["correct"],
        "incorrect": core["incorrect"],
        "directional_accuracy": core["directional_accuracy"],
        "uncertain_frequency": core["uncertain_frequency"],
        "samples_meaningful": core["directional_predictions"] >= MIN_CLASS_SAMPLES,
        "minimum_samples": MIN_CLASS_SAMPLES,
        "note": ("High confidence means structural conviction (distance from a neutral "
                 "0.5 score) at or above the threshold. It is not a calibrated "
                 "probability and small samples are not evidence of edge."),
    }


def _group(evaluated: list[HorizonPrediction], attribute: str) -> dict:
    values = sorted({str(getattr(item, attribute)) for item in evaluated})
    return {value: _core([item for item in evaluated
                          if str(getattr(item, attribute)) == value])
            for value in values}


def aggregate_metrics(predictions: list[HorizonPrediction]) -> dict:
    """Full performance report for a stored prediction set."""
    evaluated = [item for item in predictions if item.status == "evaluated"]
    pending = sum(1 for item in predictions if item.status == "pending")
    unavailable = sum(1 for item in predictions if item.status == "unavailable")
    result = {
        "total_predictions": len(predictions),
        "pending": pending,
        "unavailable": unavailable,
        "coverage": (round(len(evaluated) / len(predictions), 4) if predictions else None),
        **_core(evaluated),
        "by_horizon": _group(evaluated, "horizon"),
        "by_symbol": _group(evaluated, "symbol"),
        "by_regime": _group(evaluated, "regime"),
        "by_conviction": [_conviction_bucket(evaluated, low, high)
                          for low, high in CONVICTION_BUCKETS],
        "high_confidence": _high_confidence(evaluated),
        "calibration": _calibration(evaluated),
        "minimum_class_samples": MIN_CLASS_SAMPLES,
        "note": ("Directional analysis only. UNCERTAIN is excluded from directional "
                 "accuracy; structural scores are not probabilities."),
    }
    return result


__all__ = [
    "CONVICTION_BUCKETS", "HIGH_CONVICTION_THRESHOLD", "LABELS",
    "MIN_CLASS_SAMPLES", "MISSING_DATA_GRACE", "aggregate_metrics",
    "apply_outcome", "conviction_of", "evaluate_prediction",
]
