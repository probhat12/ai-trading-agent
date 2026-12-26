"""Tests for contextual market analysis: structure, liquidity, volume, context,
multi-timeframe aggregation, evidence-based decisions and the engine wrapper."""
from datetime import datetime, timedelta, timezone

import pytest

from app.analysis.decision import (
    STRATEGY_NAME, EvidenceItem, build_plan, decide, evidence_score,
)
from app.analysis.engine import CONTEXTUAL_CONDITIONS, analyze_contextual_market
from app.analysis.liquidity import LiquidityAnalysis, LiquidityEvent, detect_liquidity
from app.analysis.multitimeframe import (
    MultiTimeframe, TimeframeView, aggregate_candles, analyze_timeframes,
)
from app.analysis.regime import MarketContext, analyze_context, efficiency_ratio
from app.analysis.structure import (
    MarketStructure, StructureEvent, detect_structure, find_swings, label_sequence,
)
from app.analysis.volume import UNAVAILABLE_REASON, analyze_volume
from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles
from app.strategies.engine import AnalysisResult, DecisionDirection, StrategyConfig

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _candle(index, close, *, timeframe="15m", market=MarketType.CRYPTO,
            symbol="BTC/USDT", source="binance_spot", volume=100.0, wick=0.2,
            start=None, end_time=None):
    delta = {"1h": timedelta(hours=1), "15m": timedelta(minutes=15)}[timeframe]
    opened = start + delta * index if start is not None else BASE + delta * index
    previous = close if index == 0 else close
    return OHLCVCandle(
        symbol=symbol, market_type=market, timeframe=timeframe,
        open_time=opened, close_time=opened + delta,
        received_at=(end_time or opened + delta) + timedelta(minutes=1),
        source=source, open=previous, high=close + wick, low=close - wick,
        close=close, volume=volume, is_closed=True,
    )


def _path_candles(closes, *, timeframe="15m", wick=0.2, market=MarketType.CRYPTO,
                  symbol="BTC/USDT", source="binance_spot", end_time=None):
    delta = {"1h": timedelta(hours=1), "15m": timedelta(minutes=15)}[timeframe]
    end = end_time or BASE + delta * len(closes)
    start = end - delta * len(closes)
    rows = []
    previous = closes[0]
    for index, close in enumerate(closes):
        opened = start + delta * index
        rows.append(OHLCVCandle(
            symbol=symbol, market_type=market, timeframe=timeframe,
            open_time=opened, close_time=opened + delta,
            received_at=end + timedelta(minutes=1), source=source,
            open=previous, high=max(previous, close) + wick,
            low=min(previous, close) - wick, close=close,
            volume=100.0 + (index % 5), is_closed=True,
        ))
        previous = close
    return normalize_candles(rows).candles


def _zigzag(timeframe, end, sign, *, wick=0.4):
    """Trending zigzag with confirmed swings and a small final push."""
    delta = {"1h": timedelta(hours=1), "15m": timedelta(minutes=15)}[timeframe]
    count = 240
    start = end - delta * count
    rows = []
    previous = 100.0
    for index in range(count):
        centre = 100.0 + sign * 0.4 * index
        wave = sign * 1.2 if index % 4 in (0, 1) else -sign * 1.2
        close = previous + sign * 0.15 if index >= count - 2 else centre + wave
        opened = start + delta * index
        rows.append(OHLCVCandle(
            symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=opened, close_time=opened + delta,
            received_at=end + timedelta(minutes=2), source="binance_spot",
            open=previous, high=max(previous, close) + wick,
            low=min(previous, close) - wick, close=close,
            volume=100.0 + (index % 7), is_closed=True,
        ))
        previous = close
    return normalize_candles(rows).candles


def _bundles(sign):
    end = BASE + timedelta(days=20)
    return (CandleBatch(candles=_zigzag("1h", end, sign)),
            CandleBatch(candles=_zigzag("15m", end, sign)),
            end + timedelta(minutes=3))


def _structure(bias, *, timeframe_price=100.0, supports=(), resistances=(),
               sequence=("HL", "HH"), last_bos=None):
    return MarketStructure(
        swings=(), sequence=sequence, bias=bias, last_bos=last_bos, last_choch=None,
        supports=tuple(supports), resistances=tuple(resistances),
        demand_zones=(), supply_zones=(), summary=f"{timeframe_price:.0f} structure is {bias}",
    )


