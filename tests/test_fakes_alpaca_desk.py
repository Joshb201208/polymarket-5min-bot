"""Options-desk behaviour of the simulated Alpaca (no bot code): 4-leg mleg,
credit sign, covered-in-order and equity-leg rejections, universal-spread buying
power, whole-unit partial fills, the 15:30 expiry-day cutoff, expiry and
assignment activities posted next day, and the INTERFACES.md §12 hooks.
Synthetic round numbers only."""

from datetime import date

import httpx
import pytest

from tests.fakes import FakeAlpaca, FakeInternet, SimClock, occ_symbol

BASE = "https://paper-api.alpaca.markets"
EXP = date(2026, 12, 18)
EXP2 = date(2027, 1, 15)


def C(k, exp=EXP):
    return occ_symbol("AAA", exp, "call", k)


def P(k, exp=EXP):
    return occ_symbol("AAA", exp, "put", k)


@pytest.fixture
def env():
    clock = SimClock.at_et(2026, 11, 23, 10, 0)
    alpaca = FakeAlpaca(clock, cash=100_000)
    c = httpx.Client(transport=FakeInternet([alpaca]).transport)
    alpaca.set_price("AAA", 100.0, spread=0.02)
    for exp in (EXP, EXP2):
        alpaca.add_option_chain("AAA", exp, [90, 95, 100, 105, 110])
        for k in (90, 95, 100, 105, 110):
            alpaca.add_option_contract("AAA", exp, "put", k)
    calls = {90: (10.9, 11.1), 95: (6.9, 7.1), 100: (3.9, 4.1), 105: (1.9, 2.1), 110: (0.9, 1.1)}
    puts = {90: (0.9, 1.1), 95: (1.9, 2.1), 100: (3.9, 4.1), 105: (6.9, 7.1), 110: (10.9, 11.1)}
    for exp in (EXP, EXP2):
        for k, (b, a) in calls.items():
            alpaca.set_option_quote(C(k, exp), b, a)
        for k, (b, a) in puts.items():
            alpaca.set_option_quote(P(k, exp), b, a)
    return clock, alpaca, c


def leg(symbol, side, intent=None, ratio=1):
    d = {"symbol": symbol, "side": side, "ratio_qty": str(ratio)}
    d["position_intent"] = intent or ("buy_to_open" if side == "buy" else "sell_to_open")
    return d


def mleg(c, legs, limit, qty=1, typ="limit", **kw):
    body = {"order_class": "mleg", "qty": str(qty), "type": typ, "time_in_force": "day", "legs": legs, **kw}
    if limit is not None:
        body["limit_price"] = str(limit)
    return c.post(f"{BASE}/v2/orders", json=body)


def put_credit_spread(short=95, long=90):
    return [leg(P(short), "sell"), leg(P(long), "buy")]


def iron_condor():
    return [leg(P(90), "buy"), leg(P(95), "sell"), leg(C(105), "sell"), leg(C(110), "buy")]


# ------------------------------------------------------------ credit sign / 4 legs
def test_credit_spread_fills_at_negative_limit_and_reports_negative_net(env):
    _, alpaca, c = env
    # natural net = +1.1 (buy 90P ask) - 1.9 (sell 95P bid) = -0.80 per share (a credit)
    r = mleg(c, put_credit_spread(), -0.80)
    o = r.json()
    assert r.status_code == 200 and o["status"] == "filled", o
    assert float(o["filled_avg_price"]) == pytest.approx(-0.80)
    assert alpaca.position(P(95)).qty == -1 and alpaca.position(P(90)).qty == 1
    assert alpaca.cash == pytest.approx(100_000 + 80.0)


def test_credit_limit_asking_more_than_natural_rests(env):
    _, alpaca, c = env
    o = mleg(c, put_credit_spread(), -1.00).json()
    assert o["status"] == "new" and alpaca.position(P(95)) is None


