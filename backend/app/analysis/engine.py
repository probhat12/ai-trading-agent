"""Contextual market analyst for the live signal pipeline.

This module reads the market as one picture: 4h direction built from completed
1h candles, 1h and 15m structure, liquidity behaviour, volume intelligence and
market context. It returns the same ``AnalysisResult`` the signal service already
publishes, so signal storage, lifecycle, notifications and paper testing keep
working unchanged. Every decision keeps its full trace in ``contextual``.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Collection, Mapping, MutableMapping, Sequence

from app.analysis.decision import STRATEGY_NAME, ContextualAssessment, decide
from app.analysis.liquidity import detect_liquidity
from app.analysis.multitimeframe import aggregate_candles, analyze_timeframes
from app.analysis.regime import analyze_context
from app.analysis.structure import detect_structure
from app.analysis.volume import analyze_volume
from app.indicators.technical import IndicatorSnapshot, _CandleWindowKey, analyze_candles
from app.models.market import CandleBatch, MarketType
from app.strategies.engine import (
    AnalysisResult,
    ConditionCheck,
    DecisionDirection,
    StrategyConfig,
    _batch_problem,
    _market_for_symbol,
    _wait,
)

# Reported per asset so the scanner can publish pass/fail diagnostics without
# turning WAIT evaluations into trading signals.
CONTEXTUAL_CONDITIONS: tuple[tuple[str, str], ...] = (
    ("trend_1h", "1H trend"),
    ("market_structure", "Market structure"),
    ("multi_timeframe", "Multi-timeframe"),
    ("confirmation_15m", "15M confirmation"),
    ("liquidity", "Liquidity"),
    ("volume", "Volume intelligence"),
    ("volatility", "Volatility regime"),
    ("market_context", "Market context"),
    ("news_context", "News context"),
    ("chase_risk", "Chase guard"),
    ("risk_reward", "Risk/reward"),
)


def _contextual_diagnostics(**statuses: tuple[str, str]) -> tuple[ConditionCheck, ...]:
    return tuple(
        ConditionCheck(key=key, label=label,
                       status=statuses.get(key, ("not_evaluated", ""))[0],
                       detail=statuses.get(key, ("not_evaluated", ""))[1])
        for key, label in CONTEXTUAL_CONDITIONS
    )


def _statuses(
    assessment: ContextualAssessment, direction: DecisionDirection, gate: str | None
) -> dict[str, tuple[str, str]]:
    """Turn the assessment into the published condition table."""
    mtf, structure_1h = assessment.multi_timeframe, assessment.structure_1h
    statuses: dict[str, tuple[str, str]] = {
        "trend_1h": ("passed" if structure_1h.bias != "range" else "failed",
                     f"1h structure bias is {structure_1h.bias}"),
        "market_structure": ("passed" if structure_1h.bias != "range" else "failed", structure_1h.summary),
        "multi_timeframe": ("failed" if mtf.conflicts else "passed", mtf.summary),
        "confirmation_15m": ("passed", mtf.entry.summary),
        "liquidity": ("passed", assessment.liquidity.summary),
        "volume": ("passed", assessment.volume.summary) if assessment.volume.available
                  else ("not_evaluated", assessment.volume.reason),
        "volatility": ("passed" if assessment.context.volatility_regime != "high" else "failed",
                       f"volatility regime is {assessment.context.volatility_regime}"),
        "market_context": ("passed", assessment.context.summary),
        "news_context": ("not_evaluated", assessment.context.news_status),
        "chase_risk": ("passed", "price is not extended from the 15m mean"),
        "risk_reward": ("failed" if gate == "risk_reward" else "passed",
                        assessment.decision_reason if gate == "risk_reward" else "reward/risk meets the minimum"),
    }
    if gate is not None:
        statuses[gate] = ("failed", assessment.decision_reason)
    if direction == DecisionDirection.WAIT:
        statuses.setdefault("risk_reward", ("not_evaluated", "no trade plan exists for a WAIT decision"))
        if gate != "risk_reward":
            statuses["risk_reward"] = ("not_evaluated", "no trade plan exists for a WAIT decision")
    return statuses


def analyze_contextual_market(
    *,
    hourly: CandleBatch,
    fifteen_minute: CandleBatch,
    five_minute: CandleBatch | None = None,
    config: StrategyConfig | None = None,
    now: datetime | None = None,
    indicator_cache: MutableMapping[tuple, IndicatorSnapshot] | None = None,
    universe: Collection[str] | None = None,
    news_context: Sequence[str] = (),
) -> AnalysisResult:
    """Return a LONG/SHORT/WAIT analysis of the whole market picture."""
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
        # Publish the contextual condition keys and strategy identity even when
        # the analysis stops early on missing or invalid data.
        return replace(result, strategy_name=STRATEGY_NAME)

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
    if cfg.use_5m_entry_refinement:
        if five_minute is None:
            return waiting("5m entry refinement is enabled but 5m data is unavailable.")
        problem = _batch_problem(five_minute, symbol=symbol, market_type=market_type,
                                 timeframe="5m", now=current, max_age=cfg.max_age_5m)
        if problem:
            return waiting(problem)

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
        if five_minute is not None and cfg.use_5m_entry_refinement:
            indicators["5m"] = snapshot(five_minute)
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
        decision = decide(
            mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
            structure_15m=structure_15m, liquidity=liquidity, volume=volume, context=context,
            entry_price=signal_ind.latest_close, ema20_15m=signal_ind.ema20,
            atr_15m=signal_ind.atr14, config=cfg, market_type=market_type)
    except ValueError as exc:
        return waiting(f"Contextual analysis could not be completed: {exc}",
                       indicators=indicators, trend=trend_1h)

    assessment = decision.assessment
    diagnostics = _contextual_diagnostics(**_statuses(assessment, decision.direction, decision.gate))
    reasons = tuple(assessment.trace) + (assessment.decision_reason,)
    seen: set[str] = set()
    reasons = tuple(reason for reason in reasons if not (reason in seen or seen.add(reason)))

    if decision.direction == DecisionDirection.WAIT or decision.plan is None:
        result = _wait(symbol, market_type, current, decision.reason, indicators=indicators,
                       sources=sources, as_of=as_of, ages=ages, trend=trend_1h, diagnostics=diagnostics)
        return AnalysisResult(
            symbol=result.symbol, market_type=result.market_type, direction=DecisionDirection.WAIT,
            strategy_name=STRATEGY_NAME, generated_at=result.generated_at, trend_1h=trend_1h,
            indicators=indicators, data_sources=sources, data_as_of=as_of,
            data_age_seconds=ages, reasons=reasons,
            invalidation_conditions=("No trade plan exists while the decision is WAIT.",),
            plan=None, diagnostics=diagnostics, failed_condition=decision.gate,
            contextual=assessment)

    plan = decision.plan
    invalidation = (
        f"A completed 15m candle trades {'at or below' if decision.direction == DecisionDirection.LONG else 'at or above'} "
        f"the stop at {plan.stop_loss:.8g} (touch rule; the candle does not need to close beyond it).",
        f"The 1h structure bias stops being {'bullish' if decision.direction == DecisionDirection.LONG else 'bearish'}.",
        f"A 15m close back through {plan.entry_low:.8g} before entry cancels the setup.",
        "Provider data becomes stale or incomplete.",
    )
    return AnalysisResult(
        symbol=symbol, market_type=market_type, direction=decision.direction,
        strategy_name=STRATEGY_NAME, generated_at=current, trend_1h=trend_1h,
        indicators=indicators, data_sources=sources, data_as_of=as_of, data_age_seconds=ages,
        reasons=reasons, invalidation_conditions=invalidation, plan=plan,
        diagnostics=diagnostics, failed_condition=None, contextual=assessment)


__all__ = ["CONTEXTUAL_CONDITIONS", "analyze_contextual_market", "STRATEGY_NAME"]
