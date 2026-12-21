"""Verified, dependency-light technical indicators over normalized candles.

EMA uses an SMA seed followed by the standard recursive smoothing factor 2/(N+1).
RSI and ATR use Wilder smoothing. Bollinger standard deviation is population
standard deviation (ddof=0). Outputs are descriptive measurements, not forecasts.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import sqrt
from statistics import fmean
from datetime import datetime
from typing import Sequence

from app.models.market import CandleBatch, MarketType, OHLCVCandle


@dataclass(frozen=True)
class MACD:
    line: float
    signal: float
    histogram: float


@dataclass(frozen=True)
class BollingerBands:
    lower: float
    middle: float
    upper: float


@dataclass(frozen=True)
class VolumeAnalysis:
    latest_volume: float
    average_volume: float
    relative_volume: float
    reliable: bool


@dataclass(frozen=True)
class SupportResistance:
    supports: tuple[float, ...]
    resistances: tuple[float, ...]

    @property
    def nearest_support(self) -> float | None:
        return self.supports[0] if self.supports else None

    @property
    def nearest_resistance(self) -> float | None:
        return self.resistances[0] if self.resistances else None


@dataclass(frozen=True)
class IndicatorSnapshot:
    ema20: float
    ema50: float
    ema200: float
    rsi14: float
    macd: MACD
    atr14: float
    atr_percent: float
    bollinger: BollingerBands
    volume: VolumeAnalysis | None
    support_resistance: SupportResistance
    candle_count: int
    latest_close: float
    latest_close_time: datetime
    source: str


class _CandleWindowKey:
    """Identity-based key for an immutable candle sequence.

    Hashing every candle model on each cache lookup is expensive. The key keeps
    a strong reference to the tuple so element ids cannot be reused while the
    key is in the cache. Equal windows can be separate tuple objects that share
    the same immutable candle instances.
    """

    __slots__ = ("candles", "_hash")

    def __init__(self, candles: tuple[OHLCVCandle, ...]) -> None:
        self.candles = candles
        if candles:
            self._hash = hash((id(candles[0]), id(candles[-1]), len(candles)))
        else:
            self._hash = hash((0, 0, 0))

    def __hash__(self) -> int:
        return self._hash

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _CandleWindowKey):
            return NotImplemented
        if self.candles is other.candles:
            return True
        if len(self.candles) != len(other.candles):
            return False
        return all(left is right for left, right in zip(self.candles, other.candles))


def _period(period: int) -> None:
    if period < 1:
        raise ValueError("period must be positive")


def ema(values: Sequence[float], period: int) -> list[float | None]:
    """SMA-seeded EMA, aligned to the input with None during warmup."""
    _period(period)
    result: list[float | None] = [None] * len(values)
    if len(values) < period:
        return result
    seed = fmean(float(value) for value in values[:period])
    result[period - 1] = seed
    multiplier = 2.0 / (period + 1)
    previous = seed
    for index in range(period, len(values)):
        previous = (float(values[index]) - previous) * multiplier + previous
        result[index] = previous
    return result


def rsi(values: Sequence[float], period: int = 14) -> list[float | None]:
    """Wilder RSI, with a neutral value of 50 when there is no movement."""
    _period(period)
    result: list[float | None] = [None] * len(values)
    if len(values) <= period:
        return result
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values, values[1:]):
        change = float(current) - float(previous)
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = fmean(gains[:period])
    avg_loss = fmean(losses[:period])

    def value(gain: float, loss: float) -> float:
        if gain == 0.0 and loss == 0.0:
            return 50.0
        if loss == 0.0:
            return 100.0
        if gain == 0.0:
            return 0.0
        relative_strength = gain / loss
        return 100.0 - 100.0 / (1.0 + relative_strength)

    result[period] = value(avg_gain, avg_loss)
    for change_index in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[change_index]) / period
        avg_loss = (avg_loss * (period - 1) + losses[change_index]) / period
        result[change_index + 1] = value(avg_gain, avg_loss)
    return result


def macd(
    values: Sequence[float], fast: int = 12, slow: int = 26, signal_period: int = 9
) -> list[MACD | None]:
    """MACD line, signal line, and histogram, aligned with the input."""
    _period(fast)
    _period(slow)
    _period(signal_period)
    if fast >= slow:
        raise ValueError("fast period must be less than slow period")
    fast_values = ema(values, fast)
    slow_values = ema(values, slow)
    line: list[float | None] = [
        (a - b) if a is not None and b is not None else None
        for a, b in zip(fast_values, slow_values)
    ]
    first_valid = next((i for i, value in enumerate(line) if value is not None), None)
    if first_valid is None:
        return [None] * len(values)
    valid_line = [float(value) for value in line[first_valid:] if value is not None]
    signal_values = ema(valid_line, signal_period)
    result: list[MACD | None] = [None] * len(values)
    for offset, line_value in enumerate(valid_line):
        signal_value = signal_values[offset]
        if signal_value is not None:
            absolute = first_valid + offset
            result[absolute] = MACD(
                line=line_value,
                signal=signal_value,
                histogram=line_value - signal_value,
            )
    return result


def _true_ranges(candles: Sequence[OHLCVCandle]) -> list[float]:
    if not candles:
        return []
    highs = [float(candle.high) for candle in candles]
    lows = [float(candle.low) for candle in candles]
    closes = [float(candle.close) for candle in candles]
    result: list[float] = [highs[0] - lows[0]]
    append = result.append
    abs_ = abs
    max_ = max
    for index in range(1, len(highs)):
        high, low, previous_close = highs[index], lows[index], closes[index - 1]
        append(max_(high - low, abs_(high - previous_close), abs_(low - previous_close)))
    return result


def atr(candles: Sequence[OHLCVCandle], period: int = 14) -> list[float | None]:
    """Wilder ATR using high-low for the first true range."""
    _period(period)
    ranges = _true_ranges(candles)
    result: list[float | None] = [None] * len(ranges)
    if len(ranges) < period:
        return result
    previous = fmean(ranges[:period])
    result[period - 1] = previous
    for index in range(period, len(ranges)):
        previous = (previous * (period - 1) + ranges[index]) / period
        result[index] = previous
    return result


def _atr_last(candles: Sequence[OHLCVCandle], period: int = 14) -> float | None:
    """Return only the final Wilder ATR with the same arithmetic as ``atr``."""
    _period(period)
    count = len(candles)
    if count < period:
        return None
    highs = [float(candle.high) for candle in candles]
    lows = [float(candle.low) for candle in candles]
    closes = [float(candle.close) for candle in candles]
    first: list[float] = [highs[0] - lows[0]]
    append = first.append
    for index in range(1, period):
        high, low, previous_close = highs[index], lows[index], closes[index - 1]
        append(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    previous = fmean(first)
    for index in range(period, count):
        high, low, previous_close = highs[index], lows[index], closes[index - 1]
        current = max(high - low, abs(high - previous_close), abs(low - previous_close))
        previous = (previous * (period - 1) + current) / period
    return previous


def _atr_tail(
    candles: Sequence[OHLCVCandle], period: int = 14, window: int = 100
) -> list[float]:
    """Return the final ``window`` non-None ATR values with the same arithmetic as ``atr``."""
    _period(period)
    count = len(candles)
    if count < period:
        return []
    highs = [float(candle.high) for candle in candles]
    lows = [float(candle.low) for candle in candles]
    closes = [float(candle.close) for candle in candles]
    first: list[float] = [highs[0] - lows[0]]
    append_first = first.append
    for index in range(1, period):
        high, low, previous_close = highs[index], lows[index], closes[index - 1]
        append_first(max(high - low, abs(high - previous_close), abs(low - previous_close)))
    previous = fmean(first)
    start = count - window
    values: list[float] = []
    append_value = values.append
    if period - 1 >= start:
        append_value(previous)
    for index in range(period, count):
        high, low, previous_close = highs[index], lows[index], closes[index - 1]
        current = max(high - low, abs(high - previous_close), abs(low - previous_close))
        previous = (previous * (period - 1) + current) / period
        if index >= start:
            append_value(previous)
    return values


def bollinger_bands(
    values: Sequence[float], period: int = 20, deviations: float = 2.0
) -> list[BollingerBands | None]:
    _period(period)
    if deviations <= 0:
        raise ValueError("deviations must be positive")
    result: list[BollingerBands | None] = [None] * len(values)
    for index in range(period - 1, len(values)):
        window = [float(x) for x in values[index - period + 1:index + 1]]
        middle = fmean(window)
        variance = fmean((value - middle) ** 2 for value in window)
        width = deviations * sqrt(variance)
        result[index] = BollingerBands(lower=middle - width, middle=middle, upper=middle + width)
    return result


def support_resistance(
    candles: Sequence[OHLCVCandle], *, left_bars: int = 2, right_bars: int = 2, max_levels: int = 20
) -> SupportResistance:
    """Confirmed local swing lows/highs, ordered nearest-first around last close.

    A pivot needs ``right_bars`` later completed candles; the current candle is
    never used as an unconfirmed pivot. Repeated/nearby pivots are not clustered.
    """
    if left_bars < 1 or right_bars < 1 or max_levels < 1:
        raise ValueError("pivot windows and max_levels must be positive")
    lows = [float(item.low) for item in candles]
    highs = [float(item.high) for item in candles]
    supports: list[float] = []
    resistances: list[float] = []
    end = len(candles) - right_bars
    if left_bars == 2 and right_bars == 2:
        for index in range(2, end):
            low = lows[index]
            high = highs[index]
            if (low <= lows[index - 2] and low <= lows[index - 1]
                    and low <= lows[index + 1] and low <= lows[index + 2]):
                supports.append(low)
            if (high >= highs[index - 2] and high >= highs[index - 1]
                    and high >= highs[index + 1] and high >= highs[index + 2]):
                resistances.append(high)
    else:
        for index in range(left_bars, end):
            start = index - left_bars
            stop = index + right_bars + 1
            low = lows[index]
            high = highs[index]
            if low == min(lows[start:stop]):
                supports.append(low)
            if high == max(highs[start:stop]):
                resistances.append(high)
    price = float(candles[-1].close) if candles else 0.0
    below = sorted({level for level in supports if level < price}, reverse=True)[:max_levels]
    above = sorted({level for level in resistances if level > price})[:max_levels]
    return SupportResistance(supports=tuple(below), resistances=tuple(above))


def volume_analysis(candles: Sequence[OHLCVCandle], *, lookback: int = 20) -> VolumeAnalysis | None:
    """Relative volume only when all recent volume samples are present and sourced
    from a provider with explicit exchange-traded quantity (currently Binance Spot).
    Forex turnover is decentralized and providers generally omit central volume.
    """
    if lookback < 1:
        raise ValueError("lookback must be positive")
    if len(candles) < lookback + 1:
        return None
    sample = candles[-(lookback + 1):]
    if any(item.volume is None for item in sample):
        return None
    traded_volume_sources = {
        "binance_spot", "binance_perp", "bybit_perp", "okx_perp", "hyperliquid_perp",
    }
    if any(item.source not in traded_volume_sources or item.market_type != MarketType.CRYPTO
           for item in sample):
        return None
    volumes = [float(item.volume) for item in sample if item.volume is not None]
    average = fmean(volumes[:-1])
    latest = volumes[-1]
    relative = latest / average if average > 0 else 0.0
    return VolumeAnalysis(latest_volume=latest, average_volume=average, relative_volume=relative, reliable=True)


def _indicator_candles(candles: Sequence[OHLCVCandle] | CandleBatch) -> tuple[OHLCVCandle, ...]:
    items = candles.candles if isinstance(candles, CandleBatch) else tuple(candles)
    if not items:
        raise ValueError("at least one completed candle is required")
    completed = items if items[-1].is_closed else items[:-1]
    if not completed:
        raise ValueError("at least one completed candle is required")
    first_symbol = completed[0].symbol
    first_market = completed[0].market_type
    first_timeframe = completed[0].timeframe
    unfinished = identity_bad = unsorted = duplicate = False
    previous_open = None
    for item in completed:
        if not item.is_closed:
            unfinished = True
        if (item.symbol != first_symbol or item.market_type != first_market
                or item.timeframe != first_timeframe):
            identity_bad = True
        open_time = item.open_time
        if previous_open is not None:
            if open_time < previous_open:
                unsorted = True
            elif open_time == previous_open:
                duplicate = True
        previous_open = open_time
    if unfinished:
        raise ValueError("unfinished candle appears before the end of the input")
    if identity_bad:
        raise ValueError("indicator input must use one symbol, market, and timeframe")
    if unsorted:
        raise ValueError("indicator candles must be sorted by open time")
    if duplicate:
        raise ValueError("indicator candles must not contain duplicate intervals")
    return completed


def _ema_last(values: Sequence[float], period: int) -> float | None:
    """Return only the final SMA-seeded EMA with the same arithmetic as ``ema``."""
    _period(period)
    if len(values) < period:
        return None
    previous = fmean(float(value) for value in values[:period])
    multiplier = 2.0 / (period + 1)
    for index in range(period, len(values)):
        previous = (float(values[index]) - previous) * multiplier + previous
    return previous


def _rsi_last(values: Sequence[float], period: int = 14) -> float | None:
    """Return only the final Wilder RSI using the same arithmetic as ``rsi``."""
    _period(period)
    if len(values) <= period:
        return None
    gains: list[float] = []
    losses: list[float] = []
    for previous, current in zip(values[:period + 1], values[1:period + 1]):
        change = float(current) - float(previous)
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = fmean(gains)
    avg_loss = fmean(losses)
    for index in range(period + 1, len(values)):
        change = float(values[index]) - float(values[index - 1])
        gain = change if change > 0.0 else 0.0
        loss = -change if change < 0.0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_gain == 0.0 and avg_loss == 0.0:
        return 50.0
    if avg_loss == 0.0:
        return 100.0
    if avg_gain == 0.0:
        return 0.0
    relative_strength = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + relative_strength)


def _macd_last(
    values: Sequence[float], fast: int = 12, slow: int = 26, signal_period: int = 9
) -> MACD | None:
    """Return only the final MACD reading with the same arithmetic as ``macd``."""
    _period(fast)
    _period(slow)
    _period(signal_period)
    if fast >= slow:
        raise ValueError("fast period must be less than slow period")
    if len(values) < slow:
        return None
    fast_multiplier = 2.0 / (fast + 1)
    slow_multiplier = 2.0 / (slow + 1)
    fast_previous = fmean(float(value) for value in values[:fast])
    slow_previous = fmean(float(value) for value in values[:slow])
    for index in range(fast, slow - 1):
        fast_previous = (float(values[index]) - fast_previous) * fast_multiplier + fast_previous
    line: list[float] = []
    append = line.append
    for index in range(slow - 1, len(values)):
        fast_previous = (float(values[index]) - fast_previous) * fast_multiplier + fast_previous
        if index > slow - 1:
            slow_previous = (float(values[index]) - slow_previous) * slow_multiplier + slow_previous
        append(fast_previous - slow_previous)
    if len(line) < signal_period:
        return None
    signal_previous = fmean(line[:signal_period])
    signal_multiplier = 2.0 / (signal_period + 1)
    for index in range(signal_period, len(line)):
        signal_previous = (line[index] - signal_previous) * signal_multiplier + signal_previous
    line_last = line[-1]
    return MACD(line=line_last, signal=signal_previous, histogram=line_last - signal_previous)


def _bollinger_last(
    values: Sequence[float], period: int = 20, deviations: float = 2.0
) -> BollingerBands | None:
    """Return only the final Bollinger band with the same arithmetic as the series."""
    _period(period)
    if deviations <= 0:
        raise ValueError("deviations must be positive")
    if len(values) < period:
        return None
    window = [float(x) for x in values[len(values) - period:]]
    middle = fmean(window)
    variance = fmean((value - middle) ** 2 for value in window)
    width = deviations * sqrt(variance)
    return BollingerBands(lower=middle - width, middle=middle, upper=middle + width)


def analyze_candles(
    candles: Sequence[OHLCVCandle] | CandleBatch, *, minimum_bars: int = 200
) -> IndicatorSnapshot:
    items = _indicator_candles(candles)
    if len(items) < minimum_bars:
        raise ValueError(f"insufficient completed candles: need {minimum_bars}, received {len(items)}")
    closes = [float(item.close) for item in items]
    ema20 = _ema_last(closes, 20)
    ema50 = _ema_last(closes, 50)
    ema200 = _ema_last(closes, 200)
    rsi_value = _rsi_last(closes, 14)
    macd_value = _macd_last(closes)
    atr_value = _atr_last(items, 14)
    bands = _bollinger_last(closes, 20)
    if any(value is None for value in (ema20, ema50, ema200, rsi_value, macd_value, atr_value, bands)):
        raise ValueError("indicator warmup is incomplete")
    assert isinstance(macd_value, MACD) and isinstance(bands, BollingerBands)
    return IndicatorSnapshot(
        ema20=float(ema20), ema50=float(ema50), ema200=float(ema200),
        rsi14=float(rsi_value), macd=macd_value, atr14=float(atr_value),
        atr_percent=float(atr_value) / closes[-1] if closes[-1] else 0.0,
        bollinger=bands, volume=volume_analysis(items),
        support_resistance=support_resistance(items), candle_count=len(items),
        latest_close=closes[-1], latest_close_time=items[-1].close_time,
        source=items[-1].source,
    )
