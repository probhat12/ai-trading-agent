"""Consistent SQLite backups, integrity verification, and guarded restore.

All databases use SQLite WAL mode. Copying the ``.sqlite3`` file while the
backend is running can miss committed WAL pages, so every operation here uses
SQLite's online backup API, which produces a transactionally consistent
snapshot. A manifest records SHA-256 hashes and integrity results for later
verification.

Usage (from ``backend/``)::

    python scripts/db_admin.py backup --destination /var/backups/bankrupt-ai
    python scripts/db_admin.py verify /var/backups/bankrupt-ai/manifest-*.json
    python scripts/db_admin.py integrity
    python scripts/db_admin.py restore MANIFEST --name signals --target data/signals.sqlite3 --force

Restores are deliberate: they require ``--force`` when the target exists and
always keep a pre-restore snapshot beside the replaced file.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

MANIFEST_VERSION = 1


def _utc_stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def default_databases() -> dict[str, str]:
    """Resolve the same database paths the application uses."""
    signal_path = os.getenv("SIGNAL_DB_PATH", "data/signals.sqlite3")
    auth_path = os.getenv("AUTH_DB_PATH", "").strip() or f"{signal_path}.auth.sqlite3"
    whale_path = os.getenv("WHALE_DB_PATH", "data/whales.sqlite3")
    prediction_path = os.getenv("PREDICTION_DB_PATH", "").strip() or f"{signal_path}.predictions.sqlite3"
    snapshot_path = os.getenv("MARKET_SNAPSHOT_DB_PATH", "").strip() or f"{signal_path}.market-snapshots.sqlite3"
    budget_path = os.getenv("PROVIDER_BUDGET_DB_PATH", "").strip() or f"{signal_path}.provider-budget.sqlite3"
    return {"auth": auth_path, "signals": signal_path, "whales": whale_path,
            "predictions": prediction_path, "market_snapshots": snapshot_path,
            "provider_budget": budget_path}


def _integrity(path: Path) -> str:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return str(connection.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        connection.close()


def _table_counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        names = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {name: int(connection.execute(
            f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]) for name in names}
    finally:
        connection.close()


def _snapshot(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp = destination.with_suffix(destination.suffix + ".tmp")
    source_db = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
    target_db = sqlite3.connect(temp, timeout=30)
    try:
        source_db.backup(target_db)
        target_db.execute("PRAGMA journal_mode=DELETE")
    finally:
        target_db.close()
        source_db.close()
    os.replace(temp, destination)
    os.chmod(destination, 0o600)


def backup_databases(destination: str | Path, *,
                     databases: dict[str, str] | None = None,
                     now: datetime | None = None) -> dict:
    """Create one consistent snapshot per existing database plus a manifest."""
    stamp = _utc_stamp(now)
    directory = Path(destination)
    directory.mkdir(parents=True, exist_ok=True)
    items, skipped = [], []
    for name, configured in (databases or default_databases()).items():
        source = Path(configured)
        if not source.is_file():
            skipped.append({"name": name, "path": str(source), "reason": "not_found"})
            continue
        target = directory / f"{name}-{stamp}.sqlite3"
        _snapshot(source, target)
        result = _integrity(target)
        if result != "ok":
            target.unlink(missing_ok=True)
            raise RuntimeError(f"Backup integrity check failed for {name}: {result}")
        items.append({"name": name, "file": target.name, "sha256": _sha256(target),
                      "bytes": target.stat().st_size, "integrity": result,
                      "table_counts": _table_counts(target)})
    manifest = {"version": MANIFEST_VERSION, "created_at": stamp,
                "databases": items, "skipped": skipped}
    path = directory / f"manifest-{stamp}.json"
    path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return {"manifest": str(path), **manifest}


def load_manifest(path: str | Path) -> dict:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("databases"), list):
        raise ValueError("Not a BANKRUPT AI backup manifest.")
    return data


def verify_backup(manifest_path: str | Path) -> dict:
    """Recompute hashes and integrity checks for every file in a manifest."""
    manifest_path = Path(manifest_path)
    manifest = load_manifest(manifest_path)
    problems: list[str] = []
    verified = 0
    for item in manifest["databases"]:
        file_path = manifest_path.parent / str(item.get("file", ""))
        if not file_path.is_file():
            problems.append(f"{item.get('name')}: missing file {file_path.name}")
            continue
        if _sha256(file_path) != item.get("sha256"):
            problems.append(f"{item.get('name')}: SHA-256 mismatch")
            continue
        result = _integrity(file_path)
        if result != "ok":
            problems.append(f"{item.get('name')}: integrity_check={result}")
            continue
        verified += 1
    return {"manifest": str(manifest_path), "ok": not problems,
            "verified": verified, "total": len(manifest["databases"]),
            "created_at": manifest.get("created_at"), "problems": problems}


def integrity_report(databases: dict[str, str] | None = None) -> dict:
    report = {}
    for name, configured in (databases or default_databases()).items():
        path = Path(configured)
        if not path.is_file():
            report[name] = {"path": str(path), "status": "missing"}
            continue
        try:
            report[name] = {"path": str(path), "status": _integrity(path),
                            "table_counts": _table_counts(path)}
        except Exception as exc:
            report[name] = {"path": str(path), "status": "error",
                            "error": type(exc).__name__}
    return report


def restore_from_manifest(manifest_path: str | Path, name: str, target: str | Path, *,
                          force: bool = False, now: datetime | None = None) -> dict:
    """Guarded restore of one database from a verified manifest entry."""
    manifest_path = Path(manifest_path)
    manifest = load_manifest(manifest_path)
    entry = next((item for item in manifest["databases"] if item.get("name") == name), None)
    if entry is None:
        raise ValueError(f"Manifest has no database named {name!r}.")
    source = manifest_path.parent / str(entry["file"])
    if not source.is_file():
        raise FileNotFoundError(source)
    if _sha256(source) != entry.get("sha256"):
        raise RuntimeError("Backup file hash does not match the manifest; refusing to restore.")
    integrity = _integrity(source)
    if integrity != "ok":
        raise RuntimeError(f"Backup integrity check failed: {integrity}")
    destination = Path(target)
    if destination.exists() and not force:
        raise FileExistsError(f"{destination} exists; pass force=True to replace it.")
    safety = None
    if destination.exists():
        safety = destination.with_name(f"{destination.name}.pre-restore-{_utc_stamp(now)}")
        _snapshot(destination, safety)
    _snapshot(source, destination)
    return {"restored": name, "target": str(destination),
            "pre_restore_copy": str(safety) if safety else None,
            "integrity": _integrity(destination)}
