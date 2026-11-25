"""Shared-cache orchestration and canonical Binance Spot snapshot resolution."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.data.errors import ProviderError, RateLimitError
from app.data.instrument_registry import InstrumentRegistry
from app.data.binance_snapshots import BinanceSpotSnapshots, BinanceTickerSnapshot
from app.models.instruments import Availability

FreshnessStatus = Literal["fresh", "stale", "unavailable", "unsupported", "ambiguous"]
FRESH_FOR = timedelta(seconds=15)
STALE_FOR = timedelta(minutes=5)
LEASE_SECONDS = 12
MAX_INSTRUMENTS = 20


def _dt(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


class MarketSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instrument_id: str
    exchange_symbol: str | None = None
    last_price: float | None = None
    price_change_24h: float | None = None
    price_change_percent_24h: float | None = None
    high_24h: float | None = None
    low_24h: float | None = None
    base_volume_24h: float | None = None
    quote_volume_24h: float | None = None
    provider_timestamp: datetime | None = None
    fetched_at: datetime | None = None
    status: FreshnessStatus
    freshness_seconds: float | None = None
    reason: str | None = None


class MarketSnapshotRepository:
    """Separate SQLite sidecar keeps market cache/leases out of signal storage."""

    def __init__(self, signal_database_path: str | Path, *, database_path: str | Path | None = None):
        signal_path = str(signal_database_path)
        default_path = ":memory:" if signal_path == ":memory:" else f"{signal_path}.market-snapshots.sqlite3"
        self.path = str(database_path or os.getenv("MARKET_SNAPSHOT_DB_PATH") or default_path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _db(self):
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self):
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS market_snapshot_cache(
                    exchange_symbol TEXT PRIMARY KEY,
                    payload TEXT,
                    fetched_at TEXT,
                    last_error_type TEXT,
                    last_error_at TEXT,
                    retry_after_at TEXT
                );
                CREATE TABLE IF NOT EXISTS market_snapshot_leases(
                    exchange_symbol TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
            """)

    def health_summary(self, *, now: datetime | None = None) -> dict[str, Any]:
        current = now or datetime.now(timezone.utc)
        with self._db() as db:
            rows = db.execute("SELECT fetched_at,last_error_at,last_error_type FROM market_snapshot_cache").fetchall()
        successes = [_parse_dt(row["fetched_at"]) for row in rows if row["fetched_at"]]
        attempts = [_parse_dt(row["last_error_at"] or row["fetched_at"]) for row in rows
                    if row["last_error_at"] or row["fetched_at"]]
        successes = [value for value in successes if value is not None]
        attempts = [value for value in attempts if value is not None]
        last_success = max(successes) if successes else None
        age = (current - last_success).total_seconds() if last_success else None
        return {"mode": "on_demand", "status": "never_successful" if age is None else
                ("stale" if age < 0 or age > STALE_FOR.total_seconds() else "available"),
                "last_success_at": _dt(last_success) if last_success else None,
                "last_attempt_at": _dt(max(attempts)) if attempts else None,
                "result_age_seconds": age, "cached_symbol_count": len(rows),
                "symbols_with_last_error": sum(1 for row in rows if row["last_error_type"])}

    def get(self, symbol: str) -> dict[str, Any] | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM market_snapshot_cache WHERE exchange_symbol=?", (symbol,)).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload"]) if row["payload"] else None
        except (TypeError, json.JSONDecodeError):
            payload = None
        return {
            "payload": payload,
            "fetched_at": _parse_dt(row["fetched_at"]),
            "last_error_type": row["last_error_type"],
            "last_error_at": _parse_dt(row["last_error_at"]),
            "retry_after_at": _parse_dt(row["retry_after_at"]),
        }

    def claim(self, symbols: list[str], owner_id: str, *, now: datetime, lease_seconds: int = LEASE_SECONDS) -> list[str]:
        current = now.astimezone(timezone.utc)
        expiry = _dt(current + timedelta(seconds=lease_seconds))
        claimed: list[str] = []
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for symbol in symbols:
                cached = db.execute("SELECT payload,fetched_at,retry_after_at FROM market_snapshot_cache WHERE exchange_symbol=?", (symbol,)).fetchone()
                cached_at = _parse_dt(cached["fetched_at"]) if cached else None
                retry_after_at = _parse_dt(cached["retry_after_at"]) if cached else None
                if retry_after_at and retry_after_at > current:
                    continue
                try:
                    cached_payload = json.loads(cached["payload"]) if cached and cached["payload"] else None
                    provider_at = _parse_dt(cached_payload.get("provider_timestamp")) if cached_payload else None
                    if cached_at and provider_at and max(current - cached_at, current - provider_at) < FRESH_FOR:
                        continue
                except (TypeError, ValueError, json.JSONDecodeError):
                    pass
                row = db.execute("SELECT owner_id,expires_at FROM market_snapshot_leases WHERE exchange_symbol=?", (symbol,)).fetchone()
                if row and row["owner_id"] != owner_id and _parse_dt(row["expires_at"]) > current:
                    continue
                db.execute("INSERT INTO market_snapshot_leases VALUES(?,?,?) ON CONFLICT(exchange_symbol) DO UPDATE SET owner_id=excluded.owner_id,expires_at=excluded.expires_at", (symbol, owner_id, expiry))
                claimed.append(symbol)
            db.execute("COMMIT")
        return claimed

    def save(self, symbol: str, snapshot: BinanceTickerSnapshot):
        values = {
            "exchange_symbol": snapshot.exchange_symbol,
            "last_price": snapshot.last_price,
            "price_change_24h": snapshot.price_change_24h,
            "price_change_percent_24h": snapshot.price_change_percent_24h,
            "high_24h": snapshot.high_24h,
            "low_24h": snapshot.low_24h,
            "base_volume_24h": snapshot.base_volume_24h,
            "quote_volume_24h": snapshot.quote_volume_24h,
            "provider_timestamp": _dt(snapshot.provider_timestamp),
            "fetched_at": _dt(snapshot.fetched_at),
        }
        with self._db() as db:
            db.execute("INSERT INTO market_snapshot_cache(exchange_symbol,payload,fetched_at,last_error_type,last_error_at,retry_after_at) VALUES(?,?,?,NULL,NULL,NULL) ON CONFLICT(exchange_symbol) DO UPDATE SET payload=excluded.payload,fetched_at=excluded.fetched_at,last_error_type=NULL,last_error_at=NULL,retry_after_at=NULL", (symbol, json.dumps(values, separators=(",", ":"), allow_nan=False), _dt(snapshot.fetched_at)))

    def fail(self, symbol: str, error_type: str, *, now: datetime, retry_after: float | None = None):
        cooldown = max(5.0, retry_after if retry_after is not None and retry_after > 0 else 30.0) if error_type == "RateLimitError" else 5.0
        retry_at = _dt(now + timedelta(seconds=cooldown)) if cooldown is not None else None
        with self._db() as db:
            db.execute("INSERT INTO market_snapshot_cache(exchange_symbol,payload,fetched_at,last_error_type,last_error_at,retry_after_at) VALUES(?,NULL,NULL,?,?,?) ON CONFLICT(exchange_symbol) DO UPDATE SET last_error_type=excluded.last_error_type,last_error_at=excluded.last_error_at,retry_after_at=excluded.retry_after_at", (symbol, error_type[:80], _dt(now), retry_at))

    def release(self, symbols: list[str], owner_id: str):
        if not symbols:
            return
        with self._db() as db:
            db.executemany("DELETE FROM market_snapshot_leases WHERE exchange_symbol=? AND owner_id=?", ((symbol, owner_id) for symbol in symbols))


