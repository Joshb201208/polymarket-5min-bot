"""FakeIbkr behaves as the TWS API docs say (see tests/fakes/ibkr.py for sources).
Synthetic contracts, round prices, synthetic account id."""

from __future__ import annotations

import asyncio
import math
from datetime import date

import pytest

from stock_agent.ibkr.ib_types import UNSET_DOUBLE, Contract, ExecutionFilter, Order, is_unset
from tests.fakes.clock import SimClock
from tests.fakes.ibkr import FakeGateway, FakeIbkr, IbkrBehaviour, bag, limit_order, stop_order

EXP = date(2026, 12, 18)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def gw():
    clock = SimClock.at_et(2026, 11, 23, 10, 0)  # Monday, open
    g = FakeGateway(clock, cash=10_000.0)
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    for k in (45, 50, 55):
        for r in ("C", "P"):
            g.add_option("AAA", EXP, k, r)
    return g


def connect(gw, client_id=17, **kw):
    ib = FakeIbkr(gw)
    run(ib.connectAsync("127.0.0.1", 4001, clientId=client_id, **kw))
    return ib


def test_connect_sends_farm_notices_and_refuses_duplicate_client_id(gw):
    ib = connect(gw)
    assert [c for _, c, _ in ib.errors] == [2104, 2106, 2158]
    other = FakeIbkr(gw)
    with pytest.raises(ConnectionError):
        run(other.connectAsync(clientId=17))
    assert other.errors[-1][1] == 326
    gw.accepting_connections = False
    with pytest.raises(ConnectionRefusedError):
        run(FakeIbkr(gw).connectAsync(clientId=18))


def test_singapore_entity_rows(gw):
    ib = connect(gw)
    rows = {(r.tag, r.currency): r.value for r in run(ib.accountSummaryAsync())}
    assert ("SettledCash", "USD") not in rows
    assert rows[("DayTradesRemaining", "")] == "-1"
    assert rows[("NetLiquidation", "USD")] == "10000.00"
    assert rows[("$LEDGER-CashBalance", "BASE")] == "10000.00"  # prefix setting on (C4.2.1)
    assert all(isinstance(v, str) for v in rows.values())


def test_us_entity_has_settled_cash_and_day_trade_count():
    clock = SimClock.at_et(2026, 11, 23, 10, 0)
    g = FakeGateway(clock, behaviour=IbkrBehaviour(entity="IBLLC"))
    ib = connect(g)
    rows = {r.tag: r.value for r in run(ib.accountSummaryAsync())}
    assert rows["SettledCash"] == "10000.00" and rows["DayTradesRemaining"] == "3"


def test_qualify_fills_conid_and_reports_unknown_and_ambiguous(gw):
    ib = connect(gw)
    ok, unknown, ambiguous = run(ib.qualifyContractsAsync(
        Contract(secType="STK", symbol="AAA", exchange="SMART", currency="USD"),
        Contract(secType="STK", symbol="ZZZ", exchange="SMART", currency="USD"),
        Contract(secType="OPT", symbol="AAA", lastTradeDateOrContractMonth="20261218", strike=50.0),
    ))
    assert ok.conId == gw.stock("AAA").conId
    assert unknown is None and ambiguous is None
    assert [c for _, c, _ in ib.errors[-2:]] == [200, 200]
    got = run(ib.qualifyContractsAsync(
        Contract(secType="OPT", symbol="AAA", lastTradeDateOrContractMonth="20261218", strike=50.0),
        returnAll=True))
    assert len(got[0]) == 2


def test_order_ack_is_deferred_then_permid_and_duplicate_statuses(gw):
    ib = connect(gw)
    seen = []
    ib.orderStatusEvent += lambda t: seen.append((t.orderStatus.status, t.orderStatus.permId))
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 10, 49.00, ref="c-1"))
    assert tr.orderStatus.status == "PendingSubmit" and tr.order.permId == 0
    run(ib.reqCurrentTimeAsync())  # any round trip pumps the gateway
    assert tr.orderStatus.status == "Submitted" and tr.order.permId > 0
    assert seen == [("Submitted", tr.order.permId)] * 2


