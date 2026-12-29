from datetime import datetime, timedelta, timezone
import pytest
from app.models.market import MarketType, OHLCVCandle
from app.signals.models import Decision, SignalCreate, SignalStatus
from app.signals.repository import SignalRepository

BASE=datetime(2026,1,1,tzinfo=timezone.utc)

def request(direction=Decision.LONG):
    risk={}
    if direction==Decision.LONG:
        risk=dict(entry_low=100,entry_high=101,stop_loss=90,target1=110,target2=120,risk_per_unit=11,reward_risk=1.8,target2_reward_risk=2.8)
    elif direction==Decision.SHORT:
        risk=dict(entry_low=100,entry_high=101,stop_loss=110,target1=90,target2=80,risk_per_unit=10,reward_risk=1.0,target2_reward_risk=2.0)
    return SignalCreate(instrument_id="coingecko:bitcoin",symbol="BTC/USDT",market_type="crypto",direction=direction,strategy_name="strategy-v1",generated_at=BASE,data_sources={"1h":"binance_spot","15m":"binance_spot"},data_as_of={"1h":BASE,"15m":BASE},data_age_seconds={"1h":1,"15m":1},indicators={"15m":{"rsi14":60}},reasons=("test",),invalidation_conditions=("close below stop",),**risk)

def candle(*,opened=BASE+timedelta(minutes=15),source="binance_spot",low=95,high=105,close=100,received=None):
    return OHLCVCandle(symbol="BTC/USDT",market_type=MarketType.CRYPTO,timeframe="15m",open_time=opened,close_time=opened+timedelta(minutes=15),received_at=received or opened+timedelta(minutes=16),source=source,open=100,high=high,low=low,close=close,volume=2,is_closed=True)

def test_persistence_survives_repository_restart_and_history_is_immutable(tmp_path):
    path=tmp_path/"signals.sqlite3"; repo=SignalRepository(path)
    signal=repo.create_signal(request(),now=BASE)
    reopened=SignalRepository(path).get_signal(signal.signal_id)
    assert reopened and reopened.instrument_id=="coingecko:bitcoin"
    assert reopened.provider=="binance_spot" and reopened.indicators["15m"]["rsi14"]==60
    assert reopened.entry_low==100 and reopened.invalidation_conditions==("close below stop",)
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError,match="immutable"):
        with repo._db() as db: db.execute("UPDATE signals SET symbol='OTHER' WHERE signal_id=?",(signal.signal_id,))
    with pytest.raises(sqlite3.IntegrityError,match="immutable"):
        with repo._db() as db: db.execute("DELETE FROM signals WHERE signal_id=?",(signal.signal_id,))

def test_incomplete_or_invalid_risk_plans_are_rejected():
    from pydantic import ValidationError
    base = request().model_dump()
    for update in ({"stop_loss": None}, {"target1": None}, {"reward_risk": 0.0},
                   {"stop_loss": 110, "target1": 105}, {"risk_per_unit": -1.0}):
        with pytest.raises(ValidationError):
            SignalCreate(**{**base, **update})
    # WAIT evaluations can never carry a partial trade plan.
    wait = request(Decision.WAIT).model_dump()
    with pytest.raises(ValidationError):
        SignalCreate(**{**wait, "entry_low": 100})


