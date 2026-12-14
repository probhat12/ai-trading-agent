import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.data.provider_budget import BudgetExhausted, ProviderBudget

UTC = timezone.utc
NOW = datetime(2026, 1, 5, 14, 30, tzinfo=UTC)  # Monday, mid-session


def budget(tmp_path, *, daily=5, minute=3):
    return ProviderBudget(tmp_path / "budget.sqlite3", daily_limit=daily, minute_limit=minute)


def test_daily_budget_exhaustion_reports_next_utc_midnight(tmp_path):
    governor = budget(tmp_path, daily=2, minute=10)
    governor.reserve(1, now=NOW)
    governor.reserve(1, now=NOW)
    with pytest.raises(BudgetExhausted) as failure:
        governor.reserve(1, now=NOW)
    assert failure.value.window == "daily"
    assert failure.value.retry_at == datetime(2026, 1, 6, tzinfo=UTC)
    assert failure.value.retry_after >= 0


def test_minute_budget_blocks_a_burst_and_recovers_next_minute(tmp_path):
    governor = budget(tmp_path, daily=100, minute=2)
    governor.reserve(1, now=NOW)
    governor.reserve(1, now=NOW)
    with pytest.raises(BudgetExhausted) as failure:
        governor.reserve(1, now=NOW)
    assert failure.value.window == "minute"
    assert failure.value.retry_at == NOW.replace(second=0, microsecond=0) + timedelta(minutes=1)
    governor.reserve(1, now=NOW + timedelta(minutes=1))


def test_daily_allowance_resets_on_a_new_utc_day(tmp_path):
    governor = budget(tmp_path, daily=1, minute=10)
    governor.reserve(1, now=NOW)
    with pytest.raises(BudgetExhausted):
        governor.reserve(1, now=NOW)
    governor.reserve(1, now=NOW + timedelta(days=1))


def test_reservations_persist_across_instances_sharing_one_database(tmp_path):
    path = tmp_path / "shared.sqlite3"
    ProviderBudget(path, daily_limit=3, minute_limit=10).reserve(2, now=NOW)
    with pytest.raises(BudgetExhausted):
        ProviderBudget(path, daily_limit=3, minute_limit=10).reserve(2, now=NOW)


def test_status_reports_remaining_allowance_and_reset_times(tmp_path):
    governor = budget(tmp_path, daily=10, minute=4)
    governor.reserve(3, now=NOW)
    status = governor.status(now=NOW)
    assert status["daily_used"] == 3 and status["daily_remaining"] == 7
    assert status["minute_used"] == 3 and status["minute_remaining"] == 1
    assert status["exhausted"] is False
    assert status["next_daily_reset_at"] == "2026-01-06T00:00:00+00:00"


def test_concurrent_reservations_never_exceed_the_daily_limit(tmp_path):
    governor = budget(tmp_path, daily=10, minute=100)
    granted, refused = [], []

    def worker():
        for _ in range(10):
            try:
                governor.reserve(1, now=NOW)
                granted.append(1)
            except BudgetExhausted:
                refused.append(1)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(granted) == 10 and len(refused) == 30
    assert governor.status(now=NOW)["daily_used"] == 10


def test_invalid_limits_are_rejected():
    with pytest.raises(ValueError):
        ProviderBudget(":memory:", daily_limit=0, minute_limit=5)
    with pytest.raises(ValueError):
        ProviderBudget(":memory:", daily_limit=5, minute_limit=0)


def test_reservations_survive_a_process_restart(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    path = tmp_path / "restart.sqlite3"
    backend = Path(__file__).resolve().parents[1]
    script = ("import sys\n"
              "from app.data.provider_budget import ProviderBudget\n"
              "ProviderBudget(sys.argv[1], daily_limit=5, minute_limit=10).reserve(3)\n")
    subprocess.run([sys.executable, "-c", script, str(path)], check=True, timeout=60,
                   cwd=str(tmp_path), env={**os.environ, "PYTHONPATH": str(backend)})

    # A fresh process opening the same database sees the earlier spending.
    reopened = ProviderBudget(path, daily_limit=5, minute_limit=10)
    status = reopened.status()
    assert status["daily_used"] == 3 and status["daily_remaining"] == 2
    with pytest.raises(BudgetExhausted):
        reopened.reserve(3)
