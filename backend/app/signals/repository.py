"""Append-only signal history and transactional lifecycle/outbox storage."""
from __future__ import annotations
import json, os, sqlite3, uuid
from contextlib import contextmanager
from math import isfinite
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from app.models.market import MarketType, OHLCVCandle, timeframe_delta
from . import analytics as analytics_module
from . import excursions as excursion_module
from . import paper as paper_module
from .models import Decision, LifecycleEvent, SignalCreate, SignalRecord, SignalStatus
from .strategy_identity import strategy_identity

SIGNAL_COLUMNS = "signal_id,instrument_id,symbol,market_type,direction,strategy_name,strategy_version,strategy_commit,generated_at,created_at,expires_at,provider,data_sources,timeframe,data_as_of,data_age_seconds,indicators,reasons,invalidation_conditions,entry_low,entry_high,stop_loss,target1,target2,risk_per_unit,reward_risk,target2_reward_risk,target3,target3_reward_risk,stop_explanation,market_regime,risk_profile"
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
              strategy_version TEXT, strategy_commit TEXT,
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
            CREATE TABLE IF NOT EXISTS signal_excursions(
              signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id),
              strategy_name TEXT NOT NULL, strategy_version TEXT, strategy_commit TEXT,
              cohort TEXT NOT NULL DEFAULT 'forward', tracking_started_at TEXT,
              tracking_start_price REAL, legacy_reason TEXT,
              symbol TEXT, market_type TEXT, direction TEXT,
              entry_price REAL, entry_timestamp TEXT, initial_stop REAL,
              target1 REAL, target2 REAL, target3 REAL, initial_risk_distance REAL,
              mfe_r REAL, mae_r REAL, bar_count INTEGER NOT NULL DEFAULT 0,
              last_observed_at TEXT, ambiguous INTEGER NOT NULL DEFAULT 0,
              gap_detected INTEGER NOT NULL DEFAULT 0, close_reason TEXT,
              state TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signal_excursion_bars(
              signal_id TEXT NOT NULL REFERENCES signals(signal_id),
              candle_key TEXT NOT NULL, symbol TEXT, market_type TEXT, timeframe TEXT,
              open_time TEXT, close_time TEXT, observed_at TEXT NOT NULL,
              open REAL, high REAL, low REAL, close REAL, source TEXT,
              is_partial INTEGER NOT NULL DEFAULT 0, detected_at TEXT NOT NULL,
              PRIMARY KEY(signal_id, candle_key)
            );
            CREATE TABLE IF NOT EXISTS paper_observations(
              signal_id TEXT PRIMARY KEY REFERENCES signals(signal_id),
              strategy_name TEXT NOT NULL, strategy_version TEXT, strategy_commit TEXT,
              cohort TEXT NOT NULL DEFAULT 'forward', tracking_started_at TEXT,
              tracking_start_price REAL, legacy_reason TEXT,
              symbol TEXT, market_type TEXT, direction TEXT,
              entry_price REAL, initial_risk_distance REAL,
              status TEXT NOT NULL, entry_filled INTEGER NOT NULL DEFAULT 0,
              gross_r REAL, net_r REAL, cost_r REAL,
              state TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_excursion_bars_signal ON signal_excursion_bars(signal_id,observed_at);
            CREATE INDEX IF NOT EXISTS idx_paper_status ON paper_observations(status,updated_at);
            CREATE TRIGGER IF NOT EXISTS excursion_bars_no_update BEFORE UPDATE ON signal_excursion_bars BEGIN SELECT RAISE(ABORT,'excursion bars are append-only'); END;
            CREATE TRIGGER IF NOT EXISTS excursion_bars_no_delete BEFORE DELETE ON signal_excursion_bars BEGIN SELECT RAISE(ABORT,'excursion bars are append-only'); END;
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
              discovery_skipped INTEGER NOT NULL DEFAULT 0,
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
            # Discovery skips were counted per asset but missing from the cycle
            # summary, so the Scanner and the Signals diagnostics disagreed.
            if "discovery_skipped" not in existing:
                db.execute("ALTER TABLE scan_diagnostics ADD COLUMN discovery_skipped INTEGER NOT NULL DEFAULT 0")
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
                                 ("risk_profile", "TEXT"), ("strategy_version", "TEXT"),
                                 ("strategy_commit", "TEXT")):
                if column not in signal_columns:
                    db.execute(f"ALTER TABLE signals ADD COLUMN {column} {kind}")
            # Additive migration: forward and legacy observation cohorts. A row
            # without an exact strategy version/commit is legacy/unversioned and
            # is never counted in the primary forward expectancy. The original
            # signal, lifecycle and excursion outcome data is not changed.
            excursion_columns = {row[1] for row in db.execute("PRAGMA table_info(signal_excursions)")}
            for column, kind in (("cohort", "TEXT NOT NULL DEFAULT 'forward'"),
                                 ("tracking_started_at", "TEXT"),
                                 ("tracking_start_price", "REAL"),
                                 ("legacy_reason", "TEXT")):
                if column not in excursion_columns:
                    db.execute(f"ALTER TABLE signal_excursions ADD COLUMN {column} {kind}")
            paper_columns = {row[1] for row in db.execute("PRAGMA table_info(paper_observations)")}
            for column, kind in (("cohort", "TEXT NOT NULL DEFAULT 'forward'"),
                                 ("tracking_started_at", "TEXT"),
                                 ("tracking_start_price", "REAL"),
                                 ("legacy_reason", "TEXT")):
                if column not in paper_columns:
                    db.execute(f"ALTER TABLE paper_observations ADD COLUMN {column} {kind}")
            # Additive migration: realized funding payments are stored separately
            # from trading fees and slippage. Existing observations keep NULL.
            db.execute("""CREATE TABLE IF NOT EXISTS signal_funding_payments(
              payment_id TEXT PRIMARY KEY,
              signal_id TEXT NOT NULL REFERENCES signals(signal_id),
              exchange TEXT,
              symbol TEXT,
              occurred_at TEXT NOT NULL,
              rate REAL,
              mark_price REAL,
              payment_amount REAL,
              payment_r REAL,
              actual INTEGER NOT NULL DEFAULT 1,
              source TEXT,
              dedupe_key TEXT NOT NULL,
              UNIQUE(signal_id, dedupe_key)
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS idx_funding_signal ON signal_funding_payments(signal_id,occurred_at)")
            db.execute("""UPDATE signal_excursions SET
                cohort='legacy_unversioned',
                legacy_reason=COALESCE(legacy_reason,
                    'created before exact strategy version and commit were recorded'),
                tracking_started_at=COALESCE(tracking_started_at,last_observed_at,updated_at),
                tracking_start_price=COALESCE(tracking_start_price,
                    (SELECT b.close FROM signal_excursion_bars b
                     WHERE b.signal_id=signal_excursions.signal_id
                     ORDER BY b.open_time DESC LIMIT 1), entry_price)
                WHERE strategy_version IS NULL OR strategy_commit IS NULL""")
            db.execute("""UPDATE paper_observations SET cohort='legacy_unversioned',
                legacy_reason=COALESCE(legacy_reason,
                    'created before exact strategy version and commit were recorded')
                WHERE strategy_version IS NULL OR strategy_commit IS NULL""")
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
        # Record the exact frozen strategy identity for every newly observed
        # signal. Explicit fields from the caller win; otherwise the registered
        # version mapping and the configured/current commit are stored.
        identity = strategy_identity(request.strategy_name)
        strategy_version = request.strategy_version or identity["strategy_version"]
        strategy_commit = request.strategy_commit or identity["strategy_commit"]
        values=(signal_id,instrument_id,request.symbol,request.market_type.value,request.direction.value,request.strategy_name,strategy_version,strategy_commit,_dt(request.generated_at),_dt(current),_dt(expires),provider,_json(sources),request.timeframe,_json(request.data_as_of),_json(request.data_age_seconds),_json(request.indicators),_json(request.reasons),_json(request.invalidation_conditions),request.entry_low,request.entry_high,request.stop_loss,request.target1,request.target2,request.risk_per_unit,request.reward_risk,request.target2_reward_risk,request.target3,request.target3_reward_risk,request.stop_explanation,request.market_regime,_json(request.risk_profile) if request.risk_profile is not None else None)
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
            if request.direction in (Decision.LONG, Decision.SHORT):
                self._initialize_observations(db, request, signal_id=signal_id, current=current,
                                              expires=expires, strategy_version=strategy_version,
                                              strategy_commit=strategy_commit)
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
        return SignalRecord(signal_id=row["signal_id"],instrument_id=row["instrument_id"],symbol=row["symbol"],market_type=row["market_type"],direction=row["direction"],strategy_name=row["strategy_name"],strategy_version=row["strategy_version"] if "strategy_version" in row.keys() else None,strategy_commit=row["strategy_commit"] if "strategy_commit" in row.keys() else None,generated_at=_parse_dt(row["generated_at"]),created_at=_parse_dt(row["created_at"]),expires_at=_parse_dt(row["expires_at"]),status=status["status"],status_updated_at=_parse_dt(status["updated_at"]),provider=row["provider"],data_sources=_dict(row["data_sources"]),timeframe=row["timeframe"],data_as_of={k:_parse_dt(v) for k,v in _dict(row["data_as_of"]).items()},data_age_seconds=_dict(row["data_age_seconds"]),indicators=_dict(row["indicators"]),reasons=tuple(_dict(row["reasons"])),invalidation_conditions=tuple(_dict(row["invalidation_conditions"])),entry_low=row["entry_low"],entry_high=row["entry_high"],stop_loss=row["stop_loss"],target1=row["target1"],target2=row["target2"],risk_per_unit=row["risk_per_unit"],reward_risk=row["reward_risk"],target2_reward_risk=row["target2_reward_risk"],target3=row["target3"],target3_reward_risk=row["target3_reward_risk"],stop_explanation=row["stop_explanation"],market_regime=row["market_regime"],risk_profile=_dict_or_none(row["risk_profile"]))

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
            rows=db.execute("SELECT * FROM signal_events WHERE signal_id=? ORDER BY occurred_at,event_type,event_id",(signal_id,)).fetchall()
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

    def record_scan_diagnostics(self, *, started_at, completed_at, attempted, assets_scanned, actionable, rejected, unavailable, condition_stats, discovered=0, supported=0, skipped=0, failed=0, discovery_skipped=0, skipped_details=(), keep=200):
        """Store one aggregate scan snapshot; WAIT evaluations never become signals.

        Returns the scan identifier so the per-asset rows of the same cycle can
        be stored against it.
        """
        scan_id=str(uuid.uuid4())
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO scan_diagnostics("
                       "scan_id,started_at,completed_at,attempted,assets_scanned,actionable,rejected,unavailable,"
                       "condition_stats,discovered,supported,skipped,failed,discovery_skipped,skipped_details) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (scan_id,_dt(started_at),_dt(completed_at),int(attempted),int(assets_scanned),int(actionable),int(rejected),int(unavailable),_json(condition_stats),int(discovered),int(supported),int(skipped),int(failed),int(discovery_skipped),_json(list(skipped_details))))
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
                "discovery_skipped":row["discovery_skipped"],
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
                self._close_unfilled_paper_row(db,row["signal_id"],"expired",expiry)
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
            self._close_unfilled_paper_row(db,signal_id,"invalidated",current)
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
        The bar does not need to close beyond the level. Excursion/paper
        observations are recorded for each valid bar, including post-close
        excursion tracking until the signal expires. The lifecycle is only
        changed while the signal is active.
        """
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        signal=self.get_signal(signal_id)
        if signal is None: return None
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
            if not row or row["direction"]==Decision.WAIT.value or row["status"] in (SignalStatus.EXPIRED.value, SignalStatus.INVALIDATED.value):
                db.execute("COMMIT");return self.get_signal(signal_id)
            if _dt(candle.close_time)>row["expires_at"]:
                if row["status"]==SignalStatus.ACTIVE.value:
                    self._transition(db,signal_id,SignalStatus.EXPIRED,_parse_dt(row["expires_at"]),"expired",candle_key,{"reason":"candle is after signal expiry"},detected_at=current)
                self._close_unfilled_paper_row(db,signal_id,"expired",_parse_dt(row["expires_at"]))
            else:
                self._observe_candle(db,row,low=candle.low,high=candle.high,close=candle.close,
                    candle_open_time=candle.open_time,observed_at=candle.close_time,
                    candle_key=candle_key,source=candle.source,is_partial=False,
                    detected_at=current,open_price=candle.open)
                if row["status"]==SignalStatus.ACTIVE.value:
                    self._apply_outcome(db,signal_id,row,low=candle.low,high=candle.high,close=candle.close,
                                        when=candle.close_time,candle_key=candle_key,detected_at=current)
                elif row["status"]==SignalStatus.TARGET_REACHED.value:
                    self._apply_target_progression(db,signal_id,row,low=candle.low,high=candle.high,close=candle.close,
                                                  when=candle.close_time,candle_key=candle_key,detected_at=current)
            db.execute("COMMIT")
        return self.get_signal(signal_id)

    def evaluate_partial_window(self,signal_id,*,low,high,close,observed_from,close_time,source,minutes=None,now=None):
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
        if signal is None: return None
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
            if not row or row["direction"]==Decision.WAIT.value or row["status"] in (SignalStatus.EXPIRED.value, SignalStatus.INVALIDATED.value):
                db.execute("COMMIT");return self.get_signal(signal_id)
            if _dt(window_end)>row["expires_at"]:
                if row["status"]==SignalStatus.ACTIVE.value:
                    self._transition(db,signal_id,SignalStatus.EXPIRED,_parse_dt(row["expires_at"]),"expired",candle_key,{"reason":"post-publication window is after signal expiry"},detected_at=current)
                self._close_unfilled_paper_row(db,signal_id,"expired",_parse_dt(row["expires_at"]))
            else:
                self._observe_candle(db,row,low=low,high=high,close=close,
                    candle_open_time=bar_start,observed_at=window_end,
                    candle_key=candle_key,source=source,is_partial=True,
                    detected_at=current,minutes=minutes)
                if row["status"]==SignalStatus.ACTIVE.value:
                    self._apply_outcome(db,signal_id,row,low=low,high=high,close=close,when=window_end,
                                        candle_key=candle_key,detected_at=current,
                                        extra={"partial_creation_bar":True,"observed_from":_dt(window_start)})
                elif row["status"]==SignalStatus.TARGET_REACHED.value:
                    self._apply_target_progression(db,signal_id,row,low=low,high=high,close=close,when=window_end,
                                                  candle_key=candle_key,detected_at=current,
                                                  extra={"partial_creation_bar":True,"observed_from":_dt(window_start)})
            db.execute("COMMIT")
        return self.get_signal(signal_id)

    def _initialize_observations(self,db,request,signal_id,*,current,expires,strategy_version,strategy_commit):
        """Create the forward excursion and paper records for a new signal."""
        if request.direction not in (Decision.LONG, Decision.SHORT): return
        excursion_state=excursion_module.initial_state(
            signal_id=signal_id,strategy_name=request.strategy_name,
            strategy_version=strategy_version,strategy_commit=strategy_commit,
            symbol=request.symbol,market_type=request.market_type,direction=request.direction,
            entry_low=request.entry_low,entry_high=request.entry_high,
            stop_loss=request.stop_loss,target1=request.target1,target2=request.target2,
            target3=request.target3,risk_per_unit=request.risk_per_unit,
            entry_timestamp=current)
        excursion_state["observation_origin"]="created_with_signal"
        self._upsert_excursion(db,signal_id,excursion_state,current)
        paper_state=paper_module.initial_state(
            signal_id=signal_id,strategy_name=request.strategy_name,
            strategy_version=strategy_version,strategy_commit=strategy_commit,
            symbol=request.symbol,market_type=request.market_type,direction=request.direction,
            entry_low=request.entry_low,entry_high=request.entry_high,
            stop_loss=request.stop_loss,target1=request.target1,target2=request.target2,
            target3=request.target3,risk_per_unit=request.risk_per_unit,
            entry_timestamp=current,expires_at=expires,now=current)
        self._upsert_paper(db,signal_id,paper_state,current)

    def _upsert_excursion(self,db,signal_id,state,updated_at):
        legacy=not state.get("strategy_version") or not state.get("strategy_commit")
        cohort=state.get("cohort") or ("legacy_unversioned" if legacy else "forward")
        legacy_reason=state.get("legacy_reason") or (
            "created before exact strategy version and commit were recorded" if legacy else None)
        tracking_started_at=state.get("tracking_started_at") or state.get("last_observed_at") or state.get("entry_timestamp")
        tracking_start_price=state.get("tracking_start_price") or state.get("entry_price")
        db.execute("INSERT INTO signal_excursions(signal_id,strategy_name,strategy_version,strategy_commit,cohort,tracking_started_at,tracking_start_price,legacy_reason,symbol,market_type,direction,entry_price,entry_timestamp,initial_stop,target1,target2,target3,initial_risk_distance,mfe_r,mae_r,bar_count,last_observed_at,ambiguous,gap_detected,close_reason,state,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(signal_id) DO UPDATE SET strategy_version=excluded.strategy_version,strategy_commit=excluded.strategy_commit,cohort=excluded.cohort,tracking_started_at=excluded.tracking_started_at,tracking_start_price=excluded.tracking_start_price,legacy_reason=excluded.legacy_reason,symbol=excluded.symbol,market_type=excluded.market_type,direction=excluded.direction,entry_price=excluded.entry_price,entry_timestamp=excluded.entry_timestamp,initial_stop=excluded.initial_stop,target1=excluded.target1,target2=excluded.target2,target3=excluded.target3,initial_risk_distance=excluded.initial_risk_distance,mfe_r=excluded.mfe_r,mae_r=excluded.mae_r,bar_count=excluded.bar_count,last_observed_at=excluded.last_observed_at,ambiguous=excluded.ambiguous,gap_detected=excluded.gap_detected,close_reason=excluded.close_reason,state=excluded.state,updated_at=excluded.updated_at",
            (signal_id,state.get("strategy_name") or "unknown",state.get("strategy_version"),state.get("strategy_commit"),cohort,tracking_started_at,tracking_start_price,legacy_reason,state.get("symbol"),state.get("market_type"),state.get("direction"),state.get("entry_price"),state.get("entry_timestamp"),state.get("initial_stop"),state.get("target1"),state.get("target2"),state.get("target3"),state.get("initial_risk_distance"),state.get("mfe_r"),state.get("mae_r"),int(state.get("bar_count") or 0),state.get("last_observed_at"),int(bool(state.get("ambiguous"))),int(bool(state.get("gap_detected"))),state.get("close_reason"),_json(state),updated_at if isinstance(updated_at,str) else _dt(updated_at)))

    def _upsert_paper(self,db,signal_id,state,updated_at):
        legacy=not state.get("strategy_version") or not state.get("strategy_commit")
        cohort=state.get("cohort") or ("legacy_unversioned" if legacy else "forward")
        legacy_reason=state.get("legacy_reason") or (
            "created before exact strategy version and commit were recorded" if legacy else None)
        tracking_started_at=state.get("tracking_started_at") or state.get("fill_at") or state.get("entry_timestamp")
        tracking_start_price=state.get("tracking_start_price") or state.get("entry_price")
        db.execute("INSERT INTO paper_observations(signal_id,strategy_name,strategy_version,strategy_commit,cohort,tracking_started_at,tracking_start_price,legacy_reason,symbol,market_type,direction,entry_price,initial_risk_distance,status,entry_filled,gross_r,net_r,cost_r,state,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(signal_id) DO UPDATE SET strategy_version=excluded.strategy_version,strategy_commit=excluded.strategy_commit,cohort=excluded.cohort,tracking_started_at=excluded.tracking_started_at,tracking_start_price=excluded.tracking_start_price,legacy_reason=excluded.legacy_reason,symbol=excluded.symbol,market_type=excluded.market_type,direction=excluded.direction,entry_price=excluded.entry_price,initial_risk_distance=excluded.initial_risk_distance,status=excluded.status,entry_filled=excluded.entry_filled,gross_r=excluded.gross_r,net_r=excluded.net_r,cost_r=excluded.cost_r,state=excluded.state,updated_at=excluded.updated_at",
            (signal_id,state.get("strategy_name") or "unknown",state.get("strategy_version"),state.get("strategy_commit"),cohort,tracking_started_at,tracking_start_price,legacy_reason,state.get("symbol"),state.get("market_type"),state.get("direction"),state.get("entry_price"),state.get("initial_risk_distance"),state.get("status"),int(bool(state.get("entry_filled"))),state.get("gross_r"),state.get("net_r"),state.get("cost_r"),_json(state),state.get("created_at") or (updated_at if isinstance(updated_at,str) else _dt(updated_at)),updated_at if isinstance(updated_at,str) else _dt(updated_at)))

    def _excursion_state_for_row(self,db,row):
        stored=db.execute("SELECT state,cohort,tracking_started_at,tracking_start_price,legacy_reason FROM signal_excursions WHERE signal_id=?",(row["signal_id"],)).fetchone()
        if stored:
            state=_dict(stored["state"])
            for key in ("cohort","tracking_started_at","tracking_start_price","legacy_reason"):
                if not state.get(key) and stored[key] is not None:
                    state[key]=stored[key]
            return state
        state=excursion_module.initial_state(
            signal_id=row["signal_id"],strategy_name=row["strategy_name"],
            strategy_version=row["strategy_version"] if "strategy_version" in row.keys() else None,
            strategy_commit=row["strategy_commit"] if "strategy_commit" in row.keys() else None,
            symbol=row["symbol"],market_type=row["market_type"],direction=row["direction"],
            entry_low=row["entry_low"],entry_high=row["entry_high"],stop_loss=row["stop_loss"],
            target1=row["target1"],target2=row["target2"],target3=row["target3"],
            risk_per_unit=row["risk_per_unit"],entry_timestamp=_parse_dt(row["created_at"]))
        state["observation_origin"]="initialized_on_first_evaluation"
        return state

    def _observe_candle(self,db,row,*,low,high,close,candle_open_time,observed_at,candle_key,source,is_partial,detected_at,open_price=None,minutes=None):
        """Append one unique candle and update excursion/paper state atomically."""
        signal_id=row["signal_id"]
        if db.execute("SELECT 1 FROM signal_excursion_bars WHERE signal_id=? AND candle_key=?",(signal_id,candle_key)).fetchone():
            return False
        state=self._excursion_state_for_row(db,row)
        when=observed_at.astimezone(timezone.utc) if observed_at.tzinfo else observed_at.replace(tzinfo=timezone.utc)
        last=_parse_dt(state["last_observed_at"]) if state.get("last_observed_at") else None
        if last is not None and when<=last:
            return False
        if last is not None and candle_open_time is not None:
            opened=candle_open_time.astimezone(timezone.utc) if candle_open_time.tzinfo else candle_open_time.replace(tzinfo=timezone.utc)
            if opened>last+timedelta(seconds=1):
                state=excursion_module.record_gap(state,missing_from=last,missing_to=opened,reason="missing completed candle(s) between observations")
        updated=excursion_module.apply_candle(state,low=low,high=high,close=close,
            observed_at=when,candle_open_time=candle_open_time,is_partial=is_partial,candle_key=candle_key)
        inserted=db.execute("INSERT OR IGNORE INTO signal_excursion_bars(signal_id,candle_key,symbol,market_type,timeframe,open_time,close_time,observed_at,open,high,low,close,source,is_partial,detected_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (signal_id,candle_key,row["symbol"],row["market_type"],"15m",_dt(candle_open_time) if candle_open_time else None,_dt(when),_dt(when),float(open_price) if open_price is not None else None,float(high),float(low),float(close),source,int(bool(is_partial)),_dt(detected_at))).rowcount
        if not inserted: return False
        self._upsert_excursion(db,signal_id,updated,_dt(detected_at))
        paper_row=db.execute("SELECT state FROM paper_observations WHERE signal_id=?",(signal_id,)).fetchone()
        if paper_row:
            paper_state=_dict(paper_row["state"])
            paper_updated=paper_module.apply_candle(paper_state,low=low,high=high,close=close,
                observed_at=when,candle_key=candle_key,minutes=minutes)
            self._upsert_paper(db,signal_id,paper_updated,_dt(detected_at))
        return True

    def _close_unfilled_paper_row(self,db,signal_id,reason,when):
        paper_row=db.execute("SELECT state FROM paper_observations WHERE signal_id=?",(signal_id,)).fetchone()
        if not paper_row: return
        state=_dict(paper_row["state"])
        if reason=="expired":
            updated=paper_module.close_expired(state,when=when)
        else:
            updated=paper_module.close_unfilled(state,reason=reason,when=when)
        if updated!=state:
            self._upsert_paper(db,signal_id,updated,when)

    def record_excursion_gap(self,signal_id,*,missing_from,missing_to,reason,now=None):
        """Record an explicit market-data gap for an observed signal."""
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        start=_parse_dt(missing_from) if isinstance(missing_from,str) else missing_from.astimezone(timezone.utc)
        end=_parse_dt(missing_to) if isinstance(missing_to,str) else missing_to.astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row=db.execute("SELECT s.*,l.status FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE s.signal_id=?",(signal_id,)).fetchone()
            if not row or row["direction"]==Decision.WAIT.value:
                db.execute("COMMIT"); return None
            state=self._excursion_state_for_row(db,row)
            existing=[item for item in (state.get("gap_details") or [])
                      if item.get("missing_from")==start.isoformat() and item.get("missing_to")==end.isoformat()]
            if not existing:
                state=excursion_module.record_gap(state,missing_from=start,missing_to=end,reason=reason)
                self._upsert_excursion(db,signal_id,state,current)
            db.execute("COMMIT")
        return state

    def excursion(self,signal_id):
        with self._db() as db:
            row=db.execute("SELECT state FROM signal_excursions WHERE signal_id=?",(signal_id,)).fetchone()
        return _dict(row["state"]) if row else None

    def excursion_bars(self,signal_id,*,limit=1000):
        with self._db() as db:
            rows=db.execute("SELECT candle_key,symbol,market_type,timeframe,open_time,close_time,observed_at,open,high,low,close,source,is_partial,detected_at FROM signal_excursion_bars WHERE signal_id=? ORDER BY observed_at LIMIT ?",(signal_id,limit)).fetchall()
        return [dict(row) for row in rows]

    def paper_observation(self,signal_id):
        with self._db() as db:
            row=db.execute("SELECT state FROM paper_observations WHERE signal_id=?",(signal_id,)).fetchone()
        return _dict(row["state"]) if row else None

    def funding_payments(self, signal_id):
        with self._db() as db:
            rows = db.execute(
                "SELECT payment_id,signal_id,exchange,symbol,occurred_at,rate,mark_price,"
                "payment_amount,payment_r,actual,source,dedupe_key "
                "FROM signal_funding_payments WHERE signal_id=? ORDER BY occurred_at,payment_id",
                (signal_id,)).fetchall()
        return [dict(row) for row in rows]

    def record_funding_payment(self, signal_id, *, occurred_at, rate=None,
                                mark_price=None, payment_amount=None,
                                payment_r=None, exchange=None, source=None,
                                dedupe_key=None, actual=True, now=None):
        """Record one realized/actual funding payment for a paper observation.

        Payments are deduplicated by ``(signal_id, dedupe_key)``. ``payment_r``
        is expressed in R units and is kept separate from fees and slippage.
        When only a funding rate is available, the payment is converted using
        the observation entry price and initial risk distance.
        """
        current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        occurred = (occurred_at.astimezone(timezone.utc)
                    if isinstance(occurred_at, datetime)
                    else _parse_dt(str(occurred_at)))
        paper = self.paper_observation(signal_id)
        if payment_r is None and paper is not None:
            entry = paper.get("entry_price")
            risk = paper.get("initial_risk_distance")
            if payment_amount is not None and risk:
                payment_r = float(payment_amount) / float(risk)
            elif rate is not None and entry is not None and risk:
                base = mark_price if mark_price is not None else entry
                payment_r = float(rate) * float(base) / float(risk)
        if dedupe_key is None:
            dedupe_key = (f"funding:{exchange or source or 'unknown'}:"
                          f"{_dt(occurred)}:{rate}:{payment_r}")
        payment_id = str(uuid.uuid4())
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM signals WHERE signal_id=?", (signal_id,)).fetchone()
            if not exists:
                db.execute("ROLLBACK")
                return False
            inserted = db.execute(
                "INSERT OR IGNORE INTO signal_funding_payments("
                "payment_id,signal_id,exchange,symbol,occurred_at,rate,mark_price,"
                "payment_amount,payment_r,actual,source,dedupe_key) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (payment_id, signal_id, exchange, paper.get("symbol") if paper else None,
                 _dt(occurred), rate, mark_price, payment_amount, payment_r,
                 int(bool(actual)), source, dedupe_key)).rowcount
            db.execute("COMMIT")
        if inserted:
            self._recompute_paper_funding(signal_id)
        return bool(inserted)

    def record_funding_payments(self, signal_id, payments, *, exchange=None,
                                 source=None, actual=True, now=None):
        recorded = []
        for item in payments or []:
            if not isinstance(item, Mapping):
                continue
            recorded.append(self.record_funding_payment(
                signal_id,
                occurred_at=item.get("occurred_at") or item.get("timestamp") or item.get("time"),
                rate=item.get("rate") or item.get("funding_rate") or item.get("fundingRate"),
                mark_price=item.get("mark_price") or item.get("markPrice"),
                payment_amount=item.get("payment_amount") or item.get("amount"),
                payment_r=item.get("payment_r") or item.get("funding_r"),
                exchange=exchange or item.get("exchange"),
                source=source or item.get("source"),
                dedupe_key=item.get("dedupe_key"),
                actual=actual if "actual" not in item else bool(item.get("actual")),
                now=now,
            ))
        return recorded

    def _recompute_paper_funding(self, signal_id):
        with self._db() as db:
            rows = db.execute(
                "SELECT payment_r FROM signal_funding_payments "
                "WHERE signal_id=? AND actual=1", (signal_id,)).fetchall()
            payments = [row["payment_r"] for row in rows]
            has_payment = len(rows) > 0
            total = sum(float(value) for value in payments if value is not None)
            paper_row = db.execute(
                "SELECT state FROM paper_observations WHERE signal_id=?", (signal_id,)).fetchone()
            if not paper_row:
                return
            state = _dict(paper_row["state"])
            state["funding_r"] = (total if has_payment else None)
            state["funding_payments_count"] = len(rows)
            state["funding_note"] = (
                "actual historical funding payments included in net P&L and net R"
                if has_payment else
                "unavailable: no actual historical funding payments recorded")
            if state.get("gross_r") is not None:
                state["net_r"] = (
                    float(state["gross_r"])
                    - float(state.get("cost_r") or 0.0)
                    - float(state.get("funding_r") or 0.0))
            state["updated_at"] = datetime.now(timezone.utc).isoformat()
            db.execute("BEGIN IMMEDIATE")
            self._upsert_paper(db, signal_id, state, datetime.now(timezone.utc))
            db.execute("COMMIT")

    # Compatibility aliases for funding capture.
    record_funding = record_funding_payment
    record_funding_cost = record_funding_payment
    add_funding_payment = record_funding_payment
    apply_funding_payment = record_funding_payment
    apply_funding = record_funding_payment
    record_funding_cost_payment = record_funding_payment

    def paper_observations(self):
        with self._db() as db:
            rows=db.execute("SELECT state FROM paper_observations ORDER BY updated_at").fetchall()
        return [_dict(row["state"]) for row in rows]

    def signals_under_excursion_observation(self,*,now=None):
        """Actionable signals still inside their observation window."""
        current=(now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._db() as db:
            rows=db.execute("SELECT s.* FROM signals s JOIN signal_lifecycle l USING(signal_id) WHERE s.direction IN ('LONG','SHORT') AND s.expires_at>? AND l.status IN ('active','stopped_out','target_reached') ORDER BY s.created_at",(_dt(current),)).fetchall()
            return [self._record(db,row) for row in rows]

    def analytics(self):
        """Forward cohort aggregates, legacy cohort and historical baseline.

        The primary forward cohort contains only signals with an exact strategy
        version and commit. Legacy/unversioned signals are reported separately
        and never enter the primary expectancy or sample-quality numbers.
        """
        with self._db() as db:
            rows=db.execute("SELECT s.signal_id,s.strategy_name,s.strategy_version,s.strategy_commit,s.symbol,s.market_type,s.direction,s.generated_at,s.created_at,l.status as lifecycle_status,e.state as excursion_state,e.cohort as excursion_cohort,e.tracking_started_at,e.tracking_start_price,e.legacy_reason,p.state as paper_state,p.cohort as paper_cohort FROM signals s JOIN signal_lifecycle l USING(signal_id) LEFT JOIN signal_excursions e USING(signal_id) LEFT JOIN paper_observations p USING(signal_id) WHERE s.direction IN ('LONG','SHORT') ORDER BY s.created_at").fetchall()
        records=[]
        for row in rows:
            legacy=not row["strategy_version"] or not row["strategy_commit"]
            cohort=row["excursion_cohort"] or ("legacy_unversioned" if legacy else "forward")
            records.append({
                "signal_id":row["signal_id"],"strategy_name":row["strategy_name"],
                "strategy_version":None if cohort!="forward" else row["strategy_version"],
                "strategy_commit":None if cohort!="forward" else row["strategy_commit"],
                "cohort":cohort,"legacy_reason":row["legacy_reason"],
                "tracking_started_at":row["tracking_started_at"],
                "tracking_start_price":row["tracking_start_price"],
                "symbol":row["symbol"],"market_type":row["market_type"],
                "direction":row["direction"],"generated_at":row["generated_at"],
                "created_at":row["created_at"],"status":row["lifecycle_status"],
                "excursion":_dict(row["excursion_state"]) if row["excursion_state"] else None,
                "paper":_dict(row["paper_state"]) if row["paper_state"] else None,
                "paper_cohort":row["paper_cohort"],
            })
        forward_records=[record for record in records if record["cohort"]=="forward"]
        legacy_records=[record for record in records if record["cohort"]!="forward"]
        forward=analytics_module.summarize_forward(forward_records)
        forward["cohort"]="forward"
        legacy=analytics_module.summarize_forward(legacy_records)
        legacy.update({
            "cohort":"legacy_unversioned",
            "label":"Legacy / unversioned cohort",
            "note":("These signals have no exact strategy version and commit. "
                    "They are excluded from primary forward expectancy and sample quality. "
                    "Original entry, lifecycle and excursion outcomes are preserved. "
                    "Any tracking baseline shown here was recorded when legacy separation was added, "
                    "not at the original entry."),
            "signals":[{
                "signal_id":record["signal_id"],"symbol":record["symbol"],
                "direction":record["direction"],"status":record["status"],
                "strategy_name":record["strategy_name"],
                "mfe_r":(record["excursion"] or {}).get("mfe_r"),
                "mae_r":(record["excursion"] or {}).get("mae_r"),
                "close_reason":(record["excursion"] or {}).get("close_reason"),
                "tracking_started_at":record["tracking_started_at"],
                "tracking_start_price":record["tracking_start_price"],
                "legacy_reason":record["legacy_reason"] or "unversioned legacy signal",
            } for record in legacy_records],
        })
        return {"forward":forward,"legacy_unversioned":legacy,
                "historical_backtest":analytics_module.historical_backtest_summary()}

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
            if not self._event_exists(db,signal_id,"stop_loss_hit"):
                self._record_event(db,signal_id,"stop_loss_hit",when,candle_key,{"stop_loss":stop,"target1_also_touched":bool(target_hit),"conservative_same_candle_rule":bool(target_hit),"observed_price":float(low if direction==Decision.LONG.value else high),**observed},detected_at=detected_at)
        elif target_hit:
            self._transition(db,signal_id,SignalStatus.TARGET_REACHED,when,"target_reached",candle_key,{"target":target,**observed},detected_at=detected_at)
            if not self._event_exists(db,signal_id,"tp1_hit"):
                self._record_event(db,signal_id,"tp1_hit",when,candle_key,{"target":target,"observed_price":float(high if direction==Decision.LONG.value else low),**observed},detected_at=detected_at)

    def _event_exists(self, db, signal_id: str, event_type: str) -> bool:
        return db.execute("SELECT 1 FROM signal_events WHERE signal_id=? AND event_type=?",
                          (signal_id, event_type)).fetchone() is not None

    def _record_event(self, db, signal_id: str, event_type: str, when, candle_key, details, detected_at=None):
        """Append a lifecycle event without changing the signal status."""
        dedupe = f"{event_type}:{candle_key or _dt(when)}"
        event_id = str(uuid.uuid4())
        detected = detected_at or datetime.now(timezone.utc)
        inserted = db.execute(
            "INSERT OR IGNORE INTO signal_events(event_id,signal_id,event_type,occurred_at,detected_at,candle_key,dedupe_key,details) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (event_id, signal_id, event_type, _dt(when), _dt(detected), candle_key, dedupe, _json(details))).rowcount
        if inserted:
            self._enqueue(db, signal_id, event_id, event_type, details, when)

    def _apply_target_progression(self, db, signal_id, row, *, low, high, close, when, candle_key, detected_at, extra=None):
        """Record TP2/TP3 and post-target stop events without changing status."""
        direction = row["direction"]
        stop = row["stop_loss"]
        target2 = row["target2"]
        target3 = row["target3"]
        observed = {"candle_low": float(low), "candle_high": float(high),
                    "candle_close": float(close)}
        observed.update(extra or {})
        # Conservative: a stop touch in the same candle takes precedence.
        stop_hit = (float(low) <= stop) if direction == Decision.LONG.value else (float(high) >= stop)
        if stop_hit:
            if not self._event_exists(db, signal_id, "stop_loss_hit"):
                self._record_event(db, signal_id, "stop_loss_hit", when, candle_key,
                                   {"stop_loss": stop, "target1_also_touched": bool(target_hit),
                                    "conservative_same_candle_rule": bool(target_hit),
                                    "observed_price": float(high if direction == Decision.SHORT.value else low),
                                    **observed}, detected_at=detected_at)
            return
        if target2 is not None:
            target2_hit = (float(high) >= target2) if direction == Decision.LONG.value else (float(low) <= target2)
            if target2_hit and not self._event_exists(db, signal_id, "tp2_hit"):
                self._record_event(db, signal_id, "tp2_hit", when, candle_key,
                                   {"target": target2, "observed_price": float(high if direction == Decision.LONG.value else low), **observed},
                                   detected_at=detected_at)
        if target3 is not None:
            target3_hit = (float(high) >= target3) if direction == Decision.LONG.value else (float(low) <= target3)
            if target3_hit and not self._event_exists(db, signal_id, "tp3_hit"):
                self._record_event(db, signal_id, "tp3_hit", when, candle_key,
                                   {"target": target3, "observed_price": float(high if direction == Decision.LONG.value else low), **observed},
                                   detected_at=detected_at)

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
