"""Chronological, hypothetical backtesting that calls the unchanged Stage 3 strategy."""
from __future__ import annotations
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from bisect import bisect_left, bisect_right
from decimal import Decimal
from enum import StrEnum
from math import isfinite
from statistics import fmean
from typing import Any, Callable
import json
from hashlib import sha256
from app.models.market import CandleBatch, MarketType, OHLCVCandle, timeframe_delta
from app.strategies.engine import AnalysisResult, DecisionDirection, StrategyConfig, analyze_market
from app.strategies.context import ContextFeed
from app.strategies.versions import StrategyVersion
from app.strategies.validation import validate_shared_inputs, validation_wait_result


class BacktestStatus(StrEnum):
    ACTIVE = "active"
    TARGET_REACHED = "target_reached"
    STOPPED_OUT = "stopped_out"
    EXPIRED = "expired"
    WAIT = "wait"
    UNFILLED = "unfilled"
    OPEN_AT_END = "open_at_end"
    UNRESOLVED_DATA_GAP = "unresolved_data_gap"


@dataclass(frozen=True)
class CostModel:
    """Illustrative costs. All rates are basis points, not provider quotes."""
    fee_bps_per_side: float
    spread_bps_round_trip: float
    slippage_bps_per_side: float

    def __post_init__(self):
        if any(not isfinite(value) or value < 0 for value in asdict(self).values()):
            raise ValueError("execution costs must be finite and nonnegative")

    @classmethod
    def crypto_default(cls):
        return cls(fee_bps_per_side=10.0, spread_bps_round_trip=2.0, slippage_bps_per_side=5.0)

    @classmethod
    def forex_default(cls):
        return cls(fee_bps_per_side=0.0, spread_bps_round_trip=1.0, slippage_bps_per_side=0.5)


@dataclass(frozen=True)
class BacktestConfig:
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    crypto_costs: CostModel = field(default_factory=CostModel.crypto_default)
    forex_costs: CostModel = field(default_factory=CostModel.forex_default)
    signal_lifetime: timedelta = timedelta(days=7)
    in_sample_fraction: float = 0.7
    walk_forward_folds: int = 3
    history_bars: int = 500

    def __post_init__(self):
        if self.signal_lifetime <= timedelta(0):
            raise ValueError("signal_lifetime must be positive")
        if not 0.2 <= self.in_sample_fraction <= 0.9:
            raise ValueError("in_sample_fraction must be between 0.2 and 0.9")
        if self.walk_forward_folds < 1 or self.history_bars < self.strategy.minimum_bars:
            raise ValueError("walk_forward_folds must be positive and history_bars must cover strategy warmup")

    def costs_for(self, market: MarketType) -> CostModel:
        return self.crypto_costs if market == MarketType.CRYPTO else self.forex_costs

    def to_dict(self):
        strategy=asdict(self.strategy)
        for key,value in tuple(strategy.items()):
            if isinstance(value,timedelta): strategy[key]=value.total_seconds()
        return {"strategy":strategy,"crypto_costs_bps":asdict(self.crypto_costs),"forex_costs_bps":asdict(self.forex_costs),"signal_lifetime_seconds":self.signal_lifetime.total_seconds(),"in_sample_fraction":self.in_sample_fraction,"walk_forward_folds":self.walk_forward_folds,"history_bars":self.history_bars}


