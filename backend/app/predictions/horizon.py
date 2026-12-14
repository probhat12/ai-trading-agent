"""Multi-horizon structural directional analysis.

Predictions are produced only from **completed** 1h candles whose ``close_time``
is at or before the decision timestamp. Future candles are never consulted when
building a prediction. A separate evaluation module compares the stored call
with the close of the candle that ends exactly at ``matures_at``.

The output has four classes: ``BULLISH``, ``BEARISH``, ``SIDEWAYS`` and
``UNCERTAIN``. ``UNCERTAIN`` is an explicit refusal to call a direction (mixed
or weak evidence), not a hidden third direction. ``structural_score`` is a
bounded conviction score, never a calibrated probability of winning.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.models.market import CandleBatch, OHLCVCandle
from app.predictions.models import Horizon, HorizonDirection, HorizonPrediction
from app.research.features import BarView, build_features
from app.research.regime import classify_regime

UTC = timezone.utc
HORIZONS: tuple[Horizon, ...] = ("1h", "4h", "24h")
HORIZON_HOURS: dict[str, int] = {"1h": 1, "4h": 4, "24h": 24}
MODEL_VERSION = "horizon-structural-v1"
# The production strategy is intentionally unchanged; this label names the
# research evidence that motivates the structural weights.
STRATEGY_VERSION = "research-trend-follower-frozen-2026-12"
MIN_1H_BARS = 220
MIN_4H_BARS = 200
PROBABILITY_METHOD = (
    "not calibrated: structural_score is a bounded conviction heuristic, not a "
    "win probability; calibrated_probability and win_probability stay null until "
    "a forward out-of-sample calibration exists"
)

# (sideways band, uncertain band) in conviction units, where conviction is
# 2 * abs(score - 0.5). Below the first band the market is flat; between the two
# bands the evidence is explicitly too weak to call.
# Default (sideways band, uncertain band) in conviction units, where conviction
# is 2 * abs(score - 0.5). Operators can override any horizon with an env var
# such as PREDICTION_BANDS_1H="0.10,0.24"; the sideways band must be below the
# uncertain band and both must fit in [0, 1].
BANDS: dict[str, tuple[float, float]] = {
    "1h": (0.10, 0.24),
    "4h": (0.12, 0.28),
    "24h": (0.15, 0.32),
}

# Horizon-specific weights over the same causal feature set. Short horizons
# lean on trend and momentum; longer horizons lean on price position relative to
# the 200-period mean and higher-timeframe structure. Every listed factor is
# computed from completed candles only.
WEIGHTS: dict[str, dict[str, float]] = {
    "1h": {"trend": 0.22, "price": 0.06, "momentum": 0.18, "rsi": 0.07,
           "htf": 0.12, "structure": 0.10, "bands": 0.10, "volume": 0.05,
           "adx": 0.10},
    "4h": {"trend": 0.20, "price": 0.12, "momentum": 0.10, "rsi": 0.03,
           "htf": 0.20, "structure": 0.10, "bands": 0.10, "volume": 0.05,
           "adx": 0.10},
    "24h": {"trend": 0.14, "price": 0.24, "momentum": 0.04, "rsi": 0.00,
            "htf": 0.26, "structure": 0.10, "bands": 0.10, "volume": 0.04,
            "adx": 0.08},
}

DEFAULT_NOISE_ATR_FRACTION = 0.25
DEFAULT_NOISE_MIN_PERCENT = 0.10


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a non-negative finite number")
    return value


def bands_for(horizon: Horizon) -> tuple[float, float]:
    """Return the configured (sideways, uncertain) conviction bands."""
    default = BANDS[horizon]
    raw = os.getenv(f"PREDICTION_BANDS_{horizon.upper()}")
    if raw is None or not raw.strip():
        return default
    parts = [part.strip() for part in raw.split(",")]
    if len(parts) != 2:
        raise ValueError(f"PREDICTION_BANDS_{horizon.upper()} must be 'sideways,uncertain'")
    try:
        sideways, uncertain = (float(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f"PREDICTION_BANDS_{horizon.upper()} must contain two numbers") from exc
    if not (0.0 <= sideways < uncertain <= 1.0):
        raise ValueError(
            f"PREDICTION_BANDS_{horizon.upper()} needs 0 <= sideways < uncertain <= 1")
    return sideways, uncertain


def _factor_labels(components: dict[str, float]) -> dict[str, str]:
    return {
        "trend": f"EMA trend alignment (component {components['trend']:+.2f})",
        "price": f"Price versus EMA200 (component {components['price']:+.2f})",
        "momentum": f"MACD momentum (component {components['momentum']:+.2f})",
        "rsi": f"RSI14 momentum (component {components['rsi']:+.2f})",
        "htf": f"Aligned 4h trend (component {components['htf']:+.2f})",
        "structure": f"Pivot market structure (component {components['structure']:+.2f})",
        "bands": f"Bollinger channel position (component {components['bands']:+.2f})",
        "volume": f"Relative-volume confirmation (component {components['volume']:+.2f})",
    }


def split_factors(direction: HorizonDirection, components: dict[str, float]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Separate evidence that supports the call from evidence that conflicts."""
    labels = _factor_labels(components)
    threshold = 0.08
    supporting: list[str] = []
    conflicting: list[str] = []
    for name, value in components.items():
        if name == "adx" or abs(value) < threshold:
            continue
        agrees = ((direction == "BULLISH" and value > 0)
                  or (direction == "BEARISH" and value < 0))
        if direction in {"SIDEWAYS", "UNCERTAIN"}:
            # A refusal has no side; every strong factor is context.
            (conflicting if value < 0 else supporting).append(labels[name])
        elif agrees:
            supporting.append(labels[name])
        else:
            conflicting.append(labels[name])
    return tuple(supporting), tuple(conflicting)


