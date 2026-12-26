"""Precision contextual market analyst (v2).

The v1 contextual engine is kept unchanged for comparison. This v2 engine keeps
the same causal feature layer (completed candles only) and adds stricter
evidence gates derived from the staging audit:

* 4H, 1H and 15M structure must agree with the trade direction.
* A fresh 15M BOS/CHOCH in the trade direction is required.
* Directional liquidity/volume confirmation is required, and opposing sweeps,
  opposing volume divergence or weak participation block the setup.
* Only directional, efficient regimes qualify (no ranging/accumulation/
  distribution trades), and volatility must be above a minimum floor so pegged
  or near-dead instruments cannot produce noise stops and fake reward/risk.
* Stops are placed beyond structure with a volatility floor and a maximum
  volatility cap; target 1 must come from a real structure/liquidity level at
  a minimum 2:1 reward/risk. No fallback target is invented.

Every reading is written to the decision trace. The evidence score remains a
balance of recorded readings, not a probability.
"""
from __future__ import annotations

from dataclasses import dataclass, replace as dataclass_replace
from datetime import datetime, timezone
from typing import Collection, Mapping, MutableMapping, Sequence

from app.analysis.decision import (
    ContextualAssessment,
    Decision,
    EvidenceItem,
    _label,
    evidence_score,
)
from app.analysis.engine import CONTEXTUAL_CONDITIONS, _contextual_diagnostics
from app.analysis.liquidity import LiquidityAnalysis, detect_liquidity
from app.analysis.multitimeframe import MultiTimeframe, aggregate_candles, analyze_timeframes
from app.analysis.regime import MarketContext, analyze_context
from app.analysis.risk import (
    DEFAULT_ACCOUNT_EQUITY,
    DEFAULT_RISK_PERCENT,
    ROUND_TRIP_COST_RATE,
    RiskParameters,
    build_risk_plan,
    build_risk_profile,
)
from app.analysis.structure import MarketStructure, detect_structure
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

STRATEGY_NAME_V2 = "contextual_market_analysis_v2"

# Fixed, pre-registered precision parameters (not fitted to the staging trades).
MIN_EVIDENCE_SCORE_V2 = 55.0
MIN_REWARD_RISK_V2 = 2.0
MIN_RELATIVE_VOLUME_V2 = 0.8
MIN_ATR_PERCENT_15M = 0.0015  # 0.15%
MIN_ATR_PERCENT_1H = 0.0025   # 0.25%
MIN_EFFICIENCY_RATIO = 0.25
MAX_EXTENDED_ATR = 2.0
FRESH_STRUCTURE_BARS = 8
# V3.2 calibrated structural stop minimums were 2.5-3.5 ATR; the production
# engine uses 2.5 ATR as the lower calibration bound combined with structure and
# a cost-aware floor. It is not a universal fixed stop distance.
STOP_MIN_ATR = 2.5
STOP_MAX_ATR = 5.0
STOP_MAX_PERCENT = 0.05
MIN_NET_REWARD_RISK = 1.0
MAX_COST_FRACTION_OF_RISK = 0.33
STRUCTURE_BUFFER_ATR = 0.35
ENTRY_ZONE_ATR = 0.1


@dataclass(frozen=True)
class PrecisionParameters:
    min_evidence_score: float = MIN_EVIDENCE_SCORE_V2
    min_reward_risk: float = MIN_REWARD_RISK_V2
    min_relative_volume: float = MIN_RELATIVE_VOLUME_V2
    min_atr_percent_15m: float = MIN_ATR_PERCENT_15M
    min_atr_percent_1h: float = MIN_ATR_PERCENT_1H
    min_efficiency_ratio: float = MIN_EFFICIENCY_RATIO
    max_extended_atr: float = MAX_EXTENDED_ATR
    fresh_structure_bars: int = FRESH_STRUCTURE_BARS
    stop_min_atr: float = STOP_MIN_ATR
    stop_max_atr: float = STOP_MAX_ATR
    stop_max_percent: float = STOP_MAX_PERCENT
    min_net_reward_risk: float = MIN_NET_REWARD_RISK
    max_cost_fraction_of_risk: float = MAX_COST_FRACTION_OF_RISK
    structure_buffer_atr: float = STRUCTURE_BUFFER_ATR
    entry_zone_atr: float = ENTRY_ZONE_ATR


PARAMETERS = PrecisionParameters()


