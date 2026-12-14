"""Independent accuracy audit of the directional prediction layer.

This module evaluates UP/DOWN/SIDEWAYS labels only. It never produces a
LONG/SHORT signal, an entry, a stop or a target, and it is deliberately separate
from the trading engines in ``app.research.engines``.

Reused directly from production tooling: ``app.predictions.backtest``. The raw
score is a bounded agreement heuristic; every number returned here is an
empirical accuracy, not a probability claim.
"""

from __future__ import annotations

from statistics import fmean
from typing import Any

from app.models.market import CandleBatch
from app.predictions.backtest import (build_series, evaluate_overall,
                                      evaluate_timeframe, summarize)

LABELS = ("UP", "DOWN", "SIDEWAYS")


def _balanced_accuracy(records: list[dict[str, Any]]) -> float | None:
    recalls = []
    for label in LABELS:
        support = sum(1 for item in records if item["realized"] == label)
        if support == 0:
            continue
        hits = sum(1 for item in records
                   if item["realized"] == label and item["direction"] == label)
        recalls.append(hits / support)
    return fmean(recalls) if recalls else None


def _confusion(records: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    return {
        predicted: {realized: sum(1 for item in records
                                  if item["direction"] == predicted
                                  and item["realized"] == realized)
                    for realized in LABELS}
        for predicted in LABELS
    }


def _augment(summary: dict[str, Any], records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return summary
    balanced = _balanced_accuracy(records)
    brier = fmean((float(item["raw"]) - (1.0 if item["correct"] else 0.0)) ** 2
                  for item in records)
    mean_raw = fmean(float(item["raw"]) for item in records)
    accuracy = summary.get("accuracy")
    return {
        **summary,
        "balanced_accuracy": None if balanced is None else round(balanced, 4),
        "mean_raw_confidence": round(mean_raw, 4),
        "calibration_gap": (None if accuracy is None
                            else round(mean_raw - float(accuracy), 4)),
        "brier_raw_score": round(brier, 6),
        "confusion": _confusion(records),
        "note": ("Accuracy only. The raw score is an agreement heuristic, not a "
                 "probability; a large calibration gap means it is miscalibrated."),
    }


def audit_symbol(fifteen: CandleBatch, hourly: CandleBatch, four_hour: CandleBatch, *,
                 symbol: str) -> dict[str, Any]:
    """Per-timeframe and multi-timeframe accuracy for one symbol."""
    series = {
        "15m": build_series(fifteen),
        "1h": build_series(hourly),
        "4h": build_series(four_hour),
    }
    output: dict[str, Any] = {"symbol": symbol}
    for timeframe in ("15m", "1h", "4h"):
        records = evaluate_timeframe(series[timeframe], timeframe)
        output[timeframe] = _augment(summarize(records, timeframe=timeframe), records)
    records = evaluate_overall(series["15m"], series["1h"], series["4h"])
    output["overall"] = _augment(summarize(records, timeframe="overall"), records)
    return output


def pool_symbols(audits: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate per-symbol accuracy by weighting each symbol's counts.

    Accuracy is recomputed from correct/sample counts so a symbol with more
    samples cannot be silently averaged as if it had equal weight.
    """
    pooled: dict[str, Any] = {}
    for timeframe in ("15m", "1h", "4h", "overall"):
        rows = [audit[timeframe] for audit in audits
                if isinstance(audit.get(timeframe), dict) and audit[timeframe].get("samples")]
        if not rows:
            continue
        samples = sum(int(row["samples"]) for row in rows)
        correct = sum(round(float(row["accuracy"]) * int(row["samples"])) for row in rows)
        pooled[timeframe] = {
            "timeframe": timeframe,
            "samples": samples,
            "accuracy": round(correct / samples, 4) if samples else None,
            "majority_baseline": round(
                fmean(float(row["baseline_majority"]) for row in rows), 4),
            "balanced_accuracy": round(
                fmean(float(row["balanced_accuracy"]) for row in rows
                      if row.get("balanced_accuracy") is not None), 4)
            if any(row.get("balanced_accuracy") is not None for row in rows) else None,
            "mean_raw_confidence": round(
                fmean(float(row["mean_raw_confidence"]) for row in rows), 4),
            "brier_raw_score": round(
                fmean(float(row["brier_raw_score"]) for row in rows), 6),
            "calibration_gap": round(
                fmean(float(row["mean_raw_confidence"]) - float(row["accuracy"])
                      for row in rows), 4),
            "symbols": [audit["symbol"] for audit in audits
                        if audit.get(timeframe, {}).get("samples")],
        }
    return pooled