def test_four_leg_iron_condor_fills_all_legs_together(env):
    _, alpaca, c = env
    # natural: +1.1 - 1.9 - 1.9 + 1.1 = -1.60
    o = mleg(c, iron_condor(), -1.60, qty=2).json()
    assert o["status"] == "filled" and len(o["legs"]) == 4
    assert float(o["filled_avg_price"]) == pytest.approx(-1.60)
    assert {s: alpaca.position(s).qty for s in (P(90), P(95), C(105), C(110))} == {
        P(90): 2, P(95): -2, C(105): -2, C(110): 2}


def test_five_legs_rejected(env):
    _, _, c = env
    r = mleg(c, iron_condor() + [leg(C(100), "buy")], -1.0)
    assert r.status_code == 422 and "2 to 4 legs" in r.json()["message"]


# ------------------------------------------------------------ rejections
def test_uncovered_short_leg_rejected_even_with_shares_held(env):
    _, alpaca, c = env
    alpaca.seed_position("AAA", 100, 100.0)  # stock outside the order does not count (collar/covered call)
    r = mleg(c, [leg(C(105), "sell"), leg(P(95), "buy")], -0.10)
    assert r.status_code == 403 and "covered within the same mleg order" in r.json()["message"]


def test_short_call_covered_only_by_a_put_is_rejected(env):
    _, _, c = env
    r = mleg(c, [leg(C(105), "sell"), leg(P(90), "buy")], -0.80)
    assert r.status_code == 403


def test_short_covered_by_earlier_expiry_long_is_rejected(env):
    _, _, c = env
    r = mleg(c, [leg(C(105, EXP2), "sell"), leg(C(110, EXP), "buy")], -1.0)
    assert r.status_code == 403


def test_ratio_short_two_against_one_long_is_rejected(env):
    _, _, c = env
    r = mleg(c, [leg(C(105), "sell", ratio=2), leg(C(100), "buy", ratio=1)], 0.10)
    assert r.status_code == 403


def test_calendar_passes_cover_check_but_bp_rule_treats_it_as_unbounded(env):
    # Wave 3 waits for a paper probe (plan R1). Until then the fake follows
    # INTERFACES §4: a later-dated long is worth 0 at the first expiry, so the
    # near short is uncovered for margin -> infinite charge -> refused.
    _, alpaca, c = env
    legs = [leg(C(100, EXP), "sell"), leg(C(100, EXP2), "buy")]
    assert alpaca._mleg_shorts_covered(legs)
    r = mleg(c, legs, 0.50)
    assert r.status_code == 403 and "buying power" in r.json()["message"]


def test_covered_check_can_be_switched_off(env):
    _, alpaca, c = env
    alpaca.behaviour.mleg_require_covered_shorts = False
    alpaca.seed_position("AAA", 100, 100.0)
    r = mleg(c, [leg(C(105), "sell"), leg(P(95), "buy")], 0.0)
    assert r.status_code != 403 or "covered" not in r.json()["message"]


def test_equity_leg_rejected(env):
    _, _, c = env
    r = mleg(c, [{"symbol": "AAA", "side": "buy", "ratio_qty": "100", "position_intent": "buy_to_open"},
                 leg(C(105), "sell")], 98.0)
    assert r.status_code == 422 and "equity leg are not supported" in r.json()["message"]


@pytest.mark.parametrize("typ", ["stop", "stop_limit"])
def test_mleg_stop_types_rejected(env, typ):
    _, _, c = env
    r = mleg(c, put_credit_spread(), -0.80, typ=typ, stop_price="1.0")
    assert r.status_code == 422 and "multi-leg" in r.json()["message"]


def test_reject_next_mleg_hook_then_recovers(env):
    _, _, c = env
    env[1].reject_next_mleg("rolling contracts ambiguity", 422)
    r = mleg(c, put_credit_spread(), -0.80)
    assert r.status_code == 422 and r.json()["message"] == "rolling contracts ambiguity"
    assert mleg(c, put_credit_spread(), -0.80, client_order_id="again").status_code == 200


def test_set_options_level_two_blocks_spreads(env):
    _, alpaca, c = env
    alpaca.set_options_level(2)
    assert mleg(c, put_credit_spread(), -0.80).status_code == 403
    assert c.get(f"{BASE}/v2/account").json()["options_trading_level"] == 2