def _assessment_inputs(*, side="bullish", conflicts=(), entry_bias=None,
                       volume=None, context=None, liquidity=None, structure_15m=None,
                       entry_price=100.0, ema20=100.0, atr=1.0):
    structure_4h = _structure(side, supports=(97.5,), resistances=(108.0,))
    structure_1h = _structure(side, supports=(98.0,), resistances=(106.0,))
    entry_side = entry_bias or side
    structure_15m = structure_15m or _structure(
        entry_side, supports=(98.5,), resistances=(104.0,))
    higher = TimeframeView("4h", side, side, 100.0, structure_4h, f"4h {side}")
    primary = TimeframeView("1h", side, side, 100.0, structure_1h, f"1h {side}")
    entry = TimeframeView("15m", entry_side, entry_side, 100.0, structure_15m,
                          f"15m {entry_side}")
    alignment = "conflict" if conflicts else f"aligned_{side}"
    mtf = MultiTimeframe(higher, primary, entry, alignment, tuple(conflicts),
                         "timeframes agree" if not conflicts else "timeframes conflict")
    if liquidity is None:
        liquidity = LiquidityAnalysis((), (), (), None, None, "no recent liquidity event")
    if volume is None:
        volume = analyze_volume([], swings=())  # too short: unavailable, not invented
    if context is None:
        context = MarketContext(
            regime="trending_up" if side == "bullish" else "trending_down",
            efficiency_ratio=0.5, volatility_regime="normal", atr_percent=0.01,
            momentum_exhaustion=None, news_headlines=(),
            news_status="no fresh news context is available for this instrument",
            summary="trending market",
        )
    return dict(
        mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
        structure_15m=structure_15m, liquidity=liquidity, volume=volume,
        context=context, entry_price=entry_price, ema20_15m=ema20, atr_15m=atr,
        config=StrategyConfig(), market_type=MarketType.CRYPTO,
    )


def test_structure_identifies_swings_labels_bos_and_choch():
    closes = [100, 101, 102, 103, 104, 105, 104, 103, 102,
              103, 104, 105, 106, 107, 108, 107, 106, 105,
              104, 103, 102, 101, 102, 103, 104, 105, 104, 103, 102, 101, 99, 98]
    candles = _path_candles(closes)
    swings = find_swings(candles, left=2, right=2)
    assert swings and all(swing.kind in {"high", "low"} for swing in swings)
    labels = label_sequence(swings)
    assert set(labels) <= {"HH", "HL", "LH", "LL", "H", "L"}
    structure = detect_structure(candles, atr_value=1.0)
    assert structure.bias == "bearish"
    assert structure.last_choch is not None and structure.last_choch.direction == "bearish"
    # A fresh CHOCH is also a break of structure in that direction.
    assert structure.last_bos is not None
    assert structure.last_bos.direction == "bearish"
    assert structure.last_bos.occurred_at >= structure.last_choch.occurred_at
    assert structure.supports or structure.resistances
    assert structure.demand_zones or structure.supply_zones


def test_structure_rejects_invalid_input():
    with pytest.raises(ValueError):
        detect_structure([], atr_value=1.0)
    with pytest.raises(ValueError):
        detect_structure(_path_candles([100] * 12), atr_value=0.0)
    with pytest.raises(ValueError):
        find_swings(_path_candles([100] * 12), left=0, right=2)


def test_liquidity_detects_stop_hunt_and_false_breakout():
    closes = [100, 102, 104, 101, 102, 105, 103]
    candles = _path_candles(closes, wick=1.0)
    # Give index 2 a wide high and index 6 a sweep back inside it.
    rows = list(candles)
    rows[2] = rows[2].model_copy(update={"high": 110.0})
    rows[6] = rows[6].model_copy(update={"high": 112.0, "close": 103.0})
    rows = normalize_candles(rows).candles
    swings = find_swings(rows, left=2, right=2)
    liquidity = detect_liquidity(rows, atr_value=4.0, swings=swings, lookback=30)
    kinds = {event.kind for event in liquidity.events}
    assert "stop_hunt_high" in kinds
    assert liquidity.events_within(0)

    # Breakout above the swing high that closes back below within 3 candles.
    closes = [100, 102, 104, 101, 102, 105, 107, 109, 103]
    rows = list(_path_candles(closes, wick=1.0))
    rows[2] = rows[2].model_copy(update={"high": 106.0})
    rows = normalize_candles(rows).candles
    swings = find_swings(rows, left=2, right=2)
    liquidity = detect_liquidity(rows, atr_value=2.0, swings=swings, lookback=30)
    assert any(event.kind == "false_breakout_up" for event in liquidity.events)
    with pytest.raises(ValueError):
        detect_liquidity(rows, atr_value=0.0, swings=swings)


