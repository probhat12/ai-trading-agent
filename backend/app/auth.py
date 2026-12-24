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
USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$")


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


@dataclass(frozen=True)
class AuthUser:
    user_id: str
    username: str
    role: str
    active: bool
    created_at: str

    def public(self) -> dict[str, str | bool]:
        return {"user_id": self.user_id, "username": self.username,
                "role": self.role, "active": self.active,
                "created_at": self.created_at}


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
                    updated_at TEXT NOT NULL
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
            """)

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
            db.execute("INSERT INTO auth_users VALUES(?,?,?,?,?,?,?)",
                       (secrets.token_hex(16), normalized, digest, "admin", 1, current, current))
            db.execute("COMMIT")

    @staticmethod
    def _user(row: sqlite3.Row) -> AuthUser:
        return AuthUser(row["user_id"], row["username"], row["role"],
                        bool(row["active"]), row["created_at"])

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
            rows = db.execute("SELECT * FROM auth_users ORDER BY username").fetchall()
        return [self._user(row) for row in rows]

    def create_user(self, username: str, password: str, role: str,
                    *, now: datetime | None = None) -> AuthUser:
        normalized = normalize_username(username)
        validate_password(password)
        if role not in {"admin", "viewer"}:
            raise ValueError("Role must be admin or viewer.")
        digest = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
        current = timestamp(now or utc_now())
        user_id = secrets.token_hex(16)
        with self._db() as db:
            try:
                db.execute("INSERT INTO auth_users VALUES(?,?,?,?,?,?,?)",
                           (user_id, normalized, digest, role, 1, current, current))
            except sqlite3.IntegrityError as exc:
                raise ValueError("A user with that username already exists.") from exc
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
        return self._user(row)

    def update_user(self, user_id: str, *, role: str | None = None,
                    active: bool | None = None, now: datetime | None = None) -> AuthUser | None:
        if role is not None and role not in {"admin", "viewer"}:
            raise ValueError("Role must be admin or viewer.")
        if role is None and active is None:
            raise ValueError("Provide a role or active state.")
        current = timestamp(now or utc_now())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                db.execute("COMMIT")
                return None
            next_role = role or row["role"]
            next_active = int(active if active is not None else row["active"])
            if row["role"] == "admin" and row["active"] and (next_role != "admin" or not next_active):
                count = db.execute("SELECT COUNT(*) FROM auth_users WHERE active=1 AND role='admin'").fetchone()[0]
                if count <= 1:
                    db.execute("ROLLBACK")
                    raise ValueError("The final active administrator cannot be disabled or demoted.")
            db.execute("UPDATE auth_users SET role=?,active=?,updated_at=? WHERE user_id=?",
                       (next_role, next_active, current, user_id))
            if not next_active:
                db.execute("DELETE FROM auth_sessions WHERE user_id=?", (user_id,))
            updated = db.execute("SELECT * FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
            db.execute("COMMIT")
        return self._user(updated)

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
