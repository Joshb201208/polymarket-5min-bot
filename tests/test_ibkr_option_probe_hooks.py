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


def test_sent_working_open_bag_is_explained():
    lane = _lane("sent")
    assert explain(lane, [], [trade(bag(OPEN_LEGS), order())]) is None
    assert explain(lane, [], []) is None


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
    assert explain(_lane("sent"), [], [single]) == "a working non-probe option order"
    foreign = trade(bag(OPEN_LEGS), order(ref="josh-tws-1", perm=99))
    assert explain(_lane("sent"), [], [foreign]) is not None


def test_stock_and_terminal_and_other_account_rows_ignored():
    stk = trade(Contract(secType="STK", symbol="SMH", conId=UND), order(ref="sa-stk"))
    done = trade(bag(OPEN_LEGS), order(ref="x", perm=7))
    other = trade(bag(OPEN_LEGS), order(ref="y", perm=8))
    other.order.account = "U9"
    assert explain(_lane("sent"), [], [stk, done, other], terminal=lambda t: t is done) is None


def test_open_held_and_close_bag():
    lane = _lane("open")
    close = trade(bag(CLOSE_LEGS), order(ref="sa-opt-close-1", perm=55, lmt=-0.40))
    assert explain(lane, HELD, []) is None
    assert explain(lane, HELD, [close], close_refs=frozenset({"sa-opt-close-1"})) is None
    assert explain(lane, HELD, [close]) is not None                                   # unrecorded close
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
