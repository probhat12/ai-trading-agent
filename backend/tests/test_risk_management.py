"""Targeted tests for the production risk-management integration.

Covers structure/ATR stop construction, LONG/SHORT plans, position sizing at
5x/10x/20x, account-risk consistency, fees and slippage, targets, rejected
setups, insufficient margin, portfolio exposure limits, WAIT decisions and
signal/API storage compatibility.
"""
from datetime import datetime, timedelta, timezone
import asyncio

import pytest

from app.analysis.precision import decide_precision
from app.analysis.risk import (
    DEFAULT_RISK_PARAMETERS,
    EXIT_CONFIGURATIONS,
    OpenExposure,
    PortfolioLimits,
    ROUND_TRIP_COST_RATE,
    RiskParameters,
    build_risk_plan,
    build_risk_profile,
    evaluate_portfolio,
    position_sizing,
)
from app.models.market import CandleBatch, MarketType, OHLCVCandle
from app.signals.models import Decision, SignalCreate
from app.signals.repository import SignalRepository
from app.signals.service import signal_create_from_analysis
from app.strategies.engine import AnalysisResult, DecisionDirection, SignalPlan
from test_precision import _inputs, _liquidity, _structure, _bos

BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _long_structure(supports=(98.5,), resistances=(107.0, 109.0), side="bullish"):
    return _structure(side, supports=supports, resistances=resistances,
                      last_bos=_bos(side))


def _short_structure(supports=(93.0,), resistances=(101.5, 103.0)):
    return _structure("bearish", supports=supports, resistances=resistances,
                      last_bos=_bos("bearish"))


def _build_long(**overrides):
    params = dict(
        direction=DecisionDirection.LONG, entry=100.0, atr_value=1.0,
        structure_entry=_long_structure(),
        structure_primary=_structure("bullish", supports=(98.0,), resistances=(109.0,)),
        liquidity=_liquidity(),
    )
    params.update(overrides)
    return build_risk_plan(**params)


def _build_short(**overrides):
    params = dict(
        direction=DecisionDirection.SHORT, entry=100.0, atr_value=1.0,
        structure_entry=_short_structure(),
        structure_primary=_structure("bearish", supports=(91.0,), resistances=(103.0,)),
        liquidity=_liquidity(),
    )
    params.update(overrides)
    return build_risk_plan(**params)


# ---------------------------------------------------------------------------
# Stop construction
# ---------------------------------------------------------------------------


def test_long_stop_respects_structure_and_is_widened_to_noise_floor():
    plan = _build_long()
    # Structural support is 98.5; the 2.5 ATR/cost floor sits lower at 97.6.
    assert plan.stop_source == "structure_widened_to_noise_floor"
    assert plan.stop_loss == pytest.approx(97.6)
    assert plan.stop_loss < plan.entry_low <= plan.entry_high
    assert plan.target2 < plan.target3 < float("inf")
    assert plan.target1 < plan.target2 < plan.target3
    assert "invalidates" in plan.stop_explanation
    assert "97.6" in plan.stop_explanation
    assert plan.stop_atr_multiple > 2.0
    assert plan.net_reward_risk < plan.reward_risk
    assert plan.round_trip_cost_rate == pytest.approx(ROUND_TRIP_COST_RATE)


def test_structural_stop_farther_than_floor_is_kept():
    plan = _build_long(
        structure_entry=_long_structure(supports=(96.0,), resistances=(112.0,)),
        structure_primary=_structure("bullish", supports=(96.0,), resistances=(115.0,)),
    )
    # 96.0 - 0.35 buffer = 95.65 (below the 97.6 noise floor), so structure wins.
    assert plan.stop_source == "structure"
    assert plan.stop_loss == pytest.approx(95.65)
    assert plan.stop_loss < plan.entry_low


def test_cost_floor_prevents_tiny_stops_when_atr_is_small():
    plan = _build_long(
        atr_value=0.3,
        structure_entry=_long_structure(supports=(), resistances=(107.0,)),
        structure_primary=_structure("bullish", supports=(), resistances=(109.0,)),
    )
    risk = plan.entry_high - plan.stop_loss
    cost_per_unit = plan.entry_high * ROUND_TRIP_COST_RATE
    assert plan.stop_source == "volatility_cost_floor"
    assert cost_per_unit / risk <= DEFAULT_RISK_PARAMETERS.max_cost_fraction_of_risk + 1e-9
    # The stop is wider than a fixed 2.5 ATR because the cost floor binds.
    assert risk > 2.5 * 0.3


