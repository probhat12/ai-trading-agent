from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.backtesting.comparison import run_comparison
from app.backtesting.engine import BacktestConfig, BacktestDataset, _analyze_at, evaluate_backtest
from app.models.market import CandleBatch, MarketType
from app.strategies import experiment_a
from app.strategies.engine import AnalysisResult, DecisionDirection
from app.strategies.versions import DEFAULT_REGISTRY
from test_backtesting import ANCHOR, dataset


def _analysis(direction, *, ema50=100.25, ema200=100.0, atr14=1.0):
    hourly = SimpleNamespace(ema50=ema50, ema200=ema200, atr14=atr14)
    return AnalysisResult(
        symbol="BTC/USDT", market_type=MarketType.CRYPTO, direction=direction,
        strategy_name="multi_timeframe_trend_confirmation_v1", generated_at=ANCHOR,
        trend_1h="BULLISH" if direction == DecisionDirection.LONG else "BEARISH",
        indicators={"1h": hourly}, data_sources={}, data_as_of={}, data_age_seconds={},
        reasons=("Stage 3 setup passed.",), invalidation_conditions=(), plan=None)


def _call_analyzer(monkeypatch, data, result):
    monkeypatch.setattr(experiment_a, "analyze_market", lambda **kwargs: result)
    version = DEFAULT_REGISTRY.get(experiment_a.EXPERIMENT_A_ID, experiment_a.EXPERIMENT_A_VERSION)
    return version.analyzer(
        hourly=data.hourly, fifteen_minute=data.fifteen_minute, five_minute=None,
        config=BacktestConfig().strategy, parameters=version.parameters, now=ANCHOR,
        indicator_cache={}, external_context=())


@pytest.mark.parametrize(
    ("direction", "ema50", "ema200", "expected"),
    [
        (DecisionDirection.LONG, 100.25, 100.0, DecisionDirection.LONG),
        (DecisionDirection.LONG, 100.249, 100.0, DecisionDirection.WAIT),
        (DecisionDirection.SHORT, 99.75, 100.0, DecisionDirection.SHORT),
        (DecisionDirection.SHORT, 99.751, 100.0, DecisionDirection.WAIT),
    ],
)
def test_experiment_a_applies_exact_directional_thresholds(
    monkeypatch, direction, ema50, ema200, expected
):
    result = _call_analyzer(
        monkeypatch, dataset(),
        _analysis(direction, ema50=ema50, ema200=ema200, atr14=1.0))
    assert result.direction == expected
    assert result.strategy_name == experiment_a.EXPERIMENT_A_KEY
    if expected == DecisionDirection.WAIT:
        assert result.plan is None


@pytest.mark.parametrize(
    "hourly_indicators",
    [
        None,
        SimpleNamespace(ema200=100.0, atr14=1.0),
        SimpleNamespace(ema50=float("nan"), ema200=100.0, atr14=1.0),
        SimpleNamespace(ema50=101.0, ema200=100.0, atr14=float("nan")),
        SimpleNamespace(ema50=101.0, ema200=100.0, atr14=float("inf")),
        SimpleNamespace(ema50=101.0, ema200=100.0, atr14=0.0),
    ],
)
def test_experiment_a_returns_wait_for_missing_or_invalid_ema_and_atr(
    monkeypatch, hourly_indicators
):
    base = _analysis(DecisionDirection.LONG)
    result = _call_analyzer(
        monkeypatch, dataset(),
        replace(base, indicators={"1h": hourly_indicators}))
    assert result.direction == DecisionDirection.WAIT
    assert result.plan is None


