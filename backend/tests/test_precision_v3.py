"""Tests for the experimental human-trader precision engine (v3).

Covers structure detection, liquidity sweeps, volume confirmation, multi-timeframe
direction, WAIT decisions, entry-zone and stop/target construction, margin and
liquidation math, execution-cost effects, registry isolation and look-ahead
protection. Precision v2 and the baseline are not modified.
"""
from datetime import timedelta

import pytest

from app.analysis.liquidity import LiquidityEvent, detect_liquidity
from app.analysis.multitimeframe import MultiTimeframe, TimeframeView
from app.analysis.precision_v3 import (
    ESTIMATED_ROUND_TRIP_COST_PERCENT, PARAMETERS_V3, STRATEGY_NAME_V3,
    _max_viable_leverage, analyze_precision_market_v3, build_v3_plan,
    decide_precision_v3, leverage_assessment,
)
from app.analysis.structure import detect_structure, find_swings, label_sequence
from app.models.market import CandleBatch
from app.strategies.engine import DecisionDirection, SignalPlan
from app.strategies.versions import (
    DEFAULT_REGISTRY, PRECISION_STRATEGY_ID, PRECISION_STRATEGY_VERSION,
    PRECISION_V3_STRATEGY_KEY, PRECISION_V3_VERSION,
)
from test_analysis import _path_candles
from test_precision import (
    BASE, _bos, _context, _inputs, _liquidity, _structure, _volume,
)


# ---------------------------------------------------------------------------
# Structure, liquidity, volume and multi-timeframe
# ---------------------------------------------------------------------------

def test_v3_structure_detection_identifies_swings_labels_and_bearish_break():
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
    assert structure.last_bos is not None and structure.last_bos.direction == "bearish"
    assert structure.supports or structure.resistances


def test_v3_fresh_15m_bos_is_a_valid_trigger():
    result = decide_precision_v3(**_inputs("bullish"))
    assert result.direction == DecisionDirection.LONG
    assert result.gate is None and result.setup_kind == "bos"
    assert result.trade_plan is not None


def test_v3_liquidity_sweep_detection_and_trade_trigger():
    # The shared detector reports a sweep event.
    closes = [100, 102, 104, 101, 102, 105, 103]
    candles = list(_path_candles(closes, wick=1.0))
    candles[2] = candles[2].model_copy(update={"high": 110.0})
    candles[6] = candles[6].model_copy(update={"high": 112.0, "close": 103.0})
    from app.models.market import normalize_candles
    rows = normalize_candles(candles).candles
    swings = find_swings(rows, left=2, right=2)
    detected = detect_liquidity(rows, atr_value=4.0, swings=swings, lookback=30)
    assert "stop_hunt_high" in {event.kind for event in detected.events}

    # A supporting sweep can replace a fresh BOS when 15m trend agrees.
    sweep = LiquidityEvent("stop_hunt_low", 98.0, BASE, 2,
                           "lows were swept and reclaimed")
    no_bos = _structure("bullish", supports=(98.5,), resistances=(107.0,), last_bos=None)
    result = decide_precision_v3(**_inputs(
        "bullish", structure_15m=no_bos, liquidity=_liquidity((sweep,))))
    assert result.direction == DecisionDirection.LONG
    assert result.setup_kind == "sweep"


def test_v3_opposing_liquidity_traps_block_the_setup():
    trap = LiquidityEvent("false_breakout_up", 100.0, BASE, 1,
                          "breakout above 100 failed and price closed back below")
    trapped = decide_precision_v3(**_inputs("bullish", liquidity=_liquidity((trap,))))
    assert trapped.direction == DecisionDirection.WAIT and trapped.gate == "liquidity"

    sweep_against = LiquidityEvent("stop_hunt_high", 101.0, BASE, 2,
                                   "highs were swept and rejected")
    blocked = decide_precision_v3(**_inputs("bullish", liquidity=_liquidity((sweep_against,))))
    assert blocked.direction == DecisionDirection.WAIT and blocked.gate == "liquidity"


@pytest.mark.parametrize("volume", [
    _volume(available=False),
    _volume(relative_volume=0.5),
    _volume(divergence="bearish"),
    _volume(pressure="balanced", breakout="weak"),
])
def test_v3_volume_must_be_available_and_confirm_direction(volume):
    result = decide_precision_v3(**_inputs("bullish", volume=volume))
    assert result.direction == DecisionDirection.WAIT and result.gate == "volume"
    assert result.trade_plan is None


