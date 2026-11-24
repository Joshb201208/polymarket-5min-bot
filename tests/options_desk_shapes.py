"""Shared synthetic shapes for the options desk scenario gates (S1-S12).

Two tables, both hand-written round numbers (no vendor data):
- GATE_SHAPES: one structure per wave 1 family on a fixed 5-strike chain
  (CALLS/PUTS bid/ask), with its natural net and hand-computed max loss. Used by
  the broker-side gates (tests/test_options_desk_gates.py).
- DESK_CASES: how to ask the desk engine for each family (underlying, view,
  role, proof kind, extra hooks), as plain strings so this module imports on any
  branch. Engine-side gates map them onto slice A's enums.
`seed_bs_chain` lists a Black-Scholes chain (zero rate, round vol, optional skew)
with greeks and open interest on a FakeAlpaca, for selection by the engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from tests.fakes import occ_symbol
from tests.options_backtest_synth import bs

EXP = date(2026, 12, 18)
STRIKES = (90, 95, 100, 105, 110)
CALLS = {90: (10.9, 11.1), 95: (6.9, 7.1), 100: (3.9, 4.1), 105: (1.9, 2.1), 110: (0.9, 1.1)}
PUTS = {90: (0.9, 1.1), 95: (1.9, 2.1), 100: (3.9, 4.1), 105: (6.9, 7.1), 110: (10.9, 11.1)}


@dataclass(frozen=True)
class Shape:
    family: str
    underlying: str
    legs: tuple[tuple[str, int, str], ...]  # (right, strike, opening side)
    natural: float  # signed net per share at the natural, +debit / -credit
    max_loss: float  # dollars per unit, hand-computed
    shares: int = 0  # stock held alongside (protective put)

    @property
    def multi(self) -> bool:
        return len(self.legs) > 1

    @property
    def has_short(self) -> bool:
        return any(s == "sell" for _r, _k, s in self.legs)


GATE_SHAPES = [
    Shape("long_call", "AAA", (("call", 100, "buy"),), 4.10, 410.0),
    Shape("long_put", "AAA", (("put", 100, "buy"),), 4.10, 410.0),
    Shape("call_debit_spread", "AAA", (("call", 100, "buy"), ("call", 105, "sell")), 2.20, 220.0),
    Shape("put_debit_spread", "AAA", (("put", 100, "buy"), ("put", 95, "sell")), 2.20, 220.0),
    Shape("put_credit_spread", "AAA", (("put", 95, "sell"), ("put", 90, "buy")), -0.80, 420.0),
    Shape("call_credit_spread", "AAA", (("call", 105, "sell"), ("call", 110, "buy")), -0.80, 420.0),
    Shape("iron_condor", "AAA", (("put", 90, "buy"), ("put", 95, "sell"), ("call", 105, "sell"),
                                 ("call", 110, "buy")), -1.60, 340.0),
    Shape("long_straddle", "AAA", (("call", 100, "buy"), ("put", 100, "buy")), 8.20, 820.0),
    Shape("long_strangle", "AAA", (("call", 105, "buy"), ("put", 95, "buy")), 4.20, 420.0),
    Shape("protective_put", "AAA", (("put", 95, "buy"),), 2.10, 210.0, shares=100),
    Shape("index_put_hedge", "SPY", (("put", 100, "buy"), ("put", 90, "sell")), 3.20, 320.0),
]


@dataclass(frozen=True)
class DeskCase:
    family: str
    underlying: str
    view: str  # options_families.View value
    role: str  # options_families.Role value
    proof: str  # options_ideas.ProofKind value
    vol: float = 0.30  # flat BS vol for seed_bs_chain
    skew: float = 0.0  # vol * (1 + skew * (spot - K) / spot)
    fcst: float | None = None  # forecast ATM IV for the cheap-vol track
    shares: int = 0  # stock to hold first (protective_put)
    hooks: dict = field(default_factory=dict)  # e.g. {"condor_universe": ("AAA",)}


# Chain parameters are the mildest round numbers under which slice A's selector
# picks the family with half_spread=0.01. call_credit_spread needs skew 2.0:
# with flat or mild skew the best call vertical inside the delta bands pays
# about 0.18-0.21 x width, under the 0.22 floor (see test_call_floor_feasibility).
DESK_CASES = [
    DeskCase("put_credit_spread", "AAA", "bullish", "income", "vol_rich", vol=0.30, skew=0.5),
    DeskCase("call_credit_spread", "AAA", "bearish", "income", "vol_rich", vol=0.45, skew=2.0),
    DeskCase("iron_condor", "AAA", "range", "income", "vol_rich", vol=0.45,
             hooks={"condor_universe": ("AAA",)}),
    DeskCase("long_straddle", "AAA", "long_vol", "volatility", "vol_cheap", fcst=0.45),
    DeskCase("long_strangle", "AAA", "long_vol", "volatility", "vol_cheap", fcst=0.45),
    DeskCase("protective_put", "AAA", "protect", "hedge", "protect_lot", vol=0.15, shares=100),
    DeskCase("index_put_hedge", "SPY", "protect", "hedge", "hedge_beta", vol=0.18, skew=0.5),
]
SPOT = {"AAA": 100.0, "SPY": 500.0}


def seed_bs_chain(alpaca, underlying: str, spot: float, *, today: date, vol: float = 0.30, skew: float = 0.0,
                  max_dte: int = 70, rel_spread: float = 0.02, oi: int = 1000, step: float = 1.0,
                  min_price: float = 0.05, half_spread: float | None = None) -> list[str]:
    """Friday expiries from `today` to `max_dte`, strikes +/-20% every `step`.
    Bid/ask is mid -/+ `half_spread` dollars when given, else mid * rel_spread / 2.
    Returns the listed symbols."""
    out: list[str] = []
    e = today + timedelta(days=(4 - today.weekday()) % 7 or 7)
    while (e - today).days <= max_dte:
        t = (e - today).days / 365.0
        k = round(spot * 0.8 / step) * step
        while k <= spot * 1.2 + 1e-9:
            for right in ("call", "put"):
                kv = max(vol * (1.0 + skew * (spot - k) / spot), 0.05)
                px, delta = bs(right, spot, k, t, kv)
                if px < min_price:
                    continue
                s = occ_symbol(underlying, e, right, k)
                alpaca.add_option_contract(underlying, e, right, k, open_interest=oi)
                h = half_spread if half_spread is not None else max(round(px * rel_spread / 2, 2), 0.01)
                alpaca.set_option_quote(s, round(px - h, 2), round(px + h, 2))
                alpaca.set_option_greeks(s, delta, kv)
                out.append(s)
            k += step
        e += timedelta(days=7)
    return out