def test_short_stop_mirrors_long_stop_and_target_ordering():
    plan = _build_short()
    assert plan.stop_source == "structure_widened_to_noise_floor"
    assert plan.stop_loss == pytest.approx(102.4)
    assert plan.target3 < plan.target2 < plan.target1 < plan.entry_low <= plan.entry_high < plan.stop_loss
    assert "SHORT" in plan.stop_explanation or "bearish" in plan.stop_explanation
    assert "above" in plan.stop_explanation
    assert plan.target3_reward_risk > plan.target2_reward_risk > plan.reward_risk
    assert plan.net_target3_reward_risk < plan.target3_reward_risk


def test_stop_construction_rejects_unusable_geometry():
    with pytest.raises(ValueError, match="maximum volatility stop"):
        _build_long(
            structure_entry=_long_structure(supports=(90.0,)),
            structure_primary=_structure("bullish", supports=(90.0,), resistances=(109.0,)),
        )
    with pytest.raises(ValueError, match="no structural resistance"):
        _build_long(
            structure_entry=_long_structure(supports=(98.5,), resistances=(100.8,)),
            structure_primary=_structure("bullish", supports=(98.5,), resistances=(100.9,)),
        )
    with pytest.raises(ValueError, match="no structural support"):
        _build_short(
            structure_entry=_short_structure(supports=(100.2,), resistances=(101.5,)),
            structure_primary=_structure("bearish", supports=(100.3,), resistances=(101.5,)),
        )


def test_targets_use_structure_or_labelled_measured_moves():
    plan = _build_long(
        structure_entry=_long_structure(supports=(98.5,), resistances=(107.0,)),
        structure_primary=_structure("bullish", supports=(98.0,), resistances=(109.0,)),
    )
    assert plan.target1 == pytest.approx(106.65)
    assert plan.target1_source == "structure"
    assert plan.target2 == pytest.approx(108.65)
    assert plan.target2_source == "structure"
    # No structural level clears the TP3 minimum, so a measured move is labelled.
    assert plan.target3 == pytest.approx(plan.target2 + plan.risk_per_unit)
    assert plan.target3_source == "measured_move"


def test_named_reward_risk_exit_configurations_build_ordered_plans():
    assert set(EXIT_CONFIGURATIONS) == {"1:1.5", "1:2", "1:3"}
    for label, parameters in EXIT_CONFIGURATIONS.items():
        plan = _build_long(
            parameters=parameters,
            structure_entry=_long_structure(supports=(98.5,), resistances=(110.0, 115.0, 120.0)),
            structure_primary=_structure("bullish", supports=(98.0,), resistances=(112.0, 118.0)),
        )
        assert plan.target1 < plan.target2 < plan.target3, label
        assert plan.reward_risk >= parameters.min_reward_risk - 1e-9, label


# ---------------------------------------------------------------------------
# Position sizing, leverage, costs and margin
# ---------------------------------------------------------------------------


def test_position_sizing_5x_10x_20x_keeps_account_risk_equal():
    plan = _build_long()
    views = {
        leverage: position_sizing(plan, DecisionDirection.LONG, account_equity=10_000,
                                  risk_percent=1.0, leverage=leverage)
        for leverage in (5, 10, 20)
    }
    sizes = {view["position_size"] for view in views.values()}
    notionals = {view["notional_exposure"] for view in views.values()}
    assert len(sizes) == 1
    assert len(notionals) == 1
    for leverage, view in views.items():
        assert view["estimated_loss_at_stop"] == pytest.approx(100.0)
        assert view["risk_amount"] == pytest.approx(100.0)
        assert view["required_margin"] == pytest.approx(view["notional_exposure"] / leverage)
        assert view["estimated_fees"] == pytest.approx(view["notional_exposure"] * 0.002)
        assert view["estimated_slippage"] == pytest.approx(view["notional_exposure"] * 0.001)
        assert view["estimated_total_costs"] == pytest.approx(view["notional_exposure"] * ROUND_TRIP_COST_RATE)
        # Net target profit is gross profit minus round-trip costs.
        assert view["estimated_profit_tp1"] == pytest.approx(
            view["estimated_gross_profit_tp1"] - view["estimated_total_costs"])
        assert view["estimated_profit_tp2"] > view["estimated_profit_tp1"]
        assert view["estimated_profit_tp3"] > view["estimated_profit_tp2"]
    assert views[5]["required_margin"] == pytest.approx(views[10]["required_margin"] * 2)
    assert views[10]["required_margin"] == pytest.approx(views[20]["required_margin"] * 2)


