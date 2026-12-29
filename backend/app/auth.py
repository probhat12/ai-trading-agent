"""Password authentication and opaque, server-side browser sessions."""
from __future__ import annotations

import bcrypt
import hashlib
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

SESSION_HOURS = 8
LOGIN_WINDOW = timedelta(minutes=15)
LOGIN_LOCK = timedelta(minutes=15)
LOGIN_FAILURE_LIMIT = 5
PASSWORD_RESET_TTL_MINUTES = 60
PASSWORD_RESET_COOLDOWN_SECONDS = 60
PASSWORD_RESET_WINDOW_MINUTES = 15
PASSWORD_RESET_MAX_PER_WINDOW = 5
USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$")
ADMIN_ROLES = ("owner", "finance", "support")
ADMIN_PERMISSIONS = {
    "owner": frozenset({"dashboard:read", "users:read", "users:restrict",
                        "premium:manage", "billing:manage", "audit:read",
                        "admins:manage"}),
    "finance": frozenset({"dashboard:read", "users:read", "billing:manage",
                          "audit:read"}),
    "support": frozenset({"dashboard:read", "users:read", "users:restrict",
                          "audit:read"}),
}


def admin_permissions(role: str, admin_role: str | None) -> frozenset[str]:
    """Return permissions for an administrator.

    Legacy administrator rows without an explicit admin_role are treated as
    owners. New administrators are always created with an explicit role.
    """
    if role != "admin":
        return frozenset()
    return ADMIN_PERMISSIONS.get(admin_role or "owner", frozenset())


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def normalize_username(value: str) -> str:
    normalized = value.strip().casefold()
    if not USERNAME_RE.fullmatch(normalized):
        raise ValueError("Username must be 3–64 letters, numbers, dots, underscores, or hyphens.")
    return normalized


def validate_password(value: str) -> str:
    if len(value.encode("utf-8")) < 12:
        raise ValueError("Password must contain at least 12 UTF-8 bytes.")
    if len(value.encode("utf-8")) > 72:
        raise ValueError("Password must not exceed 72 UTF-8 bytes.")
    return value


