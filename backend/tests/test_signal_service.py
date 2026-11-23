import asyncio
from datetime import timedelta
from app.models.market import CandleBatch
from app.signals.repository import SignalRepository
from app.signals.service import evaluate_latest_market_data
from test_signals import BASE, candle, request


def test_lifecycle_service_fetches_only_original_provider_and_replays_verified_completed_bars(monkeypatch,tmp_path):
    from app.data import binance
    bar=candle(opened=BASE,high=111,received=BASE+timedelta(minutes=16))
    calls=[]
    class FakeBinance:
        async def fetch_klines(self,symbol,timeframe,**kwargs):
            calls.append((symbol,timeframe,kwargs["limit"],kwargs["completed_only"]))
            return CandleBatch(candles=(bar,))
        async def aclose(self): pass
    monkeypatch.setattr(binance,"BinanceMarketData",FakeBinance)
    repo=SignalRepository(tmp_path/"signals.db")
    signal=repo.create_signal(request(),now=BASE)
    updated=asyncio.run(evaluate_latest_market_data(signal.signal_id,repo,now=BASE+timedelta(minutes=16)))
    assert calls==[("BTC/USDT","15m",1000,True)]
    assert updated.status.value=="target_reached"
    assert repo.market_status(source="binance_spot",symbol="BTC/USDT",now=BASE+timedelta(minutes=16))[0]["availability"]=="available"


def test_lifecycle_service_refuses_gap_and_does_not_fail_over_provider(monkeypatch,tmp_path):
    from app.data import binance
    bar=candle(opened=BASE+timedelta(minutes=15),received=BASE+timedelta(minutes=31))
    class FakeBinance:
        async def fetch_klines(self,*args,**kwargs):
            return CandleBatch(candles=(bar,),missing_intervals=(BASE+timedelta(minutes=15),))
        async def aclose(self): pass
    monkeypatch.setattr(binance,"BinanceMarketData",FakeBinance)
    repo=SignalRepository(tmp_path/"signals.db"); signal=repo.create_signal(request(),now=BASE)
    updated=asyncio.run(evaluate_latest_market_data(signal.signal_id,repo,now=BASE+timedelta(minutes=31)))
    assert updated.status.value=="active"
    status=repo.market_status(source="binance_spot",symbol="BTC/USDT",now=BASE+timedelta(minutes=16))[0]
    assert status["availability"]=="unavailable" and "gaps" in status["reason"]


def test_unsupported_original_provider_is_not_substituted(tmp_path):
    repo=SignalRepository(tmp_path/"signals.db")
    signal=repo.create_signal(request().model_copy(update={"data_sources":{"1h":"provider-a","15m":"provider-a"}}),now=BASE)
    result=asyncio.run(evaluate_latest_market_data(signal.signal_id,repo,now=BASE+timedelta(minutes=1)))
    assert result.status.value=="active"
    status=repo.market_status(source="provider-a",symbol="BTC/USDT")[0]
    assert status["availability"]=="unavailable" and "No matching" in status["reason"]
