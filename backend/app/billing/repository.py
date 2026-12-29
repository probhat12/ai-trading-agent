"""SQLite persistence for referrals, trials, subscriptions, payments and payouts.

The schema is versioned with ``billing_schema_migrations`` in the same way as
the news and prediction stores. Every write that changes money runs in one
``BEGIN IMMEDIATE`` transaction so a webhook cannot activate a subscription
twice or overdraw a commission balance.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 3
SUBSCRIPTION_PRICE_USD_CENTS = 1000
SUBSCRIPTION_DAYS = 30
TRIAL_DAYS = 30
EMAIL_VERIFICATION_TTL_HOURS = 24
EMAIL_VERIFICATION_RESEND_SECONDS = 60
COMMISSION_RATE_BPS = 1000
REFERRAL_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def parse_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else None


def _referral_code() -> str:
    return "".join(secrets.choice(REFERRAL_ALPHABET) for _ in range(8))


def mask_payout_address(address: str | None) -> str:
    """Mask a payout address so only its first and last four characters show."""
    value = (address or "").strip()
    if len(value) <= 8:
        return "*" * len(value)
    return f"{value[:4]}…{value[-4:]}"


class BillingRepository:
    def __init__(self, database_path: str | Path):
        self.path = str(database_path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._migrate()

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        try:
            yield db
        finally:
            db.close()

    def _migrate(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS billing_schema_migrations("
                       "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
            versions = {row[0] for row in db.execute(
                "SELECT version FROM billing_schema_migrations")}
            if 1 not in versions:
                for statement in (
                    """CREATE TABLE billing_profiles(
                        user_id TEXT PRIMARY KEY,
                        referral_code TEXT NOT NULL UNIQUE COLLATE NOCASE,
                        referred_by_user_id TEXT,
                        account_kind TEXT NOT NULL CHECK(account_kind IN ('self','provisioned')),
                        trial_started_at TEXT,
                        trial_ends_at TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )""",
                    "CREATE INDEX billing_profiles_referrer ON billing_profiles(referred_by_user_id)",
                    """CREATE TABLE billing_referrals(
                        referral_id TEXT PRIMARY KEY,
                        referrer_user_id TEXT NOT NULL,
                        referred_user_id TEXT NOT NULL UNIQUE,
                        referral_code TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )""",
                    "CREATE INDEX billing_referrals_referrer ON billing_referrals(referrer_user_id,created_at DESC)",
                    """CREATE TABLE billing_subscriptions(
                        user_id TEXT PRIMARY KEY,
                        plan TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('active','canceled','expired')),
                        price_usd_cents INTEGER NOT NULL,
                        current_period_start TEXT NOT NULL,
                        current_period_end TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )""",
                    """CREATE TABLE billing_payments(
                        payment_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        provider_payment_id TEXT NOT NULL,
                        amount_usd_cents INTEGER NOT NULL,
                        currency TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('pending','verified','failed')),
                        created_at TEXT NOT NULL,
                        verified_at TEXT,
                        UNIQUE(provider,provider_payment_id)
                    )""",
                    "CREATE INDEX billing_payments_user ON billing_payments(user_id,created_at DESC)",
                    """CREATE TABLE billing_commissions(
                        commission_id TEXT PRIMARY KEY,
                        payment_id TEXT NOT NULL UNIQUE,
                        referral_id TEXT NOT NULL,
                        referrer_user_id TEXT NOT NULL,
                        referred_user_id TEXT NOT NULL,
                        amount_usd_cents INTEGER NOT NULL,
                        rate_bps INTEGER NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('earned','paid')),
                        earned_at TEXT NOT NULL,
                        paid_at TEXT,
                        withdrawal_id TEXT
                    )""",
                    "CREATE INDEX billing_commissions_referrer ON billing_commissions(referrer_user_id,status)",
                    """CREATE TABLE billing_withdrawals(
                        withdrawal_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        amount_usd_cents INTEGER NOT NULL CHECK(amount_usd_cents>0),
                        currency TEXT NOT NULL,
                        address TEXT NOT NULL,
                        status TEXT NOT NULL CHECK(status IN ('requested','approved','paid','rejected')),
                        requested_at TEXT NOT NULL,
                        decided_at TEXT,
                        decided_by TEXT,
                        payout_reference TEXT,
                        note TEXT
                    )""",
                    "CREATE INDEX billing_withdrawals_user ON billing_withdrawals(user_id,requested_at DESC)",
                    "CREATE INDEX billing_withdrawals_status ON billing_withdrawals(status,requested_at)",
                    """CREATE TABLE billing_webhook_events(
                        event_id TEXT PRIMARY KEY,
                        provider TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        received_at TEXT NOT NULL,
                        outcome TEXT NOT NULL
                    )""",
                ):
                    db.execute(statement)
                db.execute("INSERT INTO billing_schema_migrations(version,applied_at) VALUES(?,?)",
                           (1, timestamp(utc_now())))
            db.execute("COMMIT")
        self._migrate_v2()
        self._migrate_v3()
        self._migrate_v4()
        self._migrate_v5()

    def _migrate_v2(self) -> None:
        """Add verified email, referral review and the full commission lifecycle.

        Existing self-service accounts are grandfathered as verified so the
        migration cannot lock current staging users out. Original trial dates,
        referrals and earned commissions are preserved.
        """
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            versions = {row[0] for row in db.execute(
                "SELECT version FROM billing_schema_migrations")}
            if 2 in versions:
                db.execute("COMMIT")
                return
            profile_columns = {row[1] for row in db.execute("PRAGMA table_info(billing_profiles)")}
            for column, kind in (("email", "TEXT"), ("email_verified_at", "TEXT"),
                                 ("legacy_verified", "INTEGER NOT NULL DEFAULT 0"),
                                 ("signup_ip", "TEXT"),
                                 ("risk_status", "TEXT NOT NULL DEFAULT 'clear'"),
                                 ("risk_reason", "TEXT")):
                if column not in profile_columns:
                    db.execute(f"ALTER TABLE billing_profiles ADD COLUMN {column} {kind}")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS billing_profiles_email "
                       "ON billing_profiles(LOWER(email)) WHERE email IS NOT NULL")
            referral_columns = {row[1] for row in db.execute("PRAGMA table_info(billing_referrals)")}
            for column, kind in (("status", "TEXT NOT NULL DEFAULT 'confirmed'"),
                                 ("risk_flags", "TEXT NOT NULL DEFAULT '[]'"),
                                 ("reviewed_at", "TEXT"), ("reviewed_by", "TEXT"),
                                 ("note", "TEXT")):
                if column not in referral_columns:
                    db.execute(f"ALTER TABLE billing_referrals ADD COLUMN {column} {kind}")
            payment_columns = {row[1] for row in db.execute("PRAGMA table_info(billing_payments)")}
            if "refunded_at" not in payment_columns:
                db.execute("ALTER TABLE billing_payments ADD COLUMN refunded_at TEXT")
            # Rebuild commissions to allow pending/approved/rejected/paid/reversed.
            db.execute("""CREATE TABLE billing_commissions_v2(
                commission_id TEXT PRIMARY KEY,
                payment_id TEXT NOT NULL UNIQUE,
                referral_id TEXT NOT NULL,
                referrer_user_id TEXT NOT NULL,
                referred_user_id TEXT NOT NULL,
                amount_usd_cents INTEGER NOT NULL,
                rate_bps INTEGER NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','paid','reversed')),
                earned_at TEXT NOT NULL,
                approved_at TEXT,
                rejected_at TEXT,
                paid_at TEXT,
                reversed_at TEXT,
                reversal_reason TEXT,
                withdrawal_id TEXT
            )""")
            db.execute("""INSERT INTO billing_commissions_v2(
                commission_id,payment_id,referral_id,referrer_user_id,referred_user_id,
                amount_usd_cents,rate_bps,status,earned_at,paid_at,withdrawal_id)
                SELECT commission_id,payment_id,referral_id,referrer_user_id,referred_user_id,
                amount_usd_cents,rate_bps,
                CASE status WHEN 'earned' THEN 'approved' ELSE status END,
                earned_at,paid_at,withdrawal_id FROM billing_commissions""")
            db.execute("DROP TABLE billing_commissions")
            db.execute("ALTER TABLE billing_commissions_v2 RENAME TO billing_commissions")
            db.execute("CREATE INDEX billing_commissions_referrer "
                       "ON billing_commissions(referrer_user_id,status)")
            db.execute("CREATE INDEX IF NOT EXISTS billing_referrals_status "
                       "ON billing_referrals(status,created_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS billing_email_verifications(
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                email TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                consumed_at TEXT
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS billing_email_verifications_user "
                       "ON billing_email_verifications(user_id,created_at DESC)")
            db.execute("""CREATE TABLE IF NOT EXISTS billing_email_outbox(
                message_id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                email TEXT NOT NULL,
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                verification_url TEXT NOT NULL,
                created_at TEXT NOT NULL
            )""")
            # Grandfather existing self-service profiles. They keep their current
            # trial or subscription and are not treated as unverified new users.
            db.execute("UPDATE billing_profiles SET legacy_verified=1 "
                       "WHERE email IS NULL AND account_kind='self'")
            db.execute("UPDATE billing_referrals SET status='confirmed' WHERE status IS NULL")
            db.execute("INSERT INTO billing_schema_migrations(version,applied_at) VALUES(?,?)",
                       (2, timestamp(utc_now())))
            db.execute("COMMIT")

    def _migrate_v3(self) -> None:
        """Add partial payout/reversal accounting for commissions and refunds.

        A commission can now be paid out over several withdrawals and can be
        partly reversed by a partial refund. Allocation rows keep the exact
        history without rewriting the original commission amount.
        """
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            versions = {row[0] for row in db.execute(
                "SELECT version FROM billing_schema_migrations")}
            if 3 in versions:
                db.execute("COMMIT")
                return
            commission_columns = {row[1] for row in db.execute(
                "PRAGMA table_info(billing_commissions)")}
            for column in ("withdrawn_usd_cents", "reversed_usd_cents"):
                if column not in commission_columns:
                    db.execute(f"ALTER TABLE billing_commissions ADD COLUMN {column} "
                               "INTEGER NOT NULL DEFAULT 0")
            payment_columns = {row[1] for row in db.execute(
                "PRAGMA table_info(billing_payments)")}
            if "refunded_usd_cents" not in payment_columns:
                db.execute("ALTER TABLE billing_payments ADD COLUMN refunded_usd_cents "
                           "INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS billing_commission_allocations(
                allocation_id TEXT PRIMARY KEY,
                commission_id TEXT NOT NULL,
                withdrawal_id TEXT NOT NULL,
                amount_usd_cents INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(commission_id, withdrawal_id)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS billing_allocations_withdrawal "
                       "ON billing_commission_allocations(withdrawal_id)")
            # Preserve the meaning of rows created before partial accounting.
            db.execute("UPDATE billing_commissions SET withdrawn_usd_cents=amount_usd_cents "
                       "WHERE status='paid' AND withdrawn_usd_cents=0")
            db.execute("UPDATE billing_commissions SET reversed_usd_cents=amount_usd_cents "
                       "WHERE status='reversed' AND reversed_usd_cents=0")
            db.execute("INSERT INTO billing_schema_migrations(version,applied_at) VALUES(?,?)",
                       (3, timestamp(utc_now())))
            db.execute("COMMIT")

    def _migrate_v4(self) -> None:
        """Add manual premium grants recorded by administrators."""
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS billing_manual_grants("
                       "user_id TEXT PRIMARY KEY,"
                       "granted_by TEXT NOT NULL,"
                       "granted_at TEXT NOT NULL,"
                       "expires_at TEXT,"
                       "revoked_at TEXT,"
                       "revoked_by TEXT,"
                       "revoked_reason TEXT,"
                       "reason TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO billing_schema_migrations(version,applied_at) "
                       "VALUES(4,?)", (timestamp(utc_now()),))
            db.execute("COMMIT")

    def _migrate_v5(self) -> None:
        """Keep payout details separate from the approval decision."""
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            versions = {row[0] for row in db.execute(
                "SELECT version FROM billing_schema_migrations")}
            if 5 in versions:
                db.execute("COMMIT")
                return
            columns = {row[1] for row in db.execute(
                "PRAGMA table_info(billing_withdrawals)")}
            for column in ("payout_at", "payout_by", "payout_note"):
                if column not in columns:
                    db.execute(f"ALTER TABLE billing_withdrawals ADD COLUMN {column} TEXT")
            # Existing paid rows stored the payout in the decision columns.
            db.execute("UPDATE billing_withdrawals SET payout_at=decided_at,"
                       "payout_by=decided_by,payout_note=note "
                       "WHERE status='paid' AND payout_at IS NULL")
            db.execute("INSERT INTO billing_schema_migrations(version,applied_at) VALUES(?,?)",
                       (5, timestamp(utc_now())))
            db.execute("COMMIT")

    # ---------------------------------------------------------------- profiles
    @staticmethod
    def _profile(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {key: row[key] for key in row.keys()}

    def profile(self, user_id: str) -> dict | None:
        with self._db() as db:
            return self._profile(db.execute(
                "SELECT * FROM billing_profiles WHERE user_id=?", (user_id,)).fetchone())

    def profile_by_code(self, code: str) -> dict | None:
        with self._db() as db:
            return self._profile(db.execute(
                "SELECT * FROM billing_profiles WHERE referral_code=? COLLATE NOCASE",
                (code.strip(),)).fetchone())

    def profile_by_email(self, email: str) -> dict | None:
        with self._db() as db:
            return self._profile(db.execute(
                "SELECT * FROM billing_profiles WHERE LOWER(email)=?",
                (email.strip().casefold(),)).fetchone())

    def mark_email_verified(self, user_id: str, *, now: datetime | None = None) -> dict | None:
        """Record that the account email ownership was proven (e.g. Firebase verified)."""
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_profiles WHERE user_id=?",
                             (user_id,)).fetchone()
            if row is not None and row["email"] and row["email_verified_at"] is None:
                db.execute("UPDATE billing_profiles SET email_verified_at=?,updated_at=? "
                           "WHERE user_id=?", (current, current, user_id))
                row = db.execute("SELECT * FROM billing_profiles WHERE user_id=?",
                                 (user_id,)).fetchone()
            db.execute("COMMIT")
        return self._profile(row)

    # ------------------------------------------------------ email verification
    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def create_email_verification(self, user_id: str, email: str, *,
                                  now: datetime | None = None,
                                  ttl_hours: int = EMAIL_VERIFICATION_TTL_HOURS,
                                  enforce_cooldown: bool = True) -> dict:
        """Issue one single-use token. Only its SHA-256 hash is stored."""
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        clean_email = email.strip().casefold()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute(
                "SELECT created_at FROM billing_email_verifications WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT 1", (user_id,)).fetchone()
            if enforce_cooldown and latest is not None:
                last = parse_timestamp(latest["created_at"])
                if last is not None and (current - last).total_seconds() < EMAIL_VERIFICATION_RESEND_SECONDS:
                    db.execute("ROLLBACK")
                    raise ValueError("Wait before requesting another verification email.")
            # A new link invalidates every earlier unused link for this account.
            db.execute("UPDATE billing_email_verifications SET consumed_at=? "
                       "WHERE user_id=? AND consumed_at IS NULL", (moment, user_id))
            token = secrets.token_urlsafe(32)
            expires_at = timestamp(current + timedelta(hours=ttl_hours))
            db.execute("INSERT INTO billing_email_verifications(token_hash,user_id,email,"
                       "created_at,expires_at,consumed_at) VALUES(?,?,?,?,?,NULL)",
                       (self._token_hash(token), user_id, clean_email, moment, expires_at))
            db.execute("COMMIT")
        return {"token": token, "expires_at": expires_at}

    def enqueue_email(self, user_id: str, email: str, *, subject: str, body: str,
                      verification_url: str, now: datetime | None = None) -> dict:
        message_id = secrets.token_hex(16)
        with self._db() as db:
            db.execute("INSERT INTO billing_email_outbox(message_id,user_id,email,subject,"
                       "body,verification_url,created_at) VALUES(?,?,?,?,?,?,?)",
                       (message_id, user_id, email, subject, body, verification_url,
                        timestamp(now or utc_now())))
        return {"message_id": message_id, "email": email, "subject": subject}

    def consume_email_verification(self, token: str, *,
                                   now: datetime | None = None) -> dict:
        """Consume a token exactly once and mark the profile email verified."""
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        token_hash = self._token_hash(token.strip())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_email_verifications WHERE token_hash=?",
                             (token_hash,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("Verification link is not valid.")
            if row["consumed_at"] is not None:
                db.execute("ROLLBACK")
                raise ValueError("Verification link was already used.")
            expires_at = parse_timestamp(row["expires_at"])
            if expires_at is None or expires_at <= current:
                db.execute("ROLLBACK")
                raise ValueError("Verification link has expired.")
            db.execute("UPDATE billing_email_verifications SET consumed_at=? "
                       "WHERE token_hash=? AND consumed_at IS NULL", (moment, token_hash))
            db.execute("UPDATE billing_profiles SET email_verified_at=?,updated_at=? "
                       "WHERE user_id=?", (moment, moment, row["user_id"]))
            profile = db.execute("SELECT * FROM billing_profiles WHERE user_id=?",
                                 (row["user_id"],)).fetchone()
            db.execute("COMMIT")
        return self._profile(profile)  # type: ignore[return-value]

    def email_verification_status(self, user_id: str, *,
                                  now: datetime | None = None) -> dict | None:
        profile = self.profile(user_id)
        if profile is None:
            return None
        current = (now or utc_now()).astimezone(timezone.utc)
        with self._db() as db:
            pending = db.execute(
                "SELECT expires_at FROM billing_email_verifications WHERE user_id=? "
                "AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1",
                (user_id,)).fetchone()
        pending_until = pending["expires_at"] if pending else None
        if pending_until is not None:
            expires_at = parse_timestamp(pending_until)
            if expires_at is None or expires_at <= current:
                pending_until = None
        return {"email": profile["email"],
                "verified": bool(profile["email_verified_at"] or profile["legacy_verified"]),
                "verified_at": profile["email_verified_at"],
                "pending_until": pending_until}

    def email_outbox(self, user_id: str, *, limit: int = 10) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with self._db() as db:
            rows = db.execute("SELECT * FROM billing_email_outbox WHERE user_id=? "
                              "ORDER BY created_at DESC LIMIT ?", (user_id, limit)).fetchall()
        return [dict(row) for row in rows]

    def create_profile(self, user_id: str, *, account_kind: str,
                       referrer_code: str | None = None,
                       email: str | None = None,
                       signup_ip: str | None = None,
                       now: datetime | None = None,
                       trial_days: int = TRIAL_DAYS,
                       email_verified: bool = False) -> dict:
        if account_kind not in {"self", "provisioned"}:
            raise ValueError("Account kind must be self or provisioned.")
        current = (now or utc_now()).astimezone(timezone.utc)
        normalized_email = email.strip().casefold() if email and email.strip() else None
        # The documented 30-day trial starts at registration for self accounts.
        # Admin-provisioned staff accounts never receive a trial.
        trial_start = timestamp(current) if account_kind == "self" else None
        trial_end = (timestamp(current + timedelta(days=trial_days))
                     if account_kind == "self" else None)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM billing_profiles WHERE user_id=?",
                                  (user_id,)).fetchone()
            if existing is not None:
                db.execute("COMMIT")
                return self._profile(existing)  # type: ignore[return-value]
            if normalized_email and db.execute(
                    "SELECT 1 FROM billing_profiles WHERE LOWER(email)=?",
                    (normalized_email,)).fetchone() is not None:
                db.execute("ROLLBACK")
                raise ValueError("An account with that email already exists.")
            referrer = None
            if referrer_code:
                referrer = db.execute(
                    "SELECT * FROM billing_profiles WHERE referral_code=? COLLATE NOCASE",
                    (referrer_code.strip(),)).fetchone()
                if referrer is None:
                    db.execute("ROLLBACK")
                    raise ValueError("Unknown referral code.")
                if referrer["user_id"] == user_id:
                    db.execute("ROLLBACK")
                    raise ValueError("You cannot use your own referral code.")
            risk_flags: list[str] = []
            if referrer is not None:
                if signup_ip and referrer["signup_ip"] and signup_ip == referrer["signup_ip"]:
                    risk_flags.append("same_signup_ip")
                recent = db.execute(
                    "SELECT COUNT(*) FROM billing_referrals WHERE referrer_user_id=? "
                    "AND created_at>=?", (referrer["user_id"],
                    timestamp(current - timedelta(hours=24)))).fetchone()[0]
                if recent >= 10:
                    risk_flags.append("high_referral_velocity")
            risk_status = "review" if risk_flags else "clear"
            risk_reason = ",".join(risk_flags) if risk_flags else None
            code = None
            for _ in range(8):
                candidate = _referral_code()
                if db.execute("SELECT 1 FROM billing_profiles WHERE referral_code=? COLLATE NOCASE",
                              (candidate,)).fetchone() is None:
                    code = candidate
                    break
            if code is None:
                db.execute("ROLLBACK")
                raise RuntimeError("Could not allocate a referral code.")
            db.execute(
                "INSERT INTO billing_profiles(user_id,referral_code,referred_by_user_id,"
                "account_kind,trial_started_at,trial_ends_at,created_at,updated_at,"
                "email,email_verified_at,legacy_verified,signup_ip,risk_status,risk_reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user_id, code, referrer["user_id"] if referrer else None,
                 account_kind, trial_start, trial_end, timestamp(current), timestamp(current),
                 normalized_email,
                 timestamp(current) if (email_verified and normalized_email) else None,
                 1 if (account_kind == "self" and normalized_email is None) else 0,
                 signup_ip, risk_status, risk_reason))
            if referrer is not None:
                # Attribution is immutable once created. Only a high-velocity
                # pattern starts as pending; a shared proxy IP is flagged for
                # review but does not block normal attribution.
                status = "pending" if "high_referral_velocity" in risk_flags else "confirmed"
                db.execute(
                    "INSERT INTO billing_referrals(referral_id,referrer_user_id,"
                    "referred_user_id,referral_code,created_at,status,risk_flags) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (secrets.token_hex(16), referrer["user_id"], user_id,
                     referrer["referral_code"], timestamp(current), status,
                     json.dumps(risk_flags, separators=(",", ":"))))
            row = db.execute("SELECT * FROM billing_profiles WHERE user_id=?", (user_id,)).fetchone()
            db.execute("COMMIT")
        return self._profile(row)  # type: ignore[return-value]

    def referral_for(self, user_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM billing_referrals WHERE referred_user_id=?",
                             (user_id,)).fetchone()
        return dict(row) if row else None

    def list_referrals(self, referrer_user_id: str) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT r.*, COALESCE(SUM(CASE WHEN c.status IN ('approved','paid') "
                "THEN MAX(0,c.amount_usd_cents-c.withdrawn_usd_cents-c.reversed_usd_cents) "
                "ELSE 0 END),0) AS earned_usd_cents "
                "FROM billing_referrals r LEFT JOIN billing_commissions c "
                "ON c.referral_id=r.referral_id "
                "WHERE r.referrer_user_id=? GROUP BY r.referral_id "
                "ORDER BY r.created_at DESC", (referrer_user_id,)).fetchall()
        return [dict(row) for row in rows]

    def list_referrals_for_review(self, *, status: str | None = None,
                                  limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        query = "SELECT * FROM billing_referrals"
        params: tuple = ()
        if status:
            query += " WHERE status=?"
            params = (status,)
        query += " ORDER BY created_at DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(query, params + (limit,)).fetchall()
        return [dict(row) for row in rows]

    def review_referral(self, referral_id: str, *, approve: bool, admin: str,
                        note: str | None = None,
                        now: datetime | None = None) -> dict:
        """Resolve a pending referral. Attribution fields never change."""
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_referrals WHERE referral_id=?",
                             (referral_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("Referral not found.")
            if row["status"] != "pending":
                db.execute("ROLLBACK")
                raise ValueError("Only a pending referral can be reviewed.")
            new_status = "confirmed" if approve else "rejected"
            db.execute("UPDATE billing_referrals SET status=?,reviewed_at=?,"
                       "reviewed_by=?,note=? WHERE referral_id=? AND status='pending'",
                       (new_status, moment, admin, note, referral_id))
            if approve:
                db.execute("UPDATE billing_commissions SET status='approved',approved_at=? "
                           "WHERE referral_id=? AND status='pending'",
                           (moment, referral_id))
            else:
                db.execute("UPDATE billing_commissions SET status='rejected',rejected_at=? "
                           "WHERE referral_id=? AND status='pending'",
                           (moment, referral_id))
            updated = db.execute("SELECT * FROM billing_referrals WHERE referral_id=?",
                                 (referral_id,)).fetchone()
            db.execute("COMMIT")
        return dict(updated)

    # ----------------------------------------------------------- subscriptions
    def subscription(self, user_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM billing_subscriptions WHERE user_id=?",
                             (user_id,)).fetchone()
        return dict(row) if row else None

    def _active_subscription(self, db: sqlite3.Connection, user_id: str,
                             current: datetime) -> sqlite3.Row | None:
        row = db.execute("SELECT * FROM billing_subscriptions WHERE user_id=? AND status='active'",
                         (user_id,)).fetchone()
        if row is None or parse_timestamp(row["current_period_end"]) <= current:
            return None
        return row

    # --------------------------------------------------------------- payments
    def create_payment(self, user_id: str, *, provider: str, provider_payment_id: str,
                       amount_usd_cents: int, currency: str = "USD",
                       now: datetime | None = None) -> dict:
        payment_id = secrets.token_hex(16)
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute(
                "INSERT INTO billing_payments(payment_id,user_id,provider,"
                "provider_payment_id,amount_usd_cents,currency,status,created_at,"
                "verified_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (payment_id, user_id, provider, provider_payment_id,
                 amount_usd_cents, currency, "pending", current, None))
            row = db.execute("SELECT * FROM billing_payments WHERE payment_id=?",
                             (payment_id,)).fetchone()
        return dict(row)

    def payment(self, payment_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM billing_payments WHERE payment_id=?",
                             (payment_id,)).fetchone()
        return dict(row) if row else None

    def settle_payment(self, provider_payment_id: str, *, event_id: str,
                       event_type: str, provider: str = "btcpay",
                       now: datetime | None = None) -> dict:
        """Verify one signed webhook and activate the paid period exactly once."""
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT outcome FROM billing_webhook_events WHERE event_id=?",
                                  (event_id,)).fetchone()
            if existing is not None:
                db.execute("COMMIT")
                return {"outcome": "duplicate", "detail": existing["outcome"]}
            db.execute("INSERT INTO billing_webhook_events VALUES(?,?,?,?,?)",
                       (event_id, provider, event_type[:64], moment, "processing"))
            payment = db.execute(
                "SELECT * FROM billing_payments WHERE provider=? AND provider_payment_id=?",
                (provider, provider_payment_id)).fetchone()
            if payment is None:
                db.execute("UPDATE billing_webhook_events SET outcome='unknown_payment' WHERE event_id=?",
                           (event_id,))
                db.execute("COMMIT")
                return {"outcome": "unknown_payment"}
            if payment["refunded_at"]:
                db.execute("UPDATE billing_webhook_events SET outcome='refunded_payment' WHERE event_id=?",
                           (event_id,))
                db.execute("COMMIT")
                return {"outcome": "refunded_payment"}
            if payment["status"] == "failed":
                db.execute("UPDATE billing_webhook_events SET outcome='ineligible_payment' WHERE event_id=?",
                           (event_id,))
                db.execute("COMMIT")
                return {"outcome": "ineligible_payment"}
            if (payment["currency"] != "USD"
                    or payment["amount_usd_cents"] != SUBSCRIPTION_PRICE_USD_CENTS):
                # Fail closed: a webhook cannot activate a period for an amount
                # or currency that does not match the published plan price.
                db.execute("UPDATE billing_webhook_events SET outcome='invalid_payment_terms' "
                           "WHERE event_id=?", (event_id,))
                db.execute("COMMIT")
                return {"outcome": "invalid_payment_terms"}
            if payment["status"] == "verified":
                db.execute("UPDATE billing_webhook_events SET outcome='already_verified' WHERE event_id=?",
                           (event_id,))
                db.execute("COMMIT")
                return {"outcome": "already_verified", "payment_id": payment["payment_id"]}
            subscription = self._active_subscription(db, payment["user_id"], current)
            period_start = (parse_timestamp(subscription["current_period_end"])
                            if subscription is not None else current)
            period_end = period_start + timedelta(days=SUBSCRIPTION_DAYS)
            db.execute("UPDATE billing_payments SET status='verified',verified_at=? "
                       "WHERE payment_id=?", (moment, payment["payment_id"]))
            db.execute(
                "INSERT INTO billing_subscriptions VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET plan=excluded.plan,status=excluded.status,"
                "price_usd_cents=excluded.price_usd_cents,current_period_start=excluded.current_period_start,"
                "current_period_end=excluded.current_period_end,updated_at=excluded.updated_at",
                (payment["user_id"], "premium_monthly", "active", payment["amount_usd_cents"],
                 timestamp(period_start), timestamp(period_end), moment, moment))
            commission = None
            referral = db.execute("SELECT * FROM billing_referrals WHERE referred_user_id=?",
                                  (payment["user_id"],)).fetchone()
            if referral is not None and referral["status"] != "rejected":
                commission_id = secrets.token_hex(16)
                amount = payment["amount_usd_cents"] * COMMISSION_RATE_BPS // 10_000
                # A confirmed referral earns an approved commission at once.
                # A pending referral holds it as pending until an admin review.
                commission_status = ("pending" if referral["status"] == "pending"
                                     else "approved")
                approved_at = moment if commission_status == "approved" else None
                db.execute(
                    "INSERT OR IGNORE INTO billing_commissions("
                    "commission_id,payment_id,referral_id,referrer_user_id,"
                    "referred_user_id,amount_usd_cents,rate_bps,status,earned_at,"
                    "approved_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (commission_id, payment["payment_id"], referral["referral_id"],
                     referral["referrer_user_id"], payment["user_id"], amount,
                     COMMISSION_RATE_BPS, commission_status, moment, approved_at))
                commission = {"commission_id": commission_id, "amount_usd_cents": amount,
                              "referrer_user_id": referral["referrer_user_id"],
                              "status": commission_status}
            db.execute("UPDATE billing_webhook_events SET outcome='verified' WHERE event_id=?",
                       (event_id,))
            db.execute("COMMIT")
        return {"outcome": "verified", "payment_id": payment["payment_id"],
                "user_id": payment["user_id"], "amount_usd_cents": payment["amount_usd_cents"],
                "current_period_end": timestamp(period_end), "commission": commission}

    def mark_payment_failed(self, provider_payment_id: str, *, event_id: str,
                            event_type: str, provider: str = "btcpay",
                            now: datetime | None = None) -> dict:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM billing_webhook_events WHERE event_id=?",
                          (event_id,)).fetchone() is not None:
                db.execute("COMMIT")
                return {"outcome": "duplicate"}
            db.execute("INSERT INTO billing_webhook_events VALUES(?,?,?,?,?)",
                       (event_id, provider, event_type[:64], timestamp(now or utc_now()), "failed"))
            payment = db.execute(
                "SELECT * FROM billing_payments WHERE provider=? AND provider_payment_id=?",
                (provider, provider_payment_id)).fetchone()
            if payment is not None and payment["status"] == "pending":
                db.execute("UPDATE billing_payments SET status='failed' WHERE payment_id=?",
                           (payment["payment_id"],))
            db.execute("COMMIT")
        return {"outcome": "failed" if payment is not None else "unknown_payment"}

    def list_payments(self, *, user_id: str | None = None, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        query = "SELECT * FROM billing_payments"
        params: list = []
        if user_id is not None:
            query += " WHERE user_id=?"
            params.append(user_id)
        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._db() as db:
            rows = db.execute(query, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- commissions
    def balance(self, user_id: str) -> dict:
        with self._db() as db:
            # Approved commissions expose only the part not yet paid out or
            # reversed, so repeated partial withdrawals cannot overdraw.
            earned = db.execute(
                "SELECT COALESCE(SUM(MAX(0,amount_usd_cents-withdrawn_usd_cents-"
                "reversed_usd_cents)),0) FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='approved'", (user_id,)).fetchone()[0]
            pending = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='pending'", (user_id,)).fetchone()[0]
            paid = db.execute(
                "SELECT COALESCE(SUM(withdrawn_usd_cents),0) FROM billing_commissions "
                "WHERE referrer_user_id=?", (user_id,)).fetchone()[0]
            reserved = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_withdrawals "
                "WHERE user_id=? AND status IN ('requested','approved')", (user_id,)).fetchone()[0]
        return {"earned_usd_cents": earned, "pending_usd_cents": pending,
                "paid_usd_cents": paid, "reserved_usd_cents": reserved,
                "available_usd_cents": max(0, earned - reserved)}

    def list_commissions(self, *, referrer_user_id: str | None = None,
                         status: str | None = None,
                         limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        query = "SELECT * FROM billing_commissions"
        clauses: list[str] = []
        params: list = []
        if referrer_user_id:
            clauses.append("referrer_user_id=?")
            params.append(referrer_user_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY earned_at DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(query, tuple(params) + (limit,)).fetchall()
        return [dict(row) for row in rows]

    def commission(self, commission_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM billing_commissions WHERE commission_id=?",
                             (commission_id,)).fetchone()
        return dict(row) if row else None

    def decide_commission(self, commission_id: str, *, approve: bool, admin: str,
                          reason: str | None = None,
                          now: datetime | None = None) -> dict:
        moment = timestamp((now or utc_now()).astimezone(timezone.utc))
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_commissions WHERE commission_id=?",
                             (commission_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("Commission not found.")
            if row["status"] != "pending":
                db.execute("ROLLBACK")
                raise ValueError("Only a pending commission can be approved or rejected.")
            if approve:
                db.execute("UPDATE billing_commissions SET status='approved',approved_at=? "
                           "WHERE commission_id=? AND status='pending'",
                           (moment, commission_id))
            else:
                db.execute("UPDATE billing_commissions SET status='rejected',rejected_at=?,"
                           "reversal_reason=? WHERE commission_id=? AND status='pending'",
                           (moment, reason, commission_id))
            updated = db.execute("SELECT * FROM billing_commissions WHERE commission_id=?",
                                 (commission_id,)).fetchone()
            db.execute("COMMIT")
        return dict(updated)

    def reverse_commission(self, commission_id: str, *, admin: str, reason: str,
                           now: datetime | None = None) -> dict:
        moment = timestamp((now or utc_now()).astimezone(timezone.utc))
        if not reason or not reason.strip():
            raise ValueError("A reversal reason is required.")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_commissions WHERE commission_id=?",
                             (commission_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("Commission not found.")
            if row["status"] != "approved":
                db.execute("ROLLBACK")
                raise ValueError("Only an approved commission can be reversed.")
            db.execute("UPDATE billing_commissions SET status='reversed',reversed_at=?,"
                       "reversal_reason=? WHERE commission_id=? AND status='approved'",
                       (moment, reason.strip(), commission_id))
            updated = db.execute("SELECT * FROM billing_commissions WHERE commission_id=?",
                                 (commission_id,)).fetchone()
            db.execute("COMMIT")
        return dict(updated)

    def refund_payment(self, payment_id: str, *, admin: str, reason: str,
                       amount_usd_cents: int | None = None,
                       now: datetime | None = None) -> dict:
        """Record one full or partial refund and adjust subscription and commission.

        A full refund cancels the subscription at once and reverses the unpaid
        commission. A partial refund shortens the eligible subscription period
        and reverses only the commission that no longer matches the retained
        payment value. Already paid-out commission is never clawed back, and a
        payment can be refunded only once.
        """
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        if not reason or not reason.strip():
            raise ValueError("A refund reason is required.")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            payment = db.execute("SELECT * FROM billing_payments WHERE payment_id=?",
                                 (payment_id,)).fetchone()
            if payment is None:
                db.execute("ROLLBACK")
                raise LookupError("Payment not found.")
            if payment["status"] != "verified":
                db.execute("ROLLBACK")
                raise ValueError("Only a verified payment can be refunded.")
            if payment["refunded_at"]:
                db.execute("ROLLBACK")
                raise ValueError("Payment is already refunded.")
            paid_amount = payment["amount_usd_cents"]
            refund_amount = paid_amount if amount_usd_cents is None else int(amount_usd_cents)
            if refund_amount <= 0 or refund_amount > paid_amount:
                db.execute("ROLLBACK")
                raise ValueError("Refund amount must be between 1 cent and the payment amount.")
            retained = paid_amount - refund_amount
            full_refund = refund_amount == paid_amount
            db.execute("UPDATE billing_payments SET refunded_at=?,refunded_usd_cents=? "
                       "WHERE payment_id=?", (moment, refund_amount, payment_id))
            subscription = db.execute(
                "SELECT * FROM billing_subscriptions WHERE user_id=?",
                (payment["user_id"],)).fetchone()
            if subscription is not None:
                if full_refund:
                    db.execute("UPDATE billing_subscriptions SET status='canceled',"
                               "current_period_end=?,updated_at=? WHERE user_id=?",
                               (moment, moment, payment["user_id"]))
                else:
                    period_end = parse_timestamp(subscription["current_period_end"])
                    fraction = refund_amount / paid_amount
                    reduction = timedelta(days=SUBSCRIPTION_DAYS) * fraction
                    new_end = (period_end - reduction) if period_end is not None else current
                    if new_end <= current:
                        db.execute("UPDATE billing_subscriptions SET status='canceled',"
                                   "current_period_end=?,updated_at=? WHERE user_id=?",
                                   (moment, moment, payment["user_id"]))
                    else:
                        db.execute("UPDATE billing_subscriptions SET current_period_end=?,"
                                   "updated_at=? WHERE user_id=?",
                                   (timestamp(new_end), moment, payment["user_id"]))
            commission = db.execute(
                "SELECT * FROM billing_commissions WHERE payment_id=?",
                (payment_id,)).fetchone()
            if commission is not None:
                eligible = retained * commission["rate_bps"] // 10_000
                required = max(0, commission["amount_usd_cents"] - eligible)
                if commission["status"] == "pending":
                    # A pending commission was never withdrawable. Keep only the
                    # amount that still matches the retained payment value.
                    if eligible <= 0:
                        db.execute("UPDATE billing_commissions SET status='rejected',"
                                   "rejected_at=?,reversal_reason=? WHERE commission_id=? "
                                   "AND status='pending'",
                                   (moment, reason.strip(), commission["commission_id"]))
                    else:
                        db.execute("UPDATE billing_commissions SET amount_usd_cents=? "
                                   "WHERE commission_id=? AND status='pending'",
                                   (eligible, commission["commission_id"]))
                elif commission["status"] in {"approved", "paid"}:
                    available = max(0, commission["amount_usd_cents"]
                                    - commission["withdrawn_usd_cents"]
                                    - commission["reversed_usd_cents"])
                    reverse_now = min(required, available)
                    if required > 0 and reverse_now == 0:
                        db.execute("ROLLBACK")
                        raise ValueError("The commission is already paid out; resolve it manually.")
                    new_reversed = commission["reversed_usd_cents"] + reverse_now
                    remaining = (commission["amount_usd_cents"]
                                 - commission["withdrawn_usd_cents"] - new_reversed)
                    note = reason.strip()
                    if reverse_now < required:
                        note = f"{note} (paid-out commission retained)"
                    db.execute("UPDATE billing_commissions SET reversed_usd_cents=?,"
                               "reversed_at=?,reversal_reason=?,status=? WHERE commission_id=?",
                               (new_reversed, moment, note,
                                "reversed" if remaining <= 0 else "approved",
                                commission["commission_id"]))
            updated = db.execute("SELECT * FROM billing_payments WHERE payment_id=?",
                                 (payment_id,)).fetchone()
            db.execute("COMMIT")
        return dict(updated)

    # ------------------------------------------------------------- withdrawals
    def create_withdrawal(self, user_id: str, *, amount_usd_cents: int, currency: str,
                          address: str, now: datetime | None = None,
                          min_amount_usd_cents: int = 2000) -> dict:
        if amount_usd_cents <= 0:
            raise ValueError("Withdrawal amount must be positive.")
        if amount_usd_cents < min_amount_usd_cents:
            raise ValueError(
                f"Withdrawal amount is below the minimum of {min_amount_usd_cents} cents.")
        current = (now or utc_now()).astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT 1 FROM billing_withdrawals "
                "WHERE user_id=? AND status IN ('requested','approved')", (user_id,)).fetchone()
            if active is not None:
                db.execute("ROLLBACK")
                raise ValueError("An active withdrawal request already exists.")
            earned = db.execute(
                "SELECT COALESCE(SUM(MAX(0,amount_usd_cents-withdrawn_usd_cents-"
                "reversed_usd_cents)),0) FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='approved'", (user_id,)).fetchone()[0]
            reserved = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_withdrawals "
                "WHERE user_id=? AND status IN ('requested','approved')", (user_id,)).fetchone()[0]
            if amount_usd_cents > max(0, earned - reserved):
                db.execute("ROLLBACK")
                raise ValueError("Withdrawal exceeds the available commission balance.")
            withdrawal_id = secrets.token_hex(16)
            db.execute("INSERT INTO billing_withdrawals(withdrawal_id,user_id,"
                       "amount_usd_cents,currency,address,status,requested_at) "
                       "VALUES(?,?,?,?,?,?,?)",
                       (withdrawal_id, user_id, amount_usd_cents, currency, address,
                        "requested", timestamp(current)))
            row = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                             (withdrawal_id,)).fetchone()
            db.execute("COMMIT")
        return dict(row)

    def withdrawal(self, withdrawal_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                             (withdrawal_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _withdrawal_filters(*, user_id: str | None = None,
                            status: str | None = None) -> tuple[str, tuple]:
        clauses: list[str] = []
        params: list[str] = []
        if user_id:
            clauses.append("user_id=?")
            params.append(user_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", tuple(params)

    def list_withdrawals(self, *, user_id: str | None = None, limit: int = 100,
                         status: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        where, params = self._withdrawal_filters(user_id=user_id, status=status)
        query = "SELECT * FROM billing_withdrawals" + where + " ORDER BY requested_at DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(query, params + (limit,)).fetchall()
        return [dict(row) for row in rows]

    def count_withdrawals(self, *, user_id: str | None = None,
                          status: str | None = None) -> int:
        where, params = self._withdrawal_filters(user_id=user_id, status=status)
        with self._db() as db:
            row = db.execute("SELECT COUNT(*) FROM billing_withdrawals" + where, params).fetchone()
        return int(row[0])

    def decide_withdrawal(self, withdrawal_id: str, *, approve: bool, admin: str,
                          note: str | None = None, now: datetime | None = None) -> dict:
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                             (withdrawal_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("Withdrawal not found.")
            if row["status"] != "requested":
                db.execute("ROLLBACK")
                raise ValueError("Only a requested withdrawal can be approved or rejected.")
            db.execute("UPDATE billing_withdrawals SET status=?,decided_at=?,decided_by=?,note=? "
                       "WHERE withdrawal_id=?",
                       ("approved" if approve else "rejected", current, admin, note,
                        withdrawal_id))
            updated = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                                 (withdrawal_id,)).fetchone()
            db.execute("COMMIT")
        return dict(updated)

    def pay_withdrawal(self, withdrawal_id: str, *, admin: str, payout_reference: str,
                       note: str | None = None, now: datetime | None = None) -> dict:
        clean_reference = (payout_reference or "").strip()
        if len(clean_reference) < 3:
            raise ValueError("A payout reference of at least 3 characters is required.")
        clean_note = (note or "").strip() or None
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                             (withdrawal_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("Withdrawal not found.")
            if row["status"] != "approved":
                db.execute("ROLLBACK")
                raise ValueError("Only an approved withdrawal can be recorded as paid.")
            remaining = row["amount_usd_cents"]
            commissions = db.execute(
                "SELECT commission_id,amount_usd_cents,withdrawn_usd_cents,reversed_usd_cents "
                "FROM billing_commissions WHERE referrer_user_id=? AND status='approved' "
                "ORDER BY earned_at, rowid", (row["user_id"],)).fetchall()
            available = sum(max(0, item["amount_usd_cents"] - item["withdrawn_usd_cents"]
                                - item["reversed_usd_cents"]) for item in commissions)
            if available < remaining:
                db.execute("ROLLBACK")
                raise ValueError("The commission ledger no longer covers this withdrawal.")
            for item in commissions:
                if remaining <= 0:
                    break
                item_available = max(0, item["amount_usd_cents"]
                                     - item["withdrawn_usd_cents"]
                                     - item["reversed_usd_cents"])
                if item_available <= 0:
                    continue
                take = min(remaining, item_available)
                new_withdrawn = item["withdrawn_usd_cents"] + take
                settled = (new_withdrawn + item["reversed_usd_cents"]
                           >= item["amount_usd_cents"])
                db.execute(
                    "UPDATE billing_commissions SET withdrawn_usd_cents=?,"
                    "status=?,paid_at=CASE WHEN ? THEN ? ELSE paid_at END,"
                    "withdrawal_id=CASE WHEN ? THEN ? ELSE withdrawal_id END "
                    "WHERE commission_id=?",
                    (new_withdrawn, "paid" if settled else "approved",
                     1 if settled else 0, moment, 1 if settled else 0, withdrawal_id,
                     item["commission_id"]))
                db.execute("INSERT INTO billing_commission_allocations(allocation_id,"
                           "commission_id,withdrawal_id,amount_usd_cents,created_at) "
                           "VALUES(?,?,?,?,?)",
                           (secrets.token_hex(16), item["commission_id"], withdrawal_id,
                            take, moment))
                remaining -= take
            if remaining != 0:
                db.execute("ROLLBACK")
                raise ValueError("The commission ledger no longer covers this withdrawal.")
            db.execute("UPDATE billing_withdrawals SET status='paid',payout_reference=?,"
                       "payout_at=?,payout_by=?,payout_note=? WHERE withdrawal_id=?",
                       (clean_reference, moment, admin, clean_note, withdrawal_id))
            updated = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                                 (withdrawal_id,)).fetchone()
            db.execute("COMMIT")
        return dict(updated)

    def counts(self) -> dict:
        with self._db() as db:
            return {
                "profiles": db.execute("SELECT COUNT(*) FROM billing_profiles").fetchone()[0],
                "referrals": db.execute("SELECT COUNT(*) FROM billing_referrals").fetchone()[0],
                "verified_payments": db.execute(
                    "SELECT COUNT(*) FROM billing_payments WHERE status='verified'").fetchone()[0],
                "open_withdrawals": db.execute(
                    "SELECT COUNT(*) FROM billing_withdrawals "
                    "WHERE status IN ('requested','approved')").fetchone()[0],
            }

    # ------------------------------------------------------------ admin views
    def admin_profiles(self) -> list[dict]:
        """Return non-secret profile fields for the administrator area."""
        with self._db() as db:
            rows = db.execute(
                "SELECT user_id,email,email_verified_at,legacy_verified,account_kind,"
                "trial_started_at,trial_ends_at,referral_code,referred_by_user_id,"
                "risk_status,risk_reason,created_at,updated_at "
                "FROM billing_profiles").fetchall()
        return [dict(row) for row in rows]

    def admin_metrics(self, *, now: datetime | None = None) -> dict:
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        since = timestamp(current - timedelta(days=30))
        with self._db() as db:
            verified_users = db.execute(
                "SELECT COUNT(*) FROM billing_profiles "
                "WHERE email_verified_at IS NOT NULL OR legacy_verified=1").fetchone()[0]
            trial_accounts = db.execute(
                "SELECT COUNT(*) FROM billing_profiles WHERE account_kind='self' "
                "AND trial_ends_at IS NOT NULL AND trial_ends_at>?", (moment,)).fetchone()[0]
            premium_subscribers = db.execute(
                "SELECT COUNT(*) FROM billing_subscriptions WHERE status='active' "
                "AND current_period_end>?", (moment,)).fetchone()[0]
            manual_grants = db.execute(
                "SELECT COUNT(*) FROM billing_manual_grants WHERE revoked_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?)", (moment,)).fetchone()[0]
            pending_withdrawals = db.execute(
                "SELECT COUNT(*) FROM billing_withdrawals "
                "WHERE status IN ('requested','approved')").fetchone()[0]
            withdrawal_requested = db.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(amount_usd_cents),0) AS amount "
                "FROM billing_withdrawals WHERE status='requested'").fetchone()
            withdrawal_approved = db.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(amount_usd_cents),0) AS amount "
                "FROM billing_withdrawals WHERE status='approved'").fetchone()
            withdrawal_paid = db.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(amount_usd_cents),0) AS amount "
                "FROM billing_withdrawals WHERE status='paid'").fetchone()
            commission_pending = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_commissions "
                "WHERE status='pending'").fetchone()[0]
            commission_approved_unpaid = db.execute(
                "SELECT COALESCE(SUM(MAX(0,amount_usd_cents-withdrawn_usd_cents-"
                "reversed_usd_cents)),0) FROM billing_commissions "
                "WHERE status='approved'").fetchone()[0]
            payments = db.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(amount_usd_cents),0) AS amount "
                "FROM billing_payments WHERE status='verified'").fetchone()
            recent = db.execute(
                "SELECT COUNT(*) AS count, COALESCE(SUM(amount_usd_cents),0) AS amount "
                "FROM billing_payments WHERE status='verified' AND verified_at>=?",
                (since,)).fetchone()
            pending_payments = db.execute(
                "SELECT COUNT(*) FROM billing_payments WHERE status='pending'").fetchone()[0]
        return {
            "verified_users": verified_users,
            "trial_accounts": trial_accounts,
            "premium_subscribers": premium_subscribers,
            "manual_premium_grants": manual_grants,
            "pending_withdrawals": pending_withdrawals,
            "withdrawal_requested_count": withdrawal_requested["count"],
            "withdrawal_requested_usd_cents": withdrawal_requested["amount"],
            "withdrawal_approved_count": withdrawal_approved["count"],
            "withdrawal_approved_usd_cents": withdrawal_approved["amount"],
            "withdrawal_paid_count": withdrawal_paid["count"],
            "withdrawal_paid_usd_cents": withdrawal_paid["amount"],
            "referral_commission_pending_usd_cents": commission_pending,
            "referral_commission_approved_unpaid_usd_cents": commission_approved_unpaid,
            "payments_verified_count": payments["count"],
            "payments_verified_usd_cents": payments["amount"],
            "payments_last_30d_count": recent["count"],
            "payments_last_30d_usd_cents": recent["amount"],
            "payments_pending_count": pending_payments,
        }

    def manual_grant(self, user_id: str, *, now: datetime | None = None) -> dict | None:
        current = timestamp(now or utc_now())
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM billing_manual_grants WHERE user_id=? "
                "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)",
                (user_id, current)).fetchone()
        return dict(row) if row else None

    def grant_manual_premium(self, user_id: str, *, admin: str, reason: str,
                             now: datetime | None = None,
                             duration_days: int | None = None) -> dict:
        clean_reason = reason.strip()
        if len(clean_reason) < 3:
            raise ValueError("A grant reason of at least 3 characters is required.")
        current = (now or utc_now()).astimezone(timezone.utc)
        if duration_days is not None and (duration_days < 1 or duration_days > 3650):
            raise ValueError("Grant duration must be between 1 and 3650 days.")
        expires = (timestamp(current + timedelta(days=duration_days))
                   if duration_days is not None else None)
        moment = timestamp(current)
        with self._db() as db:
            profile = db.execute("SELECT 1 FROM billing_profiles WHERE user_id=?",
                                 (user_id,)).fetchone()
            if profile is None:
                raise LookupError("User has no billing profile.")
            db.execute(
                "INSERT INTO billing_manual_grants(user_id,granted_by,granted_at,"
                "expires_at,revoked_at,revoked_by,revoked_reason,reason) "
                "VALUES(?,?,?,?,NULL,NULL,NULL,?) "
                "ON CONFLICT(user_id) DO UPDATE SET granted_by=excluded.granted_by,"
                "granted_at=excluded.granted_at,expires_at=excluded.expires_at,"
                "revoked_at=NULL,revoked_by=NULL,revoked_reason=NULL,reason=excluded.reason",
                (user_id, admin[:64], moment, expires, clean_reason[:500]))
            row = db.execute("SELECT * FROM billing_manual_grants WHERE user_id=?",
                             (user_id,)).fetchone()
        return dict(row)

    def revoke_manual_premium(self, user_id: str, *, admin: str, reason: str,
                              now: datetime | None = None) -> dict:
        clean_reason = reason.strip()
        if len(clean_reason) < 3:
            raise ValueError("A revoke reason of at least 3 characters is required.")
        moment = timestamp(now or utc_now())
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM billing_manual_grants WHERE user_id=? "
                "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)",
                (user_id, moment)).fetchone()
            if row is None:
                raise LookupError("User has no active manual premium grant.")
            db.execute("UPDATE billing_manual_grants SET revoked_at=?,revoked_by=?,"
                       "revoked_reason=? WHERE user_id=?",
                       (moment, admin[:64], clean_reason[:500], user_id))
            updated = db.execute("SELECT * FROM billing_manual_grants WHERE user_id=?",
                                 (user_id,)).fetchone()
        return dict(updated)
