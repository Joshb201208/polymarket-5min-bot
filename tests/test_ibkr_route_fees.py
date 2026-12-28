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
from tests.ibkr_fee_cert import gateway_open_asks, gateway_quotes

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
    opts.quotes = gateway_quotes(gw)
    opts.open_asks = gateway_open_asks(gw)
    run(opts.option_fee_bound("AAA", now=clock.now()))  # the scan's certification
    return SimpleNamespace(gw=gw, ib=ib, opts=opts, alerts=alerts, clock=clock, store=store, journal=journal)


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
    assert len(w.alerts) == 1 and w.alerts[0][0] == "route_SMART" and w.alerts[0][1].startswith("IBKR SMART")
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

    async def asks(symbols):  # sell leg ask x 100 above the horizon (synthetic)
        return {s: horizon / 100 + 2 for s in symbols}

    w.opts.open_asks = asks
    with pytest.raises(BrokerError) as e:
        run(w.opts.submit_raw_order(body(OPEN, -1.05, "sa-rf-6")))
    assert "horizon" in e.value.message and w.opts.store.lookup("sa-rf-6") is None


def _no_new_open(w, cid, **kw):
    with pytest.raises(BrokerError) as e:
        run(w.opts.submit_raw_order(body(OPEN, -1.05, cid), **kw))
    assert e.value.kind == "guard" and w.opts.store.lookup(cid) is None
    return e.value.message


def _exit_still_goes(w, cid):
    o = run(w.opts.submit_raw_order(body(CLOSE, 5.00, cid), risk_reducing=True))
    assert o is not None and w.opts.store.lookup(cid) is not None


def test_open_without_a_scan_certification_is_refused_and_an_exit_is_not(world):
    w = world
    w.opts._certified.clear()  # e.g. a restart between scan and send
    assert "no fee certification" in _no_new_open(w, "sa-fc-1")
    _exit_still_goes(w, "sa-fc-x1")


@pytest.mark.parametrize("ask", ["missing", None, 0.0, float("nan"), float("inf")])
def test_open_needs_a_finite_positive_sell_leg_ask(world, ask):
    w = world

    async def asks(symbols):
        return {} if ask == "missing" else {s: ask for s in symbols}

    w.opts.open_asks = asks
    assert "no current ask" in _no_new_open(w, "sa-fc-2")
    _exit_still_goes(w, "sa-fc-x2")


def test_no_quote_source_refuses_an_open(world):
    w = world
    w.opts.quotes = w.opts.open_asks = None
    assert "no current ask" in _no_new_open(w, "sa-fc-3")
    _exit_still_goes(w, "sa-fc-x3")


def test_crossing_into_an_expired_schedule_refuses_an_open(world):
    w = world
    w.clock.set_et(2027, 4, 5, 10, 0)  # past the last dated row; the certification was for another day
    assert "another route or day" in _no_new_open(w, "sa-fc-4")
    w.opts._certified["AAA"] = (w.opts._certified["AAA"][0], "SMART", date(2027, 4, 5))
    assert "no IBKR option fee schedule" in _no_new_open(w, "sa-fc-5")
    _exit_still_goes(w, "sa-fc-x4")


def test_a_changed_bound_is_never_grown_at_send(world, monkeypatch):
    w = world
    from dataclasses import replace

    monkeypatch.setattr(fees, "SCHEDULES", (replace(fees.SCHEDULES[0], sec_sell_reserve=Decimal("1")),))
    assert "changed since certification" in _no_new_open(w, "sa-fc-6")


def test_send_stores_exactly_the_certified_number(world):
    w = world
    w.opts._certified["AAA"] = (Decimal("3.5963"), "SMART", date(2026, 11, 24))
    run(w.opts.submit_raw_order(body(OPEN, -1.05, "sa-fc-7")))
    assert w.opts.store.lookup("sa-fc-7").fee_cap == 3.5963


def _journal_over(w, cid="sa-rf-r", fee=50.0, eid="0000cccc.01"):
    w.store.record_intent(cid, client_id=17, submitted_at=w.clock.now(), qty=1.0, fee_cap=3.0, route="SMART")
    c, ex = _exec(1, eid, 1.0, cid)
    ex.time = w.clock.now()
    w.journal.record_execution(c, ex)
    rep = SimpleNamespace(execId=eid, commission=fee, currency="USD")
    w.journal.record_commission(rep)
    return rep


