"""Common read-only interface for perpetual-futures exchange adapters."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, ClassVar, Sequence

from app.models.market import MarketType, OHLCVCandle

from ..gateway import ProviderGateway
from ..models import (
    Contract, ContractStatus, ContractType, MarginType, OrderBookSummary, PerpExchange,
    PerpTicker, contract_id_for,
)


def safe_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    except (TypeError, ValueError):
        return None


def ms_to_utc(value: Any) -> datetime | None:
    number = safe_float(value)
    if number is None or number <= 0:
        return None
    # Some endpoints return seconds, most return milliseconds.
    seconds = number / 1000.0 if number > 10_000_000_000 else number
    try:
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def summarize_orderbook(
    exchange: PerpExchange,
    contract_id: str,
    native_symbol: str,
    bids: Sequence[tuple[float, float]],
    asks: Sequence[tuple[float, float]],
    *,
    band_bps: float,
    source_timestamp: datetime | None,
    fetched_at: datetime,
) -> OrderBookSummary:
    missing: list[str] = []
    best_bid = max((price for price, size in bids if price > 0 and size > 0), default=None)
    best_ask = min((price for price, size in asks if price > 0 and size > 0), default=None)
    if best_bid is None:
        missing.append("best_bid")
    if best_ask is None:
        missing.append("best_ask")
    mid = (best_bid + best_ask) / 2 if best_bid and best_ask else None
    spread_bps = ((best_ask - best_bid) / mid * 10_000.0) if mid and best_ask and best_bid else None
    if mid is None:
        missing.extend(["spread_bps", "bid_depth_usd", "ask_depth_usd", "imbalance"])
        return OrderBookSummary(
            exchange=exchange, contract_id=contract_id, native_symbol=native_symbol,
            best_bid=best_bid, best_ask=best_ask, mid_price=None, spread_bps=None,
            bid_depth_usd=None, ask_depth_usd=None, depth_band_bps=band_bps,
            imbalance=None, source_timestamp=source_timestamp, fetched_at=fetched_at,
            missing_fields=sorted(set(missing)),
        )
    floor = mid * (1.0 - band_bps / 10_000.0)
    ceiling = mid * (1.0 + band_bps / 10_000.0)
    bid_depth = sum(price * size for price, size in bids if floor <= price <= mid)
    ask_depth = sum(price * size for price, size in asks if mid <= price <= ceiling)
    total = bid_depth + ask_depth
    imbalance = (bid_depth - ask_depth) / total if total > 0 else None
    if imbalance is None:
        missing.append("imbalance")
    return OrderBookSummary(
        exchange=exchange, contract_id=contract_id, native_symbol=native_symbol,
        best_bid=best_bid, best_ask=best_ask, mid_price=mid, spread_bps=spread_bps,
        bid_depth_usd=bid_depth, ask_depth_usd=ask_depth, depth_band_bps=band_bps,
        imbalance=imbalance, source_timestamp=source_timestamp, fetched_at=fetched_at,
        missing_fields=sorted(set(missing)),
    )


def build_candle(
    *,
    symbol: str, timeframe: str, open_time: datetime, delta: timedelta,
    open_: Any, high: Any, low: Any, close: Any, volume: Any,
    source: str, received_at: datetime, is_closed: bool | None = None,
) -> OHLCVCandle:
    close_time = open_time + delta
    closed = close_time <= received_at if is_closed is None else is_closed
    return OHLCVCandle(
        symbol=symbol, market_type=MarketType.CRYPTO, timeframe=timeframe,
        open_time=open_time, close_time=close_time, received_at=received_at,
        source=source, open=open_, high=high, low=low, close=close, volume=volume,
        is_closed=closed,
    )


TIMEFRAME_DELTAS: dict[str, timedelta] = {
    "1m": timedelta(minutes=1), "5m": timedelta(minutes=5), "15m": timedelta(minutes=15),
    "30m": timedelta(minutes=30), "1h": timedelta(hours=1), "4h": timedelta(hours=4),
    "1d": timedelta(days=1),
}


class PerpProvider:
    exchange: PerpExchange
    capabilities: ClassVar[dict[str, str]] = {}
    limitations: ClassVar[list[str]] = []
    contracts_url: str = ""

    def __init__(self, gateway: ProviderGateway) -> None:
        self.gateway = gateway

    async def discover_contracts(self) -> list[Contract]:
        raise NotImplementedError

    async def fetch_tickers(self) -> list[PerpTicker]:
        raise NotImplementedError

    async def fetch_candles(self, native_symbol: str, timeframe: str = "1h", limit: int = 100) -> list[OHLCVCandle]:
        raise NotImplementedError

    async def fetch_order_book(self, native_symbol: str, limit: int = 20,
                               band_bps: float = 50.0) -> OrderBookSummary:
        raise NotImplementedError

    async def fetch_funding_history(self, native_symbol: str, limit: int = 100) -> list[dict[str, Any]]:
        return []

    async def fetch_funding_rate(self, native_symbol: str) -> dict[str, Any] | None:
        return None

    async def fetch_open_interest(self, native_symbol: str) -> dict[str, Any] | None:
        return None

    async def fetch_open_interest_history(self, native_symbol: str, days: int = 8) -> list[float] | None:
        return None

    async def fetch_liquidations(self, native_symbol: str, limit: int = 100) -> dict[str, Any] | None:
        return None

    async def fetch_volume_baseline(self, native_symbol: str, days: int = 7,
                                    now: datetime | None = None) -> float | None:
        """Average completed daily quote volume for the prior ``days`` days."""
        try:
            candles = await self.fetch_candles(native_symbol, "1d", limit=days + 2)
        except Exception:
            return None
        current = now or datetime.now(timezone.utc)
        completed = [c for c in candles if c.is_closed and c.close_time <= current]
        # Drop the most recent completed day if it overlaps the rolling 24h ticker window.
        completed = completed[:-1] if len(completed) > 1 else []
        sample = completed[-days:]
        values: list[float] = []
        for candle in sample:
            if candle.volume is None:
                continue
            values.append(float(candle.close) * float(candle.volume))
        if not values:
            return None
        return sum(values) / len(values)

    async def aclose(self) -> None:
        await self.gateway.aclose()
