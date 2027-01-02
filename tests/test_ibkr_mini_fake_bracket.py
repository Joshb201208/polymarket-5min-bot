"""The mini fake's bracket model (stage 2 item 5): held legs, OCA echo, parent fill
activation and OCA sibling cancel. Synthetic ids only."""

from __future__ import annotations

from stock_agent.ibkr.ib_types import Order
from tests.ibkr_mini_fake import MiniIB
from tests.test_ibkr_equity import run, stock


def _bracket(ib, *, transmit_last=True):
    ib.client_id = 17
    c = stock("SPYX")
    p = Order(orderId=11, action="BUY", totalQuantity=2, orderType="LMT", lmtPrice=40.0, transmit=False)
    tp = Order(orderId=12, action="SELL", totalQuantity=2, orderType="LMT", lmtPrice=44.0, transmit=False)
    sl = Order(orderId=13, action="SELL", totalQuantity=2, orderType="STP", auxPrice=38.0, transmit=transmit_last)
    tp.parentId = sl.parentId = 11            # the mirror Order has no parentId field
    return [ib.placeOrder(c, o) for o in (p, tp, sl)]


def test_untransmitted_legs_are_held_unlisted_until_the_transmitting_leg():
    ib = MiniIB()
    legs = _bracket(ib, transmit_last=False)
    assert all(t.order.permId == 0 for t in legs)
    assert run(ib.reqAllOpenOrdersAsync()) == [] and run(ib.reqCompletedOrdersAsync(False)) == []
    sl = legs[2].order
    sl.transmit = True
    ib.placeOrder(legs[2].contract, sl)
    listed = run(ib.reqAllOpenOrdersAsync())
    assert [t.order.orderId for t in listed] == [11, 12, 13]
    assert [t.orderStatus.status for t in listed] == ["PreSubmitted"] * 3
    assert len({t.order.permId for t in listed}) == 3 and all(t.order.permId for t in listed)


def test_children_echo_the_oca_group_settable_or_absent():
    """The broker assigns the OCA group/type on its own copy: raw openOrder rows carry it,
    the bot's cached orders never do (ib_async copies only six fields onto a known Trade)."""
    ib = MiniIB()
    p, tp, sl = _bracket(ib)
    assert ib.wire_order(tp).ocaGroup == ib.wire_order(sl).ocaGroup == f"oca-{p.order.permId}"
    assert ib.wire_order(tp).ocaType == ib.wire_order(sl).ocaType == 3
    assert (tp.order.ocaGroup, tp.order.ocaType) == (sl.order.ocaGroup, sl.order.ocaType) == ("", 0)
    assert ib.wire_order(sl) is not sl.order
    seen = []
    ib.wrapper.openOrder = (lambda orig: lambda oid, c, o, st: (seen.append(o), orig(oid, c, o, st)))(
        ib.wrapper.openOrder)
    run(ib.reqAllOpenOrdersAsync())
    assert [(o.ocaGroup, o.ocaType) for o in seen] == [("", 0)] + [(f"oca-{p.order.permId}", 3)] * 2
    assert all(o is not t.order for o, t in zip(seen, (p, tp, sl)))
    assert sl.order.ocaGroup == ""                      # still not folded onto the cached order
    ib2 = MiniIB()
    ib2.bracket_oca_group, ib2.bracket_oca_type = "", 3
    _p, tp2, _sl = _bracket(ib2)
    assert not getattr(tp2.order, "ocaGroup", "") and not ib2.wire_order(tp2).ocaGroup


def test_a_parent_fill_activates_the_children_and_a_child_fill_cancels_its_sibling():
    ib = MiniIB()
    p, tp, sl = _bracket(ib)
    ib.fill(p, 2, 40.0, "e1")
    assert (p.orderStatus.status, tp.orderStatus.status, sl.orderStatus.status) == ("Filled", "Submitted", "Submitted")
    ib.fill(tp, 2, 44.0, "e2")
    assert (tp.orderStatus.status, sl.orderStatus.status) == ("Filled", "Cancelled")


def test_oca_cancel_can_be_switched_off_for_the_second_sell_case():
    ib = MiniIB()
    ib.oca_cancels = False
    p, tp, sl = _bracket(ib)
    ib.fill(p, 2, 40.0, "e1")
    ib.fill(tp, 2, 44.0, "e2")
    assert sl.orderStatus.status == "Submitted"


def test_a_plain_order_is_unchanged():
    ib = MiniIB()
    ib.client_id = 17
    t = ib.placeOrder(stock("SPYX"), Order(action="BUY", totalQuantity=1, orderType="LMT", lmtPrice=40.0))
    assert t.orderStatus.status == "PreSubmitted" and t.order.permId
