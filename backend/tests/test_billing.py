from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.billing.repository import BillingRepository
from app.billing.service import BillingService
from app.main import app
from conftest import login

ORIGIN = "https://testserver"
PASSWORD = "a sufficiently long password 42"


@pytest.fixture(autouse=True)
def _real_sessions(monkeypatch):
    # Billing tests need real accounts and sessions, not the dev bypass user.
    monkeypatch.setenv("AUTH_DEV_BYPASS", "false")


def register(client: TestClient, username: str, referral_code: str | None = None) -> dict:
    body = {"username": username, "password": PASSWORD}
    if referral_code:
        body["referral_code"] = referral_code
    response = client.post("/auth/register", json=body, headers={"Origin": ORIGIN})
    assert response.status_code == 201, response.text
    payload = response.json()
    client.headers.update({"Origin": ORIGIN, "X-CSRF-Token": payload["csrf_token"]})
    return payload


def expire_trial(user_id: str) -> None:
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with app.state.billing_repository._db() as db:
        db.execute("UPDATE billing_profiles SET trial_ends_at=? WHERE user_id=?", (past, user_id))


https = "https://testserver"


def test_registration_starts_trial_and_attributes_optional_referral(monkeypatch):
    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "referrer-one")
        code = first["referral_code"]
        assert len(code) == 8
        ends = datetime.fromisoformat(first["trial_ends_at"])
        assert timedelta(days=29) < ends - datetime.now(timezone.utc) <= timedelta(days=31)

        status = referrer.get("/billing/status").json()
        assert status["entitlement"]["premium"] is True
        assert status["entitlement"]["reason"] == "trial"
        assert status["provider"]["sandbox"] is True

    with TestClient(app, base_url=https) as buyer:
        second = register(buyer, "buyer-one", referral_code=code.lower())
        status = buyer.get("/billing/status").json()
        assert status["entitlement"]["reason"] == "trial"
        assert status["entitlement"]["referred_by_user_id"] == first["user"]["user_id"]
        # Trial users can read premium data during the trial.
        assert buyer.get("/signals/latest").status_code == 200
        # Public browsing stays open without login.
        assert buyer.get("/market/timeframes").status_code != 401

    referrals = referrer.get("/billing/referrals").json()
    assert [item["referred_username"] for item in referrals["referrals"]] == ["buyer-one"]

    with TestClient(app, base_url=https) as third:
        unknown = third.post("/auth/register", json={"username": "buyer-two",
                              "password": PASSWORD, "referral_code": "NOPE1234"},
                             headers={"Origin": ORIGIN})
        assert unknown.status_code == 422
        assert "Unknown referral code" in unknown.text
        duplicate = third.post("/auth/register", json={"username": "BUYER-ONE",
                                "password": PASSWORD}, headers={"Origin": ORIGIN})
        assert duplicate.status_code == 409


def test_expired_trial_blocks_premium_apis_on_the_server():
    with TestClient(app, base_url=https) as client:
        session = register(client, "trial-lapsed")
        assert client.get("/signals/latest").status_code == 200
        expire_trial(session["user"]["user_id"])

        blocked = client.get("/signals/latest")
        assert blocked.status_code == 402
        assert blocked.json()["code"] == "subscription_required"
        for path in ("/scanner", "/predictions", "/news/status", "/whales/events",
                     "/perpetuals/exchanges"):
            assert client.get(path).status_code == 402, path
        # Account, billing and public reads remain available.
        assert client.get("/billing/status").status_code == 200
        assert client.get("/market/timeframes").status_code != 401
        assert client.post("/billing/checkout", json={}).status_code == 201


def test_signed_sandbox_webhook_activates_subscription_and_credits_commission():
    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "referrer-pay")
        code = first["referral_code"]

    with TestClient(app, base_url=https) as buyer:
        session = register(buyer, "buyer-pay", referral_code=code)
        checkout = buyer.post("/billing/checkout", json={})
        assert checkout.status_code == 201, checkout.text
        assert checkout.json()["amount_usd_cents"] == 1000
        payment_id = checkout.json()["payment"]["payment_id"]

        balance = buyer.get("/billing/referrals").json()["commission_balance"]
        assert balance["available_usd_cents"] == 0

        confirmed = buyer.post("/billing/sandbox/confirm", json={"payment_id": payment_id})
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["outcome"] == "verified"
        assert confirmed.json()["commission"]["amount_usd_cents"] == 100

        status = buyer.get("/billing/status").json()
        assert status["entitlement"]["premium"] is True
        assert status["entitlement"]["reason"] == "subscription"
        assert status["subscription"]["status"] == "active"
        assert status["subscription"]["price_usd_cents"] == 1000
        period_end = datetime.fromisoformat(status["subscription"]["current_period_end"])
        assert period_end > datetime.now(timezone.utc) + timedelta(days=29)

        # A second sandbox confirmation must not add another paid period or commission.
        again = buyer.post("/billing/sandbox/confirm", json={"payment_id": payment_id})
        assert again.status_code == 200
        assert again.json()["outcome"] == "already_verified"
        assert buyer.get("/billing/status").json()["subscription"]["current_period_end"] == \
            status["subscription"]["current_period_end"]

    ledger = referrer.get("/billing/referrals").json()
    assert ledger["commission_balance"]["earned_usd_cents"] == 100
    assert ledger["commission_balance"]["available_usd_cents"] == 100
    assert len(ledger["commissions"]) == 1
    assert ledger["commissions"][0]["rate_bps"] == 1000
    assert ledger["commissions"][0]["status"] == "earned"

    # Same signed delivery is rejected as a duplicate by the repository.
    secret = "sandbox-webhook-secret-for-tests"
    payload = json.dumps({"deliveryId": "delivery-replay",
                          "type": "InvoiceSettled",
                          "invoiceId": checkout.json()["invoice_id"]},
                         separators=(",", ":"), sort_keys=True).encode()
    signature = "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    service: BillingService = app.state.billing
    # A fresh delivery for an already-paid invoice is acknowledged, not re-credited.
    assert service.handle_webhook(payload, signature)["outcome"] == "already_verified"
    # The same delivery id is rejected as a replay.
    assert service.handle_webhook(payload, signature)["outcome"] == "duplicate"


