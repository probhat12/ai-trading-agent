import asyncio
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.data.binance import BinanceMarketData, parse_binance_kline
from app.data.errors import ProviderError, RateLimitError, StaleDataError
from app.data.http import AsyncJSONClient


NOW = datetime(2026, 1, 1, 0, 2, tzinfo=timezone.utc)


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def row(open_time: datetime):
    return [ms(open_time), "100", "110", "90", "105", "12", ms(open_time + timedelta(minutes=1)) - 1]


class StubJSON:
    def __init__(self, response):
        self.response = response
        self.params = None

    async def get_json(self, url, *, params, headers=None):
        self.params = params
        return self.response



def test_binance_parser_and_incomplete_bar():
    candle = parse_binance_kline(row(NOW - timedelta(minutes=1)), symbol="BTC/USDT", timeframe="1m", received_at=NOW)
    assert candle.is_closed
    assert candle.source == "binance_spot"
    assert candle.volume == 12
    open_candle = parse_binance_kline(row(NOW), symbol="BTC/USDT", timeframe="1m", received_at=NOW)
    assert not open_candle.is_closed


def test_rest_filters_unfinished_deduplicates_and_reports_missing():
    async def run():
        stub = StubJSON([row(NOW - timedelta(minutes=3)), row(NOW - timedelta(minutes=1)), row(NOW)])
        adapter = BinanceMarketData(http_client=stub, base_url="https://unit.invalid")
        batch = await adapter.fetch_klines("BTC/USDT", "1m", now=NOW)
        assert len(batch.candles) == 2
        assert batch.missing_intervals == (NOW - timedelta(minutes=2),)
        assert stub.params["symbol"] == "BTCUSDT"
    asyncio.run(run())


def test_rest_rejects_stale_and_bad_payload():
    async def run():
        adapter = BinanceMarketData(http_client=StubJSON([row(NOW - timedelta(hours=1))]))
        with pytest.raises(StaleDataError):
            await adapter.fetch_klines("BTCUSDT", "1m", now=NOW, max_age=timedelta(minutes=2))
        bad = BinanceMarketData(http_client=StubJSON({"error": "bad"}))
        with pytest.raises(ProviderError):
            await bad.fetch_klines("BTCUSDT", "1m", now=NOW)
    asyncio.run(run())


def test_bad_symbol_rejected_before_request():
    adapter = BinanceMarketData(http_client=StubJSON([]))
    with pytest.raises(ValueError):
        asyncio.run(adapter.fetch_klines("../../order", "1m"))


def test_http_retries_rate_limit_and_surfaces_exhaustion():
    async def run():
        calls = 0
        def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(429, headers={"Retry-After": "0"}, json={"msg": "slow"})
            return httpx.Response(200, json={"ok": True})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        helper = AsyncJSONClient(client=client, max_retries=1)
        assert await helper.get_json("https://unit.invalid", params={}) == {"ok": True}
        await client.aclose()

        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "0"})))
        helper = AsyncJSONClient(client=client, max_retries=0)
        with pytest.raises(RateLimitError):
            await helper.get_json("https://unit.invalid", params={})
        await client.aclose()
    asyncio.run(run())


def test_http_retries_transient_network_error():
    async def run():
        calls = 0
        def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise httpx.ConnectError("temporary network failure", request=request)
            return httpx.Response(200, json={"ok": True})
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        helper = AsyncJSONClient(client=client, max_retries=1)
        assert await helper.get_json("https://unit.invalid", params={}) == {"ok": True}
        assert calls == 2
        await client.aclose()
    asyncio.run(run())


def test_http_caps_retry_after_wait(monkeypatch):
    import time as _time
    delays = []
    async def fake_sleep(delay):
        delays.append(delay)
    monkeypatch.setattr("app.data.http.asyncio.sleep", fake_sleep)
    async def run():
        client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "120"})))
        helper = AsyncJSONClient(client=client, max_retries=1, backoff_cap=8.0)
        with pytest.raises(RateLimitError) as exc:
            await helper.get_json("https://unit.invalid", params={})
        assert exc.value.retry_after == 120
        await client.aclose()
    asyncio.run(run())
    assert delays == [8.0]


