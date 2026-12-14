"""Tests for the Phase 2 policy layer, failure analysis and prediction audit.

Assertions are structural: the policy must be fitted only on the trades it is
given, must suppress an engine whose evidence is negative, must inherit the
engine-level decision for a thin cell, and the selector must only lose
candidates when a policy is supplied. No test asserts a profit result.
"""

import math
from datetime import datetime, timedelta, timezone

import pytest

from app.models.market import MarketType, OHLCVCandle, normalize_candles
from app.research.engines import EntryContext, Setup
from app.research.features import build_features
from app.research.improvement import (failure_analysis, quality_vs_outcome,
                                      regime_engine_matrix, spearman)
from app.research.policy import (ALLOW, INSUFFICIENT, SUPPRESS, engine_name,
                                 learn_policy)
from app.research.prediction_audit import audit_symbol, pool_symbols
from app.research.regime import MarketRegime, RegimeAssessment
from app.research.selector import select
from app.research.simulator import SimulatedTrade, simulate_selector

UTC = timezone.utc
BASE = datetime(2025, 1, 1, tzinfo=UTC)


def trade(engine, regime, net_r, *, at=None, quality=0.75, direction="LONG",
          symbol="BTC/USDT", status="target_reached") -> SimulatedTrade:
    moment = at or BASE
    return SimulatedTrade(
        trade_id=f"{engine}:{moment.isoformat()}:{net_r}",
        engine=engine, direction=direction, symbol=symbol, timeframe="1h",
        regime=regime, quality=quality, signal_time=moment - timedelta(hours=1),
        entry_time=moment, entry_index=1, reference_price=100.0,
        entry_price=100.0, stop_loss=98.0, target=104.0,
        exit_time=moment + timedelta(hours=1), exit_price=104.0,
        net_r=net_r, net_pnl=net_r, status=status, exit_reason=status)


def series_of(values, engine="sample"):
    return [trade(engine, "strong_bull", value,
                  at=BASE + timedelta(hours=index))
            for index, value in enumerate(values)]


# --- policy ---------------------------------------------------------------

def test_policy_suppresses_an_engine_with_negative_evidence():
    trades = series_of([-1.1] * 40)
    policy = learn_policy(trades)
    cell = policy.engine_level["sample"]
    assert cell.decision == SUPPRESS
    allowed, reason = policy.allow("sample", "strong_bull")
    assert allowed is False
    assert "not above zero" in reason


def test_policy_allows_an_engine_with_positive_evidence():
    trades = series_of([2.0] * 40)
    policy = learn_policy(trades)
    assert policy.engine_level["sample"].decision == ALLOW
    allowed, _ = policy.allow("sample", "strong_bull")
    assert allowed is True


def test_thin_cell_inherits_the_engine_level_decision():
    trades = series_of([2.0] * 40)
    # One extra regime cell with a single losing trade must not flip the engine.
    trades.append(trade("sample", "high_volatility", -1.0,
                        at=BASE + timedelta(days=5)))
    policy = learn_policy(trades)
    assert policy.engine_level["sample"].decision == ALLOW
    cell = policy.cells[("sample", "high_volatility")]
    assert cell.decision == INSUFFICIENT
    allowed, reason = policy.allow("sample", "high_volatility")
    assert allowed is True
    assert "engine-level evidence" in reason


def test_policy_suppresses_a_bad_regime_cell_inside_a_good_engine():
    trades = series_of([3.0] * 40)
    trades += [trade("sample", "high_volatility", -1.4,
                     at=BASE + timedelta(days=10, hours=index))
               for index in range(40)]
    policy = learn_policy(trades)
    level = policy.engine_level["sample"]
    assert level.decision == ALLOW, level.reason
    assert policy.allow("sample", "strong_bull")[0] is True
    assert policy.allow("sample", "high_volatility")[0] is False


def test_unknown_engine_is_not_allowed_and_selector_prefix_is_stripped():
    policy = learn_policy(series_of([2.0] * 40))
    allowed, reason = policy.allow("never_seen", "strong_bull")
    assert allowed is False
    assert "no simulated evidence" in reason
    assert engine_name("selector:trend_following") == "trend_following"


def test_policy_report_serializes_without_losing_decisions():
    trades = series_of([3.0] * 40)
    trades += [trade("sample", "high_volatility", -1.4,
                     at=BASE + timedelta(days=10, hours=index))
               for index in range(40)]
    report = learn_policy(trades).to_dict()
    assert report["samples"] == 80
    assert report["allowed_cells"]
    assert report["suppressed_cells"]
    assert all("engine" in cell for cell in report["cells"])


def test_policy_never_uses_an_unclosed_trade():
    trades = series_of([-2.0] * 5) + [trade("sample", "strong_bull", 5.0,
                                            status="open_at_end")]
    policy = learn_policy(trades)
    assert policy.samples == 5
    assert policy.engine_level["sample"].decision == INSUFFICIENT


# --- selector integration -------------------------------------------------

def _setup(engine="trend_following", quality=0.9) -> Setup:
    return Setup(engine=engine, direction="LONG", reference_price=100.0,
                 stop_loss=98.0, target=105.0, max_bars=64, quality=quality,
                 reasons=("test",), invalidation=("test",), regime="")


