"""Options order execution (options desk slice C, flag ``OPTIONS_EXEC_V2``).

Broker mechanics for every wave 1 family, independent of how a structure was
chosen. Inputs are plain legs (`ExecLeg`) and a **signed net price per
structure unit: positive = debit paid, negative = credit received** (Alpaca's
mleg convention, docs.alpaca.markets/us/reference/postorder).

What this module guarantees:

* Bodies: one mleg order (2-4 legs, ratio_qty in lowest terms, position_intent
  on every leg) or one single-leg order. Every opening short leg is covered
  inside the same order; single-leg sell-to-open is refused (wave 2 seam).
* Repricing: cancel, confirm the cancel, then resubmit at the next rung with a
  new client order id. Never PATCH an mleg order (Alpaca may answer "replace
  mleg order is disabled"). Rungs are signed and never worse than the debit
  cap / credit floor.
* Errors: Alpaca's options 403/422 answers are classified; "expires soon" and
  the other non-retryable cases end the attempt cleanly without retrying.
* Fills: units and the signed net come from leg fills; a leg imbalance
  (one-sided fill) is reported with the exact closing orders that repair it.
* Deliveries: exercise, assignment and expiry are detected from the position
  diff at once (paper posts non-trade activities the next day) and confirmed
  by OPASN/OPEXC/OPEXP activities; `next_steps` applies the R3 rule.

Pure functions plus one async ladder runner; the caller owns the book, the
write-ahead and the alerts.
"""

from __future__ import annotations

import inspect
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from typing import Any, Literal

from stock_agent.broker import BrokerError, BrokerOrder, uncovered_option_open
from stock_agent.options_policy import parse_occ

logger = logging.getLogger(__name__)

MULTIPLIER = 100
MAX_LEGS = 4
MAX_CONTRACTS_PER_ORDER = 1000  # Alpaca expiration FAQ: 1,000 contracts or $50M notional per order
BROKER_LIQUIDATION_SOURCES = frozenset({"alpaca::auto_liquidate", "ibkr::auto_liquidate", "admin"})

Side = Literal["buy", "sell"]
Intent = Literal["buy_to_open", "sell_to_open", "buy_to_close", "sell_to_close"]
_OPEN = {"buy": "buy_to_open", "sell": "sell_to_open"}
_CLOSE = {"buy": "buy_to_close", "sell": "sell_to_close"}


class ExecSpecError(ValueError):
    """An order we refuse to build (bad legs, wrong sign, uncovered short)."""


class OptionsExecError(RuntimeError):
    """An outcome that is not known (cancel not confirmed). Always loud."""


# ------------------------------------------------------------------ legs
@dataclass(frozen=True)
class ExecLeg:
    symbol: str  # OCC
    side: Side
    intent: Intent
    ratio: int = 1

    def __post_init__(self) -> None:
        if self.side not in ("buy", "sell"):
            raise ExecSpecError(f"bad side {self.side!r}")
        if self.intent not in ("buy_to_open", "sell_to_open", "buy_to_close", "sell_to_close"):
            raise ExecSpecError(f"bad intent {self.intent!r}")
        if not self.intent.startswith(self.side):
            raise ExecSpecError(f"{self.symbol}: side {self.side} does not match intent {self.intent}")
        if not isinstance(self.ratio, int) or self.ratio < 1:
            raise ExecSpecError(f"{self.symbol}: ratio must be a positive integer")
        if parse_occ(self.symbol) is None:
            raise ExecSpecError(f"{self.symbol!r} is not an OCC option symbol")

    @property
    def opening(self) -> bool:
        return self.intent.endswith("_to_open")

    @property
    def sign(self) -> int:
        """+1 when we pay for this leg (buy), -1 when we receive (sell)."""
        return 1 if self.side == "buy" else -1

    @property
    def occ(self):
        return parse_occ(self.symbol)

    def reversed(self) -> ExecLeg:
        """The leg that closes this (opening) leg."""
        side: Side = "sell" if self.side == "buy" else "buy"
        return ExecLeg(self.symbol, side, _CLOSE[side], self.ratio)  # type: ignore[arg-type]


def open_legs(legs: Iterable[tuple[str, Side, int]]) -> list[ExecLeg]:
    """(symbol, opening side, ratio) -> opening ExecLegs."""
    return [ExecLeg(sym, side, _OPEN[side], ratio) for sym, side, ratio in legs]  # type: ignore[arg-type]


