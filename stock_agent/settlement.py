"""Unsettled USD from the bot's journal of broker fills (state_ledger_engineer; for risk P0).

When the account has no ``SettledCash`` (Singapore entity, lead UPDATE 3), risk derives
settled USD as ``TotalCashValue - unsettled_usd_debits``. ``TotalCashValue`` is a
trade-date figure: a buy has already taken its cost out of it, and a sale has already
added its proceeds. Sale proceeds cannot be spent before they settle, so the amount to
subtract is the net proceeds of sales that have not settled yet. That is
``unsettled_usd_debits`` here. Purchases that have not settled are reported separately
as ``unsettled_purchase_usd``, for information only. They are already out of
trade-date cash; subtracting them again would double count.

US stocks and options settle T+1 (SEC rule 15c6-1 as amended, compliance 28 May 2024:
https://www.sec.gov/newsroom/press-releases/2023-29). Proceeds are treated as unsettled
until the settlement date begins in New York time. Without a market calendar the
settlement date is assumed to be 2 weekdays after the trade (an unknown holiday can only
make settlement later), so the figure errs high, which is the fail-safe direction.

Order projections (open orders) are risk's, never here. The evidence FAILS CLOSED
(``complete=False``, ``unsettled_usd_debits=None``) when the journal cannot be trusted
to hold every fill in the window:
- the epoch is the implicit Alpaca book, or it started inside the window;
- there is no successful reconcile, or the last one is older than ``max_age``;
- a recent reconcile changed a position with no activity to explain it;
- a fill in the window is missing qty/price, or is not in USD.
A complete journal with no unsettled sale is ``Decimal(0)``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from . import broker_epoch

NY = ZoneInfo("America/New_York")
ZERO = Decimal(0)
WINDOW = timedelta(days=6)              # older trades are settled even across a holiday weekend
UNEXPLAINED_KINDS = {"imported", "qty_changed", "closed", "unexplained"}
EXPLAINED_HINTS = ("fill", "assignment", "exercise", "expir", "split", "verified corporate action",
                   "NC/SC", "watch-only", "reopened", "went flat")


@dataclass(frozen=True)
class UnsettledEvidence:
    complete: bool
    unsettled_usd_debits: Decimal | None          # subtract from TotalCashValue (unsettled sale proceeds)
    unsettled_purchase_usd: Decimal | None        # informational: already out of trade-date cash
    as_of: datetime
    reason: str | None = None
    window_start: date | None = None
    fills_in_window: int = 0
    by_settle_date: dict[str, str] = field(default_factory=dict)   # settle date -> proceeds still pending


def _d(x: Any) -> Decimal | None:
    if x is None or x == "":
        return None
    try:
        v = Decimal(str(x))
    except (InvalidOperation, ValueError):
        return None
    return v if v.is_finite() else None


def _ts(x: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(x).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _plus_weekdays(d: date, n: int) -> date:
    while n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def bank_holiday(d: date) -> bool:
    """US bank holidays on which NYSE is open, so nothing settles (no proceeds release).

    Columbus Day (2nd Monday of October) and Veterans Day (11 Nov; Monday when it falls on
    Sunday; the Federal Reserve does not move a Saturday holiday). IBKR: bank holidays delay
    settlement, https://portal.interactivebrokers.com/en/pricing/pricing-calculations-int.php ;
    holiday schedule https://www.frbservices.org/about/holiday-schedules ."""
    if d.month == 10 and d.weekday() == 0 and 8 <= d.day <= 14:
        return True
    if d.month == 11:
        if d.day == 11 and d.weekday() < 5:
            return True
        if d.day == 12 and d.weekday() == 0:
            return True
    return False


def _business(d: date) -> bool:
    return d.weekday() < 5 and not bank_holiday(d)


def settle_date(trade_day: date, next_session: Callable[[date], Any] | None = None) -> date:
    """T+1 settlement date, never earlier than the true one (fail-safe).

    T+1 on the market calendar, or 2 weekdays later without one. A trade on a bank holiday
    gets one more day, and a settle date that falls on a weekend or bank holiday rolls to
    the next business day."""
    d = _calendar_t1(trade_day, next_session)
    if bank_holiday(trade_day):
        d = _plus_weekdays(d, 1)
    while not _business(d):
        d += timedelta(days=1)
    return d


