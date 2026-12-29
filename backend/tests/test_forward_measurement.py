from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.models.market import MarketType, OHLCVCandle
from app.signals import excursions, paper
from app.signals.analytics import summarize_forward
from app.signals.models import Decision, SignalCreate
from app.signals.repository import SignalRepository
from app.main import app
from conftest import login

BASE = datetime(2026, 2, 1, tzinfo=timezone.utc)
STEP = timedelta(minutes=15)


def request(direction=Decision.LONG, **updates):
    if direction == Decision.LONG:
        plan = dict(entry_low=100, entry_high=100, stop_loss=90, target1=110,
                    target2=120, target3=130, risk_per_unit=10,
                    reward_risk=1.0, target2_reward_risk=2.0,
                    target3_reward_risk=3.0)
    elif direction == Decision.SHORT:
        plan = dict(entry_low=100, entry_high=100, stop_loss=110, target1=90,
                    target2=80, target3=70, risk_per_unit=10,
                    reward_risk=1.0, target2_reward_risk=2.0,
                    target3_reward_risk=3.0)
    else:
        plan = {}
    plan.update(updates)
    meta_keys = {"symbol", "instrument_id", "strategy_name"}
    plan_values = {key: value for key, value in plan.items() if key not in meta_keys}
    return SignalCreate(
        instrument_id=updates.get("instrument_id", "coingecko:bitcoin"),
        symbol=updates.get("symbol", "BTC/USDT"),
        market_type="crypto", direction=direction,
        strategy_name=updates.get("strategy_name", "contextual_market_analysis_v2"),
        generated_at=BASE,
        data_sources={"1h": "binance_spot", "15m": "binance_spot"},
        data_as_of={"1h": BASE, "15m": BASE},
        data_age_seconds={"1h": 1, "15m": 1},
        indicators={"15m": {"rsi14": 60}}, reasons=("test",),
        invalidation_conditions=("close below stop",),
        **plan_values,
    )


def candle(*, opened=BASE + STEP, low, high, close, source="binance_spot",
           symbol="BTC/USDT", received=None):
    return OHLCVCandle(
        symbol=symbol, market_type=MarketType.CRYPTO, timeframe="15m",
        open_time=opened, close_time=opened + STEP,
        received_at=received or opened + timedelta(minutes=16),
        source=source, open=close, high=high, low=low, close=close,
        volume=2, is_closed=True,
    )


