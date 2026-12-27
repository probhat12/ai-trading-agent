from __future__ import annotations

from datetime import datetime, timedelta, timezone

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
    assert detail["user"]["role"] == "admin"
    client.headers.update({"Origin": "https://testserver",
                           "X-CSRF-Token": detail["csrf_token"]})
    return detail


def _register(client: TestClient, username: str, referral_code: str | None = None) -> dict:
    body = {"username": username, "password": "a sufficiently long password 42",
            "email": f"{username}@example.test"}
    if referral_code:
        body["referral_code"] = referral_code
    response = client.post("/auth/register", json=body,
                           headers={"Origin": "https://testserver"})
    assert response.status_code == 201, response.text
    payload = response.json()
    client.headers.update({"Origin": "https://testserver",
                           "X-CSRF-Token": payload["csrf_token"]})
    return payload


def test_admin_login_is_dedicated_and_rejects_ordinary_accounts():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        _create_account(owner, "ordinary-person")
    with TestClient(app, base_url="https://testserver") as ordinary:
        response = ordinary.post(
            "/admin/auth/login",
            json={"username": "ordinary-person",
                  "password": "a strong separate password 91"},
            headers={"Origin": "https://testserver"})
        assert response.status_code == 403
        assert "administrator" in response.json()["detail"].lower()
        assert ordinary.get("/admin/auth/session").json()["user"] is None
    with TestClient(app, base_url="https://testserver") as owner:
        detail = _admin_login(owner, "workspace-admin",
                              "correct horse battery staple 42")
        assert detail["user"]["admin_role"] == "owner"
        assert "admins:manage" in detail["permissions"]
        session = owner.get("/admin/auth/session").json()
        assert session["user"]["username"] == "workspace-admin"
        assert session["csrf_token"] == detail["csrf_token"]


def test_anonymous_and_ordinary_users_cannot_access_admin_apis():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        created = _create_account(owner, "plain-user")
        target_id = created["user_id"]
        assert owner.get("/admin/dashboard").status_code == 200
        assert owner.get("/admin/users").status_code == 200
    with TestClient(app, base_url="https://testserver") as anonymous:
        assert anonymous.get("/admin/dashboard").status_code == 401
        assert anonymous.get("/admin/users").status_code == 401
    with TestClient(app, base_url="https://testserver") as ordinary:
        login(ordinary, "plain-user", "a strong separate password 91")
        assert ordinary.get("/admin/dashboard").status_code == 403
        assert ordinary.get("/admin/users").status_code == 403
        assert ordinary.get("/admin/users/" + target_id).status_code == 403
        assert ordinary.post(f"/admin/users/{target_id}/restrictions",
                             json={"action": "ban", "reason": "testing"}
                             ).status_code == 403
        assert ordinary.post(f"/admin/users/{target_id}/unban",
                             json={"reason": "testing"}).status_code == 403
        assert ordinary.post(f"/admin/users/{target_id}/premium/grant",
                             json={"reason": "testing"}).status_code == 403
        assert ordinary.get("/auth/users").status_code == 403
        assert ordinary.get("/auth/audit").status_code == 403
        assert ordinary.get("/billing/admin/payments").status_code == 403


