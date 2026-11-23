"""Normalized market candle models and data-quality helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class MarketType(StrEnum):
    CRYPTO = "crypto"
    FOREX = "forex"


_TIMEFRAME_SECONDS: dict[str, int] = {
    "1s": 1,
    "1m": 60,
    "3m": 180,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "8h": 28800,
    "12h": 43200,
    "1d": 86400,
    "3d": 259200,
    "1w": 604800,
}


def timeframe_delta(timeframe: str) -> timedelta:
    try:
        return timedelta(seconds=_TIMEFRAME_SECONDS[timeframe])
    except KeyError as exc:
        raise ValueError(f"Unsupported timeframe: {timeframe}") from exc


class OHLCVCandle(BaseModel):
    """One UTC candle. ``close_time`` is the exclusive end of its interval."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str = Field(min_length=3)
    market_type: MarketType
    timeframe: str
    open_time: datetime
    close_time: datetime
    received_at: datetime
    source: str = Field(min_length=1)
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None = None
    is_closed: bool

    @field_validator("open_time", "close_time", "received_at")
    @classmethod
    def require_aware_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_validator("open", "high", "low", "close", "volume", mode="before")
    @classmethod
    def parse_finite_decimal(cls, value: object) -> Decimal | None:
        if value is None:
            return None
        try:
            result = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("price and volume values must be numeric") from exc
        if not result.is_finite():
            raise ValueError("price and volume values must be finite")
        return result

    @field_validator("timeframe")
    @classmethod
    def validate_timeframe(cls, value: str) -> str:
        timeframe_delta(value)
        return value

    @model_validator(mode="after")
    def validate_ohlcv(self) -> "OHLCVCandle":
        if self.close_time <= self.open_time:
            raise ValueError("close_time must be after open_time")
        if self.close_time != self.open_time + timeframe_delta(self.timeframe):
            raise ValueError("candle timestamps must match timeframe")
        if min(self.open, self.high, self.low, self.close) <= 0:
            raise ValueError("OHLC prices must be positive")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("high must be at least open, close, and low")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("low must be at most open, close, and high")
        if self.volume is not None and self.volume < 0:
            raise ValueError("volume cannot be negative")
        return self

    def is_stale(self, *, now: datetime | None = None, max_age: timedelta) -> bool:
        """Return whether this candle's interval end is older than ``max_age``."""
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            raise ValueError("now must be timezone-aware")
        return current.astimezone(timezone.utc) - self.close_time > max_age


class CandleBatch(BaseModel):
    """Provider response normalized, sorted, de-duplicated, and gap annotated."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    candles: tuple[OHLCVCandle, ...]
    duplicate_count: int = 0
    missing_intervals: tuple[datetime, ...] = ()


def normalize_candles(
    candles: Iterable[OHLCVCandle], *, detect_gaps: bool = True
) -> CandleBatch:
    """Sort by open time and retain the last instance of duplicate intervals.

    Missing intervals are reported, never filled with fabricated candles. Disable
    gap detection for markets with scheduled closures such as spot FX weekends.
    """
    by_open: dict[datetime, OHLCVCandle] = {}
    count = 0
    interval: tuple[str, str, MarketType] | None = None
    for candle in candles:
        current_interval = (candle.symbol, candle.timeframe, candle.market_type)
        if interval is None:
            interval = current_interval
        elif interval != current_interval:
            raise ValueError("a candle batch must contain one symbol and timeframe")
        if candle.open_time in by_open:
            count += 1
        by_open[candle.open_time] = candle

    ordered = tuple(by_open[key] for key in sorted(by_open))
    missing: list[datetime] = []
    if detect_gaps and len(ordered) > 1:
        step = timeframe_delta(ordered[0].timeframe)
        for previous, current in zip(ordered, ordered[1:]):
            expected = previous.open_time + step
            while expected < current.open_time:
                missing.append(expected)
                expected += step
    return CandleBatch(candles=ordered, duplicate_count=count, missing_intervals=tuple(missing))
