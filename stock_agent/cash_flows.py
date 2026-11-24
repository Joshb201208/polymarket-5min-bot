"""I27 cash-flow hook: operator-recorded deposits/withdrawals and the unexplained-cash-jump
detector (state_ledger_engineer).

Lead ruling: the ledger keeps a record of money Josh moves in or out; an operator CLI
records it; reconcile detects a cash move no fill, fee, dividend, interest or recorded
flow explains, alerts and HOLDS PERFORMANCE ATTRIBUTION (the close report says so). It
never blocks or changes trading.  Alert wording belongs to alerts_reporting_engineer;
the text here is a plain placeholder they may replace (same key).

Usage (safe while the agent runs: one short SQLite transaction, no agent.lock)::

    python -m stock_agent.cash_flows record-cash-flow --data-dir DIR --amount 1000 --date 2026-11-24 \\
        --kind deposit [--ref NOTE]

Recorded rows go in the core ``cash_flows`` table with ``activity_id = op-<hash>`` and
kind CSD (deposit) / CSW (withdrawal), so day P&L, total return and TWR already treat
them as money put in or taken out.  The same command twice is a no-op (idempotent).
Only active on a real-money epoch; the implicit Alpaca book reports its own flows.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Iterable, Sequence
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

KINDS = {"deposit": "CSD", "withdrawal": "CSW"}
APPLIED_KEY = "cash_flows_applied"        # operator rows already counted by the detector
WATCH_KEY = "cash_jump_watch"             # running unexplained residual
HOLD_KEY = "performance_hold"             # set while attribution is held
ALERT_KEY = "state:cash_jump"
ZERO = Decimal(0)


def _d(x: Any) -> Decimal | None:
    if x is None or x == "":
        return None
    try:
        v = Decimal(str(x))
    except (InvalidOperation, ValueError):
        return None
    return v if v.is_finite() else None


def threshold(equity: Decimal) -> Decimal:
    """Unexplained move that counts as a jump: max(USD floor, bps of equity)."""
    floor = _d(os.getenv("CASH_JUMP_THRESHOLD_USD", "100")) or Decimal(100)
    bps = _d(os.getenv("CASH_JUMP_THRESHOLD_BPS", "10")) or Decimal(10)
    return max(floor, abs(equity) * bps / Decimal(10000))


def op_activity_id(amount: Decimal, day: date, kind: str, ref: str = "") -> str:
    h = hashlib.sha256(f"{day.isoformat()}|{kind}|{amount}|{ref}".encode()).hexdigest()[:16]
    return f"op-{h}"


def record(conn: sqlite3.Connection, amount: Decimal, day: date, kind: str, ref: str = "") -> tuple[str, bool]:
    """Insert one operator cash flow. ``amount`` is positive; withdrawals are stored negative."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {sorted(KINDS)}")
    if amount <= 0:
        raise ValueError("amount must be positive (use --kind withdrawal for money taken out)")
    signed = amount if kind == "deposit" else -amount
    aid = op_activity_id(amount, day, kind, ref)
    cur = conn.execute("INSERT OR IGNORE INTO cash_flows(activity_id, date, amount, kind) VALUES (?,?,?,?)",
                       (aid, day.isoformat(), float(signed), KINDS[kind]))
    return aid, bool(cur.rowcount)


# ------------------------------------------------------------------ detector
def _explained_by_activities(acts: Iterable[dict]) -> tuple[Decimal, int]:
    """Cash effect the new broker activities explain, and how many fills had no fee yet."""
    total, no_fee = ZERO, 0
    for a in acts:
        t = a.get("activity_type")
        if t == "FILL":
            q, px = _d(a.get("qty")), _d(a.get("price"))
            if q is None or px is None:
                continue
            sym = str(a.get("symbol") or "")
            mult = Decimal(100) if len(sym) > 10 and sym[-9] in "CP" and sym[-8:].isdigit() else Decimal(1)
            signed = -abs(q) if str(a.get("side") or "").startswith("sell") else abs(q)
            total -= signed * px * mult
            fee = _d(a.get("commission"))
            if "commission" in a and fee is None:
                no_fee += 1
            elif fee is not None and str(a.get("commission_currency") or "USD").upper() == "USD":
                total -= abs(fee)
        elif a.get("net_amount") not in (None, ""):
            total += _d(a.get("net_amount")) or ZERO
    return total, no_fee


def _new_operator_flows(store: Any) -> list[tuple[str, Decimal]]:
    applied = set(store.kv_get(APPLIED_KEY, []) or [])
    rows = store.query("SELECT activity_id, amount FROM cash_flows WHERE activity_id LIKE 'op-%'")
    return [(str(r[0]), Decimal(str(r[1]))) for r in rows if str(r[0]) not in applied]


def accrued_total(values: Any) -> Decimal | None:
    """AccruedCash + AccruedDividend (USD) from ``client.accrued_usd()``; None if either is
    unknown (an unknown accrual never explains anything).  A posting moves these into
    TotalCashValue: https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates"""
    if not isinstance(values, dict):
        return None
    parts = [_d(values.get("AccruedCash")), _d(values.get("AccruedDividend"))]
    return None if any(x is None for x in parts) else sum(parts, ZERO)


