"""Centralized outbound request budget for a metered market-data provider.

Twelve Data charges one credit per time-series request and enforces both a
per-minute and a per-day allowance. The adapters themselves do not know how
often they are called, so every live caller (the signal scheduler and the
lifecycle evaluator) reserves from this shared SQLite counter before it issues
a request. Reservations are atomic so that concurrent callers and multiple
processes sharing one database can never overspend the allowance.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from app.data.errors import ProviderError

UTC = timezone.utc
DEFAULT_DAILY_LIMIT = 700
DEFAULT_MINUTE_LIMIT = 8


class BudgetExhausted(ProviderError):
    """The provider allowance is used up; the caller must not issue a request."""

    def __init__(self, provider: str, window: str, retry_at: datetime):
        super().__init__(f"{provider} {window} request budget is exhausted")
        self.provider = provider
        self.window = window
        self.retry_at = retry_at.astimezone(UTC)
        self.retry_after = max(0.0, (self.retry_at - datetime.now(UTC)).total_seconds())


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if value < 0:
        raise ValueError(f"{name} must be nonnegative")
    return value


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().casefold()
    if value in {"true", "1", "yes"}:
        return True
    if value in {"false", "0", "no"}:
        return False
    raise ValueError(f"{name} must be true or false")


class ProviderBudget:
    """Atomic sliding counters for one provider's request allowance."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        provider: str = "twelvedata",
        daily_limit: int = DEFAULT_DAILY_LIMIT,
        minute_limit: int = DEFAULT_MINUTE_LIMIT,
    ):
        if daily_limit <= 0 or minute_limit <= 0:
            raise ValueError("provider budget limits must be positive")
        self.provider = provider
        self.daily_limit = daily_limit
        self.minute_limit = minute_limit
        self.path = str(database_path)
        self._memory = self.path == ":memory:"
        self._memory_connection: sqlite3.Connection | None = None
        if not self._memory:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _db(self):
        if self._memory:
            if self._memory_connection is None:
                self._memory_connection = sqlite3.connect(":memory:", timeout=10, isolation_level=None)
                self._memory_connection.row_factory = sqlite3.Row
            yield self._memory_connection
            return
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        with self._db() as db:
            if not self._memory:
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS provider_budget_daily (
                    provider TEXT NOT NULL,
                    day TEXT NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (provider, day)
                );
                CREATE TABLE IF NOT EXISTS provider_budget_minute (
                    provider TEXT NOT NULL,
                    minute TEXT NOT NULL,
                    used INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (provider, minute)
                );
            """)

    @staticmethod
    def _used(db: sqlite3.Connection, table: str, column: str, key: str, provider: str) -> int:
        row = db.execute(f"SELECT used FROM {table} WHERE provider=? AND {column}=?", (provider, key)).fetchone()
        return int(row["used"]) if row else 0

    @staticmethod
    def _add(db: sqlite3.Connection, table: str, column: str, key: str, provider: str, count: int) -> None:
        db.execute(
            f"INSERT INTO {table}(provider, {column}, used) VALUES(?,?,?) "
            f"ON CONFLICT(provider, {column}) DO UPDATE SET used = used + excluded.used",
            (provider, key, count),
        )

    @staticmethod
    def _next_day(current: datetime) -> datetime:
        return datetime.combine(current.date() + timedelta(days=1), time(0, 0), tzinfo=UTC)

    @staticmethod
    def _next_minute(current: datetime) -> datetime:
        return current.replace(second=0, microsecond=0) + timedelta(minutes=1)

    def reserve(self, count: int = 1, *, now: datetime | None = None) -> dict:
        """Atomically consume ``count`` credits or raise :class:`BudgetExhausted`."""
        if count <= 0:
            raise ValueError("reservation count must be positive")
        current = (now or datetime.now(UTC)).astimezone(UTC)
        day = current.date().isoformat()
        minute = current.replace(second=0, microsecond=0).isoformat()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                daily_used = self._used(db, "provider_budget_daily", "day", day, self.provider)
                if daily_used + count > self.daily_limit:
                    raise BudgetExhausted(self.provider, "daily", self._next_day(current))
                minute_used = self._used(db, "provider_budget_minute", "minute", minute, self.provider)
                if minute_used + count > self.minute_limit:
                    raise BudgetExhausted(self.provider, "minute", self._next_minute(current))
                self._add(db, "provider_budget_daily", "day", day, self.provider, count)
                self._add(db, "provider_budget_minute", "minute", minute, self.provider, count)
                db.execute("COMMIT")
            except BaseException:
                db.execute("ROLLBACK")
                raise
        return {
            "day_used": daily_used + count,
            "day_limit": self.daily_limit,
            "minute_used": minute_used + count,
            "minute_limit": self.minute_limit,
        }

    def status(self, *, now: datetime | None = None) -> dict:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        day = current.date().isoformat()
        minute = current.replace(second=0, microsecond=0).isoformat()
        with self._db() as db:
            daily_used = self._used(db, "provider_budget_daily", "day", day, self.provider)
            minute_used = self._used(db, "provider_budget_minute", "minute", minute, self.provider)
        return {
            "provider": self.provider,
            "day": day,
            "daily_used": daily_used,
            "daily_limit": self.daily_limit,
            "daily_remaining": max(0, self.daily_limit - daily_used),
            "minute_used": minute_used,
            "minute_limit": self.minute_limit,
            "minute_remaining": max(0, self.minute_limit - minute_used),
            "next_daily_reset_at": self._next_day(current).isoformat(),
            "next_minute_reset_at": self._next_minute(current).isoformat(),
            "exhausted": daily_used >= self.daily_limit or minute_used >= self.minute_limit,
        }


def budget_database_path() -> str:
    """Persistent sidecar path so a restart cannot reset the daily counter."""
    explicit = os.getenv("PROVIDER_BUDGET_DB_PATH")
    if explicit and explicit.strip():
        return explicit.strip()
    signal_path = os.getenv("SIGNAL_DB_PATH", "data/signals.sqlite3")
    return ":memory:" if signal_path == ":memory:" else f"{signal_path}.provider-budget.sqlite3"


def budget_enabled() -> bool:
    return _env_flag("TWELVEDATA_BUDGET_ENABLED", True)


_DEFAULT_BUDGET: ProviderBudget | None = None


def default_budget() -> ProviderBudget:
    global _DEFAULT_BUDGET
    if _DEFAULT_BUDGET is None:
        _DEFAULT_BUDGET = ProviderBudget(
            budget_database_path(),
            provider="twelvedata",
            daily_limit=_env_int("TWELVEDATA_DAILY_BUDGET", DEFAULT_DAILY_LIMIT),
            minute_limit=_env_int("TWELVEDATA_MINUTE_BUDGET", DEFAULT_MINUTE_LIMIT),
        )
    return _DEFAULT_BUDGET


def reset_default_budget() -> None:
    """Drop the process-wide budget so configuration changes take effect."""
    global _DEFAULT_BUDGET
    _DEFAULT_BUDGET = None
