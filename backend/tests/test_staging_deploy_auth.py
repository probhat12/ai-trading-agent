from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _production_auth(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")

from app.main import app
from conftest import login


def test_staging_admin_login_failure_does_not_set_session_cookie():
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/admin/auth/login",
            json={"username": "workspace-admin", "password": "wrong password"},
            headers={"Origin": "https://testserver"},
        )
        assert response.status_code == 401
        assert "set-cookie" not in {k.lower() for k in response.headers.keys()} or \
            "__Host-signal_session=" not in response.headers.get("set-cookie", "")


def test_invalid_session_is_rejected_on_health():
    with TestClient(app, base_url="https://testserver") as client:
        client.cookies.set("__Host-signal_session", "not-a-real-session", domain="testserver", path="/")
        response = client.get("/health")
        assert response.status_code == 401


def test_expired_session_is_rejected_on_health():
    with TestClient(app, base_url="https://testserver") as client:
        from datetime import datetime, timedelta, timezone
        user = app.state.auth.list_users()[0]
        token, _, _ = app.state.auth.create_session(
            user.user_id, now=datetime.now(timezone.utc) - timedelta(hours=9)
        )
        client.cookies.set("__Host-signal_session", token, domain="testserver", path="/")
        response = client.get("/health")
        assert response.status_code == 401


def test_secure_cookie_attributes_on_admin_login():
    with TestClient(app, base_url="https://testserver") as client:
        response = client.post(
            "/admin/auth/login",
            json={"username": "workspace-admin", "password": "correct horse battery staple 42"},
            headers={"Origin": "https://testserver"},
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "__Host-signal_session=" in cookie
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "SameSite=strict" in cookie


def test_successful_health_authentication_with_session_cookie():
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        response = client.get("/health")
        assert response.status_code == 200


def test_health_does_not_require_premium_entitlement():
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        response = client.get("/health")
        assert response.status_code == 200
        assert response.json().get("backend", {}).get("status") in {"healthy", "degraded"}


def test_session_cleanup_revokes_health_access():
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        assert client.get("/health").status_code == 200
        logout = client.post("/auth/logout", json={})
        assert logout.status_code == 200
        assert client.get("/health").status_code == 401
