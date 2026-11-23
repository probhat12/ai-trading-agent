import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app.data.errors import ProviderError, RateLimitError, StaleDataError
from app.data.twelvedata import TwelveDataForex, parse_twelvedata_time

NOW = datetime(2026, 1, 1, 12, 2, tzinfo=timezone.utc)


class StubJSON:
    def __init__(self, response):
        self.response = response
        self.params = None
        self.headers = None

    async def get_json(self, url, *, params, headers=None):
        self.params = params
        self.headers = headers
        return self.response


def values(*times):
    return [{"datetime": time, "open": "1.1", "high": "1.2", "low": "1.0", "close": "1.15"} for time in times]


def test_timezone_naive_provider_timestamp_is_interpreted_as_utc():
    assert parse_twelvedata_time("2026-01-01 12:00:00") == datetime(2026, 1, 1, 12, tzinfo=timezone.utc)


def test_forex_adapter_normalizes_without_inventing_volume_and_excludes_open_bar():
    async def run():
        stub = StubJSON({"values": values("2026-01-01 11:45:00", "2026-01-01 12:00:00")})
        provider = TwelveDataForex("offline-key", http_client=stub)
        batch = await provider.fetch_candles("EUR/USD", "15m", now=NOW)
        assert len(batch.candles) == 1
        candle = batch.candles[0]
        assert candle.symbol == "EUR/USD"
        assert candle.market_type.value == "forex"
        assert candle.volume is None
        assert candle.source == "twelvedata_fx"
        assert candle.is_closed
        assert stub.params["timezone"] == "UTC"
        assert "apikey" not in stub.params
        assert stub.headers["Authorization"] == "apikey offline-key"
    asyncio.run(run())


def test_forex_stale_data_and_provider_error():
    async def run():
        provider = TwelveDataForex("offline-key", http_client=StubJSON({"values": values("2026-01-01 09:00:00")}))
        with pytest.raises(StaleDataError):
            await provider.fetch_candles("EUR/USD", "15m", now=NOW, max_age=timedelta(minutes=5))
        broken = TwelveDataForex("offline-key", http_client=StubJSON({"status": "error", "message": "quota exceeded"}))
        with pytest.raises(ProviderError, match="quota exceeded"):
            await broken.fetch_candles("EUR/USD", now=NOW)
        limited = TwelveDataForex("offline-key", http_client=StubJSON({"code": 429, "message": "credits exhausted", "status": "error"}))
        with pytest.raises(RateLimitError):
            await limited.fetch_candles("EUR/USD", now=NOW)
    asyncio.run(run())


def test_api_key_and_pair_validation():
    with pytest.raises(ValueError, match="TWELVEDATA_API_KEY"):
        TwelveDataForex(api_key="")
    provider = TwelveDataForex("offline-key", http_client=StubJSON({"values": []}))
    with pytest.raises(ValueError):
        asyncio.run(provider.fetch_candles("EUR/USD/JPY"))


@pytest.mark.integration
def test_public_twelvedata_data():
    import os
    if os.getenv("RUN_MARKET_DATA_INTEGRATION") != "1":
        pytest.skip("set RUN_MARKET_DATA_INTEGRATION=1 and TWELVEDATA_API_KEY to query provider")
    key = os.getenv("TWELVEDATA_API_KEY")
    if not key:
        pytest.skip("TWELVEDATA_API_KEY is not set")
    async def run():
        provider = TwelveDataForex(key)
        try:
            batch = await provider.fetch_candles("EUR/USD", "15m", outputsize=3)
            assert batch.candles
        finally:
            await provider.aclose()
    asyncio.run(run())


def test_historical_forex_range_uses_date_bounds_and_filters_exclusive_end():
    async def run():
        start=datetime(2026,1,1,11,45,tzinfo=timezone.utc)
        end=datetime(2026,1,1,12,15,tzinfo=timezone.utc)
        stub=StubJSON({"values":values("2026-01-01 11:30:00","2026-01-01 11:45:00","2026-01-01 12:00:00","2026-01-01 12:15:00")})
        provider=TwelveDataForex("offline-key",http_client=stub)
        batch=await provider.fetch_historical_candles("EUR/USD","15m",start,end,now=datetime(2026,1,1,12,17,tzinfo=timezone.utc))
        assert [item.open_time for item in batch.candles]==[start,end-timedelta(minutes=15)]
        assert stub.params["start_date"]=="2026-01-01 11:45:00"
        assert stub.params["end_date"]=="2026-01-01 12:15:00"
        assert "outputsize" not in stub.params
    asyncio.run(run())
