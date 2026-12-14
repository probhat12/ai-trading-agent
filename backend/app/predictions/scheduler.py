"""Prediction-only background scheduler for paper collection.

The signal scheduler can host prediction refreshes, but collection must also be
possible with every unrelated scheduler disabled. This loop owns only the
multi-horizon prediction lifecycle: it generates predictions for the benchmark
or universe assets and evaluates matured rows. It never creates signals, never
places orders and never calls a trading endpoint.

The default remains disabled at the application layer; the application starts
this loop only when ``PREDICTION_SCHEDULER_ENABLED=true`` and no signal
scheduler is configured.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from app.predictions.service import assets_from_universe, benchmark_assets

logger = logging.getLogger(__name__)


class PredictionScheduler:
    """One guarded loop that refreshes and evaluates stored predictions."""

    def __init__(self, service, *, interval_seconds: float = 300.0,
                 universe=None) -> None:
        if interval_seconds <= 0:
            raise ValueError("prediction interval must be positive")
        self.service = service
        self.interval_seconds = float(interval_seconds)
        self.universe = universe
        self.owner_id = f"prediction:{id(self)}"
        self._stop = asyncio.Event()
        self._cycle_lock = asyncio.Lock()
        self.cycle_count = 0
        self.last_attempt_at: datetime | None = None
        self.last_success_at: datetime | None = None
        self.last_error_type: str | None = None
        self.last_cycle: dict[str, object] | None = None

    def assets(self):
        """Benchmarks by default; a refreshed universe snapshot when injected.

        A live ``CryptoUniverse`` is not a snapshot and does not expose
        ``scan_targets``; only an already refreshed snapshot can be used.
        """
        if self.universe is not None and hasattr(self.universe, "scan_targets"):
            return assets_from_universe(self.universe)
        return benchmark_assets()

    async def start(self) -> None:
        """Run cycles until stopped; the first cycle starts immediately."""
        try:
            while not self._stop.is_set():
                try:
                    await self.run_once()
                except Exception as exc:  # keep the loop alive
                    self.last_error_type = type(exc).__name__
                    logger.warning("Prediction scheduler cycle failed: %s",
                                   type(exc).__name__)
                try:
                    await asyncio.wait_for(self._stop.wait(),
                                           timeout=self.interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            self._stop.clear()

    async def stop(self) -> None:
        self._stop.set()

    async def run_once(self, *, now: datetime | None = None) -> dict:
        """Run one guarded refresh; concurrent calls in this process are skipped."""
        if self._cycle_lock.locked():
            return {"status": "overlap_skipped"}
        async with self._cycle_lock:
            current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            self.last_attempt_at = current
            summary = await self.service.refresh_horizons(self.assets(), now=current)
            self.cycle_count += 1
            self.last_cycle = summary
            self.last_success_at = datetime.now(timezone.utc)
            self.last_error_type = None
            return summary

    def monitoring_status(self) -> dict[str, object]:
        stamp = lambda value: value.isoformat() if value else None
        return {
            "cycle_count": self.cycle_count,
            "last_attempt_at": stamp(self.last_attempt_at),
            "last_success_at": stamp(self.last_success_at),
            "last_error_type": self.last_error_type,
            "last_cycle": self.last_cycle,
        }


__all__ = ["PredictionScheduler"]