def test_role_permissions_enforce_least_privilege():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        finance = _create_account(owner, "finance-admin", "admin", "finance")
        support = _create_account(owner, "support-admin", "admin", "support")
        target = _create_account(owner, "role-target")
        target_id = target["user_id"]
        assert owner.get("/billing/admin/payments").status_code == 200

    with TestClient(app, base_url="https://testserver") as finance_client:
        detail = _admin_login(finance_client, "finance-admin")
        assert set(detail["permissions"]) == {
            "dashboard:read", "users:read", "billing:manage", "audit:read"}
        assert finance_client.get("/admin/dashboard").status_code == 200
        assert finance_client.get("/admin/users").status_code == 200
        assert finance_client.get("/billing/admin/payments").status_code == 200
        assert finance_client.get("/billing/admin/commissions").status_code == 200
        assert finance_client.get("/auth/audit").status_code == 200
        assert finance_client.post(
            f"/admin/users/{target_id}/restrictions",
            json={"action": "ban", "reason": "not allowed"}).status_code == 403
        assert finance_client.get("/auth/users").status_code == 403

    with TestClient(app, base_url="https://testserver") as support_client:
        detail = _admin_login(support_client, "support-admin")
        assert set(detail["permissions"]) == {
            "dashboard:read", "users:read", "users:restrict", "audit:read"}
        assert support_client.get("/admin/dashboard").status_code == 200
        assert support_client.get("/admin/users").status_code == 200
        assert support_client.get("/auth/audit").status_code == 200
        assert support_client.get("/billing/admin/payments").status_code == 403
        assert support_client.post(
            f"/admin/users/{target_id}/premium/grant",
            json={"reason": "not allowed"}).status_code == 403
        assert support_client.post(
            f"/admin/users/{target_id}/restrictions",
            json={"action": "ban", "reason": "support can restrict"}
        ).status_code == 200
        assert support_client.get("/auth/users").status_code == 403


def test_ban_unban_is_enforced_recorded_and_never_exposes_secrets():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        created = _create_account(owner, "ban-target")
        target_id = created["user_id"]
    with TestClient(app, base_url="https://testserver") as target:
        login(target, "ban-target", "a strong separate password 91")
        assert target.get("/admin/dashboard").status_code == 403
        banned = None
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        banned = owner.post(f"/admin/users/{target_id}/restrictions",
                            json={"action": "ban",
                                  "reason": "confirmed abuse report"})
        assert banned.status_code == 200, banned.text
        assert banned.json()["action"] == "ban"
        assert banned.json()["reason"] == "confirmed abuse report"
        detail = owner.get(f"/admin/users/{target_id}").json()
        assert detail["account_status"] == "banned"
        assert detail["restrictions"][0]["admin_username"] == "workspace-admin"
        assert detail["restrictions"][0]["reason"] == "confirmed abuse report"
        assert detail["restrictions"][0]["admin_id"]
        assert detail["audit"][0]["event"] == "admin.user.banned"
        assert "admin_id=" in detail["audit"][0]["detail"]
        text = owner.get(f"/admin/users/{target_id}").text
        for secret in ("password_hash", "session_token", "reset_token", "csrf_token"):
            assert secret not in text
    assert target.get("/admin/dashboard").status_code == 401
    with TestClient(app, base_url="https://testserver") as blocked:
        failed = blocked.post("/admin/auth/login",
                              json={"username": "ban-target",
                                    "password": "a strong separate password 91"},
                              headers={"Origin": "https://testserver"})
        assert failed.status_code == 401
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        unban = owner.post(f"/admin/users/{target_id}/unban",
                           json={"reason": "appeal accepted"})
        assert unban.status_code == 200, unban.text
        detail = owner.get(f"/admin/users/{target_id}").json()
        assert detail["account_status"] == "active"
        assert len(detail["restrictions"]) == 1
        assert detail["restrictions"][0]["lifted_by"] == "workspace-admin"
        assert detail["audit"][0]["event"] == "admin.user.unbanned"
        audit = owner.get("/auth/audit").json()["items"]
        events = [item["event"] for item in audit]
        assert "admin.user.banned" in events and "admin.user.unbanned" in events
    with TestClient(app, base_url="https://testserver") as target:
        login(target, "ban-target", "a strong separate password 91")
        assert target.get("/auth/session").json()["user"]["username"] == "ban-target"


def test_temporary_suspension_expires_and_restores_account():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        created = _create_account(owner, "suspend-target")
        target_id = created["user_id"]
        response = owner.post(f"/admin/users/{target_id}/restrictions",
                              json={"action": "suspend",
                                    "reason": "temporary safety hold",
                                    "duration_hours": 2})
        assert response.status_code == 200, response.text
        detail = owner.get(f"/admin/users/{target_id}").json()
        assert detail["account_status"] == "suspended"
        assert detail["restriction"]["expires_at"] is not None
        # Simulate the suspension end passing.
        with app.state.auth._db() as db:
            past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            db.execute("UPDATE admin_restrictions SET expires_at=? WHERE user_id=?",
                       (past, target_id))
        detail = owner.get(f"/admin/users/{target_id}").json()
        assert detail["account_status"] == "active"
        assert detail["restrictions"][0]["lifted_by"] == "system"


