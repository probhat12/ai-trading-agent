"""Normalized, source-attributed read-only perpetual whale intelligence records."""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator, model_validator


class WhaleExchange(StrEnum):
    HYPERLIQUID = "hyperliquid"
    LIGHTER = "lighter"


class WhaleEventKind(StrEnum):
    TRADE = "trade"
    POSITION_INCREASE = "position_increase"
    POSITION_REDUCTION = "position_reduction"
    LIQUIDATION = "liquidation"


class WhaleQuality(StrEnum):
    EXCHANGE_REPORTED = "exchange_reported"
    DERIVED_FROM_EXECUTION = "derived_from_execution"
    UNCERTAIN = "uncertain"


class WhaleAvailability(StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"
    DISABLED = "disabled"
    NOT_CONFIGURED = "not_configured"


class TrackedWallet(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    wallet_id: str
    exchange: WhaleExchange
    address: str
    label: str | None = Field(default=None, max_length=100)
    active: bool = True
    first_seen_at: datetime
    last_seen_at: datetime


class WhaleEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    event_id: str = Field(min_length=1, max_length=500)
    exchange: WhaleExchange
    event_kind: WhaleEventKind
    wallet: str | None = Field(default=None, max_length=160)
    instrument: str = Field(min_length=1, max_length=100)
    direction: Literal["long", "short", "buy", "sell"] | None = None
    executed_size: float | None = Field(default=None, gt=0)
    position_size: float | None = Field(default=None, ge=0)
    position_change: float | None = None
    price: float | None = Field(default=None, gt=0)
    notional_usd: float | None = Field(default=None, ge=0)
    occurred_at: datetime
    observed_at: datetime
    source: str = Field(min_length=1, max_length=300)
    source_reference: str | None = Field(default=None, max_length=500)
    quality: WhaleQuality
    alert: bool = False
    alert_reason: str | None = Field(default=None, max_length=300)
    repeat_count: int = Field(default=1, ge=1)
    details: dict[str, str | int | float | bool | None] = Field(default_factory=dict)

    @field_validator("occurred_at", "observed_at")
    @classmethod
    def aware_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("whale event timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class WhalePosition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    exchange: WhaleExchange
    wallet: str
    instrument: str
    direction: Literal["long", "short"]
    size: float = Field(gt=0)
    entry_price: float | None = Field(default=None, gt=0)
    mark_price: float | None = Field(default=None, gt=0)
    notional_usd: float | None = Field(default=None, ge=0)
    leverage: float | None = Field(default=None, ge=0)
    estimated_margin_usd: float | None = Field(default=None, ge=0)
    size_tier: str | None = None
    observed_at: datetime
    source: str
    verified: Literal[True] = True

    @field_validator("observed_at")
    @classmethod
    def aware_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("position timestamp must be timezone-aware")
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def _fill_position_tier(self):
        if self.size_tier is None:
            object.__setattr__(self, "size_tier", position_size_tier(self.notional_usd))
        return self

    @computed_field
    @property
    def tier(self) -> str | None:
        return self.size_tier

    @computed_field
    @property
    def significance_tier(self) -> str | None:
        return self.size_tier


class ExchangeHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    exchange: WhaleExchange
    enabled: bool
    availability: WhaleAvailability
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_event_at: datetime | None = None
    event_count: int = 0
    tracked_wallet_count: int = 0
    last_error_type: str | None = None
    coverage_note: str


class WhaleSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    enabled: bool = False
    refresh_interval_seconds: int = Field(default=180, ge=60, le=3600)
    large_trade_usd: float = Field(default=250_000, gt=0)
    large_position_usd: float = Field(default=1_000_000, gt=0)
    min_trade_usd: float = Field(default=100_000, gt=0)
    min_summary_trade_usd: float = Field(default=0, ge=0)
    min_position_usd: float = Field(default=100_000, gt=0)
    # Backward-compatible aliases for the three separate thresholds. These are
    # excluded from serialization and kept in sync with the canonical fields.
    event_trade_usd: float | None = Field(default=None, exclude=True)
    persist_trade_usd: float | None = Field(default=None, exclude=True)
    whale_event_trade_usd: float | None = Field(default=None, exclude=True)
    whale_persist_trade_usd: float | None = Field(default=None, exclude=True)
    summary_trade_usd: float | None = Field(default=None, exclude=True)
    aggregate_trade_usd: float | None = Field(default=None, exclude=True)
    hourly_aggregation_usd: float | None = Field(default=None, exclude=True)
    aggregation_trade_usd: float | None = Field(default=None, exclude=True)
    min_summary_usd: float | None = Field(default=None, exclude=True)
    min_aggregation_usd: float | None = Field(default=None, exclude=True)
    min_hourly_usd: float | None = Field(default=None, exclude=True)
    whale_summary_trade_usd: float | None = Field(default=None, exclude=True)
    whale_aggregate_trade_usd: float | None = Field(default=None, exclude=True)
    whale_hourly_aggregation_usd: float | None = Field(default=None, exclude=True)
    whale_min_summary_trade_usd: float | None = Field(default=None, exclude=True)
    track_position_usd: float | None = Field(default=None, exclude=True)
    whale_track_position_usd: float | None = Field(default=None, exclude=True)
    hyperliquid_coins: tuple[str, ...] = ("BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE")
    lighter_market_ids: tuple[int, ...] = (0, 1)
    lighter_enabled: bool = True
    retention_days: int = Field(default=180, ge=1, le=3650)
    max_tracked_wallets: int = Field(default=100, ge=1, le=1000)
    max_database_mb: int = Field(default=2048, ge=64)
    auto_prune: bool = False

    @model_validator(mode="before")
    @classmethod
    def _map_threshold_aliases(cls, data):
        if not isinstance(data, dict):
            return data
        trade_aliases = ("event_trade_usd", "persist_trade_usd", "whale_event_trade_usd",
                        "whale_persist_trade_usd", "WHALE_EVENT_TRADE_USD", "WHALE_PERSIST_TRADE_USD")
        summary_aliases = ("summary_trade_usd", "aggregate_trade_usd", "hourly_aggregation_usd",
                          "aggregation_trade_usd", "min_summary_usd", "min_aggregation_usd",
                          "min_hourly_usd", "whale_summary_trade_usd", "whale_aggregate_trade_usd",
                          "whale_hourly_aggregation_usd", "whale_min_summary_trade_usd")
        position_aliases = ("track_position_usd", "whale_track_position_usd")
        if "min_trade_usd" not in data:
            for key in trade_aliases:
                if key in data and data[key] is not None:
                    data = {**data, "min_trade_usd": data[key]}
                    break
        if "min_summary_trade_usd" not in data:
            for key in summary_aliases:
                if key in data and data[key] is not None:
                    data = {**data, "min_summary_trade_usd": data[key]}
                    break
        if "min_position_usd" not in data:
            for key in position_aliases:
                if key in data and data[key] is not None:
                    data = {**data, "min_position_usd": data[key]}
                    break
        return data

    @model_validator(mode="after")
    def _sync_threshold_aliases(self):
        object.__setattr__(self, "event_trade_usd", self.min_trade_usd)
        object.__setattr__(self, "persist_trade_usd", self.min_trade_usd)
        object.__setattr__(self, "whale_event_trade_usd", self.min_trade_usd)
        object.__setattr__(self, "whale_persist_trade_usd", self.min_trade_usd)
        object.__setattr__(self, "summary_trade_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "aggregate_trade_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "hourly_aggregation_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "aggregation_trade_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "min_summary_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "min_aggregation_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "min_hourly_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "whale_summary_trade_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "whale_aggregate_trade_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "whale_hourly_aggregation_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "whale_min_summary_trade_usd", self.min_summary_trade_usd)
        object.__setattr__(self, "track_position_usd", self.min_position_usd)
        object.__setattr__(self, "whale_track_position_usd", self.min_position_usd)
        return self

    @field_validator("min_trade_usd")
    @classmethod
    def threshold_not_above_alert(cls, value: float, info):
        large = info.data.get("large_trade_usd")
        if large is not None and value > large:
            raise ValueError("WHALE_MIN_TRADE_USD must not exceed WHALE_LARGE_TRADE_USD")
        return value

    @field_validator("min_summary_trade_usd")
    @classmethod
    def summary_threshold_not_above_persistence(cls, value: float, info):
        persist = info.data.get("min_trade_usd")
        if persist is not None and value > persist:
            raise ValueError("WHALE_MIN_SUMMARY_TRADE_USD must not exceed WHALE_MIN_TRADE_USD")
        return value

    @field_validator("min_position_usd")
    @classmethod
    def position_threshold_not_above_alert(cls, value: float, info):
        large = info.data.get("large_position_usd")
        if large is not None and value > large:
            raise ValueError("WHALE_MIN_POSITION_USD must not exceed WHALE_LARGE_POSITION_USD")
        return value

    @field_validator("lighter_market_ids")
    @classmethod
    def nonnegative_market_ids(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(item < 0 for item in value):
            raise ValueError("Lighter market IDs must be nonnegative.")
        return value

    @classmethod
    def from_env(cls) -> "WhaleSettings":
        enabled = os.getenv("WHALE_INTELLIGENCE_ENABLED", "false").strip().casefold()
        if enabled not in {"true", "false"}:
            raise ValueError("WHALE_INTELLIGENCE_ENABLED must be true or false")
        lighter = os.getenv("WHALE_LIGHTER_ENABLED", "true").strip().casefold()
        if lighter not in {"true", "false"}:
            raise ValueError("WHALE_LIGHTER_ENABLED must be true or false")
        auto_prune = os.getenv("WHALE_AUTO_PRUNE", "false").strip().casefold()
        if auto_prune not in {"true", "false"}:
            raise ValueError("WHALE_AUTO_PRUNE must be true or false")
        try:
            interval = int(os.getenv("WHALE_REFRESH_INTERVAL_SECONDS", "180"))
            large_trade = float(os.getenv("WHALE_LARGE_TRADE_USD", "250000"))
            large_position = float(os.getenv("WHALE_LARGE_POSITION_USD", "1000000"))
            min_trade_raw = (os.getenv("WHALE_MIN_TRADE_USD") or os.getenv("WHALE_EVENT_TRADE_USD")
                            or os.getenv("WHALE_PERSIST_TRADE_USD") or "100000")
            min_trade = float(min_trade_raw)
            summary_aliases = ("WHALE_MIN_SUMMARY_TRADE_USD", "WHALE_MIN_SUMMARY_USD",
                               "WHALE_SUMMARY_TRADE_USD", "WHALE_AGGREGATE_TRADE_USD",
                               "WHALE_HOURLY_AGGREGATION_USD", "WHALE_AGGREGATION_TRADE_USD")
            min_summary_raw = None
            for key in summary_aliases:
                val = os.getenv(key)
                if val is not None and val.strip() != "":
                    min_summary_raw = val
                    break
            min_summary = float(min_summary_raw) if min_summary_raw is not None else 0.0
            position_aliases = ("WHALE_MIN_POSITION_USD", "WHALE_TRACK_POSITION_USD")
            min_position_raw = None
            for key in position_aliases:
                val = os.getenv(key)
                if val is not None and val.strip() != "":
                    min_position_raw = val
                    break
            min_position = float(min_position_raw) if min_position_raw is not None else 100000.0
            max_wallets = int(os.getenv("WHALE_MAX_TRACKED_WALLETS", "100"))
            retention_days = int(os.getenv("WHALE_RETENTION_DAYS", "180"))
            max_database_mb = int(os.getenv("WHALE_MAX_DB_MB", "2048"))
            coins = tuple(dict.fromkeys(v.strip().upper() for v in os.getenv(
                "WHALE_HYPERLIQUID_COINS", "BTC,ETH,SOL,HYPE,XRP,DOGE").split(",") if v.strip()))
            market_ids = tuple(dict.fromkeys(int(v.strip()) for v in os.getenv(
                "WHALE_LIGHTER_MARKET_IDS", "0,1").split(",") if v.strip()))
        except ValueError as exc:
            raise ValueError("whale polling settings contain an invalid number") from exc
        return cls(enabled=enabled == "true", refresh_interval_seconds=interval,
                   large_trade_usd=large_trade, large_position_usd=large_position,
                   min_trade_usd=min_trade, min_summary_trade_usd=min_summary,
                   min_position_usd=min_position,
                   hyperliquid_coins=coins, lighter_market_ids=market_ids,
                   lighter_enabled=lighter == "true", retention_days=retention_days,
                   max_tracked_wallets=max_wallets, max_database_mb=max_database_mb,
                   auto_prune=auto_prune == "true")


def normalize_wallet(exchange: WhaleExchange, value: str) -> str:
    value = value.strip()
    if exchange == WhaleExchange.HYPERLIQUID:
        if not re.fullmatch(r"0x[a-fA-F0-9]{40}", value):
            raise ValueError("Hyperliquid wallet must be a 20-byte 0x address.")
        return value.lower()
    if not re.fullmatch(r"[0-9]{1,20}", value):
        raise ValueError("Lighter wallet must be a numeric public account index.")
    return str(int(value))


def position_size_tier(notional_usd: float | None) -> str | None:
    if notional_usd is None or notional_usd < 100_000:
        return None
    if notional_usd < 250_000:
        return "Significant"
    if notional_usd < 1_000_000:
        return "Large"
    return "Exceptional"


# Compatibility aliases for tests and callers.
position_tier = position_size_tier
size_tier = position_size_tier
significance_tier = position_size_tier
whale_position_tier = position_size_tier


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
