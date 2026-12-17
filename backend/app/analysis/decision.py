"""Evidence-based decision engine for the contextual market analyst.

The engine combines independent readings (structure, liquidity, volume, context,
multi-timeframe alignment) into one LONG/SHORT/WAIT decision. Every gate writes a
line to the trace, so a published signal can be explained afterwards. The
``evidence_score`` is a balance of recorded evidence, not a probability, and no
decision is forced when the evidence is thin or contradictory.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from app.analysis.liquidity import LiquidityAnalysis
from app.analysis.multitimeframe import MultiTimeframe
from app.analysis.regime import MarketContext
from app.analysis.structure import MarketStructure
from app.analysis.volume import VolumeIntelligence
from app.models.market import MarketType
from app.strategies.engine import DecisionDirection, SignalPlan, StrategyConfig


@dataclass(frozen=True)
class EvidenceItem:
    key: str
    label: str
    stance: str  # supports | opposes | neutral
    weight: float
    detail: str


@dataclass(frozen=True)
class ContextualAssessment:
    strategy: str
    multi_timeframe: MultiTimeframe
    structure_4h: MarketStructure | None
    structure_1h: MarketStructure
    structure_15m: MarketStructure
    liquidity: LiquidityAnalysis
    volume: VolumeIntelligence
    context: MarketContext
    evidence: tuple[EvidenceItem, ...]
    conflicts: tuple[str, ...]
    evidence_score: float
    confidence_label: str
    decision_reason: str
    trace: tuple[str, ...]


@dataclass(frozen=True)
class Decision:
    direction: DecisionDirection
    plan: SignalPlan | None
    assessment: ContextualAssessment
    reason: str
    gate: str | None


STRATEGY_NAME = "contextual_market_analysis_v1"
MIN_EVIDENCE_SCORE = 30.0


def _evidence(items: list[EvidenceItem]) -> tuple[EvidenceItem, ...]:
    return tuple(items)


def evidence_score(items: Sequence[EvidenceItem]) -> float:
    """Balance of recorded evidence, scaled to -100..100. Not a probability."""
    total = sum(item.weight for item in items if item.stance != "neutral")
    if total <= 0:
        return 0.0
    signed = sum(item.weight * (1 if item.stance == "supports" else -1)
                 for item in items if item.stance != "neutral")
    return max(-100.0, min(100.0, 100.0 * signed / total))


def _label(score: float) -> str:
    if score >= 60:
        return "strong"
    if score >= 35:
        return "moderate"
    return "weak"


def build_plan(
    direction: DecisionDirection,
    *,
    entry: float,
    atr_value: float,
    structure_entry: MarketStructure,
    structure_primary: MarketStructure,
    liquidity: LiquidityAnalysis,
    config: StrategyConfig,
) -> SignalPlan:
    """Build entry, stop, targets and reward/risk from real structure levels."""
    if direction == DecisionDirection.WAIT:
        raise ValueError("no plan is built for a WAIT decision")
    if atr_value <= 0:
        raise ValueError("atr must be positive")
    zone = atr_value * config.entry_zone_atr
    entry_low, entry_high = entry - zone, entry + zone
    buffer = atr_value * config.structure_buffer_atr
    if direction == DecisionDirection.LONG:
        candidates: list[float] = []
        if structure_entry.supports:
            candidates.append(structure_entry.supports[0] - buffer)
        if structure_primary.supports:
            candidates.append(structure_primary.supports[0] - buffer)
        if liquidity.nearest_liquidity_below is not None:
            candidates.append(liquidity.nearest_liquidity_below - buffer)
        below = [level for level in candidates if level < entry_low - 0.2 * atr_value]
        stop = max(below) if below else entry - atr_value * config.stop_atr_multiple
        stop = min(stop, entry_low - 0.2 * atr_value)
        risk = entry_high - stop
        if risk <= 0:
            raise ValueError("stop does not leave a positive risk distance")
        above = sorted({level for level in list(structure_entry.resistances) + list(structure_primary.resistances)
                        if level - buffer > entry_high})
        qualifying = [level - buffer for level in above if (level - buffer - entry_high) / risk >= config.min_risk_reward]
        target1 = qualifying[0] if qualifying else entry_high + 2 * risk
        further = [level for level in qualifying if level > target1]
        target2 = further[0] if further else entry_high + 3 * risk
        if target2 <= target1:
            target2 = target1 + risk
        rr1, rr2 = (target1 - entry_high) / risk, (target2 - entry_high) / risk
    else:
        candidates = []
        if structure_entry.resistances:
            candidates.append(structure_entry.resistances[0] + buffer)
        if structure_primary.resistances:
            candidates.append(structure_primary.resistances[0] + buffer)
        if liquidity.nearest_liquidity_above is not None:
            candidates.append(liquidity.nearest_liquidity_above + buffer)
        above_stop = [level for level in candidates if level > entry_high + 0.2 * atr_value]
        stop = min(above_stop) if above_stop else entry + atr_value * config.stop_atr_multiple
        stop = max(stop, entry_high + 0.2 * atr_value)
        risk = stop - entry_low
        if risk <= 0:
            raise ValueError("stop does not leave a positive risk distance")
        below = sorted({level for level in list(structure_entry.supports) + list(structure_primary.supports)
                        if level + buffer < entry_low}, reverse=True)
        qualifying = [level + buffer for level in below if (entry_low - (level + buffer)) / risk >= config.min_risk_reward]
        target1 = qualifying[0] if qualifying else entry_low - 2 * risk
        further = [level for level in qualifying if level < target1]
        target2 = further[0] if further else entry_low - 3 * risk
        if target2 >= target1:
            target2 = target1 - risk
        rr1, rr2 = (entry_low - target1) / risk, (entry_low - target2) / risk

    values = (entry_low, entry_high, stop, target1, target2, risk, rr1, rr2)
    if not all(value == value and abs(value) != float("inf") for value in values):
        raise ValueError("calculated trade levels are invalid")
    if direction == DecisionDirection.LONG and not (stop < entry_low <= entry_high < target1 < target2):
        raise ValueError("calculated LONG levels are not ordered")
    if direction == DecisionDirection.SHORT and not (target2 < target1 < entry_low <= entry_high < stop):
        raise ValueError("calculated SHORT levels are not ordered")
    if rr1 < config.min_risk_reward:
        raise ValueError(f"reward/risk {rr1:.2f}:1 is below the {config.min_risk_reward:.2f}:1 minimum")
    return SignalPlan(entry_low=entry_low, entry_high=entry_high, stop_loss=stop, target1=target1,
                      target2=target2, risk_per_unit=risk, reward_risk=rr1, target2_reward_risk=rr2)


def _finish(direction: DecisionDirection, plan: SignalPlan | None, *, reason: str, gate: str | None,
            items: list[EvidenceItem], trace: list[str], mtf: MultiTimeframe,
            structure_4h: MarketStructure | None, structure_1h: MarketStructure,
            structure_15m: MarketStructure, liquidity: LiquidityAnalysis,
            volume: VolumeIntelligence, context: MarketContext) -> Decision:
    score = evidence_score(items)
    conflicts = list(mtf.conflicts)
    if any(item.stance == "supports" for item in items) and any(item.stance == "opposes" for item in items):
        conflicts.append("recorded evidence contains both supporting and opposing readings")
    assessment = ContextualAssessment(
        strategy=STRATEGY_NAME, multi_timeframe=mtf, structure_4h=structure_4h,
        structure_1h=structure_1h, structure_15m=structure_15m, liquidity=liquidity,
        volume=volume, context=context, evidence=_evidence(items), conflicts=tuple(conflicts),
        evidence_score=score, confidence_label=_label(score), decision_reason=reason, trace=tuple(trace))
    return Decision(direction=direction, plan=plan, assessment=assessment, reason=reason, gate=gate)


def decide(
    *,
    mtf: MultiTimeframe,
    structure_4h: MarketStructure | None,
    structure_1h: MarketStructure,
    structure_15m: MarketStructure,
    liquidity: LiquidityAnalysis,
    volume: VolumeIntelligence,
    context: MarketContext,
    entry_price: float,
    ema20_15m: float,
    atr_15m: float,
    config: StrategyConfig,
    market_type: MarketType,
) -> Decision:
    trace: list[str] = []
    items: list[EvidenceItem] = []
    common = dict(mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
                  structure_15m=structure_15m, liquidity=liquidity, volume=volume, context=context)

    def wait(reason: str, gate: str) -> Decision:
        trace.append(f"WAIT: {reason}")
        return _finish(DecisionDirection.WAIT, None, reason=reason, gate=gate, items=items, trace=trace, **common)

    trace.append("Read 4h direction, 1h structure, 15m structure, liquidity, volume and market context.")
    if mtf.conflicts:
        return wait("Timeframes conflict and the engine does not trade a conflicted picture: "
                    + "; ".join(mtf.conflicts) + ".", "multi_timeframe")

    if mtf.higher.bias in ("bullish", "bearish") and mtf.primary.bias == mtf.higher.bias:
        side = mtf.higher.bias
        items.append(EvidenceItem("multi_timeframe", "Multi-timeframe direction", "supports", 2.0,
                                  f"4h and 1h both read {side}"))
        trace.append(f"4h and 1h agree on a {side} direction.")
    elif mtf.higher.bias == "range" and mtf.primary.bias in ("bullish", "bearish"):
        side = mtf.primary.bias
        items.append(EvidenceItem("multi_timeframe", "Multi-timeframe direction", "supports", 1.0,
                                  f"4h is ranging; 1h reads {side}"))
        trace.append(f"4h is ranging and 1h reads {side}; direction carries a lower weight.")
    else:
        return wait("No higher-timeframe direction is established: 4h is {0} and 1h is {1}."
                    .format(mtf.higher.bias, mtf.primary.bias), "multi_timeframe")

    direction = DecisionDirection.LONG if side == "bullish" else DecisionDirection.SHORT
    trace.append(f"Candidate direction is {direction.value} from the 4h/1h picture.")

    # 15M confirmation.
    fresh_break = structure_15m.last_bos is not None and structure_15m.last_bos.direction == side and structure_15m.last_bos.bars_ago <= 3
    aligned_entry = mtf.entry.bias == side
    if not (aligned_entry or fresh_break):
        return wait(f"15m does not confirm the {side} direction: 15m bias is {mtf.entry.bias} and no fresh break of structure supports it.",
                    "confirmation_15m")
    items.append(EvidenceItem("confirmation_15m", "15M confirmation", "supports", 1.5,
                              "15m bias matches" if aligned_entry else f"fresh 15m break of structure {side}"))
    trace.append("15m confirmation is present: " + ("bias matches" if aligned_entry else "fresh break of structure") + ".")

    # Structure quality of the tradable timeframe.
    if structure_15m.bias == side:
        following = [label for label in structure_15m.sequence if label in (("HH", "HL") if side == "bullish" else ("LH", "LL"))]
        items.append(EvidenceItem("market_structure", "Market structure", "supports", 1.5,
                                  f"15m structure is {side} with labels {', '.join(following) or 'none'}"))

    # Liquidity: traps and sweeps next to price.
    recent_liquidity = liquidity.events_within(3)
    for event in recent_liquidity:
        if event.kind == "false_breakout_up" and side == "bullish":
            return wait(f"A failed breakout above {event.level:.8g} happened {event.bars_ago} bars ago; an upside breakout trap is active.",
                        "liquidity")
        if event.kind == "false_breakout_down" and side == "bearish":
            return wait(f"A failed breakdown below {event.level:.8g} happened {event.bars_ago} bars ago; a downside breakout trap is active.",
                        "liquidity")
        if event.kind == "stop_hunt_high":
            stance = "supports" if side == "bearish" else "opposes"
            items.append(EvidenceItem("liquidity", "Liquidity", stance, 1.0,
                                      f"highs at {event.level:.8g} were swept and rejected {event.bars_ago} bars ago"))
        if event.kind == "stop_hunt_low":
            stance = "supports" if side == "bullish" else "opposes"
            items.append(EvidenceItem("liquidity", "Liquidity", stance, 1.0,
                                      f"lows at {event.level:.8g} were swept and reclaimed {event.bars_ago} bars ago"))
    if not any(item.key == "liquidity" for item in items):
        items.append(EvidenceItem("liquidity", "Liquidity", "neutral", 0.5, liquidity.summary))

    # Volume intelligence.
    if volume.available:
        if volume.relative_volume is not None and volume.relative_volume < config.weak_relative_volume_threshold:
            return wait(f"Relative volume {volume.relative_volume:.2f}x is below the {config.weak_relative_volume_threshold:.2f}x threshold; participation is too thin.",
                        "volume")
        if volume.divergence is not None:
            stance = "opposes" if (volume.divergence == "bearish") == (side == "bullish") else "supports"
            items.append(EvidenceItem("volume", "Volume divergence", stance, 1.0,
                                      f"{volume.divergence} volume divergence recorded"))
        if volume.breakout_volume == "confirmed" and (aligned_entry or fresh_break):
            items.append(EvidenceItem("volume", "Breakout volume", "supports", 1.0, "break volume is above average"))
        elif volume.breakout_volume == "weak":
            items.append(EvidenceItem("volume", "Breakout volume", "opposes", 0.75, "the break carried below-average volume"))
        if volume.pressure in ("buying", "selling"):
            stance = "supports" if (volume.pressure == "buying") == (side == "bullish") else "opposes"
            items.append(EvidenceItem("volume", "Buying/selling pressure", stance, 0.75,
                                      f"volume-weighted pressure is {volume.pressure}"))
        trace.append(f"Volume is available: {volume.summary}.")
    else:
        items.append(EvidenceItem("volume", "Volume", "neutral", 0.0, volume.reason))
        trace.append(f"Volume intelligence is unavailable and is not invented: {volume.reason}.")

    # Market context.
    if context.volatility_regime == "high":
        return wait(f"Volatility is high: ATR is {context.atr_percent:.4%} of price, far above its own baseline.", "volatility")
    if context.momentum_exhaustion == "overbought" and side == "bullish":
        return wait("Momentum looks exhausted after an overbought reading with a fading MACD histogram; the engine avoids buying an extended move.", "market_context")
    if context.momentum_exhaustion == "oversold" and side == "bearish":
        return wait("Momentum looks exhausted after an oversold reading with a fading MACD histogram; the engine avoids selling an extended move.", "market_context")
    if context.regime == "trending_up" and side == "bullish":
        items.append(EvidenceItem("market_context", "Market context", "supports", 1.0, "trending market in the trade direction"))
    elif context.regime == "trending_down" and side == "bearish":
        items.append(EvidenceItem("market_context", "Market context", "supports", 1.0, "trending market in the trade direction"))
    elif context.regime in ("ranging", "accumulation", "distribution"):
        items.append(EvidenceItem("market_context", "Market context", "opposes", 0.5, f"market is {context.regime}, not directional"))
    trace.append(f"Market context: {context.summary}.")

    # Chase guard: do not buy far above, or sell far below, the short-term mean.
    distance = (entry_price - ema20_15m) / atr_15m if atr_15m > 0 else 0.0
    extended = distance if side == "bullish" else -distance
    if extended > 2.5:
        return wait(f"Price is {extended:.2f} ATR from the 15m EMA20; the move is extended and the engine does not chase it.", "chase_risk")
    trace.append(f"Chase guard passed: price is {extended:.2f} ATR from the 15m EMA20 (limit 2.5).")

    score = evidence_score(items)
    if score < MIN_EVIDENCE_SCORE:
        return wait(f"Evidence balance is {score:.0f}/100, below the {MIN_EVIDENCE_SCORE:.0f} minimum; no signal is forced.", "risk_reward")

    try:
        plan = build_plan(direction, entry=entry_price, atr_value=atr_15m, structure_entry=structure_15m,
                          structure_primary=structure_1h, liquidity=liquidity, config=config)
    except ValueError as exc:
        return wait(f"Safe entry, stop and target levels cannot be formed: {exc}.", "risk_reward")

    reason = (f"{direction.value} setup: {side} structure on 4h and 1h, 15m confirmation, "
              f"{plan.reward_risk:.2f}:1 reward/risk, evidence balance {score:.0f}/100 ({_label(score)}). "
              "The evidence balance is a count of recorded readings, not a probability.")
    trace.append(reason)
    trace.append("Entry, stop and targets come from recorded structure and liquidity levels.")
    return _finish(direction, plan, reason=reason, gate=None, items=items, trace=trace, **common)