# ------------------------------------------------------------ universal spread buying power
def test_bp_charge_credit_spread_is_width_minus_credit(env):
    alpaca = env[1]
    body = {"legs": put_credit_spread(), "limit_price": "-0.80"}
    assert alpaca.options_bp_charge(body) == pytest.approx(500 - 80)


def test_bp_charge_iron_condor_is_one_side_width_minus_credit(env):
    alpaca = env[1]
    assert alpaca.options_bp_charge({"legs": iron_condor(), "limit_price": "-1.60"}) == pytest.approx(500 - 160)


def test_bp_charge_debit_spread_and_straddle_is_the_debit(env):
    alpaca = env[1]
    assert alpaca.options_bp_charge({"legs": [leg(C(100), "buy"), leg(C(105), "sell")],
                                     "limit_price": "2.0"}) == pytest.approx(200)
    assert alpaca.options_bp_charge({"legs": [leg(C(100), "buy"), leg(P(100), "buy")],
                                     "limit_price": "8.2"}) == pytest.approx(820)


def test_bp_charge_naked_and_later_short_are_unbounded(env):
    alpaca = env[1]
    assert alpaca.options_bp_charge({"legs": [leg(C(105), "sell"), leg(P(90), "buy")],
                                     "limit_price": "-0.8"}) == float("inf")
    assert alpaca.options_bp_charge({"legs": [leg(C(105, EXP2), "sell"), leg(C(110, EXP), "buy")],
                                     "limit_price": "-1"}) == float("inf")


def test_credit_spread_blocked_when_options_bp_below_charge(env):
    _, alpaca, c = env
    alpaca._options_buying_power = lambda: 400.0  # below 500 - 80
    r = mleg(c, put_credit_spread(), -0.80)
    assert r.status_code == 403 and "required: 420" in r.json()["message"]


def test_resting_credit_order_reserves_its_charge(env):
    _, alpaca, c = env
    before = alpaca._options_buying_power()
    o = mleg(c, put_credit_spread(), -1.00, qty=3).json()
    assert o["status"] == "new"
    assert alpaca._options_buying_power() == pytest.approx(before - 3 * 400)


def test_debit_only_rule_keeps_pre_desk_behaviour(env):
    _, alpaca, c = env
    alpaca.behaviour.mleg_bp_rule = "debit_only"
    alpaca._options_buying_power = lambda: 10.0
    assert mleg(c, put_credit_spread(), -0.80).status_code == 200


# ------------------------------------------------------------ whole-unit partials
def test_scripted_unit_partials_fill_all_legs_together(env):
    clock, alpaca, c = env
    alpaca.script_mleg_partial_units([2, 1])
    o = mleg(c, put_credit_spread(), -0.80, qty=5).json()
    assert o["status"] == "partially_filled" and o["filled_qty"] == "2"
    assert alpaca.position(P(95)).qty == -2 and alpaca.position(P(90)).qty == 2
    clock.advance(minutes=1)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["filled_qty"] == "3" and j["status"] == "partially_filled"
    clock.advance(minutes=1)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["filled_qty"] == "5" and j["status"] == "filled"
    assert alpaca.position(P(95)).qty == -5 and alpaca.position(P(90)).qty == 5


def test_partial_mleg_cancel_leaves_matched_legs(env):
    _, alpaca, c = env
    alpaca.script_mleg_partial_units([3])
    o = mleg(c, put_credit_spread(), -0.80, qty=5).json()
    assert c.delete(f"{BASE}/v2/orders/{o['id']}").status_code == 204
    alpaca.clock.advance(minutes=5)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["status"] == "canceled" and j["filled_qty"] == "3"
    assert alpaca.position(P(95)).qty == -3 and alpaca.position(P(90)).qty == 3


def test_mleg_fill_hook_fills_at_given_net(env):
    _, alpaca, c = env
    o = mleg(c, put_credit_spread(), -1.00, qty=4).json()
    assert o["status"] == "new"
    alpaca.mleg_fill(o["id"], -1.00, qty=1)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["filled_qty"] == "1" and float(j["filled_avg_price"]) == pytest.approx(-1.00)
    alpaca.mleg_fill(o["id"], -1.00)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["status"] == "filled" and j["filled_qty"] == "4"
    assert alpaca.cash == pytest.approx(100_000 + 400.0)