@dataclass(frozen=True)
class HorizonInputs:
    symbol: str
    hourly: CandleBatch
    four_hour: CandleBatch
    decision_time: datetime
    now: datetime
    price: float | None = None
    model_version: str = MODEL_VERSION
    strategy_version: str = STRATEGY_VERSION


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _trend_component(view: BarView) -> float:
    atr = view.atr14 or 0.0
    if atr <= 0 or view.ema20 is None or view.ema50 is None or view.ema200 is None:
        return 0.0
    separation = ((view.ema20 - view.ema50) + (view.ema50 - view.ema200)) / (2.0 * atr)
    return _clip(separation, -1.5, 1.5) / 1.5


def _price_component(view: BarView) -> float:
    atr = view.atr14 or 0.0
    if atr <= 0 or view.ema200 is None:
        return 0.0
    return _clip((view.close - view.ema200) / atr, -4.0, 4.0) / 4.0


def _momentum_component(view: BarView) -> float:
    atr = view.atr14 or 0.0
    if atr <= 0 or view.macd_hist is None:
        return 0.0
    return _clip(view.macd_hist / atr, -2.0, 2.0) / 2.0


def _rsi_component(view: BarView) -> float:
    if view.rsi14 is None:
        return 0.0
    return _clip((view.rsi14 - 50.0) / 25.0, -1.0, 1.0)


def _structure_component(view: BarView) -> float:
    structure = view.features.structure(view.index)
    if structure == "bullish":
        return 1.0
    if structure == "bearish":
        return -1.0
    return 0.0


def _bands_component(view: BarView) -> float:
    """Position inside the Bollinger channel: upper breakout positive, lower negative."""
    upper, lower, middle = view.bb_upper, view.bb_lower, view.bb_middle
    if upper is None or lower is None or middle is None or upper <= lower:
        return 0.0
    half_width = (upper - lower) / 2.0
    if half_width <= 0:
        return 0.0
    return _clip((view.close - middle) / half_width, -1.0, 1.0)


def _volume_component(view: BarView) -> float:
    """Volume confirms direction only when it is above its trailing average."""
    relative = view.relative_volume
    if relative is None or view.ema20 is None:
        return 0.0
    strength = _clip(relative - 1.0, 0.0, 1.0)
    direction = 1.0 if view.close >= view.ema20 else -1.0
    return direction * strength


def _adx_strength(view: BarView) -> float:
    """Scale conviction with trend strength; ADX has no direction of its own."""
    if view.adx14 is None:
        return 0.7
    return 0.6 + 0.4 * _clip((view.adx14 - 15.0) / 25.0, 0.0, 1.0)


def _signed_trend(view: BarView | None) -> float:
    if view is None or view.ema20 is None or view.ema50 is None or view.ema200 is None:
        return 0.0
    if view.ema20 > view.ema50 > view.ema200 and view.close > view.ema200:
        return 1.0
    if view.ema20 < view.ema50 < view.ema200 and view.close < view.ema200:
        return -1.0
    return 0.0


def _trim(batch: CandleBatch, decision_time: datetime) -> list[OHLCVCandle]:
    return [candle for candle in batch.candles
            if candle.is_closed and candle.close_time <= decision_time]


def components_for(view_1h: BarView, view_4h: BarView | None) -> dict[str, float]:
    """Causal directional components shared by every horizon."""
    return {
        "trend": _trend_component(view_1h),
        "price": _price_component(view_1h),
        "momentum": _momentum_component(view_1h),
        "rsi": _rsi_component(view_1h),
        # Higher timeframe agreement is a directional sign, not a magnitude.
        "htf": _signed_trend(view_4h),
        "structure": _structure_component(view_1h),
        "bands": _bands_component(view_1h),
        "volume": _volume_component(view_1h),
        # ADX is trend strength, applied below as a conviction multiplier.
        "adx": 0.0,
    }


