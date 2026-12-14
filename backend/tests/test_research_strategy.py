"""Tests for the research simulator, adaptive selector and mode comparison.

The synthetic series is deliberately trend-and-range alternating so that every
engine has a realistic chance to fire. Assertions are structural (ordering,
cost identity, causality, split boundaries) rather than tuned to specific
profit numbers, because none of these results are evidence of profitability.
"""

import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.models.market import MarketType, OHLCVCandle, normalize_candles
from app.research.calibration import TradeConfidence, brier_score
from app.research.comparison import compare_modes, series_digest
from app.research.engines import EntryContext, Setup
from app.research.features import build_features, resample
from app.research.regime import MarketRegime, RegimeAssessment
from app.research.selector import select
from app.research.simulator import (ResearchCosts, SimulatedTrade, _fill_with_costs,
                                    _manage, run_engines, simulate_selector,
                                    split_metrics)

UTC = timezone.utc
BASE = datetime(2025, 1, 1, tzinfo=UTC)
WARMUP = 240


def candles(count=1500, *, symbol="BTC/USDT", seed=1.0):
    rows = []
    previous = None
    for index in range(count):
        price = (100.0 + 0.02 * index + 28.0 * math.sin(index / 70.0)
                 + 9.0 * math.sin(index / 17.0) + 0.6 * math.sin(index * 2.399 + seed))
        opened_at = BASE + timedelta(hours=index)
        rows.append(OHLCVCandle(
            symbol=symbol, market_type=MarketType.CRYPTO, timeframe="1h",
            open_time=opened_at, close_time=opened_at + timedelta(hours=1),
            received_at=opened_at + timedelta(hours=1, minutes=1), source="binance_spot",
            open=price if previous is None else previous,
            high=max(price if previous is None else previous, price) + 0.4,
            low=min(price if previous is None else previous, price) - 0.4,
            close=price, volume=100 + (index % 9) * 8 + (30 if index % 37 == 0 else 0),
            is_closed=True))
        previous = price
    return normalize_candles(rows, detect_gaps=True)


@pytest.fixture(scope="module")
def features():
    base = build_features(candles())
    return base, build_features(resample(base.candles, "4h"))


def _trade(at: datetime, net_r: float, *, status="target_reached") -> SimulatedTrade:
    return SimulatedTrade(
        trade_id=f"t:{at.isoformat()}", engine="trend_following", direction="LONG",
        symbol="BTC/USDT", timeframe="1h", regime="strong_bull", quality=0.75,
        signal_time=at - timedelta(hours=1), entry_time=at, entry_index=1,
        reference_price=100.0, entry_price=100.0, stop_loss=98.0, target=104.0,
        exit_time=at + timedelta(hours=1), exit_price=104.0, net_r=net_r,
        net_pnl=net_r, status=status, exit_reason=status)


# --- 1. fair comparison of the two modes ----------------------------------

def test_both_modes_share_inputs_costs_and_decision_bars(features):
    report = compare_modes([features], warmup_bars=WARMUP)

    assert report["fairness"]["identical_inputs"] is True
    assert (report["fairness"]["independent_decision_bars"]
            == report["fairness"]["selector_decision_bars"])
    assert report["fairness"]["same_costs"] is True
    assert report["dataset"]["ranges"][0]["digest"] == series_digest(features[0])
    assert len(report["dataset"]["combined_digest"]) == 64
    assert report["assumptions"]["costs"] == {
        "fee_bps_per_side": 10.0, "spread_bps_round_trip": 2.0,
        "slippage_bps_per_side": 5.0}
    assert report["comparison"]["automatic_winner_selection"] is False

    independent = report["modes"]["independent_engines"]["overall"]
    adaptive = report["modes"]["adaptive_selector"]["overall"]
    assert independent["trades"] > 0 and adaptive["trades"] > 0
    # The pooled independent result is exactly the sum of the standalone engines.
    assert independent["trades"] == sum(
        section["overall"]["trades"] for section in report["engine_standalone"].values())
    # Every mode reports the full performance panel.
    for panel in (independent, adaptive):
        for key in ("win_rate", "profit_factor", "expectancy_r", "maximum_drawdown_r",
                    "trades", "net_r"):
            assert key in panel


def test_independent_mode_is_not_gated_by_trade_calibration(features):
    base, htf = features
    trades, _ = simulate_selector(base, htf=htf, warmup_bars=WARMUP)
    confidence = TradeConfidence.fit(trades)

    plain = compare_modes([features], warmup_bars=WARMUP, calibration=confidence)
    gated = compare_modes([features], warmup_bars=WARMUP, calibration=confidence,
                          require_calibrated=True)

    assert (gated["modes"]["independent_engines"]["overall"]["trades"]
            == plain["modes"]["independent_engines"]["overall"]["trades"])
    # Every calibrated bucket here has fewer than the minimum samples, so the
    # selector must refuse to trade rather than invent a probability.
    assert gated["modes"]["adaptive_selector"]["overall"]["trades"] == 0
    assert gated["assumptions"]["require_calibrated"] is True