def test_risk_amount_input_and_wider_stop_reduce_position_size():
    narrow = _build_long()
    wide = _build_long(
        structure_entry=_long_structure(supports=(96.0,), resistances=(112.0,)),
        structure_primary=_structure("bullish", supports=(96.0,), resistances=(115.0,)),
    )
    narrow_view = position_sizing(narrow, DecisionDirection.LONG, account_equity=10_000,
                                  risk_amount=200.0, leverage=10)
    wide_view = position_sizing(wide, DecisionDirection.LONG, account_equity=10_000,
                                risk_amount=200.0, leverage=10)
    assert narrow_view["estimated_loss_at_stop"] == pytest.approx(200.0)
    assert wide_view["estimated_loss_at_stop"] == pytest.approx(200.0)
    assert wide_view["position_size"] < narrow_view["position_size"]
    assert wide_view["notional_exposure"] < narrow_view["notional_exposure"]
    assert narrow_view["risk_percent"] == pytest.approx(2.0)


def test_liquidation_warning_and_insufficient_margin():
    plan = _build_long()
    safe = position_sizing(plan, DecisionDirection.LONG, account_equity=10_000, risk_percent=1, leverage=10)
    assert safe["stop_inside_safe_liquidation_buffer"] is True
    assert safe["liquidation_warning"] is None
    assert safe["suitable"] is True
    risky = position_sizing(plan, DecisionDirection.LONG, account_equity=10_000, risk_percent=1, leverage=20)
    assert risky["stop_inside_safe_liquidation_buffer"] is False
    assert risky["liquidation_warning"] is not None
    assert risky["liquidation_price"] == pytest.approx(risky["entry_price"] * (1 - (1 / 20 - 0.005)))

    tiny_account = position_sizing(plan, DecisionDirection.LONG, account_equity=10.0,
                                   risk_percent=100.0, leverage=5)
    assert tiny_account["suitable"] is False
    assert "Required margin" in tiny_account["suitability_reason"]
    assert tiny_account["free_margin_after"] < 0


def test_risk_profile_contains_supported_leverage_views_and_context():
    plan = _build_long()
    profile = build_risk_profile(
        plan, DecisionDirection.LONG,
        context=type("Ctx", (), {"regime": "trending_up", "volatility_regime": "low",
                                  "atr_percent": 0.003, "efficiency_ratio": 0.5})(),
    )
    assert set(profile["position_sizing"]) == {"5x", "10x", "20x"}
    assert profile["suitable_leverages"] == ["5x", "10x", "20x"]
    assert profile["stop"]["never_hidden"] is True
    assert profile["stop"]["explanation"] == plan.stop_explanation
    assert profile["targets"][0]["label"] == "TP1"
    assert profile["targets"][2]["label"] == "TP3"
    assert profile["market_context"]["low_volatility_quality"] is True
    assert any("not a proven edge" in note for note in profile["market_context"]["notes"])
    assert profile["cost_model"]["round_trip_cost_percent"] == pytest.approx(0.32)
    assert "not a profitability" in profile["disclaimer"]


# ---------------------------------------------------------------------------
# WAIT conditions and decisions
# ---------------------------------------------------------------------------


def test_wait_when_stop_or_target_geometry_is_unsafe():
    far_structure = _structure("bullish", supports=(88.0,), resistances=(107.0,),
                               last_bos=_bos("bullish"))
    inputs = _inputs("bullish", structure_15m=far_structure)
    inputs["structure_1h"] = _structure("bullish", supports=(88.0,), resistances=(109.0,))
    inputs["structure_4h"] = _structure("bullish", supports=(88.0,), resistances=(109.0,))
    result = decide_precision(**inputs)
    assert result.direction == DecisionDirection.WAIT
    assert result.gate == "risk_reward"
    assert result.plan is None
    assert "maximum volatility stop" in result.reason


