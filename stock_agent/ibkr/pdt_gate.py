"""The live Stage 2 PDT gate (lead PDT rulings P1-P5 and the P1 amendment, 29 Dec 2026).

Checked inside check_and_reserve (the fence debit's BEGIN IMMEDIATE), live only, for an
opening Stage 2 BUY. Exits, stops and cancels never reach it. It refuses (FenceRefused)
unless every one of these holds:

1. One Stage 2 reservation per New York session: no s2_res row (whatever its outcome) for
   the order's ny_day yet. The epoch probe is not a Stage 2 reservation.
2. Threshold (P4): completed day trades in the 5 NYSE sessions ending with the order's
   session (durable fill journal, stock_agent.ibkr.day_trades) + today's open round-trip
   exposure < 2. Exposure, per symbol today: buy orders (journalled BUY fills by order id,
   plus outstanding BUY orders and unresolved entry intents) beyond the sell orders that
   already matched them. Either part unknown = refuse.
3. Coverage (P1): every prior session s of that window is covered, either
   (i) journal-covered by a durable execution-coverage stamp (orders_store exec_coverage,
       written only by client.reconcile_session_close): (a) a reconciliation at or after
       the regular close of s, on the New York date s, or (b) a reconciliation with zero
       working orders and zero open same-day exposure, and no bot send after it that
       session; or
   (ii) waiver-covered: the owner's waiver (stock_agent.ibkr.pdt_waiver) is valid and
       close(s) <= its reconfirmation time.
   The order's own session needs its s2_loss row (checked by the loss latch already).

Worst case (P4, D): one Stage 2 admission per session, each a single BUY order (one day
trade at most per buy order), refused at >= 2, plus the one epoch probe: no 5-session
window holds more than 3 day trades (tests/test_ibkr_pdt_gate.py enumerates it).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Iterable

from stock_agent.ibkr.calendar import ET, _hours
from stock_agent.ibkr.day_trades import WINDOW_BUSINESS_DAYS

LIMIT = 2          # refuse when completed + open exposure reaches this


@dataclass(frozen=True)
class PdtInputs:
    """The send-time snapshot's own PDT evidence (None fields = unknown = refuse)."""
    day_trades: int | None            # completed in the window (durable journal only)
    exposure: int | None              # today's open round-trip exposure
    waiver: Any = None                # pdt_waiver.Waiver or None
    waiver_why: str = ""              # why the waiver is not valid


def close_utc(day: date) -> datetime:
    """The regular close of an NYSE session (early closes honoured); raises when closed."""
    hours = _hours(day)
    if hours is None:
        raise ValueError(f"{day} is not an NYSE session")
    return datetime.combine(day, hours[1], ET).astimezone(UTC)


def window(today: date) -> list[date]:
    """The 5 NYSE sessions ending with ``today`` (a session), oldest first."""
    if _hours(today) is None:
        raise ValueError(f"{today} is not an NYSE session")
    d, days = today, []
    while len(days) < WINDOW_BUSINESS_DAYS:
        if _hours(d) is not None:
            days.append(d)
        d -= timedelta(days=1)
    return days[::-1]


def _today_orders(activities: Iterable[dict[str, Any]], today: date) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    buys: dict[str, set[str]] = defaultdict(set)
    sells: dict[str, set[str]] = defaultdict(set)
    for a in activities:
        if a.get("asset_class") != "us_equity" or a.get("side") not in {"buy", "sell"}:
            continue
        if datetime.fromisoformat(str(a["transaction_time"])).astimezone(ET).date() != today:
            continue
        sym = str(a.get("symbol") or "").upper()
        (buys if a["side"] == "buy" else sells)[sym].add("x:" + str(a.get("order_id") or a.get("id")))
    return buys, sells


def exposure_by_symbol(activities: Iterable[dict[str, Any]], today: date,
                       outstanding: Iterable[tuple[str, str]]) -> tuple[int, dict[str, int]]:
    """(entries without a symbol, {symbol: open buy orders}) of today's round-trip exposure."""
    buys, sells = _today_orders(activities, today)
    loose = 0
    for ref, sym in outstanding:
        sym = str(sym or "").upper()
        if not sym or sym.startswith("?"):
            loose += 1
        else:
            buys[sym].add("o:" + str(ref))
    return loose, {s: n for s, b in buys.items() if (n := max(0, len(b) - len(sells.get(s, ())))) > 0}


