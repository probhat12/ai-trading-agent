from __future__ import annotations

import base64
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from app import firebase_auth
from app.main import app
from conftest import login

# Fixed 2048-bit RSA test key pair. It is used ONLY to sign test tokens; the
# public half is served by a fake JWKS fetcher. No real Firebase credential.
RSA_N = int(
    "db144aacb83b64e858f6714ee2ddc4c1837765233a6ce42ad1255123c4fec5f77"
    "1ee6c7a5c3f49a3ecc45930e3e156d9e9693448540b4f242442ea8c08e1ff8dfa"
    "40e654348d14e7e84b87441f9eda4e0bf916c665f5a78264f8be1d5b596caf3ab"
    "2c481a5093b046b4198139f946d55ec42b2cb06afe6138bde6f737f4d8e6a796"
    "f2d2fba9698765bada7d92cedae3c7c2e62b7f14f1e522a0780b3f30ff4b9c5e"
    "1801544bf29bebc62e9b54ea8d624836b5dba21ef238b0fbb38cb8883924c323"
    "48acbaa9e804a9522bbd50604877742a1199cc7b18b2f2641146f85976f0b2ee"
    "88f9b14f62bd6cb81f903127ede5ef310317392c961a87960eccb972e8f23", 16)
RSA_E = 65537
RSA_D = int(
    "613085584e7afaef20d863b80d6938ea687a4541f59f6d31998b268de9cce4e2"
    "3b86fc54e42ba76db391ffc772b0fb28bd25d0eded6afef717a7200a73be5ef3"
    "0b7c533234060aaa3f2192a6a42882cc70ff561d3a0a5affbbefa5d7bc38d5c0"
    "7f17e399682fca20d1bc4dcd16d47014d83556c03efd35e2a200520d39029d14"
    "c880d8c66a5a52c2dc1dc0797b0977d49e152e6088e54d97da7e044c4be6ed1a"
    "cfcb1a9340d43d6d50bd878c195323e25c6048fc8290f1deac401da302b87cd3"
    "de212c9b19d892d822c014251c02aa75ec9375beadf3f9d1a817005c977853e7"
    "1c3198b58eaadc0c05bd24f996a3a94b5587f53a62d9dea06fbf438891be00d1", 16)
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


TEST_JWKS = {"keys": [{
    "kty": "RSA", "kid": "test-key", "alg": "RS256", "use": "sig",
    "n": _b64(RSA_N.to_bytes(256, "big")),
    "e": _b64(RSA_E.to_bytes(3, "big")),
}]}


def make_token(*, uid: str = "firebase-uid-1", email: str = "new@example.test",
               email_verified: bool = True, project: str = "bankrupt-ai",
               issuer: str | None = None, audience: str | None = None,
               exp: float | None = None, iat: float | None = None,
               auth_time: float | None = None, kid: str = "test-key",
               alg: str = "RS256", extra: dict | None = None,
               private_d: int | None = None) -> str:
    now = time.time()
    header = {"alg": alg, "kid": kid, "typ": "JWT"}
    payload = {
        "iss": issuer or f"https://securetoken.google.com/{project}",
        "aud": audience or project,
        "sub": uid, "user_id": uid,
        "email": email, "email_verified": email_verified,
        "iat": now if iat is None else iat,
        "exp": now + 3600 if exp is None else exp,
        "auth_time": now if auth_time is None else auth_time,
        "firebase": {"sign_in_provider": "password"},
    }
    if extra:
        payload.update(extra)
    head = _b64(json.dumps(header, separators=(",", ":")).encode())
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    signed = f"{head}.{body}".encode("ascii")
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(signed).digest()
    size = (RSA_N.bit_length() + 7) // 8
    encoded = b"\x00\x01" + b"\xff" * (size - len(digest_info) - 3) + b"\x00" + digest_info
    signature = pow(int.from_bytes(encoded, "big"), private_d or RSA_D, RSA_N)
    return f"{head}.{body}.{_b64(signature.to_bytes(size, 'big'))}"


