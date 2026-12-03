"""option_probe_hooks: ib_async objects -> the option probe M9 / close predicates."""

from datetime import date, datetime, timezone
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest

from stock_agent.ibkr import entry_fence
from stock_agent.ibkr import option_probe as op
from stock_agent.ibkr import option_probe_hooks as h
from stock_agent.ibkr.ib_types import ComboLeg, Contract, Order, TagValue

ACCT, LONG, SHORT, UND = "U0000001", 701, 702, 700
REF = "sa-oprobe-0123456789ab"


def _lane(status):
    t = {"account": ACCT, "underlying": "SMH", "underlying_con_id": str(UND), "expiry": "20261231", "right": "C",
         "long_strike": "480", "short_strike": "485", "long_con_id": str(LONG), "short_con_id": str(SHORT),
         "ratio": "1:1", "exchange": "SMART", "side": "BUY", "qty": "1", "order_type": "LMT",
         "debit_ceiling": "1.85", "max_cost": "200", "tif": "DAY", "outside_rth": "false", "session": "2026-12-08",
         "not_after": "2026-12-08T19:00:00+00:00"}
    lane = dict(op.fresh_state(), ticket=op.validate_ticket(t), ticket_rev=1)
    o = op.OptionProbeOrder(
        ref=REF, stage=2, account=ACCT, underlying="SMH", underlying_con_id=UND, expiry="20261231", right="C",
        long_strike=D(480), short_strike=D(485), long_con_id=LONG, short_con_id=SHORT, ratio="1:1",
        exchange="SMART", leg_exchanges=("SMART", "SMART"), side="BUY", qty=D(1), order_type="LMT",
        guaranteed=True, limit=D("1.80"), cost=D("194.3852"), tif="DAY", outside_rth=False,
        ny_day=date(2026, 12, 8), at=datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc))
    _, lane = op.apply(dict(entry_fence.fresh_state(), stage=2), lane, o, ticket_rev=1)
    lane = op.bind_order_id(lane, ref=REF, order_id=12, client_id=7)          # P2a: before placeOrder
    if status in ("sent", "open"):
        lane = op.transition(lane, "sent", ref=REF, perm_id=42)
    if status == "open":
        lane = op.transition(lane, "open", ref=REF)
    if status == "hold":
        lane = op.on_load(lane)
    return lane


def bag(legs, exchange="SMART", symbol="SMH"):
    return Contract(secType="BAG", symbol=symbol, exchange=exchange, currency="USD",
                    comboLegs=[ComboLeg(conId=c, ratio=1, action=a, exchange=exchange, openClose=oc) for c, a, oc in legs])


OPEN_LEGS = [(LONG, "BUY", 1), (SHORT, "SELL", 1)]
CLOSE_LEGS = [(LONG, "SELL", 2), (SHORT, "BUY", 2)]


def order(ref=REF, perm=42, lmt=1.80, **kw):
    return Order(action="BUY", totalQuantity=1.0, orderType="LMT", lmtPrice=lmt, tif="DAY", outsideRth=False,
                 orderRef=ref, account=ACCT, permId=perm, **kw)


def pos(con, q, sec="OPT", account=ACCT, symbol="SMH"):
    return NS(account=account, contract=NS(secType=sec, conId=con, symbol=symbol), position=q)


def trade(contract, o):
    return NS(contract=contract, order=o)


HELD = [pos(LONG, 1.0), pos(SHORT, -1.0)]


def explain(lane, positions, trades, **kw):
    args = dict(account=ACCT, in_account=lambda o: o.account in ("", ACCT), terminal=lambda t: False, days_left=5,
                underlying_unexplained=D(0), journal_matches=True)
    args.update(kw)
    return h.m9_probe_explains(lane, positions, trades, **args)


def test_held_non_stk():
    assert h.held_non_stk(HELD + [pos(UND, 50, sec="STK"), pos(999, 3, account="U9")], ACCT) == {LONG: 1, SHORT: -1}
    assert h.held_non_stk([pos(LONG, 0.0)], ACCT) == {}
    for bad in ([pos(LONG, float("nan"))], [pos(LONG, True)], [pos(True, 1)], [NS(account=ACCT)]):
        assert h.held_non_stk(bad, ACCT) is None


def test_only_the_settled_held_state_is_exempt():
    assert explain(_lane("open"), HELD, []) is None
    lane = _lane("sent")
    assert explain(lane, [], []) == "option probe is not in the settled held state"
    assert explain(lane, [], [trade(bag(OPEN_LEGS), order())]) is not None   # B2 (i) dropped


@pytest.mark.parametrize("mutate", [
    lambda c, o: setattr(o, "lmtPrice", 1.81),
    lambda c, o: setattr(o, "lmtPrice", 1.805),
    lambda c, o: setattr(o, "tif", "GTC"),
    lambda c, o: setattr(o, "outsideRth", True),
    lambda c, o: setattr(o, "smartComboRoutingParams", [TagValue("NonGuaranteed", "1")]),
    lambda c, o: setattr(o, "permId", 43),
    lambda c, o: setattr(o, "totalQuantity", 2.0),
    lambda c, o: setattr(c, "exchange", "CBOE"),
    lambda c, o: setattr(c.comboLegs[0], "exchange", "CBOE"),
    lambda c, o: setattr(c.comboLegs[0], "openClose", 2),
    lambda c, o: setattr(c, "symbol", "NVDA"),
    lambda c, o: c.comboLegs.pop(),
])
def test_mutated_open_bag_freezes(mutate):
    c, o = bag(OPEN_LEGS), order()
    mutate(c, o)
    assert explain(_lane("sent"), [], [trade(c, o)]) is not None


def test_single_leg_or_foreign_option_order_freezes():
    single = trade(Contract(secType="OPT", symbol="SMH", conId=LONG, exchange="SMART"), order())
    assert explain(_lane("open"), HELD, [single]) == "an option order is working"
    foreign = trade(bag(OPEN_LEGS), order(ref="josh-tws-1", perm=99))
    assert explain(_lane("sent"), [], [foreign]) is not None


def test_stock_and_terminal_and_other_account_rows_ignored():
    stk = trade(Contract(secType="STK", symbol="SMH", conId=UND), order(ref="sa-stk"))
    done = trade(bag(OPEN_LEGS), order(ref="x", perm=7))
    other = trade(bag(OPEN_LEGS), order(ref="y", perm=8))
    other.order.account = "U9"
    assert explain(_lane("open"), HELD, [stk, done, other], terminal=lambda t: t is done) is None


def test_open_held_and_close_bag():
    lane = _lane("open")
    close = trade(bag(CLOSE_LEGS), order(ref="sa-opt-close-1", perm=55, lmt=-0.40))
    assert explain(lane, HELD, []) is None
    assert explain(lane, HELD, [close]) == "an option order is working"              # B2 (ii) dropped
    assert explain(lane, [pos(LONG, 1.0)], []) is not None                            # broken leg
    assert explain(lane, [], []) is not None                                          # open + nothing held
    assert explain(lane, HELD, [], days_left=1) is not None                           # X1
    assert explain(lane, HELD, [], underlying_unexplained=D(-100)) is not None        # assignment
    assert explain(lane, HELD, [], journal_matches=False) == "fill journal does not prove the probe legs"


@pytest.mark.parametrize("status", ["pending_send", "hold"])
def test_pending_and_hold_always_freeze(status):
    assert "M9 frozen" in explain(_lane(status), [], [])


def test_close_permitted_canonical_only():
    lane = _lane("open")
    assert h.close_permitted(lane, bag(CLOSE_LEGS), order(ref="c", lmt=0.0), HELD, account=ACCT)
    assert h.close_permitted(lane, bag(CLOSE_LEGS), order(ref="c", lmt=-0.25), HELD, account=ACCT)
    bad = [
        (bag(CLOSE_LEGS), order(ref="c", lmt=0.05)),
        (bag(OPEN_LEGS), order(ref="c", lmt=0.0)),
        (bag([(LONG, "SELL", 1), (SHORT, "BUY", 2)]), order(ref="c", lmt=0.0)),
        (bag(CLOSE_LEGS, exchange="CBOE"), order(ref="c", lmt=0.0)),
        (bag(CLOSE_LEGS), order(ref="c", lmt=0.0, smartComboRoutingParams=[TagValue("NonGuaranteed", "1")])),
    ]
    for c, o in bad:
        assert not h.close_permitted(lane, c, o, HELD, account=ACCT)
    sell = order(ref="c", lmt=0.40)
    sell.action = "SELL"
    assert not h.close_permitted(lane, bag(OPEN_LEGS), sell, HELD, account=ACCT)
    other_acct = order(ref="c", lmt=0.0)
    other_acct.account = "U9"
    assert not h.close_permitted(lane, bag(CLOSE_LEGS), other_acct, HELD, account=ACCT)
    assert not h.close_permitted(lane, bag(CLOSE_LEGS), order(ref="c", lmt=0.0), [pos(LONG, 1.0)], account=ACCT)
    assert not h.close_permitted(_lane("hold"), bag(CLOSE_LEGS), order(ref="c", lmt=0.0), HELD, account=ACCT)


def test_ib_async_unset_sentinels_are_not_numbers():
    assert h._num(1.7976931348623157e308) is None
    assert h._num(2 ** 31 - 1) is None
    assert h._num(float("inf")) is None and h._num(None) is None
    lane = _lane("sent")
    unset = order(lmt=1.7976931348623157e308)
    assert explain(lane, [], [trade(bag(OPEN_LEGS), unset)]) is not None
    assert not h.close_permitted(_lane("open"), bag(CLOSE_LEGS), order(ref="c", lmt=1.7976931348623157e308), HELD,
                                 account=ACCT)


def test_default_constructed_sdk_objects_fail_closed():
    lane = _lane("open")
    assert explain(lane, HELD, [trade(Contract(secType="BAG"), Order())]) is not None
    assert not h.close_permitted(lane, Contract(secType="BAG"), Order(), HELD, account=ACCT)