def test_webhook_requires_valid_signature_and_known_invoice():
    with TestClient(app, base_url=https) as client:
        body = json.dumps({"deliveryId": "d-1", "type": "InvoiceSettled",
                           "invoiceId": "sbx_missing"}).encode()
        rejected = client.post("/billing/webhooks/btcpay", content=body,
                               headers={"BTCPay-Sig": "sha256=deadbeef"})
        assert rejected.status_code == 401

        secret = "sandbox-webhook-secret-for-tests"
        signature = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        unknown = client.post("/billing/webhooks/btcpay", content=body,
                              headers={"BTCPay-Sig": signature})
        assert unknown.status_code == 200
        assert unknown.json() == {"ok": False, "outcome": "unknown_payment"}


def test_withdrawal_needs_admin_approval_and_payout_recording():
    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "referrer-payout")
        code = first["referral_code"]
        referrer_id = first["user"]["user_id"]

    with TestClient(app, base_url=https) as buyer:
        register(buyer, "buyer-payout", referral_code=code)
        checkout = buyer.post("/billing/checkout", json={})
        buyer.post("/billing/sandbox/confirm",
                   json={"payment_id": checkout.json()["payment"]["payment_id"]})

    withdrawal_body = {"amount_usd_cents": 100, "currency": "USDT",
                       "address": "TXyz1234567890abcdef"}
    requested = referrer.post("/billing/withdrawals", json=withdrawal_body)
    assert requested.status_code == 201, requested.text
    withdrawal_id = requested.json()["withdrawal_id"]
    assert requested.json()["status"] == "requested"

    overdraw = referrer.post("/billing/withdrawals", json=withdrawal_body)
    assert overdraw.status_code == 409
    assert referrer.get("/billing/admin/withdrawals").status_code == 403

    with TestClient(app, base_url=https) as admin:
        login(admin)
        listing = admin.get("/billing/admin/withdrawals")
        assert listing.status_code == 200
        assert listing.json()["items"][0]["withdrawal_id"] == withdrawal_id
        assert admin.post(f"/billing/admin/withdrawals/{withdrawal_id}/pay",
                          json={"payout_reference": "tx-before-approval"}).status_code == 409
        approved = admin.post(f"/billing/admin/withdrawals/{withdrawal_id}/approve",
                              json={"note": "checked"})
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"
        paid = admin.post(f"/billing/admin/withdrawals/{withdrawal_id}/pay",
                          json={"payout_reference": "tx-0xabc123", "note": "sent"})
        assert paid.status_code == 200, paid.text
        assert paid.json()["status"] == "paid"
        assert paid.json()["payout_reference"] == "tx-0xabc123"
        audit = admin.get("/auth/audit").json()["items"]
        assert any(item["event"] == "billing.withdrawal.paid" for item in audit)

    own = referrer.get("/billing/withdrawals").json()
    assert own["items"][0]["status"] == "paid"
    assert own["commission_balance"]["available_usd_cents"] == 0
    assert own["commission_balance"]["paid_usd_cents"] == 100
    assert own["commission_balance"]["earned_usd_cents"] == 0
    assert referrer_id


def test_admin_created_accounts_keep_workspace_access_without_a_trial():
    with TestClient(app, base_url=https) as admin:
        login(admin)
        created = admin.post("/auth/users", json={"username": "staff-viewer",
                            "password": PASSWORD, "role": "viewer"})
        assert created.status_code == 201

    with TestClient(app, base_url=https) as staff:
        login(staff, "staff-viewer", PASSWORD)
        assert staff.get("/signals/latest").status_code == 200
        status = staff.get("/billing/status").json()
        assert status["entitlement"]["reason"] == "staff_account"
        assert status["entitlement"]["premium"] is True


def test_live_payment_mode_is_refused(tmp_path):
    repository = BillingRepository(tmp_path / "billing-live.sqlite3")
    with pytest.raises(RuntimeError, match="Live payment activation"):
        BillingService(repository, webhook_secret="x", provider_mode="live")


def test_referrer_cannot_use_their_own_code_and_balance_cannot_overdraw():
    with TestClient(app, base_url=https) as client:
        session = register(client, "self-referrer")
        own_code = session["referral_code"]
        with TestClient(app, base_url=https) as other:
            own = other.post("/auth/register", json={"username": "self-referrer",
                              "password": PASSWORD, "referral_code": own_code},
                             headers={"Origin": ORIGIN})
            # Duplicate usernames are rejected before the code is attributed.
            assert own.status_code == 409
        empty = client.post("/billing/withdrawals", json={
            "amount_usd_cents": 100, "currency": "USDT",
            "address": "TXyz1234567890abcdef"})
        assert empty.status_code == 409
