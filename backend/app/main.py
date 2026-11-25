"""Instrument discovery, signal history, lifecycle and notification API."""
from contextlib import asynccontextmanager
import asyncio
import os
from datetime import datetime, timezone
from fastapi import FastAPI, HTTPException, Query
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from app.auth import AuthenticationRepository
from app.auth_api import (AuthenticationMiddleware, auth_database_path, router as auth_router,
                          validate_origin_configuration)
from app.data.instrument_registry import InstrumentRegistry
from app.data.binance_snapshots import BinanceSpotSnapshots
from app.data.market_snapshots import MarketSnapshotRepository, MarketSnapshotService, MAX_INSTRUMENTS
from app.models.instruments import AssetClass
from app.signals.models import Decision, SignalCreate, SignalStatus
from app.signals.repository import SignalRepository
from app.signals.service import evaluate_latest_market_data
from app.notifications.telegram import TelegramNotifier
from app.signals.scheduler import SignalScheduler
from app.news.api import router as news_router
from app.news.models import NewsSettings
from app.news.repository import NewsRepository
from app.news.scheduler import NewsScheduler
from app.whales.api import router as whales_router
from app.whales.models import WhaleSettings
from app.whales.repository import WhaleRepository
from app.whales.service import WhaleService, coverage_notes

@asynccontextmanager
async def lifespan(app: FastAPI):
    news_config_error = None
    try:
        news_settings = NewsSettings.from_env()
    except ValueError:
        news_settings = NewsSettings()
        news_config_error = "InvalidNewsConfiguration"
    whale_config_error = None
    try:
        whale_settings = WhaleSettings.from_env()
    except ValueError:
        whale_settings = WhaleSettings()
        whale_config_error = "InvalidWhaleConfiguration"
    auth_path = auth_database_path()
    signal_path = os.getenv("SIGNAL_DB_PATH", "data/signals.sqlite3")
    if os.path.realpath(auth_path) == os.path.realpath(signal_path):
        raise RuntimeError("AUTH_DB_PATH must be separate from SIGNAL_DB_PATH.")
    app.state.auth = AuthenticationRepository(auth_path)
    app.state.auth.ensure_bootstrap_admin(os.getenv("AUTH_BOOTSTRAP_USERNAME"),
                                         os.getenv("AUTH_BOOTSTRAP_PASSWORD"))
    app.state.registry = InstrumentRegistry()
    app.state.signals = SignalRepository()
    app.state.market_snapshot_repository = MarketSnapshotRepository(app.state.signals.path)
    app.state.market_snapshot_service = MarketSnapshotService(
        app.state.registry, app.state.market_snapshot_repository, BinanceSpotSnapshots())
    app.state.news_settings = news_settings
    app.state.news_startup_error = news_config_error
    try:
        app.state.news_repository = NewsRepository(app.state.signals.path)
    except Exception as exc:
        app.state.news_repository = None
        app.state.news_startup_error = type(exc).__name__
    whale_path = os.getenv("WHALE_DB_PATH", "data/whales.sqlite3")
    if os.path.realpath(whale_path) in {os.path.realpath(auth_path), os.path.realpath(signal_path)}:
        raise RuntimeError("WHALE_DB_PATH must be separate from authentication and signal databases.")
    app.state.whale_settings = whale_settings
    app.state.whale_startup_error = whale_config_error
    try:
        app.state.whale_repository = WhaleRepository(whale_path)
    except Exception as exc:
        app.state.whale_repository = None
        app.state.whale_startup_error = type(exc).__name__
    app.state.whale_service = None
    app.state.whale_task = None
    if whale_settings.enabled and app.state.whale_repository is not None and app.state.whale_startup_error is None:
        try:
            app.state.whale_service = WhaleService(app.state.whale_repository, whale_settings)
            app.state.whale_task = asyncio.create_task(app.state.whale_service.start(), name="whale-intelligence")
        except Exception as exc:
            app.state.whale_service = None
            app.state.whale_startup_error = type(exc).__name__
    app.state.telegram = TelegramNotifier(app.state.signals)
    await app.state.telegram.dispatch_pending()
    app.state.scheduler = None
    app.state.scheduler_task = None
    app.state.news_scheduler = None
    app.state.news_scheduler_task = None
    if os.getenv("SIGNAL_SCHEDULER_ENABLED", "false").casefold() == "true":
        interval = float(os.getenv("SIGNAL_SCHEDULER_INTERVAL_SECONDS", "300"))
        lease = int(os.getenv("SIGNAL_SCHEDULER_LEASE_SECONDS", "180"))
        app.state.scheduler = SignalScheduler(app.state.signals, app.state.telegram, interval_seconds=interval, lease_seconds=lease,
            news_repository=app.state.news_repository, news_settings=app.state.news_settings,
            whale_repository=app.state.whale_repository, whale_settings=app.state.whale_settings)
        app.state.scheduler_task = asyncio.create_task(app.state.scheduler.start(), name="signal-scheduler")
    if news_settings.enabled and app.state.news_repository is not None and app.state.news_startup_error is None:
        try:
            app.state.news_scheduler = NewsScheduler(app.state.news_repository, news_settings)
            app.state.news_scheduler_task = asyncio.create_task(app.state.news_scheduler.start(), name="news-intelligence")
        except Exception as exc:
            app.state.news_scheduler = None
            app.state.news_startup_error = type(exc).__name__
    try:
        yield
    finally:
        if app.state.whale_service is not None:
            await app.state.whale_service.stop()
            try:
                await app.state.whale_task
            except Exception:
                pass
        if app.state.news_scheduler is not None:
            await app.state.news_scheduler.stop()
            try:
                await app.state.news_scheduler_task
            except Exception:
                pass
        if app.state.scheduler is not None:
            await app.state.scheduler.stop()
            await app.state.scheduler_task
        await app.state.telegram.aclose()
        await app.state.market_snapshot_service.aclose()
        await app.state.registry.aclose()

