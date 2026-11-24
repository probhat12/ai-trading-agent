from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import math
import pytest
from app.backtesting.engine import (BacktestConfig, BacktestDataset, CostModel, SimulatedTrade,
    _apply_costs, _metrics, _json_value, _window_batch, evaluate_backtest, run_backtest)
from app.models.market import CandleBatch, MarketType, OHLCVCandle, normalize_candles, timeframe_delta
from app.strategies.engine import StrategyConfig

BASE=datetime(2026,1,1,tzinfo=timezone.utc)
ANCHOR=BASE+timedelta(days=20)

def series(timeframe,count,end,slope,amplitude,period,*,market=MarketType.CRYPTO,symbol="BTC/USDT",source="binance_spot"):
    step=timeframe_delta(timeframe);start=end-step*count;rows=[]
    for i in range(count):
        price=100+slope*i+amplitude*math.sin(2*math.pi*i/period+1.5)
        previous=100+slope*max(0,i-1)+amplitude*math.sin(2*math.pi*max(0,i-1)/period+1.5)
        opened=start+step*i
        rows.append(OHLCVCandle(symbol=symbol,market_type=market,timeframe=timeframe,open_time=opened,close_time=opened+step,received_at=opened+step+timedelta(minutes=2),source=source,open=previous,high=max(previous,price)+0.15,low=min(previous,price)-0.15,close=price,volume=100+i%7,is_closed=True))
    return normalize_candles(rows,detect_gaps=market==MarketType.CRYPTO)

def dataset(*,symbol="BTC/USDT",market=MarketType.CRYPTO,source="binance_spot"):
    return BacktestDataset(symbol,market,
        series("1h",241,ANCHOR+timedelta(hours=1),0.05,0.1,16,market=market,symbol=symbol,source=source),
        series("15m",242,ANCHOR+timedelta(minutes=30),0.01,0.15,12,market=market,symbol=symbol,source=source),
        instrument_id="coingecko:bitcoin" if market==MarketType.CRYPTO else "forex:EUR-USD")

def test_decisions_are_chronological_and_future_candles_cannot_change_past_signal():
    data=dataset(); start=ANCHOR; end=ANCHOR+timedelta(minutes=1)
    result=run_backtest(data,BacktestConfig(),start=start,end=end)
    changed=list(data.fifteen_minute.candles)
    future_index=next(i for i,c in enumerate(changed) if c.open_time>=ANCHOR+timedelta(minutes=15))
    changed[future_index]=changed[future_index].model_copy(update={"high":999999,"low":1,"close":99999})
    altered=BacktestDataset(data.symbol,data.market_type,data.hourly,CandleBatch(candles=tuple(changed)),instrument_id=data.instrument_id)
    result_future_changed=run_backtest(altered,BacktestConfig(),start=start,end=end)
    assert result.signals[0].decision=="LONG"
    assert result.signals[0].plan==result_future_changed.signals[0].plan
    assert result.signals[0].generated_at==ANCHOR
    assert result.signals[0].providers=={"1h":"binance_spot","15m":"binance_spot"}

def test_unsorted_or_mixed_provider_candles_are_not_silently_combined():
    data=dataset(); rows=list(data.fifteen_minute.candles); rows[10],rows[11]=rows[11],rows[10]
    with pytest.raises(ValueError,match="chronological"):
        run_backtest(BacktestDataset(data.symbol,data.market_type,data.hourly,CandleBatch(candles=tuple(rows))),BacktestConfig(),start=ANCHOR,end=ANCHOR+timedelta(minutes=1))
    mixed=tuple(c.model_copy(update={"source":"other_provider"}) if i==4 else c for i,c in enumerate(data.fifteen_minute.candles))
    with pytest.raises(ValueError,match="mixes providers"):
        BacktestDataset(data.symbol,data.market_type,data.hourly,CandleBatch(candles=mixed)).validate()

def test_stop_target_conflict_uses_stop_and_is_not_credited_as_a_win():
    data=dataset(); bars=list(data.fifteen_minute.candles)
    conflict_index=next(i for i,c in enumerate(bars) if c.open_time==ANCHOR)
    current=bars[conflict_index]
    bars[conflict_index]=OHLCVCandle(symbol=current.symbol,market_type=current.market_type,timeframe="15m",open_time=current.open_time,close_time=current.close_time,received_at=current.received_at,source=current.source,open=current.open,high=150,low=50,close=current.close,volume=current.volume,is_closed=True)
    modified=BacktestDataset(data.symbol,data.market_type,data.hourly,CandleBatch(candles=tuple(bars)),instrument_id=data.instrument_id)
    result=run_backtest(modified,BacktestConfig(),start=ANCHOR,end=ANCHOR+timedelta(minutes=15,seconds=1))
    first=next(signal for signal in result.signals if signal.generated_at==ANCHOR)
    trade=next(trade for trade in result.trades if trade.signal_id==first.signal_id)
    assert first.decision=="LONG" and first.status=="stopped_out"
    assert trade.status=="stopped_out" and trade.net_r<0
    assert result.metrics["winning_trades"]==0 and result.metrics["losing_trades"]==1