def test_one_shape_definition_refuses_any_unlisted_field():
    c, o = bag(CLOSE_LEGS), order(ref="c", lmt=0.0)
    assert h.shape_violations(c, o) == []
    o.someFutureSdkField = "x"            # a field the allowlist never heard of
    assert h.shape_violations(c, o) == ["order.someFutureSdkField"]
    assert not h.close_permitted(_lane("open"), c, o, HELD, account=ACCT)
    for setter in (lambda c, o: setattr(o, "transmit", False), lambda c, o: setattr(o, "whatIf", True),
                   lambda c, o: setattr(c, "currency", "EUR"), lambda c, o: setattr(c, "conId", 9),
                   lambda c, o: setattr(c.comboLegs[1], "shortSaleSlot", 2)):
        c2, o2 = bag(CLOSE_LEGS), order(ref="c", lmt=0.0)
        setter(c2, o2)
        assert h.shape_violations(c2, o2)
        assert not h.close_permitted(_lane("open"), c2, o2, HELD, account=ACCT)
        c3, o3 = bag(OPEN_LEGS), order()
        setter(c3, o3)
        assert explain(_lane("sent"), [], [trade(c3, o3)]) is not None


def test_sub_cent_close_limit_refused():
    assert not h.close_permitted(_lane("open"), bag(CLOSE_LEGS), order(ref="c", lmt=-0.255), HELD, account=ACCT)


def test_string_positions_refused():
    assert h.held_non_stk([pos(LONG, "1")], ACCT) is None
    assert h.held_non_stk([pos(LONG, D(1)), pos(SHORT, -1)], ACCT) == {LONG: 1, SHORT: -1}


def test_open_permitted_is_the_m9_shape_at_send_time():
    lane = _lane("pending_send")
    assert h.open_permitted(lane, bag(OPEN_LEGS), order(perm=0), account=ACCT)
    assert not h.open_permitted(lane, bag(OPEN_LEGS), order(perm=0, lmt=1.79), account=ACCT)   # not the record
    assert not h.open_permitted(lane, bag(OPEN_LEGS), order(ref="sa-other", perm=0), account=ACCT)
    assert not h.open_permitted(lane, bag(CLOSE_LEGS), order(perm=0), account=ACCT)
    o = order(perm=0)
    o.transmit = False
    assert not h.open_permitted(lane, bag(OPEN_LEGS), o, account=ACCT)
    assert not h.open_permitted(_lane("sent"), bag(OPEN_LEGS), order(perm=0), account=ACCT)
    assert not h.open_permitted(lane, bag(OPEN_LEGS), order(perm=0), account="U9")


# --- lifecycle identity and the close ladder (rulings 21:33 (3), L1-L4, P1-P4 at 21:47) ----

CID = 7
CLOSE_REC = {"ref": "sa-oprobe-close-1", "client_id": CID, "order_id": 31, "perm_id": 55, "limit": "-0.40",
             "status": "working", "tries": 1, "session": "2026-12-08"}
YES, NO = (lambda o: True), (lambda o: False)
SESSION = "2026-12-08"

try:
    import ib_async as _real_ib  # noqa: F401
    REAL_SDK = Order.__module__.startswith("ib_async")
except ImportError:
    REAL_SDK = False


def readback(legs, *, ref, oid, perm, lmt, cid=CID, status_perm=None):
    """A working BAG as ib_async rebuilds it after a restart / reqAllOpenOrders: the
    semantic fields as sent plus broker-filled fields that a default-diff would reject."""
    c, o = bag(legs), order(ref=ref, perm=perm, lmt=lmt)
    o.orderId, o.clientId = oid, cid
    for k, v in {"auxPrice": 0.0, "openClose": "", "clearingIntent": "IB", "filledQuantity": 0.0,
                 "deltaNeutralOrderType": "None", "dontUseAutoPriceForHedge": True}.items():
        setattr(o, k, v)
    c.conId = 28812380
    for cl in c.comboLegs:
        cl.openClose = 0
    assert h.shape_violations(c, o)          # the strict send-time shape would NOT match it
    t = trade(c, o)
    t.orderStatus = NS(permId=status_perm or 0, status="Submitted", filled=0.0)
    return t


def close_rb(**kw):
    args = dict(ref=CLOSE_REC["ref"], oid=31, perm=55, lmt=-0.40)
    args.update(kw)
    return readback(CLOSE_LEGS, **args)


def status_evidence(st="Cancelled", filled=0.0, **kw):
    t = close_rb(**kw)
    t.orderStatus = NS(permId=0, status=st, filled=filled)
    return h.close_evidence_from_trade(t, fresh=True, executions_since_record=0)


def completed_trade(*, status="Cancelled", filled=0.0, perm=55, ref=None, lmt=-0.40, legs=CLOSE_LEGS):
    """reqCompletedOrders row. On the real SDK it goes through ib_async's own
    Wrapper.completedOrder (orderId never on the wire, synthetic orderStatus)."""
    c, o = bag(legs), order(ref=ref or CLOSE_REC["ref"], perm=perm, lmt=lmt)
    o.orderId, o.clientId = 0, 0
    if filled is not None:
        o.filledQuantity = filled
    if REAL_SDK:
        from ib_async import IB, OrderState
        ib = IB()
        ib.wrapper._results["completedOrders"] = []
        ib.wrapper.completedOrder(Contract.recreate(c), o, OrderState(status=status))
        (t,) = ib.wrapper._results["completedOrders"]
        assert t.orderStatus.filled == 0.0 and t.orderStatus.permId == 0    # synthetic, never read
        return t
    t = trade(c, o)
    t.orderStatus = NS(permId=0, status=status, filled=0.0)
    return t


def completed_evidence(**kw):
    return h.close_evidence_from_trade(completed_trade(**kw), fresh=True,
                                       executions_since_record=0)


def step(trades, *, tries=None, want_close=True, want_reprice=False, lane=None, close=CLOSE_REC, terminal=NO,
         journal=True, positions=None, evidence=None, session=SESSION):
    if tries is not None and close is not None:
        close = dict(close, tries=tries)
    return h.close_ladder_step(lane or _lane("open"), close, trades, HELD if positions is None else positions,
                               account=ACCT, session=session, in_account=YES, terminal=terminal,
                               want_close=want_close, want_reprice=want_reprice, journal_holds_pair=journal,
                               evidence=evidence)


def test_restart_working_close_with_broker_fields_recognised_no_second_close():
    rb = close_rb()
    own = h.own_orders(_lane("open"), CLOSE_REC, [rb], in_account=YES, terminal=NO)
    assert own.close_trade is rb and not own.mismatch and own.foreign == 0
    assert step([rb]).action == "wait"                                   # never a second close


def test_reprice_is_cancel_never_modify():
    rb = close_rb()
    s = step([rb], want_reprice=True)
    assert (s.action, s.order_id) == ("cancel", 31)
    assert step([rb], tries=6, want_reprice=True).action == "exhausted"   # no cancel without a resend left
    assert step([close_rb(oid=0)], want_reprice=True).action == "hold"   # restart row without our orderId
    assert step([close_rb(cid=3)], want_reprice=True).action == "hold"   # another client's row


def test_cap_counts_records_and_resets_on_an_earlier_session():
    ev = completed_evidence()
    assert step([], evidence=ev).action == "send"
    assert step([], tries=5, evidence=ev).action == "send"
    assert step([], tries=6, evidence=ev).action == "exhausted"
    assert step([], tries=6, evidence=ev, session="2026-12-09").action == "send"
    assert step([], close=None).action == "send"


def test_sent_but_not_yet_visible_close_is_hold():
    assert step([]).action == "hold"                                     # absence proves nothing
    assert step([], close=dict(CLOSE_REC, status="pending_send", perm_id=None)).action == "hold"
    assert step([], close=dict(CLOSE_REC, perm_id=None), evidence=completed_evidence()).action == "hold"


def test_completed_order_evidence_through_the_sdk_path():
    assert completed_evidence().order_id is None                         # never carried by completedOrder
    for st in ("Cancelled", "ApiCancelled", "Inactive"):
        assert step([], evidence=completed_evidence(status=st)).action == "send"
    # fill only from Order.filledQuantity: UNSET (SDK default) / missing / nonzero = hold
    for f in (None, 1.7976931348623157e308, 1.0, float("nan")):
        assert step([], evidence=completed_evidence(filled=f)).action == "hold"
    assert step([], evidence=completed_evidence(status="Filled", filled=1.0)).action == "hold"
    assert step([], evidence=completed_evidence(perm=56)).action == "hold"
    assert step([], evidence=completed_evidence(ref="sa-other")).action == "hold"
    assert step([], evidence=completed_evidence(lmt=-0.35)).action == "hold"
    assert step([], evidence=completed_evidence(legs=OPEN_LEGS)).action == "hold"


def test_open_status_evidence_uses_orderstatus_fill_and_our_client_orderid():
    assert step([], evidence=status_evidence()).action == "send"
    assert step([], evidence=status_evidence(filled=1.0)).action == "hold"
    assert step([], evidence=status_evidence(oid=32)).action == "hold"           # our client, other orderId
    assert step([], evidence=status_evidence(oid=32, cid=3)).action == "send"    # orderId not compared across clients
    assert step([], evidence=status_evidence(st="PendingCancel")).action == "hold"


def test_hand_made_or_stale_evidence_is_refused():
    ev = completed_evidence()
    forged = h.CloseEvidence(**{f: getattr(ev, f) for f in ("source", "ref", "perm_id", "order_id", "client_id",
                                                            "status", "filled", "fresh", "executions_since_record",
                                                            "trade")})
    assert step([], evidence=forged).action == "hold"
    assert h.close_evidence_from_trade(completed_trade(), fresh=False, executions_since_record=0) is None
    with pytest.raises(TypeError):                                        # G3: the caller never names the source
        h.close_evidence_from_trade(completed_trade(), source="status", fresh=True, executions_since_record=0)
    for ex in (1, None, True, 0.0):
        e = h.close_evidence_from_trade(completed_trade(), fresh=True,
                                        executions_since_record=ex)
        assert step([], evidence=e).action == "hold"


def test_filled_close_with_lagging_positions_never_sends_a_second_close():
    filled = completed_evidence(status="Filled", filled=1.0)
    assert step([], evidence=filled).action == "hold"
    assert step([], evidence=filled, positions=[]).action == "hold"


def test_resend_needs_journal_and_fresh_positions_pair():
    ev = completed_evidence()
    assert step([], evidence=ev, journal=False).action == "hold"
    assert step([], evidence=ev, positions=[pos(LONG, 1.0)]).action == "hold"
    assert step([], evidence=ev, positions=[]).action == "hold"
    assert step([], close=None, journal=1).action == "hold"
    assert step([], close=None, positions=[pos(LONG, 1.0), pos(SHORT, -1.0), pos(999, 1.0)]).action == "hold"


