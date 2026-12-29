"""Instrument discovery, signal history, lifecycle and notification API."""
from contextlib import asynccontextmanager
import asyncio
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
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
from app.billing import BillingRepository, BillingService
from app.billing.api import router as billing_router
from app.admin.api import router as admin_router
from app.data.instrument_registry import InstrumentRegistry
from app.data.binance_snapshots import BinanceSpotSnapshots
from app.data.candles import CandleService, DEFAULT_LIMIT, DEFAULT_TIMEFRAME, MAX_LIMIT
from app.data.crypto_universe import CryptoUniverse
from app.data.market_collection import (
    MarketCollectionRepository, MarketCollectionService,
)
from app.data.errors import ProviderError, RateLimitError
from app.data.market_snapshots import MarketSnapshotRepository, MarketSnapshotService, MAX_INSTRUMENTS
from app.data.provider_budget import BudgetExhausted
from app.data.quotes import MAX_QUOTES, QuoteService
from app.data.twelvedata_runtime import MarketClosed, forex_metrics_snapshot
from app.models.instruments import AssetClass
from app.predictions.api import router as predictions_router
from app.predictions.calibration import CALIBRATION
from app.predictions.repository import PredictionRepository
from app.predictions.scheduler import PredictionScheduler
from app.predictions.service import PredictionService
from app.security import RateLimitMiddleware, require_production_rate_limit
from app.signals.models import Decision, SignalCreate, SignalStatus
from app.signals.repository import SignalRepository
from app.signals.service import evaluate_latest_market_data
from app.notifications.telegram import TelegramNotifier
from app.signals.scheduler import SignalScheduler
from app.news.api import router as news_router
from app.perpetuals.api import router as perpetuals_router
from app.perpetuals.service import PerpetualIntelligenceService
from app.news.models import NewsSettings
from app.news.repository import NewsRepository
from app.news.scheduler import NewsScheduler
from app.scheduler_shutdown import *  # noqa: F401,F403
from app.scheduler_shutdown import shutdown_scheduler_task
from app.whales.api import router as whales_router
from app.whales.models import WhaleSettings
from app.whales.repository import WhaleRepository
from app.whales.service import WhaleService, coverage_notes

logger = logging.getLogger(__name__)


def _load_local_env() -> None:
    """Load ignored local flags once, never overriding the process environment."""
    if os.getenv("BANKRUPT_SKIP_LOCAL_ENV") == "1":
        return
    for candidate in (Path(".env"), Path(__file__).resolve().parents[2] / ".env"):
        if not candidate.is_file():
            continue
        try:
            lines = candidate.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        for line in lines:
            text = line.strip()
            if not text or text.startswith("#") or "=" not in text:
                continue
            key, _, value = text.partition("=")
            key, value = key.strip(), value.strip().strip('\"').strip("'")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) and key not in os.environ:
                os.environ[key] = value
        return


