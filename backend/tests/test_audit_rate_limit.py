from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.main import app
from app.security import RateLimitMiddleware, SlidingWindowLimiter, configured_limit
from conftest import login


@pytest.fixture(autouse=True)
def _production_auth(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "0")


def test_sliding_window_limiter_blocks_then_recovers():
    clock = [100.0]
    limiter = SlidingWindowLimiter(2, 60, clock=lambda: clock[0])
    assert limiter.check("a") == (True, 0)
    assert limiter.check("a") == (True, 0)
    allowed, retry = limiter.check("a")
    assert allowed is False and retry >= 1
    # A different client has its own budget.
    assert limiter.check("b") == (True, 0)
    clock[0] += 61
    assert limiter.check("a") == (True, 0)


def test_limiter_is_bounded_and_ignores_requests_when_disabled():
    clock = [0.0]
    limiter = SlidingWindowLimiter(1, 60, clock=lambda: clock[0], max_clients=2)
    for index in range(10):
        clock[0] += 1
        limiter.check(f"client-{index}")
    assert len(limiter._hits) <= 2
    disabled = SlidingWindowLimiter(0, 60, clock=lambda: clock[0])
    assert disabled.check("any") == (True, 0)


def test_rate_limit_middleware_returns_retry_after():
    limited = FastAPI()
    limited.add_middleware(RateLimitMiddleware, limit=2, window_seconds=60)

    @limited.get("/ping")
    def ping():
        return {"ok": True}

    with TestClient(limited) as client:
        assert client.get("/ping").status_code == 200
        assert client.get("/ping").headers["x-ratelimit-limit"] == "2"
        blocked = client.get("/ping")
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) >= 1


def test_configured_limit_reads_environment(monkeypatch):
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "45")
    assert configured_limit() == 45
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "not-a-number")
    with pytest.raises(RuntimeError):
        configured_limit()
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "-1")
    with pytest.raises(RuntimeError):
        configured_limit()


def test_auth_events_are_audited_without_secrets():
    with TestClient(app, base_url="https://testserver") as client:
        failed = client.post("/auth/login", json={"username": "workspace-admin",
                                                  "password": "wrong-password-value"},
                             headers={"Origin": "https://testserver"})
        assert failed.status_code == 401
        login(client)
        listed = client.get("/auth/audit")
        assert listed.status_code == 200
        events = [item["event"] for item in listed.json()["items"]]
        assert "login.failure" in events and "login.success" in events
        assert "wrong-password-value" not in listed.text
        assert "correct horse battery staple 42" not in listed.text
        assert "password_hash" not in listed.text


def test_audit_endpoint_requires_administrator():
    with TestClient(app, base_url="https://testserver") as admin:
        login(admin)
        admin.post("/auth/users", json={"username": "audit-viewer",
                                        "password": "another strong password 53",
                                        "role": "viewer"})
    with TestClient(app, base_url="https://testserver") as viewer:
        login(viewer, "audit-viewer", "another strong password 53")
        assert viewer.get("/auth/audit").status_code == 403
