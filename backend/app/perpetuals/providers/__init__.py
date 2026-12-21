"""Exchange provider adapters for the perpetual-futures intelligence layer."""
from .base import PerpProvider
from .binance import BinancePerpProvider
from .bybit import BybitPerpProvider
from .hyperliquid import HyperliquidPerpProvider
from .okx import OkxPerpProvider

PROVIDER_CLASSES = {
    BinancePerpProvider.exchange: BinancePerpProvider,
    BybitPerpProvider.exchange: BybitPerpProvider,
    OkxPerpProvider.exchange: OkxPerpProvider,
    HyperliquidPerpProvider.exchange: HyperliquidPerpProvider,
}

__all__ = ["PerpProvider", "BinancePerpProvider", "BybitPerpProvider",
           "OkxPerpProvider", "HyperliquidPerpProvider", "PROVIDER_CLASSES"]