def test_marketable_limit_fills_with_execution_then_commission(gw):
    ib = connect(gw)
    order_of_events = []
    ib.execDetailsEvent += lambda t, f: order_of_events.append("exec")
    ib.commissionReportEvent += lambda t, f, r: order_of_events.append(("comm", r.commission))
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 10, 50.05, ref="c-2"))
    gw.pump()
    assert tr.orderStatus.status == "Filled" and tr.orderStatus.avgFillPrice == 50.01
    ex = tr.fills[0].execution
    assert ex.side == "BOT" and ex.orderRef == "c-2" and ex.permId == tr.order.permId
    assert order_of_events[0] == "exec" and order_of_events[-1] == ("comm", pytest.approx(1.09))
    assert gw.position(gw.stock("AAA")) == 10
    assert tr.fills[0].commissionReport.realizedPNL == UNSET_DOUBLE  # opening trade


def test_partial_fill_then_cancel_keeps_filled_qty(gw):
    ib = connect(gw)
    gw.script_partial_fills("c-3", [4])
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 10, 50.05, ref="c-3"))
    gw.pump()
    gw.partial_scripts["c-3"] = [0]  # no more liquidity
    ib.cancelOrder(tr.order)
    ib.trades()
    assert tr.orderStatus.status == "Cancelled" and tr.orderStatus.filled == 4
    assert 202 in [c for _, c, _ in ib.errors]


def test_modify_keeps_ids_and_error_codes(gw):
    ib = connect(gw)
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 10, 49.00, ref="c-4"))
    gw.pump()
    perm = tr.order.permId
    mod = limit_order("BUY", 10, 49.50, ref="c-4")
    mod.orderId = tr.order.orderId
    tr2 = ib.placeOrder(gw.stock("AAA"), mod)
    assert tr2 is tr and tr.order.lmtPrice == 49.50 and tr.order.permId == perm
    bad = Order(orderId=tr.order.orderId, action="SELL", totalQuantity=10, orderType="LMT", lmtPrice=49.5)
    ib.placeOrder(gw.stock("AAA"), bad)
    assert ib.errors[-1][1] == 105
    mod.lmtPrice = 50.05
    ib.placeOrder(gw.stock("AAA"), mod)
    assert tr.orderStatus.status == "Filled"
    ib.placeOrder(gw.stock("AAA"), mod)
    assert ib.errors[-1][1] == 104
    ib.cancelOrder(tr.order)
    assert ib.errors[-1][1] == 10148
    ib.cancelOrder(Order(orderId=999))
    assert ib.errors[-1][1] == 135


def test_cancel_twice_is_161_and_reused_id_is_103(gw):
    ib = connect(gw)
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 40.00, ref="c-5"))
    gw.pump()
    ib.cancelOrder(tr.order)
    ib.cancelOrder(tr.order)
    assert ib.errors[-1][1] == 161
    high = limit_order("BUY", 1, 40.00, ref="c-6")
    high.orderId = tr.order.orderId + 10
    ib.placeOrder(gw.stock("AAA"), high)
    stale = limit_order("BUY", 1, 40.00, ref="c-7")
    stale.orderId = tr.order.orderId + 5  # unused, but below the highest id used
    ib.placeOrder(gw.stock("AAA"), stale)
    assert ib.errors[-1][1] == 103


def test_fractional_zero_and_tick_rejections(gw):
    ib = connect(gw)
    ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 0.5, 50.0, ref="f"))
    assert ib.errors[-1][1] == 10243
    ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 0, 50.0, ref="z"))
    assert ib.errors[-1][1] == 434
    ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 50.001, ref="t"))
    assert ib.errors[-1][1] == 110


def test_stop_is_held_then_triggers(gw):
    ib = connect(gw)
    gw.seed_position(gw.stock("AAA"), 10, 50.0)
    tr = ib.placeOrder(gw.stock("AAA"), stop_order("SELL", 10, 48.00, ref="s-1"))
    gw.pump()
    assert tr.orderStatus.status == "PreSubmitted"
    gw.price(gw.stock("AAA"), 47.90, 47.95)
    ib.trades()
    assert tr.orderStatus.status == "Filled" and tr.orderStatus.avgFillPrice == 47.90


