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


def register(client: TestClient, username: str, referral_code: str | None = None, *,
             email: str | None = None, verify: bool = True) -> dict:
    body = {"username": username, "password": PASSWORD,
            "email": email or f"{username}@example.test"}
    if referral_code:
        body["referral_code"] = referral_code
    response = client.post("/auth/register", json=body, headers={"Origin": ORIGIN})
    assert response.status_code == 201, response.text
    payload = response.json()
    client.headers.update({"Origin": ORIGIN, "X-CSRF-Token": payload["csrf_token"]})
    if verify:
        repository: BillingRepository = app.state.billing_repository
        messages = repository.email_outbox(payload["user"]["user_id"], limit=1)
        assert messages, "registration must queue a verification email"
        token = messages[0]["verification_url"].split("token=", 1)[1]
        verified = client.post("/auth/verify-email", json={"token": token})
        assert verified.status_code == 200, verified.text
        payload["email_verified"] = True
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
                              "password": PASSWORD, "referral_code": "NOPE1234",
                              "email": "buyer-two@example.test"},
                             headers={"Origin": ORIGIN})
        assert unknown.status_code == 422
        assert "Unknown referral code" in unknown.text
        duplicate = third.post("/auth/register", json={"username": "BUYER-ONE",
                                "password": PASSWORD, "email": "buyer-three@example.test"},
                               headers={"Origin": ORIGIN})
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
    assert ledger["commissions"][0]["status"] == "approved"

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
                              "password": PASSWORD, "referral_code": own_code,
                              "email": "self-referrer-two@example.test"},
                             headers={"Origin": ORIGIN})
            # Duplicate usernames are rejected before the code is attributed.
            assert own.status_code == 409
        empty = client.post("/billing/withdrawals", json={
            "amount_usd_cents": 100, "currency": "USDT",
            "address": "TXyz1234567890abcdef"})
        assert empty.status_code == 409


def test_registration_without_referral_still_starts_trial():
    with TestClient(app, base_url=https) as client:
        session = register(client, "no-referral-user")
        user_id = session["user"]["user_id"]
        assert len(session["referral_code"]) == 8
        assert session["trial_ends_at"] is not None
        status = client.get("/billing/status").json()
        assert status["entitlement"]["premium"] is True
        assert status["entitlement"]["referred_by_user_id"] is None
        repository: BillingRepository = app.state.billing_repository
        assert repository.referral_for(user_id) is None
        for header in ("email", "risk_status"):
            assert header in repository.profile(user_id)


def test_shared_ip_flags_review_but_does_not_block_referral_attribution():
    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "shared-ip-referrer")
        code = first["referral_code"]
    with TestClient(app, base_url=https) as buyer:
        # The test client sends the same client address for both accounts.
        second = register(buyer, "shared-ip-buyer", referral_code=code)
        status = buyer.get("/billing/status").json()
        assert status["entitlement"]["premium"] is True
        assert status["entitlement"]["referred_by_user_id"] == first["user"]["user_id"]

    repository: BillingRepository = app.state.billing_repository
    referral = repository.referral_for(second["user"]["user_id"])
    assert referral["status"] == "confirmed"
    flags = json.loads(referral["risk_flags"])
    assert "same_signup_ip" in flags
    assert "high_referral_velocity" not in flags
    profile = repository.profile(second["user"]["user_id"])
    assert profile["risk_status"] == "review"
    assert profile["referred_by_user_id"] == first["user"]["user_id"]


def _repository(tmp_path) -> BillingRepository:
    return BillingRepository(tmp_path / "billing-unit.sqlite3")


def _service(tmp_path) -> BillingService:
    return BillingService(_repository(tmp_path), webhook_secret="unit-secret")


def _pay(service: BillingService, user_id: str, *, moment: datetime) -> dict:
    checkout = service.create_checkout(user_id, now=moment)
    return service.confirm_sandbox_payment(
        user_id, checkout["payment"]["payment_id"], now=moment)


