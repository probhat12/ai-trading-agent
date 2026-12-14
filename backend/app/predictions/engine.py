"""Heuristic, evidence-labeled market prediction engine.

Predictions are directional classifications over completed candles. They are not
trading signals and carry no entry, stop, or target. The raw score is a bounded
multi-timeframe agreement heuristic; ``confidence`` is mapped through an
out-of-sample calibration table (see ``calibration.py``) when that table has
enough samples for the matching bucket. Without enough evidence the raw score is
shown and the method explicitly says it is uncalibrated.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Mapping

from app.indicators.technical import IndicatorSnapshot, analyze_candles
from app.models.market import CandleBatch
from app.predictions.calibration import CALIBRATION
from app.predictions.models import Direction, MarketPrediction, PredictionRange

# Raw agreement thresholds. The direction labels are deliberately symmetric so a
# falling market is described as readily as a rising one.
MIN_VOTES = 3
MIN_AGREEMENT_SAMPLES = 30


def trend_direction(ind: IndicatorSnapshot) -> Direction:
    if ind.ema20 > ind.ema50 > ind.ema200 and ind.latest_close > ind.ema200:
        return "UP"
    if ind.ema20 < ind.ema50 < ind.ema200 and ind.latest_close < ind.ema200:
        return "DOWN"
    return "SIDEWAYS"


def momentum_direction(ind: IndicatorSnapshot) -> Direction:
    if (ind.latest_close > ind.ema20 and ind.ema20 > ind.ema50
            and ind.rsi14 > 50 and ind.macd.histogram > 0):
        return "UP"
    if (ind.latest_close < ind.ema20 and ind.ema20 < ind.ema50
            and ind.rsi14 < 50 and ind.macd.histogram < 0):
        return "DOWN"
    return "SIDEWAYS"


def combine_direction(trend15: Direction, trend1h: Direction, trend4h: Direction,
                      mom15: Direction) -> tuple[Direction, int, int, int]:
    """Return (direction, bull_votes, bear_votes, neutral_votes)."""
    labels = (trend4h, trend1h, trend15, mom15)
    bullish = sum(1 for label in labels if label == "UP")
    bearish = sum(1 for label in labels if label == "DOWN")
    neutral = sum(1 for label in labels if label == "SIDEWAYS")
    if bullish >= MIN_VOTES and trend4h != "DOWN" and trend1h != "DOWN":
        return "UP", bullish, bearish, neutral
    if bearish >= MIN_VOTES and trend4h != "UP" and trend1h != "UP":
        return "DOWN", bullish, bearish, neutral
    return "SIDEWAYS", bullish, bearish, neutral


def raw_confidence(direction: Direction, bullish: int, bearish: int, neutral: int) -> float:
    if direction == "UP":
        score = 0.5 + 0.08 * bullish
    elif direction == "DOWN":
        score = 0.5 + 0.08 * bearish
    else:
        score = 0.4 + 0.05 * neutral
    return max(0.3, min(0.9, score))


def _bucket(entries: list[dict], direction: Direction, raw: float) -> dict | None:
    for entry in entries:
        if (entry.get("direction") == direction
                and float(entry.get("raw_min", 0.0)) <= raw < float(entry.get("raw_max", 1.0))):
            if int(entry.get("n", 0)) >= MIN_AGREEMENT_SAMPLES:
                return entry
    return None


def calibrate(timeframe: str, direction: Direction, raw: float) -> tuple[float, str, float | None]:
    """Map a raw heuristic score to out-of-sample accuracy when evidence exists.

    Returns ``(confidence, method, sample_size)``. Calibration never invents a
    number: without a bucket of at least 30 out-of-sample predictions the raw
    score is returned unchanged and labelled uncalibrated.
    """
    section = (CALIBRATION or {}).get(timeframe) or {}
    buckets = section.get("buckets") or []
    entry = _bucket(buckets, direction, raw)
    if entry is None:
        return raw, ("bounded multi-timeframe agreement score; not yet calibrated "
                     "(no out-of-sample bucket with >=30 samples)"), None
    accuracy = float(entry["accuracy"])
    generated = CALIBRATION.get("generated_at", "unknown date")
    return (max(0.0, min(1.0, accuracy)),
            f"calibrated on {section.get('samples', 0)} chronological out-of-sample "
            f"{timeframe} predictions generated {generated}; bucket accuracy for "
            f"{direction} at raw score {raw:.2f}",
            int(entry.get("n", 0)))


def momentum_strength(ind15: IndicatorSnapshot, ind1h: IndicatorSnapshot) -> float:
    score = 0.0
    score += min(30.0, abs(ind15.rsi14 - 50.0) * 1.2)
    score += min(25.0, abs(ind15.macd.histogram) / max(ind15.atr14, 1e-9) * 5.0)
    separation = abs(ind1h.ema20 - ind1h.ema50) / max(ind1h.atr14, 1e-9)
    score += min(25.0, separation * 5.0)
    if ind15.volume is not None and ind15.volume.reliable:
        score += min(20.0, max(0.0, (ind15.volume.relative_volume - 1.0) * 20.0))
    return max(0.0, min(100.0, score))


def reversal_risk(trend15: Direction, trend1h: Direction, trend4h: Direction,
                  ind15: IndicatorSnapshot, ind1h: IndicatorSnapshot) -> float:
    risk = 0.15
    if trend4h != trend1h:
        risk += 0.2
    if trend15 != trend1h and trend15 != "SIDEWAYS":
        risk += 0.2
    if ind15.rsi14 >= 70 or ind15.rsi14 <= 30:
        risk += 0.2
    if ind15.macd.histogram == 0:
        risk += 0.05
    price = ind15.latest_close
    sr = ind1h.support_resistance
    if sr.nearest_resistance is not None:
        if (sr.nearest_resistance - price) / max(price, 1e-9) < 0.01:
            risk += 0.15
    if sr.nearest_support is not None:
        if (price - sr.nearest_support) / max(price, 1e-9) < 0.01:
            risk += 0.15
    return max(0.0, min(1.0, risk))


def build_prediction(
    *,
    symbol: str,
    fifteen_minute: CandleBatch,
    hourly: CandleBatch,
    four_hour: CandleBatch,
    now: datetime | None = None,
    price: float | None = None,
    change_24h_percent: float | None = None,
    coingecko_price: float | None = None,
    asset_name: str | None = None,
    rank: int | None = None,
) -> MarketPrediction:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    sources: dict[str, str] = {}
    as_of: dict[str, str] = {}
    for label, batch in (("15m", fifteen_minute), ("1h", hourly), ("4h", four_hour)):
        if batch.candles:
            latest = batch.candles[-1]
            sources[label] = latest.source
            as_of[label] = latest.close_time.isoformat()
    candle_close = fifteen_minute.candles[-1].close_time if fifteen_minute.candles else None

    def base() -> dict:
        return {
            "symbol": symbol, "market_type": "crypto", "asset_name": asset_name,
            "rank": rank, "generated_at": current,
            "expires_at": (candle_close + timedelta(minutes=15)) if candle_close else current + timedelta(minutes=15),
            "candle_close": candle_close, "data_sources": sources, "data_as_of": as_of,
            "price": price, "change_24h_percent": change_24h_percent,
        }

    try:
        ind15 = analyze_candles(fifteen_minute, minimum_bars=200)
        ind1h = analyze_candles(hourly, minimum_bars=200)
        ind4h = analyze_candles(four_hour, minimum_bars=200)
    except ValueError:
        return MarketPrediction(
            **base(), direction="SIDEWAYS", confidence=0.3,
            confidence_method="insufficient completed candle history for EMA200 warmup",
            prediction_15m="SIDEWAYS", prediction_1h="SIDEWAYS", trend_4h="SIDEWAYS",
            momentum_strength=0.0, reversal_risk=0.5, expected_range=None,
            support=None, resistance=None,
            bullish_scenario="Insufficient history; no directional call is made.",
            bearish_scenario="Insufficient history; no directional call is made.",
            reasons=("insufficient completed candle history",),
        )

    trend15 = trend_direction(ind15)
    trend1h = trend_direction(ind1h)
    trend4h = trend_direction(ind4h)
    mom15 = momentum_direction(ind15)
    direction, bullish, bearish, neutral = combine_direction(trend15, trend1h, trend4h, mom15)
    raw = raw_confidence(direction, bullish, bearish, neutral)
    confidence, confidence_method, _ = calibrate("overall", direction, raw)

    reversal = reversal_risk(mom15, trend1h, trend4h, ind15, ind1h)
    momentum = momentum_strength(ind15, ind1h)

    sr = ind1h.support_resistance
    expected_range = None
    if math.isfinite(ind15.atr14) and ind15.atr14 > 0:
        expected_range = PredictionRange(
            low=float(ind15.latest_close - ind15.atr14),
            high=float(ind15.latest_close + ind15.atr14),
            basis="15m ATR14 x1.0 around last close (descriptive volatility, not a target)",
        )

    cross_check = None
    if coingecko_price is not None and price is not None and price > 0:
        discrepancy = abs(coingecko_price - price) / price
        cross_check = {
            "provider": "coingecko",
            "price": coingecko_price,
            "discrepancy_percent": round(discrepancy * 100, 4),
            "consistent": discrepancy <= 0.01,
        }

    prediction_15m = mom15 if mom15 != "SIDEWAYS" else trend15
    if direction == "UP":
        bullish_scenario = ("Continuation if 15m holds above EMA20 and volume confirms; "
                            "4h trend supports further upside.")
        bearish_scenario = ("Reversal risk rises if 15m closes below EMA20 or RSI diverges; "
                            "watch support.")
    elif direction == "DOWN":
        bullish_scenario = ("Counter-trend bounce possible if 15m reclaims EMA20; "
                            "resistance caps upside.")
        bearish_scenario = ("Continuation if 15m holds below EMA20 and volume confirms; "
                            "4h trend supports downside.")
    else:
        bullish_scenario = ("Upside requires 1h/4h alignment and a 15m close above EMA20 "
                            "with momentum.")
        bearish_scenario = ("Downside requires 1h/4h alignment and a 15m close below EMA20 "
                            "with momentum.")

    reasons = (
        f"4h trend: {trend4h}; 1h trend: {trend1h}; 15m trend: {trend15}; "
        f"15m momentum: {mom15}.",
        f"Bullish votes {bullish}/4, bearish votes {bearish}/4.",
        f"RSI14 {ind15.rsi14:.1f}, MACD histogram {ind15.macd.histogram:.6g}, "
        f"ATR14 {ind15.atr_percent:.3%} of price.",
    )

    return MarketPrediction(
        **base(), direction=direction, confidence=round(confidence, 4),
        confidence_method=confidence_method, raw_confidence=round(raw, 4),
        prediction_15m=prediction_15m, prediction_1h=trend1h, trend_4h=trend4h,
        momentum_strength=round(momentum, 2), reversal_risk=round(reversal, 4),
        expected_range=expected_range, support=sr.nearest_support,
        resistance=sr.nearest_resistance, bullish_scenario=bullish_scenario,
        bearish_scenario=bearish_scenario, cross_check=cross_check, reasons=reasons,
    )