def _finish(
    direction: DecisionDirection,
    plan: SignalPlan | None,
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
) -> Decision:
    score = evidence_score(items)
    conflicts = list(mtf.conflicts)
    if any(item.stance == "supports" for item in items) and any(item.stance == "opposes" for item in items):
        conflicts.append("recorded evidence contains both supporting and opposing readings")
    assessment = ContextualAssessment(
        strategy=STRATEGY_NAME_V2,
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
    return Decision(direction=direction, plan=plan, assessment=assessment, reason=reason, gate=gate)


def _build_plan_v2(
    direction: DecisionDirection,
    *,
    entry: float,
    atr_value: float,
    structure_entry: MarketStructure,
    structure_primary: MarketStructure,
    liquidity: LiquidityAnalysis,
    parameters: PrecisionParameters,
) -> SignalPlan:
    """Build a structure/volatility/cost-aware plan with three targets."""
    risk_parameters = RiskParameters(
        entry_zone_atr=parameters.entry_zone_atr,
        structure_buffer_atr=parameters.structure_buffer_atr,
        stop_min_atr=parameters.stop_min_atr,
        stop_max_atr=parameters.stop_max_atr,
        stop_max_percent=parameters.stop_max_percent,
        min_reward_risk=parameters.min_reward_risk,
        min_net_reward_risk=parameters.min_net_reward_risk,
        max_cost_fraction_of_risk=parameters.max_cost_fraction_of_risk,
        round_trip_cost_rate=ROUND_TRIP_COST_RATE,
    )
    return build_risk_plan(
        direction, entry=entry, atr_value=atr_value,
        structure_entry=structure_entry, structure_primary=structure_primary,
        liquidity=liquidity, parameters=risk_parameters,
    )


def decide_precision(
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
    parameters: PrecisionParameters = PARAMETERS,
) -> Decision:
    trace: list[str] = []
    items: list[EvidenceItem] = []
    common = dict(mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
                  structure_15m=structure_15m, liquidity=liquidity, volume=volume, context=context)

    def wait(reason: str, gate: str) -> Decision:
        trace.append(f"WAIT: {reason}")
        return _finish(DecisionDirection.WAIT, None, reason=reason, gate=gate, items=items,
                       trace=trace, **common)

    trace.append("V2 precision read: 4h/1h/15m structure, liquidity, volume and regime must all confirm.")
    if mtf.conflicts:
        return wait("Timeframes conflict and the engine does not trade a conflicted picture: "
                    + "; ".join(mtf.conflicts) + ".", "multi_timeframe")

    # 1. Full higher-timeframe alignment.
    if mtf.higher.bias in ("bullish", "bearish") and mtf.higher.bias == mtf.primary.bias:
        side = mtf.higher.bias
        items.append(EvidenceItem("multi_timeframe", "Multi-timeframe direction", "supports", 2.5,
                                  f"4h and 1h both read {side}"))
        trace.append(f"4h and 1h both read {side}.")
    else:
        return wait(f"4h is {mtf.higher.bias} and 1h is {mtf.primary.bias}; directional trades now require both "
                    "higher timeframes to agree.", "multi_timeframe")

    direction = DecisionDirection.LONG if side == "bullish" else DecisionDirection.SHORT

    # 2. 15m structure: aligned bias and a fresh BOS/CHOCH in the same direction.
    event = structure_15m.last_bos
    fresh_break = (event is not None and event.direction == side
                   and event.bars_ago <= parameters.fresh_structure_bars
                   and structure_15m.bias == side)
    if not fresh_break:
        detail = ("no fresh 15m break of structure" if event is None
                  else f"last 15m break was {event.direction} {event.bars_ago} bars ago")
        return wait(f"15m structure does not confirm {side}: bias is {structure_15m.bias} and {detail}.",
                    "confirmation_15m")
    items.append(EvidenceItem("confirmation_15m", "15M confirmation", "supports", 2.0,
                              f"fresh 15m {event.kind} {side} {event.bars_ago} bars ago"))
    items.append(EvidenceItem("market_structure", "Market structure", "supports", 1.5,
                              f"15m structure is {side}; last break {event.kind} {side} at {event.level:.8g}"))
    trace.append(f"15m structure is {side} with fresh {event.kind} {side} {event.bars_ago} bars ago.")

    # 3. Liquidity: an opposing trap blocks the trade. A supporting sweep or a
    # confirmed breakout with volume provides the directional trigger.
    recent_liquidity = liquidity.events_within(5)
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

    # 4. Volume: data must exist and participate. Opposing divergence blocks.
    if not volume.available:
        return wait(f"Volume data is unavailable; participation cannot be verified ({volume.reason}).", "volume")
    if volume.relative_volume is None or volume.relative_volume < parameters.min_relative_volume:
        value = volume.relative_volume if volume.relative_volume is not None else 0.0
        return wait(f"Relative volume {value:.2f}x is below the {parameters.min_relative_volume:.2f}x "
                    "precision threshold.", "volume")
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
        return wait("The break of structure carried weak volume and volume pressure does not support the direction.",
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
                                  "a recent sweep in the trade direction supports the entry"))
    else:
        items.append(EvidenceItem("liquidity", "Liquidity", "neutral", 0.25, liquidity.summary))
    trace.append(f"Volume confirmed: {volume.summary}; supporting sweep={supporting_sweep}.")

    # 5. Regime, efficiency, volatility floor and exhaustion.
    if context.volatility_regime == "high":
        return wait(f"Volatility is high: ATR is {context.atr_percent:.4%} of price.", "volatility")
    if atr_15m / entry_price < parameters.min_atr_percent_15m:
        return wait(f"15m ATR is {atr_15m / entry_price:.4%} of price, below the "
                    f"{parameters.min_atr_percent_15m:.2%} volatility floor; noise and pegged instruments are excluded.",
                    "volatility")
    if hourly_atr_percent < parameters.min_atr_percent_1h:
        return wait(f"1h ATR is {hourly_atr_percent:.4%} of price, below the "
                    f"{parameters.min_atr_percent_1h:.2%} volatility floor.", "volatility")
    if context.momentum_exhaustion == "overbought" and side == "bullish":
        return wait("Momentum is exhausted after an overbought reading; no late LONG.", "market_context")
    if context.momentum_exhaustion == "oversold" and side == "bearish":
        return wait("Momentum is exhausted after an oversold reading; no late SHORT.", "market_context")
    expected_regime = "trending_up" if side == "bullish" else "trending_down"
    if context.regime != expected_regime:
        return wait(f"Market regime is {context.regime}, not {expected_regime}; ranging and reversal "
                    "contexts are not traded by the precision engine.", "market_context")
    if context.efficiency_ratio < parameters.min_efficiency_ratio:
        return wait(f"Efficiency ratio {context.efficiency_ratio:.2f} is below the "
                    f"{parameters.min_efficiency_ratio:.2f} directional threshold.", "market_context")
    items.append(EvidenceItem("market_context", "Market context", "supports", 1.25,
                              f"{context.regime} regime with efficiency {context.efficiency_ratio:.2f}"))
    trace.append(f"Market context: {context.summary}.")

    # 6. Chase guard.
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
                    "precision minimum; WAIT is returned.", "risk_reward")

    try:
        plan = _build_plan_v2(direction, entry=entry_price, atr_value=atr_15m,
                              structure_entry=structure_15m, structure_primary=structure_1h,
                              liquidity=liquidity, parameters=parameters)
    except ValueError as exc:
        return wait(f"No valid precision plan: {exc}.", "risk_reward")

    risk_profile = build_risk_profile(plan, direction, context=context, mtf=mtf, volume=volume)
    if not risk_profile["suitable_leverages"]:
        return wait("The trade is unsuitable at the supported leverage options (5x, 10x, 20x): "
                    + "; ".join(view["suitability_reason"] for view in risk_profile["position_sizing"].values()
                                 if view.get("suitability_reason") or "risk or margin limits") + ".",
                    "risk_reward")
    plan = dataclass_replace(plan, risk_profile=risk_profile)
    reason = (f"{direction.value} precision setup: 4h/1h/15m {side} alignment, fresh 15m "
              f"{event.kind} {side}, {plan.reward_risk:.2f}:1 gross reward/risk "
              f"({plan.net_reward_risk:.2f}:1 after estimated costs), evidence balance "
              f"{score:.0f}/100 ({_label(score)}). The evidence balance is not a probability. "
              f"Suggested stop {plan.stop_loss:.8g} ({plan.stop_source}); TP1 {plan.target1:.8g}, "
              f"TP2 {plan.target2:.8g}, TP3 {plan.target3:.8g}. Leverage changes required margin, "
              "not the account risk at the stop.")
    trace.append(reason)
    return _finish(direction, plan, reason=reason, gate=None, items=items, trace=trace, **common)