def test_day_order_expires_at_close_gtc_survives_until_corporate_action(gw):
    ib = connect(gw)
    day = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 40.00, ref="d"))
    gtc = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 40.00, ref="g", tif="GTC"))
    gw.pump()
    gw.clock.set_et(2026, 11, 24, 10, 0)
    ib.trades()
    assert day.orderStatus.status == "Cancelled" and gtc.orderStatus.status == "Submitted"
    gw.cancel_gtc_for("AAA")
    ib.trades()
    assert gtc.orderStatus.status == "Cancelled"


def _credit_put_spread(gw):
    short = gw.option("AAA", EXP, 50, "P")
    long_ = gw.option("AAA", EXP, 45, "P")
    gw.price(short, 2.00, 2.10)
    gw.price(long_, 0.80, 0.90)
    return short, long_, bag("AAA", [(short, 1, "SELL"), (long_, 1, "BUY")])


def test_bag_credit_is_negative_buy_and_reports_per_leg(gw):
    ib = connect(gw)
    short, long_, combo = _credit_put_spread(gw)
    # natural to buy the combo: -2.00 + 0.90 = -1.10 (a credit of 1.10)
    tr = ib.placeOrder(combo, limit_order("BUY", 1, -1.05, ref="cs-1"))
    gw.pump()
    assert tr.orderStatus.status == "Filled" and tr.orderStatus.avgFillPrice == pytest.approx(-1.10)
    legs = [f for f in tr.fills if f.contract.secType == "OPT"]
    parent = [f for f in tr.fills if f.contract.secType == "BAG"]
    assert sorted((f.execution.side, f.execution.price) for f in legs) == [("BOT", 0.90), ("SLD", 2.00)]
    assert len(parent) == 1 and parent[0].commissionReport.commission == UNSET_DOUBLE
    assert [f.commissionReport.commission for f in legs] == [pytest.approx(1.09)] * 2  # $1 min + GST
    assert gw.position(short) == -1 and gw.position(long_) == 1
    assert gw.cash["USD"] == pytest.approx(10_000 + 110 - 2.18)


def test_bag_debit_at_negative_price_is_riskless_rejection(gw):
    ib = connect(gw)
    short, long_, _ = _credit_put_spread(gw)
    debit = bag("AAA", [(short, 1, "BUY"), (long_, 1, "SELL")])  # long put spread: a debit
    tr = ib.placeOrder(debit, limit_order("BUY", 1, -0.50, ref="bad"))
    assert ib.errors[-1][1] == 201 and "Riskless" in ib.errors[-1][2]
    assert tr.orderStatus.status == "Cancelled"


def test_restart_same_client_recovers_open_orders_and_todays_fills(gw):
    ib = connect(gw)
    ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 2, 50.05, ref="r-1"))
    rest = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 2, 40.00, ref="r-2", tif="GTC"))
    gw.pump()
    gw.restart()
    assert not ib.isConnected()
    ib2 = connect(gw)
    assert [t.order.orderRef for t in ib2.openTrades()] == ["r-2"]
    assert [f.execution.orderRef for f in ib2.fills()] == ["r-1"]
    nxt = ib2.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 40.00, ref="r-3"))
    assert nxt.order.orderId > rest.order.orderId


def test_executions_are_only_reserved_since_midnight(gw):
    ib = connect(gw)
    ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 2, 50.05, ref="m-1"))
    gw.pump()
    gw.clock.set_et(2026, 11, 24, 9, 0)
    gw.restart()
    ib2 = connect(gw)
    assert run(ib2.reqExecutionsAsync(ExecutionFilter())) == [] and ib2.fills() == []
    assert gw.position(gw.stock("AAA")) == 2


def test_execution_correction_keeps_prefix(gw):
    ib = connect(gw)
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 2, 50.05, ref="x-1"))
    gw.pump()
    first = tr.fills[0].execution.execId
    fixed = gw.correct_execution(first, price=50.00)
    assert fixed.execution.execId.rsplit(".", 1)[0] == first.rsplit(".", 1)[0]
    assert fixed.execution.execId != first and len(tr.fills) == 2


