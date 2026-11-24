"""`pnl_live_equiv`: the P&L a structure would have made with live-money fills.

Model v1, agreed with strategy_analyst on 24 Nov 2026 (plan R2/R6). Scorecards
judge families on this number, never on the raw paper fill.

For every execution (one open or one close, all legs at one moment):

- each leg contributes a signed per-share amount: + for a sell (cash in), - for a buy;
- M = signed net mid, N = signed net natural (sells at the bid, buys at the ask),
  both from the leg quotes valid at the fill time;
- A = signed net of the actual paper fill prices;
- modelled net = min(A, M + lambda * (N - M)); lambda by quote grade:
  realtime 0.25, delayed 0.50, indicative 0.50; stress run lambda = 1.0;
- cash = modelled net x 100 x filled units;
- fees = max($0.65 model floor, actual dated Alpaca fees) per contract per leg,
  every open and close side; stress run doubles them.

Expiry, assignment and exercise settle at the recorded cashflow with no haircut
and no per-contract fee, once per contract. An unproved settlement, or a missing,
crossed or stale quote at any execution, makes the structure unscorable: the
result carries `pnl=None` and a reason, and must never fall back to paper P&L.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from stock_agent.options_fees import CONTRACT_MULTIPLIER, option_fees

HAIRCUT_MODEL_VERSION = "v1"
LAMBDA_BY_GRADE: dict[str, float] = {"realtime": 0.25, "delayed": 0.50, "indicative": 0.50}
STRESS_LAMBDA = 1.0
STRESS_FEE_MULTIPLIER = 2.0
MODEL_FEE_FLOOR_PER_CONTRACT = 0.65
DEFAULT_MAX_QUOTE_AGE_S = 120.0


class Unscorable(ValueError):
    """The structure cannot be scored; the message is the reason."""


@dataclass(frozen=True)
class LegQuote:
    bid: float | None
    ask: float | None
    ts: datetime | None


@dataclass(frozen=True)
class LegFill:
    symbol: str
    side: str  # "buy" | "sell"
    ratio: int
    price: float  # actual paper fill, per share
    quote: LegQuote | None


@dataclass(frozen=True)
class Execution:
    kind: str  # "open" | "close"
    at: datetime
    units: int  # filled structure units (the parent quantity actually filled)
    grade: str  # "realtime" | "delayed" | "indicative"
    legs: Sequence[LegFill]
    actual_fees: float | None = None  # dollars, from the broker activity if known


@dataclass(frozen=True)
class Settlement:
    kind: str  # "expiry" | "assignment" | "exercise"
    symbol: str
    contracts: int
    cashflow: float  # signed dollars, linked stock marked and its fees included
    proven: bool  # backed by broker activities (OPEXP / OPASN+OPTRD / OPEXC+OPTRD)


@dataclass
class HaircutResult:
    pnl: float | None
    scorable: bool
    reason: str | None
    paper_pnl: float | None  # paper cash before fees, for comparison only
    fees: float
    r_multiple: float | None
    version: str = HAIRCUT_MODEL_VERSION
    stress: bool = False
    cashflows: list[float] = field(default_factory=list)


def _sign(side: str) -> int:
    if side == "sell":
        return 1
    if side == "buy":
        return -1
    raise Unscorable(f"unknown side {side!r}")


def _check_quote(leg: LegFill, at: datetime, max_age_s: float) -> tuple[float, float]:
    q = leg.quote
    if q is None or q.bid is None or q.ask is None or q.ts is None:
        raise Unscorable(f"missing quote for {leg.symbol}")
    if q.bid < 0 or q.ask <= 0:
        raise Unscorable(f"invalid quote for {leg.symbol}")
    if q.bid > q.ask:
        raise Unscorable(f"crossed quote for {leg.symbol}")
    age = (at - q.ts).total_seconds()
    if age < 0:  # a quote stamped after the fill is not evidence of the market at the fill
        raise Unscorable(f"quote after fill for {leg.symbol}")
    if age > max_age_s:  # no delay allowance: a delayed snapshot is not an executable market
        raise Unscorable(f"stale quote for {leg.symbol}")
    return q.bid, q.ask


def execution_cash(ex: Execution, *, stress: bool = False,
                   max_quote_age_s: float = DEFAULT_MAX_QUOTE_AGE_S) -> tuple[float, float, float]:
    """(modelled cash, paper cash, fees) in dollars for one execution."""
    if ex.kind not in ("open", "close"):
        raise Unscorable(f"unknown execution kind {ex.kind!r}")
    if ex.units <= 0:
        raise Unscorable("execution with no filled units")
    if not ex.legs:
        raise Unscorable("execution with no legs")
    if stress:
        lam = STRESS_LAMBDA
    else:
        if ex.grade not in LAMBDA_BY_GRADE:
            raise Unscorable(f"unknown quote grade {ex.grade!r}")
        lam = LAMBDA_BY_GRADE[ex.grade]
    m = n = a = 0.0
    reg_fees = 0.0
    contracts_total = 0
    for leg in ex.legs:
        if leg.ratio <= 0:
            raise Unscorable(f"bad ratio for {leg.symbol}")
        s = _sign(leg.side)
        bid, ask = _check_quote(leg, ex.at, max_quote_age_s)
        mid = (bid + ask) / 2.0
        natural = bid if s > 0 else ask
        m += s * leg.ratio * mid
        n += s * leg.ratio * natural
        a += s * leg.ratio * leg.price
        contracts = leg.ratio * ex.units
        contracts_total += contracts
        reg_fees += option_fees(contracts, leg.side, leg.price, ex.at.date())
    modelled = min(a, m + lam * (n - m))
    floor = MODEL_FEE_FLOOR_PER_CONTRACT * contracts_total
    fees = max(floor, reg_fees, ex.actual_fees or 0.0)
    if stress:
        fees *= STRESS_FEE_MULTIPLIER
    scale = CONTRACT_MULTIPLIER * ex.units
    return modelled * scale, a * scale, fees


def pnl_live_equiv(executions: Iterable[Execution], settlements: Iterable[Settlement] = (), *,
                   max_loss: float | None = None, stress: bool = False,
                   max_quote_age_s: float = DEFAULT_MAX_QUOTE_AGE_S) -> HaircutResult:
    """Score one closed structure. Never raises; unscorable cases return pnl=None."""
    executions = list(executions)
    settlements = list(settlements)
    try:
        return _score(executions, settlements, max_loss, stress, max_quote_age_s)
    except Unscorable as e:
        return HaircutResult(pnl=None, scorable=False, reason=str(e), paper_pnl=None, fees=0.0,
                             r_multiple=None, stress=stress)


def _score(executions: list[Execution], settlements: list[Settlement], max_loss: float | None,
           stress: bool, max_age: float) -> HaircutResult:
    if not any(e.kind == "open" for e in executions):
        raise Unscorable("no opening execution")
    net: dict[str, int] = defaultdict(int)  # contracts still open, signed by opening side
    opened: dict[str, int] = defaultdict(int)
    model_total = paper_total = fees_total = 0.0
    flows: list[float] = []
    for ex in sorted(executions, key=lambda e: e.at):
        cash, paper, fees = execution_cash(ex, stress=stress, max_quote_age_s=max_age)
        for leg in ex.legs:
            c = leg.ratio * ex.units
            if ex.kind == "open":
                opened[leg.symbol] += c
                net[leg.symbol] += c
            else:
                if net[leg.symbol] < c:
                    raise Unscorable(f"close exceeds open quantity for {leg.symbol}")
                net[leg.symbol] -= c
        model_total += cash
        paper_total += paper
        fees_total += fees
        flows.append(cash - fees)
    seen: set[tuple[str, str]] = set()
    for st in settlements:
        if not st.proven:
            raise Unscorable(f"unproved {st.kind} for {st.symbol}")
        if st.kind not in ("expiry", "assignment", "exercise"):
            raise Unscorable(f"unknown settlement kind {st.kind!r}")
        if st.symbol not in opened:
            raise Unscorable(f"settlement for unknown leg {st.symbol}")
        if net[st.symbol] < st.contracts or st.contracts <= 0:
            raise Unscorable(f"settlement exceeds open quantity for {st.symbol}")
        key = (st.symbol, st.kind)
        if key in seen:
            raise Unscorable(f"duplicate {st.kind} for {st.symbol}")
        seen.add(key)
        net[st.symbol] -= st.contracts
        model_total += st.cashflow
        paper_total += st.cashflow
        flows.append(st.cashflow)
    still_open = sorted(s for s, q in net.items() if q)
    if still_open:
        raise Unscorable("structure not flat: " + ", ".join(still_open))
    pnl = model_total - fees_total
    r = pnl / max_loss if max_loss and max_loss > 0 else None
    return HaircutResult(pnl=pnl, scorable=True, reason=None, paper_pnl=paper_total, fees=fees_total,
                         r_multiple=r, stress=stress, cashflows=flows)
