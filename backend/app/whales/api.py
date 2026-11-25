"""Authenticated read-only whale intelligence endpoints."""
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
    if service is not None:
        for item in items:
            if item["exchange"] == WhaleExchange.HYPERLIQUID.value:
                item["public_trade_stream_status"] = service.stream_status
                item["public_trade_stream_last_connected_at"] = service.stream_last_connected_at.isoformat() if service.stream_last_connected_at else None
                item["public_trade_stream_error_type"] = service.stream_error_type
    return {"enabled": enabled, "availability": "unavailable" if request.app.state.whale_startup_error else ("available" if enabled else "disabled"),
            "last_error_type": request.app.state.whale_startup_error, "items": items}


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
                    wallet: str | None = Query(None, max_length=160), limit: int = Query(100, ge=1, le=250)):
    return {"items": [x.model_dump(mode="json") for x in _repository(request).list_positions(
        exchange=exchange.value if exchange else None, wallet=wallet, limit=limit)],
        "coverage": "Verified current positions for tracked accounts only; not an exchange-wide ranking."}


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
