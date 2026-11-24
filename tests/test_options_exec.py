"""Options desk slice C: signed mleg execution engine (synthetic shapes only)."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from stock_agent.broker import AlpacaClient, BrokerError, BrokerOrder, uncovered_option_open
from stock_agent.options_exec import (
    Delivery,
    ExecLeg,
    ExecSpecError,
    HeldLeg,
    OptErr,
    StepKind,
    check_rungs,
    classify_error,
    close_legs,
    detect_deliveries,
    imbalance_repairs,
    is_broker_liquidation,
    next_steps,
    open_legs,
    order_body,
    price_ladder,
    read_fill,
    run_ladder,
    structure_net,
)
from stock_agent.options_settings import OptionsSettings, load_options_settings
from tests.fakes import occ_symbol
from tests.options_support import EXP, seed_chain

P90 = occ_symbol("AAA", EXP, "put", 90)
P95 = occ_symbol("AAA", EXP, "put", 95)
C105 = occ_symbol("AAA", EXP, "call", 105)
C110 = occ_symbol("AAA", EXP, "call", 110)
C100 = occ_symbol("AAA", EXP, "call", 100)
P100 = occ_symbol("AAA", EXP, "put", 100)
NEAR = date(2026, 12, 18)
C100_NEAR = occ_symbol("AAA", NEAR, "call", 100)


def run(coro):
    return asyncio.run(coro)


def put_credit():
    return open_legs([(P95, "sell", 1), (P90, "buy", 1)])


def condor():
    return open_legs([(P90, "buy", 1), (P95, "sell", 1), (C105, "sell", 1), (C110, "buy", 1)])


# ------------------------------------------------------------------ bodies
def test_put_credit_spread_body_is_negative_mleg():
    b = order_body(put_credit(), 2, -1.25, "cid-1", expect="credit")
    assert b["order_class"] == "mleg" and b["type"] == "limit" and b["time_in_force"] == "day"
    assert b["limit_price"] == "-1.25" and b["qty"] == "2"
    assert b["legs"] == [
        {"symbol": P95, "side": "sell", "ratio_qty": "1", "position_intent": "sell_to_open"},
        {"symbol": P90, "side": "buy", "ratio_qty": "1", "position_intent": "buy_to_open"},
    ]


def test_iron_condor_four_legs_and_close_flips_everything():
    b = order_body(condor(), 1, -2.10, "cid", expect="credit")
    assert len(b["legs"]) == 4 and b["limit_price"] == "-2.10"
    c = order_body(close_legs(condor()), 1, 0.40, "cid-c", expect="debit")
    assert c["limit_price"] == "0.40"
    assert [lg["position_intent"] for lg in c["legs"]] == ["sell_to_close", "buy_to_close", "buy_to_close",
                                                           "sell_to_close"]
    assert [lg["side"] for lg in c["legs"]] == ["sell", "buy", "buy", "sell"]


def test_debit_families_positive():
    for legs in (open_legs([(C100, "buy", 1), (C105, "sell", 1)]),     # call debit spread
                 open_legs([(C100, "buy", 1), (P100, "buy", 1)]),      # straddle
                 open_legs([(C105, "buy", 1), (P95, "buy", 1)])):      # strangle
        assert order_body(legs, 1, 3.05, "c", expect="debit")["limit_price"] == "3.05"


def test_single_leg_long_and_close_bodies():
    b = order_body(open_legs([(C100, "buy", 1)]), 3, 2.5, "c", expect="debit")
    assert b == {"symbol": C100, "side": "buy", "qty": "3", "time_in_force": "day",
                 "position_intent": "buy_to_open", "client_order_id": "c", "type": "limit", "limit_price": "2.50"}
    s = order_body(close_legs(open_legs([(C100, "buy", 1)])), 3, -2.4, "c2", expect="credit")
    assert s["side"] == "sell" and s["limit_price"] == "2.40" and s["position_intent"] == "sell_to_close"
    m = order_body(close_legs(open_legs([(C100, "buy", 1)])), 3, None, "c3")
    assert m["type"] == "market" and "limit_price" not in m


def test_ratios_reduced_to_lowest_terms():
    legs = open_legs([(C100, "buy", 2), (C105, "sell", 2)])
    b = order_body(legs, 1, 1.0, "c")
    assert [lg["ratio_qty"] for lg in b["legs"]] == ["1", "1"]


@pytest.mark.parametrize("legs,qty,limit,expect,match", [
    (open_legs([(P95, "sell", 1)]), 1, -1.0, None, "wave 2"),                      # naked / CSP
    (open_legs([(C105, "sell", 1), (P90, "buy", 1)]), 1, -1.0, None, "not covered"),  # call short, put long
    (open_legs([(C100, "buy", 1), (C105, "sell", 2)]), 1, -1.0, None, "not covered"),  # ratio uncovered
    (put_credit(), 1, 1.0, "credit", "expected a credit"),
    (open_legs([(C100, "buy", 1), (C105, "sell", 1)]), 1, -1.0, "debit", "expected a debit"),
    (put_credit(), 1, None, None, "limit orders"),
    (condor() + open_legs([(C100, "buy", 1)]), 1, -1.0, None, "at most 4"),
    (put_credit(), 0, -1.0, None, "positive whole"),
    (put_credit(), 600, -1.0, None, "1000 contracts"),
    (open_legs([(C100, "buy", 1)]), 1, -1.0, None, "cannot have signed limit"),
])
def test_refused_bodies(legs, qty, limit, expect, match):
    with pytest.raises(ExecSpecError, match=match):
        order_body(legs, qty, limit, "c", expect=expect)


def test_execleg_validates():
    with pytest.raises(ExecSpecError):
        ExecLeg(C100, "buy", "sell_to_open")
    with pytest.raises(ExecSpecError):
        ExecLeg("AAA", "buy", "buy_to_open")
    with pytest.raises(ExecSpecError):
        ExecLeg(C100, "buy", "buy_to_open", 0)


# ------------------------------------------------------------------ broker guard
def _mleg(*legs):
    return {"order_class": "mleg", "legs": [
        {"symbol": s, "side": sd, "ratio_qty": str(r), "position_intent": i} for s, sd, r, i in legs]}


def test_guard_coverage_rules():
    assert uncovered_option_open(_mleg((P95, "sell", 1, "sell_to_open"), (P90, "buy", 1, "buy_to_open"))) == ""
    # calendar: short near, long far is covered; short far, long near is not
    assert uncovered_option_open(_mleg((C100_NEAR, "sell", 1, "sell_to_open"), (C100, "buy", 1, "buy_to_open"))) == ""
    assert "not covered" in uncovered_option_open(
        _mleg((C100, "sell", 1, "sell_to_open"), (C100_NEAR, "buy", 1, "buy_to_open")))
    # closing legs never need cover (repairs, rolls' close half)
    assert uncovered_option_open(_mleg((P95, "buy", 1, "buy_to_close"), (P90, "sell", 1, "sell_to_close"))) == ""
    assert "no position_intent" in uncovered_option_open(_mleg((P95, "sell", 1, "")))
    assert "uncovered" in uncovered_option_open({"symbol": P95, "side": "sell", "position_intent": "sell_to_open"})
    assert uncovered_option_open({"symbol": P95, "side": "buy", "position_intent": "buy_to_close"}) == ""
    # a roll: close old spread, open new covered spread in one order
    roll = _mleg((P95, "buy", 1, "buy_to_close"), (P90, "sell", 1, "sell_to_close"),
                 (occ_symbol("AAA", EXP, "put", 85), "buy", 1, "buy_to_open"),
                 (occ_symbol("AAA", EXP, "put", 88), "sell", 1, "sell_to_open"))
    assert uncovered_option_open(roll) == ""


def test_submit_raw_order_refuses_uncovered(world):
    seed_chain(world)
    world.clock.set_et(2026, 11, 23, 10, 0)
    broker = AlpacaClient("https://paper-api.alpaca.markets", "k", "s")
    with pytest.raises(BrokerError) as ei:
        run(broker.submit_raw_order({"symbol": P95, "side": "sell", "qty": "1", "type": "limit",
                                     "limit_price": "1.00", "time_in_force": "day",
                                     "position_intent": "sell_to_open", "client_order_id": "x"}))
    assert ei.value.kind == "guard"
    assert not world.alpaca.orders


def test_do_not_exercise_needs_option_symbol():
    broker = AlpacaClient("https://paper-api.alpaca.markets", "k", "s")
    with pytest.raises(BrokerError, match="option symbol"):
        run(broker.do_not_exercise("AAA"))


def test_broker_order_parses_source_and_ratio():
    o = BrokerOrder.model_validate({"id": "1", "status": "filled", "source": "alpaca::auto_liquidate",
                                    "legs": [{"id": "2", "status": "filled", "ratio_qty": "2"}]})
    assert o.legs[0].ratio_qty == 2.0 and is_broker_liquidation(o)
    assert not is_broker_liquidation(BrokerOrder.model_validate({"id": "1", "status": "new"}))


# ------------------------------------------------------------------ pricing
def test_debit_ladder_capped():
    assert price_ladder(1.00, 1.40, worst=None) == (1.0, 1.1, 1.24, 1.4)
    assert price_ladder(1.00, 1.40, worst=1.2) == (1.0, 1.1, 1.2)
    assert price_ladder(1.30, 1.40, worst=1.2) == ()


def test_credit_ladder_floored():
    # mid credit 1.20, natural credit 0.80 -> signed -1.20 .. -0.80; credit floor 1.00 -> worst -1.00
    assert price_ladder(-1.20, -0.80, worst=-1.00) == (-1.2, -1.1, -1.0)
    # a floor of 1.005 rounds to the safe side: at least 1.01 credit
    assert price_ladder(-1.20, -0.80, worst=-1.005)[-1] == -1.01
    assert price_ladder(-0.90, -0.80, worst=-1.00) == ()
    assert price_ladder(-1.0, -1.2, worst=None) == (-1.0,)  # crossed quote: one rung at mid


def test_check_rungs():
    check_rungs((-1.2, -1.1, -1.0), worst=-1.0, expect="credit")
    with pytest.raises(ExecSpecError):
        check_rungs((-1.0, -1.2), worst=None, expect="credit")
    with pytest.raises(ExecSpecError):
        check_rungs((1.0, 1.3), worst=1.2, expect="debit")
    with pytest.raises(ExecSpecError):
        check_rungs((-0.1, 0.2), worst=None, expect="credit")


def test_structure_net():
    q = {P95: (1.90, 2.10), P90: (0.90, 1.10)}
    assert structure_net(put_credit(), q, "mid") == -1.0
    assert structure_net(put_credit(), q, "natural") == -0.8
    assert structure_net(put_credit(), {P95: (1.9, 2.1)}, "mid") is None


# ------------------------------------------------------------------ errors
def _err(status, message, *, kind="rejected", code=None, uncertain=False):
    return BrokerError(kind, message, status=status, code=code, uncertain=uncertain)


@pytest.mark.parametrize("status,message,kind,final,alert", [
    (422, 'contract "AAA261224P00095000" expires soon, unable to open new positions', OptErr.EXPIRY_CUTOFF,
     True, False),
    (403, "exceeded account limit for contracts expiring today", OptErr.EXPIRING_TODAY_LIMIT, True, False),
    (403, "insufficient options buying power", OptErr.BUYING_POWER, True, True),
    (403, "insufficient underlying qty available for covered call (required: 100, available: 0)",
     OptErr.UNDERLYING_QTY, True, True),
    (422, "position intent mismatch", OptErr.INTENT_MISMATCH, True, True),
    (422, "put sell limit price exceeds strike price", OptErr.PUT_LIMIT_ABOVE_STRIKE, True, True),
    (403, "active assignment lock on AAA, cannot close all long options", OptErr.ASSIGNMENT_LOCK, False, True),
    (422, "rolling contracts ambiguity", OptErr.ROLL_AMBIGUOUS, True, True),
    (403, "replace mleg order is disabled", OptErr.MLEG_REPLACE_DISABLED, True, False),
    (403, "cancel mleg order is disabled", OptErr.MLEG_CANCEL_DISABLED, False, True),
    (422, "qty must be > filled_qty", OptErr.ORDER_STATE, False, False),
    (422, "options market orders are only allowed during market hours", OptErr.MARKET_HOURS, False, False),
    (422, 'contract "X" not found', OptErr.NOT_TRADABLE, True, False),
    (422, "something new from the broker", OptErr.REJECTED, True, True),
])
def test_classify_options_errors(status, message, kind, final, alert):
    c = classify_error(_err(status, message))
    assert (c.kind, c.final, c.alert) == (kind, final, alert)
    assert not c.retry_this_session or kind in (OptErr.ORDER_STATE, OptErr.MARKET_HOURS)


def test_classify_transport():
    assert classify_error(_err(None, "t", kind="timeout")).kind is OptErr.RETRYABLE
    assert classify_error(_err(None, "t", kind="timeout", uncertain=True)).kind is OptErr.UNCERTAIN
    assert classify_error(_err(401, "no", kind="auth")).kind is OptErr.AUTH
    assert classify_error(_err(None, "refused: x would be an uncovered short", kind="guard")).kind is OptErr.UNCOVERED


# ------------------------------------------------------------------ fills
def _order(status, legs, *, filled=0, source=None, qty=1):
    return BrokerOrder.model_validate({
        "id": "o", "status": status, "order_class": "mleg", "qty": qty, "filled_qty": filled, "source": source,
        "legs": [{"id": f"l{i}", "symbol": s, "side": sd, "status": status, "filled_qty": fq,
                  "filled_avg_price": px} for i, (s, sd, fq, px) in enumerate(legs)]})


def test_read_fill_credit_net_and_units():
    o = _order("filled", [(P95, "sell", 2, 2.0), (P90, "buy", 2, 0.9)], filled=2, qty=2)
    r = read_fill(o, put_credit())
    assert (r.units, r.net, r.imbalanced) == (2, -1.1, False)


def test_one_sided_fill_repair_buys_back_short_first():
    o = _order("canceled", [(P95, "sell", 2, 2.0), (P90, "buy", 1, 0.9)], filled=0, qty=2)
    r = read_fill(o, put_credit())
    assert r.units == 1 and r.excess == {P95: 1.0, P90: 0.0} and r.imbalanced
    reps = imbalance_repairs(put_credit(), r.excess)
    assert [(x.leg.symbol, x.leg.intent, x.qty) for x in reps] == [(P95, "buy_to_close", 1)]


def test_closing_imbalance_closes_the_partner():
    legs = close_legs(put_credit())  # buy_to_close P95, sell_to_close P90
    o = _order("canceled", [(P95, "buy", 1, 1.0), (P90, "sell", 0, None)], qty=1)
    r = read_fill(o, legs)
    reps = imbalance_repairs(legs, r.excess)
    assert [(x.leg.symbol, x.leg.intent, x.qty) for x in reps] == [(P90, "sell_to_close", 1)]


# ------------------------------------------------------------------ ladder runner (scripted broker)
class ScriptedBroker:
    """Each submit takes the next script entry: 'fill', 'partial:N', 'rest', 'stuck', 'onesided',
    or a BrokerError to raise."""

    def __init__(self, script, legs):
        self.script = list(script)
        self.legs = legs
        self.bodies: list[dict] = []
        self.orders: dict[str, dict] = {}
        self.cancels: list[str] = []
        self.events: list[str] = []

    def _json(self, oid):
        d = self.orders[oid]
        qty = int(d["body"]["qty"])
        net = float(d["body"]["limit_price"]) if "limit_price" in d["body"] else 0.0
        fq = d["filled"]
        legs = []
        for i, lg in enumerate(self.legs):
            lf = fq * lg.ratio
            if d["onesided"] and i == 1:
                lf = 0
            # put the whole signed net on the first leg so read_fill reproduces it exactly
            px = abs(net) if i == 0 else 0.0
            legs.append({"id": f"{oid}-{i}", "symbol": lg.symbol, "side": lg.side, "status": d["status"],
                         "filled_qty": lf, "filled_avg_price": px if lf else None})
        if len(self.legs) == 1:
            return {"id": oid, "status": d["status"], "qty": qty, "filled_qty": fq,
                    "filled_avg_price": abs(net) if fq else None, "symbol": self.legs[0].symbol}
        return {"id": oid, "status": d["status"], "order_class": "mleg", "qty": qty, "filled_qty": fq,
                "legs": legs}

    async def submit_raw_order(self, body):
        self.events.append(f"submit:{body['client_order_id']}")
        self.bodies.append(body)
        step = self.script.pop(0)
        if isinstance(step, BrokerError):
            raise step
        oid = f"o{len(self.bodies)}"
        qty = int(body["qty"])
        d = {"body": body, "status": "new", "filled": 0, "onesided": False, "stuck": False}
        if step == "fill":
            d.update(status="filled", filled=qty)
        elif step.startswith("partial:"):
            d.update(filled=int(step.split(":")[1]))
        elif step == "onesided":
            d.update(filled=qty, status="filled", onesided=True)
        elif step == "stuck":
            d["stuck"] = True
        self.orders[oid] = d
        return BrokerOrder.model_validate(self._json(oid))

    async def wait_terminal(self, oid, *, timeout_s, poll_s):
        return BrokerOrder.model_validate(self._json(oid))

    async def cancel_order(self, oid):
        self.cancels.append(oid)
        d = self.orders[oid]
        if not d["stuck"]:
            d["status"] = "canceled"


def _run(broker, legs, qty, rungs, **kw):
    return run(run_ladder(broker, legs, qty, rungs, client_id=lambda i: f"cid-{i}", wait_s=1, poll_s=1, **kw))


def test_ladder_cancel_confirm_resubmit_then_fill():
    legs = put_credit()
    b = ScriptedBroker(["rest", "rest", "fill"], legs)
    wa = []
    res = _run(b, legs, 2, (-1.2, -1.1, -1.0), expect="credit", worst=-1.0,
               before_submit=lambda i, cid, lim: wa.append((i, cid, lim)) or b.events.append(f"wa:{cid}"))
    assert res.status == "filled" and res.filled_units == 2 and res.net == -1.0
    assert [x["limit_price"] for x in b.bodies] == ["-1.20", "-1.10", "-1.00"]
    assert [x["client_order_id"] for x in b.bodies] == ["cid-0", "cid-1", "cid-2"]
    assert b.cancels == ["o1", "o2"]
    # write-ahead strictly before each submit
    assert b.events[:2] == ["wa:cid-0", "submit:cid-0"] and len(wa) == 3


def test_ladder_refuses_rungs_past_the_floor():
    with pytest.raises(ExecSpecError):
        _run(ScriptedBroker(["fill"], put_credit()), put_credit(), 1, (-1.2, -0.9), expect="credit", worst=-1.0)


def test_open_ladder_stops_on_partial():
    legs = put_credit()
    b = ScriptedBroker(["partial:1", "fill"], legs)
    res = _run(b, legs, 3, (-1.2, -1.0), expect="credit")
    assert res.status == "partial" and res.filled_units == 1 and len(b.bodies) == 1


def test_close_ladder_works_the_remainder_then_market():
    legs = close_legs(put_credit())
    b = ScriptedBroker(["partial:1", "fill"], legs)
    res = _run(b, legs, 3, (0.5, None), stop_on_partial=False)
    assert res.status == "filled" and res.filled_units == 3
    assert b.bodies[1]["qty"] == "2" and b.bodies[1]["type"] == "market"


def test_expires_soon_is_final_no_retry():
    legs = put_credit()
    b = ScriptedBroker([_err(422, "contract expires soon, unable to open new positions", code=42210000)], legs)
    res = _run(b, legs, 1, (-1.2, -1.0), expect="credit")
    assert res.status == "error" and res.error.kind is OptErr.EXPIRY_CUTOFF and not res.error.alert
    assert len(b.bodies) == 1


def test_uncertain_submit_reraises():
    legs = put_credit()
    b = ScriptedBroker([_err(None, "t", kind="timeout", uncertain=True)], legs)
    with pytest.raises(BrokerError):
        _run(b, legs, 1, (-1.2,), expect="credit")


def test_cancel_not_confirmed_leaves_working():
    legs = put_credit()
    b = ScriptedBroker(["stuck"], legs)
    res = _run(b, legs, 1, (-1.2, -1.0), expect="credit")
    assert res.status == "working" and res.working_order_id == "o1" and len(b.bodies) == 1


def test_gate_closes_between_rungs():
    legs = put_credit()
    b = ScriptedBroker(["rest", "fill"], legs)
    res = _run(b, legs, 1, (-1.2, -1.0), expect="credit", gate=lambda: (False, "window closed"))
    assert res.status == "gate" and len(b.bodies) == 1


def test_one_sided_fill_reported_with_repair():
    legs = put_credit()
    b = ScriptedBroker(["onesided"], legs)
    res = _run(b, legs, 1, (-1.2,), expect="credit")
    assert res.status == "error" and res.excess == {P95: 1.0}
    assert [(r.leg.intent, r.qty) for r in res.repairs] == [("buy_to_close", 1)]


def test_market_rung_refused_for_opens():
    with pytest.raises(ExecSpecError):
        _run(ScriptedBroker(["fill"], put_credit()), put_credit(), 1, (-1.2, None))


# ------------------------------------------------------------------ against FakeAlpaca (real client)
def test_credit_spread_and_condor_round_trip_on_fake(world):
    world.clock.set_et(2026, 11, 23, 10, 0)
    a = seed_chain(world)
    broker = AlpacaClient("https://paper-api.alpaca.markets", "k", "s")
    broker.lookup_attempts = 1
    quotes = {s: (a.quotes[s].bid, a.quotes[s].ask) for s in (P90, P95, C105, C110)}
    legs = put_credit()
    mid, nat = structure_net(legs, quotes, "mid"), structure_net(legs, quotes, "natural")
    assert mid < nat < 0
    rungs = price_ladder(mid, nat, worst=nat)
    res = run(run_ladder(broker, legs, 2, rungs, client_id=lambda i: f"pcs-{i}", wait_s=2, poll_s=1,
                         expect="credit", worst=nat))
    assert res.status == "filled" and res.filled_units == 2 and res.net is not None and res.net < 0
    assert a.positions[P95].qty == -2 and a.positions[P90].qty == 2
    ic = condor()
    ic_mid, ic_nat = structure_net(ic, quotes, "mid"), structure_net(ic, quotes, "natural")
    # the put side is already open; open a separate one-lot condor on fresh legs is not possible here,
    # so close the credit spread for a debit instead, then open the condor
    cl = close_legs(legs)
    q2 = {s: (a.quotes[s].bid, a.quotes[s].ask) for s in (P90, P95)}
    cmid, cnat = structure_net(cl, q2, "mid"), structure_net(cl, q2, "natural")
    assert 0 < cmid <= cnat
    res2 = run(run_ladder(broker, cl, 2, price_ladder(cmid, cnat, worst=None), client_id=lambda i: f"pcc-{i}",
                          wait_s=2, poll_s=1, expect="debit", stop_on_partial=False))
    assert res2.status == "filled" and res2.net > 0
    assert P95 not in a.positions or a.positions[P95].qty == 0
    res3 = run(run_ladder(broker, ic, 1, price_ladder(ic_mid, ic_nat, worst=ic_nat), client_id=lambda i: f"ic-{i}",
                          wait_s=2, poll_s=1, expect="credit"))
    assert res3.status == "filled" and res3.net < 0
    assert [a.positions[s].qty for s in (P90, P95, C105, C110)] == [1, -1, -1, 1]


def test_assignment_detected_from_position_diff_on_fake(world):
    world.clock.set_et(2026, 11, 23, 10, 0)
    a = seed_chain(world)
    broker = AlpacaClient("https://paper-api.alpaca.markets", "k", "s")
    legs = put_credit()
    run(run_ladder(broker, legs, 1, (-0.5,), client_id=lambda i: f"o-{i}", wait_s=2, poll_s=1, expect="credit"))

    def snap():
        return {p.symbol: p.qty for p in run(broker.get_positions())}

    before = snap()
    acts = a.assign_early(P95)
    after = snap()
    held = [HeldLeg("s1", P95, -1), HeldLeg("s1", P90, 1)]
    # paper posts the activity the next day: the diff alone classifies it (provisional)
    d = detect_deliveries(held, before, after, today=date(2026, 11, 23))
    assert [(x.symbol, x.kind, x.share_delta, x.confirmed) for x in d] == [(P95, "assigned", 100, False)]
    d2 = detect_deliveries(held, before, after, activities=acts, today=date(2026, 11, 23))
    assert d2[0].confirmed and d2[0].kind == "assigned"
    steps = next_steps(d2, shares_after=after, remaining={"s1": [HeldLeg("s1", P90, 1)]},
                       fits_equity_limits=lambda s, n, px: True, research_bearish=lambda s: False)
    assert [(s.kind, s.symbol, s.qty) for s in steps] == [(StepKind.ADOPT_AND_STOP, "AAA", 100),
                                                          (StepKind.CLOSE_LEGS, "s1", 1)]
    assert steps[0].price == 95.0 and not steps[1].urgent


# ------------------------------------------------------------------ deliveries (pure)
T = date(2026, 11, 23)


def test_short_call_assignment_leaves_short_then_cover_and_close():
    held = [HeldLeg("s2", C105, -1), HeldLeg("s2", C110, 1)]
    before = {C105: -1, C110: 1}
    after = {C110: 1, "AAA": -100}
    d = detect_deliveries(held, before, after, today=T)
    assert [(x.kind, x.share_delta) for x in d] == [("assigned", -100)]
    steps = next_steps(d, shares_after=after, remaining={"s2": [HeldLeg("s2", C110, 1)]},
                       fits_equity_limits=lambda *a: True, research_bearish=lambda s: False)
    assert [(s.kind, s.qty, s.urgent) for s in steps] == [(StepKind.COVER_SHORT, 100, True),
                                                          (StepKind.CLOSE_LEGS, 1, False)]


def test_assigned_shares_sold_next_open_when_bearish_or_too_big():
    d = [Delivery("s", P95, "AAA", "assigned", 2, 200, 95.0, True)]
    for fits, bearish in ((False, False), (True, True)):
        steps = next_steps(d, shares_after={"AAA": 200}, remaining={}, fits_equity_limits=lambda *a: fits,
                           research_bearish=lambda s: bearish)
        assert [(s.kind, s.qty) for s in steps] == [(StepKind.SELL_AT_NEXT_OPEN, 200)]


def test_own_fills_are_not_deliveries():
    held = [HeldLeg("s", P95, -1), HeldLeg("s", P90, 1)]
    d = detect_deliveries(held, {P95: -1, P90: 1}, {}, own_fills={P95: 1, P90: -1}, today=T)
    assert d == []


def test_expired_otm_after_expiry_and_unexplained_before():
    held = [HeldLeg("s", P90, 1)]
    assert detect_deliveries(held, {P90: 1}, {}, today=EXP)[0].kind == "expired"
    d = detect_deliveries(held, {P90: 1}, {}, today=T)
    assert d[0].kind == "unexplained"
    steps = next_steps(d, shares_after={}, remaining={}, fits_equity_limits=lambda *a: True,
                       research_bearish=lambda s: False)
    assert [s.kind for s in steps] == [StepKind.BLOCK_OPENS]


def test_long_exercise_with_short_left_is_urgent():
    held = [HeldLeg("s", C100, 1), HeldLeg("s", C105, -1)]
    d = detect_deliveries(held, {C100: 1, C105: -1}, {C105: -1, "AAA": 100}, today=T)
    assert [(x.symbol, x.kind) for x in d] == [(C100, "exercised")]
    steps = next_steps(d, shares_after={"AAA": 100}, remaining={"s": [HeldLeg("s", C105, -1)]},
                       fits_equity_limits=lambda *a: True, research_bearish=lambda s: False)
    close = [s for s in steps if s.kind is StepKind.CLOSE_LEGS][0]
    assert close.urgent


def test_both_legs_delivered_at_expiry_with_activities():
    held = [HeldLeg("s", P95, -1), HeldLeg("s", P100, 1)]
    acts = [{"id": "a1", "activity_type": "OPASN", "symbol": P95, "qty": "1"},
            {"id": "a2", "activity_type": "OPEXC", "symbol": P100, "qty": "-1"}]
    d = detect_deliveries(held, {P95: -1, P100: 1}, {}, activities=acts, today=EXP)
    assert sorted((x.kind, x.confirmed) for x in d) == [("assigned", True), ("exercised", True)]
    steps = next_steps(d, shares_after={}, remaining={}, fits_equity_limits=lambda *a: True,
                       research_bearish=lambda s: False)
    assert steps == []


# ------------------------------------------------------------------ flag
def test_exec_flag_default_off_and_env_on():
    assert OptionsSettings().exec_v2 is False
    assert load_options_settings(environ={}).exec_v2 is False
    assert load_options_settings(environ={"OPTIONS_EXEC_V2": "true"}).exec_v2 is True
    assert load_options_settings(environ={"OPTIONS_EXEC_V2": "nope"}).exec_v2 is False


# ------------------------------------------------------------------ manager wiring (flagged)
@pytest.mark.parametrize("flag", [False, True])
def test_manager_expires_soon_is_quiet_only_with_flag(world, tmp_path, flag):
    from stock_agent.research_schemas import Direction
    from tests.options_support import StubGate, make_manager

    world.clock.set_et(2026, 11, 23, 10, 0)
    seed_chain(world)
    gate = StubGate()
    gate.set("AAA", Direction.BUY, 8)
    m = make_manager(world, tmp_path, gate=gate, exec_v2=flag)

    async def refuse(body):
        raise BrokerError("rejected", "contract expires soon, unable to open new positions", status=422,
                          code=42210000)

    m.broker.submit_raw_order = refuse
    out = run(m.scan())
    crit = [a for a in m.alerts.sent if a[0] == "critical"]
    if flag:
        assert not crit and "options.open_skipped" in m.journal.kinds()
        assert any("expiry_cutoff" in o.reason for o in out)
    else:
        assert crit and "options.open_skipped" not in m.journal.kinds()


def test_cross_underlying_cover_is_refused():
    other = occ_symbol("BBB", EXP, "call", 12)
    body = _mleg((C105, "sell", 1, "sell_to_open"), (other, "buy", 1, "buy_to_open"))
    assert "not covered" in uncovered_option_open(body)
    with pytest.raises(ExecSpecError, match="one underlying"):
        order_body(open_legs([(C105, "sell", 1), (other, "buy", 1)]), 1, -1.0, "c")
