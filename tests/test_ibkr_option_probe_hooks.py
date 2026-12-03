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


def pos(con, q, sec="OPT", account=ACCT):
    return NS(account=account, contract=NS(secType=sec, conId=con), position=q)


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


# --- lifecycle identity and the close ladder (lead ruling 3 Dec 21:33 (3)) ----------------

CLOSE_REC = {"ref": "sa-oprobe-close-1", "order_id": 31, "perm_id": 55, "limit": "-0.40", "prev_limit": None,
             "status": "working", "tries": 1, "session": "2026-12-08"}
YES, NO = (lambda o: True), (lambda o: False)


def readback(legs, *, ref, oid, perm, lmt):
    """A working BAG as ib_async rebuilds it after a restart / reqAllOpenOrders: the
    semantic fields as sent plus broker-filled fields that a default-diff would reject."""
    c, o = bag(legs), order(ref=ref, perm=perm, lmt=lmt)
    o.orderId = oid
    for k, v in {"auxPrice": 0.0, "openClose": "", "clearingIntent": "IB", "filledQuantity": 0.0,
                 "deltaNeutralOrderType": "None", "dontUseAutoPriceForHedge": True}.items():
        setattr(o, k, v)
    c.conId = 28812380
    for cl in c.comboLegs:
        cl.openClose = 0
    assert h.shape_violations(c, o)          # the strict send-time shape would NOT match it
    return trade(c, o)


def close_rb(**kw):
    args = dict(ref=CLOSE_REC["ref"], oid=31, perm=55, lmt=-0.40)
    args.update(kw)
    return readback(CLOSE_LEGS, **args)


