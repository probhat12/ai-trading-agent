import asyncio
from datetime import datetime, timezone
from app.data.instrument_registry import InstrumentRegistry
from app.models.instruments import Availability

NOW=datetime(2026,1,1,tzinfo=timezone.utc)

class StubJSON:
    def __init__(self, responses): self.responses=responses; self.calls=[]
    async def get_json(self,url,*,params,headers=None):
        self.calls.append((url,params,headers))
        key=next((k for k in self.responses if k in url),None)
        if key is None: raise AssertionError(url)
        value=self.responses[key]
        if isinstance(value,Exception): raise value
        return value


def test_top_rank_sort_and_cache():
    async def run():
        client=StubJSON({"coins/markets":[
            {"id":"coin-b","symbol":"dup","name":"B","market_cap_rank":2,"market_cap":20},
            {"id":"coin-a","symbol":"DUP","name":"A","market_cap_rank":1,"market_cap":30,"current_price":3,"total_volume":4,"price_change_percentage_24h":5},
        ]})
        registry=InstrumentRegistry(http_client=client)
        first=await registry.crypto_top(now=NOW)
        second=await registry.crypto_top(now=NOW)
        assert [i.instrument_id for i in first]==["coingecko:coin-a","coingecko:coin-b"]
        assert first[0].market_cap==30 and first[0].current_price==3 and first[0].volume_24h==4
        assert first[0].availability==Availability.DISCOVERABLE
        assert len(client.calls)==1 and second==first
    asyncio.run(run())


def test_search_preserves_duplicate_symbols_and_coin_ids():
    async def run():
        registry=InstrumentRegistry(http_client=StubJSON({"search":{"coins":[
            {"id":"one","name":"Coin One","symbol":"dup","market_cap_rank":7},
            {"id":"two","name":"Coin Two","symbol":"DUP","market_cap_rank":9},
        ]} }))
        results=await registry.crypto_search("dup",now=NOW)
        assert [x.instrument_id for x in results]==["coingecko:one","coingecko:two"]
        assert {x.symbol for x in results}=={"DUP"}
    asyncio.run(run())


def test_resolution_requires_exact_coin_id_and_binance_trading_pair():
    async def run():
        client=StubJSON({
            "coins/coin-id/tickers":{"tickers":[
                {"coin_id":"other-id","base":"ABC","target":"USDT","market":{"identifier":"binance"}},
                {"coin_id":"coin-id","base":"ABC","target":"USDT","market":{"identifier":"binance"}},
            ]},
            "exchangeInfo":{"symbols":[{"symbol":"ABCUSDT","status":"TRADING","isSpotTradingAllowed":True}]},
        })
        result=await InstrumentRegistry(http_client=client).resolve_crypto("coin-id",now=NOW)
        assert result.availability==Availability.SUPPORTED
        assert result.provider_symbol=="ABC/USDT" and result.market_data_available
    asyncio.run(run())


def test_unsupported_pair_never_claims_market_data():
    async def run():
        client=StubJSON({
            "coins/no-market/tickers":{"tickers":[{"coin_id":"no-market","base":"XYZ","target":"USDT","market":{"identifier":"binance"}}]},
            "exchangeInfo":{"symbols":[]},
        })
        result=await InstrumentRegistry(http_client=client).resolve_crypto("no-market",now=NOW)
        assert result.availability==Availability.UNSUPPORTED
        assert result.market_data_available is False and result.provider_symbol is None
    asyncio.run(run())


def test_forex_catalogue_is_distinct_from_market_data_access():
    async def run():
        registry=InstrumentRegistry(http_client=StubJSON({"forex_pairs":{"data":[{"symbol":"EUR/USD"}]}}),twelvedata_api_key="test")
        result=await registry.forex_catalogue(now=NOW)
        assert len(result)>=6 and result[0].availability==Availability.DISCOVERABLE
        assert result[0].market_data_available is False
        assert all(x.instrument_id.startswith("forex:") for x in result)
    asyncio.run(run())


