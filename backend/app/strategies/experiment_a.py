"""Experiment A: require stronger 1h EMA50/EMA200 separation."""
from __future__ import annotations

from dataclasses import replace
from math import isfinite
from typing import Any, Mapping, Sequence

from app.models.market import CandleBatch
from app.strategies.context import ExternalContext
from app.strategies.engine import AnalysisResult, DecisionDirection, StrategyConfig, analyze_market


EXPERIMENT_A_ID = "experiment.a.trend_quality"
EXPERIMENT_A_VERSION = "1.0.0"
EXPERIMENT_A_KEY = f"{EXPERIMENT_A_ID}@{EXPERIMENT_A_VERSION}"
EXPERIMENT_A_PARAMETERS = {
    "filter": "completed_1h_ema50_ema200_separation_over_atr14",
    "ema_fast": 50,
    "ema_slow": 200,
    "atr_period": 14,
    "minimum_normalized_separation": 0.25,
}


def experiment_a_analyzer(*, hourly: CandleBatch, fifteen_minute: CandleBatch,
                          five_minute: CandleBatch | None, config: StrategyConfig,
                          parameters: Mapping[str, Any], now,
                          indicator_cache: dict | None,
                          external_context: Sequence[ExternalContext]) -> AnalysisResult:
    """Apply only the extra 1h trend-quality eligibility check over Stage 3."""
    result = analyze_market(hourly=hourly, fifteen_minute=fifteen_minute,
                            five_minute=five_minute, config=config, now=now,
                            indicator_cache=indicator_cache)
    if result.direction == DecisionDirection.WAIT:
        return replace(result, strategy_name=EXPERIMENT_A_KEY)

    hourly_indicators = result.indicators.get("1h")
    try:
        ema50 = float(hourly_indicators.ema50)
        ema200 = float(hourly_indicators.ema200)
        atr14 = float(hourly_indicators.atr14)
        threshold = float(parameters["minimum_normalized_separation"])
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return _wait_for_invalid_indicator(result)

    if not all(isfinite(value) for value in (ema50, ema200, atr14, threshold)) or atr14 <= 0 or threshold < 0:
        return _wait_for_invalid_indicator(result)

    separation = (ema50 - ema200) / atr14
    eligible = (separation >= threshold if result.direction == DecisionDirection.LONG
                else separation <= -threshold)
    if not eligible:
        return replace(
            result,
            direction=DecisionDirection.WAIT,
            strategy_name=EXPERIMENT_A_KEY,
            reasons=result.reasons + (
                f"1h EMA50/EMA200 separation is {separation:.4f} ATR14; "
                f"the directional minimum is {threshold:.2f} ATR14.",
            ),
            invalidation_conditions=result.invalidation_conditions + (
                "The Experiment A 1h trend-quality filter rejected this setup.",
            ),
            plan=None,
        )
    return replace(result, strategy_name=EXPERIMENT_A_KEY)


def _wait_for_invalid_indicator(result: AnalysisResult) -> AnalysisResult:
    return replace(
        result,
        direction=DecisionDirection.WAIT,
        strategy_name=EXPERIMENT_A_KEY,
        reasons=result.reasons + (
            "Experiment A requires finite 1h EMA50, EMA200, and positive ATR14 values.",
        ),
        invalidation_conditions=result.invalidation_conditions + (
            "The Experiment A trend-quality inputs were missing or invalid.",
        ),
        plan=None,
    )
