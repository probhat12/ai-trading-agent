"""Experimental human-trader precision analyst (v3).

This module is a separate, versioned research strategy. Precision v2 and the
Stage 3 baseline are not changed. The v3 engine reuses the same completed-candle
feature layer (structure, liquidity, volume, regime, multi-timeframe) and
changes the selection, risk and target logic based on the v2 gate diagnostics
and the stop-loss root-cause investigation:

* Higher-timeframe direction uses 1H trend plus 1H/4H structure agreement, with
  a range higher timeframe allowed when the 1H direction is clear.
* A trade trigger is either a fresh 15M BOS/CHOCH (wider window) or a recent
  liquidity sweep in the trade direction with 15M alignment.
* Stops sit beyond structure with a volatility floor, an absolute minimum stop
  distance that keeps modelled round-trip costs below roughly half of one R,
  and a volatility/percentage cap. Stops are never removed.
* Target 1 must be a real structure level at a minimum reward/risk. Target 2
  and target 3 come from further structure levels, or measured-move extensions
  when structure has no further level; they are always labelled.
* Every decision writes a trace. The evidence score is a balance of readings,
  not a probability.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import floor
from typing import Collection, Mapping, MutableMapping, Sequence

from app.analysis.decision import (
    ContextualAssessment,
    EvidenceItem,
    _label,
    evidence_score,
)
from app.analysis.engine import CONTEXTUAL_CONDITIONS, _contextual_diagnostics
from app.analysis.liquidity import LiquidityAnalysis, detect_liquidity
from app.analysis.multitimeframe import MultiTimeframe, aggregate_candles, analyze_timeframes
from app.analysis.regime import MarketContext, analyze_context
from app.analysis.structure import MarketStructure
from app.analysis.volume import VolumeIntelligence, analyze_volume
from app.indicators.technical import IndicatorSnapshot, _CandleWindowKey, analyze_candles
from app.models.market import CandleBatch, MarketType
from app.strategies.engine import (
    AnalysisResult,
    ConditionCheck,
    DecisionDirection,
    SignalPlan,
    StrategyConfig,
    _batch_problem,
    _market_for_symbol,
    _wait,
)

STRATEGY_NAME_V3 = "contextual_market_analysis_v3"

# Pre-registered v3 parameters. They are set from the v2 gate diagnostics and
# the stop-cost analysis, not fitted to trade outcomes.
MIN_EVIDENCE_SCORE_V3 = 50.0
MIN_REWARD_RISK_V3 = 1.2
TARGET2_MIN_RR = 2.0
TARGET3_MIN_RR = 3.0
MIN_RELATIVE_VOLUME_V3 = 0.75
MIN_ATR_PERCENT_15M_V3 = 0.0020  # 0.20%
MIN_ATR_PERCENT_1H_V3 = 0.0035   # 0.35%
MIN_EFFICIENCY_RATIO_V3 = 0.25
MAX_EXTENDED_ATR_V3 = 2.5
FRESH_STRUCTURE_BARS_V3 = 16
SWEEP_LOOKBACK_BARS_V3 = 6
STOP_MIN_ATR_V3 = 1.5
STOP_MAX_ATR_V3 = 4.5
STOP_MAX_PERCENT_V3 = 0.035  # 3.5%
MIN_STOP_PERCENT_V3 = 0.0075  # 0.75% keeps ~32 bps costs below ~0.43R
STRUCTURE_BUFFER_ATR_V3 = 0.3
ENTRY_ZONE_ATR_V3 = 0.15
MAINTENANCE_MARGIN_RATE = 0.005
# Illustrative cost model used only for the published margin estimates.
ESTIMATED_ROUND_TRIP_COST_PERCENT = 0.0032

MAX_SAFE_LEVERAGE_STOP_FRACTION = 0.5


@dataclass(frozen=True)
class PrecisionV3Parameters:
    min_evidence_score: float = MIN_EVIDENCE_SCORE_V3
    min_reward_risk: float = MIN_REWARD_RISK_V3
    target2_min_rr: float = TARGET2_MIN_RR
    target3_min_rr: float = TARGET3_MIN_RR
    min_relative_volume: float = MIN_RELATIVE_VOLUME_V3
    min_atr_percent_15m: float = MIN_ATR_PERCENT_15M_V3
    min_atr_percent_1h: float = MIN_ATR_PERCENT_1H_V3
    min_efficiency_ratio: float = MIN_EFFICIENCY_RATIO_V3
    max_extended_atr: float = MAX_EXTENDED_ATR_V3
    fresh_structure_bars: int = FRESH_STRUCTURE_BARS_V3
    sweep_lookback_bars: int = SWEEP_LOOKBACK_BARS_V3
    stop_min_atr: float = STOP_MIN_ATR_V3
    stop_max_atr: float = STOP_MAX_ATR_V3
    stop_max_percent: float = STOP_MAX_PERCENT_V3
    min_stop_percent: float = MIN_STOP_PERCENT_V3
    structure_buffer_atr: float = STRUCTURE_BUFFER_ATR_V3
    entry_zone_atr: float = ENTRY_ZONE_ATR_V3


PARAMETERS_V3 = PrecisionV3Parameters()


@dataclass(frozen=True)
class V3TradePlan:
    """SignalPlan plus the third target and how each target was derived."""

    plan: SignalPlan
    target3: float
    target1_source: str
    target2_source: str
    target3_source: str
    stop_distance_percent: float


@dataclass(frozen=True)
class V3Decision:
    direction: DecisionDirection
    trade_plan: V3TradePlan | None
    assessment: ContextualAssessment
    reason: str
    gate: str | None
    setup_kind: str | None

    @property
    def plan(self) -> SignalPlan | None:
        return self.trade_plan.plan if self.trade_plan is not None else None


def leverage_assessment(
    plan: SignalPlan,
    target3: float,
    direction: DecisionDirection,
    leverage: float,
    *,
    maintenance_margin_rate: float = MAINTENANCE_MARGIN_RATE,
    round_trip_cost_percent: float = ESTIMATED_ROUND_TRIP_COST_PERCENT,
) -> dict[str, float | bool | str]:
    """Illustrative margin math for one leverage choice.

    Returns gross margin returns at each target, the gross margin loss at the
    stop, the estimated costs in margin terms, the liquidation distance and
    whether the stop sits well inside that liquidation distance.
    """
    if direction == DecisionDirection.WAIT:
        raise ValueError("no leverage assessment exists for a WAIT decision")
    if leverage <= 1:
        raise ValueError("leverage must be greater than 1")
    entry = (plan.entry_low + plan.entry_high) / 2
    if entry <= 0:
        raise ValueError("entry must be positive")
    if direction == DecisionDirection.LONG:
        stop_move = (entry - plan.stop_loss) / entry
        tp1_move = (plan.target1 - entry) / entry
        tp2_move = (plan.target2 - entry) / entry
        tp3_move = (target3 - entry) / entry
        liquidation_move = 1.0 / leverage - maintenance_margin_rate
        liquidation_price = entry * (1 - liquidation_move)
    else:
        stop_move = (plan.stop_loss - entry) / entry
        tp1_move = (entry - plan.target1) / entry
        tp2_move = (entry - plan.target2) / entry
        tp3_move = (entry - target3) / entry
        liquidation_move = 1.0 / leverage - maintenance_margin_rate
        liquidation_price = entry * (1 + liquidation_move)
    cost_margin = round_trip_cost_percent * leverage
    stop_safe = stop_move <= MAX_SAFE_LEVERAGE_STOP_FRACTION * max(liquidation_move, 0.0)
    return {
        "leverage": leverage,
        "notional_per_100_margin": 100.0 * leverage,
        "gross_margin_return_tp1_pct": round(tp1_move * leverage * 100, 2),
        "gross_margin_return_tp2_pct": round(tp2_move * leverage * 100, 2),
        "gross_margin_return_tp3_pct": round(tp3_move * leverage * 100, 2),
        "estimated_costs_margin_pct": round(cost_margin * 100, 2),
        "net_margin_return_tp1_pct": round((tp1_move - round_trip_cost_percent) * leverage * 100, 2),
        "gross_margin_loss_stop_pct": round(stop_move * leverage * 100, 2),
        "net_margin_loss_stop_pct": round((stop_move + round_trip_cost_percent) * leverage * 100, 2),
        "stop_distance_percent": round(stop_move * 100, 3),
        "liquidation_move_percent": round(liquidation_move * 100, 3),
        "liquidation_price": round(liquidation_price, 8),
        "stop_inside_safe_liquidation_buffer": stop_safe,
        "suitability": "suitable" if stop_safe else "stop_too_close_to_liquidation",
    }


def _max_viable_leverage(plan: SignalPlan, direction: DecisionDirection) -> int:
    entry = (plan.entry_low + plan.entry_high) / 2
    stop_move = abs(entry - plan.stop_loss) / entry if entry else 1.0
    limit = MAX_SAFE_LEVERAGE_STOP_FRACTION / max(stop_move + MAINTENANCE_MARGIN_RATE, 1e-9)
    return max(1, int(floor(limit)))


def _finish(
    direction: DecisionDirection,
    trade_plan: V3TradePlan | None,
    *,
    reason: str,
    gate: str | None,
    items: list[EvidenceItem],
    trace: list[str],
    mtf: MultiTimeframe,
    structure_4h: MarketStructure | None,
    structure_1h: MarketStructure,
    structure_15m: MarketStructure,
    liquidity: LiquidityAnalysis,
    volume: VolumeIntelligence,
    context: MarketContext,
    setup_kind: str | None,
) -> V3Decision:
    score = evidence_score(items)
    conflicts = list(mtf.conflicts)
    if any(item.stance == "supports" for item in items) and any(item.stance == "opposes" for item in items):
        conflicts.append("recorded evidence contains both supporting and opposing readings")
    assessment = ContextualAssessment(
        strategy=STRATEGY_NAME_V3,
        multi_timeframe=mtf,
        structure_4h=structure_4h,
        structure_1h=structure_1h,
        structure_15m=structure_15m,
        liquidity=liquidity,
        volume=volume,
        context=context,
        evidence=tuple(items),
        conflicts=tuple(conflicts),
        evidence_score=score,
        confidence_label=_label(score),
        decision_reason=reason,
        trace=tuple(trace),
    )
    return V3Decision(direction=direction, trade_plan=trade_plan, assessment=assessment,
                      reason=reason, gate=gate, setup_kind=setup_kind)


def build_v3_plan(
    direction: DecisionDirection,
    *,
    entry: float,
    atr_value: float,
    structure_entry: MarketStructure,
    structure_primary: MarketStructure,
    liquidity: LiquidityAnalysis,
    parameters: PrecisionV3Parameters = PARAMETERS_V3,
) -> V3TradePlan:
    """Build a volatility-adjusted structural plan with three targets."""
    if direction == DecisionDirection.WAIT:
        raise ValueError("no plan is built for a WAIT decision")
    if atr_value <= 0 or entry <= 0:
        raise ValueError("atr and entry must be positive")
    zone = atr_value * parameters.entry_zone_atr
    entry_low, entry_high = entry - zone, entry + zone
    buffer = atr_value * parameters.structure_buffer_atr
    min_stop = max(parameters.stop_min_atr * atr_value,
                   parameters.min_stop_percent * entry)
    max_stop = min(parameters.stop_max_atr * atr_value,
                   parameters.stop_max_percent * entry)

    if direction == DecisionDirection.LONG:
        candidates: list[float] = []
        if structure_entry.supports:
            candidates.append(structure_entry.supports[0] - buffer)
        if structure_primary.supports:
            candidates.append(structure_primary.supports[0] - buffer)
        if liquidity.nearest_liquidity_below is not None:
            candidates.append(liquidity.nearest_liquidity_below - buffer)
        below = [level for level in candidates if level < entry_low - 0.2 * atr_value]
        structural = max(below) if below else None
        stop = structural if structural is not None else entry - min_stop
        # Volatility/absolute floor: never place the stop inside ordinary noise.
        stop = min(stop, entry_low - min_stop)
        if entry_high - stop > max_stop:
            raise ValueError("structural stop is wider than the maximum volatility stop")
        risk = entry_high - stop
        if risk <= 0:
            raise ValueError("stop does not leave a positive risk distance")
        levels = sorted({level for level in list(structure_entry.resistances) + list(structure_primary.resistances)
                         if level - buffer > entry_high})
        qualifying = [level - buffer for level in levels
                      if (level - buffer - entry_high) / risk >= parameters.min_reward_risk]
        if not qualifying:
            raise ValueError("no structural resistance reaches the minimum reward/risk")
        target1 = qualifying[0]
        target1_source = "structure"
        further = [level for level in qualifying if level > target1]
        if further and (further[0] - entry_high) / risk >= parameters.target2_min_rr:
            target2 = further[0]
            target2_source = "structure"
        else:
            target2 = entry_high + risk * parameters.target2_min_rr
            target2_source = "measured_move"
        if target2 <= target1:
            target2 = target1 + risk
            target2_source = "measured_move"
        third_levels = [level for level in qualifying if level > target2]
        if third_levels and (third_levels[0] - entry_high) / risk >= parameters.target3_min_rr:
            target3 = third_levels[0]
            target3_source = "structure"
        else:
            target3 = entry_high + risk * parameters.target3_min_rr
            target3_source = "measured_move"
        if target3 <= target2:
            target3 = target2 + risk
            target3_source = "measured_move"
        rr1 = (target1 - entry_high) / risk
        rr2 = (target2 - entry_high) / risk
        rr3 = (target3 - entry_high) / risk
    else:
        candidates = []
        if structure_entry.resistances:
            candidates.append(structure_entry.resistances[0] + buffer)
        if structure_primary.resistances:
            candidates.append(structure_primary.resistances[0] + buffer)
        if liquidity.nearest_liquidity_above is not None:
            candidates.append(liquidity.nearest_liquidity_above + buffer)
        above = [level for level in candidates if level > entry_high + 0.2 * atr_value]
        structural = min(above) if above else None
        stop = structural if structural is not None else entry + min_stop
        stop = max(stop, entry_high + min_stop)
        if stop - entry_low > max_stop:
            raise ValueError("structural stop is wider than the maximum volatility stop")
        risk = stop - entry_low
        if risk <= 0:
            raise ValueError("stop does not leave a positive risk distance")
        levels = sorted({level for level in list(structure_entry.supports) + list(structure_primary.supports)
                         if level + buffer < entry_low}, reverse=True)
        qualifying = [level + buffer for level in levels
                      if (entry_low - (level + buffer)) / risk >= parameters.min_reward_risk]
        if not qualifying:
            raise ValueError("no structural support reaches the minimum reward/risk")
        target1 = qualifying[0]
        target1_source = "structure"
        further = [level for level in qualifying if level < target1]
        if further and (entry_low - further[0]) / risk >= parameters.target2_min_rr:
            target2 = further[0]
            target2_source = "structure"
        else:
            target2 = entry_low - risk * parameters.target2_min_rr
            target2_source = "measured_move"
        if target2 >= target1:
            target2 = target1 - risk
            target2_source = "measured_move"
        third_levels = [level for level in qualifying if level < target2]
        if third_levels and (entry_low - third_levels[0]) / risk >= parameters.target3_min_rr:
            target3 = third_levels[0]
            target3_source = "structure"
        else:
            target3 = entry_low - risk * parameters.target3_min_rr
            target3_source = "measured_move"
        if target3 >= target2:
            target3 = target2 - risk
            target3_source = "measured_move"
        rr1 = (entry_low - target1) / risk
        rr2 = (entry_low - target2) / risk
        rr3 = (entry_low - target3) / risk

    values = (entry_low, entry_high, stop, target1, target2, target3, risk, rr1, rr2, rr3)
    if not all(value == value and abs(value) != float("inf") for value in values):
        raise ValueError("calculated trade levels are invalid")
    if direction == DecisionDirection.LONG and not (stop < entry_low <= entry_high < target1 < target2 < target3):
        raise ValueError("calculated LONG levels are not ordered")
    if direction == DecisionDirection.SHORT and not (target3 < target2 < target1 < entry_low <= entry_high < stop):
        raise ValueError("calculated SHORT levels are not ordered")
    if rr1 < parameters.min_reward_risk:
        raise ValueError(f"reward/risk {rr1:.2f}:1 is below the {parameters.min_reward_risk:.2f}:1 minimum")
    plan = SignalPlan(entry_low=entry_low, entry_high=entry_high, stop_loss=stop,
                      target1=target1, target2=target2, risk_per_unit=risk,
                      reward_risk=rr1, target2_reward_risk=rr2)
    entry_mid = (entry_low + entry_high) / 2
    stop_percent = abs(entry_mid - stop) / entry_mid
    return V3TradePlan(plan=plan, target3=target3, target1_source=target1_source,
                       target2_source=target2_source, target3_source=target3_source,
                       stop_distance_percent=stop_percent)


def _side_from_timeframes(mtf: MultiTimeframe) -> tuple[str | None, str]:
    """Pick a direction from 1H trend and 1H/4H structure without strict all-equal bias."""
    higher, primary = mtf.higher, mtf.primary
    if higher.bias != "range" and primary.bias != "range" and higher.bias != primary.bias:
        return None, f"4h bias is {higher.bias} while 1h bias is {primary.bias}"
    if primary.trend in ("bullish", "bearish"):
        side = primary.trend
    elif primary.bias in ("bullish", "bearish"):
        side = primary.bias
    else:
        return None, f"1h trend is {primary.trend} and 1h bias is {primary.bias}"
    if higher.bias not in (side, "range"):
        return None, f"4h bias is {higher.bias} against the {side} 1h direction"
    if higher.trend not in (side, "mixed", "insufficient"):
        return None, f"4h trend is {higher.trend} against the {side} 1h direction"
    if mtf.entry.bias not in (side, "range"):
        return None, f"15m structure bias is {mtf.entry.bias} against the {side} direction"
    return side, f"4h {higher.bias} / {higher.trend}, 1h {primary.bias} / {primary.trend}"


def decide_precision_v3(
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
    hourly_atr_percent: float,
    parameters: PrecisionV3Parameters = PARAMETERS_V3,
) -> V3Decision:
    trace: list[str] = []
    items: list[EvidenceItem] = []
    common = dict(mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
                  structure_15m=structure_15m, liquidity=liquidity, volume=volume, context=context)

    def wait(reason: str, gate: str) -> V3Decision:
        trace.append(f"WAIT: {reason}")
        return _finish(DecisionDirection.WAIT, None, reason=reason, gate=gate, items=items,
                       trace=trace, setup_kind=None, **common)

    trace.append("V3 human-trader read: 1H/4H direction, 15M trigger, liquidity/volume, "
                 "volatility-adjusted stop and structural targets.")
    side, detail = _side_from_timeframes(mtf)
    if side is None:
        return wait(f"No clean higher-timeframe direction: {detail}.", "multi_timeframe")
    items.append(EvidenceItem("multi_timeframe", "Multi-timeframe direction", "supports", 2.5, detail))
    trace.append(f"Direction {side}: {detail}.")
    direction = DecisionDirection.LONG if side == "bullish" else DecisionDirection.SHORT

    # Liquidity events in the recent window: an opposing trap blocks the trade,
    # a supporting sweep can be the trigger or the confirmation.
    recent_liquidity = liquidity.events_within(parameters.sweep_lookback_bars)
    supporting_sweep = False
    for liquidity_event in recent_liquidity:
        if liquidity_event.kind == "false_breakout_up" and side == "bullish":
            return wait(f"A failed breakout above {liquidity_event.level:.8g} happened "
                        f"{liquidity_event.bars_ago} bars ago; upside trap active.", "liquidity")
        if liquidity_event.kind == "false_breakout_down" and side == "bearish":
            return wait(f"A failed breakdown below {liquidity_event.level:.8g} happened "
                        f"{liquidity_event.bars_ago} bars ago; downside trap active.", "liquidity")
        if liquidity_event.kind == "stop_hunt_high":
            if side == "bullish":
                return wait(f"Highs at {liquidity_event.level:.8g} were swept and rejected "
                            f"{liquidity_event.bars_ago} bars ago against a LONG.", "liquidity")
            supporting_sweep = True
        if liquidity_event.kind == "stop_hunt_low":
            if side == "bearish":
                return wait(f"Lows at {liquidity_event.level:.8g} were swept and reclaimed "
                            f"{liquidity_event.bars_ago} bars ago against a SHORT.", "liquidity")
            supporting_sweep = True
        if liquidity_event.kind == "sweep_high" and side == "bearish":
            supporting_sweep = True
        if liquidity_event.kind == "sweep_low" and side == "bullish":
            supporting_sweep = True

    # Trigger: fresh 15M break of structure OR a supporting sweep with 15M alignment.
    event = structure_15m.last_bos
    fresh_break = (event is not None and event.direction == side
                   and event.bars_ago <= parameters.fresh_structure_bars
                   and structure_15m.bias == side)
    if fresh_break:
        setup_kind = "bos"
        items.append(EvidenceItem("confirmation_15m", "15M confirmation", "supports", 2.0,
                                  f"fresh 15m {event.kind} {side} {event.bars_ago} bars ago"))
        trace.append(f"15m structure is {side} with fresh {event.kind} {side} {event.bars_ago} bars ago.")
    elif supporting_sweep and mtf.entry.trend == side and structure_15m.bias != _opposite(side):
        setup_kind = "sweep"
        sweep = next(ev for ev in recent_liquidity
                     if (ev.kind in ("stop_hunt_low", "sweep_low") and side == "bullish")
                     or (ev.kind in ("stop_hunt_high", "sweep_high") and side == "bearish"))
        items.append(EvidenceItem("confirmation_15m", "15M confirmation", "supports", 2.0,
                                  f"supporting {sweep.kind} {sweep.bars_ago} bars ago with 15m trend {side}"))
        trace.append(f"15m trigger is a supporting {sweep.kind} {sweep.bars_ago} bars ago; "
                     f"15m trend is {mtf.entry.trend}.")
    else:
        detail = ("no 15m break of structure" if event is None
                  else f"last 15m break was {event.direction} {event.bars_ago} bars ago")
        return wait(f"No valid 15m trigger for {side}: {detail}, supporting sweep={supporting_sweep}, "
                    f"15m trend={mtf.entry.trend}.", "confirmation_15m")
    items.append(EvidenceItem("market_structure", "Market structure", "supports", 1.5,
                              f"15m structure bias {structure_15m.bias}; setup {setup_kind}"))

    # Volume: data must exist and participate. Opposing divergence blocks.
    if not volume.available:
        return wait(f"Volume data is unavailable; participation cannot be verified ({volume.reason}).", "volume")
    if volume.relative_volume is None or volume.relative_volume < parameters.min_relative_volume:
        value = volume.relative_volume if volume.relative_volume is not None else 0.0
        return wait(f"Relative volume {value:.2f}x is below the {parameters.min_relative_volume:.2f}x "
                    "threshold.", "volume")
    if volume.divergence is not None:
        opposes = (volume.divergence == "bearish" and side == "bullish") or (
            volume.divergence == "bullish" and side == "bearish")
        if opposes:
            return wait(f"{volume.divergence} volume divergence opposes a {side} trade.", "volume")
        items.append(EvidenceItem("volume", "Volume divergence", "supports", 1.0,
                                  f"{volume.divergence} volume divergence supports {side}"))
    pressure_supports = (volume.pressure == "buying" and side == "bullish") or (
        volume.pressure == "selling" and side == "bearish")
    breakout_confirmed = volume.breakout_volume == "confirmed"
    if volume.breakout_volume == "weak" and not pressure_supports:
        return wait("The break carried weak volume and volume pressure does not support the direction.",
                    "volume")
    if not (breakout_confirmed or pressure_supports or supporting_sweep):
        return wait("No directional volume or liquidity confirmation is present.", "volume")
    if breakout_confirmed:
        items.append(EvidenceItem("volume", "Breakout volume", "supports", 1.0,
                                  "break volume is above average"))
    if pressure_supports:
        items.append(EvidenceItem("volume", "Buying/selling pressure", "supports", 0.75,
                                  f"volume-weighted pressure is {volume.pressure}"))
    if supporting_sweep:
        items.append(EvidenceItem("liquidity", "Liquidity", "supports", 1.0,
                                  f"a recent sweep in the trade direction supports the entry ({setup_kind})"))
    else:
        items.append(EvidenceItem("liquidity", "Liquidity", "neutral", 0.25, liquidity.summary))
    trace.append(f"Volume confirmed: {volume.summary}; supporting sweep={supporting_sweep}.")

    # Volatility, regime and exhaustion.
    if context.volatility_regime == "high":
        return wait(f"Volatility is high: ATR is {context.atr_percent:.4%} of price.", "volatility")
    if atr_15m / entry_price < parameters.min_atr_percent_15m:
        return wait(f"15m ATR is {atr_15m / entry_price:.4%} of price, below the "
                    f"{parameters.min_atr_percent_15m:.2%} floor; noise and thin instruments are excluded.",
                    "volatility")
    if hourly_atr_percent < parameters.min_atr_percent_1h:
        return wait(f"1h ATR is {hourly_atr_percent:.4%} of price, below the "
                    f"{parameters.min_atr_percent_1h:.2%} floor.", "volatility")
    if context.momentum_exhaustion == "overbought" and side == "bullish":
        return wait("Momentum is exhausted after an overbought reading; no late LONG.", "market_context")
    if context.momentum_exhaustion == "oversold" and side == "bearish":
        return wait("Momentum is exhausted after an oversold reading; no late SHORT.", "market_context")
    expected_regime = "trending_up" if side == "bullish" else "trending_down"
    if context.regime != expected_regime and not ranging_with_directional(context, parameters):
        return wait(f"Market regime is {context.regime} with efficiency "
                    f"{context.efficiency_ratio:.2f}; it does not support a {side} trade. "
                    "Accumulation, distribution and opposing trends are not traded.",
                    "market_context")
    items.append(EvidenceItem("market_context", "Market context", "supports", 1.25,
                              f"{context.regime} regime with efficiency {context.efficiency_ratio:.2f}"))
    trace.append(f"Market context: {context.summary}.")

    # Chase guard.
    distance = (entry_price - ema20_15m) / atr_15m if atr_15m > 0 else 0.0
    extended = distance if side == "bullish" else -distance
    if extended > parameters.max_extended_atr:
        return wait(f"Price is {extended:.2f} ATR from the 15m EMA20; the move is extended and is not chased.",
                    "chase_risk")
    trace.append(f"Chase guard passed: price is {extended:.2f} ATR from the 15m EMA20 "
                 f"(limit {parameters.max_extended_atr:.2f}).")

    score = evidence_score(items)
    if score < parameters.min_evidence_score:
        return wait(f"Evidence balance is {score:.0f}/100, below the {parameters.min_evidence_score:.0f} "
                    "minimum; WAIT is returned.", "risk_reward")

    try:
        trade_plan = build_v3_plan(direction, entry=entry_price, atr_value=atr_15m,
                                   structure_entry=structure_15m, structure_primary=structure_1h,
                                   liquidity=liquidity, parameters=parameters)
    except ValueError as exc:
        return wait(f"No valid v3 plan: {exc}.", "risk_reward")

    plan = trade_plan.plan
    max_leverage = _max_viable_leverage(plan, direction)
    reason = (f"{direction.value} v3 setup ({setup_kind}): {side} higher-timeframe direction, "
              f"{plan.reward_risk:.2f}:1 to TP1 ({trade_plan.target1_source}), "
              f"TP2 {trade_plan.target2_source}, TP3 {trade_plan.target3_source}; "
              f"evidence balance {score:.0f}/100 ({_label(score)}). "
              f"The evidence balance is not a probability. Stop is "
              f"{trade_plan.stop_distance_percent:.2%} from entry; the stop is kept for "
              f"illustrative leverage up to {max_leverage}x within the half-liquidation rule.")
    trace.append(reason)
    return _finish(direction, trade_plan, reason=reason, gate=None, items=items, trace=trace,
                   setup_kind=setup_kind, **common)


def _opposite(side: str) -> str:
    return "bearish" if side == "bullish" else "bullish"


def ranging_with_directional(context: MarketContext, parameters: PrecisionV3Parameters) -> bool:
    return context.regime == "ranging" and context.efficiency_ratio >= parameters.min_efficiency_ratio


def _statuses_v3(assessment: ContextualAssessment, direction: DecisionDirection,
                 gate: str | None, setup_kind: str | None) -> dict[str, tuple[str, str]]:
    mtf = assessment.multi_timeframe
    side = "bullish" if direction == DecisionDirection.LONG else "bearish"
    statuses: dict[str, tuple[str, str]] = {
        "trend_1h": ("passed" if assessment.structure_1h.bias == side or mtf.primary.trend == side
                     else "failed", f"1h structure bias is {assessment.structure_1h.bias}, trend {mtf.primary.trend}"),
        "market_structure": ("passed" if assessment.structure_15m.bias in (side, "range") else "failed",
                             assessment.structure_15m.summary),
        "multi_timeframe": ("passed" if gate != "multi_timeframe" else "failed", mtf.summary),
        "confirmation_15m": ("passed" if gate != "confirmation_15m" else "failed",
                             f"setup kind {setup_kind or 'none'}; " + assessment.structure_15m.summary),
        "liquidity": ("passed" if gate != "liquidity" else "failed", assessment.liquidity.summary),
        "volume": ("passed", assessment.volume.summary) if assessment.volume.available and gate != "volume"
                  else ("failed", assessment.decision_reason if gate == "volume" else assessment.volume.reason),
        "volatility": ("failed" if assessment.context.volatility_regime == "high"
                       or gate == "volatility" else "passed",
                       f"volatility regime is {assessment.context.volatility_regime}"),
        "market_context": ("failed" if gate == "market_context" else "passed",
                           assessment.context.summary),
        "news_context": ("not_evaluated", assessment.context.news_status),
        "chase_risk": ("passed" if gate != "chase_risk" else "failed", "chase guard"),
        "risk_reward": ("not_evaluated" if direction == DecisionDirection.WAIT and gate != "risk_reward"
                        else "passed", assessment.decision_reason),
    }
    if gate is not None and gate in statuses:
        statuses[gate] = ("failed", assessment.decision_reason)
    return statuses


def analyze_precision_market_v3(
    *,
    hourly: CandleBatch,
    fifteen_minute: CandleBatch,
    five_minute: CandleBatch | None = None,
    config: StrategyConfig | None = None,
    now: datetime | None = None,
    indicator_cache: MutableMapping[tuple, IndicatorSnapshot] | None = None,
    universe: Collection[str] | None = None,
    news_context: Sequence[str] = (),
    parameters: PrecisionV3Parameters = PARAMETERS_V3,
) -> AnalysisResult:
    """Return a v3 human-trader LONG/SHORT/WAIT analysis of the market picture."""
    cfg = config or StrategyConfig()
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    current = current.astimezone(timezone.utc)
    symbol = hourly.candles[-1].symbol if hourly.candles else (
        fifteen_minute.candles[-1].symbol if fifteen_minute.candles else "UNKNOWN")
    market_type = hourly.candles[-1].market_type if hourly.candles else (
        fifteen_minute.candles[-1].market_type if fifteen_minute.candles else MarketType.CRYPTO)

    sources: dict[str, str] = {}
    as_of: dict[str, datetime] = {}
    ages: dict[str, float] = {}
    for label, batch in (("1h", hourly), ("15m", fifteen_minute), ("5m", five_minute)):
        if batch is not None and batch.candles:
            latest = batch.candles[-1]
            sources[label] = latest.source
            as_of[label] = latest.close_time
            ages[label] = (current - latest.received_at).total_seconds()

    def waiting(reason: str, *, indicators: Mapping[str, IndicatorSnapshot] | None = None,
                trend: str | None = None,
                diagnostics: tuple[ConditionCheck, ...] | None = None) -> AnalysisResult:
        result = _wait(symbol, market_type, current, reason, indicators=indicators, sources=sources,
                       as_of=as_of, ages=ages, trend=trend,
                       diagnostics=diagnostics if diagnostics is not None else _contextual_diagnostics())
        from dataclasses import replace
        return replace(result, strategy_name=STRATEGY_NAME_V3)

    expected_market = _market_for_symbol(symbol, universe)
    if expected_market is None:
        return waiting("Instrument is not in the configured watchlist or the refreshed supported universe.")
    if market_type != expected_market:
        return waiting("Instrument market type does not match the configured watchlist.")

    for batch, timeframe, max_age in ((hourly, "1h", cfg.max_age_1h), (fifteen_minute, "15m", cfg.max_age_15m)):
        problem = _batch_problem(batch, symbol=symbol, market_type=market_type,
                                 timeframe=timeframe, now=current, max_age=max_age)
        if problem:
            return waiting(problem)
        if len(batch.candles) < cfg.minimum_bars:
            return waiting(f"Insufficient {timeframe} history for EMA 200; need {cfg.minimum_bars} completed candles.")

    h1_last = hourly.candles[-1]
    m15_last = fifteen_minute.candles[-1]
    if h1_last.source != m15_last.source:
        return waiting("1h and 15m data come from different providers and cannot be treated as one market series.")
    if abs((h1_last.close_time - m15_last.close_time).total_seconds()) > 3600:
        return waiting("1h and 15m data windows are inconsistent.")

    indicators: dict[str, IndicatorSnapshot] = {}

    def snapshot(batch: CandleBatch) -> IndicatorSnapshot:
        key = ("snapshot", cfg.minimum_bars, _CandleWindowKey(batch.candles))
        if indicator_cache is not None and key in indicator_cache:
            return indicator_cache[key]
        result = analyze_candles(batch, minimum_bars=cfg.minimum_bars)
        if indicator_cache is not None:
            if len(indicator_cache) >= 64:
                oldest = next(iter(indicator_cache))
                del indicator_cache[oldest]
            indicator_cache[key] = result
        return result

    def aggregate(candles, factor: int, timeframe: str):
        if indicator_cache is None:
            return aggregate_candles(candles, factor, timeframe)
        key = ("aggregate", factor, timeframe, _CandleWindowKey(candles))
        if key in indicator_cache:
            return indicator_cache[key]
        result = aggregate_candles(candles, factor, timeframe)
        if len(indicator_cache) >= 64:
            oldest = next(iter(indicator_cache))
            del indicator_cache[oldest]
        indicator_cache[key] = result
        return result

    try:
        indicators["1h"] = snapshot(hourly)
        indicators["15m"] = snapshot(fifteen_minute)
    except ValueError as exc:
        return waiting(f"Indicator input is invalid: {exc}")

    hourly_ind, signal_ind = indicators["1h"], indicators["15m"]
    if hourly_ind.ema20 > hourly_ind.ema50 > hourly_ind.ema200 and hourly_ind.latest_close > hourly_ind.ema200:
        trend_1h = "BULLISH"
    elif hourly_ind.ema20 < hourly_ind.ema50 < hourly_ind.ema200 and hourly_ind.latest_close < hourly_ind.ema200:
        trend_1h = "BEARISH"
    else:
        trend_1h = "MIXED"

    try:
        four_hour = aggregate(hourly.candles, 4, "4h")
        mtf = analyze_timeframes(hourly=hourly.candles, fifteen_minute=fifteen_minute.candles,
                                 four_hour=four_hour, hourly_snapshot=hourly_ind,
                                 fifteen_minute_snapshot=signal_ind)
        structure_4h = mtf.higher.structure
        structure_1h = mtf.primary.structure
        structure_15m = mtf.entry.structure
        if structure_1h is None or structure_15m is None:
            raise ValueError("atr_value must be positive")
        liquidity = detect_liquidity(fifteen_minute.candles, atr_value=signal_ind.atr14,
                                     swings=structure_15m.swings)
        volume = analyze_volume(fifteen_minute.candles, swings=structure_15m.swings,
                                break_event=structure_15m.last_bos)
        context = analyze_context(
            fifteen_minute.candles, atr_value=signal_ind.atr14, rsi14=signal_ind.rsi14,
            structure_bias=structure_15m.bias, macd_histogram=signal_ind.macd.histogram,
            volume_available=volume.available, relative_volume=volume.relative_volume,
            news_headlines=news_context)
        decision = decide_precision_v3(
            mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
            structure_15m=structure_15m, liquidity=liquidity, volume=volume, context=context,
            entry_price=signal_ind.latest_close, ema20_15m=signal_ind.ema20,
            atr_15m=signal_ind.atr14, hourly_atr_percent=hourly_ind.atr_percent,
            parameters=parameters)
    except ValueError as exc:
        return waiting(f"Precision v3 analysis could not be completed: {exc}",
                       indicators=indicators, trend=trend_1h)

    assessment = decision.assessment
    diagnostics = _contextual_diagnostics(**_statuses_v3(assessment, decision.direction,
                                                          decision.gate, decision.setup_kind))
    reasons = tuple(assessment.trace) + (assessment.decision_reason,)
    seen: set[str] = set()
    reasons = tuple(reason for reason in reasons if not (reason in seen or seen.add(reason)))

    if decision.direction == DecisionDirection.WAIT or decision.trade_plan is None:
        result = waiting(decision.reason, indicators=indicators, trend=trend_1h, diagnostics=diagnostics)
        from dataclasses import replace
        return replace(result, reasons=reasons, contextual=assessment, failed_condition=decision.gate)

    trade_plan = decision.trade_plan
    plan = trade_plan.plan
    entry_mid = (plan.entry_low + plan.entry_high) / 2
    leverage_lines = []
    for leverage in (5, 10, 20):
        view = leverage_assessment(plan, trade_plan.target3, decision.direction, leverage)
        leverage_lines.append(
            f"{int(leverage)}x: TP1 {view['gross_margin_return_tp1_pct']:+.1f}%, "
            f"TP2 {view['gross_margin_return_tp2_pct']:+.1f}%, "
            f"TP3 {view['gross_margin_return_tp3_pct']:+.1f}%, "
            f"stop {view['gross_margin_loss_stop_pct']:+.1f}% margin "
            f"(liquidation {view['liquidation_move_percent']:.1f}% price move, "
            f"{view['suitability']})")
    plan_lines = (
        f"Entry zone {plan.entry_low:.8g} to {plan.entry_high:.8g} (mid {entry_mid:.8g}); "
        f"stop-loss {plan.stop_loss:.8g} ({trade_plan.stop_distance_percent:.2%} from entry).",
        f"TP1 {plan.target1:.8g} ({plan.reward_risk:.2f}R, {trade_plan.target1_source}); "
        f"TP2 {plan.target2:.8g} ({plan.target2_reward_risk:.2f}R, {trade_plan.target2_source}); "
        f"TP3 {trade_plan.target3:.8g} ({abs(trade_plan.target3 - entry_mid) / plan.risk_per_unit:.2f}R, "
        f"{trade_plan.target3_source}).",
        *leverage_lines,
        "Margin figures are gross price-move estimates before fees, spread, slippage and funding; "
        "the stop is always a suggestion and the user decides whether to use it.",
    )
    invalidation = (
        f"A completed 15m candle trades {'at or below' if decision.direction == DecisionDirection.LONG else 'at or above'} "
        f"the stop at {plan.stop_loss:.8g} (touch rule).",
        f"1H trend or structure stops supporting {('bullish' if decision.direction == DecisionDirection.LONG else 'bearish')} direction.",
        f"A 15m close back through {plan.entry_low if decision.direction == DecisionDirection.LONG else plan.entry_high:.8g} "
        "before entry cancels the setup.",
        "The live quote leaves the entry zone or approaches the stop; the signal is not actionable.",
        "Provider data becomes stale or incomplete.",
    )
    return AnalysisResult(
        symbol=symbol, market_type=market_type, direction=decision.direction,
        strategy_name=STRATEGY_NAME_V3, generated_at=current, trend_1h=trend_1h,
        indicators=indicators, data_sources=sources, data_as_of=as_of, data_age_seconds=ages,
        reasons=reasons + plan_lines, invalidation_conditions=invalidation, plan=plan,
        diagnostics=diagnostics, failed_condition=None, contextual=assessment)


__all__ = [
    "CONTEXTUAL_CONDITIONS",
    "PARAMETERS_V3",
    "PrecisionV3Parameters",
    "STRATEGY_NAME_V3",
    "V3Decision",
    "V3TradePlan",
    "analyze_precision_market_v3",
    "build_v3_plan",
    "decide_precision_v3",
    "leverage_assessment",
]