def test_wait_signal_persists_without_trade_plan_and_filters_paginate(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite")
    repo.create_signal(request(Decision.WAIT),now=BASE)
    repo.create_signal(request(Decision.SHORT).model_copy(update={"symbol":"ETH/USDT"}),now=BASE+timedelta(seconds=1))
    rows,total=repo.list_signals(direction="WAIT",limit=1,offset=0)
    assert total==1 and rows[0].direction==Decision.WAIT and rows[0].stop_loss is None

def test_same_candle_stop_and_target_is_conservatively_stopped_and_deduplicated(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite"); signal=repo.create_signal(request(),now=BASE)
    bar=candle(low=89,high=111); now=bar.close_time+timedelta(minutes=1)
    result=repo.evaluate_candle(signal.signal_id,bar,now=now)
    again=repo.evaluate_candle(signal.signal_id,bar,now=now)
    events=repo.events(signal.signal_id)
    assert result.status==SignalStatus.STOPPED_OUT and again.status==SignalStatus.STOPPED_OUT
    assert {e.event_type for e in events} == {"created", "stopped_out", "stop_loss_hit"}
    stop_event = next(event for event in events if event.event_type == "stop_loss_hit")
    assert stop_event.details["conservative_same_candle_rule"] is True

def test_target_only_and_stop_only_lifecycle_transitions(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite")
    target=repo.create_signal(request(),now=BASE)
    bar=candle(high=111); repo.evaluate_candle(target.signal_id,bar,now=bar.close_time+timedelta(minutes=1))
    assert repo.get_signal(target.signal_id).status==SignalStatus.TARGET_REACHED
    short=request(Decision.SHORT).model_copy(update={"symbol":"ETH/USDT","instrument_id":"coingecko:ethereum","data_sources":{"15m":"binance_spot"}})
    stopped=repo.create_signal(short,now=BASE)
    shortbar=candle(source="binance_spot",low=89,high=111)
    shortbar=shortbar.model_copy(update={"symbol":"ETH/USDT","low":111,"high":121})
    repo.evaluate_candle(stopped.signal_id,shortbar,now=shortbar.close_time+timedelta(minutes=1))
    assert repo.get_signal(stopped.signal_id).status==SignalStatus.STOPPED_OUT

def test_stale_unfinished_wrong_provider_or_overlapping_candles_do_not_change_outcome(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite"); signal=repo.create_signal(request(),now=BASE)
    stale=candle(received=BASE+timedelta(hours=2))
    repo.evaluate_candle(signal.signal_id,stale,now=BASE+timedelta(hours=2))
    wrong=candle(source="other")
    repo.evaluate_candle(signal.signal_id,wrong,now=wrong.close_time+timedelta(minutes=1))
    partial=candle().model_copy(update={"is_closed":False})
    repo.evaluate_candle(signal.signal_id,partial,now=partial.close_time+timedelta(minutes=1))
    overlap=candle(opened=BASE+timedelta(minutes=10))
    repo.evaluate_candle(signal.signal_id,overlap,now=overlap.close_time+timedelta(minutes=1))
    assert repo.get_signal(signal.signal_id).status==SignalStatus.ACTIVE

def test_invalidation_expiry_and_event_deduplication(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite"); one=repo.create_signal(request(),now=BASE)
    repo.invalidate(one.signal_id,"trend condition lost",now=BASE+timedelta(minutes=1))
    repo.invalidate(one.signal_id,"second reason",now=BASE+timedelta(minutes=2))
    assert repo.get_signal(one.signal_id).status==SignalStatus.INVALIDATED
    assert len([e for e in repo.events(one.signal_id) if e.event_type=="invalidated"])==1
    old=request().model_copy(update={"generated_at":BASE-timedelta(days=10)})
    expired=repo.create_signal(old,now=BASE)
    repo.expire_due(now=BASE)
    assert repo.get_signal(expired.signal_id).status==SignalStatus.EXPIRED

def test_market_status_records_provider_freshness_and_availability(tmp_path):
    repo=SignalRepository(tmp_path/"db.sqlite")
    bar=candle(received=BASE+timedelta(minutes=31))
    signal=repo.create_signal(request(),now=BASE)
    repo.evaluate_candle(signal.signal_id,bar,now=BASE+timedelta(hours=2))
    result=repo.market_status(source="binance_spot",symbol="BTC/USDT")
    assert result[0]["availability"]=="stale" and result[0]["as_of"]


def test_signal_from_analysis_preserves_stage3_context():
    from app.signals.service import signal_create_from_analysis
    from test_strategy import bundles
    from app.strategies.engine import analyze_market
    hourly,m15,_,now=bundles("long")
    analysis=analyze_market(hourly=hourly,fifteen_minute=m15,now=now)
    create=signal_create_from_analysis(analysis,instrument_id="coingecko:bitcoin")
    assert create.direction.value=="LONG" and create.data_sources["15m"]=="binance_spot"
    assert create.indicators["15m"]["rsi14"]==analysis.indicators["15m"].rsi14
    assert create.entry_low==analysis.plan.entry_low and create.invalidation_conditions==analysis.invalidation_conditions
