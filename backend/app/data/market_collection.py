"""Continuous market-data collection derived from scheduler candle requests.

The signal scheduler already downloads completed 1h and 15m candles for every
supported universe asset. This module derives the market snapshot (price,
volume, volatility, liquidity and 24h change) from those same candles and stores
one current row per instrument. It never makes an extra provider request and
never places an order.

Collection states are explicit:
- collected: fresh candles produced every required metric.
- partial: fresh candles produced price, but one or more derived metrics is missing.
- stale: stored market data is older than the freshness limit.
- failed: the latest provider or storage attempt failed.
- unavailable: no usable candle history exists for the instrument.
"""
from __future__ import annotations

import asyncio
import math
import os
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.indicators.technical import atr
from app.models.market import CandleBatch, MarketType

UTC = timezone.utc

COLLECTED = "collected"
PARTIAL = "partial"
STALE = "stale"
FAILED = "failed"
UNAVAILABLE = "unavailable"
USABLE_STATUSES = (COLLECTED, PARTIAL)
KNOWN_ASSET_CLASSES = frozenset({"crypto", "forex", "metals", "commodities"})
METAL_BASES = frozenset({"XAG", "XAU", "XAUT", "XPT", "XPD"})


def asset_class_for(symbol: str, market_type: MarketType | str,
                    known_class: str | None = None) -> str:
    """Single source of truth for the category used by metrics and cycles.

    Tokenized gold (XAUT/USDT) arrives with ``metals`` from the universe. Spot
    metal references (XAG/USD, XAU/USD) arrive as forecast symbols on the forex
    adapter; their base identifies them as precious metals.
    """
    if known_class in KNOWN_ASSET_CLASSES:
        return str(known_class)
    base = symbol.split("/", 1)[0].upper()
    if base in METAL_BASES:
        return "metals"
    return market_type.value if isinstance(market_type, MarketType) else str(market_type)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(UTC) if value else None


def _finite(value: float | None) -> float | None:
    return float(value) if value is not None and math.isfinite(float(value)) else None


_SECRET_ENV_NAMES = (
    "TWELVEDATA_API_KEY", "COINGECKO_DEMO_API_KEY", "BINANCE_API_KEY",
    "BINANCE_API_SECRET", "BILLING_WEBHOOK_SECRET", "AUTH_BOOTSTRAP_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
)
_AUTH_HEADER_RE = re.compile(r"(?i)\b(authorization)\b\s*[:=]\s*(?:[A-Za-z]+\s+)?[A-Za-z0-9._~+/=-]+")
_SECRET_FIELD_RE = re.compile(
    r"(?i)(\b(?:api[_-]?key|apikey|access[_-]?token|token|secret|password|passwd|pwd)\b\s*[:=]\s*[\"']?)([^\"',;&\s]+)"
)
_APIKEY_HEADER_RE = re.compile(r"(?i)\b(apikey)\s+[A-Za-z0-9._~+/=-]+")
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+")
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@")


def sanitize_error_message(error: BaseException | str | None, *, max_length: int = 300) -> str | None:
    """Return a bounded provider error message with credentials removed.

    Provider exceptions can echo a request URL, header or API key. The stored
    diagnostic keeps the useful text but always removes credential values.
    """
    if isinstance(error, BaseException):
        fallback = type(error).__name__
        raw = str(error).strip()
    else:
        fallback = ""
        raw = str(error or "").strip()
    if not raw:
        return fallback or None
    text = " ".join(raw.split())
    for name in _SECRET_ENV_NAMES:
        secret = os.getenv(name)
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")
    text = _AUTH_HEADER_RE.sub(r"\1: [REDACTED]", text)
    text = _SECRET_FIELD_RE.sub(r"\1[REDACTED]", text)
    text = _APIKEY_HEADER_RE.sub(r"\1 [REDACTED]", text)
    text = _BEARER_RE.sub(r"\1 [REDACTED]", text)
    text = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", text)
    if not text:
        return fallback or None
    return text[:max_length]


def _category_status(bucket: dict[str, int]) -> str:
    """Health of one active market category without hiding provider failures."""
    if bucket["instruments"] == 0:
        return "empty"
    if bucket["failed"] > 0:
        return "degraded"
    if bucket["collected"] == 0 and bucket["partial"] == 0 and bucket["stale"] == 0:
        return "unavailable" if bucket["unavailable"] > 0 else "empty"
    if bucket["stale"] > 0:
        return "stale"
    if bucket["collected"] + bucket["partial"] >= bucket["instruments"]:
        return "available"
    return "degraded"