def test_precision_decision_is_wait_when_context_gate_fails():
    from test_precision import _context
    high = decide_precision(**_inputs("bullish", context=_context("bullish", volatility="high")))
    assert high.direction == DecisionDirection.WAIT and high.gate == "volatility"
    low = decide_precision(**_inputs("bullish", atr=0.1))
    assert low.direction == DecisionDirection.WAIT and low.gate == "volatility"


# ---------------------------------------------------------------------------
# Portfolio limits
# ---------------------------------------------------------------------------


def test_portfolio_limits_block_symbol_direction_count_and_correlation():
    limits = PortfolioLimits()
    open_positions = [
        OpenExposure("SOL/USDT", "LONG", 1.0),
        OpenExposure("BNB/USDT", "LONG", 1.0),
        OpenExposure("XRP/USDT", "LONG", 1.0),
    ]
    blocked_symbol = evaluate_portfolio(proposed_symbol="SOL/USDT", proposed_direction="LONG",
                                        open_positions=open_positions, limits=limits)
    assert blocked_symbol.allowed is False
    assert any("one position per symbol" in reason for reason in blocked_symbol.reasons)

    blocked_direction = evaluate_portfolio(proposed_symbol="DOGE/USDT", proposed_direction="LONG",
                                           open_positions=open_positions, limits=limits)
    assert blocked_direction.allowed is False
    assert any("maximum LONG positions" in reason for reason in blocked_direction.reasons)
    assert any("correlated exposure limit" in reason for reason in blocked_direction.reasons)

    allowed_short = evaluate_portfolio(proposed_symbol="DOGE/USDT", proposed_direction="SHORT",
                                       open_positions=open_positions[:2], limits=limits)
    assert allowed_short.allowed is True
    assert allowed_short.correlation_group == "crypto_alt"


def test_portfolio_limits_block_count_and_aggregate_risk_and_are_configurable():
    limits = PortfolioLimits(max_open_positions=2, max_same_direction_positions=2,
                             max_correlated_positions=2, max_aggregate_risk_percent=2.5)
    open_positions = [OpenExposure("BTC/USDT", "LONG", 1.0), OpenExposure("ETH/USDT", "LONG", 1.0)]
    decision = evaluate_portfolio(proposed_symbol="SOL/USDT", proposed_direction="LONG",
                                  open_positions=open_positions, limits=limits,
                                  proposed_risk_percent=1.0)
    assert decision.allowed is False
    assert any("maximum open positions" in reason for reason in decision.reasons)
    assert any("aggregate account risk" in reason for reason in decision.reasons)

    env_limits = PortfolioLimits.from_env({
        "PORTFOLIO_MAX_OPEN_POSITIONS": "4",
        "PORTFOLIO_MAX_SAME_DIRECTION": "2",
        "PORTFOLIO_MAX_PER_SYMBOL": "1",
        "PORTFOLIO_MAX_CORRELATED_POSITIONS": "2",
        "PORTFOLIO_MAX_AGGREGATE_RISK_PERCENT": "2",
        "PORTFOLIO_CORRELATION_GROUPS": '{"majors": ["BTC/USDT", "ETH/USDT"]}',
    })
    assert env_limits.max_open_positions == 4
    assert env_limits.max_aggregate_risk_percent == 2.0
    assert env_limits.correlation_groups == {"majors": ("BTC/USDT", "ETH/USDT")}


# ---------------------------------------------------------------------------
# Signal storage, serialization and API compatibility
# ---------------------------------------------------------------------------


def _extended_signal_payload(**updates):
    plan = _build_long()
    profile = build_risk_profile(plan, DecisionDirection.LONG)
    payload = {
        "instrument_id": "binance:BTCUSDT", "symbol": "BTC/USDT", "market_type": "crypto",
        "direction": "LONG", "strategy_name": "contextual_market_analysis_v2",
        "generated_at": BASE.isoformat(),
        "data_sources": {"1h": "binance_spot", "15m": "binance_spot"},
        "data_as_of": {"1h": BASE.isoformat(), "15m": BASE.isoformat()},
        "data_age_seconds": {"1h": 1, "15m": 1}, "indicators": {}, "reasons": ["fixture"],
        "invalidation_conditions": [plan.stop_explanation],
        "entry_low": plan.entry_low, "entry_high": plan.entry_high,
        "stop_loss": plan.stop_loss, "target1": plan.target1,
        "target2": plan.target2, "risk_per_unit": plan.risk_per_unit,
        "reward_risk": plan.reward_risk, "target2_reward_risk": plan.target2_reward_risk,
        "target3": plan.target3, "target3_reward_risk": plan.target3_reward_risk,
        "stop_explanation": plan.stop_explanation, "market_regime": "trending_up",
        "risk_profile": profile,
    }
    payload.update(updates)
    return payload


