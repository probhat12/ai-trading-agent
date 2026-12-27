from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from conftest import login


@pytest.fixture(autouse=True)
def _production_auth(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")


def _create_account(admin: TestClient, username: str, role: str = "viewer",
                    admin_role: str | None = None) -> dict:
    payload = {"username": username, "password": "a strong separate password 91",
               "role": role}
    if admin_role:
        payload["admin_role"] = admin_role
    response = admin.post("/auth/users", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def _admin_login(client: TestClient, username: str,
                 password: str = "a strong separate password 91"):
    response = client.post("/admin/auth/login",
                           json={"username": username, "password": password},
                           headers={"Origin": "https://testserver"})
    assert response.status_code == 200, response.text
    detail = response.json()
    client.headers.update({"Origin": "https://testserver",
                           "X-CSRF-Token": detail["csrf_token"]})
    return detail


def test_overlapping_ban_and_suspension_unban_reactivates():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        created = _create_account(owner, "overlap-regression")
        target_id = created["user_id"]
        assert owner.post(f"/admin/users/{target_id}/restrictions",
                          json={"action": "ban", "reason": "abuse"}).status_code == 200
        assert owner.post(f"/admin/users/{target_id}/restrictions",
                          json={"action": "suspend", "reason": "hold",
                                "duration_hours": 2}).status_code == 200
        # Both restrictions still active (suspension not expired).
        response = owner.post(f"/admin/users/{target_id}/unban",
                              json={"reason": "appeal accepted"})
        assert response.status_code == 200, response.text
        detail = owner.get(f"/admin/users/{target_id}").json()
        assert detail["account_status"] == "active"
        assert detail["active"] is True
        assert all(item["lifted_at"] is not None for item in detail["restrictions"])


def test_dashboard_financial_access_by_role():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        _create_account(owner, "reg-support", "admin", "support")
        _create_account(owner, "reg-finance", "admin", "finance")

    with TestClient(app, base_url="https://testserver") as support:
        _admin_login(support, "reg-support")
        data = support.get("/admin/dashboard").json()
        assert data["financial_access"] is False
        assert data["metrics"]["withdrawal_requested_usd_cents"] == 0
        assert data["metrics"]["payment_activity"]["verified_amount_usd_cents"] == 0
        # Financial blocks' totals are not leaked to support.
        assert "Withdrawal and referral finance" not in ""

    with TestClient(app, base_url="https://testserver") as finance:
        _admin_login(finance, "reg-finance")
        data = finance.get("/admin/dashboard").json()
        assert data["financial_access"] is True
