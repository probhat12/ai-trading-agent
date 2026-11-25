from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def test_auth_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("AUTH_BOOTSTRAP_USERNAME", "workspace-admin")
    monkeypatch.setenv("AUTH_BOOTSTRAP_PASSWORD", "correct horse battery staple 42")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    monkeypatch.setenv("APP_ENV", "development")


def login(client, username="workspace-admin", password="correct horse battery staple 42"):
    response = client.post("/auth/login", json={"username": username, "password": password},
                           headers={"Origin": "https://testserver"})
    assert response.status_code == 200, response.text
    csrf = response.json()["csrf_token"]
    client.headers.update({"Origin": "https://testserver", "X-CSRF-Token": csrf})
    return response