class MarketSnapshotService:
    def __init__(self, registry: InstrumentRegistry, repository: MarketSnapshotRepository, provider: BinanceSpotSnapshots):
        self.registry = registry
        self.repository = repository
        self.provider = provider

    async def get_snapshots(self, instrument_ids: list[str], *, now: datetime | None = None) -> list[MarketSnapshot]:
        if not instrument_ids or len(instrument_ids) > MAX_INSTRUMENTS:
            raise ValueError(f"request between 1 and {MAX_INSTRUMENTS} canonical instrument IDs")
        ids = list(dict.fromkeys(instrument_ids))
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        resolved: dict[str, tuple[str | None, FreshnessStatus | None, str | None]] = {}
        for instrument_id in ids:
            if not instrument_id.startswith("coingecko:") or len(instrument_id) > 200:
                resolved[instrument_id] = (None, "unsupported", "Only canonical CoinGecko crypto instrument IDs are supported.")
                continue
            coin_id = instrument_id.removeprefix("coingecko:")
            selected_pair = None
            if "|" in coin_id:
                coin_id, pair_key = coin_id.split("|", 1)
                if not coin_id or not pair_key or not all(part.isalnum() for part in pair_key.split("-")) or pair_key.count("-") != 1:
                    resolved[instrument_id] = (None, "unsupported", "The selected Binance Spot pair identifier is invalid.")
                    continue
                selected_pair = pair_key.replace("-", "/").upper()
            try:
                if selected_pair:
                    listings = await self.registry.crypto_listings(coin_id, now=current)
                    instrument = next((item for item in listings if item.provider_symbol == selected_pair), None)
                    if instrument is None:
                        resolved[instrument_id] = (None, "unsupported", "This exact Binance Spot pair is no longer verified as tradable.")
                        continue
                else:
                    instrument = await self.registry.resolve_crypto(coin_id, now=current)
            except Exception:
                resolved[instrument_id] = (None, "unavailable", "Verified Binance Spot pair resolution is unavailable.")
                continue
            if instrument.availability == Availability.UNSUPPORTED:
                resolved[instrument_id] = (None, "unsupported", instrument.availability_reason or "No verified Binance Spot pair is available.")
            elif instrument.availability == Availability.DISCOVERABLE:
                resolved[instrument_id] = (None, "ambiguous", instrument.availability_reason or "A unique Binance Spot pair could not be resolved.")
            elif instrument.availability != Availability.SUPPORTED or not instrument.market_data_available or not instrument.provider_symbol:
                resolved[instrument_id] = (None, "unsupported", instrument.availability_reason or "No verified Binance Spot pair is available.")
            else:
                resolved[instrument_id] = (instrument.provider_symbol.replace("/", "").upper(), None, None)

        symbols = list(dict.fromkeys(symbol for symbol, status, _ in resolved.values() if symbol and status is None))
        if not symbols:
            return [self._unavailable(instrument_id, status or "unavailable", reason) for instrument_id, (_, status, reason) in resolved.items()]

        stale_symbols = []
        for symbol in symbols:
            cached = self.repository.get(symbol)
            if not self._is_fresh(cached, current) and not (cached and cached.get("retry_after_at") and cached["retry_after_at"] > current):
                stale_symbols.append(symbol)
        owner = str(uuid.uuid4())
        claimed = self.repository.claim(stale_symbols, owner, now=current)
        if claimed:
            try:
                fresh = await self.provider.fetch(claimed)
                for symbol in claimed:
                    if symbol in fresh:
                        self.repository.save(symbol, fresh[symbol])
                    else:
                        self.repository.fail(symbol, "IncompleteBatch", now=current)
            except (ProviderError, RateLimitError, OSError, TimeoutError, asyncio.TimeoutError) as exc:
                for symbol in claimed:
                        self.repository.fail(symbol, type(exc).__name__, now=datetime.now(timezone.utc), retry_after=getattr(exc, "retry_after", None))
            finally:
                self.repository.release(claimed, owner)

        waiting = set(stale_symbols) - set(claimed)
        deadline = asyncio.get_running_loop().time() + 8
        while waiting and asyncio.get_running_loop().time() < deadline:
            waiting = {symbol for symbol in waiting if not self._is_fresh(self.repository.get(symbol), datetime.now(timezone.utc))}
            if waiting:
                await asyncio.sleep(0.1)

        current = datetime.now(timezone.utc) if now is None else current
        result: list[MarketSnapshot] = []
        for instrument_id, (symbol, status, reason) in resolved.items():
            if symbol is None:
                result.append(self._unavailable(instrument_id, status or "unavailable", reason))
                continue
            cached = self.repository.get(symbol)
            result.append(self._from_cache(instrument_id, symbol, cached, current))
        return result

    @staticmethod
    def _is_fresh(cached: dict[str, Any] | None, now: datetime) -> bool:
        fetched = cached.get("fetched_at") if cached else None
        payload = cached.get("payload") if cached else None
        try:
            provider_time = _parse_dt(payload.get("provider_timestamp")) if payload else None
        except (TypeError, ValueError):
            provider_time = None
        age = max(now - fetched, now - provider_time) if fetched and provider_time else None
        return bool(age is not None and age < FRESH_FOR and payload)

    @staticmethod
    def _unavailable(instrument_id: str, status: FreshnessStatus, reason: str | None) -> MarketSnapshot:
        return MarketSnapshot(instrument_id=instrument_id, status=status, reason=reason)

    @staticmethod
    def _from_cache(instrument_id: str, symbol: str, cached: dict[str, Any] | None, now: datetime) -> MarketSnapshot:
        fetched = cached.get("fetched_at") if cached else None
        payload = cached.get("payload") if cached else None
        try:
            provider_time = _parse_dt(payload.get("provider_timestamp")) if payload else None
            age = max(0.0, (now - fetched).total_seconds(), (now - provider_time).total_seconds()) if fetched and provider_time else None
        except (TypeError, ValueError):
            provider_time, age = None, None
        if payload and fetched and age is not None and age <= STALE_FOR.total_seconds():
            status: FreshnessStatus = "fresh" if age < FRESH_FOR.total_seconds() else "stale"
            cooldown = cached.get("retry_after_at")
            reason = None if status == "fresh" else (f"Cached snapshot; refresh unavailable ({cached.get('last_error_type') or 'refresh in progress'})." + (f" Retry after {_dt(cooldown)}." if cooldown else ""))
            return MarketSnapshot(instrument_id=instrument_id, exchange_symbol=symbol,
                                  **{key: payload[key] for key in ("last_price", "price_change_24h", "price_change_percent_24h", "high_24h", "low_24h", "base_volume_24h", "quote_volume_24h")},
                                  provider_timestamp=payload["provider_timestamp"], fetched_at=fetched,
                                  status=status, freshness_seconds=age, reason=reason)
        cooldown = cached.get("retry_after_at") if cached else None
        error = cached.get("last_error_type") if cached else None
        reason = f"No fresh snapshot is available ({error or 'refresh in progress'})."
        if cooldown:
            reason += f" Retry after {_dt(cooldown)}."
        return MarketSnapshot(instrument_id=instrument_id, exchange_symbol=symbol, status="unavailable",
                              freshness_seconds=age, reason=reason)

    async def aclose(self):
        await self.provider.aclose()