@dataclass(frozen=True)
class BacktestDataset:
    symbol: str
    market_type: MarketType
    hourly: CandleBatch
    fifteen_minute: CandleBatch
    five_minute: CandleBatch | None = None
    instrument_id: str | None = None

    def snapshot_dict(self):
        def serialize(batch):
            if batch is None:
                return None
            return [{"symbol": c.symbol, "market_type": c.market_type.value, "timeframe": c.timeframe,
                     "open_time": c.open_time, "close_time": c.close_time, "received_at": c.received_at,
                     "source": c.source, "open": c.open, "high": c.high, "low": c.low,
                     "close": c.close, "volume": c.volume, "is_closed": c.is_closed}
                    for c in batch.candles]
        return _json_value({"symbol": self.symbol, "market_type": self.market_type,
                            "instrument_id": self.instrument_id,
                            "series": {"1h": serialize(self.hourly), "15m": serialize(self.fifteen_minute),
                                       "5m": serialize(self.five_minute)},
                            "missing_intervals": {"1h": self.hourly.missing_intervals,
                                                   "15m": self.fifteen_minute.missing_intervals,
                                                   "5m": self.five_minute.missing_intervals if self.five_minute else []}})

    def digest(self):
        canonical = json.dumps(self.snapshot_dict(), sort_keys=True, separators=(",", ":"), allow_nan=False)
        return sha256(canonical.encode("utf-8")).hexdigest()

    def validate(self):
        for timeframe,batch in (("1h",self.hourly),("15m",self.fifteen_minute),("5m",self.five_minute)):
            if batch is None: continue
            if batch.duplicate_count:
                raise ValueError(f"{timeframe} input contains duplicate candles")
            seen=set()
            previous=None
            for candle in batch.candles:
                if candle.symbol!=self.symbol or candle.market_type!=self.market_type or candle.timeframe!=timeframe:
                    raise ValueError(f"{timeframe} input contains a different instrument or timeframe")
                if not candle.is_closed:
                    raise ValueError(f"{timeframe} input contains unfinished candles")
                if previous is not None and candle.open_time<=previous:
                    raise ValueError(f"{timeframe} candles are not in chronological order")
                previous=candle.open_time
                seen.add(candle.source)
            if len(seen)>1:
                raise ValueError(f"{timeframe} input mixes providers; load separate backtests per provider")
        if not self.symbol:
            raise ValueError("symbol is required")

    @property
    def providers(self):
        result={}
        for timeframe,batch in (("1h",self.hourly),("15m",self.fifteen_minute),("5m",self.five_minute)):
            if batch and batch.candles:
                result[timeframe]=batch.candles[0].source
        return result

    def metadata(self):
        output={}
        for timeframe,batch in (("1h",self.hourly),("15m",self.fifteen_minute),("5m",self.five_minute)):
            if batch and batch.candles:
                output[timeframe]={"provider":batch.candles[0].source,"candles":len(batch.candles),"first_open_time":batch.candles[0].open_time,"last_close_time":batch.candles[-1].close_time,"downloaded_at":max(c.received_at for c in batch.candles)}
            else:
                output[timeframe]={"provider":None,"candles":0,"first_open_time":None,"last_close_time":None,"downloaded_at":None}
        return output


@dataclass
class BacktestSignal:
    signal_id: str
    instrument_id: str
    symbol: str
    market_type: str
    decision: str
    generated_at: datetime
    providers: dict[str,str]
    timeframes: tuple[str,...]
    reasons: tuple[str,...]
    status: str
    indicator_context: dict[str,Any] = field(default_factory=dict)
    plan: dict[str,float] | None = None

    @property
    def timeframe(self):
        return "+".join(self.timeframes) if self.timeframes else "unknown"


@dataclass
class SimulatedTrade:
    trade_id: str
    signal_id: str
    symbol: str
    market_type: str
    timeframe: str
    provider: str
    direction: str
    signal_time: datetime
    expires_at: datetime
    entry_low: float
    entry_high: float
    stop_loss: float
    target1: float
    target2: float
    status: str = "active"
    entry_time: datetime | None = None
    entry_price: float | None = None
    exit_time: datetime | None = None
    exit_price: float | None = None
    gross_pnl_quote: float | None = None
    fees_quote: float | None = None
    net_pnl_quote: float | None = None
    net_return_pct: float | None = None
    net_r: float | None = None
    exit_reason: str | None = None


@dataclass
class RunResult:
    start: datetime
    end: datetime
    signals: list[BacktestSignal]
    trades: list[SimulatedTrade]
    metrics: dict[str,Any]
    insufficient_periods: list[dict[str,Any]]
    data_gaps: list[dict[str,Any]]


