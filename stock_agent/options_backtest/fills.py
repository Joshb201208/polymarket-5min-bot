"""Backtest fill model.

Base case: each leg pays a fixed fraction k of its bid/ask spread away from the
favourable side, with k by leg count as in ORATS's Intraday Backtester
(https://orats.com/docs/intraday-backtester-api.md): 1 leg 0.75, 2 legs 0.66,
3 legs 0.56, 4 legs 0.53. Sensitivities: k = 0.625 (the live limit: mid + 0.25 x
(natural - mid)) and k = 1.0 (natural).

Entry admission (playbook_rules.md v1 quote admission): positive two-sided quote,
not crossed, spread <= 15% of mid, open interest >= 100 where provided (required
on short legs). Exits are never vetoed by the spread gate; a leg with no quote
delays the exit to the next snapshot and is counted.

Fees: stock_agent.options_fees (dated Alpaca schedule) on every leg and side,
floored at the scoring model's $0.65 per contract when `fee_floor` is set.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from stock_agent.options_backtest.normalize import OptionQuote
from stock_agent.options_fees import option_fees

SPREAD_FRACTION = {1: 0.75, 2: 0.66, 3: 0.56, 4: 0.53}
LIVE_LIMIT_FRACTION = 0.625
NATURAL_FRACTION = 1.0
MAX_SPREAD_PCT = 0.15
MIN_OI = 100


@dataclass(frozen=True)
class FillModel:
    name: str = "orats_fraction"
    fixed_k: float | None = None  # None = ORATS leg-count table
    fee_floor: float = 0.0  # per contract per leg per side; 0.65 to mirror pnl_live_equiv

    def k(self, n_legs: int) -> float:
        return self.fixed_k if self.fixed_k is not None else SPREAD_FRACTION[min(max(n_legs, 1), 4)]


BASE = FillModel()
LIVE_LIMIT = FillModel("live_limit", LIVE_LIMIT_FRACTION)
NATURAL = FillModel("natural", NATURAL_FRACTION)


@dataclass(frozen=True)
class Leg:
    right: str
    strike: float
    side: str  # opening side: "buy" | "sell"
    ratio: int = 1


def admit_entry(q: OptionQuote | None, side: str) -> str | None:
    if q is None:
        return "missing"
    if q.bid <= 0 or q.ask <= 0:
        return "one_sided"
    if q.bid > q.ask:
        return "crossed"
    if (q.ask - q.bid) / q.mid > MAX_SPREAD_PCT:
        return "wide_leg"
    if q.oi is not None and q.oi < MIN_OI:
        return "low_oi"
    if side == "sell" and q.oi is None:
        return "no_oi_short"
    return None


def admit_exit(q: OptionQuote | None) -> str | None:
    if q is None:
        return "missing"
    if q.ask <= 0 and q.bid <= 0:
        return None  # worthless both sides: trades at 0
    if q.bid > q.ask or q.ask <= 0:
        return "crossed"
    return None


def leg_price(q: OptionQuote, side: str, k: float) -> float:
    spread = max(q.ask - q.bid, 0.0)
    return q.bid + k * spread if side == "buy" else max(q.ask - k * spread, 0.0)


def execute(quotes: Sequence[OptionQuote], sides: Sequence[str], ratios: Sequence[int], units: int,
            model: FillModel) -> tuple[float, float]:
    """(signed net per share, +debit/-credit; fees in dollars) for one execution."""
    k = model.k(len(quotes))
    net = 0.0
    fees = 0.0
    for q, side, r in zip(quotes, sides, ratios):
        px = leg_price(q, side, k)
        net += (px if side == "buy" else -px) * r
        contracts = r * units
        fees += max(option_fees(contracts, side, px, q.trade_date), model.fee_floor * contracts)
    return net, fees
