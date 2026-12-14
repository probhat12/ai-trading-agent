"""Prediction persistence in a dedicated SQLite sidecar.

Predictions are stored in their own database file (``<signal db>.predictions.sqlite3``
by default) so existing signal, news, whale, and authentication databases are
never migrated or rewritten by this feature. The unique ``(symbol, candle_close)``
constraint makes one prediction per completed 15m candle idempotent across
scheduler cycles, restarts, and multiple workers.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.predictions.models import HorizonPrediction, MarketPrediction

SCHEMA_VERSION = 2
DEFAULT_RETENTION_DAYS = 45


def _dt(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(timezone.utc)


class PredictionRepository:
    def __init__(self, signal_database_path: str | Path, *,
                 database_path: str | Path | None = None,
                 retention_days: int = DEFAULT_RETENTION_DAYS):
        signal_path = str(signal_database_path)
        default_path = (":memory:" if signal_path == ":memory:"
                        else f"{signal_path}.predictions.sqlite3")
        self.path = str(database_path or os.getenv("PREDICTION_DB_PATH") or default_path)
        self.retention_days = retention_days
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=10000")
        try:
            yield db
        finally:
            db.close()

    def _initialize(self) -> None:
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS prediction_schema_migrations(
                  version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS predictions(
                  prediction_id TEXT PRIMARY KEY,
                  symbol TEXT NOT NULL,
                  market_type TEXT NOT NULL,
                  candle_close TEXT NOT NULL,
                  generated_at TEXT NOT NULL,
                  expires_at TEXT NOT NULL,
                  direction TEXT NOT NULL,
                  prediction_15m TEXT NOT NULL,
                  prediction_1h TEXT NOT NULL,
                  trend_4h TEXT NOT NULL,
                  confidence REAL NOT NULL,
                  momentum_strength REAL NOT NULL,
                  reversal_risk REAL NOT NULL,
                  price REAL,
                  change_24h_percent REAL,
                  payload TEXT NOT NULL,
                  UNIQUE(symbol, candle_close)
                );
                CREATE INDEX IF NOT EXISTS idx_predictions_symbol_time
                  ON predictions(symbol, generated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_predictions_generated
                  ON predictions(generated_at DESC);

                CREATE TABLE IF NOT EXISTS horizon_predictions(
                  prediction_id TEXT PRIMARY KEY,
                  symbol TEXT NOT NULL,
                  horizon TEXT NOT NULL,
                  decision_time TEXT NOT NULL,
                  generated_at TEXT NOT NULL,
                  matures_at TEXT NOT NULL,
                  direction TEXT NOT NULL,
                  structural_score REAL NOT NULL,
                  regime TEXT NOT NULL,
                  status TEXT NOT NULL DEFAULT 'pending',
                  model_version TEXT NOT NULL,
                  strategy_version TEXT NOT NULL,
                  payload TEXT NOT NULL,
                  UNIQUE(symbol, horizon, decision_time)
                );
                CREATE INDEX IF NOT EXISTS idx_horizon_symbol_time
                  ON horizon_predictions(symbol, horizon, decision_time DESC);
                CREATE INDEX IF NOT EXISTS idx_horizon_status_maturity
                  ON horizon_predictions(status, matures_at);

                CREATE TABLE IF NOT EXISTS horizon_outcomes(
                  prediction_id TEXT PRIMARY KEY,
                  evaluated_at TEXT NOT NULL,
                  status TEXT NOT NULL,
                  outcome_direction TEXT,
                  outcome_return_pct REAL,
                  outcome_price REAL,
                  correct INTEGER,
                  payload TEXT NOT NULL
                );
                """
            )
            db.execute(
                "INSERT OR IGNORE INTO prediction_schema_migrations(version, applied_at) VALUES(?,?)",
                (SCHEMA_VERSION, _dt(datetime.now(timezone.utc))),
            )

    def store(self, prediction: MarketPrediction) -> bool:
        """Insert one prediction; return False when this candle was already stored."""
        if prediction.prediction_id is None or prediction.candle_close is None:
            raise ValueError("a stored prediction needs a prediction_id and candle_close")
        payload = json.dumps(prediction.model_dump(mode="json"), sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
        with self._db() as db:
            cursor = db.execute(
                """INSERT OR IGNORE INTO predictions(
                       prediction_id, symbol, market_type, candle_close, generated_at,
                       expires_at, direction, prediction_15m, prediction_1h, trend_4h,
                       confidence, momentum_strength, reversal_risk, price,
                       change_24h_percent, payload)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (prediction.prediction_id, prediction.symbol, prediction.market_type,
                 _dt(prediction.candle_close), _dt(prediction.generated_at),
                 _dt(prediction.expires_at), prediction.direction,
                 prediction.prediction_15m, prediction.prediction_1h,
                 prediction.trend_4h, prediction.confidence,
                 prediction.momentum_strength, prediction.reversal_risk,
                 prediction.price, prediction.change_24h_percent, payload),
            )
            inserted = cursor.rowcount > 0
            if inserted:
                self._prune(db)
            return inserted

    def _prune(self, db: sqlite3.Connection) -> None:
        if self.retention_days <= 0:
            return
        cutoff = _dt(datetime.now(timezone.utc) - timedelta(days=self.retention_days))
        db.execute("DELETE FROM predictions WHERE generated_at < ?", (cutoff,))

    def latest_for_symbol(self, symbol: str) -> MarketPrediction | None:
        with self._db() as db:
            row = db.execute(
                "SELECT payload FROM predictions WHERE symbol=? ORDER BY generated_at DESC LIMIT 1",
                (symbol,),
            ).fetchone()
        return MarketPrediction.model_validate_json(row["payload"]) if row else None

    def candle_close_for_symbol(self, symbol: str) -> datetime | None:
        with self._db() as db:
            row = db.execute(
                "SELECT candle_close FROM predictions WHERE symbol=? ORDER BY candle_close DESC LIMIT 1",
                (symbol,),
            ).fetchone()
        return _parse(row["candle_close"]) if row else None

    def latest_per_symbol(self, *, limit: int = 100) -> list[MarketPrediction]:
        """One newest prediction per symbol, newest first."""
        with self._db() as db:
            rows = db.execute(
                """SELECT payload FROM predictions p
                   WHERE p.rowid = (
                     SELECT p2.rowid FROM predictions p2
                     WHERE p2.symbol = p.symbol
                     ORDER BY p2.generated_at DESC LIMIT 1)
                   ORDER BY p.generated_at DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [MarketPrediction.model_validate_json(row["payload"]) for row in rows]

    def history(self, symbol: str, *, limit: int = 50) -> list[MarketPrediction]:
        with self._db() as db:
            rows = db.execute(
                "SELECT payload FROM predictions WHERE symbol=? ORDER BY generated_at DESC LIMIT ?",
                (symbol, limit),
            ).fetchall()
        return [MarketPrediction.model_validate_json(row["payload"]) for row in rows]

    def count(self) -> int:
        with self._db() as db:
            return int(db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0])

    # --- multi-horizon predictions -------------------------------------

    @staticmethod
    def _horizon_payload(prediction: HorizonPrediction) -> str:
        return json.dumps(prediction.model_dump(mode="json"), sort_keys=True,
                          separators=(",", ":"), allow_nan=False)

    def store_horizon(self, prediction: HorizonPrediction) -> bool:
        """Insert one horizon prediction; False when that decision candle exists."""
        if prediction.prediction_id is None or prediction.decision_time is None:
            raise ValueError("a stored horizon prediction needs an id and decision_time")
        payload = self._horizon_payload(prediction)
        with self._db() as db:
            cursor = db.execute(
                """INSERT OR IGNORE INTO horizon_predictions(
                       prediction_id, symbol, horizon, decision_time, generated_at,
                       matures_at, direction, structural_score, regime, status,
                       model_version, strategy_version, payload)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (prediction.prediction_id, prediction.symbol, prediction.horizon,
                 _dt(prediction.decision_time), _dt(prediction.generated_at),
                 _dt(prediction.matures_at), prediction.direction,
                 prediction.structural_score, prediction.regime, prediction.status,
                 prediction.model_version, prediction.strategy_version, payload),
            )
            inserted = cursor.rowcount > 0
            if inserted:
                self._prune_horizons(db)
            return inserted

    def _prune_horizons(self, db: sqlite3.Connection) -> None:
        if self.retention_days <= 0:
            return
        cutoff = _dt(datetime.now(timezone.utc) - timedelta(days=self.retention_days))
        # Keep pending predictions even when old: they still need an outcome.
        db.execute(
            "DELETE FROM horizon_outcomes WHERE prediction_id IN ("
            "SELECT prediction_id FROM horizon_predictions "
            "WHERE status != 'pending' AND generated_at < ?)", (cutoff,))
        db.execute(
            "DELETE FROM horizon_predictions WHERE status != 'pending' AND generated_at < ?",
            (cutoff,),
        )

    def horizon_latest_decision_time(self, symbol: str, horizon: str) -> datetime | None:
        with self._db() as db:
            row = db.execute(
                "SELECT decision_time FROM horizon_predictions "
                "WHERE symbol=? AND horizon=? ORDER BY decision_time DESC LIMIT 1",
                (symbol, horizon),
            ).fetchone()
        return _parse(row["decision_time"]) if row else None

    def horizon_for(self, symbol: str, horizon: str,
                    decision_time: datetime) -> HorizonPrediction | None:
        with self._db() as db:
            row = db.execute(
                "SELECT payload FROM horizon_predictions "
                "WHERE symbol=? AND horizon=? AND decision_time=?",
                (symbol, horizon, _dt(decision_time)),
            ).fetchone()
        return HorizonPrediction.model_validate_json(row["payload"]) if row else None

    def latest_horizons(self, *, limit: int = 100) -> list[HorizonPrediction]:
        """One newest prediction per (symbol, horizon), newest first."""
        with self._db() as db:
            rows = db.execute(
                """SELECT payload FROM horizon_predictions p
                   WHERE p.rowid = (
                     SELECT p2.rowid FROM horizon_predictions p2
                     WHERE p2.symbol = p.symbol AND p2.horizon = p.horizon
                     ORDER BY p2.decision_time DESC LIMIT 1)
                   ORDER BY p.decision_time DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [HorizonPrediction.model_validate_json(row["payload"]) for row in rows]

    def horizon_history(self, symbol: str, *, horizon: str | None = None,
                        limit: int = 50) -> list[HorizonPrediction]:
        with self._db() as db:
            if horizon is None:
                rows = db.execute(
                    "SELECT payload FROM horizon_predictions WHERE symbol=? "
                    "ORDER BY decision_time DESC LIMIT ?", (symbol, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT payload FROM horizon_predictions WHERE symbol=? AND horizon=? "
                    "ORDER BY decision_time DESC LIMIT ?", (symbol, horizon, limit),
                ).fetchall()
        return [HorizonPrediction.model_validate_json(row["payload"]) for row in rows]

    def query_horizons(self, *, symbol: str | None = None, horizon: str | None = None,
                       direction: str | None = None, status: str | None = None,
                       limit: int = 100) -> list[HorizonPrediction]:
        """Filtered prediction history, newest decision first."""
        clauses: list[str] = []
        params: list[object] = []
        if symbol is not None:
            clauses.append("symbol=?")
            params.append(symbol)
        if horizon is not None:
            clauses.append("horizon=?")
            params.append(horizon)
        if direction is not None:
            clauses.append("direction=?")
            params.append(direction)
        if status is not None:
            clauses.append("status=?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._db() as db:
            rows = db.execute(
                f"SELECT payload FROM horizon_predictions{where} "
                "ORDER BY decision_time DESC LIMIT ?", params,
            ).fetchall()
        return [HorizonPrediction.model_validate_json(row["payload"]) for row in rows]

    def pending_horizons(self, *, limit: int = 1000) -> list[HorizonPrediction]:
        with self._db() as db:
            rows = db.execute(
                "SELECT payload FROM horizon_predictions WHERE status='pending' "
                "ORDER BY decision_time ASC LIMIT ?", (limit,),
            ).fetchall()
        return [HorizonPrediction.model_validate_json(row["payload"]) for row in rows]

    def evaluated_horizons(self, *, limit: int = 5000) -> list[HorizonPrediction]:
        with self._db() as db:
            rows = db.execute(
                "SELECT payload FROM horizon_predictions WHERE status IN "
                "('evaluated','unavailable') ORDER BY decision_time DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [HorizonPrediction.model_validate_json(row["payload"]) for row in rows]

    def record_horizon_outcome(self, prediction: HorizonPrediction) -> None:
        """Persist an evaluated/unavailable outcome and refresh the payload."""
        if prediction.prediction_id is None:
            raise ValueError("an outcome needs a prediction_id")
        if prediction.status == "pending" or prediction.evaluated_at is None:
            raise ValueError("only evaluated or unavailable predictions can be recorded")
        payload = self._horizon_payload(prediction)
        with self._db() as db:
            updated = db.execute(
                "UPDATE horizon_predictions SET status=?, payload=? WHERE prediction_id=?",
                (prediction.status, payload, prediction.prediction_id),
            ).rowcount
            if not updated:
                raise KeyError(prediction.prediction_id)
            db.execute(
                """INSERT OR REPLACE INTO horizon_outcomes(
                       prediction_id, evaluated_at, status, outcome_direction,
                       outcome_return_pct, outcome_price, correct, payload)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (prediction.prediction_id, _dt(prediction.evaluated_at),
                 prediction.status, prediction.outcome_direction,
                 prediction.outcome_return_pct, prediction.outcome_price,
                 (None if prediction.correct is None else int(prediction.correct)),
                 payload),
            )

    def count_horizons(self) -> int:
        with self._db() as db:
            return int(db.execute("SELECT COUNT(*) FROM horizon_predictions").fetchone()[0])

    def latest_generated_at(self) -> datetime | None:
        with self._db() as db:
            row = db.execute("SELECT MAX(generated_at) AS latest FROM predictions").fetchone()
        return _parse(row["latest"]) if row and row["latest"] else None

    def latest_horizon_generated_at(self) -> datetime | None:
        with self._db() as db:
            row = db.execute(
                "SELECT MAX(generated_at) AS latest FROM horizon_predictions").fetchone()
        return _parse(row["latest"]) if row and row["latest"] else None