@dataclass
class BacktestReport:
    schema_version: str
    hypothetical: bool
    strategy_name: str
    instrument_id: str
    symbol: str
    market_type: str
    provider_by_timeframe: dict[str,str]
    requested_range: dict[str,datetime]
    available_data: dict[str,dict[str,Any]]
    source_data_sha256: str
    snapshot_file: str | None
    assumptions: dict[str,Any]
    overall: RunResult
    in_sample: RunResult
    out_of_sample: RunResult
    walk_forward: list[RunResult]

    def to_dict(self): return _json_value(asdict(self))
    def to_json(self, *, indent=2): return json.dumps(self.to_dict(),indent=indent,sort_keys=True,allow_nan=False)
    def summary_text(self):
        m=self.overall.metrics
        return (f"HYPOTHETICAL BACKTEST — {self.symbol} ({self.market_type}, {', '.join(self.provider_by_timeframe.values())})\n"
                f"Range: {self.requested_range['start'].isoformat()} to {self.requested_range['end'].isoformat()}\n"
                f"Signals: {m['total_signals']} (LONG {m['long_signals']}, SHORT {m['short_signals']}, WAIT {m['wait_signals']}); "
                f"closed trades: {m['closed_trades']}, wins {m['winning_trades']}, losses {m['losing_trades']}\n"
                f"Win rate: {_fmt(m['win_rate_pct'],'%')}; average net R: {_fmt(m['average_reward_risk'])}; "
                f"profit factor: {_fmt(m['profit_factor'])}; summed un-compounded return: {_fmt(m['net_hypothetical_return_pct'],'%')}; "
                f"max drawdown: {_fmt(m['maximum_drawdown_pct'],'%')}\n"
                "Results are hypothetical, use configured illustrative costs, and are not evidence of future performance.")


def _json_value(value):
    if isinstance(value,Decimal): return float(value)
    if isinstance(value,datetime): return value.astimezone(timezone.utc).isoformat()
    if isinstance(value,timedelta): return value.total_seconds()
    if isinstance(value,StrEnum): return value.value
    if isinstance(value,dict): return {str(k):_json_value(v) for k,v in value.items()}
    if isinstance(value,(list,tuple)): return [_json_value(v) for v in value]
    return value

def _fmt(value,suffix=""):
    return "n/a" if value is None else f"{value:.2f}{suffix}"

def _aware(value,label):
    if value.tzinfo is None or value.utcoffset() is None: raise ValueError(f"{label} must be timezone-aware")
    return value.astimezone(timezone.utc)

def _project(candles,decision_at,limit):
    selected=[c for c in candles if c.close_time<=decision_at][-limit:]
    return tuple(c.model_copy(update={"received_at":c.close_time}) for c in selected)
def _window_batch(original:CandleBatch, candles, decision_at, limit):
    items=_project(candles,decision_at,limit)
    first_open=items[0].open_time if items else decision_at
    missing=tuple(t for t in original.missing_intervals if first_open<=t<decision_at)
    # Items are already validated immutable candles; avoid re-validating them.
    return CandleBatch.model_construct(candles=items,duplicate_count=0,missing_intervals=missing)


@dataclass(frozen=True)
class _IndexedCandleBatch:
    """Historical candle view with simulated receipt times and binary-search windows."""
    batch: CandleBatch
    candles: tuple[OHLCVCandle, ...]
    close_times: tuple[datetime, ...]
    missing_times: tuple[datetime, ...]

    @classmethod
    def build(cls, batch: CandleBatch | None):
        if batch is None:
            return None
        candles=tuple(c.model_copy(update={"received_at": c.close_time}) for c in batch.candles)
        return cls(batch,candles,tuple(c.close_time for c in candles),batch.missing_intervals)

    def at(self, decision_at: datetime, limit: int) -> CandleBatch:
        right=bisect_right(self.close_times,decision_at)
        left=max(0,right-limit)
        items=self.candles[left:right]
        first_open=items[0].open_time if items else decision_at
        missing_left=bisect_left(self.missing_times,first_open)
        missing_right=bisect_left(self.missing_times,decision_at)
        # Items are already validated immutable candles; avoid re-validating them.
        return CandleBatch.model_construct(candles=items,duplicate_count=0,missing_intervals=self.missing_times[missing_left:missing_right])


class _BacktestHistory:
    def __init__(self, dataset: BacktestDataset):
        self.series={"1h":_IndexedCandleBatch.build(dataset.hourly),
                     "15m":_IndexedCandleBatch.build(dataset.fifteen_minute),
                     "5m":_IndexedCandleBatch.build(dataset.five_minute)}

    def window(self, timeframe: str, at: datetime, limit: int):
        indexed=self.series[timeframe]
        return indexed.at(at,limit) if indexed is not None else None

def _gap_kind(previous,current,market):
    step=timeframe_delta(previous.timeframe); gap=current.open_time-previous.open_time
    if gap==step: return None
    if gap<step: return "invalid_overlap"
    if market==MarketType.FOREX and gap>timedelta(hours=12) and gap<=timedelta(hours=60) and any((previous.open_time+step*i).weekday() in (5,6) for i in range(1,int(gap/step))):
        return "expected_market_closure"
    return "unavailable_data_gap"

