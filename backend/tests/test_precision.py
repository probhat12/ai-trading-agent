"""Tests for the precision contextual analyst (v2): high-quality, weak and
conflicting setups, plus registry and backtest integration."""
from datetime import datetime, timedelta, timezone

import pytest

from app.analysis.decision import EvidenceItem, evidence_score
from app.analysis.engine import CONTEXTUAL_CONDITIONS
from app.analysis.liquidity import LiquidityAnalysis, LiquidityEvent
from app.analysis.multitimeframe import MultiTimeframe, TimeframeView
from app.analysis.precision import (
    STRATEGY_NAME_V2, analyze_precision_market, decide_precision,
)
from app.analysis.regime import MarketContext
from app.analysis.structure import MarketStructure, StructureEvent
from app.analysis.volume import VolumeIntelligence, analyze_volume
from app.backtesting.comparison import run_comparison
from app.backtesting.engine import BacktestConfig
from app.models.market import CandleBatch
from app.strategies.engine import DecisionDirection
from app.strategies.versions import (
    DEFAULT_REGISTRY, PRECISION_STRATEGY_ID, PRECISION_STRATEGY_VERSION,
    CONTEXTUAL_STRATEGY_ID, CONTEXTUAL_STRATEGY_VERSION,
)

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _structure(side, *, supports=(), resistances=(), last_bos=None, bias=None):
    return MarketStructure(
        swings=(), sequence=("HL", "HH") if side == "bullish" else ("LH", "LL"),
        bias=bias or side, last_bos=last_bos, last_choch=None,
        supports=tuple(supports), resistances=tuple(resistances),
        demand_zones=(), supply_zones=(), summary=f"structure is {bias or side}",
    )


def _bos(side, *, bars_ago=2):
    return StructureEvent("BOS", side, 100.0, BASE, bars_ago,
                          f"price closed {'above' if side == 'bullish' else 'below'} structure")


def _liquidity(events=()):
    return LiquidityAnalysis((), (), tuple(events), None, None,
                             "liquidity events" if events else "no recent liquidity event")


def _volume(available=True, relative_volume=1.5, pressure="buying",
            breakout="confirmed", divergence=None):
    return VolumeIntelligence(
        available, "" if available else "volume is unavailable for this provider",
        relative_volume if available else None, pressure if available else None,
        0.4 if available else None, breakout if available else None,
        divergence if available else None, "volume summary",
    )


def _context(side="bullish", *, regime=None, efficiency=0.5,
             volatility="normal", momentum=None):
    return MarketContext(
        regime=regime or ("trending_up" if side == "bullish" else "trending_down"),
        efficiency_ratio=efficiency, volatility_regime=volatility,
        atr_percent=0.01, momentum_exhaustion=momentum, news_headlines=(),
        news_status="no fresh news context is available for this instrument",
        summary="market context",
    )


def _views(side="bullish", *, conflict=(), higher_side=None, primary_side=None):
    structure_4h = _structure(higher_side or side, supports=(98.0 if side == "bullish" else 91.0,),
                              resistances=(110.0 if side == "bullish" else 102.0,))
    structure_1h = _structure(primary_side or side, supports=(98.0 if side == "bullish" else 91.0,),
                              resistances=(109.0 if side == "bullish" else 101.5,))
    structure_15m = _structure(
        side, supports=(98.5 if side == "bullish" else 93.0,),
        resistances=(107.0 if side == "bullish" else 101.5,),
        last_bos=_bos(side))
    higher = TimeframeView("4h", higher_side or side, higher_side or side, 100.0,
                           structure_4h, "4h view")
    primary = TimeframeView("1h", primary_side or side, primary_side or side, 100.0,
                            structure_1h, "1h view")
    entry = TimeframeView("15m", side, side, 100.0, structure_15m, "15m view")
    mtf = MultiTimeframe(
        higher, primary, entry,
        "conflict" if conflict else f"aligned_{side}",
        tuple(conflict),
        "timeframes conflict" if conflict else "timeframes agree",
    )
    return mtf, structure_4h, structure_1h, structure_15m


