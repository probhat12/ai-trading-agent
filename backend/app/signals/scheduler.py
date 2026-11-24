"""Optional single-owner loop for completed-candle signal and lifecycle processing."""
from __future__ import annotations

import asyncio
import os
import socket
import uuid
from datetime import datetime, timezone

from app.models.market import MarketType
from app.signals.service import evaluate_active_market_data, signal_create_from_analysis
from app.strategies.engine import CRYPTO_WATCHLIST, FOREX_WATCHLIST, StrategyConfig, _batch_problem, analyze_market


class SignalScheduler:
    def __init__(self, repository, notifier, *, interval_seconds: float = 300, lease_seconds: int = 180):
        if interval_seconds <= 0 or lease_seconds <= 0:
            raise ValueError("scheduler intervals must be positive")
        self.repository = repository
        self.notifier = notifier
        self.interval_seconds = interval_seconds
        self.lease_seconds = lease_seconds
        self.owner_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
        self._cycle_lock = asyncio.Lock()
        self._stop = asyncio.Event()

    async def start(self):
        """Run cycles until stopped; first cycle starts immediately."""
        try:
            while not self._stop.is_set():
                try:
                    await self.run_once()
                except Exception:
                    # A failed cycle must not terminate future scheduling.
                    pass
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.repository.release_scheduler_lease(self.owner_id)

    async def stop(self):
        self._stop.set()

    async def run_once(self):
        """Run one guarded cycle. Concurrent calls in this process are ignored."""
        if self._cycle_lock.locked():
            return {"status": "overlap_skipped"}
        async with self._cycle_lock:
            now = datetime.now(timezone.utc)
            if not self.repository.acquire_scheduler_lease(self.owner_id, now=now, lease_seconds=self.lease_seconds):
                return {"status": "owned_elsewhere"}
            generated = skipped = failed = 0
            for market_type, symbols in ((MarketType.CRYPTO, CRYPTO_WATCHLIST), (MarketType.FOREX, FOREX_WATCHLIST)):
                for symbol in symbols:
                    # Renew ownership between provider operations. A stopped process
                    # leaves only a bounded lease, while a live slow cycle keeps it.
                    if not self.repository.acquire_scheduler_lease(self.owner_id, lease_seconds=self.lease_seconds):
                        return {"status": "lease_lost", "generated": generated, "skipped": skipped, "failed": failed}
                    try:
                        result = await self._analyze_instrument(symbol, market_type)
                        if result == "generated": generated += 1
                        elif result == "skipped": skipped += 1
                        elif result == "failed": failed += 1
                    except Exception:
                        failed += 1
            try:
                await evaluate_active_market_data(self.repository)
            except Exception:
                # Keep the next scheduler cycle moving if lifecycle storage fails.
                pass
            await self.notifier.dispatch_pending()
            self.repository.expire_due()
            return {"status": "completed", "generated": generated, "skipped": skipped, "failed": failed}

    async def _analyze_instrument(self, symbol: str, market_type: MarketType):
        adapter = None
        source = "binance_spot" if market_type == MarketType.CRYPTO else "twelvedata_fx"
        try:
            if market_type == MarketType.CRYPTO:
                from app.data.binance import BinanceMarketData
                adapter = BinanceMarketData()
                hourly = await adapter.fetch_klines(symbol, "1h", limit=200, completed_only=True)
                fifteen = await adapter.fetch_klines(symbol, "15m", limit=200, completed_only=True)
            else:
                from app.data.twelvedata import TwelveDataForex
                adapter = TwelveDataForex()
                hourly = await adapter.fetch_candles(symbol, "1h", outputsize=200, completed_only=True)
                fifteen = await adapter.fetch_candles(symbol, "15m", outputsize=200, completed_only=True)
            current = datetime.now(timezone.utc)
            config = StrategyConfig()
            for batch, timeframe, max_age in ((hourly, "1h", config.max_age_1h),
                                              (fifteen, "15m", config.max_age_15m)):
                issue = _batch_problem(batch, symbol=symbol, market_type=market_type,
                                       timeframe=timeframe, now=current, max_age=max_age)
                if issue or len(batch.candles) < config.minimum_bars:
                    self.repository.record_market_status(source=source, symbol=symbol,
                        market_type=market_type, timeframe=timeframe,
                        availability="stale" if issue and "stale" in issue else "unavailable",
                        as_of=batch.candles[-1].close_time if batch.candles else None,
                        received_at=batch.candles[-1].received_at if batch.candles else None,
                        reason=issue or "insufficient completed candle history", now=current)
                    return "skipped"
            if hourly.candles[-1].source != fifteen.candles[-1].source:
                for timeframe, batch in (("1h", hourly), ("15m", fifteen)):
                    latest = batch.candles[-1]
                    self.repository.record_market_status(source=source, symbol=symbol,
                        market_type=market_type, timeframe=timeframe, availability="unavailable",
                        as_of=latest.close_time, received_at=latest.received_at,
                        reason="required timeframes use different providers", now=current)
                return "skipped"
            for timeframe, batch in (("1h", hourly), ("15m", fifteen)):
                latest = batch.candles[-1]
                self.repository.record_market_status(source=source, symbol=symbol,
                    market_type=market_type, timeframe=timeframe, availability="available",
                    as_of=latest.close_time, received_at=latest.received_at, now=current)
            analysis = analyze_market(hourly=hourly, fifteen_minute=fifteen, now=current)
            key = "baseline:" + symbol + ":" + ":".join(
                analysis.data_as_of.get(tf).isoformat() if analysis.data_as_of.get(tf) else "missing"
                for tf in ("1h", "15m")
            )
            self.repository.create_signal(signal_create_from_analysis(analysis), dedupe_key=key)
            return "generated"
        except Exception as exc:
            when = datetime.now(timezone.utc)
            for timeframe in ("1h", "15m"):
                self.repository.record_market_status(source=source, symbol=symbol, market_type=market_type,
                    timeframe=timeframe, availability="unavailable", reason=type(exc).__name__, now=when)
            return "failed"
        finally:
            if adapter is not None:
                await adapter.aclose()