def _assessment(regime=MarketRegime.STRONG_BULL) -> RegimeAssessment:
    return RegimeAssessment(regime, 0.8, "bullish", "bullish", "normal", ("test",))


def test_policy_can_only_remove_candidates():
    features = build_features(normalize_candles([
        OHLCVCandle(symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe="1h",
                    open_time=BASE + timedelta(hours=index),
                    close_time=BASE + timedelta(hours=index + 1),
                    received_at=BASE + timedelta(hours=index + 1),
                    source="binance_spot", open=100.0, high=101.0, low=99.0,
                    close=100.0, volume=10.0, is_closed=True)
        for index in range(5)], detect_gaps=True))
    ctx = EntryContext(features=features, index=4)
    candidate = _setup()
    without = select(ctx, _assessment(), (candidate,))
    assert without.action == "TRADE"

    policy = learn_policy(series_of([-1.0] * 40))
    with_policy = select(ctx, _assessment(), (candidate,), policy=policy)
    assert with_policy.action == "NO_TRADE"
    assert any("engine policy suppresses" in item.reason
               for item in with_policy.rejected)


# --- failure analysis -----------------------------------------------------

def test_failure_analysis_reports_every_requested_section():
    trades = series_of([1.0, -1.0] * 20)
    trades += [trade("liquidity_sweep_reversal", "high_volatility", -1.2,
                     at=BASE + timedelta(days=5)) for _ in range(35)]
    end = BASE + timedelta(days=60)
    report = failure_analysis(trades, start=BASE, end=end)
    for key in ("overall", "quality_vs_outcome", "regime_engine_matrix", "worst_cells",
                "high_volatility", "liquidity_sweep_reversal", "trend_following",
                "segment_drift"):
        assert key in report
    assert report["high_volatility"]["trades"] == 35
    assert report["liquidity_sweep_reversal"]["trades"] == 35
    assert set(report["segment_drift"]) == {"train", "validation", "test"}
    assert report["worst_cells"], "a negative cell should be listed"


def test_regime_engine_matrix_marks_thin_cells():
    matrix = regime_engine_matrix(series_of([1.0] * 5), minimum_samples=30)
    assert matrix["cells"]["strong_bull"]["sample"]["sufficient_evidence"] is False
    assert matrix["cells"]["strong_bull"]["sample"]["win_rate_wilson_low"] >= 0.0


def test_spearman_is_positive_when_score_tracks_outcome():
    assert spearman([1, 2, 3, 4], [1, 2, 3, 4]) == pytest.approx(1.0, abs=1e-9)
    assert spearman([1, 1, 1], [1, 2, 3]) is None
    bands = quality_vs_outcome(series_of([1.0] * 40))
    assert bands["samples"] == 40
    assert bands["bands"]


# --- prediction audit -----------------------------------------------------

def _candles(count, timeframe, step, seed=0.0):
    rows = []
    previous = None
    for index in range(count):
        price = 100 + 0.05 * index + 6 * math.sin(index / 9.0 + seed)
        opened = BASE + step * index
        rows.append(OHLCVCandle(
            symbol="BTC/USDT", market_type=MarketType.CRYPTO, timeframe=timeframe,
            open_time=opened, close_time=opened + step,
            received_at=opened + step, source="binance_spot",
            open=price if previous is None else previous,
            high=max(price if previous is None else previous, price) + 0.3,
            low=min(price if previous is None else previous, price) - 0.3,
            close=price, volume=100.0, is_closed=True))
        previous = price
    return normalize_candles(rows, detect_gaps=True)


def test_prediction_audit_is_accuracy_only_and_separate_from_trading():
    fifteen = _candles(1200, "15m", timedelta(minutes=15))
    hourly = _candles(600, "1h", timedelta(hours=1), seed=1.0)
    four = _candles(300, "4h", timedelta(hours=4), seed=2.0)
    audit = audit_symbol(fifteen, hourly, four, symbol="BTC/USDT")
    assert audit["symbol"] == "BTC/USDT"
    assert set(audit) >= {"15m", "1h", "4h", "overall"}
    for timeframe in ("15m", "1h", "4h", "overall"):
        section = audit[timeframe]
        assert 0.0 <= section["accuracy"] <= 1.0
        assert section["balanced_accuracy"] is not None
        assert "confusion" in section
        assert section["note"].startswith("Accuracy only")
    pooled = pool_symbols([audit, {**audit, "symbol": "ETH/USDT"}])
    assert pooled["15m"]["samples"] == 2 * audit["15m"]["samples"]


def test_selector_without_policy_is_unchanged_on_synthetic_series():
    candles = _candles(900, "1h", timedelta(hours=1))
    features = build_features(candles)
    plain, _ = simulate_selector(features, warmup_bars=240)
    policy = learn_policy(series_of([2.0] * 40, engine="trend_following"))
    allowed, _ = policy.allow("trend_following", "strong_bull")
    assert allowed is True
    gated, _ = simulate_selector(features, warmup_bars=240, policy=policy)
    # A policy that allows one engine and suppresses all others cannot add trades.
    assert len(gated) <= len(plain)
