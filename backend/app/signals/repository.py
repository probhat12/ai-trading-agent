"""Append-only signal history and transactional lifecycle/outbox storage."""
from __future__ import annotations
import json, os, sqlite3, uuid
from contextlib import contextmanager
from math import isfinite
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from app.models.market import MarketType, OHLCVCandle, timeframe_delta
from .models import Decision, LifecycleEvent, SignalCreate, SignalRecord, SignalStatus

SIGNAL_COLUMNS = "signal_id,instrument_id,symbol,market_type,direction,strategy_name,generated_at,created_at,expires_at,provider,data_sources,timeframe,data_as_of,data_age_seconds,indicators,reasons,invalidation_conditions,entry_low,entry_high,stop_loss,target1,target2,risk_per_unit,reward_risk,target2_reward_risk,target3,target3_reward_risk,stop_explanation,market_regime,risk_profile"
def _dt(value: datetime) -> str: return value.astimezone(timezone.utc).isoformat()
def _parse_dt(value: str) -> datetime: return datetime.fromisoformat(value).astimezone(timezone.utc)
def _json(value: Any) -> str: return json.dumps(value, separators=(",",":"), sort_keys=True, allow_nan=False, default=lambda x: x.isoformat() if isinstance(x, datetime) else str(x))
def _dict(value: str): return json.loads(value) if value else {}
def _dict_or_none(value: str | None): return json.loads(value) if value else None

class ActiveSignalConflict(ValueError):
    """Raised when a new actionable setup conflicts with an active setup."""

    def __init__(self, existing_signal_id: str, symbol: str, market_type: str):
        self.existing_signal_id = existing_signal_id
        self.symbol = symbol
        self.market_type = market_type
        super().__init__(f"active setup already exists for {market_type}:{symbol} ({existing_signal_id})")


