"""Read-only market prediction endpoints.

Predictions are analysis and are kept separate from actionable signals. When the
store is empty (for example the scheduler is disabled) the overview computes the
BTC/ETH benchmarks once so the page is never blank for lack of a background job.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query, Request

from app.predictions.calibration import CALIBRATION
from app.predictions.evaluation import aggregate_metrics
from app.predictions.horizon import HORIZONS, MODEL_VERSION, STRATEGY_VERSION
from app.predictions.models import HorizonPrediction, MarketPrediction
from app.predictions.service import BENCHMARKS, benchmark_assets

router = APIRouter(prefix="/predictions", tags=["predictions"])
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,10}/[A-Z0-9]{2,10}$")
_DIRECTIONS = ("BULLISH", "BEARISH", "SIDEWAYS", "UNCERTAIN")
_STATUSES = ("pending", "evaluated", "unavailable")


def _normalize_symbol(symbol: str, *, allow_asset: bool = False) -> str:
    normalized = symbol.strip().upper().replace("-", "/")
    if allow_asset and "/" not in normalized and re.fullmatch(r"[A-Z0-9]{2,10}", normalized):
        normalized = f"{normalized}/USDT"
    if not _SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(422, "symbol must be a pair such as BTC/USDT")
    return normalized


def _direction_filter(direction: str | None) -> str | None:
    if direction is None:
        return None
    normalized = direction.strip().upper()
    if normalized not in _DIRECTIONS:
        raise HTTPException(422, f"direction must be one of {', '.join(_DIRECTIONS)}")
    return normalized


def _status_filter(status: str | None) -> str | None:
    if status is None:
        return None
    normalized = status.strip().lower()
    if normalized not in _STATUSES:
        raise HTTPException(422, f"status must be one of {', '.join(_STATUSES)}")
    return normalized


def _horizon_filter(horizon: str | None) -> str | None:
    if horizon is None:
        return None
    if horizon not in HORIZONS:
        raise HTTPException(422, f"horizon must be one of {', '.join(HORIZONS)}")
    return horizon


def _payload(prediction: MarketPrediction) -> dict:
    return prediction.model_dump(mode="json")


def _order_key(prediction: MarketPrediction) -> tuple:
    benchmarks = {asset.symbol: index for index, asset in enumerate(BENCHMARKS)}
    benchmark_position = benchmarks.get(prediction.symbol)
    return (benchmark_position is None, benchmark_position or 0,
            prediction.rank is None, prediction.rank or 10**9, prediction.symbol)


def _horizon_order_key(prediction: HorizonPrediction) -> tuple:
    benchmarks = {asset.symbol: index for index, asset in enumerate(BENCHMARKS)}
    position = benchmarks.get(prediction.symbol)
    return (position is None, position or 0, prediction.symbol,
            HORIZONS.index(prediction.horizon))


@router.get("")
async def prediction_overview(
    request: Request,
    limit: int = Query(100, ge=1, le=100),
):
    """Latest prediction per symbol, with BTC/USDT and ETH/USDT first."""
    repository = request.app.state.prediction_repository
    service = getattr(request.app.state, "prediction_service", None)
    if repository.count() == 0 and service is not None:
        try:
            await service.refresh(benchmark_assets())
        except Exception:
            # An empty store is reported explicitly below; the API stays usable.
            pass
    items = repository.latest_per_symbol(limit=limit)
    items.sort(key=_order_key)
    return {
        "items": [_payload(item) for item in items[:limit]],
        "count": len(items),
        "benchmarks": [asset.symbol for asset in BENCHMARKS],
        "last_updated": (items[0].generated_at.isoformat() if items else None),
        "calibration": {
            "generated_at": CALIBRATION.get("generated_at"),
            "symbols": CALIBRATION.get("symbols", []),
            "available": bool(CALIBRATION.get("overall")),
        },
        "note": ("Directional market analysis over completed Binance Spot candles. "
                 "A prediction is not a trading signal and carries no entry, stop, "
                 "or target."),
    }


@router.get("/horizons")
async def horizon_overview(
    request: Request,
    symbol: str | None = Query(None),
    limit: int = Query(100, ge=1, le=300),
):
    """Latest 1h/4h/24h prediction per symbol, newest decision first."""
    normalized = None
    if symbol is not None:
        normalized = symbol.strip().upper().replace("-", "/")
        if not _SYMBOL_RE.fullmatch(normalized):
            raise HTTPException(422, "symbol must be a pair such as BTC/USDT")
    repository = request.app.state.prediction_repository
    service = getattr(request.app.state, "prediction_service", None)
    try:
        if repository.count_horizons() == 0 and service is not None:
            try:
                await service.refresh_horizons(benchmark_assets())
            except Exception:
                # An empty store is reported explicitly below; the API stays usable.
                pass
        items = repository.latest_horizons(limit=limit * max(1, len(HORIZONS)))
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    if normalized is not None:
        items = [item for item in items if item.symbol == normalized]
    items.sort(key=_horizon_order_key)
    items = items[:limit]
    return {
        "items": [_payload(item) for item in items],
        "count": len(items),
        "symbols": sorted({item.symbol for item in items}),
        "benchmarks": [asset.symbol for asset in BENCHMARKS],
        "horizons": list(HORIZONS),
        "model_version": MODEL_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "probability": {
            "available": False,
            "note": ("structural_score is a bounded conviction score, not a win "
                     "probability. No calibrated_probability is published until a "
                     "forward out-of-sample calibration exists."),
        },
        "note": ("Multi-horizon directional analysis over completed Binance Spot "
                 "candles. A prediction is not a trading signal and carries no "
                 "entry, stop, or target."),
    }


@router.get("/performance")
async def prediction_performance(
    request: Request,
    symbol: str | None = Query(None),
    horizon: str | None = Query(None),
    limit: int = Query(5000, ge=1, le=10000),
):
    """Directional accuracy, confusion matrix and breakdowns for matured calls."""
    normalized = None
    if symbol is not None:
        normalized = symbol.strip().upper().replace("-", "/")
        if not _SYMBOL_RE.fullmatch(normalized):
            raise HTTPException(422, "symbol must be a pair such as BTC/USDT")
    if horizon is not None and horizon not in HORIZONS:
        raise HTTPException(422, f"horizon must be one of {', '.join(HORIZONS)}")
    repository = request.app.state.prediction_repository
    try:
        stored = repository.evaluated_horizons(limit=limit) + repository.pending_horizons(limit=limit)
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    if normalized is not None:
        stored = [item for item in stored if item.symbol == normalized]
    if horizon is not None:
        stored = [item for item in stored if item.horizon == horizon]
    report = aggregate_metrics(stored)
    return {
        "overall": report,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "filters": {"symbol": normalized, "horizon": horizon},
        "model_version": MODEL_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "note": ("Evaluation only covers matured predictions. UNCERTAIN is excluded "
                 "from directional accuracy and structural scores are not "
                 "probabilities."),
    }


@router.get("/latest")
async def latest_horizons(
    request: Request,
    symbol: str | None = Query(None),
    horizon: str | None = Query(None),
    direction: str | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(100, ge=1, le=300),
):
    """Newest matching prediction per (symbol, horizon) with optional filters."""
    normalized = _normalize_symbol(symbol) if symbol is not None else None
    horizon = _horizon_filter(horizon)
    direction = _direction_filter(direction)
    status = _status_filter(status)
    try:
        rows = request.app.state.prediction_repository.query_horizons(
            symbol=normalized, horizon=horizon, direction=direction, status=status,
            limit=limit * max(1, len(HORIZONS)))
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    latest: list[HorizonPrediction] = []
    seen: set[tuple[str, str]] = set()
    for item in rows:
        key = (item.symbol, item.horizon)
        if key in seen:
            continue
        seen.add(key)
        latest.append(item)
        if len(latest) >= limit:
            break
    latest.sort(key=_horizon_order_key)
    return {
        "items": [_payload(item) for item in latest],
        "count": len(latest),
        "symbols": sorted({item.symbol for item in latest}),
        "benchmarks": [asset.symbol for asset in BENCHMARKS],
        "horizons": list(HORIZONS),
        "filters": {"symbol": normalized, "horizon": horizon,
                    "direction": direction, "status": status},
        "model_version": MODEL_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "probability": {
            "available": False,
            "note": ("structural_score is a bounded conviction score, not a win "
                     "probability. No calibrated_probability is published until a "
                     "forward out-of-sample calibration exists."),
        },
        "note": "Predictions are analysis, not trading signals.",
    }


@router.get("/history")
async def prediction_history_filtered(
    request: Request,
    symbol: str | None = Query(None),
    horizon: str | None = Query(None),
    direction: str | None = Query(None),
    status: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """Stored horizon predictions filtered by asset, horizon, direction or status."""
    normalized = _normalize_symbol(symbol) if symbol is not None else None
    horizon = _horizon_filter(horizon)
    direction = _direction_filter(direction)
    status = _status_filter(status)
    try:
        stored = request.app.state.prediction_repository.query_horizons(
            symbol=normalized, horizon=horizon, direction=direction, status=status,
            limit=limit)
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    return {
        "items": [_payload(item) for item in stored],
        "count": len(stored),
        "limit": limit,
        "filters": {"symbol": normalized, "horizon": horizon,
                    "direction": direction, "status": status},
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/accuracy")
async def prediction_accuracy(
    request: Request,
    symbol: str | None = Query(None),
    horizon: str | None = Query(None),
    limit: int = Query(5000, ge=1, le=10000),
):
    """Alias of /performance: directional accuracy for matured predictions only."""
    return await prediction_performance(request, symbol=symbol, horizon=horizon, limit=limit)


@router.get("/status")
async def prediction_status(request: Request):
    """Automation flag and storage counts, without exposing configuration secrets."""
    repository = request.app.state.prediction_repository
    service = getattr(request.app.state, "prediction_service", None)
    try:
        total = repository.count_horizons()
        pending = len(repository.pending_horizons(limit=10000))
        resolved = len(repository.query_horizons(
            status="evaluated", limit=10000)) + len(repository.query_horizons(
            status="unavailable", limit=10000))
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    flag = bool(getattr(request.app.state, "prediction_scheduler_enabled", False))
    standalone = getattr(request.app.state, "prediction_scheduler", None)
    signal_host = getattr(request.app.state, "scheduler", None)
    enabled = bool(flag and (standalone is not None or signal_host is not None))
    if enabled and signal_host is not None:
        task = getattr(request.app.state, "scheduler_task", None)
    elif enabled and standalone is not None:
        task = getattr(request.app.state, "prediction_scheduler_task", None)
    else:
        task = None
    running = bool(task is not None and not task.done())
    return {
        "enabled": enabled,
        "availability": ("running" if running
                         else "unavailable" if enabled else "disabled"),
        "mode": "scheduler+on_demand" if running else "on_demand",
        "scheduler": (standalone.monitoring_status()
                      if standalone is not None else None),
        "refresh_interval_seconds": getattr(
            request.app.state, "prediction_refresh_interval_seconds", None),
        "stored": total,
        "pending": pending,
        "evaluated_or_unavailable": resolved,
        "last_horizon_refresh": getattr(service, "last_horizon_refresh", None) if service else None,
        "last_horizon_evaluation": (getattr(service, "last_horizon_evaluation", None)
                                    if service else None),
        "model_version": MODEL_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "probability_available": False,
    }


@router.get("/horizons/{symbol:path}/history")
async def horizon_history(
    request: Request,
    symbol: str,
    horizon: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    normalized = symbol.strip().upper().replace("-", "/")
    if not _SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(422, "symbol must be a pair such as BTC/USDT")
    if horizon is not None and horizon not in HORIZONS:
        raise HTTPException(422, f"horizon must be one of {', '.join(HORIZONS)}")
    try:
        stored = request.app.state.prediction_repository.horizon_history(
            normalized, horizon=horizon, limit=limit)
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    if not stored:
        raise HTTPException(404, "No stored horizon predictions exist for this symbol.")
    return {
        "symbol": normalized,
        "horizon": horizon,
        "items": [_payload(item) for item in stored],
        "limit": limit,
        "count": len(stored),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/{symbol:path}/history")
async def prediction_history(
    request: Request,
    symbol: str,
    limit: int = Query(50, ge=1, le=200),
):
    normalized = symbol.strip().upper().replace("-", "/")
    if not _SYMBOL_RE.fullmatch(normalized):
        raise HTTPException(422, "symbol must be a pair such as BTC/USDT")
    try:
        stored = request.app.state.prediction_repository.history(normalized, limit=limit)
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    if not stored:
        raise HTTPException(404, "No stored predictions exist for this symbol.")
    return {
        "symbol": normalized,
        "items": [_payload(item) for item in stored],
        "limit": limit,
        "count": len(stored),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@router.get("/{asset:path}")
async def prediction_for_asset(request: Request, asset: str):
    """Latest 1h/4h/24h predictions for one asset (BTC is accepted for BTC/USDT)."""
    normalized = _normalize_symbol(asset, allow_asset=True)
    try:
        stored = request.app.state.prediction_repository.query_horizons(
            symbol=normalized, limit=len(HORIZONS))
    except Exception as exc:
        raise HTTPException(503, "Prediction storage is unavailable.") from exc
    if not stored:
        raise HTTPException(404, "No stored horizon predictions exist for this asset.")
    stored.sort(key=lambda item: HORIZONS.index(item.horizon))
    return {
        "symbol": normalized,
        "items": [_payload(item) for item in stored],
        "count": len(stored),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "note": "Predictions are analysis, not trading signals.",
    }
