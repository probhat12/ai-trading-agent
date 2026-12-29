"""Authenticated read-only whale intelligence endpoints."""
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth_api import require_admin
from .models import WhaleEventKind, WhaleExchange, normalize_wallet, utc_now
from .service import coverage_notes

router = APIRouter(prefix="/whales", tags=["whale intelligence"])


class WalletCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    exchange: WhaleExchange
    address: str = Field(min_length=1, max_length=160)
    label: str | None = Field(default=None, max_length=100)


class WalletUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: bool


def _repository(request: Request):
    repository = request.app.state.whale_repository
    if repository is None:
        raise HTTPException(503, "Whale intelligence storage is unavailable.")
    return repository


@router.get("/health")
async def health(request: Request):
    enabled = request.app.state.whale_settings.enabled
    service = request.app.state.whale_service
    items = [x.model_dump(mode="json") for x in _repository(request).health(
        enabled=enabled, notes=coverage_notes(request.app.state.whale_settings))]
    stale_after_seconds = request.app.state.whale_settings.refresh_interval_seconds * 3
    now = utc_now()
    for item in items:
        last_success = item["last_success_at"]
        last_success_at = datetime.fromisoformat(last_success).astimezone(timezone.utc) if last_success else None
        item["stale_after_seconds"] = stale_after_seconds
        item["is_stale"] = bool(enabled and (last_success_at is None or
            last_success_at < now - timedelta(seconds=stale_after_seconds)))
        if item["exchange"] == WhaleExchange.LIGHTER.value and not request.app.state.whale_settings.lighter_enabled:
            # Paused deliberately: keep the stored cursor and history, stop polling.
            item["enabled"] = False
            item["availability"] = "disabled"
            item["is_stale"] = False
    if service is not None:
        for item in items:
            if item["exchange"] == WhaleExchange.HYPERLIQUID.value:
                item["public_trade_stream_status"] = service.stream_status
                item["public_trade_stream_last_connected_at"] = service.stream_last_connected_at.isoformat() if service.stream_last_connected_at else None
                item["public_trade_stream_error_type"] = service.stream_error_type
    try:
        storage = _repository(request).storage_status(
            max_database_mb=request.app.state.whale_settings.max_database_mb)
    except Exception:
        storage = None
    return {"enabled": enabled, "availability": "unavailable" if request.app.state.whale_startup_error else ("available" if enabled else "disabled"),
            "last_error_type": request.app.state.whale_startup_error, "items": items,
            "min_trade_usd": request.app.state.whale_settings.min_trade_usd,
            "auto_prune": request.app.state.whale_settings.auto_prune, "storage": storage}