def _token_hash(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


class FirebaseLinkConflict(ValueError):
    """A Firebase sign-in, email or account link already exists elsewhere."""


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    username: str
    role: str
    active: bool
    created_at: str
    admin_role: str | None = None

    def public(self) -> dict[str, str | bool | None]:
        return {"user_id": self.user_id, "username": self.username,
                "role": self.role, "active": self.active,
                "created_at": self.created_at}

    def admin_public(self) -> dict[str, object]:
        return {**self.public(), "admin_role": self.admin_role,
                "permissions": sorted(admin_permissions(self.role, self.admin_role))}


class AuthenticationRepository:
    """SQLite users, throttling records, and hashed session verifiers."""

    def __init__(self, database_path: str | Path):
        self.path = str(database_path)
        if self.path == ":memory:":
            raise ValueError("Authentication storage must use a persistent SQLite file.")
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._initialize()
        os.chmod(self.path, 0o600)
        self._dummy_hash = bcrypt.hashpw(secrets.token_bytes(32), bcrypt.gensalt(rounds=12))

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

    def _initialize(self):
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS auth_users(
                    user_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash BLOB NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin','viewer')),
                    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    admin_role TEXT CHECK(admin_role IN ('owner','finance','support'))
                );
                CREATE TABLE IF NOT EXISTS auth_sessions(
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES auth_users(user_id),
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS auth_sessions_expiry ON auth_sessions(expires_at);
                CREATE TABLE IF NOT EXISTS auth_login_limits(
                    scope TEXT NOT NULL CHECK(scope IN ('username','address')),
                    subject TEXT NOT NULL,
                    window_started_at TEXT NOT NULL,
                    failures INTEGER NOT NULL,
                    blocked_until TEXT,
                    PRIMARY KEY(scope,subject)
                );
                CREATE INDEX IF NOT EXISTS auth_login_window ON auth_login_limits(window_started_at);
                CREATE TABLE IF NOT EXISTS auth_audit_log(
                    audit_id TEXT PRIMARY KEY,
                    occurred_at TEXT NOT NULL,
                    event TEXT NOT NULL,
                    actor TEXT,
                    target TEXT,
                    address TEXT,
                    detail TEXT
                );
                CREATE INDEX IF NOT EXISTS auth_audit_time ON auth_audit_log(occurred_at DESC);
                CREATE TABLE IF NOT EXISTS auth_password_resets(
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES auth_users(user_id),
                    email TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    consumed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS auth_password_resets_user ON auth_password_resets(user_id,created_at DESC);
                CREATE TABLE IF NOT EXISTS auth_password_reset_limits(
                    scope TEXT NOT NULL CHECK(scope IN ('email','address')),
                    subject TEXT NOT NULL,
                    window_started_at TEXT NOT NULL,
                    requests INTEGER NOT NULL,
                    PRIMARY KEY(scope,subject)
                );
                CREATE TABLE IF NOT EXISTS admin_restrictions(
                    restriction_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES auth_users(user_id),
                    action TEXT NOT NULL CHECK(action IN ('ban','suspend')),
                    reason TEXT NOT NULL,
                    admin_id TEXT NOT NULL,
                    admin_username TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    lifted_at TEXT,
                    lifted_by TEXT,
                    lift_reason TEXT,
                    account_was_active INTEGER NOT NULL DEFAULT 1
                        CHECK(account_was_active IN (0,1))
                );
                CREATE INDEX IF NOT EXISTS admin_restrictions_user
                    ON admin_restrictions(user_id,created_at DESC);
                CREATE TABLE IF NOT EXISTS auth_firebase_links(
                    firebase_uid TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL UNIQUE REFERENCES auth_users(user_id),
                    email_normalized TEXT UNIQUE,
                    created_at TEXT NOT NULL,
                    last_login_at TEXT,
                    link_method TEXT NOT NULL CHECK(link_method IN
                        ('firebase_signup','verified_email_claim','waitlist_import','admin'))
                );
                CREATE INDEX IF NOT EXISTS auth_firebase_links_created
                    ON auth_firebase_links(created_at);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(auth_users)")}
            if "admin_role" not in columns:
                db.execute("ALTER TABLE auth_users ADD COLUMN admin_role TEXT "
                           "CHECK(admin_role IN ('owner','finance','support'))")
            restriction_columns = {row[1] for row in
                                   db.execute("PRAGMA table_info(admin_restrictions)")}
            if "account_was_active" not in restriction_columns:
                # Existing restrictions are assumed to have been applied to an
                # active account, which preserves the earlier unban behavior.
                db.execute("ALTER TABLE admin_restrictions ADD COLUMN account_was_active "
                           "INTEGER NOT NULL DEFAULT 1")
            # Existing administrators keep full control; new administrators are
            # created with an explicit, least-privilege admin role.
            db.execute("UPDATE auth_users SET admin_role='owner' "
                       "WHERE role='admin' AND admin_role IS NULL")

    def ensure_bootstrap_admin(self, username: str | None, password: str | None,
                               *, now: datetime | None = None) -> None:
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            active_admins = db.execute(
                "SELECT COUNT(*) FROM auth_users WHERE active=1 AND role='admin'").fetchone()[0]
            users = db.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0]
            if active_admins:
                db.execute("COMMIT")
                return
            if users:
                db.execute("ROLLBACK")
                raise RuntimeError("Authentication is unavailable: no active administrator exists.")
            if not username or not password:
                db.execute("ROLLBACK")
                raise RuntimeError("Set AUTH_BOOTSTRAP_USERNAME and AUTH_BOOTSTRAP_PASSWORD before first startup.")
            normalized = normalize_username(username)
            validate_password(password)
            digest = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
            db.execute("INSERT INTO auth_users(user_id,username,password_hash,role,active,created_at,updated_at,admin_role) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       (secrets.token_hex(16), normalized, digest, "admin", 1, current, current, "owner"))
            db.execute("COMMIT")

    @staticmethod
    def _user(row: sqlite3.Row) -> AuthUser:
        admin_role = row["admin_role"] if "admin_role" in row.keys() else None
        return AuthUser(row["user_id"], row["username"], row["role"],
                        bool(row["active"]), row["created_at"], admin_role)

    def _expire_suspensions(self, db: sqlite3.Connection, now: datetime) -> None:
        """Lift expired temporary suspensions without overriding an independent disable.

        A suspension only reactivates an account when the account was active when
        the restriction was applied, and no other active restriction remains.
        """
        moment = timestamp(now)
        expired = db.execute(
            "SELECT restriction_id,user_id,account_was_active FROM admin_restrictions "
            "WHERE action='suspend' AND lifted_at IS NULL AND expires_at IS NOT NULL "
            "AND expires_at<=?", (moment,)).fetchall()
        if not expired:
            return
        for row in expired:
            db.execute("UPDATE admin_restrictions SET lifted_at=expires_at,lifted_by='system',"
                       "lift_reason='suspension expired' WHERE restriction_id=?",
                       (row["restriction_id"],))
        reactivate: dict[str, bool] = {}
        for row in expired:
            user_id = row["user_id"]
            reactivate[user_id] = (reactivate.get(user_id, False)
                                   or bool(row["account_was_active"]))
        for user_id, was_active in reactivate.items():
            if not was_active:
                continue
            active_restriction = db.execute(
                "SELECT 1 FROM admin_restrictions WHERE user_id=? AND lifted_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?) LIMIT 1", (user_id, moment)).fetchone()
            if active_restriction is None:
                db.execute("UPDATE auth_users SET active=1,updated_at=? WHERE user_id=?",
                           (moment, user_id))

    @staticmethod
    def _coerce_password_hash(value: object) -> bytes:
        """Normalize a stored bcrypt hash to bytes.

        Hashes are written as bytes, but existing databases may hold the same
        ASCII hash as TEXT. Accept both forms, and trim accidental ASCII
        whitespace (such as a trailing newline from a shell command) without
        changing non-whitespace hash content.
        """
        if isinstance(value, memoryview):
            value = value.tobytes()
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).strip()
        if isinstance(value, str):
            return value.strip().encode("utf-8")
        return b""

    def _limit_rows(self, db: sqlite3.Connection, username: str, address: str,
                    current: datetime) -> list[sqlite3.Row]:
        return [db.execute("SELECT * FROM auth_login_limits WHERE scope=? AND subject=?",
                           (scope, subject)).fetchone()
                for scope, subject in (("username", username), ("address", address))]

    def login_retry_after(self, username: str, address: str,
                          *, now: datetime | None = None) -> int | None:
        current = now or utc_now()
        with self._db() as db:
            rows = self._limit_rows(db, username[:64], address[:128], current)
        blocked = [parse_timestamp(row["blocked_until"]) for row in rows
                   if row and row["blocked_until"]]
        live = [expiry for expiry in blocked if expiry > current]
        return max(1, int(max((expiry-current).total_seconds() for expiry in live))) if live else None

    def _reserve_login(self, username: str, address: str, *, now: datetime) -> int | None:
        current = now.astimezone(timezone.utc)
        scopes = (("username", username[:64]), ("address", address[:128]))
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cutoff = timestamp(current - 2 * LOGIN_WINDOW)
            db.execute("DELETE FROM auth_login_limits WHERE window_started_at<?", (cutoff,))
            count = db.execute("SELECT COUNT(*) FROM auth_login_limits").fetchone()[0]
            if count > 50_000:
                db.execute("DELETE FROM auth_login_limits WHERE rowid IN (SELECT rowid FROM auth_login_limits ORDER BY window_started_at LIMIT ?)",
                           (count - 40_000,))
            rows = self._limit_rows(db, username, address, current)
            blocked = [parse_timestamp(row["blocked_until"]) for row in rows
                       if row and row["blocked_until"]]
            live = [expiry for expiry in blocked if expiry > current]
            if live:
                db.execute("COMMIT")
                return max(1, int(max((expiry-current).total_seconds() for expiry in live)))
            for (scope, subject), row in zip(scopes, rows):
                if row is None or current - parse_timestamp(row["window_started_at"]) >= LOGIN_WINDOW:
                    started, failures = current, 1
                else:
                    started, failures = parse_timestamp(row["window_started_at"]), row["failures"] + 1
                blocked_until = timestamp(current + LOGIN_LOCK) if failures >= LOGIN_FAILURE_LIMIT else None
                db.execute("INSERT INTO auth_login_limits VALUES(?,?,?,?,?) ON CONFLICT(scope,subject) DO UPDATE SET window_started_at=excluded.window_started_at,failures=excluded.failures,blocked_until=excluded.blocked_until",
                           (scope, subject, timestamp(started), failures, blocked_until))
            db.execute("COMMIT")
        return None

    def _clear_login_limits(self, username: str, address: str) -> None:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.executemany("DELETE FROM auth_login_limits WHERE scope=? AND subject=?",
                           (("username", username[:64]), ("address", address[:128])))
            db.execute("COMMIT")

    def authenticate(self, username: str, password: str, address: str,
                     *, now: datetime | None = None) -> AuthUser | None:
        current = now or utc_now()
        try:
            normalized = username.strip().casefold()[:64]
            encoded = password.encode("utf-8")
            if len(encoded) > 72:
                encoded = b"invalid-password-too-long"
        except (AttributeError, UnicodeError):
            normalized, encoded = "", b"invalid-password"
        retry_after = self._reserve_login(normalized, address, now=current)
        if retry_after is not None:
            return None
        with self._db() as db:
            self._expire_suspensions(db, current)
            row = db.execute("SELECT * FROM auth_users WHERE username=? COLLATE NOCASE",
                             (normalized,)).fetchone()
        stored = self._coerce_password_hash(row["password_hash"]) if row else self._dummy_hash
        try:
            valid = bcrypt.checkpw(encoded, stored)
        except (ValueError, TypeError):
            valid = False
        if row is None or not row["active"] or not valid:
            return None
        self._clear_login_limits(normalized, address)
        return self._user(row)

    def create_session(self, user_id: str, *, now: datetime | None = None) -> tuple[str, str, datetime]:
        current = (now or utc_now()).astimezone(timezone.utc)
        token = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(32)
        expires = current + timedelta(hours=SESSION_HOURS)
        with self._db() as db:
            db.execute("INSERT INTO auth_sessions VALUES(?,?,?, ?,?)",
                       (_token_hash(token), user_id, csrf, timestamp(current), timestamp(expires)))
        return token, csrf, expires

    def session_user(self, token: str | None, *, now: datetime | None = None) -> tuple[AuthUser, str] | None:
        if not token or len(token) > 128:
            return None
        current = now or utc_now()
        with self._db() as db:
            self._expire_suspensions(db, current)
            row = db.execute("SELECT u.*,s.csrf_token,s.expires_at,s.token_hash FROM auth_sessions s JOIN auth_users u USING(user_id) WHERE s.token_hash=?",
                             (_token_hash(token),)).fetchone()
            if row is None:
                return None
            if parse_timestamp(row["expires_at"]) <= current or not row["active"]:
                db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (row["token_hash"],))
                return None
            return self._user(row), row["csrf_token"]

    def revoke_session(self, token: str | None) -> None:
        if not token or len(token) > 128:
            return
        with self._db() as db:
            db.execute("DELETE FROM auth_sessions WHERE token_hash=?", (_token_hash(token),))

    def record_audit(self, event: str, *, actor: str | None = None,
                     target: str | None = None, address: str | None = None,
                     detail: str | None = None, now: datetime | None = None) -> None:
        """Append an authentication/administration event.

        The log never stores passwords, password hashes, session tokens, or
        CSRF values. Callers pass only identifiers and short outcome details.
        """
        moment = now or utc_now()
        current = timestamp(moment)
        with self._db() as db:
            db.execute("INSERT INTO auth_audit_log VALUES(?,?,?,?,?,?,?)",
                       (secrets.token_hex(16), current, event[:64],
                        (actor or None) and actor[:64], (target or None) and target[:64],
                        (address or None) and address[:128], (detail or None) and detail[:500]))
            # Keep the security log bounded: 180 days, hard cap 20k rows.
            db.execute("DELETE FROM auth_audit_log WHERE occurred_at<?",
                       (timestamp(moment - timedelta(days=180)),))
            count = db.execute("SELECT COUNT(*) FROM auth_audit_log").fetchone()[0]
            if count > 20_000:
                db.execute("DELETE FROM auth_audit_log WHERE audit_id IN "
                           "(SELECT audit_id FROM auth_audit_log ORDER BY occurred_at LIMIT ?)",
                           (count - 18_000,))

    def list_audit(self, *, limit: int = 100) -> list[dict[str, str | None]]:
        limit = max(1, min(int(limit), 500))
        with self._db() as db:
            rows = db.execute(
                "SELECT audit_id,occurred_at,event,actor,target,address,detail "
                "FROM auth_audit_log ORDER BY occurred_at DESC, rowid DESC LIMIT ?",
                (limit,)).fetchall()
        return [dict(row) for row in rows]

    def list_users(self) -> list[AuthUser]:
        with self._db() as db:
            self._expire_suspensions(db, utc_now())
            rows = db.execute("SELECT * FROM auth_users ORDER BY username").fetchall()
        return [self._user(row) for row in rows]

    def get_user(self, user_id: str) -> AuthUser | None:
        with self._db() as db:
            self._expire_suspensions(db, utc_now())
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
        return self._user(row) if row else None

    # ---------------------------------------------------- Firebase identity links
    def firebase_link_by_uid(self, firebase_uid: str) -> dict | None:
        if not firebase_uid or len(firebase_uid) > 128:
            return None
        with self._db() as db:
            row = db.execute("SELECT * FROM auth_firebase_links WHERE firebase_uid=?",
                             (firebase_uid,)).fetchone()
        return dict(row) if row else None

    def firebase_link_by_email(self, email_normalized: str) -> dict | None:
        clean = (email_normalized or "").strip().casefold()
        if not clean:
            return None
        with self._db() as db:
            row = db.execute("SELECT * FROM auth_firebase_links WHERE email_normalized=?",
                             (clean,)).fetchone()
        return dict(row) if row else None

    def firebase_link_by_user(self, user_id: str) -> dict | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM auth_firebase_links WHERE user_id=?",
                             (user_id,)).fetchone()
        return dict(row) if row else None

    def list_firebase_links(self) -> list[dict]:
        with self._db() as db:
            rows = db.execute(
                "SELECT l.firebase_uid,l.user_id,l.email_normalized,l.created_at,"
                "l.last_login_at,l.link_method,u.username,u.role "
                "FROM auth_firebase_links l JOIN auth_users u USING(user_id) "
                "ORDER BY l.created_at DESC").fetchall()
        return [dict(row) for row in rows]

    def touch_firebase_link(self, firebase_uid: str, *, now: datetime | None = None) -> None:
        with self._db() as db:
            db.execute("UPDATE auth_firebase_links SET last_login_at=? WHERE firebase_uid=?",
                       (timestamp(now or utc_now()), firebase_uid))

    def create_firebase_user(self, email: str, *, now: datetime | None = None) -> AuthUser:
        """Create a viewer row for a verified Firebase email with an unusable password.

        The stored password is a bcrypt hash of random bytes that are never
        kept, so the legacy username/password path cannot sign in to this row.
        """
        clean = (email or "").strip().casefold()
        if "@" not in clean:
            raise ValueError("A verified email address is required.")
        local = re.sub(r"[^a-z0-9._-]+", "-", clean.split("@", 1)[0]).strip("._-") or "user"
        if len(local) < 3:
            local = f"user-{local}"
        base = local[:56]
        digest = bcrypt.hashpw(secrets.token_bytes(32), bcrypt.gensalt(rounds=12))
        current = timestamp(now or utc_now())
        for attempt in range(1, 1000):
            candidate = base if attempt == 1 else f"{base}-{attempt}"
            user_id = secrets.token_hex(16)
            with self._db() as db:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        "INSERT INTO auth_users(user_id,username,password_hash,role,active,"
                        "created_at,updated_at,admin_role) VALUES(?,?,?,?,?,?,?,?)",
                        (user_id, candidate, digest, "viewer", 1, current, current, None))
                    row = db.execute("SELECT * FROM auth_users WHERE user_id=?",
                                     (user_id,)).fetchone()
                    db.execute("COMMIT")
                    return self._user(row)
                except sqlite3.IntegrityError:
                    db.execute("ROLLBACK")
                    continue
        raise RuntimeError("Could not allocate a unique username for the Firebase account.")

    def link_firebase_account(self, firebase_uid: str, user_id: str,
                              email_normalized: str | None, *, method: str,
                              now: datetime | None = None) -> dict:
        """Create one link row. Refuses any duplicate UID, email or account link."""
        if method not in {"firebase_signup", "verified_email_claim", "waitlist_import", "admin"}:
            raise ValueError("Unsupported Firebase link method.")
        if not firebase_uid or len(firebase_uid) > 128:
            raise ValueError("Firebase UID is not valid.")
        clean_email = (email_normalized or "").strip().casefold() or None
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                user = db.execute("SELECT user_id FROM auth_users WHERE user_id=?",
                                  (user_id,)).fetchone()
                if user is None:
                    db.execute("ROLLBACK")
                    raise ValueError("User does not exist.")
                by_uid = db.execute("SELECT * FROM auth_firebase_links WHERE firebase_uid=?",
                                    (firebase_uid,)).fetchone()
                if by_uid is not None:
                    if by_uid["user_id"] == user_id:
                        db.execute("COMMIT")
                        return dict(by_uid)
                    db.execute("ROLLBACK")
                    raise FirebaseLinkConflict("That Firebase sign-in is already linked to another account.")
                by_user = db.execute("SELECT 1 FROM auth_firebase_links WHERE user_id=?",
                                     (user_id,)).fetchone()
                if by_user is not None:
                    db.execute("ROLLBACK")
                    raise FirebaseLinkConflict("This account is already linked to a different Firebase sign-in.")
                if clean_email is not None and db.execute(
                        "SELECT 1 FROM auth_firebase_links WHERE email_normalized=?",
                        (clean_email,)).fetchone() is not None:
                    db.execute("ROLLBACK")
                    raise FirebaseLinkConflict("That email is already linked to another account.")
                db.execute(
                    "INSERT INTO auth_firebase_links(firebase_uid,user_id,email_normalized,"
                    "created_at,last_login_at,link_method) VALUES(?,?,?,?,?,?)",
                    (firebase_uid, user_id, clean_email, current, None, method))
                row = db.execute("SELECT * FROM auth_firebase_links WHERE firebase_uid=?",
                                 (firebase_uid,)).fetchone()
                db.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                db.execute("ROLLBACK")
                raise FirebaseLinkConflict("That Firebase sign-in or email is already linked.") from exc
        return dict(row)

    def delete_new_firebase_user(self, user_id: str) -> None:
        """Roll back a viewer account created by a failed Firebase sign-up."""
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute("SELECT role FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            link = db.execute("SELECT 1 FROM auth_firebase_links WHERE user_id=?", (user_id,)).fetchone()
            if user is not None and user["role"] == "viewer" and link is not None:
                db.execute("DELETE FROM auth_firebase_links WHERE user_id=?", (user_id,))
                db.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
                db.execute("DELETE FROM auth_users WHERE user_id=?", (user_id,))
            db.execute("COMMIT")

    def reserve_rate_limit(self, scope: str, subject: str, *, limit: int,
                           window: timedelta, lock: timedelta,
                           now: datetime | None = None) -> int | None:
        """Count one attempt for a dedicated subject; return retry seconds when locked."""
        if scope not in {"username", "address"}:
            raise ValueError("Unsupported rate-limit scope.")
        if limit < 1 or window <= timedelta(0) or lock <= timedelta(0):
            raise ValueError("Invalid rate limit configuration.")
        current = (now or utc_now()).astimezone(timezone.utc)
        subject = subject[:128]
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cutoff = timestamp(current - 2 * window)
            db.execute("DELETE FROM auth_login_limits WHERE window_started_at<?", (cutoff,))
            count = db.execute("SELECT COUNT(*) FROM auth_login_limits").fetchone()[0]
            if count > 50_000:
                db.execute("DELETE FROM auth_login_limits WHERE rowid IN "
                           "(SELECT rowid FROM auth_login_limits ORDER BY window_started_at LIMIT ?)",
                           (count - 40_000,))
            row = db.execute("SELECT * FROM auth_login_limits WHERE scope=? AND subject=?",
                             (scope, subject)).fetchone()
            if row is not None and row["blocked_until"]:
                blocked_until = parse_timestamp(row["blocked_until"])
                if blocked_until > current:
                    db.execute("COMMIT")
                    return max(1, int((blocked_until - current).total_seconds()))
            if row is None or current - parse_timestamp(row["window_started_at"]) >= window:
                started, attempts = current, 1
            else:
                started, attempts = parse_timestamp(row["window_started_at"]), row["failures"] + 1
            blocked_value = timestamp(current + lock) if attempts > limit else None
            db.execute(
                "INSERT INTO auth_login_limits VALUES(?,?,?,?,?) "
                "ON CONFLICT(scope,subject) DO UPDATE SET "
                "window_started_at=excluded.window_started_at,failures=excluded.failures,"
                "blocked_until=excluded.blocked_until",
                (scope, subject, timestamp(started), attempts, blocked_value))
            db.execute("COMMIT")
        if attempts > limit:
            return max(1, int(lock.total_seconds()))
        return None

    def create_user(self, username: str, password: str, role: str,
                    *, admin_role: str | None = None,
                    now: datetime | None = None) -> AuthUser:
        normalized = normalize_username(username)
        validate_password(password)
        if role not in {"admin", "viewer"}:
            raise ValueError("Role must be admin or viewer.")
        if role == "admin":
            admin_role = admin_role or "support"
            if admin_role not in ADMIN_ROLES:
                raise ValueError("Admin role must be owner, finance, or support.")
        else:
            admin_role = None
        digest = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        current = timestamp(now or utc_now())
        user_id = secrets.token_hex(16)
        with self._db() as db:
            try:
                db.execute("INSERT INTO auth_users(user_id,username,password_hash,role,active,created_at,updated_at,admin_role) "
                           "VALUES(?,?,?,?,?,?,?,?)",
                           (user_id, normalized, digest, role, 1, current, current, admin_role))
            except sqlite3.IntegrityError as exc:
                raise ValueError("A user with that username already exists.") from exc
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
        return self._user(row)

    def update_user(self, user_id: str, *, role: str | None = None,
                    active: bool | None = None, admin_role: str | None = None,
                    now: datetime | None = None) -> AuthUser | None:
        if role is not None and role not in {"admin", "viewer"}:
            raise ValueError("Role must be admin or viewer.")
        if admin_role is not None and admin_role not in ADMIN_ROLES:
            raise ValueError("Admin role must be owner, finance, or support.")
        if role is None and active is None and admin_role is None:
            raise ValueError("Provide a role, admin role, or active state.")
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_suspensions(db, now or utc_now())
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                db.execute("COMMIT")
                return None
            next_role = role or row["role"]
            next_active = int(active if active is not None else row["active"])
            if next_role == "viewer":
                next_admin_role = None
            elif role == "admin" and row["role"] != "admin":
                next_admin_role = admin_role or "support"
            else:
                next_admin_role = admin_role or row["admin_role"] or "owner"
            active_restriction = db.execute(
                "SELECT 1 FROM admin_restrictions WHERE user_id=? AND lifted_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?) LIMIT 1",
                (user_id, current)).fetchone()
            if active is True and active_restriction is not None:
                db.execute("ROLLBACK")
                raise ValueError("Cannot reactivate an account with an active restriction.")
            if row["role"] == "admin" and row["active"] and (next_role != "admin" or not next_active):
                count = db.execute("SELECT COUNT(*) FROM auth_users WHERE active=1 AND role='admin'").fetchone()[0]
                if count <= 1:
                    db.execute("ROLLBACK")
                    raise ValueError("The final active administrator cannot be disabled or demoted.")
            if (row["role"] == "admin" and row["active"]
                    and (row["admin_role"] or "owner") == "owner"
                    and (next_role != "admin" or not next_active or next_admin_role != "owner")):
                owners = db.execute("SELECT COUNT(*) FROM auth_users WHERE active=1 AND role='admin' "
                                    "AND (admin_role='owner' OR admin_role IS NULL)").fetchone()[0]
                if owners <= 1:
                    db.execute("ROLLBACK")
                    raise ValueError("The final active owner cannot be disabled, demoted, or reassigned.")
            db.execute("UPDATE auth_users SET role=?,admin_role=?,active=?,updated_at=? WHERE user_id=?",
                       (next_role, next_admin_role, next_active, current, user_id))
            if active is False:
                # An explicit disable is an independent restriction. Lifting a
                # ban or suspension later must not reactivate this account.
                db.execute("UPDATE admin_restrictions SET account_was_active=0 "
                           "WHERE user_id=? AND lifted_at IS NULL", (user_id,))
            if not next_active:
                db.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
            updated = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            db.execute("COMMIT")
        return self._user(updated)

    def active_user(self, user_id: str) -> AuthUser | None:
        with self._db() as db:
            self._expire_suspensions(db, utc_now())
            row = db.execute("SELECT * FROM auth_users WHERE user_id=? AND active=1",
                             (user_id,)).fetchone()
        return self._user(row) if row else None

    @staticmethod
    def _restriction(row: sqlite3.Row) -> dict:
        return dict(row)

    def list_restrictions(self, user_id: str) -> list[dict]:
        with self._db() as db:
            self._expire_suspensions(db, utc_now())
            rows = db.execute(
                "SELECT * FROM admin_restrictions WHERE user_id=? "
                "ORDER BY created_at DESC, rowid DESC", (user_id,)).fetchall()
        return [self._restriction(row) for row in rows]

    def active_restrictions_map(self, *, now: datetime | None = None) -> dict[str, dict]:
        current = timestamp(now or utc_now())
        with self._db() as db:
            self._expire_suspensions(db, now or utc_now())
            rows = db.execute(
                "SELECT * FROM admin_restrictions WHERE lifted_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?) "
                "ORDER BY created_at ASC, rowid ASC", (current,)).fetchall()
        active: dict[str, dict] = {}
        for row in rows:
            active[row["user_id"]] = self._restriction(row)
        return active

    def admin_metrics(self, *, now: datetime | None = None) -> dict:
        current = (now or utc_now()).astimezone(timezone.utc)
        since = timestamp(current - timedelta(days=30))
        with self._db() as db:
            self._expire_suspensions(db, current)
            total = db.execute("SELECT COUNT(*) FROM auth_users").fetchone()[0]
            active = db.execute("SELECT COUNT(*) FROM auth_users WHERE active=1").fetchone()[0]
            recent = db.execute("SELECT COUNT(*) FROM auth_users WHERE created_at>=?",
                                (since,)).fetchone()[0]
            admins = db.execute(
                "SELECT COUNT(*) FROM auth_users WHERE role='admin'").fetchone()[0]
        return {"total_users": total, "active_users": active,
                "new_registrations_30d": recent, "administrator_accounts": admins}

    def active_restriction(self, user_id: str, *, now: datetime | None = None) -> dict | None:
        current = timestamp(now or utc_now())
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM admin_restrictions WHERE user_id=? AND lifted_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?) "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (user_id, current)).fetchone()
        return self._restriction(row) if row else None

    def restrict_user(self, user_id: str, *, action: str, reason: str,
                      admin: AuthUser, expires_at: datetime | None = None,
                      now: datetime | None = None) -> dict:
        """Ban or temporarily suspend a non-administrator account.

        The restriction row records the administrator ID, action, reason and
        timestamp. Sessions are revoked immediately by deactivating the account.
        """
        if action not in {"ban", "suspend"}:
            raise ValueError("Restriction action must be ban or suspend.")
        clean_reason = reason.strip()
        if len(clean_reason) < 3:
            raise ValueError("A restriction reason of at least 3 characters is required.")
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        expiry = timestamp(expires_at) if expires_at is not None else None
        if action == "suspend" and expires_at is None:
            raise ValueError("A temporary suspension requires an end time.")
        if action == "ban" and expires_at is not None:
            raise ValueError("A ban cannot have an end time.")
        if expires_at is not None and expires_at <= current:
            raise ValueError("The suspension end time must be in the future.")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._expire_suspensions(db, current)
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("User not found.")
            if row["user_id"] == admin.user_id:
                db.execute("ROLLBACK")
                raise ValueError("Administrators cannot restrict their own account.")
            if row["role"] == "admin":
                db.execute("ROLLBACK")
                raise ValueError("Administrator accounts are managed from the administrators page.")
            # Overlapping restrictions stay active independently. A ban is not
            # replaced or lifted by a later suspension (or the reverse).
            restriction_id = secrets.token_hex(16)
            db.execute(
                "INSERT INTO admin_restrictions(restriction_id,user_id,action,reason,"
                "admin_id,admin_username,created_at,expires_at,account_was_active) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (restriction_id, user_id, action, clean_reason[:500], admin.user_id,
                 admin.username[:64], moment, expiry, int(row["active"])))
            db.execute("UPDATE auth_users SET active=0,updated_at=? WHERE user_id=?",
                       (moment, user_id))
            db.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
            saved = db.execute("SELECT * FROM admin_restrictions WHERE restriction_id=?",
                               (restriction_id,)).fetchone()
            db.execute("COMMIT")
        return self._restriction(saved)

    def lift_user_restriction(self, user_id: str, *, admin: AuthUser, reason: str,
                              now: datetime | None = None) -> dict:
        """Unban or release a suspended account without overriding an independent disable."""
        clean_reason = reason.strip()
        if len(clean_reason) < 3:
            raise ValueError("An unban reason of at least 3 characters is required.")
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                db.execute("ROLLBACK")
                raise LookupError("User not found.")
            active = db.execute(
                "SELECT restriction_id,account_was_active FROM admin_restrictions "
                "WHERE user_id=? AND lifted_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?) "
                "ORDER BY created_at DESC, rowid DESC", (user_id, moment)).fetchall()
            if not active:
                db.execute("ROLLBACK")
                raise ValueError("This account has no active restriction.")
            db.execute("UPDATE admin_restrictions SET lifted_at=?,lifted_by=?,lift_reason=? "
                       "WHERE user_id=? AND lifted_at IS NULL",
                       (moment, admin.username[:64], clean_reason[:500], user_id))
            remaining = db.execute(
                "SELECT 1 FROM admin_restrictions WHERE user_id=? AND lifted_at IS NULL "
                "AND (expires_at IS NULL OR expires_at>?) LIMIT 1", (user_id, moment)).fetchone()
            if remaining is None and any(item["account_was_active"] for item in active):
                db.execute("UPDATE auth_users SET active=1,updated_at=? WHERE user_id=?",
                           (moment, user_id))
            lifted = db.execute("SELECT * FROM admin_restrictions WHERE user_id=? "
                                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                                (user_id,)).fetchone()
            db.execute("COMMIT")
        return self._restriction(lifted)

    def audit_for_user(self, user_id: str, username: str, *, limit: int = 50) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        with self._db() as db:
            rows = db.execute(
                "SELECT audit_id,occurred_at,event,actor,target,address,detail "
                "FROM auth_audit_log WHERE target=? OR actor=? "
                "ORDER BY occurred_at DESC, rowid DESC LIMIT ?",
                (user_id, username, limit)).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _password_reset_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def reserve_password_reset_attempt(self, scope: str, subject: str, *,
                                       now: datetime | None = None,
                                       limit: int = PASSWORD_RESET_MAX_PER_WINDOW,
                                       window_minutes: int = PASSWORD_RESET_WINDOW_MINUTES) -> int | None:
        """Count a reset request for an email or address without storing it in clear."""
        if scope not in {"email", "address"}:
            raise ValueError("Password reset scope must be email or address.")
        current = (now or utc_now()).astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cutoff = timestamp(current - timedelta(minutes=2 * window_minutes))
            db.execute("DELETE FROM auth_password_reset_limits WHERE window_started_at<?",
                       (cutoff,))
            row = db.execute("SELECT * FROM auth_password_reset_limits WHERE scope=? AND subject=?",
                             (scope, subject)).fetchone()
            if row is None or current - parse_timestamp(row["window_started_at"]) >= timedelta(minutes=window_minutes):
                started, requests = current, 1
            else:
                started, requests = parse_timestamp(row["window_started_at"]), row["requests"] + 1
            retry_after = None
            if requests > limit:
                retry_after = max(1, int(window_minutes * 60 - (current - started).total_seconds()))
            db.execute("INSERT INTO auth_password_reset_limits VALUES(?,?,?,?) "
                       "ON CONFLICT(scope,subject) DO UPDATE SET window_started_at=excluded.window_started_at,requests=excluded.requests",
                       (scope, subject, timestamp(started), requests))
            db.execute("COMMIT")
        return retry_after

    def create_password_reset(self, user_id: str, email: str, *,
                              now: datetime | None = None,
                              ttl_minutes: int = PASSWORD_RESET_TTL_MINUTES,
                              enforce_cooldown: bool = True) -> dict:
        """Issue a single-use reset token. Only its SHA-256 hash is stored."""
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        clean_email = email.strip().casefold()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            user = db.execute("SELECT user_id FROM auth_users WHERE user_id=? AND active=1",
                              (user_id,)).fetchone()
            if user is None:
                db.execute("ROLLBACK")
                raise LookupError("Account is not active.")
            latest = db.execute(
                "SELECT created_at FROM auth_password_resets WHERE user_id=? "
                "ORDER BY created_at DESC LIMIT 1", (user_id,)).fetchone()
            if enforce_cooldown and latest is not None:
                last = parse_timestamp(latest["created_at"])
                if last is not None and (current - last).total_seconds() < PASSWORD_RESET_COOLDOWN_SECONDS:
                    db.execute("ROLLBACK")
                    raise ValueError("Wait before requesting another password reset email.")
            # A new link invalidates every earlier unused link for this account.
            db.execute("UPDATE auth_password_resets SET consumed_at=? "
                       "WHERE user_id=? AND consumed_at IS NULL", (moment, user_id))
            token = secrets.token_urlsafe(32)
            expires_at = timestamp(current + timedelta(minutes=ttl_minutes))
            db.execute("INSERT INTO auth_password_resets(token_hash,user_id,email,created_at,expires_at,consumed_at) "
                       "VALUES(?,?,?,?,?,NULL)",
                       (self._password_reset_hash(token), user_id, clean_email, moment, expires_at))
            db.execute("COMMIT")
        return {"token": token, "expires_at": expires_at}

    def reset_password_with_token(self, token: str, new_password: str, *,
                                  now: datetime | None = None) -> str:
        """Consume one reset token, update the bcrypt hash and revoke all sessions."""
        validate_password(new_password)
        if not token or len(token) > 512:
            raise ValueError("Password reset link is not valid or has expired.")
        current = (now or utc_now()).astimezone(timezone.utc)
        moment = timestamp(current)
        token_hash = self._password_reset_hash(token.strip())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM auth_password_resets WHERE token_hash=?",
                             (token_hash,)).fetchone()
            if row is None or row["consumed_at"] is not None:
                db.execute("ROLLBACK")
                raise ValueError("Password reset link is not valid or has expired.")
            expires_at = parse_timestamp(row["expires_at"])
            if expires_at is None or expires_at <= current:
                db.execute("ROLLBACK")
                raise ValueError("Password reset link is not valid or has expired.")
            user = db.execute("SELECT user_id FROM auth_users WHERE user_id=? AND active=1",
                              (row["user_id"],)).fetchone()
            if user is None:
                db.execute("ROLLBACK")
                raise ValueError("Password reset link is not valid or has expired.")
            digest = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt(rounds=12))
            db.execute("UPDATE auth_users SET password_hash=?,updated_at=? WHERE user_id=?",
                       (digest, moment, row["user_id"]))
            db.execute("UPDATE auth_password_resets SET consumed_at=? "
                       "WHERE user_id=? AND consumed_at IS NULL", (moment, row["user_id"]))
            db.execute("DELETE FROM auth_sessions WHERE user_id=?", (row["user_id"],))
            db.execute("COMMIT")
        return row["user_id"]

    def change_password(self, user_id: str, current_password: str, new_password: str,
                        *, now: datetime | None = None) -> tuple[str, str, datetime] | None:
        validate_password(new_password)
        with self._db() as db:
            row = db.execute("SELECT password_hash FROM auth_users WHERE user_id=? AND active=1", (user_id,)).fetchone()
        if row is None:
            return None
        old_hash = self._coerce_password_hash(row["password_hash"])
        try:
            matches = bcrypt.checkpw(current_password.encode("utf-8"), old_hash)
        except (ValueError, TypeError, UnicodeError):
            matches = False
        if not matches:
            return None
        digest = bcrypt.hashpw(new_password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        current = (now or utc_now()).astimezone(timezone.utc)
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        expires = current + timedelta(hours=SESSION_HOURS)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("SELECT password_hash FROM auth_users WHERE user_id=? AND active=1", (user_id,)).fetchone()
            if latest is None or not secrets.compare_digest(
                    self._coerce_password_hash(latest["password_hash"]), old_hash):
                db.execute("ROLLBACK")
                return None
            db.execute("UPDATE auth_users SET password_hash=?,updated_at=? WHERE user_id=?",
                       (digest, timestamp(current), user_id))
            db.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
            db.execute("INSERT INTO auth_sessions VALUES(?,?,?,?,?)",
                       (_token_hash(token), user_id, csrf, timestamp(current), timestamp(expires)))
            db.execute("COMMIT")
        return token, csrf, expires