_load_local_env()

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
    billing_path = os.getenv("BILLING_DB_PATH", f"{signal_path}.billing.sqlite3")
    if os.path.realpath(billing_path) in {os.path.realpath(auth_path),
                                          os.path.realpath(signal_path)}:
        raise RuntimeError("BILLING_DB_PATH must be separate from AUTH_DB_PATH and SIGNAL_DB_PATH.")
    app.state.billing_repository = BillingRepository(billing_path)
    app.state.billing = BillingService(
        app.state.billing_repository,
        webhook_secret=os.getenv("BILLING_WEBHOOK_SECRET", ""),
        provider_mode=os.getenv("BILLING_PROVIDER_MODE", "sandbox"))
    # Existing workspace accounts predate billing; keep their access as staff.
    # Every account also needs a billing profile so it has a persistent referral
    # code. Admin accounts are provisioned staff; other accounts are self-service.
    for user in app.state.auth.list_users():
        if app.state.billing.repository.profile(user.user_id) is None:
            account_kind = "provisioned" if user.role == "admin" else "self"
            try:
                app.state.billing.create_profile(user.user_id, account_kind, now=None)
            except Exception as exc:  # pragma: no cover - startup must stay alive
                logger.warning("Billing profile for %s was not created: %s", user.user_id,
                               type(exc).__name__)
    app.state.registry = InstrumentRegistry()
    app.state.crypto_universe = CryptoUniverse(app.state.registry)
    app.state.signals = SignalRepository()
    # Market collection shares the signal database with its own additive tables.
    # Use the resolved path value instead of assuming every repository exposes .path.
    app.state.market_collection_repository = MarketCollectionRepository(signal_path)
    app.state.market_collection = MarketCollectionService(
        app.state.market_collection_repository)
    # Perpetual discovery is read-only and refreshed on demand; it starts no
    # extra background scheduler and never touches the production signal engine.
    app.state.perpetuals = PerpetualIntelligenceService()
    app.state.candle_service = CandleService(signal_repository=app.state.signals)
    app.state.quote_service = QuoteService()
    # Predictions live in a dedicated sidecar database: no existing table is
    # altered and signal/news/whale history is left untouched.
    app.state.prediction_repository = PredictionRepository(app.state.signals.path)
    app.state.prediction_service = PredictionService(
        app.state.prediction_repository, quote_service=app.state.quote_service,
        universe=app.state.crypto_universe,
        max_concurrency=int(os.getenv("PREDICTION_SCAN_CONCURRENCY", "4")))
    # Prediction automation is opt-in and independent of the signal scheduler.
    # Fresh installations keep it disabled; reads still work on demand.
    app.state.prediction_scheduler_enabled = (
        os.getenv("PREDICTION_SCHEDULER_ENABLED", "false").strip().casefold() == "true")
    app.state.prediction_refresh_interval_seconds = float(
        os.getenv("PREDICTION_REFRESH_INTERVAL_SECONDS", "300"))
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
        app.state.whale_repository = WhaleRepository(
            whale_path, retention_days=whale_settings.retention_days,
            archive_dir=os.getenv("WHALE_ARCHIVE_DIR") or None)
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
    app.state.prediction_scheduler = None
    app.state.prediction_scheduler_task = None
    app.state.news_scheduler = None
    app.state.news_scheduler_task = None
    if os.getenv("SIGNAL_SCHEDULER_ENABLED", "false").casefold() == "true":
        interval = float(os.getenv("SIGNAL_SCHEDULER_INTERVAL_SECONDS", "300"))
        lease = int(os.getenv("SIGNAL_SCHEDULER_LEASE_SECONDS", "180"))
        app.state.scheduler = SignalScheduler(app.state.signals, app.state.telegram, interval_seconds=interval, lease_seconds=lease,
            forex_refresh_seconds=float(os.getenv("FOREX_REFRESH_SECONDS", "1800")),
            news_repository=app.state.news_repository, news_settings=app.state.news_settings,
            whale_repository=app.state.whale_repository, whale_settings=app.state.whale_settings,
            universe=app.state.crypto_universe,
            collection=app.state.market_collection,
            max_concurrency=int(os.getenv("SIGNAL_SCAN_CONCURRENCY", "5")),
            signal_cooldown_seconds=float(os.getenv("SIGNAL_COOLDOWN_SECONDS", "900")),
            prediction_service=(app.state.prediction_service
                                if app.state.prediction_scheduler_enabled else None),
            prediction_interval_seconds=app.state.prediction_refresh_interval_seconds,
            quote_service=app.state.quote_service,
            perpetual_service=app.state.perpetuals,
            perp_track_enabled=os.getenv("PERP_SIGNAL_TRACK_ENABLED", "false").casefold() == "true",
            perp_batch_size=int(os.getenv("PERP_SIGNAL_BATCH_SIZE", "40")))
        logger.info("Signal scheduler enabled: interval=%ss concurrency=%s", interval,
                    os.getenv("SIGNAL_SCAN_CONCURRENCY", "5"))
        app.state.scheduler_task = asyncio.create_task(app.state.scheduler.start(), name="signal-scheduler")
    # Prediction-only collection: when the signal scheduler is intentionally off,
    # the prediction loop can run on its own. It stores predictions and evaluates
    # matured rows only; it never creates a signal or places an order.
    if app.state.prediction_scheduler_enabled and app.state.scheduler is None:
        app.state.prediction_scheduler = PredictionScheduler(
            app.state.prediction_service,
            interval_seconds=app.state.prediction_refresh_interval_seconds)
        app.state.prediction_scheduler_task = asyncio.create_task(
            app.state.prediction_scheduler.start(), name="prediction-scheduler")
        logger.info("Prediction-only scheduler enabled: interval=%ss",
                    app.state.prediction_refresh_interval_seconds)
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
            await shutdown_scheduler_task(
                app.state.news_scheduler_task, app.state.news_scheduler,
                graceful_timeout=float(os.getenv("NEWS_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS", "4")),
                cancel_timeout=float(os.getenv("NEWS_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS", "2")))
        if app.state.prediction_scheduler is not None:
            await shutdown_scheduler_task(
                app.state.prediction_scheduler_task, app.state.prediction_scheduler,
                graceful_timeout=float(os.getenv("PREDICTION_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS", "4")),
                cancel_timeout=float(os.getenv("PREDICTION_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS", "2")))
        if app.state.scheduler is not None:
            await shutdown_scheduler_task(
                app.state.scheduler_task, app.state.scheduler,
                graceful_timeout=float(os.getenv("SIGNAL_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS", "8")),
                cancel_timeout=float(os.getenv("SIGNAL_SCHEDULER_SHUTDOWN_CANCEL_TIMEOUT_SECONDS", "3")))
        await app.state.telegram.aclose()
        await app.state.perpetuals.aclose()
        await app.state.prediction_service.aclose()
        await app.state.market_snapshot_service.aclose()
        await app.state.candle_service.aclose()
        await app.state.quote_service.aclose()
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
require_production_rate_limit()
app = FastAPI(title="AI Trading Agent Instrument API", version="1.0", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(AuthenticationMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=_trusted_hosts())
if CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=list(CORS_ORIGINS), allow_credentials=True,
                       allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
                       allow_headers=["Content-Type", "X-CSRF-Token"], max_age=600)
