"""Deterministic strategy analysis and optional version/context interfaces."""
from .engine import (
    CRYPTO_WATCHLIST,
    FOREX_WATCHLIST,
    AnalysisResult,
    DecisionDirection,
    SignalPlan,
    StrategyConfig,
    analyze_market,
)
from .context import ContextFeed, ExternalContext
from .versions import DEFAULT_REGISTRY, StrategyRegistry, StrategyVersion

__all__ = [
    "CRYPTO_WATCHLIST", "FOREX_WATCHLIST", "AnalysisResult", "DecisionDirection",
    "SignalPlan", "StrategyConfig", "analyze_market", "ContextFeed", "ExternalContext",
    "DEFAULT_REGISTRY", "StrategyRegistry", "StrategyVersion",
]
