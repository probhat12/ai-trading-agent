"""HTTP adapter for the original GDELT DOC 2.0 article-list API only."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.data.http import retry_after_seconds
from .models import NewsArticle

GDELT_DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
MAX_RECORDS = 75
MAX_RETRIES = 2
MAX_AUTOMATIC_RETRY_AFTER_SECONDS = 60


class NewsProviderError(RuntimeError):
    def __init__(self, error_type: str, *, retry_after_seconds: float | None = None):
        super().__init__(error_type)
        self.error_type = error_type
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True)
class FetchResult:
    articles: tuple[NewsArticle, ...]
    malformed_items: int = 0


def build_query() -> str:
    # A single bounded query covers the initial four tracked assets. Matching and
    # risk classification are performed locally against the returned titles.
    return '(bitcoin OR BTC OR ethereum OR ether OR ETH OR solana OR BNB OR "binance coin")'


def _canonical_url(value: str) -> str:
    parsed = urlsplit(value.strip())
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("invalid article URL")
    host = parsed.hostname.casefold()
    if parsed.port and not ((parsed.scheme.casefold() == "https" and parsed.port == 443) or
                            (parsed.scheme.casefold() == "http" and parsed.port == 80)):
        host = f"{host}:{parsed.port}"
    query = [(key, item) for key, item in parse_qsl(parsed.query, keep_blank_values=True)
             if not key.casefold().startswith("utm_") and key.casefold() not in {"fbclid", "gclid", "mc_cid", "mc_eid"}]
    path = parsed.path or "/"
    if path != "/":
        path = path.rstrip("/")
    return urlunsplit((parsed.scheme.casefold(), host, path, urlencode(sorted(query)), ""))


def _parse_gdelt_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("missing GDELT seendate")
    candidate = value.strip()
    for fmt in ("%Y%m%dT%H%M%SZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            return datetime.strptime(candidate, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("GDELT seendate must be UTC-aware")
    return parsed.astimezone(timezone.utc)


def normalize_article(row: object) -> NewsArticle:
    if not isinstance(row, dict):
        raise ValueError("article row must be an object")
    title = re.sub(r"\s+", " ", str(row.get("title") or "")).strip()
    if not title:
        raise ValueError("article title is missing")
    canonical = _canonical_url(str(row.get("url") or ""))
    # Attribute to the actual article link host; do not trust an unrelated
    # provider-supplied domain string for the publisher label.
    domain = str(urlsplit(canonical).hostname or "").strip().casefold()
    if not domain:
        raise ValueError("publisher domain is missing")
    provider_id = row.get("id") or row.get("documentIdentifier")
    return NewsArticle(
        provider_item_id=str(provider_id)[:500] if provider_id is not None else None,
        canonical_url=canonical, title=title[:1000], publisher_domain=domain,
        gdelt_seen_at=_parse_gdelt_time(row.get("seendate")),
        # DOC 2.0's documented article-list field is seendate (GDELT's observed
        # timestamp), not the publisher's own publication timestamp.
        source_published_at=None,
        source_language=str(row["language"])[:20] if row.get("language") else None,
        source_country=str(row["sourcecountry"])[:10] if row.get("sourcecountry") else None,
        attribution="GDELT Project",
    )


class GDELTDocClient:
    def __init__(self, *, client: httpx.AsyncClient | None = None, sleeper=asyncio.sleep,
                 timeout_seconds: float = 10.0):
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.client = client or httpx.AsyncClient(timeout=timeout_seconds, follow_redirects=True)
        self.owns_client = client is None
        self.sleeper = sleeper

    async def fetch(self, *, lookback_hours: int = 24, max_records: int = MAX_RECORDS) -> FetchResult:
        if not 1 <= lookback_hours <= 72:
            raise ValueError("lookback_hours must be between 1 and 72")
        if not 1 <= max_records <= MAX_RECORDS:
            raise ValueError(f"max_records must be between 1 and {MAX_RECORDS}")
        params = {"query": build_query(), "mode": "ArtList", "format": "json",
                  "timespan": f"{lookback_hours}h", "sort": "DateDesc", "maxrecords": max_records}
        last_error = "ProviderError"
        for attempt in range(MAX_RETRIES + 1):
            try:
                response = await self.client.get(GDELT_DOC_URL, params=params,
                                                 headers={"Accept": "application/json"})
                if response.status_code == 429 or response.status_code >= 500:
                    last_error = "RateLimitError" if response.status_code == 429 else "ProviderHTTPError"
                    fallback = min(30.0, 5.0 * (2 ** attempt))
                    delay = max(5.0, retry_after_seconds(response.headers.get("Retry-After"), fallback))
                    if attempt >= MAX_RETRIES or delay > MAX_AUTOMATIC_RETRY_AFTER_SECONDS:
                        raise NewsProviderError(last_error, retry_after_seconds=delay)
                    await self.sleeper(delay)
                    continue
                if response.status_code >= 400:
                    raise NewsProviderError("ProviderHTTPError")
                try:
                    payload = response.json()
                except (ValueError, UnicodeDecodeError) as exc:
                    raise NewsProviderError("ProviderFormatError") from exc
                if not isinstance(payload, dict) or not isinstance(payload.get("articles"), list):
                    raise NewsProviderError("ProviderFormatError")
                items = []
                malformed = 0
                for row in payload["articles"]:
                    try:
                        items.append(normalize_article(row))
                    except (TypeError, ValueError):
                        malformed += 1
                return FetchResult(tuple(items), malformed)
            except NewsProviderError:
                raise
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                last_error = "ProviderTimeout" if isinstance(exc, httpx.TimeoutException) else "ProviderNetworkError"
                if attempt >= MAX_RETRIES:
                    break
                await self.sleeper(min(30.0, 5.0 * (2 ** attempt)))
        raise NewsProviderError(last_error)

    async def aclose(self) -> None:
        if self.owns_client:
            await self.client.aclose()