# Added last so it is the outermost guard and sees unauthenticated traffic too.
app.add_middleware(RateLimitMiddleware)
app.include_router(auth_router)
app.include_router(billing_router)
app.include_router(admin_router)
app.include_router(news_router)
app.include_router(perpetuals_router)
app.include_router(whales_router)
app.include_router(predictions_router)

@app.get("/livez")
def liveness():
    """Unauthenticated liveness probe for load balancers and process monitors.

    It deliberately exposes no component detail or configuration; the
    authenticated ``/health`` endpoint reports per-database and job status.
    """
    return {"status": "ok"}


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
        "billing": database_status(getattr(app.state, "billing_repository", None)),
        "signals": database_status(getattr(app.state, "signals", None)),
        "market_snapshots": database_status(getattr(app.state, "market_snapshot_repository", None)),
        "news": database_status(getattr(app.state, "news_repository", None)),
        "whales": database_status(getattr(app.state, "whale_repository", None)),
        "predictions": database_status(getattr(app.state, "prediction_repository", None)),
        "market_collection": database_status(getattr(app.state, "market_collection_repository", None)),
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
                      "notification_failure_count": 0, "last_cycle": None,
                      "last_scan": None, "last_perp_scan": None, "last_universe": None})}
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
    def _prediction_job():
        service = getattr(app.state, "prediction_service", None)
        repository = getattr(app.state, "prediction_repository", None)
        refresh = getattr(service, "last_refresh", None) if service else None
        horizon_refresh = getattr(service, "last_horizon_refresh", None) if service else None
        horizon_evaluation = getattr(service, "last_horizon_evaluation", None) if service else None
        standalone = getattr(app.state, "prediction_scheduler", None)
        signal_host = getattr(app.state, "scheduler", None)
        flag = bool(getattr(app.state, "prediction_scheduler_enabled", False))
        enabled = bool(flag and service is not None
                       and (standalone is not None or signal_host is not None))
        if enabled and signal_host is not None:
            running = task_running(getattr(app.state, "scheduler_task", None))
        elif enabled and standalone is not None:
            running = task_running(getattr(app.state, "prediction_scheduler_task", None))
        else:
            running = False
        return {"enabled": enabled,
                "availability": "running" if running else "unavailable" if enabled else "disabled",
                "mode": "scheduler+on_demand" if running else "on_demand",
                "refresh_interval_seconds": getattr(
                    app.state, "prediction_refresh_interval_seconds", None),
                "scheduler": (standalone.monitoring_status()
                              if standalone is not None else None),
                "stored": repository.count() if repository is not None else 0,
                "horizon_stored": repository.count_horizons() if repository is not None else 0,
                "last_refresh": refresh,
                "last_horizon_refresh": horizon_refresh,
                "last_horizon_evaluation": horizon_evaluation,
                "calibration_available": bool(CALIBRATION.get("overall")),
                "calibration_generated_at": CALIBRATION.get("generated_at")}

    try:
        market_rows = app.state.signals.market_status(now=now)
        availability = {state: sum(1 for row in market_rows if row["availability"] == state)
                        for state in ("available", "stale", "unavailable")}
    except Exception:
        availability = {"available": 0, "stale": 0, "unavailable": 0}

    try:
        collection_job = app.state.market_collection.status(now=now)
    except Exception:
        collection_job = {"mode": "scheduler", "status": "unavailable",
                          "last_success_at": None, "last_attempt_at": None,
                          "result_age_seconds": None, "collected_count": 0,
                          "partial_count": 0, "stale_count": 0, "failed_count": 0,
                          "unavailable_count": 0, "historical_count": 0,
                          "universe_discovered": 0, "universe_supported": 0,
                          "stale_after_seconds": 900.0, "is_stale": True,
                          "last_error_type": "StatusUnavailable",
                          "last_error_message": None, "categories": {},
                          "affected_categories": [], "status_detail": None}
    collection_job["enabled"] = signal_enabled
    collection_job["running"] = task_running(getattr(app.state, "scheduler_task", None))
    if not signal_enabled:
        collection_job["availability"] = "disabled"
    elif collection_job.get("status") == "unavailable":
        collection_job["availability"] = "unavailable"
    elif collection_job.get("status") == "empty":
        collection_job["availability"] = "degraded" if collection_job["running"] else "unavailable"
    else:
        collection_job["availability"] = collection_job.get("status")

    return {"checked_at": now.isoformat(), "backend": {"status": backend_status},
            "databases": databases,
            "jobs": {"signals": {**signal_job, "last_signal_generation_at": last_signal_generation},
                     "news": news_job, "whales": whale_job, "market_snapshots": snapshot_job,
                     "predictions": _prediction_job(),
                     "market_collection": collection_job},
            "providers": {"twelvedata": forex_metrics_snapshot(now=now)},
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
        if asset_class == AssetClass.METALS:
            results += await registry.tokenized_metals()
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
        elif instrument_id.startswith("binance:"):
            records = await app.state.registry.tokenized_metals()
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
    # The main feed is actionable-only: never surface WAIT, incomplete plans,
    # or rows that are no longer live (stopped, expired or invalidated). The
    # lifecycle sweeper runs only in the scheduler, so a stopped deployment must
    # not present an elapsed setup as the latest actionable signal.
    records,total=app.state.signals.list_signals(limit=limit,offset=offset,actionable_only=True,
        status=SignalStatus.ACTIVE, expires_after=datetime.now(timezone.utc))
    return {"items":[x.model_dump(mode="json") for x in records],"limit":limit,"offset":offset,"total":total}


@app.get("/signals/diagnostics")
async def signal_diagnostics():
    """Aggregate scan coverage and per-condition pass/fail counts."""
    scan = None
    scheduler = getattr(app.state, "scheduler", None)
    if scheduler is not None and scheduler.last_scan is not None:
        scan = scheduler.last_scan
    stored = app.state.signals.latest_scan_diagnostics()
    if scan is None:
        scan = stored
    elif stored is not None:
        scan = {**stored, **scan}
    wait_evaluations = app.state.signals.list_signals(direction=Decision.WAIT, limit=1)[1]
    # Rejection breakdown from the retained per-asset rows. WAIT/rejected rows
    # are evaluations only and are never counted as generated signals.
    reasons: dict[str, int] = {}
    rejected_total = 0
    try:
        retained = app.state.signals.latest_scan_results()
        for item in (retained or {}).get("items", []):
            if item.get("status") != "rejected":
                continue
            rejected_total += 1
            key = item.get("failed_condition") or item.get("reason") or "unspecified"
            reasons[str(key)] = reasons.get(str(key), 0) + 1
    except Exception:
        reasons = {}
    rejection_reasons = [
        {"reason": key, "count": count}
        for key, count in sorted(reasons.items(), key=lambda pair: (-pair[1], pair[0]))
    ]
    return {"scan": scan, "stored_wait_evaluations": wait_evaluations,
            "rejected_rows": rejected_total, "rejection_reasons": rejection_reasons}

SCANNER_MARKETS = {"crypto", "forex", "metals"}
SCANNER_ACTIONABLE = "generated"


@app.get("/scanner")
async def market_scanner(limit: int = Query(300, ge=1, le=1000),
                         market: str | None = Query(None, pattern="^(crypto|forex|metals|all)$")):
    """Latest multi-market scan, per instrument.

    Every row states what the scanner actually observed: an actionable setup, a
    rejected evaluation with its failed condition, or an unavailable instrument
    with the provider reason. Rows are not signals and never fabricate a
    direction or a data source.
    """
    scheduler = getattr(app.state, "scheduler", None)
    scan = scheduler.last_scan if scheduler is not None else None
    stored = app.state.signals.latest_scan_diagnostics()
    if scan is None:
        scan = stored
    elif stored is not None:
        scan = {**stored, **scan}
    retained = app.state.signals.latest_scan_results()
    items = list(retained["items"]) if retained else []
    coverage: dict[str, dict[str, int]] = {
        name: {"instruments": 0, "actionable": 0, "rejected": 0,
               "not_published": 0, "unavailable": 0} for name in sorted(SCANNER_MARKETS)}
    for item in items:
        bucket = coverage.setdefault(item["asset_class"],
                                     {"instruments": 0, "actionable": 0, "rejected": 0,
                                      "not_published": 0, "unavailable": 0})
        bucket["instruments"] += 1
        status = item["status"]
        if status == SCANNER_ACTIONABLE:
            bucket["actionable"] += 1
        elif status == "rejected":
            bucket["rejected"] += 1
        elif status in ("quote_unavailable", "entry_invalidated"):
            bucket["not_published"] += 1
        else:
            bucket["unavailable"] += 1
    if market and market != "all":
        items = [item for item in items if item["asset_class"] == market]
    order = {SCANNER_ACTIONABLE: 0, "rejected": 1}
    items.sort(key=lambda item: (order.get(item["status"], 2), item["symbol"]))
    truncated = len(items) > limit
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "scan": scan,
        "scan_completed_at": (scan or {}).get("completed_at"),
        "scheduler_configured": scheduler is not None,
        "coverage": coverage,
        "items": items[:limit],
        "truncated": truncated,
        "note": ("Scanner rows are analysis results, not trading signals. Only a setup that "
                 "passes every entry condition and live-quote validation is published as a signal."),
    }