def test_http_deadline_stops_slow_retries(monkeypatch):
    async def run():
        calls = 0
        def handler(request):
            nonlocal calls
            calls += 1
            raise httpx.ConnectTimeout("slow", request=request)
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        helper = AsyncJSONClient(client=client, max_retries=5, timeout=0.2, deadline_seconds=0.3)
        with pytest.raises(ProviderError):
            await helper.get_json("https://unit.invalid", params={})
        await client.aclose()
        return calls
    assert asyncio.run(run()) <= 2


@pytest.mark.integration
def test_public_binance_data():
    if os.getenv("RUN_MARKET_DATA_INTEGRATION") != "1":
        pytest.skip("set RUN_MARKET_DATA_INTEGRATION=1 to query Binance public data")
    async def checked():
        adapter = BinanceMarketData()
        try:
            batch = await adapter.fetch_klines("BTC/USDT", "1m", limit=3, max_age=timedelta(minutes=5))
            assert batch.candles
        finally:
            await adapter.aclose()
    asyncio.run(checked())


def test_websocket_reconnects_and_yields_partial_candle():
    async def run():
        attempts = 0
        class FakeSocket:
            def __init__(self):
                self.frames = iter([{
                    "stream": "btcusdt@kline_1m",
                    "data": {"s": "BTCUSDT", "k": {
                        "t": ms(NOW), "o": "100", "h": "110", "l": "90", "c": "105", "v": "2", "x": False,
                    }},
                }])
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            def __aiter__(self): return self
            async def __anext__(self):
                try:
                    import json
                    return json.dumps(next(self.frames))
                except StopIteration:
                    raise StopAsyncIteration
        def connect(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary disconnect")
            return FakeSocket()
        adapter = BinanceMarketData(ws_connect=connect, ws_url="wss://unit.invalid/stream")
        stream = adapter.stream_klines(["BTC/USDT"], "1m", initial_backoff=0, max_backoff=0)
        candle = await anext(stream)
        assert attempts == 2
        assert candle.symbol == "BTC/USDT"
        assert candle.is_closed is False
        await stream.aclose()
    asyncio.run(run())


def test_historical_range_pages_and_preserves_gaps_without_synthesizing():
    async def run():
        start=NOW-timedelta(minutes=4); end=NOW
        rows=[row(start),row(start+timedelta(minutes=1)),row(start+timedelta(minutes=3))]
        stub=StubJSON(rows)
        adapter=BinanceMarketData(http_client=stub)
        batch=await adapter.fetch_historical_klines("BTC/USDT","1m",start,end,now=NOW)
        assert len(batch.candles)==3
        assert batch.missing_intervals==(start+timedelta(minutes=2),)
        assert stub.params["startTime"]==ms(start) and stub.params["endTime"]==ms(end)-1
        assert stub.params["limit"]==1000
    asyncio.run(run())


def test_historical_range_requires_valid_aware_bounds():
    adapter=BinanceMarketData(http_client=StubJSON([]))
    with pytest.raises(ValueError,match="timezone-aware"):
        asyncio.run(adapter.fetch_historical_klines("BTC/USDT","1m",datetime(2026,1,1),NOW))


def test_historical_range_paginates_after_one_thousand_rows():
    async def run():
        start=NOW-timedelta(minutes=1002); end=NOW
        pages=[[row(start+timedelta(minutes=i)) for i in range(1000)],[row(start+timedelta(minutes=1000))]]
        class PagedStub:
            def __init__(self): self.calls=[]
            async def get_json(self,url,*,params,headers=None):
                self.calls.append(params);return pages.pop(0)
        stub=PagedStub();adapter=BinanceMarketData(http_client=stub)
        batch=await adapter.fetch_historical_klines("BTC/USDT","1m",start,end,now=NOW)
        assert len(batch.candles)==1001 and len(stub.calls)==2
        assert stub.calls[1]["startTime"]==ms(start+timedelta(minutes=1000))
    asyncio.run(run())