def _inputs(side="bullish", *, conflict=(), higher_side=None, primary_side=None,
            liquidity=None, volume=None, context=None, structure_15m=None,
            entry_price=100.0, ema20=100.0, atr=1.0, hourly_atr_percent=0.005):
    mtf, structure_4h, structure_1h, structure_15m_default = _views(
        side, conflict=conflict, higher_side=higher_side, primary_side=primary_side)
    if volume is None:
        volume = _volume(pressure="buying" if side == "bullish" else "selling")
    return dict(
        mtf=mtf, structure_4h=structure_4h, structure_1h=structure_1h,
        structure_15m=structure_15m or structure_15m_default,
        liquidity=liquidity or _liquidity(),
        volume=volume, context=context or _context(side),
        entry_price=entry_price, ema20_15m=ema20, atr_15m=atr,
        hourly_atr_percent=hourly_atr_percent,
    )


@pytest.mark.parametrize("side, expected", [("bullish", DecisionDirection.LONG),
                                            ("bearish", DecisionDirection.SHORT)])
def test_precision_high_quality_setup_builds_structural_plan(side, expected):
    result = decide_precision(**_inputs(side))
    assert result.direction == expected
    assert result.gate is None and result.plan is not None
    plan = result.plan
    if expected == DecisionDirection.LONG:
        assert plan.stop_loss < plan.entry_low <= plan.entry_high < plan.target1 < plan.target2
    else:
        assert plan.target2 < plan.target1 < plan.entry_low <= plan.entry_high < plan.stop_loss
    assert plan.reward_risk >= 2.0
    assessment = result.assessment
    assert assessment.strategy == STRATEGY_NAME_V2
    assert assessment.evidence_score >= 55.0
    assert assessment.structure_15m.last_bos is not None
    assert any("not a probability" in reason for reason in assessment.trace)
    assert "not a probability" in result.reason


def test_precision_weak_setup_waits_on_weak_volume_and_volatility():
    thin_volume = _volume(relative_volume=0.5)
    result = decide_precision(**_inputs("bullish", volume=thin_volume))
    assert result.direction == DecisionDirection.WAIT and result.gate == "volume"
    assert result.plan is None

    no_volume = _volume(available=False)
    result = decide_precision(**_inputs("bullish", volume=no_volume))
    assert result.direction == DecisionDirection.WAIT and result.gate == "volume"

    low_atr = decide_precision(**_inputs("bullish", atr=0.1))
    assert low_atr.direction == DecisionDirection.WAIT and low_atr.gate == "volatility"

    low_hourly_atr = decide_precision(**_inputs("bullish", hourly_atr_percent=0.001))
    assert low_hourly_atr.direction == DecisionDirection.WAIT and low_hourly_atr.gate == "volatility"

    high_vol = decide_precision(**_inputs("bullish", context=_context("bullish", volatility="high")))
    assert high_vol.direction == DecisionDirection.WAIT and high_vol.gate == "volatility"


def test_precision_weak_setup_waits_on_range_efficiency_and_chase():
    ranging = decide_precision(**_inputs(
        "bullish", context=_context("bullish", regime="ranging", efficiency=0.1)))
    assert ranging.direction == DecisionDirection.WAIT and ranging.gate == "market_context"

    chop = decide_precision(**_inputs(
        "bullish", context=_context("bullish", efficiency=0.1)))
    assert chop.direction == DecisionDirection.WAIT and chop.gate == "market_context"

    extended = decide_precision(**_inputs("bullish", entry_price=104.0, ema20=99.0, atr=1.0))
    assert extended.direction == DecisionDirection.WAIT and extended.gate == "chase_risk"

    exhausted = decide_precision(**_inputs(
        "bullish", context=_context("bullish", momentum="overbought")))
    assert exhausted.direction == DecisionDirection.WAIT and exhausted.gate == "market_context"