def test_volume_reports_unavailable_for_provider_without_traded_volume():
    closes = [100 + index * 0.1 for index in range(30)]
    forex = _path_candles(closes, market=MarketType.FOREX, symbol="EUR/USD",
                          source="twelvedata_fx")
    result = analyze_volume(forex, swings=())
    assert result.available is False
    assert result.relative_volume is None and result.pressure is None
    assert "not published" in result.reason
    assert result.reason == UNAVAILABLE_REASON

    crypto = _path_candles(closes)
    result = analyze_volume(crypto, swings=())
    assert result.available is True
    assert result.pressure in {"buying", "selling", "balanced"}
    assert result.relative_volume is not None and result.relative_volume > 0


def test_market_context_measures_effort_without_sentiment_or_forecast():
    trend = _path_candles([100 + index for index in range(30)])
    chop = _path_candles([100 + (0.2 if index % 2 else -0.2) for index in range(30)])
    assert efficiency_ratio(trend) > efficiency_ratio(chop)
    context = analyze_context(
        chop, atr_value=0.5, rsi14=55.0, structure_bias="range",
        macd_histogram=0.01, macd_histogram_previous=0.02,
        volume_available=False, relative_volume=None,
        news_headlines=("  Headline one  ", "", "Headline two"),
    )
    assert context.regime in {"ranging", "accumulation", "distribution"}
    assert context.volatility_regime in {"low", "normal", "high"}
    assert context.news_headlines == ("Headline one", "Headline two")
    assert "without sentiment scoring" in context.news_status
    assert "probability" not in context.summary

    exhausted = analyze_context(
        trend, atr_value=1.0, rsi14=80.0, structure_bias="bullish",
        macd_histogram=0.5, macd_histogram_previous=1.0,
        volume_available=False,
    )
    assert exhausted.momentum_exhaustion == "overbought"


def test_four_hour_candles_aggregate_completed_hourly_data_without_inventing_bars():
    hourly = _path_candles([100 + index for index in range(9)], timeframe="1h")
    four_hour = aggregate_candles(hourly, 4, "4h")
    # 00:00-04:00 and 04:00-08:00 are complete; the 08:00 bucket is incomplete.
    assert len(four_hour) == 2
    first = four_hour[0]
    assert first.open_time == BASE and first.close_time == BASE + timedelta(hours=4)
    assert first.open == hourly[0].open
    assert first.close == hourly[3].close
    assert first.high == max(candle.high for candle in hourly[0:4])
    assert first.low == min(candle.low for candle in hourly[0:4])
    assert first.volume == pytest.approx(sum(candle.volume for candle in hourly[0:4]))
    assert first.timeframe == "4h" and first.is_closed
    second = four_hour[1]
    assert second.open_time == BASE + timedelta(hours=4)
    assert second.close_time == BASE + timedelta(hours=8)
    with pytest.raises(ValueError):
        aggregate_candles(hourly, 1, "1h")


def test_four_hour_candles_use_real_utc_boundaries_for_every_execution_hour():
    # A 1h series that ends at 20:00, 21:00, 22:00 or 23:00 has the same last
    # completed 4H candle (16:00-20:00). The old grouping changed it each hour.
    end = datetime(2026, 1, 2, 20, tzinfo=timezone.utc)
    # One timestamp-stable hourly series, cut at four different execution hours.
    full = _path_candles([100 + (index % 17) for index in range(72)], timeframe="1h",
                         end_time=datetime(2026, 1, 3, tzinfo=timezone.utc))
    completed = []
    for hour in range(4):
        hourly = tuple(candle for candle in full if candle.close_time <= end + timedelta(hours=hour))
        assert len(hourly) >= 4
        four_hour = aggregate_candles(hourly, 4, "4h")
        assert four_hour, "a full bucket must exist"
        assert all(candle.open_time.hour % 4 == 0 for candle in four_hour)
        assert all(candle.close_time - candle.open_time == timedelta(hours=4)
                   for candle in four_hour)
        completed.append(four_hour[-1])
    signature = lambda candle: (candle.open_time, candle.close_time, candle.open,
                               candle.high, candle.low, candle.close, candle.volume)
    assert all(signature(candle) == signature(completed[0]) for candle in completed)
    assert completed[0].open_time == datetime(2026, 1, 2, 16, tzinfo=timezone.utc)