@router.get("/events")
async def events(request: Request, exchange: WhaleExchange | None = None, event_kind: WhaleEventKind | None = None,
                 wallet: str | None = Query(None, max_length=160), instrument: str | None = Query(None, max_length=100),
                 alerts_only: bool = False, since: datetime | None = None, until: datetime | None = None,
                 limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    if (since is not None and (since.tzinfo is None or since.utcoffset() is None)) or (until is not None and (until.tzinfo is None or until.utcoffset() is None)):
        raise HTTPException(422, "Time filters must include a timezone.")
    if since and until and since >= until:
        raise HTTPException(422, "since must be earlier than until.")
    items, total = _repository(request).list_events(exchange=exchange.value if exchange else None,
        event_kind=event_kind.value if event_kind else None, wallet=wallet, instrument=instrument,
        alerts_only=alerts_only, since=since, until=until, limit=limit, offset=offset)
    return {"items": [x.model_dump(mode="json") for x in items], "limit": limit, "offset": offset, "total": total}


@router.get("/positions")
async def positions(request: Request, exchange: WhaleExchange | None = None,
                    wallet: str | None = Query(None, max_length=160), limit: int = Query(100, ge=1, le=250),
                    min_notional: float = Query(100_000, ge=0)):
    return {"items": [x.model_dump(mode="json") for x in _repository(request).list_positions(
        exchange=exchange.value if exchange else None, wallet=wallet, limit=limit,
        min_notional=min_notional)],
        "coverage": "Verified current positions for tracked accounts only; not an exchange-wide ranking."}


_LOOKUP_RATE_LIMIT: dict[str, list[float]] = {}


def _lookup_rate_limit(request: Request, key: str, *, limit: int = 30, window_seconds: int = 60):
    now = time.time()
    bucket = _LOOKUP_RATE_LIMIT.setdefault(key, [])
    bucket[:] = [stamp for stamp in bucket if now - stamp < window_seconds]
    if len(bucket) >= limit:
        raise HTTPException(429, "Wallet lookup rate limit exceeded.")
    bucket.append(now)


@router.get("/lookup")
async def lookup(request: Request, exchange: WhaleExchange, address: str = Query(..., min_length=1, max_length=160)):
    settings = request.app.state.whale_settings
    try:
        normalized = normalize_wallet(exchange, address)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    client_host = request.client.host if request.client else "unknown"
    _lookup_rate_limit(request, f"{client_host}:{exchange.value}:{normalized}")
    service = request.app.state.whale_service
    if service is not None:
        adapter = service.hyperliquid if exchange == WhaleExchange.HYPERLIQUID else service.lighter
    else:
        from .adapters import HyperliquidAdapter, LighterAdapter
        adapter = HyperliquidAdapter() if exchange == WhaleExchange.HYPERLIQUID else LighterAdapter()
    try:
        positions = await adapter.lookup_positions(settings=settings, address=normalized, now=utc_now())
    except Exception as exc:
        raise HTTPException(502, type(exc).__name__) from exc
    threshold = settings.min_position_usd
    filtered = [p for p in positions if (p.notional_usd or 0) >= threshold]
    return {"exchange": exchange.value, "wallet": normalized, "positions": [p.model_dump(mode="json") for p in filtered],
            "coverage": "On-demand verified positions from the exchange; not permanently tracked."}


@router.get("/storage")
async def storage(request: Request):
    """Read-only storage footprint, thresholds and the dry-run cleanup plan."""
    repository = _repository(request)
    now = utc_now()
    settings = request.app.state.whale_settings
    return {"status": repository.storage_status(max_database_mb=settings.max_database_mb),
            "cleanup_plan": repository.cleanup_plan(now=now),
            "retention": {"days": settings.retention_days, "auto_prune": settings.auto_prune,
                          "min_trade_usd": settings.min_trade_usd,
                          "archive_dir": repository.archive_dir,
                          "note": "Cleanup is never automatic unless WHALE_AUTO_PRUNE=true; run the maintenance CLI for a verified backup and archive."}}


@router.get("/summaries")
async def summaries(request: Request, exchange: WhaleExchange | None = None,
                     instrument: str | None = Query(None, max_length=100),
                     since: datetime | None = None, limit: int = Query(200, ge=1, le=1000)):
    if since is not None and (since.tzinfo is None or since.utcoffset() is None):
        raise HTTPException(422, "Time filters must include a timezone.")
    items = _repository(request).list_trade_summaries(
        exchange=exchange.value if exchange else None, instrument=instrument, since=since, limit=limit)
    return {"items": items, "limit": limit,
            "note": "Hourly aggregates of public trades below the stored-event threshold; no wallet addresses."}


@router.get("/wallets")
async def wallets(request: Request):
    return {"items": [w.model_dump(mode="json") for w in _repository(request).list_wallets()]}


@router.post("/wallets", status_code=201)
async def add_wallet(payload: WalletCreate, request: Request):
    require_admin(request)
    repository = _repository(request)
    try:
        address = normalize_wallet(payload.exchange, payload.address)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if repository.wallet_by_key(payload.exchange, address):
        raise HTTPException(409, "Wallet is already tracked.")
    if len(repository.list_wallets(active_only=True)) >= request.app.state.whale_settings.max_tracked_wallets:
        raise HTTPException(409, "Tracked wallet limit has been reached.")
    wallet = repository.add_wallet(payload.exchange, address, payload.label, wallet_id=str(uuid4()), now=utc_now())
    return wallet.model_dump(mode="json")


@router.patch("/wallets/{wallet_id}")
async def update_wallet(wallet_id: str, payload: WalletUpdate, request: Request):
    require_admin(request)
    wallet = _repository(request).set_wallet_active(wallet_id, payload.active, now=utc_now())
    if wallet is None:
        raise HTTPException(404, "Tracked wallet not found.")
    return wallet.model_dump(mode="json")
