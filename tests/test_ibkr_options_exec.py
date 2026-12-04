"""IbkrOptions end to end over FakeIbkr: BAG sign, write-ahead, per-leg fill proof,
commissions, capped close, exercise/lapse, what-if never transmits (synthetic)."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from stock_agent.broker import BrokerError
from stock_agent.ibkr.fills import FillJournal
from stock_agent.ibkr.options_exec_ibkr import IbkrOptions
from stock_agent.ibkr.orders_store import SqliteOrderStore
from tests.fakes.clock import SimClock
from tests.ibkr_fee_cert import ready_for_opens
from tests.fakes.ibkr import FakeGateway, FakeIbkr
from tests._preview_seam import previews_reenabled  # noqa: F401

EXP = date(2026, 12, 18)
P50, P45 = "AAA261218P00050000", "AAA261218P00045000"
ACCT = "U0000001"


def run(c):
    return asyncio.run(c)


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock = SimClock.at_et(2026, 11, 23, 10, 0)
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
    ib.execDetailsEvent.connect(lambda tr, fl: journal.record_execution(fl.contract, fl.execution))
    ib.commissionReportEvent.connect(lambda tr, fl, rep: journal.record_commission(rep))
    store = SqliteOrderStore(tmp_path / "orders.sqlite3")
    opts = IbkrOptions(ib, account=ACCT, client_id=17, store=store, journal=journal, clock=clock.now)
    ready_for_opens(monkeypatch, opts, gw)  # the desk's scan-time fee certification + quotes
    return gw, ib, opts


def body(legs, limit, cid):
    return {"order_class": "mleg", "qty": "1", "time_in_force": "day", "client_order_id": cid, "type": "limit",
            "limit_price": str(limit),
            "legs": [{"symbol": s, "side": side, "ratio_qty": "1", "position_intent": i} for s, side, i in legs]}


OPEN_CREDIT = [(P50, "sell", "sell_to_open"), (P45, "buy", "buy_to_open")]
CLOSE_CREDIT = [(P50, "buy", "buy_to_close"), (P45, "sell", "sell_to_close")]


def test_credit_spread_fills_as_negative_buy_bag_with_leg_proof(world):
    gw, ib, opts = world
    trade = run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-open-1")))
    assert trade.contract.secType == "BAG" and trade.order.action == "BUY" and trade.order.lmtPrice == -1.05
    assert trade.order.account == ACCT and trade.order.orderRef == "sa-open-1"
    gw.pump()
    rec = opts.store.lookup("sa-open-1")
    assert rec is not None and rec.client_id == 17
    perm = trade.order.permId
    assert perm and rec.perm_id in (0, perm)
    acts = opts.journal.activities(order_id=str(perm))
    assert sorted((a["symbol"], a["side"], a["price"]) for a in acts) == [(P45, "buy", "0.9"), (P50, "sell", "2")]
    assert all(a["commission"] and a["commission"] > 0 and a["commission_currency"] for a in acts)
    assert gw.position(gw.option("AAA", EXP, 50, "P")) == -1


def test_mis_signed_credit_never_reaches_the_gateway(world):
    gw, ib, opts = world
    with pytest.raises(BrokerError) as e:
        run(opts.submit_raw_order(body(OPEN_CREDIT, 1.05, "sa-bad-1")))
    assert e.value.kind == "guard"
    assert opts.store.lookup("sa-bad-1") is None and not gw.orders


def test_capped_urgent_close_is_a_positive_limit_at_the_width(world):
    gw, ib, opts = world
    run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-open-2")))
    gw.pump()
    trade = run(opts.submit_raw_order(body(CLOSE_CREDIT, 5.00, "sa-close-2")))
    assert trade.order.lmtPrice == 5.00 and trade.order.orderType == "LMT"
    gw.pump()
    assert gw.position(gw.option("AAA", EXP, 50, "P")) == 0
    with pytest.raises(BrokerError):  # above the width: refused
        run(opts.submit_raw_order(body(CLOSE_CREDIT, 5.50, "sa-close-3")))


def test_a_client_id_is_never_sent_twice(world):
    gw, ib, opts = world
    run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-dup")))
    with pytest.raises(BrokerError) as e:
        run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-dup")))
    assert "already sent" in e.value.message


def test_exercise_and_lapse_use_the_long_position(world):
    gw, ib, opts = world
    long_put = gw.option("AAA", EXP, 45, "P")
    gw.seed_position(long_put, 1, 0.85)
    run(opts.exercise(P45))
    run(opts.do_not_exercise(P45))
    reqs = [(r["action"], r["qty"], r["account"], r["override"]) for r in gw.exercise_requests]
    assert reqs == [(1, 1, ACCT, 0), (2, 1, ACCT, 1)]
    with pytest.raises(BrokerError):
        run(opts.exercise(P50))  # no long position: nothing sent
    assert len(gw.exercise_requests) == 2


@pytest.mark.usefixtures("previews_reenabled")   # previews are off in this release; mechanics only
def test_what_if_never_transmits(world):
    gw, ib, opts = world
    r = run(opts.what_if(body(OPEN_CREDIT, -1.05, "sa-wi")))
    assert r.at is not None and r.currency
    assert not gw.orders and opts.store.lookup("sa-wi") is None


def test_factory_attaches_options_to_the_ibkr_client(tmp_path, world):
    from types import SimpleNamespace

    from stock_agent.broker_factory import make_broker

    gw, ib, _ = world
    cfg = SimpleNamespace(BROKER="ibkr", DATA_DIR=str(tmp_path / "d"))
    b = make_broker(cfg, environ={"BROKER": "ibkr", "IBKR_ACCOUNT": ACCT, "IBKR_ALLOW_LIVE": "true"}, ib=FakeIbkr(gw))
    assert b.options is not None and b.options.store is b.orders and b.options.journal is b.fills
    assert b.orders.persistent and b.fills.persistent


def test_final_gate_carries_risk_reducing_and_a_refusal_leaves_no_intent(world):
    gw, ib, opts = world
    calls = []

    def gate(op, *, risk_reducing=False):
        calls.append((op, risk_reducing))
        if not risk_reducing:
            raise BrokerError("ibkr_read_only", "stale marker", path="ibkr")

    opts.require_write = gate
    with pytest.raises(BrokerError):
        run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-gate-1")))
    assert opts.store.lookup("sa-gate-1") is None and not gw.orders  # retry is not "already sent"
    run(opts.submit_raw_order(body(CLOSE_CREDIT, 1.00, "sa-gate-2"), risk_reducing=True))
    assert calls == [("submit_raw_order", False), ("submit_raw_order", True)]
    assert opts.store.lookup("sa-gate-2").qty == 1.0


def test_attached_desk_uses_the_client_clock(tmp_path, world):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from stock_agent.broker_factory import make_broker

    gw, ib, _ = world
    cfg = SimpleNamespace(BROKER="ibkr", DATA_DIR=str(tmp_path / "d"))
    b = make_broker(cfg, environ={"BROKER": "ibkr", "IBKR_ACCOUNT": ACCT, "IBKR_ALLOW_LIVE": "true"}, ib=FakeIbkr(gw))
    fixed = datetime(2026, 11, 23, 15, tzinfo=UTC)
    b.now = lambda: fixed
    assert b.options.clock() == fixed


def test_r4_the_client_option_entry_gate_runs_at_the_send_for_openings_only(world):
    gw, ib, opts = world
    seen = []

    def gate(op, symbols):
        seen.append(sorted(symbols))
        raise BrokerError("guard", "option round trip refused", path="ibkr")
    opts.entry_gate = gate
    with pytest.raises(BrokerError, match="round trip"):
        run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-gate-1")))
    assert seen == [[P45, P50]] and opts.store.lookup("sa-gate-1") is None and not gw.orders
    opts.entry_gate = None
    run(opts.submit_raw_order(body(OPEN_CREDIT, -1.05, "sa-gate-2")))
    gw.pump()
    opts.entry_gate = gate                               # exits are never gated
    run(opts.submit_raw_order(body(CLOSE_CREDIT, 5.00, "sa-gate-3"), risk_reducing=True))
    assert len(seen) == 1