@app.get("/signals")
async def historical_signals(
    limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
    direction: Decision | None = None, status: SignalStatus | None = None,
    symbol: str | None = Query(None,max_length=50), market_type: str | None = Query(None,pattern="^(crypto|forex)$"),
    from_date: datetime | None = Query(None,alias="from"), until: datetime | None = Query(None,alias="until"),
    include_wait: bool = Query(False), view: str | None = Query(None, pattern="^(live|history)$"),
):
    items,total=app.state.signals.list_signals(limit=limit,offset=offset,direction=direction,status=status,symbol=symbol,market_type=market_type,since=from_date,until=until,actionable_only=not include_wait,live_only=view=="live",historical_only=view=="history")
    return {"items":[x.model_dump(mode="json") for x in items],"limit":limit,"offset":offset,"total":total}

@app.get("/signals/analytics")
async def signal_analytics():
    """Forward measurement and separately labelled historical baseline."""
    return app.state.signals.analytics()

@app.get("/signals/{signal_id}")
async def signal_detail(signal_id: str):
    record=app.state.signals.get_signal(signal_id)
    if record is None: raise HTTPException(404,"Signal not found.")
    return {"signal":record.model_dump(mode="json"),
            "events":[e.model_dump(mode="json") for e in app.state.signals.events(signal_id)],
            # Present for signals published after live-quote validation existed.
            "publication":app.state.signals.publication(signal_id),
            # Forward measurement records (MFE/MAE and simulated paper state).
            "excursion":app.state.signals.excursion(signal_id),
            "excursion_bars":app.state.signals.excursion_bars(signal_id),
            "paper_observation":app.state.signals.paper_observation(signal_id)}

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