# --- 2. no lookahead ------------------------------------------------------

def test_truncating_future_candles_cannot_change_past_trades(features):
    base, _ = features
    cut = 900
    truncated = build_features(base.candles[:cut])

    full_trades, _ = simulate_selector(base, warmup_bars=WARMUP)
    cut_trades, cut_selections = simulate_selector(truncated, warmup_bars=WARMUP)

    full_past = [trade.to_dict() for trade in full_trades if trade.entry_index < cut - 3]
    assert full_past, "the fixture must produce at least one trade before the cut"
    assert full_past == [trade.to_dict() for trade in cut_trades]
    assert max(record.time for record in cut_selections) == base.candles[cut - 3].close_time


def test_mutating_future_prices_cannot_change_earlier_decisions(features):
    base, htf = features
    index = 700
    rows = list(base.candles)
    future = rows[index]
    rows[index] = future.model_copy(update={
        "open": float(future.open) * 0.5, "high": float(future.high) * 0.5,
        "low": float(future.low) * 0.5, "close": float(future.close) * 0.5})
    altered = build_features(normalize_candles(rows, detect_gaps=True))

    before, _ = simulate_selector(base, htf=htf, warmup_bars=WARMUP)
    after, _ = simulate_selector(altered, htf=htf, warmup_bars=WARMUP)
    assert ([trade.to_dict() for trade in before if trade.entry_index < index]
            == [trade.to_dict() for trade in after if trade.entry_index < index])


def test_entries_fill_on_the_next_bar_at_a_cost_adjusted_price(features):
    base, htf = features
    costs = ResearchCosts()
    trades, _ = simulate_selector(base, htf=htf, warmup_bars=WARMUP)
    assert trades
    for trade in trades:
        assert trade.signal_time < trade.entry_time
        assert trade.entry_time == base.candles[trade.entry_index].close_time
        raw = float(base.candles[trade.entry_index].open)
        expected, _ = _fill_with_costs(trade.direction, raw, True, costs)
        assert trade.entry_price == pytest.approx(expected)


# --- 3. execution rules ---------------------------------------------------

def test_stop_is_checked_before_target_and_gaps_fill_at_the_open(features):
    base, _ = features
    index = 400
    candle = base.candles[index]
    costs = ResearchCosts()

    conflict = SimulatedTrade(
        trade_id="conflict", engine="trend_following", direction="LONG",
        symbol=candle.symbol, timeframe=candle.timeframe, regime="strong_bull",
        quality=0.75, signal_time=base.candles[index - 1].close_time,
        entry_time=candle.close_time, entry_index=index, reference_price=100.0,
        entry_price=100.0, stop_loss=float(candle.low),
        target=float(candle.low) + 0.0001, max_bars=10)
    assert _manage(conflict, base, index, costs) is True
    assert conflict.status == "stopped_out"
    assert conflict.gross_pnl < 0

    gapped = SimulatedTrade(
        trade_id="gap", engine="trend_following", direction="LONG",
        symbol=candle.symbol, timeframe=candle.timeframe, regime="strong_bull",
        quality=0.75, signal_time=base.candles[index - 1].close_time,
        entry_time=candle.close_time, entry_index=index, reference_price=100.0,
        entry_price=100.0, stop_loss=float(candle.open) + 5.0, target=1_000_000.0,
        max_bars=10)
    assert _manage(gapped, base, index, costs) is True
    # The bar opened below the stop, so the fill is the open, worse than the stop.
    assert gapped.status == "stopped_out"
    assert gapped.exit_price < float(candle.open)


def test_costs_are_charged_on_both_sides_and_reduce_net_r(features):
    base, _ = features
    index = 400
    candle = base.candles[index]
    trade = SimulatedTrade(
        trade_id="costs", engine="trend_following", direction="LONG",
        symbol=candle.symbol, timeframe=candle.timeframe, regime="strong_bull",
        quality=0.75, signal_time=base.candles[index - 1].close_time,
        entry_time=candle.close_time, entry_index=index, reference_price=100.0,
        entry_price=100.0, stop_loss=95.0, target=float(candle.low) - 1.0, max_bars=10)
    assert _manage(trade, base, index, ResearchCosts()) is True
    assert trade.fees and trade.fees > 0
    assert trade.net_pnl < trade.gross_pnl
    assert trade.net_r is not None


# --- 4. chronological segments -------------------------------------------

def test_split_metrics_are_chronological_and_disjoint():
    start = datetime(2025, 1, 1, tzinfo=UTC)
    end = start + timedelta(days=10)
    trades = [_trade(start + timedelta(days=1), 1.0),
              _trade(start + timedelta(days=7), -1.0),
              _trade(start + timedelta(days=9), 2.0)]

    segments = split_metrics(trades, start, end)
    assert set(segments) == {"train", "validation", "test"}
    assert segments["train"]["trades"] == 1
    assert segments["validation"]["trades"] == 1
    assert segments["test"]["trades"] == 1
    assert sum(section["trades"] for section in segments.values()) == len(trades)
    assert segments["train"]["net_r"] == pytest.approx(1.0)
    assert segments["test"]["net_r"] == pytest.approx(2.0)