def close_legs(opened: Sequence[ExecLeg]) -> list[ExecLeg]:
    return [lg.reversed() if lg.opening else lg for lg in opened]


def _reduce_ratios(legs: Sequence[ExecLeg]) -> list[ExecLeg]:
    g = math.gcd(*[lg.ratio for lg in legs])
    if g == 1:
        return list(legs)
    return [ExecLeg(lg.symbol, lg.side, lg.intent, lg.ratio // g) for lg in legs]


# ------------------------------------------------------------------ bodies
def _fmt(x: float) -> str:
    return f"{x:.2f}"


def order_body(legs: Sequence[ExecLeg], qty: int, net_limit: float | None, client_order_id: str, *,
               expect: Literal["debit", "credit"] | None = None) -> dict[str, Any]:
    """The POST /v2/orders body for `qty` structure units at a signed net limit.

    `net_limit` is per structure unit (per share): + debit, - credit. `None`
    means a market order, allowed only when no leg opens. `expect` cross-checks
    the sign the caller believes it is sending."""
    if not legs:
        raise ExecSpecError("no legs")
    if len(legs) > MAX_LEGS:
        raise ExecSpecError(f"{len(legs)} legs; Alpaca allows at most {MAX_LEGS}")
    if len({lg.symbol for lg in legs}) != len(legs):
        raise ExecSpecError("a contract appears twice in one order")
    if len({lg.occ.underlying for lg in legs}) != 1:
        raise ExecSpecError("all legs of one order must share one underlying")
    if not isinstance(qty, int) or qty < 1:
        raise ExecSpecError(f"qty must be a positive whole number, got {qty!r}")
    if not client_order_id:
        raise ExecSpecError("client_order_id is required")
    legs = _reduce_ratios(legs)
    if qty * sum(lg.ratio for lg in legs) > MAX_CONTRACTS_PER_ORDER:
        raise ExecSpecError(f"more than {MAX_CONTRACTS_PER_ORDER} contracts in one order")
    opening = any(lg.opening for lg in legs)
    if net_limit is None:
        if opening:
            raise ExecSpecError("opening orders must be limit orders")
    else:
        if not math.isfinite(net_limit):
            raise ExecSpecError("limit must be finite")
        net_limit = round(net_limit, 2)
        if expect == "debit" and net_limit <= 0:
            raise ExecSpecError(f"expected a debit (positive limit), got {net_limit}")
        if expect == "credit" and net_limit >= 0:
            raise ExecSpecError(f"expected a credit (negative limit), got {net_limit}")
    if len(legs) == 1:
        lg = legs[0]
        if lg.intent == "sell_to_open":
            raise ExecSpecError("single-leg sell to open is a wave 2 family (covered call / cash-secured put)")
        body: dict[str, Any] = {"symbol": lg.symbol, "side": lg.side, "qty": str(qty * lg.ratio),
                                "time_in_force": "day", "position_intent": lg.intent,
                                "client_order_id": client_order_id}
        if net_limit is None:
            body["type"] = "market"
        else:
            # one contract: a buy pays (net > 0), a sell receives (net < 0)
            if (net_limit > 0) != (lg.side == "buy") or net_limit == 0:
                raise ExecSpecError(f"{lg.side} of {lg.symbol} cannot have signed limit {net_limit}")
            body.update(type="limit", limit_price=_fmt(abs(net_limit) / lg.ratio))
    else:
        body = {"order_class": "mleg", "qty": str(qty), "time_in_force": "day",
                "client_order_id": client_order_id,
                "legs": [{"symbol": lg.symbol, "side": lg.side, "ratio_qty": str(lg.ratio),
                          "position_intent": lg.intent} for lg in legs]}
        if net_limit is None:
            body["type"] = "market"
        else:
            body.update(type="limit", limit_price=_fmt(net_limit))
    why = uncovered_option_open(body)
    if why:
        raise ExecSpecError(why)
    return body


# ------------------------------------------------------------------ prices
def structure_net(legs: Sequence[ExecLeg], quotes: Mapping[str, tuple[float | None, float | None]],
                  how: Literal["mid", "natural"]) -> float | None:
    """Signed net per unit from (bid, ask) quotes. Natural = buys at ask, sells at bid."""
    total = 0.0
    for lg in legs:
        bid, ask = quotes.get(lg.symbol, (None, None))
        if ask is None or bid is None or ask < bid or bid < 0:
            return None
        if how == "mid":
            px = (bid + ask) / 2
        else:
            px = ask if lg.side == "buy" else bid
        total += lg.sign * lg.ratio * px
    return round(total, 4)


def _up(x: float) -> float:
    return math.ceil(round(x * 100, 6)) / 100


def _down(x: float) -> float:
    return math.floor(round(x * 100, 6)) / 100


def price_ladder(mid: float, natural: float, *, worst: float | None,
                 fracs: Sequence[float] = (0.0, 0.25, 0.6, 1.0)) -> tuple[float, ...]:
    """Signed rungs from mid towards natural, worst last, never worse than `worst`.

    All prices are signed nets (+ pay, - receive); "worse" means higher. For a
    debit, `worst` is the debit cap. For a credit, `worst` is minus the credit
    floor (a credit floor of 0.50 is worst=-0.50). Rungs round to the cent
    towards a fill but the bound rounds towards safety (cap down, floor up).
    Empty when even mid breaks the bound (the trade is refused, not chased)."""
    if natural < mid:
        natural = mid  # crossed or locked quote: no concession to give
    bound = None if worst is None else _down(worst)
    if bound is not None and mid > bound + 1e-9:
        return ()  # even mid breaks the cap / floor: refuse, don't chase
    out: list[float] = []
    for f in fracs:
        px = _up(mid + (natural - mid) * f)
        if bound is not None and px > bound:
            px = bound
        if not out or px > out[-1] + 1e-9:
            out.append(round(px, 2))
    return tuple(out)


def check_rungs(rungs: Sequence[float], *, worst: float | None, expect: Literal["debit", "credit"] | None) -> None:
    """A ladder handed in by selection: ascending (worst last), within the bound, one sign."""
    if not rungs:
        raise ExecSpecError("empty ladder")
    for a, b in zip(rungs, rungs[1:]):
        if b < a:
            raise ExecSpecError("ladder must run from best to worst price")
    if worst is not None and rungs[-1] > round(worst, 2) + 1e-9:
        raise ExecSpecError(f"last rung {rungs[-1]} is worse than the bound {worst}")
    if expect == "debit" and rungs[0] <= 0:
        raise ExecSpecError("a debit ladder must be positive")
    if expect == "credit" and rungs[-1] >= 0:
        raise ExecSpecError("a credit ladder must be negative")


# ------------------------------------------------------------------ broker errors
class OptErr(StrEnum):
    EXPIRY_CUTOFF = "expiry_cutoff"              # "... expires soon, unable to open new positions"
    EXPIRING_TODAY_LIMIT = "expiring_today_limit"  # "exceeded account limit for contracts expiring today"
    BUYING_POWER = "buying_power"                # "insufficient options buying power"
    UNDERLYING_QTY = "underlying_qty"            # covered call without free shares (wave 2)
    INTENT_MISMATCH = "intent_mismatch"
    UNCOVERED = "uncovered"                      # level / uncovered-leg refusal
    PUT_LIMIT_ABOVE_STRIKE = "put_limit_above_strike"
    ASSIGNMENT_LOCK = "assignment_lock"
    ROLL_AMBIGUOUS = "roll_ambiguous"
    MLEG_REPLACE_DISABLED = "mleg_replace_disabled"
    MLEG_CANCEL_DISABLED = "mleg_cancel_disabled"
    ORDER_STATE = "order_state"                  # replace/cancel against an order in the wrong state
    MARKET_HOURS = "market_hours"                # options market orders outside market hours
    NOT_TRADABLE = "not_tradable"                # contract not found / inactive / not options-enabled
    REJECTED = "rejected"                        # any other 4xx answer
    RETRYABLE = "retryable"                      # 429 / 5xx / timeout / network, outcome known
    UNCERTAIN = "uncertain"                      # outcome unknown: look the order up by client id
    AUTH = "auth"


# Message fragments from Alpaca's options error table (options-trading-overview).
# Messages may change; the status code is checked too and an unmatched 403/422
# falls back to REJECTED, which is also non-retryable.
_PATTERNS: tuple[tuple[str, OptErr], ...] = (
    ("expires soon", OptErr.EXPIRY_CUTOFF),
    ("contracts expiring today", OptErr.EXPIRING_TODAY_LIMIT),
    ("insufficient options buying power", OptErr.BUYING_POWER),
    ("buying power", OptErr.BUYING_POWER),
    ("insufficient underlying qty", OptErr.UNDERLYING_QTY),
    ("equity legs are allowed only", OptErr.UNDERLYING_QTY),
    ("position intent mismatch", OptErr.INTENT_MISMATCH),
    ("position intent is required", OptErr.INTENT_MISMATCH),
    ("uncovered", OptErr.UNCOVERED),
    ("not eligible to trade", OptErr.UNCOVERED),
    ("put sell limit price exceeds strike", OptErr.PUT_LIMIT_ABOVE_STRIKE),
    ("assignment lock", OptErr.ASSIGNMENT_LOCK),
    ("rolling contracts ambiguity", OptErr.ROLL_AMBIGUOUS),
    ("replace mleg order is disabled", OptErr.MLEG_REPLACE_DISABLED),
    ("cancel mleg order is disabled", OptErr.MLEG_CANCEL_DISABLED),
    ("cannot replace order", OptErr.ORDER_STATE),
    ("order already replaced", OptErr.ORDER_STATE),
    ("qty must be > filled_qty", OptErr.ORDER_STATE),
    ("order parameters are not changed", OptErr.ORDER_STATE),
    ("is already in", OptErr.ORDER_STATE),
    ("not replaceable", OptErr.ORDER_STATE),
    ("only allowed during market hours", OptErr.MARKET_HOURS),
    ("not found", OptErr.NOT_TRADABLE),
    ("not active", OptErr.NOT_TRADABLE),
    ("not tradable", OptErr.NOT_TRADABLE),
    ("options trading is not enabled", OptErr.NOT_TRADABLE),
)


@dataclass(frozen=True)
class ErrorClass:
    kind: OptErr
    message: str = ""
    # resubmitting the same order later in this session can succeed
    retry_this_session: bool = False
    # the idea is finished for this underlying/expiry (no alert-worthy failure)
    final: bool = True
    # page the owner: a bug or an account problem, not an expected market rule
    alert: bool = False


_CLASS = {
    OptErr.EXPIRY_CUTOFF: dict(final=True, alert=False),
    OptErr.EXPIRING_TODAY_LIMIT: dict(final=True, alert=False),
    OptErr.BUYING_POWER: dict(final=True, alert=True),
    OptErr.UNDERLYING_QTY: dict(final=True, alert=True),
    OptErr.INTENT_MISMATCH: dict(final=True, alert=True),
    OptErr.UNCOVERED: dict(final=True, alert=True),
    OptErr.PUT_LIMIT_ABOVE_STRIKE: dict(final=True, alert=True),
    OptErr.ASSIGNMENT_LOCK: dict(final=False, alert=True, retry_this_session=False),
    OptErr.ROLL_AMBIGUOUS: dict(final=True, alert=True),
    OptErr.MLEG_REPLACE_DISABLED: dict(final=True, alert=False),
    OptErr.MLEG_CANCEL_DISABLED: dict(final=False, alert=True),
    OptErr.ORDER_STATE: dict(final=False, alert=False, retry_this_session=True),
    OptErr.MARKET_HOURS: dict(final=False, alert=False, retry_this_session=True),
    OptErr.NOT_TRADABLE: dict(final=True, alert=False),
    OptErr.REJECTED: dict(final=True, alert=True),
    OptErr.RETRYABLE: dict(final=False, alert=False, retry_this_session=True),
    OptErr.UNCERTAIN: dict(final=False, alert=True),
    OptErr.AUTH: dict(final=False, alert=True),
}


def classify_error(e: BrokerError) -> ErrorClass:
    msg = str(e.message or "")
    if e.uncertain:
        kind = OptErr.UNCERTAIN
    elif e.kind == "auth":
        kind = OptErr.AUTH
    elif e.retryable:
        kind = OptErr.RETRYABLE
    elif e.kind == "guard":
        kind = OptErr.UNCOVERED if "uncovered" in msg or "not covered" in msg else OptErr.REJECTED
    else:
        low = msg.lower()
        kind = next((k for frag, k in _PATTERNS if frag in low), OptErr.REJECTED)
        if kind is OptErr.NOT_TRADABLE and e.kind == "not_found" and "order" in low:
            kind = OptErr.ORDER_STATE
    return ErrorClass(kind, msg, **_CLASS[kind])


# ------------------------------------------------------------------ fills
@dataclass(frozen=True)
class FillReading:
    units: int                     # whole structure units filled on every leg
    net: float | None              # signed net per unit (+ paid / - received); None if prices missing
    leg_filled: dict[str, float]   # contracts filled per leg symbol
    excess: dict[str, float]       # contracts filled beyond `units` per leg (one-sided fill)
    broker_liquidation: bool = False

    @property
    def imbalanced(self) -> bool:
        return any(v > 1e-9 for v in self.excess.values())


def is_broker_liquidation(order: BrokerOrder) -> bool:
    src = (order.source or "").lower()
    return src in BROKER_LIQUIDATION_SOURCES or src.startswith("alpaca::")


def read_fill(order: BrokerOrder, legs: Sequence[ExecLeg]) -> FillReading:
    """Units and signed net from an order's leg fills.

    Units are the smallest whole number every leg has filled (filled/ratio);
    anything beyond that on a leg is `excess` and must be repaired."""
    legs = _reduce_ratios(legs)
    liq = is_broker_liquidation(order)
    if len(legs) == 1 and not order.legs:
        lg = legs[0]
        filled = float(order.filled_qty or 0)
        units = int(filled // lg.ratio)
        net = None if order.filled_avg_price is None or units == 0 else round(
            lg.sign * lg.ratio * float(order.filled_avg_price), 4)
        return FillReading(units, net, {lg.symbol: filled}, {lg.symbol: filled - units * lg.ratio}, liq)
    by_sym = {o.symbol: o for o in order.legs}
    filled = {lg.symbol: float(by_sym[lg.symbol].filled_qty or 0) if lg.symbol in by_sym else 0.0 for lg in legs}
    units = min(int(round(filled[lg.symbol] / lg.ratio, 6) // 1) for lg in legs)
    excess = {lg.symbol: round(filled[lg.symbol] - units * lg.ratio, 6) for lg in legs}
    net: float | None = None
    if units > 0:
        total = 0.0
        for lg in legs:
            bo = by_sym.get(lg.symbol)
            if bo is None or bo.filled_avg_price is None:
                total = math.nan
                break
            total += lg.sign * lg.ratio * float(bo.filled_avg_price)
        net = None if math.isnan(total) else round(total, 4)
    return FillReading(units, net, filled, excess, liq)


def close_value_floor(legs: Sequence[Any]) -> float | None:
    """The worst per-share value of closing a held structure: the minimum of its
    expiry payoff, Σ sign·ratio·intrinsic(S), over every underlying price S >= 0.

    No-arbitrage bound: the package is never worth less than that, so paying at
    most ``-floor`` (vertical: the strike width; condor: the wider wing) to close
    it can never lose more than the certified max loss. Signed like the close
    value: + receive, - pay. Legs need ``side`` ("buy" = held long), ``type``,
    ``strike`` and ``ratio``.

    None when no such bound exists or is needed: the payoff is unbounded below
    (a net short call: uncovered upside), or never negative (a long structure:
    closing only receives), or a leg is malformed."""
    try:
        parts = [(1 if lg.side == "buy" else -1, int(getattr(lg, "ratio", 1) or 1), str(lg.type), float(lg.strike))
                 for lg in legs]
    except (AttributeError, TypeError, ValueError):
        return None
    if not parts or any(t not in ("call", "put") or not math.isfinite(k) or k < 0 or r <= 0
                        for _, r, t, k in parts):
        return None
    if sum(sg * r for sg, r, t, _ in parts if t == "call") < 0:
        return None  # short calls beyond the long calls: no upper bound on what closing costs

    def payoff(s: float) -> float:
        return sum(sg * r * (max(s - k, 0.0) if t == "call" else max(k - s, 0.0)) for sg, r, t, k in parts)

    # piecewise linear in S: the minimum sits at 0 or a strike (the tail beyond the top strike is non-decreasing)
    worst = min(payoff(s) for s in {0.0, *(k for _, _, _, k in parts)})
    if worst >= 0:
        return None
    return round(worst, 4)


@dataclass(frozen=True)
class RepairOrder:
    leg: ExecLeg      # a closing leg
    qty: int          # contracts


def imbalance_repairs(legs: Sequence[ExecLeg], excess: Mapping[str, float]) -> list[RepairOrder]:
    """Single-leg orders that flatten a one-sided fill. Shorts are bought back first.

    For an opening order the excess legs are open positions without their
    partner, so each is closed. For a closing order the excess legs are
    already closed while their partner is still open; the partner is closed
    for the same number of contracts (scaled by ratio)."""
    out: list[RepairOrder] = []
    by_sym = {lg.symbol: lg for lg in legs}
    opening = all(lg.opening for lg in legs)
    if opening:
        for sym, x in excess.items():
            n = int(math.floor(x + 1e-9))
            if n >= 1:
                out.append(RepairOrder(by_sym[sym].reversed(), n))
    else:
        # a closing order that filled some legs further than others: close the rest of the others
        top = max((x / by_sym[s].ratio for s, x in excess.items()), default=0.0)
        for lg in legs:
            need = int(math.floor(top * lg.ratio - excess.get(lg.symbol, 0.0) + 1e-9))
            if need >= 1:
                out.append(RepairOrder(lg, need))
    out.sort(key=lambda r: 0 if r.leg.intent == "buy_to_close" else 1)
    return out


# ------------------------------------------------------------------ ladder runner
@dataclass
class LadderResult:
    filled_units: int = 0
    net: float | None = None             # unit-weighted signed net per unit
    status: str = "not_sent"             # filled | partial | exhausted | gate | error | working
    order_ids: list[str] = field(default_factory=list)
    rungs_sent: list[float | None] = field(default_factory=list)
    error: ErrorClass | None = None
    working_order_id: str | None = None  # cancel not confirmed: still at the broker
    excess: dict[str, float] = field(default_factory=dict)
    repairs: list[RepairOrder] = field(default_factory=list)
    broker_liquidation: bool = False

    @property
    def done(self) -> bool:
        return self.status in ("filled", "partial", "exhausted", "gate", "error")


async def _maybe(x: Any) -> Any:
    return await x if inspect.isawaitable(x) else x


async def run_ladder(
    broker: Any,
    legs: Sequence[ExecLeg],
    qty: int,
    rungs: Sequence[float | None],
    *,
    client_id: Callable[[int], str],
    wait_s: float,
    poll_s: float,
    cancel_wait_s: float = 30.0,
    expect: Literal["debit", "credit"] | None = None,
    worst: float | None = None,
    gate: Callable[[], Awaitable[tuple[bool, str]] | tuple[bool, str]] | None = None,
    before_submit: Callable[[int, str, float | None], Any] | None = None,
    after_order: Callable[[BrokerOrder], Any] | None = None,
    stop_on_partial: bool = True,
) -> LadderResult:
    """Work an order through signed rungs by cancel-confirm-resubmit.

    `before_submit(attempt, client_id, limit)` runs before every HTTP submit
    (write-ahead). A submit whose outcome is unknown re-raises the
    BrokerError (the broker already looked the client id up). Opening ladders
    stop after any fill (`stop_on_partial`); closing ladders work the
    remainder until every unit is closed or the rungs run out. A `None` rung is
    a market order (closing ladders only)."""
    if any(r is None for r in rungs) and any(lg.opening for lg in legs):
        raise ExecSpecError("market rungs are for closing orders only")
    priced = [r for r in rungs if r is not None]
    if priced:
        check_rungs(priced, worst=worst, expect=expect)
    res = LadderResult()
    paid = 0.0
    net_known = True
    for attempt, limit in enumerate(rungs):
        remaining = qty - res.filled_units
        if remaining <= 0:
            break
        if attempt and gate is not None:
            ok, why = await _maybe(gate())
            if not ok:
                res.status = "gate"
                break
        cid = client_id(attempt)
        body = order_body(legs, remaining, limit, cid, expect=expect)
        if before_submit is not None:
            await _maybe(before_submit(attempt, cid, limit))
        res.rungs_sent.append(limit)
        try:
            order = await broker.submit_raw_order(body)
        except BrokerError as e:
            if e.uncertain:
                raise
            res.error = classify_error(e)
            res.status = "error"
            break
        res.order_ids.append(order.id)
        order = await broker.wait_terminal(order.id, timeout_s=wait_s, poll_s=poll_s)
        if not order.is_terminal:
            try:
                await broker.cancel_order(order.id)
            except BrokerError as e:
                cls = classify_error(e)
                if cls.kind is OptErr.UNCERTAIN or e.uncertain:
                    raise
                res.error = cls
            order = await broker.wait_terminal(order.id, timeout_s=cancel_wait_s, poll_s=poll_s)
            if not order.is_terminal:
                res.working_order_id = order.id
                res.status = "working"
                if after_order is not None:
                    await _maybe(after_order(order))
                return res
        if after_order is not None:
            await _maybe(after_order(order))
        reading = read_fill(order, legs)
        res.broker_liquidation = res.broker_liquidation or reading.broker_liquidation
        if reading.units > 0:
            if reading.net is None:
                net_known = False
            else:
                paid += reading.net * reading.units
            res.filled_units += reading.units
        if reading.imbalanced:
            res.excess = {s: x for s, x in reading.excess.items() if x > 1e-9}
            res.repairs = imbalance_repairs(legs, res.excess)
            res.status = "partial" if res.filled_units else "error"
            if res.error is None and not res.filled_units:
                res.error = ErrorClass(OptErr.REJECTED, "one-sided fill", final=False, alert=True)
            break
        if res.filled_units >= qty:
            res.status = "filled"
            break
        if reading.units > 0 and stop_on_partial:
            res.status = "partial"
            break
        if res.error is not None and res.error.kind is OptErr.MLEG_CANCEL_DISABLED:
            res.status = "error"
            break
    else:
        res.status = "partial" if res.filled_units else "exhausted"
    if res.status in ("not_sent",):
        res.status = "exhausted"
    if res.filled_units and net_known:
        res.net = round(paid / res.filled_units, 4)
    return res


# ------------------------------------------------------------------ deliveries
DeliveryKind = Literal["assigned", "exercised", "expired", "unexplained"]
_ACT_KIND = {"OPASN": "assigned", "OPEXC": "exercised", "OPXRC": "exercised", "OPEXP": "expired"}


@dataclass(frozen=True)
class HeldLeg:
    """One option leg we hold for a structure (signed contracts: + long, - short)."""

    structure_id: str
    symbol: str
    contracts: int


@dataclass(frozen=True)
class Delivery:
    structure_id: str
    symbol: str
    underlying: str
    kind: DeliveryKind
    contracts: int          # contracts that left the position
    share_delta: int        # expected share change for us (+ received, - delivered)
    strike: float
    confirmed: bool         # matched by an activity (OPASN/OPEXC/OPEXP)
    activity_id: str | None = None


def _expected_shares(sym: str, signed_before: int, contracts: int) -> int:
    o = parse_occ(sym)
    long_ = signed_before > 0
    per = MULTIPLIER * contracts
    if o.type == "call":
        return per if long_ else -per   # exercise buys shares; assignment delivers them
    return -per if long_ else per       # put exercise sells shares; assignment buys them


def _activity_index(activities: Iterable[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    out: dict[str, list[Mapping[str, Any]]] = {}
    for a in activities or ():
        t = str(a.get("activity_type") or "")
        if t in _ACT_KIND:
            out.setdefault(str(a.get("symbol") or ""), []).append(a)
    return out


def detect_deliveries(
    held: Sequence[HeldLeg],
    before: Mapping[str, float],
    after: Mapping[str, float],
    *,
    own_fills: Mapping[str, float] | None = None,
    activities: Iterable[Mapping[str, Any]] = (),
    today: date,
) -> list[Delivery]:
    """Option legs that left the account without an order of ours.

    `before`/`after` are signed broker quantities by symbol (options and the
    underlying shares); `own_fills` is the signed change our own fills
    explain between the two reads. A shrunk leg is classified from an
    activity when one exists; otherwise from the unexplained share change on
    its underlying (provisional). A leg gone after its expiry with no share
    change is `expired`; anything else is `unexplained` (block opens)."""
    own = own_fills or {}
    acts = _activity_index(activities)

    def moved(sym: str) -> float:
        return float(after.get(sym, 0.0)) - float(before.get(sym, 0.0)) - float(own.get(sym, 0.0))

    # contracts that left, per symbol, allocated to structures in book order
    gone: list[tuple[HeldLeg, int]] = []
    for sym in dict.fromkeys(h.symbol for h in held):
        change = moved(sym)
        start = float(before.get(sym, 0.0))
        if start == 0 or change == 0 or (change > 0) == (start > 0):
            continue  # nothing held, nothing moved, or the position grew
        left = int(round(min(abs(change), abs(start))))
        for h in (x for x in held if x.symbol == sym):
            take = min(left, abs(h.contracts))
            if take:
                gone.append((h, take))
                left -= take
    by_und: dict[str, list[tuple[HeldLeg, int]]] = {}
    for h, n in gone:
        by_und.setdefault(parse_occ(h.symbol).underlying, []).append((h, n))
    out: list[Delivery] = []
    for und, items in by_und.items():
        share_move = int(round(moved(und)))
        unconfirmed: list[tuple[HeldLeg, int, int]] = []
        expected_total = 0
        for h, n in items:
            o = parse_occ(h.symbol)
            exp_sh = _expected_shares(h.symbol, h.contracts, n)
            hits = acts.get(h.symbol) or []
            if hits:
                a = hits[0]
                kind = _ACT_KIND[str(a.get("activity_type"))]
                out.append(Delivery(h.structure_id, h.symbol, und, kind, n, 0 if kind == "expired" else exp_sh,
                                    o.strike, True, str(a.get("id") or "") or None))
                if kind != "expired":
                    expected_total += exp_sh
                continue
            unconfirmed.append((h, n, exp_sh))
        rest = share_move - expected_total
        # provisional: the unexplained share change has to match the legs that left
        exp_sum = sum(e for _, _, e in unconfirmed)
        for h, n, exp_sh in unconfirmed:
            o = parse_occ(h.symbol)
            if rest != 0 and rest == exp_sum:
                kind: DeliveryKind = "exercised" if h.contracts > 0 else "assigned"
                out.append(Delivery(h.structure_id, h.symbol, und, kind, n, exp_sh, o.strike, False))
            elif rest == 0 and o.expiry <= today:
                out.append(Delivery(h.structure_id, h.symbol, und, "expired", n, 0, o.strike, False))
            else:
                out.append(Delivery(h.structure_id, h.symbol, und, "unexplained", n, 0, o.strike, False))
    return out


class StepKind(StrEnum):
    COVER_SHORT = "cover_short"            # shares are short: buy them back now (existing path)
    ADOPT_AND_STOP = "adopt_and_stop"      # assigned shares fit equity limits: ledger lot + stop
    SELL_AT_NEXT_OPEN = "sell_at_next_open"  # otherwise: sell the delivered shares at the next open
    CLOSE_LEGS = "close_legs"              # close what is left of a structure that lost a leg
    BLOCK_OPENS = "block_opens"            # an unexplained change: structure unknown, no new opens


@dataclass(frozen=True)
class NextStep:
    kind: StepKind
    symbol: str
    qty: int = 0
    structure_id: str | None = None
    price: float | None = None
    urgent: bool = False
    reason: str = ""


def next_steps(
    deliveries: Sequence[Delivery],
    *,
    shares_after: Mapping[str, float],
    remaining: Mapping[str, Sequence[HeldLeg]],
    fits_equity_limits: Callable[[str, int, float], bool],
    research_bearish: Callable[[str], bool],
) -> list[NextStep]:
    """The R3 rule for what follows an exercise or assignment.

    * Shares short after the event: cover at once (the existing cover path).
    * Shares received: adopt the lot with a stop if it fits the equity limits
      and research is not bearish on the name; otherwise sell at the next open.
    * Any structure that lost a leg and still holds legs: close them. A
      remaining short leg is urgent (it may now be uncovered).
    * Unexplained changes block new opens until a reconcile explains them."""
    out: list[NextStep] = []
    got: dict[str, tuple[int, float]] = {}
    touched: dict[str, str] = {}
    for d in deliveries:
        if d.kind == "unexplained":
            out.append(NextStep(StepKind.BLOCK_OPENS, d.symbol, d.contracts, d.structure_id,
                                reason="option position changed without an order or an activity"))
            continue
        touched.setdefault(d.structure_id, d.kind)
        if d.share_delta > 0:
            n, cost = got.get(d.underlying, (0, 0.0))
            got[d.underlying] = (n + d.share_delta, cost + d.share_delta * d.strike)
    unds = {d.underlying for d in deliveries if d.kind in ("assigned", "exercised")}
    for und in sorted(unds):
        held = float(shares_after.get(und, 0.0))
        if held < 0:
            out.append(NextStep(StepKind.COVER_SHORT, und, int(math.ceil(-held)), urgent=True,
                                reason="exercise/assignment left a short stock position"))
            continue
        n, cost = got.get(und, (0, 0.0))
        n = min(n, int(math.floor(held)))
        if n <= 0:
            continue
        px = round(cost / max(got[und][0], 1), 4)
        if fits_equity_limits(und, n, px) and not research_bearish(und):
            out.append(NextStep(StepKind.ADOPT_AND_STOP, und, n, price=px,
                                reason="assigned shares fit the equity limits"))
        else:
            out.append(NextStep(StepKind.SELL_AT_NEXT_OPEN, und, n, price=px,
                                reason="assigned shares do not fit the equity limits or research is bearish"))
    for sid, kind in touched.items():
        rest = [h for h in remaining.get(sid, ()) if h.contracts != 0]
        if not rest:
            continue
        urgent = any(h.contracts < 0 for h in rest)
        out.append(NextStep(StepKind.CLOSE_LEGS, sid, sum(abs(h.contracts) for h in rest), sid, urgent=urgent,
                            reason=f"a leg was {kind}; the rest of the structure is closed"
                                   + (" (a short leg is left)" if urgent else "")))
    return out
