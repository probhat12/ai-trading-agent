"""Read-only instrument discovery API for future clients."""
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Query
from app.data.instrument_registry import InstrumentRegistry
from app.models.instruments import AssetClass

@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.registry = InstrumentRegistry()
    yield
    await app.state.registry.aclose()

app = FastAPI(title="AI Trading Agent Instrument API", version="1.0", lifespan=lifespan)

@app.get("/instruments/crypto/top")
async def crypto_top(limit: int = Query(100, ge=1, le=100)):
    try: return [x.model_dump(mode="json") for x in (await app.state.registry.crypto_top())[:limit]]
    except Exception as exc: raise HTTPException(503, "CoinGecko catalogue is unavailable and no cached snapshot exists.") from exc

@app.get("/instruments/crypto/search")
async def crypto_search(query: str = Query(min_length=1, max_length=100)):
    try: return [x.model_dump(mode="json") for x in await app.state.registry.crypto_search(query)]
    except Exception as exc: raise HTTPException(503, "CoinGecko search is temporarily unavailable.") from exc

@app.get("/instruments/crypto/{coin_id}/resolution")
async def crypto_resolution(coin_id: str):
    try: return (await app.state.registry.resolve_crypto(coin_id)).model_dump(mode="json")
    except Exception as exc: raise HTTPException(503, "Pair resolution is temporarily unavailable; no pair should be assumed.") from exc

@app.get("/instruments/crypto/{coin_id}/listings")
async def crypto_listings(coin_id: str):
    try: return [x.model_dump(mode="json") for x in await app.state.registry.crypto_listings(coin_id)]
    except Exception as exc: raise HTTPException(503, "Pair listings are temporarily unavailable; no pair should be assumed.") from exc

@app.get("/instruments")
async def instruments(asset_class: AssetClass | None = None, query: str | None = Query(None, max_length=100)):
    registry = app.state.registry
    results=[]
    try:
        if asset_class in (None, AssetClass.CRYPTO):
            results += await (registry.crypto_search(query) if query else registry.crypto_top())
        if asset_class in (None, AssetClass.FOREX): results += await registry.forex_catalogue()
        if asset_class in (None, AssetClass.METALS, AssetClass.COMMODITIES):
            results += await registry.commodities_catalogue()
        if query:
            needle=query.casefold()
            results=[item for item in results if needle in item.name.casefold() or needle in item.symbol.casefold()]
        return [x.model_dump(mode="json") for x in results]
    except Exception as exc: raise HTTPException(503, "Reference catalogue is temporarily unavailable.") from exc

@app.get("/instruments/{instrument_id:path}")
async def instrument_detail(instrument_id: str):
    if instrument_id.startswith("coingecko:"):
        coin_id=instrument_id.split(":",1)[1]
        try: return (await app.state.registry.resolve_crypto(coin_id)).model_dump(mode="json")
        except Exception as exc: raise HTTPException(503, "Pair resolution is temporarily unavailable.") from exc
    try:
        if instrument_id.startswith("forex:"):
            records = await app.state.registry.forex_catalogue()
        elif instrument_id.startswith("twelvedata:"):
            records = await app.state.registry.commodities_catalogue()
        else:
            records = []
        found = next((item for item in records if item.instrument_id == instrument_id), None)
        if found is not None: return found.model_dump(mode="json")
    except Exception as exc:
        raise HTTPException(503, "Instrument reference data is temporarily unavailable.") from exc
    raise HTTPException(404, "Instrument detail is not available for this identifier.")