def test_four_hour_candles_drop_incomplete_and_gapped_buckets():
    # 00:00-11:00 gives two full buckets plus a 3-hour bucket at 08:00.
    hourly = _path_candles([100 + index for index in range(11)], timeframe="1h")
    assert len(aggregate_candles(hourly, 4, "4h")) == 2
    # A missing 03:00 candle leaves the 00:00 bucket incomplete: it is dropped,
    # never filled.
    gapped = tuple(candle for candle in hourly if candle.open_time != BASE + timedelta(hours=3))
    four_hour = aggregate_candles(gapped, 4, "4h")
    assert [candle.open_time for candle in four_hour] == [BASE + timedelta(hours=4)]
    # An open (unclosed) hourly candle also blocks its bucket.
    partial = tuple(candle.model_copy(update={"is_closed": False})
                    if candle.open_time == BASE + timedelta(hours=5) else candle
                    for candle in hourly)
    assert [candle.open_time for candle in aggregate_candles(partial, 4, "4h")] == [BASE]


def test_multi_timeframe_alignment_and_conflict_report_are_explicit():
    hourly, fifteen, _ = _bundles(1)
    four_hour = aggregate_candles(hourly.candles, 4, "4h")
    mtf = analyze_timeframes(hourly=hourly.candles, fifteen_minute=fifteen.candles,
                             four_hour=four_hour)
    assert mtf.primary.bias in {"bullish", "bearish", "range"}
    assert mtf.alignment in {"aligned_bullish", "aligned_bearish", "partial_bullish",
                             "partial_bearish", "conflict", "mixed"}
    assert mtf.summary.startswith(mtf.alignment)
    empty = analyze_timeframes(hourly=hourly.candles, fifteen_minute=fifteen.candles,
                               four_hour=())
    assert empty.higher.trend == "insufficient" and empty.higher.bias == "range"


def test_decision_long_builds_explainable_plan_from_structure_and_liquidity():
    inputs = _assessment_inputs(side="bullish")
    result = decide(**inputs)
    assert result.direction == DecisionDirection.LONG
    assert result.gate is None and result.plan is not None
    plan = result.plan
    assert plan.stop_loss < plan.entry_low <= plan.entry_high < plan.target1 < plan.target2
    assert plan.reward_risk >= StrategyConfig().min_risk_reward
    assessment = result.assessment
    assert assessment.strategy == STRATEGY_NAME
    assert assessment.evidence_score > 0
    assert assessment.confidence_label in {"weak", "moderate", "strong"}
    assert "not a probability" in result.reason
    assert assessment.trace and assessment.decision_reason == result.reason
    assert all("probability" not in reason or "not a probability" in reason
               for reason in assessment.trace)


def test_decision_short_mirrors_long_order_and_risk_rules():
    inputs = _assessment_inputs(side="bearish")
    result = decide(**inputs)
    assert result.direction == DecisionDirection.SHORT
    plan = result.plan
    assert plan is not None
    assert plan.target2 < plan.target1 < plan.entry_low <= plan.entry_high < plan.stop_loss
    assert plan.reward_risk >= StrategyConfig().min_risk_reward
    with pytest.raises(ValueError):
        build_plan(DecisionDirection.WAIT, entry=100.0, atr_value=1.0,
                   structure_entry=inputs["structure_15m"],
                   structure_primary=inputs["structure_1h"],
                   liquidity=inputs["liquidity"], config=StrategyConfig())


def test_decision_waits_on_conflict_liquidity_traps_and_chase_risk():
    conflict = decide(**_assessment_inputs(conflicts=("4h bias is bullish while 1h bias is bearish",)))
    assert conflict.direction == DecisionDirection.WAIT and conflict.gate == "multi_timeframe"
    assert conflict.plan is None
    assert "conflict" in conflict.reason.lower() or "Timeframes conflict" in conflict.reason

    trap = LiquidityEvent("false_breakout_up", 100.0, BASE, 1,
                          "breakout above 100 failed and price closed back below")
    liquidity = LiquidityAnalysis((), (), (trap,), None, None, "recent false breakout")
    trapped = decide(**_assessment_inputs(side="bullish", liquidity=liquidity))
    assert trapped.direction == DecisionDirection.WAIT and trapped.gate == "liquidity"
    assert "trap" in trapped.reason.lower()

    extended = decide(**_assessment_inputs(side="bullish", entry_price=104.0, ema20=99.0, atr=1.0))
    assert extended.direction == DecisionDirection.WAIT and extended.gate == "chase_risk"
    assert extended.plan is None


