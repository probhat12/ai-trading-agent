"""Firebase email authentication helpers.

The browser signs in with Firebase Email/Password and sends the Firebase ID
token to ``POST /auth/firebase/exchange``. This module verifies that token
against the project's public keys only: no service-account key is needed and
no secret is stored on the server. BANKRUPT AI keeps its own ``auth_users``
row as the authority for roles, restrictions, trials and billing.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

DEFAULT_PROJECT_ID = "bankrupt-ai"
DEFAULT_JWKS_URL = (
    "https://www.googleapis.com/service_accounts/v1/jwk/"
    "securetoken@system.gserviceaccount.com"
)
IDENTITY_TOOLKIT_BASE = "https://identitytoolkit.googleapis.com/v1"
AUTH_MODES = ("legacy", "dual", "firebase")
CLOCK_SKEW_SECONDS = 60
JWKS_CACHE_SECONDS = 3600
JWKS_REFRESH_MIN_SECONDS = 300
MAX_TOKEN_LENGTH = 8192
# DER DigestInfo prefix for SHA-256 (RFC 8017, EMSA-PKCS1-v1_5).
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")

logger = logging.getLogger(__name__)


class FirebaseAuthError(Exception):
    """Base error for Firebase sign-in rejection."""


class InvalidFirebaseToken(FirebaseAuthError):
    """The presented ID token failed verification."""


class EmailNotVerified(FirebaseAuthError):
    """The Firebase account email address has not been verified."""


@dataclass(frozen=True)
class VerifiedFirebaseIdentity:
    uid: str
    email: str | None
    email_verified: bool
    project_id: str
    auth_time: int
    sign_in_provider: str | None
    issued_at: int
    expires_at: int


def auth_mode() -> str:
    """Return ``legacy``, ``dual`` or ``firebase``. Unknown values fail closed."""
    mode = os.getenv("AUTH_MODE", "legacy").strip().casefold() or "legacy"
    if mode not in AUTH_MODES:
        raise RuntimeError("AUTH_MODE must be legacy, dual, or firebase.")
    return mode


def firebase_project_id() -> str:
    return os.getenv("FIREBASE_PROJECT_ID", DEFAULT_PROJECT_ID).strip() or DEFAULT_PROJECT_ID


def firebase_jwks_url() -> str:
    return os.getenv("FIREBASE_JWKS_URL", "").strip() or DEFAULT_JWKS_URL


def firebase_web_api_key() -> str:
    """Public Firebase web API key. It is not a secret; it identifies the project."""
    return os.getenv("FIREBASE_WEB_API_KEY", "").strip()


def normalize_email(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().casefold()
    return cleaned or None


def firebase_public_config() -> dict[str, Any]:
    """Public browser configuration. Never includes a server secret."""
    project = firebase_project_id()
    mode = auth_mode()
    return {
        "enabled": mode != "legacy",
        "mode": mode,
        "project_id": project,
        "auth_domain": (os.getenv("FIREBASE_AUTH_DOMAIN", "").strip()
                        or f"{project}.firebaseapp.com"),
        "api_key": firebase_web_api_key(),
    }


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment:
        raise InvalidFirebaseToken("Malformed token encoding.")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as exc:  # binascii.Error, UnicodeError, ValueError
        raise InvalidFirebaseToken("Malformed token encoding.") from exc


def _rsa_sha256_verify(modulus: int, exponent: int, signature: bytes, signed: bytes) -> bool:
    """Verify an RSASSA-PKCS1-v1_5 SHA-256 signature with public-key integer math."""
    if modulus <= 0 or exponent <= 1 or not signature:
        return False
    size = (modulus.bit_length() + 7) // 8
    if len(signature) > size:
        return False
    signature_int = int.from_bytes(signature, "big")
    if signature_int >= modulus:
        return False
    encoded = pow(signature_int, exponent, modulus).to_bytes(size, "big")
    digest_info = _SHA256_DIGEST_INFO + hashlib.sha256(signed).digest()
    padding_length = size - len(digest_info) - 3
    if padding_length < 8:
        return False
    expected = b"\x00\x01" + b"\xff" * padding_length + b"\x00" + digest_info
    return hmac.compare_digest(encoded, expected)


class JwksCache:
    """Cache the Firebase signing keys (kid -> RSA modulus/exponent)."""

    def __init__(self, url: str, *, fetcher=None, clock=time.time):
        self.url = url
        self._fetcher = fetcher
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, tuple[int, int]] = {}
        self._fetched_at = 0.0

    def _fetch(self) -> dict[str, tuple[int, int]]:
        if self._fetcher is not None:
            data = self._fetcher(self.url)
        else:
            response = httpx.get(self.url, timeout=10.0,
                                 headers={"Accept": "application/json"})
            response.raise_for_status()
            data = response.json()
        keys: dict[str, tuple[int, int]] = {}
        for item in (data or {}).get("keys", []):
            if not isinstance(item, dict) or item.get("kty") != "RSA":
                continue
            kid = item.get("kid")
            if not isinstance(kid, str) or not kid:
                continue
            try:
                modulus = int.from_bytes(_b64url_decode(item["n"]), "big")
                exponent = int.from_bytes(_b64url_decode(item["e"]), "big")
            except Exception:
                continue
            if modulus > 0 and exponent > 1:
                keys[kid] = (modulus, exponent)
        return keys

    def public_key(self, kid: str) -> tuple[int, int] | None:
        now = self._clock()
        with self._lock:
            if kid in self._keys and (now - self._fetched_at) < JWKS_CACHE_SECONDS:
                return self._keys[kid]
            if (now - self._fetched_at) < JWKS_REFRESH_MIN_SECONDS and kid not in self._keys:
                return None
            try:
                keys = self._fetch()
            except Exception as exc:  # network failure must not crash the request
                logger.warning("Firebase key fetch failed: %s", type(exc).__name__)
                return self._keys.get(kid)
            if keys:
                self._keys = keys
                self._fetched_at = now
            return self._keys.get(kid)


_default_caches: dict[str, JwksCache] = {}
_default_caches_lock = threading.Lock()


def _cache_for(url: str) -> JwksCache:
    with _default_caches_lock:
        cache = _default_caches.get(url)
        if cache is None:
            cache = JwksCache(url)
            _default_caches[url] = cache
        return cache


def _number_claim(payload: dict[str, Any], name: str) -> float | None:
    value = payload.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def verify_firebase_id_token(token: str, *, now: float | None = None,
                             cache: JwksCache | None = None,
                             project_id: str | None = None) -> VerifiedFirebaseIdentity:
    """Verify a Firebase ID token against the project's public JWKS.

    Checks algorithm, key, signature, issuer, audience, subject, expiry and
    issue/authentication times with 60 seconds of clock skew.
    """
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_LENGTH:
        raise InvalidFirebaseToken("Token is missing or too long.")
    parts = token.split(".")
    if len(parts) != 3:
        raise InvalidFirebaseToken("Token is not a JWT.")
    header_segment, payload_segment, signature_segment = parts
    try:
        header = json.loads(_b64url_decode(header_segment))
        payload = json.loads(_b64url_decode(payload_segment))
        signed = f"{header_segment}.{payload_segment}".encode("ascii")
    except (ValueError, UnicodeError) as exc:
        raise InvalidFirebaseToken("Token header or payload is malformed.") from exc
    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise InvalidFirebaseToken("Token header or payload is malformed.")
    if header.get("alg") != "RS256":
        raise InvalidFirebaseToken("Unsupported token algorithm.")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise InvalidFirebaseToken("Token key id is missing.")
    signature = _b64url_decode(signature_segment)
    project = project_id or firebase_project_id()
    key_cache = cache if cache is not None else _cache_for(firebase_jwks_url())
    key = key_cache.public_key(kid)
    if key is None:
        raise InvalidFirebaseToken("Token signing key is unknown.")
    if not _rsa_sha256_verify(key[0], key[1], signature, signed):
        raise InvalidFirebaseToken("Token signature is not valid.")

    current = float(now if now is not None else time.time())
    issuer = f"https://securetoken.google.com/{project}"
    if payload.get("iss") != issuer or payload.get("aud") != project:
        raise InvalidFirebaseToken("Token project is not accepted.")
    expires_at = _number_claim(payload, "exp")
    issued_at = _number_claim(payload, "iat")
    auth_time = _number_claim(payload, "auth_time")
    if expires_at is None or issued_at is None or auth_time is None:
        raise InvalidFirebaseToken("Token timing claims are missing.")
    if expires_at <= current - CLOCK_SKEW_SECONDS:
        raise InvalidFirebaseToken("Token has expired.")
    if issued_at > current + CLOCK_SKEW_SECONDS:
        raise InvalidFirebaseToken("Token was issued in the future.")
    if auth_time > current + CLOCK_SKEW_SECONDS:
        raise InvalidFirebaseToken("Token authentication time is in the future.")
    subject = payload.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 128:
        raise InvalidFirebaseToken("Token subject is missing.")
    raw_email = payload.get("email")
    email = normalize_email(raw_email) if isinstance(raw_email, str) else None
    firebase_claim = payload.get("firebase")
    provider = firebase_claim.get("sign_in_provider") if isinstance(firebase_claim, dict) else None
    return VerifiedFirebaseIdentity(
        uid=subject.strip(),
        email=email,
        email_verified=payload.get("email_verified") is True,
        project_id=project,
        auth_time=int(auth_time),
        sign_in_provider=provider if isinstance(provider, str) else None,
        issued_at=int(issued_at),
        expires_at=int(expires_at),
    )


def send_firebase_password_reset(email: str, *, api_key: str | None = None,
                                 timeout: float = 10.0,
                                 transport: httpx.BaseTransport | None = None) -> bool:
    """Ask Firebase to email a password-reset link. Returns False on any failure."""
    key = (api_key if api_key is not None else firebase_web_api_key()).strip()
    if not key or not email:
        return False
    url = f"{IDENTITY_TOOLKIT_BASE}/accounts:sendOobCode"
    try:
        with httpx.Client(timeout=timeout, transport=transport) as client:
            response = client.post(url, params={"key": key},
                                   json={"requestType": "PASSWORD_RESET", "email": email})
    except httpx.HTTPError as exc:
        logger.warning("Firebase password reset request failed: %s", type(exc).__name__)
        return False
    if response.status_code != 200:
        logger.warning("Firebase password reset was rejected with HTTP %s", response.status_code)
        return False
    return True


def utc_timestamp(value: datetime | None = None) -> str:
    return (value or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
