"""Provider-aware instrument discovery models, separate from candle series."""
from __future__ import annotations
from datetime import datetime
from enum import StrEnum
from pydantic import BaseModel, ConfigDict

class AssetClass(StrEnum):
    CRYPTO = "crypto"
    FOREX = "forex"
    METALS = "metals"
    COMMODITIES = "commodities"

class Availability(StrEnum):
    DISCOVERABLE = "discoverable"
    SUPPORTED = "supported"
    CATALOGUE_ONLY = "catalogue_only"
    UNSUPPORTED = "unsupported"
    DELAYED = "delayed"
    STALE = "stale"
    UNAVAILABLE = "unavailable"

class Instrument(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    instrument_id: str
    asset_class: AssetClass
    name: str
    symbol: str
    rank: int | None = None
    market_cap: float | None = None
    current_price: float | None = None
    volume_24h: float | None = None
    change_24h_percent: float | None = None
    image_url: str | None = None
    base: str | None = None
    quote: str | None = None
    provider: str
    provider_symbol: str | None = None
    availability: Availability
    availability_reason: str | None = None
    market_data_available: bool = False
    data_status: str = "unavailable"  # live, delayed, indicative, unavailable
    last_reference_refresh: datetime | None = None
    freshness_at: datetime | None = None

class CoinMarket(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    id: str
    symbol: str
    name: str
    market_cap_rank: int | None = None
    market_cap: float | None = None
    current_price: float | None = None
    price_change_percentage_24h: float | None = None
    total_volume: float | None = None
    image: str | None = None
