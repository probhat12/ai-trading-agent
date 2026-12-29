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
import os
import re
import secrets
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage

from .repository import (
    BillingRepository, COMMISSION_RATE_BPS, SUBSCRIPTION_DAYS,
    SUBSCRIPTION_PRICE_USD_CENTS, TRIAL_DAYS, parse_timestamp, utc_now,
)

PROVIDER_NAME = "sandbox_btcpay"
_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,63}$")
SUPPORTED_PROVIDER_MODE = "sandbox"
SETTLED_EVENT_TYPE = "InvoiceSettled"
FAILED_EVENT_TYPES = frozenset({"InvoiceExpired", "InvoiceInvalid", "InvoicePaymentFailed"})


def _signature(secret: str, payload: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


class BillingService:
    def __init__(self, repository: BillingRepository, *, webhook_secret: str = "",
                 provider_mode: str = SUPPORTED_PROVIDER_MODE,
                 email_mode: str | None = None,
                 email_from: str | None = None,
                 public_url: str | None = None,
                 smtp_host: str | None = None, smtp_port: int | None = None,
                 smtp_username: str | None = None,
                 smtp_password: str | None = None,
                 min_withdrawal_usd_cents: int | None = None):
        if provider_mode.strip().casefold() != SUPPORTED_PROVIDER_MODE:
            raise RuntimeError(
                "Only the sandbox payment provider is supported. "
                "Live payment activation needs separate approval.")
        mode = (email_mode or os.getenv("BILLING_EMAIL_MODE", "outbox")).strip().casefold()
        if mode not in {"outbox", "smtp"}:
            raise RuntimeError("BILLING_EMAIL_MODE must be outbox or smtp.")
        self.email_mode = mode
        self.email_from = (email_from or os.getenv("BILLING_EMAIL_FROM", "")).strip()
        self.public_url = (public_url or os.getenv("BILLING_PUBLIC_URL", "")).strip().rstrip("/")
        self.smtp_host = (smtp_host or os.getenv("BILLING_SMTP_HOST", "")).strip()
        self.smtp_port = int(smtp_port or os.getenv("BILLING_SMTP_PORT", "587"))
        self.smtp_username = (smtp_username or os.getenv("BILLING_SMTP_USERNAME", "")).strip()
        self.smtp_password = smtp_password or os.getenv("BILLING_SMTP_PASSWORD", "")
        if self.email_mode == "smtp" and not (self.smtp_host and self.email_from):
            raise RuntimeError("BILLING_SMTP_HOST and BILLING_EMAIL_FROM are required for SMTP delivery.")
        self.repository = repository
        self.webhook_secret = webhook_secret.strip()
        self.provider_mode = SUPPORTED_PROVIDER_MODE
        if min_withdrawal_usd_cents is None:
            min_withdrawal_usd_cents = int(os.getenv("BILLING_MIN_WITHDRAWAL_USD_CENTS", "2000"))
        self.min_withdrawal_usd_cents = max(1, int(min_withdrawal_usd_cents))

    def set_min_withdrawal_usd_cents(self, value: int) -> int:
        self.min_withdrawal_usd_cents = max(1, int(value))
        return self.min_withdrawal_usd_cents

    # -------------------------------------------------------------- profiles
    def validate_referral_code(self, code: str | None) -> str | None:
        if not code or not code.strip():
            return None
        code = code.strip()
        if self.repository.profile_by_code(code) is None:
            raise ValueError("Unknown referral code.")
        return code

    def _normalize_email(self, email: str | None) -> str | None:
        clean_email = email.strip().casefold() if email and email.strip() else None
        if clean_email is not None and not _EMAIL_RE.fullmatch(clean_email):
            raise ValueError("Email address format is not accepted.")
        return clean_email

    def validate_registration(self, referral_code: str | None,
                              email: str | None = None) -> tuple[str | None, str | None]:
        """Check referral and email before the auth account row is created."""
        code = self.validate_referral_code(referral_code)
        clean_email = self._normalize_email(email)
        if not clean_email:
            raise ValueError("An email address is required to register.")
        if self.repository.profile_by_email(clean_email) is not None:
            raise ValueError("An account with that email already exists.")
        return code, clean_email

    def create_profile(self, user_id: str, account_kind: str,
                       referral_code: str | None = None,
                       email: str | None = None,
                       signup_ip: str | None = None,
                       now: datetime | None = None,
                       email_verified: bool = False) -> dict:
        code = self.validate_referral_code(referral_code)
        clean_email = self._normalize_email(email)
        clean_ip = signup_ip.strip()[:64] if signup_ip and signup_ip.strip() else None
        return self.repository.create_profile(user_id, account_kind=account_kind,
                                              referrer_code=code, email=clean_email,
                                              signup_ip=clean_ip, now=now,
                                              email_verified=email_verified)

    # ------------------------------------------------------ email verification
    @staticmethod
    def _email_configured(profile: dict) -> bool:
        return bool(profile["email_verified_at"] or profile["legacy_verified"])

    def _verification_url(self, token: str) -> str:
        path = f"/verify-email?token={token}"
        if self.public_url:
            return f"{self.public_url}{path}"
        return path

    def _deliver_email(self, message: dict) -> str:
        """Deliver one message. Outbox mode never calls a network provider."""
        if self.email_mode == "outbox":
            return "outbox"
        email = EmailMessage()
        email["From"] = self.email_from
        email["To"] = message["email"]
        email["Subject"] = message["subject"]
        email.set_content(message["body"])
        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=10) as client:
                client.ehlo()
                if self.smtp_port == 587:
                    client.starttls()
                    client.ehlo()
                if self.smtp_username:
                    client.login(self.smtp_username, self.smtp_password)
                client.send_message(email)
        except Exception as exc:  # pragma: no cover - network failure path
            return f"failed:{type(exc).__name__}"
        return "sent"

    def send_verification_email(self, user_id: str, *, resend: bool = False,
                                now: datetime | None = None) -> dict:
        profile = self.repository.profile(user_id)
        if profile is None:
            raise LookupError("Billing profile not found.")
        if profile["account_kind"] != "self":
            raise ValueError("Staff accounts do not need email verification.")
        if not profile["email"]:
            raise ValueError("No email address is stored for this account.")
        if self._email_configured(profile):
            return {"verified": True, "delivery": "already_verified", "email": profile["email"]}
        issued = self.repository.create_email_verification(
            user_id, profile["email"], now=now, enforce_cooldown=resend)
        url = self._verification_url(issued["token"])
        body = ("Verify your BANKRUPT AI account email to start your 30-day premium trial.\n"
                f"Open this link within 24 hours: {url}\n"
                "If you did not create this account, ignore this email.")
        message = self.repository.enqueue_email(
            user_id, profile["email"], subject="Verify your BANKRUPT AI email",
            body=body, verification_url=url, now=now)
        delivery = self._deliver_email(message)
        return {"verified": False, "delivery": delivery, "email": profile["email"],
                "expires_at": issued["expires_at"]}

    def _password_reset_url(self, token: str) -> str:
        path = f"/reset-password?token={token}"
        if self.public_url:
            return f"{self.public_url}{path}"
        return path

    def send_password_reset_email(self, user_id: str, email: str, token: str, *,
                                  now: datetime | None = None) -> dict:
        """Queue and optionally send one password reset link. Never returns the token."""
        url = self._password_reset_url(token)
        body = ("Reset your BANKRUPT AI account password.\n"
                f"Open this link within 1 hour: {url}\n"
                "If you did not ask for this reset, ignore this email. Your password stays unchanged.")
        message = self.repository.enqueue_email(
            user_id, email, subject="Reset your BANKRUPT AI password",
            body=body, verification_url=url, now=now)
        delivery = self._deliver_email(message)
        return {"delivery": delivery, "email": email}

    def verify_email(self, token: str, *, now: datetime | None = None) -> dict:
        if not token or not token.strip():
            raise ValueError("A verification token is required.")
        profile = self.repository.consume_email_verification(token, now=now)
        return {"verified": True, "email": profile["email"],
                "verified_at": profile["email_verified_at"]}

    def email_status(self, user_id: str, *, now: datetime | None = None) -> dict:
        status = self.repository.email_verification_status(user_id, now=now)
        if status is None:
            raise LookupError("Billing profile not found.")
        return status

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
        manual_grant = self.repository.manual_grant(user_id, now=current)
        trial_end = parse_timestamp(profile["trial_ends_at"]) if profile else None
        active_trial = trial_end is not None and trial_end > current
        email_verified = bool(profile and (profile["email_verified_at"]
                                           or profile["legacy_verified"]))
        if role == "admin":
            premium, reason = True, "admin"
        elif profile is not None and profile["account_kind"] == "provisioned":
            premium, reason = True, "staff_account"
        elif active_subscription:
            premium, reason = True, "subscription"
        elif manual_grant is not None:
            premium, reason = True, "admin_grant"
        elif active_trial and email_verified:
            premium, reason = True, "trial"
        elif active_trial and not email_verified:
            # The 30-day trial is preserved, but an unverified email cannot use it.
            premium, reason = False, "email_verification_required"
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
            "email": profile["email"] if profile else None,
            "email_verified": email_verified,
            "admin_grant_until": manual_grant["expires_at"] if manual_grant else None,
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
            "min_withdrawal_usd_cents": self.min_withdrawal_usd_cents,
            "email": self.repository.email_verification_status(user_id, now=now),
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
            address=address, now=now,
            min_amount_usd_cents=self.min_withdrawal_usd_cents)
