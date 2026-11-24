"""Validated news records and conservative service configuration."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator


class NewsCategory(StrEnum):
    SECURITY_INCIDENT = "security_incident"
    EXCHANGE_DISRUPTION = "exchange_disruption"
    INSOLVENCY_LIQUIDITY = "insolvency_liquidity"
    REGULATORY_LEGAL = "regulatory_legal"
    STABLECOIN_RISK = "stablecoin_risk"
    NETWORK_OUTAGE = "network_outage"
    TOKEN_SUPPLY_GOVERNANCE = "token_supply_governance"
    LISTING_DELISTING = "listing_delisting"
    BROAD_MARKET = "broad_market"
    UNCLASSIFIED = "unclassified"


class Importance(StrEnum):
    ROUTINE = "routine"
    NOTABLE = "notable"
    MAJOR = "major"


class MarketRisk(StrEnum):
    UNKNOWN = "unknown"
    LOW = "low"
    ELEVATED = "elevated"
    HIGH = "high"
    CRITICAL = "critical"


class FreshnessStatus(StrEnum):
    FRESH = "fresh"
    STALE = "stale"


class EvidenceStatus(StrEnum):
    SINGLE_SOURCE = "single_source"
    RELATED = "related"
    DISPUTED = "disputed"
    CONFLICTING = "conflicting"


class ProviderAvailability(StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"


class NewsArticle(BaseModel):
    """Permitted normalized article metadata; never contains article body text."""
    model_config = ConfigDict(frozen=True, extra="forbid")
    provider_item_id: str | None = Field(default=None, max_length=500)
    canonical_url: str = Field(min_length=8, max_length=2048)
    title: str = Field(min_length=1, max_length=1000)
    publisher_domain: str = Field(min_length=1, max_length=255)
    gdelt_seen_at: datetime
    source_published_at: datetime | None = None
    source_language: str | None = Field(default=None, max_length=20)
    source_country: str | None = Field(default=None, max_length=10)
    attribution: str = "GDELT Project"

    @field_validator("canonical_url")
    @classmethod
    def require_http_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("article URL must be an absolute HTTP(S) URL")
        return value

    @field_validator("gdelt_seen_at", "source_published_at")
    @classmethod
    def aware_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("news timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class NewsSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    refresh_interval_seconds: int = Field(default=300, ge=60, le=86400)
    lookback_hours: int = Field(default=24, ge=1, le=72)
    stale_after_hours: int = Field(default=24, ge=1, le=720)

    @classmethod
    def from_env(cls) -> "NewsSettings":
        raw_enabled = os.getenv("NEWS_INTELLIGENCE_ENABLED", "false").strip().casefold()
        if raw_enabled not in {"true", "false"}:
            raise ValueError("NEWS_INTELLIGENCE_ENABLED must be 'true' or 'false'")
        try:
            interval = int(os.getenv("NEWS_REFRESH_INTERVAL_SECONDS", "300"))
            lookback = int(os.getenv("NEWS_LOOKBACK_HOURS", "24"))
            stale = int(os.getenv("NEWS_STALE_AFTER_HOURS", "24"))
        except ValueError as exc:
            raise ValueError("news interval settings must be integers") from exc
        return cls(enabled=raw_enabled == "true", refresh_interval_seconds=interval,
                   lookback_hours=lookback, stale_after_hours=stale)


class AssetMatch(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    instrument_id: str
    symbol: str
    matched_phrase: str
    evidence: str
    rule_confidence: float = Field(ge=0, le=1)


class NewsAssessment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    category: NewsCategory
    importance: Importance
    market_risk: MarketRisk
    rationale: str
    rule_confidence: float = Field(ge=0, le=1)


class NewsEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    news_id: str
    provider: str = "gdelt_doc2"
    attribution: str = "GDELT Project"
    title: str
    original_url: str
    publisher_domain: str
    source_published_at: datetime | None = None
    timestamp_provenance: str
    gdelt_seen_at: datetime
    collected_at: datetime
    source_language: str | None = None
    source_country: str | None = None
    category: NewsCategory
    importance: Importance
    market_risk: MarketRisk
    rationale: str
    rule_confidence: float
    freshness_status: FreshnessStatus
    evidence_status: EvidenceStatus
    event_group_id: str | None = None
    assets: tuple[AssetMatch, ...] = ()


class NewsProviderStatus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    provider: str = "gdelt_doc2"
    enabled: bool
    availability: ProviderAvailability
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    cached_item_count: int = 0
    result_age_seconds: float | None = None
    last_error_type: str | None = None
    next_request_at: datetime | None = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
