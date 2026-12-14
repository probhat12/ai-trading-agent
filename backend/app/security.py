"""Per-client API rate limiting.

Login throttling lives with the authentication repository because it must be
persistent across restarts. This module protects the rest of the API from a
single client exhausting provider credits or SQLite write throughput. Counters
are intentionally in-process: the deployment model runs one backend worker, and
the scheduler lease already forbids duplicate background jobs. A multi-worker
deployment should move the counter to a shared store (see docs/DEPLOYMENT.md).
"""
from __future__ import annotations

import os
import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

DEFAULT_LIMIT = 300
DEFAULT_WINDOW_SECONDS = 60.0
MAX_TRACKED_CLIENTS = 10_000


class SlidingWindowLimiter:
    """Bounded, thread-safe sliding-window request counter keyed by client."""

    def __init__(self, limit: int = DEFAULT_LIMIT, window_seconds: float = DEFAULT_WINDOW_SECONDS,
                 *, clock=time.monotonic, max_clients: int = MAX_TRACKED_CLIENTS):
        if limit < 0:
            raise ValueError("rate limit must be nonnegative")
        if window_seconds <= 0:
            raise ValueError("rate-limit window must be positive")
        self.limit = int(limit)
        self.window_seconds = float(window_seconds)
        self.max_clients = int(max_clients)
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def check(self, key: str) -> tuple[bool, int]:
        """Record a request. Returns (allowed, retry_after_seconds)."""
        if self.limit == 0:
            return True, 0
        now = self._clock()
        cutoff = now - self.window_seconds
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self.max_clients:
                    self._prune(now)
                hits = self._hits[key] = []
            while hits and hits[0] <= cutoff:
                hits.pop(0)
            if len(hits) >= self.limit:
                retry = max(1, int(self.window_seconds - (now - hits[0])))
                return False, retry
            hits.append(now)
            return True, 0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        stale = [key for key, hits in self._hits.items() if not hits or hits[-1] <= cutoff]
        for key in stale:
            del self._hits[key]
        # Pathological case: every tracked client is active. Drop the oldest
        # buckets rather than growing without bound.
        if len(self._hits) >= self.max_clients:
            for key in sorted(self._hits, key=lambda item: self._hits[item][0])[:max(1, self.max_clients // 10)]:
                del self._hits[key]


def configured_limit() -> int:
    # Disabled by default for local development and tests; production startup
    # refuses to run without an explicit positive limit (see app.main).
    raw = os.getenv("API_RATE_LIMIT_PER_MINUTE", "0").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise RuntimeError("API_RATE_LIMIT_PER_MINUTE must be an integer.") from exc
    if value < 0:
        raise RuntimeError("API_RATE_LIMIT_PER_MINUTE must be zero or positive.")
    return value


def require_production_rate_limit() -> int:
    """Fail closed when production has no API limit configured."""
    limit = configured_limit()
    if os.getenv("APP_ENV", "development").casefold() == "production" and limit == 0:
        raise RuntimeError("Production requires a positive API_RATE_LIMIT_PER_MINUTE.")
    return limit


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Apply a per-address limit to every API request; zero disables it."""

    def __init__(self, app, *, limit: int | None = None, window_seconds: float | None = None):
        super().__init__(app)
        self.limiter = SlidingWindowLimiter(
            configured_limit() if limit is None else limit,
            window_seconds or DEFAULT_WINDOW_SECONDS)

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        address = request.client.host if request.client else "unknown"
        allowed, retry_after = self.limiter.check(address)
        if not allowed:
            return JSONResponse(
                {"detail": "Too many requests. Slow down and retry later."},
                status_code=429, headers={"Retry-After": str(retry_after)})
        response = await call_next(request)
        response.headers.setdefault("X-RateLimit-Limit", str(self.limiter.limit))
        return response