# Entry gates in the order the precision engine applies them. Only used to
# report which conditions a WAIT cycle reached; it never changes a decision.
GATE_ORDER = ("multi_timeframe", "confirmation_15m", "liquidity", "volume",
              "volatility", "market_context", "chase_risk", "risk_reward")


def _wait_statuses(assessment: ContextualAssessment,
                   gate: str | None) -> dict[str, tuple[str, str]]:
    """Condition outcomes for a WAIT cycle, without an assumed trade side.

    A WAIT has no LONG or SHORT direction, so nothing is compared with an
    invented side. A gate is ``failed`` only when it stopped the cycle,
    ``passed`` when the cycle moved past it, and ``not_evaluated`` when the
    cycle never reached it.
    """
    mtf = assessment.multi_timeframe
    structure_1h = assessment.structure_1h
    structure_15m = assessment.structure_15m
    gate_index = GATE_ORDER.index(gate) if gate in GATE_ORDER else None

    def gate_status(key: str, passed_detail: str) -> tuple[str, str]:
        if gate_index is None:
            return ("not_evaluated", "the cycle recorded no blocking gate")
        index = GATE_ORDER.index(key)
        if index < gate_index:
            return ("passed", passed_detail)
        if index == gate_index:
            return ("failed", assessment.decision_reason)
        return ("not_evaluated", f"not reached: the cycle stopped at {gate}")

    return {
        "trend_1h": ("passed" if structure_1h.bias != "range" else "failed",
                     f"1h structure bias is {structure_1h.bias}"),
        "market_structure": ("passed" if structure_15m.bias != "range" else "failed",
                             structure_15m.summary),
        "multi_timeframe": gate_status("multi_timeframe", mtf.summary),
        "confirmation_15m": gate_status("confirmation_15m", structure_15m.summary),
        "liquidity": gate_status("liquidity", assessment.liquidity.summary),
        "volume": gate_status("volume", assessment.volume.summary if assessment.volume.available
                              else assessment.volume.reason),
        "volatility": gate_status("volatility",
                                  f"volatility regime is {assessment.context.volatility_regime}"),
        "market_context": gate_status("market_context", assessment.context.summary),
        "news_context": ("not_evaluated", assessment.context.news_status),
        "chase_risk": gate_status("chase_risk", "chase guard"),
        "risk_reward": gate_status("risk_reward", assessment.decision_reason),
    }