@pytest.fixture(autouse=True)
def _firebase_environment(monkeypatch):
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("AUTH_DEV_BYPASS", "false")
    monkeypatch.setenv("AUTH_MODE", "dual")
    monkeypatch.setenv("FIREBASE_PROJECT_ID", "bankrupt-ai")
    monkeypatch.setenv("FIREBASE_WEB_API_KEY", "test-web-key")
    monkeypatch.setenv("FIREBASE_JWKS_URL", "https://jwks.test/keys")
    monkeypatch.setattr(
        firebase_auth, "_cache_for",
        lambda url: firebase_auth.JwksCache(url, fetcher=lambda _url: TEST_JWKS))


def _exchange(client: TestClient, token: str, referral_code: str | None = None):
    body = {"id_token": token}
    if referral_code:
        body["referral_code"] = referral_code
    return client.post("/auth/firebase/exchange", json=body,
                       headers={"Origin": "https://testserver"})


def _register(client: TestClient, username: str, email: str,
              password: str = "a strong password 123", referral_code: str | None = None) -> dict:
    body = {"username": username, "password": password, "email": email}
    if referral_code:
        body["referral_code"] = referral_code
    response = client.post("/auth/register", json=body, headers={"Origin": "https://testserver"})
    assert response.status_code == 201, response.text
    return response.json()


def _auth_counts() -> tuple[int, int, int]:
    with app.state.auth._db() as db:
        users = db.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0]
        links = db.execute("SELECT COUNT(*) FROM auth_firebase_links").fetchone()[0]
    with app.state.billing_repository._db() as db:
        profiles = db.execute("SELECT COUNT(*) FROM billing_profiles").fetchone()[0]
    return users, profiles, links


def test_token_verification_accepts_valid_and_rejects_tampering_expiry_audience_issuer_alg():
    identity = firebase_auth.verify_firebase_id_token(
        make_token(uid="uid-verify", email="Verify@Example.Test"))
    assert identity.uid == "uid-verify"
    assert identity.email == "verify@example.test"
    assert identity.email_verified is True
    assert identity.project_id == "bankrupt-ai"

    now = time.time()
    bad_tokens = [
        make_token(exp=now - 120),                       # expired
        make_token(iat=now + 600),                       # issued in the future
        make_token(auth_time=now + 600),                 # auth time in the future
        make_token(audience="other-project"),            # wrong audience
        make_token(issuer="https://securetoken.google.com/other"),  # wrong issuer
        make_token(alg="HS256"),                         # wrong algorithm
        make_token(kid="unknown-key"),                   # unknown signing key
        make_token(private_d=12345),                     # wrong signature
        make_token(project="other-project"),             # other project
    ]
    for token in bad_tokens:
        with pytest.raises(firebase_auth.InvalidFirebaseToken):
            firebase_auth.verify_firebase_id_token(token)
    # Tampering with the payload keeps the original signature and must fail.
    head, _body, sig = make_token(uid="uid-tamper").split(".")
    forged = _b64(json.dumps({"iss": "https://securetoken.google.com/bankrupt-ai",
                              "aud": "bankrupt-ai", "sub": "uid-admin",
                              "exp": now + 3600, "iat": now, "auth_time": now}).encode())
    with pytest.raises(firebase_auth.InvalidFirebaseToken):
        firebase_auth.verify_firebase_id_token(f"{head}.{forged}.{sig}")


def test_firebase_signup_creates_verified_viewer_with_trial_and_session():
    with TestClient(app, base_url="https://testserver") as client:
        response = _exchange(client, make_token(uid="uid-new", email="Alice@Example.Test"))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["user"]["role"] == "viewer"
        assert body["user"]["username"] == "alice"
        assert body["firebase"] == {"linked_now": True, "method": "firebase_signup"}
        cookie = response.headers["set-cookie"]
        assert "__Host-signal_session=" in cookie and "HttpOnly" in cookie
        assert "Secure" in cookie and "SameSite=strict" in cookie
        assert "password" not in response.text.lower()

        session = client.get("/auth/session").json()
        assert session["user"]["user_id"] == body["user"]["user_id"]
        assert client.get("/signals/latest").status_code == 200

        entitlement = app.state.billing.entitlement(body["user"]["user_id"])
        assert entitlement["premium"] is True
        assert entitlement["reason"] == "trial"
        assert entitlement["email"] == "alice@example.test"
        assert entitlement["email_verified"] is True

        # The Firebase account stores only an unusable random password hash.
        with app.state.auth._db() as db:
            row = db.execute("SELECT password_hash FROM auth_users WHERE user_id=?",
                             (body["user"]["user_id"],)).fetchone()
            assert isinstance(bytes(row["password_hash"]), bytes)
            link = db.execute("SELECT * FROM auth_firebase_links WHERE firebase_uid=?",
                              ("uid-new",)).fetchone()
            assert link["link_method"] == "firebase_signup"
            assert link["email_normalized"] == "alice@example.test"
        legacy = client.post("/auth/login", json={"username": "alice", "password": "anything at all 123"},
                             headers={"Origin": "https://testserver"})
        assert legacy.status_code == 401


