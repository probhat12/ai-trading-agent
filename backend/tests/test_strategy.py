import math
from decimal import Decimal
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles
from app.strategies.engine import (
    AnalysisResult, DecisionDirection, StrategyConfig, _make_plan, analyze_market,
)
from app.indicators.technical import SupportResistance, analyze_candles

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def build_series(*, symbol, market, timeframe, count, slope, amplitude, period, end_time, source, volume=True, phase=1.5):
    delta = {"1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[timeframe]
    start = end_time - delta * count
    rows = []
    for i in range(count):
        close = 100 + slope * i + amplitude * math.sin((2 * math.pi * i) / period + phase)
        previous = 100 + slope * max(0, i - 1) + amplitude * math.sin((2 * math.pi * max(0, i - 1)) / period + phase)
        opened = start + delta * i
        rows.append(OHLCVCandle(
            symbol=symbol, market_type=market, timeframe=timeframe,
            open_time=opened, close_time=opened + delta, received_at=end_time + timedelta(minutes=2),
            source=source, open=previous, high=max(previous, close) + 0.15,
            low=min(previous, close) - 0.15, close=close,
            volume=(100 + (i % 7) if volume else None), is_closed=True,
        ))
    return normalize_candles(rows)


def bundles(direction="long", *, market=MarketType.CRYPTO, symbol="BTC/USDT", count=240, include_5m=False):
    end = BASE + timedelta(days=20)
    signs = 1 if direction == "long" else -1
    provider = "binance_spot" if market == MarketType.CRYPTO else "twelvedata_fx"
    phase = 1.5 if signs > 0 else 5.0
    h1 = build_series(symbol=symbol, market=market, timeframe="1h", count=count, slope=signs * 0.05, amplitude=0.1, period=16, end_time=end, source=provider, volume=market == MarketType.CRYPTO, phase=phase)
    m15 = build_series(symbol=symbol, market=market, timeframe="15m", count=count, slope=signs * 0.01, amplitude=0.15, period=12, end_time=end, source=provider, volume=market == MarketType.CRYPTO, phase=phase)
    m5 = build_series(symbol=symbol, market=market, timeframe="5m", count=count, slope=signs * 0.004, amplitude=0.015, period=16, end_time=end, source=provider, volume=market == MarketType.CRYPTO, phase=phase) if include_5m else None
    return h1, m15, m5, end + timedelta(minutes=3)


def test_long_and_short_confirmation_generate_levels_and_keep_provenance():
    for expected in ("long", "short"):
        h1, m15, _, now = bundles(expected)
        result = analyze_market(hourly=h1, fifteen_minute=m15, now=now)
        assert result.direction == (DecisionDirection.LONG if expected == "long" else DecisionDirection.SHORT), result.reasons
        assert result.plan is not None
        assert result.plan.reward_risk >= 1.5
        assert result.data_sources["1h"] == "binance_spot"
        assert result.data_sources["15m"] == "binance_spot"
        assert "not a calibrated probability" in result.reasons[-1]
        assert result.data_age_seconds["15m"] >= 0
        if expected == "long":
            assert result.plan.stop_loss < result.plan.entry_low < result.plan.target1 < result.plan.target2
        else:
            assert result.plan.target2 < result.plan.target1 < result.plan.entry_low < result.plan.stop_loss


def test_forex_uses_same_rules_and_preserves_provider_identity_without_volume():
    h1, m15, _, now = bundles("long", market=MarketType.FOREX, symbol="EUR/USD")
    result = analyze_market(hourly=h1, fifteen_minute=m15, now=now)
    assert result.market_type == MarketType.FOREX
    assert result.data_sources["1h"] == "twelvedata_fx"
    assert result.direction == DecisionDirection.LONG
    assert result.indicators["15m"].volume is None


def test_condition_diagnostics_report_pass_and_fail_without_changing_thresholds():
    h1, m15, _, now = bundles("long")
    qualified = analyze_market(hourly=h1, fifteen_minute=m15, now=now)
    assert qualified.direction == DecisionDirection.LONG
    assert qualified.failed_condition is None
    statuses = {check.key: check.status for check in qualified.diagnostics}
    for key in ("trend_1h", "confirmation_15m", "ema20_ema50_alignment", "rsi_range",
                "macd_direction", "risk_reward"):
        assert statuses[key] == "passed", (key, statuses)

    _, down_15m, _, _ = bundles("short")
    conflict = analyze_market(hourly=h1, fifteen_minute=down_15m, now=now)
    conflict_statuses = {check.key: check.status for check in conflict.diagnostics}
    assert conflict.failed_condition == "confirmation_15m"
    assert conflict_statuses["trend_1h"] == "passed"
    assert conflict_statuses["confirmation_15m"] == "failed"
    assert conflict_statuses["risk_reward"] == "not_evaluated"

    strict = analyze_market(hourly=h1, fifteen_minute=m15, now=now,
                            config=StrategyConfig(min_risk_reward=100))
    strict_statuses = {check.key: check.status for check in strict.diagnostics}
    assert strict.failed_condition == "risk_reward"
    assert strict_statuses["risk_reward"] == "failed"
    assert StrategyConfig().min_risk_reward == 1.5


def test_wait_when_15m_momentum_conflicts_or_insufficient_history():
    h1, m15, _, now = bundles("long")
    _, down_m15, _, _ = bundles("short")
    conflict = analyze_market(hourly=h1, fifteen_minute=down_m15, now=now)
    assert conflict.direction == DecisionDirection.WAIT
    assert "confirmation" in conflict.reasons[0]
    too_short = analyze_market(hourly=CandleBatch(candles=h1.candles[-199:]), fifteen_minute=m15, now=now)
    assert too_short.direction == DecisionDirection.WAIT
    assert "Insufficient" in too_short.reasons[0]


def test_wait_for_open_stale_missing_inconsistent_or_unsupported_data():
    h1, m15, _, now = bundles("long")
    partial = CandleBatch(candles=m15.candles[:-1] + (m15.candles[-1].model_copy(update={"is_closed": False}),))
    partial_result = analyze_market(hourly=h1, fifteen_minute=partial, now=now)
    assert "unfinished" in partial_result.reasons[0]
    assert partial_result.data_sources["15m"] == "binance_spot"
    assert partial_result.data_as_of["15m"] == m15.candles[-1].close_time
    stale = analyze_market(hourly=h1, fifteen_minute=m15, now=now + timedelta(hours=3))
    assert "stale" in stale.reasons[0]
    assert stale.data_sources["15m"] == "binance_spot"
    gap_rows = list(m15.candles)
    gap_rows.pop(-2)
    gap = normalize_candles(gap_rows)
    assert "missing intervals" in analyze_market(hourly=h1, fifteen_minute=gap, now=now).reasons[0]
    other_hourly = CandleBatch(candles=tuple(c.model_copy(update={"symbol": "DOGE/USDT"}) for c in h1.candles))
    other_symbol = CandleBatch(candles=tuple(c.model_copy(update={"symbol": "DOGE/USDT"}) for c in m15.candles))
    assert "watchlist" in analyze_market(hourly=other_hourly, fifteen_minute=other_symbol, now=now).reasons[0]


def test_minimum_reward_risk_and_volatility_are_wait_conditions():
    h1, m15, _, now = bundles("long")
    result = analyze_market(hourly=h1, fifteen_minute=m15, now=now, config=StrategyConfig(min_risk_reward=100))
    assert result.direction == DecisionDirection.WAIT
    volatile_rows = []
    for i, original in enumerate(m15.candles):
        volatile_rows.append(original.model_copy(update={"high": original.high * Decimal("1.2"), "low": original.low * Decimal("0.8")}))
    volatile = CandleBatch(candles=tuple(volatile_rows))
    result = analyze_market(hourly=h1, fifteen_minute=volatile, now=now)
    assert result.direction == DecisionDirection.WAIT
    assert "volatility" in result.reasons[0]


def test_optional_five_minute_refinement_requires_fresh_completed_confirming_data():
    h1, m15, m5, now = bundles("long", include_5m=True)
    result = analyze_market(hourly=h1, fifteen_minute=m15, five_minute=m5, now=now, config=StrategyConfig(use_5m_entry_refinement=True))
    assert result.direction == DecisionDirection.LONG
    assert "5m" in result.data_sources
    missing = analyze_market(hourly=h1, fifteen_minute=m15, now=now, config=StrategyConfig(use_5m_entry_refinement=True))
    assert missing.direction == DecisionDirection.WAIT
    assert "unavailable" in missing.reasons[0]


def test_stop_target_and_risk_reward_math_for_both_directions():
    h1, m15, _, now = bundles("long")
    ind = analyze_candles(m15)
    long_plan = _make_plan(DecisionDirection.LONG, ind.latest_close, ind.atr14, ind, StrategyConfig())
    assert long_plan.risk_per_unit == pytest.approx(long_plan.entry_high - long_plan.stop_loss)
    assert long_plan.reward_risk == pytest.approx((long_plan.target1 - long_plan.entry_high) / long_plan.risk_per_unit)
    h1, m15, _, now = bundles("short")
    ind = analyze_candles(m15)
    short_plan = _make_plan(DecisionDirection.SHORT, ind.latest_close, ind.atr14, ind, StrategyConfig())
    assert short_plan.risk_per_unit == pytest.approx(short_plan.stop_loss - short_plan.entry_low)
    assert short_plan.reward_risk == pytest.approx((short_plan.entry_low - short_plan.target1) / short_plan.risk_per_unit)


def test_config_rejects_impossible_values_and_bad_market_data_returns_wait():
    with pytest.raises(ValueError):
        StrategyConfig(min_risk_reward=0)
    h1, m15, _, now = bundles("long")
    malformed = CandleBatch(candles=tuple(c.model_copy(update={"source": ""}) for c in m15.candles))
    assert analyze_market(hourly=h1, fifteen_minute=malformed, now=now).direction == DecisionDirection.WAIT
    assert analyze_market(hourly=CandleBatch(candles=()), fifteen_minute=CandleBatch(candles=()), now=now).direction == DecisionDirection.WAIT


def test_structural_target_caps_default_target_and_conservative_rr_uses_zone_edge():
    _, m15, _, _ = bundles("long")
    ind = analyze_candles(m15)
    entry = ind.latest_close
    structured = replace(ind, support_resistance=SupportResistance(
        supports=(entry - 2 * ind.atr14,),
        resistances=(entry + 1 * ind.atr14, entry + 9 * ind.atr14),
    ))
    plan = _make_plan(DecisionDirection.LONG, entry, ind.atr14, structured, StrategyConfig())
    assert plan.target1 < plan.entry_high + 2 * plan.risk_per_unit
    assert plan.reward_risk == pytest.approx((plan.target1 - plan.entry_high) / plan.risk_per_unit)
    assert plan.target2 > plan.target1


def test_rejects_misaligned_boundaries_and_future_received_data():
    h1, m15, _, now = bundles("long")
    misaligned = CandleBatch(candles=tuple(
        candle.model_copy(update={
            "open_time": candle.open_time + timedelta(minutes=1),
            "close_time": candle.close_time + timedelta(minutes=1),
        })
        for candle in h1.candles
    ))
    boundary_result = analyze_market(hourly=misaligned, fifteen_minute=m15, now=now)
    assert boundary_result.direction == DecisionDirection.WAIT
    assert "boundaries" in boundary_result.reasons[0]

    future_received = CandleBatch(candles=m15.candles[:-1] + (
        m15.candles[-1].model_copy(update={"received_at": now + timedelta(seconds=1)}),
    ))
    future_result = analyze_market(hourly=h1, fifteen_minute=future_received, now=now)
    assert future_result.direction == DecisionDirection.WAIT
    assert "future" in future_result.reasons[0]
    assert future_result.data_sources["15m"] == "binance_spot"


def test_decision_is_deterministic_for_same_completed_input():
    h1, m15, _, now = bundles("long")
    first = analyze_market(hourly=h1, fifteen_minute=m15, now=now)
    second = analyze_market(hourly=h1, fifteen_minute=m15, now=now)
    assert first == second


def test_analysis_never_combines_timeframes_from_different_providers():
    h1, m15, m5, now = bundles("long", include_5m=True)
    mixed_m15 = CandleBatch(candles=tuple(c.model_copy(update={"source": "another_provider"}) for c in m15.candles))
    result = analyze_market(hourly=h1, fifteen_minute=mixed_m15, now=now)
    assert result.direction == DecisionDirection.WAIT
    assert "different providers" in result.reasons[0]
    assert result.data_sources["1h"] == "binance_spot"
    assert result.data_sources["15m"] == "another_provider"

    mixed_m5 = CandleBatch(candles=tuple(c.model_copy(update={"source": "another_provider"}) for c in m5.candles))
    result = analyze_market(
        hourly=h1, fifteen_minute=m15, five_minute=mixed_m5, now=now,
        config=StrategyConfig(use_5m_entry_refinement=True),
    )
    assert result.direction == DecisionDirection.WAIT
    assert "different providers" in result.reasons[0]