class SignalRepository:
    def __init__(self, database_path: str | Path | None = None):
        raw = str(database_path or os.getenv("SIGNAL_DB_PATH", "data/signals.sqlite3"))
        self.path = raw
        if raw != ":memory:": Path(raw).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _db(self):
        connection=sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory=sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self):
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
            CREATE TABLE IF NOT EXISTS signals(
              signal_id TEXT PRIMARY KEY, instrument_id TEXT NOT NULL, symbol TEXT NOT NULL,
              market_type TEXT NOT NULL, direction TEXT NOT NULL, strategy_name TEXT NOT NULL,
              generated_at TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
              provider TEXT NOT NULL, data_sources TEXT NOT NULL, timeframe TEXT NOT NULL,
              data_as_of TEXT NOT NULL, data_age_seconds TEXT NOT NULL, indicators TEXT NOT NULL,
              reasons TEXT NOT NULL, invalidation_conditions TEXT NOT NULL,
              entry_low REAL, entry_high REAL, stop_loss REAL, target1 REAL, target2 REAL,
              risk_per_unit REAL, reward_risk REAL, target2_reward_risk REAL,
              target3 REAL, target3_reward_risk REAL, stop_explanation TEXT,
              market_regime TEXT, risk_profile TEXT
            );
            CREATE TABLE IF NOT EXISTS signal_lifecycle(
              signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id), status TEXT NOT NULL,
              updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signal_events(
              event_id TEXT PRIMARY KEY, signal_id TEXT NOT NULL REFERENCES signals(signal_id),
              event_type TEXT NOT NULL, occurred_at TEXT NOT NULL, candle_key TEXT,
              dedupe_key TEXT NOT NULL, details TEXT NOT NULL, UNIQUE(signal_id,dedupe_key)
            );
            CREATE TABLE IF NOT EXISTS notification_settings(
              setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS notification_outbox(
              notification_id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE,
              signal_id TEXT REFERENCES signals(signal_id), event_id TEXT,
              notification_type TEXT NOT NULL, message TEXT NOT NULL,
              status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              created_at TEXT NOT NULL, sent_at TEXT, last_error TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_signals_created ON signals(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_signals_filter ON signals(direction,market_type,symbol);
            CREATE INDEX IF NOT EXISTS idx_lifecycle_status ON signal_lifecycle(status,updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_events_signal ON signal_events(signal_id,occurred_at);
            CREATE INDEX IF NOT EXISTS idx_outbox_pending ON notification_outbox(status,created_at);
            CREATE TABLE IF NOT EXISTS market_status(
              source TEXT NOT NULL,symbol TEXT NOT NULL,market_type TEXT NOT NULL,timeframe TEXT NOT NULL,
              availability TEXT NOT NULL,as_of TEXT,received_at TEXT,reason TEXT,updated_at TEXT NOT NULL,
              PRIMARY KEY(source,symbol,market_type,timeframe)
            );
            CREATE TABLE IF NOT EXISTS signal_generation_keys(
              dedupe_key TEXT PRIMARY KEY, signal_id TEXT NOT NULL UNIQUE REFERENCES signals(signal_id)
            );
            CREATE TABLE IF NOT EXISTS signal_publications(
              signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id),
              provider TEXT NOT NULL, quote_price REAL, quote_timestamp TEXT,
              quote_received_at TEXT, quote_age_seconds REAL, entry_status TEXT NOT NULL,
              actionable INTEGER NOT NULL, reason TEXT, checked_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signal_creation_checks(
              signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id),
              evaluated_at TEXT NOT NULL, method TEXT NOT NULL, detail TEXT
            );
            CREATE TABLE IF NOT EXISTS scheduler_leases(
              lease_name TEXT PRIMARY KEY, owner_id TEXT NOT NULL, expires_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS scan_diagnostics(
              scan_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, completed_at TEXT NOT NULL,
              attempted INTEGER NOT NULL, assets_scanned INTEGER NOT NULL,
              actionable INTEGER NOT NULL, rejected INTEGER NOT NULL,
              unavailable INTEGER NOT NULL, condition_stats TEXT NOT NULL,
              discovered INTEGER NOT NULL DEFAULT 0, supported INTEGER NOT NULL DEFAULT 0,
              skipped INTEGER NOT NULL DEFAULT 0, failed INTEGER NOT NULL DEFAULT 0,
              skipped_details TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_scan_diagnostics_completed ON scan_diagnostics(completed_at DESC);
            -- Per-asset results of the most recent scan cycle. Only the latest
            -- cycle is retained so a 300-second loop cannot grow this table.
            CREATE TABLE IF NOT EXISTS scan_results(
              scan_id TEXT NOT NULL, scanned_at TEXT NOT NULL, symbol TEXT NOT NULL,
              market_type TEXT NOT NULL, asset_class TEXT NOT NULL, status TEXT NOT NULL,
              direction TEXT, failed_condition TEXT, reason TEXT,
              PRIMARY KEY(scan_id, symbol, market_type)
            );
            CREATE INDEX IF NOT EXISTS idx_scan_results_scan ON scan_results(scan_id,symbol);
            CREATE TRIGGER IF NOT EXISTS signals_no_update BEFORE UPDATE ON signals BEGIN SELECT RAISE(ABORT,'signal history is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS signals_no_delete BEFORE DELETE ON signals BEGIN SELECT RAISE(ABORT,'signal history is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON signal_events BEGIN SELECT RAISE(ABORT,'signal events are append-only'); END;
            CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON signal_events BEGIN SELECT RAISE(ABORT,'signal events are append-only'); END;
            INSERT OR IGNORE INTO notification_settings(setting_key,setting_value) VALUES('enabled','false'),('wait_enabled','false');
            """)
            # Additive migration for databases created before coverage fields existed.
            existing = {row[1] for row in db.execute("PRAGMA table_info(scan_diagnostics)")}
            for column in ("discovered", "supported", "skipped", "failed"):
                if column not in existing:
                    db.execute(f"ALTER TABLE scan_diagnostics ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            if "skipped_details" not in existing:
                db.execute("ALTER TABLE scan_diagnostics ADD COLUMN skipped_details TEXT NOT NULL DEFAULT '[]'")
            # Additive migration: events now keep the market time and the time
            # this process detected the event as separate values. Existing rows
            # keep NULL detection time and are never rewritten.
            event_columns = {row[1] for row in db.execute("PRAGMA table_info(signal_events)")}
            if "detected_at" not in event_columns:
                db.execute("ALTER TABLE signal_events ADD COLUMN detected_at TEXT")
            # Additive migration: risk-management fields. Older signal rows keep
            # NULL values and stay readable; new rows carry the full risk view.
            signal_columns = {row[1] for row in db.execute("PRAGMA table_info(signals)")}
            for column, kind in (("target3", "REAL"), ("target3_reward_risk", "REAL"),
                                 ("stop_explanation", "TEXT"), ("market_regime", "TEXT"),
                                 ("risk_profile", "TEXT")):
                if column not in signal_columns:
                    db.execute(f"ALTER TABLE signals ADD COLUMN {column} {kind}")
            if os.getenv("TELEGRAM_NOTIFICATIONS_ENABLED", "false").casefold() == "true":
                db.execute("INSERT OR IGNORE INTO notification_settings VALUES('enabled','true')")
            # A process may have stopped after Telegram accepted a request but
            # before the response was recorded. Never replay ambiguous sends.
            db.execute("UPDATE notification_outbox SET status='unknown',last_error='delivery outcome unknown after restart' WHERE status='sending'")

    def signal_for_dedupe_key(self, dedupe_key: str) -> SignalRecord | None:
        """Return the signal already stored for this per-candle dedupe key."""
        with self._db() as db:
            row=db.execute("SELECT signal_id FROM signal_generation_keys WHERE dedupe_key=?",(dedupe_key,)).fetchone()
            return self.get_signal(row["signal_id"]) if row else None

    def active_setup_for(self, symbol: str, market_type: MarketType | str, *, now: datetime | None=None, instrument_id: str | None=None) -> SignalRecord | None:
        """Return the active, unexpired LONG/SHORT setup for this market identity."""
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        market=market_type.value if hasattr(market_type,"value") else str(market_type)
        with self._db() as db:
            clauses=["s.symbol=?","s.market_type=?","l.status='active'","s.expires_at>?","s.direction IN ('LONG','SHORT')"]
            args=[symbol,market,_dt(current)]
            if instrument_id:
                clauses.append("s.instrument_id=?")
                args.append(instrument_id)
            row=db.execute("SELECT s.* FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE "+" AND ".join(clauses)+" ORDER BY s.created_at DESC LIMIT 1",args).fetchone()
            return self._record(db,row) if row else None

    def create_signal(self, request: SignalCreate, *, now: datetime | None=None, dedupe_key: str | None=None, require_no_active: bool = False) -> SignalRecord:
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        signal_id=str(uuid.uuid4()); expires=request.expires_at or (request.generated_at+timedelta(days=7))
        sources=request.data_sources
        provider=next(iter(set(sources.values()))) if len(set(sources.values()))==1 and sources else ("mixed" if sources else "unknown")
        instrument_id=request.instrument_id or f"{request.market_type.value}:{request.symbol}"
        values=(signal_id,instrument_id,request.symbol,request.market_type.value,request.direction.value,request.strategy_name,_dt(request.generated_at),_dt(current),_dt(expires),provider,_json(sources),request.timeframe,_json(request.data_as_of),_json(request.data_age_seconds),_json(request.indicators),_json(request.reasons),_json(request.invalidation_conditions),request.entry_low,request.entry_high,request.stop_loss,request.target1,request.target2,request.risk_per_unit,request.reward_risk,request.target2_reward_risk,request.target3,request.target3_reward_risk,request.stop_explanation,request.market_regime,_json(request.risk_profile) if request.risk_profile is not None else None)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if dedupe_key is not None:
                existing=db.execute("SELECT signal_id FROM signal_generation_keys WHERE dedupe_key=?",(dedupe_key,)).fetchone()
                if existing:
                    db.execute("COMMIT")
                    return self.get_signal(existing["signal_id"])
            # Concurrency-safe active-setup guard: BEGIN IMMEDIATE serializes
            # writers, so two processes cannot both publish the same symbol.
            if require_no_active and request.direction in (Decision.LONG, Decision.SHORT):
                active=db.execute(
                    "SELECT s.signal_id FROM signals s JOIN signal_lifecycle l USING(signal_id) "
                    "WHERE s.symbol=? AND s.market_type=? AND s.direction IN ('LONG','SHORT') "
                    "AND l.status='active' AND s.expires_at>? ORDER BY s.created_at DESC LIMIT 1",
                    (request.symbol,request.market_type.value,_dt(current))).fetchone()
                if active:
                    db.execute("ROLLBACK")
                    raise ActiveSignalConflict(active["signal_id"],request.symbol,request.market_type.value)
            db.execute(f"INSERT INTO signals({SIGNAL_COLUMNS}) VALUES({','.join('?' for _ in values)})",values)
            if dedupe_key is not None:
                db.execute("INSERT INTO signal_generation_keys VALUES(?,?)",(dedupe_key,signal_id))
            db.execute("INSERT INTO signal_lifecycle VALUES(?,?,?)",(signal_id,SignalStatus.ACTIVE.value,_dt(current)))
            event_id=str(uuid.uuid4())
            db.execute("INSERT INTO signal_events(event_id,signal_id,event_type,occurred_at,detected_at,candle_key,dedupe_key,details) VALUES(?,?,?,?,?,?,?,?)",(event_id,signal_id,"created",_dt(current),_dt(current),None,"created",_json({"direction":request.direction.value})))
            self._enqueue(db,signal_id,event_id,"created",{},current)
            db.execute("COMMIT")
        return self.get_signal(signal_id)

    def active_signals(self):
        with self._db() as db:
            rows=db.execute("SELECT s.* FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE l.status='active' ORDER BY s.created_at").fetchall()
            return [self._record(db,row) for row in rows]

    def acquire_scheduler_lease(self, owner_id: str, *, now: datetime | None=None, lease_seconds: int=180) -> bool:
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        expires=current+timedelta(seconds=lease_seconds)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT owner_id,expires_at FROM scheduler_leases WHERE lease_name='signal-scheduler'").fetchone()
            if row and row["owner_id"]!=owner_id and _parse_dt(row["expires_at"])>current:
                db.execute("COMMIT"); return False
            db.execute("INSERT INTO scheduler_leases VALUES('signal-scheduler',?,?) ON CONFLICT(lease_name) DO UPDATE SET owner_id=excluded.owner_id,expires_at=excluded.expires_at",(owner_id,_dt(expires)))
            db.execute("COMMIT"); return True

    def release_scheduler_lease(self, owner_id: str):
        with self._db() as db:
            db.execute("DELETE FROM scheduler_leases WHERE lease_name='signal-scheduler' AND owner_id=?",(owner_id,))

    def _record(self, db, row):
        status=db.execute("SELECT status,updated_at FROM signal_lifecycle WHERE signal_id=?",(row["signal_id"],)).fetchone()
        return SignalRecord(signal_id=row["signal_id"],instrument_id=row["instrument_id"],symbol=row["symbol"],market_type=row["market_type"],direction=row["direction"],strategy_name=row["strategy_name"],generated_at=_parse_dt(row["generated_at"]),created_at=_parse_dt(row["created_at"]),expires_at=_parse_dt(row["expires_at"]),status=status["status"],status_updated_at=_parse_dt(status["updated_at"]),provider=row["provider"],data_sources=_dict(row["data_sources"]),timeframe=row["timeframe"],data_as_of={k:_parse_dt(v) for k,v in _dict(row["data_as_of"]).items()},data_age_seconds=_dict(row["data_age_seconds"]),indicators=_dict(row["indicators"]),reasons=tuple(_dict(row["reasons"])),invalidation_conditions=tuple(_dict(row["invalidation_conditions"])),entry_low=row["entry_low"],entry_high=row["entry_high"],stop_loss=row["stop_loss"],target1=row["target1"],target2=row["target2"],risk_per_unit=row["risk_per_unit"],reward_risk=row["reward_risk"],target2_reward_risk=row["target2_reward_risk"],target3=row["target3"],target3_reward_risk=row["target3_reward_risk"],stop_explanation=row["stop_explanation"],market_regime=row["market_regime"],risk_profile=_dict_or_none(row["risk_profile"]))

    def get_signal(self, signal_id: str) -> SignalRecord | None:
        with self._db() as db:
            row=db.execute("SELECT * FROM signals WHERE signal_id=?",(signal_id,)).fetchone()
            return self._record(db,row) if row else None

    def list_signals(self, *, offset=0,limit=50,direction=None,status=None,symbol=None,market_type=None,since=None,until=None,actionable_only=True,expires_after=None,live_only=False,historical_only=False):
        clauses=[]; args=[]
        now=datetime.now(timezone.utc)
        if live_only:
            clauses.append("l.status='active' AND s.expires_at>?"); args.append(_dt(now))
        if historical_only:
            clauses.append("(l.status!='active' OR s.expires_at<=?)"); args.append(_dt(now))
        direction_value = direction.value if hasattr(direction,"value") else direction
        if direction_value: clauses.append("s.direction=?");args.append(direction_value)
        # The main feed shows only qualified LONG/SHORT setups with a complete
        # risk plan. WAIT rows remain queryable by asking for direction=WAIT.
        if not direction_value and actionable_only:
            clauses.append("s.direction IN ('LONG','SHORT')")
        if direction_value in ("LONG", "SHORT") or (direction_value is None and actionable_only):
            # Require a complete, valid risk plan before a setup is displayable.
            clauses.append("(s.entry_low IS NOT NULL AND s.entry_high IS NOT NULL AND s.stop_loss IS NOT NULL AND s.target1 IS NOT NULL AND s.target2 IS NOT NULL AND s.risk_per_unit IS NOT NULL AND s.risk_per_unit > 0 AND s.reward_risk IS NOT NULL AND s.reward_risk > 0)")
        if status: clauses.append("l.status=?");args.append(status.value if hasattr(status,"value") else status)
        if symbol: clauses.append("s.symbol=?");args.append(symbol)
        if market_type: clauses.append("s.market_type=?");args.append(market_type.value if hasattr(market_type,"value") else market_type)
        if since: clauses.append("s.created_at>=?");args.append(_dt(since))
        if until: clauses.append("s.created_at<?");args.append(_dt(until))
        # A setup whose validity window has elapsed is history, not a live feed item.
        if expires_after: clauses.append("s.expires_at>?");args.append(_dt(expires_after))
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        with self._db() as db:
            rows=db.execute(f"SELECT s.* FROM signals s JOIN signal_lifecycle l USING(signal_id){where} ORDER BY s.created_at DESC LIMIT ? OFFSET ?",(*args,limit,offset)).fetchall()
            total=db.execute(f"SELECT COUNT(*) FROM signals s JOIN signal_lifecycle l USING(signal_id){where}",args).fetchone()[0]
            return [self._record(db,row) for row in rows],total

    def events(self,signal_id):
        with self._db() as db:
            rows=db.execute("SELECT * FROM signal_events WHERE signal_id=? ORDER BY occurred_at,event_id",(signal_id,)).fetchall()
            return [LifecycleEvent(event_id=r["event_id"],signal_id=signal_id,event_type=r["event_type"],occurred_at=_parse_dt(r["occurred_at"]),detected_at=_parse_dt(r["detected_at"]) if r["detected_at"] else None,candle_key=r["candle_key"],details=_dict(r["details"])) for r in rows]

    def record_publication(self,signal_id,*,provider,quote_price,quote_timestamp,quote_received_at,quote_age_seconds,entry_status,actionable,reason,checked_at):
        """Store the live-quote check that authorised publishing an actionable signal."""
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO signal_publications VALUES(?,?,?,?,?,?,?,?,?,?)",
                (signal_id,provider,quote_price,_dt(quote_timestamp) if quote_timestamp else None,
                 _dt(quote_received_at) if quote_received_at else None,quote_age_seconds,entry_status,
                 int(bool(actionable)),reason,_dt(checked_at)))

    def publication(self,signal_id):
        with self._db() as db:
            row=db.execute("SELECT * FROM signal_publications WHERE signal_id=?",(signal_id,)).fetchone()
        if row is None: return None
        return {"provider":row["provider"],"quote_price":row["quote_price"],
                "quote_timestamp":row["quote_timestamp"],"quote_received_at":row["quote_received_at"],
                "quote_age_seconds":row["quote_age_seconds"],"entry_status":row["entry_status"],
                "actionable":bool(row["actionable"]),"reason":row["reason"],"checked_at":row["checked_at"]}

    def creation_candle_checked(self,signal_id) -> bool:
        with self._db() as db:
            return db.execute("SELECT 1 FROM signal_creation_checks WHERE signal_id=?",(signal_id,)).fetchone() is not None

    def mark_creation_candle_checked(self,signal_id,*,now=None,method,detail=None):
        """Record that the post-publication remainder of the creation bar was handled."""
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._db() as db:
            db.execute("INSERT OR IGNORE INTO signal_creation_checks VALUES(?,?,?,?)",
                (signal_id,_dt(current),method,detail))

    def set_notification_settings(self, *, enabled: bool | None=None, wait_enabled: bool | None=None):
        with self._db() as db:
            if enabled is not None:
                db.execute("INSERT INTO notification_settings VALUES('enabled',?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",(str(enabled).lower(),))
                if not enabled: db.execute("UPDATE notification_outbox SET status='suppressed',last_error='notifications disabled by setting' WHERE status='pending'")
            if wait_enabled is not None:
                db.execute("INSERT INTO notification_settings VALUES('wait_enabled',?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",(str(wait_enabled).lower(),))
                if not wait_enabled: db.execute("UPDATE notification_outbox SET status='suppressed',last_error='WAIT notifications disabled by setting' WHERE status='pending' AND signal_id IN (SELECT signal_id FROM signals WHERE direction='WAIT')")
            rows=dict(db.execute("SELECT setting_key,setting_value FROM notification_settings").fetchall())
        return {k:v=="true" for k,v in rows.items()}

    def notification_settings(self):
        with self._db() as db: rows=dict(db.execute("SELECT setting_key,setting_value FROM notification_settings").fetchall())
        return {k:v=="true" for k,v in rows.items()}

    def record_scan_diagnostics(self, *, started_at, completed_at, attempted, assets_scanned, actionable, rejected, unavailable, condition_stats, discovered=0, supported=0, skipped=0, failed=0, skipped_details=(), keep=200):
        """Store one aggregate scan snapshot; WAIT evaluations never become signals.

        Returns the scan identifier so the per-asset rows of the same cycle can
        be stored against it.
        """
        scan_id=str(uuid.uuid4())
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO scan_diagnostics("
                       "scan_id,started_at,completed_at,attempted,assets_scanned,actionable,rejected,unavailable,"
                       "condition_stats,discovered,supported,skipped,failed,skipped_details) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (scan_id,_dt(started_at),_dt(completed_at),int(attempted),int(assets_scanned),int(actionable),int(rejected),int(unavailable),_json(condition_stats),int(discovered),int(supported),int(skipped),int(failed),_json(list(skipped_details))))
            if keep > 0:
                db.execute("DELETE FROM scan_diagnostics WHERE scan_id NOT IN (SELECT scan_id FROM scan_diagnostics ORDER BY completed_at DESC LIMIT ?)",(int(keep),))
        return scan_id

    def latest_scan_diagnostics(self):
        with self._db() as db:
            row=db.execute("SELECT * FROM scan_diagnostics ORDER BY completed_at DESC LIMIT 1").fetchone()
        if row is None: return None
        return {"started_at":row["started_at"],"completed_at":row["completed_at"],
                "attempted":row["attempted"],"assets_scanned":row["assets_scanned"],
                "actionable":row["actionable"],"rejected_candidates":row["rejected"],
                "unavailable_assets":row["unavailable"],"condition_stats":_dict(row["condition_stats"]),
                "discovered":row["discovered"],"supported":row["supported"],
                "skipped_assets":row["skipped"],"failed_assets":row["failed"],
                "skipped_details":_dict(row["skipped_details"]) if row["skipped_details"] else []}

    def replace_scan_results(self, *, scan_id: str, scanned_at: datetime, rows):
        """Replace the retained per-asset scan snapshot with the newest cycle.

        Only the latest cycle is kept; the aggregate history lives in
        ``scan_diagnostics``. Rows describe what the scanner saw, not a signal.
        """
        payload=[]
        for row in rows:
            symbol=str(row["symbol"])
            market=row["market_type"]
            market=market.value if hasattr(market,"value") else str(market)
            payload.append((str(scan_id),_dt(scanned_at),symbol,market,
                            str(row.get("asset_class") or market),str(row["status"]),
                            row.get("direction"),row.get("failed_condition"),
                            (str(row["reason"])[:400] if row.get("reason") else None)))
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM scan_results")
            db.executemany("INSERT OR REPLACE INTO scan_results VALUES(?,?,?,?,?,?,?,?,?)",payload)
            db.execute("COMMIT")

    def latest_scan_results(self):
        """Per-asset rows of the retained cycle, plus the cycle it belongs to."""
        with self._db() as db:
            rows=db.execute("SELECT * FROM scan_results ORDER BY symbol").fetchall()
        if not rows: return None
        return {"scan_id":rows[0]["scan_id"],"scanned_at":rows[0]["scanned_at"],
                "items":[{"symbol":r["symbol"],"market_type":r["market_type"],
                          "asset_class":r["asset_class"],"status":r["status"],
                          "direction":r["direction"],"failed_condition":r["failed_condition"],
                          "reason":r["reason"]} for r in rows]}

    def record_market_status(self, *, source,symbol,market_type,timeframe,availability,as_of=None,received_at=None,reason=None,now=None):
        current=_dt(now or datetime.now(timezone.utc))
        with self._db() as db:
            db.execute("INSERT INTO market_status VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(source,symbol,market_type,timeframe) DO UPDATE SET availability=excluded.availability,as_of=excluded.as_of,received_at=excluded.received_at,reason=excluded.reason,updated_at=excluded.updated_at",(source,symbol,market_type.value if hasattr(market_type,"value") else market_type,timeframe,availability,_dt(as_of) if as_of else None,_dt(received_at) if received_at else None,reason,current))

    def market_status(self, *, source=None,symbol=None,now=None):
        clauses=[];args=[]
        if source: clauses.append("source=?");args.append(source)
        if symbol: clauses.append("symbol=?");args.append(symbol)
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        current=now or datetime.now(timezone.utc)
        with self._db() as db:
            rows=[dict(r) for r in db.execute("SELECT * FROM market_status"+where+" ORDER BY updated_at DESC",args).fetchall()]
        age_by_timeframe={"5m":timedelta(minutes=15),"15m":timedelta(minutes=45),"1h":timedelta(hours=3)}
        for row in rows:
            as_of=_parse_dt(row["as_of"]) if row.get("as_of") else None
            received=_parse_dt(row["received_at"]) if row.get("received_at") else None
            row["freshness_seconds"]=(current-as_of).total_seconds() if as_of else None
            row["received_age_seconds"]=(current-received).total_seconds() if received else None
            threshold=age_by_timeframe.get(row["timeframe"],timedelta(minutes=45))
            if row["availability"]=="available" and ((as_of and (as_of>current or current-as_of>threshold)) or (received and (received>current or current-received>threshold))):
                row["availability"]="stale"
                row["reason"]="latest completed candle or receipt timestamp exceeded the freshness threshold"
        return rows

    def expire_due(self, *, now=None):
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc); changed=[]
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows=db.execute("SELECT s.signal_id,s.expires_at FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE l.status='active' AND s.expires_at<=?",(_dt(current),)).fetchall()
            for row in rows:
                expiry=_parse_dt(row["expires_at"])
                self._transition(db,row["signal_id"],SignalStatus.EXPIRED,expiry,"expired",None,{"reason":"signal expiry time elapsed"},detected_at=current)
                changed.append(row["signal_id"])
            db.execute("COMMIT")
        return changed

    def invalidate(self,signal_id,reason,*,now=None):
        if not reason.strip(): raise ValueError("invalidation reason is required")
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT status FROM signal_lifecycle WHERE signal_id=?",(signal_id,)).fetchone()
            if not row: db.execute("ROLLBACK");return None
            if row["status"]!="active": db.execute("COMMIT");return self.get_signal(signal_id)
            self._transition(db,signal_id,SignalStatus.INVALIDATED,current,"invalidated",None,{"reason":reason},detected_at=current)
            db.execute("COMMIT")
        return self.get_signal(signal_id)

    def _transition(self,db,signal_id,status,when,event_type,candle_key,details,detected_at=None):
        dedupe=f"{event_type}:{candle_key or _dt(when)}"
        event_id=str(uuid.uuid4())
        detected=detected_at or datetime.now(timezone.utc)
        inserted=db.execute("INSERT OR IGNORE INTO signal_events(event_id,signal_id,event_type,occurred_at,detected_at,candle_key,dedupe_key,details) VALUES(?,?,?,?,?,?,?,?)",(event_id,signal_id,event_type,_dt(when),_dt(detected),candle_key,dedupe,_json(details))).rowcount
        if inserted:
            db.execute("UPDATE signal_lifecycle SET status=?,updated_at=? WHERE signal_id=?",(status.value,_dt(when),signal_id))
            self._enqueue(db,signal_id,event_id,event_type,details,when)

    def evaluate_candle(self,signal_id: str,candle: OHLCVCandle,*,now=None,max_age=timedelta(minutes=45),replay_verified=False):
        """Apply the published stop/target rules to one completed 15m bar.

        The stop is a touch rule: a LONG is stopped out when the completed bar's
        low is at or below the stop; a SHORT when its high is at or above it.
        The bar does not need to close beyond the level.
        """
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        signal=self.get_signal(signal_id)
        if signal is None or signal.status != SignalStatus.ACTIVE: return signal
        # Reject untrusted, unfinished, future, mismatched, and stale bars before DB state changes.
        reject_reason=None
        if not candle.is_closed: reject_reason="unfinished candle"
        elif int(candle.open_time.timestamp()) % int(timeframe_delta("15m").total_seconds()): reject_reason="misaligned candle boundary"
        elif candle.received_at>current or candle.close_time>current: reject_reason="future candle timestamp"
        elif (current-candle.close_time>max_age and not replay_verified) or current-candle.received_at>max_age: reject_reason="stale candle"
        elif candle.symbol!=signal.symbol or candle.market_type!=signal.market_type or candle.timeframe!="15m": reject_reason="instrument or timeframe mismatch"
        elif candle.source!=signal.data_sources.get("15m"): reject_reason="provider mismatch"
        elif candle.open_time < signal.created_at: reject_reason="candle overlaps signal creation time"
        if reject_reason:
            self.record_market_status(source=candle.source,symbol=candle.symbol,market_type=candle.market_type,timeframe=candle.timeframe,availability="stale" if "stale" in reject_reason else "unavailable",as_of=candle.close_time,received_at=candle.received_at,reason=reject_reason,now=current)
            return signal
        self.record_market_status(source=candle.source,symbol=candle.symbol,market_type=candle.market_type,timeframe=candle.timeframe,availability="available",as_of=candle.close_time,received_at=candle.received_at,now=current)
        candle_key=f"{candle.source}|{candle.symbol}|{candle.timeframe}|{_dt(candle.open_time)}"
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT s.*,l.status FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE s.signal_id=?",(signal_id,)).fetchone()
            if not row or row["status"]!="active" or row["direction"]==Decision.WAIT.value:
                db.execute("COMMIT");return self.get_signal(signal_id)
            if _dt(candle.close_time)>row["expires_at"]:
                self._transition(db,signal_id,SignalStatus.EXPIRED,_parse_dt(row["expires_at"]),"expired",candle_key,{"reason":"candle is after signal expiry"},detected_at=current)
            else:
                self._apply_outcome(db,signal_id,row,low=candle.low,high=candle.high,close=candle.close,
                                    when=candle.close_time,candle_key=candle_key,detected_at=current)
            db.execute("COMMIT")
        return self.get_signal(signal_id)

    def evaluate_partial_window(self,signal_id,*,low,high,close,observed_from,close_time,source,now=None):
        """Evaluate the post-publication minutes of the signal's creation bar.

        The 15m feed only exposes completed bars, so the bar that was still
        forming when the signal was published is skipped by ``evaluate_candle``.
        This method applies the identical stop/target rules to the aggregated
        part of that bar that traded *after* ``signal.created_at``. It refuses
        any window that starts before publication, so no pre-publication price
        can influence the lifecycle.
        """
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        signal=self.get_signal(signal_id)
        if signal is None or signal.status != SignalStatus.ACTIVE: return signal
        window_start=_parse_dt(observed_from) if isinstance(observed_from,str) else observed_from.astimezone(timezone.utc)
        window_end=_parse_dt(close_time) if isinstance(close_time,str) else close_time.astimezone(timezone.utc)
        if window_start < signal.created_at: return signal
        if window_end <= window_start or window_end > current: return signal
        if window_end - window_start > timeframe_delta("15m"): return signal
        if source != signal.data_sources.get("15m"): return signal
        values=(float(low),float(high),float(close))
        if not all(isfinite(value) for value in values) or values[0] > values[1]: return signal
        bar_start=window_end-timeframe_delta("15m")
        candle_key=f"{source}|{signal.symbol}|15m|{_dt(bar_start)}"
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT s.*,l.status FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE s.signal_id=?",(signal_id,)).fetchone()
            if not row or row["status"]!="active" or row["direction"]==Decision.WAIT.value:
                db.execute("COMMIT");return self.get_signal(signal_id)
            if _dt(window_end)>row["expires_at"]:
                self._transition(db,signal_id,SignalStatus.EXPIRED,_parse_dt(row["expires_at"]),"expired",candle_key,{"reason":"post-publication window is after signal expiry"},detected_at=current)
            else:
                self._apply_outcome(db,signal_id,row,low=low,high=high,close=close,when=window_end,
                                    candle_key=candle_key,detected_at=current,
                                    extra={"partial_creation_bar":True,"observed_from":_dt(window_start)})
            db.execute("COMMIT")
        return self.get_signal(signal_id)

    def _apply_outcome(self,db,signal_id,row,*,low,high,close,when,candle_key,detected_at,extra=None):
        """Shared stop/target decision so both bar and partial-window paths agree."""
        direction=row["direction"]; stop=row["stop_loss"]; target=row["target1"]
        stop_hit=(float(low)<=stop) if direction==Decision.LONG.value else (float(high)>=stop)
        target_hit=(float(high)>=target) if direction==Decision.LONG.value else (float(low)<=target)
        trigger_rule="completed_15m_low_at_or_below_stop" if direction==Decision.LONG.value else "completed_15m_high_at_or_above_stop"
        observed={"candle_low":float(low),"candle_high":float(high),"candle_close":float(close),
                  "trigger_rule":trigger_rule,"partial_creation_bar":False}
        observed.update(extra or {})
        if stop_hit:
            self._transition(db,signal_id,SignalStatus.STOPPED_OUT,when,"stopped_out",candle_key,{"stop_loss":stop,"target1_also_touched":bool(target_hit),"conservative_same_candle_rule":bool(target_hit),**observed},detected_at=detected_at)
        elif target_hit:
            self._transition(db,signal_id,SignalStatus.TARGET_REACHED,when,"target_reached",candle_key,{"target":target,**observed},detected_at=detected_at)

    def _enqueue(self,db,signal_id,event_id,event_type,details,when):
        prefs=dict(db.execute("SELECT setting_key,setting_value FROM notification_settings").fetchall())
        if prefs.get("enabled")!="true": return
        row=db.execute("SELECT direction,symbol,instrument_id FROM signals WHERE signal_id=?",(signal_id,)).fetchone()
        if event_type=="created" and row["direction"]=="WAIT" and prefs.get("wait_enabled")!="true": return
        from app.notifications.telegram import format_notification
        message=format_notification(event_type=event_type,symbol=row["symbol"],direction=row["direction"],details=details)
        key=f"signal:{signal_id}:{event_type}:{details.get('candle_key','')}"
        db.execute("INSERT OR IGNORE INTO notification_outbox(notification_id,dedupe_key,signal_id,event_id,notification_type,message,status,created_at) VALUES(?,?,?,?,?,?,?,?)",(str(uuid.uuid4()),key,signal_id,event_id,event_type,message,"pending",_dt(when)))

    def notification_claim(self,limit=20):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows=db.execute("SELECT notification_id,message FROM notification_outbox WHERE status='pending' ORDER BY created_at LIMIT ?",(limit,)).fetchall()
            for row in rows: db.execute("UPDATE notification_outbox SET status='sending',attempts=attempts+1 WHERE notification_id=? AND status='pending'",(row["notification_id"],))
            db.execute("COMMIT")
            return [dict(r) for r in rows]

    def notification_finish(self,notification_id,*,success,error=None,now=None):
        status="sent" if success else "failed"
        with self._db() as db: db.execute("UPDATE notification_outbox SET status=?,sent_at=?,last_error=? WHERE notification_id=? AND status='sending'",(status,_dt(now or datetime.now(timezone.utc)) if success else None,error,notification_id))

    def notification_list(self, *, status=None, limit=50, offset=0):
        with self._db() as db:
            if status:
                rows=db.execute("SELECT notification_id,signal_id,notification_type,status,attempts,created_at,sent_at,last_error FROM notification_outbox WHERE status=? ORDER BY created_at DESC LIMIT ? OFFSET ?",(status,limit,offset)).fetchall()
                total=db.execute("SELECT COUNT(*) FROM notification_outbox WHERE status=?",(status,)).fetchone()[0]
            else:
                rows=db.execute("SELECT notification_id,signal_id,notification_type,status,attempts,created_at,sent_at,last_error FROM notification_outbox ORDER BY created_at DESC LIMIT ? OFFSET ?",(limit,offset)).fetchall()
                total=db.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0]
            return [dict(row) for row in rows],total

    def queue_daily_summary(self,*,date_key,summary,now=None):
        current=now or datetime.now(timezone.utc)
        message=f"Daily signal summary ({date_key} UTC): LONG {summary.get('LONG',0)}, SHORT {summary.get('SHORT',0)}, WAIT {summary.get('WAIT',0)}; active {summary.get('active',0)}, target reached {summary.get('target_reached',0)}, stopped {summary.get('stopped_out',0)}, invalidated {summary.get('invalidated',0)}, expired {summary.get('expired',0)}."
        with self._db() as db:
            prefs=dict(db.execute("SELECT setting_key,setting_value FROM notification_settings").fetchall())
            if prefs.get("enabled")!="true": return False
            return db.execute("INSERT OR IGNORE INTO notification_outbox(notification_id,dedupe_key,notification_type,message,status,created_at) VALUES(?,?,?,?,?,?)",(str(uuid.uuid4()),f"daily:{date_key}","daily_summary",message,"pending",_dt(current))).rowcount==1

    def summary(self,date_key):
        start=datetime.fromisoformat(date_key).replace(tzinfo=timezone.utc);end=start+timedelta(days=1)
        with self._db() as db:
            decisions={r[0]:r[1] for r in db.execute("SELECT direction,COUNT(*) FROM signals WHERE created_at>=? AND created_at<? GROUP BY direction",(_dt(start),_dt(end)))}
            statuses={r[0]:r[1] for r in db.execute("SELECT l.status,COUNT(*) FROM signal_lifecycle l JOIN signals s USING(signal_id) WHERE s.created_at>=? AND s.created_at<? GROUP BY l.status",(_dt(start),_dt(end)))}
        return {**{x:decisions.get(x,0) for x in ("LONG","SHORT","WAIT")},**{x:statuses.get(x,0) for x in ("active","target_reached","stopped_out","invalidated","expired")}}