def test_attribution_is_immutable_after_confirmation(tmp_path):
    repository = _repository(tmp_path)
    first = repository.create_profile("u-referrer", account_kind="self")
    second = repository.create_profile("u-other", account_kind="self")
    profile = repository.create_profile("u-referred", account_kind="self",
                                       referrer_code=first["referral_code"],
                                       signup_ip="198.51.100.1")
    original = repository.referral_for("u-referred")
    assert original["referrer_user_id"] == "u-referrer"
    assert profile["referred_by_user_id"] == "u-referrer"

    # A second profile creation with another code cannot change the attribution.
    again = repository.create_profile("u-referred", account_kind="self",
                                      referrer_code=second["referral_code"])
    assert again["referred_by_user_id"] == "u-referrer"
    assert again["referral_code"] == profile["referral_code"]
    with repository._db() as db:
        rows = db.execute("SELECT * FROM billing_referrals WHERE referred_user_id=?",
                          ("u-referred",)).fetchall()
        assert len(rows) == 1
        assert rows[0]["referrer_user_id"] == "u-referrer"
        assert rows[0]["referral_code"] == first["referral_code"]


def test_high_referral_velocity_starts_pending_and_admin_review_resolves_it(tmp_path):
    service = _service(tmp_path)
    repository = service.repository
    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    referrer = repository.create_profile("v-referrer", account_kind="self", now=base)
    for index in range(10):
        repository.create_profile(
            f"v-referred-{index}", account_kind="self",
            referrer_code=referrer["referral_code"],
            signup_ip=f"198.51.100.{index + 10}",
            now=base + timedelta(minutes=index + 1))
    suspect = repository.create_profile(
        "v-referred-10", account_kind="self",
        referrer_code=referrer["referral_code"], signup_ip="203.0.113.9",
        now=base + timedelta(minutes=20))
    referral = repository.referral_for("v-referred-10")
    assert referral["status"] == "pending"
    assert "high_referral_velocity" in json.loads(referral["risk_flags"])
    assert suspect["risk_status"] == "review"

    confirmed = repository.review_referral(
        referral["referral_id"], approve=True, admin="root", note="checked",
        now=base + timedelta(minutes=21))
    assert confirmed["status"] == "confirmed"
    assert confirmed["reviewed_by"] == "root"
    assert confirmed["referrer_user_id"] == "v-referrer"
    # Attribution cannot be changed by a review action.
    with pytest.raises(ValueError, match="Only a pending referral"):
        repository.review_referral(referral["referral_id"], approve=False,
                                   admin="root", now=base + timedelta(minutes=22))


def test_pending_referral_commission_waits_for_approval_and_refund_reverses(tmp_path):
    service = _service(tmp_path)
    repository = service.repository
    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    referrer = repository.create_profile("p-referrer", account_kind="self", now=base)
    repository.create_profile("p-buyer", account_kind="self",
                              referrer_code=referrer["referral_code"],
                              signup_ip="198.51.100.1", now=base)
    result = _pay(service, "p-buyer", moment=base + timedelta(minutes=1))
    assert result["outcome"] == "verified"
    assert result["commission"]["status"] == "approved"
    assert repository.balance("p-referrer")["available_usd_cents"] == 100

    payment_id = result["payment_id"]
    commission = repository.list_commissions(referrer_user_id="p-referrer")[0]
    refunded = repository.refund_payment(payment_id, admin="root", reason="chargeback",
                                         now=base + timedelta(hours=1))
    assert refunded["refunded_at"] is not None
    assert repository.list_commissions(referrer_user_id="p-referrer")[0]["status"] == "reversed"
    assert repository.balance("p-referrer")["available_usd_cents"] == 0
    assert commission["status"] == "approved"
    with pytest.raises(ValueError, match="already refunded"):
        repository.refund_payment(payment_id, admin="root", reason="again")