def test_v3_missing_volume_is_explicit_not_invented():
    result = decide_precision_v3(**_inputs("bullish", volume=_volume(available=False)))
    assert "Volume data is unavailable" in result.reason


def test_v3_multi_timeframe_conflict_waits_but_range_higher_timeframe_is_allowed():
    disagreement = decide_precision_v3(**_inputs(
        "bullish", higher_side="bullish", primary_side="bearish"))
    assert disagreement.direction == DecisionDirection.WAIT
    assert disagreement.gate == "multi_timeframe"

    base = _inputs("bullish")
    structure_4h = _structure("range", supports=(98.0,), resistances=(110.0,))
    structure_1h = _structure("bullish", supports=(98.0,), resistances=(109.0,))
    structure_15m = base["structure_15m"]
    higher = TimeframeView("4h", "range", "bullish", 100.0, structure_4h, "4h range")
    primary = TimeframeView("1h", "bullish", "bullish", 100.0, structure_1h, "1h bullish")
    entry = TimeframeView("15m", "bullish", "bullish", 100.0, structure_15m, "15m bullish")
    mtf = MultiTimeframe(higher, primary, entry, "aligned_bullish", (), "timeframes agree")
    allowed = decide_precision_v3(**{**base, "mtf": mtf, "structure_4h": structure_4h,
                                     "structure_1h": structure_1h})
    assert allowed.direction == DecisionDirection.LONG


# ---------------------------------------------------------------------------
# WAIT decisions
# ---------------------------------------------------------------------------

def test_v3_waits_without_a_trigger_regime_or_volatility():
    no_bos = _structure("bullish", supports=(98.5,), resistances=(107.0,), last_bos=None)
    trigger = decide_precision_v3(**_inputs("bullish", structure_15m=no_bos))
    assert trigger.direction == DecisionDirection.WAIT and trigger.gate == "confirmation_15m"

    chop = decide_precision_v3(**_inputs(
        "bullish", context=_context("bullish", regime="ranging", efficiency=0.1)))
    assert chop.direction == DecisionDirection.WAIT and chop.gate == "market_context"

    ranging_efficient = decide_precision_v3(**_inputs(
        "bullish", context=_context("bullish", regime="ranging", efficiency=0.3)))
    assert ranging_efficient.direction == DecisionDirection.LONG

    high_vol = decide_precision_v3(**_inputs(
        "bullish", context=_context("bullish", volatility="high")))
    assert high_vol.direction == DecisionDirection.WAIT and high_vol.gate == "volatility"

    low_atr = decide_precision_v3(**_inputs("bullish", atr=0.1))
    assert low_atr.direction == DecisionDirection.WAIT and low_atr.gate == "volatility"

    low_hourly = decide_precision_v3(**_inputs("bullish", hourly_atr_percent=0.001))
    assert low_hourly.direction == DecisionDirection.WAIT and low_hourly.gate == "volatility"

    exhausted = decide_precision_v3(**_inputs(
        "bullish", context=_context("bullish", momentum="overbought")))
    assert exhausted.direction == DecisionDirection.WAIT and exhausted.gate == "market_context"


def test_v3_chase_guard_blocks_extended_entries():
    result = decide_precision_v3(**_inputs("bullish", entry_price=104.0, ema20=99.0, atr=1.0))
    assert result.direction == DecisionDirection.WAIT and result.gate == "chase_risk"


def test_v3_waits_when_no_structural_target_reaches_minimum_reward_risk():
    structure_15m = _structure("bullish", supports=(98.5,), resistances=(100.8,),
                               last_bos=_bos("bullish"))
    inputs = _inputs("bullish", structure_15m=structure_15m)
    inputs["structure_1h"] = _structure("bullish", supports=(98.0,), resistances=(100.9,))
    inputs["structure_4h"] = _structure("bullish", supports=(98.0,), resistances=(100.9,))
    result = decide_precision_v3(**inputs)
    assert result.direction == DecisionDirection.WAIT and result.gate == "risk_reward"
    assert result.trade_plan is None


# ---------------------------------------------------------------------------
# Entry zone, stop and targets
# ---------------------------------------------------------------------------