def test_readback_routing_and_session_semantics_checked():
    for mutate in (lambda t: setattr(t.order, "outsideRth", True),
                   lambda t: setattr(t.contract, "symbol", "NVDA"),
                   lambda t: setattr(t.contract, "exchange", "CBOE"),
                   lambda t: setattr(t.contract.comboLegs[0], "exchange", "CBOE"),
                   lambda t: setattr(t.order, "lmtPrice", -0.35),
                   lambda t: setattr(t.order, "smartComboRoutingParams", [TagValue("NonGuaranteed", "1")])):
        rb = close_rb()
        mutate(rb)
        assert step([rb]).action == "hold"
    rb = close_rb()
    rb.order.smartComboRoutingParams = [TagValue("NonGuaranteed", "0")]
    assert step([rb]).action == "wait"


def test_stocks_stay_paused_until_the_close_is_terminal():
    rb = close_rb()
    assert explain(_lane("open"), HELD, [rb]) == "an option order is working"
    assert explain(_lane("open"), HELD, [rb], terminal=lambda t: t is rb) is None


def test_restart_working_open_bag_recognised_and_stocks_paused():
    lane = _lane("sent")
    rb = readback(OPEN_LEGS, ref=REF, oid=12, perm=42, lmt=1.80)
    own = h.own_orders(lane, None, [rb], in_account=YES, terminal=NO)
    assert own.open_trade is rb and not own.mismatch
    assert explain(lane, [], [rb]) is not None
    assert explain(lane, [], [rb], terminal=lambda t: t is rb) is not None   # sent is never settled
    assert step([rb], lane=lane).action == "wait"


def test_open_bag_recognised_by_order_id_before_perm_is_known():
    lane = _lane("pending_send")                     # order_id bound in consume, no permId yet (P2a)
    rb = readback(OPEN_LEGS, ref=REF, oid=12, perm=0, lmt=1.80)
    assert h.own_orders(lane, None, [rb], in_account=YES, terminal=NO).open_trade is rb
    rb_other_client = readback(OPEN_LEGS, ref=REF, oid=12, perm=0, lmt=1.80, cid=3)
    assert h.own_orders(lane, None, [rb_other_client], in_account=YES, terminal=NO).mismatch


def test_order_id_is_client_scoped_and_perm_falls_back_to_order_status():
    foreign = readback(CLOSE_LEGS, ref="", oid=31, perm=999, lmt=-0.40, cid=1)   # same orderId, other client
    own = h.own_orders(_lane("open"), CLOSE_REC, [foreign], in_account=YES, terminal=NO)
    assert not own.mismatch and own.foreign == 1
    rb = close_rb(perm=0, oid=0, status_perm=55)                                # permId only on orderStatus
    assert h.own_orders(_lane("open"), CLOSE_REC, [rb], in_account=YES, terminal=NO).close_trade is rb


def test_duplicate_rows_of_one_order_are_merged_but_differing_semantics_hold():
    a, b = close_rb(), close_rb()
    assert step([a, b]).action == "wait"                                 # _refresh_open() + ib.trades()
    c = close_rb()
    c.order.lmtPrice = -0.35
    assert step([a, c]).action == "hold"
    d = close_rb(perm=0, oid=31)                                         # same order, permId not yet on one row
    assert step([a, d]).action == "wait"
    e = close_rb(perm=77, oid=40)                                        # another order under our ref
    assert step([a, e]).action == "hold"


@pytest.mark.parametrize("bad", [
    dict(perm=56),                       # our ref, another permId
    dict(perm=0, oid=0),                 # our ref, no positive id
    dict(ref="sa-something-else"),       # our ids, another ref
])
def test_close_identity_mismatch_is_hold(bad):
    assert step([close_rb(**bad)]).action == "hold"


def test_close_semantic_leg_or_qty_mismatch_is_hold():
    for mutate in (lambda t: setattr(t.contract.comboLegs[0], "action", "BUY"),
                   lambda t: setattr(t.order, "totalQuantity", 2.0),
                   lambda t: setattr(t.order, "totalQuantity", True),
                   lambda t: setattr(t.contract.comboLegs[0], "ratio", True),
                   lambda t: setattr(t.order, "tif", "GTC")):
        rb = close_rb()
        mutate(rb)
        assert step([rb]).action == "hold"


def test_open_identity_mismatch_is_hold():
    lane = _lane("sent")
    assert h.own_orders(lane, None, [readback(OPEN_LEGS, ref=REF, oid=12, perm=43, lmt=1.80)],
                        in_account=YES, terminal=NO).mismatch
    assert h.own_orders(lane, None, [readback(OPEN_LEGS, ref=REF, oid=12, perm=42, lmt=1.85)],
                        in_account=YES, terminal=NO).mismatch


def test_foreign_or_duplicate_working_option_order_blocks_the_ladder():
    assert step([readback(CLOSE_LEGS, ref="josh-tws", oid=900, perm=901, lmt=-0.40)]).action == "hold"
    assert step([close_rb()], lane=_lane("hold")).action == "wait"
    assert step([], tries=True).action == "hold"


@pytest.mark.parametrize("rec_session", [None, "", 20261208, "2026-12-8", "2026-12-09", "2026-12-08 ", "20261208"])
def test_try_cap_not_bypassable_by_a_malformed_or_future_record_session(rec_session):
    rec = dict(CLOSE_REC, session=rec_session, tries=6)
    assert step([], close=rec, evidence=completed_evidence()).action == "hold"
    assert step([close_rb()], close=rec, want_reprice=True).action == "hold"


@pytest.mark.parametrize("session", [None, "", 20261208, "2026-12-8", "2026-13-01"])
def test_malformed_caller_session_is_hold(session):
    assert step([], close=None, session=session).action == "hold"


@pytest.mark.parametrize("bad", [
    dict(ref=""), dict(ref=None), dict(order_id=0), dict(order_id=None), dict(order_id=True), dict(order_id="31"),
    dict(client_id=None), dict(client_id=-1), dict(client_id=True), dict(perm_id=-1), dict(perm_id=1.0),
    dict(limit=-0.40), dict(limit="0.10"), dict(limit="-0.405"), dict(limit="nan"), dict(limit="-0.4e0"),
    dict(limit=" -0.40"), dict(limit="-0.4"), dict(limit="-0.40\n"), dict(status="filled"), dict(status=None),
    dict(tries=0), dict(tries=7), dict(tries=-1), dict(tries=1.0), dict(tries=True), dict(session="2026-12-05"),
])
def test_malformed_close_record_field_is_hold(bad):
    rec = dict(CLOSE_REC, **bad)
    assert h.close_record_problem(rec)
    assert step([close_rb()], close=rec).action == "hold"
    assert step([], close=rec, evidence=completed_evidence()).action == "hold"


def test_close_record_extra_or_missing_key_is_hold():
    assert step([], close=dict(CLOSE_REC, prev_limit=None), evidence=completed_evidence()).action == "hold"
    rec = dict(CLOSE_REC)
    del rec["client_id"]
    assert step([], close=rec, evidence=completed_evidence()).action == "hold"
    assert h.close_record_problem(CLOSE_REC) == ""


# --- P1 / P3 (option_probe.py) ----------------------------------------------------------------

T0 = "2026-12-08T17:00:00+00:00"
T1 = "2026-12-08T17:00:31+00:00"
T2 = "2026-12-08T17:01:00+00:00"
ALL_OK = dict.fromkeys(h.CLEAR_READ_SOURCES, True)


def fill(contract, *, ref="", oid=0, cid=0, perm=0, side="BOT", shares=1.0):
    return NS(contract=contract, execution=NS(orderRef=ref, orderId=oid, clientId=cid, permId=perm, side=side,
                                              shares=shares))


def unrelated_trade(cid=3):
    o = Order(action="BUY", totalQuantity=100.0, orderType="LMT", lmtPrice=10.0, orderRef="sa-stock-1",
              account=ACCT, orderId=12, clientId=cid)                      # same orderId NUMBER, other client
    return trade(Contract(secType="STK", symbol="XYZ", conId=999), o)


def cread(lane, at, *, open_trades=(), completed=(), fills=(), positions=(), complete=None, fresh=True, und=D(0)):
    return h.clear_read(lane, at=at, account=ACCT, fresh_connection=fresh, complete=ALL_OK if complete is None
                        else complete, open_trades=list(open_trades), completed_trades=list(completed),
                        fills=list(fills), positions=list(positions), underlying_unexplained=und)


def xproof(lane, r1=None, r2=None, *, at=T2, gateway="gateway up; marker run-1", lock=True, evicted=CID):
    return h.clear_no_send_proof(lane, [r1 or cread(lane, T0), r2 or cread(lane, T1)], by="josh", at=at,
                                 gateway=gateway, runner_lock_free=lock, evicted_client_id=evicted)


def test_x3a_crash_after_consume_before_place_order_clears_on_two_clean_reads():
    held = _lane("hold")                     # consume bound orderId 12 / client 7; crash before placeOrder
    assert held["order_id"] == 12 and held["perm_id"] is None and held["sent_ever"] is False
    noise = [unrelated_trade(), unrelated_trade(cid=9)]                # orderId 12 under OTHER clients
    r = cread(held, T0, open_trades=noise, positions=[pos(LONG, 0.0), pos(999, 5.0, sec="STK", symbol="QQQ"), pos(SHORT, 1.0, account="U9")])
    assert r.problem == "", r.problem
    cleared = op.operator_action(held, clear_no_send=xproof(held, r))
    assert cleared["status"] == "cleared_no_send" and cleared["status"] not in op.LIVE     # M9a lifts
    row = cleared["history"][-1]
    assert row["outcome"] == "cleared_no_send" and row["by"] == "josh" and row["gateway"].startswith("gateway")
    assert row["read1_digest"] != row["read2_digest"] and row["order_id"] == "12"
    assert op.load(op.dump(cleared))["status"] == "cleared_no_send"
    with pytest.raises(ValueError):                                       # O2: no replacement from here
        op.operator_action(cleared, approve=dict(cleared["history"][-1]))
    with pytest.raises(ValueError, match="only a held"):
        op.operator_action(cleared, clear_no_send=xproof(held))


