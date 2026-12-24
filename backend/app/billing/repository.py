"""SQLite persistence for referrals, trials, subscriptions, payments and payouts.

The schema is versioned with ``billing_schema_migrations`` in the same way as
the news and prediction stores. Every write that changes money runs in one
``BEGIN IMMEDIATE`` transaction so a webhook cannot activate a subscription
twice or overdraw a commission balance.
"""
from __future__ import annotations

import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA_VERSION = 1
SUBSCRIPTION_PRICE_USD_CENTS = 1000
SUBSCRIPTION_DAYS = 30
TRIAL_DAYS = 30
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

    def create_profile(self, user_id: str, *, account_kind: str,
                       referrer_code: str | None = None,
                       now: datetime | None = None,
                       trial_days: int = TRIAL_DAYS) -> dict:
        if account_kind not in {"self", "provisioned"}:
            raise ValueError("Account kind must be self or provisioned.")
        current = (now or utc_now()).astimezone(timezone.utc)
        trial_start = timestamp(current) if account_kind == "self" else None
        trial_end = timestamp(current + timedelta(days=trial_days)) if account_kind == "self" else None
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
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
            existing = db.execute("SELECT * FROM billing_profiles WHERE user_id=?",
                                  (user_id,)).fetchone()
            if existing is not None:
                db.execute("COMMIT")
                return self._profile(existing)  # type: ignore[return-value]
            code = None
            for _ in range(8):
                candidate = _referral_code()
                if db.execute("SELECT 1 FROM billing_profiles WHERE referral_code=?",
                              (candidate,)).fetchone() is None:
                    code = candidate
                    break
            if code is None:
                db.execute("ROLLBACK")
                raise RuntimeError("Could not allocate a referral code.")
            db.execute("INSERT INTO billing_profiles VALUES(?,?,?,?,?,?,?,?)",
                       (user_id, code, referrer["user_id"] if referrer else None,
                        account_kind, trial_start, trial_end,
                        timestamp(current), timestamp(current)))
            if referrer is not None:
                db.execute("INSERT INTO billing_referrals VALUES(?,?,?,?,?)",
                           (secrets.token_hex(16), referrer["user_id"], user_id,
                            referrer["referral_code"], timestamp(current)))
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
                "SELECT r.*, COALESCE(SUM(c.amount_usd_cents),0) AS earned_usd_cents "
                "FROM billing_referrals r LEFT JOIN billing_commissions c "
                "ON c.referral_id=r.referral_id AND c.status IN ('earned','paid') "
                "WHERE r.referrer_user_id=? GROUP BY r.referral_id "
                "ORDER BY r.created_at DESC", (referrer_user_id,)).fetchall()
        return [dict(row) for row in rows]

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
            db.execute("INSERT INTO billing_payments VALUES(?,?,?,?,?,?,?,?,?)",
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
            if referral is not None:
                commission_id = secrets.token_hex(16)
                amount = payment["amount_usd_cents"] * COMMISSION_RATE_BPS // 10_000
                db.execute("INSERT OR IGNORE INTO billing_commissions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (commission_id, payment["payment_id"], referral["referral_id"],
                            referral["referrer_user_id"], payment["user_id"], amount,
                            COMMISSION_RATE_BPS, "earned", moment, None, None))
                commission = {"commission_id": commission_id, "amount_usd_cents": amount,
                              "referrer_user_id": referral["referrer_user_id"]}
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

    def list_payments(self, *, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with self._db() as db:
            rows = db.execute("SELECT * FROM billing_payments ORDER BY created_at DESC LIMIT ?",
                              (limit,)).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- commissions
    def balance(self, user_id: str) -> dict:
        with self._db() as db:
            earned = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='earned'", (user_id,)).fetchone()[0]
            paid = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='paid'", (user_id,)).fetchone()[0]
            reserved = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_withdrawals "
                "WHERE user_id=? AND status IN ('requested','approved')", (user_id,)).fetchone()[0]
        return {"earned_usd_cents": earned, "paid_usd_cents": paid,
                "reserved_usd_cents": reserved,
                "available_usd_cents": max(0, earned - reserved)}

    def list_commissions(self, *, referrer_user_id: str | None = None,
                         limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        query = "SELECT * FROM billing_commissions"
        params: tuple = ()
        if referrer_user_id:
            query += " WHERE referrer_user_id=?"
            params = (referrer_user_id,)
        query += " ORDER BY earned_at DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(query, params + (limit,)).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------- withdrawals
    def create_withdrawal(self, user_id: str, *, amount_usd_cents: int, currency: str,
                          address: str, now: datetime | None = None) -> dict:
        if amount_usd_cents <= 0:
            raise ValueError("Withdrawal amount must be positive.")
        current = (now or utc_now()).astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            earned = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='earned'", (user_id,)).fetchone()[0]
            reserved = db.execute(
                "SELECT COALESCE(SUM(amount_usd_cents),0) FROM billing_withdrawals "
                "WHERE user_id=? AND status IN ('requested','approved')", (user_id,)).fetchone()[0]
            if amount_usd_cents > max(0, earned - reserved):
                db.execute("ROLLBACK")
                raise ValueError("Withdrawal exceeds the available commission balance.")
            withdrawal_id = secrets.token_hex(16)
            db.execute("INSERT INTO billing_withdrawals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (withdrawal_id, user_id, amount_usd_cents, currency, address,
                        "requested", timestamp(current), None, None, None, None))
            row = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                             (withdrawal_id,)).fetchone()
            db.execute("COMMIT")
        return dict(row)

    def withdrawal(self, withdrawal_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM billing_withdrawals WHERE withdrawal_id=?",
                             (withdrawal_id,)).fetchone()
        return dict(row) if row else None

    def list_withdrawals(self, *, user_id: str | None = None, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        query = "SELECT * FROM billing_withdrawals"
        params: tuple = ()
        if user_id:
            query += " WHERE user_id=?"
            params = (user_id,)
        query += " ORDER BY requested_at DESC LIMIT ?"
        with self._db() as db:
            rows = db.execute(query, params + (limit,)).fetchall()
        return [dict(row) for row in rows]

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
                "SELECT commission_id,amount_usd_cents FROM billing_commissions "
                "WHERE referrer_user_id=? AND status='earned' ORDER BY earned_at, rowid",
                (row["user_id"],)).fetchall()
            total = sum(item["amount_usd_cents"] for item in commissions)
            if total < remaining:
                db.execute("ROLLBACK")
                raise ValueError("The commission ledger no longer covers this withdrawal.")
            for item in commissions:
                if remaining <= 0:
                    break
                db.execute("UPDATE billing_commissions SET status='paid',paid_at=?,withdrawal_id=? "
                           "WHERE commission_id=?",
                           (moment, withdrawal_id, item["commission_id"]))
                remaining -= item["amount_usd_cents"]
            db.execute("UPDATE billing_withdrawals SET status='paid',decided_at=?,decided_by=?,"
                       "payout_reference=?,note=? WHERE withdrawal_id=?",
                       (moment, admin, payout_reference, note, withdrawal_id))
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