def test_commodity_catalogue_entries_are_catalogue_only():
    async def run():
        registry=InstrumentRegistry(http_client=StubJSON({"commodities":{"data":[
            {"name":"Gold","symbol":"XAU/USD"},{"name":"WTI Crude Oil","symbol":"WTI"},
            {"name":"Silver","symbol":"XAG/USD"},{"name":"Platinum","symbol":"XPT/USD"},
            {"name":"Palladium","symbol":"XPD/USD"},{"name":"Natural Gas","symbol":"NG"},{"name":"Copper","symbol":"HG1"},
        ]}}),twelvedata_api_key="test")
        results=await registry.commodities_catalogue(now=NOW)
        assert len(results)==7
        assert all(x.availability==Availability.CATALOGUE_ONLY and not x.market_data_available for x in results)
        assert sum(x.asset_class.value=="metals" for x in results)==4
    asyncio.run(run())


def test_top_serves_last_good_snapshot_and_marks_stale_after_twelve_hours():
    async def run():
        client=StubJSON({"coins/markets":[{"id":"cached","symbol":"c","name":"Cached","market_cap_rank":1}]})
        registry=InstrumentRegistry(http_client=client)
        await registry.crypto_top(now=NOW)
        client.responses["coins/markets"]=RuntimeError("offline")
        result=await registry.crypto_top(now=NOW.replace(hour=14))
        assert result[0].availability==Availability.STALE
        assert result[0].availability_reason and "older than 12 hours" in result[0].availability_reason
    asyncio.run(run())


def test_metals_remain_visible_without_credentials_but_unavailable():
    async def run():
        results=await InstrumentRegistry(http_client=StubJSON({})).commodities_catalogue(now=NOW)
        assert [(x.name,x.symbol) for x in results]==[("Gold","XAU/USD"),("Silver","XAG/USD")]
        assert all(x.availability==Availability.UNAVAILABLE and not x.market_data_available for x in results)
    asyncio.run(run())


def test_search_returns_discovery_data_without_blocking_market_enrichment():
    async def run():
        registry=InstrumentRegistry(http_client=StubJSON({
            "search":{"coins":[{"id":"outside-top","name":"Outside","symbol":"out","market_cap_rank":150}]},
            "coins/markets":[{"id":"outside-top","symbol":"out","name":"Outside","market_cap_rank":150,"market_cap":987,"current_price":2.5}],
        }))
        result=await registry.crypto_search("outside",now=NOW)
        assert result[0].rank == 150 and result[0].market_cap is None and result[0].current_price is None
    asyncio.run(run())


def test_search_does_not_wait_for_optional_market_enrichment():
    async def run():
        client = StubJSON({"search": {"coins": [{"id": "bitcoin", "name": "Bitcoin", "symbol": "btc"}]}})
        results = await InstrumentRegistry(http_client=client).crypto_search("btc", now=NOW)
        assert len(results) == 1
        assert results[0].current_price is None and results[0].data_status == "unavailable"
        assert [call[0] for call in client.calls] == ["https://api.coingecko.com/api/v3/search"]
    asyncio.run(run())


def test_concurrent_reads_of_same_cache_key_share_one_provider_call():
    async def run():
        calls = []
        started = asyncio.Event()
        release = asyncio.Event()

        class SlowClient:
            async def get_json(self, url, *, params, headers=None):
                calls.append(url)
                started.set()
                await release.wait()
                return {"symbols": [{"symbol": "XAUTUSDT", "status": "TRADING",
                                     "isSpotTradingAllowed": True}]}

        registry = InstrumentRegistry(http_client=SlowClient())
        first = asyncio.create_task(registry.binance_spot_symbols(now=NOW))
        second = asyncio.create_task(registry.tokenized_metals(now=NOW))
        await started.wait()
        await asyncio.sleep(0.01)
        release.set()
        listed, metals = await asyncio.gather(first, second)
        assert len(calls) == 1
        assert "XAUTUSDT" in listed
        assert metals[0].provider_symbol == "XAUT/USDT"
    asyncio.run(run())