def structural_score(horizon: Horizon, view_1h: BarView, view_4h: BarView | None) -> float:
    """Bounded 0..1 conviction score. Not a probability."""
    weights = WEIGHTS[horizon]
    components = components_for(view_1h, view_4h)
    raw = sum(weights[name] * components[name] for name in weights)
    # Weak trend strength compresses conviction toward zero (SIDEWAYS).
    raw *= _adx_strength(view_1h)
    return 0.5 + 0.5 * math.tanh(raw * 2.0)


def classify_direction(horizon: Horizon, score: float, *, data_ok: bool = True) -> HorizonDirection:
    """Turn a conviction score into one of the four required classes."""
    if not data_ok:
        return "UNCERTAIN"
    conviction = abs(score - 0.5) * 2.0
    sideways, uncertain = bands_for(horizon)
    if conviction < sideways:
        return "SIDEWAYS"
    if conviction < uncertain:
        return "UNCERTAIN"
    return "BULLISH" if score > 0.5 else "BEARISH"


def _as_of(batch: CandleBatch) -> str | None:
    if not batch.candles:
        return None
    return batch.candles[-1].close_time.isoformat()


def build_horizon_predictions(inputs: HorizonInputs) -> list[HorizonPrediction]:
    """Build 1h, 4h and 24h predictions from one completed 1h decision candle.

    Raises ``ValueError`` when the decision timestamp is not the close of the
    latest completed 1h candle, because that would silently mix data vintages.
    """
    decision = inputs.decision_time.astimezone(UTC)
    hourly = _trim(inputs.hourly, decision)
    four_hour = _trim(inputs.four_hour, decision)
    if not hourly:
        raise ValueError("no completed 1h candles at or before the decision time")
    if hourly[-1].close_time != decision:
        raise ValueError("decision_time must equal the latest completed 1h close")
    if len(hourly) < MIN_1H_BARS:
        raise ValueError(f"need at least {MIN_1H_BARS} completed 1h candles")

    features_1h = build_features(hourly)
    index_1h = len(features_1h) - 1
    features_4h = build_features(four_hour) if four_hour else None
    index_4h = len(features_4h) - 1 if features_4h is not None and len(features_4h) else None

    view_1h = features_1h.at(index_1h)
    ready_1h = features_1h.ready(index_1h)
    ready_4h = bool(features_4h is not None and index_4h is not None
                    and len(features_4h) >= MIN_4H_BARS
                    and features_4h.ready(index_4h))
    view_4h = features_4h.at(index_4h) if ready_4h and index_4h is not None else None

    regime = "uncertain"
    if ready_1h:
        try:
            assessment = classify_regime(
                features_1h, index_1h,
                htf=features_4h if ready_4h else None,
                htf_index=index_4h if ready_4h else None,
            )
            regime = str(assessment.regime)
        except (ValueError, IndexError):
            regime = "uncertain"

    closes = [float(candle.close) for candle in hourly]
    price = float(inputs.price) if inputs.price is not None else closes[-1]
    if not math.isfinite(price) or price <= 0:
        price = closes[-1]

    features: dict[str, float | str | None] = {
        "close": view_1h.close,
        "ema20": view_1h.ema20,
        "ema50": view_1h.ema50,
        "ema200": view_1h.ema200,
        "rsi14": view_1h.rsi14,
        "macd_histogram": view_1h.macd_hist,
        "adx14": view_1h.adx14,
        "atr14": view_1h.atr14,
        "atr_percent": (view_1h.atr14 / view_1h.close * 100.0) if view_1h.atr14 and view_1h.close else None,
        "relative_volume": view_1h.relative_volume,
        "return_1h_percent": _return_pct(closes, 1),
        "return_4h_percent": _return_pct(closes, 4),
        "return_24h_percent": _return_pct(closes, 24),
        "ema200_distance_percent": (((view_1h.close - view_1h.ema200) / view_1h.ema200) * 100.0
                                    if view_1h.ema200 else None),
        "trend_1h": _trend_label(view_1h),
        "trend_4h": _trend_label(view_4h) if view_4h is not None else "unavailable",
        "market_structure": view_1h.features.structure(view_1h.index),
        "bollinger_position": _bands_component(view_1h),
        "bollinger_width_percent": (((view_1h.bb_upper - view_1h.bb_lower) / view_1h.bb_middle * 100.0)
                                    if view_1h.bb_upper is not None
                                    and view_1h.bb_lower is not None
                                    and view_1h.bb_middle else None),
        "higher_timeframe_ready": ready_4h,
    }

    data_ok = ready_1h and ready_4h
    components = components_for(view_1h, view_4h) if ready_1h else {}
    atr_percent = (view_1h.atr14 / view_1h.close * 100.0
                   if view_1h.atr14 and view_1h.close else None)
    predictions: list[HorizonPrediction] = []
    for horizon in HORIZONS:
        score = structural_score(horizon, view_1h, view_4h) if ready_1h else 0.5
        direction = classify_direction(horizon, score, data_ok=data_ok)
        hours = HORIZON_HOURS[horizon]
        reasons = _reasons(horizon, direction, score, view_1h, view_4h, ready_4h)
        supporting, conflicting = split_factors(direction, components) if components else ((), ())
        expected_move = (atr_percent * math.sqrt(hours) if atr_percent is not None else None)
        predictions.append(HorizonPrediction(
            symbol=inputs.symbol,
            market_type="crypto",
            horizon=horizon,
            decision_time=decision,
            generated_at=inputs.now.astimezone(UTC),
            matures_at=decision + timedelta(hours=hours),
            direction=direction,
            structural_score=round(score, 6),
            expected_move_percent=(round(expected_move, 4) if expected_move is not None else None),
            expected_range_note=("ATR14 percent scaled by sqrt(horizon hours); descriptive "
                                 "volatility, not a forecast or target"),
            supporting_factors=supporting,
            conflicting_factors=conflicting,
            score_method=(
                "horizon-weighted structural agreement over completed 1h candles "
                "(trend, price vs EMA200, MACD momentum, RSI, aligned 4h trend); "
                "bounded 0..1 conviction, not a probability"
            ),
            probability_method=PROBABILITY_METHOD,
            regime=regime,
            features=features,
            model_version=inputs.model_version,
            strategy_version=inputs.strategy_version,
            price_at_prediction=price,
            data_as_of={"1h": _as_of(inputs.hourly) or "", "4h": _as_of(inputs.four_hour) or ""},
            reasons=reasons,
        ))
    return predictions