def test_admin_cannot_remove_the_last_owner_or_change_own_role():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        session = owner.get("/auth/session").json()["user"]
        assert owner.patch(f"/auth/users/{session['user_id']}",
                           json={"admin_role": "support"}).status_code == 400
        first_id = session["user_id"]
        second = _create_account(owner, "second-owner", "admin", "owner")
        # A created administrator returns the full administrator shape used by
        # the independent admin frontend (admin_role and permissions included).
        assert second["admin_role"] == "owner"
        assert "admins:manage" in second["permissions"]
    with TestClient(app, base_url="https://testserver") as second_client:
        login(second_client, "second-owner", "a strong separate password 91")
        demoted = second_client.patch(f"/auth/users/{first_id}",
                                      json={"admin_role": "support"})
        assert demoted.status_code == 200, demoted.text
        assert demoted.json()["admin_role"] == "support"
        # The second owner is now the only active owner. The repository must
        # refuse to demote, disable, or reassign that final owner.
        users = {user.username: user for user in app.state.auth.list_users()}
        assert users["workspace-admin"].admin_role == "support"
        final_owner_id = users["second-owner"].user_id
        for change in ({"admin_role": "support"}, {"active": False}):
            with pytest.raises(ValueError, match="final active owner"):
                app.state.auth.update_user(final_owner_id, **change)
        # The API also refuses a self-change before the owner guard runs.
        assert second_client.patch(f"/auth/users/{final_owner_id}",
                                   json={"admin_role": "support"}).status_code == 400


def test_manual_premium_grant_and_revoke_change_entitlement():
    with TestClient(app, base_url="https://testserver") as registrant:
        registered = registrant.post("/auth/register", json={
            "username": "grant-target", "password": "another strong password 77",
            "email": "grant-target@example.test"}, headers={"Origin": "https://testserver"})
        assert registered.status_code == 201, registered.text
        target_id = registered.json()["user"]["user_id"]
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        before = owner.get(f"/admin/users/{target_id}").json()["entitlement"]
        assert before["premium"] is False
        grant = owner.post(f"/admin/users/{target_id}/premium/grant",
                           json={"reason": "support gesture", "duration_days": 30})
        assert grant.status_code == 200, grant.text
        after = owner.get(f"/admin/users/{target_id}").json()["entitlement"]
        assert after["premium"] is True and after["reason"] == "admin_grant"
        revoked = owner.post(f"/admin/users/{target_id}/premium/revoke",
                             json={"reason": "grant ended"})
        assert revoked.status_code == 200, revoked.text
        final = owner.get(f"/admin/users/{target_id}").json()["entitlement"]
        assert final["premium"] is False
        audit = [item["event"] for item in owner.get("/auth/audit").json()["items"]]
        assert "admin.premium.granted" in audit and "admin.premium.revoked" in audit


def test_dashboard_uses_real_data_and_marks_visitors_unavailable():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        _create_account(owner, "metric-viewer")
        with TestClient(app, base_url="https://testserver") as second:
            login(second, "metric-viewer", "a strong separate password 91")
            second.get("/auth/session")
        data = owner.get("/admin/dashboard").json()
        metrics = data["metrics"]
        assert metrics["total_registered_users"] >= 2
        assert metrics["active_users"] >= 2
        assert metrics["new_registrations_30d"] >= 2
        assert metrics["verified_users"] == 0
        assert metrics["premium_subscribers"] == 0
        assert metrics["pending_withdrawals"] == 0
        for field in ("withdrawal_requested_count", "withdrawal_requested_usd_cents",
                      "withdrawal_approved_count", "withdrawal_approved_usd_cents",
                      "withdrawal_paid_count", "withdrawal_paid_usd_cents",
                      "referral_commission_pending_usd_cents",
                      "referral_commission_approved_unpaid_usd_cents"):
            assert metrics[field] == 0
        assert set(metrics["payment_activity"]) == {
            "verified_payments", "verified_amount_usd_cents",
            "last_30d_payments", "last_30d_amount_usd_cents", "pending_payments"}
        assert data["visitor_statistics"]["available"] is False
        assert data["visitor_statistics"]["reason"]
        assert data["notifications"][0]["message"].endswith("in the last 30 days.")


