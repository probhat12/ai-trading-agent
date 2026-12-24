"""Referral, subscription, sandbox payment and withdrawal endpoints."""
from __future__ import annotations

import asyncio
import logging
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.auth_api import require_admin, user_from_request

from .repository import COMMISSION_RATE_BPS, SUBSCRIPTION_DAYS, SUBSCRIPTION_PRICE_USD_CENTS, TRIAL_DAYS
from .service import BillingService

router = APIRouter(prefix="/billing", tags=["billing"])
logger = logging.getLogger(__name__)

ADDRESS_RE = re.compile(r"^[A-Za-z0-9:_-]{10,200}$")


def _service(request: Request) -> BillingService:
    service = getattr(request.app.state, "billing", None)
    if service is None:
        raise HTTPException(503, "Billing service is unavailable.")
    return service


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


@router.get("/withdrawals")
async def my_withdrawals(request: Request):
    user = user_from_request(request)
    service = _service(request)
    items = await asyncio.to_thread(service.repository.list_withdrawals, user_id=user.user_id)
    balance = await asyncio.to_thread(service.repository.balance, user.user_id)
    return {"items": items, "commission_balance": balance}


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
    elif outcome == "unknown_payment":
        _audit(request, "billing.webhook.rejected", detail="unknown_payment")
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
    return withdrawal


# ------------------------------------------------------------------- admin
@router.get("/admin/payments")
async def admin_payments(request: Request, limit: int = 100):
    require_admin(request)
    service = _service(request)
    return {"items": await asyncio.to_thread(service.repository.list_payments, limit=limit)}


@router.get("/admin/commissions")
async def admin_commissions(request: Request, limit: int = 100):
    require_admin(request)
    service = _service(request)
    return {"items": await asyncio.to_thread(service.repository.list_commissions, limit=limit)}


@router.get("/admin/withdrawals")
async def admin_withdrawals(request: Request, limit: int = 100):
    require_admin(request)
    service = _service(request)
    return {"items": await asyncio.to_thread(service.repository.list_withdrawals, limit=limit)}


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
    admin = require_admin(request)
    service = _service(request)
    try:
        withdrawal = await asyncio.to_thread(
            service.repository.decide_withdrawal, withdrawal_id,
            approve=approve, admin=admin.username, note=payload.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.withdrawal.approved" if approve else "billing.withdrawal.rejected",
           actor=admin.username, target=withdrawal["user_id"], detail=withdrawal_id)
    return withdrawal


@router.post("/admin/withdrawals/{withdrawal_id}/pay")
async def pay_withdrawal(withdrawal_id: str, payload: WithdrawalPayoutPayload,
                         request: Request):
    admin = require_admin(request)
    service = _service(request)
    try:
        withdrawal = await asyncio.to_thread(
            service.repository.pay_withdrawal, withdrawal_id, admin=admin.username,
            payout_reference=payload.payout_reference, note=payload.note)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    _audit(request, "billing.withdrawal.paid", actor=admin.username,
           target=withdrawal["user_id"],
           detail=f"{withdrawal_id} ref={withdrawal['payout_reference']}")
    return withdrawal
