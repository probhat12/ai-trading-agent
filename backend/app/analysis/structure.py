"""Deterministic market-structure reading from completed candles.

Structure is measured, never predicted. Every level, break and zone below comes
from candle highs, lows and closes that already exist. Nothing here places an
order or claims a probability.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from app.indicators.technical import SupportResistance, support_resistance
from app.models.market import OHLCVCandle


@dataclass(frozen=True)
class Swing:
    """One confirmed pivot. ``index`` is its position in the candle sequence."""

    index: int
    time: datetime
    price: float
    kind: str  # "high" | "low"
    label: str = ""  # HH, HL, LH, LL


@dataclass(frozen=True)
class StructureEvent:
    kind: str  # "BOS" | "CHOCH"
    direction: str  # "bullish" | "bearish"
    level: float
    occurred_at: datetime
    bars_ago: int
    description: str


@dataclass(frozen=True)
class Zone:
    kind: str  # "demand" | "supply"
    low: float
    high: float
    origin: datetime


@dataclass(frozen=True)
class MarketStructure:
    swings: tuple[Swing, ...]
    sequence: tuple[str, ...]
    bias: str  # "bullish" | "bearish" | "range"
    last_bos: StructureEvent | None
    last_choch: StructureEvent | None
    supports: tuple[float, ...]
    resistances: tuple[float, ...]
    demand_zones: tuple[Zone, ...]
    supply_zones: tuple[Zone, ...]
    summary: str

    @property
    def recent_break(self) -> StructureEvent | None:
        event = self.last_bos
        if event is None:
            return None
        return event


def find_swings(
    candles: Sequence[OHLCVCandle], *, left: int = 2, right: int = 2, limit: int = 40
) -> tuple[Swing, ...]:
    """Return confirmed pivots, newest last.

    A pivot needs ``right`` later completed candles, so the current candle is
    never used as an unconfirmed turning point.
    """
    if left < 1 or right < 1:
        raise ValueError("pivot window must be positive")
    lows = [float(item.low) for item in candles]
    highs = [float(item.high) for item in candles]
    found: list[Swing] = []
    end = len(candles) - right

    def push(index: int, close_time: datetime, price: float, kind: str) -> None:
        # A flat top or bottom makes every candle on the plateau a local extreme.
        # Keep one pivot per plateau so the HH/HL/LH/LL sequence is not skewed.
        for swing in reversed(found):
            if swing.kind != kind:
                continue
            if swing.price == price and index - swing.index <= 1:
                return
            break
        found.append(Swing(index=index, time=close_time, price=price, kind=kind))

    if left == 2 and right == 2:
        for index in range(2, end):
            close_time = candles[index].close_time
            low = lows[index]
            high = highs[index]
            # Original order after sort by (index, kind) is "high" before "low".
            if (high >= highs[index - 2] and high >= highs[index - 1]
                    and high >= highs[index + 1] and high >= highs[index + 2]):
                push(index, close_time, high, "high")
            if (low <= lows[index - 2] and low <= lows[index - 1]
                    and low <= lows[index + 1] and low <= lows[index + 2]):
                push(index, close_time, low, "low")
    else:
        for index in range(left, end):
            start = index - left
            stop = index + right + 1
            close_time = candles[index].close_time
            low = lows[index]
            high = highs[index]
            if high == max(highs[start:stop]):
                push(index, close_time, high, "high")
            if low == min(lows[start:stop]):
                push(index, close_time, low, "low")
    return tuple(found[-limit:])


def label_sequence(swings: Sequence[Swing]) -> tuple[str, ...]:
    """Label each pivot against the previous pivot of the same kind."""
    labels: list[str] = []
    last_high: float | None = None
    last_low: float | None = None
    for swing in swings:
        if swing.kind == "high":
            label = "HH" if last_high is not None and swing.price > last_high else ("LH" if last_high is not None else "H")
            last_high = swing.price
        else:
            label = "HL" if last_low is not None and swing.price > last_low else ("LL" if last_low is not None else "L")
            last_low = swing.price
        labels.append(label)
    return tuple(labels)


def _bias_from_sequence(labels: Sequence[str], close: float, last_swing_low: float | None, last_swing_high: float | None) -> str:
    highs = [label for label in labels if label in ("HH", "LH")]
    lows = [label for label in labels if label in ("HL", "LL")]
    if not highs or not lows:
        return "range"
    bull = highs[-1] == "HH" and lows[-1] == "HL"
    bear = highs[-1] == "LH" and lows[-1] == "LL"
    if bull and (last_swing_low is None or close >= last_swing_low):
        return "bullish"
    if bear and (last_swing_high is None or close <= last_swing_high):
        return "bearish"
    return "range"


def _breaks(candles: Sequence[OHLCVCandle], swings: Sequence[Swing], *, right: int) -> list[StructureEvent]:
    """Find the first close beyond each confirmed swing level."""
    events: list[StructureEvent] = []
    seen: set[tuple[str, float]] = set()
    closes = [float(candle.close) for candle in candles]
    count = len(candles)
    last_index = count - 1
    for swing in swings:
        key = (swing.kind, swing.price)
        if key in seen:
            continue
        seen.add(key)
        start = swing.index + right + 1
        if start >= count:
            continue
        if swing.kind == "high":
            level = swing.price
            for index in range(start, count):
                if closes[index] > level:
                    events.append(StructureEvent(
                        kind="BOS", direction="bullish", level=level,
                        occurred_at=candles[index].close_time, bars_ago=last_index - index,
                        description=f"price closed above swing high {level:.8g}"))
                    break
        elif swing.kind == "low":
            level = swing.price
            for index in range(start, count):
                if closes[index] < level:
                    events.append(StructureEvent(
                        kind="BOS", direction="bearish", level=level,
                        occurred_at=candles[index].close_time, bars_ago=last_index - index,
                        description=f"price closed below swing low {level:.8g}"))
                    break
    events.sort(key=lambda event: (event.occurred_at, event.level))
    return events


def detect_structure(
    candles: Sequence[OHLCVCandle], *, atr_value: float, left: int = 2, right: int = 2,
    levels: SupportResistance | None = None
) -> MarketStructure:
    """Read higher highs, lower lows, BOS, CHOCH, S/R and supply/demand zones."""
    if len(candles) < 10:
        raise ValueError("at least 10 completed candles are required for structure")
    if atr_value <= 0:
        raise ValueError("atr_value must be positive")
    swings = find_swings(candles, left=left, right=right)
    labels = label_sequence(swings)
    close = float(candles[-1].close)
    last_high = next((swing.price for swing in reversed(swings) if swing.kind == "high"), None)
    last_low = next((swing.price for swing in reversed(swings) if swing.kind == "low"), None)
    bias = _bias_from_sequence(labels, close, last_low, last_high)

    events = _breaks(candles, swings, right=right)
    last_bos: StructureEvent | None = None
    last_choch: StructureEvent | None = None
    prior_direction: str | None = None
    for event in events:
        if prior_direction is not None and event.direction != prior_direction:
            last_choch = StructureEvent(
                kind="CHOCH", direction=event.direction, level=event.level,
                occurred_at=event.occurred_at, bars_ago=event.bars_ago,
                description=f"change of character: {event.description}")
        else:
            last_bos = event
        prior_direction = event.direction
    if last_bos is not None and last_choch is not None and last_choch.occurred_at > last_bos.occurred_at:
        # A fresh change of character is also a break of structure in that direction.
        last_bos = StructureEvent(
            kind="BOS", direction=last_choch.direction, level=last_choch.level,
            occurred_at=last_choch.occurred_at, bars_ago=last_choch.bars_ago,
            description=f"change of character broke structure: {last_choch.description}")

    if levels is None:
        levels = support_resistance(candles)
    demand: list[Zone] = []
    supply: list[Zone] = []
    for swing in reversed(swings):
        if swing.kind == "low" and swing.price < close and len(demand) < 3:
            candle = candles[swing.index]
            demand.append(Zone(kind="demand", low=float(candle.low), high=float(candle.high), origin=swing.time))
        if swing.kind == "high" and swing.price > close and len(supply) < 3:
            candle = candles[swing.index]
            supply.append(Zone(kind="supply", low=float(candle.low), high=float(candle.high), origin=swing.time))

    sequence = tuple(label for label in labels if label in ("HH", "HL", "LH", "LL"))[-6:]
    parts = [f"bias {bias}", f"last labels {', '.join(sequence) or 'none'}"]
    if last_bos is not None:
        parts.append(f"{last_bos.kind} {last_bos.direction} at {last_bos.level:.8g} ({last_bos.bars_ago} bars ago)")
    if last_choch is not None:
        parts.append(f"CHOCH {last_choch.direction} at {last_choch.level:.8g} ({last_choch.bars_ago} bars ago)")
    return MarketStructure(
        swings=swings, sequence=sequence, bias=bias, last_bos=last_bos, last_choch=last_choch,
        supports=levels.supports, resistances=levels.resistances,
        demand_zones=tuple(demand), supply_zones=tuple(supply), summary="; ".join(parts))
