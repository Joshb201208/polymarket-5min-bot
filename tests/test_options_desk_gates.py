"""Scenario gates (broker side) for every wave 1 family on the simulated Alpaca.

These pin what the broker does with each family's order shape, so the desk code
(slices A/C) can be gated against the same fixtures when it lands:
  S1  open at the natural limit: sign, legs, intents, buying-power charge equal to
      the hand-computed max loss (and to the backtest payoff_bounds, independently);
  S4  whole-unit partial fills keep every leg in ratio;
  S5  one closing order with *_to_close intents flattens the structure; cash is
      exactly -(open net + close net) x 100 x units;
  S6  early assignment of each short leg posts OPASN/OPTRD next day at 07:00 and
      leaves the long legs untouched;
  S7  expiry: cash + delivered stock at the close equals the payoff at expiry;
      OTM legs post OPEXP;
  S10 opens in an expiring contract after 15:30 ET are refused, closes are not;
  S11 refusals: level 2 refuses every multi-leg family, a short leg without its
      cover is refused, and a refused order changes no position.
Engine-level gates (S2 budget, S3 quote gates, S8 restart, S9 mode switch,
S12 reconcile-before-trade, and the bot side of S4/S6/S11) need slice A/C code
and are not here yet.
Synthetic round numbers only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import httpx
import pytest

from stock_agent.options_backtest.engine import payoff_bounds
from stock_agent.options_backtest.fills import Leg
from tests.fakes import FakeAlpaca, FakeInternet, SimClock, occ_symbol

BASE = "https://paper-api.alpaca.markets"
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
IDS = [s.family for s in GATE_SHAPES]
MULTI = [s for s in GATE_SHAPES if s.multi]
SHORTS = [s for s in GATE_SHAPES if s.has_short]


def sym(s: Shape, right: str, k: int) -> str:
    return occ_symbol(s.underlying, EXP, right, k)


@pytest.fixture
def env():
    clock = SimClock.at_et(2026, 11, 23, 10, 0)
    alpaca = FakeAlpaca(clock, cash=100_000)
    c = httpx.Client(transport=FakeInternet([alpaca]).transport)
    for und in ("AAA", "SPY"):
        alpaca.set_price(und, 100.0, spread=0.02)
        alpaca.add_option_chain(und, EXP, list(STRIKES))
        for k in STRIKES:
            alpaca.add_option_contract(und, EXP, "put", k)
            alpaca.set_option_quote(occ_symbol(und, EXP, "call", k), *CALLS[k])
            alpaca.set_option_quote(occ_symbol(und, EXP, "put", k), *PUTS[k])
    return clock, alpaca, c


def _open(c, alpaca, s: Shape, *, qty=1, limit=None, legs=None, coid=None):
    if s.shares:
        alpaca.seed_position(s.underlying, s.shares, 100.0, price=100.0)
    limit = s.natural if limit is None else limit
    legs = s.legs if legs is None else legs
    if len(legs) == 1:
        right, k, side = legs[0]
        body = {"symbol": sym(s, right, k), "side": side, "type": "limit", "limit_price": f"{limit:.2f}",
                "time_in_force": "day", "qty": str(qty)}
    else:
        body = {"order_class": "mleg", "qty": str(qty), "type": "limit", "time_in_force": "day",
                "limit_price": f"{limit:.2f}",
                "legs": [{"symbol": sym(s, r, k), "side": side, "ratio_qty": "1",
                          "position_intent": "buy_to_open" if side == "buy" else "sell_to_open"}
                         for r, k, side in legs]}
    if coid:
        body["client_order_id"] = coid
    return c.post(f"{BASE}/v2/orders", json=body)


def _close_natural(s: Shape) -> float:
    net = 0.0
    for r, k, side in s.legs:
        bid, ask = (CALLS if r == "call" else PUTS)[k]
        net += -bid if side == "buy" else ask  # sell longs at the bid, buy shorts back at the ask
    return round(net, 2)


def _close(c, s: Shape, qty=1):
    limit = _close_natural(s)
    if not s.multi:
        r, k, _ = s.legs[0]
        return c.post(f"{BASE}/v2/orders", json={"symbol": sym(s, r, k), "side": "sell", "type": "limit",
                                                  "limit_price": f"{-limit:.2f}", "time_in_force": "day",
                                                  "qty": str(qty)})
    return c.post(f"{BASE}/v2/orders", json={
        "order_class": "mleg", "qty": str(qty), "type": "limit", "time_in_force": "day",
        "limit_price": f"{limit:.2f}",
        "legs": [{"symbol": sym(s, r, k), "side": "sell" if side == "buy" else "buy", "ratio_qty": "1",
                  "position_intent": "sell_to_close" if side == "buy" else "buy_to_close"}
                 for r, k, side in s.legs]})


def _qty(alpaca, symbol) -> float:
    p = alpaca.position(symbol)
    return p.qty if p else 0.0


def _expected_qty(s: Shape, units: float) -> dict[str, float]:
    return {sym(s, r, k): units if side == "buy" else -units for r, k, side in s.legs}


def _acts(c, types):
    return c.get(f"{BASE}/v2/account/activities", params={"activity_types": types}).json()


def _intrinsic(right, k, px):
    return max(px - k, 0.0) if right == "call" else max(k - px, 0.0)


# ------------------------------------------------------------------ S1 open
@pytest.mark.parametrize("s", GATE_SHAPES, ids=IDS)
def test_s1_open_at_natural_fills_with_sign_legs_and_max_loss(env, s):
    _, alpaca, c = env
    cash0 = alpaca.cash
    r = _open(c, alpaca, s)
    o = r.json()
    assert r.status_code == 200 and o["status"] == "filled", o
    assert {k: _qty(alpaca, k) for k in _expected_qty(s, 1)} == _expected_qty(s, 1)
    assert alpaca.cash - cash0 == pytest.approx(-s.natural * 100)
    legs = tuple(Leg(r_, float(k), side) for r_, k, side in s.legs)
    assert payoff_bounds(legs, s.natural)[0] == pytest.approx(s.max_loss)
    if s.multi:
        assert float(o["filled_avg_price"]) == pytest.approx(s.natural)
        assert [lg["position_intent"] for lg in o["legs"]] == [
            "buy_to_open" if side == "buy" else "sell_to_open" for _r, _k, side in s.legs]
        body = {"legs": [{"symbol": sym(s, r_, k), "side": side, "ratio_qty": "1"} for r_, k, side in s.legs],
                "limit_price": str(s.natural)}
        assert alpaca.options_bp_charge(body) == pytest.approx(s.max_loss)


@pytest.mark.parametrize("s", MULTI, ids=[s.family for s in MULTI])
def test_s1_limit_better_than_natural_rests(env, s):
    _, alpaca, c = env
    o = _open(c, alpaca, s, limit=round(s.natural - 0.10, 2)).json()
    assert o["status"] == "new"
    assert all(_qty(alpaca, k) == 0 for k in _expected_qty(s, 1))


# ------------------------------------------------------------------ S4 partials
@pytest.mark.parametrize("s", MULTI, ids=[s.family for s in MULTI])
def test_s4_unit_partials_keep_legs_in_ratio(env, s):
    clock, alpaca, c = env
    alpaca.script_mleg_partial_units([1, 2])
    o = _open(c, alpaca, s, qty=4).json()
    assert o["filled_qty"] == "1"
    assert {k: _qty(alpaca, k) for k in _expected_qty(s, 1)} == _expected_qty(s, 1)
    clock.advance(minutes=1)
    c.get(f"{BASE}/v2/orders/{o['id']}")
    assert {k: _qty(alpaca, k) for k in _expected_qty(s, 3)} == _expected_qty(s, 3)
    assert c.delete(f"{BASE}/v2/orders/{o['id']}").status_code == 204
    clock.advance(minutes=5)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["status"] == "canceled" and j["filled_qty"] == "3"
    assert {k: _qty(alpaca, k) for k in _expected_qty(s, 3)} == _expected_qty(s, 3)


# ------------------------------------------------------------------ S5 close
@pytest.mark.parametrize("s", GATE_SHAPES, ids=IDS)
def test_s5_one_closing_order_flattens_and_cash_matches(env, s):
    _, alpaca, c = env
    cash0 = alpaca.cash
    assert _open(c, alpaca, s, qty=2).json()["status"] == "filled"
    r = _close(c, s, qty=2)
    assert r.status_code == 200 and r.json()["status"] == "filled", r.json()
    assert all(_qty(alpaca, k) == 0 for k in _expected_qty(s, 1))
    assert alpaca.cash - cash0 == pytest.approx(-(s.natural + _close_natural(s)) * 100 * 2)
    if s.shares:
        assert _qty(alpaca, s.underlying) == s.shares  # closing the hedge leaves the shares alone


# ------------------------------------------------------------------ S6 early assignment
@pytest.mark.parametrize("s", SHORTS, ids=[s.family for s in SHORTS])
def test_s6_early_assignment_posts_next_day_and_leaves_longs(env, s):
    clock, alpaca, c = env
    alpaca.behaviour.option_activity_timing = "next_day"
    _open(c, alpaca, s)
    for r_, k, side in s.legs:
        if side != "sell":
            continue
        shares0 = _qty(alpaca, s.underlying)
        out = alpaca.assign_early(sym(s, r_, k))
        assert {a["activity_type"] for a in out} == {"OPASN", "OPTRD"}
        assert _qty(alpaca, sym(s, r_, k)) == 0
        assert _qty(alpaca, s.underlying) - shares0 == (100 if r_ == "put" else -100)
    for r_, k, side in s.legs:
        if side == "buy":
            assert _qty(alpaca, sym(s, r_, k)) == 1
    assert _acts(c, "OPASN") == []  # not visible on the assignment day
    clock.set_et(2026, 11, 24, 7, 0)
    n_short = sum(side == "sell" for *_x, side in s.legs)
    assert len(_acts(c, "OPASN")) == n_short and len(_acts(c, "OPTRD")) == n_short


# ------------------------------------------------------------------ S7 expiry
@pytest.mark.parametrize("close_px", [80.0, 100.0, 103.0, 120.0])
@pytest.mark.parametrize("s", GATE_SHAPES, ids=IDS)
def test_s7_expiry_settles_to_payoff(env, s, close_px):
    clock, alpaca, c = env
    _open(c, alpaca, s)
    alpaca.behaviour.auto_expire_options = False
    clock.set_et(2026, 12, 18, 15, 0)
    shares0 = _qty(alpaca, s.underlying)
    cash0 = alpaca.cash
    out = alpaca.expire_options(EXP, {s.underlying: close_px})
    delivered = _qty(alpaca, s.underlying) - shares0
    value = alpaca.cash - cash0 + delivered * close_px
    expected = sum((1 if side == "buy" else -1) * _intrinsic(r_, k, close_px) * 100 for r_, k, side in s.legs)
    assert value == pytest.approx(expected)
    otm = sum(_intrinsic(r_, k, close_px) == 0 for r_, k, _side in s.legs)
    assert sum(a["activity_type"] == "OPEXP" for a in out) == otm
    assert all(_qty(alpaca, k) == 0 for k in _expected_qty(s, 1))


# ------------------------------------------------------------------ S10 expiry-day window
@pytest.mark.parametrize("s", GATE_SHAPES, ids=IDS)
def test_s10_no_opens_in_expiring_contracts_after_1530(env, s):
    clock, alpaca, c = env
    clock.set_et(2026, 12, 18, 15, 31)
    r = _open(c, alpaca, s)
    assert r.status_code == 422 and "3:30" in r.json()["message"]
    assert all(_qty(alpaca, k) == 0 for k in _expected_qty(s, 1))


@pytest.mark.parametrize("s", GATE_SHAPES, ids=IDS)
def test_s10_closes_allowed_after_1530_on_expiry_day(env, s):
    clock, alpaca, c = env
    _open(c, alpaca, s)
    clock.set_et(2026, 12, 18, 15, 45)
    r = _close(c, s)
    assert r.status_code == 200, r.json()


# ------------------------------------------------------------------ S11 refusals
@pytest.mark.parametrize("s", MULTI, ids=[s.family for s in MULTI])
def test_s11_level_two_refuses_multi_leg(env, s):
    _, alpaca, c = env
    alpaca.set_options_level(2)
    r = _open(c, alpaca, s)
    assert r.status_code == 403
    assert all(_qty(alpaca, k) == 0 for k in _expected_qty(s, 1))


@pytest.mark.parametrize("s", [x for x in SHORTS if x.multi], ids=[s.family for s in SHORTS if s.multi])
def test_s11_short_without_its_cover_is_refused(env, s):
    _, alpaca, c = env
    shorts = tuple(lg for lg in s.legs if lg[2] == "sell")
    other = next(lg for lg in s.legs if lg[2] == "buy")
    wrong_right = "put" if shorts[0][0] == "call" else "call"
    legs = shorts + ((wrong_right, other[1], "buy"),) if len(shorts) == 1 else shorts
    r = _open(c, alpaca, s, legs=legs, limit=-1.0)
    assert r.status_code in (403, 422), r.json()
    assert all(_qty(alpaca, sym(s, r_, k)) == 0 for r_, k, _side in legs)


@pytest.mark.parametrize("s", MULTI, ids=[s.family for s in MULTI])
def test_s11_injected_refusal_changes_nothing_then_recovers(env, s):
    _, alpaca, c = env
    cash0 = alpaca.cash
    alpaca.reject_next_mleg("insufficient options buying power", 403)
    r = _open(c, alpaca, s)
    assert r.status_code == 403 and alpaca.cash == cash0
    assert all(_qty(alpaca, k) == 0 for k in _expected_qty(s, 1))
    assert _open(c, alpaca, s, coid=f"retry-{s.family}").json()["status"] == "filled"
