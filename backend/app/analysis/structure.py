"""Deterministic market-structure reading from completed candles.

Structure is measured, never predicted. Every level, break and zone below comes
from candle highs, lows and closes that already exist. Nothing here places an
order or claims a probability.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from app.indicators.technical import support_resistance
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
    found: list[Swing] = []
    for index in range(left, len(candles) - right):
        window = candles[index - left:index + right + 1]
        low = float(candles[index].low)
        high = float(candles[index].high)
        if low == min(float(item.low) for item in window):
            found.append(Swing(index=index, time=candles[index].close_time, price=low, kind="low"))
        if high == max(float(item.high) for item in window):
            found.append(Swing(index=index, time=candles[index].close_time, price=high, kind="high"))
    found.sort(key=lambda swing: (swing.index, swing.kind))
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
    broken: set[tuple[str, float]] = set()
    pending = [swing for swing in swings]
    for index in range(len(candles)):
        close = float(candles[index].close)
        for swing in pending:
            if index <= swing.index + right:
                continue
            key = (swing.kind, swing.price)
            if key in broken:
                continue
            if swing.kind == "high" and close > swing.price:
                broken.add(key)
                events.append(StructureEvent(
                    kind="BOS", direction="bullish", level=swing.price,
                    occurred_at=candles[index].close_time, bars_ago=len(candles) - 1 - index,
                    description=f"price closed above swing high {swing.price:.8g}"))
            elif swing.kind == "low" and close < swing.price:
                broken.add(key)
                events.append(StructureEvent(
                    kind="BOS", direction="bearish", level=swing.price,
                    occurred_at=candles[index].close_time, bars_ago=len(candles) - 1 - index,
                    description=f"price closed below swing low {swing.price:.8g}"))
    events.sort(key=lambda event: (event.occurred_at, event.level))
    return events


def detect_structure(
    candles: Sequence[OHLCVCandle], *, atr_value: float, left: int = 2, right: int = 2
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