def _return_pct(closes: list[float], bars: int) -> float | None:
    if len(closes) <= bars:
        return None
    previous = closes[-1 - bars]
    if previous <= 0:
        return None
    return (closes[-1] / previous - 1.0) * 100.0


def _trend_label(view: BarView | None) -> str:
    sign = _signed_trend(view)
    return "bullish" if sign > 0 else ("bearish" if sign < 0 else "mixed")


def _reasons(horizon: Horizon, direction: HorizonDirection, score: float,
             view_1h: BarView, view_4h: BarView | None, ready_4h: bool) -> tuple[str, ...]:
    reasons = [
        f"{horizon} horizon conviction {score:.3f}; class {direction}.",
        f"1h trend {_trend_label(view_1h)}; 4h context "
        f"{_trend_label(view_4h) if ready_4h else 'unavailable'}.",
    ]
    if view_1h.rsi14 is not None:
        reasons.append(f"RSI14 {view_1h.rsi14:.1f}; MACD histogram "
                       f"{'n/a' if view_1h.macd_hist is None else f'{view_1h.macd_hist:.6g}'}.")
    if direction == "UNCERTAIN":
        reasons.append("Evidence is mixed or incomplete; no directional call is made.")
    elif direction == "SIDEWAYS":
        reasons.append("Move is expected to stay inside the typical range; no directional edge.")
    return tuple(reasons)


def realized_direction(entry_price: float, exit_price: float, *,
                       atr_percent: float | None, horizon: Horizon) -> HorizonDirection:
    """Outcome label for a matured prediction.

    The noise band scales linearly with the horizon length and never falls
    below 0.10%, so a tiny move is not labelled directional. Using the horizon
    length (rather than its square root) keeps the band conservative: a longer
    horizon must move further before it is called directional.
    """
    if entry_price <= 0 or exit_price <= 0:
        raise ValueError("prices must be positive")
    change = exit_price / entry_price - 1.0
    atr_fraction = max(0.0, float(atr_percent or 0.0)) / 100.0
    band = max(_env_float("PREDICTION_NOISE_MIN_PERCENT", DEFAULT_NOISE_MIN_PERCENT) / 100.0,
               _env_float("PREDICTION_NOISE_ATR_FRACTION",
                          DEFAULT_NOISE_ATR_FRACTION) * atr_fraction * HORIZON_HOURS[horizon])
    if change > band:
        return "BULLISH"
    if change < -band:
        return "BEARISH"
    return "SIDEWAYS"


__all__ = [
    "BANDS", "DEFAULT_NOISE_ATR_FRACTION", "DEFAULT_NOISE_MIN_PERCENT", "HORIZONS",
    "HORIZON_HOURS", "HorizonInputs", "MODEL_VERSION", "PROBABILITY_METHOD",
    "STRATEGY_VERSION", "bands_for", "build_horizon_predictions",
    "classify_direction", "components_for", "realized_direction", "split_factors",
    "structural_score",
]
