"""Referral, subscription, sandbox payment and withdrawal endpoints."""
from __future__ import annotations

import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth_api import require_permission, user_from_request

from .repository import (COMMISSION_RATE_BPS, SUBSCRIPTION_DAYS, SUBSCRIPTION_PRICE_USD_CENTS,
                         TRIAL_DAYS, mask_payout_address)
from .service import BillingService

router = APIRouter(prefix="/billing", tags=["billing"])
logger = logging.getLogger(__name__)

ADDRESS_RE = re.compile(r"^[A-Za-z0-9:_-]{10,200}$")


def _masked_withdrawal(withdrawal: dict) -> dict:
    return {**withdrawal, "address": mask_payout_address(withdrawal.get("address"))}


def _service(request: Request) -> BillingService:
    service = getattr(request.app.state, "billing", None)
    if service is None:
        raise HTTPException(503, "Billing service is unavailable.")
    return service


async def _reject_if_restricted(request: Request, user_id: str, action: str) -> None:
    """Block new payouts and commission approvals while an account is restricted.

    Existing financial records are never changed by a ban or suspension. The
    records stay in place, and corrective actions (refund, reversal, rejection)
    remain available to finance administrators.
    """
    repository = getattr(request.app.state, "auth", None)
    if repository is None:
        return
    restriction = await asyncio.to_thread(repository.active_restriction, user_id)
    if restriction is not None:
        raise HTTPException(
            409,
            f"This account has an active {restriction['action']} restriction. "
            f"{action} is blocked until the restriction is lifted. Financial records are preserved.")


def _audit(request: Request, event: str, *, actor: str | None = None,
           target: str | None = None, detail: str | None = None) -> None:
    repository = getattr(request.app.state, "auth", None)
    if repository is None:
        return
    try:
        repository.record_audit(event, actor=actor, target=target,
                                address=request.client.host if request.client else None,
                                detail=detail)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Billing audit event %s was not persisted: %s", event, type(exc).__name__)


class CheckoutPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SandboxConfirmPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_id: str = Field(min_length=8, max_length=64)


class WithdrawalCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_usd_cents: int = Field(gt=0, le=10_000_00)
    currency: str = Field("USDT", pattern="^(USDT|USDC|USD)$")
    address: str = Field(min_length=10, max_length=200)


class WithdrawalDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(None, max_length=500)


class WithdrawalPayoutPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payout_reference: str = Field(min_length=3, max_length=200)
    note: str | None = Field(None, max_length=500)


class ReferralDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(None, max_length=500)


class CommissionDecisionPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(None, max_length=500)


class CommissionReversePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)


class PaymentRefundPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)
    amount_usd_cents: int | None = Field(None, gt=0, le=10_000_00)


class MinWithdrawalPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_withdrawal_usd_cents: int = Field(gt=0, le=10_000_00)


class ResendVerificationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str | None = Field(None, max_length=254)
    reason: str | None = Field(None, max_length=100)


@router.get("/plans")
async def plans():
    """Public plan facts. No account, price or entitlement detail is exposed."""
    return {
        "plan": {"name": "premium_monthly", "price_usd_cents": SUBSCRIPTION_PRICE_USD_CENTS,
                 "currency": "USD", "trial_days": TRIAL_DAYS,
                 "subscription_days": SUBSCRIPTION_DAYS,
                 "commission_rate_bps": COMMISSION_RATE_BPS},
        "provider": {"name": "sandbox_btcpay", "mode": "sandbox", "sandbox": True},
        "note": "Sandbox payment provider only. No live payment is accepted.",
    }


@router.get("/status")
async def billing_status(request: Request):
    user = user_from_request(request)
    service = _service(request)
    return await asyncio.to_thread(service.status, user.user_id, role=user.role)


@router.get("/referrals")
async def my_referrals(request: Request):
    user = user_from_request(request)
    service = _service(request)
    payload = await asyncio.to_thread(service.referral_summary, user.user_id)
    referrer_ids = {item["referred_user_id"] for item in payload["referrals"]}
    try:
        users = {item.user_id: item.username for item in request.app.state.auth.list_users()
                 if item.user_id in referrer_ids}
    except Exception:  # pragma: no cover - defensive
        users = {}
    for item in payload["referrals"]:
        item["referred_username"] = users.get(item["referred_user_id"])
    return payload


@router.get("/payments")
async def my_payments(request: Request):
    user = user_from_request(request)
    service = _service(request)
    items = await asyncio.to_thread(service.repository.list_payments, user_id=user.user_id)
    for item in items:
        if item.get("status") == "verified":
            item["status"] = "confirmed"
    return {"items": items}


