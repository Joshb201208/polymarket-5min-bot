"""Focused offline tests for ``stock_agent/macro_calendar.py`` and ``macro_calendar.json``."""

from __future__ import annotations

import copy
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from stock_agent.macro_calendar import (
    DEFAULT_MACRO_CALENDAR_PATH,
    ET,
    MACRO_KINDS,
    MacroCalendar,
    default_macro_calendar,
    is_valid,
    load_macro_calendar,
    next_events,
    valid_from,
    valid_through,
)


def test_shipped_macro_calendar_is_weekday_only_sorted_unique_and_complete_for_2026_2027():
    raw = json.loads(DEFAULT_MACRO_CALENDAR_PATH.read_text(encoding="utf-8"))
    assert raw["valid_from"] == "2026-01-01"
    assert raw["valid_through"] == "2027-12-31"
    assert "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm" in raw["source_urls"]
    assert "https://www.bls.gov/schedule/news_release/cpi.htm" in raw["source_urls"]
    assert "https://www.bls.gov/schedule/news_release/empsit.htm" in raw["source_urls"]

    cal = default_macro_calendar()
    assert cal.valid is True
    assert cal.error is None
    assert cal.valid_from == date(2026, 1, 1)
    assert cal.valid_through == date(2027, 12, 31)

    # Raw JSON order matches parsed chronological order
    raw_tuples = [(e["date"], e["time_et"], e["kind"]) for e in raw["events"]]
    assert raw_tuples == sorted(raw_tuples)

    seen_by_kind: dict[str, list[date]] = {k: [] for k in MACRO_KINDS}
    for ev in cal.events:
        assert ev.kind in MACRO_KINDS
        # Every date must be Monday..Friday
        assert ev.date.weekday() < 5, f"{ev.kind} on {ev.date} is a weekend"
        assert ev.at.tzinfo is UTC
        if ev.kind == "fomc":
            assert ev.time_et == "14:00"
            assert ev.source_url == "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
        else:
            assert ev.time_et == "08:30"
            assert ev.source_url.startswith("https://www.bls.gov/schedule/")
        seen_by_kind[ev.kind].append(ev.date)

    # Sorted and strictly unique per kind
    for kind, dates in seen_by_kind.items():
        assert dates == sorted(dates), f"{kind} dates not sorted"
        assert len(dates) == len(set(dates)), f"duplicate {kind} date found"

    # Every month in 2026 and 2027 has 1 CPI and 1 Employment Situation release; 8 FOMC per year
    for yr in (2026, 2027):
        cpi_months = [d.month for d in seen_by_kind["cpi"] if d.year == yr]
        jobs_months = [d.month for d in seen_by_kind["jobs"] if d.year == yr]
        fomc_year = [d for d in seen_by_kind["fomc"] if d.year == yr]
        assert cpi_months == list(range(1, 13))
        assert jobs_months == list(range(1, 13))
        assert len(fomc_year) == 8


def test_timezone_and_dst_conversion_for_est_and_edt_releases():
    cal = default_macro_calendar()
    by_key = {(ev.kind, ev.date): ev for ev in cal.events}

    # Winter EST (UTC-5): Dec 2026 FOMC (14:00 ET -> 19:00 UTC) and CPI (08:30 ET -> 13:30 UTC)
    assert by_key[("fomc", date(2026, 12, 9))].at == datetime(2026, 12, 9, 19, 0, tzinfo=UTC)
    assert by_key[("cpi", date(2026, 12, 10))].at == datetime(2026, 12, 10, 13, 30, tzinfo=UTC)

    # March 2027 DST spring-forward (Sunday 2027-03-14):
    # 2027-03-10 CPI is EST (13:30 UTC); 2027-03-17 FOMC is EDT (18:00 UTC)
    assert by_key[("cpi", date(2027, 3, 10))].at == datetime(2027, 3, 10, 13, 30, tzinfo=UTC)
    assert by_key[("fomc", date(2027, 3, 17))].at == datetime(2027, 3, 17, 18, 0, tzinfo=UTC)

    # Summer EDT (UTC-4): Jun 2027 FOMC (14:00 ET -> 18:00 UTC) and CPI (08:30 ET -> 12:30 UTC)
    assert by_key[("fomc", date(2027, 6, 9))].at == datetime(2027, 6, 9, 18, 0, tzinfo=UTC)
    assert by_key[("cpi", date(2027, 6, 10))].at == datetime(2027, 6, 10, 12, 30, tzinfo=UTC)