def _trusted_hosts() -> list[str]:
    hosts = [item.strip() for item in os.getenv(
        "APP_TRUSTED_HOSTS", "127.0.0.1,localhost,testserver").split(",") if item.strip()]
    if not hosts or any("*" in host for host in hosts):
        raise RuntimeError("APP_TRUSTED_HOSTS must list exact hostnames; wildcards are forbidden.")
    return hosts


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        if request.url.scheme == "https":
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


CORS_ORIGINS = validate_origin_configuration()
app = FastAPI(title="AI Trading Agent Instrument API", version="1.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(AuthenticationMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_trusted_hosts())
if CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=list(CORS_ORIGINS), allow_credentials=True,
                       allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
                       allow_headers=["Content-Type", "X-CSRF-Token"], max_age=600)
app.include_router(auth_router)
app.include_router(news_router)
app.include_router(whales_router)

@app.get("/health")
def operational_health():
    """Authenticated component status. Provider failures never make backend liveness ambiguous."""
    now = datetime.now(timezone.utc)

    def database_status(repository):
        if repository is None:
            return "unavailable"
        try:
            with repository._db() as db:
                db.execute("SELECT 1").fetchone()
            return "available"
        except Exception:
            return "unavailable"

    databases = {
        "authentication": database_status(getattr(app.state, "auth", None)),
        "signals": database_status(getattr(app.state, "signals", None)),
        "market_snapshots": database_status(getattr(app.state, "market_snapshot_repository", None)),
        "news": database_status(getattr(app.state, "news_repository", None)),
        "whales": database_status(getattr(app.state, "whale_repository", None)),
    }
    backend_status = "healthy" if databases["authentication"] == "available" and databases["signals"] == "available" else "degraded"

    def task_running(task):
        return bool(task is not None and not task.done())

    signal_scheduler = getattr(app.state, "scheduler", None)
    signal_enabled = signal_scheduler is not None
    signal_job = {"enabled": signal_enabled,
                  "running": task_running(getattr(app.state, "scheduler_task", None)),
                  "availability": "disabled" if not signal_enabled else "running" if task_running(getattr(app.state, "scheduler_task", None)) else "unavailable",
                  **(signal_scheduler.monitoring_status() if signal_scheduler else
                     {"last_attempt_at": None, "last_success_at": None, "last_completed_at": None,
                      "last_error_type": None, "cycle_count": 0, "failed_instrument_count": 0,
                      "notification_failure_count": 0, "last_cycle": None})}
    try:
        latest_signals, _ = app.state.signals.list_signals(limit=1)
        last_signal_generation = latest_signals[0].generated_at.isoformat() if latest_signals else None
    except Exception:
        last_signal_generation = None

    news_settings = getattr(app.state, "news_settings", None)
    news_repository = getattr(app.state, "news_repository", None)
    news_task = getattr(app.state, "news_scheduler_task", None)
    if news_repository is not None and news_settings is not None:
        try:
            news_job = news_repository.provider_status(now=now, enabled=news_settings.enabled,
                                                       stale_after_hours=news_settings.stale_after_hours)
        except Exception:
            news_job = {"enabled": news_settings.enabled, "availability": "unavailable",
                        "last_success_at": None, "result_age_seconds": None, "is_stale": True,
                        "last_error_type": "StatusUnavailable"}
    else:
        news_job = {"enabled": bool(news_settings and news_settings.enabled), "availability": "unavailable",
                    "last_success_at": None, "result_age_seconds": None,
                    "is_stale": bool(news_settings and news_settings.enabled),
                    "last_error_type": getattr(app.state, "news_startup_error", None) or "StorageUnavailable"}
    news_job["running"] = task_running(news_task)
    news_job["scheduler_status"] = "disabled" if not news_job["enabled"] else "running" if news_job["running"] else "unavailable"
    if getattr(app.state, "news_startup_error", None):
        news_job["availability"] = "unavailable"
        news_job["last_error_type"] = app.state.news_startup_error

    whale_settings = getattr(app.state, "whale_settings", None)
    whale_repository = getattr(app.state, "whale_repository", None)
    whale_task = getattr(app.state, "whale_task", None)
    if whale_repository is not None and whale_settings is not None:
        try:
            exchanges = [item.model_dump(mode="json") for item in whale_repository.health(
                enabled=whale_settings.enabled,
                notes=coverage_notes(whale_settings))]
            stale_after = whale_settings.refresh_interval_seconds * 3
            for item in exchanges:
                last = datetime.fromisoformat(item["last_success_at"]).astimezone(timezone.utc) if item["last_success_at"] else None
                item["stale_after_seconds"] = stale_after
                item["is_stale"] = bool(whale_settings.enabled and (last is None or (now-last).total_seconds() < 0 or (now-last).total_seconds() > stale_after))
            whale_job = {"enabled": whale_settings.enabled, "running": task_running(whale_task),
                         "scheduler_status": "disabled" if not whale_settings.enabled else "running" if task_running(whale_task) else "unavailable",
                         "availability": "unavailable" if getattr(app.state, "whale_startup_error", None) else "available" if whale_settings.enabled else "disabled",
                         "last_error_type": getattr(app.state, "whale_startup_error", None), "exchanges": exchanges}
            if getattr(app.state, "whale_service", None) is not None:
                whale_job["hyperliquid_stream_status"] = app.state.whale_service.stream_status
                whale_job["hyperliquid_stream_last_connected_at"] = (app.state.whale_service.stream_last_connected_at.isoformat()
                    if app.state.whale_service.stream_last_connected_at else None)
        except Exception:
            whale_job = {"enabled": bool(whale_settings and whale_settings.enabled), "running": task_running(whale_task),
                         "availability": "unavailable", "last_error_type": "StatusUnavailable", "exchanges": []}
    else:
        whale_job = {"enabled": bool(whale_settings and whale_settings.enabled), "running": False,
                     "availability": "unavailable", "last_error_type": getattr(app.state, "whale_startup_error", None) or "StorageUnavailable", "exchanges": []}

    try:
        snapshot_job = app.state.market_snapshot_repository.health_summary(now=now)
    except Exception:
        snapshot_job = {"mode": "on_demand", "status": "unavailable", "last_success_at": None,
                        "last_attempt_at": None, "result_age_seconds": None, "cached_symbol_count": 0,
                        "symbols_with_last_error": 0}
    try:
        market_rows = app.state.signals.market_status(now=now)
        availability = {state: sum(1 for row in market_rows if row["availability"] == state)
                        for state in ("available", "stale", "unavailable")}
    except Exception:
        availability = {"available": 0, "stale": 0, "unavailable": 0}

    return {"checked_at": now.isoformat(), "backend": {"status": backend_status},
            "databases": databases,
            "jobs": {"signals": {**signal_job, "last_signal_generation_at": last_signal_generation},
                     "news": news_job, "whales": whale_job, "market_snapshots": snapshot_job},
            "market_data": {"source_status_counts": availability}}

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