def test_run_engines_reports_segments_that_reconcile_with_the_overall_metrics(features):
    base, htf = features
    result = run_engines(base, htf=htf, warmup_bars=WARMUP,
                         in_sample_fraction=0.6, validation_fraction=0.8)
    segments = result.splits()
    assert set(segments) == {"train", "validation", "test"}
    assert sum(section["trades"] for section in segments.values()) == result.metrics()["trades"]
    assert result.in_sample_fraction == 0.6 and result.validation_fraction == 0.8
    with pytest.raises(ValueError):
        run_engines(base, htf=htf, warmup_bars=WARMUP,
                    in_sample_fraction=0.9, validation_fraction=0.8)


# --- 5. selector behaviour ------------------------------------------------

def _setup(engine="trend_following", direction="LONG", quality=0.9) -> Setup:
    if direction == "LONG":
        return Setup(engine, "LONG", 100.0, 98.0, 106.0, 20, quality, ("fixture",), (), "")
    return Setup(engine, "SHORT", 100.0, 102.0, 94.0, 20, quality, ("fixture",), (), "")


def _assessment(regime: MarketRegime) -> RegimeAssessment:
    return RegimeAssessment(regime, 0.8, "bullish", "bullish", "normal", ("fixture",))


def test_selector_rejects_an_engine_that_does_not_belong_to_the_regime(features):
    base, _ = features
    ctx = EntryContext(features=base, index=400)
    result = select(ctx, _assessment(MarketRegime.RANGING), (_setup(),))
    assert result.action == "NO_TRADE"
    assert result.setup is None
    assert result.rejected and "not suitable" in result.rejected[0].reason


def test_selector_suppresses_correlated_duplicates_and_keeps_the_best(features):
    base, _ = features
    ctx = EntryContext(features=base, index=400)
    weaker = _setup(engine="range_trading", quality=0.72)
    stronger = _setup(engine="range_trading", direction="SHORT", quality=0.95)
    result = select(ctx, _assessment(MarketRegime.RANGING), (weaker, stronger))
    assert result.action == "TRADE"
    assert result.setup is not None and result.setup.quality == 0.95
    assert result.duplicate_suppressed == 1


def test_uncertain_regime_never_reaches_an_engine(features):
    base, _ = features
    ctx = EntryContext(features=base, index=400)
    result = select(ctx, _assessment(MarketRegime.UNCERTAIN), (_setup(),))
    assert result.action == "NO_TRADE"
    assert result.confidence_state == "not_applicable"


def test_raw_quality_is_never_reported_as_a_probability(features):
    base, htf = features
    trades, _ = simulate_selector(base, htf=htf, warmup_bars=WARMUP)
    confidence = TradeConfidence.fit(trades[:2])

    estimate = confidence.estimate("trend_following", "strong_bull", 0.75)
    assert estimate.state == "insufficient"
    assert estimate.win_probability is None
    assert "not a probability" in estimate.method

    ctx = EntryContext(features=base, index=400)
    gated = select(ctx, _assessment(MarketRegime.STRONG_BULL), (_setup(),),
                   confidence, require_calibrated=True)
    assert gated.action == "NO_TRADE"
    assert gated.trade_confidence is None
    assert "Calibration evidence is insufficient" in gated.reasons[0]

    relaxed = select(ctx, _assessment(MarketRegime.STRONG_BULL), (_setup(),), confidence)
    assert relaxed.action == "TRADE"
    assert relaxed.confidence_state != "calibrated"
    assert relaxed.trade_confidence is None


def test_miscalibration_measurement_uses_closed_trades(features):
    base, htf = features
    trades, _ = simulate_selector(base, htf=htf, warmup_bars=WARMUP)
    closed = [trade for trade in trades if trade.status in
              ("target_reached", "stopped_out", "timeout")]
    result = brier_score(trades)
    if not closed:
        assert result is None
        return
    assert result["samples"] == len(closed)
    assert 0.0 <= result["raw_score_brier"] <= 1.0
    assert "ranking heuristic" in result["interpretation"]


# --- 6. refusal to overstate results -------------------------------------

def test_a_small_sample_cannot_produce_a_profit_factor_from_zero_losses(features):
    base, htf = features
    trades, _ = simulate_selector(base, htf=htf, warmup_bars=WARMUP)
    report = compare_modes([features], warmup_bars=WARMUP)
    overall = report["modes"]["adaptive_selector"]["overall"]
    if overall["trades"] == 0:
        assert overall["win_rate"] is None
    # With no losing trades the profit factor is undefined, never infinity.
    losses = [trade for trade in trades if (trade.net_r or 0.0) < 0]
    if not losses:
        assert overall["profit_factor"] is None


def test_comparison_records_that_overlapping_independent_positions_are_not_a_portfolio(features):
    report = compare_modes([features], warmup_bars=WARMUP)
    assert "overlap" in report["fairness"]["independent_positions"]
    assert any("overlapping" in item for item in report["limitations"])
    assert "uncalibrated" in report["assumptions"]["probability_claim"]
