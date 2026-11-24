"""Settled-cash evidence when the entity does not publish SettledCash (I17, DEFECT-IBKR-SG-01).

Doc facts this relies on (see ASSUMPTIONS.md E-16):
- TotalCashValue = "Settled cash + sales at the time of trade + futures P&L" and
  SettledCash = "Cash recognized at the time of settlement, purchases at the time of
  trade ... Only available for accounts in the United States of America and Canada":
  https://www.interactivebrokers.com/docs/tws-api/ref/account-summary-tags
  So, USD settled cash = USD TotalCashValue - USD sale proceeds not yet settled
  (purchases are already deducted at trade time in both).
- SettledCashByDate (added Oct 29 2026): semicolon list of YYYYMMDD:value per currency;
  future dates are cumulative: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
- US stocks and options settle T+1 business day:
  https://www.interactivebrokers.com/support/faq/content/will-trades-settle-32643083 ;
  exchange AND banking holidays push settlement back:
  https://portal.interactivebrokers.com/en/pricing/pricing-calculations-int.php

Pure functions; the client feeds them one coherent account download and the journal.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from stock_agent.ibkr import calendar as cal

ET = ZoneInfo("America/New_York")
_TOLERANCE = Decimal("1.00")  # one currency unit between the schedule's end and trade-date cash
_UNSET = 1.7976931348623157e308


@dataclass(frozen=True)
class SettlementEvidence:
    """`unsettled_usd` is what to subtract from USD TotalCashValue to get settled cash;
    None means unknown (never 0 by default). `source` labels how it was derived."""

    unsettled_usd: Decimal | None
    source: str          # settled_cash_by_date | derived_journal | settled_cash_by_date+journal | unavailable
    detail: str = ""
    journal_unsettled: Decimal | None = None
    schedule_settled_today: Decimal | None = None


def _bank_holidays(year: int) -> set[date]:
    """Federal Reserve holidays on which NYSE trades but securities do not settle."""
    oct1 = date(year, 10, 1)
    columbus = oct1 + timedelta(days=(7 - oct1.weekday()) % 7 + 7)  # second Monday of October
    vets = date(year, 11, 11)
    if vets.weekday() == 6:
        vets += timedelta(days=1)
    return {columbus, vets}


def is_settlement_day(d: date) -> bool:
    return bool(cal.calendar_days(d, d)) and d not in _bank_holidays(d.year)


def settlement_date(trade_date: date) -> date:
    """T+1 settlement business day (exchange and bank holidays skipped)."""
    d = trade_date + timedelta(days=1)
    while not is_settlement_day(d):
        d += timedelta(days=1)
    return d


def parse_settled_cash_by_date(raw: str) -> list[tuple[date, Decimal]] | None:
    """Strict: ascending YYYYMMDD dates, finite amounts, no unset sentinel."""
    out: list[tuple[date, Decimal]] = []
    for part in str(raw or "").strip().split(";"):
        if not part.strip():
            return None
        d_s, sep, v_s = part.strip().partition(":")
        if not sep or len(d_s) != 8 or not d_s.isdigit():
            return None
        try:
            d = datetime.strptime(d_s, "%Y%m%d").date()
            v = Decimal(v_s.strip())
        except (ValueError, InvalidOperation):
            return None
        if not v.is_finite() or abs(float(v)) >= _UNSET / 2:
            return None
        if out and d <= out[-1][0]:
            return None
        out.append((d, v))
    return out or None


def _row_get(rows: Iterable[Any], tag: str, currency: str) -> list[str]:
    return [r.value for r in rows if r.tag == tag and r.currency == currency]


def schedule_settled_today(rows: Iterable[Any], usd_ledger: Decimal) -> tuple[Decimal | None, str]:
    """USD settled cash today from SettledCashByDate (and its -S twin): the minimum point
    of every schedule, accepted only when the schedule's final (cumulative) point matches
    trade-date cash within one dollar."""
    rows = list(rows)
    raws = _row_get(rows, "SettledCashByDate", "USD") + _row_get(rows, "SettledCashByDate-S", "USD")
    if not raws:
        return None, "SettledCashByDate not published"
    lows = []
    for raw in raws:
        sched = parse_settled_cash_by_date(raw)
        if sched is None:
            return None, f"SettledCashByDate unparseable: {raw!r}"
        if abs(sched[-1][1] - usd_ledger) > _TOLERANCE:
            return None, (f"SettledCashByDate ends at {sched[-1][1]} but USD TotalCashValue is {usd_ledger}")
        lows.append(min(v for _, v in sched))
    return min(lows), "SettledCashByDate"


def journal_unsettled_sales(activities: Iterable[dict], today_et: date) -> Decimal:
    """Gross USD proceeds of sells (stock and option, any origin the journal saw) whose
    T+1 settlement date is after today. Gross (before commission) so it never understates."""
    total = Decimal(0)
    for a in activities:
        if a.get("activity_type") != "FILL" or a.get("side") != "sell":
            continue
        t = datetime.fromisoformat(str(a["transaction_time"])).astimezone(ET).date()
        if settlement_date(t) <= today_et:
            continue
        mult = Decimal(100) if a.get("asset_class") == "us_option" else Decimal(1)
        total += Decimal(str(a["qty"])) * Decimal(str(a["price"])) * mult
    return total


def unsettled_usd(rows: Iterable[Any], activities: Iterable[dict], *, usd_ledger: Decimal | None,
                  now: datetime) -> SettlementEvidence:
    if usd_ledger is None or not usd_ledger.is_finite():
        return SettlementEvidence(None, "unavailable", "USD TotalCashValue missing")
    today = now.astimezone(ET).date()
    try:
        journal = journal_unsettled_sales(activities, today)
    except Exception as e:  # noqa: BLE001 - malformed journal row: unknown, never 0
        return SettlementEvidence(None, "unavailable", f"journal unreadable: {e}")
    settled, why = schedule_settled_today(rows, usd_ledger)
    if settled is None:
        return SettlementEvidence(journal, "derived_journal", why, journal_unsettled=journal)
    from_schedule = max(Decimal(0), usd_ledger - settled)
    return SettlementEvidence(max(from_schedule, journal), "settled_cash_by_date+journal", why,
                              journal_unsettled=journal, schedule_settled_today=settled)


__all__ = ["SettlementEvidence", "is_settlement_day", "journal_unsettled_sales", "parse_settled_cash_by_date",
           "schedule_settled_today", "settlement_date", "unsettled_usd"]
