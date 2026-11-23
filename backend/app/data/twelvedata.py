"""Twelve Data forex time-series adapter.

The provider requires a user-supplied API key. Its FX candles are provider quotes,
not an executable broker bid/ask feed; candle volume is unavailable and remains None.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx

from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles, timeframe_delta
from .errors import ProviderError, RateLimitError
from .http import AsyncJSONClient
from .binance import check_batch_freshness


TIME_SERIES_URL = "https://api.twelvedata.com/time_series"
_TIMEFRAMES = {"1m": "1min", "5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1day", "1w": "1week"}


def parse_twelvedata_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ProviderError("invalid Twelve Data timestamp") from exc
    # Requests explicitly specify timezone=UTC. Provider values without an offset
    # therefore refer to UTC, rather than host-local time.
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class TwelveDataForex:
    def __init__(
        self,
        api_key: str | None = None,
        *,
        http_client: AsyncJSONClient | None = None,
        base_url: str = TIME_SERIES_URL,
    ) -> None:
        self.api_key = api_key or os.getenv("TWELVEDATA_API_KEY")
        if not self.api_key:
            raise ValueError("Twelve Data requires TWELVEDATA_API_KEY")
        self.http = http_client or AsyncJSONClient()
        self._owns_http = http_client is None
        self.base_url = base_url

    async def fetch_candles(
        self,
        symbol: str,
        timeframe: str = "15m",
        *,
        outputsize: int = 100,
        completed_only: bool = True,
        max_age: timedelta | None = None,
        now: datetime | None = None,
        start_at: datetime | None = None,
        end_at: datetime | None = None,
    ) -> CandleBatch:
        if timeframe not in _TIMEFRAMES:
            raise ValueError(f"unsupported Twelve Data timeframe: {timeframe}")
        normalized = symbol.upper().replace("_", "/")
        parts = normalized.split("/")
        if len(parts) != 2 or any(len(part) != 3 or not part.isalpha() for part in parts):
            raise ValueError("forex symbol must be a currency pair such as EUR/USD")
        if not 1 <= outputsize <= 5000:
            raise ValueError("outputsize must be between 1 and 5000")
        if (start_at is None) != (end_at is None):
            raise ValueError("start_at and end_at must be provided together")
        params = {"symbol": normalized, "interval": _TIMEFRAMES[timeframe], "timezone": "UTC"}
        if start_at is not None and end_at is not None:
            for value, label in ((start_at, "start_at"), (end_at, "end_at")):
                if value.tzinfo is None or value.utcoffset() is None:
                    raise ValueError(f"{label} must be timezone-aware")
            start_at, end_at = start_at.astimezone(timezone.utc), end_at.astimezone(timezone.utc)
            if start_at >= end_at:
                raise ValueError("start_at must be before end_at")
            # Date bounds select the range; outputsize would truncate the result.
            params["start_date"] = start_at.strftime("%Y-%m-%d %H:%M:%S")
            params["end_date"] = end_at.strftime("%Y-%m-%d %H:%M:%S")
        else:
            params["outputsize"] = outputsize
        payload = await self.http.get_json(
            self.base_url,
            params=params,
            headers={"Authorization": f"apikey {self.api_key}"},
        )
        if payload.get("code") == 429:
            raise RateLimitError(f"Twelve Data rate limit: {payload.get('message', 'quota exceeded')}")
        if payload.get("status") == "error" or not isinstance(payload.get("values"), list):
            message = payload.get("message", "unexpected Twelve Data response")
            raise ProviderError(f"Twelve Data error: {message}")
        received = now or datetime.now(timezone.utc)
        candles: list[OHLCVCandle] = []
        delta = timeframe_delta(timeframe)
        for row in payload["values"]:
            if not isinstance(row, dict):
                raise ProviderError("invalid Twelve Data candle")
            opened = parse_twelvedata_time(row.get("datetime"))
            if start_at is not None and end_at is not None and not (start_at <= opened < end_at):
                continue
            closed = received >= opened + delta
            if completed_only and not closed:
                continue
            try:
                candles.append(
                    OHLCVCandle(
                        symbol=normalized,
                        market_type=MarketType.FOREX,
                        timeframe=timeframe,
                        open_time=opened,
                        close_time=opened + delta,
                        received_at=received,
                        source="twelvedata_fx",
                        open=row["open"], high=row["high"], low=row["low"], close=row["close"],
                        # FX has no centralized traded volume; do not infer it.
                        volume=Decimal(str(row["volume"])) if row.get("volume") not in (None, "") else None,
                        is_closed=closed,
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderError("Twelve Data returned an invalid candle") from exc
        # FX has weekend/holiday closures, so do not flag non-trading gaps as missing.
        batch = normalize_candles(candles, detect_gaps=False)
        return check_batch_freshness(batch, max_age=max_age, now=received)

    async def fetch_historical_candles(
        self, symbol: str, timeframe: str, start: datetime, end: datetime, *, now: datetime | None = None
    ) -> CandleBatch:
        """Fetch provider-bounded forex candles for the UTC range ``[start, end)``."""
        return await self.fetch_candles(
            symbol, timeframe, outputsize=5000, completed_only=True, now=now,
            start_at=start, end_at=end,
        )

    async def aclose(self) -> None:
        if self._owns_http:
            await self.http.aclose()