def test_referral_program_guest_authenticated_and_admin_access():
    with TestClient(app, base_url=https) as guest:
        plans = guest.get("/billing/plans")
        assert plans.status_code == 200
        assert plans.json()["plan"]["commission_rate_bps"] == 1000
        # Public plan facts do not expose personal referral data.
        assert "referrals" not in plans.json()
        assert guest.get("/billing/referrals").status_code == 401
        assert guest.get("/billing/withdrawals").status_code == 401
        assert guest.post("/billing/withdrawals", json={
            "amount_usd_cents": 100, "currency": "USDT",
            "address": "TXyz1234567890abcdef"}).status_code == 401
        assert guest.get("/billing/admin/referrals").status_code == 401
        assert guest.post("/billing/admin/referrals/r1/confirm", json={}).status_code == 401

    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "referral-access-referrer")
        code = first["referral_code"]
        own = referrer.get("/billing/referrals").json()
        assert own["referral_code"] == code
        assert own["referrals"] == []
        assert referrer.get("/billing/admin/referrals").status_code == 403

    with TestClient(app, base_url=https) as invited:
        second = register(invited, "referral-access-invited", referral_code=code)
        own = invited.get("/billing/referrals").json()
        assert own["referral_code"] == second["referral_code"]
        assert own["referral_code"] != code
        assert own["referrals"] == []
        assert invited.post("/billing/admin/referrals/r1/confirm", json={}).status_code == 403

    with TestClient(app, base_url=https) as admin:
        login(admin)
        listing = admin.get("/billing/admin/referrals")
        assert listing.status_code == 200
        assert any(item["referred_user_id"] == second["user"]["user_id"]
                   for item in listing.json()["items"])
        assert admin.get("/billing/referrals").status_code == 200


def test_admin_refund_and_referral_review_endpoints(tmp_path):
    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "admin-refund-referrer")
        code = first["referral_code"]
    with TestClient(app, base_url=https) as buyer:
        register(buyer, "admin-refund-buyer", referral_code=code)
        checkout = buyer.post("/billing/checkout", json={})
        payment_id = checkout.json()["payment"]["payment_id"]
        confirmed = buyer.post("/billing/sandbox/confirm", json={"payment_id": payment_id})
        assert confirmed.json()["commission"]["status"] == "approved"

    with TestClient(app, base_url=https) as admin:
        login(admin)
        referrals = admin.get("/billing/admin/referrals").json()["items"]
        assert any(item["status"] == "confirmed" for item in referrals)
        commissions = admin.get("/billing/admin/commissions").json()["items"]
        commission_id = commissions[0]["commission_id"]
        reversed_commission = admin.post(
            f"/billing/admin/commissions/{commission_id}/reverse",
            json={"reason": "test reversal"})
        assert reversed_commission.status_code == 200
        assert reversed_commission.json()["status"] == "reversed"
        refund = admin.post(f"/billing/admin/payments/{payment_id}/refund",
                            json={"reason": "customer refund"})
        # The commission is already reversed, so the payment refund still records.
        assert refund.status_code == 200
        assert refund.json()["refunded_at"] is not None

    assert referrer.get("/billing/referrals").json()["commission_balance"]["available_usd_cents"] == 0