# Signal history uses immutable signal rows and append-only lifecycle events.
class NotificationSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool | None = None
    wait_enabled: bool | None = None

class InvalidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)

@app.post("/signals", status_code=201)
async def create_signal(payload: SignalCreate):
    record=app.state.signals.create_signal(payload)
    # The durable signal and outbox row commit before any network operation.
    delivery=await app.state.telegram.dispatch_pending()
    return {"signal":record.model_dump(mode="json"),"notifications":delivery}

@app.get("/signals/latest")
async def latest_signals(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    records,total=app.state.signals.list_signals(limit=limit,offset=offset)
    return {"items":[x.model_dump(mode="json") for x in records],"limit":limit,"offset":offset,"total":total}

@app.get("/signals")
async def historical_signals(
    limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
    direction: Decision | None = None, status: SignalStatus | None = None,
    symbol: str | None = Query(None,max_length=50), market_type: str | None = Query(None,pattern="^(crypto|forex)$"),
    from_date: datetime | None = Query(None,alias="from"), until: datetime | None = Query(None,alias="until"),
):
    items,total=app.state.signals.list_signals(limit=limit,offset=offset,direction=direction,status=status,symbol=symbol,market_type=market_type,since=from_date,until=until)
    return {"items":[x.model_dump(mode="json") for x in items],"limit":limit,"offset":offset,"total":total}

@app.get("/signals/{signal_id}")
async def signal_detail(signal_id: str):
    record=app.state.signals.get_signal(signal_id)
    if record is None: raise HTTPException(404,"Signal not found.")
    return {"signal":record.model_dump(mode="json"),"events":[e.model_dump(mode="json") for e in app.state.signals.events(signal_id)]}

@app.post("/signals/{signal_id}/evaluate")
async def evaluate_signal(signal_id: str):
    if app.state.signals.get_signal(signal_id) is None: raise HTTPException(404,"Signal not found.")
    record=await evaluate_latest_market_data(signal_id,app.state.signals)
    delivery=await app.state.telegram.dispatch_pending()
    return {"signal":record.model_dump(mode="json"),"notifications":delivery}

@app.post("/signals/{signal_id}/invalidate")
async def invalidate_signal(signal_id: str, payload: InvalidationRequest):
    record=app.state.signals.invalidate(signal_id,payload.reason)
    if record is None: raise HTTPException(404,"Signal not found.")
    delivery=await app.state.telegram.dispatch_pending()
    return {"signal":record.model_dump(mode="json"),"notifications":delivery}

@app.get("/market/status")
async def market_status(source: str | None = None, symbol: str | None = None):
    return {"items":app.state.signals.market_status(source=source,symbol=symbol)}

@app.get("/market/snapshots")
async def market_snapshots(instrument_ids: str = Query(..., min_length=1, max_length=4000)):
    ids=[item.strip() for item in instrument_ids.split(",")]
    if not ids or any(not item for item in ids) or len(ids)>MAX_INSTRUMENTS:
        raise HTTPException(422, f"Provide between 1 and {MAX_INSTRUMENTS} comma-separated instrument IDs.")
    try:
        items=await app.state.market_snapshot_service.get_snapshots(ids)
        return {"items":[item.model_dump(mode="json") for item in items]}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

@app.get("/notifications/settings")
async def get_notification_settings():
    prefs=app.state.signals.notification_settings()
    return {**prefs,"bot_configured":app.state.telegram.token_configured,"chat_configured":app.state.telegram.chat_configured}

@app.patch("/notifications/settings")
async def update_notification_settings(payload: NotificationSettingsUpdate):
    if payload.enabled is None and payload.wait_enabled is None:
        raise HTTPException(400,"Provide at least one notification setting.")
    prefs=app.state.signals.set_notification_settings(enabled=payload.enabled,wait_enabled=payload.wait_enabled)
    return {**prefs,"bot_configured":app.state.telegram.token_configured,"chat_configured":app.state.telegram.chat_configured}

@app.post("/notifications/daily-summary")
async def send_daily_summary():
    today=datetime.now(timezone.utc).date().isoformat()
    queued=app.state.signals.queue_daily_summary(date_key=today,summary=app.state.signals.summary(today))
    result=await app.state.telegram.dispatch_pending()
    return {"date":today,"queued":queued,**result}

@app.post("/notifications/dispatch")
async def dispatch_notifications(limit: int = Query(20,ge=1,le=100)):
    return await app.state.telegram.dispatch_pending(limit=limit)

@app.get("/notifications/outbox")
async def notification_outbox(status: str | None = None, limit: int = Query(50,ge=1,le=100), offset: int = Query(0,ge=0)):
    items,total=app.state.signals.notification_list(status=status,limit=limit,offset=offset)
    return {"items":items,"limit":limit,"offset":offset,"total":total}