@pytest.mark.parametrize("kw", [
    dict(open_trades=[trade(Contract(secType="STK", symbol="XYZ", conId=999),
                            Order(orderRef=REF, orderId=5, clientId=3, action="BUY", totalQuantity=1.0))]),
    dict(open_trades=[trade(bag(OPEN_LEGS), Order(orderRef="manual", orderId=5, clientId=3, action="BUY",
                                                  totalQuantity=1.0))]),     # another client, our legs
    dict(open_trades=[trade(Contract(secType="STK", symbol="XYZ", conId=999),
                            Order(orderRef="x", orderId=12, clientId=7, action="BUY", totalQuantity=1.0))]),
    dict(completed=[trade(bag(OPEN_LEGS), Order(orderRef=REF, action="BUY", totalQuantity=1.0))]),
    dict(fills=[fill(Contract(secType="OPT", conId=SHORT), ref="", oid=77, cid=3)]),   # execution on one leg
    dict(fills=[fill(Contract(secType="STK", conId=999), oid=12, cid=7)]),
    dict(fills=[fill(Contract(secType="STK", conId=999), ref=REF)]),
    dict(positions=[pos(LONG, 1.0)]),
    dict(positions=[pos(SHORT, -1.0)]),
    dict(positions=[NS(account=None, contract=NS(conId=LONG), position=0.0)]),
    dict(complete=dict(ALL_OK, executions=False)),
    dict(complete={k: True for k in h.CLEAR_READ_SOURCES[:3]}),
    dict(fresh=False),
])
def test_x3a_refuses_on_any_trace_or_partial_read(kw):
    held = _lane("hold")
    bad = cread(held, T0, **kw)
    assert bad.problem
    with pytest.raises(ValueError, match="not clean"):
        xproof(held, bad)
    with pytest.raises(ValueError, match="not clean"):
        xproof(held, None, cread(held, T1, **kw))


def test_x3a_needs_two_reads_30s_apart_fresh_and_an_audit_row():
    held = _lane("hold")
    r0 = cread(held, T0)
    with pytest.raises(ValueError, match="exactly two"):
        h.clear_no_send_proof(held, [r0], by="josh", at=T2, gateway="up", runner_lock_free=True,
                              evicted_client_id=CID)
    with pytest.raises(ValueError, match="30 s"):
        xproof(held, r0, cread(held, "2026-12-08T17:00:29+00:00"))
    with pytest.raises(ValueError, match="30 s"):
        xproof(held, cread(held, T1), r0)                                  # out of order
    with pytest.raises(ValueError, match="10 minutes"):
        xproof(held, at="2026-12-08T17:11:00+00:00")
    with pytest.raises(ValueError, match="10 minutes"):
        xproof(held, at=T0)
    with pytest.raises(ValueError, match="UTC"):
        xproof(held, cread(held, "2026-12-08T12:00:00-05:00"))
    with pytest.raises(ValueError, match="Gateway"):
        xproof(held, gateway=" ")
    with pytest.raises(ValueError, match="different"):
        xproof(held, cread(dict(held, order_id=13), T0))
    with pytest.raises(ValueError, match="ClearProof"):                  # raw dicts / hand-made: refused
        op.operator_action(held, clear_no_send={"by": "josh", "at": T2})
    with pytest.raises(ValueError, match="ClearProof"):
        op.operator_action(held, clear_no_send=h.ClearProof(by="josh", at=T2, gateway="up", reads=(r0, r0)))


def test_clear_no_send_refused_once_confirmed_or_sent():
    held = _lane("hold")
    p = xproof(held)
    after_open = op.transition(_lane("open"), "hold", ref=REF)
    with pytest.raises(ValueError, match="clear_no_send is refused"):
        op.operator_action(after_open, clear_no_send=p)
    for bad in (dict(held, sent_ever=True), dict(held, perm_id=42)):
        with pytest.raises(ValueError, match="clear_no_send is refused"):
            op.operator_action(bad, clear_no_send=p)


def test_load_rejects_inconsistent_ids_and_sent_ever():
    lane = _lane("open")
    assert op.load(op.dump(lane))["sent_ever"] is True
    for bad in (dict(lane, sent_ever=False), dict(lane, sent_ever=1), dict(lane, order_id=None),
                dict(lane, client_id=True), dict(lane, order_id=0)):
        with pytest.raises(ValueError):
            op.load(op.dump(bad))
    cleared = dict(lane, status="cleared_no_send")
    with pytest.raises(ValueError):
        op.load(op.dump(cleared))


def test_bind_order_id_once_in_pending_send_only():
    lane = _lane("pending_send")
    with pytest.raises(ValueError):
        op.bind_order_id(lane, ref=REF, order_id=13, client_id=7)          # already bound
    raw = dict(lane, order_id=None, client_id=None)
    for oid, cid in ((0, 7), (True, 7), (13, -1), (13, True), (13.0, 7)):
        with pytest.raises(ValueError):
            op.bind_order_id(raw, ref=REF, order_id=oid, client_id=cid)
    with pytest.raises(ValueError):
        op.bind_order_id(dict(_lane("sent"), order_id=None, client_id=None), ref=REF, order_id=13, client_id=7)


def test_is_probe_close_order_strict_types():
    lane = _lane("open")
    good = [(LONG, "SELL", D(1), 2), (SHORT, "BUY", D(1), 2)]
    kw = dict(bag_action="BUY", limit=D("-0.40"), tif="DAY", outside_rth=False, smart_routing=[], symbol="SMH",
              sec_type="BAG", exchange="SMART", order_type="LMT", leg_exchanges=("SMART", "SMART"),
              held={LONG: D(1), SHORT: D(-1)})
    assert op.is_probe_close_order(lane, legs=good, qty=D(1), **kw)
    assert not op.is_probe_close_order(lane, legs=good, qty=True, **kw)
    assert not op.is_probe_close_order(lane, legs=good, qty=1.0, **kw)
    for legs in ([(LONG, "SELL", True, 2), (SHORT, "BUY", D(1), 2)], [(float(LONG), "SELL", D(1), 2), (SHORT, "BUY", D(1), 2)],
                 [(LONG, "SELL", D(1), 2.9), (SHORT, "BUY", D(1), 2)], [(LONG, "SELL", D(1), True), (SHORT, "BUY", D(1), 2)]):
        assert not op.is_probe_close_order(lane, legs=legs, qty=D(1), **kw)


def test_sent_requires_a_bound_order_id():
    raw = dict(_lane("pending_send"), order_id=None, client_id=None)
    with pytest.raises(ValueError, match="bind the orderId"):
        op.transition(raw, "sent", ref=REF)
    assert op.transition(_lane("pending_send"), "sent", ref=REF)["sent_ever"] is True


def test_audited_cleared_close_record_allows_a_fresh_close_but_every_fresh_check_still_runs():
    cleared = dict(CLOSE_REC, status="cleared", perm_id=None)
    assert step([], close=cleared).action == "send"                     # no broker evidence can exist
    assert step([], close=dict(cleared, perm_id=55)).action == "hold"   # had a permId: never clearable
    assert step([close_rb()], close=cleared).action == "hold"           # it did reach the broker
    assert step([], close=cleared, positions=[]).action == "hold"       # it filled
    assert step([], close=cleared, journal=False).action == "hold"
    assert step([], close=dict(cleared, tries=6)).action == "exhausted"


# --- harness G1-G4 (dc2fd2a), lead: binding -------------------------------------------------

def test_g1_replace_or_rewrite_of_minted_evidence_is_refused():
    import dataclasses
    ev = completed_evidence(status="Filled", filled=1.0)
    assert step([], evidence=ev).action == "hold"
    assert step([], evidence=dataclasses.replace(ev, status="Cancelled", filled=D(0))).action == "hold"
    ok = completed_evidence()
    assert step([], evidence=ok).action == "send"
    object.__setattr__(ok, "perm_id", ok.perm_id)                         # unchanged rewrite: still ok
    assert step([], evidence=ok).action == "send"
    t = completed_trade()
    e = h.close_evidence_from_trade(t, fresh=True, executions_since_record=0)
    t.order.filledQuantity = 1.0                                          # raw row changed after the build
    assert step([], evidence=e).action == "hold"
    e2 = completed_evidence(status="Filled", filled=1.0)
    object.__setattr__(e2, "status", "Cancelled")
    object.__setattr__(e2, "filled", D(0))
    assert step([], evidence=e2).action == "hold"


def test_g2_replace_cannot_launder_a_dirty_clear_read():
    import dataclasses
    held = _lane("hold")
    dirty = cread(held, T0, positions=[pos(LONG, 1.0)])
    assert dirty.problem
    with pytest.raises(ValueError, match="two adapter-built"):
        xproof(held, dataclasses.replace(dirty, problem=""))
    object.__setattr__(dirty, "problem", "")
    with pytest.raises(ValueError, match="two adapter-built"):
        xproof(held, dirty)
    rows = [pos(LONG, 0.0)]
    r = cread(held, T0, positions=rows)
    rows[0].position = 1.0                                                # raw row changed after the read
    with pytest.raises(ValueError, match="two adapter-built"):
        xproof(held, r)
    p = xproof(held)
    with pytest.raises(ValueError, match="ClearProof"):
        op.operator_action(held, clear_no_send=dataclasses.replace(p, gateway="other"))


def test_g3_completed_row_is_never_live_and_any_present_fill_is_filled():
    t = completed_trade(status="Cancelled", filled=1.0)                  # synthetic orderStatus.filled 0.0
    e = h.close_evidence_from_trade(t, fresh=True, executions_since_record=0)
    assert e.source == "completed" and e.filled == 1 and step([], evidence=e).action == "hold"
    live = close_rb()
    live.orderStatus = NS(permId=0, status="Cancelled", filled=0.0)
    live.order.filledQuantity = 1.0                                       # present nonzero on a live row
    assert step([], evidence=h.close_evidence_from_trade(live, fresh=True,
                                                         executions_since_record=0)).action == "hold"
    assert status_evidence().source == "live"


@pytest.mark.parametrize("params", ["junk", "NonGuaranteed", 7, [("NonGuaranteed", "1")], {"a": 1}])
def test_g4_unreadable_smart_combo_routing_params_is_hold(params):
    rb = close_rb()
    rb.order.smartComboRoutingParams = params
    assert step([rb]).action == "hold"


@pytest.mark.parametrize("junk", [float("nan"), float("inf"), "0", True])
def test_h1_live_row_present_but_invalid_filled_quantity_holds(junk):
    live = close_rb()
    live.orderStatus = NS(permId=0, status="Cancelled", filled=0.0)
    live.order.filledQuantity = junk
    assert step([], evidence=h.close_evidence_from_trade(live, fresh=True, executions_since_record=0)).action == "hold"
    live.order.filledQuantity = 1.7976931348623157e308                   # UNSET on a live row: orderStatus decides
    assert step([], evidence=h.close_evidence_from_trade(live, fresh=True, executions_since_record=0)).action == "send"


# --- audited close-record clear (lead ruling, 3 Dec) ---------------------------------------

PCLOSE = dict(CLOSE_REC, status="pending_send", perm_id=None)