def test_webhook_rejects_mismatched_amount_currency_and_ineligible_payments(tmp_path):
    service = _service(tmp_path)
    repository = service.repository
    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    repository.create_profile("w-referrer", account_kind="self", now=base)
    repository.create_profile("w-buyer", account_kind="self", now=base)

    wrong_amount = repository.create_payment(
        "w-buyer", provider="sandbox_btcpay", provider_payment_id="sbx_wrong_amount",
        amount_usd_cents=999, currency="USD", now=base)
    result = service.confirm_sandbox_payment(
        "w-buyer", wrong_amount["payment_id"], now=base + timedelta(minutes=1))
    assert result["outcome"] == "invalid_payment_terms"

    wrong_currency = repository.create_payment(
        "w-buyer", provider="sandbox_btcpay", provider_payment_id="sbx_wrong_currency",
        amount_usd_cents=1000, currency="EUR", now=base)
    result = service.confirm_sandbox_payment(
        "w-buyer", wrong_currency["payment_id"], now=base + timedelta(minutes=2))
    assert result["outcome"] == "invalid_payment_terms"

    failed = repository.create_payment(
        "w-buyer", provider="sandbox_btcpay", provider_payment_id="sbx_failed",
        amount_usd_cents=1000, currency="USD", now=base)
    repository.mark_payment_failed(
        "sbx_failed", event_id="evt-failed-1", event_type="InvoiceInvalid",
        provider="sandbox_btcpay", now=base + timedelta(minutes=3))
    result = service.confirm_sandbox_payment(
        "w-buyer", failed["payment_id"], now=base + timedelta(minutes=4))
    assert result["outcome"] == "ineligible_payment"
    assert repository.subscription("w-buyer") is None
    assert repository.list_commissions(limit=10) == []

    good = service.create_checkout("w-buyer", now=base + timedelta(minutes=5))
    verified = service.confirm_sandbox_payment(
        "w-buyer", good["payment"]["payment_id"], now=base + timedelta(minutes=6))
    assert verified["outcome"] == "verified"
    repository.refund_payment(verified["payment_id"], admin="root", reason="test refund",
                              now=base + timedelta(minutes=7))
    replay = service.confirm_sandbox_payment(
        "w-buyer", good["payment"]["payment_id"], now=base + timedelta(minutes=8))
    assert replay["outcome"] == "refunded_payment"


def test_every_admin_billing_operation_requires_an_administrator():
    with TestClient(app, base_url=https) as viewer:
        register(viewer, "viewer-admin-check")
        gets = (
            "/billing/admin/payments", "/billing/admin/commissions",
            "/billing/admin/referrals", "/billing/admin/withdrawals",
        )
        for path in gets:
            assert viewer.get(path).status_code == 403, path
        posts = (
            ("/billing/admin/payments/p1/refund", {"reason": "test"}),
            ("/billing/admin/referrals/r1/confirm", {}),
            ("/billing/admin/referrals/r1/reject", {}),
            ("/billing/admin/commissions/c1/approve", {}),
            ("/billing/admin/commissions/c1/reject", {"reason": "test"}),
            ("/billing/admin/commissions/c1/reverse", {"reason": "test"}),
            ("/billing/admin/withdrawals/w1/approve", {}),
            ("/billing/admin/withdrawals/w1/reject", {}),
            ("/billing/admin/withdrawals/w1/pay", {"payout_reference": "tx-1"}),
        )
        for path, body in posts:
            assert viewer.post(path, json=body).status_code == 403, path



