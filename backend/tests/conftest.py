from __future__ import annotations

import os

import pytest

# Tests must not inherit the operator's local runtime flags from <repo>/.env.
os.environ["BANKRUPT_SKIP_LOCAL_ENV"] = "1"


@pytest.fixture(autouse=True)
def isolated_provider_governor(tmp_path, monkeypatch):
    """Keep budget storage and governor singletons out of the repository tree."""
    from app.data import provider_budget, twelvedata_runtime
    monkeypatch.setenv("PROVIDER_BUDGET_DB_PATH", str(tmp_path / "provider-budget.sqlite3"))
    provider_budget.reset_default_budget()
    twelvedata_runtime.reset_forex_runtime()
    yield
    provider_budget.reset_default_budget()
    twelvedata_runtime.reset_forex_runtime()


@pytest.fixture(autouse=True)
def test_auth_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTH_DB_PATH", str(tmp_path / "auth.sqlite3"))
    monkeypatch.setenv("SIGNAL_DB_PATH", str(tmp_path / "signals.sqlite3"))
    monkeypatch.setenv("WHALE_DB_PATH", str(tmp_path / "whales.sqlite3"))
    monkeypatch.setenv("BILLING_DB_PATH", str(tmp_path / "billing.sqlite3"))
    monkeypatch.setenv("BILLING_WEBHOOK_SECRET", "sandbox-webhook-secret-for-tests")
    monkeypatch.setenv("BILLING_MIN_WITHDRAWAL_USD_CENTS", "1")
    monkeypatch.setenv("BILLING_PROVIDER_MODE", "sandbox")
    monkeypatch.setenv("AUTH_BOOTSTRAP_USERNAME", "workspace-admin")
    monkeypatch.setenv("AUTH_BOOTSTRAP_PASSWORD", "correct horse battery staple 42")
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "true")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("AUTH_DEV_BYPASS", "true")


def login(client, username="workspace-admin", password="correct horse battery staple 42"):
    response = client.post("/auth/login", json={"username": username, "password": password},
                           headers={"Origin": "https://testserver"})
    assert response.status_code == 200, response.text
    csrf = response.json()["csrf_token"]
    client.headers.update({"Origin": "https://testserver", "X-CSRF-Token": csrf})
    return response
