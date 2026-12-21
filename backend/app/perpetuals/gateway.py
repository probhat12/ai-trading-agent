"""Per-exchange request gateway: TTL cache, single-flight dedupe, rate limit, retry.

Each exchange has one gateway. Duplicate concurrent requests share one HTTP call.
Rate limits are enforced per exchange before every request. Retries are bounded
and respect Retry-After (capped). No API keys are read or sent.
"""
from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from app.data.errors import ProviderError, RateLimitError
from app.data.http import retry_after_seconds


@dataclass(frozen=True)
class RateLimit:
    requests_per_minute: int
    min_interval_seconds: float = 0.0
    max_retries: int = 2
    retry_backoff_cap: float = 4.0


class ProviderGateway:
    def __init__(
        self,
        exchange: str,
        *,
        rate_limit: RateLimit,
        client: httpx.AsyncClient | None = None,
        timeout: float = 10.0,
        clock: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self.exchange = exchange
        self.rate_limit = rate_limit
        self.client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        self.clock = clock or time.monotonic
        self._sleep = sleep or asyncio.sleep
        self._cache: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Task] = {}
        self._rate_lock = asyncio.Lock()
        self._recent: deque[float] = deque()
        self._last_request_at = -10**9
        self._last_attempt_at: datetime | None = None
        self._last_success_at: datetime | None = None
        self._last_error_type: str | None = None
        self._requests = 0
        self._cache_hits = 0
        self._coalesced = 0
        self._rate_limited = 0

    @property
    def last_attempt_at(self) -> datetime | None:
        return self._last_attempt_at

    @property
    def last_success_at(self) -> datetime | None:
        return self._last_success_at

    @property
    def last_error_type(self) -> str | None:
        return self._last_error_type

    def stats(self) -> dict[str, Any]:
        return {
            "requests": self._requests,
            "cache_hits": self._cache_hits,
            "coalesced": self._coalesced,
            "rate_limited": self._rate_limited,
            "last_attempt_at": self._last_attempt_at,
            "last_success_at": self._last_success_at,
            "last_error_type": self._last_error_type,
        }

    async def _acquire(self) -> None:
        async with self._rate_lock:
            now = self.clock()
            wait = max(0.0, self._last_request_at + self.rate_limit.min_interval_seconds - now)
            # Keep the sliding window strictly below the per-minute allowance.
            window = 60.0
            while self._recent and now - self._recent[0] >= window:
                self._recent.popleft()
            if len(self._recent) >= self.rate_limit.requests_per_minute:
                wait = max(wait, window - (now - self._recent[0]) + 0.001)
            if wait > 0:
                await self._sleep(wait)
                now = self.clock()
                while self._recent and now - self._recent[0] >= window:
                    self._recent.popleft()
            self._last_request_at = now
            self._recent.append(now)
            self._requests += 1

    async def _request_once(self, method: str, url: str, *, params: dict | None, body: dict | None) -> Any:
        await self._acquire()
        response = await self.client.request(method, url, params=params, json=body)
        if response.status_code in (418, 429):
            hint = retry_after_seconds(response.headers.get("Retry-After"), 0.0)
            raise RateLimitError(f"{self.exchange} rate limited request ({response.status_code})",
                                 retry_after=hint)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, (dict, list)):
            raise ProviderError(f"{self.exchange} response must be JSON object or array")
        return payload

    async def _fetch(self, method: str, url: str, params: dict | None, body: dict | None) -> Any:
        last_error: Exception | None = None
        started = self.clock()
        for attempt in range(self.rate_limit.max_retries + 1):
            self._last_attempt_at = datetime.now(timezone.utc)
            try:
                payload = await asyncio.wait_for(
                    self._request_once(method, url, params=params, body=body),
                    timeout=10.0 + self.rate_limit.retry_backoff_cap)
                self._last_success_at = datetime.now(timezone.utc)
                self._last_error_type = None
                return payload
            except RateLimitError as exc:
                self._rate_limited += 1
                self._last_error_type = type(exc).__name__
                if attempt >= self.rate_limit.max_retries:
                    raise
                delay = min(self.rate_limit.retry_backoff_cap,
                            exc.retry_after if exc.retry_after and exc.retry_after > 0
                            else 0.5 * 2**attempt + random.random() * 0.05)
                await self._sleep(delay)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError,
                    asyncio.TimeoutError) as exc:
                last_error = exc
                self._last_error_type = type(exc).__name__
                if attempt < self.rate_limit.max_retries:
                    await self._sleep(min(self.rate_limit.retry_backoff_cap,
                                          0.5 * 2**attempt + random.random() * 0.05))
            except httpx.HTTPStatusError as exc:
                self._last_error_type = f"HTTP{exc.response.status_code}"
                raise ProviderError(f"{self.exchange} HTTP error {exc.response.status_code}") from exc
            except ValueError as exc:
                self._last_error_type = type(exc).__name__
                raise ProviderError(f"{self.exchange} returned invalid JSON") from exc
            if self.clock() - started > 45.0:
                break
        raise ProviderError(f"{self.exchange} request failed after retries") from last_error

    async def request_json(
        self, method: str, url: str, *, params: dict | None = None, body: dict | None = None,
        ttl_seconds: float, cache_key: str | None = None,
    ) -> Any:
        import json
        key = cache_key or f"{method}:{url}:{json.dumps(params or body or {}, sort_keys=True, default=str)}"
        now = self.clock()
        cached = self._cache.get(key)
        if cached is not None and now < cached[0]:
            self._cache_hits += 1
            return cached[1]
        active = self._inflight.get(key)
        if active is not None and not active.done():
            self._coalesced += 1
            return await asyncio.shield(active)
        task = asyncio.create_task(self._fetch(method, url, params, body))
        self._inflight[key] = task
        try:
            payload = await asyncio.shield(task)
        finally:
            if self._inflight.get(key) is task:
                self._inflight.pop(key, None)
        self._cache[key] = (self.clock() + max(0.0, ttl_seconds), payload)
        return payload

    async def get_json(self, url: str, *, params: dict | None = None, ttl_seconds: float,
                       cache_key: str | None = None) -> Any:
        return await self.request_json("GET", url, params=params, ttl_seconds=ttl_seconds,
                                       cache_key=cache_key)

    async def post_json(self, url: str, *, body: dict, ttl_seconds: float,
                        cache_key: str | None = None) -> Any:
        return await self.request_json("POST", url, body=body, ttl_seconds=ttl_seconds,
                                       cache_key=cache_key)

    async def aclose(self) -> None:
        if self._owns_client:
            await self.client.aclose()