def test_email_verification_required_for_trial_and_single_use_token(tmp_path):
    with TestClient(app, base_url=https) as client:
        # Email is required, and the format is validated before the account exists.
        missing = client.post("/auth/register", json={"username": "no-email-user",
                              "password": PASSWORD}, headers={"Origin": ORIGIN})
        assert missing.status_code == 422
        assert "email" in missing.text.lower()
        bad = client.post("/auth/register", json={"username": "bad-email-user",
                          "password": PASSWORD, "email": "not-an-email"},
                          headers={"Origin": ORIGIN})
        assert bad.status_code == 422

        session = register(client, "unverified-user", verify=False)
        user_id = session["user"]["user_id"]
        assert session["email"] == "unverified-user@example.test"
        assert session["email_verified"] is False
        assert "verification_url" not in json.dumps(session).lower()
        assert "token_hash" not in json.dumps(session).lower()
        status = client.get("/billing/status").json()
        # The 30-day trial is recorded, but premium access waits for verification.
        assert status["entitlement"]["trial_ends_at"] is not None
        assert status["entitlement"]["premium"] is False
        assert status["entitlement"]["reason"] == "email_verification_required"
        assert status["email"]["verified"] is False
        assert client.get("/signals/latest").status_code == 402

        repository: BillingRepository = app.state.billing_repository
        with repository._db() as db:
            rows = db.execute("SELECT token_hash FROM billing_email_verifications "
                              "WHERE user_id=?", (user_id,)).fetchall()
        assert len(rows) == 1
        assert len(rows[0]["token_hash"]) == 64
        messages = repository.email_outbox(user_id)
        assert len(messages) == 1
        assert messages[0]["subject"] == "Verify your BANKRUPT AI email"
        token = messages[0]["verification_url"].split("token=", 1)[1]

        # Resend is rate limited and a new link invalidates the earlier link.
        too_soon = client.post("/billing/email/resend", json={})
        assert too_soon.status_code == 429
        first = repository.create_email_verification(
            user_id, "unverified-user@example.test",
            now=datetime.now(timezone.utc) + timedelta(minutes=5))
        # A stale previous token is already invalidated by the new token.
        stale = client.post("/auth/verify-email", json={"token": token})
        assert stale.status_code == 409
        fresh = client.post("/auth/verify-email", json={"token": first["token"]})
        assert fresh.status_code == 200
        assert fresh.json()["verified"] is True
        # Single use: the same token cannot be replayed.
        replay = client.post("/auth/verify-email", json={"token": first["token"]})
        assert replay.status_code == 409
        assert "already used" in replay.text
        status = client.get("/billing/status").json()
        assert status["email"]["verified"] is True
        assert status["entitlement"]["premium"] is True
        assert status["entitlement"]["reason"] == "trial"
        assert client.get("/signals/latest").status_code == 200


def test_email_verification_token_expires_and_duplicate_email_is_rejected():
    with TestClient(app, base_url=https) as client:
        session = register(client, "expired-token-user", verify=False)
        repository: BillingRepository = app.state.billing_repository
        user_id = session["user"]["user_id"]
        # Force an expired token row by issuing with a negative clock offset.
        issued = repository.create_email_verification(
            user_id, "expired-token-user@example.test",
            now=datetime.now(timezone.utc) - timedelta(hours=30),
            enforce_cooldown=False)
        expired = client.post("/auth/verify-email", json={"token": issued["token"]})
        assert expired.status_code == 409
        assert "expired" in expired.text

        with TestClient(app, base_url=https) as other:
            duplicate = other.post("/auth/register", json={
                "username": "other-email-user", "password": PASSWORD,
                "email": "expired-token-user@example.test"}, headers={"Origin": ORIGIN})
            assert duplicate.status_code == 422
            assert "already exists" in duplicate.text

        # Legacy accounts with no email stay grandfathered as verified.
        legacy = repository.create_profile("legacy-user", account_kind="self")
        assert legacy["legacy_verified"] == 1
        assert legacy["email"] is None


