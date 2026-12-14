from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.ops.backup import (backup_databases, integrity_report, load_manifest,
                            restore_from_manifest, verify_backup)


def _make_database(path: Path, rows: int = 3) -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT)")
        connection.executemany("INSERT INTO records(value) VALUES(?)",
                               [(f"row-{index}",) for index in range(rows)])
        connection.commit()
    finally:
        connection.close()
    return path


def test_backup_captures_wal_data_and_verifies(tmp_path):
    source = _make_database(tmp_path / "signals.sqlite3", rows=5)
    destination = tmp_path / "backups"
    result = backup_databases(destination, databases={"signals": str(source)})
    manifest = Path(result["manifest"])
    assert manifest.is_file()
    assert result["databases"][0]["integrity"] == "ok"
    assert result["databases"][0]["table_counts"]["records"] == 5
    assert result["skipped"] == []

    verified = verify_backup(manifest)
    assert verified["ok"] is True and verified["verified"] == 1


def test_verify_detects_tampering(tmp_path):
    source = _make_database(tmp_path / "signals.sqlite3")
    result = backup_databases(tmp_path / "backups", databases={"signals": str(source)})
    manifest = Path(result["manifest"])
    backup_file = manifest.parent / result["databases"][0]["file"]
    with backup_file.open("ab") as handle:
        handle.write(b"tampered")
    verified = verify_backup(manifest)
    assert verified["ok"] is False
    assert any("SHA-256 mismatch" in problem for problem in verified["problems"])


def test_manifest_is_json_and_rejects_non_manifest(tmp_path):
    source = _make_database(tmp_path / "signals.sqlite3")
    result = backup_databases(tmp_path / "backups", databases={"signals": str(source)})
    data = json.loads(Path(result["manifest"]).read_text())
    assert data["version"] == 1 and data["databases"][0]["name"] == "signals"
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"hello": "world"}))
    with pytest.raises(ValueError):
        load_manifest(bad)


def test_restore_requires_force_and_keeps_pre_restore_copy(tmp_path):
    source = _make_database(tmp_path / "signals.sqlite3", rows=2)
    result = backup_databases(tmp_path / "backups", databases={"signals": str(source)})
    manifest = Path(result["manifest"])
    target = _make_database(tmp_path / "target.sqlite3", rows=7)
    with pytest.raises(FileExistsError):
        restore_from_manifest(manifest, "signals", target)
    restored = restore_from_manifest(manifest, "signals", target, force=True)
    assert restored["integrity"] == "ok"
    safety = Path(restored["pre_restore_copy"])
    assert safety.is_file()
    connection = sqlite3.connect(target)
    try:
        assert connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 2
    finally:
        connection.close()
    connection = sqlite3.connect(safety)
    try:
        assert connection.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 7
    finally:
        connection.close()


def test_integrity_report_handles_missing_and_live_databases(tmp_path):
    live = _make_database(tmp_path / "live.sqlite3")
    report = integrity_report({"live": str(live), "absent": str(tmp_path / "absent.sqlite3")})
    assert report["live"]["status"] == "ok"
    assert report["live"]["table_counts"]["records"] == 3
    assert report["absent"]["status"] == "missing"
