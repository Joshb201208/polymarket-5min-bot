"""Urgent (deadline) closes of short structures are price-capped, never unbounded market.

A credit vertical or condor can never be worth more than its widest wing, so an
urgent close is a marketable limit at that debit: it fills like a market order
but can never lose more than the certified max loss. Long structures keep the
market fallback. An unfilled capped close is persisted, alerted and surfaced
in health, and the next pass resubmits at the same cap. Synthetic shapes only.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from stock_agent.options_book import Leg, StructState
from stock_agent.options_exec import close_value_floor
from stock_agent.options_policy import ExitReason
from stock_agent.scheduler import StockAgentScheduler
from tests.options_desk_shapes import DESK_CASES
from tests.test_options_desk_engine_gates import evaluate, seed
from tests.test_options_desk_engine_gates import manager as _manager

CASE = {c.family: c for c in DESK_CASES}


def run(coro):
    return asyncio.run(coro)


def _leg(side, typ, strike, ratio=1):
    return Leg(f"X{typ[0]}{strike}", side, typ, float(strike), "2026-12-24", ratio)


# ------------------------------------------------------------------ pure floor
def test_floor_is_minus_the_width_for_credit_verticals():
    assert close_value_floor([_leg("sell", "put", 100), _leg("buy", "put", 95)]) == -5.0
    assert close_value_floor([_leg("sell", "call", 100), _leg("buy", "call", 110)]) == -10.0


def test_floor_for_a_condor_is_the_wider_wing():
    legs = [_leg("buy", "put", 80), _leg("sell", "put", 90), _leg("sell", "call", 110), _leg("buy", "call", 115)]
    assert close_value_floor(legs) == -10.0


def test_no_floor_for_long_or_uncovered_structures():
    assert close_value_floor([_leg("buy", "call", 100), _leg("buy", "put", 100)]) is None  # straddle: only receives
    assert close_value_floor([_leg("buy", "put", 100), _leg("sell", "put", 90)]) is None  # debit put spread
    assert close_value_floor([_leg("sell", "call", 100)]) is None  # naked call: unbounded
    assert close_value_floor([_leg("buy", "call", 100), _leg("sell", "call", 110, 2)]) is None  # ratio: net short
    assert close_value_floor([]) is None


def test_a_naked_short_put_is_bounded_by_its_strike():
    assert close_value_floor([_leg("sell", "put", 50)]) == -50.0


# ------------------------------------------------------------------ engine
def _opened(world, tmp_path, family):
    case = CASE[family]
    seed(world, case)
    m = _manager(world, tmp_path, case)[0]
    out = evaluate(m, case, world)
    assert out.opened, out.reason
    return m, m.get(out.opened)


def _close_bodies(world, st):
    return [r.json for r in world.orders_sent() if isinstance(r.json, dict)
            and str(r.json.get("client_order_id", "")).startswith(f"sa-opt-close-{st.id[-12:]}")]


@pytest.mark.parametrize("family", ["put_credit_spread", "call_credit_spread", "iron_condor"])
def test_urgent_close_of_a_short_structure_is_a_limit_at_the_width(world, tmp_path, family):
    m, st = _opened(world, tmp_path, family)
    cap = -close_value_floor(st.legs)
    st.close_attempts = 1  # urgent
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    body = _close_bodies(world, st)[-1]
    assert body["type"] == "limit" and body["order_class"] == "mleg"
    assert float(body["limit_price"]) == pytest.approx(cap) and float(body["limit_price"]) > 0  # a debit
    assert st.st is StructState.CLOSED, st.notes
    assert st.close_breach is None and m.exit_deadline_breaches() == {}


def test_urgent_close_of_a_long_structure_stays_market(world, tmp_path):
    m, st = _opened(world, tmp_path, "long_straddle")
    st.close_attempts = 1
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    assert _close_bodies(world, st)[-1]["type"] == "market"


def test_capped_close_without_a_quote_still_goes_out_at_the_cap(world, tmp_path):
    m, st = _opened(world, tmp_path, "put_credit_spread")
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.0, 0.0)
    st.close_attempts = 1
    run(m._close_v2(st, ExitReason.TIME_EXIT, world.clock.now()))
    body = _close_bodies(world, st)[-1]
    assert body["type"] == "limit" and float(body["limit_price"]) == pytest.approx(-close_value_floor(st.legs))


def _price_out_of_reach(world, st):
    width = -close_value_floor(st.legs)
    for lg in st.legs:  # the short leg asks more than the whole package can be worth
        if lg.side == "sell":
            world.alpaca.set_option_quote(lg.symbol, width + 1.0, width + 2.0)
        else:
            world.alpaca.set_option_quote(lg.symbol, 0.0, 0.05)


def test_unfilled_capped_close_is_persisted_alerted_and_resubmitted_at_the_cap(world, tmp_path):
    m, st = _opened(world, tmp_path, "put_credit_spread")
    cap = -close_value_floor(st.legs)
    _price_out_of_reach(world, st)
    st.close_attempts = 1
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    assert st.st is StructState.OPEN
    assert st.close_breach and "event_exit" in st.close_breach.lower()
    assert set(m.exit_deadline_breaches()) == {st.id}
    assert any(sev == "critical" and "deadline exit not filled" in t for sev, t, _ in m.alerts.sent)

    m2 = _manager(world, tmp_path, CASE["put_credit_spread"])[0]  # persisted across a restart
    m2._ensure_loaded()
    assert set(m2.exit_deadline_breaches()) == {st.id}

    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))  # the next pass: same cap, never market
    bodies = _close_bodies(world, st)
    assert len(bodies) == 2 and all(b["type"] == "limit" for b in bodies)
    assert all(float(b["limit_price"]) == pytest.approx(cap) for b in bodies)


def test_breach_clears_once_the_capped_close_fills(world, tmp_path):
    m, st = _opened(world, tmp_path, "iron_condor")
    _price_out_of_reach(world, st)
    st.close_attempts = 1
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    assert st.close_breach
    for lg in st.legs:
        world.alpaca.set_option_quote(lg.symbol, 0.50, 0.60)
    run(m._close_v2(st, ExitReason.EVENT_EXIT, world.clock.now()))
    assert st.st is StructState.CLOSED, st.notes
    assert st.close_breach is None and m.exit_deadline_breaches() == {}


# ------------------------------------------------------------------ health
def test_scheduler_surfaces_breaches_in_health():
    calls = []
    health = SimpleNamespace(record_options_health=lambda *a, **k: calls.append((a, k)))
    sched = SimpleNamespace(options=SimpleNamespace(exit_deadline_breaches=lambda: {"s1": "event_exit unfilled"}),
                            health=health)
    StockAgentScheduler._record_exit_deadline_health(sched)
    (args, kw), = calls
    assert args == ("options_desk", "exit_deadline", "unhealthy") and "s1" in kw["summary"]
    sched.options = SimpleNamespace(exit_deadline_breaches=lambda: {})
    StockAgentScheduler._record_exit_deadline_health(sched)
    assert calls[-1][0][2] == "healthy"
    StockAgentScheduler._record_exit_deadline_health(SimpleNamespace(options=None, health=health))  # no manager
    assert len(calls) == 2


# ------------------------------------------------------------------ repair
def test_repair_of_an_intact_short_structure_is_a_bounded_limit(world, tmp_path):
    # master 55f798d made the legacy close limit-only: a repair goes at the natural
    # price, never above the package's maximum value and never at market
    m, st = _opened(world, tmp_path, "iron_condor")
    st.state = StructState.REPAIR.value
    run(m._close(st, ExitReason.REPAIR, world.clock.now()))
    body = _close_bodies(world, st)[-1]
    assert body["type"] == "limit"
    assert 0 < float(body["limit_price"]) <= -close_value_floor(st.legs)
    assert not any("repair at market" in t for _, t, _ in m.alerts.sent)


def test_imbalanced_repair_is_a_limit_never_market(world, tmp_path):
    m, st = _opened(world, tmp_path, "put_credit_spread")
    long_leg = next(lg for lg in st.legs if lg.side == "buy")
    del world.alpaca.positions[long_leg.symbol]  # the wing is gone: only the short is left
    st.state = StructState.REPAIR.value
    run(m._close(st, ExitReason.REPAIR, world.clock.now()))
    assert all(b["type"] == "limit" for b in _close_bodies(world, st))
    assert not any("repair at market" in t for _, t, _ in m.alerts.sent)