def test_market_data_types_and_entitlements(gw):
    opt = gw.option("AAA", EXP, 50, "C")
    gw.price(opt, 1.00, 1.10)
    gw.set_greeks(opt, impliedVol=0.3, delta=0.5, undPrice=50.0)
    gw.clock.advance(minutes=20)
    gw.price(opt, 2.00, 2.10)
    gw.behaviour.opra_realtime = False
    ib = connect(gw)
    t = run(ib.reqTickersAsync(opt))[0]
    assert ib.errors[-1][1] == 354 and math.isnan(t.bid)
    ib.reqMarketDataType(3)
    t = run(ib.reqTickersAsync(opt))[0]
    assert t.marketDataType == 3 and t.bid == 1.00  # the 15-minute-old quote
    gw.behaviour.opra_realtime = True
    t = run(ib.reqTickersAsync(opt))[0]
    assert t.marketDataType == 1 and t.bid == 2.00 and t.modelGreeks.delta == 0.5


def test_xsp_is_cash_settled_and_never_assigned_early():
    clock = SimClock.at_et(2026, 12, 18, 15, 0)
    g = FakeGateway(clock)
    g.add_index("XSP")
    g.price(g.stock("XSP"), 599.9, 600.1)
    put = g.add_option("XSP", date(2026, 12, 18), 605, "P")
    g.seed_position(put, -1, 6.0)
    with pytest.raises(ValueError):
        g.assign(put, 1)
    clock.set_et(2026, 12, 18, 16, 30)
    assert g.position(put) == 0 and g.position(g.stock("XSP")) == 0
    assert g.cash["USD"] == pytest.approx(10_000 - 500)


def test_exercise_takes_effect_at_next_open_with_no_execution(gw):
    ib = connect(gw)
    call = gw.option("AAA", EXP, 45, "C")
    gw.seed_position(call, 1, 5.0)
    ib.exerciseOptions(call, 1, 1, gw.account, 0)
    assert gw.position(call) == 1
    gw.clock.set_et(2026, 11, 24, 9, 31)
    assert gw.position(call) == 0 and gw.position(gw.stock("AAA")) == 100
    assert gw.executions == []


def test_what_if_never_places(gw):
    ib = connect(gw)
    _, _, combo = _credit_put_spread(gw)
    st = run(ib.whatIfOrderAsync(combo, limit_order("BUY", 1, -1.05)))
    assert float(st.initMarginChange) > 0 and st.maxCommission == UNSET_DOUBLE
    assert gw.orders == {} and gw.positions == {}


def test_historical_pacing_and_message_rate(gw):
    ib = connect(gw)
    stk = gw.stock("AAA")
    run(ib.reqHistoricalDataAsync(stk, "", "1 Y", "1 day", "TRADES", True))
    run(ib.reqHistoricalDataAsync(stk, "", "1 Y", "1 day", "TRADES", True))
    assert ib.errors[-1][1] == 162
    gw.behaviour.message_rate_limit = 50
    with pytest.raises(ConnectionError):
        for _ in range(60):
            ib.managedAccounts()
    assert 100 in [c for _, c, _ in ib.errors] and not ib.isConnected()


def test_manual_trades_are_foreign_and_visible(gw):
    ib = connect(gw)
    fl = gw.manual_trade(gw.stock("AAA"), "BUY", 5, 50.0)
    assert fl.execution.permId == 0 and fl.execution.clientId == 0 and fl.execution.orderRef == ""
    gw.manual_order(gw.stock("AAA"), limit_order("SELL", 5, 60.0, tif="GTC"))
    assert [t.order.clientId for t in run(ib.reqAllOpenOrdersAsync())] == [0]
    assert run(ib.reqOpenOrdersAsync()) == []


def test_connectivity_loss_holds_fills_and_reports_codes(gw):
    ib = connect(gw)
    gw.competing_session()
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 50.05, ref="l-1"))
    gw.pump()
    assert tr.orderStatus.status == "PendingSubmit"
    assert [c for _, c, _ in ib.errors[-2:]] == [1100, 10197]
    gw.restore_upstream(data_lost=True)
    ib.trades()
    assert ib.errors[-1][1] == 1101 and tr.orderStatus.status == "Filled"