def test_user_search_filters_and_pagination():
    for name in ("search-alpha", "search-beta"):
        with TestClient(app, base_url="https://testserver") as registrant:
            created = registrant.post("/auth/register", json={
                "username": name, "password": "another strong password 77",
                "email": f"{name}@example.test"},
                headers={"Origin": "https://testserver"})
            assert created.status_code == 201, created.text
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        results = owner.get("/admin/users?query=alpha").json()
        assert results["total"] == 1
        assert results["items"][0]["username"] == "search-alpha"
        assert results["items"][0]["email"] == "search-alpha@example.test"
        page = owner.get("/admin/users?page=1&page_size=1").json()
        assert len(page["items"]) == 1 and page["page_size"] == 1
        filtered = owner.get("/admin/users?verified=true").json()
        assert filtered["total"] == 0


def test_support_detail_hides_financial_fields_but_owner_and_finance_see_them():
    with TestClient(app, base_url="https://testserver") as referrer:
        first = _register(referrer, "finance-referrer")
        code = first["referral_code"]
        referrer_id = first["user"]["user_id"]
    with TestClient(app, base_url="https://testserver") as buyer:
        buyer_id = _register(buyer, "finance-buyer", referral_code=code)["user"]["user_id"]
        checkout = buyer.post("/billing/checkout", json={})
        assert checkout.status_code == 201, checkout.text
        confirmed = buyer.post("/billing/sandbox/confirm",
                               json={"payment_id": checkout.json()["payment"]["payment_id"]})
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["commission"]["amount_usd_cents"] == 100

    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        _create_account(owner, "fin-owner", "admin", "owner")
        _create_account(owner, "fin-finance", "admin", "finance")
        _create_account(owner, "fin-support", "admin", "support")
        owner_detail = owner.get(f"/admin/users/{referrer_id}").json()
        assert owner_detail["financial_access"] is True
        assert owner_detail["entitlement"] is not None
        assert owner_detail["commission_balance"]["available_usd_cents"] == 100
        assert len(owner_detail["commissions"]) == 1
        assert owner_detail["referrals"]
        buyer_detail = owner.get(f"/admin/users/{buyer_id}").json()
        assert buyer_detail["subscription"]["status"] == "active"
        assert buyer_detail["entitlement"]["premium"] is True

    with TestClient(app, base_url="https://testserver") as finance:
        _admin_login(finance, "fin-finance")
        finance_detail = finance.get(f"/admin/users/{referrer_id}")
        assert finance_detail.status_code == 200
        payload = finance_detail.json()
        assert payload["financial_access"] is True
        assert payload["entitlement"] is not None
        assert payload["commission_balance"]["available_usd_cents"] == 100
        assert len(payload["commissions"]) == 1
        finance_buyer = finance.get(f"/admin/users/{buyer_id}").json()
        assert finance_buyer["subscription"]["status"] == "active"

    with TestClient(app, base_url="https://testserver") as support:
        _admin_login(support, "fin-support")
        detail = support.get(f"/admin/users/{referrer_id}")
        assert detail.status_code == 200
        payload = detail.json()
        assert payload["financial_access"] is False
        assert payload["entitlement"] is None
        assert payload["subscription"] is None
        assert payload["manual_grant"] is None
        assert payload["commission_balance"] is None
        assert payload["commissions"] == []
        assert payload["referrals"] == []
        assert payload["referral"] is None
        # Support still gets the account facts needed for support work.
        assert payload["username"] == "finance-referrer"
        assert payload["email"] == "finance-referrer@example.test"
        assert payload["account_status"] == "active"
        assert payload["restrictions"] == []
        listing = support.get("/admin/users?query=finance-referrer")
        assert listing.status_code == 200
        item = listing.json()["items"][0]
        assert item["financial_access"] is False
        assert item["entitlement"] is None
        assert item["subscription"] is None
        assert item["manual_grant"] is None
        buyer_detail = support.get(f"/admin/users/{buyer_id}").json()
        assert buyer_detail["financial_access"] is False
        assert buyer_detail["subscription"] is None
        assert buyer_detail["entitlement"] is None


