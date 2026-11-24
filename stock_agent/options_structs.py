"""Shared options-desk value types (slice A contract, INTERFACES.md §3 and §5).

Pure data, no I/O. ``LegSpec`` lives here so every slice imports one shape;
``options_policy.LegSpec`` is the same class.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Literal


class QuoteGrade(StrEnum):
    """How executable a quote is (plan R2). Ordered from best to worst."""

    REALTIME = "realtime"  # Alpaca OPRA, or ORATS Live with OPRA signed
    DELAYED = "delayed"  # ORATS delayed
    INDICATIVE = "indicative"  # Alpaca free feed
    UNAVAILABLE = "unavailable"  # never opens

    @property
    def rank(self) -> int:
        return _GRADE_ORDER.index(self)


_GRADE_ORDER = (QuoteGrade.REALTIME, QuoteGrade.DELAYED, QuoteGrade.INDICATIVE, QuoteGrade.UNAVAILABLE)


def weakest(grades: Iterable[QuoteGrade | str]) -> QuoteGrade:
    """The structure grade is its weakest leg's. No legs -> unavailable."""
    worst: QuoteGrade | None = None
    for g in grades:
        try:
            g = QuoteGrade(g)
        except ValueError:
            return QuoteGrade.UNAVAILABLE
        if worst is None or g.rank > worst.rank:
            worst = g
    return QuoteGrade.UNAVAILABLE if worst is None else worst


@dataclass(frozen=True)
class LegSpec:
    symbol: str  # OCC
    side: str  # buy | sell (opening side)
    type: str  # call | put
    strike: float
    expiry: date
    ratio: int = 1

    @property
    def sign(self) -> int:
        return 1 if self.side == "buy" else -1

    @property
    def open_intent(self) -> str:
        return "buy_to_open" if self.side == "buy" else "sell_to_open"

    @property
    def close_intent(self) -> str:
        return "sell_to_close" if self.side == "buy" else "buy_to_close"


@dataclass(frozen=True)
class EquityLink:
    """Ties a structure to an equity lot. ``protects`` is attribution, not a pledge."""

    position_id: str
    role: Literal["protects", "covers", "secures_cash"]
    shares: int


def to_exec_legs(legs: Sequence[LegSpec], *, closing: bool = False) -> list:
    """INTERFACES §13: A's legs as C's ``ExecLeg`` (opening, or reversed for a close)."""
    from stock_agent.options_exec import ExecLeg

    out = []
    for lg in legs:
        if closing:
            side = "sell" if lg.side == "buy" else "buy"
            out.append(ExecLeg(lg.symbol, side, lg.close_intent, lg.ratio))
        else:
            out.append(ExecLeg(lg.symbol, lg.side, lg.open_intent, lg.ratio))
    return out