def test_repeat_exchange_returns_same_account_and_no_duplicate_profile_or_referral():
    with TestClient(app, base_url="https://testserver") as client:
        referrer = _register(client, "referrer-one", "referrer@example.test")
        code = referrer["referral_code"]
        before = _auth_counts()
        first = _exchange(client, make_token(uid="uid-repeat", email="repeat@example.test"), code)
        assert first.status_code == 200, first.text
        user_id = first.json()["user"]["user_id"]
        after_first = _auth_counts()
        assert after_first == (before[0] + 1, before[1] + 1, before[2] + 1)
        with app.state.billing_repository._db() as db:
            referrals = db.execute("SELECT COUNT(*) FROM billing_referrals").fetchone()[0]
        assert referrals == 1

        second = _exchange(client, make_token(uid="uid-repeat", email="repeat@example.test"), code)
        assert second.status_code == 200, second.text
        assert second.json()["user"]["user_id"] == user_id
        assert second.json()["firebase"] == {"linked_now": False, "method": "firebase_signup"}
        assert _auth_counts() == after_first
        with app.state.billing_repository._db() as db:
            assert db.execute("SELECT COUNT(*) FROM billing_referrals").fetchone()[0] == 1
        profile = app.state.billing_repository.profile(user_id)
        assert profile["referred_by_user_id"] == referrer["user"]["user_id"]


def test_existing_account_linking_preserves_username_role_trial_referral_and_password_hash():
    with TestClient(app, base_url="https://testserver") as client:
        referrer = _register(client, "referrer-two", "referrer2@example.test")
        legacy = _register(client, "bob-legacy", "bob@example.test", referral_code=referrer["referral_code"])
        user_id = legacy["user"]["user_id"]
        profile_before = app.state.billing_repository.profile(user_id)
        with app.state.auth._db() as db:
            hash_before = bytes(db.execute("SELECT password_hash FROM auth_users WHERE user_id=?",
                                           (user_id,)).fetchone()["password_hash"])
        identities_before = _auth_counts()

        linked = _exchange(client, make_token(uid="uid-bob", email="BOB@example.test"))
        assert linked.status_code == 200, linked.text
        body = linked.json()
        assert body["user"]["user_id"] == user_id
        assert body["user"]["username"] == "bob-legacy"
        assert body["user"]["role"] == "viewer"
        assert body["firebase"] == {"linked_now": True, "method": "verified_email_claim"}
        # No duplicate account, profile or link was created.
        users, profiles, links = _auth_counts()
        assert users == identities_before[0] and profiles == identities_before[1]
        assert links == identities_before[2] + 1

        with app.state.auth._db() as db:
            hash_after = bytes(db.execute("SELECT password_hash FROM auth_users WHERE user_id=?",
                                          (user_id,)).fetchone()["password_hash"])
        assert hash_after == hash_before  # no password copy or rewrite
        profile_after = app.state.billing_repository.profile(user_id)
        assert profile_after["email_verified_at"] is not None
        assert profile_after["trial_ends_at"] == profile_before["trial_ends_at"]
        assert profile_after["trial_started_at"] == profile_before["trial_started_at"]
        assert profile_after["referred_by_user_id"] == profile_before["referred_by_user_id"]
        with app.state.billing_repository._db() as db:
            assert db.execute("SELECT COUNT(*) FROM billing_referrals WHERE referred_user_id=?",
                              (user_id,)).fetchone()[0] == 1
        entitlement = app.state.billing.entitlement(user_id)
        assert entitlement["premium"] is True
        assert entitlement["reason"] == "trial"
        assert entitlement["referral_code"] == profile_before["referral_code"]
        audit = app.state.auth.list_audit(limit=20)
        assert any(item["event"] == "firebase.link" and item["target"] == user_id for item in audit)