def _calendar_t1(trade_day: date, next_session: Callable[[date], Any] | None) -> date:
    if next_session is not None:
        try:
            s = next_session(trade_day)
            if isinstance(s, datetime):
                d: Any = s.date()
            elif isinstance(s, date):
                d = s
            else:                                  # a calendar Session-like object
                d = getattr(s, "date", None)
                d = d() if callable(d) else d
                if isinstance(d, datetime):
                    d = d.date()
            if isinstance(d, date) and d > trade_day:
                return d
        except Exception:
            pass
    return _plus_weekdays(trade_day, 2)


def _fail(now: datetime, reason: str, start: date | None = None) -> UnsettledEvidence:
    return UnsettledEvidence(False, None, None, now, reason, start)


def unsettled_usd_debits(store: Any, now: datetime, *, max_age: timedelta = timedelta(minutes=15),
                         next_session: Callable[[date], Any] | None = None) -> UnsettledEvidence:
    today = now.astimezone(NY).date()
    start = today - WINDOW
    ep = broker_epoch.read(store)
    if ep.implicit:
        return _fail(now, "not a broker epoch book (implicit Alpaca)", start)
    began = _ts(ep.started_at)
    if began is None or began.astimezone(NY).date() > start:
        return _fail(now, "epoch younger than the settlement window: earlier fills are not in the journal", start)
    runs = store.query("SELECT at, ok, report_json FROM reconcile_runs ORDER BY at DESC, rowid DESC LIMIT 200")
    last_ok = next((r for r in runs if r[1]), None)
    if last_ok is None:
        return _fail(now, "no successful reconcile yet", start)
    at = _ts(last_ok[0])
    if at is None or now - at > max_age:
        return _fail(now, "last reconcile too old", start)
    since = datetime.combine(start, datetime.min.time(), NY).astimezone(timezone.utc)
    for r in runs:
        t = _ts(r[0])
        if t is None or t < since:
            break
        try:
            diffs = json.loads(r[2] or "{}").get("diffs", [])
        except (TypeError, ValueError):
            return _fail(now, "unreadable reconcile report", start)
        for d in diffs:
            if d.get("kind") not in UNEXPLAINED_KINDS:
                continue
            text = f"{d.get('explanation') or ''} {d.get('action') or ''}"
            if not any(h in text for h in EXPLAINED_HINTS) or "no matching activity" in text \
                    or "no activity explains" in text:
                return _fail(now, f"position change without a fill ({d.get('symbol')}, {d.get('kind')})", start)
    rows = store.query("SELECT raw_json FROM broker_activities WHERE activity_type='FILL' AND ts>=?",
                       (since.isoformat(),))
    pending, purchases, n = ZERO, ZERO, 0
    by: dict[str, Decimal] = {}
    for (raw,) in rows:
        a = json.loads(raw or "{}")
        t = _ts(a.get("transaction_time"))
        q, px = _d(a.get("qty")), _d(a.get("price"))
        if t is None or q is None or px is None:
            return _fail(now, f"fill {a.get('id')} missing time/qty/price", start)
        n += 1
        s = settle_date(t.astimezone(NY).date(), next_session)
        if s <= today:
            continue
        if str(a.get("currency") or "").upper() != "USD":       # None (pre-migration row) fails closed
            return _fail(now, f"unsettled fill {a.get('id')} not known to be USD", start)
        sym = str(a.get("symbol") or "")
        mult = Decimal(100) if len(sym) > 10 and sym[-9] in "CP" and sym[-8:].isdigit() else Decimal(1)
        gross = abs(q) * px * mult
        fee = _d(a.get("commission"))
        fee_usd = abs(fee) if fee is not None and str(a.get("commission_currency") or "USD").upper() == "USD" \
            else ZERO                       # unknown fee: gross proceeds (errs high, fail-safe)
        if str(a.get("side") or "").startswith("sell"):
            amt = max(ZERO, gross - fee_usd)
            pending += amt
            by[s.isoformat()] = by.get(s.isoformat(), ZERO) + amt
        else:
            purchases += gross + fee_usd
    return UnsettledEvidence(True, pending, purchases, now, None, start, n,
                             {k: str(v) for k, v in sorted(by.items())})