# ------------------------------------------------------------ expiry-day cutoff
def test_no_opening_orders_in_expiring_contracts_after_1530(env):
    clock, alpaca, c = env
    clock.set_et(2026, 12, 18, 15, 31)
    for k, (b, a) in {95: (0.4, 0.5), 90: (0.0, 0.05)}.items():
        alpaca.set_option_quote(P(k), b, a)
    r = mleg(c, put_credit_spread(), -0.35)
    assert r.status_code == 422 and "3:30" in r.json()["message"]
    r = c.post(f"{BASE}/v2/orders", json={"symbol": P(95), "side": "buy", "type": "limit", "limit_price": "0.5",
                                          "time_in_force": "day", "qty": "1"})
    assert r.status_code == 422 and "3:30" in r.json()["message"]
    # later expiries still open
    assert mleg(c, put_credit_spread_exp2(), -0.80).status_code == 200


def put_credit_spread_exp2():
    return [leg(P(95, EXP2), "sell"), leg(P(90, EXP2), "buy")]


def test_closing_orders_allowed_after_1530_on_expiry_day(env):
    clock, alpaca, c = env
    mleg(c, put_credit_spread(), -0.80)
    clock.set_et(2026, 12, 18, 15, 45)
    r = mleg(c, [leg(P(95), "buy", "buy_to_close"), leg(P(90), "sell", "sell_to_close")], 1.20)
    assert r.status_code == 200 and r.json()["status"] == "filled"


# ------------------------------------------------------------ expiry, assignment, activities
def _acts(c, types):
    return c.get(f"{BASE}/v2/account/activities", params={"activity_types": types}).json()


def test_expire_options_one_leg_itm(env):
    clock, alpaca, c = env
    mleg(c, put_credit_spread(), -0.80)
    clock.set_et(2026, 12, 18, 15, 0)
    alpaca.behaviour.auto_expire_options = False
    out = alpaca.expire_options(EXP, {"AAA": 93.0})
    assert alpaca.position("AAA").qty == 100  # short 95P assigned: shares received at 95
    assert sorted(a["activity_type"] for a in out) == ["OPASN", "OPEXP", "OPTRD"]  # 90P expires worthless


def test_next_day_posting_hides_activities_until_0700(env):
    clock, alpaca, c = env
    alpaca.behaviour.option_activity_timing = "next_day"
    mleg(c, put_credit_spread(), -0.80)
    clock.set_et(2026, 12, 18, 16, 5)  # past the expiry close: auto-expiry ran
    assert alpaca.position(P(95)) is None
    assert _acts(c, "OPASN,OPEXP,OPTRD") == []
    clock.set_et(2026, 12, 21, 6, 59)
    assert _acts(c, "OPASN,OPEXP,OPTRD") == []
    clock.set_et(2026, 12, 21, 7, 0)
    assert {a["activity_type"] for a in _acts(c, "OPASN,OPEXP,OPTRD")} == {"OPEXP"}


def test_next_day_posting_early_assignment(env):
    clock, alpaca, c = env
    alpaca.behaviour.option_activity_timing = "next_day"
    mleg(c, [leg(C(100), "sell"), leg(C(110), "buy")], -2.80)
    alpaca.set_price("AAA", 108.0)
    alpaca.set_option_quote(C(100), 8.0, 8.1)
    out = alpaca.assign_short_calls_before_exdiv("AAA", 0.50)
    assert {a["activity_type"] for a in out} == {"OPASN", "OPTRD"}
    assert alpaca.position("AAA").qty == -100  # short stock until the bot repairs it
    assert _acts(c, "OPASN") == []
    clock.set_et(2026, 11, 24, 7, 0)
    assert len(_acts(c, "OPASN")) == 1 and len(_acts(c, "OPTRD")) == 1