def test_unverified_email_is_refused_without_creating_account_or_link():
    with TestClient(app, base_url="https://testserver") as client:
        legacy = _register(client, "carol-legacy", "carol@example.test")
        before = _auth_counts()
        refused = _exchange(client, make_token(uid="uid-carol", email="carol@example.test",
                                               email_verified=False))
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "email_verification_required"
        assert _auth_counts() == before
        assert app.state.billing_repository.profile(legacy["user"]["user_id"])["email_verified_at"] is None
        assert app.state.auth.firebase_link_by_email("carol@example.test") is None

        new_refused = _exchange(client, make_token(uid="uid-unverified", email="fresh@example.test",
                                                   email_verified=False))
        assert new_refused.status_code == 403
        assert _auth_counts() == before


def test_linking_refuses_duplicate_firebase_identities_and_email_takeover():
    with TestClient(app, base_url="https://testserver") as client:
        first = _exchange(client, make_token(uid="uid-first", email="dupe@example.test"))
        assert first.status_code == 200
        user_id = first.json()["user"]["user_id"]
        before = _auth_counts()

        # A different Firebase UID with the same verified email is refused.
        second = _exchange(client, make_token(uid="uid-second", email="dupe@example.test"))
        assert second.status_code == 409
        assert second.json()["detail"]["code"] == "firebase_link_conflict"
        assert _auth_counts() == before

        # A different Firebase UID cannot take over an existing unlinked account
        # when that account email is owned by another linked sign-in.
        _register(client, "dave-legacy", "dave@example.test")
        linked_dave = _exchange(client, make_token(uid="uid-dave", email="dave@example.test"))
        assert linked_dave.status_code == 200
        with app.state.auth._db() as db:
            dave_id = db.execute("SELECT user_id FROM auth_users WHERE username='dave-legacy'").fetchone()[0]
        assert linked_dave.json()["user"]["user_id"] == dave_id
        takeover = _exchange(client, make_token(uid="uid-other", email="dave@example.test"))
        assert takeover.status_code == 409
        with app.state.auth._db() as db:
            assert db.execute("SELECT COUNT(*) FROM auth_firebase_links WHERE user_id=?",
                              (dave_id,)).fetchone()[0] == 1
        assert user_id


def test_admin_accounts_require_operator_link_and_role_claims_are_ignored():
    with TestClient(app, base_url="https://testserver") as client:
        legacy = _register(client, "ops-lead", "ops@example.test")
        ops_id = legacy["user"]["user_id"]
        with app.state.auth._db() as db:
            db.execute("UPDATE auth_users SET role='admin', admin_role='support' WHERE user_id=?",
                       (ops_id,))
        refused = _exchange(client, make_token(uid="uid-ops", email="ops@example.test"))
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "admin_link_required"
        assert app.state.auth.firebase_link_by_user(ops_id) is None

        with TestClient(app, base_url="https://testserver") as admin:
            login(admin)
            mismatch = admin.post("/auth/firebase/links", json={
                "user_id": ops_id, "firebase_uid": "uid-ops", "email": "other@example.test"})
            assert mismatch.status_code == 422
            created = admin.post("/auth/firebase/links", json={
                "user_id": ops_id, "firebase_uid": "uid-ops", "email": "ops@example.test"})
            assert created.status_code == 201, created.text
            assert created.json()["link_method"] == "admin"
            links = admin.get("/auth/firebase/links")
            assert links.status_code == 200
            assert any(item["firebase_uid"] == "uid-ops" for item in links.json()["items"])

        linked = _exchange(client, make_token(
            uid="uid-ops", email="ops@example.test",
            extra={"role": "viewer", "admin": True, "admin_role": "owner"}))
        assert linked.status_code == 200, linked.text
        assert linked.json()["user"]["user_id"] == ops_id
        assert linked.json()["user"]["role"] == "admin"

        # A brand-new Firebase user with privileged token claims stays a viewer.
        fresh = _exchange(client, make_token(
            uid="uid-claims", email="claims@example.test",
            extra={"role": "admin", "admin": True, "admin_role": "owner"}))
        assert fresh.status_code == 200, fresh.text
        assert fresh.json()["user"]["role"] == "viewer"
        assert app.state.billing.entitlement(fresh.json()["user"]["user_id"])["reason"] == "trial"
        # Regular viewers cannot list or create links; anonymous requests get 401.
        assert client.get("/auth/firebase/links").status_code == 403
        assert client.post("/auth/firebase/links", json={
            "user_id": ops_id, "firebase_uid": "uid-x"}).status_code == 403
        with TestClient(app, base_url="https://testserver") as anonymous:
            assert anonymous.get("/auth/firebase/links").status_code == 401
            assert anonymous.post("/auth/firebase/links", json={
                "user_id": ops_id, "firebase_uid": "uid-x"}).status_code == 401