def test_fees_spread_and_slippage_reduce_trade_return():
    data=dataset(); bar=data.fifteen_minute.candles[-1]
    trade=SimulatedTrade("t","s","BTC/USDT","crypto","1h+15m","binance_spot","LONG",ANCHOR,ANCHOR+timedelta(days=1),99,101,90,110,120,entry_price=100)
    no_cost=SimulatedTrade(**trade.__dict__);high_cost=SimulatedTrade(**trade.__dict__)
    _apply_costs(no_cost,bar,110,CostModel(0,0,0))
    _apply_costs(high_cost,bar,110,CostModel(10,4,5))
    assert high_cost.fees_quote>0 and high_cost.net_pnl_quote<no_cost.net_pnl_quote

def test_metrics_drawdown_profit_factor_streaks_and_in_sample_oos_walk_forward():
    data=dataset()
    report=evaluate_backtest(data,BacktestConfig(walk_forward_folds=2),start=ANCHOR,end=ANCHOR+timedelta(hours=1))
    machine=report.to_json()
    assert '"hypothetical": true' in machine
    assert report.in_sample.end==report.out_of_sample.start
    assert len(report.walk_forward)==2
    assert report.overall.metrics["total_signals"]>0
    trades=[]
    for index,(ret,r,status) in enumerate(((10,1,"target_reached"),(-5,-0.5,"stopped_out"),(-20,-2,"stopped_out"))):
        trades.append(SimulatedTrade(str(index),str(index),"BTC/USDT","crypto","1h+15m","binance_spot","LONG",BASE+timedelta(minutes=index),BASE+timedelta(days=1),99,101,90,110,120,status=status,entry_price=100,exit_time=BASE+timedelta(days=1,minutes=index),net_pnl_quote=ret,net_return_pct=ret,net_r=r))
    metrics=_metrics([],trades)
    assert metrics["winning_trades"]==1 and metrics["losing_trades"]==2
    assert metrics["win_rate_pct"]==pytest.approx(100/3)
    assert metrics["profit_factor"]==pytest.approx(1/2.5)
    assert metrics["maximum_drawdown_pct"]==pytest.approx(25)
    assert metrics["max_consecutive_losses"]==2

def test_expected_forex_weekend_closures_are_not_reported_as_missing_data():
    start=datetime(2026,1,2,20,tzinfo=timezone.utc) # Friday
    end=datetime(2026,1,5,0,tzinfo=timezone.utc) # Monday
    fx=series("15m",3,end,0.001,0.1,4,market=MarketType.FOREX,symbol="EUR/USD",source="twelvedata_fx")
    left=OHLCVCandle(symbol="EUR/USD",market_type=MarketType.FOREX,timeframe="15m",open_time=start,close_time=start+timedelta(minutes=15),received_at=end,source="twelvedata_fx",open=1.1,high=1.11,low=1.09,close=1.1,is_closed=True)
    # A valid Friday-to-Monday discontinuity is a scheduled FX closure.
    gap_batch=CandleBatch(candles=(left,fx.candles[-1]))
    d=BacktestDataset("EUR/USD",MarketType.FOREX,CandleBatch(candles=()),gap_batch)
    gaps=run_backtest(d,BacktestConfig(),start=start,end=end+timedelta(hours=1)).data_gaps
    assert any(gap["kind"]=="expected_market_closure" for gap in gaps)


def test_optional_five_minute_refinement_is_required_only_when_enabled():
    data=dataset()
    config=BacktestConfig(strategy=StrategyConfig(use_5m_entry_refinement=True))
    result=run_backtest(data,config,start=ANCHOR,end=ANCHOR+timedelta(minutes=1))
    assert result.signals[0].decision=="WAIT"
    assert "5m entry refinement is enabled" in result.signals[0].reasons[0]


def test_dataset_hash_and_candle_snapshot_are_deterministic():
    first=dataset();second=dataset()
    assert first.digest()==second.digest()
    snapshot=first.snapshot_dict()
    assert snapshot["series"]["15m"][0]["source"]=="binance_spot"
    assert snapshot["series"]["15m"][0]["open_time"]