def test_v3_plan_builds_entry_zone_structural_stop_and_three_ordered_targets():
    structure_15m = _structure("bullish", supports=(98.5,), resistances=(107.0,),
                               last_bos=_bos("bullish"))
    structure_1h = _structure("bullish", supports=(98.0,), resistances=(109.0,))
    trade_plan = build_v3_plan(
        DecisionDirection.LONG, entry=100.0, atr_value=1.0,
        structure_entry=structure_15m, structure_primary=structure_1h,
        liquidity=_liquidity(), parameters=PARAMETERS_V3)
    plan = trade_plan.plan
    # Entry zone is entry +/- entry_zone_atr * ATR.
    assert plan.entry_low == pytest.approx(100.0 - PARAMETERS_V3.entry_zone_atr)
    assert plan.entry_high == pytest.approx(100.0 + PARAMETERS_V3.entry_zone_atr)
    # Stop sits one structure buffer below the nearest support and is always set.
    assert plan.stop_loss == pytest.approx(98.5 - PARAMETERS_V3.structure_buffer_atr)
    assert plan.stop_loss < plan.entry_low < plan.entry_high
    # TP1 is the first structure level that clears the minimum reward/risk.
    assert plan.target1 == pytest.approx(107.0 - PARAMETERS_V3.structure_buffer_atr)
    assert trade_plan.target1_source == "structure"
    assert plan.reward_risk >= PARAMETERS_V3.min_reward_risk
    assert plan.target2 == pytest.approx(109.0 - PARAMETERS_V3.structure_buffer_atr)
    assert trade_plan.target2_source == "structure"
    assert trade_plan.target3 > plan.target2 > plan.target1
    assert trade_plan.target3_source == "measured_move"
    assert trade_plan.stop_distance_percent == pytest.approx(
        abs(100.0 - plan.stop_loss) / 100.0)


def test_v3_short_plan_mirrors_ordering_and_stop():
    structure_15m = _structure("bearish", supports=(93.0,), resistances=(101.5,),
                               last_bos=_bos("bearish"))
    structure_1h = _structure("bearish", supports=(91.0,), resistances=(101.5,))
    trade_plan = build_v3_plan(
        DecisionDirection.SHORT, entry=100.0, atr_value=1.0,
        structure_entry=structure_15m, structure_primary=structure_1h,
        liquidity=_liquidity(), parameters=PARAMETERS_V3)
    plan = trade_plan.plan
    assert plan.stop_loss == pytest.approx(101.5 + PARAMETERS_V3.structure_buffer_atr)
    assert trade_plan.target3 < plan.target2 < plan.target1 < plan.entry_low
    assert plan.entry_low <= plan.entry_high < plan.stop_loss


def test_v3_stop_has_volatility_and_percentage_floor_and_volatility_cap():
    structure_1h = _structure("bullish", supports=(98.0,), resistances=(109.0,))
    # No structural support below: the cost-aware minimum stop floor applies.
    no_support = _structure("bullish", supports=(), resistances=(105.0,),
                            last_bos=_bos("bullish"))
    plan = build_v3_plan(
        DecisionDirection.LONG, entry=100.0, atr_value=1.0,
        structure_entry=no_support, structure_primary=structure_1h,
        liquidity=_liquidity(), parameters=PARAMETERS_V3).plan
    # Floor = max(stop_min_atr*ATR, min_stop_percent*entry) beyond the zone edge.
    assert plan.stop_loss <= plan.entry_low - PARAMETERS_V3.stop_min_atr * 1.0

    # A structural stop wider than the cap is rejected, not silently clamped.
    far_support = _structure("bullish", supports=(90.0,), resistances=(105.0,),
                             last_bos=_bos("bullish"))
    far_primary = _structure("bullish", supports=(), resistances=(109.0,))
    with pytest.raises(ValueError, match="maximum volatility stop"):
        build_v3_plan(
            DecisionDirection.LONG, entry=100.0, atr_value=1.0,
            structure_entry=far_support, structure_primary=far_primary,
            liquidity=_liquidity(), parameters=PARAMETERS_V3)