def test_long_mfe_mae_price_percent_and_r_normalization(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    bar = candle(low=95, high=105, close=104)
    repo.evaluate_candle(signal.signal_id, bar, now=bar.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    assert state["entry_price"] == 100
    assert state["initial_risk_distance"] == 10
    assert state["entry_timestamp"] == BASE.isoformat()
    # MFE 5 = 5% of 100 = 0.5R; MAE 5 = 0.5R.
    assert state["mfe_price"] == 105
    assert state["mfe_r"] == pytest.approx(0.5)
    assert state["mfe_pct"] == pytest.approx(5.0)
    assert state["mae_price"] == 95
    assert state["mae_r"] == pytest.approx(0.5)
    assert state["mae_pct"] == pytest.approx(5.0)
    assert state["mfe_at"] == bar.close_time.isoformat()
    assert state["mae_at"] == bar.close_time.isoformat()
    # Unrealised excursion at the close (104).
    assert state["current_favorable_r"] == pytest.approx(0.4)
    assert state["current_adverse_r"] == pytest.approx(0.0)
    assert state["bar_count"] == 1
    assert state["observation_origin"] == "created_with_signal"


def test_short_mfe_mae_uses_inverted_favourable_and_adverse_directions(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(Decision.SHORT), now=BASE)
    bar = candle(low=94, high=104, close=96)
    repo.evaluate_candle(signal.signal_id, bar, now=bar.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    # Favour = entry - low = 6 (0.6R); adverse = high - entry = 4 (0.4R).
    assert state["mfe_price"] == 94
    assert state["mfe_r"] == pytest.approx(0.6)
    assert state["mae_price"] == 104
    assert state["mae_r"] == pytest.approx(0.4)
    assert state["current_favorable_r"] == pytest.approx(0.4)
    assert state["current_adverse_r"] == pytest.approx(0.0)


def test_initial_risk_prefers_supplied_risk_per_unit_and_validates_positive():
    state = excursions.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=100, stop_loss=90, target1=120,
        risk_per_unit=20, entry_timestamp=BASE)
    assert state["initial_risk_distance"] == 20
    assert state["initial_risk_percent"] == pytest.approx(20.0)
    bar = candle(low=98, high=110, close=109)
    updated = excursions.apply_candle(state, low=bar.low, high=bar.high, close=bar.close,
                                      observed_at=bar.close_time)
    assert updated["mfe_r"] == pytest.approx(10 / 20)
    assert updated["mae_r"] == pytest.approx(2 / 20)
    with pytest.raises(ValueError):
        excursions.initial_risk_distance(100, 100, None)


def test_timezone_aware_inputs_are_normalized_to_utc():
    plus_two = timezone(timedelta(hours=2))
    local_entry = BASE.astimezone(plus_two)
    state = excursions.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=100, stop_loss=90, target1=110,
        entry_timestamp=local_entry)
    assert state["entry_timestamp"] == BASE.isoformat()
    local_close = (BASE + STEP).astimezone(plus_two)
    updated = excursions.apply_candle(state, low=100, high=102, close=101,
                                      observed_at=local_close)
    assert updated["mfe_at"] == (BASE + STEP).isoformat()
    with pytest.raises(ValueError):
        excursions.apply_candle(state, low=100, high=102, close=101,
                                observed_at=datetime(2026, 2, 1, 0, 15))


def test_target_events_multiple_targets_and_continuing_observation_after_tp1(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    first = candle(low=103, high=112, close=111)
    repo.evaluate_candle(signal.signal_id, first, now=first.close_time + timedelta(minutes=1))
    assert repo.get_signal(signal.signal_id).status.value == "target_reached"
    state = repo.excursion(signal.signal_id)
    assert state["target1_touched"] is True
    assert state["target2_touched"] is False
    assert state["target1_approached"] is True
    assert state["close_reason"] == "target_reached"
    assert state["gross_r_at_close"] == pytest.approx(1.0)
    assert state["net_r_at_close"] == pytest.approx(1.0 - 0.032)
    # A later bar above TP2 is still observed after the lifecycle closed at TP1.
    second = candle(opened=BASE + 2 * STEP, low=104, high=125, close=124)
    repo.evaluate_candle(signal.signal_id, second, now=second.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    assert state["target2_touched"] is True
    assert state["target2_approached"] is True
    assert state["target3_touched"] is False
    assert state["bar_count"] == 2
    # Lifecycle status is never rewritten by later excursion data.
    assert repo.get_signal(signal.signal_id).status.value == "target_reached"
    assert [event.event_type for event in repo.events(signal.signal_id)] == [
        "created", "target_reached", "tp1_hit", "tp2_hit"]


def test_stop_and_target_in_same_candle_is_ambiguous_and_stop_is_conservative(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    ambiguous = candle(low=89, high=111, close=100)
    repo.evaluate_candle(signal.signal_id, ambiguous, now=ambiguous.close_time + timedelta(minutes=1))
    assert repo.get_signal(signal.signal_id).status.value == "stopped_out"
    state = repo.excursion(signal.signal_id)
    assert state["ambiguous"] is True
    assert state["close_reason"] == "stopped_out"
    assert state["gross_r_at_close"] == pytest.approx(-1.0)
    # The same-candle favourable extreme is not counted as "before stop".
    assert state["mfe_before_stop_r"] == 0.0
    assert state["favorable_before_stop"] is False
    assert state["approached_tp1_before_stop"] is False
    assert state["target1_touched"] is True
    detail = state["ambiguous_details"][0]
    assert detail["low"] == 89 and detail["high"] == 111
    # Post-stop target observation does not change the stopped lifecycle.
    later = candle(opened=BASE + 2 * STEP, low=100, high=115, close=114)
    repo.evaluate_candle(signal.signal_id, later, now=later.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    assert state["post_stop_target_touched"] is True
    assert state["post_stop_target_level"] == "TP1"
    assert repo.get_signal(signal.signal_id).status.value == "stopped_out"


def test_favourable_before_stop_and_approached_tp1_are_computed_from_prior_candles(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    first = candle(low=100, high=109.5, close=108)
    repo.evaluate_candle(signal.signal_id, first, now=first.close_time + timedelta(minutes=1))
    second = candle(opened=BASE + 2 * STEP, low=89, high=103, close=91)
    repo.evaluate_candle(signal.signal_id, second, now=second.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    assert state["close_reason"] == "stopped_out"
    assert state["mfe_before_stop_r"] == pytest.approx(0.95)
    assert state["favorable_before_stop"] is True
    assert state["approached_tp1_before_stop"] is True  # 0.95R >= 0.9 * 1R
    assert state["mae_before_stop_r"] == pytest.approx(0.0)


def test_duplicate_and_out_of_order_candles_do_not_double_count(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    bar = candle(low=98, high=105, close=104)
    repo.evaluate_candle(signal.signal_id, bar, now=bar.close_time + timedelta(minutes=1))
    repo.evaluate_candle(signal.signal_id, bar, now=bar.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    assert state["bar_count"] == 1
    assert len(repo.excursion_bars(signal.signal_id)) == 1
    # An older candle is ignored, not merged into the cumulative extremes.
    older = candle(opened=BASE, low=1, high=500, close=100)
    repo.evaluate_candle(signal.signal_id, older, now=bar.close_time + timedelta(minutes=2),
                         replay_verified=True)
    state = repo.excursion(signal.signal_id)
    assert state["bar_count"] == 1
    assert state["mfe_price"] == 105


def test_missing_candles_create_explicit_gaps_without_interpolation(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    first = candle(low=99, high=104, close=103)
    repo.evaluate_candle(signal.signal_id, first, now=first.close_time + timedelta(minutes=1))
    # Skip the 00:30 bar entirely; the next observed bar is 00:45.
    later = candle(opened=BASE + 3 * STEP, low=97, high=108, close=107)
    repo.evaluate_candle(signal.signal_id, later, now=later.close_time + timedelta(minutes=1))
    state = repo.excursion(signal.signal_id)
    assert state["gap_detected"] is True
    assert state["gap_count"] == 1
    assert len(state["gap_details"]) == 1
    assert state["gap_details"][0]["reason"]
    assert state["bar_count"] == 2
    # Duplicate explicit gap recording is idempotent.
    repo.record_excursion_gap(signal.signal_id, missing_from=BASE + 2 * STEP,
                              missing_to=BASE + 3 * STEP, reason="fixture")
    repo.record_excursion_gap(signal.signal_id, missing_from=BASE + 2 * STEP,
                              missing_to=BASE + 3 * STEP, reason="fixture")
    # The automatic gap and repeated explicit entries describe the same hole.
    assert repo.excursion(signal.signal_id)["gap_count"] == 1


def test_paper_does_not_assume_limit_fill_and_keeps_costs_separate(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    short_signal = repo.create_signal(request(Decision.SHORT, symbol="ETH/USDT",
                                              instrument_id="coingecko:ethereum"), now=BASE)
    long_signal = repo.create_signal(request(), now=BASE + timedelta(seconds=1))
    # LONG entry zone is 100-100 here; a bar that stays above the zone does not fill.
    unfilled = candle(opened=BASE + STEP, low=101, high=106, close=105)
    repo.evaluate_candle(long_signal.signal_id, unfilled,
                         now=unfilled.close_time + timedelta(minutes=1))
    paper_state = repo.paper_observation(long_signal.signal_id)
    assert paper_state["entry_filled"] is False
    assert paper_state["status"] == "observing_unfilled"
    assert paper_state["exit_reason"] is None
    assert paper_state["mode"] == "paper_simulated"
    assert paper_state["exchange_execution"] is False
    assert paper_state["entry_fill_model"] == "conservative_touch_of_adverse_edge"
    # The next bar trades through the entry zone: fill at the adverse edge 100.
    filled = candle(opened=BASE + 2 * STEP, low=99, high=104, close=103)
    repo.evaluate_candle(long_signal.signal_id, filled,
                         now=filled.close_time + timedelta(minutes=1))
    paper_state = repo.paper_observation(long_signal.signal_id)
    assert paper_state["entry_filled"] is True
    assert paper_state["fill_price"] == 100
    assert paper_state["status"] == "open"
    # Target reached later: gross 1R, net = 1R - illustrative costs.
    target = candle(opened=BASE + 3 * STEP, low=101, high=111, close=110)
    repo.evaluate_candle(long_signal.signal_id, target,
                         now=target.close_time + timedelta(minutes=1))
    paper_state = repo.paper_observation(long_signal.signal_id)
    assert paper_state["status"] == "closed_target"
    assert paper_state["exit_reason"] == "target_reached"
    assert paper_state["gross_r"] == pytest.approx(1.0)
    assert paper_state["cost_r"] == pytest.approx(0.032)
    assert paper_state["net_r"] == pytest.approx(1.0 - 0.032)
    assert paper_state["fees_r"] == pytest.approx(0.02)
    assert paper_state["slippage_r"] == pytest.approx(0.01)
    assert paper_state["spread_r"] == pytest.approx(0.002)
    assert paper_state["funding_r"] is None
    assert "not_exchange" in paper_state["cost_source"]
    # A SHORT signal's paper observation exists independently and stays active.
    assert repo.paper_observation(short_signal.signal_id)["direction"] == "SHORT"


def test_paper_entry_and_target_in_one_candle_is_ambiguous_not_a_win():
    state = paper.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=101, stop_loss=90, target1=110,
        risk_per_unit=10, entry_timestamp=BASE,
        expires_at=BASE + timedelta(days=1), now=BASE)
    updated = paper.apply_candle(state, low=95, high=115, close=114,
                                 observed_at=BASE + STEP, candle_key="k")
    assert updated["entry_filled"] is True
    assert updated["ambiguous"] is True
    assert updated["status"] == "open"
    assert updated["exit_reason"] is None
    assert updated["gross_r"] is None


def test_paper_partial_minute_data_uses_first_touch_and_preserves_candle_close():
    state = paper.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=100, stop_loss=90, target1=110,
        risk_per_unit=10, entry_timestamp=BASE,
        expires_at=BASE + timedelta(days=1), now=BASE)
    observed = BASE + 2 * STEP
    minutes = [
        {"open_time": BASE + timedelta(minutes=17), "low": 101, "high": 102},
        {"open_time": BASE + timedelta(minutes=18), "low": 99, "high": 103},
    ]
    updated = paper.apply_candle(state, low=99, high=103, close=102,
                                 observed_at=observed, candle_key="k", minutes=minutes)
    assert updated["entry_filled"] is True
    assert updated["fill_price"] == 100
    assert updated["fill_at"] == (BASE + timedelta(minutes=18)).isoformat()
    assert updated["fill_at_precision"] == "minute"
    assert updated["fill_candle_close_at"] == observed.isoformat()
    assert updated["fill_candle_key"] == "k"
    assert updated["status"] == "open"


def test_paper_partial_minute_data_uses_first_touch_for_stop():
    state = paper.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=100, stop_loss=90, target1=110,
        risk_per_unit=10, entry_timestamp=BASE,
        expires_at=BASE + timedelta(days=1), now=BASE)
    observed = BASE + 2 * STEP
    minutes = [
        {"open_time": BASE + timedelta(minutes=17), "low": 99, "high": 103},
        {"open_time": BASE + timedelta(minutes=18), "low": 95, "high": 101},
        {"open_time": BASE + timedelta(minutes=19), "low": 89, "high": 99},
    ]
    updated = paper.apply_candle(state, low=89, high=103, close=99,
                                 observed_at=observed, candle_key="k", minutes=minutes)
    assert updated["fill_at"] == (BASE + timedelta(minutes=17)).isoformat()
    assert updated["fill_at_precision"] == "minute"
    assert updated["exit_at"] == (BASE + timedelta(minutes=19)).isoformat()
    assert updated["exit_at_precision"] == "minute"
    assert updated["exit_candle_close_at"] == observed.isoformat()
    assert updated["status"] == "closed_stop"
    assert updated["gross_r"] == pytest.approx(-1.0)
    assert updated["net_r"] == pytest.approx(-1.032)


def test_paper_minute_data_uses_first_touch_for_target_on_open_position():
    state = paper.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=100, stop_loss=90, target1=110,
        risk_per_unit=10, entry_timestamp=BASE,
        expires_at=BASE + timedelta(days=1), now=BASE)
    filled = paper.apply_candle(state, low=98, high=101, close=100,
                                observed_at=BASE + STEP, candle_key="fill")
    assert filled["fill_at"] == (BASE + STEP).isoformat()
    assert filled["fill_at_precision"] == "candle_close"
    observed = BASE + 2 * STEP
    minutes = [
        {"open_time": BASE + timedelta(minutes=17), "low": 101, "high": 105},
        {"open_time": BASE + timedelta(minutes=20), "low": 104, "high": 111},
    ]
    updated = paper.apply_candle(filled, low=101, high=111, close=108,
                                 observed_at=observed, candle_key="target", minutes=minutes)
    assert updated["exit_at"] == (BASE + timedelta(minutes=20)).isoformat()
    assert updated["exit_at_precision"] == "minute"
    assert updated["exit_candle_close_at"] == observed.isoformat()
    assert updated["status"] == "closed_target"
    assert updated["gross_r"] == pytest.approx(1.0)


def test_paper_normal_candles_keep_candle_close_timestamp_with_precision_label():
    state = paper.initial_state(
        signal_id="s", strategy_name="x", strategy_version="v", strategy_commit="c",
        symbol="BTC/USDT", market_type="crypto", direction="LONG",
        entry_low=100, entry_high=100, stop_loss=90, target1=110,
        risk_per_unit=10, entry_timestamp=BASE,
        expires_at=BASE + timedelta(days=1), now=BASE)
    fill_observed = BASE + STEP
    filled = paper.apply_candle(state, low=98, high=101, close=100,
                                observed_at=fill_observed, candle_key="fill")
    assert filled["fill_at"] == fill_observed.isoformat()
    assert filled["fill_at_precision"] == "candle_close"
    assert filled["fill_candle_close_at"] == fill_observed.isoformat()
    target_observed = BASE + 2 * STEP
    target = paper.apply_candle(filled, low=101, high=111, close=110,
                                observed_at=target_observed, candle_key="target")
    assert target["exit_at"] == target_observed.isoformat()
    assert target["exit_at_precision"] == "candle_close"
    assert target["exit_candle_close_at"] == target_observed.isoformat()
    assert target["status"] == "closed_target"
    stop_observed = BASE + 2 * STEP
    stop = paper.apply_candle(filled, low=89, high=101, close=91,
                              observed_at=stop_observed, candle_key="stop")
    assert stop["exit_at"] == stop_observed.isoformat()
    assert stop["exit_at_precision"] == "candle_close"
    assert stop["exit_candle_close_at"] == stop_observed.isoformat()
    assert stop["status"] == "closed_stop"


def test_unfilled_paper_expiry_is_not_a_loss_and_active_is_not_counted_as_loss(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    request_expiring = request().model_copy(update={"expires_at": BASE + timedelta(hours=1)})
    signal = repo.create_signal(request_expiring, now=BASE)
    after = candle(opened=BASE + 5 * STEP, low=120, high=130, close=125)
    repo.evaluate_candle(signal.signal_id, after, now=after.close_time + timedelta(minutes=1))
    assert repo.get_signal(signal.signal_id).status.value == "expired"
    paper_state = repo.paper_observation(signal.signal_id)
    assert paper_state["status"] == "closed_unfilled"
    assert paper_state["gross_r"] is None
    active = repo.create_signal(request(symbol="SOL/USDT", instrument_id="coingecko:solana"),
                                now=BASE)
    analytics = repo.analytics()["forward"]
    assert analytics["active_unresolved"] == 1
    assert analytics["expired"] == 1
    assert analytics["excursion"]["closed_with_excursion_outcome"] == 0
    assert analytics["excursion"]["gross_expectancy_r"] is None
    assert analytics["paper"]["closed_unfilled"] == 1
    assert active.signal_id


def test_strategy_version_and_commit_are_recorded(monkeypatch, tmp_path):
    monkeypatch.setenv("STRATEGY_COMMIT", "deadbeef1234")
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    assert signal.strategy_name == "contextual_market_analysis_v2"
    assert signal.strategy_version == "contextual.market_analysis@2.0.0"
    assert signal.strategy_commit == "deadbeef1234"
    stored = repo.excursion(signal.signal_id)
    assert stored["strategy_version"] == "contextual.market_analysis@2.0.0"
    assert stored["strategy_commit"] == "deadbeef1234"
    paper_state = repo.paper_observation(signal.signal_id)
    assert paper_state["strategy_version"] == "contextual.market_analysis@2.0.0"


def test_dashboard_aggregation_separates_forward_and_historical_and_marks_small_sample(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    # Signal 1: stopped after 0.5R favourable excursion (meaningful).
    first = repo.create_signal(request(symbol="BTC/USDT", instrument_id="coingecko:bitcoin"), now=BASE)
    up = candle(low=100, high=105, close=104)
    repo.evaluate_candle(first.signal_id, up, now=up.close_time + timedelta(minutes=1))
    down = candle(opened=BASE + 2 * STEP, low=89, high=101, close=91)
    repo.evaluate_candle(first.signal_id, down, now=down.close_time + timedelta(minutes=1))
    # Signal 2: target reached.
    second = repo.create_signal(request(symbol="ETH/USDT", instrument_id="coingecko:ethereum"), now=BASE + timedelta(seconds=1))
    hit = candle(opened=BASE + STEP, low=99, high=111, close=110, symbol="ETH/USDT")
    repo.evaluate_candle(second.signal_id, hit, now=hit.close_time + timedelta(minutes=1))
    # Signal 3: still active.
    repo.create_signal(request(symbol="SOL/USDT", instrument_id="coingecko:solana"),
                       now=BASE + timedelta(seconds=2))
    result = repo.analytics()
    forward = result["forward"]
    assert forward["total_observed_signals"] == 3
    assert forward["active_unresolved"] == 1
    assert forward["stopped_out"] == 1
    assert forward["target_reached"] == 1
    assert forward["excursion"]["signals_with_observations"] == 2
    assert forward["excursion"]["average_mfe_r"] == pytest.approx((0.5 + 1.1) / 2)
    assert forward["excursion"]["average_mae_r"] == pytest.approx((1.1 + 0.1) / 2)
    assert forward["excursion"]["stopped_meaningful_favorable_pct"] == pytest.approx(1.0)
    assert forward["excursion"]["stopped_approached_tp1_pct"] == pytest.approx(0.0)
    assert forward["excursion"]["gross_expectancy_r"] == pytest.approx((-1.0 + 1.0) / 2)
    assert forward["excursion"]["expectancy_sample_size"] == 2
    assert forward["excursion"]["average_time_to_mfe_hours"] is not None
    assert forward["excursion"]["average_time_to_mae_hours"] is not None
    assert forward["observation_period"]["first_signal_at"]
    assert forward["observation_period"]["last_observation_at"]
    assert forward["sample_quality"]["reliable"] is False
    assert "not statistically reliable" in forward["sample_quality"]["note"] or "below" in forward["sample_quality"]["note"]
    assert forward["paper"]["execution_mode"] == "paper_simulated"
    assert forward["paper"]["exchange_execution"] is False
    historical = result["historical_backtest"]
    assert historical["label"] == "historical_replay_reconstructed"
    assert historical["closed_trades"] == 2992
    assert historical["net_expectancy_r"] == pytest.approx(-0.1111)
    assert "forward" not in historical


def test_analytics_summary_handles_empty_and_reconstructed_historical_is_labelled():
    empty = summarize_forward([])
    assert empty["total_observed_signals"] == 0
    assert empty["excursion"]["average_mfe_r"] is None
    assert empty["sample_quality"]["reliable"] is False
    signal = dict(signal_id="h1", strategy_name="x", symbol="BTC/USDT",
                  market_type="crypto", direction="LONG", entry_low=100,
                  entry_high=100, stop_loss=90, target1=110, target2=120,
                  target3=130, risk_per_unit=10, entry_timestamp=BASE.isoformat())
    candles = [
        {"open_time": BASE + STEP, "close_time": BASE + 2 * STEP,
         "low": 98, "high": 106, "close": 105},
        # Missing next bar: explicit gap, no interpolation.
        {"open_time": BASE + 4 * STEP, "close_time": BASE + 5 * STEP,
         "low": 94, "high": 111, "close": 110},
    ]
    reconstructed = excursions.reconstructed_excursion(signal=signal, candles=candles)
    assert reconstructed["data_label"] == "reconstructed_historical_candles"
    assert reconstructed["gap_detected"] is True
    assert reconstructed["mfe_r"] == pytest.approx(1.1)
    assert reconstructed["mae_r"] == pytest.approx(0.6)


def test_signals_analytics_api_separates_forward_and_historical_and_detail_includes_excursion(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        payload = {
            "instrument_id": "coingecko:bitcoin", "symbol": "BTC/USDT",
            "market_type": "crypto", "direction": "LONG",
            "strategy_name": "contextual_market_analysis_v2",
            "generated_at": BASE.isoformat(),
            "data_sources": {"1h": "binance_spot", "15m": "binance_spot"},
            "data_as_of": {}, "data_age_seconds": {}, "indicators": {},
            "reasons": ["fixture"], "invalidation_conditions": ["stop"],
            "entry_low": 100, "entry_high": 100, "stop_loss": 90,
            "target1": 110, "target2": 120, "target3": 130,
            "risk_per_unit": 10, "reward_risk": 1.0,
            "target2_reward_risk": 2.0, "target3_reward_risk": 3.0,
            "expires_at": (BASE + timedelta(days=7)).isoformat(),
        }
        created = client.post("/signals", json=payload)
        assert created.status_code == 201, created.text
        signal = created.json()["signal"]
        assert signal["strategy_version"] == "contextual.market_analysis@2.0.0"
        assert signal["strategy_commit"]
        detail = client.get(f"/signals/{signal['signal_id']}").json()
        assert detail["excursion"]["entry_price"] == 100
        assert detail["paper_observation"]["mode"] == "paper_simulated"
        assert detail["excursion_bars"] == []
        analytics = client.get("/signals/analytics")
        assert analytics.status_code == 200
        body = analytics.json()
        assert body["forward"]["total_observed_signals"] == 1
        assert body["forward"]["active_unresolved"] == 1
        assert body["historical_backtest"]["label"] == "historical_replay_reconstructed"
        assert body["forward"]["sample_quality"]["reliable"] is False
        assert "forward" not in body["historical_backtest"]


def test_new_signal_starts_paper_tracking_with_exact_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("STRATEGY_COMMIT", "abc123def456")
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    paper_state = repo.paper_observation(signal.signal_id)
    assert paper_state is not None
    assert paper_state["cohort"] == "forward"
    assert paper_state["status"] == "observing_unfilled"
    assert paper_state["strategy_version"] == "contextual.market_analysis@2.0.0"
    assert paper_state["strategy_commit"] == "abc123def456"
    assert paper_state["entry_price"] == 100
    assert paper_state["stop_loss"] == 90
    assert paper_state["target1"] == 110
    assert paper_state["target2"] == 120
    assert paper_state["tracking_started_at"] == BASE.isoformat()
    excursion = repo.excursion(signal.signal_id)
    assert excursion["cohort"] == "forward"
    assert excursion["tracking_started_at"] == BASE.isoformat()
    assert excursion["tracking_start_price"] == 100
    body = repo.analytics()
    assert body["forward"]["total_observed_signals"] == 1
    assert body["legacy_unversioned"]["total_observed_signals"] == 0


def test_legacy_unversioned_signal_is_excluded_from_forward_cohort(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    signal = repo.create_signal(request(), now=BASE)
    with repo._db() as db:
        db.execute("UPDATE signal_excursions SET strategy_version=NULL,strategy_commit=NULL,"
                   "cohort='legacy_unversioned',legacy_reason='legacy test',"
                   "tracking_started_at=?,tracking_start_price=101 WHERE signal_id=?",
                   ((BASE + STEP).isoformat(), signal.signal_id))
        db.execute("UPDATE paper_observations SET strategy_version=NULL,strategy_commit=NULL,"
                   "cohort='legacy_unversioned',legacy_reason='legacy test' WHERE signal_id=?",
                   (signal.signal_id,))
    body = repo.analytics()
    assert body["forward"]["total_observed_signals"] == 0
    assert body["forward"]["excursion"]["expectancy_sample_size"] == 0
    legacy = body["legacy_unversioned"]
    assert legacy["label"] == "Legacy / unversioned cohort"
    assert legacy["total_observed_signals"] == 1
    assert legacy["strategy_commits"] == {"legacy_unversioned": 1}
    assert legacy["signals"][0]["tracking_start_price"] == 101
    assert legacy["signals"][0]["tracking_started_at"] == (BASE + STEP).isoformat()


def test_forward_analytics_breakdown_separates_spot_and_perpetual_generation():
    records = [
        {"status": "active", "direction": "LONG", "strategy_name": "precision_v2",
         "market_type": "crypto", "created_at": "2026-12-20T00:00:00+00:00"},
        {"status": "target_reached", "direction": "SHORT", "strategy_name": "precision_v2",
         "market_type": "forex", "created_at": "2026-12-20T01:00:00+00:00",
         "excursion": {"mfe_r": 1.5, "mae_r": 0.2, "target1_touched": True,
                       "gross_r_at_close": 1.2, "net_r_at_close": 1.0}},
        {"status": "stopped_out", "direction": "LONG", "strategy_name": "perpetuals_structural_v1",
         "market_type": "crypto", "created_at": "2026-12-20T02:00:00+00:00",
         "excursion": {"mfe_r": 0.4, "mae_r": 0.8, "target1_touched": False,
                       "gross_r_at_close": -1.0, "net_r_at_close": -1.1}},
        {"status": "active", "direction": "SHORT", "strategy_name": "perpetuals_structural_v1",
         "market_type": "crypto", "created_at": "2026-12-20T03:00:00+00:00"},
    ]
    result = summarize_forward(records)["by_market"]
    assert result["spot"]["generated_long"] == 1
    assert result["spot"]["generated_short"] == 1
    assert result["spot_forex"]["generated_short"] == 1
    assert result["spot_crypto"]["generated_long"] == 1
    assert result["perpetual"]["generated_long"] == 1
    assert result["perpetual"]["generated_short"] == 1
    assert result["perpetual"]["active_unresolved"] == 1
    assert result["perpetual"]["stopped_out"] == 1
    assert result["perpetual"]["excursion"]["net_expectancy_r"] == -1.1
    # WAIT rows are never included in this aggregation.
    assert result["spot"]["total_signals"] + result["perpetual"]["total_signals"] == 4
