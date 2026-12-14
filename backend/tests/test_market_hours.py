from datetime import datetime, timezone

from app.data.market_hours import forex_market_state, is_forex_open, next_forex_open

UTC = timezone.utc

# US daylight saving in 2026: starts Sunday 2026-03-08, ends Sunday 2026-11-01.
WINTER_FRIDAY = datetime(2026, 1, 2, 22, 0, tzinfo=UTC)      # Friday 17:00 EST
WINTER_SUNDAY = datetime(2026, 1, 4, 22, 0, tzinfo=UTC)      # Sunday 17:00 EST
SUMMER_FRIDAY = datetime(2026, 7, 3, 21, 0, tzinfo=UTC)      # Friday 17:00 EDT
SUMMER_SUNDAY = datetime(2026, 7, 5, 21, 0, tzinfo=UTC)      # Sunday 17:00 EDT


def test_winter_session_opens_and_closes_at_2200_utc():
    # EST is UTC-5, so the New York 17:00 boundary lands on 22:00 UTC.
    assert is_forex_open(WINTER_FRIDAY.replace(hour=21, minute=59)) is True
    assert is_forex_open(WINTER_FRIDAY) is False
    assert is_forex_open(WINTER_SUNDAY.replace(hour=21, minute=59)) is False
    assert is_forex_open(WINTER_SUNDAY) is True
    assert next_forex_open(datetime(2026, 1, 2, 23, 0, tzinfo=UTC)) == WINTER_SUNDAY


def test_summer_session_opens_and_closes_at_2100_utc():
    # EDT is UTC-4, so the same New York 17:00 boundary lands on 21:00 UTC.
    assert is_forex_open(SUMMER_FRIDAY.replace(hour=20, minute=59)) is True
    assert is_forex_open(SUMMER_FRIDAY) is False
    assert is_forex_open(SUMMER_SUNDAY.replace(hour=20, minute=59)) is False
    assert is_forex_open(SUMMER_SUNDAY) is True
    assert next_forex_open(datetime(2026, 7, 3, 22, 0, tzinfo=UTC)) == SUMMER_SUNDAY


def test_weekend_is_closed_and_midweek_is_open():
    saturday = datetime(2026, 1, 3, 12, 0, tzinfo=UTC)
    assert not is_forex_open(saturday)
    assert not is_forex_open(datetime(2026, 7, 4, 12, 0, tzinfo=UTC))
    for moment in (datetime(2026, 1, 5, 9, 0, tzinfo=UTC),   # Monday
                   datetime(2026, 1, 8, 3, 30, tzinfo=UTC),  # Thursday, quiet hours
                   datetime(2026, 7, 8, 1, 0, tzinfo=UTC)):  # Wednesday
        assert is_forex_open(moment)


def test_sunday_opening_and_friday_closing_are_inclusive_and_exclusive():
    assert is_forex_open(WINTER_SUNDAY) is True                   # opening instant is open
    assert is_forex_open(WINTER_SUNDAY.replace(minute=1)) is True
    assert is_forex_open(WINTER_FRIDAY) is False                  # closing instant is closed
    assert is_forex_open(WINTER_FRIDAY.replace(hour=21, minute=59, second=59)) is True


def test_friday_evening_reports_the_upcoming_sunday_open():
    state = forex_market_state(datetime(2026, 1, 2, 23, 30, tzinfo=UTC))
    assert state["open"] is False and state["session"] == "weekend_close"
    assert state["next_open_at"] == "2026-01-04T22:00:00+00:00"
    assert state["timezone"] == "America/New_York"
    assert "holidays are not modelled" in state["note"]
    assert forex_market_state(datetime(2026, 1, 5, 12, 0, tzinfo=UTC))["next_open_at"] is None


def test_spring_forward_week_keeps_the_new_york_boundary():
    # Friday 2026-03-06 is still EST; Sunday 2026-03-08 is already EDT.
    assert is_forex_open(datetime(2026, 3, 6, 21, 59, tzinfo=UTC)) is True
    assert is_forex_open(datetime(2026, 3, 6, 22, 0, tzinfo=UTC)) is False
    assert next_forex_open(datetime(2026, 3, 6, 23, 0, tzinfo=UTC)) == \
        datetime(2026, 3, 8, 21, 0, tzinfo=UTC)
    # The 21:00 UTC hour that was inside the Friday session a week earlier is now
    # the Sunday opening instant.
    assert is_forex_open(datetime(2026, 2, 27, 21, 30, tzinfo=UTC)) is True  # Friday, EST
    assert is_forex_open(datetime(2026, 3, 8, 20, 59, tzinfo=UTC)) is False


def test_fall_back_week_keeps_the_new_york_boundary():
    # Friday 2026-10-30 is still EDT; Sunday 2026-11-01 is already EST.
    assert is_forex_open(datetime(2026, 10, 30, 20, 59, tzinfo=UTC)) is True
    assert is_forex_open(datetime(2026, 10, 30, 21, 0, tzinfo=UTC)) is False
    assert next_forex_open(datetime(2026, 10, 30, 22, 0, tzinfo=UTC)) == \
        datetime(2026, 11, 1, 22, 0, tzinfo=UTC)
    # A week later the same 21:00 UTC hour is still inside the Friday session.
    assert is_forex_open(datetime(2026, 11, 6, 21, 30, tzinfo=UTC)) is True  # Friday, EST
    assert is_forex_open(datetime(2026, 11, 1, 21, 59, tzinfo=UTC)) is False


def test_session_rule_is_stable_across_a_full_spring_forward_week():
    # Opening and closing instants differ by one UTC hour either side of the change.
    before = next_forex_open(datetime(2026, 3, 1, 12, 0, tzinfo=UTC))
    after = next_forex_open(datetime(2026, 3, 8, 12, 0, tzinfo=UTC))
    assert before == datetime(2026, 3, 1, 22, 0, tzinfo=UTC)
    assert after == datetime(2026, 3, 8, 21, 0, tzinfo=UTC)
    assert (before - after).total_seconds() == -7 * 24 * 3600 + 3600
