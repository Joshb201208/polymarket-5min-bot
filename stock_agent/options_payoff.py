"""N-leg expiry payoff engine (INTERFACES.md §4).

Piecewise-linear intrinsic payoff at the first expiry, mirroring Alpaca's
universal spread rule: the maintenance requirement is the theoretical maximum
loss of the intrinsic payoff, and an mleg's cost basis is that requirement plus
the signed net price (https://docs.alpaca.markets/us/docs/options-level-3-trading).

Signs: ``net_ps`` is per share, + = debit paid, - = credit received.
Money results are dollars per unit (one contract of each leg ratio).
Legs that expire after the first expiry are valued at intrinsic, which is a
lower bound for a long American option; a later short has no upper bound, so
the structure is refused as unbounded.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date

from stock_agent.options_structs import LegSpec

MULTIPLIER = 100
_EPS = 1e-9


@dataclass(frozen=True)
class PayoffResult:
    net_ps: float
    max_loss: float
    max_profit: float | None
    breakevens: tuple[float, ...]
    bp_required: float
    maint_margin: float
    bounded: bool
    first_expiry: date
    multi_expiry: bool
    assignment_notional: float
    reason: str | None = None


def _is_call(leg: LegSpec) -> bool:
    return leg.type.lower() in {"call", "c"}


def _intrinsic(leg: LegSpec, price: float) -> float:
    return max(0.0, price - leg.strike) if _is_call(leg) else max(0.0, leg.strike - price)


def payoff_at(legs: Sequence[LegSpec], price: float, *, shares: int = 0, share_basis: float = 0.0,
              multiplier: int = MULTIPLIER) -> float:
    """Intrinsic value in dollars per unit at ``price`` on the first expiry (premium excluded)."""
    total = sum(leg.sign * leg.ratio * _intrinsic(leg, price) for leg in legs) * multiplier
    return total + shares * (price - share_basis)


def _slope_above(legs: Sequence[LegSpec], shares: int, multiplier: int) -> float:
    return sum(leg.sign * leg.ratio for leg in legs if _is_call(leg)) * multiplier + shares


def payoff(legs: Sequence[LegSpec], net_ps: float, *, shares: int = 0, share_basis: float = 0.0,
           multiplier: int = MULTIPLIER) -> PayoffResult:
    if not legs:
        raise ValueError("payoff needs at least one leg")
    if any(leg.ratio <= 0 for leg in legs):
        raise ValueError("leg ratio must be positive")
    first = min(leg.expiry for leg in legs)
    multi = any(leg.expiry != first for leg in legs)
    reason: str | None = None
    if any(leg.expiry != first and leg.sign < 0 for leg in legs):
        reason = "uncovered_later_short"
    assignment = round(sum(leg.strike * multiplier * leg.ratio for leg in legs if leg.sign < 0), 2)

    strikes = sorted({float(leg.strike) for leg in legs})
    points = [0.0, *strikes]
    values = [payoff_at(legs, p, shares=shares, share_basis=share_basis, multiplier=multiplier) for p in points]
    slope = _slope_above(legs, shares, multiplier)
    premium = net_ps * multiplier
    pnl = [v - premium for v in values]

    unbounded_loss = slope < -_EPS
    if unbounded_loss and reason is None:
        reason = "unbounded_upside_loss"
    bounded = reason is None
    min_intrinsic = min(values)
    maint = round(max(0.0, -min_intrinsic), 2) if not unbounded_loss else float("inf")
    max_loss = round(max(0.0, -min(pnl)), 2) if bounded else float("inf")
    # a later long leg is only bounded below, so the upside of a multi-expiry structure is unknown
    max_profit = None if (slope > _EPS or multi) else round(max(pnl), 2)
    return PayoffResult(
        net_ps=net_ps,
        max_loss=max_loss,
        max_profit=max_profit,
        breakevens=_breakevens(points, pnl, slope),
        bp_required=round(maint + premium, 2) if bounded else float("inf"),
        maint_margin=maint,
        bounded=bounded,
        first_expiry=first,
        multi_expiry=multi,
        assignment_notional=assignment,
        reason=reason,
    )


def _breakevens(points: list[float], pnl: list[float], slope: float) -> tuple[float, ...]:
    out: list[float] = []

    def add(x: float) -> None:
        x = round(x, 4)
        if x >= 0 and (not out or abs(out[-1] - x) > 1e-6):
            out.append(x)

    for (x0, y0), (x1, y1) in zip(zip(points, pnl), zip(points[1:], pnl[1:])):
        if abs(y0) <= _EPS and (x0 > 0 or len(out) == 0) and abs(y1) > _EPS:
            add(x0)
        if y0 * y1 < 0:
            add(x0 + (x1 - x0) * (-y0) / (y1 - y0))
    xn, yn = points[-1], pnl[-1]
    if abs(yn) <= _EPS and abs(slope) > _EPS:
        add(xn)
    elif abs(slope) > _EPS and yn * slope < 0:
        add(xn - yn / slope)
    return tuple(out)


def scale(r: PayoffResult, qty: int) -> PayoffResult:
    """Dollar fields for ``qty`` units."""
    if qty <= 0:
        raise ValueError("qty must be positive")
    return replace(
        r,
        max_loss=round(r.max_loss * qty, 2),
        max_profit=None if r.max_profit is None else round(r.max_profit * qty, 2),
        bp_required=round(r.bp_required * qty, 2),
        maint_margin=round(r.maint_margin * qty, 2),
        assignment_notional=round(r.assignment_notional * qty, 2),
    )
