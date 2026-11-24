"""Option route fee ceiling over FakeIbkr (synthetic, round numbers): the admitted cap is
stored with the intent, a real commission above it darkens the whole route for new opens
(preselect, preview and send) with one alert, exits still go, and unset / zero / non-USD
fees never trigger. New opens whose sell-leg ask exceeds the SEC reserve horizon are refused."""

from __future__ import annotations

import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr import fees
from stock_agent.ibkr.fills import FillJournal
from stock_agent.ibkr.options_exec_ibkr import IbkrOptions
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.fakes.clock import SimClock
from tests.fakes.ibkr import FakeGateway, FakeIbkr

EXP = date(2026, 12, 18)
P50, P45 = "AAA261218P00050000", "AAA261218P00045000"
ACCT = "U0000001"


def run(c):
    return asyncio.run(c)


def body(legs, limit, cid):
    return {"order_class": "mleg", "qty": "1", "time_in_force": "day", "client_order_id": cid, "type": "limit",
            "limit_price": str(limit),
            "legs": [{"symbol": s, "side": side, "ratio_qty": "1", "position_intent": i} for s, side, i in legs]}


OPEN = [(P50, "sell", "sell_to_open"), (P45, "buy", "buy_to_open")]
CLOSE = [(P50, "buy", "buy_to_close"), (P45, "sell", "sell_to_close")]


@pytest.fixture
def world(tmp_path):
    clock = SimClock.at_et(2026, 11, 24, 10, 0)  # inside the dated fee schedule
    gw = FakeGateway(clock, cash=10_000.0, account=ACCT)
    gw.add_stock("AAA")
    gw.price(gw.stock("AAA"), 49.99, 50.01)
    for k in (45, 50):
        gw.add_option("AAA", EXP, k, "P")
    gw.price(gw.option("AAA", EXP, 50, "P"), 2.00, 2.10)
    gw.price(gw.option("AAA", EXP, 45, "P"), 0.80, 0.90)
    ib = FakeIbkr(gw)
    run(ib.connectAsync("127.0.0.1", 4001, clientId=17))
    journal = FillJournal(tmp_path / "fills.sqlite3")
    store = SqliteOrderStore(tmp_path / "orders.sqlite3")
    opts = IbkrOptions(ib, account=ACCT, client_id=17, store=store, journal=journal, clock=clock.now)
    opts.account_fp = lambda: "fp0000"
    opts.epoch_id = lambda: "epoch0001"
    alerts: list[tuple[str, str, str]] = []
    opts.on_permission_dark = lambda *a: alerts.append(a)
    ib.execDetailsEvent.connect(lambda tr, fl: journal.record_execution(fl.contract, fl.execution))

    def on_commission(tr, fl, rep):  # the client's order: journal first, then the fee check
        journal.record_commission(rep)
        opts.on_commission(rep)

    ib.commissionReportEvent.connect(on_commission)
    return SimpleNamespace(gw=gw, ib=ib, opts=opts, alerts=alerts, clock=clock)


def _smart_bound(w) -> Decimal:
    return fees.option_fee_bound(1, side="sell", now=w.clock.now(), symbol="AAA", route="SMART",
                                 us_equity_underlying=True)


def test_open_stores_the_admitted_smart_cap_and_a_normal_fee_does_not_trip(world):
    w = world
    run(w.opts.submit_raw_order(body(OPEN, -1.05, "sa-rf-1")))
    w.gw.pump()
    rec = w.opts.store.lookup("sa-rf-1")
    assert rec.route == "SMART" and Decimal(str(rec.fee_cap)) == _smart_bound(w)
    assert w.opts.option_route_state() == {} and not w.alerts
    assert run(w.opts.option_fee_bound("AAA", now=w.clock.now())) == _smart_bound(w)


