"""Prediction result models."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Direction = Literal["UP", "DOWN", "SIDEWAYS"]
Horizon = Literal["1h", "4h", "24h"]
HorizonDirection = Literal["BULLISH", "BEARISH", "SIDEWAYS", "UNCERTAIN"]
OutcomeStatus = Literal["pending", "evaluated", "unavailable"]


class PredictionRange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    low: float
    high: float
    basis: str


class MarketPrediction(BaseModel):
    """A directional market view over completed candles.

    This is analysis, never an order instruction. It carries no entry, stop, or
    target and cannot be converted into a trading signal implicitly.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    prediction_id: str | None = None
    symbol: str
    market_type: str = "crypto"
    asset_name: str | None = None
    rank: int | None = None
    direction: Direction
    confidence: float = Field(ge=0.0, le=1.0)
    confidence_method: str
    raw_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    prediction_15m: Direction
    prediction_1h: Direction
    trend_4h: Direction
    momentum_strength: float = Field(ge=0.0, le=100.0)
    reversal_risk: float = Field(ge=0.0, le=1.0)
    expected_range: PredictionRange | None = None
    support: float | None = None
    resistance: float | None = None
    bullish_scenario: str
    bearish_scenario: str
    generated_at: datetime
    expires_at: datetime
    # Close time of the completed 15m candle this prediction is based on. It is
    # also the idempotency key: one prediction per symbol per completed candle.
    candle_close: datetime | None = None
    data_sources: dict[str, str]
    data_as_of: dict[str, str]
    price: float | None = None
    change_24h_percent: float | None = None
    cross_check: dict[str, object] | None = None
    reasons: tuple[str, ...] = ()


class HorizonPrediction(BaseModel):
    """Directional analysis for one symbol and one horizon.

    ``structural_score`` is a bounded, evidence-agnostic conviction score. It is
    deliberately not called a probability: ``calibrated_probability`` and
    ``win_probability`` stay ``None`` until a forward, out-of-sample calibration
    exists. A horizon prediction carries no entry, stop, target, or size.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    prediction_id: str | None = None
    symbol: str
    market_type: str = "crypto"
    horizon: Horizon
    # Close time of the last completed 1h candle used. This is the decision
    # timestamp and part of the idempotency key.
    decision_time: datetime
    generated_at: datetime
    matures_at: datetime
    direction: HorizonDirection
    structural_score: float = Field(ge=0.0, le=1.0)
    score_method: str
    calibrated_probability: float | None = Field(default=None, ge=0.0, le=1.0)
    win_probability: float | None = Field(default=None, ge=0.0, le=1.0)
    probability_method: str
    regime: str
    # Descriptive volatility estimate (ATR-scaled), not a forecast target.
    expected_move_percent: float | None = None
    expected_range_note: str | None = None
    supporting_factors: tuple[str, ...] = ()
    conflicting_factors: tuple[str, ...] = ()
    features: dict[str, float | str | None]
    model_version: str
    strategy_version: str
    price_at_prediction: float
    data_as_of: dict[str, str] = Field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    status: OutcomeStatus = "pending"
    evaluated_at: datetime | None = None
    outcome_direction: HorizonDirection | None = None
    outcome_return_pct: float | None = None
    outcome_price: float | None = None
    correct: bool | None = None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