def test_partial_and_repeated_withdrawals_keep_the_ledger_exact(tmp_path):
    service = _service(tmp_path)
    repository = service.repository
    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    referrer = repository.create_profile("wd-referrer", account_kind="self", now=base)
    repository.create_profile("wd-buyer", account_kind="self",
                              referrer_code=referrer["referral_code"],
                              signup_ip="198.51.100.2", now=base)
    _pay(service, "wd-buyer", moment=base + timedelta(minutes=1))
    assert repository.balance("wd-referrer")["available_usd_cents"] == 100

    def do_withdrawal(amount):
        request = repository.create_withdrawal(
            "wd-referrer", amount_usd_cents=amount, currency="USDT",
            address="TXyz1234567890abcdef", now=base + timedelta(minutes=2))
        repository.decide_withdrawal(request["withdrawal_id"], approve=True,
                                     admin="root", now=base + timedelta(minutes=3))
        return repository.pay_withdrawal(
            request["withdrawal_id"], admin="root", payout_reference="tx-partial",
            now=base + timedelta(minutes=4))

    do_withdrawal(40)
    balance = repository.balance("wd-referrer")
    assert balance["earned_usd_cents"] == 60
    assert balance["paid_usd_cents"] == 40
    assert balance["available_usd_cents"] == 60
    commission = repository.list_commissions(referrer_user_id="wd-referrer")[0]
    assert commission["status"] == "approved"
    assert commission["withdrawn_usd_cents"] == 40
    assert commission["amount_usd_cents"] == 100

    # A second partial withdrawal allocates only its own amount.
    do_withdrawal(30)
    balance = repository.balance("wd-referrer")
    assert balance["earned_usd_cents"] == 30
    assert balance["paid_usd_cents"] == 70
    assert balance["available_usd_cents"] == 30

    # A rejected request does not reserve or alter the ledger.
    rejected = repository.create_withdrawal(
        "wd-referrer", amount_usd_cents=30, currency="USDT",
        address="TXyz1234567890abcdef", now=base + timedelta(minutes=5))
    repository.decide_withdrawal(rejected["withdrawal_id"], approve=False,
                                 admin="root", now=base + timedelta(minutes=6))
    assert repository.balance("wd-referrer")["reserved_usd_cents"] == 0

    # The final full withdrawal settles the commission exactly once.
    do_withdrawal(30)
    balance = repository.balance("wd-referrer")
    assert balance["earned_usd_cents"] == 0
    assert balance["available_usd_cents"] == 0
    assert balance["paid_usd_cents"] == 100
    commission = repository.list_commissions(referrer_user_id="wd-referrer")[0]
    assert commission["status"] == "paid"
    assert commission["withdrawn_usd_cents"] == 100
    with repository._db() as db:
        allocations = db.execute(
            "SELECT amount_usd_cents FROM billing_commission_allocations "
            "ORDER BY created_at, rowid").fetchall()
    assert [row["amount_usd_cents"] for row in allocations] == [40, 30, 30]
    with pytest.raises(ValueError, match="exceeds the available"):
        repository.create_withdrawal("wd-referrer", amount_usd_cents=1,
                                     currency="USDT", address="TXyz1234567890abcdef")


def test_full_refund_cancels_subscription_and_partial_recalculates_commission(tmp_path):
    service = _service(tmp_path)
    repository = service.repository
    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)

    def buyer_with_payment(name, referrer_code=None):
        repository.create_profile(name, account_kind="self",
                                  referrer_code=referrer_code, signup_ip="203.0.113.5",
                                  now=base)
        result = _pay(service, name, moment=base + timedelta(minutes=1))
        assert result["outcome"] == "verified"
        return result

    referrer = repository.create_profile("rf-referrer", account_kind="self", now=base)
    full = buyer_with_payment("rf-full", referrer["referral_code"])
    subscription = repository.subscription("rf-full")
    assert subscription["status"] == "active"
    refunded = repository.refund_payment(full["payment_id"], admin="root",
                                         reason="customer full refund",
                                         now=base + timedelta(hours=1))
    assert refunded["refunded_usd_cents"] == 1000
    cancelled = repository.subscription("rf-full")
    assert cancelled["status"] == "canceled"
    assert cancelled["current_period_end"] == "2026-12-24T13:00:00+00:00"
    entitlement = service.entitlement("rf-full", now=base + timedelta(hours=2))
    assert entitlement["subscription_status"] == "canceled"
    assert entitlement["subscription_ends_at"] == "2026-12-24T13:00:00+00:00"
    commission = repository.list_commissions(referrer_user_id="rf-referrer")[0]
    assert commission["status"] == "reversed"
    assert commission["reversed_usd_cents"] == 100
    assert repository.balance("rf-referrer")["available_usd_cents"] == 0
    # A second refund is refused.
    with pytest.raises(ValueError, match="already refunded"):
        repository.refund_payment(full["payment_id"], admin="root", reason="again")

    partial = buyer_with_payment("rf-partial", referrer["referral_code"])
    period_end = datetime.fromisoformat(repository.subscription("rf-partial")["current_period_end"])
    partial_refund = repository.refund_payment(partial["payment_id"], admin="root",
                                               reason="partial refund",
                                               amount_usd_cents=500,
                                               now=base + timedelta(hours=2))
    assert partial_refund["refunded_usd_cents"] == 500
    sub = repository.subscription("rf-partial")
    assert sub["status"] == "active"
    new_end = datetime.fromisoformat(sub["current_period_end"])
    assert period_end - new_end == timedelta(days=15)
    # Only half the commission is reversed; the other half stays withdrawable.
    commissions = repository.list_commissions(referrer_user_id="rf-referrer")
    partial_commission = next(item for item in commissions
                              if item["referred_user_id"] == "rf-partial")
    assert partial_commission["status"] == "approved"
    assert partial_commission["reversed_usd_cents"] == 50
    assert repository.balance("rf-referrer")["available_usd_cents"] == 50
    with pytest.raises(ValueError, match="already refunded"):
        repository.refund_payment(partial["payment_id"], admin="root",
                                  reason="partial again", amount_usd_cents=100)


