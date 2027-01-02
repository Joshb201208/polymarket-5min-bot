"""Risk review of d57e38f (31 Dec 2026): the pure bracket-side corrections. R5: a detached
stop is exactly the group's full stop (never a smaller position or a resized stop); plan
item 7: no SDK order/status permId fallback; R7: the link mode is data
(bracket.protection_mode / bracket.link_mode), never parsed from the reason text; ruling 5:
a conflicting nonzero parent permId on a linked read is no link. Real ib_async wrapper and
the client's own raw taps, no network. Synthetic fixtures only."""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from stock_agent.ibkr import bracket
from stock_agent.ibkr.bracket import LinkMode, Protection
from tests.test_ibkr_detached_stop import OK, G, _next_day, _prot

FULL = "the stop is not exactly the group's full stop at its durable price (detached parent)"
PERM = "the stop's permanent id is not the durable stop record's (detached parent)"


def test_r5_a_smaller_position_with_a_matching_resized_stop_is_unknown_when_detached():
    """Group of 2; the stop and the position are both 1: the linked rule's rem == own would
    pass, the detached proof requires the group's full quantity."""
    fresh, wire, me, _ib = _next_day()
    assert _prot(fresh, wire, me, group=replace(G, qty=Decimal(2)), own=1) == (Protection.UNKNOWN, FULL)


def test_r5_a_full_group_stop_over_a_smaller_owned_position_is_unknown_when_detached():
    """Lead mutation M10 on 2927c59: the stop is exactly the group's (quantity and price) but
    less than the group's quantity is owned. The detached proof refuses it (UNKNOWN); it
    never falls through to the linked rule's remaining-versus-owned UNPROTECTED."""
    fresh, wire, me, _ib = _next_day()
    assert _prot(fresh, wire, me, own=1) == OK
    assert _prot(fresh, wire, me, own=Decimal("0.5")) == (Protection.UNKNOWN, FULL)


@pytest.mark.parametrize("case", ["price", "raw_qty", "raw_aux", "rx_remaining"])
def test_r5_the_detached_stop_is_bound_to_the_durable_price_and_quantity(case):
    fresh, wire, me, _ib = _next_day()
    group = G
    if case == "price":
        group = replace(G, stop_price=Decimal("9.5"))           # the SDK and raw rows agree, not the group
    elif case == "raw_qty":
        wire = tuple({**r, "qty": 2} for r in wire)
        fresh[0].order.totalQuantity = 2
    elif case == "raw_aux":
        wire = tuple({**r, "aux": 8.5} for r in wire)
        fresh[0].order.auxPrice = 8.5
    elif case == "rx_remaining":
        me._raw_stop[(4, 11)]["remaining"] = 0.5
        fresh[0].orderStatus.remaining = 0.5
    assert _prot(fresh, wire, me, group=group)[0] == Protection.UNKNOWN


def test_r5_the_unchanged_full_stop_still_passes():
    fresh, wire, me, _ib = _next_day()
    assert _prot(fresh, wire, me) == OK


@pytest.mark.parametrize("case", ["status_zero", "status_other", "order_zero"])
def test_item7_each_sdk_perm_is_the_durable_one_no_fallback(case):
    fresh, wire, me, _ib = _next_day()
    if case == "status_zero":
        fresh[0].orderStatus.permId = 0
    elif case == "status_other":
        fresh[0].orderStatus.permId = 202
    else:
        fresh[0].order.permId = 0                              # was: the status perm filled it in
    got = _prot(fresh, wire, me)
    assert got[0] == Protection.UNKNOWN, got


def test_r7_protection_mode_carries_the_mode_as_data():
    fresh, wire, me, _ib = _next_day()
    got = bracket.protection_mode(G, fresh, 1, account="MOCK", client_id=4, parent_proof=None, fresh_open=fresh,
                                  cached=(), wire=wire, status_rx=me._raw_stop, detached_proof=None)
    assert got == (*OK, LinkMode.DETACHED)
    assert _prot(fresh, wire, me) == OK                          # protection(): the unchanged 2-tuple
    bad = bracket.protection_mode(G, fresh, 1, account="MOCK", client_id=4, parent_proof=None, fresh_open=fresh,
                                  cached=(), wire=wire, status_rx=me._raw_stop, detached_proof="no")
    assert bad[0] == Protection.UNKNOWN and bad[2] is None


