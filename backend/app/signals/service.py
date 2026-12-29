"""Signal orchestration helpers that always obtain lifecycle candles from the selected provider."""
from __future__ import annotations
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from app.data.provider_budget import BudgetExhausted
from app.data.twelvedata_runtime import MarketClosed, forex_runtime
from app.models.market import MarketType, timeframe_delta
from app.signals.models import SignalCreate, SignalStatus
from app.signals.repository import SignalRepository

def _perp_sources():
    from app.perpetuals.service import perp_sources
    return perp_sources()

class _PerpBatch:
    """Minimal batch wrapper for perpetual provider candle lists."""

    def __init__(self, candles):
        self.candles = candles
        self.missing_intervals = []
from app.signals.strategy_identity import strategy_identity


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
    identity=strategy_identity(result.strategy_name)
    values={"instrument_id":instrument_id,"symbol":result.symbol,"market_type":result.market_type,"direction":result.direction,"strategy_name":result.strategy_name,"strategy_version":identity["strategy_version"],"strategy_commit":identity["strategy_commit"],"generated_at":result.generated_at,"data_sources":dict(result.data_sources),"data_as_of":dict(result.data_as_of),"data_age_seconds":dict(result.data_age_seconds),"indicators":{key:asdict(snapshot) for key,snapshot in result.indicators.items()},"reasons":result.reasons,"invalidation_conditions":result.invalidation_conditions,"timeframe":",".join(result.data_as_of) or "1h,15m"}
    if plan is not None:
        risk_profile = getattr(plan, "risk_profile", None)
        market_regime = None
        if isinstance(risk_profile, dict):
            market_context = risk_profile.get("market_context")
            if isinstance(market_context, dict):
                market_regime = market_context.get("regime")
        if market_regime is None:
            contextual = getattr(result, "contextual", None)
            context = getattr(contextual, "context", None)
            market_regime = getattr(context, "regime", None)
        values.update(
            entry_low=plan.entry_low, entry_high=plan.entry_high, stop_loss=plan.stop_loss,
            target1=plan.target1, target2=plan.target2, risk_per_unit=plan.risk_per_unit,
            reward_risk=plan.reward_risk, target2_reward_risk=plan.target2_reward_risk,
            target3=getattr(plan, "target3", None),
            target3_reward_risk=getattr(plan, "target3_reward_risk", None),
            stop_explanation=(getattr(plan, "stop_explanation", "") or None),
            market_regime=market_regime,
            risk_profile=risk_profile,
        )
    return SignalCreate.model_validate(values)


def _ceil_minute(value: datetime) -> datetime:
    floored=value.astimezone(timezone.utc).replace(second=0,microsecond=0)
    return floored if floored==value.astimezone(timezone.utc) else floored+timedelta(minutes=1)


def creation_bar_bounds(created_at: datetime) -> tuple[datetime, datetime]:
    """The 15m bar that was still forming when the signal was published."""
    step=int(timeframe_delta("15m").total_seconds())
    epoch=int(created_at.timestamp())
    start=datetime.fromtimestamp(epoch-epoch%step,tz=timezone.utc)
    return start,start+timedelta(seconds=step)


@dataclass(frozen=True)
class PartialWindow:
    """Aggregated price action for the post-publication part of a creation bar."""

    observed_from: datetime
    low: Decimal
    high: Decimal
    close: Decimal
    minute_count: int
    minutes: tuple = ()


def aggregate_post_publication_minutes(*, minutes, start: datetime, close_time: datetime) -> PartialWindow | None:
    """Aggregate only minute bars that opened after publication.

    Callers pass the first full minute after publication as ``start``, so no
    price that traded before the signal existed can enter the window. Returns
    ``None`` when there is no usable minute inside the bar.
    """
    usable=[bar for bar in minutes if bar.open_time>=start and bar.close_time<=close_time]
    if not usable: return None
    return PartialWindow(observed_from=start, low=min(bar.low for bar in usable),
                         high=max(bar.high for bar in usable), close=usable[-1].close,
                         minute_count=len(usable), minutes=tuple(usable))