@router.get("/withdrawals")
async def my_withdrawals(request: Request):
    user = user_from_request(request)
    service = _service(request)
    items = await asyncio.to_thread(service.repository.list_withdrawals, user_id=user.user_id)
    balance = await asyncio.to_thread(service.repository.balance, user.user_id)
    return {"items": [_masked_withdrawal(item) for item in items],
            "commission_balance": balance}


@router.post("/checkout", status_code=201)
async def create_checkout(request: Request):
    user = user_from_request(request)
    service = _service(request)
    try:
        result = await asyncio.to_thread(service.create_checkout, user.user_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    _audit(request, "billing.checkout.created", actor=user.username, target=user.user_id,
           detail=f"provider=sandbox amount={result['amount_usd_cents']}")
    return result


@router.post("/sandbox/confirm")
async def sandbox_confirm(payload: SandboxConfirmPayload, request: Request):
    user = user_from_request(request)
    service = _service(request)
    try:
        result = await asyncio.to_thread(service.confirm_sandbox_payment,
                                         user.user_id, payload.payment_id)
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    _audit(request, "billing.payment.sandbox_confirmed", actor=user.username,
           target=user.user_id, detail=f"outcome={result.get('outcome')}")
    return result


@router.post("/webhooks/btcpay")
async def btcpay_webhook(request: Request):
    """Signature-verified provider callback. This is the only activation path."""
    service = _service(request)
    payload = await request.body()
    signature = request.headers.get("btcpay-sig", "")
    try:
        result = await asyncio.to_thread(service.handle_webhook, payload, signature)
    except PermissionError as exc:
        _audit(request, "billing.webhook.rejected", detail="invalid_signature")
        raise HTTPException(401, "Invalid webhook signature.") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    outcome = result.get("outcome")
    if outcome in {"verified", "duplicate", "already_verified"}:
        _audit(request, "billing.webhook.accepted", target=result.get("user_id"),
               detail=f"outcome={outcome}")
    elif outcome in {"unknown_payment", "invalid_payment_terms", "ineligible_payment",
                     "refunded_payment"}:
        _audit(request, "billing.webhook.rejected", detail=outcome)
    return {"ok": outcome in {"verified", "duplicate", "already_verified"},
            "outcome": outcome}


@router.post("/withdrawals", status_code=201)
async def request_withdrawal(payload: WithdrawalCreatePayload, request: Request):
    user = user_from_request(request)
    if not ADDRESS_RE.fullmatch(payload.address.strip()):
        raise HTTPException(422, "Payout address format is not accepted.")
    service = _service(request)
    try:
        withdrawal = await asyncio.to_thread(
            service.request_withdrawal, user.user_id,
            amount_usd_cents=payload.amount_usd_cents, currency=payload.currency,
            address=payload.address.strip())
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.withdrawal.requested", actor=user.username,
           target=user.user_id, detail=f"amount={withdrawal['amount_usd_cents']} {withdrawal['currency']}")
    return _masked_withdrawal(withdrawal)


# ------------------------------------------------------------------- admin
@router.post("/email/resend")
async def resend_verification(request: Request, payload: ResendVerificationPayload | None = None):
    """Re-send the verification link for the signed-in account with a cooldown."""
    user = user_from_request(request)
    service = _service(request)
    try:
        result = await asyncio.to_thread(service.send_verification_email,
                                         user.user_id, resend=True)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(429 if "Wait" in str(exc) else 409, str(exc)) from exc
    _audit(request, "billing.email.verification_resent", actor=user.username,
           target=user.user_id, detail=f"delivery={result.get('delivery')}")
    return result


@router.patch("/admin/withdrawal-threshold")
async def set_min_withdrawal_threshold(payload: MinWithdrawalPayload, request: Request):
    admin = require_permission(request, "billing:manage")
    service = _service(request)
    value = service.set_min_withdrawal_usd_cents(payload.min_withdrawal_usd_cents)
    _audit(request, "billing.withdrawal.threshold_changed", actor=admin.username,
           detail=f"min_withdrawal_usd_cents={value}")
    return {"min_withdrawal_usd_cents": value}


@router.get("/admin/payments")
async def admin_payments(request: Request, limit: int = 100):
    require_permission(request, "billing:manage")
    service = _service(request)
    items = await asyncio.to_thread(service.repository.list_payments, limit=limit)
    for item in items:
        if item.get("status") == "verified":
            item["status"] = "confirmed"
    return {"items": items}