@dataclass(frozen=True)
class MarketMetrics:
    symbol: str
    market_type: str
    asset_class: str
    instrument_id: str | None
    provider: str
    price: float | None
    change_24h_percent: float | None
    volume_24h: float | None
    volatility_percent: float | None
    liquidity_usd: float | None
    candles_as_of: datetime | None
    data_age_seconds: float | None
    status: str
    reason: str | None
    updated_at: datetime
    error_type: str | None = None


def derive_metrics(
    symbol: str, market_type: MarketType, *, asset_class: str,
    instrument_id: str | None, hourly: CandleBatch, fifteen: CandleBatch,
    now: datetime, stale_after_seconds: float | None = None,
) -> MarketMetrics:
    """Compute market metrics from already-validated completed candles only."""
    hourly_candles = list(hourly.candles)
    fifteen_candles = list(fifteen.candles)
    if not hourly_candles or not fifteen_candles:
        raise ValueError("completed candles are required to derive market metrics")
    latest = fifteen_candles[-1]
    latest_hourly = hourly_candles[-1]
    price = float(latest.close)
    provider = latest.source
    as_of = latest.close_time
    age = max(0.0, (now - as_of).total_seconds())

    # 24h change from completed hourly closes; no extra provider request.
    change_24h = None
    if len(hourly_candles) >= 25:
        reference = float(hourly_candles[-25].close)
        if reference > 0:
            change_24h = (float(latest_hourly.close) - reference) / reference * 100.0

    # Base volume over the last 24 completed hourly candles. Some providers
    # (notably spot FX) do not report real volume; never substitute a value.
    window = hourly_candles[-24:]
    volumes = [c.volume for c in window]
    if window and all(v is not None for v in volumes):
        volume_24h = _finite(sum(float(v) for v in volumes))
        notional = sum(float(c.close) * float(c.volume) for c in window)
        liquidity_usd = _finite(notional)
    else:
        volume_24h = None
        liquidity_usd = None

    # Volatility as recent ATR percentage of price on completed hourly candles.
    volatility_percent = None
    if len(hourly_candles) >= 14:
        atr_value = atr(hourly_candles, 14)[-1]
        if atr_value is not None and price > 0:
            volatility_percent = _finite(atr_value / price * 100.0)

    status, reason = COLLECTED, None
    missing = [name for name, value in (
        ("change_24h_percent", change_24h), ("volatility_percent", volatility_percent),
    ) if value is None]
    if missing:
        status = PARTIAL
        reason = "missing derived metrics: " + ", ".join(missing)
    if stale_after_seconds is not None and age > float(stale_after_seconds):
        status = STALE
        reason = f"market data older than {int(stale_after_seconds)} seconds"

    return MarketMetrics(
        symbol=symbol, market_type=market_type.value, asset_class=asset_class,
        instrument_id=instrument_id, provider=provider, price=_finite(price),
        change_24h_percent=_finite(change_24h), volume_24h=volume_24h,
        volatility_percent=volatility_percent, liquidity_usd=liquidity_usd,
        candles_as_of=as_of, data_age_seconds=_finite(age), status=status,
        reason=reason, updated_at=now, error_type=None,
    )


