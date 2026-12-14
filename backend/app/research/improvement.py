"""Failure analysis for the adaptive strategy challenger.

Everything here is descriptive: it slices simulated trades by regime, engine,
direction, higher-timeframe trend and quality band so a defect can be attributed
to a specific mechanism instead of to "the strategy". No function in this module
changes a rule, fits a parameter or claims a probability.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import datetime
from statistics import fmean
from typing import Any, Iterable, Sequence

from app.research.calibration import wilson_interval
from app.research.policy import CLOSED_STATUSES, engine_name
from app.research.simulator import breakdown, metrics


MINIMUM_SAMPLES = 30


def _closed(trades: Iterable[Any]) -> list[Any]:
    return [trade for trade in trades if getattr(trade, "status", None) in CLOSED_STATUSES]


def _ranks(values: Sequence[float]) -> list[float]:
    order = sorted(range(len(values)), key=lambda index: values[index])
    ranks = [0.0] * len(values)
    position = 0
    while position < len(order):
        end = position
        while end + 1 < len(order) and values[order[end + 1]] == values[order[position]]:
            end += 1
        average = (position + end) / 2.0 + 1.0
        for offset in range(position, end + 1):
            ranks[order[offset]] = average
        position = end + 1
    return ranks


def spearman(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Rank correlation; ``None`` when a side has no variation."""
    if len(xs) != len(ys) or len(xs) < 3:
        return None
    x_ranks, y_ranks = _ranks(list(xs)), _ranks(list(ys))
    mean_x, mean_y = fmean(x_ranks), fmean(y_ranks)
    covariance = sum((x - mean_x) * (y - mean_y) for x, y in zip(x_ranks, y_ranks))
    variance_x = sum((x - mean_x) ** 2 for x in x_ranks)
    variance_y = sum((y - mean_y) ** 2 for y in y_ranks)
    if variance_x <= 0 or variance_y <= 0:
        return None
    return covariance / math.sqrt(variance_x * variance_y)


def quality_bands(trades: Iterable[Any], *, width: float = 0.10) -> list[dict[str, Any]]:
    """Outcome by structural-quality band: does a higher score predict more R?"""
    closed = _closed(trades)
    buckets: dict[float, list[Any]] = {}
    for trade in closed:
        quality = max(0.0, min(1.0, float(trade.quality)))
        low = round(math.floor(quality / width) * width, 2)
        buckets.setdefault(low, []).append(trade)
    rows = []
    for low in sorted(buckets):
        section = metrics(buckets[low])
        rows.append({"quality_low": low, "quality_high": round(low + width, 2),
                     **{key: section[key] for key in
                        ("trades", "win_rate", "profit_factor", "expectancy_r", "net_r")}})
    return rows


def quality_vs_outcome(trades: Iterable[Any]) -> dict[str, Any]:
    closed = _closed(trades)
    correlation = spearman([float(t.quality) for t in closed],
                           [float(t.net_r or 0.0) for t in closed])
    return {
        "samples": len(closed),
        "spearman_quality_vs_net_r": None if correlation is None else round(correlation, 4),
        "bands": quality_bands(closed),
        "interpretation": ("A positive rank correlation would mean the structural score "
                           "ranks winners above losers. It is still not a probability."),
    }


def regime_engine_matrix(trades: Iterable[Any], *,
                         minimum_samples: int = MINIMUM_SAMPLES) -> dict[str, Any]:
    closed = _closed(trades)
    regimes = sorted({str(trade.regime) for trade in closed})
    engines = sorted({engine_name(str(trade.engine)) for trade in closed})
    matrix: dict[str, Any] = {}
    for regime in regimes:
        row: dict[str, Any] = {}
        for engine in engines:
            subset = [trade for trade in closed
                      if str(trade.regime) == regime and engine_name(str(trade.engine)) == engine]
            if not subset:
                continue
            section = metrics(subset)
            wins = sum(1 for trade in subset if (trade.net_r or 0.0) > 0)
            low, high = wilson_interval(wins, len(subset))
            section["win_rate_wilson_low"] = round(low, 4)
            section["win_rate_wilson_high"] = round(high, 4)
            section["sufficient_evidence"] = len(subset) >= minimum_samples
            row[engine] = section
        matrix[regime] = row
    return {"minimum_samples": minimum_samples, "cells": matrix}


def worst_cells(trades: Iterable[Any], *, minimum_samples: int = MINIMUM_SAMPLES,
                limit: int = 12) -> list[dict[str, Any]]:
    closed = _closed(trades)
    grouped: dict[tuple[str, str], list[Any]] = {}
    for trade in closed:
        grouped.setdefault((engine_name(str(trade.engine)), str(trade.regime)), []).append(trade)
    rows = []
    for (engine, regime), subset in grouped.items():
        if len(subset) < minimum_samples:
            continue
        section = metrics(subset)
        rows.append({"engine": engine, "regime": regime,
                     "trades": section["trades"],
                     "expectancy_r": section["expectancy_r"],
                     "win_rate": section["win_rate"],
                     "profit_factor": section["profit_factor"],
                     "net_r": section["net_r"]})
    rows.sort(key=lambda row: (row["expectancy_r"] if row["expectancy_r"] is not None else 0.0))
    return rows[:limit]


