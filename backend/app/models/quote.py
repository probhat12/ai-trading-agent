"""Normalized spot/forex quote model shared by both market-data providers.

A quote is *not* an executable price. It is the latest provider value with the
provider source, provider timestamp, local receipt time, and an explicit
freshness status. Constructing a ``live`` quote requires a price and forbids the
stale flag, so a stale price can never be labelled live by accident.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.market import MarketType


class QuoteStatus(StrEnum):
    LIVE = "live"
    STALE = "stale"
    UNAVAILABLE = "unavailable"


class Quote(BaseModel):
    """One normalized provider quote.

    ``price``/``bid``/``ask`` are ``None`` when the provider did not supply
    them; they are never inferred. An ``unavailable`` quote carries
    ``is_stale=True`` because no current value is available.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol: str = Field(min_length=3)
    market: MarketType
    price: float | None = None
    bid: float | None = None
    ask: float | None = None
    change_pct: float | None = None
    source: str = Field(min_length=1)
    timestamp: datetime | None = None
    received_at: datetime | None = None
    is_stale: bool
    status: QuoteStatus
    reason: str | None = None

    @field_validator("timestamp", "received_at")
    @classmethod
    def require_aware_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("quote timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)

    @field_validator("price", "bid", "ask", mode="before")
    @classmethod
    def validate_positive_price(cls, value: object) -> float | None:
        if value is None:
            return None
        try:
            parsed = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("quote prices must be numeric") from exc
        if not math.isfinite(parsed) or parsed <= 0:
            raise ValueError("quote prices must be finite and positive")
        return parsed

    @field_validator("change_pct", mode="before")
    @classmethod
    def validate_change(cls, value: object) -> float | None:
        if value is None:
            return None
        try:
            parsed = float(value)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("quote change percentage must be numeric") from exc
        if not math.isfinite(parsed):
            raise ValueError("quote change percentage must be finite")
        return parsed

    @model_validator(mode="after")
    def validate_freshness(self) -> "Quote":
        if self.status is QuoteStatus.LIVE:
            if self.is_stale:
                raise ValueError("a live quote cannot be marked stale")
            if self.price is None:
                raise ValueError("a live quote requires a price")
        elif self.status is QuoteStatus.STALE:
            if not self.is_stale or self.price is None:
                raise ValueError("a stale quote requires a price and the stale flag")
        elif not self.is_stale:
            raise ValueError("an unavailable quote cannot be presented as live")
        if self.bid is not None and self.ask is not None and self.ask < self.bid:
            raise ValueError("quote ask cannot be below its bid")
        return self