SESSION = "2026-12-08"
CANCELLED = h.CloseEvidence(order_id=31, perm_id=55, status="Cancelled", filled=0.0, fresh=True,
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


def test_restart_close_reprice_within_six_try_cap_counts_records():
    rb = close_rb()
    for tries in range(h.CLOSE_TRIES_PER_SESSION):
        s = step([rb], tries=tries, want_reprice=True)
        assert (s.action, s.order_id) == ("replace", 31)
    assert step([rb], tries=6, want_reprice=True).action == "exhausted"
    assert step([], tries=6, evidence=CANCELLED).action == "exhausted"
    assert step([], tries=6, evidence=CANCELLED, session="2026-12-09").action == "send"   # new session
    assert step([], evidence=CANCELLED).action == "send"
    assert step([], close=None).action == "send"
    assert step([], tries=True).action == "hold"


def test_sent_but_not_yet_visible_close_is_hold():
    assert step([]).action == "hold"                                     # L1: absence proves nothing
    assert step([], close=dict(CLOSE_REC, status="pending_send", perm_id=None)).action == "hold"


@pytest.mark.parametrize("ev", [
    None,
    h.CloseEvidence(31, 55, "Filled", 1.0, True, 2),                     # Filled, lane not yet closed
    h.CloseEvidence(31, 55, "Cancelled", 0.0, False, 0),                 # not fresh
    h.CloseEvidence(31, 56, "Cancelled", 0.0, True, 0),                  # another permId
    h.CloseEvidence(32, 55, "Cancelled", 0.0, True, 0),                  # another orderId
    h.CloseEvidence(31, 55, "PendingCancel", 0.0, True, 0),
    h.CloseEvidence(31, 55, "", 0.0, True, 0),
    h.CloseEvidence(31, 55, "Cancelled", 1.0, True, 0),                  # partial fill then cancel
    h.CloseEvidence(31, 55, "Cancelled", None, True, 0),                 # missing fill
    h.CloseEvidence(31, 55, "Cancelled", float("nan"), True, 0),
    h.CloseEvidence(31, 55, "Cancelled", 1.7976931348623157e308, True, 0),
    h.CloseEvidence(31, 55, "Cancelled", "0", True, 0),
    h.CloseEvidence(31, 55, "Cancelled", False, True, 0),
    h.CloseEvidence(31, 55, "Cancelled", 0.0, True, 1),                  # a leg execution since the record
    h.CloseEvidence(31, 55, "Cancelled", 0.0, True, None),
    h.CloseEvidence(31, 55, "Cancelled", 0.0, 1, 0),
])
def test_recorded_close_not_proven_unfilled_is_hold(ev):
    assert step([], evidence=ev).action == "hold"


def test_filled_close_with_lagging_positions_never_sends_a_second_close():
    filled = h.CloseEvidence(31, 55, "Filled", 1.0, True, 2)
    assert step([], evidence=filled).action == "hold"                    # positions still show +1/-1
    assert step([], evidence=filled, positions=[]).action == "hold"


def test_resend_needs_journal_and_fresh_positions_pair():
    for st in ("Cancelled", "ApiCancelled", "Inactive"):
        ev = h.CloseEvidence(31, 55, st, 0, True, 0)
        assert step([], evidence=ev).action == "send"
        assert step([], evidence=ev, journal=False).action == "hold"
        assert step([], evidence=ev, positions=[pos(LONG, 1.0)]).action == "hold"
        assert step([], evidence=ev, positions=[]).action == "hold"
    assert step([], close=None, journal=1).action == "hold"
    assert step([], close=None, positions=[pos(LONG, 1.0), pos(SHORT, -1.0), pos(999, 1.0)]).action == "hold"


def test_reprice_is_a_recorded_transition_old_or_new_limit_only():
    repriced = dict(CLOSE_REC, limit="-0.30", prev_limit="-0.40", tries=2)
    assert step([close_rb(lmt=-0.40)], close=repriced).action == "wait"   # modify not yet acked
    assert step([close_rb(lmt=-0.30)], close=repriced).action == "wait"
    assert step([close_rb(lmt=-0.20)], close=repriced).action == "hold"   # unrecorded limit
    assert step([close_rb(lmt=-0.30)]).action == "hold"                   # no recorded reprice


def test_readback_routing_and_session_semantics_checked():
    for mutate in (lambda t: setattr(t.order, "outsideRth", True),
                   lambda t: setattr(t.contract, "symbol", "NVDA"),
                   lambda t: setattr(t.contract, "exchange", "CBOE"),
                   lambda t: setattr(t.contract.comboLegs[0], "exchange", "CBOE"),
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
    assert step([rb], lane=lane).action == "wait"                          # no close while not open


@pytest.mark.parametrize("bad", [
    dict(lmt=-0.35),                     # limit differs from the close record
    dict(perm=56),                       # our ref, another permId
    dict(perm=0, oid=0),                 # our ref, no positive id
    dict(ref="sa-something-else"),       # our ids, another ref
])
def test_close_identity_or_semantic_mismatch_is_hold(bad):
    s = step([close_rb(**bad)])
    assert s.action == "hold"


def test_close_semantic_leg_or_qty_mismatch_is_hold():
    rb = close_rb()
    rb.contract.comboLegs[0].action = "BUY"
    assert step([rb]).action == "hold"
    rb = close_rb()
    rb.order.totalQuantity = 2.0
    assert step([rb]).action == "hold"
    rb = close_rb()
    rb.order.tif = "GTC"
    assert step([rb]).action == "hold"


def test_open_identity_mismatch_is_hold():
    lane = _lane("sent")
    assert h.own_orders(lane, None, [readback(OPEN_LEGS, ref=REF, oid=12, perm=43, lmt=1.80)],
                        in_account=YES, terminal=NO).mismatch
    assert h.own_orders(lane, None, [readback(OPEN_LEGS, ref=REF, oid=12, perm=42, lmt=1.85)],
                        in_account=YES, terminal=NO).mismatch


def test_foreign_or_duplicate_working_option_order_blocks_the_ladder():
    foreign = readback(CLOSE_LEGS, ref="josh-tws", oid=900, perm=901, lmt=-0.40)
    assert step([foreign]).action == "hold"
    assert step([close_rb(), close_rb()]).action == "hold"
    assert step([close_rb()], lane=_lane("hold")).action == "wait"
    assert step([], tries=True).action == "hold"


@pytest.mark.parametrize("rec_session", [None, "", 20261208, "2026-12-8", "2026-12-09", "2026-12-08 ", "20261208"])
def test_try_cap_not_bypassable_by_a_malformed_or_future_record_session(rec_session):
    rec = dict(CLOSE_REC, session=rec_session, tries=6)
    assert step([], close=rec, evidence=CANCELLED).action == "hold"
    assert step([close_rb()], close=rec, want_reprice=True).action == "hold"


@pytest.mark.parametrize("session", [None, "", 20261208, "2026-12-8", "2026-13-01"])
def test_malformed_caller_session_is_hold(session):
    assert step([], close=None, session=session).action == "hold"


def test_earlier_record_session_resets_the_cap():
    rec = dict(CLOSE_REC, session="2026-12-07", tries=6)     # Monday before
    assert step([], close=rec, evidence=CANCELLED).action == "send"


@pytest.mark.parametrize("bad", [
    dict(ref=""), dict(ref=None), dict(order_id=0), dict(order_id=True), dict(order_id="31"), dict(perm_id=-1),
    dict(perm_id=1.0), dict(limit=-0.40), dict(limit="0.10"), dict(limit="-0.405"), dict(limit="nan"), dict(limit="-0.4e0"), dict(limit=" -0.40"),
    dict(limit="-0.4"), dict(limit="-0.40\n"),
    dict(prev_limit="0.05"), dict(prev_limit=-0.4), dict(status="filled"), dict(status=None), dict(tries=7),
    dict(tries=-1), dict(tries=1.0), dict(tries=True), dict(session="2026-12-05"),   # a Saturday
])
def test_malformed_close_record_field_is_hold(bad):
    rec = dict(CLOSE_REC, **bad)
    assert h.close_record_problem(rec)
    assert step([close_rb()], close=rec).action == "hold"
    assert step([], close=rec, evidence=CANCELLED).action == "hold"


def test_close_record_extra_or_missing_key_is_hold():
    assert step([], close=dict(CLOSE_REC, extra=1), evidence=CANCELLED).action == "hold"
    rec = dict(CLOSE_REC)
    del rec["prev_limit"]
    assert step([], close=rec, evidence=CANCELLED).action == "hold"
    assert h.close_record_problem(CLOSE_REC) == ""
