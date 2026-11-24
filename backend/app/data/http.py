"""Small async HTTP helper with bounded retry and Retry-After support."""

from __future__ import annotations

import asyncio
import random
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

import httpx

from .errors import ProviderError, RateLimitError


def retry_after_seconds(value: str | None, fallback: float) -> float:
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            try:
                deadline = parsedate_to_datetime(value)
                if deadline.tzinfo is None:
                    deadline = deadline.replace(tzinfo=timezone.utc)
                return max(0.0, (deadline - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                pass
    return fallback


class AsyncJSONClient:
    def __init__(
        self,
        *,
        timeout: float = 10.0,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
        backoff_cap: float = 8.0,
    ) -> None:
        self.client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        self.max_retries = max_retries
        self.backoff_cap = backoff_cap

    async def get_json(
        self, url: str, *, params: dict[str, object], headers: dict[str, str] | None = None
    ) -> dict | list:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await self.client.get(url, params=params, headers=headers)
                if response.status_code in (418, 429):
                    if attempt >= self.max_retries:
                        retry_after = retry_after_seconds(response.headers.get("Retry-After"), 0.0)
                        raise RateLimitError(f"provider rate limited request ({response.status_code})", retry_after=retry_after)
                    delay = retry_after_seconds(
                        response.headers.get("Retry-After"),
                        min(self.backoff_cap, 0.5 * 2**attempt) + random.random() * 0.1,
                    )
                    await asyncio.sleep(delay)
                    continue
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, (dict, list)):
                    raise ProviderError("provider response must be a JSON object or array")
                return payload
            except RateLimitError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = exc
            except httpx.HTTPStatusError as exc:
                raise ProviderError(f"provider HTTP error {exc.response.status_code}") from exc
            except ValueError as exc:
                raise ProviderError("provider returned invalid JSON") from exc
            if attempt < self.max_retries:
                await asyncio.sleep(min(self.backoff_cap, 0.5 * 2**attempt) + random.random() * 0.1)
        raise ProviderError("market-data request failed after retries") from last_error

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()
