"""Administrator control-panel endpoints.

All authorization is enforced here on the server. The frontend only hides
controls for convenience; it is never the security boundary.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.auth import AuthenticationRepository, AuthUser, admin_permissions
from app.auth_api import (_DEV_BYPASS_USER, _audit, _origin_is_allowed,
                          _set_session_cookie, auth_bypass_enabled, cookie_name,
                          require_permission)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["administration"])


class AdminLoginPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class RestrictionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(pattern="^(ban|suspend)$")
    reason: str = Field(min_length=3, max_length=500)
    duration_hours: int | None = Field(None, ge=1, le=8760)


class ReasonPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)


class PremiumGrantPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)
    duration_days: int | None = Field(None, ge=1, le=3650)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _auth_repo(request: Request) -> AuthenticationRepository:
    repository = getattr(request.app.state, "auth", None)
    if repository is None:
        raise HTTPException(503, "Authentication service unavailable.")
    return repository


def _billing(request: Request):
    billing = getattr(request.app.state, "billing", None)
    if billing is None:
        raise HTTPException(503, "Billing service unavailable.")
    return billing


def _address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _account_status(user: AuthUser, restriction: dict | None) -> str:
    if restriction is not None:
        return "banned" if restriction["action"] == "ban" else "suspended"
    return "active" if user.active else "disabled"


def _profile_fields(profile: dict | None) -> dict[str, Any]:
    if profile is None:
        return {"email": None, "email_verified": False, "email_verified_at": None,
                "account_kind": None, "trial_ends_at": None, "referral_code": None,
                "referred_by_user_id": None, "risk_status": None, "risk_reason": None}
    return {
        "email": profile.get("email"),
        "email_verified": bool(profile.get("email_verified_at") or profile.get("legacy_verified")),
        "email_verified_at": profile.get("email_verified_at"),
        "account_kind": profile.get("account_kind"),
        "trial_ends_at": profile.get("trial_ends_at"),
        "referral_code": profile.get("referral_code"),
        "referred_by_user_id": profile.get("referred_by_user_id"),
        "risk_status": profile.get("risk_status"),
        "risk_reason": profile.get("risk_reason"),
    }


def _can_view_financial(user: AuthUser) -> bool:
    """Only owner and finance administrators may read financial details."""
    return "billing:manage" in admin_permissions(user.role, user.admin_role)


def _summarize_user(user: AuthUser, profile: dict | None, restriction: dict | None,
                    billing, *, include_financial: bool) -> dict[str, Any]:
    fields = _profile_fields(profile)
    summary: dict[str, Any] = {
        "user_id": user.user_id,
        "username": user.username,
        "role": user.role,
        "admin_role": user.admin_role,
        "active": user.active,
        "created_at": user.created_at,
        "account_status": _account_status(user, restriction),
        "restriction": restriction,
        **fields,
        "financial_access": include_financial,
        "subscription": None,
        "manual_grant": None,
        "entitlement": None,
    }
    if not include_financial:
        # Support administrators get only the account information they need for
        # support work. Financial data stays on the server for this role.
        return summary
    subscription = billing.repository.subscription(user.user_id)
    summary["subscription"] = ({
        "plan": subscription["plan"],
        "status": subscription["status"],
        "current_period_end": subscription["current_period_end"],
    } if subscription else None)
    summary["manual_grant"] = billing.repository.manual_grant(user.user_id)
    summary["entitlement"] = billing.entitlement(user.user_id, role=user.role)
    return summary


@router.post("/auth/login")
async def admin_login(payload: AdminLoginPayload, request: Request, response: Response):
    """Dedicated administrator sign-in. Non-administrator accounts are refused."""
    if request.headers.get("origin") and not _origin_is_allowed(request):
        raise HTTPException(403, "Request origin was not accepted.")
    address = _address(request)
    repository = _auth_repo(request)
    user = await asyncio.to_thread(repository.authenticate, payload.username,
                                   payload.password, address)
    if user is None:
        normalized = payload.username.strip().casefold()[:64]
        retry_after = repository.login_retry_after(normalized, address)
        _audit(repository, "admin_login.rate_limited" if retry_after is not None
               else "admin_login.failure", actor=normalized, address=address)
        if retry_after is not None:
            raise HTTPException(429, "Too many sign-in attempts. Try again later.",
                                headers={"Retry-After": str(retry_after)})
        raise HTTPException(401, "Invalid username or password.")
    if user.role != "admin":
        _audit(repository, "admin_login.denied", actor=user.username,
               target=user.user_id, address=address)
        raise HTTPException(403, "Administrator access is required.")
    token, csrf_token, expires_at = await asyncio.to_thread(repository.create_session,
                                                            user.user_id)
    _audit(repository, "admin_login.success", actor=user.username,
           target=user.user_id, address=address)
    _set_session_cookie(response, token, expires_at)
    return {"user": user.admin_public(), "csrf_token": csrf_token,
            "expires_at": expires_at.isoformat(),
            "permissions": sorted(admin_permissions(user.role, user.admin_role))}


@router.get("/auth/session")
async def admin_session(request: Request):
    empty = {"user": None, "csrf_token": None, "permissions": []}
    if auth_bypass_enabled():
        return {**empty, "user": _DEV_BYPASS_USER.admin_public(),
                "csrf_token": "local-dev-bypass",
                "permissions": sorted(admin_permissions(_DEV_BYPASS_USER.role,
                                                        _DEV_BYPASS_USER.admin_role))}
    repository = _auth_repo(request)
    token = request.cookies.get(cookie_name())
    session = await asyncio.to_thread(repository.session_user, token)
    if session is None:
        return empty
    user, csrf_token = session
    if user.role != "admin":
        return empty
    return {"user": user.admin_public(), "csrf_token": csrf_token,
            "permissions": sorted(admin_permissions(user.role, user.admin_role))}


@router.get("/dashboard")
async def admin_dashboard(request: Request):
    actor = require_permission(request, "dashboard:read")
    include_financial = _can_view_financial(actor)
    repository = _auth_repo(request)
    billing = _billing(request)
    now = _utc_now()
    auth_metrics = await asyncio.to_thread(repository.admin_metrics, now=now)
    billing_metrics = await asyncio.to_thread(billing.repository.admin_metrics, now=now)
    notifications: list[dict[str, Any]] = []
    if include_financial and billing_metrics["pending_withdrawals"]:
        notifications.append({
            "kind": "withdrawal",
            "severity": "warning",
            "message": f"{billing_metrics['pending_withdrawals']} withdrawal request(s) need review.",
        })
    if include_financial and billing_metrics["payments_pending_count"]:
        notifications.append({
            "kind": "payment",
            "severity": "info",
            "message": f"{billing_metrics['payments_pending_count']} payment(s) are awaiting confirmation.",
        })
    if auth_metrics["new_registrations_30d"]:
        notifications.append({
            "kind": "registration",
            "severity": "info",
            "message": f"{auth_metrics['new_registrations_30d']} new registration(s) in the last 30 days.",
        })
    # Financial totals are only exposed to administrators with billing permission.
    financial = include_financial
    pending_withdrawals = billing_metrics["pending_withdrawals"] if financial else 0
    withdrawal_requested_count = billing_metrics["withdrawal_requested_count"] if financial else 0
    withdrawal_requested_usd_cents = billing_metrics["withdrawal_requested_usd_cents"] if financial else 0
    withdrawal_approved_count = billing_metrics["withdrawal_approved_count"] if financial else 0
    withdrawal_approved_usd_cents = billing_metrics["withdrawal_approved_usd_cents"] if financial else 0
    withdrawal_paid_count = billing_metrics["withdrawal_paid_count"] if financial else 0
    withdrawal_paid_usd_cents = billing_metrics["withdrawal_paid_usd_cents"] if financial else 0
    referral_commission_pending_usd_cents = billing_metrics["referral_commission_pending_usd_cents"] if financial else 0
    referral_commission_approved_unpaid_usd_cents = billing_metrics["referral_commission_approved_unpaid_usd_cents"] if financial else 0
    payment_activity = ({
        "verified_payments": billing_metrics["payments_verified_count"],
        "verified_amount_usd_cents": billing_metrics["payments_verified_usd_cents"],
        "last_30d_payments": billing_metrics["payments_last_30d_count"],
        "last_30d_amount_usd_cents": billing_metrics["payments_last_30d_usd_cents"],
        "pending_payments": billing_metrics["payments_pending_count"],
    } if financial else {
        "verified_payments": 0,
        "verified_amount_usd_cents": 0,
        "last_30d_payments": 0,
        "last_30d_amount_usd_cents": 0,
        "pending_payments": 0,
    })
    return {
        "generated_at": now.isoformat(),
        "metrics": {
            "total_registered_users": auth_metrics["total_users"],
            "active_users": auth_metrics["active_users"],
            "new_registrations_30d": auth_metrics["new_registrations_30d"],
            "administrator_accounts": auth_metrics["administrator_accounts"],
            "verified_users": billing_metrics["verified_users"],
            "trial_accounts": billing_metrics["trial_accounts"],
            "premium_subscribers": billing_metrics["premium_subscribers"],
            "manual_premium_grants": billing_metrics["manual_premium_grants"],
            "pending_withdrawals": pending_withdrawals,
            "withdrawal_requested_count": withdrawal_requested_count,
            "withdrawal_requested_usd_cents": withdrawal_requested_usd_cents,
            "withdrawal_approved_count": withdrawal_approved_count,
            "withdrawal_approved_usd_cents": withdrawal_approved_usd_cents,
            "withdrawal_paid_count": withdrawal_paid_count,
            "withdrawal_paid_usd_cents": withdrawal_paid_usd_cents,
            "referral_commission_pending_usd_cents": referral_commission_pending_usd_cents,
            "referral_commission_approved_unpaid_usd_cents": referral_commission_approved_unpaid_usd_cents,
            "payment_activity": payment_activity,
        },
        "visitor_statistics": {
            "available": False,
            "reason": "No reliable visitor analytics source is configured.",
        },
        "notifications": notifications,
        "financial_access": include_financial,
    }


@router.get("/users")
async def admin_users(request: Request, query: str = "", status: str = "",
                      role: str = "", verified: str = "", page: int = 1,
                      page_size: int = 25):
    actor = require_permission(request, "users:read")
    include_financial = _can_view_financial(actor)
    repository = _auth_repo(request)
    billing = _billing(request)
    page = max(1, page)
    page_size = max(1, min(page_size, 100))
    users = await asyncio.to_thread(repository.list_users)
    restrictions = await asyncio.to_thread(repository.active_restrictions_map)
    profiles = await asyncio.to_thread(billing.repository.admin_profiles)
    profile_map = {profile["user_id"]: profile for profile in profiles}
    needle = query.strip().casefold()
    filtered: list[AuthUser] = []
    for user in users:
        restriction = restrictions.get(user.user_id)
        profile = profile_map.get(user.user_id)
        email = (profile or {}).get("email") or ""
        account_status = _account_status(user, restriction)
        is_verified = bool(profile and (profile.get("email_verified_at")
                                        or profile.get("legacy_verified")))
        if needle and not any(needle in value.casefold() for value in
                              (user.username, user.user_id, email)):
            continue
        if status and account_status != status:
            continue
        if role and user.role != role:
            continue
        if verified in {"true", "false"}:
            if is_verified != (verified == "true"):
                continue
        filtered.append(user)
    filtered.sort(key=lambda item: item.created_at, reverse=True)
    total = len(filtered)
    start = (page - 1) * page_size
    selected = filtered[start:start + page_size]
    items = [await asyncio.to_thread(_summarize_user, user,
                                     profile_map.get(user.user_id),
                                     restrictions.get(user.user_id), billing,
                                     include_financial=include_financial)
             for user in selected]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/users/{user_id}")
async def admin_user_detail(user_id: str, request: Request):
    actor = require_permission(request, "users:read")
    include_financial = _can_view_financial(actor)
    repository = _auth_repo(request)
    billing = _billing(request)
    user = await asyncio.to_thread(repository.get_user, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    profile = await asyncio.to_thread(billing.repository.profile, user_id)
    active = await asyncio.to_thread(repository.active_restriction, user_id)
    summary = await asyncio.to_thread(_summarize_user, user, profile, active, billing,
                                      include_financial=include_financial)
    restrictions = await asyncio.to_thread(repository.list_restrictions, user_id)
    audit = await asyncio.to_thread(repository.audit_for_user, user_id, user.username, limit=50)
    detail: dict[str, Any] = {
        **summary,
        "restrictions": restrictions,
        "audit": audit,
        "referral": None,
        "referrals": [],
        "commissions": [],
        "commission_balance": None,
    }
    if not include_financial:
        # Do not query or return referral/commission financial records for support.
        return detail
    detail["referral"] = await asyncio.to_thread(billing.repository.referral_for, user_id)
    detail["referrals"] = await asyncio.to_thread(billing.repository.list_referrals, user_id)
    detail["commissions"] = await asyncio.to_thread(billing.repository.list_commissions,
                                                    referrer_user_id=user_id, limit=50)
    detail["commission_balance"] = await asyncio.to_thread(billing.repository.balance, user_id)
    return detail


@router.post("/users/{user_id}/restrictions")
async def restrict_user(user_id: str, payload: RestrictionPayload, request: Request):
    actor = require_permission(request, "users:restrict")
    repository = _auth_repo(request)
    now = _utc_now()
    expires_at = None
    if payload.action == "suspend":
        if payload.duration_hours is None:
            raise HTTPException(422, "A suspension requires duration_hours.")
        expires_at = now + timedelta(hours=payload.duration_hours)
    try:
        restriction = await asyncio.to_thread(
            repository.restrict_user, user_id, action=payload.action,
            reason=payload.reason, admin=actor, expires_at=expires_at, now=now)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(repository,
           "admin.user.banned" if payload.action == "ban" else "admin.user.suspended",
           actor=actor.username, target=user_id, address=_address(request),
           detail=f"admin_id={actor.user_id} restriction_id={restriction['restriction_id']} "
                  f"reason={payload.reason}"[:500])
    return restriction


@router.post("/users/{user_id}/unban")
async def unban_user(user_id: str, payload: ReasonPayload, request: Request):
    actor = require_permission(request, "users:restrict")
    repository = _auth_repo(request)
    try:
        restriction = await asyncio.to_thread(
            repository.lift_user_restriction, user_id, admin=actor,
            reason=payload.reason, now=_utc_now())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(repository, "admin.user.unbanned", actor=actor.username, target=user_id,
           address=_address(request),
           detail=f"admin_id={actor.user_id} reason={payload.reason}"[:500])
    return restriction


@router.post("/users/{user_id}/premium/grant")
async def grant_premium(user_id: str, payload: PremiumGrantPayload, request: Request):
    actor = require_permission(request, "premium:manage")
    repository = _auth_repo(request)
    billing = _billing(request)
    if await asyncio.to_thread(repository.get_user, user_id) is None:
        raise HTTPException(404, "User not found.")
    try:
        grant = await asyncio.to_thread(
            billing.repository.grant_manual_premium, user_id, admin=actor.username,
            reason=payload.reason, duration_days=payload.duration_days, now=_utc_now())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(repository, "admin.premium.granted", actor=actor.username, target=user_id,
           address=_address(request),
           detail=f"admin_id={actor.user_id} reason={payload.reason}"[:500])
    return grant


@router.post("/users/{user_id}/premium/revoke")
async def revoke_premium(user_id: str, payload: ReasonPayload, request: Request):
    actor = require_permission(request, "premium:manage")
    repository = _auth_repo(request)
    billing = _billing(request)
    if await asyncio.to_thread(repository.get_user, user_id) is None:
        raise HTTPException(404, "User not found.")
    try:
        grant = await asyncio.to_thread(
            billing.repository.revoke_manual_premium, user_id, admin=actor.username,
            reason=payload.reason, now=_utc_now())
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(repository, "admin.premium.revoked", actor=actor.username, target=user_id,
           address=_address(request),
           detail=f"admin_id={actor.user_id} reason={payload.reason}"[:500])
    return grant