def test_v3_target_construction_skips_too_close_levels_and_labels_fallbacks():
    structure_1h = _structure("bullish", supports=(98.0,), resistances=(102.5,))
    # 101.7 and 102.2 are below 1.2R and are skipped; 104.7 reaches TP1; TP2
    # falls back to a measured move because no further structure clears 2R.
    structure_15m = _structure("bullish", supports=(98.5,), resistances=(102.0, 105.0),
                               last_bos=_bos("bullish"))
    trade_plan = build_v3_plan(
        DecisionDirection.LONG, entry=100.0, atr_value=1.0,
        structure_entry=structure_15m, structure_primary=structure_1h,
        liquidity=_liquidity(), parameters=PARAMETERS_V3)
    plan = trade_plan.plan
    assert plan.target1 == pytest.approx(105.0 - PARAMETERS_V3.structure_buffer_atr)
    assert plan.reward_risk >= PARAMETERS_V3.min_reward_risk
    assert trade_plan.target2_source == "measured_move"
    # TP1 is already above 2R, so the 2R fallback is lifted to TP1 + 1R to keep
    # the level ordering valid.
    assert plan.target2 == pytest.approx(plan.target1 + plan.risk_per_unit)
    assert trade_plan.target3 > plan.target2


# ---------------------------------------------------------------------------
# Margin, liquidation and execution costs
# ---------------------------------------------------------------------------

def _example_plan() -> SignalPlan:
    return SignalPlan(
        entry_low=99.9, entry_high=100.1, stop_loss=97.0, target1=110.0,
        target2=120.0, risk_per_unit=3.0, reward_risk=3.33, target2_reward_risk=6.67,
    )


def test_v3_margin_returns_match_the_documented_example():
    plan = _example_plan()
    view = leverage_assessment(plan, target3=130.0, direction=DecisionDirection.LONG,
                               leverage=10)
    # $100 margin at 10x = $1,000 notional. +10% price = +$100 gross profit;
    # -3% price = -$30 gross loss.
    assert view["notional_per_100_margin"] == 1000.0
    assert view["gross_margin_return_tp1_pct"] == pytest.approx(100.0)
    assert view["gross_margin_return_tp2_pct"] == pytest.approx(200.0)
    assert view["gross_margin_return_tp3_pct"] == pytest.approx(300.0)
    assert view["gross_margin_loss_stop_pct"] == pytest.approx(30.0)
    assert view["stop_distance_percent"] == pytest.approx(3.0)


def test_v3_leverage_scenarios_and_estimated_costs_are_explicit():
    plan = _example_plan()
    for leverage in (5, 10, 20):
        view = leverage_assessment(plan, target3=130.0,
                                   direction=DecisionDirection.LONG, leverage=leverage)
        assert view["leverage"] == leverage
        assert view["estimated_costs_margin_pct"] == pytest.approx(
            ESTIMATED_ROUND_TRIP_COST_PERCENT * leverage * 100, abs=0.01)
        # Net return is below gross by the round-trip cost at every target.
        assert view["net_margin_return_tp1_pct"] < view["gross_margin_return_tp1_pct"]
        assert view["net_margin_loss_stop_pct"] > view["gross_margin_loss_stop_pct"]
    assert ESTIMATED_ROUND_TRIP_COST_PERCENT == pytest.approx(
        (2 * 10.0 + 2.0 + 2 * 5.0) / 10_000)

    # Higher costs reduce net returns monotonically.
    low = leverage_assessment(plan, 130.0, DecisionDirection.LONG, 10,
                              round_trip_cost_percent=0.002)
    high = leverage_assessment(plan, 130.0, DecisionDirection.LONG, 10,
                               round_trip_cost_percent=0.006)
    assert high["net_margin_return_tp1_pct"] < low["net_margin_return_tp1_pct"]
    assert high["net_margin_loss_stop_pct"] > low["net_margin_loss_stop_pct"]

    with pytest.raises(ValueError):
        leverage_assessment(plan, 130.0, DecisionDirection.WAIT, 10)
    with pytest.raises(ValueError):
        leverage_assessment(plan, 130.0, DecisionDirection.LONG, 1)


