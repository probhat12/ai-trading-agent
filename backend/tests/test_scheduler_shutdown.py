import asyncio
import os
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.scheduler_shutdown import shutdown_scheduler_task
from app.news.scheduler import NewsScheduler
from app.news.models import NewsSettings
from app.predictions.scheduler import PredictionScheduler
from app.signals.repository import SignalRepository
from app.signals.scheduler import SignalScheduler


class Notifier:
    async def dispatch_pending(self):
        return {"sent": 0}


class FakeRepo:
    def __init__(self):
        self.released = []
        self.leases = 0

    def acquire_scheduler_lease(self, *args, **kwargs):
        self.leases += 1
        return True

    def release_scheduler_lease(self, owner_id):
        self.released.append(owner_id)

    def active_signals(self):
        return []

    def expire_due(self):
        pass


class FakeNewsRepo:
    def __init__(self):
        self.released = []

    def acquire_lease(self, *args, **kwargs):
        return "token"

    def release_lease(self, *args, **kwargs):
        self.released.append(args[0] if args else kwargs.get("owner_id"))

    def acquire_scheduler_lease(self, *args, **kwargs):
        return True

    def release_scheduler_lease(self, *args, **kwargs):
        pass


def test_signal_scheduler_stopped_during_slow_active_scan():
    repo = FakeRepo()
    scheduler = SignalScheduler(repo, Notifier(), interval_seconds=10, lease_seconds=10)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_run_once(self=None):
        started.set()
        await release.wait()
        return {"status": "completed"}

    scheduler.run_once = lambda self=None: slow_run_once()

    async def scenario():
        task = asyncio.create_task(scheduler.start())
        await asyncio.wait_for(started.wait(), timeout=2)
        await shutdown_scheduler_task(task, scheduler, graceful_timeout=0.05,
                                     cancel_timeout=0.5)
        assert task.done()
        assert repo.released == [scheduler.owner_id]

    asyncio.run(scenario())


def test_news_scheduler_stopped_during_slow_collection():
    repo = FakeNewsRepo()
    settings = NewsSettings(enabled=True)
    client_calls = {"closed": False}

    class FakeClient:
        async def aclose(self):
            client_calls["closed"] = True

    scheduler = NewsScheduler(repo, settings, client=FakeClient())
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_collect(*args, **kwargs):
        started.set()
        await release.wait()
        return {"status": "completed"}

    scheduler.service.collect_once = slow_collect

    async def scenario():
        task = asyncio.create_task(scheduler.start())
        await asyncio.wait_for(started.wait(), timeout=2)
        await shutdown_scheduler_task(task, scheduler, graceful_timeout=0.05,
                                     cancel_timeout=0.5)
        assert task.done()
        assert scheduler.owner_id in repo.released

    asyncio.run(scenario())


def test_prediction_scheduler_shutdown():
    class FakeService:
        async def refresh_horizons(self, assets, now=None):
            return {"updated": 0, "failed": 0}

    service = FakeService()
    scheduler = PredictionScheduler(service, interval_seconds=10)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_refresh(assets, now=None):
        started.set()
        await release.wait()
        return {"updated": 0}

    service.refresh_horizons = slow_refresh

    async def scenario():
        task = asyncio.create_task(scheduler.start())
        await asyncio.wait_for(started.wait(), timeout=2)
        await shutdown_scheduler_task(task, scheduler, graceful_timeout=0.05,
                                     cancel_timeout=0.5)
        assert task.done()

    asyncio.run(scenario())


def test_timeout_and_cancellation_behavior():
    async def hang():
        await asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(hang())
        await shutdown_scheduler_task(task, graceful_timeout=0.05,
                                     cancel_timeout=0.2)
        assert task.done()
        assert task.cancelled() or task.done()

    asyncio.run(scenario())


def test_lifespan_shutdown_with_active_scheduler_tasks(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite"))
    monkeypatch.setenv("SIGNAL_SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("NEWS_INTELLIGENCE_ENABLED", "true")
    monkeypatch.setenv("SIGNAL_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS", "0.05")
    monkeypatch.setenv("NEWS_SCHEDULER_SHUTDOWN_GRACEFUL_TIMEOUT_SECONDS", "0.05")
    monkeypatch.setenv("SIGNAL_SCHEDULER_INTERVAL_SECONDS", "3600")
    monkeypatch.setenv("NEWS_INTELLIGENCE_REFRESH_INTERVAL_SECONDS", "3600")

    started = {"signal": False, "news": False}

    async def slow_signal_start(self):
        started["signal"] = True
        await asyncio.Event().wait()

    async def slow_news_start(self):
        started["news"] = True
        await asyncio.Event().wait()

    monkeypatch.setattr("app.signals.scheduler.SignalScheduler.start", slow_signal_start)
    monkeypatch.setattr("app.news.scheduler.NewsScheduler.start", slow_news_start)

    with TestClient(app, base_url="https://testserver") as client:
        for _ in range(100):
            if started["signal"] and started["news"]:
                break
            time.sleep(0.02)
        assert started["signal"]
        assert started["news"]
    # Reaching here means lifespan shutdown completed without hanging.


def test_no_orphaned_scheduler_tasks():
    async def hang():
        await asyncio.Event().wait()

    async def scenario():
        task = asyncio.create_task(hang(), name="orphan-check")
        await shutdown_scheduler_task(task, graceful_timeout=0.05,
                                     cancel_timeout=0.2)
        assert task.done()
        remaining = [t for t in asyncio.all_tasks()
                     if t is not asyncio.current_task() and not t.done()]
        assert not remaining

    asyncio.run(scenario())


def test_normal_shutdown_between_cycles_unchanged():
    repo = FakeRepo()
    scheduler = SignalScheduler(repo, Notifier(), interval_seconds=0.01,
                               lease_seconds=10)
    cycles = []

    async def run_once(self=None):
        cycles.append(1)
        if len(cycles) >= 2:
            await scheduler.stop()
        return {"status": "completed"}

    scheduler.run_once = lambda self=None: run_once()

    async def scenario():
        task = asyncio.create_task(scheduler.start())
        await asyncio.wait_for(task, timeout=2)
        assert len(cycles) == 2
        assert not task.cancelled()
        assert repo.released == [scheduler.owner_id]

    asyncio.run(scenario())