def test_username_collision_gets_suffix_and_never_overwrites_existing_account():
    with TestClient(app, base_url="https://testserver") as client:
        existing = _register(client, "alice", "alice@legacy.example")
        created = _exchange(client, make_token(uid="uid-alice2", email="alice@other.example"))
        assert created.status_code == 200, created.text
        assert created.json()["user"]["username"] == "alice-2"
        assert created.json()["user"]["user_id"] != existing["user"]["user_id"]
        assert app.state.auth.get_user(existing["user"]["user_id"]).username == "alice"


def test_auth_mode_switches_legacy_and_firebase_paths(monkeypatch):
    with TestClient(app, base_url="https://testserver") as client:
        monkeypatch.setenv("AUTH_MODE", "legacy")
        assert _exchange(client, make_token()).status_code == 404
        assert client.post("/auth/firebase/claim/start", json={"email": "x@example.test"},
                           headers={"Origin": "https://testserver"}).status_code == 404
        assert login(client).status_code == 200

        monkeypatch.setenv("AUTH_MODE", "firebase")
        blocked_login = client.post("/auth/login", json={
            "username": "workspace-admin", "password": "correct horse battery staple 42"},
            headers={"Origin": "https://testserver"})
        assert blocked_login.status_code == 410
        assert blocked_login.json()["detail"]["code"] == "use_firebase_signin"
        blocked_register = client.post("/auth/register", json={
            "username": "new-viewer", "password": "a strong password 123",
            "email": "new-viewer@example.test"}, headers={"Origin": "https://testserver"})
        assert blocked_register.status_code == 410
        allowed = _exchange(client, make_token(uid="uid-firebase-mode", email="fm@example.test"))
        assert allowed.status_code == 200, allowed.text

        monkeypatch.setenv("AUTH_MODE", "bogus")
        with pytest.raises(RuntimeError):
            firebase_auth.auth_mode()


def test_exchange_and_claim_rate_limits(monkeypatch):
    with TestClient(app, base_url="https://testserver") as client:
        statuses = []
        for _ in range(61):
            statuses.append(_exchange(client, "not-a-valid-token-but-long-enough").status_code)
        assert statuses[:60] == [401] * 60
        assert statuses[60] == 429

    with TestClient(app, base_url="https://testserver") as client:
        claim_statuses = []
        for _ in range(6):
            claim_statuses.append(client.post(
                "/auth/firebase/claim/start", json={"email": "nobody@example.test"},
                headers={"Origin": "https://testserver"}).status_code)
        assert claim_statuses[:5] == [200] * 5
        assert claim_statuses[5] == 429


