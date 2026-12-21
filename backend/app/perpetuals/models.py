"""Canonical perpetual-contract identities and normalized market-data models."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class PerpExchange(StrEnum):
    BINANCE = "binance"
    BYBIT = "bybit"
    OKX = "okx"
    HYPERLIQUID = "hyperliquid"


class ContractStatus(StrEnum):
    ACTIVE = "active"
    PAUSED = "paused"
    DELISTED = "delisted"
    UNKNOWN = "unknown"


class ContractType(StrEnum):
    PERPETUAL = "perpetual"


class MarginType(StrEnum):
    LINEAR = "linear"
    INVERSE = "inverse"


def contract_id_for(exchange: PerpExchange | str, native_symbol: str) -> str:
    """Stable identity. Two exchanges never share a contract ID for the same ticker."""
    name = exchange.value if isinstance(exchange, PerpExchange) else str(exchange)
    return f"{name}:{native_symbol}"


class Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    contract_id: str = Field(min_length=3, max_length=200)
    exchange: PerpExchange
    native_symbol: str = Field(min_length=1, max_length=100)
    underlying: str = Field(min_length=1, max_length=50)
    quote_currency: str = Field(min_length=1, max_length=20)
    settlement_currency: str = Field(min_length=1, max_length=20)
    contract_type: ContractType = ContractType.PERPETUAL
    margin_type: MarginType
    status: ContractStatus
    listed_at: datetime | None = None
    tick_size: float | None = Field(default=None, gt=0)
    min_quantity: float | None = Field(default=None, gt=0)
    min_notional: float | None = Field(default=None, ge=0)
    max_leverage: float | None = Field(default=None, gt=0)
    funding_interval_hours: float | None = Field(default=None, gt=0)
    source_timestamp: datetime | None = None
    specs: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)

    @field_validator("listed_at", "source_timestamp")
    @classmethod
    def require_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class PerpTicker(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    exchange: PerpExchange
    contract_id: str
    native_symbol: str
    underlying: str
    last_price: float | None = Field(default=None, gt=0)
    mark_price: float | None = Field(default=None, gt=0)
    index_price: float | None = Field(default=None, gt=0)
    price_change_24h_percent: float | None = None
    quote_volume_24h: float | None = Field(default=None, ge=0)
    base_volume_24h: float | None = Field(default=None, ge=0)
    high_24h: float | None = Field(default=None, gt=0)
    low_24h: float | None = Field(default=None, gt=0)
    funding_rate: float | None = None
    funding_interval_hours: float | None = Field(default=None, gt=0)
    next_funding_time: datetime | None = None
    open_interest_base: float | None = Field(default=None, ge=0)
    open_interest_quote: float | None = Field(default=None, ge=0)
    source_timestamp: datetime | None = None
    fetched_at: datetime
    missing_fields: list[str] = Field(default_factory=list)
    unsupported_fields: list[str] = Field(default_factory=list)

    @field_validator("next_funding_time", "source_timestamp", "fetched_at")
    @classmethod
    def require_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class OrderBookSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    exchange: PerpExchange
    contract_id: str
    native_symbol: str
    best_bid: float | None = Field(default=None, gt=0)
    best_ask: float | None = Field(default=None, gt=0)
    mid_price: float | None = Field(default=None, gt=0)
    spread_bps: float | None = Field(default=None, ge=0)
    bid_depth_usd: float | None = Field(default=None, ge=0)
    ask_depth_usd: float | None = Field(default=None, ge=0)
    depth_band_bps: float = Field(default=50.0, gt=0)
    imbalance: float | None = Field(default=None, ge=-1.0, le=1.0)
    source_timestamp: datetime | None = None
    fetched_at: datetime
    missing_fields: list[str] = Field(default_factory=list)

    @field_validator("source_timestamp", "fetched_at")
    @classmethod
    def require_utc(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)


class ProviderHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    exchange: PerpExchange
    availability: str
    last_attempt_at: datetime | None = None
    last_success_at: datetime | None = None
    last_error_type: str | None = None
    requests: int = 0
    cache_hits: int = 0
    coalesced: int = 0
    rate_limited: int = 0
    limitations: list[str] = Field(default_factory=list)
    capabilities: dict[str, str] = Field(default_factory=dict)


class Eligibility(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    eligible: bool
    reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ContractFeature(BaseModel):
    """One contract with its measured ranking features and filter state."""
    model_config = ConfigDict(frozen=True, extra="forbid")

    contract: Contract
    ticker: PerpTicker
    eligibility: Eligibility
    orderbook: OrderBookSummary | None = None
    candle_history_bars: int | None = None
    latest_candle_at: datetime | None = None
    volume_expansion_ratio: float | None = None
    oi_change_ratio: float | None = None
    liquidation_notional_24h: float | None = None
    funding_rate_8h: float | None = None
    funding_extreme: bool = False
    crowding: str | None = None
    intraday_change_percent: float | None = None
    exhaustion_state: str | None = None
    reversal_evidence: list[str] = Field(default_factory=list)
    taker_buy_sell_imbalance: float | None = None
    suspicious_flags: list[str] = Field(default_factory=list)
    enriched: bool = False
    rank_score: float | None = None
    feature_warnings: list[str] = Field(default_factory=list)


class MovementExplanation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    contract_id: str
    exchange: PerpExchange
    underlying: str
    observed: dict[str, Any]
    measured_evidence: list[str]
    interpretation: list[str]
    catalyst_status: str
    catalyst_text: str
    catalyst_references: list[dict[str, str]]
    data_warnings: list[str]
    generated_at: datetime


class OpportunityAssessment(BaseModel):
    """Research-only candidate output. Not a production signal."""
    model_config = ConfigDict(extra="forbid")

    research_only: bool = True
    disclaimer: str = (
        "Research assessment only. Not a production signal or trading instruction. "
        "No guaranteed profit, stop execution or liquidation avoidance."
    )
    contract_id: str
    exchange: PerpExchange
    native_symbol: str
    underlying: str
    direction: str
    reason: str
    explanation: MovementExplanation | None = None
    entry_low: float | None = None
    entry_high: float | None = None
    stop_loss: float | None = None
    stop_anchor: float | None = None
    structural_invalidation: str | None = None
    setup_type: str | None = None
    exhaustion_state: str | None = None
    reversal_evidence: list[str] = Field(default_factory=list)
    liquidity_zones: dict[str, Any] = Field(default_factory=dict)
    targets: list[dict[str, Any]] = Field(default_factory=list)
    reward_risk: dict[str, Any] = Field(default_factory=dict)
    leverage: dict[str, Any] = Field(default_factory=dict)
    margin_requirement: float | None = None
    loss_at_stop: dict[str, Any] = Field(default_factory=dict)
    costs: dict[str, Any] = Field(default_factory=dict)
    liquidation: dict[str, Any] = Field(default_factory=dict)
    confidence: str = "low"
    missing_data_warnings: list[str] = Field(default_factory=list)
    decision_evidence: list[str] = Field(default_factory=list)
    generated_at: datetime