def test_experiment_a_only_receives_completed_hourly_candles_available_at_decision(monkeypatch):
    data = dataset()
    captured = []

    def capture(*, hourly, **kwargs):
        captured.extend(hourly.candles)
        return _analysis(DecisionDirection.WAIT)

    monkeypatch.setattr(experiment_a, "analyze_market", capture)
    version = DEFAULT_REGISTRY.get(experiment_a.EXPERIMENT_A_ID, experiment_a.EXPERIMENT_A_VERSION)
    result = _analyze_at(data, BacktestConfig(), ANCHOR, strategy_version=version)

    assert result.direction == DecisionDirection.WAIT
    assert captured
    assert all(candle.is_closed for candle in captured)
    assert all(candle.close_time <= ANCHOR for candle in captured)
    assert max(candle.close_time for candle in captured) == ANCHOR

    hourly_rows = list(data.hourly.candles)
    last_completed_index = next(i for i, candle in enumerate(hourly_rows)
                                if candle.close_time == ANCHOR)
    hourly_rows[last_completed_index] = hourly_rows[last_completed_index].model_copy(
        update={"is_closed": False})
    invalid = BacktestDataset(
        symbol=data.symbol, market_type=data.market_type,
        hourly=CandleBatch(candles=tuple(hourly_rows)),
        fifteen_minute=data.fifteen_minute, five_minute=data.five_minute,
        instrument_id=data.instrument_id)
    captured.clear()
    invalid_result = _analyze_at(invalid, BacktestConfig(), ANCHOR,
                                 strategy_version=version)
    assert invalid_result.direction == DecisionDirection.WAIT
    assert not captured


def _mutate_first_future_candle(batch):
    rows = list(batch.candles)
    index = next(i for i, candle in enumerate(rows) if candle.close_time > ANCHOR)
    candle = rows[index]
    close = float(candle.close) * 1.1
    high = max(float(candle.high) * 2.0, close)
    rows[index] = candle.model_copy(update={"high": high, "close": close})
    return CandleBatch(candles=tuple(rows), missing_intervals=batch.missing_intervals)


def test_future_candle_mutation_cannot_change_experiment_a_earlier_decision():
    data = dataset()
    changed = BacktestDataset(
        symbol=data.symbol, market_type=data.market_type,
        hourly=_mutate_first_future_candle(data.hourly),
        fifteen_minute=_mutate_first_future_candle(data.fifteen_minute),
        five_minute=data.five_minute, instrument_id=data.instrument_id)
    version = DEFAULT_REGISTRY.get(experiment_a.EXPERIMENT_A_ID, experiment_a.EXPERIMENT_A_VERSION)

    before = _analyze_at(data, BacktestConfig(), ANCHOR, strategy_version=version)
    after = _analyze_at(changed, BacktestConfig(), ANCHOR, strategy_version=version)

    assert after == before


def test_experiment_a_fingerprint_and_results_are_isolated_from_baseline():
    data = dataset()
    config = BacktestConfig(walk_forward_folds=1)
    baseline = DEFAULT_REGISTRY.get("stage3.baseline", "1.0.0")
    challenger = DEFAULT_REGISTRY.get(experiment_a.EXPERIMENT_A_ID, experiment_a.EXPERIMENT_A_VERSION)
    comparison = run_comparison(
        data, config, start=ANCHOR, end=ANCHOR + timedelta(hours=1),
        strategy_keys=[baseline.key, challenger.key])
    baseline_run, challenger_run = comparison.strategy_runs
    direct_baseline = evaluate_backtest(
        data, config, start=ANCHOR, end=ANCHOR + timedelta(hours=1))

    assert baseline_run.report.to_dict() == direct_baseline.to_dict()
    assert baseline_run.configuration_fingerprint != challenger_run.configuration_fingerprint
    assert baseline_run.implementation_identity["analyzer_sha256"] != challenger_run.implementation_identity["analyzer_sha256"]
    assert baseline_run.report.overall.signals
    baseline_decision = baseline_run.report.overall.signals[0].decision
    if challenger_run.report.overall.signals:
        challenger_run.report.overall.signals[0].decision = "TEST_MUTATION"
    assert baseline_run.report.overall.signals[0].decision == baseline_decision
    assert baseline_run.report.to_dict() == direct_baseline.to_dict()
