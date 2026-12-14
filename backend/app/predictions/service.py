"""Live prediction service: one stored prediction per symbol per completed 15m candle.

Candles come from Binance Spot only. A CoinGecko price is fetched as an
independent cross-check and is never substituted into indicator calculations.
Cross-check or quote failures degrade the displayed metadata, never the candle
analysis. The service is read-only with respect to exchanges: it never places an
order or calls a trading endpoint.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Mapping

from app.data.binance import BinanceMarketData
from app.data.errors import ProviderError, RateLimitError
from app.data.http import AsyncJSONClient
from app.models.market import MarketType
from app.predictions.calibration import CALIBRATION
from app.predictions.engine import build_prediction
from app.predictions.evaluation import apply_outcome, evaluate_prediction
from app.predictions.horizon import (
    HORIZONS, MIN_1H_BARS, MIN_4H_BARS, HorizonInputs, build_horizon_predictions,
)
from app.predictions.models import HorizonPrediction, MarketPrediction
from app.predictions.repository import PredictionRepository
from app.strategies.engine import _batch_problem

UTC = timezone.utc
COINGECKO_SIMPLE_PRICE = "https://api.coingecko.com/api/v3/simple/price"
COINGECKO_CACHE_SECONDS = 120
CANDLE_LIMIT = 201
HORIZON_CANDLE_LIMIT = 300
HORIZON_4H_LIMIT = 260
HORIZON_EVALUATION_LIMIT = 1000
MAX_AGE_15M = timedelta(minutes=45)
MAX_AGE_1H = timedelta(hours=3)
MAX_AGE_4H = timedelta(hours=9)
CROSS_CHECK_TOLERANCE = 0.01


@dataclass(frozen=True)
class PredictionAsset:
    symbol: str
    instrument_id: str | None = None
    name: str | None = None
    rank: int | None = None


BENCHMARKS: tuple[PredictionAsset, ...] = (
    PredictionAsset("BTC/USDT", "coingecko:bitcoin", "Bitcoin", 1),
    PredictionAsset("ETH/USDT", "coingecko:ethereum", "Ethereum", 2),
    PredictionAsset("SOL/USDT", "coingecko:solana", "Solana", 3),
)


def benchmark_assets() -> tuple[PredictionAsset, ...]:
    return BENCHMARKS


def assets_from_universe(snapshot) -> tuple[PredictionAsset, ...]:
    """Benchmarks first, then supported universe assets in rank order."""
    assets: list[PredictionAsset] = list(BENCHMARKS)
    seen = {asset.symbol for asset in assets}
    if snapshot is not None:
        for item in snapshot.scan_targets():
            if item.symbol in seen:
                # Keep the benchmark identity but retain the universe rank/name.
                continue
            seen.add(item.symbol)
            assets.append(PredictionAsset(item.symbol, item.instrument_id,
                                          item.name, item.rank))
    return tuple(assets)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class PredictionService:
    def __init__(
        self,
        repository: PredictionRepository,
        *,
        binance: BinanceMarketData | None = None,
        quote_service=None,
        universe=None,
        coingecko_client: AsyncJSONClient | None = None,
        clock=None,
        max_concurrency: int = 4,
    ) -> None:
        if max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self.repository = repository
        self._binance = binance
        self.quotes = quote_service
        self.universe = universe
        self._coingecko = coingecko_client
        self._owns_coingecko = coingecko_client is None
        self._clock = clock or (lambda: datetime.now(UTC))
        self.max_concurrency = int(max_concurrency)
        self._cg_cache: dict[str, float] = {}
        self._cg_cached_at: datetime | None = None
        self.last_refresh: dict[str, object] | None = None
        self.last_horizon_refresh: dict[str, object] | None = None
        self.last_horizon_evaluation: dict[str, object] | None = None
        self._lock = asyncio.Lock()

    @property
    def binance(self) -> BinanceMarketData:
        if self._binance is None:
            self._binance = BinanceMarketData()
        return self._binance

    @property
    def coingecko(self) -> AsyncJSONClient:
        if self._coingecko is None:
            self._coingecko = AsyncJSONClient(max_retries=1)
        return self._coingecko

    async def refresh(self, assets: Iterable[PredictionAsset] | None = None,
                      *, now: datetime | None = None, force: bool = False) -> dict:
        """Refresh predictions for ``assets`` (benchmarks by default).

        The cycle does not raise for one asset: providers fail per symbol and the
        summary counts updated, skipped (already stored for this candle), and
        failed evaluations.
        """
        async with self._lock:
            current = (now or self._clock()).astimezone(UTC)
            targets: list[PredictionAsset] = []
            seen: set[str] = set()
            for asset in list(assets) if assets is not None else list(BENCHMARKS):
                if asset.symbol not in seen:
                    seen.add(asset.symbol)
                    targets.append(asset)
            coingecko_prices = await self._coingecko_prices(
                [asset.instrument_id for asset in targets if asset.instrument_id], current)
            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def one(asset: PredictionAsset) -> tuple[str, str]:
                async with semaphore:
                    try:
                        return await self._refresh_one(asset, current, coingecko_prices, force)
                    except Exception as exc:  # per-asset isolation
                        return asset.symbol, f"failed:{type(exc).__name__}"

            results = await asyncio.gather(*(one(asset) for asset in targets))
            summary = {
                "checked_at": _iso(current),
                "updated": sum(1 for _, status in results if status == "updated"),
                "skipped": sum(1 for _, status in results if status == "skipped"),
                "failed": sum(1 for _, status in results if status.startswith("failed")),
                "total": len(results),
                "failed_symbols": [symbol for symbol, status in results
                                   if status.startswith("failed")][:100],
                "last_error_type": next((status.split(":", 1)[1] for _, status in results
                                         if status.startswith("failed")), None),
            }
            self.last_refresh = summary
            return summary

    async def _refresh_one(self, asset: PredictionAsset, current: datetime,
                           coingecko_prices: Mapping[str, float] | None,
                           force: bool) -> tuple[str, str]:
        fifteen = await self.binance.fetch_klines(
            asset.symbol, "15m", limit=CANDLE_LIMIT, completed_only=True, now=current)
        issue = self._batch_issue(fifteen, asset.symbol, "15m", current, MAX_AGE_15M)
        if issue or not fifteen.candles:
            return asset.symbol, "failed:InsufficientCandles"
        candle_close = fifteen.candles[-1].close_time
        if not force:
            stored = self.repository.candle_close_for_symbol(asset.symbol)
            if stored is not None and stored >= candle_close:
                return asset.symbol, "skipped"

        hourly = await self.binance.fetch_klines(
            asset.symbol, "1h", limit=CANDLE_LIMIT, completed_only=True, now=current)
        four_hour = await self.binance.fetch_klines(
            asset.symbol, "4h", limit=CANDLE_LIMIT, completed_only=True, now=current)
        for batch, timeframe, max_age in ((hourly, "1h", MAX_AGE_1H),
                                          (four_hour, "4h", MAX_AGE_4H)):
            issue = self._batch_issue(batch, asset.symbol, timeframe, current, max_age)
            if issue:
                return asset.symbol, "failed:Bad" + timeframe + "Candles"

        price = change = None
        if self.quotes is not None:
            try:
                quote = await self.quotes.get_quote(asset.symbol, now=current)
                price = quote.price
                change = quote.change_pct
            except Exception:
                # Quote metadata is optional; the candle analysis still stands.
                price = change = None
        if price is None:
            price = float(fifteen.candles[-1].close)

        coingecko_price = None
        if coingecko_prices and asset.instrument_id:
            coingecko_price = coingecko_prices.get(asset.instrument_id)

        prediction = build_prediction(
            symbol=asset.symbol,
            fifteen_minute=fifteen,
            hourly=hourly,
            four_hour=four_hour,
            now=current,
            price=price,
            change_24h_percent=change,
            coingecko_price=coingecko_price,
            asset_name=asset.name,
            rank=asset.rank,
        )
        prediction = prediction.model_copy(update={"prediction_id": str(uuid.uuid4())})
        inserted = self.repository.store(prediction)
        return asset.symbol, "updated" if inserted else "skipped"

    # --- multi-horizon predictions -------------------------------------

    async def refresh_horizons(self, assets: Iterable[PredictionAsset] | None = None,
                               *, now: datetime | None = None,
                               force: bool = False) -> dict:
        """Store 1h/4h/24h predictions once per completed 1h candle.

        The latest closed 1h candle is the decision timestamp shared by all
        three horizons. Existing rows for that timestamp are skipped unless
        ``force`` is set, so a scheduler retry never duplicates work.
        """
        async with self._lock:
            current = (now or self._clock()).astimezone(UTC)
            decision = current.replace(minute=0, second=0, microsecond=0)
            targets: list[PredictionAsset] = []
            seen: set[str] = set()
            for asset in list(assets) if assets is not None else list(BENCHMARKS):
                if asset.symbol not in seen:
                    seen.add(asset.symbol)
                    targets.append(asset)
            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def one(asset: PredictionAsset) -> tuple[str, str]:
                async with semaphore:
                    try:
                        return await self._refresh_horizons_one(asset, current, decision, force)
                    except Exception as exc:  # per-asset isolation
                        return asset.symbol, f"failed:{type(exc).__name__}"

            results = await asyncio.gather(*(one(asset) for asset in targets))
            summary = {
                "checked_at": _iso(current),
                "decision_time": _iso(decision),
                "horizons": list(HORIZONS),
                "updated": sum(1 for _, status in results if status == "updated"),
                "skipped": sum(1 for _, status in results if status == "skipped"),
                "failed": sum(1 for _, status in results if status.startswith("failed")),
                "total": len(results),
                "failed_symbols": [symbol for symbol, status in results
                                   if status.startswith("failed")][:100],
                "last_error_type": next((status.split(":", 1)[1] for _, status in results
                                         if status.startswith("failed")), None),
            }
            self.last_horizon_refresh = summary
            try:
                summary["evaluation"] = await self._evaluate_horizons(current)
            except Exception as exc:
                summary["evaluation"] = {"error": type(exc).__name__}
            return summary

    async def _refresh_horizons_one(self, asset: PredictionAsset, current: datetime,
                                    decision: datetime, force: bool) -> tuple[str, str]:
        if not force:
            existing = [self.repository.horizon_latest_decision_time(asset.symbol, horizon)
                        for horizon in HORIZONS]
            if all(value is not None and value >= decision for value in existing):
                return asset.symbol, "skipped"

        hourly = await self.binance.fetch_klines(
            asset.symbol, "1h", limit=HORIZON_CANDLE_LIMIT,
            completed_only=True, now=current)
        issue = self._batch_issue(hourly, asset.symbol, "1h", current, MAX_AGE_1H)
        if issue or len(hourly.candles) < MIN_1H_BARS:
            return asset.symbol, "failed:InsufficientHourlyCandles"
        if hourly.candles[-1].close_time != decision:
            return asset.symbol, "failed:NoCompletedHourCandle"

        four_hour = await self.binance.fetch_klines(
            asset.symbol, "4h", limit=HORIZON_4H_LIMIT,
            completed_only=True, now=current)
        issue = self._batch_issue(four_hour, asset.symbol, "4h", current, MAX_AGE_4H)
        if issue or len(four_hour.candles) < MIN_4H_BARS:
            return asset.symbol, "failed:InsufficientFourHourCandles"

        predictions = build_horizon_predictions(HorizonInputs(
            symbol=asset.symbol,
            hourly=hourly,
            four_hour=four_hour,
            decision_time=decision,
            now=current,
            price=float(hourly.candles[-1].close),
        ))
        stored = 0
        for prediction in predictions:
            stored += 1 if self.repository.store_horizon(prediction.model_copy(
                update={"prediction_id": str(uuid.uuid4())})) else 0
        return asset.symbol, "updated" if stored else "skipped"

    async def evaluate_horizons(self, *, now: datetime | None = None) -> dict:
        async with self._lock:
            return await self._evaluate_horizons((now or self._clock()).astimezone(UTC))

    async def _evaluate_horizons(self, current: datetime) -> dict:
        """Score only matured predictions using the exact maturity candle."""
        pending = self.repository.pending_horizons()
        if not pending:
            summary = {"checked_at": _iso(current), "pending": 0, "evaluated": 0,
                       "unavailable": 0, "still_pending": 0, "fetch_failed": 0}
            self.last_horizon_evaluation = summary
            return summary

        by_symbol: dict[str, list[HorizonPrediction]] = {}
        for prediction in pending:
            by_symbol.setdefault(prediction.symbol, []).append(prediction)

        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def one(symbol: str, items: list[HorizonPrediction]) -> tuple[int, int, int, bool]:
            async with semaphore:
                try:
                    batch = await self.binance.fetch_klines(
                        symbol, "1h", limit=HORIZON_EVALUATION_LIMIT,
                        completed_only=True, now=current)
                except Exception:
                    return 0, 0, 0, True
                evaluated = unavailable = still_pending = 0
                for item in items:
                    outcome = evaluate_prediction(item, list(batch.candles), now=current)
                    if outcome["status"] == "pending":
                        still_pending += 1
                        continue
                    updated = apply_outcome(item, outcome, now=current)
                    self.repository.record_horizon_outcome(updated)
                    if updated.status == "evaluated":
                        evaluated += 1
                    else:
                        unavailable += 1
                return evaluated, unavailable, still_pending, False

        counts = await asyncio.gather(*(one(symbol, items)
                                        for symbol, items in by_symbol.items()))
        summary = {
            "checked_at": _iso(current),
            "pending": len(pending),
            "evaluated": sum(item[0] for item in counts),
            "unavailable": sum(item[1] for item in counts),
            "still_pending": sum(item[2] for item in counts),
            "fetch_failed": sum(1 for item in counts if item[3]),
        }
        self.last_horizon_evaluation = summary
        return summary

    @staticmethod
    def _batch_issue(batch, symbol: str, timeframe: str, current: datetime,
                     max_age: timedelta) -> str | None:
        issue = _batch_problem(batch, symbol=symbol, market_type=MarketType.CRYPTO,
                               timeframe=timeframe, now=current, max_age=max_age)
        if issue:
            return issue
        if len(batch.candles) < 200:
            return f"insufficient completed {timeframe} candles for EMA200 warmup"
        return None

    async def _coingecko_prices(self, instrument_ids: list[str],
                                current: datetime) -> dict[str, float]:
        """One batched cross-check request, cached and never fatal."""
        if not instrument_ids:
            return {}
        if (self._cg_cached_at is not None and self._cg_cache
                and (current - self._cg_cached_at).total_seconds() < COINGECKO_CACHE_SECONDS):
            return self._cg_cache
        ids = ",".join(sorted({item.split(":", 1)[-1] for item in instrument_ids}))
        headers = {}
        api_key = os.getenv("COINGECKO_DEMO_API_KEY")
        if api_key:
            headers["x-cg-demo-api-key"] = api_key
        try:
            payload = await self.coingecko.get_json(
                COINGECKO_SIMPLE_PRICE,
                params={"ids": ids, "vs_currencies": "usd"},
                headers=headers or None,
            )
        except (ProviderError, RateLimitError):
            return self._cg_cache
        prices: dict[str, float] = {}
        if isinstance(payload, dict):
            for coin_id, item in payload.items():
                if isinstance(item, dict) and isinstance(item.get("usd"), (int, float)):
                    prices[f"coingecko:{coin_id}"] = float(item["usd"])
        if prices:
            self._cg_cache = prices
            self._cg_cached_at = current
        return prices

    async def aclose(self) -> None:
        if self._binance is not None:
            await self._binance.aclose()
        if self._coingecko is not None and self._owns_coingecko:
            await self._coingecko.aclose()


__all__ = ["BENCHMARKS", "PredictionAsset", "PredictionService", "assets_from_universe",
           "benchmark_assets", "CALIBRATION"]