def filled_open_rows():
    """What the all-client reads legitimately show for the FILLED open BAG (ref + permId 42)."""
    done = trade(bag(OPEN_LEGS), order(ref=REF, perm=42))
    done.orderStatus = NS(permId=0, status="Filled", filled=0.0)
    return [done], [fill(Contract(secType="OPT", conId=LONG), ref=REF, perm=42, side="BOT"),
                    fill(Contract(secType="OPT", conId=SHORT), ref=REF, perm=42, side="SLD")]


def ccread(lane, at, *, close=PCLOSE, open_trades=(), completed=None, fills=None, positions=None, complete=None,
           fresh=True, und=D(0)):
    c_rows, f_rows = filled_open_rows()
    return h.close_clear_read(lane, close, at=at, account=ACCT, fresh_connection=fresh,
                              complete=ALL_OK if complete is None else complete, open_trades=list(open_trades),
                              completed_trades=c_rows if completed is None else completed,
                              fills=f_rows if fills is None else fills,
                              positions=HELD if positions is None else positions, underlying_unexplained=und)


def ccproof(lane, r1=None, r2=None, *, close=PCLOSE, at=T2, placed_at=None, lock=True, evicted=CID):
    return h.close_clear_proof(lane, close, [r1 or ccread(lane, T0, close=close), r2 or ccread(lane, T1, close=close)],
                               by="josh", at=at, gateway="gateway up; marker run-1", runner_lock_free=lock,
                               evicted_client_id=evicted, placed_at=placed_at)


@pytest.mark.parametrize("status", ["open", "hold"])
def test_close_clear_with_the_pair_held_and_nothing_for_the_close(status):
    lane = _lane("open") if status == "open" else op.transition(_lane("open"), "hold", ref=REF)
    p = ccproof(lane)
    assert h.close_clear_proof_problem(lane, PCLOSE, p, placed_at=None) == ""
    rec = h.cleared_close_record(lane, PCLOSE, p, placed_at=None)
    assert rec["status"] == "cleared" and rec["order_id"] == 31 and rec["perm_id"] is None
    assert h.close_record_problem(rec) == ""
    a = p.audit()
    assert a["read1_digest"] != a["read2_digest"] and a["gateway"] and a["by"] == "josh"


def earlier_cancelled_close(filled=0.0, status="Cancelled", ref="sa-oprobe-close-0"):
    t = trade(bag(CLOSE_LEGS), order(ref=ref, perm=54, lmt=-0.45))
    t.order.filledQuantity = filled
    t.orderStatus = NS(permId=0, status=status, filled=0.0)
    return t


def test_close_clear_allows_an_earlier_cancelled_zero_fill_close_only():
    lane = _lane("open")
    c_rows, _ = filled_open_rows()
    ok = ccread(lane, T0, completed=c_rows + [earlier_cancelled_close()])
    assert ok.problem == "", ok.problem
    for bad in (earlier_cancelled_close(filled=1.0), earlier_cancelled_close(status="Filled"),
                earlier_cancelled_close(filled=1.7976931348623157e308), earlier_cancelled_close(ref="manual")):
        assert ccread(lane, T0, completed=c_rows + [bad]).problem


@pytest.mark.parametrize("kw", [
    dict(positions=[pos(LONG, 0.0), pos(SHORT, 0.0)]),                      # 0/0: go to fill proof
    dict(positions=[]),
    dict(positions=[pos(LONG, 1.0)]),                                       # a leg missing
    dict(positions=[pos(LONG, 1.0), pos(SHORT, -1.0, account="U9")]),
    dict(positions=[pos(LONG, 2.0), pos(SHORT, -1.0)]),
    dict(positions=[pos(LONG, 1.0), pos(SHORT, -1.0), NS(account=ACCT, contract=NS(conId=LONG), position="1")]),
    dict(open_trades=[close_rb()]),                                         # the close IS working
    dict(open_trades=[trade(Contract(secType="STK", symbol="XYZ", conId=999),
                            Order(orderRef="x", orderId=31, clientId=CID, action="BUY", totalQuantity=1.0))]),
    dict(open_trades=[trade(bag(CLOSE_LEGS), Order(orderRef="manual", orderId=5, clientId=3, action="SELL",
                                                   totalQuantity=1.0))]),     # another client on our legs
    dict(completed=[trade(bag(CLOSE_LEGS), order(ref=CLOSE_REC["ref"], perm=0, lmt=-0.40))]),
    dict(completed=[trade(bag(OPEN_LEGS), order(ref=REF, perm=43))]),       # open ref, other permId
    dict(fills=[fill(Contract(secType="OPT", conId=SHORT), ref="", oid=77, cid=3)]),
    dict(fills=[fill(Contract(secType="BAG", conId=0), ref=CLOSE_REC["ref"])]),
    dict(fills=[fill(Contract(secType="STK", conId=999), oid=31, cid=CID)]),
    dict(fills=[fill(Contract(secType="OPT", conId=LONG), ref=REF, perm=99)]),
    dict(complete=dict(ALL_OK, positions=False)),
    dict(fresh=False),
])
def test_close_clear_refuses_on_any_trace_or_wrong_positions(kw):
    lane = _lane("open")
    bad = ccread(lane, T0, **kw)
    assert bad.problem
    with pytest.raises(ValueError, match="not clean"):
        ccproof(lane, bad)
    with pytest.raises(ValueError, match="not clean"):
        ccproof(lane, None, ccread(lane, T1, **kw))


def test_close_clear_proof_rules():
    import dataclasses
    lane = _lane("open")
    for close in (CLOSE_REC, dict(PCLOSE, perm_id=55), dict(PCLOSE, status="terminal"), dict(PCLOSE, tries=0)):
        with pytest.raises(ValueError):
            ccproof(lane, close=close)
    with pytest.raises(ValueError, match="30 s"):
        ccproof(lane, ccread(lane, T0), ccread(lane, "2026-12-08T17:00:10+00:00"))
    with pytest.raises(ValueError, match="10 minutes"):
        ccproof(lane, at="2026-12-08T17:11:00+00:00")
    with pytest.raises(ValueError, match="different"):
        ccproof(lane, close=dict(PCLOSE, order_id=32), r1=ccread(lane, T0), r2=ccread(lane, T1))
    open_p = xproof(_lane("hold"))                                        # an X3a proof is not a close proof
    assert "close proof" in h.close_clear_proof_problem(lane, PCLOSE, open_p, placed_at=None)
    p = ccproof(lane)
    assert "open (X3a) proof" in h.clear_proof_problem(_lane("hold"), p)  # and vice versa
    assert h.close_clear_proof_problem(lane, PCLOSE, dataclasses.replace(p, by="x"), placed_at=None)
    with pytest.raises(ValueError, match="open .X3a. proof"):
        op.operator_action(_lane("hold"), clear_no_send=p)
    rows = list(HELD)
    r = ccread(lane, T0, positions=rows)
    rows.append(pos(999, 1.0))                                            # list mutation does not reach the read
    assert ccproof(lane, r)
    held = [pos(LONG, 1.0), pos(SHORT, -1.0)]
    r2 = ccread(lane, T0, positions=held)
    held[0].position = 0.0                                                # row mutation does
    with pytest.raises(ValueError, match="two adapter-built"):
        ccproof(lane, r2)


# --- U1 unfreeze of a frozen lane -----------------------------------------------------------

HWV = {"ref": REF, "order_id": 12, "client_id": CID, "long_con_id": LONG, "short_con_id": SHORT}


def uread(hw, at, *, open_trades=(), completed=(), fills=(), positions=(), complete=None, fresh=True):
    return h.unfreeze_read(hw, at=at, account=ACCT, fresh_connection=fresh,
                           complete=ALL_OK if complete is None else complete, open_trades=list(open_trades),
                           completed_trades=list(completed), fills=list(fills), positions=list(positions))


U_SESSION, U_AFTER = "2026-12-08", "2026-12-08T16:00:00+00:00"


def uproof(hw, r1=None, r2=None, at=T2, session=U_SESSION, after=U_AFTER):
    return h.unfreeze_proof(hw, [r1 or uread(hw, T0), r2 or uread(hw, T1)], by="josh", at=at, gateway="up; m1",
                            runner_lock_free=True, evicted_client_id=CID, session=session, after=after)


@pytest.mark.parametrize("hw", [HWV, None, dict(HWV, order_id=None, client_id=None)])
def test_unfreeze_clean(hw):
    noise = [unrelated_trade()]
    r = uread(hw, T0, open_trades=noise, positions=[pos(999, 100.0, sec="STK"), pos(LONG, 0.0),
                                                     pos(888, 1.0, account="U9")])
    assert r.problem == "", r.problem
    p = uproof(hw, r)
    assert h.unfreeze_proof_problem(hw, p, session=U_SESSION, after=U_AFTER) == "" and p.audit()["read2_digest"]


@pytest.mark.parametrize("kw", [
    dict(open_trades=[trade(Contract(secType="STK", conId=999), Order(orderRef="sa-oprobe-ffffffffffff"))]),
    dict(completed=[trade(Contract(secType="STK", conId=999), Order(orderRef="sa-oprobe-close-1"))]),
    dict(fills=[fill(Contract(secType="STK", conId=999), ref="sa-oprobe-zzz")]),
    dict(open_trades=[trade(Contract(secType="STK", conId=999), Order(orderRef="x", orderId=12, clientId=CID))]),
    dict(fills=[fill(Contract(secType="OPT", conId=SHORT), ref="manual", oid=5, cid=3)]),
    dict(completed=[trade(bag(OPEN_LEGS), Order(orderRef="manual"))]),
    dict(positions=[pos(555, 1.0)]),                                        # any option position
    dict(positions=[pos(555, -2.0, sec="FOP")]),
    dict(positions=[pos(LONG, 1.0, sec="STK")]),                            # a .hw leg, whatever the label
    dict(positions=[NS(account=ACCT, contract=NS(conId=5), position=0.0)]),  # unreadable secType
    dict(complete=dict(ALL_OK, completed_orders=False)),
    dict(fresh=False),
])
def test_unfreeze_refuses(kw):
    bad = uread(HWV, T0, **kw)
    assert bad.problem
    with pytest.raises(ValueError, match="not clean"):
        uproof(HWV, bad)