def test_precision_conflicting_timeframes_and_stale_structure_wait():
    conflict = decide_precision(**_inputs(
        "bullish", conflict=("4h bias is bullish while 1h bias is bearish",)))
    assert conflict.direction == DecisionDirection.WAIT and conflict.gate == "multi_timeframe"

    disagreement = decide_precision(**_inputs("bullish", higher_side="bullish",
                                              primary_side="bearish"))
    assert disagreement.direction == DecisionDirection.WAIT
    assert disagreement.gate == "multi_timeframe"

    stale_structure = _structure(
        "bullish", supports=(98.5,), resistances=(107.0,), last_bos=_bos("bullish", bars_ago=20))
    stale = decide_precision(**_inputs("bullish", structure_15m=stale_structure))
    assert stale.direction == DecisionDirection.WAIT and stale.gate == "confirmation_15m"
    assert "20 bars ago" in stale.reason


def test_precision_conflicting_liquidity_and_volume_wait():
    trap = LiquidityEvent("false_breakout_up", 100.0, BASE, 1,
                          "breakout above 100 failed and price closed back below")
    trapped = decide_precision(**_inputs("bullish", liquidity=_liquidity((trap,))))
    assert trapped.direction == DecisionDirection.WAIT and trapped.gate == "liquidity"

    sweep_against = LiquidityEvent("stop_hunt_high", 101.0, BASE, 2,
                                   "highs were swept and rejected")
    blocked = decide_precision(**_inputs("bullish", liquidity=_liquidity((sweep_against,))))
    assert blocked.direction == DecisionDirection.WAIT and blocked.gate == "liquidity"

    divergence = _volume(divergence="bearish")
    opposed = decide_precision(**_inputs("bullish", volume=divergence))
    assert opposed.direction == DecisionDirection.WAIT and opposed.gate == "volume"

    no_confirmation = _volume(pressure="balanced", breakout="weak")
    weak = decide_precision(**_inputs("bullish", volume=no_confirmation))
    assert weak.direction == DecisionDirection.WAIT and weak.gate == "volume"


def test_precision_supporting_sweep_is_not_a_blocking_opposite_reading():
    sweep = LiquidityEvent("stop_hunt_low", 98.0, BASE, 2,
                           "lows were swept and reclaimed")
    result = decide_precision(**_inputs("bullish", liquidity=_liquidity((sweep,))))
    assert result.direction == DecisionDirection.LONG
    assert any(item.key == "liquidity" and item.stance == "supports"
               for item in result.assessment.evidence)


def test_precision_rejects_unrealistic_target_without_inventing_one():
    close_target = _structure(
        "bullish", supports=(98.5,), resistances=(100.8,), last_bos=_bos("bullish"))
    inputs = _inputs("bullish", structure_15m=close_target)
    inputs["structure_4h"] = _structure("bullish", supports=(98.0,), resistances=(100.9,))
    inputs["structure_1h"] = _structure("bullish", supports=(98.0,), resistances=(100.9,))
    result = decide_precision(**inputs)
    assert result.direction == DecisionDirection.WAIT and result.gate == "risk_reward"
    assert result.plan is None


def test_wait_condition_report_does_not_assume_a_bearish_side():
    from app.analysis.precision import _statuses

    # A bullish 1h view that waits on volume must not report its 1h condition
    # as a failed bearish trend.
    result = decide_precision(**_inputs("bullish", volume=_volume(relative_volume=0.5)))
    assert result.direction == DecisionDirection.WAIT and result.gate == "volume"
    statuses = _statuses(result.assessment, result.direction, result.gate)
    assert statuses["trend_1h"][0] == "passed"
    assert statuses["multi_timeframe"][0] == "passed"
    assert statuses["confirmation_15m"][0] == "passed"
    assert statuses["volume"][0] == "failed"
    assert statuses["volatility"][0] == "not_evaluated"
    assert statuses["chase_risk"][0] == "not_evaluated"
    assert statuses["risk_reward"][0] == "not_evaluated"
    assert statuses["market_structure"][0] == "passed"
    # Only the actual blocking gate is failed.
    assert [key for key, (status, _) in statuses.items() if status == "failed"] == ["volume"]

    # A bullish 1h reading is still a direction when the 4h disagrees.
    conflict = decide_precision(**_inputs(
        "bearish", higher_side="bearish", primary_side="bullish"))
    assert conflict.direction == DecisionDirection.WAIT
    assert conflict.gate == "multi_timeframe"
    statuses = _statuses(conflict.assessment, conflict.direction, conflict.gate)
    assert statuses["trend_1h"][0] == "passed"
    assert statuses["multi_timeframe"][0] == "failed"
    assert statuses["confirmation_15m"][0] == "not_evaluated"
    assert statuses["risk_reward"][0] == "not_evaluated"


