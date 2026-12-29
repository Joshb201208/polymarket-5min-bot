"""One entry permit per verified account refresh (lead ruling, 3 Dec 2026).

A refresh issues a single immutable EntryPermit: connection generation, the stream's
readiness incarnation captured BEFORE the summary request was sent, the pinned regime,
the funding and margin-excess budgets from the real mapper/projection net of every
hold below, and an expiry. Every non-risk-reducing write needs a valid permit and
spends its all-in cost (and margin use) from it at send time (IbkrSession.spend). No
permit: refused. Any capital event the permit did not already pay for (a foreign or
manual buy, a fill or fee beyond what was charged, an unknown status) voids it at once.

Holds subtracted from the budgets (ExecBook), kept until positively covered; unknown =
kept, and nothing is released by a calendar date or a time:
- buy executions (own and foreign, live or from a refresh's reqExecutions): notional +
  commission (the fee reserve until the report lands). A batch is covered only by a
  later fully verified refresh, sent after every execution in it and its commission
  report were received, whose own spend figure (the projection's stock funds, the
  exact source a permit spends) is at or below the baseline refresh's figure less the
  batch's debits. A deposit or any other unexplained credit therefore keeps the hold.
- execution corrections ("base.NN"): only a newer revision counts; an upward revision
  or fee after coverage reopens the increase as a fixed hold;
- orders seen cancelled with an unfilled remainder: held until the executions seen for
  that order account for every share IBKR reports filled.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from typing import Any

ZERO = Decimal(0)
GST = Decimal("1.09")                 # IBKR Singapore adds 9% GST to commissions
COVER_TOLERANCE = Decimal("1.00")     # USD rounding between our notional and IBKR's figure
# GrossPositionValue is marked to market, so its move also carries price drift: the batch's
# signed notional must match the GPV move within $1 + 2% of the batch's gross notional +
# 0.5% of the baseline GPV (lead ruling R1). A GPV that did not move at all never matches
# a fill larger than that band; a larger price move only keeps the hold.
GPV_FILL_TOLERANCE = Decimal(".02")
GPV_DRIFT_TOLERANCE = Decimal(".005")


def stock_fee_reserve(qty: Decimal, limit: Decimal, minimum: Decimal) -> Decimal:
    """Provisional all-in reserve for one US stock order: the larger of the per-order
    minimum and USD 0.005/share (IBKR Pro Fixed), plus 1% of notional for venue,
    clearing, regulatory pass-through and per-partial minimums, times GST. A
    deliberately loose upper bound until the one-share probe measures the real fee:
    https://www.interactivebrokers.com/en/pricing/commissions-stocks.php"""
    qty, limit = abs(Decimal(qty)), abs(Decimal(limit))
    base = max(Decimal(minimum), Decimal("0.005") * qty) + Decimal("0.01") * qty * limit
    return (base * GST).quantize(Decimal("0.01"), rounding=ROUND_CEILING)


@dataclass(frozen=True)
class EntryPermit:
    generation: int
    incarnation: int
    regime: str
    funds: Decimal
    issued: float      # session monotonic seconds (the summary send)
    expires: float
    excess: Decimal = ZERO   # margin-excess budget above the entry buffer
    # R4 final-send inputs from the same refresh: the mapped MarginCapacity (DayTradesRemaining,
    # SMA, own day-trade count, symbols sold today), the open-order commitments plus holds
    # SMA must also cover, and the underlyings with an option execution today (None: unknown).
    capacity: Any = None
    committed: Decimal = ZERO
    options_today: frozenset[str] | None = None


@dataclass
class _Exec:
    side: str          # "BOT" / "SLD" / "FIX" (a fixed reopened increase)
    shares: Decimal
    price: Decimal
    received: float    # monotonic: the latest input (execution or its report)
    order: str = ""
    rev: int = 0
    commission: Decimal | None = None
    con: int = 0


def split_exec_id(exec_id: str) -> tuple[str, int]:
    head, dot, tail = str(exec_id).rpartition(".")
    return (head, int(tail)) if dot and tail.isdigit() else (str(exec_id), 0)


