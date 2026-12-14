"""Multi-factor market regime classifier.

The classifier combines market structure (confirmed swing highs/lows), trend
strength (ADX + EMA stack), volatility (ATR percentile and Bollinger width),
momentum (RSI + MACD), and volume. A single indicator never decides the regime.

It is deterministic and causal for a given bar index. It produces an explanatory
assessment, not a probability and not a trade.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.research.features import BarView, SeriesFeatures


class MarketRegime(StrEnum):
    STRONG_BULL = "strong_bull"
    STRONG_BEAR = "strong_bear"
    RANGING = "ranging"
    HIGH_VOLATILITY = "high_volatility"
    LOW_VOLATILITY = "low_volatility"
    REVERSAL_RISK = "reversal_risk"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class RegimeAssessment:
    regime: MarketRegime
    confidence: float
    trend: str
    momentum: str
    volatility: str
    reasons: tuple[str, ...]


def _ema_stack(view: BarView) -> str:
    ema20, ema50, ema200 = view.ema20, view.ema50, view.ema200
    if ema20 is None or ema50 is None or ema200 is None:
        return "unknown"
    if ema20 > ema50 > ema200 and view.close > ema200:
        return "bullish"
    if ema20 < ema50 < ema200 and view.close < ema200:
        return "bearish"
    return "mixed"


def _bb_width_percentile(features: SeriesFeatures, index: int, lookback: int = 80) -> float | None:
    values: list[float] = []
    for position in range(max(0, index - lookback + 1), index + 1):
        upper, lower, middle = (features.bb_upper[position], features.bb_lower[position],
                                features.bb_middle[position])
        if upper is None or lower is None or middle in (None, 0):
            continue
        values.append((upper - lower) / middle)
    if len(values) < 20:
        return None
    current = values[-1]
    return sum(1 for value in values if value <= current) / len(values)


def classify_regime(features: SeriesFeatures, index: int, *,
                    htf: SeriesFeatures | None = None,
                    htf_index: int | None = None) -> RegimeAssessment:
    """Classify the regime at a completed base candle.

    ``htf``/``htf_index`` are optional; when supplied, conflicting higher
    timeframe structure reduces trend confidence and can force ``UNCERTAIN``.
    """
    if index < 1 or index >= len(features):
        raise ValueError("index out of range")
    if not features.ready(index):
        return RegimeAssessment(MarketRegime.UNCERTAIN, 0.0, "unknown", "unknown",
                                "unknown", ("EMA/RSI/MACD/ATR/ADX warmup is incomplete.",))

    view = features.at(index)
    atr = view.atr14 or 0.0
    price = view.close
    if atr <= 0 or price <= 0:
        return RegimeAssessment(MarketRegime.UNCERTAIN, 0.0, "unknown", "unknown",
                                "unknown", ("ATR or price is non-positive.",))

    ema_trend = _ema_stack(view)
    structure = features.structure(index)
    adx = view.adx14 or 0.0
    plus_di, minus_di = features.plus_di[index] or 0.0, features.minus_di[index] or 0.0
    directional = "up" if plus_di > minus_di else ("down" if minus_di > plus_di else "flat")

    atr_pct = features.atr_percentile(index)
    bb_pct = _bb_width_percentile(features, index)
    high_vol = (atr_pct is not None and atr_pct >= 0.85) or (bb_pct is not None and bb_pct >= 0.85)
    low_vol = (atr_pct is not None and atr_pct <= 0.20) and (bb_pct is not None and bb_pct <= 0.25)

    rsi = view.rsi14 or 50.0
    histogram = view.macd_hist or 0.0
    histogram_previous = features.macd_hist[index - 1] if index >= 1 else None
    momentum = "bullish" if histogram > 0 else ("bearish" if histogram < 0 else "flat")
    momentum_accelerating = (
        histogram_previous is not None
        and abs(histogram) > abs(histogram_previous)
        and histogram * histogram_previous >= 0
    )
    volume = view.relative_volume

    reasons: list[str] = [
        f"EMA stack {ema_trend}; structure {structure}; ADX {adx:.1f} "
        f"(+DI {plus_di:.1f}/-DI {minus_di:.1f}); ATR percentile "
        f"{'n/a' if atr_pct is None else f'{atr_pct:.2f}'}.",
    ]

    regime = MarketRegime.UNCERTAIN
    confidence = 0.0

    # Reversal risk: trend stretched while momentum decelerates and price is at
    # a momentum extreme. This is a warning state, not a reversal prediction.
    stretched = (rsi >= 72 or rsi <= 28) and adx >= 22
    if stretched and not momentum_accelerating:
        regime = MarketRegime.REVERSAL_RISK
        confidence = 0.55
        reasons.append("RSI is at an extreme while momentum is no longer "
                       "accelerating; conditions are stretched.")

    htf_trend = "unknown"
    if htf is not None and htf_index is not None and 0 <= htf_index < len(htf):
        if htf.ready(htf_index):
            htf_trend = _ema_stack(htf.at(htf_index))
    conflict = (htf_trend in ("bullish", "bearish") and ema_trend in ("bullish", "bearish")
                and htf_trend != ema_trend)

    if regime == MarketRegime.UNCERTAIN and high_vol:
        regime = MarketRegime.HIGH_VOLATILITY
        confidence = 0.6 if adx >= 20 else 0.45
        reasons.append("ATR/Bollinger width is in the top volatility decile.")
    elif regime == MarketRegime.UNCERTAIN and low_vol and adx < 20:
        regime = MarketRegime.LOW_VOLATILITY
        confidence = 0.6
        reasons.append("ATR and Bollinger width are in the bottom volatility quintile.")
    elif regime == MarketRegime.UNCERTAIN and adx >= 25 and ema_trend in ("bullish", "bearish"):
        aligned_structure = ((ema_trend == "bullish" and structure == "bullish")
                             or (ema_trend == "bearish" and structure == "bearish"))
        aligned_di = ((ema_trend == "bullish" and directional == "up")
                      or (ema_trend == "bearish" and directional == "down"))
        if aligned_structure and aligned_di and not conflict:
            regime = (MarketRegime.STRONG_BULL if ema_trend == "bullish"
                      else MarketRegime.STRONG_BEAR)
            confidence = min(0.9, 0.45 + adx / 100)
            reasons.append(f"Trend, structure, directional movement and ADX agree "
                           f"({ema_trend}).")
        elif conflict or structure == "mixed":
            regime = MarketRegime.UNCERTAIN
            confidence = 0.2
            reasons.append("Trend indicators align but structure or higher "
                           "timeframe disagrees.")
    elif regime == MarketRegime.UNCERTAIN:
        # Range behaviour requires a weak trend plus price inside a defined band.
        low, high = features.range_bounds(index, lookback=40)
        width = high - low
        if adx < 22 and width > 0 and 0.5 * atr < width < 12 * atr:
            regime = MarketRegime.RANGING
            confidence = 0.5 + (0.2 if adx < 18 else 0.0)
            reasons.append(f"ADX {adx:.1f} is weak and the last 40 bars form a "
                           f"{width / atr:.1f} ATR range.")
        else:
            regime = MarketRegime.UNCERTAIN
            confidence = 0.2
            reasons.append("No regime has enough independent confirmation.")

    if volume is not None and volume >= 1.5:
        reasons.append(f"Relative volume is elevated at {volume:.2f}x.")
    elif volume is not None and volume <= 0.5:
        reasons.append(f"Relative volume is thin at {volume:.2f}x; conviction is low.")

    return RegimeAssessment(
        regime=regime,
        confidence=round(max(0.0, min(1.0, confidence)), 4),
        trend=ema_trend,
        momentum=momentum,
        volatility=("high" if high_vol else ("low" if low_vol else "normal")),
        reasons=tuple(reasons),
    )