def test_evidence_score_remains_a_balance_not_a_probability():
    items = [EvidenceItem("a", "A", "supports", 2.0, ""),
             EvidenceItem("b", "B", "opposes", 1.0, "")]
    assert evidence_score(items) == pytest.approx(100.0 * (2.0 - 1.0) / 3.0)


def test_precision_engine_wrapper_waits_on_missing_data_with_v2_identity():
    empty = CandleBatch(candles=())
    result = analyze_precision_market(hourly=empty, fifteen_minute=empty, now=BASE)
    assert result.direction == DecisionDirection.WAIT and result.plan is None
    assert result.strategy_name == STRATEGY_NAME_V2
    assert {check.key for check in result.diagnostics} == {key for key, _ in CONTEXTUAL_CONDITIONS}


def test_precision_engine_wrapper_waits_on_missing_timeframe_data():
    from test_backtesting import ANCHOR, dataset
    data = dataset()
    empty = CandleBatch(candles=())
    missing_15m = analyze_precision_market(
        hourly=data.hourly, fifteen_minute=empty, now=ANCHOR)
    assert missing_15m.direction == DecisionDirection.WAIT and missing_15m.plan is None
    assert missing_15m.strategy_name == STRATEGY_NAME_V2
    missing_1h = analyze_precision_market(
        hourly=empty, fifteen_minute=data.fifteen_minute, now=ANCHOR)
    assert missing_1h.direction == DecisionDirection.WAIT and missing_1h.plan is None
    assert missing_1h.strategy_name == STRATEGY_NAME_V2


def test_precision_strategy_is_registered_beside_v1_and_baseline():
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    v1 = DEFAULT_REGISTRY.get(CONTEXTUAL_STRATEGY_ID, CONTEXTUAL_STRATEGY_VERSION)
    v2 = DEFAULT_REGISTRY.get(PRECISION_STRATEGY_ID, PRECISION_STRATEGY_VERSION)
    assert v2.executable and v2.analyzer is not v1.analyzer
    assert v1.key != v2.key
    assert baseline.canonical_baseline
    assert {v.key for v in DEFAULT_REGISTRY.executable()} >= {baseline.key, v1.key, v2.key}
    # Version 1 records keep their pin; v2 is a separate, additive version.
    assert v1.parameters["rule_set"] == "contextual_market_analysis_v1"
    assert v2.parameters["rule_set"] == "contextual_market_analysis_v2"


def test_precision_strategy_runs_in_chronological_comparison_with_baseline_and_v1():
    from test_backtesting import ANCHOR, dataset
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    v1 = DEFAULT_REGISTRY.get(CONTEXTUAL_STRATEGY_ID, CONTEXTUAL_STRATEGY_VERSION)
    v2 = DEFAULT_REGISTRY.get(PRECISION_STRATEGY_ID, PRECISION_STRATEGY_VERSION)
    comparison = run_comparison(
        dataset(), BacktestConfig(walk_forward_folds=1),
        start=ANCHOR, end=ANCHOR + timedelta(hours=1),
        strategy_keys=[baseline.key, v1.key, v2.key])
    runs = {run.strategy.key: run for run in comparison.strategy_runs}
    assert runs[baseline.key].report.strategy_name == "multi_timeframe_trend_confirmation_v1"
    assert runs[v1.key].report.strategy_name == v1.key
    assert runs[v2.key].report.strategy_name == v2.key
    for run in runs.values():
        metrics = run.report.overall.metrics
        assert metrics["total_signals"] > 0
        assert metrics["total_signals"] >= metrics["wait_signals"]
    payload = comparison.to_dict()["strategies"][v2.key]
    assert payload["automatic_winner_selection"] is False
    assert set(payload["sections"]) >= {"overall", "in_sample", "out_of_sample", "walk_forward_1"}
