"""One entry permit per verified account refresh (lead ruling, 3 Dec 2026).

A refresh issues a single immutable EntryPermit: connection generation, the stream's
readiness incarnation captured BEFORE the summary request was sent, the pinned regime,
the funding figure from the real mapper/projection net of every hold below, and an
expiry. Every non-risk-reducing write needs a valid permit and spends its all-in cost
from it at send time (IbkrSession.require_write / spend). No permit: refused.

Holds subtracted from the funding figure (ExecBook), each kept until positively
covered, unknown = kept:
- open buy orders: remaining quantity x limit + fee reserve; an open buy with no limit
  is unbounded and voids the permit;
- buy executions (own and foreign, seen live or in a refresh's request-scoped
  reqExecutions): notional + commission (the fee reserve until the report lands). A
  batch is covered only by a later verified summary, sent after every execution in it
  and its commission report were received, whose TotalCashValue USD is at or below
  the baseline summary's cash less the batch's net debits; or by the first verified
  summary of a later New York trading day. A deposit or any other unexplained credit
  therefore keeps the hold until the next day: conservative, never a double spend;
- orders seen cancelled with an unfilled remainder: the remainder is held until a
  refresh whose request-scoped executions read started after the cancel was received
  (a last fill racing the cancel then shows up as an execution hold instead).
Corrections (execId "base.NN") replace the earlier revision of the same execution.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Any
from zoneinfo import ZoneInfo

ZERO = Decimal(0)
_NY = ZoneInfo("America/New_York")
GST = Decimal("1.09")                 # IBKR Singapore adds 9% GST to commissions
COVER_TOLERANCE = Decimal("1.00")     # USD rounding between our notional and IBKR's ledger


def stock_fee_reserve(qty: Decimal, limit: Decimal, minimum: Decimal) -> Decimal:
    """Provisional all-in reserve for one US stock order: the larger of the per-order
    minimum and USD 0.005/share (IBKR Pro Fixed), plus 1% of notional for venue,
    clearing, regulatory pass-through and per-partial minimums, times GST. A
    deliberately loose upper bound until the one-share probe measures the real fee:
    https://www.interactivebrokers.com/en/pricing/commissions-stocks.php"""
    qty, limit = abs(Decimal(qty)), abs(Decimal(limit))
    base = max(Decimal(minimum), Decimal("0.005") * qty) + Decimal("0.01") * qty * limit
    return (base * GST).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def ny_day(t: datetime) -> date:
    return t.astimezone(_NY).date()


@dataclass(frozen=True)
class EntryPermit:
    generation: int
    incarnation: int
    regime: str
    funds: Decimal
    issued: float      # session monotonic seconds
    expires: float


@dataclass
class _Exec:
    side: str          # "BOT" / "SLD"
    shares: Decimal
    price: Decimal
    received: float    # monotonic
    day: date
    commission: Decimal | None = None


@dataclass
class ExecBook:
    fee_minimum: Decimal
    execs: dict[str, _Exec] = field(default_factory=dict)
    cancel_holds: dict[str, tuple[Decimal, float]] = field(default_factory=dict)   # order key -> (amount, received)
    baseline: tuple[Decimal, float] | None = None      # (TotalCashValue USD, summary sent) with nothing open
    covered: set[str] = field(default_factory=set)     # base exec ids already released

    @staticmethod
    def base_id(exec_id: str) -> str:
        head, dot, tail = exec_id.rpartition(".")
        return head if dot and tail.isdigit() else exec_id

    def record(self, exec_id: str, side: str, shares: Any, price: Any, received: float, day: date) -> None:
        key = self.base_id(str(exec_id))
        prior = self.execs.get(key)
        if prior is None and key in self.covered:
            return                                     # already covered: a resync re-read
        self.execs[key] = _Exec(str(side).upper(), Decimal(str(shares)), Decimal(str(price)),
                                prior.received if prior else received, day,
                                prior.commission if prior else None)

    def commission(self, exec_id: str, amount: Any, received: float) -> None:
        e = self.execs.get(self.base_id(str(exec_id)))
        if e is not None and amount is not None:
            try:
                e.commission = abs(Decimal(str(amount)))
            except ArithmeticError:
                return
            e.received = max(e.received, received)

    def hold_cancel(self, key: str, amount: Decimal, received: float) -> None:
        if amount > ZERO:
            self.cancel_holds[key] = (amount, received)

    def _debit(self, e: _Exec) -> Decimal:
        fee = e.commission if e.commission is not None else stock_fee_reserve(e.shares, e.price, self.fee_minimum)
        notional = e.shares * e.price
        return notional + fee if e.side == "BOT" else fee - notional

    def held(self) -> Decimal:
        """Everything not yet covered: buy debits (sells never fund), cancel remainders."""
        buys = sum((self._debit(e) for e in self.execs.values() if e.side == "BOT"), ZERO)
        fees = sum((self._debit(e) + e.shares * e.price for e in self.execs.values() if e.side != "BOT"), ZERO)
        return buys + fees + sum((a for a, _ in self.cancel_holds.values()), ZERO)

    def cover(self, *, cash: Decimal | None, sent: float, day: date, executions_read_started: float) -> None:
        """Apply one verified refresh (its summary was sent at ``sent``)."""
        for key, e in list(self.execs.items()):
            if e.day < day and e.received < sent:
                del self.execs[key]                    # IBKR's overnight batch has booked it
                self.covered.add(key)
        for key, (_, received) in list(self.cancel_holds.items()):
            if received < executions_read_started:
                del self.cancel_holds[key]
        if self.execs and cash is not None and self.baseline is not None:
            cash0, sent0 = self.baseline
            batch = list(self.execs.values())
            if (all(sent0 < e.received < sent and e.commission is not None for e in batch)
                    and cash <= cash0 - sum((self._debit(e) for e in batch), ZERO) + COVER_TOLERANCE):
                self.covered.update(self.execs)
                self.execs.clear()
        if not self.execs and cash is not None:
            self.baseline = (cash, sent)
