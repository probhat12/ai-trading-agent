import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

from app.backtesting import cli
from app.backtesting.engine import evaluate_backtest
from test_backtesting import ANCHOR, dataset


class FakeBinanceAdapter:
    def __init__(self, data):
        self.data=data

    async def fetch_historical_klines(self, symbol, timeframe, start, end):
        return self.data.hourly if timeframe=="1h" else self.data.fifteen_minute

    async def aclose(self):
        return None


def test_cli_persists_candles_and_pending_metadata_before_evaluation(tmp_path, monkeypatch):
    data=dataset()
    monkeypatch.setattr(cli,"BinanceMarketData",lambda:FakeBinanceAdapter(data))
    original=evaluate_backtest
    checked=[]
    def evaluate_after_persist(dataset_arg,config,*,start,end,progress=None,cache_analysis=True):
        snapshot=tmp_path/"btc.candles.json"
        metadata=tmp_path/"btc.metadata.json"
        assert snapshot.exists() and metadata.exists()
        saved=json.loads(metadata.read_text())
        assert saved["status"]=="evaluation_pending"
        assert json.loads(snapshot.read_text())["series"]["15m"]
        checked.append(True)
        return original(dataset_arg,config,start=start,end=end,progress=progress,cache_analysis=cache_analysis)
    monkeypatch.setattr(cli,"evaluate_backtest",evaluate_after_persist)
    args=SimpleNamespace(market="crypto",symbol="BTC/USDT",instrument_id=None,
        start=ANCHOR,end=ANCHOR+timedelta(hours=1),use_5m=False,output=str(tmp_path/"btc.json"),
        walk_forward_folds=1,crypto_fee_bps=10.0,crypto_spread_bps=2.0,crypto_slippage_bps=5.0,
        forex_fee_bps=0.0,forex_spread_bps=1.0,forex_slippage_bps=0.5)
    asyncio.run(cli._run(args))
    assert checked==[True]
    assert json.loads((tmp_path/"btc.metadata.json").read_text())["status"]=="complete"
    assert json.loads((tmp_path/"btc.json").read_text())["source_data_sha256"]
