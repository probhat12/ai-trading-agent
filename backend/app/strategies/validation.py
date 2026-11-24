"""Baseline-independent mandatory validation for strategy input windows."""
from __future__ import annotations

from datetime import datetime
from typing import Mapping

from app.models.market import CandleBatch, MarketType
from app.strategies.engine import AnalysisResult, DecisionDirection, StrategyConfig, _batch_problem


def validate_shared_inputs(*, symbol: str, market_type: MarketType,
                           hourly: CandleBatch, fifteen_minute: CandleBatch,
                           five_minute: CandleBatch | None, config: StrategyConfig,
                           now: datetime) -> str | None:
    """Return the mandatory data-quality failure before any challenger analyzer runs."""
    for batch, timeframe, max_age in (
        (hourly, "1h", config.max_age_1h),
        (fifteen_minute, "15m", config.max_age_15m),
    ):
        problem = _batch_problem(batch, symbol=symbol, market_type=market_type,
                                 timeframe=timeframe, now=now, max_age=max_age)
        if problem:
            return problem
        if len(batch.candles) < config.minimum_bars:
            return f"Insufficient {timeframe} history for EMA 200; need {config.minimum_bars} completed candles."
    h1_last, m15_last = hourly.candles[-1], fifteen_minute.candles[-1]
    if h1_last.source != m15_last.source:
        return "1h and 15m data come from different providers and cannot be treated as one market series."
    if abs((h1_last.close_time - m15_last.close_time).total_seconds()) > 3600:
        return "1h and 15m data windows are inconsistent."
    if config.use_5m_entry_refinement:
        if five_minute is None:
            return "5m entry refinement is enabled but 5m data is unavailable."
        problem = _batch_problem(five_minute, symbol=symbol, market_type=market_type,
                                 timeframe="5m", now=now, max_age=config.max_age_5m)
        if problem:
            return problem
        m5_last = five_minute.candles[-1]
        if m15_last.source != m5_last.source:
            return "15m and 5m data come from different providers and cannot be treated as one market series."
        if abs((m15_last.close_time - m5_last.close_time).total_seconds()) > 900:
            return "15m and 5m data windows are inconsistent."
    return None


def validation_wait_result(*, symbol: str, market_type: MarketType, now: datetime,
                           reason: str, batches: Mapping[str, CandleBatch | None],
                           strategy_name: str) -> AnalysisResult:
    sources, as_of, ages = {}, {}, {}
    for timeframe, batch in batches.items():
        if batch and batch.candles:
            latest = batch.candles[-1]
            sources[timeframe] = latest.source
            as_of[timeframe] = latest.close_time
            ages[timeframe] = (now - latest.received_at).total_seconds()
    return AnalysisResult(
        symbol=symbol, market_type=market_type, direction=DecisionDirection.WAIT,
        strategy_name=strategy_name, generated_at=now, trend_1h=None,
        indicators={}, data_sources=sources, data_as_of=as_of, data_age_seconds=ages,
        reasons=(reason,), invalidation_conditions=("Mandatory shared input validation failed.",), plan=None)
