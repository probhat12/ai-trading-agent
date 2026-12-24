"""Stable signal input and lifecycle representations."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any
from math import isfinite
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from app.models.market import MarketType

class Decision(StrEnum):
    LONG = "LONG"
    SHORT = "SHORT"
    WAIT = "WAIT"

class SignalStatus(StrEnum):
    ACTIVE = "active"
    TARGET_REACHED = "target_reached"
    STOPPED_OUT = "stopped_out"
    INVALIDATED = "invalidated"
    EXPIRED = "expired"

class SignalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: str | None = Field(default=None, max_length=200)
    symbol: str = Field(min_length=3, max_length=50)
    market_type: MarketType
    direction: Decision
    strategy_name: str = Field(min_length=1, max_length=100)
    strategy_version: str | None = Field(default=None, max_length=200)
    strategy_commit: str | None = Field(default=None, max_length=200)
    generated_at: datetime
    expires_at: datetime | None = None
    data_sources: dict[str, str] = Field(default_factory=dict)
    data_as_of: dict[str, datetime] = Field(default_factory=dict)
    data_age_seconds: dict[str, float] = Field(default_factory=dict)
    indicators: dict[str, Any] = Field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    invalidation_conditions: tuple[str, ...] = ()
    timeframe: str = "1h,15m"
    entry_low: float | None = None
    entry_high: float | None = None
    stop_loss: float | None = None
    target1: float | None = None
    target2: float | None = None
    risk_per_unit: float | None = None
    reward_risk: float | None = None
    target2_reward_risk: float | None = None
    target3: float | None = None
    target3_reward_risk: float | None = None
    stop_explanation: str | None = None
    market_regime: str | None = None
    risk_profile: dict[str, Any] | None = None

    @field_validator("generated_at", "expires_at")
    @classmethod
    def aware(cls, value):
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("signal timestamps must be timezone-aware")
        return value.astimezone(timezone.utc) if value else value

    @field_validator("data_as_of")
    @classmethod
    def aware_data_timestamps(cls, values):
        normalized={}
        for key,value in values.items():
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError("data timestamps must be timezone-aware")
            normalized[key]=value.astimezone(timezone.utc)
        return normalized

    @field_validator("data_sources")
    @classmethod
    def nonempty_sources(cls, values):
        if any(not key.strip() or not source.strip() for key,source in values.items()):
            raise ValueError("timeframe and provider names must be nonempty")
        return values

    @field_validator("data_age_seconds")
    @classmethod
    def finite_ages(cls, values):
        if any(not isfinite(age) or age<0 for age in values.values()):
            raise ValueError("data ages must be finite and nonnegative")
        return values

    @model_validator(mode="after")
    def validate_plan(self):
        fields=(self.entry_low,self.entry_high,self.stop_loss,self.target1,self.target2,self.risk_per_unit,self.reward_risk,self.target2_reward_risk)
        if self.direction in (Decision.LONG, Decision.SHORT) and any(value is None for value in fields):
            raise ValueError("LONG/SHORT signals require a complete risk plan")
        if self.direction == Decision.WAIT and any(value is not None for value in fields + (self.target3, self.target3_reward_risk, self.stop_explanation, self.risk_profile)):
            raise ValueError("WAIT signals cannot contain an entry or risk plan")
        if self.expires_at and self.expires_at <= self.generated_at:
            raise ValueError("expires_at must follow generated_at")
        if self.direction in (Decision.LONG, Decision.SHORT):
            if not all(value > 0 for value in fields if value is not None):
                raise ValueError("trade plan values must be positive")
            if self.target3 is not None and self.target3 <= 0:
                raise ValueError("trade plan values must be positive")
            if self.target3_reward_risk is not None and self.target3_reward_risk <= 0:
                raise ValueError("trade plan values must be positive")
            if self.direction == Decision.LONG and not (self.stop_loss < self.entry_low <= self.entry_high < self.target1 < self.target2):
                raise ValueError("LONG plan levels are not correctly ordered")
            if self.direction == Decision.SHORT and not (self.target2 < self.target1 < self.entry_low <= self.entry_high < self.stop_loss):
                raise ValueError("SHORT plan levels are not correctly ordered")
            if self.target3 is not None:
                if self.direction == Decision.LONG and self.target3 <= self.target2:
                    raise ValueError("LONG target 3 must be above target 2")
                if self.direction == Decision.SHORT and self.target3 >= self.target2:
                    raise ValueError("SHORT target 3 must be below target 2")
        return self

class LifecycleEvent(BaseModel):
    model_config = ConfigDict(frozen=True)
    event_id: str
    signal_id: str
    event_type: str
    occurred_at: datetime
    # ``occurred_at`` is the market time the event happened (for example the
    # close of the candle that breached the stop). ``detected_at`` is when this
    # process actually observed it, which can be much later after downtime or
    # during a historical replay. Older rows predate the column and stay NULL.
    detected_at: datetime | None = None
    candle_key: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)

class SignalRecord(BaseModel):
    model_config = ConfigDict(frozen=True)
    signal_id: str
    instrument_id: str
    symbol: str
    market_type: MarketType
    direction: Decision
    strategy_name: str
    strategy_version: str | None = None
    strategy_commit: str | None = None
    generated_at: datetime
    created_at: datetime
    expires_at: datetime
    status: SignalStatus
    status_updated_at: datetime
    provider: str
    data_sources: dict[str, str]
    timeframe: str
    data_as_of: dict[str, datetime]
    data_age_seconds: dict[str, float]
    indicators: dict[str, Any]
    reasons: tuple[str, ...]
    invalidation_conditions: tuple[str, ...]
    entry_low: float | None = None
    entry_high: float | None = None
    stop_loss: float | None = None
    target1: float | None = None
    target2: float | None = None
    risk_per_unit: float | None = None
    reward_risk: float | None = None
    target2_reward_risk: float | None = None
    target3: float | None = None
    target3_reward_risk: float | None = None
    stop_explanation: str | None = None
    market_regime: str | None = None
    risk_profile: dict[str, Any] | None = None
