from datetime import UTC, date, datetime, timedelta

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.calendar import ET, calendar_days, market_clock


@pytest.mark.parametrize(("start", "expected"), [
    (date(2026, 11, 26), [(27, "13:00")]),
    (date(2026, 12, 24), [(24, "13:00")]),
    (date(2027, 6, 18), []),
    (date(2027, 12, 24), []),
    (date(2028, 7, 3), [(3, "13:00"), (5, "16:00")]),
])
def test_reviewed_holidays_and_early_closes(start, expected):
    rows = calendar_days(start, start + timedelta(days=2))
    assert [(row.date.day, row.close) for row in rows] == expected
    assert all(row.open == "09:30" for row in rows)


def test_half_day_gates_and_calendar_transition():
    opening = datetime(2026, 11, 27, 9, 30, tzinfo=ET)
    closing = datetime(2026, 11, 27, 13, tzinfo=ET)
    next_open = datetime(2026, 11, 30, 9, 30, tzinfo=ET)
    early = market_clock(opening - timedelta(seconds=1))
    assert not early.is_open and early.next_open == opening and early.next_close == closing
    core = market_clock(opening)
    assert core.is_open and core.next_open == next_open and core.next_close == closing
    after = market_clock(closing)
    assert not after.is_open and after.next_open == next_open and after.next_close.hour == 16


def test_gateway_clock_preserves_utc_time_and_dst_boundary():
    friday = datetime(2027, 3, 12, 20, 0, tzinfo=UTC)
    clock = market_clock(friday)
    assert clock.timestamp == friday and clock.is_open
    assert clock.next_close.astimezone(UTC) == friday + timedelta(hours=1)
    assert clock.next_open.astimezone(UTC) == datetime(2027, 3, 15, 13, 30, tzinfo=UTC)


def test_full_scheduler_window_includes_trusted_holiday_gap_and_120_day_horizon():
    today = date(2026, 11, 24)
    rows = calendar_days(today - timedelta(days=7), today + timedelta(days=120))
    assert rows[0].date == date(2026, 11, 17)
    assert rows[-1].date == date(2027, 3, 24)
    assert date(2026, 11, 26) not in {row.date for row in rows}


def test_missing_coverage_is_not_a_partial_calendar_or_fabricated_clock():
    with pytest.raises(BrokerError, match="outside its reviewed coverage"):
        calendar_days(date(2028, 12, 29), date(2029, 1, 2))
    with pytest.raises(BrokerError, match="outside its reviewed coverage"):
        market_clock(datetime(2028, 12, 29, 12, tzinfo=ET))
    with pytest.raises(BrokerError, match="no time zone"):
        market_clock(datetime(2026, 11, 24, 10))
