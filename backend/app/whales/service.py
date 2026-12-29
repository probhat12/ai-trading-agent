"""Isolated coordinator for public, read-only exchange polling."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import datetime, timezone

from .adapters import HyperliquidAdapter, LighterAdapter
from .models import WhaleExchange, WhaleSettings
from .repository import WhaleRepository

logger = logging.getLogger(__name__)


class WhaleService:
    LEASE_SECONDS = 300

    def __init__(self, repository: WhaleRepository, settings: WhaleSettings, *, hyperliquid=None, lighter=None):
        self.repository, self.settings = repository, settings
        self.hyperliquid = hyperliquid or HyperliquidAdapter()
        self.lighter = lighter or LighterAdapter()
        self.owner_id = f"whales:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
        self.stop_event, self.cycle_lock = asyncio.Event(), asyncio.Lock()
        self.stream_queue: asyncio.Queue = asyncio.Queue(maxsize=5000)
        self.stream_status = "disabled" if not settings.enabled else "not_started"
        self.stream_error_type: str | None = None
        self.stream_last_connected_at: datetime | None = None
        self.last_prune_at: datetime | None = None

    def set_stream_status(self, status: str, error_type: str | None):
        self.stream_status = status
        self.stream_error_type = error_type
        if status == "available":
            self.stream_last_connected_at = datetime.now(timezone.utc)

    async def _stream_writer(self):
        while not self.stop_event.is_set() or not self.stream_queue.empty():
            try:
                events = await asyncio.wait_for(self.stream_queue.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            batch = list(events)
            while len(batch) < 1000:
                try:
                    batch.extend(self.stream_queue.get_nowait())
                except asyncio.QueueEmpty:
                    break
            now = datetime.now(timezone.utc)
            self.repository.save_batch(WhaleExchange.HYPERLIQUID, events=batch, positions=[],
                                       attempted_at=now, succeeded_at=now,
                                       min_trade_usd=self.settings.min_trade_usd,
                                       min_summary_trade_usd=self.settings.min_summary_trade_usd,
                                       min_position_usd=self.settings.min_position_usd)

    async def _run_public_stream(self):
        lease_name = "hyperliquid_public_trade_stream"
        while not self.stop_event.is_set():
            now = datetime.now(timezone.utc)
            token = self.repository.acquire_lease(self.owner_id, now=now, seconds=self.LEASE_SECONDS, lease_name=lease_name)
            if token is None:
                self.set_stream_status("owned_elsewhere", None)
                try:
                    await asyncio.wait_for(self.stop_event.wait(), timeout=30)
                except asyncio.TimeoutError:
                    pass
                continue
            stream_stop = asyncio.Event()
            async def watch_shutdown():
                await self.stop_event.wait()
                stream_stop.set()
            async def renew_stream_lease():
                while True:
                    await asyncio.sleep(self.LEASE_SECONDS / 3)
                    if not self.repository.renew_lease(self.owner_id, token, now=datetime.now(timezone.utc),
                            seconds=self.LEASE_SECONDS, lease_name=lease_name):
                        self.set_stream_status("owned_elsewhere", None)
                        stream_stop.set()
                        return
            shutdown_task = asyncio.create_task(watch_shutdown())
            heartbeat = asyncio.create_task(renew_stream_lease())
            try:
                await self.hyperliquid.stream_public_trades(settings=self.settings, stop_event=stream_stop,
                    queue=self.stream_queue, set_status=self.set_stream_status)
            finally:
                stream_stop.set()
                for task in (shutdown_task, heartbeat):
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                self.repository.release_lease(self.owner_id, token, lease_name=lease_name)

    async def collect_once(self):
        if self.cycle_lock.locked():
            return
        async with self.cycle_lock:
            token = self.repository.acquire_lease(self.owner_id, now=datetime.now(timezone.utc), seconds=self.LEASE_SECONDS)
            if token is None:
                return
            lost_lease = asyncio.Event()
            async def renew_lease():
                while True:
                    await asyncio.sleep(self.LEASE_SECONDS / 3)
                    if not self.repository.renew_lease(self.owner_id, token,
                            now=datetime.now(timezone.utc), seconds=self.LEASE_SECONDS):
                        lost_lease.set()
                        return
            heartbeat = asyncio.create_task(renew_lease(), name="whale-poll-lease")
            try:
                wallets = self.repository.list_wallets(active_only=True)
                exchanges = [(WhaleExchange.HYPERLIQUID, self.hyperliquid)]
                if self.settings.lighter_enabled:
                    exchanges.append((WhaleExchange.LIGHTER, self.lighter))
                for exchange, adapter in exchanges:
                    if lost_lease.is_set():
                        break
                    now = datetime.now(timezone.utc)
                    selected = [w for w in wallets if w.exchange == exchange]
                    try:
                        if exchange == WhaleExchange.HYPERLIQUID:
                            cursors = {w.address: self.repository.get_cursor(exchange, w.address) for w in selected}
                            events, positions, complete, next_cursors = await adapter.poll(settings=self.settings, wallets=selected, cursors=cursors, now=now)
                        else:
                            cursors = {str(market_id): self.repository.get_cursor(exchange, str(market_id))
                                       for market_id in self.settings.lighter_market_ids}
                            events, positions, complete, next_cursors = await adapter.poll(
                                settings=self.settings, wallets=selected, cursors=cursors, now=now)
                        self.repository.save_batch(exchange, events=events, positions=positions, attempted_at=now,
                            complete_wallets=complete, large_position_usd=self.settings.large_position_usd,
                            min_position_usd=self.settings.min_position_usd,
                            min_trade_usd=self.settings.min_trade_usd,
                            min_summary_trade_usd=self.settings.min_summary_trade_usd,
                            succeeded_at=datetime.now(timezone.utc))
                        for address, cursor in next_cursors.items():
                            self.repository.set_cursor(exchange, address, cursor, now)
                    except Exception as exc:
                        self.repository.save_batch(exchange, events=[], positions=[], attempted_at=now, succeeded_at=None,
                            error_type=type(exc).__name__, message="Exchange update failed or returned incomplete public data.")
            finally:
                heartbeat.cancel()
                try:
                    await heartbeat
                except asyncio.CancelledError:
                    pass
                self.repository.release_lease(self.owner_id, token)

    async def start(self):
        stream_task = None
        writer_task = None
        if self.settings.enabled and hasattr(self.hyperliquid, "stream_public_trades"):
            writer_task = asyncio.create_task(self._stream_writer(), name="whale-trade-writer")
            stream_task = asyncio.create_task(self._run_public_stream(), name="hyperliquid-public-trades")
        try:
            while not self.stop_event.is_set():
                try:
                    await self.collect_once()
                except Exception:
                    pass
                now = datetime.now(timezone.utc)
                if self.last_prune_at is None or (now - self.last_prune_at).total_seconds() >= 3600:
                    try:
                        storage = self.repository.storage_status(
                            max_database_mb=self.settings.max_database_mb)
                        logger.info("Whale storage: %.1f MB database (%s events, %s summary buckets)",
                                    storage["total_bytes"] / 1048576, storage["event_count"],
                                    storage["summary_buckets"])
                        if storage["over_cap"]:
                            logger.warning("Whale database exceeds the configured cap of %s MB",
                                           self.settings.max_database_mb)
                    except Exception as exc:
                        logger.warning("Whale storage status failed: %s", type(exc).__name__)
                    if self.settings.auto_prune:
                        try:
                            # Opt-in only: verified backup, then verified archive, then delete.
                            summary = self.repository.archive_and_prune(now=now)
                            if summary.get("archived"):
                                logger.info("Whale archive pruned %s events into %s",
                                            summary["archived"], summary["archive_path"])
                            if summary.get("verified") is False:
                                logger.warning("Whale archive skipped: %s", summary.get("reason"))
                        except Exception as exc:
                            logger.warning("Whale archive/prune failed: %s", type(exc).__name__)
                    self.last_prune_at = now
                try:
                    await asyncio.wait_for(self.stop_event.wait(), self.settings.refresh_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.stop_event.set()
            if stream_task is not None:
                await stream_task
            if writer_task is not None:
                await writer_task
            await self.aclose()

    async def stop(self):
        self.stop_event.set()

    async def aclose(self):
        await self.hyperliquid.aclose()
        await self.lighter.aclose()


def coverage_notes(settings: WhaleSettings) -> dict[WhaleExchange, str]:
    threshold = f"${settings.min_trade_usd:,.0f}"
    return {
        WhaleExchange.HYPERLIQUID: f"Continuous public trades WebSocket for configured coins. Only trades at or above {threshold} are stored as events; smaller trades are folded into hourly per-instrument summaries. Only the aggressor address is stored, not the passive counterparty. Current positions and user fills, including explicit liquidation markers when returned, are queried only for tracked wallets. Position rankings cover tracked wallets, not all accounts.",
        WhaleExchange.LIGHTER: f"Cursor-paginated public trades for configured market IDs and public positions for tracked account indexes. Only trades at or above {threshold} are stored as events (smaller trades are summarized hourly), and only the bid-side account is persisted. Liquidation history is unavailable without an authorization token; no credentials are configured or used. Rankings are not exchange-wide.",
    }