async def evaluate_creation_bar(signal, repository: SignalRepository, *, now: datetime | None=None) -> None:
    """Evaluate the post-publication remainder of the signal's creation bar once.

    The 15m source only returns completed bars, so the bar containing the
    creation timestamp is otherwise skipped entirely. Rebuilding just its
    post-publication minutes removes that blind spot without look-ahead: every
    minute used opened after ``signal.created_at``.
    """
    if signal is None or signal.status != SignalStatus.ACTIVE or signal.direction.value == "WAIT":
        return
    if repository.creation_candle_checked(signal.signal_id): return
    current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    bar_start,bar_close=creation_bar_bounds(signal.created_at)
    if signal.created_at<=bar_start:
        # The bar began at or after publication: the normal 15m replay covers it.
        repository.mark_creation_candle_checked(signal.signal_id,now=current,method="aligned_bar")
        return
    if current<bar_close:
        # Still forming; retry on a later cycle once a completed bar exists.
        return
    if signal.market_type!=MarketType.CRYPTO or signal.data_sources.get("15m")!="binance_spot":
        repository.mark_creation_candle_checked(signal.signal_id,now=current,method="unsupported_provider",
            detail="Post-publication minute replay is available for Binance Spot crypto only.")
        return
    start=_ceil_minute(signal.created_at)
    if start>=bar_close:
        repository.mark_creation_candle_checked(signal.signal_id,now=current,method="no_post_publication_minutes")
        return
    adapter=None
    try:
        from app.data.binance import BinanceMarketData
        adapter=BinanceMarketData()
        # Request the exact creation-bar window. A recent-bar fetch would miss
        # the bar entirely once the signal is more than a few hours old, which
        # would silently leave the creation-bar blind spot in place.
        batch=await adapter.fetch_historical_klines(signal.symbol,"1m",start,bar_close,now=current)
        expected=start
        while expected<bar_close:
            if expected in batch.missing_intervals:
                # A hole in the provider history could hide a stop touch; never
                # infer an outcome from an incomplete window.
                repository.mark_creation_candle_checked(signal.signal_id,now=current,method="minute_history_gap",
                    detail="Provider 1m history is missing minutes inside the creation bar.")
                return
            expected+=timedelta(minutes=1)
        window=aggregate_post_publication_minutes(minutes=batch.candles,start=start,close_time=bar_close)
        if window is None:
            repository.mark_creation_candle_checked(signal.signal_id,now=current,method="no_post_publication_minutes")
            return
        repository.evaluate_partial_window(signal.signal_id,low=window.low,high=window.high,close=window.close,
            observed_from=window.observed_from,close_time=bar_close,source=signal.data_sources.get("15m"),
            minutes=window.minutes,now=current)
        repository.mark_creation_candle_checked(signal.signal_id,now=current,method="minute_replay",
            detail=f"Evaluated {window.minute_count} post-publication minutes.")
    except (MarketClosed, BudgetExhausted):
        return
    except Exception:
        # Provider problems leave the check pending so a later cycle retries; no
        # lifecycle state is derived from partial data.
        return
    finally:
        if adapter is not None: await adapter.aclose()


