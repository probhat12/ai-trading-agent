#!/usr/bin/env python3
"""Operator CLI for BANKRUPT AI database backups, verification and restore.

Run from the ``backend/`` directory (or pass ``--cwd`` sensitive env paths):

    python scripts/db_admin.py backup --destination /var/backups/bankrupt-ai
    python scripts/db_admin.py verify /var/backups/bankrupt-ai/manifest-20261207T000000Z.json
    python scripts/db_admin.py integrity
    python scripts/db_admin.py restore MANIFEST --name signals --target data/signals.sqlite3 --force
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ops.backup import (backup_databases, integrity_report,  # noqa: E402
                            restore_from_manifest, verify_backup)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BANKRUPT AI SQLite operations")
    sub = parser.add_subparsers(dest="command", required=True)

    backup = sub.add_parser("backup", help="create consistent snapshots and a manifest")
    backup.add_argument("--destination", required=True)

    verify = sub.add_parser("verify", help="verify a backup manifest")
    verify.add_argument("manifest")

    sub.add_parser("integrity", help="run PRAGMA integrity_check on live databases")

    restore = sub.add_parser("restore", help="restore one database from a manifest")
    restore.add_argument("manifest")
    restore.add_argument("--name", required=True, choices=["auth", "signals", "whales", "predictions",
                                                            "market_snapshots", "provider_budget"])
    restore.add_argument("--target", required=True)
    restore.add_argument("--force", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            result = backup_databases(args.destination)
        elif args.command == "verify":
            result = verify_backup(args.manifest)
        elif args.command == "integrity":
            result = integrity_report()
        else:
            result = restore_from_manifest(args.manifest, args.name, args.target,
                                           force=args.force)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": type(exc).__name__, "detail": str(exc)}))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