def exposure(activities: Iterable[dict[str, Any]], today: date, outstanding: Iterable[tuple[str, str]]) -> int:
    """Today's open round-trip exposure: per symbol, the buy orders (journalled BUY fills by
    order id, plus ``outstanding`` (ref, symbol) BUY orders/intents) beyond today's sell
    orders. An outstanding entry without a symbol counts on its own."""
    loose, per = exposure_by_symbol(activities, today, outstanding)
    return loose + sum(per.values())


def bought_today(activities: Iterable[dict[str, Any]], today: date) -> set[str]:
    """The symbols with a journalled BUY fill today."""
    return set(_today_orders(activities, today)[0])


def evidence_gap(fills: Any, account: str, first_day: date) -> str | None:
    """Risk V1: the reason the durable fill journal is not pinned PDT evidence from the
    start (New York midnight) of ``first_day`` on, or None. A journal without the
    unfiltered scan, or a scan that fails, is a gap."""
    scan = getattr(fills, "pdt_evidence_gaps", None)
    if not callable(scan):
        return "the fill journal has no unfiltered PDT scan"
    try:
        gaps = scan(account, since=datetime.combine(first_day, datetime.min.time(), ET).astimezone(UTC))
    except Exception as e:  # noqa: BLE001
        return f"the fill journal scan failed ({type(e).__name__})"
    return gaps[0][1] if gaps else None


def raw_scope_gap(executions: Iterable[Any], account: str) -> str | None:
    """Risk V2: every RAW execution of a strict read must carry exactly the pinned account
    (the journal skips other accounts silently, so it cannot show them)."""
    for fill in executions:
        if not account or (getattr(getattr(fill, "execution", None), "acctNumber", "") or "") != account:
            return "an execution of the strict read is not exactly the pinned account"
    return None


def journal_covered(db: Any, day: date) -> bool:
    """P1 (i): a durable execution-coverage stamp covers ``day``."""
    from stock_agent.ibkr.orders_store import exec_coverage_rows, sends_after

    close = close_utc(day)
    for at, after_close, working, exp, seq in exec_coverage_rows(db, day):
        t = datetime.fromisoformat(at)
        if t.tzinfo is None or t.astimezone(ET).date() != day:
            continue
        if after_close and t >= close:
            return True                                                   # (a)
        if working == 0 and exp == 0 and not any(
                datetime.fromisoformat(s).astimezone(ET).date() == day for s in sends_after(db, seq)):
            return True                                                   # (b)
    return False


def uncovered(db: Any, today: date, waiver: Any) -> list[date]:
    """The prior sessions of today's window covered by neither the journal nor the waiver."""
    out = []
    for day in window(today)[:-1]:
        if journal_covered(db, day):
            continue
        if waiver is not None and close_utc(day) <= waiver.reconfirm_at:
            continue
        out.append(day)
    return out


def check(db: Any, ny_day: date, pdt: PdtInputs | None) -> str | None:
    """None = admitted, else the refusal (a fixed sentence, no money, no ids)."""
    if pdt is None:
        return "PDT evidence is unknown for this send"
    try:            # state ledger L2: any read or parse error refuses, never admits
        used = db.execute("SELECT COUNT(*) FROM s2_res WHERE ny_day=?", (ny_day.isoformat(),)).fetchone()[0]
    except Exception as e:  # noqa: BLE001
        return f"the Stage 2 reservations of this session are unreadable ({type(e).__name__})"
    if used >= 1:
        return "one Stage 2 entry per New York session: this session's is already used"
    if type(pdt.day_trades) is not int or type(pdt.exposure) is not int or pdt.day_trades < 0 or pdt.exposure < 0:
        return "the day-trade count or today's open round-trip exposure is unknown"
    if pdt.day_trades + pdt.exposure >= LIMIT:
        return (f"PDT: {pdt.day_trades} day trade(s) in the last {WINDOW_BUSINESS_DAYS} sessions plus "
                f"{pdt.exposure} open today reach {LIMIT}")
    try:
        gaps = uncovered(db, ny_day, pdt.waiver)
    except Exception as e:  # noqa: BLE001 - L2: outside the calendar, unreadable or malformed = refuse
        return f"PDT session coverage is unknown ({type(e).__name__})"
    if gaps:
        why = f"; the waiver is not valid ({pdt.waiver_why})" if pdt.waiver is None and pdt.waiver_why else ""
        return (f"PDT: {len(gaps)} earlier session(s) in the window have no execution coverage "
                f"and no owner waiver covers them{why}")
    return None


__all__ = ["LIMIT", "PdtInputs", "bought_today", "check", "close_utc", "exposure", "evidence_gap", "exposure_by_symbol", "raw_scope_gap", "journal_covered", "uncovered", "window"]
