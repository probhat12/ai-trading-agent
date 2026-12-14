"""Weekly forex trading session expressed in New York local time.

The spot forex week opens Sunday 17:00 and closes Friday 17:00
``America/New_York``. Expressed in UTC that instant moves by one hour when the
United States changes between standard and daylight saving time (22:00 UTC in
EST, 21:00 UTC in EDT), so the rule is always evaluated as New York wall-clock
time and then converted. No permanent UTC opening/closing hour is assumed.

Market holidays (for example Christmas Day) are intentionally **not** modelled:
the calendar is a fixed weekly rule, and a holiday simply produces the same
"no new completed candle" outcome the strategy already handles by returning WAIT
or skipping the instrument.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")

OPEN_WEEKDAY = 6  # Sunday (Monday is 0)
OPEN_HOUR = 17  # 17:00 New York time
CLOSE_WEEKDAY = 4  # Friday
CLOSE_HOUR = 17  # 17:00 New York time

SESSION_NOTE = ("Weekly FX session: Sunday 17:00 to Friday 17:00 America/New_York "
                "(22:00 UTC in EST, 21:00 UTC in EDT). Market holidays are not modelled.")


def _new_york(now: datetime | None) -> datetime:
    return (now or datetime.now(UTC)).astimezone(NEW_YORK)


def _at_local(day: datetime, hour: int) -> datetime:
    """``hour``:00 New York wall-clock time on ``day``'s civil date."""
    return day.replace(hour=hour, minute=0, second=0, microsecond=0, tzinfo=NEW_YORK)


def is_forex_open(now: datetime | None = None) -> bool:
    current = _new_york(now)
    weekday = current.weekday()
    if weekday == CLOSE_WEEKDAY:
        return current.hour < CLOSE_HOUR
    if weekday == 5:  # Saturday
        return False
    if weekday == OPEN_WEEKDAY:
        return current.hour >= OPEN_HOUR
    return True


def next_forex_open(now: datetime | None = None) -> datetime:
    """Next Sunday 17:00 America/New_York strictly after ``now``, as UTC."""
    current = _new_york(now)
    days = (OPEN_WEEKDAY - current.weekday()) % 7
    candidate = _at_local(current + timedelta(days=days), OPEN_HOUR)
    if candidate <= current:
        candidate = _at_local(candidate + timedelta(days=7), OPEN_HOUR)
    return candidate.astimezone(UTC)


def forex_market_state(now: datetime | None = None) -> dict:
    current = _new_york(now)
    open_now = is_forex_open(current)
    return {
        "open": open_now,
        "session": "open" if open_now else "weekend_close",
        "next_open_at": None if open_now else next_forex_open(current).isoformat(),
        "timezone": "America/New_York",
        "note": SESSION_NOTE,
    }