async def evaluate_latest_market_data(signal_id: str, repository: SignalRepository, *, now: datetime | None=None, batch_override=None):
    """Fetch or reuse the exact provider series; never fall back to another feed."""
    signal=repository.get_signal(signal_id)
    if signal is None: return None
    current=now or datetime.now(timezone.utc)
    source=signal.data_sources.get("15m")
    batch=None; adapter=None; funding_provider=None
    try:
        if batch_override is not None:
            batch=batch_override
        elif source=="binance_spot" and signal.market_type==MarketType.CRYPTO:
            from app.data.binance import BinanceMarketData
            adapter=BinanceMarketData()
            batch=await adapter.fetch_klines(signal.symbol,"15m",limit=1000,completed_only=True,now=current)
        elif source=="twelvedata_fx" and signal.market_type==MarketType.FOREX:
            # Same shared governor as the scheduler: cache, market-hours gate and
            # the centralized Twelve Data budget apply to lifecycle replay too.
            adapter=forex_runtime()
            batch=await adapter.fetch_candles(signal.symbol,"15m",outputsize=1000,completed_only=True,now=current)
        elif source in _perp_sources() and signal.market_type==MarketType.CRYPTO:
            from app.perpetuals.service import perp_provider_for_source
            provider=perp_provider_for_source(source)
            if provider is None:
                batch=None
            else:
                native=signal.indicators.get("native_symbol") or signal.symbol.replace("/", "")
                rows=await provider.fetch_candles(native, "15m", limit=1000)
                mapped=[c.model_copy(update={"symbol": signal.symbol}) for c in rows]
                batch=_PerpBatch(mapped)
                adapter=None
                funding_provider=provider
        else:
            repository.record_market_status(source=source or "unknown",symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",reason="No matching supported data adapter for the signal's original provider.",now=current)
            return signal
        if batch is None:
            repository.record_market_status(source=source or "unknown",symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",reason="Perpetual provider is unavailable for the signal's source.",now=current)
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
            missing=[gap for gap in batch.missing_intervals if gap>=signal.created_at]
            gap_start=min(missing) if missing else (replay_candles[0].open_time if replay_candles else signal.created_at)
            repository.record_excursion_gap(signal_id,missing_from=gap_start,missing_to=latest.close_time,reason="provider candle history has gaps; no price interpolated",now=current)
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",as_of=latest.close_time,received_at=latest.received_at,reason="candle history has gaps; lifecycle outcome is ambiguous",now=current)
            return repository.get_signal(signal_id)
        if any(not candle.is_closed or candle.source!=source or candle.symbol!=signal.symbol or candle.market_type!=signal.market_type or candle.timeframe!="15m" or int(candle.open_time.timestamp())%900 for candle in batch.candles):
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",as_of=latest.close_time,received_at=latest.received_at,reason="provider returned an invalid or inconsistent completed candle",now=current)
            return repository.get_signal(signal_id)
        if batch.candles[0].open_time>signal.created_at:
            repository.record_excursion_gap(signal_id,missing_from=signal.created_at,missing_to=batch.candles[0].open_time,reason="provider history does not cover the signal lifetime; no price interpolated",now=current)
            repository.record_market_status(source=source,symbol=signal.symbol,market_type=signal.market_type,timeframe="15m",availability="unavailable",as_of=latest.close_time,received_at=latest.received_at,reason="provider history does not cover the signal lifetime",now=current)
            return repository.get_signal(signal_id)
        # The bar that was forming at publication is outside the completed 15m
        # replay; rebuild its post-publication minutes before the later bars so
        # the event order stays chronological.
        await evaluate_creation_bar(signal,repository,now=current)
        for candle in replay_candles:
            repository.evaluate_candle(signal_id,candle,now=current,replay_verified=True)
        if funding_provider is not None:
            try:
                await record_perpetual_funding(repository, signal_id, funding_provider, now=current)
            except Exception:
                pass
        repository.expire_due(now=current)
        return repository.get_signal(signal_id)
    except (MarketClosed, BudgetExhausted):
        # Expected outcomes, not provider failures: no request was made, so the
        # signal is left untouched and no misleading "unavailable" row is written.
        return signal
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
    # Include recently closed signals inside their observation window so
    # post-stop target touches and TP2/TP3 excursions can still be recorded.
    # Their lifecycle status is never changed.
    observed=list(repository.active_signals())
    seen={signal.signal_id for signal in observed}
    try:
        for signal in repository.signals_under_excursion_observation(now=current):
            if signal.signal_id not in seen:
                observed.append(signal); seen.add(signal.signal_id)
    except Exception:
        pass
    for signal in observed:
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
                adapter=forex_runtime()
                batch=await adapter.fetch_candles(symbol,"15m",outputsize=1000,completed_only=True,now=current)
            elif source in _perp_sources() and market_type==MarketType.CRYPTO:
                from app.perpetuals.service import perp_provider_for_source
                provider=perp_provider_for_source(source)
                if provider is None:
                    batch=None
                else:
                    native=signals[0].indicators.get("native_symbol") or symbol.replace("/", "")
                    rows=await provider.fetch_candles(native, "15m", limit=1000)
                    mapped=[c.model_copy(update={"symbol": symbol}) for c in rows]
                    batch=_PerpBatch(mapped)
                adapter=None
            else:
                batch=None
            for signal in signals:
                if batch is None:
                    repository.record_market_status(source=source or "unknown",symbol=symbol,market_type=market_type,timeframe="15m",availability="unavailable",reason="No matching supported data adapter for the signal's original provider.",now=current)
                else:
                    await evaluate_latest_market_data(signal.signal_id,repository,now=current,batch_override=batch)
        except (MarketClosed, BudgetExhausted):
            # No request was made (closed session or spent budget); nothing to record.
            continue
        except Exception as exc:
            for signal in signals:
                repository.record_market_status(source=source or "unknown",symbol=symbol,market_type=market_type,timeframe="15m",availability="unavailable",reason=type(exc).__name__,now=current)
        finally:
            if adapter is not None:
                await adapter.aclose()


async def record_perpetual_funding(repository, signal_id, provider, *, now=None, limit=100):
    """Fetch exchange funding history and record actual payments for a signal."""
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    signal = repository.get_signal(signal_id)
    if signal is None:
        return []
    native = signal.indicators.get("native_symbol") or signal.symbol.replace("/", "")
    fetch = getattr(provider, "fetch_funding_history", None)
    if not callable(fetch):
        return []
    try:
        rows = await fetch(native, limit=limit)
    except Exception:
        return []
    exchange = getattr(provider, "exchange", None)
    exchange_value = exchange.value if hasattr(exchange, "value") else exchange
    source = signal.data_sources.get("15m")
    recorded = []
    for row in rows or []:
        occurred = row.get("timestamp")
        if not isinstance(occurred, datetime):
            continue
        occurred = occurred.astimezone(timezone.utc)
        if occurred < signal.created_at or occurred > signal.expires_at:
            continue
        rate = row.get("rate")
        payment_r = None
        paper = repository.paper_observation(signal_id)
        if paper is not None and rate is not None:
            entry = paper.get("entry_price")
            risk = paper.get("initial_risk_distance")
            if entry is not None and risk:
                payment_r = float(rate) * float(entry) / float(risk)
        repository.record_funding_payment(
            signal_id,
            occurred_at=occurred,
            rate=rate,
            mark_price=row.get("mark_price"),
            payment_r=payment_r,
            exchange=exchange_value,
            source=source,
            actual=True,
            now=current,
        )
        recorded.append(occurred)
    return recorded
