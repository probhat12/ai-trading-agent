"""Liquidity reading: equal highs/lows, sweeps, stop hunts and false breakouts.

All events come from completed candle wicks and closes. A sweep is only recorded
when price traded beyond a level and closed back inside it, which is the
observable part of a stop-hunt pattern.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from app.analysis.structure import Swing
from app.models.market import OHLCVCandle


@dataclass(frozen=True)
class LiquidityEvent:
    kind: str  # equal_highs | equal_lows | sweep_high | sweep_low | stop_hunt_high | stop_hunt_low
    #           false_breakout_up | false_breakout_down
    level: float
    occurred_at: datetime
    bars_ago: int
    description: str


@dataclass(frozen=True)
class LiquidityAnalysis:
    equal_highs: tuple[float, ...]
    equal_lows: tuple[float, ...]
    events: tuple[LiquidityEvent, ...]
    nearest_liquidity_above: float | None
    nearest_liquidity_below: float | None
    summary: str

    def events_within(self, bars: int) -> tuple[LiquidityEvent, ...]:
        return tuple(event for event in self.events if event.bars_ago <= bars)


def _cluster(levels: Sequence[float], tolerance: float) -> tuple[float, ...]:
    """Group near-equal levels and keep the group mean when at least two exist."""
    ordered = sorted(levels)
    clusters: list[list[float]] = []
    for level in ordered:
        if clusters and level - clusters[-1][-1] <= tolerance:
            clusters[-1].append(level)
        else:
            clusters.append([level])
    return tuple(sum(group) / len(group) for group in clusters if len(group) >= 2)


def detect_liquidity(
    candles: Sequence[OHLCVCandle],
    *,
    atr_value: float,
    swings: Sequence[Swing],
    lookback: int = 30,
    equal_tolerance_atr: float = 0.2,
) -> LiquidityAnalysis:
    if atr_value <= 0:
        raise ValueError("atr_value must be positive")
    if lookback < 1:
        raise ValueError("lookback must be positive")
    close = float(candles[-1].close)
    window_start = max(0, len(candles) - lookback)
    tolerance = atr_value * equal_tolerance_atr

    highs = [swing.price for swing in swings if swing.kind == "high"]
    lows = [swing.price for swing in swings if swing.kind == "low"]
    equal_highs = _cluster(highs, tolerance)
    equal_lows = _cluster(lows, tolerance)

    events: list[LiquidityEvent] = [
        LiquidityEvent("equal_highs", level, candles[-1].close_time, 0,
                       f"equal highs at {level:.8g} leave resting liquidity above")
        for level in equal_highs
    ] + [
        LiquidityEvent("equal_lows", level, candles[-1].close_time, 0,
                       f"equal lows at {level:.8g} leave resting liquidity below")
        for level in equal_lows
    ]

    # Sweeps: trade beyond a confirmed swing level, close back inside it.
    swept: set[tuple[str, float]] = set()
    for index in range(window_start, len(candles)):
        candle = candles[index]
        high, low, candle_close = float(candle.high), float(candle.low), float(candle.close)
        for swing in swings:
            if swing.index >= index - 1:
                continue
            if swing.kind == "high" and high > swing.price and candle_close < swing.price:
                key = ("high", round(swing.price, 10))
                if key in swept:
                    continue
                swept.add(key)
                penetration = high - swing.price
                kind = "stop_hunt_high" if penetration >= 0.25 * atr_value else "sweep_high"
                events.append(LiquidityEvent(
                    kind, swing.price, candle.close_time, len(candles) - 1 - index,
                    f"highs above {swing.price:.8g} were taken and price closed back below"))
            elif swing.kind == "low" and low < swing.price and candle_close > swing.price:
                key = ("low", round(swing.price, 10))
                if key in swept:
                    continue
                swept.add(key)
                penetration = swing.price - low
                kind = "stop_hunt_low" if penetration >= 0.25 * atr_value else "sweep_low"
                events.append(LiquidityEvent(
                    kind, swing.price, candle.close_time, len(candles) - 1 - index,
                    f"lows below {swing.price:.8g} were taken and price closed back above"))

    # False breakouts: a close beyond a level that returns inside within 3 candles.
    for swing in swings:
        if swing.kind not in ("high", "low") or swing.index >= len(candles) - 1:
            continue
        for index in range(max(window_start, swing.index + 1), len(candles)):
            candle = candles[index]
            if swing.kind == "high" and float(candle.close) > swing.price:
                for later in range(index + 1, min(index + 4, len(candles))):
                    if float(candles[later].close) < swing.price:
                        events.append(LiquidityEvent(
                            "false_breakout_up", swing.price, candles[later].close_time,
                            len(candles) - 1 - later,
                            f"breakout above {swing.price:.8g} failed and price closed back below"))
                        break
                break
            if swing.kind == "low" and float(candle.close) < swing.price:
                for later in range(index + 1, min(index + 4, len(candles))):
                    if float(candles[later].close) > swing.price:
                        events.append(LiquidityEvent(
                            "false_breakout_down", swing.price, candles[later].close_time,
                            len(candles) - 1 - later,
                            f"breakdown below {swing.price:.8g} failed and price closed back above"))
                        break
                break

    events.sort(key=lambda event: event.bars_ago)
    above = [level for level in list(equal_highs) + highs if level > close]
    below = [level for level in list(equal_lows) + lows if level < close]
    nearest_above = min(above) if above else None
    nearest_below = max(below) if below else None
    recent = [event.kind for event in events if event.bars_ago <= lookback][:4]
    summary = (f"liquidity events in the last {lookback} bars: {', '.join(recent)}" if recent
               else "no sweep or failed breakout was recorded in the recent window")
    return LiquidityAnalysis(
        equal_highs=equal_highs, equal_lows=equal_lows, events=tuple(events),
        nearest_liquidity_above=nearest_above, nearest_liquidity_below=nearest_below,
        summary=summary)