def _gap_report(dataset,start,end):
    gaps=[]
    for timeframe,batch in (("1h",dataset.hourly),("15m",dataset.fifteen_minute),("5m",dataset.five_minute)):
        if not batch: continue
        for left,right in zip(batch.candles,batch.candles[1:]):
            if right.open_time<start or left.open_time>=end: continue
            kind=_gap_kind(left,right,dataset.market_type)
            if kind:
                step=timeframe_delta(timeframe)
                gaps.append({"timeframe":timeframe,"kind":kind,"from":left.close_time,"to":right.open_time,"missing_intervals":max(0,int((right.open_time-left.open_time)/step)-1)})
        # Preserve provider-supplied explicit missing-interval annotations.
        for missing in batch.missing_intervals:
            if start<=missing<end and not any(g["timeframe"]==timeframe and g.get("from")<=missing<g.get("to") for g in gaps):
                gaps.append({"timeframe":timeframe,"kind":"unavailable_data_gap","from":missing,"to":missing+timeframe_delta(timeframe),"missing_intervals":1})
    return gaps

def _entry_fill(trade:SimulatedTrade,candle:OHLCVCandle):
    if trade.direction=="LONG":
        if float(candle.low)>trade.entry_high: return None
        return min(float(candle.open),trade.entry_high)
    if float(candle.high)<trade.entry_low: return None
    return max(float(candle.open),trade.entry_low)

def _stop_hit(trade,candle):
    return float(candle.low)<=trade.stop_loss if trade.direction=="LONG" else float(candle.high)>=trade.stop_loss

def _target_hit(trade,candle):
    return float(candle.high)>=trade.target1 if trade.direction=="LONG" else float(candle.low)<=trade.target1

def _exit_raw(trade,candle,reason):
    if reason=="stopped_out":
        if trade.direction=="LONG": return min(float(candle.open),trade.stop_loss)
        return max(float(candle.open),trade.stop_loss)
    if reason=="target_reached":
        if trade.direction=="LONG": return max(float(candle.open),trade.target1)
        return min(float(candle.open),trade.target1)
    return float(candle.open)

def _apply_costs(trade,candle,raw_exit,costs):
    assert trade.entry_price is not None
    half_spread=costs.spread_bps_round_trip/2/10_000
    slip=costs.slippage_bps_per_side/10_000
    fee=costs.fee_bps_per_side/10_000
    if trade.direction=="LONG":
        entry=trade.entry_price*(1+half_spread+slip); exit_price=raw_exit*(1-half_spread-slip)
        gross=exit_price-entry
    else:
        entry=trade.entry_price*(1-half_spread-slip); exit_price=raw_exit*(1+half_spread+slip)
        gross=entry-exit_price
    fees=(entry+exit_price)*fee
    net=gross-fees
    risk=(trade.entry_price-trade.stop_loss) if trade.direction=="LONG" else (trade.stop_loss-trade.entry_price)
    trade.exit_time=candle.close_time;trade.exit_price=exit_price;trade.gross_pnl_quote=gross;trade.fees_quote=fees;trade.net_pnl_quote=net
    trade.net_return_pct=(net/entry*100) if entry else None;trade.net_r=(net/risk) if risk>0 else None
    return trade

def _close_trade(trade,candle,reason,costs,raw_exit=None):
    raw_exit=_exit_raw(trade,candle,reason) if raw_exit is None else raw_exit
    _apply_costs(trade,candle,raw_exit,costs)
    trade.status=reason;trade.exit_reason=reason

