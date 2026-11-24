"""Authoritative static US macro release calendar (FOMC, CPI, Employment Situation).

Pure offline loader backed by ``stock_agent/data/macro_calendar.json`` so ETF
options selection and research proof gates can fail closed when the published
schedule expires or is malformed, without making network calls at runtime.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

MacroEventKind = Literal["fomc", "cpi", "jobs"]
MACRO_KINDS: tuple[MacroEventKind, ...] = ("fomc", "cpi", "jobs")
_KIND_SET: frozenset[str] = frozenset(MACRO_KINDS)

DEFAULT_MACRO_CALENDAR_PATH: Path = Path(__file__).resolve().parent / "data" / "macro_calendar.json"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})$")


@dataclass(frozen=True)
class MacroEvent:
    """Single scheduled official macro release."""

    kind: MacroEventKind
    date: date
    time_et: str
    at: datetime
    source_url: str

    @property
    def at_et(self) -> datetime:
        return self.at.astimezone(ET)


def _parse_strict_date(raw: Any) -> date | None:
    if not isinstance(raw, str) or not _DATE_RE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _parse_strict_time_et(raw: Any) -> time | None:
    if not isinstance(raw, str):
        return None
    m = _TIME_RE.match(raw)
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        return None
    return time(hour=hh, minute=mm)


def _parse_retrieved_at(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if _parse_strict_date(s) is not None:
        return s
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return s


def _is_aware_datetime(val: Any) -> bool:
    return isinstance(val, datetime) and val.tzinfo is not None and val.utcoffset() is not None


def _to_et_date(val: datetime | date) -> date | None:
    if isinstance(val, datetime):
        if not _is_aware_datetime(val):
            return None
        return val.astimezone(ET).date()
    if isinstance(val, date):
        return val
    return None


@dataclass(frozen=True)
class MacroCalendar:
    """Validated immutable view over ``macro_calendar.json``."""

    events: tuple[MacroEvent, ...]
    retrieved_at: str | None
    valid_from: date | None
    valid_through: date | None
    source_urls: tuple[str, ...]
    valid: bool
    error: str | None = None

    @classmethod
    def invalid(cls, reason: str) -> MacroCalendar:
        return cls(
            events=(),
            retrieved_at=None,
            valid_from=None,
            valid_through=None,
            source_urls=(),
            valid=False,
            error=reason,
        )

    @classmethod
    def from_mapping(cls, payload: Any) -> MacroCalendar:
        if not isinstance(payload, Mapping):
            return cls.invalid("root must be a JSON object")

        retrieved_at = _parse_retrieved_at(payload.get("retrieved_at"))
        if retrieved_at is None:
            return cls.invalid("missing or invalid retrieved_at")

        valid_through_dt = _parse_strict_date(payload.get("valid_through"))
        if valid_through_dt is None:
            return cls.invalid("missing or invalid valid_through")

        raw_valid_from = payload.get("valid_from")
        valid_from_dt: date | None = None
        if raw_valid_from is not None:
            valid_from_dt = _parse_strict_date(raw_valid_from)
            if valid_from_dt is None:
                return cls.invalid("invalid valid_from")
            if valid_from_dt > valid_through_dt:
                return cls.invalid("valid_from exceeds valid_through")

        urls: list[str] = []
        raw_urls = payload.get("source_urls")
        if isinstance(raw_urls, list):
            for u in raw_urls:
                if not isinstance(u, str) or not u.startswith("https://"):
                    return cls.invalid("invalid URL in source_urls")
                urls.append(u)
        raw_sources = payload.get("sources")
        if isinstance(raw_sources, Mapping):
            for v in raw_sources.values():
                items = [v] if isinstance(v, str) else (v if isinstance(v, list) else None)
                if items is None or not items:
                    return cls.invalid("invalid sources mapping")
                for u in items:
                    if not isinstance(u, str) or not u.startswith("https://"):
                        return cls.invalid("invalid URL in sources")
                    if u not in urls:
                        urls.append(u)
        if not urls:
            return cls.invalid("missing source URLs")

        raw_events = payload.get("events")
        if not isinstance(raw_events, list) or not raw_events:
            return cls.invalid("events must be a non-empty list")

        parsed_events: list[MacroEvent] = []
        seen_per_kind: set[tuple[str, date]] = set()
        kinds_present: set[str] = set()

        for idx, item in enumerate(raw_events):
            if not isinstance(item, Mapping):
                return cls.invalid(f"event[{idx}] must be an object")
            kind = item.get("kind")
            if not isinstance(kind, str) or kind not in _KIND_SET:
                return cls.invalid(f"event[{idx}] has invalid kind")
            ev_date = _parse_strict_date(item.get("date"))
            if ev_date is None:
                return cls.invalid(f"event[{idx}] has invalid date")
            if ev_date.weekday() >= 5:
                return cls.invalid(f"event[{idx}] falls on a weekend ({ev_date.isoformat()})")
            ev_time = _parse_strict_time_et(item.get("time_et"))
            if ev_time is None:
                return cls.invalid(f"event[{idx}] has invalid time_et")
            src_url = item.get("source_url")
            if not isinstance(src_url, str) or not src_url.startswith("https://"):
                return cls.invalid(f"event[{idx}] has invalid source_url")

            key = (kind, ev_date)
            if key in seen_per_kind:
                return cls.invalid(f"duplicate ({kind}, {ev_date.isoformat()}) entry")
            seen_per_kind.add(key)
            kinds_present.add(kind)

            dt_et = datetime.combine(ev_date, ev_time, tzinfo=ET)
            dt_utc = dt_et.astimezone(UTC)
            parsed_events.append(
                MacroEvent(
                    kind=kind,  # type: ignore[arg-type]
                    date=ev_date,
                    time_et=item["time_et"],
                    at=dt_utc,
                    source_url=src_url,
                )
            )

        if kinds_present != _KIND_SET:
            missing = sorted(_KIND_SET - kinds_present)
            return cls.invalid(f"missing required event series: {','.join(missing)}")

        for prev, curr in zip(parsed_events, parsed_events[1:]):
            if (curr.at, curr.kind) < (prev.at, prev.kind):
                return cls.invalid("events are not sorted chronologically")

        if valid_from_dt is None:
            valid_from_dt = parsed_events[0].date

        return cls(
            events=tuple(parsed_events),
            retrieved_at=retrieved_at,
            valid_from=valid_from_dt,
            valid_through=valid_through_dt,
            source_urls=tuple(urls),
            valid=True,
            error=None,
        )

    @classmethod
    def from_path(cls, path: Path | str | None = None) -> MacroCalendar:
        target = Path(path) if path is not None else DEFAULT_MACRO_CALENDAR_PATH
        try:
            raw_text = target.read_text(encoding="utf-8")
        except OSError as exc:
            return cls.invalid(f"unreadable calendar file: {type(exc).__name__}")
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return cls.invalid(f"malformed JSON: {exc.msg}")
        return cls.from_mapping(payload)

    def is_valid(
        self,
        now: datetime | date,
        *,
        through: datetime | date | None = None,
    ) -> bool:
        """Return True iff the calendar is well-formed and covers ``now`` (and ``through``) in ET."""
        if not self.valid or self.valid_through is None:
            return False
        now_et = _to_et_date(now)
        if now_et is None:
            return False
        if self.valid_from is not None and now_et < self.valid_from:
            return False
        if now_et > self.valid_through:
            return False
        if through is not None:
            through_et = _to_et_date(through)
            if through_et is None:
                return False
            if self.valid_from is not None and through_et < self.valid_from:
                return False
            if through_et > self.valid_through:
                return False
        return True

    def next_events(
        self,
        now: datetime,
        *,
        through: datetime | date | None = None,
        kinds: Collection[str] | None = None,
    ) -> list[MacroEvent]:
        """Return upcoming macro releases with ``event.at >= now`` (sorted ascending by UTC instant)."""
        if not _is_aware_datetime(now):
            raise ValueError("now must be a timezone-aware datetime")

        end_utc: datetime | None = None
        if through is not None:
            if isinstance(through, datetime):
                if not _is_aware_datetime(through):
                    raise ValueError("through datetime must be timezone-aware")
                end_utc = through.astimezone(UTC)
            elif isinstance(through, date):
                end_utc = datetime.combine(through, time(23, 59, 59, 999999), tzinfo=ET).astimezone(UTC)
            else:
                raise TypeError("through must be a date, timezone-aware datetime, or None")

        kind_filter: frozenset[str] | None = None
        if kinds is not None:
            unknown = set(kinds) - _KIND_SET
            if unknown:
                raise ValueError(f"unknown macro event kinds: {sorted(unknown)}")
            kind_filter = frozenset(kinds)

        if not self.valid:
            return []

        start_utc = now.astimezone(UTC)
        return [
            ev
            for ev in self.events
            if ev.at >= start_utc
            and (end_utc is None or ev.at <= end_utc)
            and (kind_filter is None or ev.kind in kind_filter)
        ]


@lru_cache(maxsize=4)
def _cached_calendar(resolved_path: str) -> MacroCalendar:
    return MacroCalendar.from_path(resolved_path)


def load_macro_calendar(path: Path | str | None = None) -> MacroCalendar:
    """Load and validate a macro calendar from ``path`` (uncached when custom path is mutated in tests)."""
    if path is None:
        return _cached_calendar(str(DEFAULT_MACRO_CALENDAR_PATH))
    return MacroCalendar.from_path(path)


def default_macro_calendar() -> MacroCalendar:
    return _cached_calendar(str(DEFAULT_MACRO_CALENDAR_PATH))


def valid_from(*, path: Path | str | None = None) -> date | None:
    return load_macro_calendar(path).valid_from


def valid_through(*, path: Path | str | None = None) -> date | None:
    return load_macro_calendar(path).valid_through


def is_valid(
    now: datetime | date,
    *,
    through: datetime | date | None = None,
    path: Path | str | None = None,
) -> bool:
    return load_macro_calendar(path).is_valid(now, through=through)


def next_events(
    now: datetime,
    *,
    through: datetime | date | None = None,
    kinds: Collection[str] | None = None,
    path: Path | str | None = None,
) -> list[MacroEvent]:
    return load_macro_calendar(path).next_events(now, through=through, kinds=kinds)


__all__ = [
    "DEFAULT_MACRO_CALENDAR_PATH",
    "ET",
    "MACRO_KINDS",
    "MacroCalendar",
    "MacroEvent",
    "MacroEventKind",
    "default_macro_calendar",
    "is_valid",
    "load_macro_calendar",
    "next_events",
    "valid_from",
    "valid_through",
]