@app.get("/market/collection")
async def market_collection(limit: int = Query(300, ge=1, le=500),
                            market: str | None = Query(None, pattern="^(crypto|forex|metals)$")):
    """Latest collected market metrics derived from scheduler candles."""
    try:
        return await asyncio.to_thread(
            app.state.market_collection.snapshot, limit=limit, market=market)
    except Exception as exc:
        logging.getLogger(__name__).warning(
            "Market collection snapshot failed: %s", type(exc).__name__)
        raise HTTPException(503, "Market collection data is unavailable.") from exc


@app.get("/market/movers")
async def market_movers(limit: int = Query(5, ge=1, le=10)):
    """Top gainers/losers from the mapped top-100 universe (not trade signals)."""
    try:
        await app.state.crypto_universe.refresh()
    except Exception as exc:
        raise HTTPException(503, "The ranked crypto universe is unavailable; no movers are shown.") from exc
    return app.state.crypto_universe.movers(limit=limit)

@app.get("/market/status")
async def market_status(source: str | None = None, symbol: str | None = None):
    return {"items":app.state.signals.market_status(source=source,symbol=symbol)}

@app.get("/market/timeframes")
def candle_timeframes():
    """Timeframes and limits the unified candle service accepts."""
    return app.state.candle_service.timeframe_catalogue()