def _statuses(assessment: ContextualAssessment, direction: DecisionDirection,
              gate: str | None) -> dict[str, tuple[str, str]]:
    mtf = assessment.multi_timeframe
    if direction == DecisionDirection.WAIT:
        return _wait_statuses(assessment, gate)
    side = "bullish" if direction == DecisionDirection.LONG else "bearish"
    statuses: dict[str, tuple[str, str]] = {
        "trend_1h": ("passed" if assessment.structure_1h.bias == side else "failed",
                     f"1h structure bias is {assessment.structure_1h.bias}"),
        "market_structure": ("passed" if assessment.structure_15m.bias == side else "failed",
                             assessment.structure_15m.summary),
        "multi_timeframe": ("failed" if mtf.conflicts or mtf.alignment not in ("aligned_bullish", "aligned_bearish")
                            else "passed", mtf.summary),
        "confirmation_15m": ("passed", assessment.structure_15m.summary),
        "liquidity": ("passed", assessment.liquidity.summary),
        "volume": ("passed", assessment.volume.summary) if assessment.volume.available
                  else ("failed", assessment.volume.reason),
        "volatility": ("failed" if assessment.context.volatility_regime == "high"
                       or gate == "volatility" else "passed",
                       f"volatility regime is {assessment.context.volatility_regime}"),
        "market_context": ("passed", assessment.context.summary),
        "news_context": ("not_evaluated", assessment.context.news_status),
        "chase_risk": ("passed" if gate != "chase_risk" else "failed", "chase guard"),
        "risk_reward": ("not_evaluated" if direction == DecisionDirection.WAIT and gate != "risk_reward"
                        else "passed", assessment.decision_reason),
    }
    if gate is not None and gate in statuses:
        statuses[gate] = ("failed", assessment.decision_reason)
    return statuses