def test_unfreeze_proof_rules():
    import dataclasses
    for hw in ({"ref": REF}, dict(HWV, ref="manual"), dict(HWV, order_id=12, client_id=None), dict(HWV, long_con_id=0)):
        with pytest.raises(ValueError, match="malformed"):
            uproof(hw)
    with pytest.raises(ValueError, match="different"):
        uproof(HWV, uread(None, T0), uread(None, T1))
    with pytest.raises(ValueError, match="30 s"):
        uproof(HWV, uread(HWV, T1), uread(HWV, T0))
    p = uproof(HWV)
    assert h.unfreeze_proof_problem(HWV, dataclasses.replace(p, gateway="x"), session=U_SESSION, after=U_AFTER)
    assert h.unfreeze_proof_problem(HWV, xproof(_lane("hold")), session=U_SESSION, after=U_AFTER)
    assert "open (X3a) proof" in h.clear_proof_problem(_lane("hold"), p)
    lane = dict(op.fresh_state(), status="cleared_no_send", record=_lane("hold")["record"])
    assert op.load(op.dump(lane))["status"] == "cleared_no_send"          # restore without sent_ever / perm_id


# --- options-risk round 3 (C3-1 .. C3-5, R-EX, X3a amended, Way 2), lead: binding ----------

def test_c3_1_terminal_unfilled_survives_the_midnight_reset():
    ev = completed_evidence()
    worked = dict(CLOSE_REC)
    assert h.close_unfilled_problem(_lane("open"), worked, ev) == ""
    assert h.close_unfilled_problem(_lane("open"), worked, completed_evidence(status="Filled", filled=1.0))
    assert h.close_unfilled_problem(_lane("open"), dict(worked, perm_id=None), ev)
    persisted = dict(worked, status="terminal_unfilled")
    assert h.close_record_problem(persisted) == ""
    t1 = "2026-12-09"                                                     # next session, completed orders wiped
    assert step([], close=persisted, session=t1).action == "send"
    for st in ("working", "terminal", "pending_send"):
        assert step([], close=dict(worked, status=st), session=t1).action == "hold"
    assert step([close_rb()], close=persisted, session=t1).action == "hold"   # visible at the broker
    assert step([], close=persisted, session=t1, positions=[]).action == "hold"
    assert step([], close=persisted, session=t1, journal=False).action == "hold"
    assert step([], close=dict(persisted, tries=6)).action == "exhausted"


def test_c3_1_close_filled_problem():
    lane = _lane("open")
    assert h.close_filled_problem(lane, CLOSE_REC, completed_evidence(status="Filled", filled=1.0)) == ""
    assert h.close_filled_problem(lane, CLOSE_REC, completed_evidence())
    assert h.close_filled_problem(lane, CLOSE_REC, completed_evidence(status="Filled", filled=1.0, perm=56))
    assert h.close_filled_problem(lane, CLOSE_REC, completed_evidence(status="Filled", filled=1.0, lmt=-0.35))


def test_c3_4_dedup_is_pairwise_and_keeps_the_positive_perm():
    t0, t1, t2 = close_rb(perm=0), close_rb(perm=55), close_rb(perm=66)
    for t in (t0, t1, t2):
        t.orderStatus = NS(permId=0, status="Submitted", filled=0.0)
    rec = dict(CLOSE_REC, perm_id=None)
    own = h.own_orders(_lane("open"), rec, [t0, t1, t2], in_account=YES, terminal=NO)
    assert own.mismatch
    own = h.own_orders(_lane("open"), rec, [t2, t1, t0], in_account=YES, terminal=NO)
    assert own.mismatch
    kept = h._dedup([t0, t1])
    assert kept == [t1]
    assert h._dedup([t1, t0]) == [t1]


@pytest.mark.parametrize("sf", [1.0, float("nan"), "0", True, None])
def test_c3_evidence_never_masks_orderstatus_filled_on_a_completed_row(sf):
    t = completed_trade()
    t.orderStatus.filled = sf
    e = h.close_evidence_from_trade(t, fresh=True, executions_since_record=0)
    assert step([], evidence=e).action == "hold"


@pytest.mark.parametrize("fills", [
    [fill(Contract(secType="OPT", conId=LONG), ref=REF, perm=42, side="BOT"),
     fill(Contract(secType="OPT", conId=LONG), ref=REF, perm=42, side="BOT")],          # 2 BUY on the long
    [fill(Contract(secType="OPT", conId=LONG), ref=REF, perm=42, side="SLD")],          # wrong side
    [fill(Contract(secType="OPT", conId=SHORT), ref=REF, perm=42, side="SLD", shares=2.0)],
    [fill(Contract(secType="OPT", conId=SHORT), ref=REF, perm=42, side="SLD", shares=float("nan"))],
    [fill(Contract(secType="OPT", conId=999), ref=REF, perm=42, side="BOT")],           # open identity, other conId
])
def test_r_ex_only_the_open_bags_own_bounded_leg_fills_are_excluded(fills):
    c_rows, f_rows = filled_open_rows()
    assert ccread(_lane("open"), T0, fills=f_rows[:0] + fills).problem
    assert ccread(_lane("open"), T0, fills=[]).problem == ""
    assert ccread(_lane("open"), T0,
                  fills=[fill(Contract(secType="BAG", conId=28812380), ref=REF, perm=42)] + f_rows).problem == ""


def test_x3a_amended_reads_after_record_same_session_and_positions_extras():
    held = _lane("hold")                                                  # record at 16:00Z, session 2026-12-08
    with pytest.raises(ValueError, match="after the record"):
        xproof(held, cread(held, "2026-12-08T15:50:00+00:00"), cread(held, "2026-12-08T15:51:00+00:00"),
               at="2026-12-08T15:52:00+00:00")
    for und in (D(-100), D(1), None, 0.0, True):
        assert cread(held, T0, und=und).problem
    assert cread(held, T0, positions=[pos(555, 1.0)]).problem               # another SMH option
    assert cread(held, T0, positions=[pos(555, 1.0, symbol=None)]).problem  # unreadable symbol
    assert cread(held, T0, positions=[pos(555, 1.0, symbol="QQQ")]).problem    # R4-3: any option, any symbol
    assert cread(held, T0, positions=[pos(555, 1.0, sec="STK", symbol="QQQ")]).problem == ""
    with pytest.raises(ValueError, match="runner lock"):
        xproof(held, lock=False)
    with pytest.raises(ValueError, match="Way 2"):
        xproof(held, evicted=8)
    with pytest.raises(ValueError, match="Way 2"):
        xproof(held, evicted=None)


LA, LB, LC = "2026-12-09T15:00:00+00:00", "2026-12-09T15:00:40+00:00", "2026-12-09T15:01:00+00:00"
ATTEST = {"owner": "josh", "attested_at": "2026-12-09T14:50:00+00:00", "statement_date": "2026-12-08",
          "finding": "no_trade"}


def mread(lane, at, **kw):
    kw.setdefault("und", D(0))
    und = kw.pop("und")
    args = dict(open_trades=(), completed=(), fills=(), positions=(), complete=None, fresh=True)
    args.update(kw)
    return h.manual_clear_read(lane, at=at, account=ACCT, fresh_connection=args["fresh"],
                               complete=ALL_OK if args["complete"] is None else args["complete"],
                               open_trades=list(args["open_trades"]), completed_trades=list(args["completed"]),
                               fills=list(args["fills"]), positions=list(args["positions"]),
                               underlying_unexplained=und)


def mproof(lane, r1=None, r2=None, *, at=LC, attestation=ATTEST, evicted=CID):
    return h.manual_clear_proof(lane, [r1 or mread(lane, LA), r2 or mread(lane, LB)], by="op", at=at,
                                gateway="up; m1", runner_lock_free=True, evicted_client_id=evicted,
                                attestation=attestation)


def test_x3a_no_positions_only_clear_in_a_later_session():
    held = _lane("hold")
    with pytest.raises(ValueError, match="same-NY-session only"):
        xproof(held, cread(held, LA), cread(held, LB), at=LC)
    m1, m2, m3 = "2026-12-09T04:59:40+00:00", "2026-12-09T05:00:20+00:00", "2026-12-09T05:01:00+00:00"
    with pytest.raises(ValueError, match="same-NY-session only"):         # straddles NY midnight
        xproof(held, cread(held, m1), cread(held, m2), at=m3)
    assert not hasattr(h.ClearProof, "later_session")


def test_owner_attested_manual_clear_no_trade_and_trade():
    held = _lane("hold")
    p = mproof(held)
    a = p.audit()
    assert a["clear_kind"] == "manual_attested" and a["attest_statement_date"] == "2026-12-08"
    done = op.operator_action(held, clear_no_send=p)
    assert done["status"] == "cleared_no_send" and done["status"] not in op.LIVE
    assert done["history"][-1]["attest_owner"] == "josh"
    with pytest.raises(ValueError):
        op.operator_action(done, approve=dict(done["history"][-1]))        # no replacement
    rec = op.operator_action(held, clear_no_send=mproof(held, attestation=dict(ATTEST, finding="trade")))
    assert rec["status"] == "manual_reconcile" and rec["status"] in op.LIVE   # stocks stay paused
    assert not op.stage_change_allowed(rec)
    assert op.load(op.dump(rec))["status"] == "manual_reconcile"
    with pytest.raises(ValueError, match="only a held"):
        op.operator_action(rec, clear_no_send=mproof(held))                # no tool exit


@pytest.mark.parametrize("kw", [
    dict(positions=[pos(555, 1.0, symbol="QQQ")]),                         # ANY option account-wide
    dict(positions=[pos(LONG, 1.0)]),
    dict(und=D(-100)),
    dict(open_trades=[trade(bag([(901, "BUY", 1), (902, "SELL", 1)], symbol="QQQ"),
                            Order(orderRef="manual", orderId=5, clientId=3, action="BUY", totalQuantity=1.0))]),
    dict(complete=dict(ALL_OK, completed_orders=False)),                   # every read must succeed
    dict(fresh=False),
])
def test_manual_clear_reads_are_necessary(kw):
    held = _lane("hold")
    with pytest.raises(ValueError, match="not clean"):
        mproof(held, mread(held, LA, **kw))


