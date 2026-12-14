"""News-only SQLite persistence, schema migrations and fencing-token lease."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .models import (EvidenceStatus, FreshnessStatus, Importance, MarketRisk,
                     NewsCategory, NewsEvent, ProviderAvailability)

SCHEMA_VERSION = 2


def _dt(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value else None


def _parse(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value).astimezone(timezone.utc) if value else None


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False)


class NewsRepository:
    RETENTION_DAYS = 90

    def __init__(self, database_path: str | Path):
        self.path = str(database_path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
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

    def _migrate(self):
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS news_schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
            versions = {row[0] for row in db.execute("SELECT version FROM news_schema_migrations")}
            if 1 not in versions:
                statements = (
                    """CREATE TABLE news_items(
                        news_id TEXT PRIMARY KEY,
                        provider TEXT NOT NULL,
                        provider_item_id TEXT,
                        canonical_url TEXT NOT NULL UNIQUE,
                        title TEXT NOT NULL,
                        publisher_domain TEXT NOT NULL,
                        attribution TEXT NOT NULL,
                        source_published_at TEXT,
                        timestamp_provenance TEXT NOT NULL,
                        gdelt_seen_at TEXT NOT NULL,
                        first_collected_at TEXT NOT NULL,
                        last_collected_at TEXT NOT NULL,
                        source_language TEXT,
                        source_country TEXT,
                        category TEXT NOT NULL,
                        importance TEXT NOT NULL,
                        market_risk TEXT NOT NULL,
                        rationale TEXT NOT NULL,
                        rule_confidence REAL NOT NULL,
                        event_group_id TEXT
                    )""",
                    "CREATE UNIQUE INDEX news_items_provider_id_uq ON news_items(provider,provider_item_id) WHERE provider_item_id IS NOT NULL",
                    "CREATE INDEX news_items_seen_idx ON news_items(gdelt_seen_at DESC)",
                    "CREATE INDEX news_items_filters_idx ON news_items(category,market_risk,gdelt_seen_at DESC)",
                    """CREATE TABLE news_item_assets(
                        news_id TEXT NOT NULL REFERENCES news_items(news_id) ON DELETE CASCADE,
                        instrument_id TEXT NOT NULL,
                        symbol TEXT NOT NULL,
                        matched_phrase TEXT NOT NULL,
                        evidence TEXT NOT NULL,
                        rule_confidence REAL NOT NULL,
                        PRIMARY KEY(news_id,instrument_id,matched_phrase)
                    )""",
                    "CREATE INDEX news_assets_instrument_idx ON news_item_assets(instrument_id,news_id)",
                    """CREATE TABLE news_event_groups(
                        group_id TEXT PRIMARY KEY,
                        evidence_status TEXT NOT NULL,
                        rationale TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )""",
                    """CREATE TABLE news_item_relations(
                        news_id TEXT NOT NULL REFERENCES news_items(news_id) ON DELETE CASCADE,
                        group_id TEXT NOT NULL REFERENCES news_event_groups(group_id) ON DELETE CASCADE,
                        relation TEXT NOT NULL,
                        PRIMARY KEY(news_id,group_id)
                    )""",
                    """CREATE TABLE news_provider_status(
                        provider TEXT PRIMARY KEY,
                        availability TEXT NOT NULL,
                        last_attempt_at TEXT,
                        last_success_at TEXT,
                        last_error_type TEXT,
                        next_request_at TEXT,
                        last_result_count INTEGER NOT NULL DEFAULT 0,
                        malformed_item_count INTEGER NOT NULL DEFAULT 0
                    )""",
                    """CREATE TABLE news_scheduler_leases(
                        lease_name TEXT PRIMARY KEY,
                        owner_id TEXT NOT NULL,
                        lease_token INTEGER NOT NULL,
                        expires_at TEXT NOT NULL
                    )""",
                    "CREATE INDEX news_group_updated_idx ON news_event_groups(updated_at DESC)",
                )
                for statement in statements:
                    db.execute(statement)
                db.execute("INSERT INTO news_schema_migrations(version,applied_at) VALUES(?,?)",
                           (1, _dt(datetime.now(timezone.utc))))
            if 2 not in versions:
                db.execute("ALTER TABLE news_provider_status ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0")
                db.execute("INSERT INTO news_schema_migrations(version,applied_at) VALUES(?,?)",
                           (2, _dt(datetime.now(timezone.utc))))
            db.execute("COMMIT")

    def acquire_lease(self, owner_id: str, *, now: datetime, lease_seconds: int) -> int | None:
        current = now.astimezone(timezone.utc)
        expires = current + timedelta(seconds=lease_seconds)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT owner_id,lease_token,expires_at FROM news_scheduler_leases WHERE lease_name='news' ").fetchone()
            if row and row["owner_id"] != owner_id and _parse(row["expires_at"]) > current:
                db.execute("COMMIT")
                return None
            token = row["lease_token"] if row and row["owner_id"] == owner_id and _parse(row["expires_at"]) > current else ((row["lease_token"] + 1) if row else 1)
            db.execute("INSERT INTO news_scheduler_leases VALUES('news',?,?,?) ON CONFLICT(lease_name) DO UPDATE SET owner_id=excluded.owner_id,lease_token=excluded.lease_token,expires_at=excluded.expires_at",
                       (owner_id, token, _dt(expires)))
            db.execute("COMMIT")
            return token

    @staticmethod
    def _owns_lease(db, owner_id: str, lease_token: int, now: datetime) -> bool:
        row = db.execute("SELECT owner_id,lease_token,expires_at FROM news_scheduler_leases WHERE lease_name='news'").fetchone()
        return bool(row and row["owner_id"] == owner_id and row["lease_token"] == lease_token
                    and _parse(row["expires_at"]) > now.astimezone(timezone.utc))

    def release_lease(self, owner_id: str, lease_token: int):
        with self._db() as db:
            db.execute("DELETE FROM news_scheduler_leases WHERE lease_name='news' AND owner_id=? AND lease_token=?",
                       (owner_id, lease_token))

    def begin_attempt(self, owner_id: str, lease_token: int, *, now: datetime,
                      minimum_spacing_seconds: int = 5) -> bool:
        current = now.astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._owns_lease(db, owner_id, lease_token, current):
                db.execute("ROLLBACK")
                return False
            row = db.execute("SELECT last_attempt_at,next_request_at FROM news_provider_status WHERE provider='gdelt_doc2'").fetchone()
            if row:
                next_allowed = _parse(row["next_request_at"])
                last_attempt = _parse(row["last_attempt_at"])
                if next_allowed and next_allowed > current:
                    db.execute("COMMIT")
                    return False
                if last_attempt and (current - last_attempt).total_seconds() < minimum_spacing_seconds:
                    db.execute("COMMIT")
                    return False
            db.execute("INSERT INTO news_provider_status(provider,availability,last_attempt_at,last_result_count,malformed_item_count) VALUES('gdelt_doc2','unavailable',?,0,0) ON CONFLICT(provider) DO UPDATE SET last_attempt_at=excluded.last_attempt_at",
                       (_dt(current),))
            db.execute("COMMIT")
            return True

    def record_failure(self, owner_id: str, lease_token: int, *, now: datetime,
                       error_type: str, retry_after_seconds: float | None = None) -> bool:
        current = now.astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._owns_lease(db, owner_id, lease_token, current):
                db.execute("ROLLBACK")
                return False
            previous = db.execute("SELECT last_success_at,consecutive_failures FROM news_provider_status WHERE provider='gdelt_doc2'").fetchone()
            failures = (previous["consecutive_failures"] or 0) + 1 if previous else 1
            if error_type == "RateLimitError":
                # GDELT sends 429 without Retry-After and rate-limits per client IP.
                # Back off exponentially (5 min doubling, capped at 6 h) and persist
                # the deadline so restarts and later cycles cannot hammer the provider.
                cooldown = min(21600, 300 * (2 ** min(failures - 1, 6)))
                next_request = current + timedelta(seconds=cooldown)
            else:
                next_request = current + timedelta(seconds=retry_after_seconds) if retry_after_seconds else None
            availability = ProviderAvailability.DEGRADED.value if previous and previous[0] else ProviderAvailability.UNAVAILABLE.value
            db.execute("INSERT INTO news_provider_status(provider,availability,last_attempt_at,last_success_at,last_error_type,next_request_at,last_result_count,malformed_item_count,consecutive_failures) VALUES('gdelt_doc2',?,?,?,?,?,0,0,?) ON CONFLICT(provider) DO UPDATE SET availability=excluded.availability,last_attempt_at=excluded.last_attempt_at,last_error_type=excluded.last_error_type,next_request_at=excluded.next_request_at,consecutive_failures=excluded.consecutive_failures",
                       (availability, _dt(current), previous[0] if previous else None, error_type, _dt(next_request), failures))
            db.execute("COMMIT")
            return True

    def persist_collection(self, owner_id: str, lease_token: int, *, now: datetime,
                           items: list[dict[str, Any]], groups: list[dict[str, Any]],
                           malformed_item_count: int = 0) -> bool:
        current = now.astimezone(timezone.utc)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if not self._owns_lease(db, owner_id, lease_token, current):
                db.execute("ROLLBACK")
                return False
            for item in items:
                article = item["article"]
                news_id = item["news_id"]
                existing = None
                if article.provider_item_id:
                    existing = db.execute("SELECT news_id FROM news_items WHERE provider='gdelt_doc2' AND provider_item_id=?",
                                          (article.provider_item_id,)).fetchone()
                if existing is None:
                    existing = db.execute("SELECT news_id FROM news_items WHERE canonical_url=?",
                                          (article.canonical_url,)).fetchone()
                if existing:
                    news_id = existing["news_id"]
                assessment = item["assessment"]
                db.execute("""INSERT INTO news_items(news_id,provider,provider_item_id,canonical_url,title,publisher_domain,attribution,
                    source_published_at,timestamp_provenance,gdelt_seen_at,first_collected_at,last_collected_at,source_language,source_country,
                    category,importance,market_risk,rationale,rule_confidence,event_group_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(news_id) DO UPDATE SET provider_item_id=COALESCE(excluded.provider_item_id,news_items.provider_item_id),
                    title=excluded.title,publisher_domain=excluded.publisher_domain,attribution=excluded.attribution,
                    source_published_at=excluded.source_published_at,timestamp_provenance=excluded.timestamp_provenance,
                    gdelt_seen_at=CASE WHEN excluded.gdelt_seen_at>news_items.gdelt_seen_at THEN excluded.gdelt_seen_at ELSE news_items.gdelt_seen_at END,
                    last_collected_at=excluded.last_collected_at,source_language=excluded.source_language,source_country=excluded.source_country,
                    category=excluded.category,importance=excluded.importance,market_risk=excluded.market_risk,
                    rationale=excluded.rationale,rule_confidence=excluded.rule_confidence,event_group_id=excluded.event_group_id""",
                    (news_id,"gdelt_doc2",article.provider_item_id,article.canonical_url,article.title,article.publisher_domain,
                     article.attribution,_dt(article.source_published_at),"gdelt_seendate;publisher_publication_time_unavailable",
                     _dt(article.gdelt_seen_at),_dt(current),_dt(current),article.source_language,article.source_country,
                     assessment.category.value,assessment.importance.value,assessment.market_risk.value,assessment.rationale,
                     assessment.rule_confidence,item.get("event_group_id")))
                db.execute("DELETE FROM news_item_assets WHERE news_id=?",(news_id,))
                for asset in item["assets"]:
                    db.execute("INSERT OR IGNORE INTO news_item_assets VALUES(?,?,?,?,?,?)",
                               (news_id,asset.instrument_id,asset.symbol,asset.matched_phrase,asset.evidence,asset.rule_confidence))
            for group in groups:
                db.execute("INSERT INTO news_event_groups VALUES(?,?,?,?,?) ON CONFLICT(group_id) DO UPDATE SET evidence_status=excluded.evidence_status,rationale=excluded.rationale,updated_at=excluded.updated_at",
                           (group["group_id"],group["evidence_status"],group["rationale"],_dt(current),_dt(current)))
                for news_id in group["news_ids"]:
                    db.execute("INSERT OR IGNORE INTO news_item_relations VALUES(?,?,?)",
                               (news_id,group["group_id"],group["evidence_status"]))
                    db.execute("UPDATE news_items SET event_group_id=? WHERE news_id=?",
                               (group["group_id"],news_id))
            availability = ProviderAvailability.DEGRADED.value if malformed_item_count else ProviderAvailability.AVAILABLE.value
            db.execute("INSERT INTO news_provider_status(provider,availability,last_attempt_at,last_success_at,last_error_type,next_request_at,last_result_count,malformed_item_count,consecutive_failures) VALUES('gdelt_doc2',?,?,?,?,NULL,?,?,0) ON CONFLICT(provider) DO UPDATE SET availability=excluded.availability,last_success_at=excluded.last_success_at,last_error_type=NULL,next_request_at=NULL,last_result_count=excluded.last_result_count,malformed_item_count=excluded.malformed_item_count,consecutive_failures=0",
                       (availability,_dt(current),_dt(current),None,len(items),malformed_item_count))
            retention_cutoff=_dt(current-timedelta(days=self.RETENTION_DAYS))
            db.execute("DELETE FROM news_items WHERE gdelt_seen_at<?",(retention_cutoff,))
            db.execute("DELETE FROM news_event_groups WHERE NOT EXISTS (SELECT 1 FROM news_item_relations r WHERE r.group_id=news_event_groups.group_id)")
            db.execute("COMMIT")
            return True

    def grouping_candidates(self, *, since: datetime, limit: int = 500) -> list[dict[str, Any]]:
        with self._db() as db:
            rows = db.execute("SELECT news_id,title,category,gdelt_seen_at,event_group_id FROM news_items WHERE gdelt_seen_at>=? ORDER BY gdelt_seen_at DESC LIMIT ?",
                              (_dt(since),limit)).fetchall()
            output=[]
            for row in rows:
                assets=db.execute("SELECT instrument_id,symbol FROM news_item_assets WHERE news_id=? ORDER BY instrument_id",
                                  (row["news_id"],)).fetchall()
                output.append({**dict(row),"assets":[dict(asset) for asset in assets]})
            return output

    def list_events(self, *, now: datetime, stale_after_hours: int, instrument_id: str | None = None,
                    category: str | None = None, importance: str | None = None, market_risk: str | None = None,
                    freshness: str | None = None, evidence_status: str | None = None,
                    since: datetime | None = None, until: datetime | None = None,
                    limit: int = 50, offset: int = 0) -> tuple[list[NewsEvent], int]:
        clauses=[]; args=[]
        if instrument_id:
            clauses.append("EXISTS (SELECT 1 FROM news_item_assets a WHERE a.news_id=n.news_id AND a.instrument_id=?)"); args.append(instrument_id)
        for column,value in (("category",category),("importance",importance),("market_risk",market_risk)):
            if value: clauses.append(f"n.{column}=?"); args.append(value)
        if since: clauses.append("n.gdelt_seen_at>=?"); args.append(_dt(since))
        if until: clauses.append("n.gdelt_seen_at<?"); args.append(_dt(until))
        if freshness:
            cutoff=_dt(now.astimezone(timezone.utc)-timedelta(hours=stale_after_hours))
            operator="<" if freshness == FreshnessStatus.STALE.value else ">="
            clauses.append(f"COALESCE(n.source_published_at,n.gdelt_seen_at){operator}?"); args.append(cutoff)
        if evidence_status:
            clauses.append("COALESCE(g.evidence_status,'single_source')=?"); args.append(evidence_status)
        where=" WHERE "+" AND ".join(clauses) if clauses else ""
        with self._db() as db:
            rows=db.execute(f"SELECT n.*,g.evidence_status FROM news_items n LEFT JOIN news_event_groups g ON g.group_id=n.event_group_id{where} ORDER BY n.gdelt_seen_at DESC,n.news_id LIMIT ? OFFSET ?",
                            (*args,limit,offset)).fetchall()
            total=db.execute(f"SELECT COUNT(*) FROM news_items n LEFT JOIN news_event_groups g ON g.group_id=n.event_group_id{where}",args).fetchone()[0]
            records=[]
            for row in rows:
                source_time=_parse(row["source_published_at"]) or _parse(row["gdelt_seen_at"])
                status=FreshnessStatus.STALE if now.astimezone(timezone.utc)-source_time > timedelta(hours=stale_after_hours) else FreshnessStatus.FRESH
                asset_rows=db.execute("SELECT * FROM news_item_assets WHERE news_id=? ORDER BY instrument_id,matched_phrase",
                                      (row["news_id"],)).fetchall()
                relation_status=row["evidence_status"] or EvidenceStatus.SINGLE_SOURCE.value
                records.append(NewsEvent(news_id=row["news_id"],provider=row["provider"],attribution=row["attribution"],
                    title=row["title"],original_url=row["canonical_url"],publisher_domain=row["publisher_domain"],
                    source_published_at=_parse(row["source_published_at"]),timestamp_provenance=row["timestamp_provenance"],
                    gdelt_seen_at=_parse(row["gdelt_seen_at"]),collected_at=_parse(row["last_collected_at"]),
                    source_language=row["source_language"],source_country=row["source_country"],
                    category=row["category"],importance=row["importance"],market_risk=row["market_risk"],
                    rationale=row["rationale"],rule_confidence=row["rule_confidence"],freshness_status=status,
                    evidence_status=relation_status,event_group_id=row["event_group_id"],
                    assets=tuple({"instrument_id":a["instrument_id"],"symbol":a["symbol"],"matched_phrase":a["matched_phrase"],
                                  "evidence":a["evidence"],"rule_confidence":a["rule_confidence"]} for a in asset_rows)))
            return records,total

    def provider_status(self, *, now: datetime, enabled: bool, stale_after_hours: int = 24) -> dict[str, Any]:
        with self._db() as db:
            row=db.execute("SELECT * FROM news_provider_status WHERE provider='gdelt_doc2'").fetchone()
            count=db.execute("SELECT COUNT(*) FROM news_items").fetchone()[0]
        if row is None:
            return {"provider":"gdelt_doc2","enabled":enabled,
                    "availability":ProviderAvailability.UNAVAILABLE.value if enabled else ProviderAvailability.DISABLED.value,
                    "last_attempt_at":None,"last_success_at":None,"cached_item_count":count,
                    "result_age_seconds":None,"last_error_type":None,"next_request_at":None,
                    "is_stale": bool(enabled), "stale_after_seconds": stale_after_hours * 3600}
        success=_parse(row["last_success_at"])
        age=(now.astimezone(timezone.utc)-success).total_seconds() if success else None
        return {"provider":row["provider"],"enabled":enabled,
                "availability":row["availability"] if enabled else ProviderAvailability.DISABLED.value,
                "last_attempt_at":_parse(row["last_attempt_at"]),"last_success_at":success,
                "cached_item_count":count,"result_age_seconds":age,
                "last_error_type":row["last_error_type"],"next_request_at":_parse(row["next_request_at"]),
                "is_stale": bool(enabled and (age is None or age < 0 or age > stale_after_hours * 3600)),
                "stale_after_seconds": stale_after_hours * 3600}
