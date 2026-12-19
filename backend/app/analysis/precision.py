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

from dataclasses import dataclass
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
from app.analysis.structure import MarketStructure, detect_structure
from app.analysis.volume import VolumeIntelligence, analyze_volume
from app.indicators.technical import IndicatorSnapshot, analyze_candles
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
STOP_MIN_ATR = 0.8
STOP_MAX_ATR = 2.5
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
    """Build a structural plan with a volatility floor and cap on the stop."""
    if direction == DecisionDirection.WAIT:
        raise ValueError("no plan is built for a WAIT decision")
    if atr_value <= 0:
        raise ValueError("atr must be positive")
    zone = atr_value * parameters.entry_zone_atr
    entry_low, entry_high = entry - zone, entry + zone
    buffer = atr_value * parameters.structure_buffer_atr
    min_stop_distance = parameters.stop_min_atr * atr_value
    max_stop_distance = parameters.stop_max_atr * atr_value

    if direction == DecisionDirection.LONG:
        candidates: list[float] = []
        if structure_entry.supports:
            candidates.append(structure_entry.supports[0] - buffer)
        if structure_primary.supports:
            candidates.append(structure_primary.supports[0] - buffer)
        if liquidity.nearest_liquidity_below is not None:
            candidates.append(liquidity.nearest_liquidity_below - buffer)
        below = [level for level in candidates if level < entry_low - 0.2 * atr_value]
        stop = max(below) if below else entry - 1.5 * atr_value
        # Volatility floor: keep the stop away from ordinary 15m noise.
        stop = min(stop, entry_low - min_stop_distance)
        if entry - stop > max_stop_distance:
            raise ValueError("structural stop is wider than the maximum volatility stop")
        risk = entry_high - stop
        if risk <= 0:
            raise ValueError("stop does not leave a positive risk distance")
        above = sorted({level for level in list(structure_entry.resistances) + list(structure_primary.resistances)
                        if level - buffer > entry_high})
        qualifying = [level - buffer for level in above
                      if (level - buffer - entry_high) / risk >= parameters.min_reward_risk]
        if not qualifying:
            raise ValueError("no structural resistance reaches the minimum reward/risk")
        target1 = qualifying[0]
        further = [level for level in qualifying if level > target1]
        target2 = further[0] if further else target1 + risk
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
        stop = min(above_stop) if above_stop else entry + 1.5 * atr_value
        # Volatility floor: keep the stop away from ordinary 15m noise.
        stop = max(stop, entry_high + min_stop_distance)
        if stop - entry > max_stop_distance:
            raise ValueError("structural stop is wider than the maximum volatility stop")
        risk = stop - entry_low
        if risk <= 0:
            raise ValueError("stop does not leave a positive risk distance")
        below = sorted({level for level in list(structure_entry.supports) + list(structure_primary.supports)
                        if level + buffer < entry_low}, reverse=True)
        qualifying = [level + buffer for level in below
                      if (entry_low - (level + buffer)) / risk >= parameters.min_reward_risk]
        if not qualifying:
            raise ValueError("no structural support reaches the minimum reward/risk")
        target1 = qualifying[0]
        further = [level for level in qualifying if level < target1]
        target2 = further[0] if further else target1 - risk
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
    if rr1 < parameters.min_reward_risk:
        raise ValueError(f"reward/risk {rr1:.2f}:1 is below the {parameters.min_reward_risk:.2f}:1 minimum")
    return SignalPlan(entry_low=entry_low, entry_high=entry_high, stop_loss=stop, target1=target1,
                      target2=target2, risk_per_unit=risk, reward_risk=rr1, target2_reward_risk=rr2)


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

    reason = (f"{direction.value} precision setup: 4h/1h/15m {side} alignment, fresh 15m "
              f"{event.kind} {side}, {plan.reward_risk:.2f}:1 reward/risk, evidence balance "
              f"{score:.0f}/100 ({_label(score)}). The evidence balance is not a probability.")
    trace.append(reason)
    return _finish(direction, plan, reason=reason, gate=None, items=items, trace=trace, **common)


def _statuses(assessment: ContextualAssessment, direction: DecisionDirection,
              gate: str | None) -> dict[str, tuple[str, str]]:
    mtf = assessment.multi_timeframe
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
    try:
        indicators["1h"] = analyze_candles(hourly, minimum_bars=cfg.minimum_bars)
        indicators["15m"] = analyze_candles(fifteen_minute, minimum_bars=cfg.minimum_bars)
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
        four_hour = aggregate_candles(hourly.candles, 4, "4h")
        structure_1h = detect_structure(hourly.candles, atr_value=hourly_ind.atr14)
        structure_15m = detect_structure(fifteen_minute.candles, atr_value=signal_ind.atr14)
        liquidity = detect_liquidity(fifteen_minute.candles, atr_value=signal_ind.atr14,
                                     swings=structure_15m.swings)
        volume = analyze_volume(fifteen_minute.candles, swings=structure_15m.swings,
                                break_event=structure_15m.last_bos)
        context = analyze_context(
            fifteen_minute.candles, atr_value=signal_ind.atr14, rsi14=signal_ind.rsi14,
            structure_bias=structure_15m.bias, macd_histogram=signal_ind.macd.histogram,
            volume_available=volume.available, relative_volume=volume.relative_volume,
            news_headlines=news_context)
        mtf = analyze_timeframes(hourly=hourly.candles, fifteen_minute=fifteen_minute.candles,
                                 four_hour=four_hour)
        decision = decide_precision(
            mtf=mtf, structure_4h=mtf.higher.structure, structure_1h=structure_1h,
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
    invalidation = (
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