def check_cash_jump(ledger: Any, prev_cash: Decimal | None, cash: Decimal, equity: Decimal,
                    new_acts: Sequence[dict], accrued: Decimal | None = None) -> dict | None:
    """Run once per reconcile on a real-money epoch. Returns the hold record when attribution
    is (still) held, else None. Never blocks trading.

    residual += (cash - prev_cash) - explained; late fills or fees that arrive on a later
    refresh pull it back. A jump is |residual| > threshold on two consecutive refreshes."""
    store = ledger.store
    if prev_cash is None:          # first look: only the accrual baseline
        w0 = store.kv_get(WATCH_KEY, {}) or {}
        store.kv_set(WATCH_KEY, {**w0, "residual": w0.get("residual", "0"), "strikes": w0.get("strikes", 0),
                                 "accrued": str(accrued) if accrued is not None else None})
        return store.kv_get(HOLD_KEY, None)
    explained, no_fee = _explained_by_activities(new_acts)
    flows = _new_operator_flows(store)
    explained += sum((a for _, a in flows), ZERO)
    w = store.kv_get(WATCH_KEY, {}) or {}
    # compare cash + accruals (interest/dividend postings move accruals into cash, with no
    # activity row on IBKR); when accrual knowledge changes, only this step's accrual move
    # is unknown, so the step is measured on cash alone
    prev_acc = _d(w.get("accrued"))
    step = cash - prev_cash
    if accrued is not None and prev_acc is not None:
        step += accrued - prev_acc
    residual = (_d(w.get("residual")) or ZERO) + step - explained
    limit = threshold(equity)
    over = abs(residual) > limit
    strikes = (int(w.get("strikes", 0)) + 1) if over else 0
    now = ledger.now().isoformat()
    if flows:
        store.kv_set(APPLIED_KEY, sorted(set(store.kv_get(APPLIED_KEY, []) or []) | {a for a, _ in flows})[-2000:])
        ledger.journal.append("state_event", event="operator_cash_flow_applied",
                              flows=[{"activity_id": a, "amount": str(x)} for a, x in flows])
    store.kv_set(WATCH_KEY, {"residual": str(residual), "strikes": strikes, "at": now, "fills_without_fee": no_fee,
                             "accrued": str(accrued) if accrued is not None else None})
    hold = store.kv_get(HOLD_KEY, None)
    if strikes >= 2 and hold is None:
        hold = {"since": now, "residual": str(residual), "threshold": str(limit),
                "reason": "cash moved by an amount no fill, fee, dividend, interest or recorded cash flow explains"}
        store.kv_set(HOLD_KEY, hold)
        ledger.journal.append("state_event", event="performance_hold", **hold)
        from .ledger import Severity
        ledger._raise_alert(
            Severity.WARNING, "Cash moved without an explanation",
            f"Cash changed by about USD {residual:.2f} more than trades, fees and recorded flows explain. "
            "Performance numbers are on hold; trading is not affected. If you deposited or withdrew money, "
            "record it with `python -m stock_agent.cash_flows record-cash-flow`.", key=ALERT_KEY)
    elif hold is not None and not over:
        store.kv_set(HOLD_KEY, None)
        ledger.journal.append("state_event", event="performance_hold_cleared", residual=str(residual))
        hold = None
    elif hold is not None:
        hold = {**hold, "residual": str(residual)}
        store.kv_set(HOLD_KEY, hold)
    return hold


def performance_hold(store: Any) -> dict | None:
    try:
        return store.kv_get(HOLD_KEY, None)
    except Exception:
        return None


# ------------------------------------------------------------------ CLI
def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m stock_agent.cash_flows", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record-cash-flow", aliases=["record"], help="record a deposit or withdrawal (record-cash-flow)")
    r.add_argument("--data-dir", required=True, type=Path)
    r.add_argument("--amount", required=True)
    r.add_argument("--date", default=None, help="YYYY-MM-DD (default: today UTC)")
    r.add_argument("--kind", required=True, choices=sorted(KINDS))
    r.add_argument("--ref", default="", help="optional note to tell two equal flows on one day apart")
    a = p.parse_args(argv)
    db = a.data_dir / "state.db"
    if not db.is_file():
        print(f"refused: no state.db in {a.data_dir}", file=sys.stderr)
        return 2
    amount = _d(a.amount)
    if amount is None:
        print("refused: amount is not a number", file=sys.stderr)
        return 2
    day = date.fromisoformat(a.date) if a.date else datetime.now(timezone.utc).date()
    conn = sqlite3.connect(db, timeout=10)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cash_flows'").fetchone() is None:
            print("refused: not a ledger database", file=sys.stderr)
            return 2
        with conn:
            aid, written = record(conn, amount, day, a.kind, a.ref)
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    print(json.dumps({"activity_id": aid, "recorded": written, "date": day.isoformat(), "kind": a.kind,
                      "amount": str(amount)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