@dataclass
class ExecBook:
    fee_minimum: Decimal
    execs: dict[str, _Exec] = field(default_factory=dict)
    cancel_holds: dict[str, tuple[Decimal, Decimal]] = field(default_factory=dict)  # order -> (amount, filled)
    # (cash, positions, sent, gpv, settled cash or None), taken when nothing is held
    # (cash, positions, sent, gpv, settled, wallet); wallet: the live Multi USD wallet
    baseline: tuple[Decimal, dict[int, Decimal], float, Decimal, Decimal | None, Decimal | None] | None = None
    covered: dict[str, tuple[int, Decimal, Decimal | None]] = field(default_factory=dict)  # base -> (rev, debit, fee)
    order_shares: dict[str, dict[str, Decimal]] = field(default_factory=dict)   # order -> base -> shares
    _fixes: int = 0

    def _reserve(self, e: _Exec) -> Decimal:
        return stock_fee_reserve(e.shares, e.price, self.fee_minimum)

    def _debit(self, e: _Exec) -> Decimal:
        if e.side == "FIX":
            return e.commission or ZERO
        fee = e.commission if e.commission is not None else self._reserve(e)
        notional = e.shares * e.price
        return notional + fee if e.side == "BOT" else fee - notional

    def _fix(self, base: str, amount: Decimal, received: float) -> None:
        if amount > ZERO:
            self._fixes += 1
            self.execs[f"{base}#fix{self._fixes}"] = _Exec("FIX", ZERO, ZERO, received, commission=amount)

    def record(self, exec_id: str, side: str, shares: Any, price: Any, received: float, order: str = "",
               con: int = 0) -> bool:
        """True when this changes what is held (a new execution or a newer revision)."""
        base, rev = split_exec_id(exec_id)
        e = _Exec(str(side).upper(), Decimal(str(shares)), Decimal(str(price)), received, order, rev, con=con)
        prior = self.execs.get(base)
        if prior is not None and rev <= prior.rev:
            return False                               # a re-read or an older arrival
        done = self.covered.get(base)
        if done is not None:
            if rev <= done[0]:
                return False
            new = e.shares * e.price + self._reserve(e) if e.side == "BOT" else self._reserve(e)
            self.covered[base] = (rev, max(done[1], new), None)
            self._fix(base, new - done[1], received)   # reopen only the increase
        else:
            self.execs[base] = e
        if order:
            self.order_shares.setdefault(order, {})[base] = e.shares
        return True

    def commission(self, exec_id: str, amount: Any, received: float) -> None:
        """Record a USD fee. A fee for an execution already covered (a later or larger
        report) reopens the increase as a fixed hold; one for an unknown execution or
        another revision is ignored here (the caller voids the permit for every report)."""
        base, rev = split_exec_id(exec_id)
        try:
            fee = abs(Decimal(str(amount)))
        except (ArithmeticError, ValueError):
            return
        if not fee.is_finite() or fee >= Decimal("1e300"):   # ib_async UNSET_DOUBLE: no fee yet;
            return                                            # the order's fee reserve stays held
        e = self.execs.get(base)
        if e is not None and e.side != "FIX":
            if rev == e.rev:
                e.commission, e.received = fee, max(e.received, received)
            return
        done = self.covered.get(base)
        if done is not None and done[0] == rev and (done[2] is None or fee > done[2]):
            self._fix(base, fee - (done[2] if done[2] is not None else ZERO), received)
            self.covered[base] = (rev, done[1], fee)

    def hold_cancel(self, order: str, amount: Decimal, filled: Any) -> None:
        if amount > ZERO:
            self.cancel_holds[order] = (amount, Decimal(str(filled or 0)))

    def order_filled(self, order: str) -> Decimal:
        return sum(self.order_shares.get(order, {}).values(), ZERO)

    def held(self) -> Decimal:
        """Everything not yet covered: buy debits, sell fees, fixed increases, cancel
        remainders (sells never fund)."""
        total = ZERO
        for e in self.execs.values():
            total += self._debit(e) if e.side in ("BOT", "FIX") else self._debit(e) + e.shares * e.price
        return total + sum((a for a, _ in self.cancel_holds.values()), ZERO)

    def dump(self, now: float) -> str:
        """The whole book as JSON, times as offsets from ``now`` (monotonic clocks do not
        survive a restart): R2 / the runtime review's restart finding. Baseline and covered
        set are saved together, so a restart neither frees a fill nor holds it twice."""
        def d(x: Decimal | None) -> str | None:
            return None if x is None else str(x)
        b = self.baseline
        return json.dumps({
            "execs": {k: [e.side, str(e.shares), str(e.price), e.received - now, e.order, e.rev,
                          d(e.commission), e.con] for k, e in self.execs.items()},
            "cancel_holds": {k: [str(a), str(f)] for k, (a, f) in self.cancel_holds.items()},
            "baseline": None if b is None else [str(b[0]), {str(c): str(q) for c, q in b[1].items()},
                                                 b[2] - now, str(b[3]), d(b[4]), d(b[5])],
            "covered": {k: [r, str(x), d(f)] for k, (r, x, f) in self.covered.items()},
            "order_shares": {o: {k: str(v) for k, v in m.items()} for o, m in self.order_shares.items()},
            "fixes": self._fixes}, sort_keys=True)

    def load(self, text: str, now: float) -> None:
        """Restore a dump (raises on anything malformed: the caller fails closed)."""
        def d(x: Any) -> Decimal | None:
            return None if x is None else Decimal(str(x))
        j = json.loads(text)
        self.execs = {k: _Exec(v[0], Decimal(v[1]), Decimal(v[2]), now + float(v[3]), v[4], int(v[5]),
                               d(v[6]), int(v[7])) for k, v in j["execs"].items()}
        self.cancel_holds = {k: (Decimal(a), Decimal(f)) for k, (a, f) in j["cancel_holds"].items()}
        b = j["baseline"]
        self.baseline = None if b is None else (Decimal(b[0]), {int(c): Decimal(q) for c, q in b[1].items()},
                                                now + float(b[2]), Decimal(b[3]), d(b[4]),
                                                d(b[5]) if len(b) > 5 else None)   # older dump: no wallet
        self.covered = {k: (int(r), Decimal(x), d(f)) for k, (r, x, f) in j["covered"].items()}
        self.order_shares = {o: {k: Decimal(v) for k, v in m.items()} for o, m in j["order_shares"].items()}
        self._fixes = int(j["fixes"])

    def cover(self, *, cash: Decimal | None, positions: dict[int, Decimal], sent: float,
              settle: float = 0.0, gpv: Decimal | None = None, settled: Decimal | None = None,
              wallet: Decimal | None = None, live: bool = False) -> None:
        """Apply one fully verified refresh (lead ruling F3): ``cash`` is its summary's USD
        TotalCashValue, ``positions`` its fresh positions read (conId -> quantity), its
        summary sent at ``sent``. The held batch is covered only when every execution in it
        and its fee were received after the baseline refresh and at least ``settle`` before
        this one, every traded position moved by exactly the batch's shares, and cash moved
        by the batch's debits within COVER_TOLERANCE (either way: an unrelated deposit or
        drop keeps the hold), the same summary's GrossPositionValue ``gpv`` moved by the
        batch's signed notional within the GPV band, and, where SettledCash is delivered
        (``settled``), it moved by the debits too (lead ruling R1). Live (Risk S1, 29 Dec
        2026): ``wallet`` and ``settled`` are the USD wallet and settled cash of the same
        request-scoped Multi read, and BOTH must be known at the baseline and now and BOTH
        must have moved by the debits; unknown is never covered in live. Nothing else
        releases it."""
        for order, (_, filled) in list(self.cancel_holds.items()):
            if self.order_filled(order) >= filled:
                del self.cancel_holds[order]           # every reported fill is accounted for
        if cash is None or gpv is None:
            return
        if self.execs and self.baseline is not None:
            cash0, pos0, sent0, gpv0, settled0, wallet0 = self.baseline
            batch = list(self.execs.values())
            moved: dict[int, Decimal] = {}
            for e in batch:
                if e.side in ("BOT", "SLD"):
                    moved[e.con] = moved.get(e.con, ZERO) + (e.shares if e.side == "BOT" else -e.shares)
            timely = all(sent0 < e.received <= sent - settle and (e.side == "FIX" or e.commission is not None)
                         for e in batch)
            shares_ok = all(con and positions.get(con, ZERO) - pos0.get(con, ZERO) == d for con, d in moved.items())
            debit = sum((self._debit(e) for e in batch), ZERO)
            trades = [e for e in batch if e.side in ("BOT", "SLD")]
            signed = sum((e.shares * e.price * (1 if e.side == "BOT" else -1) for e in trades), ZERO)
            band = (COVER_TOLERANCE + GPV_FILL_TOLERANCE * sum((e.shares * e.price for e in trades), ZERO)
                    + GPV_DRIFT_TOLERANCE * abs(gpv0))
            gpv_ok = abs((gpv - gpv0) - signed) <= band
            if live:            # Risk S1: the Multi wallet and settled cash both show the debit
                settled_ok = all(v is not None for v in (settled, settled0, wallet, wallet0)) and (
                    abs((settled0 - settled) - debit) <= COVER_TOLERANCE
                    and abs((wallet0 - wallet) - debit) <= COVER_TOLERANCE)
            else:
                settled_ok = (settled is None and settled0 is None) or (
                    settled is not None and settled0 is not None
                    and abs((settled0 - settled) - debit) <= COVER_TOLERANCE)
            if (timely and shares_ok and gpv_ok and settled_ok
                    and abs((cash0 - cash) - debit) <= COVER_TOLERANCE):
                for key, e in self.execs.items():
                    if e.side != "FIX":
                        self.covered[key] = (e.rev, self._debit(e), e.commission)
                self.execs.clear()
        if not self.execs:
            self.baseline = (cash, dict(positions), sent, gpv, settled, wallet)