def _metrics(signals,trades):
    total=len(signals); longs=sum(s.decision=="LONG" for s in signals); shorts=sum(s.decision=="SHORT" for s in signals); waits=sum(s.decision=="WAIT" for s in signals)
    closed=[t for t in trades if t.entry_price is not None and t.status in ("target_reached","stopped_out","expired")]
    winners=[t for t in closed if (t.net_pnl_quote or 0)>0];losers=[t for t in closed if (t.net_pnl_quote or 0)<0]
    positive_r=sum(t.net_r or 0 for t in winners);negative_r=abs(sum(t.net_r or 0 for t in losers))
    net_returns=[t.net_return_pct or 0 for t in sorted(closed,key=lambda x:x.exit_time or x.signal_time)]
    cumulative=100.0;peak=cumulative;max_drawdown=0.0
    for ret in net_returns:
        cumulative+=ret;peak=max(peak,cumulative);max_drawdown=max(max_drawdown,peak-cumulative)
    win_streak=loss_streak=max_win=max_loss=0
    for trade in sorted(closed,key=lambda x:x.exit_time or x.signal_time):
        result=(trade.net_pnl_quote or 0)
        if result>0: win_streak+=1;loss_streak=0;max_win=max(max_win,win_streak)
        elif result<0: loss_streak+=1;win_streak=0;max_loss=max(max_loss,loss_streak)
        else: win_streak=loss_streak=0
    denom=len(winners)+len(losers)
    return {"total_signals":total,"long_signals":longs,"short_signals":shorts,"wait_signals":waits,"closed_trades":len(closed),"winning_trades":len(winners),"losing_trades":len(losers),"breakeven_trades":len(closed)-len(winners)-len(losers),"win_rate_pct":(len(winners)/denom*100 if denom else None),"average_reward_risk":(fmean(t.net_r for t in closed if t.net_r is not None) if any(t.net_r is not None for t in closed) else None),"profit_factor":(positive_r/negative_r if negative_r else None),"net_hypothetical_return_pct":sum(net_returns),"net_hypothetical_r":sum(t.net_r or 0 for t in closed),"maximum_drawdown_pct":max_drawdown,"max_consecutive_wins":max_win,"max_consecutive_losses":max_loss,"open_trades":sum(t.status=="open_at_end" for t in trades),"pending_entries":sum(t.status=="pending_entry" for t in trades),"unfilled_signals":sum(t.status=="unfilled" for t in trades),"unresolved_trades":sum(t.status=="unresolved_data_gap" for t in trades),"target_reached_signals":sum(s.status=="target_reached" for s in signals),"stopped_out_signals":sum(s.status=="stopped_out" for s in signals),"expired_signals":sum(s.status=="expired" for s in signals)}

def _breakdown(signals,trades,attribute):
    values=sorted({getattr(t,attribute) for t in trades} | {getattr(s,attribute) for s in signals})
    return {str(value):_metrics([s for s in signals if getattr(s,attribute)==value],[t for t in trades if getattr(t,attribute)==value]) for value in values}

def _compress_insufficient(rows):
    groups=[]
    for row in rows:
        if groups and groups[-1]["reason"]==row["reason"]:
            groups[-1]["end"]=row["time"];groups[-1]["decisions"]+=1;groups[-1]["last_available_bars"]=row["available_bars"]
        else: groups.append({"start":row["time"],"end":row["time"],"reason":row["reason"],"timeframe":row["timeframe"],"required_bars":row["required_bars"],"first_available_bars":row["available_bars"],"last_available_bars":row["available_bars"],"decisions":1})
    return groups

def _analyze_at(dataset,config,at,history=None,indicator_cache=None,strategy_version=None,context_feed=None):
    if history is None:
        h1=_window_batch(dataset.hourly,dataset.hourly.candles,at,config.history_bars)
        m15=_window_batch(dataset.fifteen_minute,dataset.fifteen_minute.candles,at,config.history_bars)
        five=_window_batch(dataset.five_minute,dataset.five_minute.candles,at,config.history_bars) if config.strategy.use_5m_entry_refinement and dataset.five_minute else None
    else:
        h1=history.window("1h",at,config.history_bars)
        m15=history.window("15m",at,config.history_bars)
        five=history.window("5m",at,config.history_bars) if config.strategy.use_5m_entry_refinement else None
    if strategy_version is None:
        return analyze_market(hourly=h1,fifteen_minute=m15,five_minute=five,config=config.strategy,now=at,indicator_cache=indicator_cache)
    problem=validate_shared_inputs(symbol=dataset.symbol,market_type=dataset.market_type,
                                   hourly=h1,fifteen_minute=m15,five_minute=five,
                                   config=config.strategy,now=at)
    context=() if context_feed is None else context_feed.at(at,dataset.symbol)
    if problem:
        return validation_wait_result(symbol=dataset.symbol,market_type=dataset.market_type,
                                      now=at,reason=problem,
                                      batches={"1h":h1,"15m":m15,"5m":five},
                                      strategy_name=strategy_version.key)
    return strategy_version.analyze(hourly=h1,fifteen_minute=m15,five_minute=five,config=config.strategy,now=at,indicator_cache=indicator_cache,external_context=context)