def test_us_entity_day_trade_brake_refuses_opening_orders():
    clock = SimClock.at_et(2026, 11, 23, 10, 0)
    g = FakeGateway(clock, behaviour=IbkrBehaviour(entity="IBLLC", day_trade_limit=1))
    g.add_stock("AAA")
    g.price(g.stock("AAA"), 49.99, 50.01)
    ib = connect(g)
    ib.placeOrder(g.stock("AAA"), limit_order("BUY", 1, 50.05, ref="o"))
    g.pump()
    ib.placeOrder(g.stock("AAA"), limit_order("SELL", 1, 49.95, ref="c"))
    g.pump()
    assert g.day_trades_remaining() == 0
    ib.placeOrder(g.stock("AAA"), limit_order("BUY", 1, 50.05, ref="o2"))
    assert ib.errors[-1][1] == 201 and "day trader" in ib.errors[-1][2]


def test_read_only_connection_refuses_orders(gw):
    ib = connect(gw, readonly=True)
    tr = ib.placeOrder(gw.stock("AAA"), limit_order("BUY", 1, 50.05, ref="ro"))
    assert ib.errors[-1][1] == 321 and tr.orderStatus.status == "Cancelled"


# ------------------------------------------------ options permission (lead ruling)
# The attested options level is the primary proof; a what-if preview can only take
# permission away (permission-type 201), never grant it. The fake models the account's
# real level and IBKR's strategy -> level table (options-level FAQ).

def _families(gw):
    c = {(k, r): gw.option("AAA", EXP, k, r) for k in (45, 50, 55) for r in ("C", "P")}
    return {
        "long_option": (c[(50, "C")], limit_order("BUY", 1, 1.00)),
        "debit_vertical": (bag("AAA", [(c[(45, "C")], 1, "BUY"), (c[(50, "C")], 1, "SELL")]),
                           limit_order("BUY", 1, 2.00)),
        "credit_vertical": (bag("AAA", [(c[(50, "P")], 1, "SELL"), (c[(45, "P")], 1, "BUY")]),
                            limit_order("BUY", 1, -1.05)),
        "short_iron_condor": (bag("AAA", [(c[(45, "P")], 1, "BUY"), (c[(50, "P")], 1, "SELL"),
                                          (c[(50, "C")], 1, "SELL"), (c[(55, "C")], 1, "BUY")]),
                              limit_order("BUY", 1, -1.50)),
        "long_straddle_strangle": (bag("AAA", [(c[(50, "C")], 1, "BUY"), (c[(50, "P")], 1, "BUY")]),
                                   limit_order("BUY", 1, 3.00)),
    }


def test_strategy_levels_follow_the_ibkr_options_level_table(gw):
    want = {"long_option": 2, "debit_vertical": 2, "credit_vertical": 3, "short_iron_condor": 3,
            "long_straddle_strangle": 2}
    for fam, (con, order) in _families(gw).items():
        assert gw.option_strategy(con, order) == (fam, want[fam])
    short_put = gw.option("AAA", EXP, 45, "P")
    assert gw.option_strategy(short_put, limit_order("SELL", 1, 0.8)) == ("short_put", 3)
    gw.seed_position(short_put, -1, 0.8)
    assert gw.option_strategy(short_put, limit_order("BUY", 1, 0.9))[0] == "closing"  # closes need no level


def test_what_if_at_a_permitted_level_returns_a_margin_preview_and_transmits_nothing(gw):
    ib = connect(gw)
    for _fam, (con, order) in _families(gw).items():
        st = run(ib.whatIfOrderAsync(con, order))
        assert st.status == "PreSubmitted" and not is_unset(float(st.initMarginChange))
    assert all(r["whatIf"] is True for r in gw.what_if_requests) and len(gw.what_if_requests) == 5
    assert gw.orders == {} and gw.positions == {}
    assert order.whatIf is False                                   # the caller's order is not modified


def test_what_if_above_the_account_level_is_a_permission_201_and_ends_empty(gw):
    gw.behaviour.options_level = 2
    ib = connect(gw)
    fam = _families(gw)
    assert run(ib.whatIfOrderAsync(*fam["debit_vertical"])).status == "PreSubmitted"
    res = run(ib.whatIfOrderAsync(*fam["credit_vertical"]))
    assert res == []                                               # ib_async: failed request ends empty
    req = gw.what_if_requests[-1]["req_id"]
    assert [(r, c) for r, c, _m in ib.errors][-1] == (req, 201)
    assert "trading permissions" in ib.errors[-1][2]
    assert gw.orders == {}