def test_overrun_replayed_before_bind_darkens_the_route_after_bind_with_one_alert(world):
    w = world
    fp = w.opts.account_fp
    w.opts.account_fp = lambda: None          # initial resync: account/epoch/alerts not bound yet
    w.opts.on_permission_dark = None
    w.opts.on_commission(_journal_over(w))
    assert w.store.dark_routes("fp0000") == {}
    w.opts.account_fp, w.opts.on_permission_dark = fp, (lambda *a: w.alerts.append(a))  # bind
    with pytest.raises(BrokerError):           # the first open-side call sweeps the journal
        run(w.opts.option_fee_bound("AAA", now=w.clock.now()))
    assert set(w.opts.option_route_state()) == {"SMART"}
    with pytest.raises(BrokerError):
        run(w.opts.option_fee_bound("AAA", now=w.clock.now()))
    assert len(w.alerts) == 1
    _exit_still_goes(w, "sa-fc-x5")


def test_alert_waits_for_the_wiring_and_is_sent_once(world):
    w = world
    w.opts.on_permission_dark = lambda *a: False  # the client wrapper before the scheduler wires it
    w.opts.on_commission(_journal_over(w))
    assert set(w.opts.option_route_state()) == {"SMART"} and not w.alerts
    w.opts.on_permission_dark = lambda *a: w.alerts.append(a)
    for _ in range(2):
        _no_new_open(w, "sa-fc-8")
    assert len(w.alerts) == 1


def test_latch_survives_a_restart_and_a_new_epoch(world, tmp_path):
    w = world
    w.opts.on_commission(_journal_over(w))
    again = IbkrOptions(w.ib, account=ACCT, client_id=17, store=SqliteOrderStore(tmp_path / "orders.sqlite3"),
                        journal=w.journal, clock=w.clock.now)
    again.account_fp, again.epoch_id = (lambda: "fp0000"), (lambda: "epoch0002")
    again.on_permission_dark = lambda *a: w.alerts.append(a)
    assert set(again.option_route_state()) == {"SMART"}
    with pytest.raises(BrokerError):
        run(again.option_fee_bound("AAA", now=w.clock.now()))
    assert len(w.alerts) == 1  # alerted before the restart; not again


def test_alert_names_the_offending_fill_rate_not_the_average(world):
    w = world
    w.store.record_intent("sa-rf-m", client_id=17, submitted_at=w.clock.now(), qty=3.0, fee_cap=3.0,
                          route="SMART")
    for i, fee in ((1, 1.0), (2, 1.0), (3, 3.5)):  # average 1.83 is under the cap; one fill is not
        c, ex = _exec(1, f"0000dddd{i}.01", 1.0, "sa-rf-m")
        ex.time = w.clock.now()
        w.journal.record_execution(c, ex)
        rep = SimpleNamespace(execId=f"0000dddd{i}.01", commission=fee, currency="USD")
        w.journal.record_commission(rep)
        w.opts.on_commission(rep)
    assert "a fill at 3.5000 per contract" in w.opts.option_route_state()["SMART"]["reason"]


def test_a_corrected_execution_replaces_its_earlier_revision(world):
    w = world
    w.store.record_intent("sa-rf-c", client_id=17, submitted_at=w.clock.now(), qty=1.0, fee_cap=3.0,
                          route="SMART")
    for eid, fee in (("0000eeee.01", None), ("0000eeee.02", 2.0)):  # .02 corrects .01
        c, ex = _exec(1, eid, 1.0, "sa-rf-c")
        ex.time = w.clock.now()
        w.journal.record_execution(c, ex)
    w.journal.record_commission(SimpleNamespace(execId="0000eeee.01", commission=9.0, currency="USD"))
    w.journal.record_commission(SimpleNamespace(execId="0000eeee.02", commission=2.0, currency="USD"))
    w.opts.on_commission(SimpleNamespace(execId="0000eeee.02"))
    assert w.opts.option_route_state() == {}


def test_another_client_ids_fill_with_our_ref_is_not_ours(world):
    w = world
    w.store.record_intent("sa-rf-o", client_id=17, submitted_at=w.clock.now(), qty=1.0, fee_cap=3.0,
                          route="SMART")
    c, ex = _exec(1, "0000ffff.01", 1.0, "sa-rf-o")
    ex.time, ex.clientId = w.clock.now(), 0  # a manual TWS fill typed with our prefix
    w.journal.record_execution(c, ex)
    w.journal.record_commission(SimpleNamespace(execId="0000ffff.01", commission=50.0, currency="USD"))
    w.opts.on_commission(SimpleNamespace(execId="0000ffff.01"))
    assert w.opts.option_route_state() == {}