def test_manual_clear_attestation_and_session_rules():
    import dataclasses
    held = _lane("hold")
    for att in ({}, dict(ATTEST, finding="maybe"), dict(ATTEST, owner=" "), dict(ATTEST, statement_date="2026-12-09"),
                dict(ATTEST, attested_at="2026-12-09T16:00:00+00:00"), dict(ATTEST, extra="x"),
                dict(ATTEST, attested_at="yesterday")):
        with pytest.raises(ValueError):
            mproof(held, attestation=att)
    with pytest.raises(ValueError, match="after the record's session"):    # same session: use the API proof
        mproof(held, mread(held, T0), mread(held, T1), at=T2, attestation=dict(ATTEST, attested_at=T0))
    with pytest.raises(ValueError, match="Way 2"):
        mproof(held, evicted=3)
    p = mproof(held)
    assert h.clear_proof_problem(held, dataclasses.replace(p, attestation=dict(ATTEST, finding="trade")))
    assert h.clear_proof_problem(held, p) == ""
    assert "manual clear is for the open lane" in h.clear_proof_problem(_lane("open"), p, PCLOSE)
    with pytest.raises(ValueError, match="not a manual read"):             # API reads are not manual reads
        mproof(held, cread(held, LA), cread(held, LB))


def test_close_clear_only_in_the_close_session_and_way_2():
    lane = _lane("open")
    a, b, c = "2026-12-09T15:00:00+00:00", "2026-12-09T15:00:40+00:00", "2026-12-09T15:01:00+00:00"
    with pytest.raises(ValueError, match="same-NY-session only"):
        ccproof(lane, ccread(lane, a), ccread(lane, b), at=c)
    with pytest.raises(ValueError, match="Way 2"):
        h.close_clear_proof(lane, PCLOSE, [ccread(lane, T0), ccread(lane, T1)], by="josh", at=T2, gateway="up",
                            runner_lock_free=True, evicted_client_id=3, placed_at=None)
    with pytest.raises(ValueError, match="runner lock"):
        h.close_clear_proof(lane, PCLOSE, [ccread(lane, T0), ccread(lane, T1)], by="josh", at=T2, gateway="up",
                            runner_lock_free=False, evicted_client_id=CID, placed_at=None)
    assert ccread(lane, T0, positions=HELD + [pos(555, 1.0)]).problem    # extra SMH option
    assert ccread(lane, T0, und=D(-100)).problem


def test_unfreeze_way_2():
    with pytest.raises(ValueError, match="runner lock"):
        h.unfreeze_proof(HWV, [uread(HWV, T0), uread(HWV, T1)], by="josh", at=T2, gateway="up",
                         runner_lock_free=False, evicted_client_id=CID, session=U_SESSION, after=U_AFTER)
    with pytest.raises(ValueError, match="Way 2"):
        h.unfreeze_proof(HWV, [uread(HWV, T0), uread(HWV, T1)], by="josh", at=T2, gateway="up",
                         runner_lock_free=True, evicted_client_id=None, session=U_SESSION, after=U_AFTER)
    assert h.unfreeze_proof(None, [uread(None, T0), uread(None, T1)], by="josh", at=T2, gateway="up",
                            runner_lock_free=True, evicted_client_id=None, session=U_SESSION, after=U_AFTER)


# --- options risk round 4 (R4-1 .. R4-4 + tightenings) --------------------------------------

def test_r4_1_attestation_is_immutable_and_content_bound():
    held = _lane("hold")
    src = dict(ATTEST, finding="trade")
    p = mproof(held, attestation=src)
    assert h.manual_clear_problem(held, p) == ""
    src["finding"] = "no_trade"                                   # the caller's dict is not shared
    assert p.finding == "trade" and h.manual_clear_problem(held, p) == ""
    with pytest.raises(TypeError):
        p.attestation["finding"] = "no_trade"                     # read-only mapping
    object.__setattr__(p, "attestation", dict(ATTEST))            # swap in a no_trade dict
    assert h.manual_clear_problem(held, p)
    with pytest.raises(ValueError):
        op.operator_action(held, clear_no_send=p)
    q = mproof(held, attestation=dict(ATTEST, finding="trade"))
    object.__setattr__(q, "attestation", {"x": 1})
    object.__setattr__(q, "attestation", h.MappingProxyType(dict(ATTEST, finding="trade")))
    assert h.manual_clear_problem(held, q) == ""                  # same content: still the minted value


def test_r4_1_snapshot_is_by_content_for_every_container():
    held = _lane("hold")
    p = xproof(held)
    reads = list(p.reads)
    object.__setattr__(p, "reads", reads)                         # a mutable container in place
    assert not h._minted(p)                                        # noqa: SLF001


@pytest.mark.parametrize("status,perm", [("terminal_unfilled", None), ("working", None), ("terminal", None),
                                         ("pending_send", 55), ("cleared", 55)])
def test_r4_2_close_status_and_perm_id_agree(status, perm):
    bad = dict(CLOSE_REC, status=status, perm_id=perm)
    assert h.close_record_problem(bad)
    for st, pm in (("terminal_unfilled", 55), ("working", 55), ("terminal", 55), ("pending_send", None),
                   ("cleared", None)):
        assert h.close_record_problem(dict(CLOSE_REC, status=st, perm_id=pm)) == ""


@pytest.mark.parametrize("row", [pos(555, 1.0, symbol="SMH1"), pos(555, -2.0, symbol="NVDA"),
                                 pos(555, 1.0, sec="FOP", symbol="ES"), pos(555, 1.0, sec="BAG", symbol="QQQ"),
                                 pos(555, None, sec="STK", symbol="QQQ"), pos(555, float("nan"), sec="STK"),
                                 pos(555, float("nan"), symbol="NVDA")])
def test_r4_3_clear_reads_are_account_exact(row):
    held, lane = _lane("hold"), _lane("open")
    assert cread(held, T0, positions=[row]).problem
    assert ccread(lane, T0, positions=list(HELD) + [row]).problem
    assert mread(held, LA, positions=[row]).problem
    assert uread(HWV, T0, positions=[row]).problem
    other = pos(555, 1.0, account="U9", symbol="NVDA")              # another account: ignored
    assert cread(held, T0, positions=[other]).problem == ""


def test_r4_4_m9_freezes_on_manual_reconcile_and_frozen():
    for st in ("pending_send", "hold", "manual_reconcile"):
        assert op.m9_lane_freeze_reason({"status": st})
    for fz in (1, True, "1", 2, "yes"):
        assert op.m9_lane_freeze_reason({"status": "idle", "frozen": fz})
    for st in ("idle", "closed", "cleared_no_send", "not_sent_recheck_failed", "sent", "open"):
        assert op.m9_lane_freeze_reason({"status": st}) is None
        assert op.m9_lane_freeze_reason({"status": st, "frozen": 0}) is None


def test_r4_bag_level_open_execution_row_is_bounded():
    lane = _lane("open")
    c_rows, f_rows = filled_open_rows()
    one = fill(Contract(secType="BAG", conId=0), ref=REF, perm=42, side="BOT", shares=1.0)
    assert ccread(lane, T0, fills=f_rows + [one]).problem == ""
    for bad in ([one, one], [fill(Contract(secType="BAG", conId=0), ref=REF, perm=42, side="SLD")],
                [fill(Contract(secType="BAG", conId=0), ref=REF, perm=42, shares=2.0)]):
        assert ccread(lane, T0, fills=f_rows + bad).problem


def test_r4_earlier_close_shares_the_symmetric_fill_rule():
    lane = _lane("open")
    c_rows, _ = filled_open_rows()
    t = earlier_cancelled_close()
    t.orderStatus = NS(permId=0, status="Cancelled", filled=1.0)  # st.filled nonzero on a completed row
    assert ccread(lane, T0, completed=c_rows + [t]).problem
    t.orderStatus = NS(permId=0, status="Cancelled", filled=None)
    assert ccread(lane, T0, completed=c_rows + [t]).problem


def test_r4_all_exports_resolve():
    for n in h.__all__:
        assert hasattr(h, n), n
    for n in ("ManualClearProof", "manual_clear_proof", "close_clear_proof", "unfreeze_proof", "clear_read"):
        assert n in h.__all__


def test_unfreeze_audit_names_its_kind():
    assert uproof(HWV).audit()["clear_kind"] == "u1_unfreeze"
    assert xproof(_lane("hold")).audit()["clear_kind"] == "same_session_api_proven"


# --- placed close awaiting its permId bind (store ruling 3 Dec) -----------------------------

P0 = "2026-12-08T17:00:00+00:00"


def pstep(trades, *, placed_at=P0, now="2026-12-08T17:00:20+00:00", want_reprice=False, evidence=None):
    return h.close_ladder_step(_lane("open"), PCLOSE, trades, HELD, account=ACCT, session=SESSION, in_account=YES,
                               terminal=NO, want_close=True, want_reprice=want_reprice, journal_holds_pair=True,
                               evidence=evidence, placed_at=placed_at, now=now)


def test_placed_close_without_perm_only_waits_for_the_bind():
    rb = close_rb()
    for trades in ([], [rb]):
        for rp in (False, True):                                     # never cancel-replace, never resend
            s = pstep(trades, want_reprice=rp)
            assert (s.action, s.critical) == ("wait", False), s
        s = pstep(trades, now="2026-12-08T17:00:45+00:00")
        assert s.action == "wait"                                    # the bound is inclusive
        s = pstep(trades, now="2026-12-08T17:00:46+00:00", evidence=completed_evidence())
        assert (s.action, s.critical) == ("hold", True) and "45 s" in s.why
    for bad in (dict(now=None), dict(now="17:00"), dict(placed_at="x"), dict(now="2026-12-08T16:59:00+00:00")):
        s = pstep([], **bad)
        assert (s.action, s.critical) == ("hold", True)
    assert h.CLOSE_BIND_WAIT_S == 45 and 30 <= h.CLOSE_BIND_WAIT_S <= 60


def test_unplaced_pending_send_close_holds_and_visible_is_critical():
    assert pstep([], placed_at=None).action == "hold"
    s = pstep([close_rb()], placed_at=None, want_reprice=True)
    assert (s.action, s.critical) == ("hold", True)


def test_close_clear_audit_kind():
    lane = _lane("open")
    assert ccproof(lane).audit()["clear_kind"] == "close_clear_api_proven"


# --- lead Q1 (22:33): clearing a PLACED close (placeOrder returned, no permId) --------------

