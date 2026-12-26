"""Multi-timeframe reading: 4H direction, 1H structure, 15M entry context.

The 4H series is built by aggregating completed 1H candles into real UTC
calendar buckets (00:00, 04:00, 08:00, 12:00, 16:00, 20:00). No provider
request is added and no candle is invented: a bucket becomes one 4H candle only
when all four hourly candles of that bucket are present and closed. Partial
buckets are dropped, so the 4H reading does not change with the hour a scan runs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Sequence

from app.analysis.structure import MarketStructure, detect_structure
from app.indicators.technical import IndicatorSnapshot, _atr_last, ema
from app.models.market import OHLCVCandle


@dataclass(frozen=True)
class TimeframeView:
    timeframe: str
    bias: str  # bullish | bearish | range
    trend: str  # bullish | bearish | mixed | insufficient
    latest_close: float
    structure: MarketStructure | None
    summary: str


@dataclass(frozen=True)
class MultiTimeframe:
    higher: TimeframeView
    primary: TimeframeView
    entry: TimeframeView
    alignment: str  # aligned_bullish | aligned_bearish | partial_bullish | partial_bearish | conflict | mixed
    conflicts: tuple[str, ...]
    summary: str


def _calendar_bucket(open_time: datetime, span: timedelta) -> datetime:
    """Start of the real UTC bucket that contains ``open_time``.

    Buckets are counted from the Unix epoch, so a 4H span always starts at
    00:00, 04:00, 08:00, 12:00, 16:00 or 20:00 UTC.
    """
    seconds = int(span.total_seconds())
    if seconds <= 0:
        raise ValueError("aggregation span must be positive")
    start = int(open_time.astimezone(timezone.utc).timestamp()) // seconds * seconds
    return datetime.fromtimestamp(start, tz=timezone.utc)


def aggregate_candles(candles: Sequence[OHLCVCandle], factor: int, timeframe: str) -> tuple[OHLCVCandle, ...]:
    """Merge ``factor`` completed candles into calendar-aligned higher candles.

    For 1H candles and a factor of 4 this yields real UTC 4H candles. A bucket
    is emitted only when every candle of the bucket exists, is closed, comes
    from one source, and starts at its expected offset. An incomplete bucket —
    for example the newest 4H candle of a scan that runs at 10:15 — is dropped
    instead of being built from a partial group.
    """
    if factor < 2:
        raise ValueError("aggregation factor must be at least 2")
    if not candles:
        return ()
    step = timedelta(seconds=int((candles[0].close_time - candles[0].open_time).total_seconds()))
    if step <= timedelta(0):
        raise ValueError("candles must have a positive interval")
    span = step * factor
    buckets: dict[datetime, list[OHLCVCandle]] = {}
    for candle in candles:
        buckets.setdefault(_calendar_bucket(candle.open_time, span), []).append(candle)
    merged: list[OHLCVCandle] = []
    for start, bucket in sorted(buckets.items()):
        group = sorted(bucket, key=lambda candle: candle.open_time)
        if len(group) != factor:
            continue
        if any(not candle.is_closed for candle in group):
            continue
        if len({candle.source for candle in group}) != 1:
            continue
        if any(candle.open_time != start + step * index for index, candle in enumerate(group)):
            continue
        if group[-1].close_time != start + span:
            continue
        volumes = [candle.volume for candle in group]
        merged.append(OHLCVCandle(
            symbol=group[0].symbol, market_type=group[0].market_type, timeframe=timeframe,
            open_time=start, close_time=start + span,
            received_at=max(candle.received_at for candle in group), source=group[0].source,
            open=group[0].open, high=max(candle.high for candle in group),
            low=min(candle.low for candle in group), close=group[-1].close,
            volume=(sum(volumes) if all(value is not None for value in volumes) else None),  # type: ignore[arg-type]
            is_closed=True,
        ))
    return tuple(merged)


def _structure(
    candles: Sequence[OHLCVCandle], timeframe: str, *, snapshot: IndicatorSnapshot | None = None
) -> tuple[MarketStructure | None, float]:
    if len(candles) < 12:
        return None, 0.0
    if snapshot is not None:
        atr_value = snapshot.atr14
    else:
        atr_last = _atr_last(candles, 14)
        if atr_last is None:
            atr_value = sum(float(candle.high) - float(candle.low) for candle in candles[-14:]) / max(1, len(candles[-14:]))
        else:
            atr_value = atr_last
    if atr_value <= 0:
        return None, 0.0
    levels = snapshot.support_resistance if snapshot is not None else None
    return detect_structure(candles, atr_value=atr_value, levels=levels), atr_value


def build_view(
    candles: Sequence[OHLCVCandle], timeframe: str, *, snapshot: IndicatorSnapshot | None = None
) -> TimeframeView:
    close = float(candles[-1].close)
    structure, _ = _structure(candles, timeframe, snapshot=snapshot)
    if snapshot is not None:
        fast, medium = snapshot.ema20, snapshot.ema50
    else:
        closes = [float(candle.close) for candle in candles]
        fast, medium = ema(closes, 20)[-1], ema(closes, 50)[-1]
    if fast is None or medium is None:
        trend = "insufficient"
    elif fast > medium and close > medium:
        trend = "bullish"
    elif fast < medium and close < medium:
        trend = "bearish"
    else:
        trend = "mixed"
    bias = structure.bias if structure is not None else "range"
    summary = (f"{timeframe} bias {bias}, trend {trend}, close {close:.8g}"
               + (f"; {structure.summary}" if structure is not None else "; not enough candles for structure"))
    return TimeframeView(timeframe=timeframe, bias=bias, trend=trend, latest_close=close,
                         structure=structure, summary=summary)


def analyze_timeframes(
    *, hourly: Sequence[OHLCVCandle], fifteen_minute: Sequence[OHLCVCandle], four_hour: Sequence[OHLCVCandle],
    hourly_snapshot: IndicatorSnapshot | None = None,
    fifteen_minute_snapshot: IndicatorSnapshot | None = None
) -> MultiTimeframe:
    higher = build_view(four_hour, "4h") if len(four_hour) >= 12 else TimeframeView(
        "4h", "range", "insufficient", float(hourly[-1].close) if hourly else 0.0, None,
        "4h history is too short to read structure; the higher-timeframe view is not claimed")
    primary = build_view(hourly, "1h", snapshot=hourly_snapshot)
    entry = build_view(fifteen_minute, "15m", snapshot=fifteen_minute_snapshot)

    conflicts: list[str] = []
    if higher.bias != "range" and primary.bias != "range" and higher.bias != primary.bias:
        conflicts.append(f"4h bias is {higher.bias} while 1h bias is {primary.bias}")
    if primary.bias != "range" and entry.bias != "range" and primary.bias != entry.bias:
        conflicts.append(f"1h bias is {primary.bias} while 15m bias is {entry.bias}")

    if higher.bias == primary.bias == entry.bias and higher.bias != "range":
        alignment = f"aligned_{higher.bias}"
    elif conflicts:
        alignment = "conflict"
    elif higher.bias != "range" and primary.bias == higher.bias:
        alignment = f"partial_{higher.bias}"
    elif primary.bias != "range" and entry.bias == primary.bias:
        alignment = f"partial_{primary.bias}"
    else:
        alignment = "mixed"

    summary = (f"{alignment}: 4h {higher.bias}, 1h {primary.bias}, 15m {entry.bias}"
               + (f"; conflicts: {'; '.join(conflicts)}" if conflicts else "; no timeframe conflict detected"))
    return MultiTimeframe(higher=higher, primary=primary, entry=entry, alignment=alignment,
                          conflicts=tuple(conflicts), summary=summary)
