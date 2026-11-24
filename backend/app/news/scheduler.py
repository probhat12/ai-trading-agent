"""Independent opt-in news polling task with a fenced SQLite lease."""
from __future__ import annotations

import asyncio
import os
import socket
import uuid
from datetime import datetime, timezone

from .gdelt_doc import GDELTDocClient
from .models import NewsSettings
from .repository import NewsRepository
from .service import NewsService


class NewsScheduler:
    LEASE_SECONDS = 180

    def __init__(self, repository: NewsRepository, settings: NewsSettings,
                 *, client: GDELTDocClient | None = None):
        self.repository=repository
        self.settings=settings
        self.client=client or GDELTDocClient()
        self.owns_client=client is None
        self.service=NewsService(repository,self.client,settings)
        self.owner_id=f"news:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4()}"
        self.stop_event=asyncio.Event()
        self.cycle_lock=asyncio.Lock()

    async def start(self):
        try:
            while not self.stop_event.is_set():
                try:
                    await self.run_once()
                except Exception:
                    # News task failures remain local to this task.
                    pass
                try:
                    await asyncio.wait_for(self.stop_event.wait(),timeout=self.settings.refresh_interval_seconds)
                except asyncio.TimeoutError:
                    pass
        finally:
            if self.owns_client:
                await self.client.aclose()

    async def stop(self):
        self.stop_event.set()

    async def run_once(self):
        if self.cycle_lock.locked():
            return {"status":"overlap_skipped"}
        async with self.cycle_lock:
            now=datetime.now(timezone.utc)
            token=self.repository.acquire_lease(self.owner_id,now=now,lease_seconds=self.LEASE_SECONDS)
            if token is None:
                return {"status":"owned_elsewhere"}
            try:
                return await self.service.collect_once(self.owner_id,token,now=now)
            finally:
                self.repository.release_lease(self.owner_id,token)

    async def aclose(self):
        await self.stop()
        if self.owns_client:
            await self.client.aclose()
