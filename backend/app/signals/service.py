"""Signal orchestration helpers that always obtain lifecycle candles from the selected provider."""
from __future__ import annotations
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from app.models.market import MarketType, timeframe_delta
from app.signals.models import SignalCreate
from app.signals.repository import SignalRepository


def _has_data_gap(candles, market_type: MarketType) -> bool:
    step=timeframe_delta("15m")
    for previous,current in zip(candles,candles[1:]):
        gap=current.open_time-previous.open_time
        if gap==step: continue
        if gap<step or market_type==MarketType.CRYPTO: return True
        crosses_weekend=any((previous.open_time+step*offset).weekday() in (5,6) for offset in range(1,int(gap/step)))
        if not (gap>timedelta(hours=12) and gap<=timedelta(hours=60) and crosses_weekend): return True
    return False


def signal_create_from_analysis(result, *, instrument_id: str | None = None):
    """Convert the unchanged Stage 3 AnalysisResult into a durable signal input."""
    plan=result.plan
    values={"instrument_id":instrument_id,"symbol":result.symbol,"market_type":result.market_type,"direction":result.direction,"strategy_name":result.strategy_name,"generated_at":result.generated_at,"data_sources":dict(result.data_sources),"data_as_of":dict(result.data_as_of),"data_age_seconds":dict(result.data_age_seconds),"indicators":{key:asdict(snapshot) for key,snapshot in result.indicators.items()},"reasons":result.reasons,"invalidation_conditions":result.invalidation_conditions,"timeframe":",".join(result.data_as_of) or "1h,15m"}
    if plan is not None:
        values.update(entry_low=plan.entry_low,entry_high=plan.entry_high,stop_loss=plan.stop_loss,target1=plan.target1,target2=plan.target2,risk_per_unit=plan.risk_per_unit,reward_risk=plan.reward_risk,target2_reward_risk=plan.target2_reward_risk)
    return SignalCreate.model_validate(values)


async def evaluate_latest_market_data(signal_id: str, repository: SignalRepository, *, now: datetime | None=None, batch_override=None):
    """Fetch or reuse the exact provider series; never fall back to another feed."""
    signal=repository.get_signal(signal_id)
    if signal is None: return None
    current=now or datetime.now(timezone.utc)
    source=signal.data_sources.get("15m")
    batch=None; adapter=None
    try:
        if batch_override is not None:
            batch=batch_override
        elif source=="binance_spot" and signal.market_type==MarketType.CRYPTO:
            from app.data.binance import BinanceMarketData
            adapter=BinanceMarketData()
            batch=await adapter.fetch_klines(signal.symbol,"15m",limit=1000,completed_only=True,now=current)
        elif source=="twelvedata_fx" and signal.market_type==MarketType.FOREX:
            from app.data.twelvedata import TwelveDataForex
            adapter=TwelveDataForex()
            batch=await adapter.fetch_candles(signal.symbol,"15m",outputsize=1000,completed_only=True,now=current)
        else:
            repository.record_market_status(source=source or "unknown",symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",reason="No matching supported data adapter for the signal's original provider.",now=current)
            return signal
        if not batch.candles:
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",reason="Provider returned no completed candles.",now=current)
            return repository.get_signal(signal_id)
        latest=batch.candles[-1]
        if (latest.close_time>current or latest.received_at>current or current-latest.close_time>timedelta(minutes=45) or current-latest.received_at>timedelta(minutes=45)):
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="stale",as_of=latest.close_time,received_at=latest.received_at,reason="latest provider candle is stale or future-dated",now=current)
            return repository.get_signal(signal_id)
        replay_candles=[candle for candle in batch.candles if candle.open_time>=signal.created_at]
        has_provider_gap=any(gap>=signal.created_at for gap in batch.missing_intervals) or _has_data_gap(replay_candles,signal.market_type)
        if has_provider_gap:
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",as_of=latest.close_time,received_at=latest.received_at,reason="candle history has gaps; lifecycle outcome is ambiguous",now=current)
            return repository.get_signal(signal_id)
        if any(not candle.is_closed or candle.source!=source or candle.symbol!=signal.symbol or candle.market_type!=signal.market_type or candle.timeframe!="15m" or int(candle.open_time.timestamp())%900 for candle in batch.candles):
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",as_of=latest.close_time,received_at=latest.received_at,reason="provider returned an invalid or inconsistent completed candle",now=current)
            return repository.get_signal(signal_id)
        if batch.candles[0].open_time>signal.created_at:
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",as_of=latest.close_time,received_at=latest.received_at,reason="provider history does not cover the signal lifetime",now=current)
            return repository.get_signal(signal_id)
        for candle in replay_candles:
            repository.evaluate_candle(signal_id,candle,now=current,replay_verified=True)
        repository.expire_due(now=current)
        return repository.get_signal(signal_id)
    except Exception as exc:
        # Keep errors safe: provider exceptions can contain request context.
        repository.record_market_status(source=source or "unknown",symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",reason=type(exc).__name__,now=current)
        return repository.get_signal(signal_id)
    finally:
        if adapter is not None: await adapter.aclose()


async def evaluate_active_market_data(repository: SignalRepository, *, now: datetime | None=None):
    """Fetch one 15m batch per active provider/symbol group and replay it safely."""
    current=now or datetime.now(timezone.utc)
    groups={}
    for signal in repository.active_signals():
        if signal.direction.value == "WAIT":
            continue
        key=(signal.data_sources.get("15m"),signal.market_type,signal.symbol)
        groups.setdefault(key,[]).append(signal)
    for (source,market_type,symbol),signals in groups.items():
        adapter=None
        try:
            if source=="binance_spot" and market_type==MarketType.CRYPTO:
                from app.data.binance import BinanceMarketData
                adapter=BinanceMarketData()
                batch=await adapter.fetch_klines(symbol,"15m",limit=1000,completed_only=True,now=current)
            elif source=="twelvedata_fx" and market_type==MarketType.FOREX:
                from app.data.twelvedata import TwelveDataForex
                adapter=TwelveDataForex()
                batch=await adapter.fetch_candles(symbol,"15m",outputsize=1000,completed_only=True,now=current)
            else:
                batch=None
            for signal in signals:
                if batch is None:
                    repository.record_market_status(source=source or "unknown",symbol=symbol,market_type=market_type,timeframe="15m",availability="unavailable",reason="No matching supported data adapter for the signal's original provider.",now=current)
                else:
                    await evaluate_latest_market_data(signal.signal_id,repository,now=current,batch_override=batch)
        except Exception as exc:
            for signal in signals:
                repository.record_market_status(source=source or "unknown",symbol=symbol,market_type=market_type,timeframe="15m",availability="unavailable",reason=type(exc).__name__,now=current)
        finally:
            if adapter is not None:
                await adapter.aclose()
