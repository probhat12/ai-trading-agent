"""Billing rules: trial eligibility, premium entitlement, sandbox payments,
signed webhooks, the 10% commission ledger and manual payouts.

Only a sandbox payment provider is supported. Construction fails closed for any
other provider mode so live charging cannot be switched on by an environment
variable alone.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone

from .repository import (
    BillingRepository, COMMISSION_RATE_BPS, SUBSCRIPTION_DAYS,
    SUBSCRIPTION_PRICE_USD_CENTS, TRIAL_DAYS, parse_timestamp, utc_now,
)

PROVIDER_NAME = "sandbox_btcpay"
SUPPORTED_PROVIDER_MODE = "sandbox"
SETTLED_EVENT_TYPE = "InvoiceSettled"
FAILED_EVENT_TYPES = frozenset({"InvoiceExpired", "InvoiceInvalid", "InvoicePaymentFailed"})


def _signature(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


class BillingService:
    def __init__(self, repository: BillingRepository, *, webhook_secret: str = "",
                 provider_mode: str = SUPPORTED_PROVIDER_MODE):
        if provider_mode.strip().casefold() != SUPPORTED_PROVIDER_MODE:
            raise RuntimeError(
                "Only the sandbox payment provider is supported. "
                "Live payment activation needs separate approval.")
        self.repository = repository
        self.webhook_secret = webhook_secret.strip()
        self.provider_mode = SUPPORTED_PROVIDER_MODE

    # -------------------------------------------------------------- profiles
    def validate_referral_code(self, code: str | None) -> str | None:
        if not code or not code.strip():
            return None
        code = code.strip()
        if self.repository.profile_by_code(code) is None:
            raise ValueError("Unknown referral code.")
        return code

    def create_profile(self, user_id: str, account_kind: str,
                       referral_code: str | None = None,
                       now: datetime | None = None) -> dict:
        code = self.validate_referral_code(referral_code)
        return self.repository.create_profile(user_id, account_kind=account_kind,
                                              referrer_code=code, now=now)

    def backfill_provisioned(self, user_ids: list[str], now: datetime | None = None) -> int:
        created = 0
        for user_id in user_ids:
            if self.repository.profile(user_id) is None:
                self.repository.create_profile(user_id, account_kind="provisioned", now=now)
                created += 1
        return created

    # ----------------------------------------------------------- entitlement
    def entitlement(self, user_id: str, *, role: str = "viewer",
                    now: datetime | None = None) -> dict:
        current = (now or utc_now()).astimezone(timezone.utc)
        profile = self.repository.profile(user_id)
        subscription = self.repository.subscription(user_id)
        period_end = parse_timestamp(subscription["current_period_end"]) if subscription else None
        active_subscription = (subscription is not None and subscription["status"] == "active"
                               and period_end is not None and period_end > current)
        trial_end = parse_timestamp(profile["trial_ends_at"]) if profile else None
        active_trial = trial_end is not None and trial_end > current
        if role == "admin":
            premium, reason = True, "admin"
        elif profile is not None and profile["account_kind"] == "provisioned":
            premium, reason = True, "staff_account"
        elif active_subscription:
            premium, reason = True, "subscription"
        elif active_trial:
            premium, reason = True, "trial"
        else:
            premium, reason = False, "free"
        return {
            "premium": premium,
            "reason": reason,
            "account_kind": profile["account_kind"] if profile else None,
            "trial_ends_at": profile["trial_ends_at"] if profile else None,
            "subscription_status": subscription["status"] if subscription else None,
            "subscription_ends_at": subscription["current_period_end"] if subscription else None,
            "referral_code": profile["referral_code"] if profile else None,
            "referred_by_user_id": profile["referred_by_user_id"] if profile else None,
        }

    # ---------------------------------------------------------------- status
    def status(self, user_id: str, *, role: str = "viewer",
               now: datetime | None = None) -> dict:
        entitlement = self.entitlement(user_id, role=role, now=now)
        return {
            "entitlement": entitlement,
            "plan": {
                "name": "premium_monthly",
                "price_usd_cents": SUBSCRIPTION_PRICE_USD_CENTS,
                "currency": "USD",
                "trial_days": TRIAL_DAYS,
                "subscription_days": SUBSCRIPTION_DAYS,
                "commission_rate_bps": COMMISSION_RATE_BPS,
            },
            "subscription": self.repository.subscription(user_id),
            "commission_balance": self.repository.balance(user_id),
            "provider": {"name": PROVIDER_NAME, "mode": self.provider_mode,
                         "sandbox": True, "configured": bool(self.webhook_secret)},
        }

    def referral_summary(self, user_id: str) -> dict:
        profile = self.repository.profile(user_id)
        return {
            "referral_code": profile["referral_code"] if profile else None,
            "referrals": self.repository.list_referrals(user_id),
            "commissions": self.repository.list_commissions(referrer_user_id=user_id),
            "commission_balance": self.repository.balance(user_id),
        }

    # -------------------------------------------------------------- checkout
    def create_checkout(self, user_id: str, *, now: datetime | None = None) -> dict:
        if self.provider_mode != SUPPORTED_PROVIDER_MODE:
            raise PermissionError("Live payment provider is not enabled.")
        if not self.webhook_secret:
            raise RuntimeError("BILLING_WEBHOOK_SECRET is not configured.")
        provider_payment_id = f"sbx_{secrets.token_hex(12)}"
        payment = self.repository.create_payment(
            user_id, provider=PROVIDER_NAME, provider_payment_id=provider_payment_id,
            amount_usd_cents=SUBSCRIPTION_PRICE_USD_CENTS, currency="USD", now=now)
        return {
            "payment": payment,
            "invoice_id": provider_payment_id,
            "provider": PROVIDER_NAME,
            "sandbox": True,
            "amount_usd_cents": SUBSCRIPTION_PRICE_USD_CENTS,
            "currency": "USD",
            "note": ("Sandbox invoice only. No live provider is called and no real "
                     "payment is taken. Use the sandbox confirmation to complete the flow."),
        }

    # --------------------------------------------------------------- webhook
    def handle_webhook(self, payload: bytes, signature: str,
                       *, now: datetime | None = None) -> dict:
        if not self.webhook_secret:
            raise RuntimeError("BILLING_WEBHOOK_SECRET is not configured.")
        sent = (signature or "").strip()
        if sent.lower().startswith("sha256="):
            sent = sent.split("=", 1)[1]
        expected = _signature(self.webhook_secret, payload)
        if not sent or not hmac.compare_digest(sent.lower(), expected):
            raise PermissionError("Invalid webhook signature.")
        try:
            event = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Webhook body is not valid JSON.") from exc
        if not isinstance(event, dict):
            raise ValueError("Webhook body must be a JSON object.")
        event_type = str(event.get("type", ""))
        invoice_id = str(event.get("invoiceId") or event.get("invoice_id") or "")
        if not invoice_id or len(invoice_id) > 128:
            raise ValueError("Webhook body is missing invoiceId.")
        event_id = str(event.get("deliveryId") or event.get("webhookId") or "")
        if not event_id:
            event_id = hashlib.sha256(payload).hexdigest()
        event_id = event_id[:128]
        if event_type == SETTLED_EVENT_TYPE:
            return self.repository.settle_payment(
                invoice_id, event_id=event_id, event_type=event_type,
                provider=PROVIDER_NAME, now=now)
        if event_type in FAILED_EVENT_TYPES:
            return self.repository.mark_payment_failed(
                invoice_id, event_id=event_id, event_type=event_type,
                provider=PROVIDER_NAME, now=now)
        return {"outcome": "ignored", "event_type": event_type}

    def confirm_sandbox_payment(self, user_id: str, payment_id: str,
                                *, now: datetime | None = None) -> dict:
        """Sandbox-only helper. Signs a webhook locally and runs the real handler."""
        if self.provider_mode != SUPPORTED_PROVIDER_MODE:
            raise PermissionError("Sandbox confirmation is disabled.")
        if not self.webhook_secret:
            raise RuntimeError("BILLING_WEBHOOK_SECRET is not configured.")
        payment = self.repository.payment(payment_id)
        if payment is None or payment["user_id"] != user_id:
            raise LookupError("Payment not found.")
        if payment["provider"] != PROVIDER_NAME:
            raise ValueError("Payment does not belong to the sandbox provider.")
        payload = json.dumps({
            "deliveryId": f"sandbox_{secrets.token_hex(12)}",
            "type": SETTLED_EVENT_TYPE,
            "invoiceId": payment["provider_payment_id"],
        }, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return self.handle_webhook(payload, "sha256=" + _signature(self.webhook_secret, payload),
                                   now=now)

    # ------------------------------------------------------------ withdrawals
    def request_withdrawal(self, user_id: str, *, amount_usd_cents: int,
                           currency: str, address: str,
                           now: datetime | None = None) -> dict:
        return self.repository.create_withdrawal(
            user_id, amount_usd_cents=amount_usd_cents, currency=currency,
            address=address, now=now)