def test_placed_close_clear_needs_120_s_way2_and_its_own_kind():
    lane = _lane("open")
    ok_at = "2026-12-08T16:58:00+00:00"                              # T0 (17:00Z) - 120 s: exactly the bound
    p = ccproof(lane, placed_at=ok_at)
    assert h.close_clear_proof_problem(lane, PCLOSE, p, placed_at=ok_at) == ""
    a = p.audit()
    assert a["clear_kind"] == "close_clear_placed_api_proven" and a["close_placed_at"] == ok_at
    assert h.cleared_close_record(lane, PCLOSE, p, placed_at=ok_at)["status"] == "cleared"
    with pytest.raises(ValueError, match="120 s"):
        ccproof(lane, placed_at="2026-12-08T16:58:01+00:00")
    for bad in ("x", "2026-12-08T16:58:00", 5):
        with pytest.raises(ValueError):
            ccproof(lane, placed_at=bad)
    with pytest.raises(ValueError, match="runner lock"):
        ccproof(lane, placed_at=ok_at, lock=False)
    with pytest.raises(ValueError, match="Way 2"):
        ccproof(lane, placed_at=ok_at, evicted=None)
    # bound to the placement: the store must pass close_placed_at and it must match
    assert "different close_placed_at" in h.close_clear_proof_problem(lane, PCLOSE, p, placed_at=None)
    never = ccproof(lane)
    assert never.audit()["clear_kind"] == "close_clear_api_proven"
    assert "different close_placed_at" in h.close_clear_proof_problem(lane, PCLOSE, never, placed_at=ok_at)
    assert "must be given close_placed_at" in h.clear_proof_problem(lane, never, PCLOSE)
    with pytest.raises(ValueError):
        h.cleared_close_record(lane, PCLOSE, never, placed_at=ok_at)
    object.__setattr__(p, "placed_at", None)                        # in-place edit after minting
    assert h.close_clear_proof_problem(lane, PCLOSE, p, placed_at=None)


def test_placed_close_clear_is_same_session_only():
    lane = _lane("open")
    a, b, c = "2026-12-09T15:00:00+00:00", "2026-12-09T15:00:40+00:00", "2026-12-09T15:01:00+00:00"
    with pytest.raises(ValueError, match="same-NY-session only"):
        ccproof(lane, ccread(lane, a), ccread(lane, b), at=c, placed_at="2026-12-08T17:00:00+00:00")


# --- S-R4-2 (lead, binding): U1 is same-session API-only, else owner-attested -----------------

D2A, D2B, D2C = "2026-12-09T15:00:00+00:00", "2026-12-09T15:00:40+00:00", "2026-12-09T15:01:00+00:00"
U_ATTEST = {"owner": "josh", "attested_at": "2026-12-09T14:50:00+00:00", "statement_date": U_SESSION,
            "finding": "no_trade"}


def mu_read(hw, at, *, und=D(0), **kw):
    args = dict(open_trades=(), completed=(), fills=(), positions=())
    args.update(kw)
    return h.manual_unfreeze_read(hw, at=at, account=ACCT, fresh_connection=True, complete=ALL_OK,
                                  open_trades=list(args["open_trades"]), completed_trades=list(args["completed"]),
                                  fills=list(args["fills"]), positions=list(args["positions"]),
                                  underlying_unexplained=und)


def mu_proof(hw, r1=None, r2=None, *, at=D2C, attestation=U_ATTEST, session=U_SESSION, after=U_AFTER, evicted=CID):
    return h.manual_unfreeze_proof(hw, [r1 or mu_read(hw, D2A), r2 or mu_read(hw, D2B)], by="op", at=at,
                                   gateway="up; m1", runner_lock_free=True, evicted_client_id=evicted,
                                   attestation=attestation, session=session, after=after)


def test_sr4_2_api_unfreeze_needs_a_proven_same_session():
    p = uproof(HWV)
    assert h.unfreeze_proof_problem(HWV, p, session=U_SESSION, after=U_AFTER) == ""
    assert "must be given session" in h.unfreeze_proof_problem(HWV, p)
    later = "a later or unknown session needs the owner-attested manual unfreeze"
    assert h.unfreeze_proof_problem(HWV, p, session=None, after=None) == later      # unknown session
    assert h.unfreeze_proof_problem(HWV, p, session="2026-12-07", after=None) == later   # later session
    assert "after the recorded" in h.unfreeze_proof_problem(HWV, p, session=U_SESSION,
                                                            after="2026-12-08T17:00:01+00:00")
    for s_, a_ in (("2026-12-8", None), ("2026-12-05x", None), (U_SESSION, "16:00"), (U_SESSION, 5)):
        assert h.unfreeze_proof_problem(HWV, p, session=s_, after=a_)
    with pytest.raises(ValueError, match="manual unfreeze"):               # Day 2 after the midnight reset
        uproof(HWV, uread(HWV, D2A), uread(HWV, D2B), at=D2C)
    with pytest.raises(ValueError, match="manual unfreeze"):
        uproof(None, uread(None, T0), uread(None, T1), session=None, after=None)


@pytest.mark.parametrize("hw,session,after", [(HWV, U_SESSION, U_AFTER), (HWV, None, None), (None, None, None),
                                              (dict(HWV, ref=None, order_id=None, client_id=None), None, None)])
def test_sr4_2_manual_unfreeze_later_or_unknown_session(hw, session, after):
    att = U_ATTEST if session else dict(U_ATTEST, statement_date="2026-12-07")    # any day if unknown
    p = mu_proof(hw, attestation=att, session=session, after=after)
    a = p.audit()
    assert a["clear_kind"] == "u1_manual_attested" and a["attest_owner"] == "josh" and p.finding == "no_trade"
    assert h.unfreeze_proof_problem(hw, p, session=session, after=after) == ""
    t = mu_proof(hw, attestation=dict(att, finding="trade"), session=session, after=after)
    assert t.finding == "trade"


def test_sr4_2_manual_unfreeze_rules():
    with pytest.raises(ValueError, match="proven probe session"):
        mu_proof(HWV, attestation=dict(U_ATTEST, statement_date="2026-12-07"))
    with pytest.raises(ValueError, match="strictly after"):
        mu_proof(HWV, attestation=dict(U_ATTEST, statement_date="2026-12-10"), session=None, after=None)
    with pytest.raises(ValueError, match="not clean"):
        mu_proof(HWV, mu_read(HWV, D2A, und=D(-100)))
    with pytest.raises(ValueError, match="not clean"):
        mu_proof(HWV, mu_read(HWV, D2A, positions=[pos(555, 1.0, symbol="SMH1")]))
    with pytest.raises(ValueError, match="unfreeze_manual read"):
        mu_proof(HWV, uread(HWV, D2A), uread(HWV, D2B))                    # API reads lack the STK check
    with pytest.raises(ValueError, match="one NY day"):
        mu_proof(HWV, mu_read(HWV, "2026-12-09T04:59:40+00:00"), mu_read(HWV, "2026-12-09T05:00:20+00:00"),
                 at="2026-12-09T05:01:00+00:00", attestation=dict(U_ATTEST, attested_at="2026-12-09T04:00:00+00:00"))
    with pytest.raises(ValueError, match="Way 2"):
        mu_proof(HWV, evicted=None)
    with pytest.raises(ValueError, match="finding"):
        mu_proof(HWV, attestation=dict(U_ATTEST, finding="maybe"))
    with pytest.raises(ValueError, match="attestation time"):
        mu_proof(HWV, attestation=dict(U_ATTEST, attested_at="2026-12-09T15:02:00+00:00"))
    p = mu_proof(HWV, attestation=dict(U_ATTEST, finding="trade"))
    with pytest.raises(TypeError):
        p.attestation["finding"] = "no_trade"
    object.__setattr__(p, "attestation", dict(U_ATTEST))                  # flip trade -> no_trade
    assert h.unfreeze_proof_problem(HWV, p, session=U_SESSION, after=U_AFTER)
    api = uproof(HWV)
    assert "ManualUnfreezeProof" in h.manual_unfreeze_problem(HWV, api, session=U_SESSION, after=U_AFTER)


# --- S-R4-2 follow-up: lead 14:50 UTC lower bound + review H1/H2 --------------------------

def test_sr4_2b_unknown_session_lower_bound_from_the_frozen_evidence():
    ev_at = "2026-12-08T16:00:00+00:00"                                   # earliest frozen-evidence timestamp
    for early in ("2026-12-07", "2026-12-04"):                            # before the hold existed
        with pytest.raises(ValueError, match="earlier than"):
            mu_proof(HWV, attestation=dict(U_ATTEST, statement_date=early), session=None, after=ev_at)
    p = mu_proof(HWV, attestation=dict(U_ATTEST, statement_date="2026-12-08"), session=None, after=ev_at)
    assert p.audit()["u1_bound"] == "after_lower_bound" and p.audit()["u1_after"] == ev_at
    q = mu_proof(HWV, attestation=dict(U_ATTEST, statement_date="2026-12-07"), session=None, after=None)
    assert q.audit()["u1_bound"] == "session_unknown_no_lower_bound"
    assert mu_proof(HWV).audit()["u1_bound"] == "session"
    # the proof is bound to the session / after it was built for
    assert h.unfreeze_proof_problem(HWV, q, session=None, after=ev_at)
    assert h.unfreeze_proof_problem(HWV, p, session=None, after=None)


def test_sr4_2b_after_is_enforced_without_a_session():
    late = "2026-12-09T15:00:20+00:00"                                     # after read 1 (15:00:00)
    with pytest.raises(ValueError, match="after the recorded"):
        mu_proof(HWV, attestation=dict(U_ATTEST, statement_date="2026-12-08"), session=None, after=late)


def test_sr4_2b_statement_must_be_strictly_before_the_read_day():
    same = ("2026-12-08T15:00:00+00:00", "2026-12-08T15:00:40+00:00", "2026-12-08T15:01:00+00:00")
    att = dict(U_ATTEST, attested_at="2026-12-08T14:50:00+00:00")
    with pytest.raises(ValueError, match="strictly after"):                # same day: unknown session
        mu_proof(HWV, mu_read(HWV, same[0]), mu_read(HWV, same[1]), at=same[2], attestation=att,
                 session=None, after=None)
    with pytest.raises(ValueError, match="strictly after"):                # same day: known session (use API U1)
        mu_proof(HWV, mu_read(HWV, same[0]), mu_read(HWV, same[1]), at=same[2], attestation=att,
                 after="2026-12-08T14:00:00+00:00")


@pytest.mark.parametrize("sec", ["BAG", "OPT", "FOP", "", None])
def test_sr4_2b_unfreeze_reads_refuse_any_working_non_stk_order(sec):
    c = NS(secType=sec, conId=777, comboLegs=[]) if sec is not None else NS(conId=777, comboLegs=[])
    row = trade(c, Order(orderRef="", orderId=0, clientId=0, action="BUY", totalQuantity=1.0))
    assert uread(None, T0, open_trades=[row]).problem
    assert mu_read(None, D2A, open_trades=[row]).problem
    stk = trade(Contract(secType="STK", conId=999), Order(orderRef="", orderId=0, clientId=0))
    assert uread(None, T0, open_trades=[stk]).problem == ""