def test_signal_model_and_repository_roundtrip_new_risk_fields(tmp_path):
    request = SignalCreate.model_validate(_extended_signal_payload())
    repo = SignalRepository(tmp_path / "db.sqlite")
    stored = repo.create_signal(request, now=BASE)
    reopened = SignalRepository(tmp_path / "db.sqlite").get_signal(stored.signal_id)
    assert reopened is not None
    assert reopened.target3 == request.target3
    assert reopened.target3_reward_risk == pytest.approx(request.target3_reward_risk)
    assert reopened.stop_explanation == request.stop_explanation
    assert reopened.market_regime == "trending_up"
    assert reopened.risk_profile["position_sizing"]["10x"]["required_margin"] == pytest.approx(
        request.risk_profile["position_sizing"]["10x"]["required_margin"])
    # Old payloads without the new optional fields remain valid and readable.
    legacy = _extended_signal_payload()
    for field in ("target3", "target3_reward_risk", "stop_explanation", "market_regime", "risk_profile"):
        legacy.pop(field)
    legacy_signal = repo.create_signal(SignalCreate.model_validate(legacy), now=BASE)
    assert legacy_signal.target3 is None and legacy_signal.risk_profile is None
    # WAIT records still cannot carry a trade plan.
    with pytest.raises(Exception):
        SignalCreate.model_validate(_extended_signal_payload(direction="WAIT"))


def test_signal_create_from_analysis_carries_risk_profile_and_explanation():
    plan = _build_long()
    profile = build_risk_profile(
        plan, DecisionDirection.LONG,
        context=type("Ctx", (), {"regime": "trending_up", "volatility_regime": "low",
                                  "atr_percent": 0.003, "efficiency_ratio": 0.5})(),
    )
    plan = plan.__class__(**{**plan.__dict__, "risk_profile": profile})
    result = AnalysisResult(
        symbol="BTC/USDT", market_type=MarketType.CRYPTO, direction=DecisionDirection.LONG,
        strategy_name="contextual_market_analysis_v2", generated_at=BASE, trend_1h="BULLISH",
        indicators={}, data_sources={"1h": "binance_spot", "15m": "binance_spot"},
        data_as_of={"1h": BASE, "15m": BASE}, data_age_seconds={"1h": 1, "15m": 1},
        reasons=("fixture",), invalidation_conditions=(plan.stop_explanation,), plan=plan,
    )
    created = signal_create_from_analysis(result)
    assert created.target3 == plan.target3
    assert created.stop_explanation == plan.stop_explanation
    assert created.market_regime == "trending_up"
    assert created.risk_profile["suitable_leverages"]


def test_signals_api_accepts_and_returns_risk_management_fields(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app.main import app
    from conftest import login
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "api.sqlite"))
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        created = client.post("/signals", json=_extended_signal_payload())
        assert created.status_code == 201
        signal = created.json()["signal"]
        assert signal["target3"] is not None
        assert signal["stop_explanation"]
        assert signal["risk_profile"]["position_sizing"]["20x"]["leverage"] == 20
        detail = client.get(f"/signals/{signal['signal_id']}").json()
        assert detail["signal"]["market_regime"] == "trending_up"
        assert detail["signal"]["risk_profile"]["cost_model"]["round_trip_cost_percent"] == pytest.approx(0.32)
        listed = client.get("/signals?direction=LONG").json()
        assert listed["total"] == 1