class MarketCollectionRepository:
    """SQLite storage for current market metrics and one-row cycle summaries."""

    def __init__(self, database_path: str | Path | None = None, *,
                 max_cycles: int = 2000):
        raw = str(database_path or os.getenv("SIGNAL_DB_PATH", "data/signals.sqlite3"))
        self.path = raw
        self.max_cycles = max(1, int(max_cycles))
        self._lock = threading.RLock()
        self._memory_connection: sqlite3.Connection | None = None
        if raw == ":memory:":
            # An in-memory database lives only as long as one connection, so
            # keep that connection open for the repository lifetime.
            self._memory_connection = sqlite3.connect(
                ":memory:", timeout=10, isolation_level=None, check_same_thread=False)
            self._memory_connection.row_factory = sqlite3.Row
            self._memory_connection.execute("PRAGMA foreign_keys=ON")
            self._memory_connection.execute("PRAGMA busy_timeout=10000")
        else:
            Path(raw).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _db(self):
        if self._memory_connection is not None:
            with self._lock:
                yield self._memory_connection
            return
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
        finally:
            connection.close()

    def close(self) -> None:
        if self._memory_connection is not None:
            with self._lock:
                self._memory_connection.close()
                self._memory_connection = None

    def _initialize(self) -> None:
        with self._db() as db:
            if self._memory_connection is None:
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS market_collection(
              market_type TEXT NOT NULL, symbol TEXT NOT NULL,
              asset_class TEXT NOT NULL, instrument_id TEXT,
              provider TEXT NOT NULL, price REAL, change_24h_percent REAL,
              volume_24h REAL, volatility_percent REAL, liquidity_usd REAL,
              candles_as_of TEXT, data_age_seconds REAL,
              status TEXT NOT NULL, reason TEXT, updated_at TEXT NOT NULL,
              error_type TEXT, active INTEGER NOT NULL DEFAULT 1,
              inactive_at TEXT,
              PRIMARY KEY(market_type, symbol)
            );
            CREATE INDEX IF NOT EXISTS idx_market_collection_class
              ON market_collection(asset_class, status);
            CREATE TABLE IF NOT EXISTS market_collection_cycles(
              cycle_id TEXT PRIMARY KEY, started_at TEXT NOT NULL,
              completed_at TEXT NOT NULL, attempted INTEGER NOT NULL,
              collected INTEGER NOT NULL, unavailable INTEGER NOT NULL,
              failed INTEGER NOT NULL, skipped INTEGER NOT NULL,
              crypto_collected INTEGER NOT NULL, forex_collected INTEGER NOT NULL,
              metals_collected INTEGER NOT NULL,
              universe_discovered INTEGER NOT NULL DEFAULT 0,
              universe_supported INTEGER NOT NULL DEFAULT 0,
              error_type TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_collection_cycles_completed
              ON market_collection_cycles(completed_at DESC);
            """)
            # Additive migrations for databases created before newer columns existed.
            columns = {row["name"] for row in db.execute(
                "PRAGMA table_info(market_collection)").fetchall()}
            if "error_type" not in columns:
                db.execute("ALTER TABLE market_collection ADD COLUMN error_type TEXT")
            if "active" not in columns:
                db.execute("ALTER TABLE market_collection ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
            if "inactive_at" not in columns:
                db.execute("ALTER TABLE market_collection ADD COLUMN inactive_at TEXT")

    def upsert_metrics(self, metrics: MarketMetrics) -> None:
        values = (
            metrics.market_type, metrics.symbol, metrics.asset_class,
            metrics.instrument_id, metrics.provider, metrics.price,
            metrics.change_24h_percent, metrics.volume_24h,
            metrics.volatility_percent, metrics.liquidity_usd,
            _iso(metrics.candles_as_of), metrics.data_age_seconds,
            metrics.status, metrics.reason, _iso(metrics.updated_at),
            metrics.error_type, 1, None,
        )
        with self._db() as db:
            db.execute(
                "INSERT INTO market_collection("
                "market_type, symbol, asset_class, instrument_id, provider, price, "
                "change_24h_percent, volume_24h, volatility_percent, liquidity_usd, "
                "candles_as_of, data_age_seconds, status, reason, updated_at, error_type, "
                "active, inactive_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(market_type, symbol) DO UPDATE SET "
                "asset_class=excluded.asset_class, instrument_id=excluded.instrument_id, "
                "provider=excluded.provider, price=excluded.price, "
                "change_24h_percent=excluded.change_24h_percent, "
                "volume_24h=excluded.volume_24h, volatility_percent=excluded.volatility_percent, "
                "liquidity_usd=excluded.liquidity_usd, candles_as_of=excluded.candles_as_of, "
                "data_age_seconds=excluded.data_age_seconds, status=excluded.status, "
                "reason=excluded.reason, updated_at=excluded.updated_at, "
                "error_type=excluded.error_type, active=excluded.active, "
                "inactive_at=excluded.inactive_at",
                values,
            )

    def record_status(
        self, *, market_type: str, symbol: str, asset_class: str,
        provider: str, status: str, reason: str | None = None,
        error_type: str | None = None, instrument_id: str | None = None,
        now: datetime | None = None,
    ) -> None:
        """Mark an instrument failed/stale/unavailable without inventing data.

        Existing price and candle columns are kept so the last known observation
        is still inspectable; the status and error fields make clear that the
        latest attempt did not produce fresh usable data.
        """
        written = now or datetime.now(UTC)
        safe_reason = sanitize_error_message(reason) if reason is not None else None
        with self._db() as db:
            db.execute(
                "INSERT INTO market_collection("
                "market_type, symbol, asset_class, instrument_id, provider, price, "
                "change_24h_percent, volume_24h, volatility_percent, liquidity_usd, "
                "candles_as_of, data_age_seconds, status, reason, updated_at, error_type, "
                "active, inactive_at"
                ") VALUES(?,?,?,?,?,NULL,NULL,NULL,NULL,NULL,NULL,NULL,?,?,?,?,1,NULL) "
                "ON CONFLICT(market_type, symbol) DO UPDATE SET "
                "asset_class=excluded.asset_class, "
                "instrument_id=COALESCE(excluded.instrument_id, market_collection.instrument_id), "
                "provider=market_collection.provider, status=excluded.status, "
                "reason=excluded.reason, error_type=excluded.error_type, "
                "updated_at=excluded.updated_at, active=1, inactive_at=NULL",
                (market_type, symbol, asset_class, instrument_id, provider,
                 status, safe_reason, _iso(written), error_type),
            )

    def mark_stale(self, *, now: datetime | None = None,
                   stale_after_seconds: float = 900.0) -> int:
        """Downgrade active collected rows whose candle timestamp is too old."""
        current = (now or datetime.now(UTC)).astimezone(UTC)
        cutoff = _iso(current - timedelta(seconds=float(stale_after_seconds)))
        reason = f"market data older than {int(stale_after_seconds)} seconds"
        with self._db() as db:
            cursor = db.execute(
                "UPDATE market_collection SET status=?, reason=? "
                "WHERE active=1 AND status IN (?, ?) AND (candles_as_of IS NULL OR candles_as_of < ?)",
                (STALE, reason, COLLECTED, PARTIAL, cutoff),
            )
            return int(cursor.rowcount or 0)

    def sync_active_instruments(self, active_keys, *, now: datetime | None = None) -> int:
        """Mark rows outside the active universe inactive without deleting them.

        Historical observations stay in the table for inspection. They are
        excluded from current coverage, health and snapshot counts once inactive.
        """
        keys = {(str(market), str(symbol)) for market, symbol in (active_keys or ())}
        if not keys:
            return 0
        current = (now or datetime.now(UTC)).astimezone(UTC)
        stamp = _iso(current)
        changed = 0
        with self._db() as db:
            rows = db.execute(
                "SELECT market_type, symbol, active FROM market_collection"
            ).fetchall()
            for row in rows:
                key = (row["market_type"], row["symbol"])
                should_be_active = key in keys
                if should_be_active and not row["active"]:
                    db.execute(
                        "UPDATE market_collection SET active=1, inactive_at=NULL "
                        "WHERE market_type=? AND symbol=?", key,
                    )
                elif not should_be_active and row["active"]:
                    db.execute(
                        "UPDATE market_collection SET active=0, inactive_at=? "
                        "WHERE market_type=? AND symbol=?", (stamp, *key),
                    )
                    changed += 1
        return changed

    def record_cycle(
        self, *, started_at: datetime, completed_at: datetime, attempted: int,
        collected: int, unavailable: int, failed: int, skipped: int,
        crypto_collected: int = 0, forex_collected: int = 0,
        metals_collected: int = 0, universe_discovered: int = 0,
        universe_supported: int = 0, error_type: str | None = None,
        max_cycles: int | None = None,
    ) -> str:
        cycle_id = str(uuid.uuid4())
        keep = int(max_cycles if max_cycles is not None else self.max_cycles)
        with self._db() as db:
            # Insert and retention cleanup form one transaction so a reader never
            # sees an unbounded table or a cycle without its cleanup.
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO market_collection_cycles VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cycle_id, _iso(started_at), _iso(completed_at), int(attempted),
                     int(collected), int(unavailable), int(failed), int(skipped),
                     int(crypto_collected), int(forex_collected), int(metals_collected),
                     int(universe_discovered), int(universe_supported), error_type),
                )
                if keep > 0:
                    # Bounded cycle history: keep the newest rows and never touch the
                    # current market_collection observation rows.
                    db.execute(
                        "DELETE FROM market_collection_cycles WHERE rowid NOT IN ("
                        "SELECT rowid FROM market_collection_cycles "
                        "ORDER BY completed_at DESC, rowid DESC LIMIT ?)",
                        (keep,),
                    )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
        return cycle_id

    def latest_cycle(self) -> dict | None:
        with self._db() as db:
            row = db.execute(
                "SELECT * FROM market_collection_cycles ORDER BY completed_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def cycle_count(self) -> int:
        with self._db() as db:
            return int(db.execute("SELECT COUNT(*) FROM market_collection_cycles").fetchone()[0])

    def latest_metrics(self, *, limit: int = 300, market: str | None = None,
                       include_inactive: bool = False) -> list[dict]:
        clauses: list[str] = [] if include_inactive else ["active=1"]
        args: list[object] = []
        if market:
            clauses.append("asset_class=?")
            args.append(market)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._db() as db:
            rows = db.execute(
                f"SELECT * FROM market_collection{where} "
                "ORDER BY asset_class, symbol LIMIT ?", (*args, int(limit))
            ).fetchall()
        return [dict(row) for row in rows]

    def coverage_summary(self, *, now: datetime | None = None,
                         stale_after_seconds: float = 900.0) -> dict:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        self.mark_stale(now=current, stale_after_seconds=stale_after_seconds)
        with self._db() as db:
            rows = db.execute(
                "SELECT asset_class, status, COUNT(*) AS count "
                "FROM market_collection WHERE active=1 GROUP BY asset_class, status"
            ).fetchall()
            total = db.execute(
                "SELECT COUNT(*) FROM market_collection WHERE active=1"
            ).fetchone()[0]
            historical = db.execute(
                "SELECT COUNT(*) FROM market_collection WHERE active=0"
            ).fetchone()[0]
        classes: dict[str, dict[str, int]] = {}
        for row in rows:
            bucket = classes.setdefault(row["asset_class"], {
                "instruments": 0, "collected": 0, "partial": 0, "stale": 0,
                "failed": 0, "unavailable": 0,
            })
            count = int(row["count"])
            bucket["instruments"] += count
            status = row["status"]
            if status in (COLLECTED, PARTIAL, STALE, FAILED, UNAVAILABLE):
                bucket[status] += count
            else:
                bucket[UNAVAILABLE] += count
        return {"instruments": int(total),
                "historical_instruments": int(historical),
                "as_of": _iso(current), "classes": classes}

    def health_summary(self, *, now: datetime | None = None,
                       stale_after_seconds: float = 900.0) -> dict:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        try:
            self.mark_stale(now=current, stale_after_seconds=stale_after_seconds)
            cycle = self.latest_cycle()
            with self._db() as db:
                row = db.execute(
                    "SELECT "
                    "SUM(CASE WHEN status IN (?, ?) THEN 1 ELSE 0 END) AS usable, "
                    "SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS partial_count, "
                    "SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS stale_count, "
                    "SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS failed_count, "
                    "SUM(CASE WHEN status=? THEN 1 ELSE 0 END) AS unavailable_count, "
                    "COUNT(*) AS total_count, "
                    "MAX(CASE WHEN status IN (?, ?, ?) THEN candles_as_of END) AS newest_data_at, "
                    "MAX(updated_at) AS newest_write_at, "
                    "MAX(error_type) AS row_error "
                    "FROM market_collection WHERE active=1",
                    (COLLECTED, PARTIAL, PARTIAL, STALE, FAILED, UNAVAILABLE,
                     COLLECTED, PARTIAL, STALE),
                ).fetchone()
                class_rows = db.execute(
                    "SELECT asset_class, status, COUNT(*) AS count "
                    "FROM market_collection WHERE active=1 "
                    "GROUP BY asset_class, status"
                ).fetchall()
                historical_count = db.execute(
                    "SELECT COUNT(*) FROM market_collection WHERE active=0"
                ).fetchone()[0]
                message_rows = db.execute(
                    "SELECT asset_class, reason FROM market_collection "
                    "WHERE active=1 AND status IN (?, ?, ?) "
                    "AND reason IS NOT NULL AND reason != '' "
                    "ORDER BY updated_at DESC", (FAILED, STALE, UNAVAILABLE),
                ).fetchall()
        except Exception:
            return {"mode": "scheduler", "status": "unavailable",
                    "last_success_at": None, "last_attempt_at": None,
                    "result_age_seconds": None, "collected_count": 0,
                    "partial_count": 0, "stale_count": 0, "failed_count": 0,
                    "unavailable_count": 0, "historical_count": 0,
                    "universe_discovered": 0, "universe_supported": 0,
                    "stale_after_seconds": stale_after_seconds, "is_stale": True,
                    "last_error_type": "StatusUnavailable",
                    "last_error_message": None, "categories": {},
                    "affected_categories": [], "status_detail": None}
        usable = int(row["usable"] or 0)
        partial_count = int(row["partial_count"] or 0)
        stale_count = int(row["stale_count"] or 0)
        failed_count = int(row["failed_count"] or 0)
        unavailable_count = int(row["unavailable_count"] or 0)
        total_rows = int(row["total_count"] or 0)
        newest_data = _parse(row["newest_data_at"])
        newest_write = _parse(row["newest_write_at"])
        data_age = (max(0.0, (current - newest_data).total_seconds())
                    if newest_data is not None else None)
        is_stale = bool(data_age is None or data_age > stale_after_seconds)
        last_attempt = _parse(cycle["completed_at"]) if cycle else newest_write
        cycle_error = cycle.get("error_type") if cycle else None
        last_error = cycle_error or row["row_error"]
        last_error_message = message_rows[0]["reason"] if message_rows else None
        classes: dict[str, dict[str, int]] = {}
        for class_row in class_rows:
            bucket = classes.setdefault(class_row["asset_class"], {
                "instruments": 0, "collected": 0, "partial": 0, "stale": 0,
                "failed": 0, "unavailable": 0,
            })
            count = int(class_row["count"])
            bucket["instruments"] += count
            class_status = class_row["status"]
            if class_status in (COLLECTED, PARTIAL, STALE, FAILED, UNAVAILABLE):
                bucket[class_status] += count
            else:
                bucket[UNAVAILABLE] += count
        class_error: dict[str, str] = {}
        for message_row in message_rows:
            class_error.setdefault(message_row["asset_class"], message_row["reason"])
        order = ("crypto", "forex", "metals", "commodities")
        category_names = sorted(
            classes, key=lambda name: (order.index(name) if name in order else len(order), name))
        categories: dict[str, dict[str, object]] = {}
        for name in category_names:
            bucket = classes[name]
            category_state = _category_status(bucket)
            categories[name] = {
                **bucket,
                "status": category_state,
                "optional": name in ("forex", "metals"),
                "affected": category_state != "available",
                "last_error": class_error.get(name),
            }
        affected_categories = [name for name in category_names if categories[name]["affected"]]
        if cycle is None and total_rows == 0:
            status = "empty"
        elif cycle_error or failed_count > 0:
            status = "degraded"
        elif usable == 0 and stale_count == 0:
            status = "unavailable" if total_rows > 0 else "empty"
        elif is_stale:
            status = "stale"
        else:
            status = "available"
        status_detail = None
        if status == "degraded":
            if affected_categories:
                optional = [name for name in affected_categories if categories[name]["optional"]]
                suffix = " (optional providers)" if optional and len(optional) == len(affected_categories) else ""
                status_detail = "Affected market categories: " + ", ".join(affected_categories) + suffix + "."
            elif cycle_error:
                status_detail = f"Collection cycle error: {cycle_error}."
            elif last_error:
                status_detail = f"Collection error: {last_error}."
        elif status == "stale":
            status_detail = "Active market data is stale."
        elif status == "unavailable":
            status_detail = "No active market data is usable."
        return {
            "mode": "scheduler", "status": status,
            # Freshness uses the actual completed-candle timestamp, not the
            # scheduler cycle time. last_attempt_at remains the attempt time.
            "last_success_at": _iso(newest_data), "last_attempt_at": _iso(last_attempt),
            "result_age_seconds": _finite(data_age), "collected_count": usable,
            "partial_count": partial_count, "stale_count": stale_count,
            "failed_count": failed_count, "unavailable_count": unavailable_count,
            "historical_count": int(historical_count),
            "universe_discovered": int(cycle["universe_discovered"]) if cycle else 0,
            "universe_supported": int(cycle["universe_supported"]) if cycle else 0,
            "stale_after_seconds": stale_after_seconds, "is_stale": is_stale,
            "last_error_type": last_error, "last_error_message": last_error_message,
            "categories": categories, "affected_categories": affected_categories,
            "status_detail": status_detail,
        }

    def count(self, *, include_inactive: bool = False) -> int:
        with self._db() as db:
            if include_inactive:
                return int(db.execute("SELECT COUNT(*) FROM market_collection").fetchone()[0])
            return int(db.execute(
                "SELECT COUNT(*) FROM market_collection WHERE active=1"
            ).fetchone()[0])


class MarketCollectionService:
    """Best-effort collector bridge used by the existing signal scheduler."""

    def __init__(self, repository: MarketCollectionRepository, *,
                 stale_after_seconds: float = 900.0):
        self.repository = repository
        self.stale_after_seconds = float(stale_after_seconds)
        self.last_error_type: str | None = None
        self.recorded_count = 0

    def record_metrics(self, metrics: MarketMetrics) -> None:
        try:
            self.repository.upsert_metrics(metrics)
            self.recorded_count += 1
            self.last_error_type = None
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            raise

    async def record_metrics_async(self, metrics: MarketMetrics) -> None:
        await asyncio.to_thread(self.record_metrics, metrics)

    def record_status(self, **kwargs) -> None:
        try:
            self.repository.record_status(**kwargs)
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            raise

    async def record_status_async(self, **kwargs) -> None:
        await asyncio.to_thread(self.record_status, **kwargs)

    def record_cycle(self, **kwargs) -> str | None:
        try:
            cycle_id = self.repository.record_cycle(**kwargs)
            # A clean cycle clears the previous service-level error so health can
            # recover from a transient failure.
            self.last_error_type = kwargs.get("error_type") or None
            return cycle_id
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            return None

    async def record_cycle_async(self, **kwargs) -> str | None:
        return await asyncio.to_thread(self.record_cycle, **kwargs)

    def sync_active_instruments(self, active_keys, *, now: datetime | None = None) -> int:
        try:
            return self.repository.sync_active_instruments(active_keys, now=now)
        except Exception as exc:
            self.last_error_type = type(exc).__name__
            raise

    async def sync_active_instruments_async(self, active_keys, *,
                                            now: datetime | None = None) -> int:
        return await asyncio.to_thread(self.sync_active_instruments, active_keys, now=now)

    def snapshot(self, *, market: str | None = None, limit: int = 300,
                 now: datetime | None = None) -> dict:
        current = (now or datetime.now(UTC)).astimezone(UTC)
        items = self.repository.latest_metrics(limit=limit, market=market)
        for item in items:
            age = _parse(item.get("candles_as_of"))
            item["freshness_seconds"] = (
                _finite(max(0.0, (current - age).total_seconds())) if age else None
            )
        coverage = self.repository.coverage_summary(
            now=current, stale_after_seconds=self.stale_after_seconds)
        health = self.repository.health_summary(
            now=current, stale_after_seconds=self.stale_after_seconds)
        cycle = self.repository.latest_cycle()
        return {
            "checked_at": _iso(current),
            "status": health["status"],
            "is_stale": health["is_stale"],
            "data_age_seconds": health["result_age_seconds"],
            "last_error_type": health["last_error_type"],
            "last_error_message": health.get("last_error_message"),
            "categories": health.get("categories", {}),
            "affected_categories": health.get("affected_categories", []),
            "status_detail": health.get("status_detail"),
            "coverage": coverage,
            "latest_cycle": cycle,
            "items": items,
            "note": ("Market collection stores price, volume, volatility and estimated "
                     "liquidity derived from completed scheduler candles. It is not a signal."),
        }

    def status(self, *, now: datetime | None = None) -> dict:
        health = self.repository.health_summary(
            now=now, stale_after_seconds=self.stale_after_seconds)
        health["recorded_count"] = self.recorded_count
        health["last_error_type"] = health.get("last_error_type") or self.last_error_type
        if self.last_error_type and health.get("status") == "available":
            health["status"] = "degraded"
            if not health.get("status_detail"):
                health["status_detail"] = f"Collection service error: {self.last_error_type}."
        return health


__all__ = [
    "COLLECTED", "PARTIAL", "STALE", "FAILED", "UNAVAILABLE",
    "MarketCollectionRepository", "MarketCollectionService", "MarketMetrics",
    "asset_class_for", "derive_metrics", "sanitize_error_message",
]
