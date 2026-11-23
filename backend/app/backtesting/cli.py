"""Fetch a bounded public historical range and emit a reproducible JSON report."""
from __future__ import annotations
import argparse, asyncio, json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from app.backtesting.engine import BacktestConfig, BacktestDataset, CostModel, evaluate_backtest
from app.data.binance import BinanceMarketData
from app.data.twelvedata import TwelveDataForex
from app.models.market import MarketType, timeframe_delta
from app.strategies.engine import StrategyConfig


def _date(value):
    parsed=datetime.fromisoformat(value.replace("Z","+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamps must include a UTC offset")
    return parsed.astimezone(timezone.utc)

async def _run(args):
    start,end=args.start,args.end
    if start>=end: raise ValueError("--start must be before --end")
    strategy=StrategyConfig(use_5m_entry_refinement=args.use_5m)
    warmup=max(timedelta(hours=strategy.minimum_bars),timedelta(minutes=15*strategy.minimum_bars),timedelta(minutes=5*strategy.minimum_bars) if args.use_5m else timedelta(0))
    fetch_start=start-warmup
    market=MarketType(args.market)
    if market==MarketType.CRYPTO:
        adapter=BinanceMarketData()
        try:
            hourly=await adapter.fetch_historical_klines(args.symbol,"1h",fetch_start,end)
            fifteen=await adapter.fetch_historical_klines(args.symbol,"15m",fetch_start,end)
            five=await adapter.fetch_historical_klines(args.symbol,"5m",fetch_start,end) if args.use_5m else None
        finally: await adapter.aclose()
    else:
        adapter=TwelveDataForex()
        try:
            hourly=await adapter.fetch_historical_candles(args.symbol,"1h",fetch_start,end)
            fifteen=await adapter.fetch_historical_candles(args.symbol,"15m",fetch_start,end)
            five=await adapter.fetch_historical_candles(args.symbol,"5m",fetch_start,end) if args.use_5m else None
        finally: await adapter.aclose()
    dataset=BacktestDataset(args.symbol,market,hourly,fifteen,five,args.instrument_id)
    config=BacktestConfig(strategy=strategy,crypto_costs=CostModel(args.crypto_fee_bps,args.crypto_spread_bps,args.crypto_slippage_bps),forex_costs=CostModel(args.forex_fee_bps,args.forex_spread_bps,args.forex_slippage_bps),walk_forward_folds=args.walk_forward_folds,history_bars=max(500,strategy.minimum_bars))
    report=evaluate_backtest(dataset,config,start=start,end=end)
    output=Path(args.output);output.parent.mkdir(parents=True,exist_ok=True)
    snapshot=output.with_name(output.stem+".candles.json")
    snapshot.write_text(json.dumps(dataset.snapshot_dict(),indent=2,sort_keys=True)+"\n",encoding="utf-8")
    report.snapshot_file=snapshot.name
    output.write_text(report.to_json()+"\n",encoding="utf-8")
    print(report.summary_text());print(f"JSON report: {output}");print(f"Input candle snapshot: {snapshot}")

def main():
    parser=argparse.ArgumentParser(description="Run a hypothetical, cost-aware backtest of the unchanged Stage 3 strategy.")
    parser.add_argument("--market",choices=("crypto","forex"),required=True)
    parser.add_argument("--symbol",required=True,help="e.g. BTC/USDT or EUR/USD")
    parser.add_argument("--instrument-id",default=None)
    parser.add_argument("--start",type=_date,required=True,help="UTC-aware ISO timestamp, inclusive")
    parser.add_argument("--end",type=_date,required=True,help="UTC-aware ISO timestamp, exclusive")
    parser.add_argument("--output",default="backtest-results.json")
    parser.add_argument("--use-5m",action="store_true")
    parser.add_argument("--walk-forward-folds",type=int,default=3)
    parser.add_argument("--crypto-fee-bps",type=float,default=10.0)
    parser.add_argument("--crypto-spread-bps",type=float,default=2.0)
    parser.add_argument("--crypto-slippage-bps",type=float,default=5.0)
    parser.add_argument("--forex-fee-bps",type=float,default=0.0)
    parser.add_argument("--forex-spread-bps",type=float,default=1.0)
    parser.add_argument("--forex-slippage-bps",type=float,default=0.5)
    args=parser.parse_args()
    asyncio.run(_run(args))

if __name__=="__main__": main()
