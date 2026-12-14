"""Scheduler startup, automatic execution and single-owner behaviour."""
import asyncio
from fastapi.testclient import TestClient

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


def test_start_runs_immediately_and_releases_its_lease_on_stop():
    repo = FakeRepo()
    scheduler = SignalScheduler(repo, Notifier(), interval_seconds=0.01, lease_seconds=10)
    cycles = []

    async def run_once():
        cycles.append(1)
        if len(cycles) >= 2:
            await scheduler.stop()
        return {"status": "completed"}

    scheduler.run_once = run_once
    asyncio.run(scheduler.start())
    assert len(cycles) == 2
    assert repo.released == [scheduler.owner_id]


def test_two_scheduler_instances_never_compete_for_the_same_cycle(tmp_path):
    repo = SignalRepository(tmp_path / "signals.sqlite")
    first = SignalScheduler(repo, Notifier(), lease_seconds=60)
    second = SignalScheduler(repo, Notifier(), lease_seconds=60)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_scan(symbols, market_type, *, concurrency):
        started.set()
        await release.wait()
        return []

    first._scan_symbols = slow_scan

    async def scenario():
        running = asyncio.create_task(first.run_once())
        await asyncio.wait_for(started.wait(), timeout=5)
        assert await second.run_once() == {"status": "owned_elsewhere"}
        release.set()
        await running

    asyncio.run(scenario())
    # The finished cycle keeps its lease until expiry or shutdown, so no other
    # process can take over while this one is still alive.
    assert not repo.acquire_scheduler_lease("another-owner", lease_seconds=60)
    repo.release_scheduler_lease(first.owner_id)
    assert repo.acquire_scheduler_lease("another-owner", lease_seconds=60)
    repo.release_scheduler_lease("another-owner")


def test_backend_starts_the_scheduler_when_the_local_flag_is_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("SIGNAL_SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite"))
    from app import main
    started = {"value": False}

    async def fake_start(self):
        started["value"] = True
        try:
            await self._stop.wait()
        finally:
            self.repository.release_scheduler_lease(self.owner_id)

    monkeypatch.setattr(main.SignalScheduler, "start", fake_start)
    with TestClient(main.app, base_url="https://testserver"):
        for _ in range(100):
            if started["value"]:
                break
            import time
            time.sleep(0.02)
        assert main.app.state.scheduler is not None
        assert started["value"] is True
    assert main.app.state.scheduler is None or started["value"] is True
