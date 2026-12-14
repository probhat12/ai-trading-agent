"""Research-only market intelligence.

Nothing in this package places orders, mutates production signals, or replaces
the canonical ``stage3.baseline`` strategy. It is an offline comparison harness
for market regime detection, independent strategy engines, an adaptive selector,
and trade-confidence calibration.
"""

from app.research.features import SeriesFeatures, build_features
from app.research.regime import MarketRegime, RegimeAssessment, classify_regime

__all__ = [
    "MarketRegime",
    "RegimeAssessment",
    "SeriesFeatures",
    "build_features",
    "classify_regime",
]
