"""Intraday pump/dump measurement and structural reversal validation.

All values come from completed candles that already exist. A large price move
alone is never treated as a reversal: a bearish SHORT after a pump (or a
bullish LONG after a dump) also needs a recent structure break in the reversal
direction plus a price confirmation. The opportunity risk gate still runs
after this check.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Sequence

from app.analysis.structure import MarketStructure
from app.models.market import OHLCVCandle


def closed_candles(candles: Sequence[OHLCVCandle]) -> list[OHLCVCandle]:
    return sorted((c for c in candles if c.is_closed), key=lambda c: c.open_time)


def compute_intraday_change_percent(candles: Sequence[OHLCVCandle], *, hours: int = 4) -> float | None:
    """Percent change over the last ``hours`` completed 1h candles.

    The reference is the close ``hours`` bars before the latest completed bar,
    so the value measures the whole recent intraday window, not one bar only.
    """
    ordered = closed_candles(candles)
    if len(ordered) < 2:
        return None
    window = min(max(1, int(hours)), len(ordered) - 1)
    reference = float(ordered[-1 - window].close)
    latest = float(ordered[-1].close)
    if reference <= 0:
        return None
    return (latest / reference - 1.0) * 100.0


def detect_reversal_evidence(
    ordered: Sequence[OHLCVCandle], structure: MarketStructure, *, direction: str,
    max_bars_ago: int = 24,
) -> dict[str, Any]:
    """Require a recent structure break and a price confirmation in ``direction``.

    ``direction`` is ``"bearish"`` for a SHORT after a pump and ``"bullish"`` for
    a LONG after a dump. A move alone cannot satisfy both requirements.
    """
    evidence: list[str] = []
    events = [event for event in (structure.last_bos, structure.last_choch)
              if event is not None and event.direction == direction
              and event.bars_ago <= max_bars_ago]
    if events:
        evidence.append(f"{direction}_structure_break")
    highs = [swing.price for swing in structure.swings if swing.kind == "high"]
    lows = [swing.price for swing in structure.swings if swing.kind == "low"]
    last = ordered[-1]
    open_, high, low, close = (float(last.open), float(last.high),
                               float(last.low), float(last.close))
    candle_range = high - low
    price_confirmation = False
    if direction == "bearish":
        if len(highs) >= 2 and highs[-1] < highs[-2]:
            evidence.append("lower_high")
            price_confirmation = True
        if candle_range > 0 and close < open_ and (high - max(open_, close)) >= 0.5 * candle_range:
            evidence.append("bearish_rejection_candle")
            price_confirmation = True
        if lows and close < lows[-1]:
            evidence.append("close_below_recent_swing_low")
            price_confirmation = True
    else:
        if len(lows) >= 2 and lows[-1] > lows[-2]:
            evidence.append("higher_low")
            price_confirmation = True
        if candle_range > 0 and close > open_ and (min(open_, close) - low) >= 0.5 * candle_range:
            evidence.append("bullish_rejection_candle")
            price_confirmation = True
        if highs and close > highs[-1]:
            evidence.append("close_above_recent_swing_high")
            price_confirmation = True
    structural_break = bool(events)
    return {
        "confirmed": bool(structural_break and price_confirmation),
        "structural_break": structural_break,
        "price_confirmation": price_confirmation,
        "evidence": evidence,
    }


def classify_exhaustion(
    ordered: Sequence[OHLCVCandle],
    structure: MarketStructure,
    *,
    price_change_24h_percent: float | None,
    intraday_change_percent: float | None,
    pump_threshold_percent: float = 10.0,
    intraday_threshold_percent: float = 5.0,
    max_reversal_bars: int = 24,
) -> dict[str, Any]:
    """Classify a large move as pump/dump exhaustion or a move without reversal.

    A 24h move at or above ``pump_threshold_percent`` or a recent intraday move
    at or above ``intraday_threshold_percent`` marks a pump (or dump in the
    opposite direction). The exhaustion state only names a reversal candidate
    when structural reversal evidence is confirmed.
    """
    side: str | None = None
    if price_change_24h_percent is not None and price_change_24h_percent >= pump_threshold_percent:
        side = "pump"
    elif price_change_24h_percent is not None and price_change_24h_percent <= -pump_threshold_percent:
        side = "dump"
    elif intraday_change_percent is not None and intraday_change_percent >= intraday_threshold_percent:
        side = "pump"
    elif intraday_change_percent is not None and intraday_change_percent <= -intraday_threshold_percent:
        side = "dump"
    if side is None:
        return {"pump": False, "dump": False, "reversal_confirmed": False,
                "evidence": [], "state": None}
    direction = "bearish" if side == "pump" else "bullish"
    reversal = detect_reversal_evidence(ordered, structure, direction=direction,
                                        max_bars_ago=max_reversal_bars)
    if side == "pump":
        state = ("pump_exhaustion_reversal_candidate" if reversal["confirmed"]
                 else "pump_without_structural_reversal")
    else:
        state = ("dump_reversal_candidate" if reversal["confirmed"]
                 else "dump_without_structural_reversal")
    return {"pump": side == "pump", "dump": side == "dump",
            "reversal_confirmed": reversal["confirmed"],
            "evidence": reversal["evidence"], "state": state}