@router.get("/admin/commissions")
async def admin_commissions(request: Request, limit: int = 100, status: str | None = None):
    require_permission(request, "billing:manage")
    service = _service(request)
    return {"items": await asyncio.to_thread(service.repository.list_commissions,
                                            limit=limit, status=status)}


@router.get("/admin/referrals")
async def admin_referrals(request: Request, limit: int = 100, status: str | None = None):
    require_permission(request, "billing:manage")
    service = _service(request)
    return {"items": await asyncio.to_thread(service.repository.list_referrals_for_review,
                                            limit=limit, status=status)}


@router.post("/admin/referrals/{referral_id}/confirm")
async def confirm_referral(referral_id: str, payload: ReferralDecisionPayload,
                           request: Request):
    return await _decide_referral(referral_id, payload, request, approve=True)


@router.post("/admin/referrals/{referral_id}/reject")
async def reject_referral(referral_id: str, payload: ReferralDecisionPayload,
                          request: Request):
    return await _decide_referral(referral_id, payload, request, approve=False)


async def _decide_referral(referral_id: str, payload: ReferralDecisionPayload,
                           request: Request, *, approve: bool) -> dict:
    admin = require_permission(request, "billing:manage")
    service = _service(request)
    try:
        referral = await asyncio.to_thread(
            service.repository.review_referral, referral_id,
            approve=approve, admin=admin.username, note=payload.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.referral.confirmed" if approve else "billing.referral.rejected",
           actor=admin.username, target=referral["referred_user_id"], detail=referral_id)
    return referral


@router.post("/admin/commissions/{commission_id}/approve")
async def approve_commission(commission_id: str, payload: CommissionDecisionPayload,
                             request: Request):
    return await _decide_commission(commission_id, payload, request, approve=True)


@router.post("/admin/commissions/{commission_id}/reject")
async def reject_commission(commission_id: str, payload: CommissionDecisionPayload,
                            request: Request):
    return await _decide_commission(commission_id, payload, request, approve=False)


async def _decide_commission(commission_id: str, payload: CommissionDecisionPayload,
                             request: Request, *, approve: bool) -> dict:
    admin = require_permission(request, "billing:manage")
    service = _service(request)
    if approve:
        existing = await asyncio.to_thread(service.repository.commission, commission_id)
        if existing is not None:
            await _reject_if_restricted(request, existing["referrer_user_id"],
                                        "Commission approval")
    try:
        commission = await asyncio.to_thread(
            service.repository.decide_commission, commission_id,
            approve=approve, admin=admin.username, reason=payload.reason)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.commission.approved" if approve else "billing.commission.rejected",
           actor=admin.username, target=commission["referrer_user_id"], detail=commission_id)
    return commission


@router.post("/admin/commissions/{commission_id}/reverse")
async def reverse_commission(commission_id: str, payload: CommissionReversePayload,
                             request: Request):
    admin = require_permission(request, "billing:manage")
    service = _service(request)
    try:
        commission = await asyncio.to_thread(
            service.repository.reverse_commission, commission_id,
            admin=admin.username, reason=payload.reason)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.commission.reversed", actor=admin.username,
           target=commission["referrer_user_id"],
           detail=f"{commission_id} reason={payload.reason}")
    return commission


@router.post("/admin/payments/{payment_id}/refund")
async def refund_payment(payment_id: str, payload: PaymentRefundPayload, request: Request):
    admin = require_permission(request, "billing:manage")
    service = _service(request)
    try:
        payment = await asyncio.to_thread(
            service.repository.refund_payment, payment_id,
            admin=admin.username, reason=payload.reason,
            amount_usd_cents=payload.amount_usd_cents)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    full = payment["refunded_usd_cents"] >= payment["amount_usd_cents"]
    _audit(request, "billing.payment.refunded", actor=admin.username,
           target=payment["user_id"],
           detail=(f"{payment_id} kind={'full' if full else 'partial'} "
                   f"amount={payment['refunded_usd_cents']} reason={payload.reason}"))
    return payment


