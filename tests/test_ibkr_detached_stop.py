"""Lead, Risk and Security rulings (31 Dec 2026): a working bracket stop whose parent link
IBKR set to 0 after its parent filled (observed on an overnight roll: openOrder and
orderStatus both carry parentId 0, status PreSubmitted, the broker lists 0 executions).

The stop counts as PROTECTED only by a distinct positive proof (bracket.protection's
detached mode plus client._detached_proof). The SDK-normalized zero is never load-bearing:
ib_async 2.1.0 decodes an empty wire parent field as int 0 too, so each other condition,
removed alone, reads UNKNOWN. Real ib_async wrapper and the client's own raw taps, no
network. Synthetic fixtures only (no real ids, accounts or prices)."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from stock_agent.ibkr import bracket
from stock_agent.ibkr.bracket import Protection
from tests.test_ibkr_stage2_bracket import _sdk_read, _sdk_taps

G = bracket.BracketGroup("ref", "MOCK", 99, Decimal(1), 10, 0, 11, Decimal(9), Decimal(0), stop_transmit=True,
                         stop_perm=101)
OK = (Protection.PROTECTED, "one working GTC stop for exactly the position (detached parent: bound by the "
                            "stop's permanent id), no other SELL")


def _next_day(*, raw_parent=0, rx_parent=0, status=True, why="", perm=101, ostate="PreSubmitted"):
    """A new process's read on the next day: the parent is not served (aged out), the stop
    arrives as one openOrder then one orderStatus (11 positional args), both parent 0."""
    _ib_async, ib, me = _sdk_taps()
    from ib_async import Contract, Order, OrderState
    c = Contract(conId=99, secType="STK", symbol="MOCK")
    o = Order(orderId=11, clientId=4, permId=perm, account="MOCK", orderRef="ref-sl", action="SELL",
              orderType="STP", parentId=raw_parent, totalQuantity=1, transmit=True, tif="GTC", auxPrice=9.0)
    fresh, wire = _sdk_read(ib, me, [(11, c, o, OrderState(status=ostate))])
    if status:
        ib.wrapper.orderStatus(11, ostate, 0.0, 1.0, 0.0, perm, rx_parent, 0.0, 4, why, 0.0)
    return fresh, wire, me, ib


def _prot(fresh, wire, me, *, group=G, own=1, proof=None, trades=None, fresh_open="same"):
    return bracket.protection(group, fresh if trades is None else trades, own, account="MOCK", client_id=4,
                              parent_proof=None, fresh_open=fresh if fresh_open == "same" else fresh_open,
                              cached=(), wire=wire, status_rx=me._raw_stop, detached_proof=proof)


def test_the_next_day_detached_stop_is_protected_by_the_distinct_proof():
    fresh, wire, me, _ib = _next_day()
    assert fresh[0].order.parentId == 0 and wire[0]["parent_id"] == 0 and me._raw_stop[(4, 11)]["parent_id"] == 0
    assert _prot(fresh, wire, me) == OK


def test_the_same_read_without_the_detached_proof_is_the_old_unknown():
    """The default detached_proof is a refusal: a caller that does not prove it gets UNKNOWN."""
    fresh, wire, me, _ib = _next_day()
    got = bracket.protection(G, fresh, 1, account="MOCK", client_id=4, parent_proof=None, fresh_open=fresh,
                             cached=(), wire=wire, status_rx=me._raw_stop)
    assert got == (Protection.UNKNOWN, "detached parent unproven: the detached-parent proof was not checked")


def test_the_trigger_hold_is_accepted_and_a_child_hold_is_not():
    fresh, wire, me, _ib = _next_day(why="trigger")
    assert _prot(fresh, wire, me) == OK
    for why in ("child", "child,trigger"):                     # Security 1c: never an unactivated child
        fresh, wire, me, _ib = _next_day(why=why)
        assert _prot(fresh, wire, me) == (Protection.UNKNOWN, "the stop is still held as a child (activation not settled)")


_RX = "the stop's received orderStatus disagrees with the open-order read"


@pytest.mark.parametrize("case,want", [
    ("sdk_parent", _RX),                  # the SDK record and raw row say 99, the status 0: mixed
    ("raw_parent", "the stop's raw open-order row does not match the record read"),
    ("rx_parent", _RX),                   # openOrder 0, orderStatus the parent: mixed
    ("rx_absent", "no orderStatus for the stop was received on this connection"),
    ("rx_key_missing", _RX),
    ("rx_bool", _RX),
    ("rx_negative", _RX),
    ("raw_key_missing", "the stop's raw open-order row does not match the record read"),
    ("sdk_bool", _RX),                    # a bool is not an SDK-normalized zero
])
def test_each_parent_observation_must_be_an_sdk_normalized_zero(case, want):
    fresh, wire, me, _ib = _next_day(rx_parent=10 if case == "rx_parent" else 0, status=case != "rx_absent")
    rx = me._raw_stop.get((4, 11))
    if case == "sdk_parent":
        fresh[0].order.parentId = 99                         # neither the parent nor 0
        wire = tuple({**r, "parent_id": 99} for r in wire)   # (the raw row as the record, the status 0)
    elif case == "raw_parent":
        wire = tuple({**r, "parent_id": 10} for r in wire)
    elif case == "rx_key_missing":
        rx.pop("parent_id")
    elif case == "rx_bool":
        rx["parent_id"] = False
    elif case == "rx_negative":
        rx["parent_id"] = -1
    elif case == "raw_key_missing":
        wire = tuple({**r, "parent_id": None} for r in wire)
    elif case == "sdk_bool":
        fresh[0].order.parentId = False
        wire = tuple({**r, "parent_id": False} for r in wire)
    assert _prot(fresh, wire, me) == (Protection.UNKNOWN, want)


def test_the_sdk_record_alone_at_zero_with_the_raw_rows_linked_is_unknown():
    fresh, wire, me, _ib = _next_day(raw_parent=10, rx_parent=10)
    fresh[0].order.parentId = 0
    assert _prot(fresh, wire, me)[0] == Protection.UNKNOWN


@pytest.mark.parametrize("case", ["no_perm", "other_perm", "rx_perm", "proof", "no_fresh", "no_wire", "own_0",
                                  "own_2", "terminal", "transmit"])
def test_each_other_condition_removed_alone_is_unknown(case):
    """Lead 3 / Risk: the zero is not load-bearing."""
    fresh, wire, me, _ib = _next_day()
    kw = {}
    if case == "no_perm":
        kw["group"] = replace(G, stop_perm=0)
    elif case == "other_perm":
        kw["group"] = replace(G, stop_perm=102)
    elif case == "rx_perm":
        me._raw_stop[(4, 11)]["perm"] = 102
    elif case == "proof":
        kw["proof"] = "the parent's durable received-fill record is missing"
    elif case == "no_fresh":
        kw["fresh_open"] = None
    elif case == "no_wire":
        wire = None
    elif case == "own_0":
        kw["own"] = 0
    elif case == "own_2":
        kw["own"] = 2
    elif case == "terminal":
        fresh[0].orderStatus.status = "Cancelled"
    elif case == "transmit":
        kw["group"] = replace(G, stop_transmit=None)
    assert _prot(fresh, wire, me, **kw)[0] == Protection.UNKNOWN


def test_a_working_parent_in_the_read_with_a_detached_stop_is_unknown():
    fresh, wire, me, ib = _next_day()
    from ib_async import Contract, Order, OrderState
    po = Order(orderId=10, clientId=4, permId=100, account="MOCK", orderRef="ref", action="BUY", orderType="LMT",
               totalQuantity=1, transmit=False)
    f2, _w2 = _sdk_read(ib, me, [(10, Contract(conId=99, secType="STK", symbol="MOCK"), po,
                                  OrderState(status="Submitted"))])
    got = _prot(fresh, wire, me, trades=[*f2, *fresh])
    assert got == (Protection.UNKNOWN,
                   "the stop is detached (parent link 0) but the parent is not absent or fully Filled")


def test_a_fully_filled_parent_in_the_read_still_needs_its_parent_proof():
    fresh, wire, me, ib = _next_day()
    from ib_async import Contract, Order, OrderState
    po = Order(orderId=10, clientId=4, permId=100, account="MOCK", orderRef="ref", action="BUY", orderType="LMT",
               totalQuantity=1, transmit=False)
    f2, _w2 = _sdk_read(ib, me, [(10, Contract(conId=99, secType="STK", symbol="MOCK"), po,
                                  OrderState(status="Filled"))])
    ib.wrapper.orderStatus(10, "Filled", 1.0, 0.0, 50.0, 100, 0, 50.0, 4, "", 0.0)
    trades = [*f2, *fresh]
    assert _prot(fresh, wire, me, trades=trades) == OK
    got = bracket.protection(G, trades, 1, account="MOCK", client_id=4, parent_proof="no fresh completed row",
                             fresh_open=fresh, cached=(), wire=wire, status_rx=me._raw_stop, detached_proof=None)
    assert got == (Protection.UNKNOWN, "no fresh completed row")


def test_a_linked_stop_is_unchanged_and_never_reads_detached():
    fresh, wire, me, _ib = _next_day(raw_parent=10, rx_parent=10)
    from tests.test_ibkr_first_fill_readback import OK as LINKED
    assert _prot(fresh, wire, me, proof="never consulted for a linked stop") == LINKED
