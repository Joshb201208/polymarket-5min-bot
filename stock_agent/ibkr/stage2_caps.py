"""Stage 2 sizing caps as configuration (Stage 2 items 5 and 6, lead 8 Dec 2026).
Pure functions, no I/O. Stage 2 fast path (STAGE_CAP = 2): the binding launch caps are the
Stage 2 envelope (stage2_envelope); this schedule is not wired to any send.


- Risk's numbers (8 Dec): trading days 1-2 of Stage 2: at most US$1,000 per position and
  US$3,000 invested; days 3-5: US$1,250 and US$4,000. Configured as one comma list per
  cap, one entry per Stage 2 trading day (IBKR_S2_POSITION_CAPS_USD,
  IBKR_S2_INVESTED_CAPS_USD). A day beyond the list = no new entry (fail closed).
- The code ceilings below are Risk's highest numbers: configuration can lower a cap but
  never raise it above them (same rule as IBKR_ENTRY_STAGE, which can only lower).
- Item 6: exposure = own held positions (marked) + working own opening orders (bounded
  debit) + own orders whose outcome is unknown (bounded debit). Any unknown amount = no
  new entry.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from stock_agent.ibkr.entry_fence import FenceRefused, session_hours

POSITION_CEILING_USD = Decimal(1250)
INVESTED_CEILING_USD = Decimal(4000)
DEFAULT_POSITION_CAPS = "1000,1000,1250,1250,1250"
DEFAULT_INVESTED_CAPS = "3000,3000,4000,4000,4000"
MAX_SCHEDULE_DAYS = 20
_MAX_SCAN_DAYS = 60          # calendar days scanned for a day index (fail closed beyond)


def parse_schedule(raw: Any, ceiling: Decimal, what: str) -> tuple[Decimal, ...]:
    """A comma list of positive USD amounts, each at most ``ceiling``; raises ValueError."""
    parts = [p.strip() for p in str(raw if raw is not None else "").split(",")]
    if not parts or parts == [""] or len(parts) > MAX_SCHEDULE_DAYS:
        raise ValueError(f"{what}: 1 to {MAX_SCHEDULE_DAYS} comma-separated USD amounts")
    out = []
    for p in parts:
        try:
            d = Decimal(p)
        except InvalidOperation:
            raise ValueError(f"{what}: {p!r} is not an amount") from None
        if not d.is_finite() or d <= 0 or d > ceiling:
            raise ValueError(f"{what}: each amount must be above 0 and at most {ceiling} USD")
        out.append(d)
    return tuple(out)


def trading_day_index(since: date, today: date) -> int:
    """1-based count of NY regular sessions from ``since`` to ``today`` (both included).
    Raises ValueError when today is not a session, is before since, or is too far out."""
    if today < since:
        raise ValueError("the New York day is before the Stage 2 start day")
    if (today - since).days > _MAX_SCAN_DAYS:
        raise ValueError("the Stage 2 start day is too far back for the configured schedule")
    if session_hours(today) is None:
        raise ValueError("today is not a New York trading day")
    n, d = 0, since
    while d <= today:
        if session_hours(d) is not None:
            n += 1
        d += timedelta(days=1)
    return n


def caps_for(day_index: int, position_caps: tuple[Decimal, ...],
             invested_caps: tuple[Decimal, ...]) -> tuple[Decimal, Decimal]:
    if type(day_index) is not int or day_index < 1:
        raise FenceRefused("the Stage 2 trading day is unknown")
    if day_index > len(position_caps) or day_index > len(invested_caps):
        raise FenceRefused(f"Stage 2 trading day {day_index} is beyond the configured cap schedule")
    return position_caps[day_index - 1], invested_caps[day_index - 1]


def _amount(v: Any) -> Decimal | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = v if isinstance(v, Decimal) else Decimal(str(v))
    except InvalidOperation:
        return None
    return d if d.is_finite() and d >= 0 else None


def exposure(held: dict[str, Any], working: Iterable[tuple[str, Any]],
             unknown: Iterable[tuple[str, Any]]) -> tuple[dict[str, Decimal], Decimal] | None:
    """(USD per symbol, USD total) of own held + working + unknown; None if any is unknown."""
    per: dict[str, Decimal] = {}
    for sym, v in [*held.items(), *working, *unknown]:
        d = _amount(v)
        if d is None or not str(sym or "").strip():
            return None
        per[str(sym)] = per.get(str(sym), Decimal(0)) + d
    return per, sum(per.values(), Decimal(0))


def check(symbol: str, cost: Any, exp: tuple[dict[str, Decimal], Decimal] | None,
          position_cap: Decimal, invested_cap: Decimal) -> None:
    """Refuse an opening of ``cost`` USD all-in that would take the symbol's position or the
    total invested over its cap. Unknown cost or exposure = refused."""
    c = _amount(cost)
    if c is None or c == 0:
        raise FenceRefused("the order has no bounded all-in cost")
    if exp is None:
        raise FenceRefused("Stage 2 exposure is unknown (a held, working or unknown order has no bounded amount)")
    per, total = exp
    if per.get(symbol, Decimal(0)) + c > position_cap:
        raise FenceRefused(f"{symbol} would exceed the Stage 2 per-position cap of {position_cap} USD")
    if total + c > invested_cap:
        raise FenceRefused(f"the total invested would exceed the Stage 2 cap of {invested_cap} USD")


__all__ = ["DEFAULT_INVESTED_CAPS", "DEFAULT_POSITION_CAPS", "INVESTED_CEILING_USD", "POSITION_CEILING_USD",
           "caps_for", "check", "exposure", "parse_schedule", "trading_day_index"]