def test_r7_link_mode_on_one_read():
    fresh, wire, me, _ib = _next_day()
    stop = fresh[0]
    assert bracket.link_mode(stop, G, 4, wire, me._raw_stop) is LinkMode.DETACHED
    fresh, wire, me, _ib = _next_day(raw_parent=10, rx_parent=10)
    stop = fresh[0]
    assert bracket.link_mode(stop, G, 4, wire, me._raw_stop) is LinkMode.LINKED
    assert bracket.link_mode(stop, G, 4, None, me._raw_stop) is None              # no raw rows
    assert bracket.link_mode(stop, G, 4, wire, {}) is None                        # no received status
    rx = {k: {**v, "parent_id": 0} for k, v in me._raw_stop.items()}
    assert bracket.link_mode(stop, G, 4, wire, rx) is None                        # mixed
    stop.order.parentPermId = 77
    assert bracket.link_mode(stop, G, 4, wire, me._raw_stop, parent_perm=55) is None   # ruling 5
    assert bracket.link_mode(stop, G, 4, wire, me._raw_stop, parent_perm=77) is LinkMode.LINKED


@pytest.mark.parametrize("value,ok", [("America/New_York", True), ("UTC", True), (None, False), ("", False),
                                      (" America/New_York", False), ("Not/AZone", False), (5, False),
                                      ("missing", False)])
def test_ruling10_the_proof_zone_is_explicit_and_valid_with_no_fallback(value, ok):
    """Risk ruling 10: the aged-out branch's zone is validated in the proof path with no
    default (a missing setting is not America/New_York there)."""
    from types import SimpleNamespace
    from stock_agent.ibkr.client import _proof_zone
    settings = SimpleNamespace() if value == "missing" else SimpleNamespace(gateway_beat_tz=value)
    z = _proof_zone(settings)
    assert (z is not None) is ok and (not ok or z.key == value)


@pytest.mark.parametrize("seen,refused", [(77, True), (55, False), (0, False)])
def test_ruling5_a_conflicting_parent_perm_on_a_linked_read_refuses(seen, refused):
    fresh, wire, me, _ib = _next_day(raw_parent=10, rx_parent=10)
    fresh[0].order.parentPermId = seen
    wire = tuple({**r, "parent_perm": seen} for r in wire)
    got = _prot(fresh, wire, me, group=replace(G, parent_perm=55))
    conflict = (Protection.UNKNOWN, "the stop's parent permanent id conflicts with the durable parent's")
    assert (got == conflict) is refused, got
    assert refused or got[0] == Protection.PROTECTED, got


# --- R4 (lead on 204a952): the stop identity guard on _learn_perm --------------------------


class _Rows:
    """Read-only stand-in for OrdersStore.refs_with_order_id: (client id, order id, ref) rows."""

    def __init__(self, rows=()):
        self.rows = tuple(rows)

    def refs_with_order_id(self, client_id, order_id):
        return sorted(r for c, o, r in self.rows if c == client_id and o == order_id)

    def refs_with_perm(self, perm):
        return []


def _me(rows=()):
    from types import SimpleNamespace
    return SimpleNamespace(account="MOCKACCT", orders=_Rows(rows))


def _srec(order_id):
    from types import SimpleNamespace
    return SimpleNamespace(order_id=order_id, client_id=7, client_order_id="sa-b-1-sl")