def analyze_precision_market(
    *,
    hourly: CandleBatch,
    fifteen_minute: CandleBatch,
    five_minute: CandleBatch | None = None,
    config: StrategyConfig | None = None,
    now: datetime | None = None,
    indicator_cache: MutableMapping[tuple, IndicatorSnapshot] | None = None,
    universe: Collection[str] | None = None,
    news_context: Sequence[str] = (),
    parameters: PrecisionParameters = PARAMETERS,
) -> AnalysisResult:
    """Return a high-precision LONG/SHORT/WAIT analysis of the whole market picture."""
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
        return replace(result, strategy_name=STRATEGY_NAME_V2)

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
        decision = decide_precision(
            mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
            structure_15m=structure_15m, liquidity=liquidity, volume=volume, context=context,
            entry_price=signal_ind.latest_close, ema20_15m=signal_ind.ema20,
            atr_15m=signal_ind.atr14, hourly_atr_percent=hourly_ind.atr_percent,
            parameters=parameters)
    except ValueError as exc:
        return waiting(f"Precision analysis could not be completed: {exc}",
                       indicators=indicators, trend=trend_1h)

    assessment = decision.assessment
    diagnostics = _contextual_diagnostics(**_statuses(assessment, decision.direction, decision.gate))
    reasons = tuple(assessment.trace) + (assessment.decision_reason,)
    seen: set[str] = set()
    reasons = tuple(reason for reason in reasons if not (reason in seen or seen.add(reason)))

    if decision.direction == DecisionDirection.WAIT or decision.plan is None:
        result = waiting(decision.reason, indicators=indicators, trend=trend_1h, diagnostics=diagnostics)
        from dataclasses import replace
        return replace(result, reasons=reasons, contextual=assessment, failed_condition=decision.gate)

    plan = decision.plan
    risk_profile = plan.risk_profile or {}
    entry_mid = (plan.entry_low + plan.entry_high) / 2
    cost_percent = ROUND_TRIP_COST_RATE * 100.0
    plan_lines = (
        f"Risk plan: entry zone {plan.entry_low:.8g} to {plan.entry_high:.8g} (mid {entry_mid:.8g}); "
        f"suggested stop-loss {plan.stop_loss:.8g} ({plan.stop_source}, "
        f"{plan.stop_atr_multiple:.2f} ATR, {(plan.stop_distance_percent or 0.0):.2%} from entry). "
        f"{plan.stop_explanation}",
        f"Targets: TP1 {plan.target1:.8g} ({plan.reward_risk:.2f}R gross / "
        f"{plan.net_reward_risk:.2f}R net, {plan.target1_source or 'structure'}); "
        f"TP2 {plan.target2:.8g} ({plan.target2_reward_risk:.2f}R gross / "
        f"{plan.net_target2_reward_risk:.2f}R net, {plan.target2_source or 'structure'}); "
        f"TP3 {plan.target3:.8g} ({plan.target3_reward_risk:.2f}R gross / "
        f"{plan.net_target3_reward_risk:.2f}R net, {plan.target3_source or 'structure'}).",
        f"Estimated round-trip trading costs are {cost_percent:.2f}% of notional (10 bps fee per side, "
        "5 bps slippage per side, 2 bps spread round trip; funding is not included). "
        "Net reward/risk subtracts these costs from each target and adds them to the loss at the stop.",
        "Leverage (5x, 10x, 20x) changes required margin and liquidation distance only; "
        "position size is recalculated from account risk and the stop distance, so a wider stop "
        "gives a smaller position, never a larger one for the same risk budget.",
        "Market regime and low-volatility context are recorded as quality considerations, not as "
        "proof of a trading edge. This is not a profitability or win-rate claim.",
    )
    for note in (risk_profile.get("market_context") or {}).get("notes", []):
        plan_lines = plan_lines + (note,)
    for warning in risk_profile.get("warnings", []):
        plan_lines = plan_lines + (f"Risk warning: {warning}",)
    reasons = tuple(dict.fromkeys(reasons + plan_lines))
    invalidation = (
        plan.stop_explanation,
        f"A completed 15m candle trades {'at or below' if decision.direction == DecisionDirection.LONG else 'at or above'} "
        f"the stop at {plan.stop_loss:.8g} (touch rule).",
        f"The 1h structure bias stops being {'bullish' if decision.direction == DecisionDirection.LONG else 'bearish'}.",
        f"A 15m close back through {plan.entry_low:.8g} before entry cancels the setup.",
        "The live quote leaves the entry zone or approaches the stop; the signal is not actionable.",
        "Provider data becomes stale or incomplete.",
    )
    return AnalysisResult(
        symbol=symbol, market_type=market_type, direction=decision.direction,
        strategy_name=STRATEGY_NAME_V2, generated_at=current, trend_1h=trend_1h,
        indicators=indicators, data_sources=sources, data_as_of=as_of, data_age_seconds=ages,
        reasons=reasons, invalidation_conditions=invalidation, plan=plan,
        diagnostics=diagnostics, failed_condition=None, contextual=assessment)


__all__ = [
    "CONTEXTUAL_CONDITIONS",
    "PARAMETERS",
    "PrecisionParameters",
    "STRATEGY_NAME_V2",
    "analyze_precision_market",
    "decide_precision",
]
