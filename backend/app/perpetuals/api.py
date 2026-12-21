"""Read-only perpetual-futures discovery and derivatives API endpoints."""
from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/perpetuals", tags=["perpetual intelligence"])


def _service(request: Request):
    service = getattr(request.app.state, "perpetuals", None)
    if service is None:
        raise HTTPException(503, "Perpetual market intelligence is unavailable.")
    return service


@router.get("/exchanges")
async def exchanges(request: Request):
    service = _service(request)
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "items": [item.model_dump(mode="json") for item in service.provider_health()],
        "note": ("Public market-data endpoints only. No exchange credentials, account access, "
                 "order placement or automated trading."),
    }


@router.get("/contracts")
async def contracts(
    request: Request,
    exchange: str | None = Query(None, pattern="^(binance|bybit|okx|hyperliquid)$"),
    underlying: str | None = Query(None, max_length=50),
    eligible_only: bool = False,
    limit: int = Query(200, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    try:
        return await _service(request).contracts(
            exchange=exchange, underlying=underlying, eligible_only=eligible_only,
            limit=limit, offset=offset)
    except Exception as exc:
        raise HTTPException(503, "Perpetual contract discovery is temporarily unavailable.") from exc


@router.get("/movers")
async def movers(request: Request, limit: int = Query(10, ge=1, le=50)):
    try:
        return await _service(request).rankings(limit=limit)
    except Exception as exc:
        raise HTTPException(503, "Perpetual rankings are temporarily unavailable.") from exc


@router.get("/compare")
async def compare(request: Request, underlying: str | None = Query(None, max_length=50)):
    try:
        return await _service(request).compare(underlying)
    except Exception as exc:
        raise HTTPException(503, "Cross-exchange comparison is temporarily unavailable.") from exc


@router.get("/contracts/{contract_id:path}")
async def contract_detail(request: Request, contract_id: str,
                          explanation: bool = True):
    try:
        return await _service(request).contract_detail(contract_id, include_explanation=explanation)
    except KeyError as exc:
        raise HTTPException(404, "Perpetual contract was not discovered from a configured exchange.") from exc
    except Exception as exc:
        raise HTTPException(503, "Perpetual contract detail is temporarily unavailable.") from exc


@router.get("/candidates/{contract_id:path}")
async def candidate(
    request: Request, contract_id: str,
    equity: float | None = Query(None, gt=0, le=100_000_000),
    risk_percent: float | None = Query(None, gt=0, le=100),
):
    try:
        assessment = await _service(request).candidate(
            contract_id, equity=equity, risk_percent=risk_percent)
        return assessment.model_dump(mode="json")
    except KeyError as exc:
        raise HTTPException(404, "Perpetual contract was not discovered from a configured exchange.") from exc
    except Exception as exc:
        raise HTTPException(503, "Perpetual opportunity assessment is temporarily unavailable.") from exc


@router.post("/candidates/{contract_id:path}/publish", status_code=201)
async def publish_candidate(
    request: Request, contract_id: str,
    equity: float | None = Query(None, gt=0, le=100_000_000),
    risk_percent: float | None = Query(None, gt=0, le=100),
):
    """Publish a qualified perpetual assessment as a signal (staging opt-in)."""
    if os.getenv("PERP_SIGNAL_PUBLISHING_ENABLED", "false").casefold() != "true":
        raise HTTPException(403, "Perpetual signal publishing is disabled.")
    repository = getattr(request.app.state, "signals", None)
    if repository is None:
        raise HTTPException(503, "Signal storage is unavailable.")
    try:
        result = await _service(request).publish_candidate(
            contract_id, repository, equity=equity, risk_percent=risk_percent)
    except KeyError as exc:
        raise HTTPException(404, "Perpetual contract was not discovered from a configured exchange.") from exc
    except Exception as exc:
        raise HTTPException(503, "Perpetual opportunity assessment is temporarily unavailable.") from exc
    if not result.get("published"):
        status = 409 if result.get("existing_signal_id") else (
            422 if result.get("direction") in ("LONG", "SHORT") else 409)
        return JSONResponse(status_code=status, content={
            "published": False,
            "direction": result.get("direction"),
            "reason": result.get("reason"),
            "existing_signal_id": result.get("existing_signal_id"),
        })
    return {
        "published": True,
        "signal": result["signal"].model_dump(mode="json"),
        "research_only_assessment": result["assessment"].research_only,
    }
