"""Isolated SQLite storage for normalized whale events and verified positions."""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import (ExchangeHealth, TrackedWallet, WhaleAvailability, WhaleEvent,
                     WhaleExchange, WhalePosition)


def _stamp(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else None


class WhaleRepository:
    RETENTION_DAYS = 180

    def __init__(self, database_path: str | Path):
        self.path = str(database_path)
        if self.path == ":memory:":
            raise ValueError("Whale intelligence uses a separate persistent database.")
        Path(self.path).parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._initialize()

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        if self.path != ":memory:":
            for protected_path in (self.path, self.path + "-wal", self.path + "-shm"):
                try:
                    os.chmod(protected_path, 0o600)
                except FileNotFoundError:
                    pass
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        try:
            yield db
        finally:
            if self.path != ":memory:":
                for protected_path in (self.path, self.path + "-wal", self.path + "-shm"):
                    try:
                        os.chmod(protected_path, 0o600)
                    except FileNotFoundError:
                        pass
            db.close()

    def _initialize(self):
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS whale_wallets(
                    wallet_id TEXT PRIMARY KEY, exchange TEXT NOT NULL,
                    address TEXT NOT NULL, label TEXT, active INTEGER NOT NULL,
                    first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
                    UNIQUE(exchange,address));
                CREATE TABLE IF NOT EXISTS whale_events(
                    event_id TEXT PRIMARY KEY, exchange TEXT NOT NULL, event_kind TEXT NOT NULL,
                    wallet TEXT, instrument TEXT NOT NULL, direction TEXT,
                    executed_size REAL, position_size REAL, position_change REAL,
                    price REAL, notional_usd REAL, occurred_at TEXT NOT NULL, observed_at TEXT NOT NULL,
                    source TEXT NOT NULL, source_reference TEXT, quality TEXT NOT NULL,
                    alert INTEGER NOT NULL, alert_reason TEXT, repeat_count INTEGER NOT NULL,
                    details_json TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS whale_events_time_idx ON whale_events(occurred_at DESC,event_id);
                CREATE INDEX IF NOT EXISTS whale_events_exchange_idx ON whale_events(exchange,event_kind,occurred_at DESC);
                CREATE INDEX IF NOT EXISTS whale_events_wallet_idx ON whale_events(wallet,occurred_at DESC);
                CREATE TABLE IF NOT EXISTS whale_positions(
                    exchange TEXT NOT NULL, wallet TEXT NOT NULL, instrument TEXT NOT NULL,
                    direction TEXT NOT NULL, size REAL NOT NULL, entry_price REAL,
                    mark_price REAL, notional_usd REAL, observed_at TEXT NOT NULL, source TEXT NOT NULL,
                    PRIMARY KEY(exchange,wallet,instrument));
                CREATE TABLE IF NOT EXISTS whale_exchange_health(
                    exchange TEXT PRIMARY KEY, availability TEXT NOT NULL,
                    last_attempt_at TEXT, last_success_at TEXT, last_event_at TEXT,
                    last_error_type TEXT, last_message TEXT);
                CREATE TABLE IF NOT EXISTS whale_cursors(
                    exchange TEXT NOT NULL, scope TEXT NOT NULL, cursor TEXT,
                    updated_at TEXT NOT NULL, PRIMARY KEY(exchange,scope));
                CREATE TABLE IF NOT EXISTS whale_scheduler_lease(
                    lease_name TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
                    lease_token INTEGER NOT NULL, expires_at TEXT NOT NULL);
            """)

    def add_wallet(self, exchange: WhaleExchange, address: str, label: str | None,
                   *, wallet_id: str, now: datetime) -> TrackedWallet:
        current = _stamp(now)
        with self._db() as db:
            db.execute("INSERT INTO whale_wallets VALUES(?,?,?,?,1,?,?)",
                       (wallet_id, exchange.value, address, label, current, current))
            row = db.execute("SELECT * FROM whale_wallets WHERE wallet_id=?", (wallet_id,)).fetchone()
        return self._wallet(row)

    @staticmethod
    def _wallet(row: sqlite3.Row) -> TrackedWallet:
        return TrackedWallet(wallet_id=row["wallet_id"], exchange=row["exchange"],
            address=row["address"], label=row["label"], active=bool(row["active"]),
            first_seen_at=_datetime(row["first_seen_at"]), last_seen_at=_datetime(row["last_seen_at"]))

    def wallet_by_key(self, exchange: WhaleExchange, address: str) -> TrackedWallet | None:
        with self._db() as db:
            row = db.execute("SELECT * FROM whale_wallets WHERE exchange=? AND address=?",
                             (exchange.value, address)).fetchone()
        return self._wallet(row) if row else None

    def list_wallets(self, *, active_only: bool = False) -> list[TrackedWallet]:
        query = "SELECT * FROM whale_wallets" + (" WHERE active=1" if active_only else "") + " ORDER BY exchange,address"
        with self._db() as db:
            rows = db.execute(query).fetchall()
        return [self._wallet(row) for row in rows]

    def set_wallet_active(self, wallet_id: str, active: bool, *, now: datetime) -> TrackedWallet | None:
        with self._db() as db:
            db.execute("UPDATE whale_wallets SET active=? WHERE wallet_id=?",
                       (int(active), wallet_id))
            row = db.execute("SELECT * FROM whale_wallets WHERE wallet_id=?", (wallet_id,)).fetchone()
        return self._wallet(row) if row else None

    def save_batch(self, exchange: WhaleExchange, *, events: list[WhaleEvent],
                   positions: list[WhalePosition], attempted_at: datetime,
                   complete_wallets: list[str] | None = None,
                   large_position_usd: float = 1_000_000,
                   succeeded_at: datetime | None, error_type: str | None = None,
                   message: str | None = None) -> int:
        now = _stamp(attempted_at)
        inserted = 0
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO whale_exchange_health(exchange,availability,last_attempt_at,last_success_at,last_event_at,last_error_type,last_message) VALUES(?,?,?,?,?,?,?) ON CONFLICT(exchange) DO UPDATE SET availability=excluded.availability,last_attempt_at=excluded.last_attempt_at,last_success_at=COALESCE(excluded.last_success_at,whale_exchange_health.last_success_at),last_event_at=COALESCE(excluded.last_event_at,whale_exchange_health.last_event_at),last_error_type=excluded.last_error_type,last_message=excluded.last_message",
                       (exchange.value, (WhaleAvailability.AVAILABLE if succeeded_at else WhaleAvailability.DEGRADED).value if succeeded_at else WhaleAvailability.UNAVAILABLE.value,
                        now, _stamp(succeeded_at), max((_stamp(e.occurred_at) for e in events), default=None),
                        error_type, message[:300] if message else None))
            for event in events:
                existed = db.execute("SELECT 1 FROM whale_events WHERE event_id=?", (event.event_id,)).fetchone() is not None
                cursor = db.execute("INSERT INTO whale_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event_id) DO UPDATE SET event_kind=CASE WHEN excluded.event_kind='liquidation' THEN excluded.event_kind ELSE whale_events.event_kind END,direction=CASE WHEN excluded.event_kind='liquidation' THEN excluded.direction ELSE whale_events.direction END,quality=CASE WHEN excluded.event_kind='liquidation' THEN excluded.quality ELSE whale_events.quality END,source=CASE WHEN excluded.event_kind='liquidation' THEN excluded.source ELSE whale_events.source END,details_json=CASE WHEN excluded.event_kind='liquidation' THEN excluded.details_json ELSE whale_events.details_json END,alert=MAX(whale_events.alert,excluded.alert),alert_reason=COALESCE(excluded.alert_reason,whale_events.alert_reason)",
                    (event.event_id,event.exchange.value,event.event_kind.value,event.wallet,event.instrument,
                     event.direction,event.executed_size,event.position_size,event.position_change,event.price,
                     event.notional_usd,_stamp(event.occurred_at),_stamp(event.observed_at),event.source,
                     event.source_reference,event.quality.value,int(event.alert),event.alert_reason,
                     event.repeat_count,json.dumps(event.details,separators=(",",":"),allow_nan=False)))
                inserted += 0 if existed else 1
            for position in positions:
                prior = db.execute("SELECT direction,size,notional_usd,observed_at FROM whale_positions WHERE exchange=? AND wallet=? AND instrument=?",
                    (position.exchange.value,position.wallet,position.instrument)).fetchone()
                if prior is not None and position.observed_at > _datetime(prior["observed_at"]):
                    old_signed = prior["size"] * (1 if prior["direction"] == "long" else -1)
                    new_signed = position.size * (1 if position.direction == "long" else -1)
                    if old_signed * new_signed < 0:
                        transitions = [("position_reduction", prior["direction"], 0.0, -old_signed, "close"),
                                       ("position_increase", position.direction, position.size, new_signed, "open")]
                    elif abs(new_signed) > abs(old_signed):
                        transitions = [("position_increase", position.direction, position.size, new_signed-old_signed, "change")]
                    elif abs(new_signed) < abs(old_signed):
                        transitions = [("position_reduction", position.direction, position.size, new_signed-old_signed, "change")]
                    else:
                        transitions = []
                    for kind, direction, current_size, delta, suffix in transitions:
                        base_notional = position.notional_usd or 0
                        if suffix == "close":
                            event_notional = prior["notional_usd"] or 0
                        elif suffix == "open":
                            event_notional = base_notional
                        else:
                            event_notional = base_notional * abs(delta) / position.size if position.size else 0
                        alert = event_notional >= large_position_usd
                        event = WhaleEvent(event_id=f"{position.exchange.value}:position:{position.wallet}:{position.instrument}:{_stamp(position.observed_at)}:{suffix}",
                            exchange=position.exchange,event_kind=kind,wallet=position.wallet,
                            instrument=position.instrument,direction=direction,
                            position_size=current_size,position_change=delta,
                            price=position.mark_price,notional_usd=event_notional,
                            occurred_at=position.observed_at,observed_at=position.observed_at,
                            source=position.source,quality="exchange_reported",
                            alert=alert,
                            alert_reason="Verified position change exceeds the configured alert threshold" if alert else None,
                            details={"previous_signed_size":old_signed,"new_signed_size":new_signed,
                                     "previous_notional_usd":prior["notional_usd"]})
                        cursor=db.execute("INSERT OR IGNORE INTO whale_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (event.event_id,event.exchange.value,event.event_kind.value,event.wallet,event.instrument,event.direction,
                             None,event.position_size,event.position_change,event.price,event.notional_usd,_stamp(event.occurred_at),
                             _stamp(event.observed_at),event.source,event.source_reference,event.quality.value,int(event.alert),
                             event.alert_reason,event.repeat_count,json.dumps(event.details,separators=(",",":"),allow_nan=False)))
                        inserted += cursor.rowcount
                db.execute("INSERT INTO whale_positions VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(exchange,wallet,instrument) DO UPDATE SET direction=excluded.direction,size=excluded.size,entry_price=excluded.entry_price,mark_price=excluded.mark_price,notional_usd=excluded.notional_usd,observed_at=excluded.observed_at,source=excluded.source",
                    (position.exchange.value,position.wallet,position.instrument,position.direction,position.size,
                     position.entry_price,position.mark_price,position.notional_usd,_stamp(position.observed_at),position.source))
            snapshot_wallets = set(complete_wallets or [])
            for wallet in snapshot_wallets:
                current_instruments = {p.instrument for p in positions
                                       if p.exchange == exchange and p.wallet == wallet}
                prior_rows = db.execute("SELECT * FROM whale_positions WHERE exchange=? AND wallet=?",
                                        (exchange.value, wallet)).fetchall()
                for prior in prior_rows:
                    if prior["instrument"] in current_instruments:
                        continue
                    occurred = attempted_at.astimezone(timezone.utc)
                    signed = prior["size"] * (1 if prior["direction"] == "long" else -1)
                    close = WhaleEvent(
                        event_id=f"{exchange.value}:position:{wallet}:{prior['instrument']}:flat:{_stamp(occurred)}",
                        exchange=exchange, event_kind="position_reduction", wallet=wallet,
                        instrument=prior["instrument"], direction=prior["direction"],
                        position_size=0, position_change=-signed, notional_usd=prior["notional_usd"] or 0,
                        occurred_at=occurred, observed_at=occurred, source="verified_position_snapshot",
                        quality="exchange_reported", alert=(prior["notional_usd"] or 0)>=large_position_usd,
                        alert_reason="Verified position close exceeds the configured alert threshold" if (prior["notional_usd"] or 0)>=large_position_usd else None,
                        details={"previous_signed_size": signed,
                        "previous_notional_usd": prior["notional_usd"], "position_closed": True})
                    cursor=db.execute("INSERT OR IGNORE INTO whale_events VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (close.event_id,exchange.value,close.event_kind.value,wallet,close.instrument,close.direction,
                         None,0,close.position_change,None,close.notional_usd,_stamp(close.occurred_at),_stamp(close.observed_at),
                         close.source,None,close.quality.value,int(close.alert),close.alert_reason,1,json.dumps(close.details,separators=(",",":"))))
                    inserted += cursor.rowcount
                    db.execute("DELETE FROM whale_positions WHERE exchange=? AND wallet=? AND instrument=?",
                               (exchange.value,wallet,prior["instrument"]))
            seen_wallets = {e.wallet for e in events if e.wallet} | {p.wallet for p in positions} | snapshot_wallets
            for wallet in seen_wallets:
                db.execute("UPDATE whale_wallets SET last_seen_at=? WHERE exchange=? AND address=?",
                           (now,exchange.value,wallet))
            cutoff = _stamp(attempted_at - timedelta(days=self.RETENTION_DAYS))
            db.execute("DELETE FROM whale_events WHERE occurred_at<?", (cutoff,))
            db.execute("COMMIT")
        return inserted

    def list_events(self, *, exchange: str | None = None, event_kind: str | None = None,
                    wallet: str | None = None, instrument: str | None = None,
                    alerts_only: bool = False, since: datetime | None = None,
                    until: datetime | None = None, limit: int = 50, offset: int = 0) -> tuple[list[WhaleEvent], int]:
        clauses: list[str] = []
        values: list[Any] = []
        for key, value in (("exchange",exchange),("event_kind",event_kind),("wallet",wallet),("instrument",instrument)):
            if value is not None:
                clauses.append(f"{key}=?")
                values.append(value)
        if alerts_only:
            clauses.append("alert=1")
        if since:
            clauses.append("occurred_at>=?"); values.append(_stamp(since))
        if until:
            clauses.append("occurred_at<=?"); values.append(_stamp(until))
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        with self._db() as db:
            total=db.execute("SELECT COUNT(*) FROM whale_events"+where,values).fetchone()[0]
            rows=db.execute("SELECT e.*, (SELECT COUNT(*) FROM whale_events repeated WHERE repeated.wallet=e.wallet AND repeated.exchange=e.exchange AND repeated.instrument=e.instrument AND repeated.event_kind=e.event_kind) AS repeat_events_count FROM whale_events e"+where.replace(" WHERE ", " WHERE e.").replace(" AND ", " AND e.")+" ORDER BY e.occurred_at DESC,e.event_id LIMIT ? OFFSET ?",
                            [*values,limit,offset]).fetchall()
        return [self._event(r) for r in rows],total

    @staticmethod
    def _event(row: sqlite3.Row) -> WhaleEvent:
        return WhaleEvent(event_id=row["event_id"],exchange=row["exchange"],event_kind=row["event_kind"],
            wallet=row["wallet"],instrument=row["instrument"],direction=row["direction"],
            executed_size=row["executed_size"],position_size=row["position_size"],position_change=row["position_change"],
            price=row["price"],notional_usd=row["notional_usd"],occurred_at=_datetime(row["occurred_at"]),
            observed_at=_datetime(row["observed_at"]),source=row["source"],source_reference=row["source_reference"],
            quality=row["quality"],alert=bool(row["alert"]),alert_reason=row["alert_reason"],
            repeat_count=row["repeat_events_count"] if "repeat_events_count" in row.keys() else row["repeat_count"],details=json.loads(row["details_json"]))

    def list_positions(self, *, exchange: str | None = None, wallet: str | None = None,
                       limit: int = 100) -> list[WhalePosition]:
        clauses=[]; values=[]
        if exchange: clauses.append("exchange=?"); values.append(exchange)
        if wallet: clauses.append("wallet=?"); values.append(wallet)
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        with self._db() as db:
            rows=db.execute("SELECT * FROM whale_positions"+where+" ORDER BY COALESCE(notional_usd,0) DESC,observed_at DESC LIMIT ?",
                            [*values,limit]).fetchall()
        return [WhalePosition(exchange=r["exchange"],wallet=r["wallet"],instrument=r["instrument"],direction=r["direction"],
            size=r["size"],entry_price=r["entry_price"],mark_price=r["mark_price"],notional_usd=r["notional_usd"],
            observed_at=_datetime(r["observed_at"]),source=r["source"],verified=True) for r in rows]

    def health(self, *, enabled: bool, notes: dict[WhaleExchange, str]) -> list[ExchangeHealth]:
        with self._db() as db:
            rows={row["exchange"]:row for row in db.execute("SELECT * FROM whale_exchange_health")}
            counts={row["exchange"]:row["n"] for row in db.execute("SELECT exchange,COUNT(*) n FROM whale_events GROUP BY exchange")}
            wallets={row["exchange"]:row["n"] for row in db.execute("SELECT exchange,COUNT(*) n FROM whale_wallets WHERE active=1 GROUP BY exchange")}
        statuses=[]
        for exchange in WhaleExchange:
            row=rows.get(exchange.value)
            availability=(row["availability"] if enabled and row else ("unavailable" if enabled else "disabled"))
            statuses.append(ExchangeHealth(exchange=exchange,enabled=enabled,
                availability=availability,last_attempt_at=_datetime(row["last_attempt_at"]) if row else None,
                last_success_at=_datetime(row["last_success_at"]) if row else None,
                last_event_at=_datetime(row["last_event_at"]) if row else None,
                event_count=counts.get(exchange.value,0),tracked_wallet_count=wallets.get(exchange.value,0),
                last_error_type=row["last_error_type"] if row else None,coverage_note=notes[exchange]))
        return statuses

    def set_cursor(self, exchange: WhaleExchange, scope: str, cursor: str | None, now: datetime):
        with self._db() as db:
            db.execute("INSERT INTO whale_cursors VALUES(?,?,?,?) ON CONFLICT(exchange,scope) DO UPDATE SET cursor=excluded.cursor,updated_at=excluded.updated_at",
                       (exchange.value,scope,cursor,_stamp(now)))

    def get_cursor(self, exchange: WhaleExchange, scope: str) -> str | None:
        with self._db() as db:
            row=db.execute("SELECT cursor FROM whale_cursors WHERE exchange=? AND scope=?",(exchange.value,scope)).fetchone()
        return row[0] if row else None

    def acquire_lease(self, owner: str, *, now: datetime, seconds: int, lease_name: str = "poll") -> int | None:
        current=now.astimezone(timezone.utc); expiry=_stamp(current+timedelta(seconds=seconds))
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT owner_id,lease_token,expires_at FROM whale_scheduler_lease WHERE lease_name=?",(lease_name,)).fetchone()
            if row and row["owner_id"]!=owner and _datetime(row["expires_at"])>current:
                db.execute("COMMIT"); return None
            token=row["lease_token"] if row and row["owner_id"]==owner and _datetime(row["expires_at"])>current else (row["lease_token"]+1 if row else 1)
            db.execute("INSERT INTO whale_scheduler_lease VALUES(?,?,?,?) ON CONFLICT(lease_name) DO UPDATE SET owner_id=excluded.owner_id,lease_token=excluded.lease_token,expires_at=excluded.expires_at",(lease_name,owner,token,expiry))
            db.execute("COMMIT"); return token

    def renew_lease(self, owner: str, token: int, *, now: datetime, seconds: int, lease_name: str = "poll") -> bool:
        with self._db() as db:
            cursor = db.execute("UPDATE whale_scheduler_lease SET expires_at=? WHERE lease_name=? AND owner_id=? AND lease_token=? AND expires_at>?",
                (_stamp(now.astimezone(timezone.utc) + timedelta(seconds=seconds)), lease_name, owner, token, _stamp(now)))
        return cursor.rowcount == 1

    def release_lease(self, owner: str, token: int, *, lease_name: str = "poll"):
        released_at = _stamp(datetime.now(timezone.utc))
        with self._db() as db:
            db.execute("UPDATE whale_scheduler_lease SET expires_at=? WHERE lease_name=? AND owner_id=? AND lease_token=?",
                       (released_at,lease_name,owner,token))