def test_scheduler_blocks_new_signal_when_portfolio_correlation_limit_is_reached(monkeypatch, tmp_path):
    from app.data import binance
    from app.signals import scheduler as scheduler_module
    from app.signals.scheduler import SignalScheduler
    from test_signals import request as fixture_request
    now = datetime.now(timezone.utc)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    quarter_end = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0)

    def batch(timeframe, end, count, step):
        return CandleBatch(candles=tuple(
            OHLCVCandle(symbol="DOGE/USDT", market_type=MarketType.CRYPTO, timeframe=timeframe,
                        open_time=end - step * count + step * index,
                        close_time=end - step * count + step * (index + 1), received_at=now,
                        source="binance_spot", open=1, high=1.1, low=0.9, close=1, volume=1, is_closed=True)
            for index in range(count)))

    hourly = batch("1h", hour_end, 200, timedelta(hours=1))
    fifteen = batch("15m", quarter_end, 200, timedelta(minutes=15))

    class FakeBinance:
        async def fetch_klines(self, symbol, timeframe, **kwargs):
            return hourly if timeframe == "1h" else fifteen
        async def aclose(self): pass
    monkeypatch.setattr(binance, "BinanceMarketData", FakeBinance)

    def analysis(*, hourly, fifteen_minute, now, **kwargs):
        return AnalysisResult(symbol="DOGE/USDT", market_type=MarketType.CRYPTO,
            direction=DecisionDirection.LONG, strategy_name="fixture-rule", generated_at=now,
            trend_1h="BULLISH", indicators={}, data_sources={"1h": "binance_spot", "15m": "binance_spot"},
            data_as_of={"1h": hourly.candles[-1].close_time, "15m": fifteen_minute.candles[-1].close_time},
            data_age_seconds={"1h": 1, "15m": 1}, reasons=("fixture",),
            invalidation_conditions=("close below stop",),
            plan=SignalPlan(100, 101, 90, 110, 120, 11, 1.8, 2.8))
    monkeypatch.setattr(scheduler_module, "analyze_precision_market", analysis)

    repo = SignalRepository(tmp_path / "signals.sqlite")
    for symbol in ("SOL/USDT", "BNB/USDT", "XRP/USDT"):
        signal = fixture_request().model_copy(update={
            "symbol": symbol, "instrument_id": f"crypto:{symbol}",
            "strategy_name": "fixture", "target3": None, "target3_reward_risk": None,
            "stop_explanation": None, "market_regime": None, "risk_profile": None,
        })
        repo.create_signal(signal, now=BASE)
    scheduler = SignalScheduler(repo, object())
    scheduler._cycle_diagnostics = []
    assert asyncio.run(scheduler._analyze_instrument("DOGE/USDT", MarketType.CRYPTO)) == "rejected"
    assert repo.list_signals(limit=10)[1] == 3
    entry = next(item for item in scheduler._cycle_diagnostics if item["symbol"] == "DOGE/USDT")
    assert entry["failed_condition"] == "portfolio_limit"
    assert "correlated exposure limit" in entry["reason"]


def test_persistent_active_signal_protection_survives_process_restart(tmp_path):
    from app.signals.repository import ActiveSignalConflict
    now = datetime.now(timezone.utc)
    payload = _extended_signal_payload(generated_at=now.isoformat())
    request_obj = SignalCreate.model_validate(payload)
    path = tmp_path / "dup.sqlite"
    first = SignalRepository(path).create_signal(request_obj, now=now, require_no_active=True)
    # A new process opens the same database: the guard is stored in SQLite.
    reopened = SignalRepository(path)
    with pytest.raises(ActiveSignalConflict) as conflict:
        reopened.create_signal(request_obj, now=now + timedelta(minutes=15), require_no_active=True)
    assert conflict.value.existing_signal_id == first.signal_id
    # The same completed bar with the same dedupe key is still idempotent.
    eth = request_obj.model_copy(update={"symbol": "ETH/USDT", "instrument_id": "binance:ETHUSDT"})
    base = reopened.create_signal(eth, now=now, dedupe_key="same-bar", require_no_active=True)
    replay = reopened.create_signal(eth, now=now + timedelta(minutes=15),
                                    dedupe_key="same-bar", require_no_active=True)
    assert replay.signal_id == base.signal_id


def test_live_and_historical_signal_views_are_separated(tmp_path):
    now = datetime.now(timezone.utc)
    repo = SignalRepository(tmp_path / "views.sqlite")
    live = repo.create_signal(SignalCreate.model_validate(_extended_signal_payload(generated_at=now.isoformat())), now=now)
    old = repo.create_signal(SignalCreate.model_validate(_extended_signal_payload(
        generated_at=BASE.isoformat(), symbol="ETH/USDT", instrument_id="binance:ETHUSDT")), now=BASE)
    live_items, live_total = repo.list_signals(limit=10, live_only=True)
    history_items, history_total = repo.list_signals(limit=10, historical_only=True)
    assert live_total == 1 and live_items[0].signal_id == live.signal_id
    assert history_total == 1 and history_items[0].signal_id == old.signal_id