@router.get("/admin/withdrawals")
async def admin_withdrawals(request: Request, limit: int = 100,
                           status: str | None = None):
    require_permission(request, "billing:manage")
    service = _service(request)
    auth_repository = getattr(request.app.state, "auth", None)
    items = await asyncio.to_thread(service.repository.list_withdrawals,
                                    limit=limit, status=status)
    total = await asyncio.to_thread(service.repository.count_withdrawals, status=status)
    users = {}
    profiles = {}
    if auth_repository is not None:
        try:
            for user in await asyncio.to_thread(auth_repository.list_users):
                users[user.user_id] = user
        except Exception:  # pragma: no cover - defensive
            users = {}
    try:
        for profile in await asyncio.to_thread(service.repository.admin_profiles):
            profiles[profile["user_id"]] = profile
    except Exception:  # pragma: no cover - defensive
        profiles = {}
    enriched = []
    for item in items:
        user = users.get(item["user_id"])
        profile = profiles.get(item["user_id"])
        balance = await asyncio.to_thread(service.repository.balance, item["user_id"])
        enriched.append({
            **_masked_withdrawal(item),
            "username": getattr(user, "username", None),
            "email": (profile or {}).get("email"),
            "available_usd_cents": balance.get("available_usd_cents", 0),
            "earned_usd_cents": balance.get("earned_usd_cents", 0),
            "pending_usd_cents": balance.get("pending_usd_cents", 0),
            "paid_usd_cents": balance.get("paid_usd_cents", 0),
            "reserved_usd_cents": balance.get("reserved_usd_cents", 0),
        })
    return {"items": enriched, "total": total}


@router.post("/admin/withdrawals/{withdrawal_id}/approve")
async def approve_withdrawal(withdrawal_id: str, payload: WithdrawalDecisionPayload,
                             request: Request):
    return await _decide_withdrawal(withdrawal_id, payload, request, approve=True)


@router.post("/admin/withdrawals/{withdrawal_id}/reject")
async def reject_withdrawal(withdrawal_id: str, payload: WithdrawalDecisionPayload,
                            request: Request):
    return await _decide_withdrawal(withdrawal_id, payload, request, approve=False)


async def _decide_withdrawal(withdrawal_id: str, payload: WithdrawalDecisionPayload,
                             request: Request, *, approve: bool) -> dict:
    admin = require_permission(request, "billing:manage")
    reason = (payload.note or "").strip()
    if len(reason) < 3:
        raise HTTPException(422, "A reason is required (at least 3 characters).")
    service = _service(request)
    if approve:
        existing = await asyncio.to_thread(service.repository.withdrawal, withdrawal_id)
        if existing is not None:
            await _reject_if_restricted(request, existing["user_id"],
                                        "Withdrawal approval")
    try:
        withdrawal = await asyncio.to_thread(
            service.repository.decide_withdrawal, withdrawal_id,
            approve=approve, admin=admin.username, note=reason)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.withdrawal.approved" if approve else "billing.withdrawal.rejected",
           actor=admin.username, target=withdrawal["user_id"], detail=withdrawal_id)
    return _masked_withdrawal(withdrawal)


@router.post("/admin/withdrawals/{withdrawal_id}/pay")
async def pay_withdrawal(withdrawal_id: str, payload: WithdrawalPayoutPayload,
                         request: Request):
    admin = require_permission(request, "billing:manage")
    reference = payload.payout_reference.strip()
    if len(reference) < 3:
        raise HTTPException(422, "A payout reference is required (at least 3 characters).")
    service = _service(request)
    existing = await asyncio.to_thread(service.repository.withdrawal, withdrawal_id)
    if existing is not None:
        await _reject_if_restricted(request, existing["user_id"], "Payout recording")
    try:
        withdrawal = await asyncio.to_thread(
            service.repository.pay_withdrawal, withdrawal_id, admin=admin.username,
            payout_reference=reference, note=payload.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.withdrawal.paid", actor=admin.username,
           target=withdrawal["user_id"],
           detail=f"{withdrawal_id} ref={withdrawal['payout_reference']}")
    return _masked_withdrawal(withdrawal)


@router.get("/admin/withdrawals/{withdrawal_id}/payout-address")
async def withdrawal_payout_address(withdrawal_id: str, request: Request):
    """Return the full payout address for one withdrawal to owner or finance only."""
    admin = require_permission(request, "billing:manage")
    service = _service(request)
    withdrawal = await asyncio.to_thread(service.repository.withdrawal, withdrawal_id)
    if withdrawal is None:
        raise HTTPException(404, "Withdrawal not found.")
    _audit(request, "billing.withdrawal.address_revealed", actor=admin.username,
           target=withdrawal["user_id"], detail=withdrawal_id)
    return {"withdrawal_id": withdrawal_id, "address": withdrawal["address"]}