def test_next_events_window_filtering_and_post_release_buffer():
    # Tuesday 2026-12-01 10:00 ET -> upcoming through 2026-12-10: jobs (12-04), fomc (12-09), cpi (12-10)
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=ET)
    evs = next_events(t0, through=date(2026, 12, 10))
    assert [(e.kind, e.date) for e in evs] == [
        ("jobs", date(2026, 12, 4)),
        ("fomc", date(2026, 12, 9)),
        ("cpi", date(2026, 12, 10)),
    ]

    # Kind filter
    only_fomc = next_events(t0, through=date(2026, 12, 31), kinds=("fomc",))
    assert [(e.kind, e.date) for e in only_fomc] == [("fomc", date(2026, 12, 9))]

    # Post-release 1-hour buffer pattern used by Slice F:
    # At 2026-12-04 09:00 ET (30 min after 08:30 jobs), `now` excludes 08:30 jobs,
    # whereas `now - 1h` (08:00 ET) still captures the 08:30 jobs event.
    after_jobs = datetime(2026, 12, 4, 9, 0, tzinfo=ET)
    assert next_events(after_jobs, through=date(2026, 12, 4)) == []
    buffered = next_events(after_jobs - timedelta(hours=1), through=date(2026, 12, 4))
    assert [(e.kind, e.date) for e in buffered] == [("jobs", date(2026, 12, 4))]


def test_validity_expires_on_eastern_midnight_and_rejects_hold_past_valid_through():
    assert valid_from() == date(2026, 1, 1)
    assert valid_through() == date(2027, 12, 31)

    # Before valid_from -> invalid
    assert is_valid(date(2025, 12, 31)) is False
    assert is_valid(date(2026, 1, 1)) is True

    # 2028-01-01 04:59 UTC is still 2027-12-31 23:59 EST -> valid!
    just_before_et_midnight = datetime(2028, 1, 1, 4, 59, tzinfo=UTC)
    assert is_valid(just_before_et_midnight) is True

    # 2028-01-01 05:00 UTC is 2028-01-01 00:00 EST -> expired!
    at_et_midnight = datetime(2028, 1, 1, 5, 0, tzinfo=UTC)
    assert is_valid(at_et_midnight) is False

    # 7-session hold starting late Dec 2027 crossing into Jan 2028 -> incomplete!
    late_dec = datetime(2027, 12, 28, 15, 0, tzinfo=ET)
    assert is_valid(late_dec, through=date(2027, 12, 31)) is True
    assert is_valid(late_dec, through=date(2028, 1, 5)) is False

    # Naive datetimes fail closed on is_valid and raise ValueError on next_events
    naive_now = datetime(2026, 12, 1, 15, 0)
    assert is_valid(naive_now) is False
    with pytest.raises(ValueError, match="timezone-aware"):
        next_events(naive_now)
    with pytest.raises(ValueError, match="timezone-aware"):
        next_events(datetime(2026, 12, 1, 15, 0, tzinfo=UTC), through=naive_now)
    with pytest.raises(ValueError, match="unknown macro event kinds"):
        next_events(datetime(2026, 12, 1, 15, 0, tzinfo=UTC), kinds=("gdp",))


def test_malformed_or_missing_calendar_fails_closed(tmp_path: Path):
    now = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)

    # Missing file
    missing = tmp_path / "does_not_exist.json"
    assert is_valid(now, path=missing) is False
    assert next_events(now, path=missing) == []

    # Invalid JSON syntax
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    assert is_valid(now, path=bad_json) is False
    assert next_events(now, path=bad_json) == []

    base = json.loads(DEFAULT_MACRO_CALENDAR_PATH.read_text(encoding="utf-8"))

    # Weekend event rejected
    weekend_payload = copy.deepcopy(base)
    weekend_payload["events"][0]["date"] = "2026-01-10"  # Saturday
    assert MacroCalendar.from_mapping(weekend_payload).valid is False

    # Duplicate (kind, date) rejected
    dup_payload = copy.deepcopy(base)
    dup_payload["events"].insert(1, copy.deepcopy(dup_payload["events"][0]))
    assert MacroCalendar.from_mapping(dup_payload).valid is False

    # Unsorted events rejected
    unsorted_payload = copy.deepcopy(base)
    unsorted_payload["events"][0], unsorted_payload["events"][1] = (
        unsorted_payload["events"][1],
        unsorted_payload["events"][0],
    )
    assert MacroCalendar.from_mapping(unsorted_payload).valid is False

    # Missing one of the three required series rejected
    missing_fomc = copy.deepcopy(base)
    missing_fomc["events"] = [e for e in missing_fomc["events"] if e["kind"] != "fomc"]
    assert MacroCalendar.from_mapping(missing_fomc).valid is False

    # Non-HTTPS source_url rejected
    http_url = copy.deepcopy(base)
    http_url["events"][0]["source_url"] = "http://www.bls.gov/schedule/news_release/empsit.htm"
    cal_http = load_macro_calendar(_write_json(tmp_path / "http.json", http_url))
    assert cal_http.valid is False
    assert cal_http.is_valid(now) is False
    assert cal_http.next_events(now) == []


def _write_json(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path