def test_unproved_underlying_gives_no_smart_bound(world, monkeypatch):
    w = world

    async def nothing(*_a, **_k):
        return []

    monkeypatch.setattr(w.ib, "reqContractDetailsAsync", nothing)
    with pytest.raises(BrokerError):
        run(w.opts.option_fee_bound("BBB", now=w.clock.now()))


# ------------------------------------------------ send-time ask standard (fresh_open_ask)
def _snap(now, **meta):
    from datetime import timedelta

    m = {"grade": "realtime", "market_data_type": 1, "quote_clock_source": "ibkr_gateway",
         "initial_cache_cleared": True, "exchange_observed_at": None, "connection_epoch": 3,
         "subscription_epoch": 1, "ask_gateway_observed_at": (now - timedelta(seconds=5)).isoformat()}
    m.update(meta)
    return {"latestQuote": {"bp": 2.0, "ap": 2.1}, "ibkr_meta": m}


def test_fresh_realtime_ask_from_the_current_connection_is_used():
    from stock_agent.ibkr.options_exec_ibkr import fresh_open_ask
    from tests.fakes.clock import SimClock

    now = SimClock.at_et(2026, 11, 24, 10, 0).now()
    assert fresh_open_ask(_snap(now), now=now, connection_epoch=3) == Decimal("2.1")


@pytest.mark.parametrize("meta", [
    {"grade": "delayed", "market_data_type": 3},          # delayed
    {"market_data_type": 2},                              # frozen
    {"market_data_type": 4, "grade": "delayed"},          # delayed frozen
    {"grade": "unavailable"},                             # unverified OPRA
    {"initial_cache_cleared": False},                     # cached first tick
    {"connection_epoch": 2},                              # previous connection
    {"subscription_epoch": None},                         # no live subscription
    {"ask_gateway_observed_at": None},                    # no gateway time
    {"aged": 31},                                         # older than 30 s
])
def test_delayed_frozen_aged_or_stale_connection_asks_are_refused(meta):
    from datetime import timedelta

    from stock_agent.ibkr.options_exec_ibkr import fresh_open_ask
    from tests.fakes.clock import SimClock

    now = SimClock.at_et(2026, 11, 24, 10, 0).now()
    if "aged" in meta:
        meta = {"ask_gateway_observed_at": (now - timedelta(seconds=meta["aged"])).isoformat()}
    assert fresh_open_ask(_snap(now, **meta), now=now, connection_epoch=3) is None


def test_production_ask_source_refuses_a_delayed_sell_leg_but_the_exit_goes(world):
    """attach_ibkr_options wires open_asks through fresh_open_ask; a delayed or aged sell
    ask refuses the open, and the exit path never consults it."""
    from stock_agent.ibkr.options_exec_ibkr import fresh_open_ask

    w = world
    now = w.clock.now()

    async def asks(symbols):
        return {s: fresh_open_ask(_snap(now, grade="delayed", market_data_type=3), now=now, connection_epoch=3)
                for s in symbols}

    w.opts.open_asks = asks
    assert "no current ask" in _no_new_open(w, "sa-fc-9")
    _exit_still_goes(w, "sa-fc-x9")


def test_new_york_date_rolling_over_during_the_ask_read_refuses_the_open(world):
    w = world
    real = w.opts.open_asks

    async def slow(symbols):  # the snapshot read straddles New York midnight
        out = await real(symbols)
        w.clock.set_et(2026, 11, 25, 0, 0, 1)
        return out

    w.opts.open_asks = slow
    assert "another route or day" in _no_new_open(w, "sa-fc-10")


def test_schedule_expiring_during_the_ask_read_refuses_the_open(world, monkeypatch):
    w = world
    real = w.opts.open_asks
    from dataclasses import replace

    async def slow(symbols):
        out = await real(symbols)
        monkeypatch.setattr(fees, "SCHEDULES", (replace(fees.SCHEDULES[0], through=date(2026, 11, 23)),))
        return out

    w.opts.open_asks = slow
    assert "no IBKR option fee schedule" in _no_new_open(w, "sa-fc-11")