def run_backtest(dataset:BacktestDataset,config:BacktestConfig,*,start:datetime,end:datetime,
                 _history:_BacktestHistory|None=None,_analysis_cache:dict|None=None,
                 _indicator_cache:dict|None=None,_progress:Callable[[str,int,int],None]|None=None,
                 _phase:str="run",strategy_version:StrategyVersion|None=None,
                 context_feed:ContextFeed|None=None)->RunResult:
    dataset.validate();start=_aware(start,"start");end=_aware(end,"end")
    if start>=end: raise ValueError("start must be before end")
    history=_history or _BacktestHistory(dataset)
    decision_bars=[c for c in dataset.fifteen_minute.candles if start<=c.close_time<end]
    signals=[];trades=[];insufficient=[];previous_bar=None;costs=config.costs_for(dataset.market_type)
    trade_by_signal={}
    total_bars=len(decision_bars);report_stride=max(1,total_bars//10)
    if _progress: _progress(_phase,0,total_bars)
    for bar_index,bar in enumerate(decision_bars,1):
        at=bar.close_time
        if previous_bar is not None:
            gap_kind=_gap_kind(previous_bar,bar,dataset.market_type)
            if gap_kind in ("unavailable_data_gap","invalid_overlap"):
                for trade in trades:
                    if trade.status in ("active","pending_entry"):
                        trade.status="unresolved_data_gap"
                        sig=next((s for s in signals if s.signal_id==trade.signal_id),None)
                        if sig: sig.status="unresolved_data_gap"
        for trade in trades:
            if trade.status not in ("active","pending_entry"): continue
            signal=trade_by_signal[trade.signal_id]
            if bar.open_time<trade.signal_time: continue
            if at>trade.expires_at:
                if trade.status=="active": _close_trade(trade,bar,"expired",costs,raw_exit=float(bar.open) if bar.open_time>=trade.expires_at else float(bar.close))
                else: trade.status="unfilled"
                signal.status="expired"
                continue
            stop_hit=_stop_hit(trade,bar);target_hit=_target_hit(trade,bar)
            if trade.status=="pending_entry":
                fill=_entry_fill(trade,bar)
                if stop_hit:
                    if fill is not None:
                        trade.entry_time=bar.close_time;trade.entry_price=fill
                        _close_trade(trade,bar,"stopped_out",costs)
                    else: trade.status="unfilled"
                    signal.status="stopped_out"
                elif target_hit:
                    # A target touched while entry is pending may have occurred first.
                    trade.status="unfilled";signal.status="target_reached"
                elif fill is not None:
                    trade.entry_time=bar.close_time;trade.entry_price=fill;trade.status="active"
            elif stop_hit:
                _close_trade(trade,bar,"stopped_out",costs)
                signal.status="stopped_out"
            elif target_hit:
                _close_trade(trade,bar,"target_reached",costs)
                signal.status="target_reached"
        if _analysis_cache is not None and at in _analysis_cache:
            result=_analysis_cache[at]
        else:
            result=_analyze_at(dataset,config,at,history,_indicator_cache,strategy_version,context_feed)
            if _analysis_cache is not None: _analysis_cache[at]=result
        signal_id=f"{dataset.symbol}:{at.isoformat()}:{result.direction.value}"
        timeframes=tuple(result.data_as_of.keys())
        plan=asdict(result.plan) if result.plan is not None else None
        indicators={key:asdict(snapshot) for key,snapshot in result.indicators.items()}
        signal=BacktestSignal(signal_id,dataset.instrument_id or f"{dataset.market_type.value}:{dataset.symbol}",dataset.symbol,dataset.market_type.value,result.direction.value,at,dict(result.data_sources),timeframes,tuple(result.reasons),"wait" if result.direction==DecisionDirection.WAIT else "active",indicators,plan)
        signals.append(signal)
        if result.direction==DecisionDirection.WAIT:
            for timeframe in ("1h","15m","5m"):
                prefix=f"Insufficient {timeframe} history"
                reason=next((r for r in result.reasons if r.startswith(prefix)),None)
                if reason:
                    batch={"1h":dataset.hourly,"15m":dataset.fifteen_minute,"5m":dataset.five_minute}[timeframe]
                    available=sum(c.close_time<=at for c in batch.candles) if batch else 0
                    insufficient.append({"time":at,"reason":reason,"timeframe":timeframe,"required_bars":config.strategy.minimum_bars,"available_bars":available})
        elif result.plan is not None:
            trade=SimulatedTrade(signal_id,signal_id,dataset.symbol,dataset.market_type.value,"1h+15m+5m" if config.strategy.use_5m_entry_refinement else "1h+15m",next(iter(result.data_sources.values()),"unknown"),result.direction.value,at,at+config.signal_lifetime,result.plan.entry_low,result.plan.entry_high,result.plan.stop_loss,result.plan.target1,result.plan.target2,status="pending_entry")
            trades.append(trade);trade_by_signal[signal_id]=signal
        previous_bar=bar
        if _progress and (bar_index%report_stride==0 or bar_index==total_bars):
            _progress(_phase,bar_index,total_bars)
    for trade in trades:
        if trade.status in ("active","pending_entry"):
            trade.status="open_at_end" if trade.status=="active" else "pending_entry"
    metrics=_metrics(signals,trades)
    metrics["by_instrument"]=_breakdown(signals,trades,"symbol")
    metrics["by_market"]=_breakdown(signals,trades,"market_type")
    metrics["by_timeframe"]=_breakdown(signals,trades,"timeframe")
    return RunResult(start,end,signals,trades,metrics,_compress_insufficient(insufficient),_gap_report(dataset,start,end))

def evaluate_backtest(dataset:BacktestDataset,config:BacktestConfig,*,start:datetime,end:datetime,
                      progress:Callable[[str,int,int],None]|None=None,cache_analysis:bool=True,
                      strategy_version:StrategyVersion|None=None,context_feed:ContextFeed|None=None)->BacktestReport:
    dataset.validate();start=_aware(start,"start");end=_aware(end,"end")
    if start>=end: raise ValueError("start must be before end")
    history=_BacktestHistory(dataset)
    analysis_cache={} if cache_analysis else None
    indicator_cache={} if cache_analysis else None
    def execute(phase,phase_start,phase_end):
        return run_backtest(dataset,config,start=phase_start,end=phase_end,_history=history,
                            _analysis_cache=analysis_cache,_indicator_cache=indicator_cache,
                            _progress=progress,_phase=phase,strategy_version=strategy_version,
                            context_feed=context_feed)
    overall=execute("overall",start,end)
    split=start+(end-start)*config.in_sample_fraction
    in_sample=execute("in-sample",start,split)
    out_sample=execute("out-of-sample",split,end)
    test_span=end-split;folds=[]
    for index in range(config.walk_forward_folds):
        fold_start=split+test_span*index/config.walk_forward_folds
        fold_end=split+test_span*(index+1)/config.walk_forward_folds
        if fold_start<fold_end: folds.append(execute(f"walk-forward fold {index+1}/{config.walk_forward_folds}",fold_start,fold_end))
    providers=dataset.providers
    strategy_name=("multi_timeframe_trend_confirmation_v1"
                   if strategy_version is None or strategy_version.canonical_baseline
                   else strategy_version.key)
    return BacktestReport("1.0",True,strategy_name,dataset.instrument_id or f"{dataset.market_type.value}:{dataset.symbol}",dataset.symbol,dataset.market_type.value,providers,{"start":start,"end":end},dataset.metadata(),dataset.digest(),None,{"execution_costs_are_illustrative":True,"costs":asdict(config.costs_for(dataset.market_type)),"strategy_config":config.to_dict(),"signal_lifetime_seconds":config.signal_lifetime.total_seconds(),"signal_at":"15m candle close","historical_receipt_assumption":"candles are available at their actual close time; provider historical files do not include original publication time","entry_assumption":"limit at the adverse edge of the strategy entry zone, filled only when a later candle reaches it; favorable opening gaps execute at the available open","exit_assumption":"stop/target gaps execute at candle open when worse than level; fee/spread/slippage charged on both sides","same_candle_rule":"stop takes precedence if stop and target 1 are both touched; a target touch during the entry candle is not credited","return_basis":"one base unit per trade; net return percentages are summed without compounding; quote-currency PnL is not converted across instruments","profit_factor_basis":"net reward/risk multiples","drawdown_basis":"peak-to-trough percentage-point decline of the un-compounded summed return curve","no_rule_optimization":True},overall,in_sample,out_sample,folds)
