"""Bounded US core-session policy for IBKR; no weekday fallback beyond coverage.

Holiday and early close dates: https://www.nyse.com/trade/hours-calendars
The desk deliberately uses the equity core boundary even for products with
longer trading sessions. Refresh the table before the published horizon ends
and after any new exchange notice; verify nearby sessions against LiquidHours.
"""

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from stock_agent.broker import BrokerError, CalendarDay, MarketClock

ET = ZoneInfo("America/New_York")
FIRST_DATE = date(2026, 1, 1)
LAST_DATE = date(2028, 12, 31)

_HOLIDAYS = frozenset(
    date.fromisoformat(day)
    for day in (
        "2026-01-01", "2026-01-19", "2026-02-16", "2026-04-03", "2026-05-25",
        "2026-06-19", "2026-07-03", "2026-09-07", "2026-11-26", "2026-12-25",
        "2027-01-01", "2027-01-18", "2027-02-15", "2027-03-26", "2027-05-31",
        "2027-06-18", "2027-07-05", "2027-09-06", "2027-11-25", "2027-12-24",
        "2028-01-17", "2028-02-21", "2028-04-14", "2028-05-29", "2028-06-19",
        "2028-07-04", "2028-09-04", "2028-11-23", "2028-12-25",
    )
)
_EARLY_CLOSES = frozenset(
    date.fromisoformat(day)
    for day in ("2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24")
)
_DAY = timedelta(days=1)
_OPEN = time(9, 30)


def _hours(day: date) -> tuple[time, time] | None:
    if not FIRST_DATE <= day <= LAST_DATE:
        raise BrokerError("bad_response", "US market calendar is outside its reviewed coverage")
    if day.weekday() >= 5 or day in _HOLIDAYS:
        return None
    return _OPEN, time(13 if day in _EARLY_CLOSES else 16)


def calendar_days(start: date, end: date) -> list[CalendarDay]:
    """Attest an inclusive range or raise; never return partial coverage."""
    if start > end:
        raise BrokerError("bad_response", "US market calendar range is invalid")
    _hours(start)
    _hours(end)
    result = []
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        if (hours := _hours(day)) is not None:
            result.append(CalendarDay(date=day, open=hours[0].isoformat(timespec="minutes"),
                                      close=hours[1].isoformat(timespec="minutes")))
    return result


def market_clock(server_time: datetime) -> MarketClock:
    """Build a desk clock from a successfully fetched, aware Gateway time.

    The existing MarketCalendar checks freshness independently. When verified
    nearby broker hours disagree, the adapter must refuse this clock.
    """
    if server_time.tzinfo is None or server_time.utcoffset() is None:
        raise BrokerError("bad_response", "IBKR Gateway time has no time zone")
    now = server_time.astimezone(ET)
    day = now.date()
    opened = False
    next_open = next_close = None
    while next_open is None or next_close is None:
        if (hours := _hours(day)) is not None:
            start, end = (datetime.combine(day, wall, ET) for wall in hours)
            opened = opened or start <= now < end
            if next_open is None and start > now:
                next_open = start
            if next_close is None and end > now:
                next_close = end
        day += _DAY
    return MarketClock(is_open=opened, timestamp=server_time.astimezone(UTC),
                       next_open=next_open, next_close=next_close)
