"""Market context: regime, volatility, momentum exhaustion and news presence.

Each label is a heuristic description of completed candle data. None of it is a
forecast, and news headlines are reported without sentiment scoring because the
stored feed provides titles, not calibrated sentiment.
"""
from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from typing import Sequence

from app.indicators.technical import atr
from app.models.market import OHLCVCandle


@dataclass(frozen=True)
class MarketContext:
    regime: str  # trending_up | trending_down | ranging | accumulation | distribution
    efficiency_ratio: float
    volatility_regime: str  # low | normal | high
    atr_percent: float
    momentum_exhaustion: str | None  # overbought | oversold | None
    news_headlines: tuple[str, ...]
    news_status: str
    summary: str


def efficiency_ratio(candles: Sequence[OHLCVCandle], lookback: int = 20) -> float:
    """Kaufman efficiency: net move divided by the path travelled, 0..1."""
    if lookback < 2:
        raise ValueError("lookback must be at least 2")
    window = candles[-(lookback + 1):]
    if len(window) < 3:
        return 0.0
    closes = [float(candle.close) for candle in window]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
    if path <= 0:
        return 0.0
    return abs(closes[-1] - closes[0]) / path


def volatility_regime(candles: Sequence[OHLCVCandle], *, atr_value: float, window: int = 100) -> tuple[str, float]:
    values = [value for value in atr(candles, 14)[-window:] if value is not None]
    close = float(candles[-1].close)
    current = atr_value / close if close else 0.0
    if len(values) < 20:
        return "normal", current
    baseline = fmean(values) / close if close else 0.0
    if baseline <= 0:
        return "normal", current
    ratio = current / baseline
    if ratio <= 0.75:
        return "low", current
    if ratio >= 1.35:
        return "high", current
    return "normal", current


def _position_in_range(candles: Sequence[OHLCVCandle], lookback: int = 30) -> float:
    window = candles[-lookback:]
    high = max(float(candle.high) for candle in window)
    low = min(float(candle.low) for candle in window)
    if high <= low:
        return 0.5
    return (float(candles[-1].close) - low) / (high - low)


def analyze_context(
    candles: Sequence[OHLCVCandle],
    *,
    atr_value: float,
    rsi14: float,
    structure_bias: str,
    macd_histogram: float,
    macd_histogram_previous: float | None = None,
    volume_available: bool,
    relative_volume: float | None = None,
    news_headlines: Sequence[str] = (),
) -> MarketContext:
    ratio = efficiency_ratio(candles)
    trend_direction = structure_bias if structure_bias in ("bullish", "bearish") else None
    if ratio >= 0.35 and trend_direction is not None:
        regime = "trending_up" if trend_direction == "bullish" else "trending_down"
    elif ratio < 0.2:
        position = _position_in_range(candles)
        if position <= 0.4:
            regime = "accumulation"
        elif position >= 0.65 and (relative_volume is not None and relative_volume >= 1.0):
            regime = "distribution"
        else:
            regime = "ranging"
    else:
        regime = "trending_up" if trend_direction == "bullish" else ("trending_down" if trend_direction == "bearish" else "ranging")

    volatility, atr_percent = volatility_regime(candles, atr_value=atr_value)

    exhaustion: str | None = None
    momentum_fading = (macd_histogram_previous is not None
                       and abs(macd_histogram) < abs(macd_histogram_previous))
    if rsi14 >= 75 and momentum_fading:
        exhaustion = "overbought"
    elif rsi14 <= 25 and momentum_fading:
        exhaustion = "oversold"

    headlines = tuple(headline.strip() for headline in news_headlines if headline.strip())
    news_status = (f"{len(headlines)} fresh headline(s) available; titles are reported without sentiment scoring"
                   if headlines else "no fresh news context is available for this instrument")

    parts = [f"regime {regime}", f"efficiency ratio {ratio:.2f}", f"volatility {volatility}",
             f"ATR {atr_percent:.4%} of price"]
    if exhaustion:
        parts.append(f"momentum exhaustion: {exhaustion}")
    if volume_available and relative_volume is not None:
        parts.append(f"relative volume {relative_volume:.2f}x")
    return MarketContext(regime=regime, efficiency_ratio=ratio, volatility_regime=volatility,
                         atr_percent=atr_percent, momentum_exhaustion=exhaustion,
                         news_headlines=headlines, news_status=news_status, summary="; ".join(parts))
