"""Five independent strategy engines.

Each engine owns its entry, invalidation, exit and risk logic. They share only
the causal feature layer and the ``Setup`` container; they are deliberately not
five variations of the same indicator stack.

A ``Setup`` describes a hypothetical trade. It is not an order and ``quality``
is a bounded structural score, never a probability. The adaptive selector
decides whether a setup may be used.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from app.research.features import BarView, SeriesFeatures
from app.research.regime import MarketRegime


@dataclass(frozen=True)
class Setup:
    engine: str
    direction: str  # "LONG" or "SHORT"
    reference_price: float
    stop_loss: float
    target: float
    max_bars: int
    quality: float
    reasons: tuple[str, ...]
    invalidation: tuple[str, ...]
    regime: str

    @property
    def risk_per_unit(self) -> float:
        return abs(self.reference_price - self.stop_loss)

    @property
    def reward_risk(self) -> float:
        risk = self.risk_per_unit
        return abs(self.target - self.reference_price) / risk if risk > 0 else 0.0


@dataclass(frozen=True)
class EntryContext:
    features: SeriesFeatures
    index: int
    htf: SeriesFeatures | None = None
    htf_index: int | None = None

    @property
    def view(self) -> BarView:
        return self.features.at(self.index)

    @property
    def atr(self) -> float:
        return self.view.atr14 or 0.0

    def htf_trend(self) -> str:
        if self.htf is None or self.htf_index is None:
            return "unknown"
        if not (0 <= self.htf_index < len(self.htf)) or not self.htf.ready(self.htf_index):
            return "unknown"
        view = self.htf.at(self.htf_index)
        if view.ema20 is None or view.ema50 is None or view.ema200 is None:
            return "unknown"
        if view.ema20 > view.ema50 > view.ema200 and view.close > view.ema200:
            return "bullish"
        if view.ema20 < view.ema50 < view.ema200 and view.close < view.ema200:
            return "bearish"
        return "mixed"


MIN_REWARD_RISK = 1.5


def _finish(engine: str, direction: str, ctx: EntryContext, *, stop: float, target: float,
            max_bars: int, quality: float, reasons: Sequence[str],
            invalidation: Sequence[str]) -> Setup | None:
    view = ctx.view
    reference = view.close
    if not all(value == value and abs(value) != float("inf") for value in (reference, stop, target)):
        return None
    if direction == "LONG" and not (stop < reference < target):
        return None
    if direction == "SHORT" and not (target < reference < stop):
        return None
    setup = Setup(
        engine=engine, direction=direction, reference_price=reference,
        stop_loss=float(stop), target=float(target), max_bars=max_bars,
        quality=round(max(0.0, min(1.0, quality)), 4), reasons=tuple(reasons),
        invalidation=tuple(invalidation), regime="",
    )
    if setup.reward_risk < MIN_REWARD_RISK:
        return None
    return setup


class StrategyEngine(Protocol):
    name: str
    def evaluate(self, ctx: EntryContext, regime: MarketRegime) -> Setup | None: ...


@dataclass(frozen=True)
class TrendFollowing:
    """Structure + trend strength + pullback confirmation + continuation."""

    name: str = "trend_following"
    minimum_adx: float = 22.0

    def evaluate(self, ctx: EntryContext, regime: MarketRegime) -> Setup | None:
        if regime not in (MarketRegime.STRONG_BULL, MarketRegime.STRONG_BEAR):
            return None
        view = ctx.view
        atr = ctx.atr
        if atr <= 0:
            return None
        structure = ctx.features.structure(ctx.index)
        adx = view.adx14 or 0.0
        if adx < self.minimum_adx:
            return None

        if regime is MarketRegime.STRONG_BULL and structure == "bullish":
            ema20 = view.ema20
            if ema20 is None:
                return None
            pulled_back = view.low <= ema20 + 0.4 * atr
            held = view.close > ema20 and view.close > view.open
            not_extended = view.close <= ema20 + 1.6 * atr
            if not (pulled_back and held and not_extended):
                return None
            swing = ctx.features.swing_low(ctx.index)
            stop = min(ema20 - 0.9 * atr, swing - 0.1 * atr if swing is not None else ema20 - 0.9 * atr)
            if view.close - stop < 0.5 * atr:
                return None
            target = view.close + 2.0 * (view.close - stop)
            volume = view.relative_volume
            quality = (0.45 + 0.20 * min(adx / 45.0, 1.0)
                       + 0.20 * (min(volume, 2.0) / 2.0 if volume is not None else 0.5)
                       + 0.15)
            return _finish(self.name, "LONG", ctx, stop=stop, target=target,
                           max_bars=64, quality=quality,
                           reasons=(f"1h structure is bullish and ADX is {adx:.1f}.",
                                    "Price pulled back to EMA20 and closed strongly above it.",
                                    f"Stop below swing/EMA20 defines {setup_risk(view.close, stop):.4f} risk."),
                           invalidation=("A completed bar closes below EMA20.", "Trend structure makes a lower low."))

        if regime is MarketRegime.STRONG_BEAR and structure == "bearish":
            ema20 = view.ema20
            if ema20 is None:
                return None
            pulled_back = view.high >= ema20 - 0.4 * atr
            held = view.close < ema20 and view.close < view.open
            not_extended = view.close >= ema20 - 1.6 * atr
            if not (pulled_back and held and not_extended):
                return None
            swing = ctx.features.swing_high(ctx.index)
            stop = max(ema20 + 0.9 * atr, swing + 0.1 * atr if swing is not None else ema20 + 0.9 * atr)
            if stop - view.close < 0.5 * atr:
                return None
            target = view.close - 2.0 * (stop - view.close)
            volume = view.relative_volume
            quality = (0.45 + 0.20 * min(adx / 45.0, 1.0)
                       + 0.20 * (min(volume, 2.0) / 2.0 if volume is not None else 0.5)
                       + 0.15)
            return _finish(self.name, "SHORT", ctx, stop=stop, target=target,
                           max_bars=64, quality=quality,
                           reasons=(f"1h structure is bearish and ADX is {adx:.1f}.",
                                    "Price pulled back to EMA20 and closed strongly below it.",
                                    f"Stop above swing/EMA20 defines {setup_risk(view.close, stop):.4f} risk."),
                           invalidation=("A completed bar closes above EMA20.", "Trend structure makes a higher high."))
        return None


def setup_risk(reference: float, stop: float) -> float:
    return abs(reference - stop)


@dataclass(frozen=True)
class LiquiditySweepReversal:
    """Prior swing sweep, rejection candle, volume, and reclaim."""

    name: str = "liquidity_sweep_reversal"
    sweep_lookback: int = 60
    minimum_relative_volume: float = 1.1

    def evaluate(self, ctx: EntryContext, regime: MarketRegime) -> Setup | None:
        if regime in (MarketRegime.LOW_VOLATILITY, MarketRegime.UNCERTAIN):
            return None
        view = ctx.view
        atr = ctx.atr
        if atr <= 0:
            return None
        volume = view.relative_volume
        if volume is None or volume < self.minimum_relative_volume:
            return None
        if view.close_position < 0.6:
            return None

        # LONG: sweep a prior confirmed swing low and close back above it.
        level = ctx.features.swing_low(ctx.index, lookback=self.sweep_lookback)
        if level is not None and view.low < level and view.close > level:
            stop = view.low - 0.25 * atr
            if view.close - stop < 0.5 * atr:
                return None
            target = view.close + 2.0 * (view.close - stop)
            wick = (min(view.open, view.close) - view.low) / atr
            quality = 0.45 + 0.2 * min(volume / 2.0, 1.0) + 0.2 * min(wick, 1.0) + 0.1
            return _finish(self.name, "LONG", ctx, stop=stop, target=target,
                           max_bars=48, quality=quality,
                           reasons=(f"Price swept prior swing low {level:.6g} and closed above it.",
                                    f"Rejection close is {view.close_position:.0%} of the bar range "
                                    f"on {volume:.2f}x volume."),
                           invalidation=("A completed bar closes back below the swept low.",
                                         "Volume fades below the 20-bar average."))

        # SHORT mirror: sweep a prior confirmed swing high and close back below it.
        level = ctx.features.swing_high(ctx.index, lookback=self.sweep_lookback)
        if level is not None and view.high > level and view.close < level and view.close_position <= 0.4:
            stop = view.high + 0.25 * atr
            if stop - view.close < 0.5 * atr:
                return None
            target = view.close - 2.0 * (stop - view.close)
            wick = (view.high - max(view.open, view.close)) / atr
            quality = 0.45 + 0.2 * min(volume / 2.0, 1.0) + 0.2 * min(wick, 1.0) + 0.1
            return _finish(self.name, "SHORT", ctx, stop=stop, target=target,
                           max_bars=48, quality=quality,
                           reasons=(f"Price swept prior swing high {level:.6g} and closed below it.",
                                    f"Rejection close is {1 - view.close_position:.0%} from the high "
                                    f"on {volume:.2f}x volume."),
                           invalidation=("A completed bar closes back above the swept high.",
                                         "Volume fades below the 20-bar average."))
        return None


@dataclass(frozen=True)
class BreakoutRetest:
    """Consolidation, strong breakout, volume expansion, and held retest."""

    name: str = "breakout_retest"
    consolidation_bars: int = 20
    breakout_search: int = 8

    def evaluate(self, ctx: EntryContext, regime: MarketRegime) -> Setup | None:
        if regime in (MarketRegime.REVERSAL_RISK, MarketRegime.UNCERTAIN):
            return None
        view = ctx.view
        atr = ctx.atr
        if atr <= 0 or ctx.index < self.consolidation_bars + self.breakout_search + 5:
            return None

        for direction in ("LONG", "SHORT"):
            for breakout_index in range(ctx.index - 1, ctx.index - self.breakout_search - 1, -1):
                start = breakout_index - self.consolidation_bars
                if start < 0:
                    continue
                rows = ctx.features.candles[start:breakout_index]
                if not rows:
                    continue
                box_high = max(float(item.high) for item in rows)
                box_low = min(float(item.low) for item in rows)
                width = box_high - box_low
                if width <= 0 or width > 2.5 * atr:
                    continue
                breakout = ctx.features.candles[breakout_index]
                breakout_close = float(breakout.close)
                breakout_volume = ctx.features.relative_volume[breakout_index]
                if breakout_volume is None or breakout_volume < 1.3:
                    continue
                if direction == "LONG":
                    if breakout_close <= box_high + 0.1 * atr:
                        continue
                    if not (view.low <= box_high + 0.3 * atr and view.close > box_high):
                        continue
                    stop = min(box_high - 0.6 * atr, view.low - 0.2 * atr)
                    target = view.close + 2.0 * (view.close - stop)
                    quality = (0.45 + 0.2 * min(breakout_volume / 2.5, 1.0)
                               + 0.2 * max(0.0, 1.0 - width / (2.5 * atr)) + 0.1)
                    return _finish(self.name, "LONG", ctx, stop=stop, target=target,
                                   max_bars=56, quality=quality,
                                   reasons=(f"A {width / atr:.1f} ATR box broke upward on "
                                            f"{breakout_volume:.2f}x volume and the level held on retest.",
                                            "Stop sits below the breakout level, invalidating a false break."),
                                   invalidation=("A completed bar closes back inside the box.",
                                                 "The retest fails and price loses the breakout level."))
                else:
                    if breakout_close >= box_low - 0.1 * atr:
                        continue
                    if not (view.high >= box_low - 0.3 * atr and view.close < box_low):
                        continue
                    stop = max(box_low + 0.6 * atr, view.high + 0.2 * atr)
                    target = view.close - 2.0 * (stop - view.close)
                    quality = (0.45 + 0.2 * min(breakout_volume / 2.5, 1.0)
                               + 0.2 * max(0.0, 1.0 - width / (2.5 * atr)) + 0.1)
                    return _finish(self.name, "SHORT", ctx, stop=stop, target=target,
                                   max_bars=56, quality=quality,
                                   reasons=(f"A {width / atr:.1f} ATR box broke downward on "
                                            f"{breakout_volume:.2f}x volume and the level held on retest.",
                                            "Stop sits above the breakout level, invalidating a false break."),
                                   invalidation=("A completed bar closes back inside the box.",
                                                 "The retest fails and price reclaims the breakout level."))
        return None


@dataclass(frozen=True)
class RangeTrading:
    """Boundary rejection inside a confirmed range, fading momentum extremes."""

    name: str = "range_trading"
    range_bars: int = 40
    boundary_atr: float = 0.35

    def evaluate(self, ctx: EntryContext, regime: MarketRegime) -> Setup | None:
        if regime not in (MarketRegime.RANGING, MarketRegime.LOW_VOLATILITY):
            return None
        view = ctx.view
        atr = ctx.atr
        if atr <= 0:
            return None
        low, high = ctx.features.range_bounds(ctx.index, lookback=self.range_bars)
        width = high - low
        if width < 1.2 * atr or width > 12 * atr:
            return None
        rsi = view.rsi14 or 50.0
        touches_low = sum(
            1 for item in ctx.features.candles[ctx.index - self.range_bars + 1:ctx.index + 1]
            if abs(float(item.low) - low) <= 0.3 * atr)
        touches_high = sum(
            1 for item in ctx.features.candles[ctx.index - self.range_bars + 1:ctx.index + 1]
            if abs(float(item.high) - high) <= 0.3 * atr)

        if view.close <= low + self.boundary_atr * atr and rsi <= 35 and view.close_position >= 0.55:
            stop = low - 0.6 * atr
            mid = (low + high) / 2.0
            target = mid if (mid - view.close) >= MIN_REWARD_RISK * (view.close - stop) else high - 0.2 * atr
            quality = 0.42 + 0.2 * min(touches_low / 3.0, 1.0) + 0.2 * ((35 - min(rsi, 35)) / 20.0) + 0.1
            return _finish(self.name, "LONG", ctx, stop=stop, target=target,
                           max_bars=64, quality=quality,
                           reasons=(f"Price is at the lower boundary {low:.6g} of a "
                                    f"{width / atr:.1f} ATR range with RSI {rsi:.1f}.",
                                    f"The boundary has been tested {touches_low} times."),
                           invalidation=("A completed bar closes below the range low.",
                                         "ADX rises above 25, indicating a breakout."))
        if view.close >= high - self.boundary_atr * atr and rsi >= 65 and view.close_position <= 0.45:
            stop = high + 0.6 * atr
            mid = (low + high) / 2.0
            target = mid if (view.close - mid) >= MIN_REWARD_RISK * (stop - view.close) else low + 0.2 * atr
            quality = 0.42 + 0.2 * min(touches_high / 3.0, 1.0) + 0.2 * ((min(rsi, 65) - 45) / 20.0) + 0.1
            return _finish(self.name, "SHORT", ctx, stop=stop, target=target,
                           max_bars=64, quality=quality,
                           reasons=(f"Price is at the upper boundary {high:.6g} of a "
                                    f"{width / atr:.1f} ATR range with RSI {rsi:.1f}.",
                                    f"The boundary has been tested {touches_high} times."),
                           invalidation=("A completed bar closes above the range high.",
                                         "ADX rises above 25, indicating a breakout."))
        return None


@dataclass(frozen=True)
class MomentumContinuation:
    """Momentum acceleration, relative volume, volatility expansion, HTF alignment."""

    name: str = "momentum_continuation"
    minimum_relative_volume: float = 1.2

    def evaluate(self, ctx: EntryContext, regime: MarketRegime) -> Setup | None:
        if regime not in (MarketRegime.STRONG_BULL, MarketRegime.STRONG_BEAR,
                          MarketRegime.HIGH_VOLATILITY):
            return None
        view = ctx.view
        atr = ctx.atr
        if atr <= 0 or ctx.index < 12:
            return None
        volume = view.relative_volume
        histogram = view.macd_hist
        previous = ctx.features.macd_hist[ctx.index - 1]
        older = ctx.features.macd_hist[ctx.index - 2]
        earlier_atr = ctx.features.atr14[ctx.index - 10]
        rsi = view.rsi14 or 50.0
        if volume is None or volume < self.minimum_relative_volume:
            return None
        if histogram is None or previous is None or older is None:
            return None
        if earlier_atr is None or atr < 1.05 * earlier_atr:
            return None

        htf = ctx.htf_trend()
        accelerating_up = histogram > 0 and histogram > previous and previous >= older
        accelerating_down = histogram < 0 and histogram < previous and previous <= older

        if accelerating_up and 55 <= rsi <= 78 and htf in ("bullish", "mixed", "unknown"):
            stop = view.close - 1.1 * atr
            target = view.close + 2.0 * (view.close - stop)
            quality = (0.45 + 0.2 * min(volume / 2.5, 1.0)
                       + 0.2 * min((atr / earlier_atr - 1.0) * 5.0, 1.0)
                       + (0.15 if htf == "bullish" else 0.0))
            return _finish(self.name, "LONG", ctx, stop=stop, target=target,
                           max_bars=40, quality=quality,
                           reasons=(f"MACD momentum is accelerating with RSI {rsi:.1f}.",
                                    f"Relative volume {volume:.2f}x and ATR expanding "
                                    f"{(atr / earlier_atr - 1):.1%} over 10 bars."),
                           invalidation=("MACD histogram turns negative.", "Momentum stalls below EMA20."))
        if accelerating_down and 22 <= rsi <= 45 and htf in ("bearish", "mixed", "unknown"):
            stop = view.close + 1.1 * atr
            target = view.close - 2.0 * (stop - view.close)
            quality = (0.45 + 0.2 * min(volume / 2.5, 1.0)
                       + 0.2 * min((atr / earlier_atr - 1.0) * 5.0, 1.0)
                       + (0.15 if htf == "bearish" else 0.0))
            return _finish(self.name, "SHORT", ctx, stop=stop, target=target,
                           max_bars=40, quality=quality,
                           reasons=(f"MACD momentum is accelerating downward with RSI {rsi:.1f}.",
                                    f"Relative volume {volume:.2f}x and ATR expanding "
                                    f"{(atr / earlier_atr - 1):.1%} over 10 bars."),
                           invalidation=("MACD histogram turns positive.", "Momentum stalls above EMA20."))
        return None


ENGINES: tuple[StrategyEngine, ...] = (
    TrendFollowing(),
    LiquiditySweepReversal(),
    BreakoutRetest(),
    RangeTrading(),
    MomentumContinuation(),
)

ENGINE_NAMES = tuple(engine.name for engine in ENGINES)


def get_engine(name: str) -> StrategyEngine:
    for engine in ENGINES:
        if engine.name == name:
            return engine
    raise KeyError(f"unknown research engine: {name}")