def test_unban_keeps_independent_disable_and_overlapping_restrictions():
    with TestClient(app, base_url="https://testserver") as owner:
        login(owner)
        first = _create_account(owner, "independent-disable")
        first_id = first["user_id"]
        # Case 1: the account is disabled before the ban is applied.
        assert owner.patch(f"/auth/users/{first_id}",
                           json={"active": False}).status_code == 200
        assert owner.post(f"/admin/users/{first_id}/restrictions",
                          json={"action": "ban", "reason": "abuse"}).status_code == 200
        assert owner.post(f"/admin/users/{first_id}/unban",
                          json={"reason": "appeal accepted"}).status_code == 200
        detail = owner.get(f"/admin/users/{first_id}").json()
        assert detail["account_status"] == "disabled"
        assert detail["active"] is False
        # The independent disable can be reversed explicitly by an owner.
        assert owner.patch(f"/auth/users/{first_id}",
                           json={"active": True}).status_code == 200
        assert owner.get(f"/admin/users/{first_id}").json()["account_status"] == "active"

        # Case 2: the account is disabled while a ban is active.
        second = _create_account(owner, "disable-during-ban")
        second_id = second["user_id"]
        assert owner.post(f"/admin/users/{second_id}/restrictions",
                          json={"action": "ban", "reason": "abuse"}).status_code == 200
        assert owner.patch(f"/auth/users/{second_id}",
                           json={"active": False}).status_code == 200
        assert owner.post(f"/admin/users/{second_id}/unban",
                          json={"reason": "appeal accepted"}).status_code == 200
        detail = owner.get(f"/admin/users/{second_id}").json()
        assert detail["account_status"] == "disabled"
        assert detail["active"] is False

        # Case 3: overlapping ban and suspension. The ban survives suspension expiry.
        third = _create_account(owner, "overlapping-restrictions")
        third_id = third["user_id"]
        assert owner.post(f"/admin/users/{third_id}/restrictions",
                          json={"action": "ban", "reason": "confirmed abuse"}).status_code == 200
        assert owner.post(f"/admin/users/{third_id}/restrictions",
                          json={"action": "suspend", "reason": "temporary hold",
                                "duration_hours": 2}).status_code == 200
        detail = owner.get(f"/admin/users/{third_id}").json()
        assert len([item for item in detail["restrictions"] if item["lifted_at"] is None]) == 2
        with app.state.auth._db() as db:
            past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
            db.execute("UPDATE admin_restrictions SET expires_at=? "
                       "WHERE user_id=? AND action='suspend'", (past, third_id))
        detail = owner.get(f"/admin/users/{third_id}").json()
        assert detail["account_status"] == "banned"
        assert detail["active"] is False
        # Lifting now removes both remaining restrictions and reactivates once.
        assert owner.post(f"/admin/users/{third_id}/unban",
                          json={"reason": "appeal accepted"}).status_code == 200
        detail = owner.get(f"/admin/users/{third_id}").json()
        assert detail["account_status"] == "active"
        assert all(item["lifted_at"] is not None for item in detail["restrictions"])

        # An explicit enable cannot bypass an active restriction.
        fourth = _create_account(owner, "enable-while-banned")
        fourth_id = fourth["user_id"]
        assert owner.post(f"/admin/users/{fourth_id}/restrictions",
                          json={"action": "ban", "reason": "abuse"}).status_code == 200
        blocked = owner.patch(f"/auth/users/{fourth_id}", json={"active": True})
        assert blocked.status_code == 409
        assert "active restriction" in blocked.text