def test_overrun_darkens_the_whole_route_once_and_exits_still_go(world):
    w = world
    w.gw.behaviour.option_commission_per_contract = 5.0  # synthetic: above any admitted ceiling
    run(w.opts.submit_raw_order(body(OPEN, -1.05, "sa-rf-2")))
    w.gw.pump()
    assert set(w.opts.option_route_state()) == {"SMART"}
    assert len(w.alerts) == 1 and w.alerts[0][0] == "route_SMART"
    with pytest.raises(BrokerError):  # preselect: no fee bound, so the desk certifies nothing
        run(w.opts.option_fee_bound("AAA", now=w.clock.now()))
    with pytest.raises(BrokerError) as e:  # send
        run(w.opts.submit_raw_order(body(OPEN, -1.05, "sa-rf-3")))
    assert e.value.kind == "guard" and w.opts.store.lookup("sa-rf-3") is None
    with pytest.raises(BrokerError):  # preview
        run(w.opts.what_if(body(OPEN, -1.05, "sa-rf-4")))
    run(w.opts.submit_raw_order(body(CLOSE, 5.00, "sa-rf-5"), risk_reducing=True))  # exits never gated
    w.gw.pump()
    assert w.gw.position(w.gw.option("AAA", EXP, 50, "P")) == 0
    assert len(w.alerts) == 1  # latched once, alerted once


def _exec(oid, eid, shares, cid="sa-rf-x"):
    contract = SimpleNamespace(secType="OPT", localSymbol="AAA   261218P00050000", symbol="AAA", conId=4242,
                               currency="USD")
    ex = SimpleNamespace(execId=eid, side="SLD", permId=900, orderId=oid, clientId=17, orderRef=cid,
                         shares=shares, price=2.0, cumQty=shares, time=None, liquidation=0, acctNumber=ACCT)
    return contract, ex


@pytest.mark.parametrize("fee,ccy", [(0.0, "USD"), (None, "USD"), (50.0, "SGD"), (50.0, "")])
def test_zero_unset_and_non_usd_fees_never_trigger(world, fee, ccy):
    w = world
    w.opts.store.record_intent("sa-rf-x", client_id=17, submitted_at=w.clock.now(), qty=1.0, fee_cap=3.0,
                               route="SMART")
    c, ex = _exec(1, "0000aaaa.01", 1.0)
    ex.time = w.clock.now()
    w.opts.journal.record_execution(c, ex)
    rep = SimpleNamespace(execId="0000aaaa.01", commission=fee, currency=ccy)
    w.opts.journal.record_commission(rep)
    w.opts.on_commission(rep)
    assert w.opts.option_route_state() == {} and not w.alerts


def test_aggregate_over_split_executions_trips_on_a_later_report(world):
    w = world
    w.opts.store.record_intent("sa-rf-x", client_id=17, submitted_at=w.clock.now(), qty=2.0, fee_cap=3.0,
                               route="SMART")
    for i, fee in ((1, 3.0), (2, 4.0)):  # 3.00 is at the cap; the second fill is above it
        c, ex = _exec(1, f"0000bbbb.0{i}", 1.0)
        ex.time = w.clock.now()
        w.opts.journal.record_execution(c, ex)
        rep = SimpleNamespace(execId=f"0000bbbb.0{i}", commission=fee, currency="USD")
        w.opts.journal.record_commission(rep)
        w.opts.on_commission(rep)
        assert bool(w.opts.option_route_state()) is (i == 2)


def test_sell_leg_proceeds_above_the_reserve_horizon_refuse_an_open_only(world):
    w = world
    horizon = fees.sell_proceeds_cap(w.clock.now())

    async def quotes(symbols):  # sell leg ask x 100 above the horizon (synthetic)
        return {s: (float(horizon) / 100 + 1, float(horizon) / 100 + 2) for s in symbols}

    w.opts.quotes = quotes
    with pytest.raises(BrokerError) as e:
        run(w.opts.submit_raw_order(body(OPEN, -1.05, "sa-rf-6")))
    assert "horizon" in e.value.message and w.opts.store.lookup("sa-rf-6") is None


def test_unproved_underlying_gives_no_smart_bound(world, monkeypatch):
    w = world

    async def nothing(*_a, **_k):
        return []

    monkeypatch.setattr(w.ib, "reqContractDetailsAsync", nothing)
    with pytest.raises(BrokerError):
        run(w.opts.option_fee_bound("BBB", now=w.clock.now()))
