"""Volume intelligence for providers that publish traded quantity.

Relative volume, buying/selling pressure, breakout confirmation and divergence
are only produced when every sample carries a real traded volume. Forex candles
from the configured provider have no central volume, so this module reports the
data as unavailable instead of inventing it.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from typing import Sequence

from app.analysis.structure import StructureEvent, Swing
from app.indicators.technical import volume_analysis
from app.models.market import OHLCVCandle

UNAVAILABLE_REASON = "traded volume is not published by this provider, so pressure and divergence are not measured"


@dataclass(frozen=True)
class VolumeIntelligence:
    available: bool
    reason: str
    relative_volume: float | None
    pressure: str | None  # "buying" | "selling" | "balanced"
    pressure_score: float | None
    breakout_volume: str | None  # "confirmed" | "weak" | None
    divergence: str | None  # "bearish" | "bullish" | None
    summary: str


def _clv(candle: OHLCVCandle) -> float:
    high, low, close = float(candle.high), float(candle.low), float(candle.close)
    span = high - low
    if span <= 0:
        return 0.0
    return ((close - low) - (high - close)) / span


def analyze_volume(
    candles: Sequence[OHLCVCandle],
    *,
    swings: Sequence[Swing] = (),
    break_event: StructureEvent | None = None,
    lookback: int = 20,
) -> VolumeIntelligence:
    if lookback < 2:
        raise ValueError("lookback must be at least 2")
    if len(candles) < lookback + 1:
        return VolumeIntelligence(False, "not enough completed candles for a volume window", None, None, None, None, None,
                                  "volume window is too short to measure")
    sample = candles[-(lookback + 1):]
    if any(candle.volume is None for candle in sample):
        return VolumeIntelligence(False, UNAVAILABLE_REASON, None, None, None, None, None,
                                  "volume is unavailable for this provider; no pressure or divergence is claimed")
    baseline = volume_analysis(candles, lookback=lookback)
    if baseline is None or not baseline.reliable:
        return VolumeIntelligence(False, UNAVAILABLE_REASON, None, None, None, None, None,
                                  "volume is not exchange-reported for this provider; no pressure or divergence is claimed")

    volumes = [float(candle.volume) for candle in sample]  # type: ignore[arg-type]
    weights = sum(volumes)
    score = 0.0 if weights <= 0 else sum(volume * _clv(candle) for volume, candle in zip(volumes, sample)) / weights
    pressure = "buying" if score >= 0.2 else ("selling" if score <= -0.2 else "balanced")

    breakout: str | None = None
    if break_event is not None:
        break_index = len(candles) - 1 - break_event.bars_ago
        if 0 <= break_index < len(candles) and candles[break_index].volume is not None:
            break_volume = float(candles[break_index].volume)  # type: ignore[arg-type]
            average = baseline.average_volume
            breakout = "confirmed" if average > 0 and break_volume >= 1.2 * average else "weak"

    divergence: str | None = None
    highs = [swing for swing in swings if swing.kind == "high"][-2:]
    lows = [swing for swing in swings if swing.kind == "low"][-2:]
    if len(highs) == 2:
        first, second = highs
        first_volume = candles[first.index].volume
        second_volume = candles[second.index].volume
        if (first_volume is not None and second_volume is not None
                and float(second.price) > float(first.price) and float(second_volume) < float(first_volume)):
            divergence = "bearish"
    if divergence is None and len(lows) == 2:
        first, second = lows
        first_volume = candles[first.index].volume
        second_volume = candles[second.index].volume
        if (first_volume is not None and second_volume is not None
                and float(second.price) < float(first.price) and float(second_volume) < float(first_volume)):
            divergence = "bullish"

    parts = [f"relative volume {baseline.relative_volume:.2f}x the prior {lookback}-candle average",
             f"pressure {pressure} (score {score:.2f})"]
    if breakout:
        parts.append(f"breakout volume {breakout}")
    if divergence:
        parts.append(f"{divergence} volume divergence")
    return VolumeIntelligence(True, "", baseline.relative_volume, pressure, score, breakout, divergence,
                              "; ".join(parts))


def volume_confidence(volume: VolumeIntelligence) -> float:
    """Mean volume level of the recent window, used only when data exists."""
    return volume.relative_volume if volume.available and volume.relative_volume is not None else 0.0


__all__ = ["VolumeIntelligence", "analyze_volume", "volume_confidence", "fmean"]