def _learn_case(*, rec_oid, g_stop, oid, rows=(), **over):
    from types import SimpleNamespace

    from stock_agent.ibkr.client import IbkrClient
    order = SimpleNamespace(orderId=oid, account="MOCKACCT", action="SELL", orderType="STP", totalQuantity=1,
                            auxPrice=40.0, permId=700, parentPermId=0)
    for k, v in over.items():
        setattr(order, k, v)
    trade = SimpleNamespace(order=order, orderStatus=SimpleNamespace(permId=700), contract=SimpleNamespace(conId=9))
    rec = _srec(rec_oid)
    g = {"stop_id": g_stop, "parent_id": 1, "con_id": 9, "qty": Decimal(1), "stop_price": Decimal("40.0"),
         "parent_perm": 0, "stop_transmit": True}
    return IbkrClient._stop_learn_gap(_me(rows), trade, rec, g)


@pytest.mark.parametrize("rec_oid, g_stop, oid, want", [
    (0, 0, 2, None),                                         # crash before the id was saved: the send record ties it
    (2, 2, 2, None),
    (3, 0, 2, "its order id differs from the durable record"),
    (0, 3, 2, "its order id is not the group's stop"),
    (3, 3, 2, "its order id differs from the durable record"),
    (0, 0, 1, "its order id is not the group's stop"),     # the parent's own id never passes
    (0, 0, 0, "its order id is not the group's stop"),
])
def test_r4_a_callback_with_a_contradicting_order_id_is_refused(rec_oid, g_stop, oid, want):
    assert _learn_case(rec_oid=rec_oid, g_stop=g_stop, oid=oid) == want


@pytest.mark.parametrize("field, value", [("account", "OTHERACCT"), ("action", "BUY"), ("orderType", "LMT"),
                                          ("totalQuantity", 2), ("auxPrice", 39.0), ("parentPermId", 55)])
def test_r4_unrecorded_ids_still_need_the_exact_identity(field, value):
    """With both durable ids 0 every other identity field is still exact."""
    from types import SimpleNamespace
    got = _learn_case(rec_oid=0, g_stop=0, oid=2, **{field: value})
    if field == "parentPermId":
        from stock_agent.ibkr.client import IbkrClient
        order = SimpleNamespace(orderId=2, account="MOCKACCT", action="SELL", orderType="STP", totalQuantity=1,
                                auxPrice=40.0, permId=700, parentPermId=55)
        trade = SimpleNamespace(order=order, orderStatus=SimpleNamespace(permId=700), contract=SimpleNamespace(conId=9))
        g = {"stop_id": 0, "parent_id": 1, "con_id": 9, "qty": Decimal(1), "stop_price": Decimal("40.0"),
             "parent_perm": 56, "stop_transmit": True}
        got = IbkrClient._stop_learn_gap(_me(), trade, _srec(0), g)
        assert got == "its parent permanent id conflicts with the durable parent's", got
    assert got is not None, (field, got)


@pytest.mark.parametrize("rows, want", [
    ((), None),                                                   # no row holds the id yet
    (((7, 2, "sa-b-1-sl"),), None),                               # only the stop's own row
    (((8, 2, "sa-b-9-sl"),), None),                               # another client id's row never counts
    (((7, 2, "sa-b-9-sl"),), "its order id belongs to another order of this client"),
    (((7, 2, "sa-b-1-sl"), (7, 2, "sa-x-4")), "its order id belongs to another order of this client"),
])
def test_r4_an_order_id_held_by_another_ref_of_this_client_is_refused(rows, want):
    assert _learn_case(rec_oid=0, g_stop=0, oid=2, rows=rows) == want


def test_refs_with_order_id_reads_only_this_client(tmp_path):
    from stock_agent.ibkr.orders_store import SqliteOrderStore
    st = SqliteOrderStore(tmp_path / "o.db")
    try:
        for ref, cid in (("sa-a", 7), ("sa-b", 7), ("sa-c", 8)):     # synthetic rows (a read-only lookup)
            st._db.execute("INSERT INTO orders (client_order_id, client_id, submitted_at, order_id)"
                           " VALUES (?,?,?,5)", (ref, cid, "2026-12-31T00:00:00+00:00"))
        assert st.refs_with_order_id(7, 5) == ["sa-a", "sa-b"]
        assert st.refs_with_order_id(8, 5) == ["sa-c"]
        assert st.refs_with_order_id(7, 6) == []
    finally:
        st.close()
