"""Causal, dependency-light features used by research strategies.

Every array is aligned to the input candle index and only uses information
available at that index. Confirmed swing pivots additionally require
``PIVOT_RIGHT`` later candles, so a pivot is not visible until it is confirmed;
that is a delay, never look-ahead.

These features are descriptive measurements. They are not probabilities and the
raw ``quality`` values in the engines are not calibrated win rates.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass
from datetime import datetime
from statistics import fmean
from typing import Sequence

from app.indicators.technical import atr, bollinger_bands, ema, macd, rsi
from app.models.market import CandleBatch, OHLCVCandle, timeframe_delta

PIVOT_LEFT = 2
PIVOT_RIGHT = 2
VOLUME_LOOKBACK = 20


def _finite(value: float | None) -> float | None:
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _candles(batch_or_candles: CandleBatch | Sequence[OHLCVCandle]) -> tuple[OHLCVCandle, ...]:
    items = batch_or_candles.candles if isinstance(batch_or_candles, CandleBatch) else tuple(batch_or_candles)
    completed = tuple(item for item in items if item.is_closed)
    if any(not item.is_closed for item in items[:-1]):
        raise ValueError("unfinished candle appears before the end of the input")
    if not completed:
        raise ValueError("at least one completed candle is required")
    if list(completed) != sorted(completed, key=lambda item: item.open_time):
        raise ValueError("candles must be sorted by open time")
    if len({item.open_time for item in completed}) != len(completed):
        raise ValueError("candles must not contain duplicate intervals")
    identity = {(item.symbol, item.market_type, item.timeframe) for item in completed}
    if len(identity) != 1:
        raise ValueError("features require one symbol, market and timeframe")
    return completed


def adx(
    candles: Sequence[OHLCVCandle], period: int = 14
) -> tuple[list[float | None], list[float | None], list[float | None]]:
    """Wilder ADX with +DI and -DI, aligned to the input.

    This is the standard directional-movement formulation. It is implemented
    here because the production indicator module intentionally does not include
    ADX.
    """
    if period < 1:
        raise ValueError("period must be positive")
    size = len(candles)
    plus_di: list[float | None] = [None] * size
    minus_di: list[float | None] = [None] * size
    adx_values: list[float | None] = [None] * size
    if size < period + 1:
        return adx_values, plus_di, minus_di

    plus_dm: list[float] = []
    minus_dm: list[float] = []
    true_range: list[float] = []
    for previous, current in zip(candles, candles[1:]):
        high, low = float(current.high), float(current.low)
        previous_high, previous_low, previous_close = (
            float(previous.high), float(previous.low), float(previous.close))
        up = high - previous_high
        down = previous_low - low
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
        true_range.append(max(high - low, abs(high - previous_close), abs(low - previous_close)))

    smoothed_plus = sum(plus_dm[:period])
    smoothed_minus = sum(minus_dm[:period])
    smoothed_tr = sum(true_range[:period])
    dx_values: list[float | None] = []
    for index in range(period, len(plus_dm)):
        if index > period:
            smoothed_plus = smoothed_plus - smoothed_plus / period + plus_dm[index]
            smoothed_minus = smoothed_minus - smoothed_minus / period + minus_dm[index]
            smoothed_tr = smoothed_tr - smoothed_tr / period + true_range[index]
        if smoothed_tr <= 0:
            dx_values.append(None)
            continue
        plus = 100.0 * smoothed_plus / smoothed_tr
        minus = 100.0 * smoothed_minus / smoothed_tr
        # candle index is index + 1 because the first candle has no delta
        plus_di[index + 1] = plus
        minus_di[index + 1] = minus
        total = plus + minus
        dx_values.append(100.0 * abs(plus - minus) / total if total > 0 else None)

    if len(dx_values) < period:
        return adx_values, plus_di, minus_di
    first = sum(value for value in dx_values[:period] if value is not None)
    count = sum(1 for value in dx_values[:period] if value is not None)
    if count == 0:
        return adx_values, plus_di, minus_di
    previous = first / count
    adx_values[period * 2] = previous
    for offset in range(period, len(dx_values)):
        value = dx_values[offset]
        if value is None:
            continue
        previous = (previous * (period - 1) + value) / period
        # dx_values[offset] is the DX of candle offset + period + 1 (the first
        # candle has no delta), so ADX must be aligned to that same index.
        adx_values[offset + period + 1] = previous
    return adx_values, plus_di, minus_di


@dataclass(frozen=True)
class SeriesFeatures:
    candles: tuple[OHLCVCandle, ...]
    ema20: tuple[float | None, ...]
    ema50: tuple[float | None, ...]
    ema200: tuple[float | None, ...]
    rsi14: tuple[float | None, ...]
    macd_line: tuple[float | None, ...]
    macd_signal: tuple[float | None, ...]
    macd_hist: tuple[float | None, ...]
    atr14: tuple[float | None, ...]
    bb_upper: tuple[float | None, ...]
    bb_middle: tuple[float | None, ...]
    bb_lower: tuple[float | None, ...]
    adx14: tuple[float | None, ...]
    plus_di: tuple[float | None, ...]
    minus_di: tuple[float | None, ...]
    relative_volume: tuple[float | None, ...]
    pivot_high: tuple[bool, ...]
    pivot_low: tuple[bool, ...]
    close_times: tuple[datetime, ...]

    def __len__(self) -> int:
        return len(self.candles)

    def at(self, index: int) -> "BarView":
        return BarView(self, index)

    def ready(self, index: int) -> bool:
        values = (self.ema20[index], self.ema50[index], self.ema200[index],
                  self.rsi14[index], self.macd_hist[index], self.atr14[index],
                  self.adx14[index])
        return all(value is not None and math.isfinite(value) for value in values)

    def atr_percentile(self, index: int, lookback: int = 100) -> float | None:
        """Fraction of the trailing ATR values at or below the current ATR."""
        if index < 1 or lookback < 5:
            return None
        window = [value for value in self.atr14[max(0, index - lookback + 1):index + 1] if value is not None]
        if len(window) < max(10, lookback // 2):
            return None
        current = self.atr14[index]
        if current is None:
            return None
        return sum(1 for value in window if value <= current) / len(window)

    def recent_pivots(self, index: int, *, lookback: int = 60) -> tuple[list[float], list[float]]:
        """Confirmed pivot highs/lows visible at ``index``, oldest first."""
        start = max(0, index - lookback)
        highs = [float(self.candles[i].high) for i in range(start, index + 1) if self.pivot_high[i]]
        lows = [float(self.candles[i].low) for i in range(start, index + 1) if self.pivot_low[i]]
        return highs, lows

    def structure(self, index: int, *, lookback: int = 60) -> str:
        """Higher highs/lows vs lower highs/lows using confirmed pivots only."""
        highs, lows = self.recent_pivots(index, lookback=lookback)
        if len(highs) < 2 or len(lows) < 2:
            return "mixed"
        if highs[-1] > highs[-2] and lows[-1] > lows[-2]:
            return "bullish"
        if highs[-1] < highs[-2] and lows[-1] < lows[-2]:
            return "bearish"
        return "mixed"

    def swing_low(self, index: int, *, lookback: int = 60) -> float | None:
        _, lows = self.recent_pivots(index, lookback=lookback)
        return lows[-1] if lows else None

    def swing_high(self, index: int, *, lookback: int = 60) -> float | None:
        highs, _ = self.recent_pivots(index, lookback=lookback)
        return highs[-1] if highs else None

    def range_bounds(self, index: int, *, lookback: int) -> tuple[float, float]:
        start = max(0, index - lookback + 1)
        window = self.candles[start:index + 1]
        return (min(float(item.low) for item in window),
                max(float(item.high) for item in window))

    def htf_index(self, moment: datetime) -> int | None:
        """Most recent higher-timeframe candle whose close is at or before ``moment``."""
        position = bisect_right(self.close_times, moment) - 1
        return position if position >= 0 else None


@dataclass(frozen=True)
class BarView:
    """Read-only convenience accessors for one feature index."""

    features: SeriesFeatures
    index: int

    @property
    def candle(self) -> OHLCVCandle:
        return self.features.candles[self.index]

    @property
    def close(self) -> float:
        return float(self.candle.close)

    @property
    def open(self) -> float:
        return float(self.candle.open)

    @property
    def high(self) -> float:
        return float(self.candle.high)

    @property
    def low(self) -> float:
        return float(self.candle.low)

    @property
    def volume(self) -> float | None:
        return float(self.candle.volume) if self.candle.volume is not None else None

    def value(self, name: str) -> float | None:
        return getattr(self.features, name)[self.index]

    @property
    def ema20(self) -> float | None:
        return self.value("ema20")

    @property
    def ema50(self) -> float | None:
        return self.value("ema50")

    @property
    def ema200(self) -> float | None:
        return self.value("ema200")

    @property
    def rsi14(self) -> float | None:
        return self.value("rsi14")

    @property
    def macd_hist(self) -> float | None:
        return self.value("macd_hist")

    @property
    def atr14(self) -> float | None:
        return self.value("atr14")

    @property
    def adx14(self) -> float | None:
        return self.value("adx14")

    @property
    def relative_volume(self) -> float | None:
        return self.value("relative_volume")

    @property
    def bb_upper(self) -> float | None:
        return self.value("bb_upper")

    @property
    def bb_lower(self) -> float | None:
        return self.value("bb_lower")

    @property
    def bb_middle(self) -> float | None:
        return self.value("bb_middle")

    @property
    def bar_range(self) -> float:
        return self.high - self.low

    @property
    def close_position(self) -> float:
        """Where the close sits inside the bar range (0 = low, 1 = high)."""
        span = self.bar_range
        return (self.close - self.low) / span if span > 0 else 0.5


def build_features(batch_or_candles: CandleBatch | Sequence[OHLCVCandle]) -> SeriesFeatures:
    candles = _candles(batch_or_candles)
    closes = [float(item.close) for item in candles]
    ema20 = ema(closes, 20)
    ema50 = ema(closes, 50)
    ema200 = ema(closes, 200)
    rsi14 = rsi(closes, 14)
    macd_values = macd(closes)
    atr14 = atr(candles, 14)
    bands = bollinger_bands(closes, 20)
    adx14, plus_di, minus_di = adx(candles, 14)

    volumes = [float(item.volume) if item.volume is not None else None for item in candles]
    relative_volume: list[float | None] = [None] * len(candles)
    for index in range(VOLUME_LOOKBACK, len(candles)):
        window = volumes[index - VOLUME_LOOKBACK:index]
        if any(value is None for value in window) or volumes[index] is None:
            continue
        average = fmean(window)  # type: ignore[arg-type]
        relative_volume[index] = (volumes[index] / average) if average > 0 else None  # type: ignore[operator]

    pivot_high = [False] * len(candles)
    pivot_low = [False] * len(candles)
    for index in range(PIVOT_LEFT, len(candles) - PIVOT_RIGHT):
        window = candles[index - PIVOT_LEFT:index + PIVOT_RIGHT + 1]
        high = float(candles[index].high)
        low = float(candles[index].low)
        if high >= max(float(item.high) for item in window):
            pivot_high[index] = True
        if low <= min(float(item.low) for item in window):
            pivot_low[index] = True

    return SeriesFeatures(
        candles=candles,
        ema20=tuple(ema20), ema50=tuple(ema50), ema200=tuple(ema200),
        rsi14=tuple(rsi14),
        macd_line=tuple(value.line if value is not None else None for value in macd_values),
        macd_signal=tuple(value.signal if value is not None else None for value in macd_values),
        macd_hist=tuple(value.histogram if value is not None else None for value in macd_values),
        atr14=tuple(_finite(value) for value in atr14),
        bb_upper=tuple(value.upper if value is not None else None for value in bands),
        bb_middle=tuple(value.middle if value is not None else None for value in bands),
        bb_lower=tuple(value.lower if value is not None else None for value in bands),
        adx14=tuple(_finite(value) for value in adx14),
        plus_di=tuple(_finite(value) for value in plus_di),
        minus_di=tuple(_finite(value) for value in minus_di),
        relative_volume=tuple(relative_volume),
        pivot_high=tuple(pivot_high), pivot_low=tuple(pivot_low),
        close_times=tuple(item.close_time for item in candles),
    )


def resample(candles: Sequence[OHLCVCandle], target: str) -> tuple[OHLCVCandle, ...]:
    """Aggregate completed candles into ``target`` buckets using only closed data.

    The final partial bucket is dropped. This is used to derive a higher
    timeframe from a base series when no native higher-timeframe batch is
    supplied; it never pulls a future base candle into a completed HTF candle.
    """
    if not candles:
        return ()
    source_step = timeframe_delta(candles[0].timeframe)
    target_step = timeframe_delta(target)
    if target_step <= source_step:
        raise ValueError("target timeframe must be larger than the source timeframe")
    if target_step.total_seconds() % source_step.total_seconds():
        raise ValueError("target timeframe must be a multiple of the source timeframe")
    buckets: dict[datetime, list[OHLCVCandle]] = {}
    for candle in candles:
        if not candle.is_closed:
            continue
        epoch = int(candle.open_time.timestamp())
        start = datetime.fromtimestamp(epoch - epoch % int(target_step.total_seconds()), tz=candle.open_time.tzinfo)
        buckets.setdefault(start, []).append(candle)
    output: list[OHLCVCandle] = []
    for start in sorted(buckets):
        rows = buckets[start]
        if rows[0].open_time != start or rows[-1].close_time != start + target_step:
            continue
        if len(rows) != int(target_step / source_step):
            continue
        first, last = rows[0], rows[-1]
        output.append(first.model_copy(update={
            "timeframe": target,
            "close_time": start + target_step,
            "received_at": last.close_time,
            "open": first.open,
            "high": max(item.high for item in rows),
            "low": min(item.low for item in rows),
            "close": last.close,
            "volume": (sum((item.volume for item in rows if item.volume is not None), start=0)
                       if all(item.volume is not None for item in rows) else None),
            "is_closed": True,
        }))
    return tuple(output)
