"""Adaptive strategy selector.

The selector is independent of the engines. It sees the current regime, every
engine's candidate setup, the higher-timeframe trend, and optional calibrated
trade confidence, then either selects at most one trade or returns NO TRADE with
an explanation.

It rejects unsuitable strategies, conflicting conditions, duplicate correlated
signals, and low-quality opportunities. It never turns an arbitrary score into a
probability; when calibration evidence is missing the decision is labelled
``uncalibrated``.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from app.research.calibration import TradeConfidence
from app.research.engines import EntryContext, Setup
from app.research.policy import RegimePolicy
from app.research.regime import MarketRegime, RegimeAssessment


MINIMUM_QUALITY = 0.60
HIGH_VOLATILITY_MINIMUM_QUALITY = 0.70
REVERSAL_MINIMUM_QUALITY = 0.70

ALLOWED: dict[MarketRegime, frozenset[str]] = {
    MarketRegime.STRONG_BULL: frozenset({"trend_following", "momentum_continuation", "breakout_retest"}),
    MarketRegime.STRONG_BEAR: frozenset({"trend_following", "momentum_continuation", "breakout_retest"}),
    MarketRegime.RANGING: frozenset({"range_trading", "liquidity_sweep_reversal"}),
    MarketRegime.HIGH_VOLATILITY: frozenset({"momentum_continuation", "liquidity_sweep_reversal",
                                             "breakout_retest"}),
    MarketRegime.LOW_VOLATILITY: frozenset({"range_trading", "breakout_retest"}),
    MarketRegime.REVERSAL_RISK: frozenset({"liquidity_sweep_reversal"}),
    MarketRegime.UNCERTAIN: frozenset(),
}

# Engines whose premise is mean reversion may take the opposite side of the
# higher-timeframe trend. Trend-continuation engines may not.
COUNTER_TREND_ALLOWED = frozenset({"liquidity_sweep_reversal", "range_trading"})


@dataclass(frozen=True)
class Rejection:
    engine: str
    direction: str
    quality: float
    reason: str


@dataclass(frozen=True)
class Selection:
    action: str  # "TRADE" or "NO_TRADE"
    setup: Setup | None
    regime: RegimeAssessment
    reasons: tuple[str, ...]
    rejected: tuple[Rejection, ...]
    duplicate_suppressed: int
    confidence_state: str
    trade_confidence: float | None
    htf_trend: str = "unknown"


def _conflict(setup: Setup, htf_trend: str) -> bool:
    if htf_trend not in ("bullish", "bearish"):
        return False
    desired = "bullish" if setup.direction == "LONG" else "bearish"
    return htf_trend != desired and setup.engine not in COUNTER_TREND_ALLOWED


def select(ctx: EntryContext, regime: RegimeAssessment,
           candidates: tuple[Setup, ...],
           calibration: TradeConfidence | None = None,
           *, require_calibrated: bool = False,
           policy: RegimePolicy | None = None) -> Selection:
    """Choose at most one setup for this bar.

    ``policy`` is an optional, already-fitted engine/regime eligibility layer. It
    can only remove candidates; it never adds one and it never overrides the
    regime allow-list, quality floors or conflict checks.
    """
    rejected: list[Rejection] = []
    accepted: list[Setup] = []
    allowed = ALLOWED[regime.regime]
    htf_trend = ctx.htf_trend()

    if regime.regime is MarketRegime.UNCERTAIN or not allowed:
        return Selection(
            action="NO_TRADE", setup=None, regime=regime,
            reasons=("Market regime is uncertain; no engine has sufficient evidence.",),
            rejected=tuple(Rejection(c.engine, c.direction, c.quality,
                                     "regime does not permit this engine") for c in candidates),
            duplicate_suppressed=0, confidence_state="not_applicable",
            trade_confidence=None, htf_trend=htf_trend)

    for candidate in candidates:
        if candidate.engine not in allowed:
            rejected.append(Rejection(candidate.engine, candidate.direction, candidate.quality,
                                      f"{candidate.engine} is not suitable in {regime.regime.value}"))
            continue
        if candidate.quality < MINIMUM_QUALITY:
            rejected.append(Rejection(candidate.engine, candidate.direction, candidate.quality,
                                      f"quality {candidate.quality:.2f} is below the "
                                      f"{MINIMUM_QUALITY:.2f} minimum"))
            continue
        if regime.regime is MarketRegime.HIGH_VOLATILITY and candidate.quality < HIGH_VOLATILITY_MINIMUM_QUALITY:
            rejected.append(Rejection(candidate.engine, candidate.direction, candidate.quality,
                                      "high-volatility conditions require stronger evidence"))
            continue
        if regime.regime is MarketRegime.REVERSAL_RISK and candidate.quality < REVERSAL_MINIMUM_QUALITY:
            rejected.append(Rejection(candidate.engine, candidate.direction, candidate.quality,
                                      "reversal-risk conditions require stronger evidence"))
            continue
        if _conflict(candidate, htf_trend):
            rejected.append(Rejection(candidate.engine, candidate.direction, candidate.quality,
                                      f"direction conflicts with the higher-timeframe {htf_trend} trend"))
            continue
        if policy is not None:
            permitted, policy_reason = policy.allow(candidate.engine, regime.regime.value)
            if not permitted:
                rejected.append(Rejection(candidate.engine, candidate.direction, candidate.quality,
                                          f"engine policy suppresses this setup: {policy_reason}"))
                continue
        accepted.append(candidate)

    if not accepted:
        reasons = ("No candidate passed regime, quality, and conflict checks.",)
        return Selection("NO_TRADE", None, regime, reasons, tuple(rejected), 0,
                         "not_applicable", None, htf_trend)

    accepted.sort(key=lambda item: (item.quality, item.reward_risk), reverse=True)
    chosen = accepted[0]
    duplicates = len(accepted) - 1
    for duplicate in accepted[1:]:
        rejected.append(Rejection(duplicate.engine, duplicate.direction, duplicate.quality,
                                  f"duplicate correlated signal; {chosen.engine} scored higher"))
    chosen = replace(chosen, regime=regime.regime.value)

    confidence_state = "uncalibrated"
    trade_confidence: float | None = None
    if calibration is not None:
        estimate = calibration.estimate(chosen.engine, regime.regime.value, chosen.quality)
        confidence_state = estimate.state
        trade_confidence = estimate.win_probability
        if estimate.state == "calibrated" and (estimate.lower_bound or 0.0) < 0.5:
            rejected.append(Rejection(chosen.engine, chosen.direction, chosen.quality,
                                      "calibrated win-probability upper evidence is below 50%"))
            return Selection("NO_TRADE", None, regime,
                             ("Calibrated evidence does not support a positive-expectancy trade.",),
                             tuple(rejected), duplicates, confidence_state, trade_confidence,
                             htf_trend)
        if require_calibrated and estimate.state != "calibrated":
            return Selection("NO_TRADE", None, regime,
                             ("Calibration evidence is insufficient for this engine/regime bucket.",),
                             tuple(rejected), duplicates, estimate.state, trade_confidence,
                             htf_trend)

    reasons = (
        f"{chosen.engine} selected in {regime.regime.value} with quality "
        f"{chosen.quality:.2f} and {chosen.reward_risk:.2f}:1 reward/risk.",
        *regime.reasons,
        *chosen.reasons,
    )
    if duplicates:
        reasons += (f"{duplicates} lower-ranked correlated setup(s) suppressed.",)
    return Selection("TRADE", chosen, regime, reasons, tuple(rejected), duplicates,
                     confidence_state, trade_confidence, htf_trend)
