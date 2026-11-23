"""Public Binance Spot market-data adapter (no account or trading endpoints)."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Callable
from urllib.parse import quote

import httpx
import websockets

from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles, timeframe_delta
from .errors import ProviderError, StaleDataError
from .http import AsyncJSONClient


REST_URL = "https://data-api.binance.vision/api/v3/klines"
WS_URL = "wss://stream.binance.com:9443/stream"
_SUPPORTED = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "3d", "1w"}
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{4,20}$")


def _utc_from_ms(value: object) -> datetime:
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError) as exc:
        raise ProviderError("invalid Binance timestamp") from exc


def parse_binance_kline(
    row: object,
    *,
    symbol: str,
    timeframe: str,
    received_at: datetime | None = None,
    closed_hint: bool | None = None,
) -> OHLCVCandle:
    if not isinstance(row, (list, tuple)) or len(row) < 6:
        raise ProviderError("invalid Binance kline row")
    opened = _utc_from_ms(row[0])
    delta = timeframe_delta(timeframe)
    observation_time = received_at or datetime.now(timezone.utc)
    closed = closed_hint if closed_hint is not None else (observation_time >= opened + delta)
    try:
        return OHLCVCandle(
            symbol=symbol,
            market_type=MarketType.CRYPTO,
            timeframe=timeframe,
            open_time=opened,
            close_time=opened + delta,
            received_at=received_at or datetime.now(timezone.utc),
            source="binance_spot",
            open=row[1], high=row[2], low=row[3], close=row[4], volume=row[5],
            is_closed=closed,
        )
    except (ValueError, TypeError) as exc:
        raise ProviderError("Binance returned an invalid candle") from exc


class BinanceMarketData:
    def __init__(
        self,
        *,
        http_client: AsyncJSONClient | None = None,
        ws_connect: Callable | None = None,
        base_url: str = REST_URL,
        ws_url: str = WS_URL,
    ) -> None:
        self.http = http_client or AsyncJSONClient()
        self._owns_http = http_client is None
        self.base_url = base_url
        self.ws_connect = ws_connect or websockets.connect
        self.ws_url = ws_url

    async def fetch_klines(
        self,
        symbol: str,
        timeframe: str = "15m",
        *,
        limit: int = 500,
        completed_only: bool = True,
        max_age: timedelta | None = None,
        now: datetime | None = None,
    ) -> CandleBatch:
        normalized = symbol.upper().replace("/", "")
        if not _SYMBOL_RE.fullmatch(normalized):
            raise ValueError("symbol must be a Binance spot symbol such as BTC/USDT")
        if timeframe not in _SUPPORTED:
            raise ValueError(f"unsupported Binance timeframe: {timeframe}")
        if not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        payload = await self.http.get_json(
            self.base_url,
            params={"symbol": normalized, "interval": timeframe, "limit": limit},
        )
        if not isinstance(payload, list):
            raise ProviderError("Binance kline response must be a list")
        display_symbol = symbol.upper().replace("/", "/") if "/" in symbol else _display_symbol(normalized)
        received = now or datetime.now(timezone.utc)
        candles = [
            parse_binance_kline(row, symbol=display_symbol, timeframe=timeframe, received_at=received)
            for row in payload
        ]
        if completed_only:
            candles = [candle for candle in candles if candle.is_closed]
        batch = normalize_candles(candles, detect_gaps=True)
        return check_batch_freshness(batch, max_age=max_age, now=received)

    async def fetch_historical_klines(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        now: datetime | None = None,
    ) -> CandleBatch:
        """Page Binance public Spot klines over ``[start, end)`` without filling gaps."""
        normalized = symbol.upper().replace("/", "")
        if not _SYMBOL_RE.fullmatch(normalized):
            raise ValueError("symbol must be a Binance spot symbol such as BTC/USDT")
        if timeframe not in _SUPPORTED:
            raise ValueError(f"unsupported Binance timeframe: {timeframe}")
        for value, label in ((start, "start"), (end, "end")):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{label} must be timezone-aware")
        start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
        if start >= end:
            raise ValueError("start must be before end")
        step_ms = int(timeframe_delta(timeframe).total_seconds() * 1000)
        cursor_ms = int(start.timestamp() * 1000)
        end_ms = int(end.timestamp() * 1000)
        received = now or datetime.now(timezone.utc)
        candles: list[OHLCVCandle] = []
        while cursor_ms < end_ms:
            payload = await self.http.get_json(
                self.base_url,
                params={"symbol": normalized, "interval": timeframe, "startTime": cursor_ms, "endTime": end_ms - 1, "limit": 1000},
            )
            if not isinstance(payload, list):
                raise ProviderError("Binance historical kline response must be a list")
            if not payload:
                break
            page_opens = []
            for row in payload:
                if not isinstance(row, (list, tuple)) or not row:
                    raise ProviderError("invalid Binance historical kline row")
                opened_ms = int(row[0])
                page_opens.append(opened_ms)
                if cursor_ms <= opened_ms < end_ms:
                    parsed = parse_binance_kline(row, symbol=_display_symbol(normalized), timeframe=timeframe, received_at=received)
                    if parsed.is_closed:
                        candles.append(parsed)
            last_open = max(page_opens)
            next_cursor = last_open + step_ms
            if next_cursor <= cursor_ms:
                raise ProviderError("Binance historical pagination did not advance")
            cursor_ms = next_cursor
            if len(payload) < 1000 or last_open >= end_ms:
                break
        return normalize_candles(candles, detect_gaps=True)

    async def stream_klines(
        self,
        symbols: list[str] | tuple[str, ...],
        timeframe: str = "15m",
        *,
        reconnect: bool = True,
        initial_backoff: float = 1.0,
        max_backoff: float = 30.0,
        stop_event: asyncio.Event | None = None,
    ) -> AsyncIterator[OHLCVCandle]:
        """Yield live kline updates, including explicitly marked open candles.

        Reconnects with exponential backoff. Callers should use ``is_closed`` to
        distinguish confirmed bars from updates to the current bar.
        """
        if timeframe not in _SUPPORTED:
            raise ValueError(f"unsupported Binance timeframe: {timeframe}")
        if not symbols:
            raise ValueError("at least one symbol is required")
        streams = []
        symbols_by_wire: dict[str, str] = {}
        for symbol in symbols:
            normalized = symbol.upper().replace("/", "")
            if not _SYMBOL_RE.fullmatch(normalized):
                raise ValueError(f"invalid Binance spot symbol: {symbol}")
            wire = normalized.lower()
            streams.append(f"{wire}@kline_{timeframe}")
            symbols_by_wire[normalized] = symbol.upper()
        url = f"{self.ws_url}?streams={quote('/'.join(streams), safe='@/') }"
        delay = initial_backoff
        while stop_event is None or not stop_event.is_set():
            try:
                async with self.ws_connect(url, ping_interval=20, ping_timeout=20) as websocket:
                    delay = initial_backoff
                    async for raw in websocket:
                        if stop_event is not None and stop_event.is_set():
                            return
                        try:
                            message = json.loads(raw)
                            data = message.get("data", message)
                            kline = data["k"]
                            wire_symbol = str(data.get("s", kline.get("s", ""))).upper()
                            if wire_symbol not in symbols_by_wire:
                                continue
                            row = [kline.get(key) for key in ("t", "o", "h", "l", "c", "v")]
                            yield parse_binance_kline(
                                row,
                                symbol=symbols_by_wire[wire_symbol],
                                timeframe=timeframe,
                                closed_hint=bool(kline.get("x", False)),
                            )
                        except (KeyError, TypeError, json.JSONDecodeError, ProviderError):
                            # Ignore malformed individual frames; the stream remains usable.
                            continue
                if not reconnect:
                    return
            except (OSError, asyncio.TimeoutError, websockets.exceptions.WebSocketException):
                if not reconnect:
                    raise ProviderError("Binance WebSocket disconnected")
            if stop_event is not None and stop_event.is_set():
                return
            await asyncio.sleep(delay)
            delay = min(max_backoff, max(initial_backoff, delay * 2))

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()


def _display_symbol(symbol: str) -> str:
    # For the standard USDT/USDC/FDUSD quote assets this recovers the common form.
    for quote_asset in ("USDT", "USDC", "FDUSD", "BUSD", "BTC", "ETH", "BNB"):
        if symbol.endswith(quote_asset) and len(symbol) > len(quote_asset):
            return f"{symbol[:-len(quote_asset)]}/{quote_asset}"
    return symbol


def check_batch_freshness(
    batch: CandleBatch,
    *,
    max_age: timedelta | None,
    now: datetime | None = None,
) -> CandleBatch:
    if max_age is None or not batch.candles:
        return batch
    current = now or datetime.now(timezone.utc)
    if batch.candles[-1].is_stale(now=current, max_age=max_age):
        raise StaleDataError(f"latest {batch.candles[-1].symbol} candle is stale")
    return batch