@app.get("/market/data-sources")
def candle_data_sources():
    """Read-only provider capability and P0 quota status for chart data."""
    return app.state.candle_service.provider_status()


@app.get("/market/candles/{symbol:path}")
async def market_candles(
    symbol: str,
    timeframe: str = DEFAULT_TIMEFRAME,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    market: str | None = Query(None, pattern="^(crypto|forex|auto)$"),
    indicators: bool = True,
    signals: bool = True,
):
    """Normalized OHLCV candles plus aligned indicators and signal markers."""
    try:
        return await app.state.candle_service.get_candles(
            symbol, timeframe=timeframe, start=start, end=end, limit=limit,
            market=market, include_indicators=indicators, include_signals=signals)
    except BudgetExhausted as exc:
        raise HTTPException(429, f"Twelve Data {exc.window} request budget is exhausted.",
                            headers={"Retry-After": str(max(1, int(exc.retry_after)))}) from exc
    except RateLimitError as exc:
        headers = {"Retry-After": str(max(1, int(exc.retry_after)))} if exc.retry_after else None
        raise HTTPException(429, "The market-data provider rate limited the request.",
                            headers=headers) from exc
    except MarketClosed as exc:
        suffix = f" Next open: {exc.next_open_at}." if exc.next_open_at else ""
        raise HTTPException(503, f"{exc}{suffix}") from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(503, f"Market data is temporarily unavailable: {exc}") from exc
    except Exception as exc:
        raise HTTPException(503, "Market data is temporarily unavailable.") from exc


@app.get("/market/quotes")
async def market_quotes(
    symbols: str = Query(..., min_length=1, max_length=4000),
    market: str | None = Query(None, pattern="^(crypto|forex|auto)$"),
):
    """Normalized crypto/forex quotes with explicit freshness per item.

    Provider failures are reported per symbol (``status: unavailable`` or an
    explicitly stale cached value) so a forex quota problem cannot hide live
    crypto quotes in the same request.
    """
    items = [item.strip() for item in symbols.split(",")]
    if not items or any(not item for item in items) or len(items) > MAX_QUOTES:
        raise HTTPException(422, f"Provide between 1 and {MAX_QUOTES} comma-separated symbols.")
    try:
        quotes = await app.state.quote_service.get_quotes(items, market=market)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {"checked_at": datetime.now(timezone.utc).isoformat(),
            "items": [quote.model_dump(mode="json") for quote in quotes]}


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