def test_claim_start_is_generic_and_sends_only_for_eligible_viewer(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(firebase_auth, "send_firebase_password_reset",
                        lambda email, **kwargs: (sent.append(email), True)[1])
    with TestClient(app, base_url="https://testserver") as client:
        _register(client, "erin-viewer", "erin@example.test")
        response = client.post("/auth/firebase/claim/start", json={"email": "ERIN@example.test"},
                               headers={"Origin": "https://testserver"})
        assert response.status_code == 200
        assert response.json() == {"ok": True, "message":
                                   "If an account exists for that email, a password reset link has been sent."}
        assert sent == ["erin@example.test"]

        unknown = client.post("/auth/firebase/claim/start", json={"email": "missing@example.test"},
                              headers={"Origin": "https://testserver"})
        assert unknown.status_code == 200
        assert unknown.json() == response.json()
        assert sent == ["erin@example.test"]

        # Admin accounts are never eligible for self-service claiming.
        _register(client, "frank-support", "frank@example.test")
        with app.state.auth._db() as db:
            db.execute("UPDATE auth_users SET role='admin', admin_role='support' WHERE username='frank-support'")
        admin_claim = client.post("/auth/firebase/claim/start", json={"email": "frank@example.test"},
                                  headers={"Origin": "https://testserver"})
        assert admin_claim.status_code == 200
        assert sent == ["erin@example.test"]

        # Already linked accounts get the same generic response and no email.
        _exchange(client, make_token(uid="uid-erin", email="erin@example.test"))
        linked_claim = client.post("/auth/firebase/claim/start", json={"email": "erin@example.test"},
                                   headers={"Origin": "https://testserver"})
        assert linked_claim.status_code == 200
        assert sent == ["erin@example.test"]


def test_inactive_firebase_account_is_refused_and_logout_revokes_session():
    with TestClient(app, base_url="https://testserver") as client:
        response = _exchange(client, make_token(uid="uid-inactive", email="inactive@example.test"))
        assert response.status_code == 200
        body = response.json()
        user_id = body["user"]["user_id"]
        csrf = body["csrf_token"]
        client.headers.update({"Origin": "https://testserver", "X-CSRF-Token": csrf})
        assert client.post("/auth/logout", json={}).status_code == 200
        assert client.get("/signals/latest").status_code == 401

        with TestClient(app, base_url="https://testserver") as admin:
            login(admin)
            updated = admin.patch(f"/auth/users/{user_id}", json={"active": False})
            assert updated.status_code == 200
        refused = _exchange(client, make_token(uid="uid-inactive", email="inactive@example.test"))
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "account_disabled"


def test_entitlement_is_enforced_on_premium_paths_for_firebase_accounts():
    with TestClient(app, base_url="https://testserver") as client:
        response = _exchange(client, make_token(uid="uid-gate", email="gate@example.test"))
        assert response.status_code == 200
        user_id = response.json()["user"]["user_id"]
        assert client.get("/signals/latest").status_code == 200
        assert client.get("/instruments").status_code != 401

        # Expire the trial: premium API paths become 402, public reads stay open.
        with app.state.billing_repository._db() as db:
            db.execute("UPDATE billing_profiles SET trial_ends_at='2020-01-01T00:00:00+00:00' WHERE user_id=?",
                       (user_id,))
        gated = client.get("/signals/latest")
        assert gated.status_code == 402
        assert gated.json()["code"] == "subscription_required"
        assert client.get("/instruments").status_code != 401
        assert client.get("/billing/status").status_code == 200
        assert client.get("/whales/events").status_code == 402
        assert client.get("/perpetuals/exchanges").status_code == 402


def test_firebase_public_config_exposes_only_public_values():
    with TestClient(app, base_url="https://testserver") as client:
        response = client.get("/auth/firebase/config")
        assert response.status_code == 200
        assert response.json() == {
            "enabled": True, "mode": "dual", "project_id": "bankrupt-ai",
            "auth_domain": "bankrupt-ai.firebaseapp.com", "api_key": "test-web-key"}
        me = client.get("/auth/firebase/me")
        assert me.status_code == 401
        body = _exchange(client, make_token(uid="uid-me", email="me@example.test")).json()
        client.headers.update({"Origin": "https://testserver", "X-CSRF-Token": body["csrf_token"]})
        me = client.get("/auth/firebase/me").json()
        assert me["linked"] is True and me["email"] == "me@example.test"
        assert me["link_method"] == "firebase_signup"