def _exit_mix(closed: Sequence[Any]) -> dict[str, Any]:
    counts = Counter(str(trade.status) for trade in closed)
    return {"counts": dict(sorted(counts.items())),
            "target_share": (counts.get("target_reached", 0) / len(closed)) if closed else None,
            "timeout_share": (counts.get("timeout", 0) / len(closed)) if closed else None}


def _bars_held(closed: Sequence[Any]) -> dict[str, Any]:
    winners = [trade.bars_held or 0 for trade in closed if (trade.net_r or 0.0) > 0]
    losers = [trade.bars_held or 0 for trade in closed if (trade.net_r or 0.0) < 0]
    return {
        "mean_bars_held_winners": fmean(winners) if winners else None,
        "mean_bars_held_losers": fmean(losers) if losers else None,
        "max_bars_allowed_median": (sorted(trade.max_bars for trade in closed)[len(closed) // 2]
                                    if closed else None),
    }


def liquidity_sweep_diagnostics(trades: Iterable[Any]) -> dict[str, Any]:
    subset = [trade for trade in _closed(trades)
              if engine_name(str(trade.engine)) == "liquidity_sweep_reversal"]
    if not subset:
        return {"trades": 0,
                "note": "no closed liquidity_sweep_reversal trades in this sample"}
    return {
        "trades": len(subset),
        "overall": metrics(subset),
        "by_regime": breakdown(subset, "regime"),
        "by_direction": breakdown(subset, "direction"),
        "by_htf_trend": breakdown(subset, "htf_trend"),
        "exits": _exit_mix(subset),
        "holding": _bars_held(subset),
        "quality_vs_outcome": quality_vs_outcome(subset),
    }


def high_volatility_diagnostics(trades: Iterable[Any], *,
                                regime: str = "high_volatility") -> dict[str, Any]:
    closed = _closed(trades)
    subset = [trade for trade in closed if str(trade.regime) == regime]
    if not subset:
        return {"trades": 0, "note": f"no closed trades classified as {regime}"}
    return {
        "trades": len(subset),
        "share_of_all_trades": len(subset) / len(closed) if closed else None,
        "net_r": sum(trade.net_r or 0.0 for trade in subset),
        "overall": metrics(subset),
        "by_engine": breakdown(subset, "engine"),
        "by_direction": breakdown(subset, "direction"),
        "by_htf_trend": breakdown(subset, "htf_trend"),
        "exits": _exit_mix(subset),
        "holding": _bars_held(subset),
        "quality_vs_outcome": quality_vs_outcome(subset),
    }


def trend_following_diagnostics(trades: Iterable[Any]) -> dict[str, Any]:
    subset = [trade for trade in _closed(trades)
              if engine_name(str(trade.engine)) == "trend_following"]
    if not subset:
        return {"trades": 0, "note": "no closed trend_following trades in this sample"}
    return {
        "trades": len(subset),
        "overall": metrics(subset),
        "by_regime": breakdown(subset, "regime"),
        "by_direction": breakdown(subset, "direction"),
        "by_symbol": breakdown(subset, "symbol"),
        "exits": _exit_mix(subset),
        "holding": _bars_held(subset),
        "quality_vs_outcome": quality_vs_outcome(subset),
    }


def segment_drift(trades: Iterable[Any], *, start: datetime, end: datetime,
                  in_sample_fraction: float = 0.6,
                  validation_fraction: float = 0.8) -> dict[str, Any]:
    """Which engines and regimes degrade from train to validation to test?"""
    total = (end - start).total_seconds()
    closed = _closed(trades)
    if total <= 0:
        return {}
    first = start.timestamp() + total * in_sample_fraction
    second = start.timestamp() + total * validation_fraction

    def within(low: float, high: float) -> list[Any]:
        return [trade for trade in closed
                if low <= trade.entry_time.timestamp() < high]

    sections = {
        "train": within(-math.inf, first),
        "validation": within(first, second),
        "test": within(second, math.inf),
    }
    return {
        name: {
            "overall": metrics(rows),
            "by_engine": breakdown(rows, "engine"),
            "by_regime": breakdown(rows, "regime"),
        }
        for name, rows in sections.items()
    }


def failure_analysis(trades: Iterable[Any], *, start: datetime, end: datetime,
                     in_sample_fraction: float = 0.6,
                     validation_fraction: float = 0.8) -> dict[str, Any]:
    closed = _closed(trades)
    return {
        "trades": len(closed),
        "overall": metrics(closed),
        "quality_vs_outcome": quality_vs_outcome(closed),
        "regime_engine_matrix": regime_engine_matrix(closed),
        "worst_cells": worst_cells(closed),
        "high_volatility": high_volatility_diagnostics(closed),
        "liquidity_sweep_reversal": liquidity_sweep_diagnostics(closed),
        "trend_following": trend_following_diagnostics(closed),
        "segment_drift": segment_drift(closed, start=start, end=end,
                                       in_sample_fraction=in_sample_fraction,
                                       validation_fraction=validation_fraction),
    }