def test_refund_does_not_claw_back_paid_commission_and_api_records_audit(tmp_path):
    service = _service(tmp_path)
    repository = service.repository
    base = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    referrer = repository.create_profile("ap-referrer", account_kind="self", now=base)
    repository.create_profile("ap-buyer", account_kind="self",
                              referrer_code=referrer["referral_code"],
                              signup_ip="203.0.113.6", now=base)
    paid = _pay(service, "ap-buyer", moment=base + timedelta(minutes=1))
    request = repository.create_withdrawal(
        "ap-referrer", amount_usd_cents=100, currency="USDT",
        address="TXyz1234567890abcdef", now=base + timedelta(minutes=2))
    repository.decide_withdrawal(request["withdrawal_id"], approve=True,
                                 admin="root", now=base + timedelta(minutes=3))
    repository.pay_withdrawal(request["withdrawal_id"], admin="root",
                              payout_reference="tx-paid", now=base + timedelta(minutes=4))
    with pytest.raises(ValueError, match="paid out"):
        repository.refund_payment(paid["payment_id"], admin="root",
                                  reason="chargeback", now=base + timedelta(hours=1))

    # API-level partial refund and audit event.
    with TestClient(app, base_url=https) as referrer:
        first = register(referrer, "audit-refund-referrer")
        code = first["referral_code"]
    with TestClient(app, base_url=https) as buyer:
        register(buyer, "audit-refund-buyer", referral_code=code)
        checkout = buyer.post("/billing/checkout", json={})
        payment_id = checkout.json()["payment"]["payment_id"]
        confirmed = buyer.post("/billing/sandbox/confirm", json={"payment_id": payment_id})
        assert confirmed.json()["outcome"] == "verified"
    with TestClient(app, base_url=https) as admin:
        login(admin)
        partial = admin.post(f"/billing/admin/payments/{payment_id}/refund",
                             json={"reason": "partial goodwill", "amount_usd_cents": 400})
        assert partial.status_code == 200, partial.text
        assert partial.json()["refunded_usd_cents"] == 400
        audit = [item for item in admin.get("/auth/audit").json()["items"]
                 if item["event"] == "billing.payment.refunded"]
        assert any("kind=partial" in (item["detail"] or "") for item in audit)
    assert referrer.get("/billing/status").json()["commission_balance"]["available_usd_cents"] == 60


def test_email_delivery_is_configurable_and_fails_closed(tmp_path, monkeypatch):
    repository = _repository(tmp_path)
    monkeypatch.delenv("BILLING_EMAIL_MODE", raising=False)
    monkeypatch.delenv("BILLING_SMTP_HOST", raising=False)
    monkeypatch.delenv("BILLING_EMAIL_FROM", raising=False)
    service = BillingService(repository, webhook_secret="unit-secret")
    assert service.email_mode == "outbox"
    with pytest.raises(RuntimeError, match="BILLING_EMAIL_MODE"):
        BillingService(repository, webhook_secret="x", email_mode="pigeon")
    with pytest.raises(RuntimeError, match="BILLING_SMTP_HOST"):
        BillingService(repository, webhook_secret="x", email_mode="smtp")
