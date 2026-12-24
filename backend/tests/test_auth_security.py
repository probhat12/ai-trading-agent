from __future__ import annotations

from datetime import datetime, timedelta, timezone

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.auth_api import validate_origin_configuration
from conftest import login


@pytest.fixture(autouse=True)
def _production_auth(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")


def test_protected_apis_reject_anonymous_requests_and_session_probe_is_safe():
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/auth/session").json() == {"user": None, "csrf_token": None, "expires_at": None}
        for path in ("/signals/latest", "/signals", "/scanner", "/predictions", "/news/status",
                     "/whales/events", "/perpetuals/exchanges", "/health", "/auth/users",
                     "/auth/audit", "/notifications/settings"):
            response = client.get(path)
            assert response.status_code == 401, (path, response.text)
        assert client.post("/signals", json={}).status_code == 401
        assert client.post("/market/quotes?symbols=BTC/USDT", json={}).status_code in (401, 405)
        assert client.get("/docs").status_code == 401
        assert client.get("/openapi.json").status_code == 401


def test_public_market_reads_are_allowed_but_admin_and_writes_stay_denied():
    with TestClient(app, base_url="https://testserver") as client:
        for path in ("/instruments", "/market/timeframes", "/market/data-sources", "/market/status"):
            response = client.get(path)
            # Provider-backed catalogues may be unavailable offline, but the
            # request must never be rejected as unauthenticated (401).
            assert response.status_code != 401, (path, response.text)
        # Public reads never grant access to admin-only or authenticated data.
        assert client.get("/auth/users").status_code == 401
        assert client.get("/signals/latest").status_code == 401
        assert client.get("/predictions").status_code == 401
        assert client.get("/whales/events").status_code == 401
        assert client.post("/auth/users", json={}).status_code == 401
        assert client.post("/instruments/crypto/top").status_code == 401


def test_login_uses_private_cookie_and_logout_revokes_session():
    with TestClient(app, base_url="https://testserver") as client:
        response = login(client)
        cookie = response.headers["set-cookie"]
        assert "__Host-signal_session=" in cookie
        assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=strict" in cookie
        body = response.json()
        assert body["user"]["role"] == "admin"
        assert "correct horse battery staple 42" not in response.text
        assert "password_hash" not in response.text and "session_token" not in response.text
        assert client.get("/auth/session").json()["user"]["username"] == "workspace-admin"
        with app.state.auth._db() as db:
            password_hash = bytes(db.execute("SELECT password_hash FROM auth_users").fetchone()[0])
        assert password_hash != b"correct horse battery staple 42"
        assert bcrypt.checkpw(b"correct horse battery staple 42", password_hash)
        assert client.get("/signals/latest").status_code == 200
        logged_out = client.post("/auth/logout", json={})
        assert logged_out.status_code == 200
        assert client.get("/signals/latest").status_code == 401


def test_csrf_role_authorization_and_user_deactivation_revoke_sessions():
    with TestClient(app, base_url="https://testserver") as admin:
        login(admin)
        no_token = admin.post("/signals", json={}, headers={"Origin": "https://testserver", "X-CSRF-Token": ""})
        assert no_token.status_code == 403
        assert admin.post("/signals", json={}, headers={"Origin": "https://attacker.invalid"}).status_code == 403

        created = admin.post("/auth/users", json={"username": "analyst-one",
            "password": "a different strong password 97", "role": "viewer"})
        assert created.status_code == 201
        viewer_id = created.json()["user_id"]
        assert "password" not in created.json() and "password_hash" not in created.json()
        assert admin.get("/auth/users").status_code == 200
        assert admin.patch(f"/auth/users/{admin.get('/auth/session').json()['user']['user_id']}",
                           json={"active": False}).status_code == 400

        with TestClient(app, base_url="https://testserver") as viewer:
            login(viewer, "analyst-one", "a different strong password 97")
            assert viewer.get("/signals/latest").status_code == 200  # shared workspace feed
            assert viewer.get("/auth/users").status_code == 403
            blocked = viewer.post("/notifications/dispatch", json={})
            assert blocked.status_code == 403

        disabled = admin.patch(f"/auth/users/{viewer_id}", json={"active": False})
        assert disabled.status_code == 200
        assert viewer.get("/signals/latest").status_code == 401


def test_login_rate_limit_is_persistent_and_errors_do_not_disclose_account_state():
    with TestClient(app, base_url="https://testserver") as client:
        for _ in range(4):
            response = client.post("/auth/login", json={"username": "workspace-admin", "password": "wrong password"})
            assert response.status_code == 401
            assert response.json()["detail"] == "Invalid username or password."
        limited = client.post("/auth/login", json={"username": "workspace-admin", "password": "wrong password"})
        assert limited.status_code == 429
        assert int(limited.headers["retry-after"]) > 0


def test_password_change_rotates_session_and_requires_csrf():
    with TestClient(app, base_url="https://testserver") as client:
        login(client)
        old_token = client.cookies.get("__Host-signal_session")
        denied = client.post("/auth/password", json={"current_password": "correct horse battery staple 42",
                              "new_password": "another secure phrase 55"},
                             headers={"Origin": "https://testserver", "X-CSRF-Token": ""})
        assert denied.status_code == 403
        changed = client.post("/auth/password", json={"current_password": "correct horse battery staple 42",
                                "new_password": "another secure phrase 55"})
        assert changed.status_code == 200
        assert client.cookies.get("__Host-signal_session") != old_token
        assert client.get("/signals/latest").status_code == 200


def test_text_stored_bcrypt_hash_still_logs_in_and_does_not_change_password():
    with TestClient(app, base_url="https://testserver") as client:
        with app.state.auth._db() as db:
            row = db.execute("SELECT user_id, password_hash FROM auth_users WHERE username=?",
                             ("workspace-admin",)).fetchone()
            stored = bytes(row["password_hash"])
            db.execute("UPDATE auth_users SET password_hash=? WHERE user_id=?",
                       (stored.decode("utf-8"), row["user_id"]))
            current = db.execute("SELECT password_hash FROM auth_users WHERE user_id=?",
                                 (row["user_id"],)).fetchone()["password_hash"]
            assert isinstance(current, str)
            assert current.encode("utf-8") == stored
        response = login(client)
        assert response.status_code == 200
        assert client.get("/auth/session").json()["user"]["username"] == "workspace-admin"
        assert client.get("/signals/latest").status_code == 200
        changed = client.post("/auth/password", json={"current_password": "correct horse battery staple 42",
                              "new_password": "another secure phrase 55"})
        assert changed.status_code == 200
        with app.state.auth._db() as db:
            updated = db.execute("SELECT password_hash FROM auth_users WHERE username=?",
                                 ("workspace-admin",)).fetchone()["password_hash"]
            assert isinstance(updated, bytes)


def test_expired_sessions_are_rejected_and_removed():
    with TestClient(app, base_url="https://testserver") as client:
        user = app.state.auth.list_users()[0]
        token, _, expires_at = app.state.auth.create_session(
            user.user_id, now=datetime.now(timezone.utc) - timedelta(hours=9))
        client.cookies.set("__Host-signal_session", token, domain="testserver", path="/")
        assert client.get("/signals/latest").status_code == 401
        assert app.state.auth.session_user(token) is None
        with app.state.auth._db() as db:
            assert db.execute("SELECT 1 FROM auth_sessions").fetchone() is None
        assert expires_at < datetime.now(timezone.utc)


def test_production_rejects_insecure_or_wildcard_origin_configuration(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    monkeypatch.delenv("APP_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("APP_TRUSTED_HOSTS", raising=False)
    with pytest.raises(RuntimeError, match="requires explicit"):
        validate_origin_configuration()
    monkeypatch.setenv("APP_ALLOWED_ORIGINS", "https://dashboard.example.com")
    monkeypatch.setenv("APP_TRUSTED_HOSTS", "api.example.com")
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "*")
    with pytest.raises(RuntimeError, match="wildcards"):
        validate_origin_configuration()
    monkeypatch.setenv("CORS_ALLOWED_ORIGINS", "http://dashboard.example.com")
    with pytest.raises(RuntimeError, match="HTTPS"):
        validate_origin_configuration()


def test_first_startup_fails_closed_without_bootstrap_credentials(monkeypatch):
    monkeypatch.delenv("AUTH_BOOTSTRAP_USERNAME", raising=False)
    monkeypatch.delenv("AUTH_BOOTSTRAP_PASSWORD", raising=False)
    with pytest.raises(RuntimeError, match="AUTH_BOOTSTRAP_USERNAME"):
        with TestClient(app, base_url="https://testserver"):
            pass


def test_development_requires_explicit_opt_in_for_the_auth_bypass(monkeypatch):
    """A missing APP_ENV must fail closed instead of exposing an unauthenticated API."""
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.delenv("AUTH_DEV_BYPASS", raising=False)
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/signals/latest").status_code == 401
    monkeypatch.setenv("AUTH_DEV_BYPASS", "true")
    with TestClient(app, base_url="https://testserver") as client:
        assert client.get("/signals/latest").status_code == 200


def test_liveness_is_public_but_component_health_requires_authentication():
    with TestClient(app, base_url="https://testserver") as client:
        live = client.get("/livez")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}
        assert client.get("/health").status_code == 401


def test_production_refuses_to_start_without_api_rate_limit(monkeypatch):
    from app.security import require_production_rate_limit
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "0")
    with pytest.raises(RuntimeError, match="API_RATE_LIMIT_PER_MINUTE"):
        require_production_rate_limit()
    monkeypatch.setenv("API_RATE_LIMIT_PER_MINUTE", "300")
    assert require_production_rate_limit() == 300