def test_what_if_permission_error_raises_when_request_errors_are_raised(gw):
    from tests.fakes.ibkr import RequestError

    gw.behaviour.options_level = None                              # no option permission at all
    ib = connect(gw)
    ib.RaiseRequestErrors = True
    with pytest.raises(RequestError) as e:
        run(ib.whatIfOrderAsync(*_families(gw)["long_option"]))
    assert e.value.code == 201


def test_ambiguous_what_if_timeout_and_other_error(gw):
    gw.behaviour.what_if_fault = {"short_iron_condor": "timeout", "long_straddle_strangle": "error"}
    ib = connect(gw)
    fam = _families(gw)

    async def bounded():
        return await asyncio.wait_for(ib.whatIfOrderAsync(*fam["short_iron_condor"]), 0.05)
    with pytest.raises(asyncio.TimeoutError):
        run(bounded())
    assert run(ib.whatIfOrderAsync(*fam["long_straddle_strangle"])) == []
    assert ib.errors[-1][1] == 322                                 # not a permission code
    assert gw.orders == {}


def test_real_order_after_the_level_drops_is_rejected_201_before_any_fill(gw):
    ib = connect(gw)
    con, order = _families(gw)["credit_vertical"]
    assert run(ib.whatIfOrderAsync(con, order)).status == "PreSubmitted"
    gw.behaviour.options_level = 2                                 # permission removed later
    order.orderRef = "sa-perm-1"
    tr = ib.placeOrder(con, order)
    gw.pump()
    assert tr.orderStatus.status == "Cancelled" and tr.fills == []
    assert tr.log[-1].errorCode == 201 and "trading permissions" in tr.log[-1].message
    assert gw.positions == {}


# ------------------------------------------- account-update rows (DEFECT-IBKR-SG-01)
# https://www.interactivebrokers.com/docs/tws-api/doc/accounts/updates
def _rows(gw):
    return {(r.tag, r.currency): r.value for r in gw.account_rows()}


def test_flat_ibsg_account_rows_are_realistic(gw):
    r = _rows(gw)
    # the fake's account is cash since a475881 (Security 218be1e2: the live account is cash-only)
    assert r[("AccountReady", "")] == "true" and r[("TradingType-S", "")] == "CASH"
    assert r[("LookAheadNextChange", "")] == "0"                     # nothing margined: no pending change
    assert ("SettledCash", "USD") not in r                           # IBSG publishes no SettledCash
    assert r[("SettledCashByDate", "USD")] == "20261123:10000.00" == r[("SettledCashByDate", "BASE")]
    for tag in ("InitMarginReq", "MaintMarginReq", "FullInitMarginReq", "FullMaintMarginReq",
                "LookAheadInitMarginReq", "LookAheadMaintMarginReq"):
        assert float(r[(tag, "USD")]) == 0
    assert r[("LookAheadAvailableFunds", "USD")] == r[("AvailableFunds", "USD")]


def test_settled_cash_by_date_is_cumulative_and_rows_are_switchable(gw):
    gw.behaviour.pending_settlements = {"USD": [(date(2026, 11, 24), -500.0)]}   # a buy settling T+1
    assert _rows(gw)[("SettledCashByDate", "USD")] == "20261123:10500.00;20261124:10000.00"
    gw.behaviour.settled_cash_by_date = None
    gw.behaviour.lookahead_next_change = None
    gw.behaviour.account_ready = "false"
    r = _rows(gw)
    assert ("SettledCashByDate", "USD") not in r and ("LookAheadNextChange", "") not in r
    assert r[("AccountReady", "")] == "false"


def test_lookahead_next_change_is_a_future_epoch_second_once_margined(gw):
    gw.seed_position(gw.stock("AAA"), 10, 50.0)
    raw = _rows(gw)[("LookAheadNextChange", "")]
    assert raw.isdecimal() and int(raw) > gw.clock.now().timestamp()