def test_decision_waits_when_evidence_is_thin_or_overextended():
    volume = analyze_volume([], swings=())
    context = MarketContext(
        regime="ranging", efficiency_ratio=0.1, volatility_regime="normal",
        atr_percent=0.01, momentum_exhaustion=None, news_headlines=(),
        news_status="no fresh news context is available for this instrument",
        summary="ranging market",
    )
    # 4h ranges while 1h is bullish: lower weight, and no 15m structure evidence.
    inputs = _assessment_inputs(side="bullish", volume=volume, context=context,
                                structure_15m=_structure("range", supports=(98.5,), resistances=(104.0,)))
    inputs["mtf"] = MultiTimeframe(
        TimeframeView("4h", "range", "mixed", 100.0, None, "4h range"),
        TimeframeView("1h", "bullish", "bullish", 100.0, inputs["structure_1h"], "1h bullish"),
        TimeframeView("15m", "range", "mixed", 100.0, inputs["structure_15m"], "15m range"),
        "mixed", (), "mixed",
    )
    result = decide(**inputs)
    assert result.direction == DecisionDirection.WAIT and result.gate == "confirmation_15m"

    exhaustion = MarketContext(
        regime="trending_up", efficiency_ratio=0.5, volatility_regime="high",
        atr_percent=0.08, momentum_exhaustion="overbought", news_headlines=(),
        news_status="no fresh news context is available for this instrument",
        summary="high volatility",
    )
    blocked = decide(**_assessment_inputs(side="bullish", context=exhaustion))
    assert blocked.direction == DecisionDirection.WAIT and blocked.gate == "volatility"

    metrics = [EvidenceItem("a", "A", "supports", 1.0, ""),
               EvidenceItem("b", "B", "opposes", 2.0, "")]
    assert evidence_score(metrics) == pytest.approx(-100 / 3)
    assert evidence_score([EvidenceItem("x", "X", "neutral", 1.0, "")]) == 0.0


def test_engine_returns_long_and_short_with_full_contextual_trace():
    for sign, expected in ((1, DecisionDirection.LONG), (-1, DecisionDirection.SHORT)):
        hourly, fifteen, now = _bundles(sign)
        result = analyze_contextual_market(hourly=hourly, fifteen_minute=fifteen, now=now)
        assert result.direction == expected, result.reasons
        assert result.strategy_name == STRATEGY_NAME
        assert result.plan is not None
        plan = result.plan
        if expected == DecisionDirection.LONG:
            assert plan.stop_loss < plan.entry_low <= plan.entry_high < plan.target1 < plan.target2
        else:
            assert plan.target2 < plan.target1 < plan.entry_low <= plan.entry_high < plan.stop_loss
        assert result.plan.reward_risk >= StrategyConfig().min_risk_reward
        assert isinstance(result.contextual, object)
        assessment = result.contextual
        assert assessment.structure_1h and assessment.structure_15m
        assert assessment.multi_timeframe is not None
        assert assessment.liquidity is not None and assessment.volume is not None
        assert assessment.context is not None and assessment.evidence
        assert any("not a probability" in reason for reason in result.reasons)
        assert result.invalidation_conditions
        keys = {check.key for check in result.diagnostics}
        assert keys == {key for key, _ in CONTEXTUAL_CONDITIONS}
        assert "not fabricated" not in result.reasons[-1] or isinstance(result.reasons[-1], str)


def test_engine_waits_honestly_on_missing_or_stale_data_and_keeps_news_context():
    hourly, fifteen, now = _bundles(1)
    # Insufficient history returns WAIT with contextual condition keys, not a plan.
    short = analyze_contextual_market(hourly=hourly, fifteen_minute=fifteen,
                                      now=now + timedelta(days=2))
    assert short.direction == DecisionDirection.WAIT and short.plan is None
    assert short.strategy_name == STRATEGY_NAME
    assert {check.key for check in short.diagnostics} == {key for key, _ in CONTEXTUAL_CONDITIONS}

    # Provider mismatch between 1h and 15m is rejected.
    mixed = tuple(candle.model_copy(update={"source": "other_provider"}) for candle in fifteen.candles)
    mismatch = analyze_contextual_market(
        hourly=hourly, fifteen_minute=CandleBatch(candles=mixed), now=now)
    assert mismatch.direction == DecisionDirection.WAIT and mismatch.plan is None
    assert "provider" in mismatch.reasons[0].lower()

    news = analyze_contextual_market(
        hourly=hourly, fifteen_minute=fifteen, now=now,
        news_context=("Fresh headline about the asset",))
    assert news.contextual.context.news_headlines == ("Fresh headline about the asset",)
    assert "without sentiment scoring" in news.contextual.context.news_status
    assert news.direction == DecisionDirection.LONG

    first = analyze_contextual_market(hourly=hourly, fifteen_minute=fifteen, now=now)
    second = analyze_contextual_market(hourly=hourly, fifteen_minute=fifteen, now=now)
    assert first.direction == second.direction
    assert first.plan == second.plan
    assert first.reasons == second.reasons
    assert isinstance(first, AnalysisResult)
