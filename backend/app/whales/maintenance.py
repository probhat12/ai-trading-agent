"""Operator commands for whale storage backup, summaries and retention.

Read-only by default. ``prune`` is the only destructive command and it refuses to
run without ``--confirm``: it always takes a verified database snapshot first,
then a verified archive, and only then deletes rows past retention.

Run from ``backend/``::

    python -m app.whales.maintenance status
    python -m app.whales.maintenance summaries --limit 48
    python -m app.whales.maintenance backup
    python -m app.whales.maintenance prune --confirm
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from app.main import _load_local_env
from app.whales.models import WhaleSettings
from app.whales.repository import WhaleRepository


def _repository() -> WhaleRepository:
    settings = WhaleSettings.from_env()
    path = os.getenv("WHALE_DB_PATH", "data/whales.sqlite3")
    return WhaleRepository(path, retention_days=settings.retention_days,
                           archive_dir=os.getenv("WHALE_ARCHIVE_DIR") or None)


def main(argv: list[str] | None = None) -> int:
    _load_local_env()
    parser = argparse.ArgumentParser(prog="whale-storage",
                                     description="Inspect, back up or prune whale intelligence storage.")
    commands = parser.add_subparsers(dest="command")
    status = commands.add_parser("status", help="Show storage footprint and the dry-run cleanup plan.")
    status.add_argument("--max-db-mb", type=int, default=None)
    summaries = commands.add_parser("summaries", help="Show preserved hourly trade summaries.")
    summaries.add_argument("--limit", type=int, default=48)
    commands.add_parser("backup", help="Take and verify a database snapshot.")
    prune = commands.add_parser("prune", help="Back up, archive and delete rows past retention.")
    prune.add_argument("--confirm", action="store_true",
                       help="Required. Deletes rows only after verified backup and archive.")
    arguments = parser.parse_args(argv)
    settings = WhaleSettings.from_env()
    repository = _repository()
    command = arguments.command or "status"
    if command == "status":
        cap = arguments.max_db_mb or settings.max_database_mb
        print(json.dumps({"status": repository.storage_status(max_database_mb=cap),
                          "cleanup_plan": repository.cleanup_plan(now=_now())}, indent=2))
        return 0
    if command == "summaries":
        print(json.dumps({"items": repository.list_trade_summaries(limit=arguments.limit)},
                         indent=2))
        return 0
    if command == "backup":
        result = repository.backup_database(now=_now())
        print(json.dumps(result, indent=2))
        return 0 if result.get("verified") else 1
    if command == "prune":
        plan = repository.cleanup_plan(now=_now())
        if not arguments.confirm:
            print(json.dumps({"plan": plan, "delete_performed": False,
                              "reason": "Re-run with --confirm to back up, archive and delete."},
                             indent=2))
            return 0
        if not plan["events_eligible"] and not plan["summaries_eligible"]:
            print(json.dumps({"plan": plan, "delete_performed": False,
                              "reason": "Nothing is past retention."}, indent=2))
            return 0
        result = repository.archive_and_prune(now=_now(), require_backup=True)
        print(json.dumps(result, indent=2))
        return 0 if result.get("verified") else 1
    parser.print_help()
    return 2


def _now():
    from app.whales.models import utc_now

    return utc_now()


if __name__ == "__main__":
    sys.exit(main())
