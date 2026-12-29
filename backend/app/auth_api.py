"""Authentication endpoints and request-level authorization guards."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import secrets
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse

from app.auth import (AuthenticationRepository, AuthUser, FirebaseLinkConflict,
                      SESSION_HOURS, admin_permissions, normalize_username,
                      validate_password)
from app.billing.access import is_premium_path, PREMIUM_README
from app import firebase_auth


def auth_bypass_enabled() -> bool:
    """Local-development authentication bypass, explicitly opt-in.

    Authentication remains enforced in staging and production, and also in a
    development process that did not set ``AUTH_DEV_BYPASS=true``. A missing
    ``APP_ENV`` therefore fails closed instead of silently exposing the API.
    This helper is evaluated at request time so tests can override it.
    """
    return (os.getenv("APP_ENV", "development").casefold() == "development"
            and os.getenv("AUTH_DEV_BYPASS", "false").casefold() == "true")


_DEV_BYPASS_USER = AuthUser(
    user_id="local-dev-bypass",
    username="local-dev",
    role="admin",
    active=True,
    created_at="1970-01-01T00:00:00+00:00",
)

COOKIE_NAME = "__Host-signal_session"
DEV_COOKIE_NAME = "signal_session"
router = APIRouter(prefix="/auth", tags=["authentication"])
logger = logging.getLogger(__name__)


def _audit(repository: AuthenticationRepository, event: str, **fields) -> None:
    """Best-effort audit write: a logging failure must not break sign-in."""
    try:
        repository.record_audit(event, **fields)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Audit event %s could not be persisted: %s", event, type(exc).__name__)


def auth_database_path() -> str:
    configured = os.getenv("AUTH_DB_PATH", "").strip()
    if configured:
        return configured
    signal_path = os.getenv("SIGNAL_DB_PATH", "data/signals.sqlite3")
    if signal_path == ":memory:":
        raise RuntimeError("Set AUTH_DB_PATH to a persistent file when SIGNAL_DB_PATH is :memory:.")
    return f"{signal_path}.auth.sqlite3"


def cookie_name() -> str:
    return COOKIE_NAME if os.getenv("AUTH_COOKIE_SECURE", "true").casefold() == "true" else DEV_COOKIE_NAME


def _origin_list(variable: str) -> set[str]:
    return {item.strip().rstrip("/") for item in os.getenv(variable, "").split(",") if item.strip()}


def allowed_origins() -> set[str]:
    return _origin_list("CORS_ALLOWED_ORIGINS") | _origin_list("APP_ALLOWED_ORIGINS")


def _validate_origin_list(origins: set[str], variable: str, *, production: bool) -> None:
    for origin in origins:
        parsed = urlsplit(origin)
        if origin == "*" or parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise RuntimeError(f"{variable} must contain exact HTTP(S) origins; wildcards and paths are forbidden.")
        if production and parsed.scheme != "https":
            raise RuntimeError(f"Production {variable} origins must use HTTPS.")


def validate_origin_configuration() -> tuple[str, ...]:
    origins = _origin_list("CORS_ALLOWED_ORIGINS")
    app_origins = _origin_list("APP_ALLOWED_ORIGINS")
    environment = os.getenv("APP_ENV", "development").casefold()
    if environment not in {"development", "staging", "production"}:
        raise RuntimeError("APP_ENV must be development, staging, or production.")
    production = environment == "production"
    secure = os.getenv("AUTH_COOKIE_SECURE", "true").casefold()
    if secure not in {"true", "false"}:
        raise RuntimeError("AUTH_COOKIE_SECURE must be true or false.")
    if production and secure != "true":
        raise RuntimeError("Production requires AUTH_COOKIE_SECURE=true.")
    if secure == "false" and environment != "development":
        raise RuntimeError("AUTH_COOKIE_SECURE=false is allowed only in development.")
    _validate_origin_list(origins, "CORS_ALLOWED_ORIGINS", production=production)
    _validate_origin_list(app_origins, "APP_ALLOWED_ORIGINS", production=production)
    if production and (not os.getenv("APP_ALLOWED_ORIGINS") or not os.getenv("APP_TRUSTED_HOSTS")):
        raise RuntimeError("Production requires explicit APP_ALLOWED_ORIGINS and APP_TRUSTED_HOSTS.")
    firebase_auth.auth_mode()  # Validate AUTH_MODE early; unknown values fail closed.
    return tuple(sorted(origins))


class LoginPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class UserCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=12, max_length=72)
    role: str = Field(pattern="^(admin|viewer)$")
    admin_role: str | None = Field(None, pattern="^(owner|finance|support)$")


class UserUpdatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str | None = Field(None, pattern="^(admin|viewer)$")
    admin_role: str | None = Field(None, pattern="^(owner|finance|support)$")
    active: bool | None = None


class RegistrationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=12, max_length=72)
    referral_code: str | None = Field(None, min_length=4, max_length=32)
    email: str | None = Field(None, max_length=254)


class PasswordChangePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=72)


class FirebaseExchangePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id_token: str = Field(min_length=16, max_length=8192)
    referral_code: str | None = Field(None, min_length=4, max_length=32)


class FirebaseClaimPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)


class FirebaseAdminLinkPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(min_length=8, max_length=64)
    firebase_uid: str = Field(min_length=1, max_length=128)
    email: str | None = Field(None, max_length=254)


FIREBASE_CLAIM_RESPONSE = {
    "ok": True,
    "message": "If an account exists for that email, a password reset link has been sent.",
}


def user_from_request(request: Request) -> AuthUser:
    user = getattr(request.state, "auth_user", None)
    if user is None:
        raise HTTPException(401, "Authentication required.")
    return user


def require_admin(request: Request) -> AuthUser:
    user = user_from_request(request)
    if user.role != "admin":
        raise HTTPException(403, "Administrator access is required.")
    return user


def require_permission(request: Request, permission: str) -> AuthUser:
    """Enforce one administrator permission on the server."""
    user = require_admin(request)
    if permission not in admin_permissions(user.role, user.admin_role):
        raise HTTPException(403, "Your administrator role does not allow this action.")
    return user


def _request_origin(request: Request) -> str:
    host = request.headers.get("host", "")
    return f"{request.url.scheme}://{host}".rstrip("/")


def _origin_is_allowed(request: Request) -> bool:
    origin = request.headers.get("origin")
    if not origin:
        return False
    normalized = origin.rstrip("/")
    return secrets.compare_digest(normalized, _request_origin(request)) or normalized in allowed_origins()


def _csrf_ok(request: Request, csrf_token: str) -> bool:
    sent = request.headers.get("x-csrf-token", "")
    return bool(sent and len(sent) <= 128 and secrets.compare_digest(sent, csrf_token))


PUBLIC_READ_PATHS = frozenset({
    "/billing/plans",
    "/instruments",
    "/market/movers",
    "/market/quotes",
    "/market/status",
    "/market/timeframes",
    "/market/data-sources",
    "/market/snapshots",
    "/market/collection",
})
PUBLIC_READ_PREFIXES = ("/instruments/", "/market/candles/")


def is_public_read(request: Request) -> bool:
    """Anonymous GET/HEAD market data, prices and charts only.

    Live signals, scanner, predictions, news, whales, perpetuals, health and
    every admin or write endpoint stay authenticated by the middleware below.
    """
    if request.method not in {"GET", "HEAD"}:
        return False
    path = request.url.path
    return path in PUBLIC_READ_PATHS or path.startswith(PUBLIC_READ_PREFIXES)


class AuthenticationMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint):
        path = request.url.path
        if (path in {"/auth/login", "/auth/session", "/auth/register",
                     "/auth/verify-email", "/auth/password/forgot",
                     "/auth/password/reset", "/auth/firebase/config",
                     "/auth/firebase/exchange", "/auth/firebase/claim/start",
                     "/admin/auth/login", "/admin/auth/session", "/livez"}
                or path.startswith("/billing/webhooks/") or request.method == "OPTIONS"):
            return await call_next(request)
        if is_public_read(request):
            return await call_next(request)
        # Temporary local-development bypass. Production keeps enforcing auth.
        if auth_bypass_enabled():
            request.state.auth_user = _DEV_BYPASS_USER
            request.state.auth_csrf_token = "local-dev-bypass"
            return await call_next(request)
        repository: AuthenticationRepository | None = getattr(request.app.state, "auth", None)
        if repository is None:
            return JSONResponse({"detail": "Authentication service unavailable."}, status_code=503)
        token = request.cookies.get(cookie_name())
        session = await asyncio.to_thread(repository.session_user, token)
        if session is None:
            return JSONResponse({"detail": "Authentication required."}, status_code=401)
        user, csrf_token = session
        request.state.auth_user = user
        request.state.auth_csrf_token = csrf_token
        # The administrator area is never available to ordinary accounts,
        # even for read-only requests.
        if path.startswith("/admin/") and user.role != "admin":
            return JSONResponse({"detail": "Administrator access is required."}, status_code=403)
        if request.method not in {"GET", "HEAD"}:
            if not _origin_is_allowed(request) or not _csrf_ok(request, csrf_token):
                return JSONResponse({"detail": "Request origin or CSRF token was not accepted."}, status_code=403)
            if (path not in {"/auth/logout", "/auth/password"}
                    and not path.startswith("/billing/")
                    and user.role != "admin"):
                return JSONResponse({"detail": "Administrator access is required."}, status_code=403)
        # Premium data is gated on the server as well as in the UI. Admin and
        # provisioned staff accounts always pass; self-registered users need an
        # unexpired trial or a paid subscription.
        if request.method in {"GET", "HEAD"} and user.role != "admin" and is_premium_path(path):
            billing = getattr(request.app.state, "billing", None)
            if billing is None:
                return JSONResponse({"detail": "Billing service unavailable."}, status_code=503)
            entitlement = await asyncio.to_thread(billing.entitlement, user.user_id,
                                                  role=user.role)
            if not entitlement["premium"]:
                return JSONResponse({"detail": PREMIUM_README,
                                     "code": "subscription_required",
                                     "entitlement": entitlement}, status_code=402)
        return await call_next(request)


def _set_session_cookie(response: Response, token: str, expires_at) -> None:
    secure = os.getenv("AUTH_COOKIE_SECURE", "true").casefold() == "true"
    response.set_cookie(cookie_name(), token, max_age=SESSION_HOURS * 3600,
                        expires=expires_at, path="/", secure=secure,
                        httponly=True, samesite="strict")


@router.post("/login")
async def login(payload: LoginPayload, request: Request, response: Response):
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    if firebase_auth.auth_mode() == "firebase":
        raise HTTPException(410, {"code": "use_firebase_signin",
                                  "message": "Password sign-in is replaced by email sign-in."})
    address = request.client.host if request.client else "unknown"
    repository: AuthenticationRepository = request.app.state.auth
    user = await asyncio.to_thread(repository.authenticate, payload.username, payload.password, address)
    if user is None:
        normalized = payload.username.strip().casefold()[:64]
        retry_after = repository.login_retry_after(normalized, address)
        _audit(repository, "login.rate_limited" if retry_after is not None else "login.failure",
               actor=normalized, address=address)
        if retry_after is not None:
            response.headers["Retry-After"] = str(retry_after)
            raise HTTPException(429, "Too many sign-in attempts. Try again later.", headers={"Retry-After": str(retry_after)})
        raise HTTPException(401, "Invalid username or password.")
    token, csrf_token, expires_at = await asyncio.to_thread(repository.create_session, user.user_id)
    _audit(repository, "login.success", actor=user.username, target=user.user_id, address=address)
    _set_session_cookie(response, token, expires_at)
    return {"user": user.public(), "csrf_token": csrf_token, "expires_at": expires_at.isoformat()}


@router.post("/register", status_code=201)
async def register(payload: RegistrationPayload, request: Request, response: Response):
    """Self-service registration. A referral code is optional."""
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    if firebase_auth.auth_mode() == "firebase":
        raise HTTPException(410, {"code": "use_firebase_signin",
                                  "message": "Create accounts with email sign-in."})
    repository: AuthenticationRepository = request.app.state.auth
    billing = getattr(request.app.state, "billing", None)
    if billing is None:
        raise HTTPException(503, "Billing service unavailable.")
    try:
        referral_code, email = await asyncio.to_thread(
            billing.validate_registration, payload.referral_code, payload.email)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        user = await asyncio.to_thread(repository.create_user, payload.username,
                                       payload.password, "viewer")
    except ValueError as exc:
        raise HTTPException(409 if "already exists" in str(exc) else 422, str(exc)) from exc
    signup_ip = request.client.host if request.client else None
    try:
        profile = await asyncio.to_thread(billing.create_profile, user.user_id, "self",
                                          referral_code, email, signup_ip)
    except ValueError as exc:
        _audit(repository, "account.register_failure", actor=user.username,
               target=user.user_id, detail=str(exc)[:80])
        raise HTTPException(422, str(exc)) from exc
    try:
        delivery = await asyncio.to_thread(billing.send_verification_email, user.user_id)
    except Exception as exc:  # pragma: no cover - delivery must not block signup
        logger.warning("Verification email for %s was not queued: %s",
                       user.user_id, type(exc).__name__)
        delivery = {"verified": False, "delivery": "failed", "email": email}
    token, csrf_token, expires_at = await asyncio.to_thread(repository.create_session,
                                                            user.user_id)
    address = request.client.host if request.client else None
    _audit(repository, "account.register", actor=user.username, target=user.user_id,
           address=address,
           detail=f"referral={'yes' if profile['referred_by_user_id'] else 'no'}")
    _set_session_cookie(response, token, expires_at)
    return {"user": user.public(), "csrf_token": csrf_token,
            "expires_at": expires_at.isoformat(),
            "trial_ends_at": profile["trial_ends_at"],
            "referral_code": profile["referral_code"],
            "email": profile["email"],
            "email_verified": bool(profile["email_verified_at"] or profile["legacy_verified"]),
            "email_verification": delivery}


class VerifyEmailPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=16, max_length=512)


class ForgotPasswordPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)


class ResetPasswordPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=16, max_length=512)
    new_password: str = Field(min_length=12, max_length=72)


PASSWORD_RESET_RESPONSE = {
    "ok": True,
    "message": "If an account exists for that email, a password reset link has been sent.",
}


@router.post("/verify-email")
async def verify_email(payload: VerifyEmailPayload, request: Request):
    """Consume one single-use verification link. The token proves the email."""
    billing = getattr(request.app.state, "billing", None)
    if billing is None:
        raise HTTPException(503, "Billing service unavailable.")
    try:
        result = await asyncio.to_thread(billing.verify_email, payload.token)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    repository = getattr(request.app.state, "auth", None)
    if repository is not None:
        _audit(repository, "account.email_verified", target=None,
               address=request.client.host if request.client else None,
               detail=str(result.get("email"))[:80])
    return result


@router.post("/password/forgot")
async def forgot_password(payload: ForgotPasswordPayload, request: Request, response: Response):
    """Request a reset link. The response never shows whether the email is registered."""
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    repository: AuthenticationRepository = request.app.state.auth
    billing = getattr(request.app.state, "billing", None)
    if billing is None:
        raise HTTPException(503, "Billing service unavailable.")
    address = request.client.host if request.client else "unknown"
    retry_after = await asyncio.to_thread(
        repository.reserve_password_reset_attempt, "address", address[:128])
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
        raise HTTPException(429, "Too many password reset requests. Try again later.",
                            headers={"Retry-After": str(retry_after)})
    clean_email = payload.email.strip().casefold()
    email_subject = hashlib.sha256(clean_email.encode("utf-8")).hexdigest()
    email_retry = await asyncio.to_thread(
        repository.reserve_password_reset_attempt, "email", email_subject)
    profile = None
    if email_retry is None:
        try:
            profile = await asyncio.to_thread(billing.repository.profile_by_email, clean_email)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Password reset lookup failed: %s", type(exc).__name__)
    if profile and profile.get("email") and profile.get("user_id"):
        user_id = str(profile["user_id"])
        user = await asyncio.to_thread(repository.active_user, user_id)
        if user is not None:
            issued = None
            try:
                issued = await asyncio.to_thread(
                    repository.create_password_reset, user_id, str(profile["email"]))
            except ValueError:
                issued = None  # Per-account cooldown: keep the same generic response.
            if issued is not None:
                delivery = "failed"
                try:
                    sent = await asyncio.to_thread(
                        billing.send_password_reset_email, user_id,
                        str(profile["email"]), issued["token"])
                    delivery = str(sent.get("delivery") or "failed")
                except Exception as exc:  # pragma: no cover - delivery must not leak state
                    logger.warning("Password reset email for %s was not queued: %s",
                                   user_id, type(exc).__name__)
                _audit(repository, "password_reset.requested", actor=user.username,
                       target=user_id, address=address, detail=f"delivery={delivery}")
    return PASSWORD_RESET_RESPONSE


@router.post("/password/reset")
async def reset_password(payload: ResetPasswordPayload, request: Request):
    """Consume one reset token and revoke every existing session for the account."""
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    repository: AuthenticationRepository = request.app.state.auth
    address = request.client.host if request.client else "unknown"
    try:
        validate_password(payload.new_password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    try:
        user_id = await asyncio.to_thread(
            repository.reset_password_with_token, payload.token, payload.new_password)
    except (LookupError, ValueError) as exc:
        _audit(repository, "password_reset.failed", address=address)
        raise HTTPException(400, "Password reset link is not valid or has expired.") from exc
    user = await asyncio.to_thread(repository.active_user, user_id)
    _audit(repository, "password_reset.completed",
           actor=user.username if user is not None else None,
           target=user_id, address=address)
    return {"ok": True, "message": "Your password was reset. Sign in with your new password."}


@router.get("/session")
async def current_session(request: Request):
    if auth_bypass_enabled():
        return {"user": _DEV_BYPASS_USER.public(), "csrf_token": "local-dev-bypass",
                "expires_at": None}
    repository: AuthenticationRepository = request.app.state.auth
    token = request.cookies.get(cookie_name())
    session = await asyncio.to_thread(repository.session_user, token)
    if session is None:
        return {"user": None, "csrf_token": None, "expires_at": None}
    user, csrf_token = session
    return {"user": user.public(), "csrf_token": csrf_token}


@router.post("/logout")
async def logout(request: Request, response: Response):
    repository: AuthenticationRepository = request.app.state.auth
    user = getattr(request.state, "auth_user", None)
    await asyncio.to_thread(repository.revoke_session, request.cookies.get(cookie_name()))
    if user is not None:
        _audit(repository, "logout", actor=user.username, target=user.user_id,
               address=request.client.host if request.client else None)
    response.delete_cookie(cookie_name(), path="/", secure=cookie_name() == COOKIE_NAME,
                           httponly=True, samesite="strict")
    return {"ok": True}


@router.post("/password")
async def change_password(payload: PasswordChangePayload, request: Request, response: Response):
    if firebase_auth.auth_mode() == "firebase":
        raise HTTPException(410, {"code": "use_firebase_signin",
                                  "message": "Password changes are managed by email sign-in."})
    user = user_from_request(request)
    try:
        validate_password(payload.new_password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    repository: AuthenticationRepository = request.app.state.auth
    session = await asyncio.to_thread(repository.change_password, user.user_id,
                                      payload.current_password, payload.new_password)
    if session is None:
        _audit(repository, "password.change_failure", actor=user.username, target=user.user_id,
               address=request.client.host if request.client else None)
        raise HTTPException(401, "Current password was not accepted.")
    token, csrf_token, expires_at = session
    _audit(repository, "password.change", actor=user.username, target=user.user_id,
           address=request.client.host if request.client else None)
    _set_session_cookie(response, token, expires_at)
    return {"user": user.public(), "csrf_token": csrf_token, "expires_at": expires_at.isoformat()}


@router.get("/users")
async def list_users(request: Request):
    require_permission(request, "admins:manage")
    users = await asyncio.to_thread(request.app.state.auth.list_users)
    return {"items": [user.admin_public() for user in users]}


@router.post("/users", status_code=201)
async def create_user(payload: UserCreatePayload, request: Request):
    require_permission(request, "admins:manage")
    repository: AuthenticationRepository = request.app.state.auth
    try:
        user = await asyncio.to_thread(repository.create_user, payload.username,
                                       payload.password, payload.role,
                                       admin_role=payload.admin_role)
    except ValueError as exc:
        raise HTTPException(409 if "already exists" in str(exc) else 422, str(exc)) from exc
    billing = getattr(request.app.state, "billing", None)
    if billing is not None:
        try:
            # Administrator-provisioned workspace accounts keep full access.
            await asyncio.to_thread(billing.create_profile, user.user_id, "provisioned")
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Billing profile for %s was not created: %s", user.user_id,
                           type(exc).__name__)
    _audit(repository, "user.create", actor=request.state.auth_user.username, target=user.user_id,
           address=request.client.host if request.client else None, detail=f"role={user.role}")
    return user.admin_public()


@router.patch("/users/{user_id}")
async def update_user(user_id: str, payload: UserUpdatePayload, request: Request):
    actor = require_permission(request, "admins:manage")
    if user_id == actor.user_id:
        raise HTTPException(400, "Administrators cannot change their own role or active state here.")
    repository: AuthenticationRepository = request.app.state.auth
    try:
        user = await asyncio.to_thread(repository.update_user, user_id,
                                       role=payload.role, admin_role=payload.admin_role,
                                       active=payload.active)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if user is None:
        raise HTTPException(404, "User not found.")
    _audit(repository, "user.update", actor=actor.username, target=user.user_id,
           address=request.client.host if request.client else None,
           detail=f"role={user.role} admin_role={user.admin_role} active={user.active}")
    return user.admin_public()


@router.get("/audit")
async def list_audit(request: Request, limit: int = 100):
    """Administrator-visible authentication and account event log."""
    require_permission(request, "audit:read")
    items = await asyncio.to_thread(request.app.state.auth.list_audit,
                                    limit=min(max(limit, 1), 500))
    return {"items": items}


# ------------------------------------------------------- Firebase email sign-in
@router.get("/firebase/config")
async def firebase_config():
    """Public web configuration for the browser Firebase client."""
    return firebase_auth.firebase_public_config()


async def _resolve_firebase_identity(identity: firebase_auth.VerifiedFirebaseIdentity,
                                     request: Request, referral_code: str | None) -> tuple[AuthUser, bool, str]:
    """Map one verified Firebase identity to exactly one BANKRUPT AI account."""
    repository: AuthenticationRepository = request.app.state.auth
    billing = getattr(request.app.state, "billing", None)
    address = request.client.host if request.client else None

    link = await asyncio.to_thread(repository.firebase_link_by_uid, identity.uid)
    if link is not None:
        user = await asyncio.to_thread(repository.get_user, str(link["user_id"]))
        if user is None:
            raise HTTPException(409, {"code": "firebase_link_broken",
                                      "message": "Account link is incomplete. Contact support."})
        if not user.active:
            raise HTTPException(403, {"code": "account_disabled", "message": "This account is disabled."})
        await asyncio.to_thread(repository.touch_firebase_link, identity.uid)
        return user, False, str(link["link_method"])

    if not identity.email:
        raise HTTPException(403, {"code": "email_required",
                                  "message": "This sign-in method does not include an email address."})
    if not identity.email_verified:
        raise HTTPException(403, {"code": "email_verification_required",
                                  "message": "Verify your email address, then sign in again."})
    email = identity.email
    if await asyncio.to_thread(repository.firebase_link_by_email, email) is not None:
        raise HTTPException(409, {"code": "firebase_link_conflict",
                                  "message": "That email is already linked to a different sign-in."})
    profile = None
    if billing is not None:
        profile = await asyncio.to_thread(billing.repository.profile_by_email, email)
    if profile is not None and profile.get("user_id"):
        user_id = str(profile["user_id"])
        user = await asyncio.to_thread(repository.get_user, user_id)
        if user is None:
            raise HTTPException(409, {"code": "firebase_link_broken",
                                      "message": "Account link is incomplete. Contact support."})
        if await asyncio.to_thread(repository.firebase_link_by_user, user_id) is not None:
            raise HTTPException(409, {"code": "firebase_link_conflict",
                                      "message": "This account is already linked to a different sign-in."})
        if user.role == "admin":
            raise HTTPException(403, {"code": "admin_link_required",
                                      "message": "Administrator accounts are linked by an operator."})
        if not user.active:
            raise HTTPException(403, {"code": "account_disabled", "message": "This account is disabled."})
        try:
            await asyncio.to_thread(repository.link_firebase_account, identity.uid, user_id,
                                    email, method="verified_email_claim")
        except FirebaseLinkConflict as exc:
            _audit(repository, "firebase.link_conflict", actor=user.username,
                   target=user_id, address=address)
            raise HTTPException(409, {"code": "firebase_link_conflict",
                                      "message": "That sign-in or email is already linked to another account."}) from exc
        if billing is not None:
            await asyncio.to_thread(billing.repository.mark_email_verified, user_id)
        _audit(repository, "firebase.link", actor=user.username, target=user_id,
               address=address, detail="method=verified_email_claim")
        return user, True, "verified_email_claim"

    # No existing app account: create a least-privilege viewer for a verified email.
    if billing is None:
        raise HTTPException(503, "Billing service unavailable.")
    if referral_code:
        try:
            await asyncio.to_thread(billing.validate_referral_code, referral_code)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    try:
        user = await asyncio.to_thread(repository.create_firebase_user, email)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    signup_ip = request.client.host if request.client else None
    try:
        await asyncio.to_thread(repository.link_firebase_account, identity.uid,
                                user.user_id, email, method="firebase_signup")
        await asyncio.to_thread(billing.create_profile, user.user_id, "self",
                                referral_code, email, signup_ip, email_verified=True)
    except Exception as exc:
        await asyncio.to_thread(repository.delete_new_firebase_user, user.user_id)
        if isinstance(exc, FirebaseLinkConflict):
            raise HTTPException(409, {"code": "firebase_link_conflict",
                                      "message": "That sign-in or email is already linked to another account."}) from exc
        if isinstance(exc, ValueError):
            raise HTTPException(422, str(exc)) from exc
        logger.warning("Firebase account creation rollback: %s", type(exc).__name__)
        raise HTTPException(503, "Account creation was not completed. Try again.") from exc
    _audit(repository, "firebase.signup", actor=user.username, target=user.user_id,
           address=address, detail="method=firebase_signup")
    return user, True, "firebase_signup"


@router.post("/firebase/exchange")
async def firebase_exchange(payload: FirebaseExchangePayload, request: Request,
                            response: Response):
    """Verify a Firebase ID token and open the normal BANKRUPT AI session."""
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    if firebase_auth.auth_mode() == "legacy":
        raise HTTPException(404, {"code": "firebase_disabled",
                                  "message": "Firebase sign-in is not enabled."})
    repository: AuthenticationRepository = request.app.state.auth
    address = request.client.host if request.client else "unknown"
    retry_after = await asyncio.to_thread(
        repository.reserve_rate_limit, "address", f"firebase-exchange:{address}",
        limit=60, window=timedelta(minutes=15), lock=timedelta(minutes=15))
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
        raise HTTPException(429, "Too many sign-in attempts. Try again later.",
                            headers={"Retry-After": str(retry_after)})
    try:
        identity = await asyncio.to_thread(firebase_auth.verify_firebase_id_token,
                                           payload.id_token)
    except firebase_auth.InvalidFirebaseToken as exc:
        _audit(repository, "firebase.exchange_failure", address=address,
               detail=str(exc)[:80])
        raise HTTPException(401, {"code": "invalid_token",
                                  "message": "Sign-in token was not accepted."}) from exc
    try:
        user, linked_now, method = await _resolve_firebase_identity(
            identity, request, payload.referral_code)
    except HTTPException as exc:
        if exc.status_code in {403, 409}:
            _audit(repository, "firebase.exchange_refused", address=address,
                   detail=str(exc.detail)[:120])
        raise
    token, csrf_token, expires_at = await asyncio.to_thread(
        repository.create_session, user.user_id)
    _audit(repository, "firebase.login", actor=user.username, target=user.user_id,
           address=address, detail=f"method={method} linked_now={'yes' if linked_now else 'no'}")
    _set_session_cookie(response, token, expires_at)
    return {"user": user.public(), "csrf_token": csrf_token,
            "expires_at": expires_at.isoformat(),
            "firebase": {"linked_now": linked_now, "method": method}}


@router.post("/firebase/claim/start")
async def firebase_claim_start(payload: FirebaseClaimPayload, request: Request,
                               response: Response):
    """Send a Firebase password-reset email for an eligible existing account.

    The response never shows whether the email exists or whether the account
    is eligible. Administrator accounts are linked by an operator instead.
    """
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    if firebase_auth.auth_mode() == "legacy":
        raise HTTPException(404, {"code": "firebase_disabled",
                                  "message": "Firebase sign-in is not enabled."})
    repository: AuthenticationRepository = request.app.state.auth
    billing = getattr(request.app.state, "billing", None)
    if billing is None:
        raise HTTPException(503, "Billing service unavailable.")
    address = request.client.host if request.client else "unknown"
    retry_after = await asyncio.to_thread(
        repository.reserve_rate_limit, "address", f"firebase-claim:{address}",
        limit=5, window=timedelta(minutes=15), lock=timedelta(minutes=15))
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
        raise HTTPException(429, "Too many requests. Try again later.",
                            headers={"Retry-After": str(retry_after)})
    clean_email = payload.email.strip().casefold()
    email_subject = hashlib.sha256(clean_email.encode("utf-8")).hexdigest()
    email_retry = await asyncio.to_thread(
        repository.reserve_rate_limit, "address", f"firebase-claim-email:{email_subject}",
        limit=5, window=timedelta(minutes=15), lock=timedelta(minutes=15))
    if email_retry is None:
        profile = None
        try:
            profile = await asyncio.to_thread(billing.repository.profile_by_email, clean_email)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Firebase claim lookup failed: %s", type(exc).__name__)
        if profile and profile.get("user_id") and profile.get("email"):
            user_id = str(profile["user_id"])
            user = await asyncio.to_thread(repository.get_user, user_id)
            linked = await asyncio.to_thread(repository.firebase_link_by_user, user_id)
            email_linked = await asyncio.to_thread(repository.firebase_link_by_email, clean_email)
            if (user is not None and user.active and user.role == "viewer"
                    and linked is None and email_linked is None):
                sent = await asyncio.to_thread(firebase_auth.send_firebase_password_reset,
                                               clean_email)
                _audit(repository, "firebase.claim.requested", actor=user.username,
                       target=user_id, address=address,
                       detail=f"sent={'yes' if sent else 'no'}")
    return FIREBASE_CLAIM_RESPONSE


@router.get("/firebase/me")
async def firebase_me(request: Request):
    """Signed-in account view of the Firebase link state."""
    user = user_from_request(request)
    repository = getattr(request.app.state, "auth", None)
    link = (await asyncio.to_thread(repository.firebase_link_by_user, user.user_id)
            if repository is not None else None)
    return {"user": user.public(), "linked": link is not None,
            "email": link["email_normalized"] if link else None,
            "link_method": link["link_method"] if link else None}


@router.get("/firebase/links")
async def list_firebase_links(request: Request):
    require_permission(request, "users:read")
    items = await asyncio.to_thread(request.app.state.auth.list_firebase_links)
    return {"items": items}


@router.post("/firebase/links", status_code=201)
async def create_firebase_link(payload: FirebaseAdminLinkPayload, request: Request):
    """Operator link between an existing account and a known Firebase UID."""
    actor = require_permission(request, "admins:manage")
    repository: AuthenticationRepository = request.app.state.auth
    billing = getattr(request.app.state, "billing", None)
    user = await asyncio.to_thread(repository.get_user, payload.user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    email = firebase_auth.normalize_email(payload.email)
    if billing is not None:
        profile = await asyncio.to_thread(billing.repository.profile, payload.user_id)
        profile_email = firebase_auth.normalize_email(profile.get("email")) if profile else None
        if email and profile_email and email != profile_email:
            raise HTTPException(422, "The email does not match the account profile email.")
        email = email or profile_email
    try:
        link = await asyncio.to_thread(repository.link_firebase_account,
                                       payload.firebase_uid, payload.user_id, email,
                                       method="admin")
    except FirebaseLinkConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(repository, "firebase.link_admin", actor=actor.username, target=user.user_id,
           address=request.client.host if request.client else None,
           detail=f"method=admin uid_len={len(payload.firebase_uid)}")
    return link