def test_v3_liquidation_risk_is_labelled_as_an_estimate_and_flags_wide_stops():
    plan = _example_plan()
    view_10 = leverage_assessment(plan, 130.0, DecisionDirection.LONG, 10)
    # Liquidation move = 1/leverage - maintenance margin (0.5%).
    assert view_10["liquidation_move_percent"] == pytest.approx(9.5)
    assert view_10["liquidation_price"] == pytest.approx(90.5)
    assert view_10["stop_inside_safe_liquidation_buffer"] is True
    assert view_10["suitability"] == "suitable"

    # At 20x the liquidation move is 4.5% and half of it is 2.25% < 3% stop.
    view_20 = leverage_assessment(plan, 130.0, DecisionDirection.LONG, 20)
    assert view_20["liquidation_move_percent"] == pytest.approx(4.5)
    assert view_20["liquidation_price"] == pytest.approx(95.5)
    assert view_20["stop_inside_safe_liquidation_buffer"] is False
    assert view_20["suitability"] == "stop_too_close_to_liquidation"

    short = leverage_assessment(
        SignalPlan(entry_low=99.9, entry_high=100.1, stop_loss=103.0, target1=90.0,
                   target2=80.0, risk_per_unit=3.0, reward_risk=3.33,
                   target2_reward_risk=6.67),
        70.0, DecisionDirection.SHORT, 10)
    assert short["liquidation_price"] == pytest.approx(109.5)
    assert short["gross_margin_loss_stop_pct"] == pytest.approx(30.0)
    assert short["gross_margin_return_tp1_pct"] == pytest.approx(100.0)

    # Highest leverage whose stop sits within half the liquidation distance.
    assert _max_viable_leverage(plan, DecisionDirection.LONG) == 14


# ---------------------------------------------------------------------------
# Engine wrapper, look-ahead protection and registry isolation
# ---------------------------------------------------------------------------

def test_v3_engine_wrapper_waits_on_missing_data_with_v3_identity():
    empty = CandleBatch(candles=())
    result = analyze_precision_market_v3(hourly=empty, fifteen_minute=empty, now=BASE)
    assert result.direction == DecisionDirection.WAIT and result.plan is None
    assert result.strategy_name == STRATEGY_NAME_V3


def test_v3_engine_rejects_future_candles_instead_of_peeking():
    from test_backtesting import ANCHOR, dataset
    data = dataset()
    # The dataset extends past ANCHOR; asking for a decision at ANCHOR must not
    # use the later candles.
    result = analyze_precision_market_v3(
        hourly=data.hourly, fifteen_minute=data.fifteen_minute, now=ANCHOR)
    assert result.direction == DecisionDirection.WAIT
    assert any("future" in reason for reason in result.reasons)


def test_v3_future_price_changes_do_not_alter_past_signal_plan():
    from test_backtesting import ANCHOR, dataset
    from app.backtesting.engine import BacktestConfig, BacktestDataset, run_backtest
    v3 = DEFAULT_REGISTRY.get(PRECISION_STRATEGY_ID, PRECISION_V3_VERSION)
    data = dataset()
    start, end = ANCHOR, ANCHOR + timedelta(minutes=1)
    first = run_backtest(data, BacktestConfig(), start=start, end=end,
                         strategy_version=v3)
    changed = list(data.fifteen_minute.candles)
    future_index = next(i for i, c in enumerate(changed)
                        if c.open_time >= ANCHOR + timedelta(minutes=15))
    changed[future_index] = changed[future_index].model_copy(
        update={"high": 999999, "low": 1, "close": 99999})
    altered = BacktestDataset(
        data.symbol, data.market_type, data.hourly,
        CandleBatch(candles=tuple(changed)), instrument_id=data.instrument_id)
    second = run_backtest(altered, BacktestConfig(), start=start, end=end,
                          strategy_version=v3)
    first_signal = first.signals[0]
    second_signal = second.signals[0]
    assert first_signal.generated_at == ANCHOR
    assert first_signal.plan == second_signal.plan
    assert first_signal.decision == second_signal.decision


def test_v3_is_registered_as_a_separate_additive_version():
    v2 = DEFAULT_REGISTRY.get(PRECISION_STRATEGY_ID, PRECISION_STRATEGY_VERSION)
    v3 = DEFAULT_REGISTRY.get(PRECISION_STRATEGY_ID, PRECISION_V3_VERSION)
    assert PRECISION_V3_STRATEGY_KEY == "contextual.market_analysis@3.0.0"
    assert v3.executable and v2.executable
    assert v3.key != v2.key
    assert v3.analyzer is not v2.analyzer
    # v2 parameters are unchanged by the additive v3 registration.
    assert v2.parameters["rule_set"] == "contextual_market_analysis_v2"
    assert v3.parameters["rule_set"] == "contextual_market_analysis_v3_human_trader"
    assert "htf_trend_with_range_allowed" in v3.parameters["rule_changes"]
