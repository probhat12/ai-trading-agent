"""Validated read-only Binance Spot 24-hour ticker snapshots."""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .errors import ProviderError
from .http import AsyncJSONClient

TICKER_24HR_URL = "https://data-api.binance.vision/api/v3/ticker/24hr"
_SYMBOL = re.compile(r"^[A-Z0-9]{4,20}$")


def _number(value: Any, field: str, *, positive: bool = False, nonnegative: bool = False) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ProviderError(f"invalid Binance {field}") from exc
    if not parsed.is_finite() or (positive and parsed <= 0) or (nonnegative and parsed < 0):
        raise ProviderError(f"invalid Binance {field}")
    result = float(parsed)
    if not math.isfinite(result):
        raise ProviderError(f"invalid Binance {field}")
    return result


@dataclass(frozen=True)
class BinanceTickerSnapshot:
    exchange_symbol: str
    last_price: float
    price_change_24h: float | None
    price_change_percent_24h: float | None
    high_24h: float | None
    low_24h: float | None
    base_volume_24h: float | None
    quote_volume_24h: float | None
    provider_timestamp: datetime
    fetched_at: datetime
    # Best bid/ask from the same 24-hour ticker row. They are optional because
    # the fields are not guaranteed for every symbol.
    bid_price: float | None = None
    ask_price: float | None = None


def parse_ticker(row: object, *, expected_symbol: str, fetched_at: datetime | None = None) -> BinanceTickerSnapshot:
    if not isinstance(row, dict) or row.get("symbol") != expected_symbol:
        raise ProviderError("Binance returned a mismatched ticker symbol")
    observed = (fetched_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        close_time = int(row["closeTime"])
        if close_time <= 0:
            raise ValueError("nonpositive close time")
        provider_time = datetime.fromtimestamp(close_time / 1000, tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ProviderError("invalid Binance close timestamp") from exc
    if provider_time > observed + timedelta(seconds=60):
        raise ProviderError("Binance close timestamp is unexpectedly in the future")
    price = _number(row.get("lastPrice"), "last price", positive=True)
    if price is None:
        raise ProviderError("missing Binance last price")
    high = _number(row.get("highPrice"), "24-hour high", positive=True)
    low = _number(row.get("lowPrice"), "24-hour low", positive=True)
    if high is not None and low is not None and high < low:
        raise ProviderError("invalid Binance 24-hour range")
    return BinanceTickerSnapshot(
        exchange_symbol=expected_symbol,
        last_price=price,
        price_change_24h=_number(row.get("priceChange"), "price change"),
        price_change_percent_24h=_number(row.get("priceChangePercent"), "price change percentage"),
        high_24h=high,
        low_24h=low,
        base_volume_24h=_number(row.get("volume"), "base volume", nonnegative=True),
        quote_volume_24h=_number(row.get("quoteVolume"), "quote volume", nonnegative=True),
        provider_timestamp=provider_time,
        fetched_at=observed,
        bid_price=_number(row.get("bidPrice"), "bid price", positive=True),
        ask_price=_number(row.get("askPrice"), "ask price", positive=True),
    )


class BinanceSpotSnapshots:
    """Batch adapter isolated from candle access and exchange account APIs."""

    MAX_BATCH = 20

    def __init__(self, *, http_client: AsyncJSONClient | None = None, url: str = TICKER_24HR_URL):
        # Let the shared cache layer publish a retry cooldown instead of holding
        # a worker lease while sleeping through a provider Retry-After window.
        self.http = http_client or AsyncJSONClient(timeout=8.0, max_retries=0)
        self._owns_http = http_client is None
        self.url = url

    async def fetch(self, symbols: list[str], *, now: datetime | None = None) -> dict[str, BinanceTickerSnapshot]:
        normalized = list(dict.fromkeys(symbol.upper() for symbol in symbols))
        if not normalized or len(normalized) > self.MAX_BATCH:
            raise ValueError(f"Binance snapshot batches must contain 1 to {self.MAX_BATCH} symbols")
        if any(not _SYMBOL.fullmatch(symbol) for symbol in normalized):
            raise ValueError("invalid Binance Spot symbol")
        payload = await self.http.get_json(
            self.url,
            params={"symbols": json.dumps(normalized, separators=(",", ":"))},
        )
        if not isinstance(payload, list):
            raise ProviderError("Binance ticker response must be an array")
        fetched_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        result: dict[str, BinanceTickerSnapshot] = {}
        requested = set(normalized)
        for row in payload:
            symbol = row.get("symbol") if isinstance(row, dict) else None
            if symbol not in requested or symbol in result:
                raise ProviderError("Binance ticker response contained an unexpected or duplicate symbol")
            result[symbol] = parse_ticker(row, expected_symbol=symbol, fetched_at=fetched_at)
        # Binance can omit a symbol that ceased trading between pair verification
        # and this request; callers treat it as missing instead of fabricating data.
        return result

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()