def test_exdiv_assignment_skips_calls_with_extrinsic_above_dividend(env):
    _, alpaca, c = env
    mleg(c, [leg(C(105), "sell"), leg(C(110), "buy")], -0.80)
    alpaca.set_price("AAA", 106.0)
    alpaca.set_option_quote(C(105), 2.0, 2.2)  # extrinsic 1.10 > dividend 0.50
    assert alpaca.assign_short_calls_before_exdiv("AAA", 0.50) == []
    assert alpaca.position(C(105)).qty == -1


def test_set_quote_grade_is_tag_only(env):
    alpaca = env[1]
    alpaca.set_quote_grade(P(95), "indicative")
    assert alpaca.quote_grades[P(95)] == "indicative"


def test_existing_debit_spread_path_unchanged(env):
    _, alpaca, c = env
    o = mleg(c, [leg(C(100), "buy"), leg(C(105), "sell")], 2.20, qty=2).json()
    assert o["status"] == "filled" and float(o["filled_avg_price"]) == pytest.approx(2.20)
    assert alpaca.cash == pytest.approx(100_000 - 440.0)



# ------------------------------------------------------------ R6 evidence: activities are the executions
def _fills(c, order_id):
    acts = c.get(f"{BASE}/v2/account/activities/FILL").json()
    return [a for a in acts if a["order_id"] == order_id]


def test_single_leg_slices_post_one_fill_activity_each_at_their_own_price_and_time(env):
    """Same order, 1 x $4 then 1 x $6: the endpoint reports what executed, slice by slice."""
    clock, alpaca, c = env
    sym = C(100)
    alpaca.set_option_quote(sym, 3.90, 4.00)
    alpaca.script_partial_fills(sym, [1, 1])
    body = {"symbol": sym, "qty": "2", "side": "buy", "type": "limit", "limit_price": "6.00",
            "time_in_force": "day", "position_intent": "buy_to_open", "client_order_id": "r6-slices"}
    o = c.post(f"{BASE}/v2/orders", json=body).json()
    alpaca.set_option_quote(sym, 5.90, 6.00)
    clock.advance(minutes=1)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["status"] == "filled" and float(j["filled_avg_price"]) == pytest.approx(5.00)
    fills = sorted(_fills(c, o["id"]), key=lambda a: a["transaction_time"])
    assert [(float(a["qty"]), float(a["price"]), float(a["cum_qty"])) for a in fills] == [(1, 4.0, 1), (1, 6.0, 2)]
    assert fills[0]["transaction_time"] < fills[1]["transaction_time"]
    assert [a["type"] for a in fills] == ["partial_fill", "fill"]


def test_canceled_partial_keeps_filled_qty_in_order_and_activities(env):
    clock, alpaca, c = env
    sym = C(100)
    alpaca.script_partial_fills(sym, [1, 1, 1])
    body = {"symbol": sym, "qty": "3", "side": "buy", "type": "limit", "limit_price": "4.10",
            "time_in_force": "day", "position_intent": "buy_to_open", "client_order_id": "r6-cancel"}
    o = c.post(f"{BASE}/v2/orders", json=body).json()
    assert c.delete(f"{BASE}/v2/orders/{o['id']}").status_code == 204
    clock.advance(minutes=5)
    j = c.get(f"{BASE}/v2/orders/{o['id']}").json()
    assert j["status"] == "canceled" and j["filled_qty"] == "1"
    fills = _fills(c, o["id"])
    assert len(fills) == 1 and float(fills[0]["qty"]) == 1 and float(fills[0]["leaves_qty"]) == 2
    assert alpaca.position(sym).qty == 1


def test_mleg_unit_slices_post_per_leg_fill_activities_per_unit(env):
    clock, alpaca, c = env
    alpaca.script_mleg_partial_units([1, 1])
    o = mleg(c, put_credit_spread(), -0.80, qty=2).json()
    clock.advance(minutes=1)
    legs = c.get(f"{BASE}/v2/orders/{o['id']}", params={"nested": "true"}).json()["legs"]
    per_leg = {lg["symbol"]: _fills(c, lg["id"]) for lg in legs}
    assert set(per_leg) == {P(95), P(90)}
    for sym, fills in per_leg.items():
        assert [float(a["qty"]) for a in fills] == [1, 1], sym
        assert len({a["transaction_time"] for a in fills}) == 2, sym