def test_indexed_history_windows_match_original_filtering_at_each_decision():
    from app.backtesting.engine import _IndexedCandleBatch, _window_batch
    data=dataset()
    for original in (data.hourly,data.fifteen_minute):
        indexed=_IndexedCandleBatch.build(original)
        for at in (ANCHOR-timedelta(hours=1),ANCHOR,ANCHOR+timedelta(minutes=15),ANCHOR+timedelta(hours=1)):
            expected=_window_batch(original,original.candles,at,73)
            assert indexed.at(at,73)==expected


def test_cached_evaluation_matches_uncached_signals_trades_and_metrics(monkeypatch):
    import app.backtesting.engine as engine
    data=dataset();config=BacktestConfig(walk_forward_folds=2)
    start=ANCHOR;end=ANCHOR+timedelta(hours=1)
    original=engine.analyze_market
    calls=[]
    def counting_analyze(**kwargs):
        calls.append(kwargs["now"])
        return original(**kwargs)
    monkeypatch.setattr(engine,"analyze_market",counting_analyze)
    cached=evaluate_backtest(data,config,start=start,end=end,cache_analysis=True)
    cached_call_count=len(calls)
    calls.clear()
    uncached=evaluate_backtest(data,config,start=start,end=end,cache_analysis=False)
    assert cached.to_dict()==uncached.to_dict()
    unique_decisions=len({c.close_time for c in data.fifteen_minute.candles if start<=c.close_time<end})
    assert cached_call_count==unique_decisions
    assert len(calls)>cached_call_count

    class OriginalHistory:
        def __init__(self,dataset):
            self.batches={"1h":dataset.hourly,"15m":dataset.fifteen_minute,"5m":dataset.five_minute}
        def window(self,timeframe,at,limit):
            batch=self.batches[timeframe]
            return _window_batch(batch,batch.candles,at,limit) if batch is not None else None
    reference_history=OriginalHistory(data)
    split=start+(end-start)*config.in_sample_fraction
    reference_runs=[
        run_backtest(data,config,start=start,end=end,_history=reference_history),
        run_backtest(data,config,start=start,end=split,_history=reference_history),
        run_backtest(data,config,start=split,end=end,_history=reference_history),
    ]
    span=end-split
    for index in range(config.walk_forward_folds):
        fold_start=split+span*index/config.walk_forward_folds
        fold_end=split+span*(index+1)/config.walk_forward_folds
        reference_runs.append(run_backtest(data,config,start=fold_start,end=fold_end,_history=reference_history))
    optimized_runs=[cached.overall,cached.in_sample,cached.out_of_sample,*cached.walk_forward]
    assert [_json_value(asdict(run)) for run in reference_runs]==[_json_value(asdict(run)) for run in optimized_runs]


def test_progress_reports_named_phases_and_fold_numbers():
    data=dataset();events=[]
    evaluate_backtest(data,BacktestConfig(walk_forward_folds=2),start=ANCHOR,
                      end=ANCHOR+timedelta(hours=1),progress=lambda *event:events.append(event))
    phases={event[0] for event in events}
    assert phases=={"overall","in-sample","out-of-sample","walk-forward fold 1/2","walk-forward fold 2/2"}
    for phase in phases:
        values=[(done,total) for name,done,total in events if name==phase]
        assert values[0][0]==0 and values[-1][0]==values[-1][1]


def test_indicator_snapshots_are_reused_only_for_identical_validated_windows(monkeypatch):
    import app.strategies.engine as strategy
    from app.backtesting.engine import _BacktestHistory, _analyze_at
    data=dataset();history=_BacktestHistory(data);cache={};calls=[]
    original=strategy.analyze_candles
    def counting(batch,*,minimum_bars):
        calls.append(batch.candles[-1].timeframe)
        return original(batch,minimum_bars=minimum_bars)
    monkeypatch.setattr(strategy,"analyze_candles",counting)
    cached_first=_analyze_at(data,BacktestConfig(),ANCHOR,history,cache)
    cached_second=_analyze_at(data,BacktestConfig(),ANCHOR+timedelta(minutes=15),history,cache)
    assert len(calls)==3 # hourly window reused, new 15m window still calculated
    assert cached_first==_analyze_at(data,BacktestConfig(),ANCHOR,history)
    assert cached_second==_analyze_at(data,BacktestConfig(),ANCHOR+timedelta(minutes=15),history)


def test_indicator_cache_has_a_fixed_memory_bound():
    from app.backtesting.engine import _BacktestHistory, _analyze_at
    data=dataset();history=_BacktestHistory(data)
    cache={("old-window",i):None for i in range(64)}
    _analyze_at(data,BacktestConfig(),ANCHOR,history,cache)
    assert len(cache)==64
